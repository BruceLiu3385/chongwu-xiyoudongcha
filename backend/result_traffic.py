import json
import re
from contextlib import nullcontext
from datetime import datetime, timezone
from uuid import uuid4

from .batches import selection_matches, transaction
from .discovery import ASIN_PRODUCT_INFO_LIMIT, MARKETPLACES
from .enrichment import EnrichmentConflict, EnrichmentUnavailable
from .enrichment_recovery import rate_wait, remaining_wait
from .product_details import FIELDS as PRODUCT_FIELDS, product_fields, product_info, read_product_info, seller_evidence
from .result_traffic_provider import read_keyword_position, read_scores
from .screening import COUNTRIES
from .storage import json_value, public_run
from .xiyou import check_enrichment_cancelled


KIND = "result-flow"
POSITIONS = ("or", "ac", "sp", "sb", "sbv")
FIELDS = ("scores", "keywordCounts", "productInfo")
PROGRESS_OUTCOMES = ("available", "noData", "partial", "failed", "unconfirmed", "unknown")
RECENT_RESULTS_LIMIT = 8
FINISHED_LOOKUPS = {"available", "noData", "unconfirmed"}
MAX_ITEMS = 100


def ensure_result_traffic_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_result_traffic (
            country CHAR(2) NOT NULL,
            asin CHAR(10) NOT NULL,
            details_json JSON NOT NULL,
            PRIMARY KEY (country, asin)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)


def request_items(items):
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError(f"请勾选 1 至 {MAX_ITEMS} 个结果集商品。")
    return dict.fromkeys(item_pair(item) for item in items)


def validate_options(options):
    if (not isinstance(options, dict) or options.keys() - set(FIELDS)
            or any(type(value) is not bool for value in options.values()) or not any(options.values())):
        raise ValueError("请勾选要补查的项目。")


def item_pair(item):
    country, asin = (item.get("country"), item.get("asin")) if isinstance(item, dict) else (None, None)
    if (not isinstance(country, str) or country not in COUNTRIES
            or not isinstance(asin, str) or re.fullmatch(r"[A-Z0-9]{10}", asin) is None):
        raise ValueError("请使用有效的站点与 ASIN。")
    return country, asin


def _settled(payload):
    return (payload or {}).get("status") in FINISHED_LOOKUPS


def _known_seller(seller):
    return bool(seller and (seller.get("name") or seller.get("status") == "noData"))


def _inflight_outcome():
    return {"status": "unconfirmed", "error": "中断前的西柚请求结果和计费待核对。"}


def _item_lookups(item):
    lookups = [("keywordCounts", code) for code in item["positions"]]
    if item["scores"]:
        lookups.insert(0, ("scores", None))
    if item.get("productInfo"):
        lookups.append(("productInfo", None))
    return lookups


def _field_totals(items):
    return {"scores": sum(bool(item["scores"]) for item in items),
            "keywordCounts": sum(len(item["positions"]) for item in items),
            "productInfo": sum(bool(item.get("productInfo")) for item in items)}


def _field_outcomes(progress, items, completed):
    if "fieldOutcomes" in progress:
        return progress["fieldOutcomes"]
    # Older jobs know which units were processed but only saved combined outcomes.
    totals = _field_totals(items[:completed])
    if completed < len(items):
        unfinished = sum(progress.get("counts", {}).values()) - sum(totals.values())
        for field, _ in _item_lookups(items[completed])[:max(0, unfinished)]:
            totals[field] += 1
    return {field: {"unknown": count} for field, count in totals.items() if count}


def _record_outcome(progress, current, data):
    status = data["status"]
    counts = progress.setdefault("counts", {})
    counts[status] = counts.get(status, 0) + 1
    statuses = progress["fieldOutcomes"].setdefault(current["field"], {})
    statuses[status] = statuses.get(status, 0) + 1
    entry = {key: current[key] for key in ("country", "asin", "field", "position") if key in current}
    entry.update(status=status, at=datetime.now(timezone.utc).isoformat())
    if data.get("count") is not None:
        entry["count"] = data["count"]
    progress["recent"] = [*progress.get("recent", [])[-(RECENT_RESULTS_LIMIT - 1):], entry]


def result_job_progress(run):
    payload = run["request"] or {}
    items = payload.get("items", [])
    data = run["data"] or {}
    outcomes = _field_outcomes(data, items, run["completed"] or 0)
    totals = payload.get("fieldTotals") or _field_totals(items)
    fields = {}
    for field, total in totals.items():
        if total:
            counts = {status: outcomes.get(field, {}).get(status, 0) for status in PROGRESS_OUTCOMES}
            processed = sum(counts.values())
            fields[field] = {**counts, "total": total, "processed": processed, "pending": total - processed}
    active = run["status"] in {"queued", "running"}
    current = data.get("current") if run["status"] == "running" else None
    if current:
        current = dict(current)
        current.setdefault("index", (run["completed"] or 0) + 1)
        if group := current.pop("asins", None):
            current["groupSize"] = len(group)
    return {"fields": fields, "recent": data.get("recent", []), "counts": data.get("counts", {}),
            "current": current, "createdAt": run.get("createdAt"), "updatedAt": run.get("updatedAt"),
            "startedAt": data.get("startedAt"),
            "endedAt": None if active else data.get("endedAt") or run.get("updatedAt")}


def _keyword_summary(outcomes):
    keyword_outcomes = list(outcomes.values())
    complete = len(outcomes) == len(POSITIONS)
    available = [row for row in keyword_outcomes if row["status"] == "available"]
    if available:
        status = ("available" if complete and all(row["status"] in {"available", "noData"}
                                                  for row in keyword_outcomes) else "partial")
    elif any(row["status"] == "unconfirmed" for row in keyword_outcomes):
        status = "unconfirmed"
    elif any(row["status"] == "failed" for row in keyword_outcomes):
        status = "failed"
    else:
        status = "noData" if complete else "partial"
    dates = {(row.get("startDate"), row.get("endDate")) for row in available}
    query_times = [row["queriedAt"] for row in keyword_outcomes if row.get("queriedAt")]
    query_days = {row["queriedAt"][:10] for row in available if row.get("queriedAt")}
    result = {"status": status, "period": "last7days",
              "positions": {key: (outcomes.get(key) or {}).get("count") for key in POSITIONS},
              "outcomes": outcomes}
    if query_times:
        result["queriedAt"] = max(query_times)
    if len(dates) == 1:
        start, end = next(iter(dates))
        if start and end:
            result.update(startDate=start, endDate=end)
    if len(dates) > 1 or ((None, None) in dates and len(query_days) > 1):
        result["mixedPeriods"] = True
    return result


class ResultTraffic:
    def __init__(self, database):
        self.database = database

    def create(self, batch_id, items, options, *, rest_available, mcp_available, ready=True, filtered=None):
        validate_options(options)
        pairs = request_items(items) if filtered is None else None
        run_id = uuid4().hex
        now = datetime.now(timezone.utc).isoformat()
        with transaction(self.database) as cursor:
            cursor.execute("""
                SELECT id FROM workbench_runs WHERE kind = %s AND status IN ('queued', 'running') LIMIT 1 FOR UPDATE
            """, (KIND,))
            if cursor.fetchone():
                raise EnrichmentConflict("结果集已有补查正在进行，请等待完成。")
            if filtered is None:
                rows = self._selected_rows(cursor, batch_id, pairs)
            else:
                query, duplicates, filters = filtered
                rows = (record for record, _ in selection_matches(cursor, query, batch_id, duplicates, filters))
            planned = []
            matched = 0
            for row in rows:
                matched += 1
                details = json.loads(row["details_json"] or "{}")
                score = details.get("scores") or {}
                scores = options.get("scores") and not (_settled(score) or score.get("status") == "partial")
                outcomes = (details.get("keywordCounts") or {}).get("outcomes", {})
                positions = [key for key in POSITIONS if options.get("keywordCounts") and not _settled(outcomes.get(key))]
                snapshot = json.loads(row["snapshot_json"])
                previous_info = details.get("productInfo") or {}
                known_product = product_info(snapshot, details)
                need_product = (options.get("productInfo") and not _settled(previous_info)
                                and previous_info.get("status") != "partial"
                                and known_product.get("status") != "available")
                if not scores and not positions and not need_product:
                    continue
                job = {"country": row["country"], "asin": row["asin"], "scores": bool(scores),
                       "positions": positions, "productInfo": bool(need_product)}
                if need_product:
                    job["productBaseline"] = product_fields(known_product)
                if scores:
                    fields = ("windows", "enrichment", "organicScore", "advertising",
                              "priorOrganicScore", "priorAdvertising", "trafficDateRange")
                    job["snapshot"] = {key: snapshot[key] for key in fields if key in snapshot}
                    job["snapshot"]["requestedAt"] = now
                planned.append(job)
            summary = {}
            if filtered is not None:
                summary = {"scope": "filtered", "matchedCount": matched, "skippedCount": matched - len(planned)}
            if not planned:
                return None, summary
            if not ready:
                raise EnrichmentConflict("任务队列已满，请等待已有任务完成。")
            if any(job["scores"] for job in planned) and not rest_available:
                raise EnrichmentUnavailable("补查分位置得分需要配置西柚 API Key。")
            if any(job["positions"] for job in planned) and not mcp_available:
                raise EnrichmentUnavailable("补查分位置词量需要配置西柚 MCP Token。")
            has_product = any(job["productInfo"] for job in planned)
            if has_product and not mcp_available:
                raise EnrichmentUnavailable("补查商品资料需要配置西柚 MCP Token。")
            has_traffic = any(job["scores"] or job["positions"] for job in planned)
            label = "商品资料与流量" if has_product and has_traffic else "商品资料" if has_product else "流量"
            title = f"结果集{label}补查 · {len(planned)} 个 ASIN"
            payload = {"batchId": batch_id, "items": planned, "options": options,
                       "fieldTotals": _field_totals(planned), **summary}
            cursor.execute("""
                INSERT INTO workbench_runs (id, kind, title, status, items, completed, credits, request_json)
                VALUES (%s, %s, %s, 'queued', %s, 0, 0, %s)
            """, (run_id, KIND, title, len(planned), json_value(payload)))
            cursor.execute("INSERT INTO workbench_enrichment_state (run_id) VALUES (%s)", (run_id,))
        return run_id, summary

    @staticmethod
    def _selected_rows(cursor, batch_id, pairs):
        placeholders = ",".join(["(%s,%s)"] * len(pairs))
        params = [batch_id, *(value for pair in pairs for value in pair)]
        cursor.execute(f"""
            SELECT s.country, s.asin, s.snapshot_json, t.details_json
            FROM workbench_batch_selections s
            LEFT JOIN workbench_result_traffic t ON t.country = s.country AND t.asin = s.asin
            WHERE s.batch_id = %s AND (s.country, s.asin) IN ({placeholders})
        """, params)
        rows = {(row["country"], row["asin"]): row for row in cursor.fetchall()}
        if len(rows) != len(pairs):
            raise LookupError("请选择当前批次结果集中的商品。")
        return (rows[pair] for pair in pairs)

    def save_seller(self, batch_id, payload):
        country, asin = item_pair(payload)
        seller = seller_evidence(payload, MARKETPLACES[country][1])
        with transaction(self.database) as cursor:
            cursor.execute("""
                SELECT id FROM workbench_batch_selections WHERE batch_id = %s AND country = %s AND asin = %s LIMIT 1
            """, (batch_id, country, asin))
            if cursor.fetchone() is None:
                raise LookupError("请选择当前批次结果集中的商品。")
            self._write(cursor, payload, "seller", seller, None)
        return seller

    def lookup_sellers(self, batch_id, items, provider):
        if not isinstance(items, list) or not 1 <= len(items) <= 20:
            raise ValueError("每次请选择 1 至 20 个同站点的结果集商品。")
        pairs = list(dict.fromkeys(map(item_pair, items)))
        country = pairs[0][0]
        if any(site != country for site, _ in pairs):
            raise ValueError("请选择同一个亚马逊站点的商品。")
        asins = [asin for _, asin in pairs]
        placeholders = ",".join(["%s"] * len(asins))
        with self.database.session() as cursor:
            cursor.execute(f"""
                SELECT s.asin, t.details_json FROM workbench_batch_selections s
                LEFT JOIN workbench_result_traffic t ON t.country = s.country AND t.asin = s.asin
                WHERE s.batch_id = %s AND s.country = %s AND s.asin IN ({placeholders})
            """, (batch_id, country, *asins))
            saved = {row["asin"]: json.loads(row["details_json"] or "{}").get("seller") for row in cursor.fetchall()}
        if len(saved) != len(asins):
            raise LookupError("请选择当前批次结果集中的商品。")
        pending = [asin for asin in asins if not _known_seller(saved[asin])]
        summary = {"updated": 0, "missing": 0, "alreadySaved": len(asins) - len(pending), "chargedUnits": 0}
        if not pending:
            return summary
        response = provider.lookup(country, pending)
        summary["chargedUnits"] = response["chargedUnits"]
        stamp = datetime.now(timezone.utc).isoformat()
        with transaction(self.database) as cursor:
            for asin in pending:
                record = response["sellers"].get(asin)
                evidence = record or {"status": "noData", "source": "sellersprite", "observedAt": stamp, "recordedAt": stamp}
                item = {"country": country, "asin": asin}
                if self._write(cursor, item, "seller", evidence, None, skip_known_seller=True):
                    summary["updated" if record else "missing"] += 1
                else:
                    summary["alreadySaved"] += 1
        return summary

    def latest(self, batch_id):
        with self.database.session() as cursor:
            cursor.execute("""
                SELECT * FROM workbench_runs WHERE kind = %s
                    AND JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.batchId')) = %s
                ORDER BY (status IN ('queued', 'running')) DESC, created_at DESC, id DESC LIMIT 1
            """, (KIND, batch_id))
            row = cursor.fetchone()
        return public_run(row) if row else None

    def recoverable(self, exclude):
        with transaction(self.database) as cursor:
            cursor.execute("""
                SELECT r.id, e.cancel_requested FROM workbench_runs r
                JOIN workbench_enrichment_state e ON e.run_id = r.id
                WHERE r.kind = %s AND r.status IN ('queued', 'running')
                ORDER BY r.created_at, r.id FOR UPDATE
            """, (KIND,))
            rows = [row for row in cursor.fetchall() if row["id"] not in exclude]
            queued = [row["id"] for row in rows if not row["cancel_requested"]]
            cancelled = [row["id"] for row in rows if row["cancel_requested"]]
            if queued:
                cursor.executemany("UPDATE workbench_runs SET status = 'queued' WHERE id = %s",
                                   [(run_id,) for run_id in queued])
                cursor.executemany("UPDATE workbench_enrichment_state SET recovered = TRUE WHERE run_id = %s",
                                   [(run_id,) for run_id in queued])
        for run_id in cancelled:
            self.finish_cancelled(run_id)
        return queued

    def finish_cancelled(self, run_id):
        with transaction(self.database) as cursor:
            cursor.execute("SELECT request_json, response_json, completed FROM workbench_runs WHERE id = %s FOR UPDATE",
                           (run_id,))
            row = cursor.fetchone()
            progress = json.loads(row["response_json"] or "{}")
            current = progress.pop("current", None)
            progress["endedAt"] = datetime.now(timezone.utc).isoformat()
            cursor.execute("""UPDATE workbench_enrichment_calls SET state = 'unconfirmed'
                              WHERE run_id = %s AND state = 'inflight'""", (run_id,))
            unconfirmed = cursor.rowcount
            if unconfirmed:
                cursor.execute("""
                    UPDATE workbench_enrichment_state SET billing_unknown = TRUE,
                    unconfirmed_calls = unconfirmed_calls + %s WHERE run_id = %s
                """, (unconfirmed, run_id))
                if current:
                    items = json.loads(row["request_json"]).get("items", [])
                    progress["fieldOutcomes"] = _field_outcomes(progress, items, row["completed"] or 0)
                    payload = {**_inflight_outcome(), "queriedAt": progress["endedAt"]}
                    for asin in current.get("asins") or [current["asin"]]:
                        item = {**current, "asin": asin}
                        self._write(cursor, item, current["field"], payload, current.get("position"))
                        _record_outcome(progress, item, payload)
            cursor.execute("""
                UPDATE workbench_runs SET status = 'cancelled', credits = IF(%s, NULL, credits),
                error = '已终止结果集补查，已取得的数据已保存。', response_json = %s WHERE id = %s
            """, (bool(unconfirmed), json_value(progress), run_id))

    def _save(self, item, kind, payload, position=None):
        with transaction(self.database) as cursor:
            self._write(cursor, item, kind, payload, position)

    def _save_product_group(self, group, result):
        timestamp = result["queriedAt"]
        fields = result.get("outcomes")
        saved = {}
        with transaction(self.database) as cursor:
            for item in group:
                asin = item["asin"]
                if fields is not None:
                    combined = {**item.get("productBaseline", {}), **product_fields(fields.get(asin))}
                    status = "available" if len(combined) == len(PRODUCT_FIELDS) else "partial" if combined else "noData"
                    data = {**combined, "status": status, "queriedAt": timestamp}
                else:
                    data = result
                self._write(cursor, item, "productInfo", data, None)
                saved[asin] = data
        return saved

    @staticmethod
    def _write(cursor, item, kind, payload, position, *, skip_known_seller=False):
        pair = item["country"], item["asin"]
        cursor.execute("""
            INSERT INTO workbench_result_traffic (country, asin, details_json) VALUES (%s, %s, %s)
            ON DUPLICATE KEY UPDATE country = VALUES(country)
        """, (*pair, "{}"))
        cursor.execute("SELECT details_json FROM workbench_result_traffic WHERE country = %s AND asin = %s FOR UPDATE",
                       pair)
        details = json.loads(cursor.fetchone()["details_json"])
        if skip_known_seller and _known_seller(details.get("seller")):
            return False
        if kind in {"scores", "productInfo", "seller"}:
            details[kind] = payload
        else:
            previous = (details.get(kind) or {}).get("outcomes", {})
            details[kind] = _keyword_summary({**previous, position: payload})
        cursor.execute("""
            UPDATE workbench_result_traffic SET details_json = %s WHERE country = %s AND asin = %s
        """, (json_value(details), *pair))
        return True

    def execute(self, run, api, mcp, journal, stop_event):
        run_id = run["id"]
        items = run["request"]["items"]
        progress = run["data"] or {}
        processed = run["completed"] or 0
        progress["fieldOutcomes"] = _field_outcomes(progress, items, processed)
        if "startedAt" not in progress:
            progress["startedAt"] = None if processed or progress.get("current") else datetime.now(timezone.utc).isoformat()
        previous_current = progress.pop("current", None)
        product_groups = {}
        for item in items:
            if item.get("productInfo"):
                product_groups.setdefault(item["country"], []).append(item)
        # Rebuild the same bounded groups from the persisted job on every resume.
        product_group_by_item = {}
        for group in product_groups.values():
            for start in range(0, len(group), ASIN_PRODUCT_INFO_LIMIT):
                chunk = group[start:start + ASIN_PRODUCT_INFO_LIMIT]
                for member in chunk:
                    product_group_by_item[member["country"], member["asin"]] = chunk
        product_results = {}
        self.database.update_run(run_id, status="running", response_json={**progress, "current": previous_current})
        for item_index in range(processed, len(items)):
            item = items[item_index]
            country, asin = item["country"], item["asin"]
            lookups = _item_lookups(item)
            for step in range(progress.get("itemStep", 0), len(lookups)):
                field, position = lookups[step]
                check_enrichment_cancelled(stop_event)
                current = {"country": country, "asin": asin, "field": field, "index": item_index + 1,
                           "startedAt": datetime.now(timezone.utc).isoformat()}
                if position:
                    current["position"] = position
                if field == "productInfo":
                    group = product_group_by_item[country, asin]
                    group_key = country, group[0]["asin"]
                    if group_key not in product_results:
                        current["asins"] = [member["asin"] for member in group]
                self.database.update_run(run_id, response_json={**progress, "current": current})
                if position:
                    data = _read_keyword(mcp, journal, stop_event, asin, country, position)
                elif field == "productInfo":
                    if group_key not in product_results:
                        asins = current["asins"]
                        result = _read_mcp(mcp, journal, stop_event, "mcp:get_asin_info", {"asins": asins, "country": country},
                                           lambda: read_product_info(mcp, country, asins))
                        product_results[group_key] = self._save_product_group(group, result)
                    data = product_results[group_key][asin]
                else:
                    data, _ = read_scores(api, asin, country, item["snapshot"])
                if field != "productInfo":
                    data.setdefault("queriedAt", datetime.now(timezone.utc).isoformat())
                    self._save(item, field, data, position)
                if data.get("blocking"):
                    for affected_asin in current.get("asins") or [asin]:
                        _record_outcome(progress, {**current, "asin": affected_asin}, data)
                    progress["endedAt"] = datetime.now(timezone.utc).isoformat()
                    self.database.update_run(run_id, status="partial" if item_index or step else "failed",
                                             error=(data.get("error") or "西柚暂时无法补查。")[:1200],
                                             response_json=progress)
                    return
                _record_outcome(progress, current, data)
                # Save the next lookup and its outcome together. If interrupted earlier, the journal
                # supplies the same response for the unrecorded step without another provider call.
                item_done = step + 1 == len(lookups)
                progress["itemStep"] = 0 if item_done else step + 1
                self.database.update_run(run_id, completed=item_index + int(item_done), response_json=progress)
        check_enrichment_cancelled(stop_event)
        progress["endedAt"] = datetime.now(timezone.utc).isoformat()
        counts = progress.get("counts", {})
        problem = any(counts.get(key) for key in ("failed", "unconfirmed", "partial"))
        self.database.update_run(run_id, status="partial" if problem else "succeeded",
                                 error="部分项目未取得，请查看商品明细。" if problem else None,
                                 response_json=progress)


def _read_keyword(mcp, journal, stop_event, asin, country, position):
    return _read_mcp(mcp, journal, stop_event, "mcp:get_asin_keywords",
                     {"asin": asin, "country": country, "position": position},
                     lambda: read_keyword_position(mcp, asin, country, position), position=position)


def _read_mcp(mcp, journal, stop_event, endpoint, arguments, read, **wait_details):
    key = journal.key(endpoint, arguments)
    state, saved = journal.read(key)
    if state == "unconfirmed":
        return {**_inflight_outcome(), "queriedAt": datetime.now(timezone.utc).isoformat()}
    if state == "saved":
        return saved

    retry = getattr(mcp, "enrichment_retry", None)
    if retry is not None:
        def on_retry(delay, attempt, credits):
            journal.defer(key, rate_wait(delay, attempt, "mcp", **wait_details), credits)

        context = retry(stop_event, before_attempt=lambda: journal.begin(key),
                        previous_wait=saved if state == "retry" else None, on_retry=on_retry)
    else:
        if state == "retry":
            stop_event.wait(remaining_wait(saved))
        check_enrichment_cancelled(stop_event)
        journal.begin(key)
        context = nullcontext()
    with context:
        data, credits = read()
    data.setdefault("queriedAt", datetime.now(timezone.utc).isoformat())
    journal.save(key, data, credits, uncertain=credits is None)
    return data
