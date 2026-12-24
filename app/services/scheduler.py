"""
Background scheduler for Leash.

Four APScheduler jobs run in a single BackgroundScheduler thread:

  leash_schedule_checker  (cron, every minute at :15)
      Looks for enabled ScheduledRecall entries whose day+time fall within
      the catch-up window and fires them.  If a schedule is marked
      persistent, sets enforcing_until = now + persist_minutes after the
      recall completes.

  leash_enforcement       (every ENFORCEMENT_INTERVAL seconds, default 60)
      For each active enforcement window (enforcing_until > utcnow), polls
      every affected receiver's live current source via a lightweight
      /connectTo call and corrects any drift, including receivers that were
      offline when the recall fired and have since come back online.
      Multiple concurrent windows on the same receiver → most-recently-fired
      schedule wins.

Reliability features
--------------------
* The schedule checker uses a CronTrigger pinned to second :15 so ticks
  always align with wall-clock minutes — an interval trigger drifted with
  scheduler start time, which could push a fire one full minute past its
  HH:MM.
* Each tick fires schedules whose scheduled HH:MM is in the past but
  within SCHEDULE_GRACE_SECONDS (default 5 min). Combined with
  misfire_grace_time and coalesce=True, this means short scheduler
  outages, slow recalls, or NTP corrections do not silently swallow a
  scheduled fire — the next tick catches up.
* A `last_run >= scheduled_today_utc` guard prevents the same schedule
  from firing twice in the same minute when ticks coalesce.
* On startup the checker runs once immediately so a restart that crosses
  a scheduled HH:MM still recovers within the grace window.

Concurrency gate: asyncio.Semaphore(RECALL_CONCURRENCY) inside every recall
and correction pass so devices are batched rather than all hit at once.

IMPORTANT: Gunicorn must run with --workers 1 (plus --threads for HTTP
concurrency) so only one scheduler instance exists.  See leash.service.
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None

# How far past a schedule's HH:MM we will still fire it as a missed-tick
# recovery.  Anything older than this is treated as missed-forever so we
# don't fire a 9am schedule at noon after a long outage.
SCHEDULE_GRACE_SECONDS = 300

# How much wall-clock slack APScheduler allows before declaring a tick
# misfired.  Bigger than SCHEDULE_GRACE_SECONDS so misfired ticks still
# get to run the catch-up logic instead of being dropped.
APS_MISFIRE_GRACE = SCHEDULE_GRACE_SECONDS + 60


def init_scheduler(app) -> BackgroundScheduler:
    """Create and start the background scheduler. Call once per process."""
    global _scheduler
    if _scheduler is not None:
        logger.warning("Leash scheduler: init_scheduler called twice — ignoring")
        return _scheduler

    _scheduler = BackgroundScheduler(daemon=True)

    # Cron trigger at :15 of every minute — wall-clock-aligned, which
    # makes "schedule fired at HH:MM" comparisons deterministic.
    _scheduler.add_job(
        _check_schedules,
        trigger=CronTrigger(second=15),
        id="leash_schedule_checker",
        args=[app],
        max_instances=1,
        coalesce=True,
        misfire_grace_time=APS_MISFIRE_GRACE,
    )

    interval = max(1, int(app.config.get("ENFORCEMENT_INTERVAL", 60) or 60))
    _scheduler.add_job(
        _enforce_persistent,
        trigger="interval",
        seconds=interval,
        id="leash_enforcement",
        args=[app],
        max_instances=1,
        coalesce=True,
        misfire_grace_time=interval * 2,
    )

    source_interval = max(1, int(app.config.get("SOURCE_POLL_INTERVAL", 60) or 60))
    _scheduler.add_job(
        _sync_tractus_sources,
        trigger="interval",
        seconds=source_interval,
        id="leash_source_sync",
        args=[app],
        max_instances=1,
        coalesce=True,
        misfire_grace_time=source_interval * 2,
    )

    recv_interval = max(1, int(app.config.get("RECEIVER_POLL_INTERVAL", 15) or 15))
    _scheduler.add_job(
        _poll_receiver_sources,
        trigger="interval",
        seconds=recv_interval,
        id="leash_receiver_poll",
        args=[app],
        max_instances=1,
        coalesce=True,
        misfire_grace_time=recv_interval * 4,
    )

    # One-shot startup catch-up so a deploy that crosses a scheduled HH:MM
    # still fires within the grace window without waiting for the cron tick.
    _scheduler.add_job(
        _check_schedules,
        trigger="date",
        run_date=datetime.now() + timedelta(seconds=5),
        id="leash_schedule_startup_catchup",
        args=[app],
        max_instances=1,
        coalesce=True,
        misfire_grace_time=APS_MISFIRE_GRACE,
    )

    _scheduler.start()

    # Tractus projector cycling needs sub-second timing, so it runs on its
    # own thread rather than as a (log-noisy) 1 s APScheduler job.
    from app.services.projector import init_engine
    init_engine(app)

    logger.info(
        "Leash scheduler: started (pid=%d, grace=%ds, enforcement=%ds, source_sync=%ds, recv_poll=%ds)",
        os.getpid(), SCHEDULE_GRACE_SECONDS, interval, source_interval, recv_interval,
    )

    # atexit runs during graceful shutdown (gunicorn's default on SIGTERM),
    # which is enough for a clean scheduler stop.  A SIGKILL will cut the
    # process off before atexit runs, but at that point the scheduler is
    # going away regardless.  Deliberately NOT overriding SIGTERM — that
    # would conflict with gunicorn's own graceful-shutdown handler.
    import atexit
    atexit.register(lambda: _scheduler.shutdown(wait=False) if _scheduler else None)

    return _scheduler


def get_scheduler() -> BackgroundScheduler | None:
    return _scheduler


# ---------------------------------------------------------------------------
# Job 1: fire scheduled recalls
# ---------------------------------------------------------------------------

def _parse_hhmm(value: str) -> tuple[int, int] | None:
    """Return (hour, minute) for a stored HH:MM string, or None if malformed."""
    if not value:
        return None
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hh, mm = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hh < 24 and 0 <= mm < 60):
        return None
    return hh, mm


def _check_schedules(app) -> None:
    """Fire enabled schedules whose HH:MM is within the catch-up grace window.

    Triggered by a CronTrigger at :15 of every minute and once on startup.
    Each schedule fires at most once per scheduled minute thanks to the
    last_run >= scheduled_utc guard.
    """
    with app.app_context():
        from app import db
        from app.models import ScheduledRecall

        now_local = datetime.now()
        now_utc = datetime.utcnow()
        # Offset between the host's local clock and UTC, used to translate
        # scheduled local HH:MM into a UTC-comparable timestamp without
        # depending on the system tz being import-time-stable.
        utc_offset = now_utc - now_local

        current_dow = str(now_local.weekday())   # "0"=Mon … "6"=Sun
        today = now_local.date()
        grace = timedelta(seconds=SCHEDULE_GRACE_SECONDS)

        schedules = ScheduledRecall.query.filter_by(enabled=True).all()
        for sched in schedules:
            parsed = _parse_hhmm(sched.time_of_day)
            if parsed is None:
                logger.warning(
                    "Leash scheduler: schedule %r (id=%d) has invalid time_of_day %r — skipping",
                    sched.name, sched.id, sched.time_of_day,
                )
                continue
            hh, mm = parsed

            scheduled_local = now_local.replace(
                hour=hh, minute=mm, second=0, microsecond=0,
            )
            delta = (now_local - scheduled_local).total_seconds()

            # Future schedules (scheduled time later today) — wait.
            # Schedules older than the grace window — treat as missed-forever.
            if delta < 0 or delta > grace.total_seconds():
                continue

            # Don't fire if we already ran since the scheduled time.  Compare
            # in UTC because last_run is recorded with utcnow().
            scheduled_utc = scheduled_local + utc_offset
            if sched.last_run and sched.last_run >= scheduled_utc:
                continue

            mode = sched.schedule_mode or "weekly"
            should_fire = False

            if mode == "once":
                should_fire = bool(sched.run_date and sched.run_date == today)
            elif mode == "weekly_until":
                days = [d.strip() for d in (sched.days_of_week or "").split(",")]
                in_days = current_dow in days
                before_end = sched.end_date is None or today <= sched.end_date
                should_fire = in_days and before_end
            else:  # "weekly"
                days = [d.strip() for d in (sched.days_of_week or "").split(",")]
                should_fire = current_dow in days

            if not should_fire:
                continue

            late_by = max(0, int(delta))
            cameras_enabled = bool(app.config.get("CAMERAS_ENABLED", False))
            if sched.schedule_type == "camera" and not cameras_enabled:
                # Feature flag is off — record the skip on the schedule and
                # move on so this row doesn't loop on every tick. We bump
                # last_run to now so the catch-up window won't pick it up
                # again until the next day.
                logger.info(
                    "Leash scheduler: camera schedule %r (id=%d) skipped — cameras disabled",
                    sched.name, sched.id,
                )
                sched.last_run = datetime.utcnow()
                sched.last_result = "SKIPPED: camera support is disabled"[:255]
                db.session.commit()
                continue
            logger.info(
                "Leash scheduler: firing %s schedule %r (id=%d, mode=%s, late_by=%ds)",
                sched.schedule_type, sched.name, sched.id, mode, late_by,
            )
            try:
                if sched.schedule_type == "camera":
                    _do_camera_recall(app, sched.id)
                else:
                    _do_recall(app, sched.id)
            except Exception:
                # Never let a single failing schedule abort the loop —
                # other schedules in this tick must still get a chance.
                logger.exception(
                    "Leash scheduler: schedule %r (id=%d) raised — continuing",
                    sched.name, sched.id,
                )
                try:
                    db.session.rollback()
                except Exception:
                    logger.exception("Leash scheduler: rollback after fire failed")
                continue
            # Auto-disable one-time schedules after they fire
            if mode == "once":
                # Re-fetch in case the recall already mutated the row.
                fresh = db.session.get(ScheduledRecall, sched.id)
                if fresh is not None:
                    fresh.enabled = False
                    db.session.commit()


# ---------------------------------------------------------------------------
# Recall execution
# ---------------------------------------------------------------------------

def _do_recall(app, schedule_id: int) -> None:
    """Execute a scheduled snapshot recall inside an app context."""
    from app import db
    from app.models import NDIReceiver, ScheduledRecall
    from app.services import access
    from app.services.audit_log import device_error, snapshot_recalled, snapshot_source_changed
    from app.services.birddog_client import client_from_receiver, run_async

    with app.app_context():
        sched = db.session.get(ScheduledRecall, schedule_id)
        if not sched:
            logger.warning("Leash scheduler: schedule id=%d disappeared", schedule_id)
            return

        snap = sched.snapshot
        if not snap:
            logger.warning("Leash scheduler: schedule %r has no snapshot — skipping", sched.name)
            sched.last_run = datetime.utcnow()
            sched.last_result = "SKIPPED: snapshot was deleted"
            db.session.commit()
            return

        # A schedule made by a restricted user only does what that user may
        # still do right now.
        entries = access.for_owner(sched.owner_user_id).entries(snap)
        blocked = len(snap.entries) - len(entries)
        if blocked and not entries:
            logger.warning("Leash scheduler: %r blocked — owner (user_id=%s) no longer has access",
                           sched.name, sched.owner_user_id)
            sched.last_run = datetime.utcnow()
            sched.enforcing_until = None
            sched.last_result = "SKIPPED: its creator no longer has access to these receivers"
            db.session.commit()
            return

        cfg = app.config
        concurrency = cfg.get("RECALL_CONCURRENCY", 10)

        to_apply = [
            e for e in entries
            if e.source_name and e.receiver and e.receiver.status != "offline"
        ]

        async def _recall_all():
            sem = asyncio.Semaphore(concurrency)

            async def _one(entry):
                async with sem:
                    recv = entry.receiver
                    try:
                        client = client_from_receiver(recv, cfg)
                        code, _ = await client.set_connect_to(entry.source_name)
                    except Exception as exc:
                        logger.warning(
                            "Recall %r → %s raised: %s", sched.name, recv.ip_address, exc,
                        )
                        code = 0
                    return {
                        "receiver_id": recv.id,
                        "source_name": entry.source_name,
                        "status": code,
                        "ok": code == 200,
                    }

            return await asyncio.gather(*[_one(e) for e in to_apply], return_exceptions=False)

        results = []
        if to_apply:
            try:
                results = run_async(_recall_all())
            except Exception as exc:
                logger.exception("Leash scheduler: recall failed for schedule %r", sched.name)
                sched.last_run = datetime.utcnow()
                sched.last_result = f"ERROR: {exc}"[:255]
                db.session.commit()
                return

        ok_map = {r["receiver_id"]: r["source_name"] for r in results if r.get("ok")}
        failed = [r for r in results if not r.get("ok")]
        recv_by_id = {e.receiver_id: e.receiver for e in to_apply}

        now = datetime.utcnow()
        for recv in NDIReceiver.query.filter(NDIReceiver.id.in_(ok_map)).all():
            old_source = recv.current_source
            recv.current_source = ok_map[recv.id]
            recv.updated_at = now
            snapshot_source_changed(
                recv.display_name,
                recv.ip_address, old_source, ok_map[recv.id], snap.name,
            )
        for r in failed:
            recv = recv_by_id.get(r["receiver_id"])
            if recv:
                device_error(recv.ip_address, "scheduled_recall", r.get("status", 0))

        sched.last_run = now
        if to_apply:
            sched.last_result = f"OK: {len(ok_map)}/{len(to_apply)} succeeded"[:255]
        else:
            sched.last_result = "SKIPPED: no online receivers (enforcement will catch them)"[:255]
        if blocked:
            sched.last_result += f" ({blocked} left out: outside its creator's access)"

        # Arm enforcement window if persistent
        if sched.persistent and sched.persist_minutes:
            sched.enforcing_until = now + timedelta(minutes=sched.persist_minutes)
            logger.info(
                "Leash scheduler: enforcement armed for %r — %d min window until %s",
                sched.name, sched.persist_minutes,
                sched.enforcing_until.strftime("%H:%M UTC"),
            )

        db.session.commit()

        snapshot_recalled(snap.name, len(to_apply), len(ok_map))
        logger.info(
            "Leash scheduler: %r complete — %d/%d succeeded (concurrency=%d)",
            sched.name, len(ok_map), len(to_apply), concurrency,
        )


# ---------------------------------------------------------------------------
# Camera preset recall
# ---------------------------------------------------------------------------

def _do_camera_recall(app, schedule_id: int) -> None:
    """Recall a camera preset for a camera-type scheduled event."""
    from app import db
    from app.models import PTZCamera, ScheduledRecall
    from app.services.birddog_client import client_from_camera, run_async

    with app.app_context():
        sched = db.session.get(ScheduledRecall, schedule_id)
        if not sched:
            return

        if sched.camera_id is None or sched.preset_number is None:
            sched.last_run = datetime.utcnow()
            sched.last_result = "SKIPPED: no camera or preset configured"
            db.session.commit()
            return

        cam = db.session.get(PTZCamera, sched.camera_id)
        if not cam:
            sched.last_run = datetime.utcnow()
            sched.last_result = "SKIPPED: camera was deleted"
            db.session.commit()
            return

        if cam.status == "offline":
            sched.last_run = datetime.utcnow()
            sched.last_result = "SKIPPED: camera offline"[:255]
            db.session.commit()
            return

        try:
            client = client_from_camera(cam, app.config)
            code, _ = run_async(client.recall_preset(sched.preset_number))
            ok = code == 200
        except Exception as exc:
            logger.exception("Camera recall failed for schedule %r", sched.name)
            sched.last_run = datetime.utcnow()
            sched.last_result = f"ERROR: {exc}"[:255]
            db.session.commit()
            return

        sched.last_run = datetime.utcnow()
        sched.last_result = (
            f"{'OK' if ok else 'FAILED'}: preset {sched.preset_number} on {cam.display_name}"
        )[:255]
        db.session.commit()
        logger.info(
            "Camera recall %r: preset %d on %s → HTTP %d",
            sched.name, sched.preset_number, cam.display_name, code,
        )


# ---------------------------------------------------------------------------
# Job 2: enforcement poller
# ---------------------------------------------------------------------------

def _enforce_persistent(app) -> None:
    """Poll receivers in active enforcement windows and correct any source drift."""
    with app.app_context():
        from app import db
        from app.models import NDIReceiver, ScheduledRecall
        from app.services import access
        from app.services.audit_log import source_changed
        from app.services.birddog_client import (
            bulk_fetch_source,
            client_config,
            client_from_receiver,
            run_async,
        )

        now = datetime.utcnow()
        active = ScheduledRecall.query.filter(
            ScheduledRecall.persistent == True,      # noqa: E712
            ScheduledRecall.enforcing_until > now,
            ScheduledRecall.enabled == True,         # noqa: E712
        ).all()

        if not active:
            return

        logger.debug("Enforcement: %d active window(s)", len(active))

        # Build receiver → expected_source map.
        # Sort by last_run ascending so the most-recently-fired schedule overwrites earlier ones.
        active_sorted = sorted(active, key=lambda s: s.last_run or datetime.min)
        receiver_targets: dict[int, str] = {}
        for sched in active_sorted:
            sched_id = sched.id
            if not sched.snapshot:
                continue
            try:
                entries = access.for_owner(sched.owner_user_id).entries(sched.snapshot)
            except Exception:
                logger.exception("Enforcement: can't check the owner of schedule id=%d — skipping", sched_id)
                continue
            for entry in entries:
                if entry.source_name:
                    receiver_targets[entry.receiver_id] = entry.source_name

        if not receiver_targets:
            return

        recv_ids = list(receiver_targets.keys())
        receivers = NDIReceiver.query.filter(NDIReceiver.id.in_(recv_ids)).all()
        recv_by_id = {r.id: r for r in receivers}

        cfg = app.config
        recv_dicts = [{"id": r.id, "ip_last_octet": r.ip_last_octet} for r in receivers]

        # Lightweight poll — one /connectTo call per device
        try:
            poll_results = run_async(bulk_fetch_source(recv_dicts, client_config(cfg)))
        except Exception:
            logger.exception("Enforcement: source poll failed")
            return

        needs_correction: list[tuple[NDIReceiver, str]] = []
        poll_now = datetime.utcnow()

        for result in poll_results:
            recv = recv_by_id.get(result["id"])
            if not recv:
                continue

            was_offline = recv.status != "online"
            recv.status = "online" if result["online"] else "offline"
            if result["current_source"] is not None:
                recv.current_source = result["current_source"]
            recv.updated_at = poll_now

            expected = receiver_targets[recv.id]
            if result["online"] and result["current_source"] != expected:
                if was_offline:
                    logger.info(
                        "Enforcement: %s came back online — applying %r",
                        recv.ip_address, expected,
                    )
                else:
                    logger.warning(
                        "Enforcement: %s drift detected — live=%r expected=%r",
                        recv.ip_address, result["current_source"], expected,
                    )
                needs_correction.append((recv, expected))

        db.session.commit()

        if not needs_correction:
            return

        logger.info("Enforcement: correcting %d receiver(s)", len(needs_correction))
        concurrency = cfg.get("RECALL_CONCURRENCY", 10)

        async def _correct_all():
            sem = asyncio.Semaphore(concurrency)

            async def _one(recv, expected):
                async with sem:
                    try:
                        client = client_from_receiver(recv, cfg)
                        code, _ = await client.set_connect_to(expected)
                    except Exception as exc:
                        logger.warning(
                            "Enforcement %s → %r raised: %s",
                            recv.ip_address, expected, exc,
                        )
                        code = 0
                    return {"receiver_id": recv.id, "ok": code == 200, "expected": expected}

            return await asyncio.gather(
                *[_one(r, e) for r, e in needs_correction],
                return_exceptions=False,
            )

        try:
            corrections = run_async(_correct_all())
        except Exception:
            logger.exception("Enforcement: correction pass failed")
            return

        commit_now = datetime.utcnow()
        ok_count = 0
        for c in corrections:
            recv = recv_by_id.get(c["receiver_id"])
            if recv and c["ok"]:
                old_source = recv.current_source
                recv.current_source = c["expected"]
                recv.updated_at = commit_now
                source_changed(
                    recv.display_name,
                    recv.ip_address, old_source, c["expected"], via="enforcement",
                )
                ok_count += 1

        db.session.commit()
        logger.info("Enforcement: corrected %d/%d receivers", ok_count, len(corrections))


# ---------------------------------------------------------------------------
# Job 3: Tractus MV source sync
# ---------------------------------------------------------------------------

def _sync_tractus_sources(app) -> None:
    """Poll Tractus MV API and upsert NDISource table. Runs every SOURCE_POLL_INTERVAL."""
    with app.app_context():
        from app import db
        from app.models import NDISource
        from app.services.audit_log import sources_discovered
        from app.services.tractus_client import fetch_sources
        from app.services.birddog_client import run_async

        cfg = app.config
        hosts = cfg.get("TRACTUS_MV_HOSTS", ["10.1.248.191", "10.1.248.192"])
        port = cfg.get("TRACTUS_MV_PORT", 8901)
        timeout = cfg.get("HTTP_TIMEOUT", 5)

        names = run_async(fetch_sources(hosts=hosts, port=port, timeout=timeout))
        if names is None:
            logger.warning("Source sync: Tractus MV unreachable — skipping")
            return

        from datetime import datetime
        now = datetime.utcnow()
        added: list[str] = []
        updated: list[str] = []
        seen: set[str] = set()

        for name in names:
            clean = name.strip()
            if not clean:
                continue
            seen.add(clean)
            existing = NDISource.query.filter_by(name=clean).first()
            if existing:
                existing.discovered = True
                existing.last_seen = now
                if existing.source_index is None:
                    existing.source_index = NDISource.next_index()
                    db.session.flush()
                updated.append(clean)
            else:
                new_src = NDISource(
                    name=clean,
                    discovered=True,
                    last_seen=now,
                    source_index=NDISource.next_index(),
                )
                db.session.add(new_src)
                db.session.flush()
                added.append(clean)

        going_offline_count = NDISource.query.filter(
            NDISource.discovered == True,   # noqa: E712
            NDISource.name.notin_(seen),
        ).count()
        NDISource.query.filter(
            NDISource.discovered == True,   # noqa: E712
            NDISource.name.notin_(seen),
        ).update({"discovered": False}, synchronize_session=False)

        db.session.commit()

        if added or updated or going_offline_count:
            sources_discovered(added, updated, going_offline_count, via="tractus-mv-auto")
            logger.info(
                "Source sync: +%d new, %d refreshed, %d went offline",
                len(added), len(updated), going_offline_count,
            )
        else:
            logger.debug("Source sync: no changes (%d sources current)", len(seen))


# ---------------------------------------------------------------------------
# Job 4: Receiver current-source poller
# ---------------------------------------------------------------------------

def _poll_receiver_sources(app) -> None:
    """
    Lightweight poll: fetch the current NDI source from every online receiver
    and persist the result.  Runs every RECEIVER_POLL_INTERVAL seconds.
    Uses bulk_fetch_source (one HTTP call per device) so it is fast and cheap.

    Also records online↔offline transitions and source drift to the audit log
    so the receiver detail page can show a history.
    """
    with app.app_context():
        from app import db
        from app.models import NDIReceiver
        from app.services.audit_log import (
            receiver_came_online,
            receiver_went_offline,
            source_changed,
        )
        from app.services.birddog_client import bulk_fetch_source, client_config, run_async

        receivers = NDIReceiver.query.all()
        if not receivers:
            return

        recv_dicts = [{"id": r.id, "ip_last_octet": r.ip_last_octet} for r in receivers]
        try:
            results = run_async(bulk_fetch_source(recv_dicts, client_config(app.config)))
        except Exception:
            logger.exception("Receiver poll: bulk_fetch_source failed")
            return

        result_map = {r["id"]: r for r in results}
        now = datetime.utcnow()
        transitions: list[tuple[str, str, str]] = []   # (kind, ip, hostname)
        source_changes: list[tuple[str, str, str | None, str]] = []  # (label, ip, old, new)

        for recv in receivers:
            r = result_map.get(recv.id)
            if not r:
                continue
            new_status = "online" if r["online"] else "offline"
            prev_status = recv.status
            new_source = r.get("current_source")

            if prev_status != new_status:
                if new_status == "online":
                    transitions.append(("online", recv.ip_address, recv.hostname or recv.display_name))
                elif prev_status == "online":
                    transitions.append(("offline", recv.ip_address, recv.hostname or recv.display_name))

            if new_source is not None and new_source != recv.current_source:
                source_changes.append(
                    (recv.display_name, recv.ip_address, recv.current_source, new_source)
                )

            recv.status = new_status
            if new_source is not None:
                recv.current_source = new_source
            recv.updated_at = now

        db.session.commit()

        for kind, ip, hostname in transitions:
            if kind == "online":
                receiver_came_online(ip, hostname)
            else:
                receiver_went_offline(ip, hostname)
        for label, ip, old, new in source_changes:
            source_changed(label, ip, old, new, via="device")

        logger.debug(
            "Receiver poll: updated %d receivers (%d transitions, %d source changes)",
            len(receivers), len(transitions), len(source_changes),
        )
