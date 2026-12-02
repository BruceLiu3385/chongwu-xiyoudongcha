import json
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import timezone

import pymysql

from .config import save_mysql_config


def validate_config(values):
    config = {key: str(values.get(key, "")) for key in ("host", "name", "user", "password")}
    try:
        config["port"] = int(values.get("port", 3306))
    except (ValueError, TypeError):
        raise ValueError("请输入有效的 MySQL 端口。") from None
    if config["host"] not in {"127.0.0.1", "localhost", "::1"} or not 1 <= config["port"] <= 65535:
        raise ValueError("请填写本机 MySQL 地址与有效端口。")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", config["name"]):
        raise ValueError("数据库名请用字母开头，最多 64 个字母、数字或下划线。")
    if not config["user"] or len(config["user"]) > 128:
        raise ValueError("请输入有效的 MySQL 用户名。")
    return config


def describe_error(error):
    code = error.args[0] if error.args else None
    messages = {
        1044: "账号没有该数据库的访问或创建权限。",
        1045: "MySQL 拒绝登录，请检查账号和密码。",
        1049: "数据库不存在，请勾选创建数据库或填写已有数据库名。",
        1142: "账号缺少建表或读写权限。",
        2002: "无法连接本机 MySQL，请检查服务和端口。",
        2003: "无法连接本机 MySQL，请检查服务和端口。",
    }
    if code in messages:
        return messages[code]
    return f"MySQL 操作失败（{code}）。" if isinstance(code, int) else "MySQL 操作失败。"


def json_value(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def open_connection(config, use_database=True):
    return pymysql.connect(
        host=config["host"], port=config["port"], user=config["user"], password=config["password"],
        database=config["name"] if use_database else None, charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor, connect_timeout=3, read_timeout=12,
        write_timeout=12, autocommit=True, init_command="SET time_zone = '+00:00'",
    )


def prepare_database(config, create_database=False):
    from .auth import ensure_auth_tables
    from .batches import ensure_batch_tables
    from .enrichment_outcomes import ensure_field_outcome_table
    from .enrichment_recovery import ensure_enrichment_recovery_tables
    from .result_traffic import KIND as RESULT_TRAFFIC_KIND, ensure_result_traffic_table

    try:
        connection = open_connection(config)
    except pymysql.err.OperationalError as exc:
        if not create_database or exc.args[0] != 1049:
            raise
        with open_connection(config, use_database=False) as connection:
            with connection.cursor() as cursor:
                cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{config['name']}` CHARACTER SET utf8mb4")
        connection = open_connection(config)
    with connection, connection.cursor() as cursor:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS workbench_runs (
                id CHAR(32) NOT NULL PRIMARY KEY,
                kind VARCHAR(12) NOT NULL,
                title VARCHAR(160) NOT NULL,
                status VARCHAR(16) NOT NULL,
                credits INT UNSIGNED NULL,
                trace_id VARCHAR(160) NULL,
                items INT UNSIGNED NULL,
                completed INT UNSIGNED NULL,
                matched INT UNSIGNED NULL,
                error VARCHAR(1200) NULL,
                request_json JSON NOT NULL,
                response_json JSON NULL,
                created_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
                updated_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                    ON UPDATE CURRENT_TIMESTAMP(3),
                INDEX (created_at, id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        ensure_batch_tables(cursor)
        ensure_enrichment_recovery_tables(cursor)
        ensure_field_outcome_table(cursor)
        ensure_result_traffic_table(cursor)
        ensure_auth_tables(cursor)


class Database:
    def __init__(self, config):
        self.config = validate_config(config)
        self._lock = threading.RLock()
        self._active = 0
        self._ready = False

    def _initialize(self):
        if not self._ready:
            prepare_database(self.config)
            self._ready = True

    def configure(self, values, create_database):
        config = validate_config(values)
        with self._lock:
            if self._active:
                raise ValueError("请等待当前任务完成后再切换数据库。")
            prepare_database(config, create_database)
            save_mysql_config(config)
            self.config = config
            self._ready = True
            self.mark_interrupted()

    @contextmanager
    def lease(self):
        with self._lock:
            self._initialize()
            self._active += 1
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1

    @contextmanager
    def session(self):
        with self.lease(), open_connection(self.config) as connection, connection.cursor() as cursor:
            yield cursor

    def status(self):
        with self._lock:
            public = {key: self.config[key] for key in ("host", "port", "name", "user")}
            try:
                with self.session() as cursor:
                    cursor.execute("SELECT 1 FROM workbench_runs LIMIT 1")
            except pymysql.MySQLError as exc:
                return {**public, "ok": False, "error": describe_error(exc)}
            return {**public, "ok": True}

    def new_run(self, kind, title, payload, items=None):
        run_id = uuid.uuid4().hex
        with self.session() as cursor:
            cursor.execute(
                "INSERT INTO workbench_runs (id, kind, title, status, items, completed, matched, request_json) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (run_id, kind, title, "queued", items, 0 if items is not None else None,
                 0 if items is not None else None, json_value(payload)),
            )
        return run_id

    def update_run(self, run_id, **changes):
        allowed = {"status", "credits", "trace_id", "completed", "matched", "error", "response_json"}
        if not changes or changes.keys() - allowed:
            raise ValueError("Invalid run update")
        if "response_json" in changes:
            changes["response_json"] = json_value(changes["response_json"])
        assignments = ", ".join(f"`{key}` = %s" for key in changes)
        with self.session() as cursor:
            cursor.execute(f"UPDATE workbench_runs SET {assignments} WHERE id = %s", (*changes.values(), run_id))

    def mark_interrupted(self, *, exclude=()):
        from .result_traffic import KIND as RESULT_TRAFFIC_KIND

        ids = tuple(exclude)
        active_filter = " AND id NOT IN (" + ", ".join(["%s"] * len(ids)) + ")" if ids else ""
        with self.session() as cursor:
            cursor.execute("UPDATE workbench_runs SET status = 'interrupted', error = %s "
                           "WHERE status IN ('queued', 'running') AND kind NOT IN ('enrichment', %s)" + active_filter,
                           ("上次运行中断，已保留写入的进度。", RESULT_TRAFFIC_KIND, *ids))

    def list_runs(self, limit, *, kinds=None):
        where = "" if kinds is None else " WHERE kind IN (" + ", ".join(["%s"] * len(kinds)) + ")"
        with self.session() as cursor:
            cursor.execute("SELECT id, kind, title, status, credits, trace_id, items, completed, matched, error, "
                           "created_at FROM workbench_runs" + where + " ORDER BY created_at DESC, id DESC LIMIT %s",
                           (*(kinds or ()), limit))
            return [public_run(row) for row in cursor.fetchall()]

    def get_run(self, run_id):
        with self.session() as cursor:
            cursor.execute("SELECT * FROM workbench_runs WHERE id = %s", (run_id,))
            row = cursor.fetchone()
        return public_run(row) if row else None


def public_run(row):
    result = {key: row[key] for key in ("id", "kind", "title", "status", "credits", "items",
                                       "completed", "matched", "error")}
    result["createdAt"] = row["created_at"].replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds")
    if row.get("updated_at") is not None:
        result["updatedAt"] = row["updated_at"].replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds")
    result["traceId"] = row["trace_id"]
    if "request_json" in row:
        result["request"] = json.loads(row["request_json"])
        result["data"] = json.loads(row["response_json"]) if row["response_json"] is not None else None
    return result

