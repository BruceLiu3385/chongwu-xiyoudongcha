import json
import re
from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4

import requests


MCP_URL = "https://mcp.sellersprite.com/v2/mcp"
MAX_ASINS = 20
MARKETPLACES = frozenset("US UK DE FR IT ES NL SE PL TR JP IN SG AU CA MX BR AE SA".split())
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = {"2025-03-26", PROTOCOL_VERSION, "2025-11-25"}
MAX_RESPONSE_BYTES = 1_048_576


class SellerSpriteError(ValueError):
    def __init__(self, message, *, charged_units=None):
        super().__init__(message)
        self.charged_units = charged_units


def _charged_units(*values):
    for value in values:
        billing = value.get("billing")
        units = billing.get("chargedUnits") if isinstance(billing, dict) else None
        if type(units) is int and units >= 0:
            return units
    return None


def _read_message(response, request_id):
    if "text/event-stream" not in response.headers.get("Content-Type", "").lower():
        raw = bytearray()
        for chunk in response.iter_content(chunk_size=8192):
            raw.extend(chunk)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("MCP response exceeds limit")
        return json.loads(raw)

    size, event = 0, []
    for line in response.iter_lines(chunk_size=512, decode_unicode=False):
        size += len(line) + 1
        if size > MAX_RESPONSE_BYTES:
            raise ValueError("MCP event stream exceeds limit")
        if line.startswith(b"data:"):
            event.append(line[5:].removeprefix(b" "))
        elif not line:
            if any(event):
                message = json.loads(b"\n".join(event))
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
            event.clear()
    if any(event):
        return json.loads(b"\n".join(event))
    return None


def _tool_data(result):
    content = result.get("structuredContent")
    if not isinstance(content, dict) or not content:
        parts = result.get("content")
        for part in parts if isinstance(parts, list) else ():
            if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                continue
            try:
                content = json.loads(part["text"])
            except ValueError:
                continue
            if isinstance(content, dict):
                break
    if not isinstance(content, dict):
        content = result if "items" in result or "billing" in result else {}
    nested = content.get("data")
    data = nested if "items" not in content and isinstance(nested, dict) else content
    units = _charged_units(content, data, result)
    if result.get("isError") or content.get("error") or data.get("error"):
        error = content.get("error") or data.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        message = {
            "INVALID_ARGUMENT": "卖家精灵拒绝了本次商品查询参数。",
            "CONTROL_PLANE_UNAVAILABLE": "卖家精灵服务暂不可用。",
        }.get(code if isinstance(code, str) else None, "卖家精灵未能完成本次商品查询。")
        raise SellerSpriteError(message, charged_units=units)
    if not isinstance(data.get("items"), list):
        raise SellerSpriteError("卖家精灵响应缺少可识别的商品列表。", charged_units=units)
    return data["items"], units


class SellerSpriteSellers:
    def __init__(self, key, *, transport=None):
        self._key = key.strip() if isinstance(key, str) else ""
        self._transport = transport or requests.post
        self._lock = Lock()
        self._protocol = None
        self._session = None

    @property
    def configured(self):
        return bool(self._key)

    def lookup(self, marketplace, asins):
        if not self.configured:
            raise SellerSpriteError("请先配置卖家精灵 MCP V2 密钥。", charged_units=0)
        marketplace = marketplace.strip().upper() if isinstance(marketplace, str) else ""
        if marketplace not in MARKETPLACES:
            raise SellerSpriteError("卖家精灵暂不支持此亚马逊站点。", charged_units=0)
        if not isinstance(asins, (list, tuple)) or not 1 <= len(asins) <= MAX_ASINS:
            raise SellerSpriteError("卖家精灵每次查询支持同站点 1 至 20 个 ASIN。", charged_units=0)
        normalized = [value.strip().upper() if isinstance(value, str) else "" for value in asins]
        if not all(re.fullmatch(r"[A-Z0-9]{10}", asin) for asin in normalized):
            raise SellerSpriteError("ASIN 必须是 10 位字母或数字。", charged_units=0)
        requested = list(dict.fromkeys(normalized))
        with self._lock:
            if self._protocol is None:
                self._initialize()
            result, _ = self._rpc("tools/call", {"name": "asin.detail", "arguments": {
                "marketplace": marketplace, "asins": requested,
                "includeFields": ["asin", "marketplace", "seller", "fulfillment"],
            }})

        items, units = _tool_data(result)
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        sellers = {}
        for item in items:
            if not isinstance(item, dict) or item.get("resultStatus") not in ("success", "PARTIAL"):
                continue
            asin, seller = item.get("asin"), item.get("seller")
            if asin not in requested or item.get("marketplace") not in (None, marketplace) or not isinstance(seller, dict):
                continue
            name = seller.get("name")
            if not isinstance(name, str):
                continue
            name = " ".join(name.split())
            if not name or name.casefold() in {"-", "—", "na", "n/a", "unknown", "null"} or self._key in name:
                continue
            entry = {"name": name[:160], "source": "sellersprite", "observedAt": timestamp, "recordedAt": timestamp}
            if seller.get("type") in ("AMZ", "FBA", "FBM", "NA"):
                entry["sellerType"] = seller["type"]
            if item.get("fulfillment") in ("FBA", "FBM"):
                entry["fulfillment"] = item["fulfillment"]
            sellers.setdefault(asin, entry)
        return {"sellers": sellers, "chargedUnits": units}

    def _initialize(self):
        result, session = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "xiyou-workbench", "version": "1.0"},
        })
        protocol = result.get("protocolVersion")
        if not isinstance(protocol, str) or protocol not in SUPPORTED_VERSIONS:
            raise SellerSpriteError("卖家精灵 MCP 返回了工作台暂不支持的协议版本。", charged_units=0)
        self._session, self._protocol = session, protocol
        try:
            self._rpc("notifications/initialized", notification=True)
        except SellerSpriteError:
            self._session = self._protocol = None
            raise

    def _rpc(self, method, params=None, *, notification=False):
        key = None if notification else uuid4().hex
        payload = {"jsonrpc": "2.0", "method": method}
        if not notification:
            payload["id"] = key
        if params is not None:
            payload["params"] = params
        headers = {"secret-key": self._key, "Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json"}
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        units = None if method == "tools/call" else 0
        try:
            with self._transport(MCP_URL, json=payload, headers=headers, timeout=(5, 30),
                                 allow_redirects=False, stream=True) as response:
                status = response.status_code
                if status == 404 and self._session:
                    self._session = self._protocol = None
                    raise SellerSpriteError("卖家精灵 MCP 会话已失效，请重新发起查询。", charged_units=0)
                if status in (401, 402, 403):
                    raise SellerSpriteError("卖家精灵拒绝了凭据、权限或查询额度。", charged_units=0)
                if status == 429:
                    raise SellerSpriteError("卖家精灵请求频率受限，请稍后再试。", charged_units=units)
                if not 200 <= status < 300:
                    raise SellerSpriteError(f"卖家精灵 MCP 连接失败（HTTP {status}）。", charged_units=units)
                if notification:
                    return {}, None
                reply = _read_message(response, key)
                session = response.headers.get("Mcp-Session-Id")
        except SellerSpriteError:
            raise
        except requests.Timeout:
            raise SellerSpriteError("卖家精灵 MCP 请求超时。", charged_units=units) from None
        except requests.RequestException:
            raise SellerSpriteError("无法连接卖家精灵 MCP。", charged_units=units) from None
        except (ValueError, UnicodeError):
            raise SellerSpriteError("卖家精灵 MCP 返回了无法解析的响应。", charged_units=units) from None
        if not isinstance(reply, dict) or reply.get("id") != key:
            raise SellerSpriteError("卖家精灵 MCP 返回了无法匹配的响应。", charged_units=units)
        error, result = reply.get("error"), reply.get("result")
        if isinstance(error, dict):
            error_data = error.get("data")
            error_units = _charged_units(error, error_data if isinstance(error_data, dict) else {})
            raise SellerSpriteError("卖家精灵 MCP 拒绝了请求。",
                                    charged_units=units if error_units is None else error_units)
        if not isinstance(result, dict):
            raise SellerSpriteError("卖家精灵 MCP 响应缺少结果。", charged_units=units)
        return result, session
