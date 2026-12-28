"""
Authentication service — cross-schema Postgres user lookup.

Reads from the shared database's AUTH_DB_SCHEMA users table.
Never writes to that table; all access is read-only.

Access is gated by two per-user flags on the shared users table:
  * is_app_user  — 1 if this account may use the shared app (login gate)
  * is_app_admin — 1 if this account is an administrator of the shared app
Both are INTEGER 0/1 (default 0) and fully independent — an account can
have either, both, or neither. Leash reads them; it never sets them
(the sibling 321Theater app owns writing them). With APP_ACCESS_ENFORCE on,
321Theater's user manager decides instead: see app_access.py.

If AUTH_DB_SCHEMA is empty (dev / SQLite), all functions return None
and the before_request hook skips authentication entirely.
"""
import logging
from typing import Optional

from werkzeug.security import generate_password_hash

logger = logging.getLogger(__name__)

# Pre-computed dummy hash used to normalize response time when a username
# is not found — prevents user enumeration via timing.
_DUMMY_HASH: str = generate_password_hash("__leash_dummy_not_a_real_password__")


def _schema(app) -> str:
    return (app.config.get("AUTH_DB_SCHEMA") or "").strip()


def get_user_by_username(username: str) -> Optional[dict]:
    from flask import current_app
    from app import db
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
        row = db.session.execute(sql, {"username": username}).mappings().first()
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
        row = db.session.execute(sql, {"user_id": user_id}).mappings().first()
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
    """Every shared account, for the Access page. Raises on a database error.

    can_sign_in / sign_in_reason: whether Leash lets the account in, and if not
    why (locked, pending, not_app_user, no_access).
    """
    from flask import current_app
    from app import db
    from app.services import app_access
    from sqlalchemy import text

    schema = _schema(current_app)
    if not schema:
        return []
    safe = schema.replace('"', '""')
    if app_access.enforced():
        rows = db.session.execute(text(f"""
            SELECT u.id, u.username, u.display_name, u.is_app_user, u.is_app_admin,
                   a.can_access, a.reason
            FROM "{safe}".users u
            LEFT JOIN "{safe}".app_access_check a ON a.user_id = u.id AND a.app_key = :key
            ORDER BY lower(u.username)
        """), {"key": app_access.app_key()}).mappings()
    else:
        rows = db.session.execute(text(f"""
            SELECT id, username, display_name, is_app_user, is_app_admin,
                   is_app_user AS can_access, 'not_app_user' AS reason
            FROM "{safe}".users
            ORDER BY lower(username)
        """)).mappings()
    return [{
        "id": r["id"],
        "username": r["username"],
        "display_name": r["display_name"] or r["username"],
        "is_app_user": bool(r["is_app_user"]),
        "is_app_admin": bool(r["is_app_admin"]),
        "can_sign_in": r["can_access"] == 1,
        "sign_in_reason": None if r["can_access"] == 1 else r["reason"] or "no_access",
    } for r in rows]


def dummy_password_check() -> None:
    """
    Run a bcrypt/scrypt check against a dummy hash.

    Call this when a username is not found so the response time matches a
    failed password check and attackers cannot enumerate valid usernames.
    """
    from werkzeug.security import check_password_hash
    check_password_hash(_DUMMY_HASH, "not_a_real_password_probe")
