import json
import math
from datetime import date


TEXT_FIELDS = frozenset({"product", "country", "smallBsrCategory", "amazonCategoryPath", "trafficWindows",
                         "brand", "seller", "fulfillmentType"})
NUMBER_FIELDS = {
    "price": "price", "stars": "stars", "ratings": "ratings", "recent": "organicScore", "previous": "priorOrganicScore",
    "advertising": "advertising", "priorAdvertising": "priorAdvertising", "total": "total", "priorTotal": "priorTotal",
    "organicKeywords": "organicKeywords", "adKeywords": "adKeywords", "sales": "sales", "bsr": "bsr",
    "smallBsr": "smallBsr", "marketSales": "marketSales",
}
PERCENT_FIELDS = frozenset({"marketRatio", "ratio", "priorOrganicRatio", "organicChange", "advertisingChange"})
PRESENCE = frozenset({"present", "missing"})
COMPARISONS = frozenset({"eq", "gte", "lte", "between"})
MAX_FILTERS = 20


def object_value(value):
    return value if isinstance(value, dict) else {}


def number_value(value):
    if type(value) not in (int, float, str) or isinstance(value, str) and len(value) > 64:
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def date_value(value):
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def parse_selection_filters(raw):
    if not raw:
        return ()
    if len(raw) > 6000:
        raise ValueError("结果集筛选条件过长。")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise ValueError("结果集筛选条件无效。") from error
    if not isinstance(data, list) or len(data) > MAX_FILTERS:
        raise ValueError(f"结果集最多可添加 {MAX_FILTERS} 个筛选条件。")
    filters = []
    for entry in data:
        entry = object_value(entry)
        key, operator = entry.get("key"), entry.get("operator")
        if not isinstance(key, str) or not isinstance(operator, str):
            raise ValueError("请选择有效的筛选列和比较方式。")
        if key in TEXT_FIELDS:
            allowed = {"contains", "eq"} | PRESENCE
        elif key in NUMBER_FIELDS or key in PERCENT_FIELDS or key == "listingDate":
            allowed = COMPARISONS | PRESENCE
        else:
            raise ValueError("请选择有效的结果集筛选列。")
        if operator not in allowed:
            raise ValueError("请选择有效的比较方式。")
        value, maximum = None, None
        if operator not in PRESENCE:
            raw_value = entry.get("value")
            if key in TEXT_FIELDS:
                if not isinstance(raw_value, str) or not 1 <= len(raw_value.strip()) <= 160:
                    raise ValueError("筛选文本应为 1 至 160 个字符。")
                value = raw_value.strip().casefold()
            else:
                parse = date_value if key == "listingDate" else number_value
                value = parse(raw_value)
                maximum = parse(entry.get("max")) if operator == "between" else None
                if value is None or (operator == "between" and (maximum is None or value > maximum)):
                    raise ValueError("请填写有效的结果集筛选值和区间。")
        filters.append((key, operator, value, maximum))
    return tuple(filters)


def _string(*choices):
    return next((choice.strip() for choice in choices if isinstance(choice, str) and choice.strip()), "")


def _path(value):
    if isinstance(value, str):
        return value.strip()
    nodes = value if isinstance(value, list) else []
    return " › ".join(filter(None, (_string(item.get("name"), item.get("id")) if isinstance(item, dict) else _string(item)
                                    for item in nodes)))


def _traffic_windows(row):
    windows = row.get("windows")
    if isinstance(windows, list):
        periods = windows[:2]
    else:
        windows = object_value(windows)
        periods = [windows.get("recent") or windows.get("latest") or windows.get("current") or windows.get("last7"),
                   windows.get("previous") or windows.get("prior") or windows.get("previous7")]
    labels = []
    for period in periods:
        if isinstance(period, str):
            labels.append(period)
        elif isinstance(period, dict):
            start = _string(period.get("start"), period.get("startDate"))
            end = _string(period.get("end"), period.get("endDate"))
            if start and end:
                labels.append(f"{start} 至 {end}")
    return " · ".join(labels)


def _ratio(row, name, numerator, denominator):
    explicit = number_value(row.get(name))
    if explicit is not None:
        return explicit
    actual, total = number_value(row.get(numerator)), number_value(row.get(denominator))
    return actual / total if actual is not None and total else None


def _percent_value(row, key):
    if key == "marketRatio":
        value = number_value(row.get("marketOrganicRatio"))
    elif key == "ratio":
        value = _ratio(row, "organicRatio", "organicScore", "total")
    elif key == "priorOrganicRatio":
        value = _ratio(row, "priorOrganicRatio", "priorOrganicScore", "priorTotal")
    else:
        recent_key, prior_key = (("organicScore", "priorOrganicScore") if key == "organicChange"
                                 else ("advertising", "priorAdvertising"))
        recent, previous = number_value(row.get(recent_key)), number_value(row.get(prior_key))
        value = (recent - previous) / previous if recent is not None and previous is not None and previous > 0 else None
    if value is None or not math.isfinite(value * 10000):
        return None
    return math.floor(value * 10000 + 0.5) / 100


def _filter_value(row, key):
    info = object_value(row.get("productInfo"))
    if key in NUMBER_FIELDS:
        field = NUMBER_FIELDS[key]
        value = number_value(row.get(field))
        return number_value(info.get(field)) if value is None and field in {"price", "stars", "ratings"} else value
    if key in PERCENT_FIELDS:
        return _percent_value(row, key)
    if key == "listingDate":
        return date_value(_string(row.get("listingDate"), row.get("streetDate"), info.get("listingDate"), info.get("streetDate")))
    if key == "product":
        asin, title = _string(row.get("asin")), _string(row.get("title"), info.get("title"))
        return tuple(filter(None, (asin, title, f"{title} {asin}".strip())))
    if key == "amazonCategoryPath":
        return _path(row.get(key) or row.get("amazonCategoryIds"))
    if key == "trafficWindows":
        return _traffic_windows(row)
    if key == "seller":
        seller = object_value(info.get("seller"))
        return tuple(filter(None, (_string(row.get("sellerName"), seller.get("name")),
                                   _string(row.get("sellerId"), seller.get("id")))))
    if key == "fulfillmentType":
        value = _string(row.get(key), info.get(key))
        display = {"fba": "亚马逊配送", "fbm": "卖家配送", "amz": "亚马逊自营"}.get(value.casefold())
        return (value, display) if display else value
    return _string(row.get(key), info.get(key))


def matches_selection(row, filters):
    for key, operator, value, maximum in filters:
        current = _filter_value(row, key)
        present = current is not None and current != "" and current != ()
        if operator in PRESENCE:
            if present != (operator == "present"):
                return False
            continue
        if not present:
            return False
        if key in TEXT_FIELDS:
            options = current if isinstance(current, tuple) else (current,)
            if not any(value in item.casefold() if operator == "contains" else value == item.casefold() for item in options):
                return False
        elif operator == "between" and not value <= current <= maximum:
            return False
        elif operator == "gte" and current < value:
            return False
        elif operator == "lte" and current > value:
            return False
        elif operator == "eq" and current != value:
            return False
    return True
