import json
import re
import uuid
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import timezone

from .amazon_coverage import decode_category, ensure_amazon_tables, read_batch_bindings, read_coverage, save_binding
from .batch_hits import (
    backfill_batch_hits,
    ensure_batch_hit_tables,
    read_batch_hit_runs,
    read_batch_hits,
    record_batch_run_hits,
)
from .category_filters import ensure_category_filter_tables, read_category_filters, save_category_filters
from .screening import AMAZON_SCOPE_CHECKPOINT, COUNTRIES, amazon_scope_resume_indices
from .product_details import product_aliases, product_info
from .selection_filters import matches_selection
from .storage import json_value, public_run


UNSET = object()


class ScreenResumeConflict(ValueError):
    pass


def ensure_batch_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batches (
            id CHAR(32) NOT NULL PRIMARY KEY,
            name VARCHAR(80) NOT NULL,
            country CHAR(2) NOT NULL,
            notes VARCHAR(1000) NOT NULL,
            created_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
            INDEX (created_at, id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batch_runs (
            run_id CHAR(32) NOT NULL PRIMARY KEY,
            batch_id CHAR(32) NOT NULL,
            INDEX (batch_id, run_id),
            FOREIGN KEY (run_id) REFERENCES workbench_runs (id) ON DELETE CASCADE,
            FOREIGN KEY (batch_id) REFERENCES workbench_batches (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batch_asins (
            batch_id CHAR(32) NOT NULL,
            asin CHAR(10) NOT NULL,
            PRIMARY KEY (batch_id, asin),
            INDEX (asin, batch_id),
            FOREIGN KEY (batch_id) REFERENCES workbench_batches (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batch_selections (
            id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            batch_id CHAR(32) NOT NULL,
            asin CHAR(10) NOT NULL,
            country CHAR(2) NOT NULL,
            run_id CHAR(32) NOT NULL,
            snapshot_json JSON NOT NULL,
            selected_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
            UNIQUE KEY (batch_id, asin),
            INDEX (country, asin, id),
            FOREIGN KEY (batch_id, asin) REFERENCES workbench_batch_asins (batch_id, asin) ON DELETE CASCADE,
            FOREIGN KEY (run_id) REFERENCES workbench_batch_runs (run_id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    ensure_amazon_tables(cursor)
    ensure_category_filter_tables(cursor)
    ensure_batch_hit_tables(cursor)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_category_enrichments (
            batch_id CHAR(32) NOT NULL,
            node_id VARCHAR(24) NOT NULL,
            run_id CHAR(32) NOT NULL,
            PRIMARY KEY (batch_id, node_id),
            FOREIGN KEY (batch_id, node_id)
                REFERENCES workbench_batch_amazon_nodes (batch_id, node_id) ON DELETE CASCADE,
            FOREIGN KEY (run_id) REFERENCES workbench_runs (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    backfill_batch_hits(cursor)


# A hit snapshot represents a selectable candidate. Its enrichment object
# contains only completion timestamps, including for partially successful jobs.
BATCH_SUMMARY = """
    SELECT b.id, b.name, b.country, b.notes, b.created_at,
        (SELECT COUNT(*) FROM workbench_batch_asins WHERE batch_id = b.id) AS candidate_count,
        (SELECT COUNT(*) FROM workbench_batch_selections WHERE batch_id = b.id) AS selected_count,
        (SELECT COUNT(DISTINCT asin) FROM workbench_batch_run_hits WHERE batch_id = b.id) AS hit_count,
        (SELECT COUNT(DISTINCT asin) FROM workbench_batch_run_hits
            WHERE batch_id = b.id
              AND JSON_TYPE(JSON_EXTRACT(snapshot_json, '$.enrichment')) = 'OBJECT'
              AND JSON_LENGTH(JSON_REMOVE(JSON_EXTRACT(snapshot_json, '$.enrichment'), '$.trafficSourcesAt')) > 0
        ) AS enriched_count,
        EXISTS (
            SELECT 1 FROM workbench_batch_runs br
            JOIN workbench_runs parent ON parent.id = br.run_id
            JOIN workbench_runs child
                ON child.id = JSON_UNQUOTE(JSON_EXTRACT(parent.response_json, '$.latestEnrichmentRunId'))
            WHERE br.batch_id = b.id AND child.kind = 'enrichment' AND child.status IN ('queued', 'running')
        ) OR EXISTS (
            SELECT 1 FROM workbench_category_enrichments e JOIN workbench_runs r ON r.id = e.run_id
            WHERE e.batch_id = b.id AND r.status IN ('queued', 'running')
        ) AS enrichment_active,
        (SELECT COUNT(*) FROM workbench_batch_run_hits WHERE batch_id = b.id) AS hit_occurrence_count,
        (SELECT COUNT(*) FROM workbench_batch_runs WHERE batch_id = b.id) AS run_count,
        (SELECT COUNT(*) FROM workbench_batch_asins a WHERE a.batch_id = b.id AND EXISTS (
            SELECT 1 FROM workbench_batch_asins other
            WHERE other.asin = a.asin AND other.batch_id <> a.batch_id
        )) AS duplicate_count,
        (SELECT COUNT(*) FROM workbench_batch_asins a
            WHERE a.batch_id = b.id
              AND EXISTS (
                SELECT 1 FROM workbench_batch_run_hits h
                WHERE h.batch_id = a.batch_id AND h.asin = a.asin
              )
              AND EXISTS (
                SELECT 1 FROM workbench_batch_asins other
                JOIN workbench_batch_run_hits h ON h.batch_id = other.batch_id AND h.asin = other.asin
                WHERE other.asin = a.asin AND other.batch_id <> a.batch_id
              )
        ) AS preliminary_duplicate_count
    FROM workbench_batches b
"""


def as_iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds")


def public_batch(row, categories):
    return {
        "id": row["id"], "name": row["name"], "country": row["country"], "notes": row["notes"],
        "createdAt": as_iso(row["created_at"]), "candidateCount": row["candidate_count"],
        "selectedCount": row["selected_count"], "runCount": row["run_count"],
        "hitCount": row["hit_count"],
        "hitOccurrenceCount": row["hit_occurrence_count"],
        "duplicateCount": row["duplicate_count"],
        "preliminaryCandidateCount": row["hit_count"],
        "pendingEnrichmentCount": row["hit_count"] - row["enriched_count"],
        "enrichedCount": row["enriched_count"],
        "enrichmentActive": bool(row["enrichment_active"]),
        "resultSetCount": row["selected_count"],
        "preliminaryDuplicateCount": row["preliminary_duplicate_count"],
        "amazonCategory": categories[0] if len(categories) == 1 else None,
        "amazonCategories": categories,
    }


def public_batches(cursor, rows):
    bindings = read_batch_bindings(cursor, [row["id"] for row in rows])
    return [public_batch(row, bindings[row["id"]]) for row in rows]


def batch_fields(row):
    return {key: row[key] for key in ("id", "name", "country")}


def batch_name(value):
    name = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(name) <= 80:
        raise ValueError("请填写 1 至 80 个字符的批次名称。")
    return name


def active_category_enrichment(cursor, batch_id, node_id):
    cursor.execute("""
        SELECT 1 FROM workbench_category_enrichments e JOIN workbench_runs r ON r.id = e.run_id
        WHERE e.batch_id = %s AND e.node_id = %s AND r.status IN ('queued', 'running')
    """, (batch_id, node_id))
    return cursor.fetchone() is not None


def normalize_asins(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 10000:
        raise ValueError("请选择 1 至 10,000 个 ASIN。")
    unique = {}
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9]{10}", value.strip().upper()):
            raise ValueError("ASIN 必须是 10 位字母或数字。")
        unique[value.strip().upper()] = None
    return list(unique)


@contextmanager
def transaction(database):
    with database.session() as cursor:
        connection = cursor.connection
        connection.begin()
        try:
            yield cursor
            connection.commit()
        except BaseException:
            connection.rollback()
            raise


def require_batch(cursor, batch_id):
    cursor.execute("SELECT country FROM workbench_batches WHERE id = %s FOR UPDATE", (batch_id,))
    batch = cursor.fetchone()
    if not batch:
        raise LookupError("没有找到该选品批次。")
    return batch


def record_candidates(cursor, batch_id, asins):
    cursor.executemany("""
        INSERT INTO workbench_batch_asins (batch_id, asin) VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE asin = workbench_batch_asins.asin
    """, [(batch_id, asin) for asin in asins])


def appearances(cursor, asins):
    found = defaultdict(list)
    if not asins:
        return found
    placeholders = ",".join(["%s"] * len(asins))
    cursor.execute(f"""
        SELECT a.asin, b.id, b.name, b.country
        FROM workbench_batch_asins a JOIN workbench_batches b ON b.id = a.batch_id
        WHERE a.asin IN ({placeholders}) ORDER BY b.created_at, b.id
    """, asins)
    for row in cursor.fetchall():
        found[row["asin"]].append(batch_fields(row))
    return found


SELECTION_COLUMNS = "SELECT s.id, s.asin, s.country, s.snapshot_json, s.selected_at, t.details_json "


def selection_scope(query, batch_id, duplicates, before_id=None):
    criteria, arguments = [], []
    if query:
        criteria.append("""(LOCATE(LOWER(%s), LOWER(s.asin)) > 0 OR
            LOCATE(LOWER(%s), LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(s.snapshot_json, '$.title')), ''))) > 0)""")
        arguments.extend((query, query))
    if batch_id:
        criteria.append("""EXISTS (SELECT 1 FROM workbench_batch_selections m
            WHERE m.batch_id = %s AND m.country = s.country AND m.asin = s.asin)""")
        arguments.append(batch_id)
    if duplicates:
        criteria.append("""EXISTS (SELECT 1 FROM workbench_batch_asins a
            WHERE a.asin = s.asin AND a.batch_id <> s.batch_id)""")
    if before_id is not None:
        criteria.append("s.id < %s")
        arguments.append(before_id)
    where = " WHERE " + " AND ".join(criteria) if criteria else ""
    return """
        FROM workbench_batch_selections s JOIN (
            SELECT MAX(id) AS id FROM workbench_batch_selections GROUP BY country, asin
        ) latest ON latest.id = s.id
        LEFT JOIN workbench_result_traffic t ON t.country = s.country AND t.asin = s.asin
    """ + where, arguments


def selection_products(cursor, records):
    if not records:
        return []
    source_batches = defaultdict(list)
    batches = appearances(cursor, list(dict.fromkeys(row["asin"] for row in records)))
    pairs = ",".join(["(%s,%s)"] * len(records))
    countries_and_asins = [value for row in records for value in (row["country"], row["asin"])]
    cursor.execute(f"""
        SELECT s.asin, s.country, s.selected_at, s.run_id, b.id, b.name,
               JSON_EXTRACT(r.request_json, '$.amazonCategory') AS category_json
        FROM workbench_batch_selections s JOIN workbench_batches b ON b.id = s.batch_id
        JOIN workbench_runs r ON r.id = s.run_id
        WHERE (s.country, s.asin) IN ({pairs}) ORDER BY s.id DESC
    """, countries_and_asins)
    for row in cursor.fetchall():
        source = {**batch_fields(row), "selectedAt": as_iso(row["selected_at"]), "runId": row["run_id"]}
        if row["category_json"]:
            source["amazonCategory"] = json.loads(row["category_json"])
        source_batches[row["country"], row["asin"]].append(source)
    products = []
    for row in records:
        snapshot = json.loads(row["snapshot_json"])
        details = json.loads(row["details_json"] or "{}")
        product = product_info(snapshot, details)
        traffic = {key: details[key] for key in ("scores", "keywordCounts") if key in details}
        products.append({**snapshot, **product_aliases(product), "asin": row["asin"], "country": row["country"],
                         "selectedAt": as_iso(row["selected_at"]), "batches": source_batches[row["country"], row["asin"]],
                         "batchAppearances": batches[row["asin"]], "productInfo": product,
                         "trafficDetails": traffic or None})
    return products


class BatchStore:
    def __init__(self, database):
        self.database = database

    def list_batches(self):
        with transaction(self.database) as cursor:
            cursor.execute(BATCH_SUMMARY + " ORDER BY b.created_at DESC, b.id DESC")
            return public_batches(cursor, cursor.fetchall())

    def create_batch(self, payload, *, amazon_category=None, amazon_categories=None):
        name = batch_name(payload.get("name"))
        country = payload.get("country")
        notes = payload.get("notes", "")
        if not isinstance(country, str) or country.strip().upper() not in COUNTRIES:
            raise ValueError("请选择西柚支持的亚马逊站点。")
        if not isinstance(notes, str) or len(notes.strip()) > 1000:
            raise ValueError("批次备注最多可输入 1,000 个字符。")
        batch_id = uuid.uuid4().hex
        country = country.strip().upper()
        categories = amazon_categories if amazon_categories is not None else (
            [] if amazon_category is None else [amazon_category]
        )
        with transaction(self.database) as cursor:
            cursor.execute("INSERT INTO workbench_batches (id, name, country, notes) VALUES (%s, %s, %s, %s)",
                           (batch_id, name, country, notes.strip()))
            for category in categories:
                save_binding(cursor, batch_id, country, category)
            cursor.execute(BATCH_SUMMARY + " WHERE b.id = %s", (batch_id,))
            return public_batches(cursor, cursor.fetchall())[0]

    def rename_batch(self, batch_id, name):
        name = batch_name(name)
        with transaction(self.database) as cursor:
            require_batch(cursor, batch_id)
            cursor.execute("UPDATE workbench_batches SET name = %s WHERE id = %s", (name, batch_id))
        return {"id": batch_id, "name": name}

    def bind_amazon_category(self, batch_id, category):
        with transaction(self.database) as cursor:
            batch = require_batch(cursor, batch_id)
            save_binding(cursor, batch_id, batch["country"], category)
            cursor.execute(BATCH_SUMMARY + " WHERE b.id = %s", (batch_id,))
            return public_batches(cursor, cursor.fetchall())[0]

    def category_bindings(self, batch_id):
        with self.database.session() as cursor:
            cursor.execute("SELECT b.country, ac.category_json FROM workbench_batches b "
                           "LEFT JOIN workbench_batch_amazon_nodes ac ON ac.batch_id = b.id "
                           "WHERE b.id = %s ORDER BY ac.added_at, ac.node_id", (batch_id,))
            rows = cursor.fetchall()
            return (rows[0]["country"], [decode_category(row) for row in rows if row["category_json"]]) if rows else None

    def category_binding(self, batch_id, node_id=None):
        bindings = self.category_bindings(batch_id)
        if bindings is None:
            return None
        country, categories = bindings
        if node_id is None:
            return country, categories[0] if len(categories) == 1 else None
        return country, next((category for category in categories if category["id"] == node_id), None)

    def amazon_coverage(self, country, node_ids, *, batch_id=None):
        with transaction(self.database) as cursor:
            return read_coverage(cursor, country, node_ids, batch_id=batch_id)

    def category_filters(self, batch_id, node_id, settings=None):
        with transaction(self.database) as cursor:
            if settings is None:
                return read_category_filters(cursor, batch_id, node_id)
            return save_category_filters(cursor, batch_id, node_id, settings)

    def queue_screen_resume(self, run_id, expected_items=None):
        with transaction(self.database) as cursor:
            cursor.execute("""
                SELECT r.request_json, r.response_json, r.status, r.credits
                FROM workbench_runs r WHERE r.id = %s AND r.kind = 'screen' FOR UPDATE
            """, (run_id,))
            run = cursor.fetchone()
            if run is None:
                raise LookupError("没有找到该筛选记录。")
            if run["status"] in {"queued", "running"}:
                raise ScreenResumeConflict("这条记录正在运行，请等待完成。")
            if run["status"] not in {"partial", "interrupted"}:
                raise ValueError("当前记录没有可续跑的类目核验。")
            cursor.execute("""
                SELECT br.batch_id, s.node_id, s.country FROM workbench_batch_runs br
                JOIN workbench_run_amazon_scopes s ON s.run_id = br.run_id WHERE br.run_id = %s
            """, (run_id,))
            association = cursor.fetchone()
            if association is None:
                raise ValueError("该记录没有可续跑的亚马逊类目。")
            if active_category_enrichment(cursor, association["batch_id"], association["node_id"]):
                raise ScreenResumeConflict("当前类目正在批量补查，请等待完成后续跑。")
            payload = json.loads(run["request_json"])
            data = json.loads(run["response_json"]) if run["response_json"] is not None else None
            pending = amazon_scope_resume_indices(payload, data, association["node_id"])
            if pending is None or payload["country"] != association["country"]:
                raise ValueError("该记录没有可安全续跑的类目核验。")
            if expected_items is not None and expected_items != len(pending):
                raise ScreenResumeConflict("待核验数量已变化，请刷新记录后再试。")
            if latest_enrichment := data.get("latestEnrichmentRunId"):
                cursor.execute("SELECT status FROM workbench_runs WHERE id = %s", (latest_enrichment,))
                child = cursor.fetchone()
                if child and child["status"] in {"queued", "running"}:
                    raise ScreenResumeConflict("这条记录的商品补查正在运行，请等待完成。")
            data["resumeStage"] = AMAZON_SCOPE_CHECKPOINT
            data["resumeProgress"] = {"initialRemaining": len(pending), "startCredits": run["credits"]}
            data["stage"] = "等待续跑类目核验"
            cursor.execute("""
                UPDATE workbench_runs SET status = 'queued', error = NULL, response_json = %s WHERE id = %s
            """, (json_value(data), run_id))
            return {"request": payload, "data": data, "credits": run["credits"],
                    "remaining": len(pending), "batchId": association["batch_id"]}

    def checkpoint_amazon_scope(self, run_id, checkpoint, row_index, *, credits=UNSET):
        summary = checkpoint["summary"]
        credits_update = ", credits = %s" if credits is not UNSET else ""
        credits_params = (credits,) if credits is not UNSET else ()
        if row_index is None:
            response_update = "%s"
            response_params = (json_value(checkpoint),)
        else:
            response_update = """JSON_SET(response_json, %s, CAST(%s AS JSON), '$.summary', CAST(%s AS JSON),
                '$.amazonScope', CAST(%s AS JSON), '$.stage', %s, '$.resumeStage', %s)"""
            response_params = (f"$.rows[{row_index}]", json_value(checkpoint["row"]), json_value(summary),
                               json_value(checkpoint["amazonScope"]), checkpoint["stage"], checkpoint["resumeStage"])
        with self.database.session() as cursor:
            cursor.execute(f"""
                UPDATE workbench_runs SET response_json = {response_update}, completed = %s, matched = %s{credits_update}
                WHERE id = %s AND kind = 'screen' AND status = 'running'
            """, (*response_params, summary["checked"], summary["matched"], *credits_params, run_id))
            if cursor.rowcount != 1:
                raise ValueError("类目核验进度已不可更新。")

    def finish_screen_run(self, run_id, status, result, error, *, credits=UNSET):
        summary = result["summary"]
        credits_update = ", credits = %s" if credits is not UNSET else ""
        credits_params = (credits,) if credits is not UNSET else ()
        with transaction(self.database) as cursor:
            cursor.execute("SELECT batch_id FROM workbench_batch_runs WHERE run_id = %s", (run_id,))
            if association := cursor.fetchone():
                # Selection saves acquire this batch lock before reading the run for update.
                require_batch(cursor, association["batch_id"])
            cursor.execute(f"""
                UPDATE workbench_runs SET status = %s, response_json = %s, completed = %s, matched = %s, error = %s{credits_update}
                WHERE id = %s AND kind = 'screen' AND status = 'running'
            """, (status, json_value(result), summary["checked"], summary["matched"], error, *credits_params, run_id))
            if cursor.rowcount != 1:
                raise ValueError("筛选运行已不可更新。")
            if scope := result.get("amazonScope"):
                cursor.execute("UPDATE workbench_run_amazon_scopes SET checked = %s WHERE run_id = %s",
                               (scope["checked"], run_id))
            record_batch_run_hits(cursor, run_id, include_new_hits="resumeProgress" in result)

    def list_hits(self, batch_id, page, page_size, query, category_id):
        with transaction(self.database) as cursor:
            cursor.execute("SELECT 1 FROM workbench_batches WHERE id = %s", (batch_id,))
            if cursor.fetchone() is None:
                return None
            return read_batch_hits(cursor, batch_id, page, page_size, query, category_id)

    def list_hit_runs(self, batch_id, asin, page, page_size):
        with transaction(self.database) as cursor:
            return read_batch_hit_runs(cursor, batch_id, asin, page, page_size)

    def get_batch(self, batch_id):
        with transaction(self.database) as cursor:
            cursor.execute(BATCH_SUMMARY + " WHERE b.id = %s", (batch_id,))
            row = cursor.fetchone()
            if row is None:
                return None
            batch = public_batches(cursor, [row])[0]
            cursor.execute("""
                SELECT r.id, r.kind, r.title, r.status, r.credits, r.trace_id, r.items, r.completed,
                    r.matched, r.error, r.created_at, s.node_id AS amazon_category_id
                FROM workbench_batch_runs br JOIN workbench_runs r ON r.id = br.run_id
                LEFT JOIN workbench_run_amazon_scopes s ON s.run_id = br.run_id
                WHERE br.batch_id = %s ORDER BY r.created_at DESC, r.id DESC
            """, (batch_id,))
            return {"batch": batch, "runs": [
                {**public_run(run), "batchId": batch_id, "amazonCategoryId": run["amazon_category_id"]}
                for run in cursor.fetchall()
            ]}

    def new_run(self, batch_id, title, payload, items):
        asins = [] if payload.get("discovery") and payload.get("asins") == [] else normalize_asins(payload.get("asins"))
        if items != len(asins):
            raise ValueError("筛选任务的候选数与 ASIN 列表不一致。")
        run_id = uuid.uuid4().hex
        with transaction(self.database) as cursor:
            batch = require_batch(cursor, batch_id)
            if payload.get("country") != batch["country"]:
                raise ValueError("筛选站点必须与选品批次的站点一致。")
            category = payload.get("amazonCategory")
            if category:
                cursor.execute("SELECT category_json FROM workbench_batch_amazon_nodes "
                               "WHERE batch_id = %s AND node_id = %s",
                               (batch_id, category["id"]))
                binding = cursor.fetchone()
                if binding is None:
                    raise ValueError("请在当前批次选择已添加的亚马逊前台类目。")
                payload = {**payload, "amazonCategory": decode_category(binding)}
            cursor.execute("""
                INSERT INTO workbench_runs (id, kind, title, status, items, completed, matched, request_json)
                VALUES (%s, 'screen', %s, 'queued', %s, 0, 0, %s)
            """, (run_id, title, items, json_value(payload)))
            cursor.execute("INSERT INTO workbench_batch_runs (run_id, batch_id) VALUES (%s, %s)",
                           (run_id, batch_id))
            if category:
                cursor.execute("INSERT INTO workbench_run_amazon_scopes (run_id, country, node_id) VALUES (%s, %s, %s)",
                               (run_id, batch["country"], category["id"]))
                if (discovery := payload.get("discovery")) and discovery.get("mode") == "automatic":
                    save_category_filters(cursor, batch_id, category["id"], {
                        "filters": payload["filters"], "details": payload["details"],
                        "maxCandidates": discovery["maxCandidates"],
                    })
            if asins:
                record_candidates(cursor, batch_id, asins)
        return run_id

    def record_discovery(self, batch_id, run_id, payload, source):
        asins = normalize_asins(payload["asins"]) if payload["asins"] else []
        with transaction(self.database) as cursor:
            require_batch(cursor, batch_id)
            cursor.execute("""
                UPDATE workbench_runs r JOIN workbench_batch_runs br ON br.run_id = r.id
                SET r.items = %s, r.request_json = %s, r.response_json = %s
                WHERE r.id = %s AND br.batch_id = %s AND r.status = 'running'
            """, (len(asins), json_value(payload), json_value({"stage": "商品初筛", "discovery": source}), run_id, batch_id))
            if cursor.rowcount != 1:
                raise LookupError("找品运行已不可更新。")
            if asins:
                record_candidates(cursor, batch_id, asins)

    def decorate_run(self, run):
        if run.get("kind") != "screen":
            return run
        with transaction(self.database) as cursor:
            cursor.execute("SELECT br.batch_id, s.node_id FROM workbench_batch_runs br "
                           "LEFT JOIN workbench_run_amazon_scopes s ON s.run_id = br.run_id "
                           "WHERE br.run_id = %s", (run["id"],))
            association = cursor.fetchone()
            if association is None:
                return run
            batch_id = association["batch_id"]
            decorated = {**run, "batchId": batch_id, "amazonCategoryId": association["node_id"]}
            data = run.get("data")
            if run["status"] in {"partial", "interrupted"}:
                pending = amazon_scope_resume_indices(run.get("request"), data, association["node_id"])
                if pending is not None:
                    decorated["resume"] = {"remaining": len(pending), "reason": AMAZON_SCOPE_CHECKPOINT,
                                           "finalizeOnly": not pending}
            rows = data.get("rows", []) if isinstance(data, dict) else []
            if rows:
                batches = appearances(cursor, list(dict.fromkeys(row["asin"] for row in rows)))
                cursor.execute("SELECT asin FROM workbench_batch_selections WHERE batch_id = %s", (batch_id,))
                saved = {row["asin"] for row in cursor.fetchall()}
                decorated["data"] = {**data, "rows": [
                    {**row, "batchAppearances": batches[row["asin"]], "inResult": row["asin"] in saved}
                    for row in rows
                ]}
            return decorated

    def add_selections(self, batch_id, run_id, asins):
        selected = normalize_asins(asins)
        with transaction(self.database) as cursor:
            batch = require_batch(cursor, batch_id)
            cursor.execute("""
                SELECT r.status, r.response_json
                FROM workbench_batch_runs br JOIN workbench_runs r ON r.id = br.run_id
                WHERE br.batch_id = %s AND br.run_id = %s
                FOR UPDATE
            """, (batch_id, run_id))
            run = cursor.fetchone()
            if not run:
                raise LookupError("该筛选记录不属于此批次，或记录不存在。")
            if run["status"] not in {"succeeded", "partial"} or not run["response_json"]:
                raise ValueError("筛选完成后才可以加入选品结果集。")
            response = json.loads(run["response_json"])
            matched = {row["asin"]: row for row in response.get("rows", []) if row.get("matched") is True}
            if any(asin not in matched for asin in selected):
                raise ValueError("只有当前筛选记录中命中的 ASIN 才可加入选品结果集。")
            added = cursor.executemany("""
                INSERT INTO workbench_batch_selections (batch_id, asin, country, run_id, snapshot_json)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE id = workbench_batch_selections.id
            """, [(batch_id, asin, batch["country"], run_id, json_value(matched[asin])) for asin in selected])
        return {"added": added, "alreadySaved": len(selected) - added}

    def list_selections(self, query, page, page_size, batch_id=None, duplicates=False, *, filters=()):
        if filters:
            start = (page - 1) * page_size
            total, rows = 0, []
            with closing(self.export_selections(query, batch_id, duplicates, filters=filters)) as matched:
                for row in matched:
                    if start <= total < start + page_size:
                        rows.append(row)
                    total += 1
            return {"rows": rows, "total": total, "page": page, "pageSize": page_size}
        scope, arguments = selection_scope(query, batch_id, duplicates)
        with transaction(self.database) as cursor:
            cursor.execute("SELECT COUNT(*) AS total " + scope, arguments)
            total = cursor.fetchone()["total"]
            cursor.execute(SELECTION_COLUMNS + scope +
                           " ORDER BY s.id DESC LIMIT %s OFFSET %s", (*arguments, page_size, (page - 1) * page_size))
            rows = selection_products(cursor, cursor.fetchall())
        return {"rows": rows, "total": total, "page": page, "pageSize": page_size}

    def export_selections(self, query, batch_id=None, duplicates=False, *, filters=()):
        chunk_size = 500
        with self.database.session() as cursor:
            # Every chunk and its source batches must see the same result set.
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute("START TRANSACTION READ ONLY")
            before_id = None
            while True:
                scope, arguments = selection_scope(query, batch_id, duplicates, before_id)
                cursor.execute(SELECTION_COLUMNS + scope + " ORDER BY s.id DESC LIMIT %s", (*arguments, chunk_size))
                records = cursor.fetchall()
                for row in selection_products(cursor, records):
                    if matches_selection(row, filters):
                        yield row
                if len(records) < chunk_size:
                    return
                before_id = records[-1]["id"]
