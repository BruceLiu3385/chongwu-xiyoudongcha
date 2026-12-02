from datetime import datetime, timedelta, timezone
from math import ceil
from threading import Lock, Thread
from time import monotonic

from .discovery import DiscoveryError
from .mcp_rate_limit import MCP_RATE_LIMIT, MCP_RATE_WINDOW


AUTO_REFRESH_SECONDS = 120
MANUAL_REFRESH_SECONDS = 15
BUSY_REFRESH_SECONDS = 5
BEIJING = timezone(timedelta(hours=8))


def _integer(value):
    return value if type(value) is int else None


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        return None
    return (date if date.tzinfo else date.replace(tzinfo=BEIJING)).isoformat()


def _period(value):
    if not isinstance(value, dict):
        return None
    return {"total": _integer(value.get("limit")), "used": _integer(value.get("used")),
            "remaining": _integer(value.get("remaining")), "resetAt": _timestamp(value.get("resetTime")),
            "status": value.get("status") if value.get("status") in ("ACTIVE", "EXHAUSTED", "DISABLED") else None}


def _packs(value):
    if not isinstance(value, dict):
        return None
    first = value.get("earliestExpiring")
    return {"remaining": _integer(value.get("remaining")), "count": _integer(value.get("count")),
            "earliestExpiring": {"remaining": _integer(first.get("remaining")),
                                 "expiresAt": _timestamp(first.get("expiresAt"))} if isinstance(first, dict) else None}


def _quota_snapshot(data):
    if not isinstance(data, dict):
        raise ValueError("Missing quota response")
    weekly, monthly = _period(data.get("weekly")), _period(data.get("monthly"))
    remaining = _integer(data.get("totalAvailable"))
    packs = _packs(data.get("creditPacks"))
    if remaining is None and weekly and monthly and packs:
        balances = (weekly["remaining"], monthly["remaining"], packs["remaining"])
        if all(balance is not None for balance in balances):
            remaining = max(0, min(balances[:2])) + balances[2]
    if remaining is None and not any(period and period["remaining"] is not None for period in (weekly, monthly)):
        raise ValueError("Missing quota balances")
    return {"remaining": remaining, "weekly": weekly, "monthly": monthly, "source": "mcp",
            "asOf": _timestamp(data.get("queriedAt")) or datetime.now(timezone.utc).isoformat(),
            "maxSingleCall": _integer(data.get("maxSingleCall")), "creditPacks": packs,
            "accountStatus": data.get("accountStatus") if data.get("accountStatus") in ("ACTIVE", "DISABLED") else None,
            "callable": data.get("callable") if type(data.get("callable")) is bool else None}


class CreditStatus:
    """Keep sidebar polling local while fetching the documented free MCP account balance."""

    def __init__(self, mcp, *, clock=monotonic):
        self._mcp = mcp
        self._clock = clock
        self._lock = Lock()
        self._snapshot = None
        self._last_started = float("-inf")
        self._last_success = float("-inf")
        self._next_auto = float("-inf")
        self._refreshing = False
        self._paused = False
        self._message = None

    def status(self):
        return self._read(manual=False)

    def refresh(self):
        return self._read(manual=True)

    def _read(self, *, manual):
        configured = bool(getattr(self._mcp, "configured", False))
        rate_status = getattr(self._mcp, "rate_limit_status", None)
        fetch_quota = getattr(self._mcp, "account_credit_quota", None)
        mcp = {"configured": configured, "limit": MCP_RATE_LIMIT, "windowSeconds": MCP_RATE_WINDOW,
               "remaining": None, "retryAfter": 0, "localRetryAfter": 0, "nextAvailableIn": 0}
        if configured and callable(rate_status):
            mcp.update(rate_status())
        available = configured and callable(fetch_quota)
        with self._lock:
            now = self._clock()
            cooldown = self._last_started + MANUAL_REFRESH_SECONDS
            threshold = cooldown if manual else self._next_auto
            start = (available and not self._refreshing and not self._paused
                     and now >= threshold and not mcp["nextAvailableIn"])
            if start:
                self._refreshing = True
                self._last_started = now
                self._next_auto = now + AUTO_REFRESH_SECONDS
                cooldown = now + MANUAL_REFRESH_SECONDS
            if self._snapshot is not None:
                status = "stale" if self._message or now - self._last_success >= AUTO_REFRESH_SECONDS else "available"
            else:
                status = "unavailable" if self._message or not available else "unknown"
            message = self._message
            if not configured:
                message = "请先配置西柚 MCP Token。"
            elif not available:
                message = "当前西柚 MCP 连接暂不可查询账户额度。"
            credits = {"remaining": None, "total": None, "used": None, "period": None, "asOf": None,
                       "weekly": None, "monthly": None, "source": None, **(self._snapshot or {}),
                       "status": status, "refreshing": self._refreshing,
                       "refreshAfter": max(mcp["nextAvailableIn"], ceil(max(0, cooldown - now))),
                       "canRefresh": available and not self._paused, "message": message}
        if start:
            worker = Thread(target=self._fetch, args=(fetch_quota,), name="xiyou-credit-balance", daemon=True)
            try:
                worker.start()
            except RuntimeError:
                with self._lock:
                    self._refreshing = False
                    self._message = "暂时无法启动 Credits 额度查询。"
        return {"credits": credits, "mcp": mcp}

    def _fetch(self, fetch_quota):
        snapshot = message = None
        busy = paused = False
        try:
            data, cost = fetch_quota()
            if cost is not None and cost != 0:
                paused = True
                message = "西柚报告额度查询产生 Credits，已暂停刷新。"
            else:
                snapshot = _quota_snapshot(data)
        except DiscoveryError as error:
            if error.reason == "LocalRateBusy":
                busy = True
            elif error.reason == "RateLimitExceeded":
                message = "西柚账户额度查询暂时限流。"
            elif error.status in (401, 403):
                message = "西柚拒绝查询账户额度，请检查 MCP 凭据和权限。"
            else:
                message = "暂时无法获取西柚 Credits 额度。"
        except (TypeError, ValueError):
            message = "西柚未返回可识别的 Credits 额度。"
        finally:
            with self._lock:
                now = self._clock()
                if snapshot is not None:
                    self._snapshot = snapshot
                    self._last_success = now
                if not busy:
                    self._message = message or (None if snapshot else "暂时无法获取西柚 Credits 额度。")
                self._paused = paused
                self._next_auto = now + (BUSY_REFRESH_SECONDS if busy else AUTO_REFRESH_SECONDS)
                self._refreshing = False
