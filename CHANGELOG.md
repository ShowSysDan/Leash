# Changelog — Leash NDI Source Control

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

---

## [1.7.0] — 2026-12-28

Leash can leave the question "who gets in?" to 321Theater (3.110 or later).
Nothing changes until you set `APP_ACCESS_ENFORCE=1`.

### Added
- Leash puts itself in 321Theater's list of apps (Settings → Connected Apps) when
  it starts. This needs new database rights; without them sign-in works as before
  and the log says what is missing. See
  [321Theater decides who gets in](README.md#321theater-decides-who-gets-in).
- `APP_ACCESS_ENFORCE`. `0` (default): the `is_app_user` / `is_app_admin` flags
  decide as before, and the audit log says who 321Theater would refuse. `1`:
  321Theater decides who gets in and who is an administrator, at sign-in, on every
  request and when a Limited user's schedule fires. Levels and rights on the Access
  page stay Leash's own.
- `APP_URL` (optional): Leash's address, shown in 321Theater. `THEATER_URL`
  (optional): a link back to 321Theater on the "no access" page.
- `APP_ACCESS_KEY` and `APP_ACCESS_NAME`, for a test copy on the same database.
- Locked and unapproved accounts are told so, and the Access page says why an
  account can't sign in.
- Audit events `ACCESS_MODE`, `ACCESS_WOULD_REFUSE`, `ACCESS_WOULD_LOSE_ADMIN`,
  `ACCESS_REFUSED`, `ACCESS_UNAVAILABLE` and `ACCESS_NOT_REGISTERED`.

---

## [1.6.0] — 2026-12-23

Per-user access: limit an account to chosen receivers and chosen actions.

### Added
- **Access page** (`/access`, admins only) and `/api/access/users`. Each shared
  account is a Full operator, Limited, or has No access. A Limited user gets
  receivers directly, by group or by layout, plus separate rights for changing
  sources, restarting, device settings, snapshots and schedules. See
  [User access](README.md#user-access).
- Limited users are held to an allow-list of endpoints, so a new route is closed
  to them until it is listed. Anything outside their receivers answers 404.
- Schedules created by a Limited user re-check that user's access each time they
  fire and while they enforce.
  Full operators see whose limits apply when editing one, and can lift them.
- Fixed: the syslog audit log and Leash's own warnings were switched off at every
  startup by the database migration step.
- `docs/HTTPS.md`: how to put Leash behind HTTPS. The service reads its listen
  address from `LEASH_BIND` (run `install.sh` again to get this).
- Behind a proxy, the login limit and the sign-in log use the real client
  address instead of counting everyone as one.
- "See IP addresses" right: without it, a Limited user gets no receiver addresses
  on any page or from the API.
- `ACCESS_CHANGED` and `ACCESS_DENIED` audit events.
- First automated tests (`tests/`).

### Changed
- **An account with `is_app_user` no longer gets full control by default.**
  Accounts that have it when this version first starts are kept as Full
  operators; accounts enabled later have no access until an admin sets them up.
- Admin-only API endpoints answer 403 JSON to a non-admin GET instead of a
  redirect.
- Two new nullable columns and four new tables, added by the automatic migration.
- **Needs Python 3.10 or later.** Security updates: aiohttp 3.14.5, Werkzeug 3.1.9,
  Flask 3.1.3, python-dotenv 1.2.4. Run `pip install -r requirements.txt` when
  upgrading.

### Fixed
- The snapshot lists show how many receivers each snapshot has; the number was
  blank.
- `requirements.txt` keeps SQLAlchemy below 2.1, which switched the default
  Postgres driver to one Leash doesn't install.

---

## [1.5.1] — 2026-12-08

Shared sign-in now really is shared with the sister apps (QSYSRadio, Spot,
WeatherSniffer, Bark Extractor, Pawblic Address, The Kennel).

### Fixed
- Signing in to another family app now signs you in to Leash. Leash used to
  require its own `logged_in` session key, which the other apps don't write,
  so their sessions sent you back to the login page.
- Leash no longer falls back to its own, unshared cookie sessions when its
  database role can't create tables in the shared schema. It checks that
  `shared.app_sessions` exists before trying to create it, so row rights
  (`SELECT, INSERT, UPDATE, DELETE`) are enough.

### Changed
- Leash keeps its own access decision in the session (`leash` key) and re-reads
  the user from `shared.users` when it is missing, belongs to another user, or
  is older than 5 minutes. Flags written by other apps are never trusted.
- An account without `is_app_user` gets a 403 page with a Sign out button
  instead of having its session deleted, so it stays signed in to the other
  apps. A deleted account still ends the session everywhere.
- If the user directory can't be read, Leash answers 503 instead of letting
  the request through or signing the user out.
- The login also writes the keys the other apps read (`role`, `user_role`,
  `is_readonly`, `_role_checked_at`).

---

## [1.5.0] — 2026-11-26

Discovery across a wider NDI VLAN (e.g. a /21 or /20) instead of a single /24.

### Added
- **Scan Ranges** setting (`NDI_SCAN_RANGES`, Settings → BirdDog Network):
  comma-separated CIDRs and/or ranges such as `10.1.248.0/21` or
  `10.1.248.0/24, 10.1.250.1-10.1.250.99`. Validated on save; capped at
  8192 hosts. Empty keeps the old behaviour (prefix /24, 1–254).
- `GET /api/scan/info` — what the configured ranges cover; the scan modal
  now shows the range and an expected duration.
- `POST /api/scan` accepts `{"ranges": "..."}` for a one-off scan; the
  legacy `{"start", "end"}` last-octet form still works.

### Changed
- Receivers off the primary /24 are stored by address suffix relative to
  `NDI_SUBNET_PREFIX` (`250.17` → 10.1.250.17), so two receivers with the
  same last octet on different /24s no longer collide. Existing receivers
  keep their bare octet. The `ip_last_octet` column widens to 15 chars via
  the automatic migration.
- Add-receiver form, `/api/receivers` and the external `/api/v1/` routing
  endpoints accept a last octet, a partial address or a full IP.
- Receivers and cameras are now *displayed* by their last two octets
  (`248.83`, `250.17`) wherever a short IP label was shown — dashboard and
  operator fallbacks, group/layout/snapshot lists, layout cards. Storage,
  routing and the external API's `ip_octet` input are unchanged; API
  responses gain an `ip_short` field.
- Scans of more than 256 hosts use 256 parallel probes (a /21 completes in
  roughly 16 s worst case).

### Fixed
- Scan results modal always showed 0 in the **Found** column.
- `/api/v1/route` now validates `ip_octet` instead of passing it straight
  into the device URL.
- App version → `1.5.0`

## [1.4.1] — 2026-10-29

Project tab usability pass.

### Changed
- Cue editor: **Source to project** is now a dropdown (online sources, plus
  known offline sources in their own group) instead of free text.
- Cue editor: **Target viewers** is now a dropdown defaulting to
  "All viewers"; picking a viewer adds it as a removable chip (shown by
  index and name) instead of a wall of checkboxes.
- Cue editor only shows the fields that apply to the chosen mode
  (On/Off seconds + playlist order for cycle, priority for hold).
- Viewers pane renamed **Viewers — Manual Project**; it now states which
  viewers are selected and keeps Project / Stop disabled until viewers (and
  a source, for Project) are chosen.
- Cue table shows viewer names alongside indexes.
- App version → `1.4.1`

### Added
- ⓘ tooltips on every cue setting, table column and button on the Project
  page explaining what each does.

---

## [1.4.0] — 2026-10-29

Tractus Project: overlay a source on top of Tractus MV viewer outputs, manually,
on a timed cycle, or as a show-control-triggered takeover.

### Added
- **Project** tab (`/project`):
  - Live list of the viewers each Tractus host reports, with what each is
    projecting (hosts that disagree are flagged), plus one-shot
    **Project** / **Stop** to the checked viewers.
  - **Cues**: saved projections (source + viewers + mode) that can be armed and
    fired later by a short trigger code.
    - `cycle` cues form a playlist: project for the *on* time, clear back to
      the normal view for the *off* time, then the next active cycle cue.
    - `hold` cues take over their viewers until released (highest priority
      wins); the rotation resumes underneath when the hold is released.
    - Optional auto-release (`duration`) and jump-to-now (`now=1`) on
      activation; **All Clear** releases everything.
- Projector engine (`app/services/projector.py`) on its own thread with
  sub-second timing. Every command goes to **all** `TRACTUS_MV_HOSTS`; a
  command only counts once that host returns 200, a down host is retried and
  caught up on recovery, and a host that restarts and loses its projection is
  re-sent automatically (checked against `/viewers` every 30 s). Active cues
  are stored in the DB and resume after a Leash restart.
- Show-control API (GET or POST, API-key protected):
  - `/api/v1/project/status`, `/api/v1/project/cues`
  - `/api/v1/project/cues/<code>/activate|deactivate|toggle`
  - `/api/v1/project/clear`
- Internal API under `/api/project/...` for the Project tab.
- New `project_cues` table (created automatically on startup).
- Audit events `PROJECT_CUE_ON`, `PROJECT_CUE_OFF`, `PROJECT_MANUAL`.

### Changed
- App version → `1.4.0`

---

## [1.3.0] — 2026-09-08

Bulk editing inside the snapshot preview.

### Added
- Snapshot preview (eye icon) now has a checkbox on every row plus a
  select-all header checkbox. A toolbar above the table applies a new saved
  source to **all selected receivers at once** — no more editing entries one
  by one (the per-row pencil edit still works).
- Receivers can now be **removed from a snapshot**: a trash button on each
  preview row, and a bulk "Remove" button for the current selection. The
  receiver-count badge on the snapshots list updates live.
- New API endpoints:
  - `PATCH /api/snapshots/<id>/entries` — bulk-update the saved source
    (`{"entry_ids":[…], "source_name":"…"}`)
  - `DELETE /api/snapshots/<id>/entries` — remove entries from a snapshot
    (`{"entry_ids":[…]}`); response includes the updated `entry_count`

### Changed
- App version → `1.3.0`

---

## [1.2.0] — 2026-06-15

Switch login access control from the legacy `role` column to the shared
cross-app user flags.

### Added
- Audit/syslog events now carry an `actor=<who>` field so every logged action
  is attributable: the logged-in username for web-UI actions, `api` for
  external `/api/v1` (API-key) calls, and `system` for background jobs
  (polling, enforcement, source sync). Resolved automatically from the request
  context — no behavioural change to what triggers each event.

### Changed
- Login is now gated on the shared `users.is_app_user` flag instead of
  `role in ('admin', 'staff')`. Any account with `is_app_user = 1` may log
  in to Leash; the `role` column is no longer consulted.
- `admin_required` (and the navbar "Admin" badge) now key off the
  `users.is_app_admin` flag instead of `role == 'admin'`. The two flags are
  independent, so an administrator needs **both** `is_app_user` (to log in)
  and `is_app_admin` (to reach admin-only features).
- The periodic 5-minute session re-check now re-reads both flags and ends the
  session if `is_app_user` has been revoked.
- App version → `1.2.0`

### Notes
- `is_app_admin` is captured into the session and exposed to templates
  (`current_user.is_app_admin`) so more pages can be locked down to admins in
  a future release.
- Requires the shared `users` table to expose the `is_app_user` and
  `is_app_admin` INTEGER (0/1) columns. These are written by the sibling
  321Theater app; Leash only reads them.

---

## [1.1.0] — 2026-05-21

Mobile-friendly responsive UI pass + dedicated operator surface.

### Added

#### Operator View (`/operator`)
- Streamlined mobile-first control surface for operators on the move
- Bottom tab navigation: Receivers / Snapshots / Groups / PTZ
- One-tap snapshot recall and one-tap group source-send with feedback toast
- Sticky search bar on the Receivers tab — fuzzy-matches hostname and IP
  last octet from a single input
- Show/hide offline toggle remembered across sessions
- 20-second auto-refresh of receiver state, paused while the tab is hidden
- Last-selected tab persisted in localStorage
- Suggestion banner on other pages prompts mobile users to try Operator
  view (one-time, dismissible, never auto-redirects)

#### Receivers page (`/`)
- New search bar above the receivers grid — sticky on phone, inline on
  desktop, filters by hostname or IP last octet client-side with a live
  match counter and clear button
- Composable filter classes so search + show-offline toggle work together
  without clobbering each other

#### Responsive UI tightening
- Schedules and Snapshots list tables render as touch-friendly card lists
  below the `md` breakpoint; desktop tables unchanged
- Toggle / delete / stop-enforcement handlers patch both the table row
  and the mobile card so state stays in sync on either layout
- Layouts list now offers up/down reorder buttons on phone (HTML5 drag
  doesn't work on touch); persists order via the existing reorder API
- Layout canvas supports touch drag (mouse + touch event handlers share
  a normalised pointer path)
- Large `modal-fullscreen-sm-down` modals on phone for: Scan Result,
  Add Receiver, Capture Snapshot, Preview Snapshot, Add Schedule,
  Add Receivers to Layout, Manage Group Members
- Bigger tap targets on action buttons (`btn-xs` ≥38 px on phone)
- Native select fonts bumped to 16 px on phone to suppress iOS zoom

### Changed
- App version → `1.1.0`
- New `Operator` link added to the main navbar

---

## [1.0.0] — 2026-04-24

First stable release. Full replacement for the QSYS Lua NDI routing script.

### Added

#### Core
- Flask application factory with SQLite (dev) and PostgreSQL (production) support
- Auto-migrations on startup — no manual `flask db migrate / upgrade` needed
- Version number (`app/__version__.py`) shown in navbar and available at `GET /api/version`
- Syslog audit logging (`leash.audit` logger, LOCAL0 facility) for all source
  changes, discoveries, scan results, and device errors, each tagged with a
  `via=` field (ui / group / snapshot / v1 / enforcement)

#### Receiver Management
- Subnet scanner: concurrently probes all 254 addresses on the configured
  prefix, identifies BirdDog PLAY devices via `/about`, auto-creates receiver
  records with hostname, firmware, serial number, and network info
- Dashboard grid showing live status (online / offline), current NDI source,
  and a per-receiver source selector
- Offline receivers are dimmed with a last-seen timestamp and removable with
  one click
- Per-receiver detail page with tabbed settings covering all 21 BirdDog
  settings groups (Decode, Transport, Audio, PTZ, Picture, Exposure,
  White Balance, Gamma, Silicon2, etc.)
- Reboot and Restart Video actions from the detail page

#### Sources
- NDI source discovery via `/reset` + `/List` on any online receiver
- Sources persist in the database with a **stable 1-based index** that never
  changes even if the source goes offline — external systems can address by
  number indefinitely
- Source registry page shows all sources (online + offline) with index badge
- Only currently-online sources appear in receiver dropdowns

#### Groups / Tags
- Create named groups with a colour label
- Add or remove receivers from groups via a member picker modal
- Send the same NDI source to all online receivers in a group concurrently

#### Layouts
- Spatial canvas pages (16:9 aspect ratio) matching physical room floor plans
- Drag-and-drop receiver cards in Edit mode; positions stored as percentages
  so they scale to any screen size
- View mode: click a card's source dropdown to route directly from the map
- 30-second auto-poll keeps status current while a layout page is open

#### Snapshots
- Capture the current NDI source assignment for **all or any subset** of receivers — useful for targeting just a few devices
- Preview snapshot entries before recalling — shows saved source vs. current
- Recall can be applied to all entries or narrowed to a subset at recall time
- Per-recall progress modal

#### Scheduled Recalls
- Cron-like schedule: select days of the week and a local-server time
- APScheduler BackgroundScheduler checks every minute and fires due schedules
- Recall honours `RECALL_CONCURRENCY` (default 10) so devices are batched,
  not all contacted simultaneously
- Enable / disable toggle without deleting the schedule

#### Persistent Enforcement
- Mark a schedule as **Persistent** with an N-minute window (default 60)
- After firing, a second scheduler job polls receivers every `ENFORCEMENT_INTERVAL`
  seconds (default 60) using a lightweight single-call source check
- Source drift (receiver changed by any means) is detected and corrected
  automatically within one poll cycle
- Receivers that were offline when the schedule fired are corrected as soon
  as they come back online
- Multiple overlapping enforcement windows: most-recently-fired schedule wins
  per receiver
- **Stop** button cancels a window early; `DELETE /api/schedules/<id>/enforcement`

#### External Integration API (`/api/v1/`)
- Optional API key auth (`X-API-Key` header or `?api_key=` query param);
  leave `API_KEY` unset for open LAN access
- `GET /api/v1/sources` — all sources with stable indexes (online + offline)
- `GET /api/v1/sources/online` — currently-visible sources only
- `GET /api/v1/sources/<index>` — look up by stable index
- `GET /api/v1/receivers` — all receivers with current source and index
- `GET /api/v1/receivers/<octet>` — by IP last octet
- `POST /api/v1/route` — route one receiver; accepts index (int) or name (str)
- `POST /api/v1/route/bulk` — concurrent bulk routing
- Sample QSYS Lua integration script in `docs/qsys_integration.lua`

#### Service / Infrastructure
- systemd user service (`leash.service`) with:
  - `--workers 1 --threads 4` (required — one scheduler instance only)
  - `Restart=always`, `RestartSec=10s`
  - `StartLimitBurst=10 / StartLimitIntervalSec=300`
  - `StartLimitAction=none` — retries indefinitely, never gives up

### Configuration (`.env`)

| Variable | Default | Description |
|---|---|---|
| `FLASK_ENV` | `development` | `development` or `production` |
| `SECRET_KEY` | insecure default | Flask session secret — change in production |
| `DATABASE_URL` | SQLite in project dir | Full database URI |
| `NDI_SUBNET_PREFIX` | `10.1.248.` | Subnet prefix to scan |
| `NDI_DEVICE_PORT` | `8080` | BirdDog HTTP API port |
| `NDI_DEVICE_PASSWORD` | `birddog` | BirdDog device password |
| `HTTP_TIMEOUT` | `5` | Per-device request timeout (seconds) |
| `RECALL_CONCURRENCY` | `10` | Max simultaneous device contacts during recalls |
| `ENFORCEMENT_INTERVAL` | `60` | Enforcement poll cadence (seconds) |
| `API_KEY` | _(unset)_ | External API key; unset = open access |
