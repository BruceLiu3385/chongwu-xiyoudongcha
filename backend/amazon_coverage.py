import json
from datetime import timezone

from .storage import json_value


def ensure_amazon_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batch_amazon_categories (
            batch_id CHAR(32) NOT NULL PRIMARY KEY,
            country CHAR(2) NOT NULL,
            node_id VARCHAR(24) NOT NULL,
            category_json JSON NOT NULL,
            INDEX (country, node_id),
            FOREIGN KEY (batch_id) REFERENCES workbench_batches (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_run_amazon_scopes (
            run_id CHAR(32) NOT NULL PRIMARY KEY,
            country CHAR(2) NOT NULL,
            node_id VARCHAR(24) NOT NULL,
            checked INT UNSIGNED NOT NULL DEFAULT 0,
            INDEX (country, node_id),
            FOREIGN KEY (run_id) REFERENCES workbench_batch_runs (run_id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batch_amazon_nodes (
            batch_id CHAR(32) NOT NULL,
            country CHAR(2) NOT NULL,
            node_id VARCHAR(24) NOT NULL,
            category_json JSON NOT NULL,
            added_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
            PRIMARY KEY (batch_id, node_id),
            INDEX (country, node_id),
            FOREIGN KEY (batch_id) REFERENCES workbench_batches (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        INSERT INTO workbench_batch_amazon_nodes (batch_id, country, node_id, category_json)
        SELECT old.batch_id, old.country, old.node_id, old.category_json
        FROM workbench_batch_amazon_categories old
        LEFT JOIN workbench_batch_amazon_nodes current
          ON current.batch_id = old.batch_id AND current.node_id = old.node_id
        WHERE current.batch_id IS NULL
        ON DUPLICATE KEY UPDATE category_json = workbench_batch_amazon_nodes.category_json
    """)
    # Older batches could be rebound after running a different category. Recover
    # those links from the immutable scope and its saved category path.
    cursor.execute("""
        INSERT INTO workbench_batch_amazon_nodes (batch_id, country, node_id, category_json)
        SELECT br.batch_id, s.country, s.node_id, JSON_EXTRACT(r.request_json, '$.amazonCategory')
        FROM workbench_run_amazon_scopes s JOIN workbench_batch_runs br ON br.run_id = s.run_id
        JOIN workbench_runs r ON r.id = s.run_id
        LEFT JOIN workbench_batch_amazon_nodes current
          ON current.batch_id = br.batch_id AND current.node_id = s.node_id
        WHERE current.batch_id IS NULL
          AND JSON_TYPE(JSON_EXTRACT(r.request_json, '$.amazonCategory')) = 'OBJECT'
          AND JSON_UNQUOTE(JSON_EXTRACT(r.request_json, '$.amazonCategory.id')) = s.node_id
        ORDER BY r.created_at DESC, r.id DESC
        ON DUPLICATE KEY UPDATE category_json = workbench_batch_amazon_nodes.category_json
    """)


def save_binding(cursor, batch_id, country, category):
    cursor.execute("""
        INSERT INTO workbench_batch_amazon_nodes (batch_id, country, node_id, category_json)
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE category_json = workbench_batch_amazon_nodes.category_json
    """, (batch_id, country, category["id"], json_value(category)))


def decode_category(row):
    raw = row.get("category_json")
    return json.loads(raw) if raw else None


def timestamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds") if value else None


SCOPE_METRICS = """
    SUM(r.status IN ('queued','running')) AS active,
    SUM(r.status = 'succeeded' AND s.checked > 0
        AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(r.request_json, '$.discoveryOnly')), 'false') <> 'true') AS screened,
    SUM(r.status = 'succeeded'
        AND JSON_UNQUOTE(JSON_EXTRACT(r.request_json, '$.discoveryOnly')) = 'true') AS preliminary,
    SUM(r.status = 'partial') AS partial,
    SUM(CASE WHEN r.status IN ('succeeded','partial') THEN s.checked ELSE 0 END) AS checked,
    CAST(MAX(CASE WHEN r.status IN ('succeeded','partial') AND s.checked > 0
        AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(r.request_json, '$.discoveryOnly')), 'false') <> 'true'
        THEN r.updated_at END) AS DATETIME(3)) AS last_screened,
    CAST(MAX(CASE WHEN r.status = 'succeeded'
        AND JSON_UNQUOTE(JSON_EXTRACT(r.request_json, '$.discoveryOnly')) = 'true'
        THEN r.updated_at END) AS DATETIME(3)) AS last_preliminary,
    CAST(MAX(CASE WHEN r.status NOT IN ('queued','running') THEN r.updated_at END) AS DATETIME(3)) AS last_attempt
"""


def read_batch_bindings(cursor, batch_ids):
    by_batch = {batch_id: [] for batch_id in batch_ids}
    if not by_batch:
        return by_batch
    placeholders = ",".join(["%s"] * len(by_batch))
    cursor.execute(f"""
        SELECT batch_id, node_id, category_json FROM workbench_batch_amazon_nodes
        WHERE batch_id IN ({placeholders}) ORDER BY added_at, node_id
    """, tuple(by_batch))
    bindings = cursor.fetchall()
    if not bindings:
        return by_batch
    cursor.execute(f"""
        SELECT br.batch_id, s.node_id, {SCOPE_METRICS}
        FROM workbench_batch_runs br JOIN workbench_run_amazon_scopes s ON s.run_id = br.run_id
        JOIN workbench_runs r ON r.id = s.run_id
        WHERE br.batch_id IN ({placeholders}) GROUP BY br.batch_id, s.node_id
    """, tuple(by_batch))
    history = {(row["batch_id"], row["node_id"]): row for row in cursor.fetchall()}
    for row in bindings:
        key = (row["batch_id"], row["node_id"])
        by_batch[row["batch_id"]].append({**decode_category(row), "coverage": summarize([history.get(key, {})])})
    return by_batch


def read_coverage(cursor, country, node_ids, *, batch_id=None):
    counts = {node_id: {} for node_id in node_ids}
    if not counts:
        return {}
    placeholders = ",".join(["%s"] * len(counts))
    link_scope = " AND ac.batch_id = %s" if batch_id is not None else ""
    run_scope = " AND br.batch_id = %s" if batch_id is not None else ""
    params = (country, *counts, batch_id) if batch_id is not None else (country, *counts)
    cursor.execute(f"""
        SELECT ac.node_id, b.id, b.name, ac.country
        FROM workbench_batch_amazon_nodes ac JOIN workbench_batches b ON b.id = ac.batch_id
        WHERE ac.country = %s AND ac.node_id IN ({placeholders}){link_scope}
    """, params)
    for row in cursor.fetchall():
        counts[row["node_id"]][row["id"]] = row

    cursor.execute(f"""
        SELECT s.node_id, b.id, b.name, s.country, {SCOPE_METRICS}
        FROM workbench_run_amazon_scopes s JOIN workbench_runs r ON r.id = s.run_id
        JOIN workbench_batch_runs br ON br.run_id = s.run_id
        JOIN workbench_batches b ON b.id = br.batch_id
        WHERE s.country = %s AND s.node_id IN ({placeholders}){run_scope}
        GROUP BY s.node_id, b.id, b.name, s.country
    """, params)
    for row in cursor.fetchall():
        counts[row["node_id"]][row["id"]] = row

    result = {}
    for node_id, by_batch in counts.items():
        records = list(by_batch.values())
        items = [{"id": row["id"], "name": row["name"], "country": row["country"],
                  "coverage": summarize([row])} for row in records]
        items.sort(key=lambda item: item["coverage"]["lastAttemptAt"] or "", reverse=True)
        result[node_id] = {"coverage": summarize(records), "batches": items}
    return result


def summarize(records):
    active = sum(int(row.get("active") or 0) for row in records)
    screened = sum(int(row.get("screened") or 0) for row in records)
    preliminary = sum(int(row.get("preliminary") or 0) for row in records)
    partial = sum(int(row.get("partial") or 0) for row in records)
    last_attempt = max((row["last_attempt"] for row in records if row.get("last_attempt")), default=None)
    if active:
        status = "running"
    elif screened:
        status = "screened"
    elif preliminary:
        status = "preliminary"
    elif partial:
        status = "partial"
    elif last_attempt:
        status = "attempted"
    else:
        status = "planned" if records else "untouched"
    return {
        "status": status, "batchCount": len(records), "screenedCount": screened, "preliminaryCount": preliminary,
        "checkedCount": sum(int(row.get("checked") or 0) for row in records),
        "lastScreenedAt": timestamp(max((row["last_screened"] for row in records if row.get("last_screened")), default=None)),
        "lastPreliminaryAt": timestamp(max((row["last_preliminary"] for row in records
                                            if row.get("last_preliminary")), default=None)),
        "lastAttemptAt": timestamp(last_attempt),
    }
