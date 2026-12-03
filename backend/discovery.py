import json
import math
import re
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from unicodedata import normalize
from uuid import uuid4

import requests

from .enrichment_recovery import remaining_wait
from .mcp_rate_limit import MCP_RATE_RETRIES, MCP_RATE_WINDOW, retry_after_seconds, token_rate_limiter
from .product_details import product_fields
from .screening import ASIN, COUNTRIES, amazon_category_ids
from .xiyou import MAX_RESPONSE_BYTES, bounded_int, check_enrichment_cancelled


MCP_URL = "https://mcp.xydc.com/mcp"
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = {"2025-03-26", PROTOCOL_VERSION, "2025-11-25"}
CATEGORY_PAGE_SIZE = 5
PRODUCT_PAGE_SIZE = 100
ASIN_PRODUCT_INFO_LIMIT = 100
MAX_PRODUCTS = 10000
CATEGORY_CACHE_SECONDS = 600
ACCOUNT_QUOTA_READ_TIMEOUT = 10
SOURCE_CATEGORY_ALIASES = {
    ("US", "1063282"): ("Candles and Candle Holders", "Candles & Candleholders"),
}
SOURCE_TITLE_TERMS = {
    ("US", "1055398"): ("kitchen", "cookware", "dinnerware", "bedding", "blanket", "home decor",
                          "shower curtain", "storage organizer", "vacuum", "humidifier"),
    ("US", "1063282"): ("candle", "candelabra", "tealight", "tea light"),
}
GENERIC_TITLE_TERMS = {"accessories", "holders", "miscellaneous", "other", "others", "parts", "products",
                       "sets", "supplies", "tools", "其他", "用品", "配件"}
MARKETPLACES = {
    "US": ("USD", "amazon.com"), "CA": ("CAD", "amazon.ca"), "MX": ("MXN", "amazon.com.mx"),
    "BR": ("BRL", "amazon.com.br"), "UK": ("GBP", "amazon.co.uk"), "DE": ("EUR", "amazon.de"),
    "ES": ("EUR", "amazon.es"), "IT": ("EUR", "amazon.it"), "FR": ("EUR", "amazon.fr"),
    "JP": ("JPY", "amazon.co.jp"), "AU": ("AUD", "amazon.com.au"), "SA": ("SAR", "amazon.sa"),
    "AE": ("AED", "amazon.ae"),
}
TASK = "在选品批次的亚马逊类目内，按商品条件和近 30 天自然流量得分占比初筛。"


class DiscoveryError(Exception):
    def __init__(self, message, status=502, *, credits=None, reason=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.credits = credits
        self.reason = reason
        self.retry_after = retry_after


class _ExpiredSession(DiscoveryError):
    pass


class XiyouDiscovery:
    def __init__(self, token, *, transport=None, today=date.today):
        self.token = (token or "").strip().removeprefix("Bearer ").strip()
        self.transport = transport or requests.request
        self.today = today
        self._lock = threading.RLock()
        self._protocol = None
        self._session = None
        self._categories_cache = OrderedDict()
        self._rate_limiter = token_rate_limiter(self.token)
        self._rate_callback = ContextVar("xiyou_rate_callback", default=None)
        self._enrichment_retry = ContextVar("xiyou_enrichment_retry", default=None)

    @property
    def configured(self):
        return bool(self.token)

    def rate_limit_status(self):
        return self._rate_limiter.status()

    def account_credit_quota(self):
        if not self.configured:
            raise DiscoveryError("请先配置西柚 MCP Token。", 503, credits=0)
        if not self._lock.acquire(blocking=False):
            raise DiscoveryError("西柚 MCP 正在处理其他请求。", 429, credits=0, reason="LocalRateBusy")
        try:
            arguments = {"user_task": "在选品工作台显示当前西柚账户的可用 Credits。",
                         "intent_summary": "刷新侧栏额度，读取账户的可用、周度和月度 Credits。"}
            try:
                return self._call_tool("get_account_credit_quota", arguments, None, None, wait_for_capacity=False,
                                       read_timeout=ACCOUNT_QUOTA_READ_TIMEOUT)[0]
            except DiscoveryError as error:
                if error.reason == "RateLimitExceeded":
                    self._rate_limiter.defer(error.retry_after)
                raise
        finally:
            self._lock.release()

    @contextmanager
    def report_rate_wait(self, callback):
        previous = self._rate_callback.set(callback)
        try:
            yield
        finally:
            self._rate_callback.reset(previous)

    @contextmanager
    def enrichment_retry(self, stop_event, *, before_attempt, previous_wait, on_retry):
        previous = self._enrichment_retry.set((stop_event, before_attempt, previous_wait, on_retry))
        try:
            yield
        finally:
            self._enrichment_retry.reset(previous)

    def categories(self, country, query, month=None):
        validate_country(country)
        if not isinstance(query, str) or len(query.strip()) > 120:
            raise ValueError("类目关键词最多 120 个字符。")
        if month is None:
            month = (self.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        start_date = validate_month(month)
        args = {
            "country": country,
            "cycleFilter": {"cycle": "monthly", "startDate": start_date},
            "page": 1,
            "pageSize": CATEGORY_PAGE_SIZE,
        }
        query = query.strip()
        if query:
            args["query"] = query
        key = (country, month, query)
        with self._lock:
            cached = self._categories_cache.get(key)
            if cached is not None and cached[0] > time.monotonic():
                self._categories_cache.move_to_end(key)
                return {**cached[1], "credits": 0, "cached": True}
            data, credits = self._tool("search_market_insight_categories", args, "查找可用于获取候选商品的西柚类目和路径。")
            values = records_from(data, ("list", "categories", "items"), "类目", credits)
            result = {"categories": normalize_categories(values), "total": total_from(data),
                      "credits": credits, "month": month}
            self._categories_cache[key] = (time.monotonic() + CATEGORY_CACHE_SECONDS, result)
            self._categories_cache.move_to_end(key)
            if len(self._categories_cache) > 128:
                self._categories_cache.popitem(last=False)
            return result

    def find_products(self, country, category_id, filters, limit, *, progress=None):
        validate_country(country)
        if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", category_id):
            raise ValueError("请在类目搜索结果中选择有效类目。")
        validate_limit(limit)
        ranges = product_ranges(filters)
        return self._find_products(country, {"categoryIds": [category_id]}, ranges, limit, progress=progress)

    def find_direct_products(self, country, amazon_category, filters, limit, *, progress=None):
        validate_country(country)
        validate_limit(limit)
        category_name = amazon_source_path(amazon_category)[-1]
        source_key = (country, amazon_category["id"])
        title_terms = list(SOURCE_TITLE_TERMS.get(source_key) or source_title_terms(category_name))
        provider_filters = {}
        if title_terms:
            provider_filters["title"] = {"include": {"matchType": "anyOf", "text": title_terms}}
        result = self._find_products(country, provider_filters, product_ranges(filters), limit, progress=progress)
        return {**result, "candidateSources": {
            "method": "xiyou_title" if title_terms else "xiyou_market",
            "categoryQuery": category_name,
            "categories": [],
            "titleKeywords": title_terms,
            "lookupCredits": 0,
        }}

    def find_amazon_products(self, country, amazon_category, filters, limit, *, progress=None):
        validate_country(country)
        validate_limit(limit)
        ranges = product_ranges(filters)
        path = amazon_source_path(amazon_category)
        source_key = (country, amazon_category["id"])
        query = path[-1][:120]
        lookup = self.categories(country, query)
        lookup_credits = lookup["credits"]
        categories = source_categories(lookup["categories"], path, SOURCE_CATEGORY_ALIASES.get(source_key, ()))
        title_terms = list(SOURCE_TITLE_TERMS.get(source_key) or source_title_terms(path[-1]))

        def report(state):
            progress({**state, "credits": add_credits(lookup_credits, state["credits"])})

        def find(provider_filters):
            try:
                return self._find_products(country, provider_filters, ranges, limit,
                                           progress=report if progress is not None else None)
            except DiscoveryError as error:
                raise DiscoveryError(str(error), error.status, credits=add_credits(lookup_credits, error.credits),
                                     reason=error.reason, retry_after=error.retry_after) from error

        result = None
        if categories:
            result = find({"categoryIds": [item["id"] for item in categories]})
            # A free, complete empty page lets us broaden the sampling mechanism
            # without increasing the requested maximum number of billable rows.
            if title_terms and not (result["rows"] or result["truncated"]) and result["credits"] == 0:
                result = None
        if result is None:
            if not title_terms:
                raise DiscoveryError("西柚未返回与所选亚马逊类目对应的候选来源。可添加更具体的子类目再筛选。",
                                     422, credits=lookup_credits, reason="amazon_category_source_unavailable")
            method = "xiyou_title"
            result = find({"title": {"include": {"matchType": "anyOf", "text": title_terms}}})
        else:
            method = "xiyou_category"
            title_terms = []
        return {**result, "credits": add_credits(lookup_credits, result["credits"]),
                "candidateSources": {"method": method, "categoryQuery": query, "categories": categories,
                                     "titleKeywords": title_terms, "lookupCredits": lookup_credits}}

    def _find_products(self, country, source_filters, ranges, limit, *, progress=None):
        # Page size is held constant across requests. Round the page size down
        # for unusual limits so the maximum number of paid rows stays bounded.
        max_pages = math.ceil(limit / PRODUCT_PAGE_SIZE)
        page_size = limit // max_pages
        args = {
            "country": country,
            "cycleFilter": {"period": "last30days"},
            "filters": source_filters,
            "pageSize": page_size,
        }
        if ranges:
            args["rangeFilters"] = ranges

        rows = {}
        spent = 0
        received = 0
        total = None
        exhausted = False
        notices = []
        partial = False
        dropped = 0
        intent = "按已选候选来源和商品条件查找商品。"
        if "organicTrafficRatio" in ranges:
            intent = "按候选来源、商品条件和近 30 天自然流量占比查找商品。"
        for page in range(1, max_pages + 1):
            try:
                data, credits = self._tool("search_products", {**args, "page": page}, intent)
                items = records_from(data, ("list", "items", "products"), "候选商品", credits)
            except DiscoveryError as error:
                if not received:
                    raise
                spent = add_credits(spent, error.credits)
                partial = True
                notices.append(f"候选商品第 {page} 页未完成。{error}")
                break
            spent = add_credits(spent, credits)
            reported_total = total_from(data)
            if reported_total is not None:
                if total is not None and total != reported_total:
                    notices.append("西柚分页期间的候选总数发生变化。")
                total = reported_total
            received += len(items)
            for product in items[:max(0, limit - len(rows))]:
                row = normalize_product(product, country)
                if row:
                    rows.setdefault(row["asin"], row)
                else:
                    dropped += 1
            exhausted = len(items) < page_size or (total is not None and page * page_size >= total)
            if progress is not None:
                progress({"total": total, "fetched": len(rows), "credits": spent,
                          "truncated": not exhausted or (total is not None and total > received)})
            if exhausted or len(rows) >= limit:
                break

        if dropped:
            notices.append(f"西柚返回的 {dropped} 条候选缺少有效 ASIN。")
        if received > len(rows) + dropped:
            notices.append("已合并西柚分页中重复出现的 ASIN。")
        if not exhausted and not partial and page_size * max_pages < limit:
            notices.append(f"固定分页后，本次候选查询最多返回 {page_size * max_pages} 条。")
        return {"rows": list(rows.values()), "total": total, "credits": spent,
                "truncated": partial or not exhausted or (total is not None and total > received),
                "notices": notices, "partial": partial}

    def asin_amazon_category(self, country, asin):
        validate_country(country)
        asin = asin.strip().upper() if isinstance(asin, str) else ""
        if ASIN.fullmatch(asin) is None:
            raise ValueError("ASIN 应为 10 位英文字母或数字。")
        data, credits = self._tool("get_asin_bsr", {"country": country, "asin": asin},
                                   "根据 Amazon 数字类目 ID 核验该商品是否属于所选前台类目。")
        tree = data.get("amzCategoryTree")
        ids = amazon_tree_ids(tree)
        path = []
        if ids:
            names = {str(node["categoryId"]): original(node.get("browseName")) or original(node.get("rankingName"))
                     for node in tree["path"]}
            leaf = str(tree.get("categoryId"))
            if leaf in ids and not names.get(leaf):
                names[leaf] = original(tree.get("browseName")) or original(tree.get("rankingName"))
            path = [{"id": identifier, "name": names.get(identifier) or identifier} for identifier in ids]
        return {"ids": ids, "path": path, "credits": credits}

    def asin_product_info(self, country, asins):
        validate_country(country)
        if (not isinstance(asins, list) or not 1 <= len(asins) <= ASIN_PRODUCT_INFO_LIMIT
                or any(not isinstance(asin, str) or ASIN.fullmatch(asin) is None for asin in asins)):
            raise ValueError(f"请提供 1 至 {ASIN_PRODUCT_INFO_LIMIT} 个有效 ASIN。")
        return self._tool("get_asin_info", {"country": country, "asins": asins},
                          "查询结果集中的商品品牌、上架日期和配送方式。")

    def _tool(self, name, params, intent):
        if not self.configured:
            raise DiscoveryError("请先配置西柚 MCP Token。", 503, credits=0)
        task = {
            "get_asin_keywords": "补充结果集中所选商品近 7 天 OR、AC、SP、SB、SBV 的分展示位关键词数。",
            "get_asin_info": "补充结果集中所选商品的品牌、上架日期和配送方式。",
        }.get(name, TASK)
        arguments = {**params, "user_task": task, "intent_summary": intent}
        callback = self._rate_callback.get()
        retry = self._enrichment_retry.get()
        stop_event, before_attempt, previous_wait, on_retry = retry if retry else (None, None, None, None)
        spent = 0
        attempt = previous_wait["attempt"] if previous_wait else 0
        with self._tool_access(stop_event):
            if previous_wait and (remaining := remaining_wait(previous_wait)) > 0:
                self._rate_limiter.defer(remaining)
            while True:
                try:
                    (data, credits), _ = self._call_tool(name, arguments, callback, attempt or None, stop_event,
                                                        before_attempt)
                    return data, add_credits(spent, credits)
                except DiscoveryError as error:
                    if error.reason != "RateLimitExceeded":
                        error.credits = add_credits(spent, error.credits)
                        raise
                    delay = error.retry_after
                    if retry is None:
                        spent += error.credits or 0
                    else:
                        backoff = min(MCP_RATE_WINDOW, 2 ** min(attempt, 6))
                        delay = max(MCP_RATE_WINDOW if delay is None else delay, backoff)
                        delay = max(1, delay)
                        on_retry(delay, attempt + 1, error.credits)
                    self._rate_limiter.defer(delay)
                    if retry is None and attempt == MCP_RATE_RETRIES:
                        raise DiscoveryError(f"西柚 MCP 请求达到频率限制，已自动重试 {MCP_RATE_RETRIES} 次。",
                                             429, credits=spent, reason=error.reason,
                                             retry_after=error.retry_after) from error
                    attempt += 1

    @contextmanager
    def _tool_access(self, stop_event):
        if stop_event is None:
            with self._lock:
                yield
            return
        check_enrichment_cancelled(stop_event)
        while not self._lock.acquire(timeout=0.25):
            check_enrichment_cancelled(stop_event)
        try:
            check_enrichment_cancelled(stop_event)
            yield
        finally:
            self._lock.release()

    def _call_tool(self, name, arguments, callback, attempt, stop_event=None, before_attempt=None,
                   *, wait_for_capacity=True, read_timeout=90):
        def acquire(reserve=True):
            if wait_for_capacity:
                self._rate_limiter.acquire(callback, attempt=attempt, reserve=reserve, stop_event=stop_event)
            elif not self._rate_limiter.try_acquire(reserve=reserve):
                raise DiscoveryError("西柚 MCP 正在等待调用额度恢复。", 429, credits=0, reason="LocalRateBusy")
            check_enrichment_cancelled(stop_event)

        for expired in range(2):
            if self._protocol is None:
                acquire(reserve=False)
                self._initialize(read_timeout=read_timeout)
            acquire()
            if before_attempt is not None:
                before_attempt()
                check_enrichment_cancelled(stop_event)
            try:
                return self._rpc("tools/call", {"name": name, "arguments": arguments}, read_timeout=read_timeout)
            except _ExpiredSession:
                self._protocol = None
                self._session = None
                if expired:
                    raise

    def _initialize(self, *, read_timeout=90):
        self._protocol = None
        self._session = None
        result, session = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "xiyou-workbench", "version": "1.0"},
        }, read_timeout=read_timeout)
        negotiated = result.get("protocolVersion") if isinstance(result, dict) else None
        if negotiated not in SUPPORTED_VERSIONS:
            raise DiscoveryError("西柚 MCP 返回了当前工作台无法使用的协议版本。", credits=0)
        self._protocol = negotiated
        self._session = session
        try:
            self._rpc("notifications/initialized", notification=True, read_timeout=read_timeout)
        except DiscoveryError:
            self._protocol = None
            self._session = None
            raise

    def _rpc(self, method, params=None, *, notification=False, read_timeout=90):
        payload = {"jsonrpc": "2.0", "method": method}
        request_id = None if notification else uuid4().hex
        if request_id:
            payload["id"] = request_id
        if params is not None:
            payload["params"] = params
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        nonbillable = 0 if method != "tools/call" else None
        try:
            with self.transport("POST", MCP_URL, json=payload, headers=headers, timeout=(5, read_timeout),
                                allow_redirects=False, stream=True) as response:
                status = response.status_code
                retry_after = retry_after_seconds(response.headers.get("Retry-After"))
                if status == 404 and self._session:
                    raise _ExpiredSession("西柚 MCP 会话已失效。", status, credits=0)
                if status == 401 or status == 403:
                    raise DiscoveryError("西柚 MCP 拒绝了凭据或当前账户无权使用该功能。", status, credits=0)
                if status == 429:
                    try:
                        error_payload = self._read_message(response, request_id)
                    except (ValueError, UnicodeError, requests.RequestException):
                        error_payload = {}
                    raise self._tool_error(error_payload, status, credits=nonbillable, retry_after=retry_after)
                if not 200 <= status < 300:
                    raise DiscoveryError(f"西柚 MCP 连接失败（HTTP {status}）。", credits=nonbillable)
                if notification:
                    return None, None
                session = response.headers.get("Mcp-Session-Id")
                message = self._read_message(response, request_id)
        except requests.Timeout:
            raise DiscoveryError("西柚 MCP 请求超时。", 504, credits=nonbillable) from None
        except requests.RequestException:
            raise DiscoveryError("无法连接西柚 MCP。", credits=nonbillable) from None
        except (ValueError, UnicodeError):
            raise DiscoveryError("西柚 MCP 返回了无法解析的响应。", credits=nonbillable) from None
        if not isinstance(message, dict) or message.get("id") != request_id:
            raise DiscoveryError("西柚 MCP 返回了无法匹配的响应。", credits=nonbillable)
        if message.get("error"):
            raise self._tool_error(message["error"], credits=nonbillable, retry_after=retry_after)
        result = message.get("result")
        if method == "tools/call":
            return self._result(result, retry_after=retry_after), session
        return result, session

    def _read_message(self, response, request_id):
        if "text/event-stream" not in response.headers.get("Content-Type", "").lower():
            raw = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ValueError("MCP response exceeds limit")
            return self._decode(raw)

        size = 0
        event = []
        for line in response.iter_lines(chunk_size=1024, decode_unicode=False):
            size += len(line) + 1
            if size > MAX_RESPONSE_BYTES:
                raise ValueError("MCP event stream exceeds limit")
            if line.startswith(b"data:"):
                body = line[5:]
                event.append(body[1:] if body.startswith(b" ") else body)
            elif not line and event:
                message = self._decode(b"\n".join(event))
                event = []
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
        if event:
            return self._decode(b"\n".join(event))
        return None

    def _decode(self, raw):
        value = raw.decode("utf-8-sig").replace(self.token, "[redacted]")
        return json.loads(value, parse_constant=lambda unused: None)

    def _result(self, result, *, retry_after=None):
        if not isinstance(result, dict):
            raise DiscoveryError("西柚 MCP 没有返回工具结果。")
        envelope = result.get("structuredContent")
        if not isinstance(envelope, dict) or not envelope:
            for part in result.get("content") or []:
                if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                    continue
                try:
                    envelope = json.loads(part["text"], parse_constant=lambda unused: None)
                except ValueError:
                    if result.get("isError"):
                        raise self._tool_error({"message": part["text"]}, retry_after=retry_after) from None
                    continue
                if isinstance(envelope, dict):
                    break
                if result.get("isError") and isinstance(envelope, str):
                    raise self._tool_error({"message": envelope}, retry_after=retry_after)
        if not isinstance(envelope, dict):
            raise DiscoveryError("西柚 MCP 返回的工具数据无法读取。")
        credits = bounded_int(envelope.get("cost_credits", envelope.get("costCredits")))
        status = bounded_int(envelope.get("status"))
        data = envelope.get("data", envelope)
        detail_status = bounded_int(data.get("status")) if isinstance(data, dict) else None
        if (result.get("isError") or (status or 0) >= 400 or (detail_status or 0) >= 400 or
                isinstance(data, dict) and data.get("error")):
            raise self._tool_error(envelope, status, credits, retry_after=retry_after)
        if not isinstance(data, dict):
            raise DiscoveryError("西柚 MCP 返回的工具数据不完整。", credits=credits)
        return data, credits

    def _tool_error(self, data, status=None, credits=None, *, retry_after=None):
        layers = [data] if isinstance(data, dict) else []
        data = {}
        for layer in layers:
            data.update(layer)
            layers.extend(layer[key] for key in ("error", "data") if isinstance(layer.get(key), dict))
        returned_status = status if status == 429 else (
            bounded_int(data.get("status")) or bounded_int(data.get("code")) or status
        )
        code = returned_status if returned_status is not None and 400 <= returned_status <= 599 else 502
        reason = data.get("reason")
        reason_key = re.sub(r"[^a-z0-9]", "", reason.lower()) if isinstance(reason, str) else ""
        code_name = data.get("code")
        if not reason_key and isinstance(code_name, str):
            reason, reason_key = code_name, re.sub(r"[^a-z0-9]", "", code_name.lower())
        message = data.get("message") or data.get("msg")
        raw_credits = bounded_int(data.get("cost_credits", data.get("costCredits")))
        if raw_credits is not None:
            credits = raw_credits
        quota_error = reason_key.startswith("credit") and reason_key != "credit"
        if isinstance(message, str) and re.search(r"credit balance insufficient|insufficient credits|额度余额不足", message, re.I):
            quota_error = True
            reason = reason or "CreditBalanceInsufficient"
        credential_error = self._enrichment_retry.get() is not None and reason_key in (
            "apicredentialnotfound", "apicredentialunavailable",
        )
        if (quota_error or credential_error) and code in (429, 502):
            code = 403
        if not (quota_error or credential_error) and (code == 429 or reason_key in ("ratelimitexceeded", "toomanyrequests") or (
            isinstance(message, str) and re.search(r"rate[ -]limit(?:\s+is)?\s+exceeded|too many requests", message, re.I)
        )):
            reported_waits = [retry_after_seconds(data.get(key)) for key in (
                "retryAfter", "retry_after", "retrySeconds", "retry_seconds", "retryAfterSeconds", "retry_after_seconds",
            )]
            retry_after = max((wait for wait in (retry_after, *reported_waits) if wait is not None), default=None)
            return DiscoveryError("西柚 MCP 请求达到频率限制。", 429,
                                  credits=credits if credits is not None else 0,
                                  reason="RateLimitExceeded", retry_after=retry_after)
        if isinstance(message, str) and message.strip():
            safe = " ".join(message.replace(self.token, "[redacted]").split())[:300]
            return DiscoveryError(f"西柚 MCP：{safe}", code, credits=credits, reason=reason)
        return DiscoveryError(f"西柚 MCP 未完成查询（HTTP {code}）。", code, credits=credits, reason=reason)


def validate_country(country):
    if not isinstance(country, str) or country not in COUNTRIES:
        raise ValueError("请选择西柚支持的亚马逊站点。")


def validate_limit(limit):
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PRODUCTS:
        raise ValueError(f"候选取样上限为 1–{MAX_PRODUCTS}。")


def validate_month(value):
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(f"{value}-01").isoformat()
    except ValueError:
        raise ValueError("类目查询月份格式应为 YYYY-MM。") from None


def numeric(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return int(number) if number.is_integer() else number


def product_ranges(filters):
    if not isinstance(filters, dict):
        raise ValueError("请提供有效的商品初筛条件。")
    ranges = {}
    # The product search uses estimated market sales. Exact order-volume
    # constraints are applied later using the orders endpoint.
    for name in ("price", "stars", "ratings"):
        values = {}
        for bound in ("min", "max"):
            value = filters.get(name + bound.capitalize())
            if value is not None:
                number = numeric(value)
                if number is None or (name == "ratings" and not isinstance(number, int)) or (name == "stars" and number > 5):
                    raise ValueError("价格、星级和评分数应在允许的数值范围内。")
                values[bound] = number
        if "min" in values and "max" in values and values["min"] > values["max"]:
            raise ValueError("商品初筛的下限不能大于上限。")
        if values:
            ranges[name] = [values]
    if filters.get("marketOrganicRatioMin") is not None:
        min_ratio = numeric(filters["marketOrganicRatioMin"])
        if min_ratio is None or min_ratio > 1:
            raise ValueError("近 30 天自然流量得分占比应在 0%–100% 之间。")
        ranges["organicTrafficRatio"] = [{"min": min_ratio}]
    return ranges


def records_from(data, keys, name, credits):
    for key in keys:
        records = data.get(key)
        if isinstance(records, list):
            return records
        if key in data and records is None:
            return []
    if total_from(data) == 0:
        return []
    raise DiscoveryError(f"西柚 MCP 未返回可读取的{name}列表。", credits=credits)


def total_from(data):
    pagination = data.get("pagination")
    return bounded_int(data.get("total", pagination.get("total") if isinstance(pagination, dict) else None))


def add_credits(previous, incoming):
    return previous + incoming if previous is not None and incoming is not None else None


def localized(value, fields=("translated", "original", "name", "zh", "en")):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for field in fields:
            if isinstance(value.get(field), str) and value[field].strip():
                return value[field].strip()
    return ""


def original(value):
    return localized(value, ("original", "en", "name", "translated", "zh"))


def category_path(value, text=localized):
    if isinstance(value, list):
        names = [text(node.get("categoryName") or node.get("name") or node) if isinstance(node, dict) else text(node)
                 for node in value]
        return " / ".join(name for name in names if name)
    return text(value)


def normalize_categories(values):
    rows = {}

    def visit(nodes, parent="", parent_original="", depth=0):
        if depth >= 8:
            return
        for node in nodes:
            if len(rows) >= 100:
                break
            if not isinstance(node, dict):
                continue
            category = node.get("category")
            data = {**category, **node} if isinstance(category, dict) else node
            identifier = data.get("categoryId", data.get("id"))
            if isinstance(identifier, (str, int)) and not isinstance(identifier, bool):
                identifier = str(identifier)
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", identifier):
                continue
            raw_name = data.get("categoryName") or data.get("name")
            raw_path = data.get("path") or data.get("categoryPath")
            name = localized(raw_name) or identifier
            name_original = original(raw_name) or name
            path = category_path(raw_path) or (f"{parent} / {name}" if parent else name)
            path_original = category_path(raw_path, original) or (
                f"{parent_original} / {name_original}" if parent_original else name_original)
            if identifier not in rows:
                rows[identifier] = {"id": identifier, "name": name, "path": path,
                                    "nameOriginal": name_original, "pathOriginal": path_original,
                                    "level": bounded_int(data.get("level")) or depth + 1}
            children = data.get("childrenList") or data.get("children") or data.get("childCategories") or data.get("subCategories")
            if isinstance(children, list):
                visit(children, path, path_original, depth + 1)

    visit(values)
    return list(rows.values())


def amazon_source_path(category):
    if not isinstance(category, dict) or not isinstance(category.get("path"), list):
        raise ValueError("请先选择批次中的亚马逊前台类目。")
    path = category["path"]
    names = [localized(node.get("name")) for node in path if isinstance(node, dict)]
    if (not path or len(names) != len(path) or not all(names)
            or not amazon_category_ids([category.get("id")]) or path[-1].get("id") != category["id"]):
        raise ValueError("请先选择批次中的亚马逊前台类目。")
    return names


def category_key(value):
    text = normalize("NFKC", value).casefold().replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", text))


def source_categories(candidates, target_path, aliases):
    ancestors = [category_key(name) for name in target_path[:-1]]
    leaves = {category_key(name) for name in (target_path[-1], *aliases)}
    # Some provider names flatten the whole path instead of separating its nodes.
    qualified = {" ".join([*ancestors[index:], leaf]) for index in range(len(ancestors)) for leaf in leaves}
    matches = []
    for row in candidates:
        score = 0
        for name_field, path_field in (("nameOriginal", "pathOriginal"), ("name", "path")):
            name = category_key(row.get(name_field, ""))
            path = [category_key(part) for part in re.split(r"\s*/\s*|[›»>→]", row.get(path_field, "")) if part.strip()]
            shared_depth = max((index for index, ancestor in enumerate(ancestors) if ancestor in path[:-1]), default=-1)
            if path and path[-1] in leaves and shared_depth >= 0:
                score = max(score, 3 + shared_depth)
            elif name in qualified or (path and path[-1] in qualified):
                score = max(score, 2)
            elif len(path) <= 1 and (name in leaves or (path and path[-1] in leaves)):
                score = max(score, 1)
        if score:
            matches.append((score, row))
    best = max((score for score, row in matches), default=0)
    return [row for score, row in matches if score == best][:CATEGORY_PAGE_SIZE]


def source_title_terms(name):
    parts = re.split(r"\s+(?i:and|und|et|y|e)\s+|[&＆／/,，、]", name)
    terms = {}
    for part in parts:
        term = " ".join(part.split())
        key = category_key(term)
        if 2 <= len(key) <= 120 and key not in GENERIC_TITLE_TERMS:
            terms.setdefault(key, term)
    return list(terms.values())[:5]


def amazon_tree_ids(tree):
    if not isinstance(tree, dict) or not isinstance(tree.get("path"), list):
        return []
    path = tree["path"]
    if not path or any(not isinstance(node, dict) for node in path):
        return []
    ids = [node.get("categoryId") for node in path]
    # The provider documents a full root-to-leaf path. An invalid entry
    # prevents using that result to determine membership or exclusion.
    if any(not amazon_category_ids([identifier]) for identifier in ids):
        return []
    return amazon_category_ids(ids + [tree.get("categoryId")])


def normalize_product(raw, country):
    if not isinstance(raw, dict):
        return None
    asin = raw.get("primaryAsin") or raw.get("asin")
    if not isinstance(asin, str) or not re.fullmatch(r"[A-Za-z0-9]{10}", asin.strip()):
        return None
    asin = asin.strip().upper()
    currency, domain = MARKETPLACES[country]
    price_range = raw.get("priceDistribution") or raw.get("priceRange")
    raw_price = raw.get("price")
    if not isinstance(price_range, dict):
        price_range = raw_price if isinstance(raw_price, dict) else {}
    price = numeric(price_range.get("value", raw_price))
    minimum = numeric(price_range.get("min", raw.get("minPrice")))
    maximum = numeric(price_range.get("max", raw.get("maxPrice")))
    sales = raw.get("sales")
    traffic = raw.get("traffic")
    organic = {}
    if isinstance(traffic, list):
        organic = next((part for part in traffic
                        if isinstance(part, dict) and part.get("trafficType") == "organic"), {})
    organic_ratio = numeric(organic.get("ratio"))
    return {
        **product_fields({**raw, "brand": localized(raw.get("brand"))}),
        "asin": asin,
        "title": localized(raw.get("title") or raw.get("name")),
        "imageUrl": localized(raw.get("imageUrl") or raw.get("smallPicUrl") or raw.get("mainImage")),
        "amazonUrl": localized(raw.get("amazonUrl") or raw.get("url")) or f"https://www.{domain}/dp/{asin}",
        "currency": localized(raw.get("currency") or price_range.get("currency")) or currency,
        "price": price if price is not None else minimum,
        "priceMin": minimum,
        "priceMax": maximum,
        "stars": numeric(raw.get("stars", raw.get("rating"))),
        "ratings": numeric(raw.get("ratings", raw.get("ratingCount"))),
        "marketSales": numeric(sales.get("value") if isinstance(sales, dict) else sales),
        "marketOrganicRatio": organic_ratio if organic_ratio is not None and organic_ratio <= 1 else None,
        "amazonCategoryIds": amazon_tree_ids(raw.get("amzCategoryTree")),
    }
