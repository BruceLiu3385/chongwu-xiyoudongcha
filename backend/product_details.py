from datetime import date, datetime, timezone
from urllib.parse import urlsplit


FIELDS = ("listingDate", "brand", "fulfillmentType")


def _text(value, limit):
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    if not value or value.casefold() in {"-", "—", "n/a", "unknown", "null"}:
        return None
    return value[:limit]


def _date(value):
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def product_fields(payload):
    if not isinstance(payload, dict):
        return {}
    values = {"listingDate": _date(payload.get("listingDate") or payload.get("streetDate")),
              "brand": _text(payload.get("brand"), 160),
              "fulfillmentType": _text(payload.get("fulfillmentType"), 60)}
    return {key: value for key, value in values.items() if value is not None}


def product_info(snapshot, details):
    details = details or {}
    refreshed = details.get("productInfo") or {}
    original = snapshot.get("productInfo")
    original = original if isinstance(original, dict) else {}
    seller = details.get("seller") or {}
    values = {**product_fields({"fulfillmentType": seller.get("fulfillment")}),
              **product_fields(original), **product_fields(snapshot),
              **product_fields(refreshed)}
    metadata = {key: refreshed[key] for key in ("status", "queriedAt", "error") if refreshed.get(key)}
    if len(values) == len(FIELDS):
        metadata["status"] = "available"
        metadata.pop("error", None)
    elif values and not metadata:
        metadata["status"] = "partial"
    return {**original, **values, **metadata, "seller": details.get("seller")}


def product_aliases(info):
    seller = info.get("seller") or {}
    return {**product_fields(info), "streetDate": info.get("listingDate"),
            "sellerName": seller.get("name"), "sellerId": seller.get("id"),
            "sellerUrl": seller.get("url"), "sellerSource": seller.get("source"),
            "sellerObservedAt": seller.get("observedAt"), "shippedBy": seller.get("shippedBy")}


def read_product_info(mcp, country, asins):
    from .discovery import DiscoveryError
    from .xiyou import REST_BLOCKED_REASONS

    try:
        payload, credits = mcp.asin_product_info(country, asins)
    except DiscoveryError as error:
        blocked = (error.status in {401, 402, 403, 408, 429} or error.status >= 500
                   or error.reason in REST_BLOCKED_REASONS)
        return {"status": "failed", "error": str(error), "blocking": blocked}, error.credits

    entries = payload.get("entities") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return {"status": "failed", "error": "西柚商品资料响应缺少有效商品列表。"}, credits
    entities = {item["asin"]: item for item in entries if isinstance(item, dict)
                and isinstance(item.get("asin"), str) and (not isinstance(item.get("country"), str)
                or item.get("country") in (country, ""))}
    return {"outcomes": {asin: product_fields(entities.get(asin)) for asin in asins}}, credits


def seller_evidence(payload, market_domain):
    name = payload.get("name")
    if not isinstance(name, str) or len(name.strip()) > 160 or not (name := _text(name, 160)):
        raise ValueError("请输入卖家显示名称，最多 160 个字符。")
    fields = {}
    for key, label, limit in (("sellerId", "卖家 ID", 80), ("shippedBy", "配送方", 160)):
        value = payload.get(key, "")
        if value is None or value == "":
            continue
        if not isinstance(value, str) or len(value.strip()) > limit:
            raise ValueError(f"{label}格式无效。")
        if detail := _text(value, limit):
            fields["id" if key == "sellerId" else key] = detail

    url = payload.get("url")
    if url:
        try:
            url = url.strip() if isinstance(url, str) else ""
            parsed = urlsplit(url)
            domain = market_domain.lower().removeprefix("www.")
            allowed = (parsed.scheme == "https" and parsed.hostname in {domain, "www." + domain}
                       and parsed.port in {None, 443} and parsed.username is None and parsed.password is None
                       and not any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)
                       and 0 < len(url) <= 800)
        except ValueError:
            allowed = False
        if not allowed:
            raise ValueError("卖家链接请输入本站点的亚马逊 HTTPS 链接。")
        fields["url"] = url
    now = datetime.now(timezone.utc).isoformat()
    observation = payload.get("observedAt")
    if observation:
        if not (observation := _date(observation)):
            raise ValueError("核验日期格式应为 YYYY-MM-DD。")
    return {"name": name, "source": "manual", "observedAt": observation or now, "recordedAt": now, **fields}
