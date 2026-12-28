"""
Leash's connection to the 321Theater user manager ("Connected Apps").

theater_access.py is 321Theater's own client, copied unchanged. This module
sets it up for Leash. Its init_flask() guard is not used: the sign-in hook in
app/routes/auth.py asks for the answer itself, so that /api/v1 stays on its API
key, API calls get JSON, and Leash's own profiles (access.py) come after it.

APP_ACCESS_ENFORCE decides who answers "may this account open Leash?":
  off  the is_app_user / is_app_admin flags, as before. Leash registers itself
       and logs who the user manager would refuse.
  on   the user manager only. No answer from it is never a yes.
"""
import logging
import time

from flask import current_app
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.services.theater_access import Access, AccessUnavailable, TheaterAccess

logger = logging.getLogger(__name__)

_EXT = "theater_access"
_REPORT_EVERY_S = 600      # one log line per user and reason
_REPORT_BACKOFF_S = 300    # after an error, while only reporting


def init_app(app) -> None:
    """Put Leash in the shared app list. Never stops Leash while only reporting."""
    schema = (app.config.get("AUTH_DB_SCHEMA") or "").strip()
    if not schema:
        return
    from app.__version__ import __version__

    # Own connections: the check must not touch the request's transaction, and
    # must give up after a few seconds.
    engine = create_engine(
        app.config["SQLALCHEMY_DATABASE_URI"], poolclass=NullPool,
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=5000"})
    try:
        client = TheaterAccess(
            engine.raw_connection, app.config["APP_ACCESS_KEY"], app.config["APP_ACCESS_NAME"],
            description="Routes NDI video sources to BirdDog receivers.",
            url=app.config["LEASH_URL"], version=__version__, shared_schema=schema)
    except ValueError as e:
        if app.config["APP_ACCESS_ENFORCE"]:
            raise RuntimeError(f"APP_ACCESS_ENFORCE is on, but the settings are wrong: {e}") from e
        logger.error("app access: not connected to the user manager: %s", e)
        return
    app.extensions[_EXT] = client
    client.register()


def enforced() -> bool:
    return bool(current_app.config.get("APP_ACCESS_ENFORCE"))


def app_key() -> str:
    return current_app.config["APP_ACCESS_KEY"]


def check(user_id, fresh: bool = False) -> Access:
    """The user manager's answer, at most 30 seconds old. Raises
    AccessUnavailable when there is none."""
    client = current_app.extensions.get(_EXT)
    if client is None:
        raise AccessUnavailable("not set up")
    try:
        user_id = int(user_id)     # a sister app may have stored it as text
    except (TypeError, ValueError):
        pass                       # check() answers "unknown"
    answer = client.check(user_id, fresh=fresh)
    if not fresh and answer.allowed and answer.must_change_password:
        # The user can have set the new password just now.
        answer = client.check(user_id, fresh=True)
    return answer


def refusal(answer: Access) -> str | None:
    """Why this answer keeps a person out, or None when they may come in."""
    if not answer.allowed:
        return answer.reason
    return "must_change_password" if answer.must_change_password else None


_reported: dict = {}
_report_after = 0.0


def report(user_id, username) -> None:
    """Not enforcing yet: log a user who gets in now and would be refused."""
    global _report_after
    now = time.monotonic()
    if current_app.extensions.get(_EXT) is None or now < _report_after:
        return
    try:
        reason = refusal(check(user_id))
    except AccessUnavailable as e:
        _report_after = now + _REPORT_BACKOFF_S
        logger.warning("app access: no answer from the user manager (%s); nobody is refused, "
                       "APP_ACCESS_ENFORCE is off", e)
        return
    key = (user_id, reason)
    if reason and now - _reported.get(key, -_REPORT_EVERY_S) >= _REPORT_EVERY_S:
        _reported[key] = now
        logger.warning("access refused app=%s user_id=%s username=%r reason=%s enforce=False",
                       app_key(), user_id, username, reason)
