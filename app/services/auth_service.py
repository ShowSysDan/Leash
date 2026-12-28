"""
Authentication service — cross-schema Postgres user lookup.

Reads from the shared database's AUTH_DB_SCHEMA users table.
Never writes to that table; all access is read-only.

Who gets in, and who is an administrator, is decided by one of two rules:

APP_ACCESS_ENFORCE=1: 321Theater's answer for this app (Connected Apps), see
app_access.py and theater_answer().

Otherwise (the default) two per-user flags on the shared users table, while the
log says where 321Theater's answer differs:
  * is_app_user  — 1 if this account may use the shared app (login gate)
  * is_app_admin — 1 if this account is an administrator of the shared app
Both are INTEGER 0/1 (default 0) and fully independent — an account can
have either, both, or neither. Leash reads them; it never sets them
(the sibling 321Theater app owns writing them).

If AUTH_DB_SCHEMA is empty (dev / SQLite), all functions return None
and the before_request hook skips authentication entirely.
"""
import logging
from typing import Optional

from werkzeug.security import generate_password_hash

from app.services.app_access import (
    ENFORCE_KEY, AccessUnavailable, AppAccess, parse_enforce,
)

logger = logging.getLogger(__name__)

# Pre-computed dummy hash used to normalize response time when a username
# is not found — prevents user enumeration via timing.
_DUMMY_HASH: str = generate_password_hash("__leash_dummy_not_a_real_password__")


def _schema(app) -> str:
    return (app.config.get("AUTH_DB_SCHEMA") or "").strip()


def limit_connect_wait(app) -> None:
    """Before the pool is made: 5 s to connect, when 321Theater decides."""
    uri = app.config.get("SQLALCHEMY_DATABASE_URI") or ""
    if _schema(app) and uri.startswith("postgresql") and parse_enforce(app.config.get(ENFORCE_KEY))[0]:
        options = dict(app.config.get("SQLALCHEMY_ENGINE_OPTIONS") or {})
        options["connect_args"] = {"connect_timeout": 5, **options.get("connect_args", {})}
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = options


def init_app_access(app) -> None:
    """Connect Leash to 321Theater's user manager. Never stops the app; without
    sign-in there is nothing to check and nothing is registered."""
    from app.services.audit_log import app_access as notify

    schema = _schema(app)
    if not schema:
        return
    enforce, problem = parse_enforce(app.config.get(ENFORCE_KEY))
    app.config[ENFORCE_KEY] = enforce
    if problem:
        logger.warning("auth: %s", problem)

    def connect():
        # Its own short connection: the pool has no timeouts.
        import psycopg2
        from sqlalchemy.engine import make_url
        url = make_url(app.config["SQLALCHEMY_DATABASE_URI"]).set(drivername="postgresql")
        return psycopg2.connect(url.render_as_string(hide_password=False),
                                connect_timeout=5, options="-c statement_timeout=5000")

    try:
        gate = AppAccess(
            connect, app.config["APP_ACCESS_KEY"], app.config["APP_ACCESS_NAME"],
            description="Controls the BirdDog NDI PLAY receivers: sources, groups, layouts, "
                        "snapshots and schedules.",
            url=app.config.get("APP_URL"), version=app.config["LEASH_VERSION"],
            shared_schema=schema, enforce=enforce,
            notify=lambda event, **fields: notify(event, enforce, **fields))
    except ValueError as exc:            # a schema name or app key 321Theater can't have
        logger.error("auth: not connected to 321Theater: %s", exc)
        return
    app.extensions["app_access"] = gate
    gate.start()


def enforcing() -> bool:
    """Does 321Theater decide (True), or the is_app_* flags (False)?"""
    from flask import current_app
    return bool(_schema(current_app)) and current_app.config.get(ENFORCE_KEY) is True


def theater_answer(user_id, username: str = "", old_admin: bool = False, fresh: bool = False):
    """321Theater's answer (allowed, is_admin, reason, ...), or None when the
    is_app_* flags decide; then call it only for a user those let in. Raises
    AccessUnavailable when 321Theater decides but can't be asked."""
    from flask import current_app
    gate = current_app.extensions.get("app_access")
    if gate is None:
        if enforcing():
            raise AccessUnavailable("not connected")
        return None
    return gate.decide(user_id, username, old_admin=old_admin, fresh=fresh)


def _directory(sql, params=None) -> list:
    """Rows from the shared schema. When 321Theater decides, on a connection of
    its own with a time limit, so that a database that hangs gives a 503."""
    from app import db
    if not enforcing():
        return db.session.execute(sql, params or {}).mappings().all()
    with db.engine.begin() as conn:
        limit_wait(conn)
        return conn.execute(sql, params or {}).mappings().all()


def limit_wait(conn) -> None:
    """5 s per statement until the end of this transaction, when 321Theater decides."""
    from sqlalchemy import text
    if enforcing():
        conn.execute(text("SET LOCAL statement_timeout = 5000"))


def get_user_by_username(username: str) -> Optional[dict]:
    from flask import current_app
    from sqlalchemy import text

    schema = _schema(current_app)
    if not schema:
        return None

    safe = schema.replace('"', '""')
    try:
        sql = text(f"""
            SELECT id, username, password_hash, display_name, role, is_readonly,
                   is_app_user, is_app_admin, must_change_password
            FROM "{safe}".users
            WHERE username = :username
            LIMIT 1
        """)
        row = next(iter(_directory(sql, {"username": username})), None)
        if row is None:
            return None
        d = dict(row)
        d["display_name"] = d.get("display_name") or d["username"]
        d["is_app_user"] = bool(d.get("is_app_user"))
        d["is_app_admin"] = bool(d.get("is_app_admin"))
        d["must_change_password"] = bool(d.get("must_change_password"))
        return d
    except Exception:
        logger.exception("auth_service: failed to query user %r", username)
        if enforcing():
            raise AccessUnavailable("users")
        return None


def refresh_user_flags(user_id: int, raise_on_error: bool = False) -> Optional[dict]:
    """Re-read a user's access flags.

    Returns {id, is_app_user, is_app_admin, must_change_password} or None if
    the user is gone / DB unreachable. Used by the periodic session re-check so
    a revoked is_app_user / is_app_admin flag takes effect without re-login.
    With raise_on_error, a database error is raised instead of returning None,
    so the caller can tell "user deleted" from "directory unreachable".
    """
    from flask import current_app
    from app import db
    from sqlalchemy import text

    schema = _schema(current_app)
    if not schema:
        return None

    safe = schema.replace('"', '""')
    try:
        sql = text(f"""
            SELECT id, is_app_user, is_app_admin, must_change_password
            FROM "{safe}".users
            WHERE id = :user_id
            LIMIT 1
        """)
        row = next(iter(_directory(sql, {"user_id": user_id})), None)
        if row is None:
            return None
        d = dict(row)
        d["is_app_user"] = bool(d.get("is_app_user"))
        d["is_app_admin"] = bool(d.get("is_app_admin"))
        d["must_change_password"] = bool(d.get("must_change_password"))
        return d
    except Exception:
        logger.exception("auth_service: failed to refresh flags for user_id=%d", user_id)
        db.session.rollback()
        if raise_on_error:
            raise
        return None


def list_users() -> list[dict]:
    """Every shared account, for the Access page. Raises on a database error."""
    from flask import current_app
    from sqlalchemy import text

    schema = _schema(current_app)
    if not schema:
        return []
    safe = schema.replace('"', '""')
    rows = _directory(text(f"""
        SELECT id, username, display_name, is_app_user, is_app_admin
        FROM "{safe}".users
        ORDER BY lower(username)
    """))
    return [{
        "id": r["id"],
        "username": r["username"],
        "display_name": r["display_name"] or r["username"],
        "is_app_user": bool(r["is_app_user"]),
        "is_app_admin": bool(r["is_app_admin"]),
    } for r in rows]


def list_accounts() -> list[dict]:
    """list_users() for the Access page: when 321Theater decides, is_app_user
    and is_app_admin hold its answer for Leash, and sign_in_reason says why not.
    Raises AccessUnavailable (503)."""
    from flask import current_app
    from sqlalchemy import text

    if not enforcing():
        return list_users()
    try:
        users = list_users()
        safe = _schema(current_app).replace('"', '""')
        answers = {r["user_id"]: r for r in _directory(text(f"""
            SELECT user_id, can_access, is_admin, reason, must_change_password
            FROM "{safe}".app_access_check
            WHERE app_key = :key
        """), {"key": current_app.config["APP_ACCESS_KEY"]})}
        for user in users:
            row = answers.get(user["id"])
            user["is_app_user"] = row is not None and row["can_access"] == 1
            user["is_app_admin"] = row is not None and row["is_admin"] == 1
            user["sign_in_reason"] = row["reason"] if row is not None else "no_access"
            if user["is_app_user"] and row["must_change_password"] == 1:
                user["sign_in_reason"] = "must_change_password"     # let in once it is changed
    except Exception as exc:
        logger.exception("auth_service: failed to list the accounts")
        raise AccessUnavailable("accounts") from exc
    return users


def dummy_password_check() -> None:
    """
    Run a bcrypt/scrypt check against a dummy hash.

    Call this when a username is not found so the response time matches a
    failed password check and attackers cannot enumerate valid usernames.
    """
    from werkzeug.security import check_password_hash
    check_password_hash(_DUMMY_HASH, "not_a_real_password_probe")
