"""
Authentication blueprint — login / logout and app-wide before_request hooks.

Authentication is only enforced when AUTH_DB_SCHEMA is set in config.
Leave it empty (the default) to run without auth (dev / SQLite).

Protected: every route except /login, /logout, static files, and the
external API at /api/v1/* (which has its own API-key auth).

Rate limiting: 15 POST attempts / minute per IP on /login.
"""
import hashlib
import logging
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import (
    Blueprint,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash

from app.extensions import limiter
from app.services import access
from app.services.audit_log import access_denied
from app.services.auth_service import (
    AccessUnavailable,
    dummy_password_check,
    enforcing,
    get_user_by_username,
    refresh_user_flags,
    theater_answer,
)
from app.services.session_service import rotate_sid

auth_bp = Blueprint("auth", __name__)
logger = logging.getLogger(__name__)

_PUBLIC_ENDPOINTS = frozenset({"auth.login", "auth.login_post", "auth.logout", "static"})

# With APP_ACCESS_ENFORCE=1, 321Theater's answer for Leash decides who gets in
# and who is an administrator (theater_answer(), asked on every request and never
# kept in the session). "is_app_user" / "is_app_admin" in g.current_user are then
# that answer.
#
# Otherwise access is gated by two independent per-user flags on the shared users table:
#   * is_app_user  — the login gate; any account with this set may log in.
#                    What it may do after that is Leash's own business: see
#                    app/services/access.py.
#   * is_app_admin — marks an administrator of the shared app. Captured into
#                    the session and exposed via admin_required / templates so
#                    individual pages can be locked down to admins. The two
#                    flags are independent (no "admin implies user"), so an
#                    account needs is_app_user to log in *and* is_app_admin to
#                    reach anything guarded by admin_required.

# State-changing methods that must carry a non-simple Content-Type so the
# browser is forced into a CORS preflight (which we don't allow) before the
# request can be sent cross-origin. Blocks form-submission CSRF against the
# session-authenticated /api/* endpoints.
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SAFE_API_CONTENT_TYPES = ("application/json",)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _auth_enabled() -> bool:
    return bool(current_app.config.get("AUTH_DB_SCHEMA", "").strip())


def _wants_json() -> bool:
    return request.is_json or request.path.startswith("/api/")


def _is_public_endpoint() -> bool:
    ep = request.endpoint or ""
    # External API has its own key-based auth
    return ep in _PUBLIC_ENDPOINTS or ep.startswith("v1.")


def _ua_hash() -> str:
    ua = request.headers.get("User-Agent", "")
    return hashlib.sha256(ua.encode()).hexdigest()[:16]


def _redirect_to_login():
    return redirect(url_for("auth.login", next=request.path))


def _populate_session(user: dict) -> None:
    session.clear()  # session fixation protection (drops pre-auth state)
    # Under DB-backed sessions, also mint a fresh sid so the post-auth
    # cookie value differs from anything the client carried before login.
    # No-op under Flask's default signed-cookie sessions.
    rotate_sid(session)
    session.permanent = True
    session["logged_in"] = True
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session["is_app_user"] = bool(user.get("is_app_user"))
    session["is_app_admin"] = bool(user.get("is_app_admin"))
    # Keys the sister apps read (SHARED_AUTH.md): role under both names.
    session["role"] = session["user_role"] = user.get("role") or "user"
    session["is_readonly"] = bool(user.get("is_readonly"))
    session["_role_checked_at"] = datetime.utcnow().timestamp()
    session["display_name"] = user.get("display_name") or user["username"]
    session["must_change_password"] = bool(user.get("must_change_password"))
    session["login_time"] = datetime.utcnow().isoformat()
    session["last_role_refresh"] = datetime.utcnow().isoformat()
    session["ip"] = request.remote_addr
    session["user_agent_hash"] = _ua_hash()
    session["_csrf_token"] = secrets.token_hex(32)
    session[_VERDICT_KEY] = _verdict(user)


# A session may have been made by a sister app (QSYSRadio, Spot, ...): it has
# user_id but none of Leash's own keys, and its flags are that app's business.
# Leash keeps its own verdict under session["leash"] and re-reads the user
# when it is missing, for another user, or older than 5 minutes. A user
# without Leash access gets a 403 and stays signed in to the other apps.
_VERDICT_KEY = "leash"
_RECHECK = timedelta(minutes=5)


def _verdict(user: dict) -> dict:
    return {
        "uid": user["id"],
        "at": datetime.utcnow().isoformat(),
        "allowed": bool(user.get("is_app_user")),
        "admin": bool(user.get("is_app_admin")),
        "must_change_password": bool(user.get("must_change_password")),
    }


_DOWN = "Sign-in is unavailable: Leash cannot read the user directory."
_NO_ACCESS = "Your account does not have access to Leash. Ask an administrator to enable it."
_CHANGE_PASSWORD = "Your password must be changed. Set a new one in 321Theater first, then come back."
# 321Theater's reasons that have their own message. Anything else: _NO_ACCESS.
_REFUSED = {
    "locked": "Your account is locked. Ask an administrator.",
    "pending": "Your account is waiting for approval by an administrator.",
    "must_change_password": _CHANGE_PASSWORD,
}


class _AuthDBDown(Exception):
    pass


def _current_verdict():
    """Who is signed in and may they use Leash, or None when nobody is signed in.
    Raises _AuthDBDown when that can't be read (fail closed)."""
    if enforcing() and getattr(session, "db_down", False):
        raise _AuthDBDown()
    verdict = _flag_verdict()
    if verdict is None or not (enforcing() or verdict["allowed"]):
        return verdict
    try:
        answer = theater_answer(verdict["uid"], session.get("username") or "", old_admin=verdict["admin"])
    except AccessUnavailable:
        raise _AuthDBDown()
    if answer is None:
        return verdict
    # A copy: the answer must not end up in the session.
    return {**verdict, "allowed": answer.allowed, "admin": answer.is_admin,
            "must_change_password": answer.reason == "must_change_password",
            "reason": answer.reason}


def _flag_verdict():
    """The verdict of the is_app_* flags, or None when nobody is signed in.
    Raises _AuthDBDown when the user directory can't be read (fail closed)."""
    uid = session.get("user_id")
    if not uid:
        return None
    v = session.get(_VERDICT_KEY)
    fresh = False
    if isinstance(v, dict) and v.get("uid") == uid:
        try:
            fresh = datetime.utcnow() - datetime.fromisoformat(v.get("at", "")) < _RECHECK
        except (TypeError, ValueError):
            fresh = False
    if fresh:
        return v
    try:
        info = refresh_user_flags(int(uid), raise_on_error=True)
    except Exception:
        raise _AuthDBDown()
    if info is None:              # account deleted: the shared session is void everywhere
        session.clear()
        return None
    v = session[_VERDICT_KEY] = _verdict(info)
    session["last_role_refresh"] = v["at"]
    return v


# ---------------------------------------------------------------------------
# Decorators (also exported via _helpers.py)
# ---------------------------------------------------------------------------

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if _auth_enabled() and not session.get("user_id"):
            if request.is_json:
                return jsonify({"error": "Authentication required"}), 401
            return _redirect_to_login()
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    """Require the is_app_admin flag; also enforces login via login_required."""
    @wraps(f)
    def _admin_check(*args, **kwargs):
        if _auth_enabled() and not (g.get("current_user") or {}).get("is_app_admin"):
            if _wants_json():
                return jsonify({"error": "Admin access required"}), 403
            flash("You need admin access to do that.", "danger")
            return redirect(url_for("main.index"))
        return f(*args, **kwargs)
    return login_required(_admin_check)


# ---------------------------------------------------------------------------
# App-wide before_request hooks (registered by init_auth)
# ---------------------------------------------------------------------------

def _register_before_request(app) -> None:

    @app.before_request
    def _check_login():
        if not _auth_enabled() or _is_public_endpoint():
            return None

        change_password = False
        try:
            verdict = _current_verdict()
        except _AuthDBDown:
            logger.error("auth: user directory unreachable — refusing %s", request.path)
            if _wants_json():
                return jsonify({"error": "Sign-in unavailable"}), 503
            return _DOWN, 503
        if verdict is None:
            if request.is_json:
                return jsonify({"error": "Authentication required"}), 401
            return _redirect_to_login()
        if not verdict["allowed"]:
            msg = _REFUSED.get(verdict.get("reason"), _NO_ACCESS)
            if not enforcing():           # otherwise ACCESS_REFUSED is in the audit log
                logger.warning("auth: %r has no Leash access (is_app_user not set)", session.get("username"))
            else:
                change_password = verdict["must_change_password"]
            if _wants_json():
                return jsonify({"error": msg}), 403
            return render_template("login.html", next="", denied=msg, change_password=change_password), 403

        g.current_user = {
            "id": session.get("user_id"),
            "username": session.get("username"),
            "display_name": session.get("display_name"),
            "is_app_user": bool(verdict["allowed"]),
            "is_app_admin": bool(verdict["admin"]),
            "must_change_password": bool(verdict["must_change_password"]),
        }

        g.access = acc = access.load(verdict["uid"], bool(verdict["admin"]))
        if acc.level == "none":
            logger.warning("auth: %r has no Leash access profile", session.get("username"))
            msg = "Your account has no access to Leash yet. Ask a Leash administrator to set it up."
            if _wants_json():
                return jsonify({"error": msg}), 403
            return render_template("login.html", next="", denied=msg), 403
        # endpoint None = unknown URL; let Flask answer 404/405.
        if request.endpoint and not acc.allows(request.endpoint):
            access_denied(request.endpoint, request.path)
            msg = "You don't have permission to do that."
            if _wants_json():
                return jsonify({"error": msg}), 403
            flash(msg, "danger")
            return redirect(url_for("main.index"))

    @app.before_request
    def _csrf_check():
        # 1) Login form: explicit double-submit token check.
        if request.method == "POST" and (request.endpoint or "") == "auth.login_post":
            if enforcing() and getattr(session, "db_down", False):
                return _DOWN, 503
            token = request.form.get("csrf_token", "")
            expected = session.get("_csrf_token", "")
            if not expected or not secrets.compare_digest(token, expected):
                flash("Invalid form token — please try again.", "danger")
                return redirect(url_for("auth.login"))
            return None

        # 2) Session-authenticated /api/* endpoints: refuse state-changing
        # requests that don't declare Content-Type: application/json. Simple
        # cross-origin form submissions can only set application/x-www-form-
        # urlencoded, multipart/form-data, or text/plain, so requiring JSON
        # forces a CORS preflight (which we never answer) before the browser
        # will dispatch a hostile request.  /api/v1/* has its own API-key
        # auth and no session cookie, so it is exempt.
        if request.method not in _STATE_CHANGING_METHODS:
            return None
        path = request.path or ""
        if not path.startswith("/api/") or path.startswith("/api/v1/"):
            return None
        # No body at all → safe for CSRF since browsers always send a
        # Content-Type when there is one. Skip the check so endpoints like
        # bodyless DELETE keep working from in-app fetch().
        ctype = (request.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if not ctype and request.content_length in (None, 0):
            return None
        if not any(ctype == ok for ok in _SAFE_API_CONTENT_TYPES):
            return jsonify({
                "error": "Refusing state-changing request: Content-Type must be application/json",
            }), 415
        return None

    @app.context_processor
    def _inject_auth():
        return {
            "current_user": g.get("current_user") or {},
            "access": access.current(),
            "auth_enabled": _auth_enabled(),
            "theater_url": current_app.config.get("THEATER_URL", ""),
            "auth_forgot_url": current_app.config.get("AUTH_FORGOT_PASSWORD_URL", ""),
        }


def init_auth(app) -> None:
    @app.errorhandler(AccessUnavailable)
    def _no_answer(_exc):
        return (jsonify({"error": "Sign-in unavailable"}) if _wants_json() else _DOWN), 503

    _register_before_request(app)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@auth_bp.route("/login", methods=["GET"])
def login():
    if enforcing() and getattr(session, "db_down", False):
        return _DOWN, 503         # a new cookie here would end the shared session
    if session.get("user_id"):
        return redirect(url_for("main.index"))
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_hex(32)
    return render_template("login.html", next=request.args.get("next", ""))


@auth_bp.route("/login", methods=["POST"])
@limiter.limit("15 per minute")
def login_post():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    next_url = request.form.get("next", "").strip()

    def fail(msg: str, code: int = 401):
        flash(msg, "danger")
        return render_template("login.html", next=next_url), code

    if not username or not password:
        return fail("Username and password are required.", 400)

    try:
        user = get_user_by_username(username)
    except AccessUnavailable:             # only when 321Theater decides
        return fail(_DOWN, 503)

    if user is None:
        dummy_password_check()
        logger.warning("auth: login attempt for unknown user %r from %s", username, request.remote_addr)
        return fail("Invalid username or password.")

    if not check_password_hash(user["password_hash"], password):
        logger.warning("auth: bad password for user %r from %s", username, request.remote_addr)
        return fail("Invalid username or password.")

    is_admin = bool(user.get("is_app_admin"))
    if enforcing():
        try:
            answer = theater_answer(user["id"], username, fresh=True)
        except AccessUnavailable:
            return fail(_DOWN, 503)
        if not answer.allowed:
            return fail(_REFUSED.get(answer.reason, _NO_ACCESS), 403)
        is_admin = answer.is_admin
    elif not user.get("is_app_user"):
        logger.warning("auth: login denied for user %r — is_app_user flag not set", username)
        return fail("Your account does not have access to Leash.", 403)
    else:
        theater_answer(user["id"], username, old_admin=is_admin)     # only for the log

    _populate_session(user)
    logger.info(
        "auth: user %r logged in from %s (admin=%s)",
        username, request.remote_addr, is_admin,
    )

    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return redirect(next_url)
    return redirect(url_for("main.index"))


@auth_bp.route("/logout")
def logout():
    username = session.get("username", "unknown")
    session.clear()
    logger.info("auth: user %r logged out", username)
    flash("You have been logged out.", "info")
    return redirect(url_for("auth.login"))
