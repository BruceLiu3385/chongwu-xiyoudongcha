import math
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone

from .discovery import DiscoveryError
from .screening import _traffic_details
from .xiyou import REST_BLOCKED_REASONS, rest_error_reason


POSITIONS = ("or", "ac", "sp", "sb", "sbv")
WEEK = timedelta(days=7)
# A conservative Pacific cutoff keeps the fallback out of the current US day.
PACIFIC_STANDARD = timezone(timedelta(hours=-8))


def _day(value):
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _date_range(value):
    if not isinstance(value, dict):
        return None
    first, last = _day(value.get("startDate")), _day(value.get("endDate"))
    return (first, last) if first is not None and last is not None else None


def _week(value):
    period = _date_range(value)
    return period if period and (period[1] - period[0]).days == 6 else None


def _requested_at(snapshot):
    value = snapshot.get("requestedAt")
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
            return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _score_dates(snapshot):
    windows = snapshot.get("windows")
    if not isinstance(windows, dict):
        windows = {}
    recent = _week(windows.get("recent")) or _week(snapshot.get("trafficDateRange"))
    if recent:
        prior = windows.get("prior", windows.get("previous"))
        previous = _week(prior) if prior is not None else (recent[0] - WEEK, recent[1] - WEEK)
        if previous and (recent[0] - previous[1]).days == 1:
            return recent, previous, "snapshot"
    end = _requested_at(snapshot).astimezone(PACIFIC_STANDARD).date() - timedelta(days=1)
    start = end - timedelta(days=6)
    return (start, end), (start - WEEK, end - WEEK), "fallback"


def _count(value):
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 16:
        return int(value)
    return None


def _score(value):
    if type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return _count(value)


def _daily_positions(trends, first, last):
    by_date = {}
    for row in trends:
        if not isinstance(row, dict):
            continue
        day = _day(row.get("date"))
        if day is None or not first <= day <= last:
            continue
        source = row.get("positionTraffic")
        readings = {position: _score(source.get(position)) if isinstance(source, dict) else None
                    for position in POSITIONS}
        if day in by_date:
            previous = by_date[day]
            readings = {position: score if previous[position] == score else None
                        for position, score in readings.items()}
        by_date[day] = readings
    return by_date


def _available_windows(snapshot, trends, by_date, first, last):
    keys = ("organicScore", "advertising", "priorOrganicScore", "priorAdvertising")
    scores = {key: _score(snapshot.get(key)) for key in keys}
    if None not in scores.values():
        comparable = [{"date": row["date"], "summaryTraffic": row["summaryTraffic"]} for row in trends
                      if isinstance(row, dict) and _day(row.get("date")) in by_date
                      and isinstance(row.get("summaryTraffic"), dict)]
        if len(comparable) == len({row["date"] for row in comparable}):
            windows, _ = _traffic_details(scores, {"trends": comparable})
            if windows is not None:
                return _week(windows["recent"]), _week(windows["prior"]), "snapshot"

    candidates = sorted((day for day in by_date if (day - first).days >= 13), reverse=True)
    end = next((day for day in candidates
                if all(day - timedelta(days=offset) in by_date for offset in range(14))),
               candidates[0] if candidates else last)
    start = end - timedelta(days=6)
    return (start, end), (start - WEEK, end - WEEK), "fallback"


def _summarize(period, by_date):
    first, last = period
    days = [by_date[day] for day in by_date if first <= day <= last]
    scores = dict.fromkeys(POSITIONS)
    if len(days) == 7:
        for position in POSITIONS:
            values = [day[position] for day in days]
            if None not in values:
                total = sum(values)
                scores[position] = total if type(total) is int or math.isfinite(total) else None
    return {"startDate": first.isoformat(), "endDate": last.isoformat(),
            "positions": scores, "observedDays": len(days)}


def _status_error(status, reason, credits, message):
    if status in (401, 402, 403) or reason in REST_BLOCKED_REASONS:
        return {"status": "failed", "blocking": True, "error": "西柚凭据、账户权限或 Credits 受限。"}
    if reason == "EnrichmentUnconfirmed" or (credits is None and (status is None or status >= 500)):
        return {"status": "unconfirmed", "error": "西柚请求结果和 Credits 尚未确认。"}
    if reason == "NoAvailableDateIntersection":
        return {"status": "noData", "error": "西柚在指定周期暂无可用数据。"}
    if status == 429 or reason == "RateLimitExceeded":
        return {"status": "failed", "error": "西柚请求达到频率限制。"}
    return {"status": "failed", "error": message}


def _score_response(result):
    status = _count(result.get("status"))
    reason = rest_error_reason(result)
    data = result.get("data")
    if isinstance(data, dict) and "trends" not in data and isinstance(data.get("data"), dict):
        data = data["data"]
        if reason not in REST_BLOCKED_REASONS:
            reason = rest_error_reason({"error": result.get("error"), "data": data}) or reason
    detail_status = _count(data.get("status", data.get("code"))) if isinstance(data, dict) else None
    if detail_status is not None and detail_status >= 400 and (status is None or status < 400):
        status = detail_status
    return status, reason, data


def read_scores(api, asin, country, snapshot, on_rate_limit=None):
    """Summarize two complete weeks through the caller's tracked REST client."""
    recent, previous, basis = _score_dates(snapshot)
    output = {"windowBasis": basis, "recent": _summarize(recent, {}), "previous": _summarize(previous, {})}
    for lag in range(3 if basis == "fallback" else 1):
        last = recent[1] - timedelta(days=lag)
        first = last - timedelta(days=16) if basis == "fallback" else previous[0]
        result = api.call("asin-traffic-daily", {"asin": asin, "country": country,
                          "startDate": first.isoformat(), "endDate": last.isoformat()})
        if not isinstance(result, dict):
            return {**output, "status": "unconfirmed", "error": "西柚未返回可识别的日流量响应。"}, None
        status, reason, data = _score_response(result)
        credits = _count(result.get("credits"))
        if status != 400 or reason != "InvalidTrendsRange" or credits != 0:
            break

    output.update(queryStartDate=first.isoformat(), queryEndDate=last.isoformat())
    output["queriedAt"] = result.get("_receivedAt") or datetime.now(timezone.utc).isoformat()
    if (not result.get("ok") or (status is not None and status >= 400) or
            reason in (*REST_BLOCKED_REASONS, "RateLimitExceeded", "NoAvailableDateIntersection",
                       "InvalidTrendsRange", "EnrichmentUnconfirmed") or isinstance(data, dict) and data.get("error")):
        message = "西柚未接受所查询的日流量日期范围。" if reason == "InvalidTrendsRange" else "西柚日流量查询失败。"
        return {**output, **_status_error(status, reason, credits, message)}, credits

    if isinstance(data, dict) and any(data.get(key) not in (None, expected)
                                     for key, expected in (("asin", asin), ("country", country))):
        return {**output, "status": "failed", "error": "西柚日流量响应与所查商品或站点不一致。"}, credits
    trends = data.get("trends") if isinstance(data, dict) else None
    if not isinstance(trends, list):
        return {**output, "status": "failed", "error": "西柚未返回可识别的日流量记录列表。"}, credits
    observed = _daily_positions(trends, first, last)
    if basis == "fallback":
        recent, previous, basis = _available_windows(snapshot, trends, observed, first, last)
    output.update(windowBasis=basis, recent=_summarize(recent, observed), previous=_summarize(previous, observed))
    available = sum(score is not None for period in ("recent", "previous")
                    for score in output[period]["positions"].values())
    if available == 2 * len(POSITIONS):
        return {**output, "status": "available"}, credits
    if available:
        return {**output, "status": "partial", "error": "部分位置或周期缺少完整的日流量记录。"}, credits
    if trends and not observed:
        return {**output, "status": "failed", "error": "西柚返回的日流量记录没有可核对的日期。"}, credits
    return {**output, "status": "noData", "error": "指定周期缺少完整的分位置日流量记录。"}, credits


def _has_position(row, position):
    if not isinstance(row, dict):
        return False
    for key in ("ranks", "displayPositions"):
        fields = row.get(key)
        if not isinstance(fields, list):
            continue
        for field in fields:
            if isinstance(field, dict):
                field = field.get("position", field.get("displayPosition"))
            if isinstance(field, str) and field.lower() == position:
                return True
    return False


def read_keyword_position(mcp, asin, country, position, on_rate_limit=None):
    """Read the provider's filtered total. One result checks that the filter was applied."""
    if position not in POSITIONS:
        raise ValueError("不支持此流量位置。")
    output = {"count": None, "startDate": None, "endDate": None, "windowBasis": "rolling7"}
    lookup = getattr(mcp, "_tool", None)
    if lookup is None or not getattr(mcp, "configured", True):
        return {**output, "status": "failed", "blocking": True, "error": "需配置西柚 MCP Token 才能查询分位置词量。"}, 0

    report = getattr(mcp, "report_rate_wait", None)
    observer = report(on_rate_limit) if on_rate_limit is not None and report is not None else nullcontext()
    try:
        with observer:
            data, credits = lookup("get_asin_keywords", {
                "asin": asin, "country": country, "page": 1, "page_size": 1,
                "filters": [{"field": "displayPosition", "filter": [position], "type": "or"}],
            }, "仅查询符合指定展示位置的近 7 天关键词总数，用于选品结果详情。")
    except DiscoveryError as error:
        credits = _count(error.credits)
        return {**output, **_status_error(error.status, error.reason, credits, str(error))}, credits

    credits = _count(credits)
    output["queriedAt"] = datetime.now(timezone.utc).isoformat()
    if not isinstance(data, dict):
        return {**output, "status": "failed", "error": "西柚未返回可读取的关键词统计。"}, credits
    period = _date_range(data.get("queryPeriod")) or _date_range(data.get("dateRange")) or _date_range(data)
    if period is not None:
        if (period[1] - period[0]).days != 6:
            return {**output, "status": "failed", "error": "西柚返回的词量统计周期不是 7 天。"}, credits
        output.update(startDate=period[0].isoformat(), endDate=period[1].isoformat(), windowBasis="vendor")
    pagination = data.get("pagination")
    total = _count(data.get("total", pagination.get("total") if isinstance(pagination, dict) else None))
    rows = data.get("list")
    if total == 0 and rows in (None, []):
        return {**output, "status": "available", "count": 0}, credits
    if total is None and rows == []:
        return {**output, "status": "noData", "error": "西柚未返回可核对的筛选后关键词总数。"}, credits
    if not total or not isinstance(rows, list) or len(rows) != 1 or not _has_position(rows[0], position):
        return {**output, "status": "failed", "error": "西柚关键词响应与所选位置或分页不一致。"}, credits
    return {**output, "status": "available", "count": total}, credits
