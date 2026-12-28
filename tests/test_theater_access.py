"""
Who gets in: 321Theater's answer (APP_ACCESS_ENFORCE=1) and the old is_app_*
flags (0, the default). Same scratch database as test_access.py.
"""
import json
import logging
import re
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from test_access import (  # noqa: F401  (fixtures)
    ADMIN, LIM, NEW, OFF, OLD, PW, SCHED, URL, app, device, fire, grant, login, world,
)

pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")

# 321Theater 3.110's objects, on top of the older schema test_access.py makes.
THEATER = """
ALTER TABLE shared.users ADD is_locked int DEFAULT 0, ADD is_pending int DEFAULT 0;
CREATE TABLE shared.app_registry (app_key text PRIMARY KEY, name text NOT NULL,
  description text NOT NULL DEFAULT '', url text NOT NULL DEFAULT '', version text NOT NULL DEFAULT '',
  registered_at timestamp DEFAULT CURRENT_TIMESTAMP, last_seen_at timestamp DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE shared.app_access (app_key text REFERENCES shared.app_registry ON DELETE CASCADE,
  user_id int REFERENCES shared.users ON DELETE CASCADE, PRIMARY KEY (app_key, user_id));
CREATE VIEW shared.app_access_check AS
SELECT app_key, user_id, (reason = 'ok')::int AS can_access,
       (reason = 'ok' AND is_app_admin = 1)::int AS is_admin, reason, must_change_password
FROM (SELECT r.app_key, u.id AS user_id, u.is_app_admin, u.must_change_password,
        CASE WHEN u.is_locked = 1 THEN 'locked' WHEN u.is_pending = 1 THEN 'pending'
             WHEN u.is_app_user = 0 AND u.is_app_admin = 0 THEN 'not_app_user'
             WHEN a.user_id IS NULL THEN 'no_access' ELSE 'ok' END AS reason
      FROM shared.app_registry r CROSS JOIN shared.users u
      LEFT JOIN shared.app_access a ON a.app_key = r.app_key AND a.user_id = u.id) x;
"""
NO_ACCESS = b"does not have access to Leash"
CHANGE = b"Your password must be changed"


def sql(statement, **params):
    engine = create_engine(URL)
    with engine.begin() as c:
        result = c.execute(text(statement), params)
        rows = result.fetchall() if result.returns_rows else None
    engine.dispose()
    return rows


def allow(*uids):
    for uid in uids:
        sql("INSERT INTO shared.app_access VALUES ('leash', :u)", u=uid)


@pytest.fixture
def audit():
    """(level, message) of every audit line."""
    lines, log = [], logging.getLogger("leash.audit")

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append((record.levelname, record.getMessage()))
    handler, level = Keep(), log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.disabled = False
    yield lines
    log.removeHandler(handler)
    log.setLevel(level)


def start(app, enforce, ttl=0, theater=True):
    """Connect the app the way create_app() does, in the given mode."""
    from app.services.auth_service import init_app_access
    if theater:
        sql(THEATER)
    app.config["APP_ACCESS_ENFORCE"] = enforce
    app.config["APP_URL"] = "https://leash.example.org"
    init_app_access(app)
    app.extensions["app_access"].access._ttl = ttl
    return app


@pytest.fixture
def enforced(world, audit):
    return start(world, "1")


@pytest.fixture
def observed(world, audit):
    return start(world, "0")


def sister(app, uid, **data):
    """A session made by a sister app: only user_id and username."""
    sid = f"sister-session-{uid:08d}"
    sql("INSERT INTO shared.app_sessions (sid, user_id, data, expires_at) VALUES (:s, :u, :d, :e)",
        s=sid, u=uid, d=json.dumps({"user_id": uid, "username": f"u{uid}", **data}),
        e=datetime.utcnow() + timedelta(hours=1))
    c = app.test_client()
    c.set_cookie("session", sid)
    return c


def stored(uid):
    return [json.loads(r.data) for r in
            sql("SELECT data FROM shared.app_sessions WHERE user_id = :u", u=uid)]


def sign_in(app, name):
    """The sign-in form's reply, whatever it is."""
    c = app.test_client()
    token = re.search(rb'name="csrf_token" value="(\w+)"', c.get("/login").data)[1].decode()
    return c, c.post("/login", data={"username": name, "password": "pw", "csrf_token": token})


def break_database(app, monkeypatch):
    """Nothing answers any more: the pool and the app's own connections."""
    from app import db
    url = make_url(URL).set(port=1).render_as_string(hide_password=False)
    app.config["SQLALCHEMY_DATABASE_URI"] = url
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
        dead = create_engine(url)
        monkeypatch.setitem(db.engines, None, dead)
        app.session_interface._db = type("D", (), {"engine": dead})


# ── Enforce ───────────────────────────────────────────────────────────────

def test_registers_itself(enforced, audit):
    row, = sql("SELECT * FROM shared.app_registry")
    assert (row.app_key, row.name, row.url) == ("leash", "Leash", "https://leash.example.org")
    assert row.version == enforced.config["LEASH_VERSION"] and row.description
    assert audit[0] == ("INFO", "ACCESS_MODE mode='enforce' actor=system")


@pytest.mark.parametrize("change, status, reason", [
    ("", 403, "no_access"),
    ("ALLOW", 200, None),
    ("ALLOW; UPDATE shared.users SET is_app_user = 0", 403, "not_app_user"),
    ("ALLOW; UPDATE shared.users SET is_app_user = 0, is_app_admin = 1", 200, None),
    ("UPDATE shared.users SET is_app_admin = 1", 403, "no_access"),
    ("ALLOW; UPDATE shared.users SET is_locked = 1", 403, "locked"),
    ("ALLOW; UPDATE shared.users SET is_pending = 1", 403, "pending"),
    ("ALLOW; UPDATE shared.users SET must_change_password = 1", 403, "must_change_password"),
    ("UPDATE shared.users SET must_change_password = 1", 403, "no_access"),
    ("UPDATE shared.users SET role = 'admin', is_app_user = 0", 403, "not_app_user"),
])
def test_321theater_decides(enforced, audit, change, status, reason):
    for part in filter(None, change.split("; ")):
        allow(OLD) if part == "ALLOW" else sql(f"{part} WHERE id = {OLD}")
    page = {"must_change_password": CHANGE, "locked": b"is locked",
            "pending": b"waiting for approval"}.get(reason, NO_ACCESS)

    # The sign-in form
    c, r = sign_in(enforced, "old")
    assert r.status_code == (302 if status == 200 else 403)
    if reason:
        assert page in r.data and stored(OLD) == []
    # A session from a sister app: page and API, no redirect, still signed in there
    c = sister(enforced, OLD)
    r = c.get("/")
    assert r.status_code == status and c.get("/api/receivers").status_code == status
    if reason:
        assert page in r.data and b"/access" not in r.data
        assert page.decode() in c.get("/api/receivers").json["error"]
        assert c.get("/login").status_code == 302         # back to "/", which is a 403: no loop
        assert [s["user_id"] for s in stored(OLD)] == [OLD]
        assert [m for m in audit if "ACCESS_REFUSED" in m[1] and f"reason='{reason}'" in m[1]
                and m[0] == "WARNING"]


def test_admin_is_321theaters_answer(enforced):
    allow(ADMIN, OLD)
    old = datetime.utcnow().isoformat()
    # Old verdicts in the session, both wrong, must not count.
    c = sister(enforced, OLD, is_app_admin=True, role="admin",
               leash={"uid": OLD, "at": old, "allowed": True, "admin": True, "must_change_password": False})
    assert c.get("/").status_code == 200 and b'href="/access"' not in c.get("/").data
    assert c.get("/api/access/users").status_code == 403
    c = sister(enforced, ADMIN,
               leash={"uid": ADMIN, "at": old, "allowed": False, "admin": False, "must_change_password": False})
    assert b'href="/access"' in c.get("/").data and c.get("/access").status_code == 200


def test_allowed_user_still_needs_a_leash_profile(enforced):
    allow(ADMIN, NEW)
    c = sister(enforced, NEW)
    assert c.get("/").status_code == 403 and b"has no access to Leash yet" in c.get("/").data
    grant(enforced, user=NEW)
    assert c.get("/").status_code == 200


def test_the_answer_is_not_kept_in_the_session(enforced):
    allow(OLD)
    sql(f"UPDATE shared.users SET is_app_user = 0, is_app_admin = 1 WHERE id = {OLD}")
    c, r = sign_in(enforced, "old")
    assert r.status_code == 302 and c.get("/access").status_code == 200
    data, = stored(OLD)
    assert data["is_app_user"] is data["leash"]["allowed"] is False      # the flags, for the sister apps
    sql("DELETE FROM shared.app_access")
    assert c.get("/").status_code == 403


def test_removed_user_is_out_when_the_cached_answer_expires(world, audit):
    start(world, "1", ttl=0.5)
    allow(OLD)
    c = sister(world, OLD)
    assert c.get("/").status_code == 200
    sql("DELETE FROM shared.app_access")
    assert c.get("/").status_code == 200                                 # the recent answer
    import time
    time.sleep(0.6)
    assert c.get("/").status_code == 403
    assert sign_in(world, "old")[1].status_code == 403


def test_new_password_counts_at_once(world, audit):
    start(world, "1", ttl=30)
    allow(OLD)
    sql(f"UPDATE shared.users SET must_change_password = 1 WHERE id = {OLD}")
    world.config["AUTH_FORGOT_PASSWORD_URL"] = "https://theater.example.org/pw"
    c = sister(world, OLD)
    assert b"https://theater.example.org/pw" in c.get("/").data
    sql(f"UPDATE shared.users SET must_change_password = 0 WHERE id = {OLD}")
    assert c.get("/").status_code == 200


def test_refused_page_links_back_to_321theater(enforced):
    c = sister(enforced, OLD)
    assert b"Back to 321Theater" not in c.get("/").data
    enforced.config["THEATER_URL"] = "https://theater.example.org"
    assert b'href="https://theater.example.org"' in c.get("/").data


def test_wrong_password_does_not_tell_about_the_account(enforced):
    sql(f"UPDATE shared.users SET is_locked = 1 WHERE id = {OLD}")
    c = enforced.test_client()
    token = re.search(rb'name="csrf_token" value="(\w+)"', c.get("/login").data)[1].decode()
    r = c.post("/login", data={"username": "old", "password": "nope", "csrf_token": token})
    assert r.status_code == 401 and b"locked" not in r.data


def test_a_test_copy_has_its_own_users(world, audit):
    world.config.update(APP_ACCESS_KEY="leash-test", APP_ACCESS_NAME="Leash (test)")
    start(world, "1")
    assert [tuple(r) for r in sql("SELECT app_key, name FROM shared.app_registry")] == [
        ("leash-test", "Leash (test)")]
    sql("INSERT INTO shared.app_registry (app_key, name) VALUES ('leash', 'Leash')")
    allow(OLD, ADMIN)                                                    # in the real one
    assert sister(world, OLD).get("/").status_code == 403
    sql("INSERT INTO shared.app_access VALUES ('leash-test', :u)", u=ADMIN)
    users = sister(world, ADMIN).get("/api/access/users").json
    assert [u["username"] for u in users if u["is_app_user"]] == ["admin"]


def test_schedule_does_not_use_a_remembered_answer(world, audit, device):
    start(world, "1", ttl=30)
    allow(ADMIN, LIM)
    grant(world, "schedules_create")
    sid = sister(world, LIM).post("/api/schedules", json=SCHED).json["id"]
    assert fire(world, sid)[0].startswith("OK: 2/2")
    sql(f"DELETE FROM shared.app_access WHERE user_id = {LIM}")
    device.clear()
    assert fire(world, sid)[0].startswith("SKIPPED") and device == []


def test_no_view_lets_nobody_in(world, audit):
    start(world, "1", theater=False)
    c = sister(world, ADMIN)
    assert c.get("/").status_code == 503 and c.get("/api/receivers").status_code == 503
    assert sign_in(world, "admin")[1].status_code == 503
    assert {m.split()[0] for level, m in audit if level == "ERROR"} == {
        "ACCESS_NOT_REGISTERED", "ACCESS_UNAVAILABLE"}


def test_database_down_lets_nobody_in(enforced, monkeypatch):
    allow(ADMIN)
    c, _ = sign_in(enforced, "admin")
    assert c.get("/").status_code == 200
    with c.session_transaction() as s:
        token = s["_csrf_token"]
    break_database(enforced, monkeypatch)
    r = c.get("/login")
    assert r.status_code == 503 and "Set-Cookie" not in r.headers        # keeps the shared session
    assert c.get("/").status_code == 503 and c.get("/api/receivers").status_code == 503
    r = c.post("/login", data={"username": "admin", "password": "pw", "csrf_token": token})
    assert r.status_code == 503
    assert c.get("/api/v1/receivers").status_code != 503                 # not this check's business


def test_sister_apps_and_the_external_api_are_left_alone(enforced):
    assert enforced.test_client().get("/api/v1/receivers").status_code == 200
    assert enforced.test_client().get("/").status_code == 302            # nobody signed in: sign-in page
    c = sister(enforced, OFF)
    assert c.get("/api/v1/receivers").status_code == 200 and c.get("/login").status_code == 302


def test_schedule_asks_321theater_about_its_creator(enforced, device, monkeypatch):
    allow(ADMIN, LIM)
    grant(enforced, "schedules_create")
    sid = sister(enforced, LIM).post("/api/schedules", json=SCHED).json["id"]
    sql(f"UPDATE shared.users SET is_app_user = 0, is_app_admin = 1 WHERE id = {LIM}")
    assert fire(enforced, sid)[0].startswith("OK: 2/2")
    device.clear()
    sql(f"UPDATE shared.users SET is_app_user = 1, is_app_admin = 0 WHERE id = {LIM}")
    sql(f"DELETE FROM shared.app_access WHERE user_id = {LIM}")          # the old flag is still on
    assert fire(enforced, sid)[0].startswith("SKIPPED") and device == []
    from app.services import app_access
    sql("DROP VIEW shared.app_access_check")
    with pytest.raises(app_access.AccessUnavailable):
        fire(enforced, sid)
    assert device == []
    assert fire(enforced, 1)[0].startswith("OK: 2/2")                    # house schedule unaffected


def test_access_page_lists_who_321theater_lets_in(enforced):
    allow(ADMIN, OFF)
    sql(f"UPDATE shared.users SET is_app_admin = 1, is_app_user = 0 WHERE id = {OFF}")
    c = sister(enforced, ADMIN)
    users = {u["username"]: (u["is_app_user"], u["is_app_admin"]) for u in c.get("/api/access/users").json}
    # old has a Leash profile but no access; lim and new have only the old flag
    assert users == {"admin": (True, True), "off": (True, True), "old": (False, False)}
    assert b"theaterDecides: true" in c.get("/access").data
    reason = {u["username"]: u["sign_in_reason"] for u in c.get("/api/access/users").json}
    assert reason == {"admin": "ok", "off": "ok", "old": "no_access"}
    sql(f"UPDATE shared.users SET must_change_password = 1 WHERE id = {OFF}")
    off = next(u for u in c.get("/api/access/users").json if u["username"] == "off")
    assert off["is_app_user"] and off["sign_in_reason"] == "must_change_password"
    assert c.put(f"/api/access/users/{LIM}", json={"level": "full"}).json["is_app_user"] is False


# ── Observe ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("theater", [False, True], ids=["older 321Theater", "nobody selected yet"])
def test_observe_keeps_the_old_rule(world, audit, theater):
    start(world, "", theater=theater)
    sql(f"UPDATE shared.users SET must_change_password = 1 WHERE id = {OLD}")
    c = login(world, "old")
    assert c.get("/").status_code == 200 and c.get("/access").status_code == 302
    assert sister(world, OLD).get("/").status_code == 200
    a = login(world, "admin")
    assert a.get("/access").status_code == 200 and b"theaterDecides: false" in a.get("/access").data
    assert {u["username"] for u in a.get("/api/access/users").json} == {"admin", "old", "lim", "new"}
    c, r = sign_in(world, "off")
    assert r.status_code == 403 and NO_ACCESS in r.data
    r = sister(world, OFF).get("/")
    assert r.status_code == 403 and NO_ACCESS in r.data
    levels = {m.split()[0]: level for level, m in audit}
    assert levels == ({"ACCESS_MODE": "INFO", "ACCESS_WOULD_REFUSE": "WARNING"} if theater else
                      {"ACCESS_MODE": "INFO", "ACCESS_NOT_REGISTERED": "WARNING",
                       "ACCESS_UNAVAILABLE": "WARNING"})
    # Only people the old rule lets in, once each.
    if theater:
        refused = [m for _, m in audit if "WOULD_REFUSE" in m]
        assert len(refused) == 2 and not any(f"uid='{OFF}'" in m for m in refused)


def test_observe_says_who_would_lose_admin(observed, audit):
    allow(ADMIN)
    from app.services.auth_service import theater_answer
    with observed.app_context():
        assert theater_answer(ADMIN, "admin", old_admin=True) is None
        assert not [m for _, m in audit if "WOULD" in m]
        sql(f"UPDATE shared.users SET is_app_admin = 0 WHERE id = {ADMIN}")
        assert theater_answer(ADMIN, "admin", old_admin=True) is None
    assert [m for _, m in audit if "ACCESS_WOULD_LOSE_ADMIN" in m]


def test_observe_database_down_is_as_before(observed, monkeypatch):
    c = login(observed, "old")
    break_database(observed, monkeypatch)
    r = c.get("/")
    assert r.status_code == 302 and "/login" in r.location


def test_a_setting_that_is_not_understood_does_not_enforce(world, audit):
    start(world, "maybe")
    assert login(world, "old").get("/").status_code == 200


def test_odd_schema_name_never_stops_the_app(world, audit):
    from app.services.app_access import AccessUnavailable
    from app.services.auth_service import init_app_access, theater_answer
    world.extensions.pop("app_access")
    world.config.update(AUTH_DB_SCHEMA="my-shared", APP_ACCESS_ENFORCE="0")
    init_app_access(world)
    with world.app_context():
        assert theater_answer(OLD) is None
        world.config["APP_ACCESS_ENFORCE"] = "1"
        init_app_access(world)
        with pytest.raises(AccessUnavailable):
            theater_answer(OLD)


def test_nothing_happens_without_sign_in(world, audit):
    world.config["AUTH_DB_SCHEMA"] = ""
    world.extensions.pop("app_access")
    from app.services.auth_service import init_app_access
    world.config["APP_ACCESS_ENFORCE"] = "1"
    init_app_access(world)
    assert "app_access" not in world.extensions and audit == []
    assert world.test_client().get("/access").status_code == 200


def test_access_page_without_an_answer(world, audit):
    app = start(world, "1", ttl=30)              # the gate's own answer is still remembered
    allow(ADMIN)
    c = login(app, "admin")
    sql("ALTER VIEW shared.app_access_check RENAME TO gone")
    assert c.get("/access").status_code == c.get("/api/access/users").status_code == 503


def test_a_database_that_hangs_gives_503(enforced, monkeypatch):
    """The session table is locked: refused after the time limit, not when the lock ends."""
    allow(LIM)
    c = login(enforced, "lim")
    engine = create_engine(URL)
    try:
        with engine.begin() as conn:
            conn.execute(text("LOCK TABLE shared.app_sessions IN ACCESS EXCLUSIVE MODE"))
            assert c.get("/").status_code == 503
    finally:
        engine.dispose()


def test_connecting_has_a_time_limit_in_enforce_only():
    from types import SimpleNamespace as App
    from app.services.auth_service import limit_connect_wait
    for enforce, expected in (("1", 5), ("0", None)):
        a = App(config={"AUTH_DB_SCHEMA": "shared", "APP_ACCESS_ENFORCE": enforce,
                        "SQLALCHEMY_DATABASE_URI": "postgresql://db/x",
                        "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"options": "-cx=y"}}})
        limit_connect_wait(a)
        args = a.config["SQLALCHEMY_ENGINE_OPTIONS"]["connect_args"]
        assert args["options"] == "-cx=y" and args.get("connect_timeout") == expected
