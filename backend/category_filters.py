import json
from datetime import timezone

from .screening import validate_screen_request
from .storage import json_value


DISCOVERY_LIMITS = frozenset({10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000})
DEFAULT_CANDIDATE_LIMIT = 50


def ensure_category_filter_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_batch_category_filters (
            batch_id CHAR(32) NOT NULL,
            node_id VARCHAR(24) NOT NULL,
            settings_json JSON NOT NULL,
            updated_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                ON UPDATE CURRENT_TIMESTAMP(3),
            PRIMARY KEY (batch_id, node_id),
            FOREIGN KEY (batch_id, node_id)
                REFERENCES workbench_batch_amazon_nodes (batch_id, node_id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)


def normalize_category_filters(country, settings):
    if not isinstance(settings, dict):
        raise ValueError("筛选条件应为 JSON 对象。")
    checked = validate_screen_request({
        "country": country,
        "filters": settings.get("filters", {}),
        "details": settings.get("details", {}),
    }, allow_empty_asins=True)
    limit = settings.get("maxCandidates", DEFAULT_CANDIDATE_LIMIT)
    if type(limit) is not int or limit not in DISCOVERY_LIMITS:
        raise ValueError("请选择本轮筛选的候选上限。")
    return {"filters": checked["filters"], "details": checked["details"], "maxCandidates": limit}


def _get_binding(cursor, batch_id, node_id):
    cursor.execute("""
        SELECT n.country, f.settings_json, f.updated_at
        FROM workbench_batch_amazon_nodes n
        LEFT JOIN workbench_batch_category_filters f
          ON f.batch_id = n.batch_id AND f.node_id = n.node_id
        WHERE n.batch_id = %s AND n.node_id = %s
    """, (batch_id, node_id))
    binding = cursor.fetchone()
    if binding is None:
        raise LookupError("请在当前批次选择已添加的亚马逊前台类目。")
    return binding


def _timestamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds")


def _saved_settings(binding):
    return {**json.loads(binding["settings_json"]),
            "updatedAt": _timestamp(binding["updated_at"]), "source": "saved"}


def read_category_filters(cursor, batch_id, node_id):
    binding = _get_binding(cursor, batch_id, node_id)
    if binding["settings_json"] is not None:
        return _saved_settings(binding)

    cursor.execute("""
        SELECT r.id, r.request_json, r.created_at
        FROM workbench_batch_runs br
        JOIN workbench_run_amazon_scopes s ON s.run_id = br.run_id
        JOIN workbench_runs r ON r.id = br.run_id
        WHERE br.batch_id = %s AND s.node_id = %s AND r.kind = 'screen'
        ORDER BY r.created_at DESC, r.id DESC LIMIT 1
    """, (batch_id, node_id))
    run = cursor.fetchone()
    if run is None:
        return None
    request = json.loads(run["request_json"])
    if not isinstance(request, dict):
        return None
    discovery = request.get("discovery")
    limit = discovery.get("maxCandidates") if isinstance(discovery, dict) else None
    if type(limit) is not int or limit not in DISCOVERY_LIMITS:
        limit = DEFAULT_CANDIDATE_LIMIT
    try:
        settings = normalize_category_filters(binding["country"], {
            "filters": request.get("filters", {}),
            "details": request.get("details", {}),
            "maxCandidates": limit,
        })
    except ValueError:
        return None
    return {**settings, "updatedAt": _timestamp(run["created_at"]), "source": "history", "runId": run["id"]}


def save_category_filters(cursor, batch_id, node_id, settings):
    binding = _get_binding(cursor, batch_id, node_id)
    settings = normalize_category_filters(binding["country"], settings)
    cursor.execute("""
        INSERT INTO workbench_batch_category_filters (batch_id, node_id, settings_json)
        VALUES (%s, %s, %s)
        ON DUPLICATE KEY UPDATE settings_json = VALUES(settings_json)
    """, (batch_id, node_id, json_value(settings)))
    return _saved_settings(_get_binding(cursor, batch_id, node_id))
