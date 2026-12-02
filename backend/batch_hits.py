import json
import re
from collections import defaultdict
from datetime import timezone

from .storage import json_value


def ensure_batch_hit_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batch_run_hits (
            run_id CHAR(32) NOT NULL,
            batch_id CHAR(32) NOT NULL,
            asin CHAR(10) NOT NULL,
            country CHAR(2) NOT NULL,
            category_id VARCHAR(24) NOT NULL DEFAULT '',
            category_json JSON NULL,
            snapshot_json JSON NOT NULL,
            matched_at TIMESTAMP(3) NOT NULL,
            PRIMARY KEY (run_id, asin),
            INDEX (batch_id, asin, matched_at, run_id),
            INDEX (batch_id, category_id, asin, matched_at, run_id),
            FOREIGN KEY (run_id) REFERENCES workbench_batch_runs (run_id) ON DELETE CASCADE,
            FOREIGN KEY (batch_id) REFERENCES workbench_batches (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batch_hits_indexed_runs (
            run_id CHAR(32) NOT NULL PRIMARY KEY,
            FOREIGN KEY (run_id) REFERENCES workbench_batch_runs (run_id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)


def record_batch_run_hits(cursor, run_id, *, include_new_hits=False):
    """Index matched products from a persisted run in the caller's transaction."""
    cursor.execute("""
        SELECT br.batch_id, b.country, r.request_json, r.response_json, r.updated_at, s.node_id
        FROM workbench_runs r JOIN workbench_batch_runs br ON br.run_id = r.id
        JOIN workbench_batches b ON b.id = br.batch_id
        LEFT JOIN workbench_run_amazon_scopes s ON s.run_id = r.id
        WHERE r.id = %s AND r.kind = 'screen' AND r.status IN ('succeeded','partial')
        FOR UPDATE
    """, (run_id,))
    run = cursor.fetchone()
    if run is None:
        return
    if not include_new_hits:
        cursor.execute("SELECT run_id FROM workbench_batch_hits_indexed_runs WHERE run_id = %s", (run_id,))
        if cursor.fetchone() is not None:
            return

    category_id = run["node_id"] or ""
    request = json.loads(run["request_json"])
    category = request.get("amazonCategory") if isinstance(request, dict) else None
    category_json = (json_value(category) if category_id and isinstance(category, dict)
                     and category.get("id") == category_id else None)
    products = matched_products(run["response_json"])
    if products:
        cursor.executemany("""
            INSERT INTO workbench_batch_run_hits
                (run_id, batch_id, asin, country, category_id, category_json, snapshot_json, matched_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE snapshot_json = workbench_batch_run_hits.snapshot_json
        """, [(run_id, run["batch_id"], asin, run["country"], category_id, category_json,
                 json_value(row), run["updated_at"]) for asin, row in sorted(products.items())])
    cursor.execute("""
        INSERT INTO workbench_batch_hits_indexed_runs (run_id) VALUES (%s)
        ON DUPLICATE KEY UPDATE run_id = workbench_batch_hits_indexed_runs.run_id
    """, (run_id,))


def matched_products(response_json):
    data = json.loads(response_json) if response_json is not None else None
    rows = data.get("rows") if isinstance(data, dict) else None
    products = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("matched") is not True:
            continue
        asin = row.get("asin")
        if isinstance(asin, str) and re.fullmatch(r"[A-Z0-9]{10}", asin):
            products[asin] = row
    return products


def backfill_batch_hits(cursor):
    connection = cursor.connection
    while True:
        cursor.execute("""
            SELECT r.id FROM workbench_runs r JOIN workbench_batch_runs br ON br.run_id = r.id
            LEFT JOIN workbench_batch_hits_indexed_runs indexed ON indexed.run_id = r.id
            WHERE r.kind = 'screen' AND r.status IN ('succeeded','partial') AND indexed.run_id IS NULL
            ORDER BY r.created_at, r.id LIMIT 40
        """)
        runs = cursor.fetchall()
        if not runs:
            return
        for run in runs:
            connection.begin()
            try:
                record_batch_run_hits(cursor, run["id"])
                connection.commit()
            except BaseException:
                connection.rollback()
                raise


def iso_time(value):
    return value.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds")


def read_batch_hits(cursor, batch_id, page, page_size, query="", category_id=None):
    criteria = ["h.batch_id = %s"]
    params = [batch_id]
    if category_id is not None:
        criteria.append("h.category_id = %s")
        params.append("" if category_id == "unscoped" else category_id)
    latest_only = """
        NOT EXISTS (
            SELECT 1 FROM workbench_batch_run_hits newer
            WHERE newer.batch_id = h.batch_id AND newer.asin = h.asin
            {category_filter}
              AND (newer.matched_at > h.matched_at OR
                   (newer.matched_at = h.matched_at AND newer.run_id > h.run_id))
        )
    """.format(category_filter="AND newer.category_id = h.category_id" if category_id is not None else "")
    criteria.append(latest_only)
    if query:
        criteria.append("""(LOCATE(LOWER(%s), LOWER(h.asin)) > 0 OR LOCATE(LOWER(%s), LOWER(
            COALESCE(JSON_UNQUOTE(JSON_EXTRACT(h.snapshot_json, '$.title')), ''))) > 0)""")
        params.extend((query, query))
    where = " WHERE " + " AND ".join(criteria)
    cursor.execute("SELECT COUNT(*) AS total FROM workbench_batch_run_hits h" + where, params)
    total = cursor.fetchone()["total"]
    cursor.execute("""
        SELECT h.asin, h.country, h.run_id, h.snapshot_json, h.matched_at,
            EXISTS(SELECT 1 FROM workbench_batch_selections m
                   WHERE m.batch_id = h.batch_id AND m.asin = h.asin) AS in_result
        FROM workbench_batch_run_hits h
    """ + where + " ORDER BY h.matched_at DESC, h.run_id DESC, h.asin LIMIT %s OFFSET %s",
        (*params, page_size, (page - 1) * page_size))
    records = cursor.fetchall()
    history = read_hit_history(cursor, batch_id, [row["asin"] for row in records])
    rows = []
    for row in records:
        product = json.loads(row["snapshot_json"])
        source = history[row["asin"]]
        rows.append({
            **product, "asin": row["asin"], "country": row["country"], "runId": row["run_id"],
            "snapshotMatchedAt": iso_time(row["matched_at"]), "inResult": bool(row["in_result"]),
            "firstMatchedAt": source["first"], "lastMatchedAt": source["last"],
            "hitCount": source["count"], "categorySources": list(source["categories"].values()),
        })
    return {"rows": rows, "total": total, "page": page, "pageSize": page_size}


def read_hit_history(cursor, batch_id, asins):
    if not asins:
        return {}
    placeholders = ",".join(["%s"] * len(asins))
    cursor.execute(f"""
        SELECT h.asin, h.run_id, h.category_id, h.category_json, h.matched_at, r.status
        FROM workbench_batch_run_hits h JOIN workbench_runs r ON r.id = h.run_id
        WHERE h.batch_id = %s AND h.asin IN ({placeholders})
        ORDER BY h.asin, h.matched_at DESC, h.run_id DESC
    """, (batch_id, *asins))
    history = defaultdict(lambda: {"first": None, "last": None, "count": 0, "categories": {}})
    for row in cursor.fetchall():
        asin, category_id = row["asin"], row["category_id"] or None
        matched_at = iso_time(row["matched_at"])
        source = history[asin]
        source["first"] = matched_at
        source["last"] = source["last"] or matched_at
        source["count"] += 1
        categories = source["categories"]
        if category_id not in categories:
            category = json.loads(row["category_json"]) if row["category_json"] else {}
            categories[category_id] = {
                "id": category_id, "name": category.get("name") or category_id or "未指定类目",
                "path": category.get("path") or [], "runId": row["run_id"], "status": row["status"],
                "runCount": 0, "lastMatchedAt": matched_at,
            }
        categories[category_id]["runCount"] += 1
    return history


def read_batch_hit_runs(cursor, batch_id, asin, page, page_size):
    """Return individual matching runs for a product in one batch."""
    cursor.execute("""
        SELECT COUNT(*) AS total FROM workbench_batch_run_hits
        WHERE batch_id = %s AND asin = %s
    """, (batch_id, asin))
    total = cursor.fetchone()["total"]
    cursor.execute("""
        SELECT h.run_id, r.title, r.status, h.matched_at, h.category_id, h.category_json
        FROM workbench_batch_run_hits h JOIN workbench_runs r ON r.id = h.run_id
        WHERE h.batch_id = %s AND h.asin = %s
        ORDER BY h.matched_at DESC, h.run_id DESC
        LIMIT %s OFFSET %s
    """, (batch_id, asin, page_size, (page - 1) * page_size))
    runs = []
    for row in cursor.fetchall():
        category = None
        if row["category_id"]:
            snapshot = json.loads(row["category_json"]) if row["category_json"] else {}
            category = {
                "id": row["category_id"],
                "name": snapshot.get("name") or row["category_id"],
                "path": snapshot.get("path") or [],
            }
        runs.append({
            "runId": row["run_id"], "title": row["title"], "status": row["status"],
            "matchedAt": iso_time(row["matched_at"]), "category": category,
        })
    return {"runs": runs, "total": total, "page": page, "pageSize": page_size}
