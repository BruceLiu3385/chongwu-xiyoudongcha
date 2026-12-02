import json
import threading
import time

import requests

from .mcp_rate_limit import retry_after_seconds


BASE_URL = "https://openapi.xydc.com"
MIN_INTERVAL = 60 / 40
MAX_RESPONSE_BYTES = 12 * 1024 * 1024
REST_BLOCKED_REASONS = frozenset({
    "APICredentialNotFound", "APICredentialUnavailable", "CreditAccountNotFound",
    "CreditAccountUnavailable", "CreditBalanceInsufficient",
})


class EnrichmentCancelled(Exception):
    pass


def check_enrichment_cancelled(stop_event):
    if stop_event is not None and stop_event.is_set():
        raise EnrichmentCancelled


def _error_details(result):
    data = result.get("data")
    nested_error = data.get("error") if isinstance(data, dict) else None
    return [detail for detail in (result.get("error"), nested_error, data) if isinstance(detail, dict)]


def rest_error_reason(result):
    reasons = [detail.get("reason") or detail.get("code") for detail in _error_details(result)]
    reasons = [reason for reason in reasons if isinstance(reason, str)]
    for reason in reasons:
        if reason in REST_BLOCKED_REASONS:
            return reason
    if "RateLimitExceeded" in reasons:
        return "RateLimitExceeded"
    return reasons[0] if reasons else None


def rest_rate_limit_delay(result):
    """Return seconds requested by a retryable rate limit, including zero if unspecified."""
    status = result.get("status")
    reason = rest_error_reason(result)
    if status in (401, 402, 403) or reason in REST_BLOCKED_REASONS:
        return None
    if status != 429 and reason != "RateLimitExceeded":
        return None
    values = [result.get("retryAfter")]
    for detail in _error_details(result):
        values.extend(detail.get(key) for key in ("retryAfter", "retry_after", "retryAfterSeconds", "retry_after_seconds"))
    delays = (retry_after_seconds(str(value)) for value in values if type(value) in (str, int, float))
    return max((delay for delay in delays if delay is not None), default=0)


def bounded_int(value):
    try:
        number = int(value)
        return number if 0 <= number <= 4294967295 else None
    except (TypeError, ValueError):
        return None


def error_message(data, status):
    if isinstance(data, dict):
        reason = data.get("reason") or data.get("code")
        message = data.get("message") or data.get("msg")
        if isinstance(message, str) and message:
            return f"{reason}: {message}" if isinstance(reason, str) and reason else message
        if isinstance(reason, str) and reason:
            return f"西柚请求失败（HTTP {status}，{reason}）。"
    return f"西柚请求失败（HTTP {status}）。"


class XiyouClient:
    def __init__(self, api_key, endpoints, transport=None):
        self.api_key = api_key
        self.endpoints = endpoints
        self.transport = transport or requests.request
        self._lock = threading.Lock()
        self._next_request = 0.0

    def _reserve_request(self, stop_event):
        check_enrichment_cancelled(stop_event)
        with self._lock:
            now = time.monotonic()
            when = max(now, self._next_request)
            self._next_request = when + MIN_INTERVAL
        if when > now:
            if stop_event is None:
                time.sleep(when - now)
            else:
                stop_event.wait(when - now)
        check_enrichment_cancelled(stop_event)

    def call_enrichment(self, endpoint_id, payload, stop_event, before_request):
        return self.call(endpoint_id, payload, stop_event=stop_event, before_request=before_request)

    def call(self, endpoint_id, payload, *, stop_event=None, before_request=None):
        endpoint = self.endpoints.get(endpoint_id)
        if not endpoint or endpoint.get("active", True) is False:
            return failure(400, "当前目录中没有可调用的接口。")
        if not self.api_key:
            return failure(503, "服务端缺少西柚 API Key。")
        method = endpoint["method"].upper()
        options = {"params" if method == "GET" else "json": payload}
        self._reserve_request(stop_event)
        if before_request:
            before_request()
        credits = trace_id = retry_after = None
        try:
            with self.transport(
                method, BASE_URL + endpoint["path"], **options,
                headers={"X-Auth-Version": "2.0", "X-Api-Key": self.api_key,
                         "Content-Type": "application/json", "Accept": "application/json"},
                timeout=(5, 30), allow_redirects=False, stream=True,
            ) as response:
                credits = bounded_int(response.headers.get("X-Cost-Credits"))
                trace_id = response.headers.get("X-Trace-Id")
                retry_after = retry_after_seconds(response.headers.get("Retry-After"))
                chunks = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    chunks.extend(chunk)
                    if len(chunks) > MAX_RESPONSE_BYTES:
                        return failure(502, "西柚响应超过本地处理上限，请缩小页大小或日期范围。",
                                       credits, trace_id, retry_after)
                try:
                    raw = chunks.decode("utf-8-sig").replace(self.api_key, "[redacted]")
                    data = json.loads(raw, parse_constant=lambda unused: None) if raw.strip() else None
                except (ValueError, UnicodeError):
                    return failure(response.status_code if response.status_code >= 400 else 502,
                                   "西柚返回了非 JSON 响应。", credits, trace_id, retry_after)
                status = response.status_code
                ok = 200 <= status < 300
                return {"ok": ok, "data": data, "status": status, "credits": credits,
                        "traceId": trace_id, "retryAfter": retry_after,
                        "error": None if ok else error_message(data, status)}
        except requests.Timeout:
            return failure(504, "西柚请求超时。可以缩小请求范围后重试。",
                           credits, trace_id, retry_after)
        except requests.RequestException:
            return failure(502, "无法连接西柚开放平台。", credits, trace_id, retry_after)
        except (ValueError, TypeError):
            return failure(400, "请求参数无法编码为 JSON。")


def failure(status, message, credits=None, trace_id=None, retry_after=None):
    return {"ok": False, "data": None, "status": status, "credits": credits,
            "traceId": trace_id, "retryAfter": retry_after, "error": message}
