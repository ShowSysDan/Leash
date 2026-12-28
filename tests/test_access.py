"""
Access-control tests. They need a scratch Postgres database (the shared users
table is a second schema, which SQLite can't do). Both schemas are DROPPED:

    TEST_DATABASE_URL=postgresql://user:pw@localhost/leash_test pytest tests
"""
import os
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from werkzeug.security import generate_password_hash

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")

ADMIN, OLD, LIM, NEW, OFF = 1, 2, 3, 4, 5     # shared user ids
SCHED = {"name": "x", "time_of_day": "10:00", "days_of_week": "0", "snapshot_id": 2}
PW = generate_password_hash("pw", method="pbkdf2:sha256:1")

# Stand-in for what 321Theater 3.110 makes (APP_ACCESS_GUIDE.md, section 2).
USER_MANAGER = """
ALTER TABLE shared.users ADD locked int DEFAULT 0, ADD pending int DEFAULT 0;
CREATE TABLE shared.app_registry (
    app_key text PRIMARY KEY CHECK (app_key ~ '^[a-z][a-z0-9_-]{1,39}$'), name text NOT NULL,
    description text, url text CHECK (url = '' OR url ~ '^https?://'), version text,
    registered_at timestamp DEFAULT CURRENT_TIMESTAMP, last_seen_at timestamp DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE shared.app_access (app_key text REFERENCES shared.app_registry ON DELETE CASCADE,
    user_id int REFERENCES shared.users ON DELETE CASCADE, PRIMARY KEY (app_key, user_id));
CREATE VIEW shared.app_access_check AS
SELECT app_key, user_id, (reason = 'ok')::int AS can_access,
       (reason = 'ok' AND is_app_admin = 1)::int AS is_admin, reason, must_change_password
FROM (SELECT r.app_key, u.id AS user_id, u.is_app_admin, u.must_change_password,
             CASE WHEN u.locked = 1 THEN 'locked' WHEN u.pending = 1 THEN 'pending'
                  WHEN u.is_app_user = 0 AND u.is_app_admin = 0 THEN 'not_app_user'
                  WHEN a.user_id IS NULL THEN 'no_access' ELSE 'ok' END AS reason
      FROM shared.app_registry r CROSS JOIN shared.users u
      LEFT JOIN shared.app_access a ON a.app_key = r.app_key AND a.user_id = u.id) x;
"""


def _reset_schemas():
    engine = create_engine(URL)
    with engine.begin() as c:
        c.execute(text("DROP SCHEMA IF EXISTS leash CASCADE; DROP SCHEMA IF EXISTS shared CASCADE;"
                       "CREATE SCHEMA leash; CREATE SCHEMA shared;"
                       "CREATE TABLE shared.users (id serial primary key, username text unique,"
                       " password_hash text, display_name text, role text, is_readonly int default 0,"
                       " is_app_user int default 0, is_app_admin int default 0,"
                       " must_change_password int default 0);"
                       "CREATE TABLE shared.app_sessions (sid text primary key, user_id int,"
                       " data text not null, created_at timestamp default clock_timestamp(),"
                       " last_seen timestamp, expires_at timestamp not null)"))
        c.execute(text(USER_MANAGER))
        for uid, name, user, admin in ((ADMIN, "admin", 1, 1), (OLD, "old", 1, 0),
                                       (LIM, "lim", 1, 0), (NEW, "new", 1, 0), (OFF, "off", 0, 0)):
            c.execute(text("INSERT INTO shared.users (id, username, password_hash, is_app_user, is_app_admin)"
                           " VALUES (:i, :n, :p, :u, :a)"),
                      dict(i=uid, n=name, p=PW, u=user, a=admin))
    engine.dispose()


@pytest.fixture
def app(request, monkeypatch):
    import app as pkg
    import config
    from app.services import scheduler

    monkeypatch.setattr(config.Config, "AUTH_DB_SCHEMA", "shared")
    monkeypatch.setattr(config.DevelopmentConfig, "SQLALCHEMY_DATABASE_URI", URL)
    monkeypatch.setattr(config.DevelopmentConfig, "DEBUG", False)
    monkeypatch.setattr(scheduler, "init_scheduler", lambda app: None)

    monkeypatch.setattr(pkg, "_auto_migrate", lambda app: pkg.db.create_all())
    monkeypatch.setattr(pkg.limiter, "enabled", "login_limit" in request.node.name)
    _reset_schemas()
    app = pkg.create_app("development")
    yield app
    with app.app_context():
        pkg.db.session.remove()
        pkg.db.engine.dispose()


@pytest.fixture
def device(monkeypatch):
    """Fake BirdDog devices. Records (ip last octet, endpoint, json) per call."""
    from app.services import birddog_client as bd
    calls = []

    async def fake(self, method, endpoint, **kw):
        calls.append((self.ip.rsplit(".", 1)[-1] if hasattr(self, "ip") else self.base_url,
                      endpoint, kw.get("json")))
        return 200, {}
    monkeypatch.setattr(bd.BirdDogClient, "_request", fake)
    return calls


@pytest.fixture
def world(app):
    """Receivers 1-4. Group G={1}, layout L={2}. House snapshot H={1,3}, S={1,2}."""
    from app import db
    from app.models import (AccessProfile, Layout, LayoutPosition, NDIReceiver, ReceiverGroup,
                            ScheduledRecall, Snapshot, SnapshotEntry)
    with app.app_context():
        recv = [NDIReceiver(id=i, index=i, ip_last_octet=str(i), label=f"R{i}", status="online",
                            current_source=f"src{i}") for i in range(1, 5)]
        db.session.add_all(recv)
        db.session.add_all([
            ReceiverGroup(id=1, name="G", receivers=[recv[0]]),
            ReceiverGroup(id=2, name="SecretGroup", receivers=[recv[0], recv[2]]),
            Layout(id=1, name="L"), Layout(id=2, name="SecretLayout")])
        db.session.flush()
        db.session.add_all([LayoutPosition(layout_id=1, receiver_id=2),
                            LayoutPosition(layout_id=2, receiver_id=3)])
        db.session.add_all([Snapshot(id=1, name="HouseSnap"), Snapshot(id=2, name="S")])
        db.session.flush()
        db.session.add_all([SnapshotEntry(snapshot_id=s, receiver_id=r, source_name=f"snap{s}")
                            for s, r in ((1, 1), (1, 3), (2, 1), (2, 2))])
        db.session.add_all([
            ScheduledRecall(id=1, name="HouseSched", snapshot_id=1, time_of_day="09:00", days_of_week="0"),
            ScheduledRecall(id=2, name="ShedS", snapshot_id=2, time_of_day="09:00", days_of_week="0")])
        db.session.add(AccessProfile(user_id=OLD, username="old", level="full"))
        db.session.flush()
        for t in ("ndi_receivers", "receiver_groups", "layouts", "snapshots", "scheduled_recalls"):
            db.session.execute(text(f"SELECT setval(pg_get_serial_sequence('leash.{t}', 'id'), 100)"))
        db.session.commit()
    return app


def login(app, name):
    c = app.test_client()
    c.get("/login")
    with app.app_context():
        from app import db
        token = db.session.execute(text(
            "SELECT data::json->>'_csrf_token' FROM shared.app_sessions ORDER BY created_at DESC LIMIT 1")).scalar()
    r = c.post("/login", data={"username": name, "password": "pw", "csrf_token": token})
    assert r.status_code == 302, r.data
    return c


def grant(app, *caps, user=LIM, level="restricted", receivers=(), groups=(1,), layouts=(1,), everything=False):
    r = login(app, "admin").put(f"/api/access/users/{user}", json={
        "level": level, "capabilities": list(caps), "all_resources": everything,
        "receiver_ids": list(receivers), "group_ids": list(groups), "layout_ids": list(layouts)})
    assert r.status_code == 200, r.json
    return r.json


def ids(resp):
    assert resp.status_code == 200, resp.data
    return sorted(x["id"] for x in resp.json)


# ── Who gets in ───────────────────────────────────────────────────────────

def test_user_without_profile_is_refused(world):
    c = login(world, "new")
    assert c.get("/").status_code == 403
    assert c.get("/api/receivers").status_code == 403
    assert c.post("/api/receivers/1/source", json={"source_name": "x"}).status_code == 403


def test_full_user_keeps_everything_but_admin_pages(world):
    c = login(world, "old")
    assert ids(c.get("/api/receivers")) == [1, 2, 3, 4]
    for page in ("/", "/groups", "/layouts", "/layouts/1", "/snapshots", "/schedules", "/sources",
                 "/project", "/operator", "/settings", "/receivers/1"):
        assert c.get(page).status_code == 200, page
    assert c.get("/access").status_code == 302
    assert c.get("/api/access/users").status_code == 403
    assert c.put(f"/api/access/users/{OLD}", json={"level": "full"}).status_code == 403


def test_change_applies_to_an_open_session(world, device):
    grant(world, "sources_route")
    c = login(world, "lim")
    assert c.post("/api/receivers/1/source", json={"source_name": "x"}).status_code == 200
    grant(world, "sources_route", groups=(), layouts=())
    assert c.post("/api/receivers/1/source", json={"source_name": "x"}).status_code == 404
    grant(world, level="none")
    assert c.get("/api/receivers").status_code == 403


# ── Every endpoint is classified ──────────────────────────────────────────

def test_everything_not_listed_is_refused(world):
    """Limited user with every capability and every resource still can't reach
    an endpoint missing from ENDPOINT_POLICY."""
    from app.services import access
    grant(world, *access.CAPABILITIES, everything=True)
    c = login(world, "lim")
    listed = refused = 0
    for rule in world.url_map.iter_rules():
        ep = rule.endpoint
        if ep == "static" or ep.startswith(("auth.", "v1.")):
            continue
        if ep in access.ENDPOINT_POLICY:
            listed += 1
            continue
        path = rule.rule
        for arg in rule.arguments:
            path = path.replace(f"<int:{arg}>", "1").replace(f"<{arg}>", "x")
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            r = c.open(path, method=method, json={})
            assert r.status_code == 403, (method, path, r.status_code)
            refused += 1
    assert refused > 40
    assert listed == len(access.ENDPOINT_POLICY), "policy names an endpoint that doesn't exist"


def test_no_capabilities_means_look_only(world, device):
    from app.services.access import ENDPOINT_POLICY
    grant(world)
    c = login(world, "lim")
    for rule in world.url_map.iter_rules():
        if ENDPOINT_POLICY.get(rule.endpoint):       # needs a capability
            path = rule.rule.replace("<group>", "decode_setup")
            for arg in rule.arguments:
                path = path.replace(f"<int:{arg}>", "1")
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                assert c.open(path, method=method, json={}).status_code == 403, (method, path)
    for page in ("/", "/groups", "/layouts", "/layouts/1", "/operator", "/receivers/1"):
        assert c.get(page).status_code == 200, page
    assert device == []


# ── Object scope ──────────────────────────────────────────────────────────

def test_receivers_come_from_direct_group_and_layout_grants(world):
    grant(world, receivers=(4,))
    c = login(world, "lim")
    assert ids(c.get("/api/receivers")) == [1, 2, 4]
    assert ids(c.get("/api/groups")) == [1]
    assert ids(c.get("/api/layouts")) == [1]
    for path in ("/api/receivers/3", "/api/receivers/3/status", "/api/receivers/3/history",
                 "/api/groups/2", "/api/layouts/2", "/receivers/3", "/layouts/2"):
        assert c.get(path).status_code == 404, path


def test_hidden_names_do_not_leak(world, device):
    from app.services.access import CAPABILITIES
    grant(world, *CAPABILITIES)
    a = login(world, "admin")                # leaves both names in receiver 1's history
    a.post("/api/groups/2/source", json={"source_name": "x"})
    a.post("/api/snapshots/1/recall", json={})
    seen = a.get("/api/receivers/1/history").get_data(as_text=True)
    assert "SecretGroup" in seen and "HouseSnap" in seen
    c = login(world, "lim")
    assert "(via snapshot)" in c.get("/api/receivers/1/history").get_data(as_text=True)
    for path in ("/", "/receivers/1", "/api/receivers/1/history", "/groups", "/layouts", "/layouts/1", "/snapshots", "/schedules",
                 "/operator", "/api/receivers", "/api/receivers/1", "/api/groups", "/api/groups/1",
                 "/api/layouts/1", "/api/snapshots", "/api/snapshots/2", "/api/schedules",
                 "/api/schedules/occurrences?start=2026-01-01&end=2026-02-01"):
        r = c.get(path)
        assert r.status_code == 200, path
        body = r.get_data(as_text=True)
        for secret in ("SecretGroup", "SecretLayout", "HouseSnap", "HouseSched", "R3"):
            assert secret not in body, (path, secret)


def test_history_skips_events_of_a_hidden_receiver_that_had_the_address(world):
    from app import db
    from app.models import DeviceEvent, NDIReceiver
    grant(world)
    with world.app_context():
        ip = db.session.get(NDIReceiver, 1).ip_address
        db.session.add(DeviceEvent(receiver_id=3, ip_address=ip, event_type="SOURCE_CHANGE", detail="R3: a"))
        db.session.commit()
    assert login(world, "lim").get("/api/receivers/1/history").json == []
    assert len(login(world, "old").get("/api/receivers/1/history").json) == 1


SHOWN = [f"10.77.66.{i}" for i in (1, 2)]


@pytest.fixture
def addresses(world, monkeypatch):
    """Recognisable addresses, and receiver 1 without any name of its own."""
    from app import db
    from app.models import DeviceEvent, NDIReceiver
    world.config["NDI_SUBNET_PREFIX"] = "10.77.66."
    with world.app_context():
        r = db.session.get(NDIReceiver, 1)
        r.label = None
        r.gateway, r.network_mask, r.fallback_ip = "10.77.66.254", "255.255.0.0", "10.77.66.253"
        for detail in ("66.1: a → b (via ui)", "10.77.66.1", "10.77.66.1: tried b (HTTP 0, via ui)"):
            db.session.add(DeviceEvent(receiver_id=1, ip_address=SHOWN[0], event_type="X", detail=detail))
        db.session.commit()
    from app.services import birddog_client as bd

    async def unreachable(self, *a, **k):
        return 0, f"Cannot connect to host {self.ip}:8080"
    monkeypatch.setattr(bd.BirdDogClient, "_request", unreachable)
    return world


def _everything(c):
    """Body of every page and API reply a limited user can get, by path."""
    from app.services.access import ENDPOINT_POLICY
    out = {}
    for rule in c.application.url_map.iter_rules():
        if rule.endpoint not in ENDPOINT_POLICY or rule.methods & {"DELETE", "PUT"}:
            continue
        path = rule.rule.replace("<group>", "ndi_discovery")
        for arg in rule.arguments:
            path = path.replace(f"<int:{arg}>", "2" if arg in ("snap_id", "sched_id") else "1")
        for method in rule.methods & {"GET", "POST"}:
            for source in ("x", "Reboot") if rule.endpoint == "api.set_source" else ("x",):
                r = c.open(path, method=method, json={"source_name": source, "name": "n", **SCHED},
                           query_string={"start": "2026-01-01", "end": "2026-02-01"})
                out[f"{method} {path} {source}"] = (r.status_code, r.get_data(as_text=True))
    out["history after"] = (200, c.get("/api/receivers/1/history").get_data(as_text=True))
    return out


def test_addresses_are_hidden_without_the_right(addresses):
    from app.services.access import CAPABILITIES
    grant(addresses, *(set(CAPABILITIES) - {"receivers_ip", "receivers_configure"}))
    replies = _everything(login(addresses, "lim"))
    assert len(replies) > 25 and sum(s in (200, 201) for s, _ in replies.values()) > 22
    for path, (_, body) in replies.items():
        for secret in ("10.77", "66.1", "66.2", "255.255.0.0"):
            assert secret not in body, (path, secret)
    assert "Receiver 1" in replies["GET / x"][1]


@pytest.mark.parametrize("who", ["lim", "old", "admin"])
def test_addresses_are_shown_with_the_right(addresses, who):
    assert "receivers_ip" in grant(addresses, "receivers_configure")["capabilities"]
    c = login(addresses, who)
    assert SHOWN[0] in c.get("/").get_data(as_text=True)
    assert c.get("/api/receivers/1").json["ip_address"] == SHOWN[0]
    assert SHOWN[0] in c.get("/api/receivers/1/history").get_data(as_text=True)


# ── Behind an HTTPS proxy ─────────────────────────────────────────────────

def test_login_limit_counts_each_client(world):
    """Through the proxy each real client has its own limit; anyone else who
    sends the proxy's header is still counted by their own address."""
    from app.extensions import limiter
    limiter.reset()

    def attempt(peer, forwarded):
        c = world.test_client()
        with c.session_transaction() as sess:
            sess["_csrf_token"] = "t"
        return c.post(
            "/login", data={"csrf_token": "t"}, environ_base={"REMOTE_ADDR": peer},
            headers={"X-Forwarded-For": forwarded}).status_code

    assert 429 not in [attempt("127.0.0.1", "10.0.0.1") for _ in range(15)]
    assert attempt("127.0.0.1", "10.0.0.1") == 429
    assert attempt("127.0.0.1", "6.6.6.6, 10.0.0.1") == 429     # client's own header, proxy appended
    assert attempt("127.0.0.1", "10.0.0.2") != 429
    assert 429 not in [attempt("10.0.0.9", f"10.9.0.{i}") for i in range(15)]
    assert attempt("10.0.0.9", "10.9.0.99") == 429              # not the proxy: header ignored


# ── Every command needs a live session ────────────────────────────────────

def test_commands_need_a_live_session(world, device):
    """No cookie, a made-up one, an expired one or a logged-out one: nothing runs."""
    from app import db
    c = login(world, "admin")
    sid = c.get_cookie("session").value

    def refused(client):
        n = 0
        for rule in world.url_map.iter_rules():
            if rule.endpoint.startswith(("auth.", "v1.")) or rule.endpoint == "static":
                continue
            path = rule.rule
            for arg in rule.arguments:
                path = path.replace(f"<int:{arg}>", "1").replace(f"<{arg}>", "x")
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                r = client.open(path, method=method, json={"source_name": "x"})
                assert r.status_code == 401 or (r.status_code == 302 and "/login" in r.location), (method, path)
                n += 1
        assert n > 80 and device == []

    refused(world.test_client())
    fake = world.test_client()
    fake.set_cookie("session", "A" * 43)
    refused(fake)

    assert c.post("/api/receivers/1/source", json={"source_name": "x"}).status_code == 200
    device.clear()
    with world.app_context():
        db.session.execute(text("UPDATE shared.app_sessions SET expires_at = now() - interval '2 days'"))
        db.session.commit()
    refused(c)

    c = login(world, "admin")
    old = c.get_cookie("session").value
    assert old != sid
    c.get("/logout")
    replay = world.test_client()           # cookie copied before logging out
    replay.set_cookie("session", old)
    refused(replay)


def test_routing_stays_inside_scope(world, device):
    grant(world, "sources_route")
    c = login(world, "lim")
    assert c.post("/api/receivers/1/source", json={"source_name": "x"}).status_code == 200
    assert c.post("/api/groups/1/source", json={"source_name": "x"}).json["succeeded"] == 1
    assert c.post("/api/receivers/3/source", json={"source_name": "x"}).status_code == 404
    assert c.post("/api/groups/2/source", json={"source_name": "x"}).status_code == 404
    assert c.get("/api/receivers/bulk-reload").status_code == 200
    assert "3" not in {ip for ip, *_ in device}


def test_reboot_pseudo_source_needs_the_restart_right(world, device):
    grant(world, "sources_route")
    c = login(world, "lim")
    assert c.post("/api/receivers/1/source", json={"source_name": "Reboot"}).status_code == 403
    grant(world, "receivers_restart")
    assert c.post("/api/receivers/1/source", json={"source_name": "x"}).status_code == 403
    assert c.post("/api/receivers/1/source", json={"source_name": " Reboot "}).status_code == 200
    assert [e for _, e, _ in device] == ["/reboot"]


def test_limited_user_cannot_widen_their_own_scope(world):
    from app.services.access import CAPABILITIES
    grant(world, *CAPABILITIES)
    c = login(world, "lim")
    assert c.post("/api/groups/1/receivers", json={"receiver_ids": [3]}).status_code == 403
    assert c.post("/api/layouts/1/receivers", json={"receiver_id": 3}).status_code == 403
    assert c.put("/api/layouts/1/positions", json={"positions": [{"receiver_id": 3}]}).status_code == 403
    assert c.put("/api/receivers/1", json={"ip_last_octet": "3"}).status_code == 403
    assert c.put(f"/api/access/users/{LIM}", json={"level": "full"}).status_code == 403


def test_deleting_a_group_removes_the_grant(world):
    grant(world, groups=(1,), layouts=())
    c, full = login(world, "lim"), login(world, "old")
    assert ids(c.get("/api/receivers")) == [1]
    assert full.delete("/api/groups/1").status_code == 200
    assert ids(c.get("/api/receivers")) == []
    assert full.delete("/api/receivers/2").status_code == 200


def test_everything_includes_later_additions(world):
    grant(world, everything=True, groups=(), layouts=())
    c = login(world, "lim")
    login(world, "old").post("/api/receivers", json={"ip_last_octet": "50"})
    assert len(c.get("/api/receivers").json) == 5
    assert len(c.get("/api/groups").json) == 2


# ── Snapshots ─────────────────────────────────────────────────────────────

def test_snapshot_visible_only_when_wholly_in_scope(world, device):
    grant(world, "snapshots_recall")
    c = login(world, "lim")
    assert ids(c.get("/api/snapshots")) == [2]
    assert c.post("/api/snapshots/1/recall", json={}).status_code == 404
    assert c.post("/api/snapshots/2/recall", json={}).json["succeeded"] == 2
    assert c.post("/api/snapshots", json={"name": "n"}).status_code == 403


def test_create_snapshot_captures_only_own_receivers(world):
    grant(world, "snapshots_create")
    c = login(world, "lim")
    r = c.post("/api/snapshots", json={"name": "mine"})
    assert r.status_code == 201
    assert sorted(e["receiver_id"] for e in r.json["entries"]) == [1, 2]
    assert c.post("/api/snapshots", json={"name": "n", "receiver_ids": [1, 3]}).status_code == 400
    assert c.post("/api/snapshots", json={"name": "n", "group_ids": [2]}).status_code == 400


def test_edit_own_snapshots_only_unless_manage(world):
    grant(world, "snapshots_create", "sources_route")
    c = login(world, "lim")
    mine = c.post("/api/snapshots", json={"name": "mine"}).json
    eid = mine["entries"][0]["id"]
    assert c.patch(f"/api/snapshots/{mine['id']}/entries/{eid}", json={"source_name": "z"}).status_code == 200
    other = c.get("/api/snapshots/2").json
    assert other["can_edit"] is False
    oid = other["entries"][0]["id"]
    assert c.patch(f"/api/snapshots/2/entries/{oid}", json={"source_name": "z"}).status_code == 403
    assert c.patch("/api/snapshots/2/entries", json={"entry_ids": [oid], "source_name": "z"}).status_code == 403
    assert c.delete("/api/snapshots/2/entries", json={"entry_ids": [oid]}).status_code == 403
    assert c.delete("/api/snapshots/2").status_code == 403
    assert c.delete(f"/api/snapshots/{mine['id']}").status_code == 200
    grant(world, "snapshots_manage")
    assert c.delete("/api/snapshots/2").status_code == 200
    assert c.delete("/api/snapshots/1").status_code == 404


def test_snapshot_rights_are_not_a_way_to_pick_sources(world):
    grant(world, "snapshots_manage", "snapshots_recall", "schedules_create")
    c = login(world, "lim")
    mine = c.post("/api/snapshots", json={"name": "mine"}).json
    eid, url = mine["entries"][0]["id"], f"/api/snapshots/{mine['id']}/entries"
    assert c.patch(f"{url}/{eid}", json={"source_name": "EVIL"}).status_code == 403
    assert c.patch(url, json={"entry_ids": [eid], "source_name": "EVIL"}).status_code == 403
    assert c.get(f"/api/snapshots/{mine['id']}").json["entries"] == mine["entries"]
    assert c.delete(url, json={"entry_ids": [eid]}).status_code == 200


def test_own_snapshot_shrinks_with_scope(world, device):
    grant(world, "snapshots_create", "snapshots_recall", "sources_route")
    c = login(world, "lim")
    snap = c.post("/api/snapshots", json={"name": "mine"}).json
    lost = next(e["id"] for e in snap["entries"] if e["receiver_id"] == 2)
    grant(world, "snapshots_create", "snapshots_recall", "sources_route", layouts=())
    seen = c.get(f"/api/snapshots/{snap['id']}").json
    assert [e["receiver_id"] for e in seen["entries"]] == [1] and seen["entry_count"] == 1
    assert c.post(f"/api/snapshots/{snap['id']}/recall", json={"receiver_ids": [2]}).json["attempted"] == 0
    assert c.post(f"/api/snapshots/{snap['id']}/recall", json={}).json["attempted"] == 1
    assert c.patch(f"/api/snapshots/{snap['id']}/entries/{lost}", json={"source_name": "z"}).status_code == 404
    assert {ip for ip, *_ in device} == {"1"}


# ── Schedules ─────────────────────────────────────────────────────────────



def test_schedule_rights(world):
    grant(world, "schedules_view")
    c = login(world, "lim")
    assert ids(c.get("/api/schedules")) == [2]
    assert c.get("/api/schedules/1").status_code == 404
    assert c.post("/api/schedules", json=SCHED).status_code == 403

    grant(world, "schedules_create")
    mine = c.post("/api/schedules", json=SCHED).json
    assert c.post("/api/schedules", json={**SCHED, "snapshot_id": 1}).status_code == 400
    assert c.post("/api/schedules", json={**SCHED, "schedule_type": "camera", "camera_id": 1,
                                          "preset_number": 1}).status_code == 400
    assert c.put(f"/api/schedules/{mine['id']}", json=SCHED).status_code == 200
    assert c.put(f"/api/schedules/{mine['id']}", json={**SCHED, "snapshot_id": 1}).status_code == 400
    for method, path in (("PUT", ""), ("PATCH", "/toggle"), ("PATCH", "/reschedule"),
                         ("DELETE", "/enforcement"), ("DELETE", "")):
        body = {**SCHED, "time_of_day": "11:00"}
        assert c.open(f"/api/schedules/2{path}", method=method, json=body).status_code == 403, path
        assert c.open(f"/api/schedules/1{path}", method=method, json=body).status_code == 404, path
    assert c.post("/api/schedules/1/duplicate", json={}).status_code == 404

    grant(world, "schedules_manage")
    assert c.patch("/api/schedules/2/toggle").status_code == 200


def fire(app, sched_id):
    from app import db
    from app.models import ScheduledRecall
    from app.services.scheduler import _do_recall
    _do_recall(app, sched_id)
    with app.app_context():
        s = db.session.get(ScheduledRecall, sched_id)
        return s.last_result, s.enforcing_until


def test_schedule_follows_its_creators_current_access(world, device):
    from app import db
    grant(world, "schedules_create")
    sid = login(world, "lim").post("/api/schedules", json={**SCHED, "persistent": True}).json["id"]
    assert fire(world, sid)[0].startswith("OK: 2/2")

    device.clear()
    grant(world, "schedules_create", layouts=())                 # lost receiver 2
    assert "1 left out" in fire(world, sid)[0]
    assert {ip for ip, *_ in device} == {"1"}

    device.clear()
    grant(world, "schedules_view")                               # lost the scheduling right
    result, enforcing = fire(world, sid)
    assert result.startswith("SKIPPED") and enforcing is None

    grant(world, "schedules_create")
    with world.app_context():                                    # account switched off
        db.session.execute(text("UPDATE shared.users SET is_app_user = 0 WHERE id = :i"), {"i": LIM})
        db.session.commit()
    assert fire(world, sid)[0].startswith("SKIPPED")
    assert device == []
    assert fire(world, 1)[0].startswith("OK: 2/2")               # house schedule unaffected


def test_enforcement_follows_its_creators_current_access(world, monkeypatch):
    from app import db
    from app.models import ScheduledRecall
    from app.services import birddog_client, scheduler
    grant(world, "schedules_create")
    sid = login(world, "lim").post("/api/schedules", json={**SCHED, "persistent": True}).json["id"]
    with world.app_context():
        db.session.get(ScheduledRecall, sid).enforcing_until = datetime.utcnow() + timedelta(hours=1)
        db.session.commit()
    polled = []

    async def fake(recvs, cfg):
        polled.append(sorted(r["id"] for r in recvs))
        return []
    monkeypatch.setattr(birddog_client, "bulk_fetch_source", fake)
    scheduler._enforce_persistent(world)
    grant(world, "schedules_create", layouts=())
    scheduler._enforce_persistent(world)
    grant(world, level="none")
    scheduler._enforce_persistent(world)
    assert polled == [[1, 2], [1]]


def test_picking_the_snapshot_makes_a_limited_user_the_owner(world, device):
    """A house schedule must not become a way to run a stale snapshot unchecked."""
    grant(world, "snapshots_create", "schedules_manage")
    c = login(world, "lim")
    snap = c.post("/api/snapshots", json={"name": "mine"}).json["id"]        # receivers 1, 2
    login(world, "old").post("/api/snapshots", json={"name": "one", "receiver_ids": [1]})
    from app import db
    from app.models import ScheduledRecall, Snapshot
    with world.app_context():
        one = Snapshot.query.filter_by(name="one").one().id
        db.session.get(ScheduledRecall, 2).snapshot_id = one
        db.session.commit()
    grant(world, "snapshots_create", "schedules_manage", layouts=())         # loses receiver 2
    assert c.put("/api/schedules/2", json={**SCHED, "snapshot_id": snap}).status_code == 200
    fire(world, 2)
    assert {ip for ip, *_ in device} == {"1"}


def test_someone_elses_schedule_needs_the_whole_snapshot_in_scope(world, device):
    """An unowned schedule runs uncapped, so losing a receiver ends control of it,
    even when it recalls the limited user's own snapshot."""
    grant(world, "snapshots_create", "schedules_manage")
    c = login(world, "lim")
    snap = c.post("/api/snapshots", json={"name": "mine"}).json["id"]        # receivers 1, 2
    body = {**SCHED, "snapshot_id": snap}
    sid = login(world, "admin").post("/api/schedules", json={**body, "enabled": False}).json["id"]
    assert sid in ids(c.get("/api/schedules"))
    grant(world, "snapshots_create", "schedules_manage", layouts=())         # loses receiver 2
    assert sid not in ids(c.get("/api/schedules"))
    for method, path in (("PUT", ""), ("PATCH", "/toggle"), ("PATCH", "/reschedule"),
                         ("DELETE", "/enforcement"), ("DELETE", "")):
        assert c.open(f"/api/schedules/{sid}{path}", method=method, json=body).status_code == 404, path
    own = c.post("/api/schedules", json=body).json["id"]                     # own one: capped
    assert "1 left out" in fire(world, own)[0]
    assert {ip for ip, *_ in device} == {"1"}


@pytest.mark.parametrize("who", ["admin", "old"])
def test_full_user_can_lift_a_schedules_limit(world, device, who):
    grant(world, "schedules_create")
    c = login(world, "lim")
    sid = c.post("/api/schedules", json=SCHED).json["id"]
    assert c.get(f"/api/schedules/{sid}").json["limited_to"] is None
    grant(world, level="none")
    full, url = login(world, who), f"/api/schedules/{sid}"
    assert full.get(url).json["limited_to"] == "lim"
    assert full.put(url, json={**SCHED, "name": "typo fixed"}).json["limited_to"] == "lim"
    assert fire(world, sid)[0].startswith("SKIPPED")
    assert full.put(url, json={**SCHED, "lift_limit": True}).json["limited_to"] is None
    assert fire(world, sid)[0].startswith("OK: 2/2")


def test_full_user_picking_a_snapshot_lifts_the_limit(world, device):
    grant(world, "schedules_create")
    sid = login(world, "lim").post("/api/schedules", json=SCHED).json["id"]
    r = login(world, "admin").put(f"/api/schedules/{sid}", json={**SCHED, "snapshot_id": 1})
    assert r.json["limited_to"] is None
    assert fire(world, sid)[0].startswith("OK: 2/2")
    assert {ip for ip, *_ in device} == {"1", "3"}


def test_limited_user_cannot_lift_a_limit(world, device):
    grant(world, "schedules_manage")
    c = login(world, "lim")
    sid = c.post("/api/schedules", json=SCHED).json["id"]
    grant(world, "schedules_manage", layouts=())
    assert c.put(f"/api/schedules/{sid}", json={**SCHED, "lift_limit": True}).status_code in (200, 400)
    fire(world, sid)
    assert {ip for ip, *_ in device} == {"1"}


def test_stale_schedule_page_does_not_lift_a_limit(world):
    grant(world, "snapshots_create", "schedules_create")
    c = login(world, "lim")
    sid = c.post("/api/schedules", json=SCHED).json["id"]
    mine = c.post("/api/snapshots", json={"name": "mine"}).json["id"]
    assert c.put(f"/api/schedules/{sid}", json={**SCHED, "snapshot_id": mine}).status_code == 200
    full = login(world, "old")
    stale = {**SCHED, "name": "typo fixed", "loaded_snapshot_id": 2}
    assert full.put(f"/api/schedules/{sid}", json=stale).status_code == 409
    now = full.get(f"/api/schedules/{sid}").json
    assert (now["limited_to"], now["snapshot_id"], now["name"]) == ("lim", mine, "x")


def test_own_schedule_can_be_retimed_after_losing_a_receiver(world):
    grant(world, "schedules_create")
    c = login(world, "lim")
    sid = c.post("/api/schedules", json=SCHED).json["id"]
    grant(world, "schedules_create", layouts=())                  # snapshot 2 no longer visible
    assert c.put(f"/api/schedules/{sid}", json={**SCHED, "time_of_day": "12:00"}).status_code == 200
    assert c.put(f"/api/schedules/{sid}", json={**SCHED, "snapshot_id": 1}).status_code == 400


def test_edits_to_one_schedule_wait_for_each_other(world):
    """The second edit must see the first one's owner and snapshot."""
    import threading
    from app import db
    from app.models import ScheduledRecall
    grant(world, "schedules_manage")
    c = login(world, "lim")
    sid = c.post("/api/schedules", json=SCHED).json["id"]
    done = threading.Event()
    with world.app_context():
        db.session.get(ScheduledRecall, sid, with_for_update={"of": ScheduledRecall})
        t = threading.Thread(target=lambda: (c.patch(f"/api/schedules/{sid}/toggle"), done.set()))
        t.start()
        assert not done.wait(0.7)
        db.session.commit()
    t.join(10)
    assert done.is_set()


# ── Admin API ─────────────────────────────────────────────────────────────

def test_admin_page_and_listing(world):
    c = login(world, "admin")
    page = c.get("/access")
    assert page.status_code == 200 and b"can be bypassed" in page.data
    users = {u["username"]: u for u in c.get("/api/access/users").json}
    assert set(users) == {"admin", "old", "lim", "new"}
    assert c.delete("/api/access/users/0").status_code == 404        # the first-start marker
    assert users["new"]["level"] == "none" and "password_hash" not in users["new"]


@pytest.mark.parametrize("body", [
    None, [], {}, {"level": "admin"}, {"level": "restricted", "capabilities": ["root"]},
    {"level": "restricted", "capabilities": "sources_route"}, {"level": "restricted", "receiver_ids": [999]},
    {"level": "restricted", "receiver_ids": ["1"]}, {"level": "restricted", "receiver_ids": [True]},
    {"level": "restricted", "all_resources": "yes"}])
def test_bad_input_changes_nothing(world, body):
    c = login(world, "admin")
    assert c.put(f"/api/access/users/{LIM}", json=body).status_code == 400
    assert c.get(f"/api/access/users/{LIM}").json["configured"] is False
    assert c.put("/api/access/users/999", json={"level": "full"}).status_code == 404


def test_implied_capabilities_are_stored(world):
    assert grant(world, "schedules_manage")["capabilities"] == [
        "schedules_create", "schedules_manage", "schedules_view"]


def test_stale_page_cannot_undo_a_newer_change(world):
    a, url = login(world, "admin"), f"/api/access/users/{LIM}"
    grants = {"level": "restricted", "capabilities": ["snapshots_recall"], "receiver_ids": [1]}
    assert a.put(url, json={**grants, "updated_at": None}).status_code == 200
    first = a.get(url).json["updated_at"]
    assert a.put(url, json={**grants, "updated_at": None}).status_code == 409   # page from before it was set up
    r = a.put(url, json={**grants, "receiver_ids": [1, 2], "updated_at": first})
    assert r.status_code == 200 and r.json["updated_at"] != first               # grants alone count as a change
    grant(world, level="none", groups=(), layouts=())
    r = a.put(url, json={**grants, "updated_at": r.json["updated_at"]})
    assert r.status_code == 409 and r.json["user"]["level"] == "none"
    assert a.get(url).json["level"] == "none" and a.get(url).json["receiver_ids"] == []


def test_group_deleted_while_saving_is_a_conflict(world, monkeypatch):
    from app import db
    from app.routes import access_api
    a = login(world, "admin")
    grant(world)
    real, engine = access_api._summary, create_engine(URL)

    def summary(profile):          # last step before the commit
        out = real(profile)
        with engine.begin() as other:
            other.execute(text("DELETE FROM leash.receiver_groups WHERE id = 1"))
        return out
    monkeypatch.setattr(access_api, "_summary", summary)
    r = a.put(f"/api/access/users/{LIM}", json={"level": "restricted", "group_ids": []})
    engine.dispose()
    assert r.status_code == 409 and r.json["user"]["layout_ids"] == [1]      # nothing saved


def test_removed_profile_leaves_no_grants(world):
    from app import db
    a = login(world, "admin")
    grant(world, receivers=(3,))
    assert a.delete(f"/api/access/users/{LIM}").status_code == 200
    with world.app_context():
        for t in ("receiver", "group", "layout"):
            assert db.session.execute(text(f"SELECT count(*) FROM leash.access_{t}_grants")).scalar() == 0
        db.session.execute(text(f"INSERT INTO leash.access_receiver_grants VALUES ({LIM}, 4)"))   # stray row
        db.session.commit()
    assert grant(world, receivers=(1,))["receiver_ids"] == [1]


def test_unknown_level_in_db_fails_closed(world):
    from app import db
    from app.models import AccessProfile
    with world.app_context():
        db.session.add(AccessProfile(user_id=LIM, level="superuser"))
        db.session.commit()
    assert login(world, "lim").get("/api/receivers").status_code == 403


# ── First start ───────────────────────────────────────────────────────────

def test_upgrade_keeps_existing_users_once(app):
    from app import db
    from app.models import AccessProfile
    from app.services import access
    with app.app_context():
        marker = AccessProfile.query.one()                 # brand-new install: nobody
        assert marker.user_id == access.MARKER_USER_ID and marker.level == "none"
        db.session.delete(marker)
        db.session.commit()
        access.bootstrap(app, existing_install=True)
        assert {p.user_id: p.level for p in AccessProfile.query} == {
            access.MARKER_USER_ID: "none", OLD: "full", LIM: "full", NEW: "full"}
        db.session.delete(db.session.get(AccessProfile, NEW))
        db.session.commit()
        access.bootstrap(app, existing_install=True)       # second start: not again
        assert db.session.get(AccessProfile, NEW) is None


def test_auth_off_is_open(world):
    world.config["AUTH_DB_SCHEMA"] = ""
    c = world.test_client()
    assert len(c.get("/api/receivers").json) == 4
    for page in ("/", "/groups", "/layouts/1", "/snapshots", "/schedules", "/operator", "/access"):
        assert c.get(page).status_code == 200, page
