"""
321Theater's user manager deciding who gets in (APP_ACCESS_ENFORCE).
Needs the same scratch database as test_access.py.
"""
import logging

import pytest
from sqlalchemy import text

from test_access import (  # noqa: F401  (app, device, world are fixtures)
    ADMIN, LIM, NEW, OFF, OLD, SCHED, URL, app, device, fire, grant, login, world)

pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")


def sql(app, statement, **params):
    from app import db
    with app.app_context():
        rows = db.session.execute(text(statement), params)
        out = rows.mappings().all() if rows.returns_rows else None
        db.session.commit()
        return out


def allow(app, *users):
    for u in users:
        sql(app, "INSERT INTO shared.app_access VALUES ('leash', :u)", u=u)
    forget(app)


def forget(app):
    """Skip the 30 seconds an answer is kept."""
    app.extensions["theater_access"]._cache.clear()


def try_login(app, name, password="pw"):
    """Like login(), but for a login that is refused."""
    c = app.test_client()
    c.get("/login")
    token = sql(app, "SELECT data::json->>'_csrf_token' AS t FROM shared.app_sessions"
                     " ORDER BY created_at DESC LIMIT 1")[0]["t"]
    return c.post("/login", data={"username": name, "password": password, "csrf_token": token})


@pytest.fixture
def enforced(world):
    world.config["APP_ACCESS_ENFORCE"] = True
    allow(world, ADMIN, OLD, LIM)
    return world


@pytest.fixture
def no_database(monkeypatch):
    def stop(app):
        def refuse():
            raise OSError("down")
        monkeypatch.setattr(app.extensions["theater_access"], "_connect", refuse)
        forget(app)
    return stop


def test_registers_itself(world):
    from app.__version__ import __version__
    row, = sql(world, "SELECT * FROM shared.app_registry")
    assert (row["app_key"], row["name"], row["version"]) == ("leash", "Leash", __version__)
    assert sql(world, "SELECT * FROM shared.app_access") == []


# ── Not enforcing: exactly as before, plus a log line ─────────────────────

def test_report_only_refuses_nobody(world, caplog):
    from app.services import app_access
    app_access._reported.clear()
    c = login(world, "old")
    assert c.get("/").status_code == 200
    assert c.get("/api/receivers").status_code == 200
    lines = [r.getMessage() for r in caplog.records if "access refused" in r.getMessage()]
    assert len(lines) == 1 and "reason=no_access enforce=False" in lines[0]
    assert try_login(world, "off").status_code == 403


def test_report_only_works_with_an_older_321theater(world, caplog):
    c = login(world, "admin")
    sql(world, "DROP VIEW shared.app_access_check; DROP TABLE shared.app_access, shared.app_registry")
    forget(world)
    from app.services import app_access
    app_access._report_after = 0.0
    app_access.init_app(world)                       # starts
    assert c.get("/access").status_code == 200
    assert c.get("/").status_code == 200
    assert login(world, "old").get("/").status_code == 200
    assert sum("no answer from the user manager" in r.getMessage() for r in caplog.records) == 1
    app_access._report_after = 0.0


# ── Enforcing (APP_ACCESS_GUIDE.md, section 7) ────────────────────────────

def test_who_gets_in(enforced):
    assert login(enforced, "old").get("/").status_code == 200
    assert login(enforced, "old").get("/api/access/users").status_code == 403
    assert login(enforced, "admin").get("/api/access/users").status_code == 200
    assert try_login(enforced, "new").status_code == 403


def test_app_admin_does_not_need_app_user_but_does_need_access(enforced):
    sql(enforced, "UPDATE shared.users SET is_app_admin = 1 WHERE id = :u", u=OFF)
    assert try_login(enforced, "off").status_code == 403
    allow(enforced, OFF)
    assert login(enforced, "off").get("/api/access/users").status_code == 200


def test_access_without_app_user_is_refused(enforced):
    allow(enforced, OFF)
    assert try_login(enforced, "off").status_code == 403


def test_leash_profile_still_applies(enforced):
    """Selected in 321Theater, but not set up on Leash's own Access page."""
    allow(enforced, NEW)
    assert login(enforced, "new").get("/").status_code == 403
    grant(enforced, user=NEW)
    assert [r["id"] for r in login(enforced, "new").get("/api/receivers").json] == [1, 2]


@pytest.mark.parametrize("change, message", [
    ("DELETE FROM shared.app_access WHERE user_id = 2", b"does not have access"),
    ("DELETE FROM shared.app_registry", b"does not have access"),
    ("UPDATE shared.users SET is_app_user = 0 WHERE id = 2", b"does not have access"),
    ("UPDATE shared.users SET locked = 1 WHERE id = 2", b"is locked"),
    ("UPDATE shared.users SET pending = 1 WHERE id = 2", b"waiting for approval"),
    ("UPDATE shared.users SET must_change_password = 1 WHERE id = 2", b"temporary password"),
])
def test_open_session_and_login_are_refused(enforced, change, message):
    enforced.config.update(THEATER_URL="https://theater.test",
                           AUTH_FORGOT_PASSWORD_URL="https://theater.test/pw")
    c = login(enforced, "old")
    assert c.get("/").status_code == 200
    sql(enforced, change)
    forget(enforced)
    page = c.get("/")
    assert page.status_code == 403 and message in page.data
    assert (b"theater.test/pw" in page.data) == (b"temporary" in message)
    assert b'href="https://theater.test' in page.data
    api = c.get("/api/receivers")
    assert api.status_code == 403 and message.decode() in api.json["error"]
    # Still signed in to the other apps, and no redirect loop.
    assert sql(enforced, "SELECT 1 FROM shared.app_sessions WHERE user_id = 2")
    assert try_login(enforced, "old").status_code == 403
    # A wrong password doesn't tell what is wrong with the account.
    wrong = try_login(enforced, "old", "nope")
    assert wrong.status_code == 401 and message not in wrong.data


def test_new_password_opens_leash_at_once(enforced):
    c = login(enforced, "old")
    sql(enforced, "UPDATE shared.users SET must_change_password = 1 WHERE id = 2")
    forget(enforced)
    assert c.get("/").status_code == 403
    sql(enforced, "UPDATE shared.users SET must_change_password = 0 WHERE id = 2")
    assert c.get("/").status_code == 200


def test_answer_is_not_kept_in_the_session(enforced):
    """A session from before the switch, or from a sister app, proves nothing."""
    enforced.config["APP_ACCESS_ENFORCE"] = False
    c = login(enforced, "new")
    enforced.config["APP_ACCESS_ENFORCE"] = True
    assert b"does not have access" in c.get("/").data


@pytest.mark.parametrize("user_id, status", [('2', 200), ('"2"', 200), ('4', 403), ('"x"', 403)])
def test_session_of_a_sister_app(enforced, user_id, status):
    sql(enforced, "INSERT INTO shared.app_sessions (sid, data, expires_at)"
                  " VALUES (:s, :d, now() + interval '1 day')",
        s="s" * 30, d='{"user_id": %s, "username": "u"}' % user_id)
    c = enforced.test_client()
    c.set_cookie("session", "s" * 30)
    assert c.get("/").status_code == status


def test_no_answer_is_a_503(enforced, no_database):
    c = login(enforced, "old")
    no_database(enforced)
    assert c.get("/").status_code == 503
    assert c.get("/api/receivers").status_code == 503
    assert try_login(enforced, "old").status_code == 503
    assert enforced.test_client().get("/api/v1/receivers").status_code == 200    # its own key


def test_unreadable_session_store_is_a_503(world, monkeypatch):
    c = login(world, "old")
    iface = world.session_interface
    good = iface._qschema
    iface._qschema = '"gone"'
    r = c.get("/")
    assert r.status_code == 503 and "Set-Cookie" not in r.headers
    iface._qschema = good
    assert c.get("/").status_code == 200             # still signed in


def test_schedules_follow_the_user_manager(enforced, device, no_database):
    grant(enforced, "schedules_create")
    sid = login(enforced, "lim").post("/api/schedules", json=SCHED).json["id"]
    assert fire(enforced, sid)[0].startswith("OK: 2/2")
    sql(enforced, "UPDATE shared.users SET must_change_password = 1 WHERE id = 3")
    assert fire(enforced, sid)[0].startswith("OK: 2/2")
    sql(enforced, "DELETE FROM shared.app_access WHERE user_id = 3")
    device.clear()
    assert fire(enforced, sid)[0].startswith("SKIPPED")
    no_database(enforced)
    from app.services import access
    from app.services.theater_access import AccessUnavailable
    with enforced.app_context(), pytest.raises(AccessUnavailable):
        access.for_owner(LIM)
    assert device == []


def test_access_page_shows_who_can_sign_in(enforced):
    sql(enforced, "DELETE FROM shared.app_access WHERE user_id = 2")
    c = login(enforced, "admin")
    users = {u["username"]: u for u in c.get("/api/access/users").json}
    assert set(users) == {"admin", "old", "lim"}     # old: has a Leash profile
    assert (users["old"]["can_sign_in"], users["old"]["sign_in_reason"]) == (False, "no_access")
    assert (users["lim"]["can_sign_in"], users["lim"]["sign_in_reason"]) == (True, None)
    assert c.get("/access").status_code == 200


def test_client_log_survives_the_migration_step():
    from app import _enable_loggers
    log = logging.getLogger("theater_access")
    log.disabled = True
    _enable_loggers()
    assert not log.disabled
