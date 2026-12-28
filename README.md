# Leash — NDI Source Control

Flask/Python application that centrally controls a network of **BirdDog NDI PLAY** receivers.
Replaces a QSYS Lua script as the single routing control point for up to 254 receivers on a shared subnet.
SQLite for development, PostgreSQL-ready for production.

Current version: **1.7.0**

---

## Features

| Feature | Summary |
|---|---|
| **Auto-scan** | Probes the configured NDI ranges (a /24 or a wider VLAN like a /21) concurrently, identifies BirdDog PLAY devices via `/about`, auto-creates receiver records |
| **Dashboard** | Grid of all receivers — live status, hostname, current source, inline source selector |
| **Source registry** | NDI sources persist in the DB with a **stable index** that never changes, even when a source goes offline |
| **Groups** | Tag receivers into named groups; send one source to all members at once |
| **Layouts** | Drag-and-drop spatial canvas pages that mirror your physical room floor plan |
| **Snapshots** | Save and recall routing state — full or partial (any subset of receivers) |
| **Schedules** | Cron-like automation — recall a snapshot on selected days at a set time |
| **Persistent enforcement** | After a scheduled recall, poll receivers and correct any source drift for a configurable window |
| **Tractus Project** | Overlay ("project") a source on top of Tractus MV viewer outputs — manual one-shot, timed cycling playlist, or hold/takeover cues fired by show control. Every command goes to all Tractus hosts |
| **External API** | `/api/v1/` for QSYS, Crestron, AMX — route by stable index or source name |
| **Operator view** | Mobile-first `/operator` page with bottom-tab navigation for control on the move |
| **Receiver search** | Sticky filter bar on the dashboard — type any hostname fragment or IP last octet |
| **Responsive UI** | Tables collapse to card lists on phone, touch-friendly canvas drag, full-screen modals |
| **Syslog audit log** | Every source change, discovery, scan, and device error written to syslog |
| **Per-user access** | Limit an account to chosen receivers, groups and layouts, and to chosen actions (routing, snapshots, schedules, …) |
| **Auto-migrations** | DB schema is always current on startup — no manual migration commands needed |

---

## Project Structure

```
Leash/
├── app/
│   ├── __init__.py              # App factory — migrations, syslog, scheduler
│   ├── __version__.py           # Version string
│   ├── models.py                # All SQLAlchemy models
│   ├── routes/
│   │   ├── main.py              # HTML page routes
│   │   ├── api.py               # Internal REST API (/api/)
│   │   ├── groups_api.py        # Groups API
│   │   ├── layouts_api.py       # Layouts API
│   │   ├── snapshots_api.py     # Snapshots API
│   │   ├── schedules_api.py     # Schedules API
│   │   ├── project_api.py       # Tractus Project cues + viewers API
│   │   ├── access_api.py        # Per-user access API (admin only)
│   │   └── external_api.py      # External integration API (/api/v1/)
│   ├── services/
│   │   ├── birddog_client.py    # Async BirdDog REST client (full v2.0 coverage)
│   │   ├── scanner.py           # Subnet scanner
│   │   ├── scheduler.py         # APScheduler — recalls + enforcement
│   │   ├── projector.py         # Tractus projector playlist engine (own thread)
│   │   ├── tractus_client.py    # Tractus MV client — sources, viewers, project commands
│   │   ├── access.py            # Who may do what: levels, rights, receiver scope
│   │   ├── auth_service.py      # Shared users table, and which sign-in rule applies
│   │   ├── app_access.py        # Old sign-in rule → 321Theater's answer (same file in every app)
│   │   ├── theater_access.py    # 321Theater's own file — don't edit
│   │   └── audit_log.py         # Structured syslog helpers
│   ├── static/
│   │   ├── css/style.css
│   │   └── js/
│   │       ├── main.js          # Shared: toast, scan, discover, reload, search filter, mobile suggest
│   │       ├── operator.js      # Operator view — tabs, recall, group send, auto-refresh
│   │       ├── groups.js
│   │       ├── layout.js        # Canvas drag (mouse + touch)
│   │       ├── snapshots.js
│   │       ├── schedules.js
│   │       ├── project.js
│   │       └── receiver_detail.js
│   └── templates/
│       ├── base.html
│       ├── index.html
│       ├── operator.html        # Mobile-first control surface (/operator)
│       ├── receiver_detail.html
│       ├── groups.html
│       ├── layouts.html
│       ├── layout_view.html
│       ├── snapshots.html
│       ├── schedules.html
│       ├── project.html         # Tractus Project tab (/project)
│       ├── sources.html
│       └── partials/
├── docs/
│   ├── HTTPS.md                 # Putting Leash behind HTTPS (Caddy or nginx)
│   └── qsys_integration.lua     # Sample QSYS Lua integration script
├── migrations/                  # Alembic migration files (auto-managed)
├── config.py                    # Dev / Production config classes
├── run.py                       # Dev entry point
├── requirements.txt
├── leash.service                # systemd unit reference (written by install.sh)
├── install.sh                   # production install: service + systemctl
├── .env.example
├── CHANGELOG.md
└── README.md
```

---

## Quick Start (Development)

### 1. Clone and create a virtualenv

Needs Python 3.10 or later.

```bash
cd ~
git clone <repo-url> Leash
cd Leash

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure

```bash
cp .env.example .env
# Edit .env — at minimum set SECRET_KEY
# Leave DATABASE_URL commented out to use SQLite
```

### 3. Run

```bash
python run.py
```

Open `http://localhost:5000`.

> **No manual DB setup needed.** On first run, Leash automatically initialises
> the migrations directory, generates the initial schema migration, and applies
> it.  On subsequent runs it only applies pending migrations.

---

## Production Deployment (systemd)

### 1. Prepare

```bash
cd ~/Leash
cp .env.example .env
# Set FLASK_ENV=production, DATABASE_URL (PostgreSQL), and SECRET_KEY
```

### 2. Install the service

```bash
sudo bash ~/Leash/install.sh
```

The script writes a concrete `/etc/systemd/system/leash.service` with the correct user and paths, then enables and starts the service.

### 3. Turn on HTTPS

On plain HTTP a login can be copied off the network. [docs/HTTPS.md](docs/HTTPS.md)
sets it up, and keeps Q-SYS working.

### 4. Logs

```bash
# Service logs (stdout/stderr from gunicorn)
sudo journalctl -u leash -f

# Audit log (source changes, discovery events, errors)
journalctl -t leash -f
# or
grep 'leash' /var/log/syslog | tail -50
```

### Gunicorn worker note

The service runs `--workers 1 --threads 4`.  **Do not increase workers.**
The background scheduler (APScheduler) lives inside the worker process —
multiple workers would fire every scheduled recall N times and run N
parallel enforcement pollers.  Threads handle HTTP concurrency instead.

---

## PostgreSQL

```bash
sudo -u postgres psql
CREATE USER leash WITH PASSWORD 'your-password';
CREATE DATABASE leash OWNER leash;
\q
```

Update `.env`:

```
DATABASE_URL=postgresql://leash:your-password@localhost/leash
```

`psycopg2-binary` is already in `requirements.txt`.  Auto-migration handles
the schema on first startup.

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `FLASK_ENV` | `development` | `development` or `production` |
| `SECRET_KEY` | insecure default | Flask session secret — **change in production** |
| `DATABASE_URL` | SQLite in project dir | Full database URI |
| `NDI_SUBNET_PREFIX` | `10.1.248.` | Primary IP prefix. Receivers on this /24 are addressed by last octet (`83`); receivers elsewhere in the NDI range by more octets (`250.17`) |
| `NDI_SCAN_RANGES` | _(empty)_ | What **Scan Network** probes — comma-separated CIDRs and/or ranges, e.g. `10.1.248.0/21` or `10.1.248.0/24, 10.1.250.1-10.1.250.99`. Empty = the prefix /24 only. Max 8192 hosts. Editable in Settings → BirdDog Network |
| `NDI_DEVICE_PORT` | `8080` | BirdDog HTTP API port |
| `NDI_DEVICE_PASSWORD` | `birddog` | BirdDog device password |
| `HTTP_TIMEOUT` | `5` | Per-device request timeout (seconds) |
| `RECALL_CONCURRENCY` | `10` | Max simultaneous device contacts during recalls and enforcement corrections |
| `ENFORCEMENT_INTERVAL` | `60` | How often (seconds) the enforcement poller checks active persistence windows |
| `API_KEY` | _(unset)_ | External API key for `/api/v1/`; leave unset for open LAN access |
| `LEASH_BIND` | `0.0.0.0:5000` | Address the systemd service listens on. `127.0.0.1:5000` behind an HTTPS proxy |
| `SESSION_COOKIE_SECURE` | `0` | Set to `1` once Leash is on [HTTPS](docs/HTTPS.md) |
| `TRUSTED_PROXY_IPS` | `127.0.0.1,::1` | HTTPS proxies whose `X-Forwarded-For` is believed, so the login limit counts real clients |
| `AUTH_DB_SCHEMA` | _(unset)_ | Postgres schema holding the shared `users` table. Set it to require login; leave unset to run with no login screen (dev/SQLite). |
| `APP_ACCESS_ENFORCE` | `0` | `1` = [321Theater decides](#321theater-decides-who-gets-in) who gets in and who is an administrator |
| `APP_URL` | _(unset)_ | Leash's own address (`http://` or `https://`), shown in 321Theater's app list |
| `THEATER_URL` | _(unset)_ | 321Theater's address, linked from the "no access" page |
| `APP_ACCESS_KEY`, `APP_ACCESS_NAME` | `leash`, `Leash` | Leash's identity in 321Theater. Change only for a test copy; a new key starts with no users |
| `AUTH_FORGOT_PASSWORD_URL` | _(unset)_ | External password-change URL shown on the login page; also settable in the Settings UI |

---

## Authentication

Set `AUTH_DB_SCHEMA` to the Postgres schema that holds the shared `users`
table to require login (leave it unset for an open dev/SQLite instance).

There are two rules for who gets in. The old one, below, applies until you
switch to [321Theater's answer](#321theater-decides-who-gets-in).
With the old rule, access is gated by two independent per-user flags on that table, both
`INTEGER 0/1` and read-only from Leash's side (the sibling 321Theater app
owns writing them):

| Flag | Effect in Leash |
|---|---|
| `is_app_user` | **Login gate** — any account with this set to `1` may log in. What it can then do is set in Leash, on the [Access page](#user-access). |
| `is_app_admin` | Marks an administrator; required for admin-only features (e.g. the Settings APIs) and shows the "Admin" badge. |

The flags are independent — there is no "admin implies user", so an
administrator needs **both** `is_app_user` (to log in) and `is_app_admin`.
Leash re-checks them roughly every 5 minutes. If `is_app_user` is revoked,
Leash shows a "no access" page (with Sign out) but leaves the shared session
alone, so the user stays signed in to the other apps.

Sessions are shared with the sister apps through `<AUTH_DB_SCHEMA>.app_sessions`
(cookie `session`): signing in to any of them signs you in to Leash, and
signing out of any of them signs you out everywhere. Leash's database role
needs `USAGE` on the schema, `SELECT` on `users`, and `SELECT, INSERT, UPDATE,
DELETE` on `app_sessions`. Leash only creates `app_sessions` if it doesn't
exist yet. Updating is `git pull` and a service restart.

### 321Theater decides who gets in

321Theater 3.110 and later keeps a list of apps and of who may open each one
(Settings → Connected Apps). Leash puts itself in that list when it starts, as
`leash`. `APP_ACCESS_ENFORCE` says what it does with the answer:

| `APP_ACCESS_ENFORCE` | Who gets in |
|---|---|
| `0` (default) | The two flags above, exactly as before. The audit log says who 321Theater would refuse (`ACCESS_WOULD_REFUSE`) or no longer make an administrator (`ACCESS_WOULD_LOSE_ADMIN`). |
| `1` | 321Theater. A user needs App User or App Admin there, **and** access to Leash. App Admin makes them an administrator, and no longer needs App User as well. |

With `1`:

- **Users still need a level in Leash.** 321Theater decides who gets in; the
  [Access page](#user-access) decides what they may do. Someone 321Theater lets in
  has no access until a Leash administrator sets a level, unless they are an
  administrator. The Access page lists the people 321Theater lets in.
- A refused user gets a 403 page and stays signed in to the other apps. Removed
  access takes effect within 30 seconds, and at once for schedules.
- Locked accounts, and users with a temporary password, are refused. The latter
  must first set a new password in 321Theater. Until then their schedules are
  skipped too, if they are Limited users.
- If the database gives no answer, Leash answers 503 and lets nobody in.

The database owner runs this once (with your `AUTH_DB_SCHEMA` and Leash's role):

```sql
GRANT USAGE ON SCHEMA shared TO leash;
GRANT SELECT ON shared.app_access_check TO leash;
GRANT SELECT, INSERT, UPDATE ON shared.app_registry TO leash;
```

These come on top of the rights on `users` and `app_sessions` above. Don't give
Leash write rights on `app_access` or `users`.

Switching over:

1. Update 321Theater to 3.110 or later and run the `GRANT`s.
2. Update Leash and restart it. Nothing changes for anybody yet.
3. In 321Theater, open Settings → Connected Apps → Leash and select its users,
   administrators included: App Admin alone does not open Leash.
4. Watch the audit log for a few days, until `ACCESS_WOULD_REFUSE` and
   `ACCESS_WOULD_LOSE_ADMIN` only name people for whom that is right.
5. Set `APP_ACCESS_ENFORCE=1` in `.env` and restart. Set it back to `0` and
   restart to undo.

---

## User access

Accounts live in the shared directory; what each one may do in Leash is set by
an administrator on the **Access** page (`/access`) and stored in Leash's own
schema. Leash never writes to the shared `users` table.

| Level | What it means |
|---|---|
| **Admin** | An administrator in the shared directory (`is_app_admin`, or App Admin with access to Leash when [321Theater decides](#321theater-decides-who-gets-in)). Everything, including Access and saving Settings. |
| **Full operator** | Everything except saving Settings and the Access page. |
| **Limited** | Only the receivers and actions an admin picked. |
| **No access** | Can sign in to the sister apps but not Leash. The default for any account nobody has set up. |

A **Limited** user gets a set of receivers and a set of rights:

- **Receivers** — individual receivers, whole groups, and/or layouts. A group or
  layout brings along every receiver on it, including ones added later. Or
  "Everything" for a user who may reach all receivers but not do everything.
- **Rights** — each is a separate tick box: change sources; restart/reboot;
  device settings; see IP addresses; recall / create / edit anyone's snapshots (presets); view /
  create / edit anyone's schedules. Without "Change sources", a snapshot can only
  hold what was live when it was captured.

Everything else is hidden from them, and the server answers `404` for it. They
see a snapshot or schedule if every receiver in it is theirs, or if they created
it. They never get network scan, source discovery, Reboot All, the Project tab,
cameras, Settings, or the editing of groups and layouts.

Good to know:

- **IP addresses are hidden** from Limited users unless "See IP addresses" is
  ticked, on the pages and in the API replies behind them. "Device settings"
  needs it, because those contain addresses. Hiding is not blocking: anyone who
  can reach the devices' network can still find them by scanning it, so keep
  user computers off it.
- **Changes apply immediately**, to sessions that are already open too.
  (Changes to the two shared flags take up to 5 minutes, as before; with
  `APP_ACCESS_ENFORCE=1`, changes in 321Theater take up to 30 seconds.)
- **Schedules follow their creator.** A schedule made by a Limited user only
  does what that user may still do when it fires. Take away a receiver and it is
  left out; take away the scheduling right or the account and the schedule is
  skipped, with the reason under Last Run. A Limited user who picks a different
  snapshot on someone else's schedule becomes its creator. Full operators see
  whose limits apply when they edit the schedule, and can lift them there;
  picking another snapshot lifts them too.
- **Full operators can edit groups and layouts**, and so can change what a
  Limited user reaches through them.
- **Set an API key.** `/api/v1` has no users. Without `API_KEY` anyone on the
  network can route any receiver through it, whatever is set here. The Access
  page warns while no key is set. The same goes for the BirdDog devices' own web
  interface, if users can reach that network directly.
- **Upgrading from 1.5 or earlier:** accounts that already had `is_app_user` are
  kept as Full operators, once, on the first start. Accounts enabled after that
  start at No access.

Changes are written to the audit log as `ACCESS_CHANGED`, refused requests as
`ACCESS_DENIED`.

### Going back to 1.5

1.5 has no limits: every account with `is_app_user` gets full control again, and
its automatic migration deletes everything set on the Access page. Schedules made
by Limited users would then run without limits, also after upgrading again, so
switch them off first. Stop Leash, run this (with your `DB_SCHEMA` if it isn't
`leash`), then start the old version:

```sql
UPDATE leash.scheduled_recalls SET enabled = false, enforcing_until = NULL
WHERE owner_user_id IS NOT NULL;
```

Upgrading again starts over: accounts with `is_app_user` become Full operators
and have to be limited again.

### Adding a route

Limited users can only reach endpoints listed in `ENDPOINT_POLICY`
(`app/services/access.py`), so a new route is closed to them by default. To open
one, add it there and read rows with `access.query()` / `access.fetch()` rather
than `Model.query`.

### Tests

They need a scratch Postgres database; its `leash` and `shared` schemas are
dropped and recreated.

```bash
pip install pytest
TEST_DATABASE_URL=postgresql://user:pw@localhost/leash_test python -m pytest tests
```

---

## Mobile / Operator View

Leash is designed to be usable from a phone while walking the venue.

### `/operator` — streamlined mobile control surface

A dedicated page with bottom-tab navigation built for one-handed thumb use:

| Tab | What you can do |
|---|---|
| **Receivers** | Sticky search bar (filters by hostname or IP last octet), live receiver list with full-width source dropdowns, show/hide offline toggle |
| **Snapshots** | One-tap recall — applies a saved routing to every online receiver and reports succeeded / attempted |
| **Groups** | Pick a source, tap send — pushes it to every online member of the group |
| **PTZ** | Quick links into the per-camera control page (only shown when cameras are enabled) |

State auto-refreshes every 20 seconds while the tab is in the foreground.
The page suggests itself once via a dismissable banner the first time a
mobile user lands on a normal page — it never force-redirects.

### Receiver search on the main dashboard

Above the receivers grid on `/`, a search input filters cards client-side
as you type. Matches against hostname and IP last octet from one box:

- Typing `83` highlights `.83` devices
- Typing `lobby` shows every card whose hostname contains "lobby"
- Sticky to the top of the viewport on phones, inline on desktop

### Responsive UI

- Schedule and snapshot tables collapse into touch-friendly card lists
  below the `md` breakpoint, with desktop tables unchanged
- Layouts list shows up/down reorder buttons on phone (HTML5 drag doesn't
  work on touch); same persistence as the desktop drag
- Layout canvas supports both mouse and touch drag for repositioning
- Modals that carry lots of fields (Capture, Schedule, Add Receivers to
  Layout, Manage Members, Scan Results) become fullscreen on phones
- All small action buttons hit ≥38 px tap targets on phone; selects bump
  to 16 px to stop iOS from zooming on focus

---

## Scheduled Recalls and Persistent Enforcement

Schedules are managed at **Schedules** in the navbar.

1. Create a schedule: pick a snapshot, select days, set a time (local server time, 24-hour).
2. Enable **Persistent enforcement** and set a window (e.g. 60 minutes).

When a persistent schedule fires:

- The snapshot is recalled immediately (receivers batched at `RECALL_CONCURRENCY` at a time).
- `enforcing_until` is set to `now + window`.
- Every `ENFORCEMENT_INTERVAL` seconds, Leash polls every receiver in the snapshot
  via a lightweight `/connectTo` call and corrects any source drift.
- Receivers that were **offline** when the schedule fired are corrected automatically
  when they come back online during the window.
- **Multiple overlapping windows** on the same receiver: most-recently-fired schedule wins.
- Click **Stop** in the table or call `DELETE /api/schedules/<id>/enforcement` to end early.

Tune `RECALL_CONCURRENCY` and `ENFORCEMENT_INTERVAL` in `.env` to match your network size.

---

## Tractus Project (source overlay)

The **Project** tab drives the Tractus MV "projector": a source overlaid full-frame on top
of a viewer's multiview output (`/viewer/{n}/project/source/{name}`), cleared with
`/viewer/{n}/project/stop`. **Every command is sent to every host in `TRACTUS_MV_HOSTS`**
so mirrored Tractus servers always show the same thing.

### Manual
The **Viewers — Manual Project** panel lists the viewers each host reports (`/viewers`) and
what each is projecting right now (— = normal view; hosts that disagree are shown in red).

The checkboxes choose which viewers the **Project** / **Stop** buttons act on: check one or
more viewers, pick a source, and press **Project** (overlay it) or **Stop** (back to normal).
The line above the buttons spells out the current selection, and the buttons stay disabled
until there is something to act on. This is a one-off command, separate from cues; a viewer
marked `cue` is being driven by an active cue and will be overridden at that cue's next change.

Every setting and column on the page has an ⓘ tooltip explaining what it does.

### Cues
A cue is a saved projection you arm now and fire later — from the UI or from show control
by its **trigger code** (e.g. `weather`).

| Field | Meaning |
|---|---|
| Source | NDI source to project, chosen from a dropdown. Known-but-offline sources are listed too, so you can arm a cue for a feed that only comes up during an event |
| Target viewers | Defaults to **All viewers** (every viewer on every host, including ones added later). Pick viewers from the dropdown to target only those — each appears as a removable chip |
| Mode `cycle` | Take a turn in the playlist: project for *On* seconds, clear back to normal for *Off* seconds |
| Mode `hold` | Take over the viewers continuously until released |
| Priority | Between overlapping hold cues, the highest wins (ties → most recently activated) |
| Playlist order | Order cycle cues take their turns in (lowest first) |

### How the playlist plays
All active **cycle** cues share one timeline so every viewer and host flips together:

```
promo on (10s) → normal (30s) → radar on (10s) → normal (30s) → promo on …
```

- Activating a cycle cue adds it to the rotation (it starts immediately if the rotation was
  idle). Pass `now=1` to jump the rotation straight to it.
- Deactivating the cue currently on air clears it immediately and the rotation moves on.
- An active **hold** cue overrides its viewers; the rotation keeps running underneath, so
  when the hold is released those viewers fall straight back into the playlist (or the
  normal view if nothing else is active).
- `duration=<seconds>` on activation auto-releases the cue — e.g. a weather warning that
  expires on its own.
- **All Clear** (or `/api/v1/project/clear`) deactivates everything.

Leash only touches viewers an active cue targets. When the last cue releases a viewer it
sends one `project/stop` and then leaves it alone.

### Reliability
- The engine runs on its own thread with sub-second timing; active cues are stored in the
  DB, so a Leash restart resumes where it left off.
- A command only counts as applied after that host answers 200. A host that is down is
  retried (10 s back-off) and caught up as soon as it returns, without holding up the others.
- Every 30 s Leash re-reads `/viewers`; if a host restarted and lost its projection, it is
  re-sent automatically.

### Show-control examples
```bash
# Severe weather: flip every output to radar until released
curl "http://leash/api/v1/project/cues/weather/activate?api_key=KEY"
curl "http://leash/api/v1/project/cues/weather/deactivate?api_key=KEY"

# Add the alt source to the rotation for 1 hour, starting now
curl -X POST -H "X-API-Key: KEY" "http://leash/api/v1/project/cues/alt/activate?duration=3600&now=1"

# Back to the normal view everywhere
curl "http://leash/api/v1/project/clear?api_key=KEY"
```

---

## API Reference

### Internal API (`/api/`)

#### Version

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/version` | Returns `{"version": "1.0.0"}` |

#### Subnet Scan

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/scan` | Scan subnet; upsert found BirdDog PLAY devices; mark missing offline |

Body (optional): `{"start": 1, "end": 254}`

#### Receivers

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/receivers` | List all |
| POST | `/api/receivers` | Add `{"ip_last_octet":"83","label":"..."}` |
| GET | `/api/receivers/<id>` | Get one |
| PUT | `/api/receivers/<id>` | Update label / IP octet |
| DELETE | `/api/receivers/<id>` | Remove |
| GET | `/api/receivers/bulk-reload` | Concurrent status refresh for all |
| GET | `/api/receivers/<id>/status` | Poll live status from device |
| POST | `/api/receivers/<id>/source` | Set NDI source `{"source_name":"..."}` |
| POST | `/api/receivers/<id>/reboot` | Reboot device |
| POST | `/api/receivers/<id>/restart` | Restart video subsystem |
| GET | `/api/receivers/<id>/settings/<group>` | Read a settings group |
| POST | `/api/receivers/<id>/settings/<group>` | Write a settings group |

**Settings groups:** `decode_setup`, `decode_transport`, `decode_status`,
`encode_setup`, `encode_transport`, `analog_audio`, `operation_mode`,
`video_output`, `ptz`, `exposure`, `white_balance`, `picture`, `colour_matrix`,
`advanced`, `external`, `detail`, `gamma`, `sil2_codec`, `sil2_enc`,
`ndi_discovery`, `ndi_group`, `ndi_offsubnet`

#### Sources

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/sources` | List all cached sources |
| POST | `/api/sources/discover` | Run discovery on a reference device and merge results |
| DELETE | `/api/sources/<id>` | Remove a source from the registry |

#### Groups

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/groups` | List all groups |
| POST | `/api/groups` | Create `{"name":"...","color":"#hex","description":"..."}` |
| GET | `/api/groups/<id>` | Get group with members |
| PUT | `/api/groups/<id>` | Update name / color / description |
| DELETE | `/api/groups/<id>` | Delete group |
| POST | `/api/groups/<id>/receivers` | Add members `{"receiver_ids":[1,2]}` |
| DELETE | `/api/groups/<id>/receivers` | Remove members `{"receiver_ids":[1,2]}` |
| POST | `/api/groups/<id>/source` | Send source to all online members `{"source_name":"..."}` |

#### Layouts

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/layouts` | List all layouts |
| POST | `/api/layouts` | Create `{"name":"...","bg_color":"#hex"}` |
| GET | `/api/layouts/<id>` | Get layout with positions |
| DELETE | `/api/layouts/<id>` | Delete layout |
| PUT | `/api/layouts/<id>/positions` | Replace all positions `[{"receiver_id":1,"x_pct":10,"y_pct":20},...]` |
| POST | `/api/layouts/<id>/receivers` | Add receiver to layout |
| DELETE | `/api/layouts/<id>/receivers/<receiver_id>` | Remove receiver from layout |

#### Snapshots

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/snapshots` | List all |
| POST | `/api/snapshots` | Capture `{"name":"...","receiver_ids":[1,2]}` — omit `receiver_ids` to capture all receivers |
| GET | `/api/snapshots/<id>` | Get snapshot with all entries |
| POST | `/api/snapshots/<id>/recall` | Recall — pass `{"receiver_ids":[1,2]}` to restore only a subset, omit for all |
| DELETE | `/api/snapshots/<id>` | Delete |
| PATCH | `/api/snapshots/<id>/entries/<entry_id>` | Update one entry's saved source `{"source_name":"..."}` |
| PATCH | `/api/snapshots/<id>/entries` | Bulk-update saved source `{"entry_ids":[1,2],"source_name":"..."}` |
| DELETE | `/api/snapshots/<id>/entries` | Remove receivers from snapshot `{"entry_ids":[1,2]}` |

#### Schedules

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/schedules` | List all |
| POST | `/api/schedules` | Create (see body below) |
| GET | `/api/schedules/<id>` | Get one |
| PUT | `/api/schedules/<id>` | Update |
| DELETE | `/api/schedules/<id>` | Delete |
| PATCH | `/api/schedules/<id>/toggle` | Flip enabled flag |
| DELETE | `/api/schedules/<id>/enforcement` | Stop an active enforcement window early |

Schedule body:

```json
{
  "name": "Morning show",
  "snapshot_id": 3,
  "days_of_week": "0,1,2,3,4",
  "time_of_day": "08:30",
  "enabled": true,
  "persistent": true,
  "persist_minutes": 60
}
```

`days_of_week`: comma-separated integers, 0 = Monday … 6 = Sunday.
`time_of_day`: HH:MM, **local server time**, 24-hour.

#### Access (admin only)

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/access/users` | Every account that can sign in, with its Leash access |
| GET | `/api/access/users/<id>` | One account |
| PUT | `/api/access/users/<id>` | Replace its access: `level`, `capabilities`, `all_resources`, `receiver_ids`, `group_ids`, `layout_ids`. Send the last `updated_at` you read to get `409` instead of overwriting a newer change |
| DELETE | `/api/access/users/<id>` | Remove its access |

#### Tractus Project

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/project/viewers` | Live viewers from every host, merged by index |
| POST | `/api/project/manual` | One-shot `{"viewers":[0,1],"source":"NAME"}` — omit `source` to stop |
| GET | `/api/project/status` | Engine state + active cues |
| GET / POST | `/api/project/cues` | List / create |
| PUT / DELETE | `/api/project/cues/<id>` | Update / delete (a live cue is stopped first) |
| POST | `/api/project/cues/<id>/activate` | Body `{"duration":600,"now":true}` (both optional) |
| POST | `/api/project/cues/<id>/deactivate` | Release |
| POST | `/api/project/clear` | Release every cue |

Cue body:

```json
{
  "name": "Severe weather radar",
  "code": "weather",
  "source_name": "WX (Radar)",
  "viewers": [],
  "mode": "hold",
  "dwell_seconds": 10,
  "gap_seconds": 30,
  "priority": 10,
  "sort_order": 0
}
```

`code`: lowercase letters, digits, `-`, `_`. `viewers`: `[]` = all viewers.

---

### External Integration API (`/api/v1/`)

Designed for QSYS, Crestron, AMX, or any HTTP client.

**Authentication:** If `API_KEY` is set in `.env`, include it as:
- Header: `X-API-Key: <key>`
- Query string: `?api_key=<key>`

Leave `API_KEY` unset for unauthenticated access on a trusted LAN.

#### Sources

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/v1/sources` | All sources — online and offline — with stable indexes |
| GET | `/api/v1/sources/online` | Currently-visible sources only |
| GET | `/api/v1/sources/<index>` | Look up by stable index |

#### Receivers

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/v1/receivers` | All receivers with current source and source index |
| GET | `/api/v1/receivers/<octet>` | One receiver by IP last octet |

#### Routing

| Method | Endpoint | Body | Description |
|---|---|---|---|
| POST | `/api/v1/route` | `{"ip_octet":"83","source":4}` | Route one receiver |
| POST | `/api/v1/route/bulk` | `[{"ip_octet":"83","source":4},...]` | Route many concurrently |

`ip_octet` (and `/api/v1/receivers/<octet>`) accepts a bare last octet for the primary /24, a partial address such as `250.17`, or a full IP — use one of the latter for receivers outside the `NDI_SUBNET_PREFIX` /24.

`source` can be a **stable integer index** or a **source name string**.

#### Tractus Project cues

Every endpoint accepts **GET or POST**, so a show-control system can fire a plain URL.
`<cue>` is the cue's trigger code (e.g. `weather`) or its numeric id. Parameters can go in
the query string or a JSON body.

| Endpoint | Description |
|---|---|
| `/api/v1/project/status` | Engine state: phase (`idle`/`dwell`/`gap`), current cue, seconds remaining, host health, per-viewer sync |
| `/api/v1/project/cues` | All cues with active state |
| `/api/v1/project/cues/<cue>/activate` | Activate. Optional `duration=<1–86400 s>` auto-release, `now=1` jump the rotation to it |
| `/api/v1/project/cues/<cue>/deactivate` | Release |
| `/api/v1/project/cues/<cue>/toggle` | Activate if off, release if on (accepts the activate options) |
| `/api/v1/project/clear` | Release every cue — normal view everywhere |

Sample QSYS Lua script: `docs/qsys_integration.lua`

---

## Syslog Audit Log

All operational events are written to syslog (LOCAL0 facility, program tag `leash`).
The socket is auto-detected: `/dev/log` (Linux) or `/var/run/syslog` (macOS).

Log levels:

| Level | Events |
|---|---|
| INFO | Source routed successfully, scan complete, new receiver found, NDI source discovered, snapshot recalled, group send, schedule fired |
| WARNING | Source change failed (device rejected), receiver went offline, source went offline, enforcement drift detected |
| ERROR | Device communication failure (timeout, non-200 response) |

Each source-change entry includes a `via=` tag:

| Tag | Origin |
|---|---|
| `ui` | Receiver dashboard or detail page |
| `group:<name>` | Group bulk send |
| `snapshot:<name>` | Snapshot recall |
| `v1` | External API single route |
| `v1_bulk` | External API bulk route |
| `enforcement` | Persistent enforcement correction |

Sign-in checks against 321Theater are logged as `ACCESS_MODE` (info, at start),
`ACCESS_WOULD_REFUSE`, `ACCESS_WOULD_LOSE_ADMIN` and `ACCESS_REFUSED` (warnings,
with `user=`, `uid=` and `reason=`), and `ACCESS_UNAVAILABLE` and
`ACCESS_NOT_REGISTERED` (warnings; errors with `APP_ACCESS_ENFORCE=1`). The same
line about the same user is not repeated for 1 to 10 minutes.

Tractus Project events are logged as `PROJECT_CUE_ON` / `PROJECT_CUE_OFF` (with
`via=ui|v1|expired|ui-delete`) and `PROJECT_MANUAL` for one-shot projections.

Every audit event also carries an `actor=` field naming who triggered it:

| Actor | Meaning |
|---|---|
| `<username>` | The logged-in user who performed the action through the web UI |
| `api` | A call authenticated by the external `/api/v1` API key |
| `system` | A background job (receiver polling, enforcement, source sync) |
| `anonymous` | An unauthenticated request (auth disabled, or before login) |

Filter Leash audit events:

```bash
journalctl -t leash -f
grep 'leash.audit' /var/log/syslog
```

---

## BirdDog Firmware Notes

Some older BirdDog firmware uses different endpoint capitalisation
(`/ConnectTo` instead of `/connectTo`, `/HostName` instead of `/hostname`).
If a device returns 404 on standard paths, instantiate `BirdDogClient` with
`legacy_paths=True`.

The subnet scanner identifies devices as BirdDog PLAY by checking that the
`HardwareVersion` field in the `/about` response contains `"BirdDog PLAY"`.
Other BirdDog models (encoders, PTZ cameras) are ignored by the scanner.
