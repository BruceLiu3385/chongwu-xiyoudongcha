import re


FIELDS = ("orders", "bsr", "categoryPath", "traffic", "productInfo", "trafficSources")
OUTCOMES = ("available", "noData", "failed", "skipped", "unconfirmed", "pending", "unknown")


def ensure_field_outcome_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_enrichment_outcomes (
            run_id CHAR(32) NOT NULL,
            field VARCHAR(20) NOT NULL,
            asin CHAR(10) NOT NULL,
            status VARCHAR(16) NOT NULL,
            message VARCHAR(500) NULL,
            PRIMARY KEY (run_id, field, asin),
            CONSTRAINT fk_enrich_outcome_run FOREIGN KEY (run_id) REFERENCES workbench_runs(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)


def write_field_outcomes(database, run_id, changes):
    if changes:
        with database.session() as cursor:
            cursor.executemany("""
                INSERT INTO workbench_enrichment_outcomes (run_id, field, asin, status, message)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE status = VALUES(status), message = VALUES(message)
            """, [(run_id, field, asin, status, message[:500] if message else None)
                  for (field, asin), (status, message) in changes.items()])


def read_field_outcomes(database, run_id, *, field=None):
    with database.session() as cursor:
        where = " AND field = %s" if field is not None else ""
        params = (run_id, field) if field is not None else (run_id,)
        cursor.execute("SELECT field, asin, status, message FROM workbench_enrichment_outcomes WHERE run_id = %s"
                       + where, params)
        return {(row["field"], row["asin"]): (row["status"], row["message"]) for row in cursor.fetchall()}


def _legacy_outcomes(data):
    outcomes = {}
    for error in data.get("errors") or ():
        field, asin = error.get("kind"), error.get("asin")
        if field not in FIELDS or not isinstance(asin, str) or not re.fullmatch(r"[A-Z0-9]{10}", asin):
            continue
        message = error.get("message") or ""
        if "请求结果和计费待核对" in message:
            status = "unconfirmed"
        elif message.startswith("缺少用于核对周期"):
            status = "skipped"
        elif re.search(r"HTTP [45]\d{2}", message):
            status = "failed"
        elif message.startswith(("西柚未返回可", "西柚只返回了部分流量", "日趋势无法唯一对齐")):
            status = "noData"
        else:
            status = "unknown"
        outcomes[field, asin] = status, message
    return outcomes


def field_summary(run):
    data, request = run.get("data") or {}, run.get("request") or {}
    if "fieldSummary" in data:
        return data["fieldSummary"]
    outcomes = _legacy_outcomes(data)
    counts, stages = data.get("counts") or {}, (data.get("timing") or {}).get("stages") or {}
    plan, options = request.get("pending") or {}, request.get("options") or {}
    result = {}
    for field in FIELDS:
        stage = stages.get(field) or {}
        planned = plan.get(field)
        available = counts.get(field) or 0
        if isinstance(planned, list):
            total = len(planned)
        else:
            total = stage.get("total")
        logged = [status for (kind, _), (status, _) in outcomes.items() if kind == field]
        if not (options.get(field) or total or available or logged):
            continue
        if total == 0 and not (available or logged):
            result[field] = {"total": 0, **dict.fromkeys(OUTCOMES, 0)}
            continue
        classified = {status: logged.count(status) for status in ("noData", "failed", "skipped", "unconfirmed")}
        known = available + sum(classified.values())
        size = run.get("items")
        if total is None and isinstance(size, int) and size == known:
            total = size
        processed = stage.get("processed")
        pending = None
        if isinstance(total, int):
            if total <= known:
                pending = 0
            elif run.get("status") == "queued" and not data:
                pending = total
            elif isinstance(processed, int):
                pending = max(0, total - max(processed, known + logged.count("unknown")))
        scope = total if total is not None else size
        unknown = max(0, scope - known - (pending or 0)) if isinstance(scope, int) else logged.count("unknown")
        result[field] = {"total": total, "available": available, **classified,
                         "pending": pending, "unknown": unknown}
    return result


def field_details(database, run, field, *, status=None, query="", page=1, page_size=40):
    data, request = run.get("data") or {}, run.get("request") or {}
    planned = (request.get("pending") or {}).get(field)
    legacy = not (isinstance(planned, list) and (request.get("fieldStatusTracking") or "fieldSummary" in data))
    if legacy:
        outcomes = _legacy_outcomes(data)
        rows = [(asin, outcome) for (kind, asin), outcome in outcomes.items() if kind == field]
    else:
        outcomes = read_field_outcomes(database, run["id"], field=field)
        rows = [(asin, outcomes.get((field, asin), ("pending", None))) for asin in planned]
    matches = sorted((asin, outcome, message) for asin, (outcome, message) in rows
                     if (status is None or outcome == status) and query in asin)
    start = (page - 1) * page_size
    products = [{"asin": asin, "status": outcome, "message": message}
                for asin, outcome, message in matches[start:start + page_size]]
    return {"items": products, "total": len(matches), "page": page, "pageSize": page_size, "legacy": legacy}
