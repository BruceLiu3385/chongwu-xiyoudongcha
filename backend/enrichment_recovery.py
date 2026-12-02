import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import ceil

from .batches import transaction
from .storage import json_value


def rate_wait(delay, attempt, transport, **details):
    try:
        until = datetime.now(timezone.utc) + timedelta(seconds=delay)
    except OverflowError:
        until = datetime.max.replace(tzinfo=timezone.utc)
    return {"source": "upstream", "transport": transport, "until": until.isoformat(),
            "seconds": ceil(delay), "attempt": attempt, **details}


def remaining_wait(wait):
    return max(0, (datetime.fromisoformat(wait["until"]) - datetime.now(timezone.utc)).total_seconds())


def ensure_enrichment_recovery_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_enrichment_state (
            run_id CHAR(32) NOT NULL PRIMARY KEY,
            cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
            recovered BOOLEAN NOT NULL DEFAULT FALSE,
            known_credits BIGINT UNSIGNED NOT NULL DEFAULT 0,
            billing_unknown BOOLEAN NOT NULL DEFAULT FALSE,
            unconfirmed_calls INT UNSIGNED NOT NULL DEFAULT 0,
            CONSTRAINT fk_enrich_state_run FOREIGN KEY (run_id) REFERENCES workbench_runs(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_enrichment_calls (
            run_id CHAR(32) NOT NULL,
            call_key CHAR(64) NOT NULL,
            state VARCHAR(12) NOT NULL,
            result_json JSON NULL,
            wait_json JSON NULL,
            PRIMARY KEY (run_id, call_key),
            CONSTRAINT fk_enrich_call_run FOREIGN KEY (run_id) REFERENCES workbench_enrichment_state(run_id)
                ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)


class EnrichmentJournal:
    def __init__(self, database, run_id):
        self.database = database
        self.run_id = run_id

    @staticmethod
    def key(endpoint, payload):
        request = json.dumps([endpoint, payload], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return sha256(request.encode("utf-8")).hexdigest()

    def read(self, key):
        with self.database.session() as cursor:
            cursor.execute("""
                SELECT state, result_json, wait_json FROM workbench_enrichment_calls
                WHERE run_id = %s AND call_key = %s
            """, (self.run_id, key))
            row = cursor.fetchone()
        if row is None:
            return None, None
        if row["state"] == "inflight":
            # A process exit can leave the provider's billing and result unknown.
            self._save(key, "unconfirmed", None, None, None, None, uncertain=True, unconfirmed=True)
            return "unconfirmed", None
        raw = row["result_json"] if row["state"] == "saved" else row["wait_json"]
        return row["state"], json.loads(raw) if raw is not None else None

    def begin(self, key):
        with self.database.session() as cursor:
            cursor.execute("""
                INSERT INTO workbench_enrichment_calls (run_id, call_key, state) VALUES (%s, %s, 'inflight')
                ON DUPLICATE KEY UPDATE state = 'inflight', wait_json = NULL
            """, (self.run_id, key))

    def save(self, key, result, credits=None, trace_id=None, *, uncertain=False):
        self._save(key, "saved", result, None, credits, trace_id, uncertain=uncertain)

    def defer(self, key, wait, credits=None, trace_id=None):
        self._save(key, "retry", None, wait, credits, trace_id)

    def _save(self, key, state, result, wait, credits, trace_id, *, uncertain=False, unconfirmed=False):
        with transaction(self.database) as cursor:
            cursor.execute("""
                INSERT INTO workbench_enrichment_calls (run_id, call_key, state, result_json, wait_json)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE state = VALUES(state), result_json = VALUES(result_json),
                    wait_json = VALUES(wait_json)
            """, (self.run_id, key, state, json_value(result) if result is not None else None,
                  json_value(wait) if wait is not None else None))
            cursor.execute("""
                UPDATE workbench_enrichment_state SET known_credits = known_credits + %s,
                    billing_unknown = billing_unknown OR %s, unconfirmed_calls = unconfirmed_calls + %s
                WHERE run_id = %s
            """, (credits or 0, uncertain, int(unconfirmed), self.run_id))
            cursor.execute("""
                UPDATE workbench_runs r JOIN workbench_enrichment_state e ON e.run_id = r.id
                SET r.credits = IF(e.billing_unknown, NULL, e.known_credits),
                    r.trace_id = COALESCE(%s, r.trace_id) WHERE r.id = %s
            """, (str(trace_id)[:160] if trace_id else None, self.run_id))

    def request_cancel(self):
        with self.database.session() as cursor:
            cursor.execute("UPDATE workbench_enrichment_state SET cancel_requested = TRUE WHERE run_id = %s",
                           (self.run_id,))

    def finish_cancelled(self):
        with transaction(self.database) as cursor:
            cursor.execute("SELECT response_json, request_json FROM workbench_runs WHERE id = %s FOR UPDATE", (self.run_id,))
            row = cursor.fetchone()
            _finish_cancelled(cursor, self.run_id, row)

    def progress(self):
        with self.database.session() as cursor:
            cursor.execute("""
                SELECT recovered, known_credits AS knownCredits, unconfirmed_calls AS unconfirmedCalls
                FROM workbench_enrichment_state WHERE run_id = %s
            """, (self.run_id,))
            state = cursor.fetchone()
        return {**state, "recovered": bool(state["recovered"])} if state else {}

    def saved_wait(self):
        with self.database.session() as cursor:
            cursor.execute("""
                SELECT wait_json FROM workbench_enrichment_calls WHERE run_id = %s AND state = 'retry' LIMIT 1
            """, (self.run_id,))
            row = cursor.fetchone()
        wait = json.loads(row["wait_json"]) if row else None
        return wait if wait and remaining_wait(wait) > 0 else None


def recoverable_enrichments(database, *, exclude=()):
    ids = tuple(exclude)
    active_filter = " AND r.id NOT IN (" + ", ".join(["%s"] * len(ids)) + ")" if ids else ""
    with transaction(database) as cursor:
        cursor.execute("""
            SELECT r.id, r.response_json, r.request_json, e.cancel_requested FROM workbench_runs r
            LEFT JOIN workbench_enrichment_state e ON e.run_id = r.id
            WHERE r.kind = 'enrichment' AND r.status IN ('queued', 'running')
        """ + active_filter + " ORDER BY r.created_at, r.id FOR UPDATE", ids)
        runs = []
        for row in cursor.fetchall():
            run_id = row["id"]
            if row["cancel_requested"] is None:
                cursor.execute("UPDATE workbench_runs SET status = 'interrupted', error = %s WHERE id = %s",
                               ("这次补查缺少可续跑的查询记录，已保存入库的进度。", run_id))
            elif row["cancel_requested"]:
                _finish_cancelled(cursor, run_id, row)
            else:
                cursor.execute("UPDATE workbench_enrichment_state SET recovered = TRUE WHERE run_id = %s", (run_id,))
                cursor.execute("UPDATE workbench_runs SET status = 'queued' WHERE id = %s", (run_id,))
                runs.append(run_id)
    return runs


def _finish_cancelled(cursor, run_id, row):
    data = json.loads(row["response_json"] or "{}")
    timing = data.get("timing") or {}
    timing["endedAt"] = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
        UPDATE workbench_enrichment_calls SET state = 'unconfirmed' WHERE run_id = %s AND state = 'inflight'
    """, (run_id,))
    unconfirmed = cursor.rowcount
    if unconfirmed:
        cursor.execute("""
            UPDATE workbench_enrichment_state SET billing_unknown = TRUE,
                unconfirmed_calls = unconfirmed_calls + %s WHERE run_id = %s
        """, (unconfirmed, run_id))
        cursor.execute("UPDATE workbench_runs SET credits = NULL WHERE id = %s", (run_id,))
        _record_cancelled_field_outcomes(cursor, run_id, data, json.loads(row["request_json"]))
    data.update(stage="已手动终止补查", stageProgress=None, timing=timing)
    cursor.execute("""
        UPDATE workbench_runs SET status = 'cancelled', error = %s, response_json = %s WHERE id = %s
    """, ("已手动终止补查，已取得的数据和消耗记录已保存。", json_value(data), run_id))


def _record_cancelled_field_outcomes(cursor, run_id, data, request):
    progress = data.get("stageProgress") or {}
    field = progress.get("field")
    counters = (data.get("fieldSummary") or {}).get(field)
    start, end = progress.get("currentStart"), progress.get("currentEnd")
    planned = (request.get("pending") or {}).get(field)
    if not (counters and isinstance(start, int) and isinstance(end, int) and planned):
        return
    cursor.executemany("""
        INSERT IGNORE INTO workbench_enrichment_outcomes (run_id, field, asin, status, message)
        VALUES (%s, %s, %s, 'unconfirmed', '中断前已发出的请求结果和计费待核对。')
    """, [(run_id, field, asin) for asin in planned[start - 1:end]])
    counters["unconfirmed"] += cursor.rowcount
    counters["pending"] -= cursor.rowcount
