from datetime import date, datetime, timedelta, timezone
import math
import re

from .product_details import product_fields
from .xiyou import EnrichmentCancelled, REST_BLOCKED_REASONS, rest_error_reason


COUNTRIES = frozenset("US CA MX BR UK DE ES IT FR JP AU SA AE".split())
POSITIONS = ("or", "ac", "oor", "sp", "sb", "sbv", "sor")
ASIN = re.compile(r"[A-Z0-9]{10}")
BATCH_SIZE = 100
MAX_ASINS = 10_000
AMAZON_NODE = re.compile(r"[1-9][0-9]{0,19}")
BOUNDS = {
    "priceMin": (0, None, False),
    "priceMax": (0, None, False),
    "starsMin": (0, 5, False),
    "starsMax": (0, 5, False),
    "ratingsMin": (0, None, True),
    "ratingsMax": (0, None, True),
    "salesMin": (0, None, True),
    "salesMax": (0, None, True),
    "bsrMin": (1, None, True),
    "bsrMax": (1, None, True),
    "organicMin": (0, None, True),
    "organicMax": (0, None, True),
    "priorOrganicMin": (0, None, True),
    "priorOrganicMax": (0, None, True),
    "organicRatioMin": (0, 1, False),
    "marketOrganicRatioMin": (0, 1, False),
}
INTERVALS = (
    ("priceMin", "priceMax"),
    ("starsMin", "starsMax"),
    ("ratingsMin", "ratingsMax"),
    ("salesMin", "salesMax"),
    ("bsrMin", "bsrMax"),
    ("organicMin", "organicMax"),
    ("priorOrganicMin", "priorOrganicMax"),
)


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def amazon_category_ids(values):
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(str(value) for value in values
                              if isinstance(value, (str, int)) and AMAZON_NODE.fullmatch(str(value))))


def validate_screen_request(request, *, allow_empty_asins=False):
    if not isinstance(request, dict):
        raise ValueError("筛选请求应为 JSON 对象。")
    country = str(request.get("country", "")).strip().upper()
    if country not in COUNTRIES:
        raise ValueError("请选择西柚支持的亚马逊站点。")
    raw_asins = request.get("asins", [] if allow_empty_asins else None)
    if (not isinstance(raw_asins, list) or len(raw_asins) > MAX_ASINS or
            not raw_asins and not allow_empty_asins):
        raise ValueError(f"请传入 1 至 {MAX_ASINS:,} 个 ASIN。")
    asins = []
    seen = set()
    for index, item in enumerate(raw_asins, start=1):
        asin = item.strip().upper() if isinstance(item, str) else ""
        if ASIN.fullmatch(asin) is None:
            raise ValueError(f"第 {index} 个 ASIN 应为 10 位英文字母或数字。")
        if asin not in seen:
            seen.add(asin)
            asins.append(asin)

    raw_filters = request.get("filters", {})
    details = request.get("details", {})
    if not isinstance(raw_filters, dict) or not isinstance(details, dict):
        raise ValueError("筛选条件和明细选项应为 JSON 对象。")
    for name in raw_filters:
        if name not in BOUNDS and name != "periodMode":
            raise ValueError("存在无法识别的筛选条件。")
    filters = {}
    for name, (minimum, maximum, integer_required) in BOUNDS.items():
        value = raw_filters.get(name)
        if isinstance(value, str):
            value = value.strip()
        if value is None or value == "":
            filters[name] = None
            continue
        if name in ("organicRatioMin", "marketOrganicRatioMin") and isinstance(value, str) and value.endswith("%"):
            percentage = _number(value[:-1])
            value = percentage / 100 if percentage is not None else None
        number = _number(value)
        if (number is None or number < minimum or
                maximum is not None and number > maximum or
                integer_required and not isinstance(number, int)):
            raise ValueError(f"筛选条件 {name} 超出允许范围或数字格式有误。")
        filters[name] = number

    for minimum, maximum in INTERVALS:
        lower, upper = filters[minimum], filters[maximum]
        if lower is not None and upper is not None and lower > upper:
            raise ValueError(f"筛选条件 {minimum} 不能大于 {maximum}。")
    filters["periodMode"] = raw_filters.get("periodMode") or "both"
    if filters["periodMode"] not in ("both", "either"):
        raise ValueError("时间窗口组合必须为 both 或 either。")
    if country in {"AU", "SA", "AE"} and any(
        filters[name] is not None for name in ("bsrMin", "bsrMax")
    ):
        raise ValueError("西柚的 BSR 历史接口暂不支持所选站点。")
    source_details = details.get("trafficSources", False)
    if not isinstance(source_details, bool):
        raise ValueError("分来源流量明细选项应为布尔值。")
    return {"country": country, "asins": asins, "filters": filters,
            "details": {"trafficSources": source_details}}


class _Stopped(Exception):
    pass


class _InvalidTrendsRange(Exception):
    pass


class _ProviderIssue(str):
    def __new__(cls, message, outcome="failed"):
        issue = super().__new__(cls, message)
        issue.outcome = outcome
        return issue


def _read(client, endpoint, payload):
    try:
        result = client.call(endpoint, payload)
    except EnrichmentCancelled:
        raise
    except Exception:
        raise _Stopped("连接西柚接口失败，已暂停后续查询。") from None
    if not isinstance(result, dict):
        raise _Stopped("西柚客户端未返回可识别结果，已暂停后续查询。")
    status = result.get("status")
    data = result.get("data")
    reason = rest_error_reason(result)
    if status in (401, 402, 403) or reason in REST_BLOCKED_REASONS:
        raise _Stopped(f"西柚凭证或额度受限（HTTP {status}），已暂停后续查询。")
    if reason == "EnrichmentUnconfirmed":
        return {}, _ProviderIssue("中断前已发出的请求结果和计费待核对。", "unconfirmed")
    if result.get("ok") and isinstance(data, dict):
        envelope = data.get("data")
        if isinstance(envelope, dict) and not any(
            name in data for name in ("entities", "trends", "categoryTree")
        ):
            data = envelope
        return data, None
    if endpoint == "asin-traffic-daily" and status == 400 and reason == "InvalidTrendsRange":
        raise _InvalidTrendsRange
    if status == 429 or reason == "RateLimitExceeded":
        retry_after = _number(result.get("retryAfter"))
        wait_message = f"请在 {retry_after} 秒后重试。" if retry_after and retry_after > 0 else "请稍后重试。"
        raise _Stopped("西柚请求达到频率限制，已暂停后续查询。" + wait_message)
    if status in (502, 503, 504) and data is None:
        raise _Stopped(f"西柚连接暂不可用（HTTP {status}），已暂停后续查询。")
    message = f"西柚接口未返回数据（HTTP {status}）" if status else "西柚接口未返回数据"
    return {}, _ProviderIssue(message, "noData" if result.get("ok") else "failed")


def _entity_map(payload, country):
    return {
        str(item["asin"]).upper(): item
        for item in payload.get("entities") or []
        if isinstance(item, dict) and item.get("asin") and
        item.get("country", country) == country
    }


def _in_range(value, lower=None, upper=None):
    if lower is None and upper is None:
        return True
    if value is None:
        return None
    return (lower is None or value >= lower) and (upper is None or value <= upper)


def _combine(conditions, mode="both"):
    decisive = mode == "either"
    if decisive in conditions:
        return decisive
    return None if None in conditions else not decisive


def _info(row, entity, filters):
    row.update(title=entity.get("title"), price=_number(entity.get("price")),
               currency=entity.get("currency"), stars=_number(entity.get("stars")),
               ratings=_number(entity.get("ratings")), imageUrl=entity.get("smallPicUrl"),
               amazonUrl=entity.get("amazonUrl"))
    return _combine([
        _in_range(row["price"], filters["priceMin"], filters["priceMax"]),
        _in_range(row["stars"], filters["starsMin"], filters["starsMax"]),
        _in_range(row["ratings"], filters["ratingsMin"], filters["ratingsMax"]),
    ])


def _orders(row, entity, filters):
    row["sales"] = _number(entity.get("orders"))
    return _in_range(row["sales"], filters["salesMin"], filters["salesMax"])


def apply_traffic_snapshot(row, entity):
    fields = {
        "organicScore": ("organicTraffic", "organicTrafficScore"),
        "priorOrganicScore": ("previous7DaysOrganicTraffic", "lastWeeklyOrganicTraffic"),
        "advertising": ("advertisingTraffic", "advertisingTrafficScore"),
        "priorAdvertising": ("previous7DaysAdvertisingTraffic", "lastWeeklyAdvertisingTraffic"),
        "total": ("totalTraffic", "totalTrafficScore"),
        "priorTotal": ("previous7DaysTotalTraffic", "lastWeeklyTotalTraffic"),
        "organicRatio": ("organicTrafficRatio",),
        "organicKeywords": ("organicSearchTermCount",),
        "adKeywords": ("advertisingSearchTermCount",),
    }
    for name, alternatives in fields.items():
        row[name] = _number(next((entity[key] for key in alternatives if key in entity), None))
    if row["organicRatio"] is None and row["total"] and row["organicScore"] is not None:
        row["organicRatio"] = row["organicScore"] / row["total"]
    row["priorOrganicRatio"] = (
        row["priorOrganicScore"] / row["priorTotal"]
        if row["priorTotal"] and row["priorOrganicScore"] is not None else None
    )


def _traffic(row, entity, filters):
    apply_traffic_snapshot(row, entity)
    current_keys = ("organicMin", "organicMax")
    prior_keys = ("priorOrganicMin", "priorOrganicMax")
    checks = []
    if any(filters[name] is not None for name in current_keys):
        checks.append(_in_range(row["organicScore"], filters["organicMin"], filters["organicMax"]))
    if any(filters[name] is not None for name in prior_keys):
        checks.append(_in_range(row["priorOrganicScore"],
                                filters["priorOrganicMin"], filters["priorOrganicMax"]))
    if checks:
        score_decision = _combine(checks, filters["periodMode"])
    else:
        score_decision = True if any(row[key] is not None for key in ("organicScore", "priorOrganicScore")) else None
    return _combine([score_decision, _in_range(row["organicRatio"], filters["organicRatioMin"])])


def _bsr_observation_days(payload, root):
    categories, values = payload.get("categoryTree"), payload.get("trends")
    if not isinstance(categories, list) or not isinstance(values, list):
        return
    labels = {
        str(category["categoryId"]): category.get("name")
        for category in categories if isinstance(category, dict) and category.get("root") is root
        and category.get("categoryId") is not None
    }
    trends = [trend for trend in values if isinstance(trend, dict) and isinstance(trend.get("values"), list)]
    for trend in sorted(trends, key=lambda row: str(row.get("date", "")), reverse=True):
        observations = []
        for rank_row in trend["values"]:
            if not isinstance(rank_row, dict):
                continue
            category = str(rank_row.get("categoryId"))
            rank = _number(rank_row.get("rank"))
            if category in labels and isinstance(rank, int) and rank > 0:
                observations.append((category, labels[category], rank))
        if observations:
            yield trend.get("date"), observations


def _latest_bsr(payload):
    for observed, observations in _bsr_observation_days(payload, True):
        if len({rank for _, _, rank in observations}) > 1:
            break
        _, category, rank = observations[0]
        return rank, category, observed
    return None, None, None


def bsr_fields(payload, preferred_category_id=None):
    """Extract both ranking scopes from a single, recognizable BSR response."""
    if not (isinstance(payload.get("categoryTree"), list) and isinstance(payload.get("trends"), list)):
        return {}
    primary, category, observed = _latest_bsr(payload)
    fields = {"smallBsrRanks": []}
    if primary is not None:
        fields.update(bsr=primary, bsrCategory=category, bsrDate=observed)

    for observed, observations in _bsr_observation_days(payload, False):
        ranks = {}
        conflicts = set()
        for category_id, label, rank in observations:
            ranking = {"categoryId": category_id, "category": label, "rank": rank, "date": observed}
            if category_id in ranks and ranks[category_id]["rank"] != rank:
                conflicts.add(category_id)
            ranks.setdefault(category_id, ranking)
        small = [ranking for category_id, ranking in ranks.items() if category_id not in conflicts]
        if not small:
            continue
        display = next((ranking for ranking in small if ranking["categoryId"] == preferred_category_id), small[0])
        fields.update(smallBsr=display["rank"], smallBsrCategory=display["category"],
                      smallBsrCategoryId=display["categoryId"], smallBsrDate=display["date"], smallBsrRanks=small)
        break
    return fields


def _traffic_details(row, payload):
    days = {}
    for trend in payload.get("trends") or []:
        if not isinstance(trend, dict):
            continue
        try:
            day = date.fromisoformat(trend.get("date", ""))
        except (TypeError, ValueError):
            continue
        traffic = trend.get("summaryTraffic") or {}
        positions = trend.get("positionTraffic") or {}
        scores = [_number(traffic.get(name)) for name in ("organic", "advertising")]
        if None not in scores and day not in days:
            days[day] = scores, positions
    expected = ((row["organicScore"], row["advertising"]),
                (row["priorOrganicScore"], row["priorAdvertising"]))
    matches = []
    for end in sorted(days, reverse=True):
        blocks = tuple([end - timedelta(days=offset + i) for i in range(7)] for offset in (0, 7))
        if any(day not in days for block in blocks for day in block):
            continue
        actual = tuple(tuple(sum(days[day][0][i] for day in block) for i in (0, 1))
                       for block in blocks)
        if actual != expected:
            continue
        windows = {}
        result = {}
        for name, block in zip(("recent", "prior"), blocks):
            windows[name] = {"startDate": block[-1].isoformat(), "endDate": block[0].isoformat()}
            scores = {position: [_number(days[day][1].get(position)) for day in block]
                      for position in POSITIONS}
            result[name] = {position: sum(values) if None not in values else None
                            for position, values in scores.items()}
        matches.append((windows, result))
    return matches[0] if len(matches) == 1 else (None, None)


def _read_daily_positions(client, country, asin, end):
    for lag in range(3):
        candidate_end = end - timedelta(days=lag)
        try:
            data, error = _read(client, "asin-traffic-daily", {
                "asin": asin, "country": country,
                "startDate": (candidate_end - timedelta(days=16)).isoformat(),
                "endDate": candidate_end.isoformat(),
            })
        except _InvalidTrendsRange:
            continue
        return data, error, candidate_end if error is None else end
    return {}, _ProviderIssue("西柚仍未接受日趋势日期范围（InvalidTrendsRange）。"), end


def _discovery_fields(entity):
    fields = {key: entity[key] for key in ("title", "imageUrl", "currency")
              if isinstance(entity.get(key), str) and entity[key]}
    fields.update(product_fields(entity))
    for key in ("price", "priceMin", "priceMax", "stars", "ratings", "marketOrganicRatio"):
        value = _number(entity.get(key))
        if value is not None:
            fields[key] = value
    market_sales = _number(entity.get("marketSales", entity.get("sales")))
    if market_sales is not None:
        fields["marketSales"] = market_sales
    url = entity.get("amazonUrl") or entity.get("url")
    if isinstance(url, str) and url:
        fields.update(amazonUrl=url, url=url)
    return fields


AMAZON_SCOPE_CHECKPOINT = "amazonScope"
AMAZON_SCOPE_STAGE = "亚马逊前台类目核验"
AMAZON_SCOPE_PAUSED = "亚马逊前台类目核验暂不可用，已暂停后续查询。"
SCREEN_OUTCOMES = ("matched", "rejected", "unavailable")


def _read_amazon_category(verify_category, country, asin):
    from .discovery import DiscoveryError

    if verify_category is None:
        return [], None
    try:
        return amazon_category_ids(verify_category(country, asin)), None
    except DiscoveryError as error:
        if error.status in (401, 402, 403, 408, 429) or error.status >= 500 or error.reason in (
            "APICredentialNotFound", "APICredentialUnavailable", "CreditAccountNotFound",
            "CreditAccountUnavailable", "CreditBalanceInsufficient", "RateLimitExceeded",
        ):
            raise _Stopped(f"{AMAZON_SCOPE_PAUSED}{error}") from None
        outcome = "unconfirmed" if error.reason == "EnrichmentUnconfirmed" else "failed"
        return [], _ProviderIssue(str(error), outcome)


def _resolve_amazon_scope(row, node_id, verify_category, known_ids=None):
    ids = amazon_category_ids(known_ids)
    error = None
    if not ids:
        ids, error = _read_amazon_category(verify_category, row["country"], row["asin"])
    if node_id in ids:
        row.update(amazonCategoryIds=ids, amazonScopeStatus="verified")
        return "matched", None
    if ids:
        row.update(amazonCategoryIds=ids, amazonScopeStatus="outside")
        return "rejected", "商品的亚马逊前台类目路径不包含所选类目"
    row["amazonScopeStatus"] = "unknown"
    return "unavailable", error or "缺少可核验的亚马逊前台类目路径"


def _scope_counts(rows, node_id):
    scope = {"nodeId": node_id, "verified": 0, "outside": 0, "unknown": 0, "checked": 0}
    for row in rows:
        status = row.get("amazonScopeStatus")
        if status in ("verified", "outside", "unknown"):
            scope[status] += 1
        if status == "verified" and row["status"] in ("matched", "rejected"):
            scope["checked"] += 1
    return scope


def _screen_summary(results, total, stopped=False):
    checked = sum(results.values())
    return {**results, "checked": checked, "total": total, "notChecked": total - checked, "stopped": stopped}


def _scope_checkpoint(results, scope, total):
    return {"summary": _screen_summary(results, total), "amazonScope": dict(scope),
            "stage": AMAZON_SCOPE_STAGE, "resumeStage": AMAZON_SCOPE_CHECKPOINT}


def amazon_scope_resume_indices(payload, data, node_id):
    """Identify safe class-check continuation points, including legacy rate-limit records."""
    if (not isinstance(payload, dict) or payload.get("screenMode") != "preliminary" or
            not isinstance(data, dict) or not isinstance(data.get("amazonScope"), dict) or
            data["amazonScope"].get("nodeId") != node_id or not node_id):
        return None
    category = payload.get("amazonCategory")
    if not isinstance(category, dict) or category.get("id") != node_id:
        return None
    checkpoint = data.get("resumeStage") == AMAZON_SCOPE_CHECKPOINT
    if not checkpoint and not any(
        isinstance(note, str) and note.startswith(AMAZON_SCOPE_PAUSED) and
        ("request rate limit exceeded" in note.lower() or "ratelimitexceeded" in note.lower() or "429" in note)
        for note in data.get("notices") or []
    ):
        return None
    rows, asins = data.get("rows"), payload.get("asins")
    if (not isinstance(rows, list) or not isinstance(asins, list) or len(rows) != len(asins) or
            not all(isinstance(asin, str) and ASIN.fullmatch(asin) for asin in asins) or
            set(asins) != {row["asin"] for row in rows if isinstance(row, dict) and isinstance(row.get("asin"), str)} or
            len(set(asins)) != len(rows)):
        return None
    previous_statuses = {"notChecked", "pending", *SCREEN_OUTCOMES}
    if any(row.get("country") != payload.get("country") or row.get("status") not in previous_statuses for row in rows):
        return None
    pending = [index for index, row in enumerate(rows)
               if row["status"] in ("notChecked", "pending") and row.get("matched") is False and
               not row.get("amazonScopeStatus")]
    if len(pending) != sum(row["status"] not in SCREEN_OUTCOMES for row in rows):
        return None
    return pending if checkpoint or pending else None


def resume_amazon_scope(payload, prior_response, verify_category, progress):
    node_id = payload["amazonCategory"]["id"]
    pending = amazon_scope_resume_indices(payload, prior_response, node_id)
    if pending is None:
        raise ValueError("该运行没有可从原记录继续的类目核验。")
    rows = [dict(row) for row in prior_response["rows"]]
    scope = _scope_counts(rows, node_id)
    results = {status: sum(row["status"] == status for row in rows) for status in SCREEN_OUTCOMES}
    notices = [note for note in prior_response.get("notices") or []
               if not (isinstance(note, str) and note.startswith(AMAZON_SCOPE_PAUSED))]
    stopped = False
    try:
        for index in pending:
            row = rows[index]
            status, reason = _resolve_amazon_scope(row, node_id, verify_category, row.get("amazonCategoryIds"))
            row.update(status=status, matched=status == "matched", reason=reason)
            results[status] += 1
            scope[row["amazonScopeStatus"]] += 1
            if row["amazonScopeStatus"] == "verified":
                scope["checked"] += 1
            if progress is not None:
                progress({**_scope_checkpoint(results, scope, len(rows)), "row": row}, index)
    except _Stopped as error:
        stopped = True
        notices.append(str(error))
        for index in pending:
            if rows[index]["status"] == "pending":
                rows[index].update(status="notChecked", reason="任务停止，尚未完成筛选")

    result = {**prior_response, "rows": rows,
              "summary": _screen_summary(results, len(rows), stopped), "amazonScope": scope, "notices": notices}
    result.pop("stage", None)
    if stopped:
        result["resumeStage"] = AMAZON_SCOPE_CHECKPOINT
    else:
        result.pop("resumeStage", None)
    return result


def screen_candidates(client, request, progress, *, discovered=None, amazon_category=None, verify_category=None,
                      preliminary=False, scope_progress=None):
    is_discovery = discovered is not None
    request = validate_screen_request(request, allow_empty_asins=is_discovery)
    country, asins, filters = (request[key] for key in ("country", "asins", "filters"))
    if preliminary and (not is_discovery or filters["marketOrganicRatioMin"] is None):
        raise ValueError("初筛需要西柚候选商品和近 30 天自然流量得分占比门槛。")
    node_id = None
    if amazon_category is not None:
        category_ids = amazon_category_ids([amazon_category.get("id")]) if isinstance(amazon_category, dict) else []
        if not category_ids:
            raise ValueError("亚马逊前台类目 ID 无效。")
        node_id = category_ids[0]
    early_bsr = is_discovery or node_id is not None
    rows = [{"asin": asin, "country": country, "status": "pending", "matched": False}
            for asin in asins]
    if is_discovery:
        for row in rows:
            entity = discovered.get(row["asin"])
            if isinstance(entity, dict):
                row.update(_discovery_fields(entity))
            if preliminary:
                row["preliminary"] = True
    results = dict.fromkeys(SCREEN_OUTCOMES, 0)
    notices = []
    confirmed_windows = []

    def finish(row, status, reason=None):
        row.update(status=status, matched=status == "matched", reason=reason)
        results[status] += 1

    def emit(stage):
        if progress is not None:
            progress(sum(results.values()), results["matched"], {"stage": stage})

    def batch(rows_to_check, endpoint, payload_factory, apply, data_name, *, finalize=False):
        kept = []
        for offset in range(0, len(rows_to_check), BATCH_SIZE):
            group = rows_to_check[offset:offset + BATCH_SIZE]
            data, error = _read(client, endpoint, payload_factory(group))
            entities = _entity_map(data, country)
            for row in group:
                entity = entities.get(row["asin"])
                if entity is None:
                    finish(row, "unavailable", error or f"缺少{data_name}")
                    continue
                decision = apply(row, entity, filters)
                if decision is None:
                    finish(row, "unavailable", f"缺少筛选所需的{data_name}")
                elif not decision:
                    finish(row, "rejected", f"{data_name}未达到设定条件")
                else:
                    if finalize:
                        finish(row, "matched")
                    kept.append(row)
            emit(data_name)
        return kept

    def entities_payload(group):
        return {"entities": [{"asin": row["asin"], "country": country} for row in group]}

    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    check_bsr = any(filters[name] is not None for name in ("bsrMin", "bsrMax"))

    def apply_bsr(rows_to_check, *, finalize=False):
        if not check_bsr:
            if finalize:
                for row in rows_to_check:
                    finish(row, "matched")
            return rows_to_check
        kept = []
        for row in rows_to_check:
            data, error = _read(client, "asin-bsr-daily", {
                "asin": row["asin"], "country": country,
                "startDate": (end - timedelta(days=9)).isoformat(), "endDate": end.isoformat(),
            })
            values = bsr_fields(data, node_id)
            rank = values.get("bsr")
            row.update({"bsr": None, "bsrCategory": None, "bsrDate": None, **values})
            decision = _in_range(rank, filters["bsrMin"], filters["bsrMax"])
            if decision is None:
                finish(row, "unavailable", error or "缺少可明确识别的大类 BSR")
            elif not decision:
                finish(row, "rejected", "大类 BSR 未达到设定条件")
            else:
                if finalize:
                    finish(row, "matched")
                kept.append(row)
            emit("大类 BSR")
        return kept

    def apply_amazon_scope(rows_to_check, *, finalize=False):
        kept = []
        checkpoint = finalize and scope_progress is not None
        if checkpoint:
            scope = _scope_counts(rows, node_id)
            row_indexes = {row["asin"]: index for index, row in enumerate(rows)}
            for row in rows_to_check:
                found = discovered.get(row["asin"]) if is_discovery else None
                ids = amazon_category_ids(found.get("amazonCategoryIds")) if isinstance(found, dict) else []
                if ids:
                    row["amazonCategoryIds"] = ids
            scope_progress({**_scope_checkpoint(results, scope, len(rows)), "rows": rows}, None)
        for row in rows_to_check:
            found = discovered.get(row["asin"]) if is_discovery else None
            ids = found.get("amazonCategoryIds") if isinstance(found, dict) else None
            status, reason = _resolve_amazon_scope(row, node_id, verify_category, ids)
            if status == "matched":
                if finalize:
                    finish(row, status)
                kept.append(row)
            else:
                finish(row, status, reason)
            if checkpoint:
                scope[row["amazonScopeStatus"]] += 1
                if status == "matched":
                    scope["checked"] += 1
                scope_progress({**_scope_checkpoint(results, scope, len(rows)), "row": row}, row_indexes[row["asin"]])
            else:
                emit(AMAZON_SCOPE_STAGE)
        return kept

    stopped = False
    reached_scope = False
    try:
        kept = rows
        if preliminary:
            ratio_min = filters["marketOrganicRatioMin"]
            kept = []
            for row in rows:
                ratio = row.get("marketOrganicRatio")
                if ratio is not None and ratio < ratio_min and not math.isclose(
                    ratio, ratio_min, rel_tol=0, abs_tol=1e-9,
                ):
                    finish(row, "rejected", "近 30 天自然流量得分占比未达到设定条件")
                else:
                    kept.append(row)
        if any(filters[name] is not None for name in ("salesMin", "salesMax")):
            kept = batch(kept, "asin-orders",
                         lambda group: {"asins": [row["asin"] for row in group], "country": country},
                         _orders, "近 30 天订单量")
        if not is_discovery and any(filters[name] is not None for name in (
            "priceMin", "priceMax", "starsMin", "starsMax", "ratingsMin", "ratingsMax",
        )):
            kept = batch(kept, "asin-info", entities_payload, _info, "商品基础信息")
        if early_bsr:
            kept = apply_bsr(kept)
        if node_id is not None:
            reached_scope = True
            kept = apply_amazon_scope(kept, finalize=preliminary)
        if preliminary:
            if node_id is None:
                for row in kept:
                    finish(row, "matched")
            if not (reached_scope and scope_progress is not None):
                emit("商品初筛")
        else:
            kept = batch(kept, "asin-traffic", entities_payload, _traffic, "两期流量数据", finalize=early_bsr)
            if not early_bsr:
                kept = apply_bsr(kept, finalize=True)
            emit("候选筛选")

        if not preliminary and request["details"]["trafficSources"]:
            detail_end = end
            for row in kept:
                if not row["matched"]:
                    continue
                data, error, detail_end = _read_daily_positions(client, country, row["asin"], detail_end)
                windows, sources = _traffic_details(row, data)
                if windows is None:
                    row["detailsNotice"] = error or "日趋势尚无法唯一对齐两段流量快照的日期。"
                else:
                    row.update(windows=windows, trafficSources=sources)
                    confirmed_windows.append(windows)
                emit("分来源流量")
    except _Stopped as error:
        stopped = True
        notices.append(str(error))
        for row in rows:
            if row["status"] == "pending":
                row.update(status="notChecked", reason="任务停止，尚未完成筛选")

    result = {
        "rows": rows, "summary": _screen_summary(results, len(rows), stopped),
        "notices": notices,
    }
    if node_id is not None:
        result["amazonScope"] = _scope_counts(rows, node_id)
    if preliminary and reached_scope and stopped:
        result["resumeStage"] = AMAZON_SCOPE_CHECKPOINT
    if confirmed_windows and all(windows == confirmed_windows[0] for windows in confirmed_windows):
        result["windows"] = confirmed_windows[0]
    return result
