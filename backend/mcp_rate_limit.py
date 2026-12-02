from collections import deque
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from math import ceil, isfinite
from threading import Lock
from time import monotonic, sleep


MCP_RATE_LIMIT = 40
MCP_RATE_WINDOW = 60
MCP_RATE_RETRIES = 3
_limiters = {}
_registry_lock = Lock()


def token_rate_limiter(token):
    key = sha256(token.encode("utf-8")).digest()
    with _registry_lock:
        if key not in _limiters:
            _limiters[key] = MCPRateLimiter()
        return _limiters[key]


def retry_after_seconds(value):
    if type(value) not in (str, int, float):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            return max(0, (deadline - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None
    return seconds if isfinite(seconds) and seconds >= 0 else None


class MCPRateLimiter:
    def __init__(self, *, clock=monotonic, wait=sleep):
        self._clock = clock
        self._wait = wait
        self._started = deque()
        self._lock = Lock()
        self._cooldown = 0

    def defer(self, retry_after):
        delay = MCP_RATE_WINDOW if retry_after is None else max(1, retry_after)
        with self._lock:
            self._cooldown = max(self._cooldown, self._clock() + delay)

    def _expire_calls(self, now):
        while self._started and self._started[0] <= now - MCP_RATE_WINDOW:
            self._started.popleft()

    def status(self):
        with self._lock:
            now = self._clock()
            self._expire_calls(now)
            remaining = MCP_RATE_LIMIT - len(self._started)
            retry_after = ceil(max(0, self._cooldown - now))
            local_wait = ceil(max(0, self._started[0] + MCP_RATE_WINDOW - now)) if not remaining else 0
        return {"limit": MCP_RATE_LIMIT, "remaining": remaining, "windowSeconds": MCP_RATE_WINDOW,
                "retryAfter": retry_after, "localRetryAfter": local_wait,
                "nextAvailableIn": max(local_wait, retry_after)}

    def try_acquire(self, *, reserve=True):
        with self._lock:
            now = self._clock()
            self._expire_calls(now)
            if self._cooldown > now or len(self._started) >= MCP_RATE_LIMIT:
                return False
            if reserve:
                self._started.append(now)
            return True

    def acquire(self, callback=None, *, attempt=None, reserve=True, stop_event=None):
        reported = None
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    return
                with self._lock:
                    now = self._clock()
                    self._expire_calls(now)
                    deadline, source = self._cooldown, "upstream"
                    if reserve and len(self._started) >= MCP_RATE_LIMIT:
                        local_deadline = self._started[0] + MCP_RATE_WINDOW
                        if local_deadline > deadline:
                            deadline, source = local_deadline, "local"
                    if deadline <= now:
                        if reserve:
                            self._started.append(now)
                        return
                remaining = max(0, deadline - self._clock())
                if callback and (deadline, source) != reported:
                    reported = (deadline, source)
                    # Calculate from the remaining duration since monotonic time
                    # has no calendar epoch.
                    try:
                        until = datetime.now(timezone.utc) + timedelta(seconds=remaining)
                    except OverflowError:
                        until = datetime.max.replace(tzinfo=timezone.utc)
                    notice = {"source": source, "until": until.isoformat(), "seconds": ceil(remaining)}
                    if attempt is not None:
                        notice["attempt"] = attempt
                    callback(notice)
                duration = min(remaining, MCP_RATE_WINDOW)
                if stop_event is None:
                    self._wait(duration)
                elif stop_event.wait(duration):
                    return
        finally:
            if callback and reported is not None:
                callback(None)
