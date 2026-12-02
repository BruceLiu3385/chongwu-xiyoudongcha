import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from hashlib import sha256
from math import ceil

import pymysql
from flask import Blueprint, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

from .batches import as_iso, transaction
from .deployment import request_client_address


SESSION_COOKIE = "xiyou_workbench_session"
SESSION_SECONDS = 12 * 60 * 60
USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,39}")
SESSION_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
ROLES = ("admin", "selector")
LOGIN_WINDOW = 60
ACCOUNT_ATTEMPTS = 5
CLIENT_ATTEMPTS = 30


def ensure_auth_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_auth_users (
            id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL UNIQUE,
            display_name VARCHAR(80) NOT NULL,
            password_hash VARCHAR(512) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            role ENUM('admin', 'selector') NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_auth_state (
            singleton TINYINT UNSIGNED NOT NULL PRIMARY KEY,
            lead_admin_id BIGINT UNSIGNED NULL,
            FOREIGN KEY (lead_admin_id) REFERENCES workbench_auth_users (id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cursor.execute("INSERT IGNORE INTO workbench_auth_state (singleton) VALUES (1)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS workbench_auth_sessions (
            token_hash BINARY(32) NOT NULL PRIMARY KEY,
            user_id BIGINT UNSIGNED NOT NULL,
            expires_at TIMESTAMP(3) NOT NULL,
            INDEX (user_id, expires_at),
            FOREIGN KEY (user_id) REFERENCES workbench_auth_users (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)


def _payload():
    result = request.get_json(silent=True)
    if not isinstance(result, dict):
        raise ValueError("请提交 JSON 对象。")
    return result


def _username(value):
    if not isinstance(value, str) or USERNAME.fullmatch(value.strip()) is None:
        raise ValueError("用户名需为 3 至 40 位字母、数字、下划线、点或短横线，并以字母或数字开头。")
    return value.strip().lower()


def _display_name(value, username):
    if value is None or value == "":
        return username
    if not isinstance(value, str) or len(value.strip()) > 80 or any(c in value for c in "\r\n\x00"):
        raise ValueError("显示名称最多 80 个字符。")
    return value.strip() or username


def _password(value):
    if not isinstance(value, str) or not 8 <= len(value) <= 128 or not value.strip():
        raise ValueError("密码需为 8 至 128 个字符。")
    return value


def _digest(token):
    return sha256(token.encode("ascii")).digest()


def _cookie_hash():
    token = request.cookies.get(SESSION_COOKIE, "")
    return _digest(token) if SESSION_TOKEN.fullmatch(token) else None


def _public_user(row):
    return {"id": row["id"], "username": row["username"], "displayName": row["display_name"],
            "role": row["role"], "active": bool(row["active"]),
            "isLeadAdmin": row["id"] == row["lead_admin_id"], "createdAt": as_iso(row["created_at"])}


USER_COLUMNS = "u.id, u.username, u.display_name, u.role, u.active, u.created_at, state.lead_admin_id"
USER_SOURCE = "FROM workbench_auth_users u JOIN workbench_auth_state state ON state.singleton = 1"


def _read_user(cursor, user_id):
    cursor.execute(f"SELECT {USER_COLUMNS} {USER_SOURCE} WHERE u.id = %s", (user_id,))
    return _public_user(cursor.fetchone())


def _new_session(cursor, user_id):
    token = secrets.token_urlsafe(32)
    cursor.execute("DELETE FROM workbench_auth_sessions WHERE user_id = %s AND expires_at <= UTC_TIMESTAMP(3)",
                   (user_id,))
    cursor.execute("""
        INSERT INTO workbench_auth_sessions (token_hash, user_id, expires_at)
        VALUES (%s, %s, DATE_ADD(UTC_TIMESTAMP(3), INTERVAL %s SECOND))
    """, (_digest(token), user_id, SESSION_SECONDS))
    return token


def _with_cookie(response, token):
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                        secure=request.is_secure, samesite="Strict", path="/")
    return response


class AuthError(Exception):
    def __init__(self, message, status, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class LoginThrottle:
    def __init__(self):
        self.lock = threading.Lock()
        self.attempts = OrderedDict()

    def reserve(self, username, client):
        limits = ((("account", username), ACCOUNT_ATTEMPTS), (("client", client), CLIENT_ATTEMPTS))
        with self.lock:
            now = time.monotonic()
            until = now - LOGIN_WINDOW
            while self.attempts and next(iter(self.attempts.values()))[-1] <= until:
                self.attempts.popitem(last=False)
            buckets = []
            retry_after = 0
            for key, limit in limits:
                attempts = self.attempts.get(key) or deque()
                while attempts and attempts[0] <= until:
                    attempts.popleft()
                if len(attempts) >= limit:
                    retry_after = max(retry_after, ceil(attempts[0] + LOGIN_WINDOW - now))
                buckets.append((key, attempts))
            if retry_after:
                raise AuthError("登录尝试过多，请稍后重试。", 429, retry_after)
            for key, attempts in buckets:
                attempts.append(now)
                self.attempts[key] = attempts
                self.attempts.move_to_end(key)
            while len(self.attempts) > 4096:
                self.attempts.popitem(last=False)

    def clear_account(self, username):
        with self.lock:
            self.attempts.pop(("account", username), None)


def _verify_admin_session(cursor, actor_id, account):
    # The account row is already locked by a management operation.
    if not account or not account["active"] or account["role"] != "admin":
        raise AuthError("管理员会话已失效，请重新登录。", 401)
    cursor.execute("""
        SELECT 1 FROM workbench_auth_sessions
        WHERE token_hash = %s AND user_id = %s AND expires_at > UTC_TIMESTAMP(3) FOR UPDATE
    """, (_cookie_hash(), actor_id))
    if cursor.fetchone() is None:
        raise AuthError("管理员会话已失效，请重新登录。", 401)


class Auth:
    def __init__(self, database, *, setup_code_required=False, setup_code=""):
        self.database = database
        self.setup_code_required = setup_code_required
        self.setup_code = setup_code.encode("utf-8")
        self.throttle = LoginThrottle()
        self.dummy_hash = generate_password_hash(secrets.token_hex(16))

    def setup_required(self):
        with self.database.session() as cursor:
            cursor.execute("SELECT lead_admin_id FROM workbench_auth_state WHERE singleton = 1")
            return cursor.fetchone()["lead_admin_id"] is None

    def current_user(self):
        if "workbench_auth_user" not in g:
            user = None
            token_hash = _cookie_hash()
            if token_hash is not None:
                with self.database.session() as cursor:
                    cursor.execute(f"""
                        SELECT {USER_COLUMNS} {USER_SOURCE}
                        JOIN workbench_auth_sessions session ON session.user_id = u.id
                        WHERE session.token_hash = %s AND session.expires_at > UTC_TIMESTAMP(3) AND u.active = TRUE
                    """, (token_hash,))
                    row = cursor.fetchone()
                if row:
                    user = _public_user(row)
            g.workbench_auth_user = user
        return g.workbench_auth_user

    def setup(self, payload):
        if not self.setup_required():
            raise AuthError("工作台已完成首次管理员设置。", 409)
        if self.setup_code_required:
            if not self.setup_code:
                raise AuthError("请联系部署人员配置首次设置码。", 503)
            provided = payload.get("setupCode")
            if (not isinstance(provided, str) or not 32 <= len(provided) <= 256
                    or not secrets.compare_digest(self.setup_code, provided.encode("utf-8", errors="replace"))):
                raise AuthError("首次设置码无效，请向部署人员确认。", 403)
        self.throttle.reserve("<setup>", request_client_address())
        username = _username(payload.get("username"))
        display_name = _display_name(payload.get("displayName"), username)
        password_hash = generate_password_hash(_password(payload.get("password")))
        with transaction(self.database) as cursor:
            cursor.execute("SELECT lead_admin_id FROM workbench_auth_state WHERE singleton = 1 FOR UPDATE")
            if cursor.fetchone()["lead_admin_id"] is not None:
                raise AuthError("工作台已完成首次管理员设置。", 409)
            cursor.execute("""
                INSERT INTO workbench_auth_users (username, display_name, password_hash, role)
                VALUES (%s, %s, %s, 'admin')
            """, (username, display_name, password_hash))
            user_id = cursor.lastrowid
            cursor.execute("UPDATE workbench_auth_state SET lead_admin_id = %s WHERE singleton = 1", (user_id,))
            token = _new_session(cursor, user_id)
            return _read_user(cursor, user_id), token

    def login(self, payload):
        username = _username(payload.get("username"))
        password = payload.get("password")
        if not isinstance(password, str) or not 1 <= len(password) <= 128:
            raise AuthError("用户名或密码不正确。", 401)
        self.throttle.reserve(username, request_client_address())
        with self.database.session() as cursor:
            cursor.execute("SELECT id, active, password_hash FROM workbench_auth_users WHERE username = %s", (username,))
            user = cursor.fetchone()
        stored_hash = user["password_hash"] if user else self.dummy_hash
        matches = check_password_hash(stored_hash, password)
        if not matches or not user or not user["active"]:
            raise AuthError("用户名或密码不正确。", 401)

        with transaction(self.database) as cursor:
            cursor.execute("SELECT active, password_hash FROM workbench_auth_users WHERE id = %s FOR UPDATE", (user["id"],))
            current = cursor.fetchone()
            if not current or not current["active"] or current["password_hash"] != stored_hash:
                raise AuthError("用户名或密码不正确。", 401)
            # Replacing a cookie revokes the old browser's session as well.
            if (old_token_hash := _cookie_hash()) is not None:
                cursor.execute("DELETE FROM workbench_auth_sessions WHERE token_hash = %s", (old_token_hash,))
            token = _new_session(cursor, user["id"])
            public = _read_user(cursor, user["id"])
        self.throttle.clear_account(username)
        return public, token

    def logout(self):
        token_hash = _cookie_hash()
        if token_hash is not None:
            with self.database.session() as cursor:
                cursor.execute("DELETE FROM workbench_auth_sessions WHERE token_hash = %s", (token_hash,))

    def admin(self):
        user = self.current_user()
        if user is None:
            raise AuthError("请先登录工作台。", 401)
        if user["role"] != "admin":
            raise AuthError("仅管理员可管理工作台用户。", 403)
        return user

    def users(self):
        self.admin()
        with self.database.session() as cursor:
            cursor.execute(f"SELECT {USER_COLUMNS} {USER_SOURCE} ORDER BY u.id")
            return [_public_user(row) for row in cursor.fetchall()]

    def create_user(self, payload):
        actor = self.admin()
        username = _username(payload.get("username"))
        display_name = _display_name(payload.get("displayName"), username)
        role = payload.get("role", "selector")
        if role not in ROLES:
            raise ValueError("请选择有效的用户角色。")
        if role == "admin" and not actor["isLeadAdmin"]:
            raise AuthError("只有首位管理员可以创建其他管理员。", 403)
        password_hash = generate_password_hash(_password(payload.get("password")))
        try:
            with transaction(self.database) as cursor:
                cursor.execute("SELECT active, role FROM workbench_auth_users WHERE id = %s FOR UPDATE", (actor["id"],))
                _verify_admin_session(cursor, actor["id"], cursor.fetchone())
                cursor.execute("""
                    INSERT INTO workbench_auth_users (username, display_name, password_hash, role)
                    VALUES (%s, %s, %s, %s)
                """, (username, display_name, password_hash, role))
                return _read_user(cursor, cursor.lastrowid)
        except pymysql.err.IntegrityError as error:
            if error.args and error.args[0] == 1062:
                raise AuthError("该用户名已存在。", 409) from None
            raise

    def update_user(self, user_id, payload):
        actor = self.admin()
        if not payload or payload.keys() - {"password", "active"}:
            raise ValueError("请选择要修改的密码或账号状态。")
        active = payload.get("active")
        if "active" in payload and type(active) is not bool:
            raise ValueError("请选择有效的账号状态。")
        password_hash = generate_password_hash(_password(payload["password"])) if "password" in payload else None
        token = None
        with transaction(self.database) as cursor:
            cursor.execute("""
                SELECT id, active, role FROM workbench_auth_users WHERE id IN (%s, %s) ORDER BY id FOR UPDATE
            """, (actor["id"], user_id))
            users = {row["id"]: row for row in cursor.fetchall()}
            current, target = users.get(actor["id"]), users.get(user_id)
            _verify_admin_session(cursor, actor["id"], current)
            if target is None:
                raise AuthError("没有找到该工作台用户。", 404)
            own_account = user_id == actor["id"]
            if target["role"] == "admin" and not (own_account or actor["isLeadAdmin"]):
                raise AuthError("只有首位管理员可以管理其他管理员。", 403)
            if own_account and active is False:
                raise AuthError("管理员不能停用自己的账号。", 400)
            cursor.execute("""
                UPDATE workbench_auth_users
                SET active = COALESCE(%s, active), password_hash = COALESCE(%s, password_hash)
                WHERE id = %s
            """, (active, password_hash, user_id))
            if active is False or password_hash is not None:
                cursor.execute("DELETE FROM workbench_auth_sessions WHERE user_id = %s", (user_id,))
                if own_account:
                    token = _new_session(cursor, user_id)
            return _read_user(cursor, user_id), token


def register_auth(app, database, *, setup_code_required=False, setup_code=""):
    auth = Auth(database, setup_code_required=setup_code_required, setup_code=setup_code)
    routes = Blueprint("workbench_auth", __name__, url_prefix="/api/auth")

    @routes.errorhandler(AuthError)
    def auth_error(error):
        if error.retry_after:
            response = jsonify(error=str(error), retryAfter=error.retry_after)
            response.headers["Retry-After"] = str(error.retry_after)
            return response, error.status
        return jsonify(error=str(error)), error.status

    @routes.errorhandler(ValueError)
    def auth_input_error(error):
        return jsonify(error=str(error)), 400

    @routes.get("/session")
    def session():
        user = auth.current_user()
        setup_required = user is None and auth.setup_required()
        response = {"user": user, "setupRequired": setup_required}
        if setup_required and auth.setup_code_required:
            response["setupCodeRequired"] = True
        return jsonify(response)

    @routes.post("/setup")
    def setup():
        user, token = auth.setup(_payload())
        return _with_cookie(jsonify(user=user, setupRequired=False), token)

    @routes.post("/login")
    def login():
        user, token = auth.login(_payload())
        return _with_cookie(jsonify(user=user, setupRequired=False), token)

    @routes.post("/logout")
    def logout():
        auth.logout()
        response = jsonify(user=None, setupRequired=auth.setup_required())
        response.delete_cookie(SESSION_COOKIE, httponly=True, secure=request.is_secure, samesite="Strict", path="/")
        return response

    @routes.get("/users")
    def users():
        return jsonify(users=auth.users())

    @routes.post("/users")
    def create_user():
        return jsonify(user=auth.create_user(_payload())), 201

    @routes.post("/users/<int:user_id>")
    def update_user(user_id):
        user, token = auth.update_user(user_id, _payload())
        response = jsonify(user=user)
        return _with_cookie(response, token) if token is not None else response

    app.register_blueprint(routes)
    return auth
