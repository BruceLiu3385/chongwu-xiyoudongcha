import json
import re
from contextlib import nullcontext
from datetime import datetime, timezone
from uuid import uuid4

from .batches import transaction
from .enrichment import EnrichmentConflict, EnrichmentUnavailable
from .enrichment_recovery import rate_wait, remaining_wait
from .result_traffic_provider import read_keyword_position, read_scores
from .screening import COUNTRIES
from .storage import json_value, public_run
from .xiyou import check_enrichment_cancelled


KIND = "result-flow"
POSITIONS = ("or", "ac", "sp", "sb", "sbv")
FIELDS = ("scores", "keywordCounts")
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


def request_items(items, options):
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError(f"请勾选 1 至 {MAX_ITEMS} 个结果集商品。")
    if (not isinstance(options, dict) or options.keys() - set(FIELDS)
            or any(type(value) is not bool for value in options.values()) or not any(options.values())):
        raise ValueError("请勾选要补查的流量项目。")
    pairs = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("请使用有效的站点与 ASIN。")
        country, asin = item.get("country"), item.get("asin")
        if (not isinstance(country, str) or country not in COUNTRIES
                or not isinstance(asin, str) or re.fullmatch(r"[A-Z0-9]{10}", asin) is None):
            raise ValueError("请使用有效的站点与 ASIN。")
        pairs[country, asin] = None
    return pairs


def _settled(payload):
    return (payload or {}).get("status") in FINISHED_LOOKUPS


def _inflight_outcome():
    return {"status": "unconfirmed", "error": "中断前的西柚请求结果和计费待核对。"}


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

    def create(self, items, options, *, rest_available, mcp_available, ready=True):
        pairs = request_items(items, options)
        run_id = uuid4().hex
        now = datetime.now(timezone.utc).isoformat()
        with transaction(self.database) as cursor:
            cursor.execute("""
                SELECT id FROM workbench_runs WHERE kind = %s AND status IN ('queued', 'running') LIMIT 1 FOR UPDATE
            """, (KIND,))
            if cursor.fetchone():
                raise EnrichmentConflict("结果集已有补查正在进行，请等待完成。")
            placeholders = ",".join(["(%s,%s)"] * len(pairs))
            params = [value for pair in pairs for value in pair]
            cursor.execute(f"""
                SELECT s.country, s.asin, s.snapshot_json, t.details_json
                FROM workbench_batch_selections s
                JOIN (SELECT MAX(id) AS id FROM workbench_batch_selections
                      WHERE (country, asin) IN ({placeholders}) GROUP BY country, asin) latest ON latest.id = s.id
                LEFT JOIN workbench_result_traffic t ON t.country = s.country AND t.asin = s.asin
            """, params)
            rows = {(row["country"], row["asin"]): row for row in cursor.fetchall()}
            if len(rows) != len(pairs):
                raise LookupError("所选商品中有商品尚未加入结果集。")
            planned = []
            for pair in pairs:
                row = rows[pair]
                details = json.loads(row["details_json"] or "{}")
                score = details.get("scores") or {}
                scores = options.get("scores") and not (_settled(score) or score.get("status") == "partial")
                outcomes = (details.get("keywordCounts") or {}).get("outcomes", {})
                positions = [key for key in POSITIONS if options.get("keywordCounts") and not _settled(outcomes.get(key))]
                if not scores and not positions:
                    continue
                job = {"country": row["country"], "asin": row["asin"], "scores": bool(scores), "positions": positions}
                if scores:
                    snapshot = json.loads(row["snapshot_json"])
                    fields = ("windows", "enrichment", "organicScore", "advertising",
                              "priorOrganicScore", "priorAdvertising", "trafficDateRange")
                    job["snapshot"] = {key: snapshot[key] for key in fields if key in snapshot}
                    job["snapshot"]["requestedAt"] = now
                planned.append(job)
            if not planned:
                return None
            if not ready:
                raise EnrichmentConflict("任务队列已满，请等待已有任务完成。")
            if any(job["scores"] for job in planned) and not rest_available:
                raise EnrichmentUnavailable("补查分位置得分需要配置西柚 API Key。")
            if any(job["positions"] for job in planned) and not mcp_available:
                raise EnrichmentUnavailable("补查分位置词量需要配置西柚 MCP Token。")
            title = f"结果集流量补查 · {len(planned)} 个 ASIN"
            cursor.execute("""
                INSERT INTO workbench_runs (id, kind, title, status, items, completed, credits, request_json)
                VALUES (%s, %s, %s, 'queued', %s, 0, 0, %s)
            """, (run_id, KIND, title, len(planned), json_value({"items": planned, "options": options})))
            cursor.execute("INSERT INTO workbench_enrichment_state (run_id) VALUES (%s)", (run_id,))
        return run_id

    def latest(self):
        with self.database.session() as cursor:
            cursor.execute("""
                SELECT * FROM workbench_runs WHERE kind = %s
                ORDER BY (status IN ('queued', 'running')) DESC, created_at DESC, id DESC LIMIT 1
            """, (KIND,))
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
            cursor.execute("SELECT response_json FROM workbench_runs WHERE id = %s FOR UPDATE", (run_id,))
            current = (json.loads(cursor.fetchone()["response_json"] or "{}")).get("current")
            cursor.execute("""UPDATE workbench_enrichment_calls SET state = 'unconfirmed'
                              WHERE run_id = %s AND state = 'inflight'""", (run_id,))
            unconfirmed = cursor.rowcount
            if unconfirmed:
                cursor.execute("""
                    UPDATE workbench_enrichment_state SET billing_unknown = TRUE,
                    unconfirmed_calls = unconfirmed_calls + %s WHERE run_id = %s
                """, (unconfirmed, run_id))
                if current:
                    payload = {**_inflight_outcome(), "queriedAt": datetime.now(timezone.utc).isoformat()}
                    self._write(cursor, current, current["field"], payload, current.get("position"))
            cursor.execute("""
                UPDATE workbench_runs SET status = 'cancelled', credits = IF(%s, NULL, credits),
                error = '已终止结果集补查，已取得的数据已保存。' WHERE id = %s
            """, (bool(unconfirmed), run_id))

    def _save(self, item, kind, payload, position=None):
        with transaction(self.database) as cursor:
            self._write(cursor, item, kind, payload, position)

    @staticmethod
    def _write(cursor, item, kind, payload, position):
        pair = item["country"], item["asin"]
        cursor.execute("SELECT details_json FROM workbench_result_traffic WHERE country = %s AND asin = %s FOR UPDATE",
                       pair)
        existing = cursor.fetchone()
        details = json.loads(existing["details_json"]) if existing else {}
        if kind == "scores":
            details[kind] = payload
        else:
            previous = (details.get(kind) or {}).get("outcomes", {})
            details[kind] = _keyword_summary({**previous, position: payload})
        cursor.execute("""
            INSERT INTO workbench_result_traffic (country, asin, details_json) VALUES (%s, %s, %s)
            ON DUPLICATE KEY UPDATE details_json = VALUES(details_json)
        """, (*pair, json_value(details)))

    def execute(self, run, api, mcp, journal, stop_event):
        run_id = run["id"]
        items = run["request"]["items"]
        progress = run["data"] or {}
        counts = progress.get("counts", {})
        processed = run["completed"] or 0
        self.database.update_run(run_id, status="running")
        for item in items[processed:]:
            country, asin = item["country"], item["asin"]
            lookups = ([("scores", None)] if item["scores"] else []) + [
                ("keywordCounts", code) for code in item["positions"]]
            outcomes = []
            for field, position in lookups:
                check_enrichment_cancelled(stop_event)
                current = {"country": country, "asin": asin, "field": field}
                if position:
                    current["position"] = position
                self.database.update_run(run_id, response_json={"current": current, "counts": counts})
                if position:
                    data = _read_keyword(mcp, journal, stop_event, asin, country, position)
                else:
                    data, _ = read_scores(api, asin, country, item["snapshot"])
                data.setdefault("queriedAt", datetime.now(timezone.utc).isoformat())
                self._save(item, field, data, position)
                outcomes.append(data["status"])
                if data.get("blocking"):
                    for outcome in outcomes:
                        counts[outcome] = counts.get(outcome, 0) + 1
                    self.database.update_run(run_id, status="partial" if processed or len(outcomes) > 1 else "failed",
                                             error=(data.get("error") or "西柚暂时无法补查。")[:1200],
                                             response_json={"current": current, "counts": counts})
                    return
            for outcome in outcomes:
                counts[outcome] = counts.get(outcome, 0) + 1
            processed += 1
            self.database.update_run(run_id, completed=processed, response_json={"counts": counts})
        check_enrichment_cancelled(stop_event)
        problem = any(counts.get(key) for key in ("failed", "unconfirmed", "partial"))
        self.database.update_run(run_id, status="partial" if problem else "succeeded",
                                 error="部分项目未取得，请查看商品的流量明细。" if problem else None)


def _read_keyword(mcp, journal, stop_event, asin, country, position):
    key = journal.key("mcp:get_asin_keywords", {"asin": asin, "country": country, "position": position})
    state, saved = journal.read(key)
    if state == "unconfirmed":
        return _inflight_outcome()
    if state == "saved":
        return saved

    retry = getattr(mcp, "enrichment_retry", None)
    if retry is not None:
        def on_retry(delay, attempt, credits):
            journal.defer(key, rate_wait(delay, attempt, "mcp", position=position), credits)

        context = retry(stop_event, before_attempt=lambda: journal.begin(key),
                        previous_wait=saved if state == "retry" else None, on_retry=on_retry)
    else:
        if state == "retry":
            stop_event.wait(remaining_wait(saved))
        check_enrichment_cancelled(stop_event)
        journal.begin(key)
        context = nullcontext()
    with context:
        data, credits = read_keyword_position(mcp, asin, country, position)
    data.setdefault("queriedAt", datetime.now(timezone.utc).isoformat())
    journal.save(key, data, credits, uncertain=credits is None)
    return data
