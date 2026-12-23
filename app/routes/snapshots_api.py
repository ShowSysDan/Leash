"""
Snapshots API

GET    /api/snapshots                       list snapshots
POST   /api/snapshots                       capture current state
                                            body: {"name":"...",
                                                   "receiver_ids":[1,2],
                                                   "group_ids":[3,4]}
                                            receiver_ids and group_ids are unioned;
                                            omit both to capture every receiver.
GET    /api/snapshots/<id>                  get snapshot with entries
POST   /api/snapshots/<id>/recall           apply snapshot to devices concurrently
                                            body: {"receiver_ids":[1,2]}  (optional subset)
DELETE /api/snapshots/<id>                  delete snapshot
PATCH  /api/snapshots/<id>/entries/<eid>    update one entry's saved source
PATCH  /api/snapshots/<id>/entries          bulk-update saved source on entries
                                            body: {"entry_ids":[1,2], "source_name":"..."}
DELETE /api/snapshots/<id>/entries          remove entries (receivers) from snapshot
                                            body: {"entry_ids":[1,2]}
"""
import asyncio
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request

from app import db
from app.models import NDIReceiver, ReceiverGroup, Snapshot, SnapshotEntry
from app.routes._helpers import err as _err, valid_name, MAX_DESCRIPTION
from app.services import access
from app.services.audit_log import device_error, snapshot_recalled, snapshot_source_changed
from app.services.birddog_client import client_from_receiver, run_async

snapshots_api_bp = Blueprint("snapshots_api", __name__)


def _editable(snap_id: int):
    """(snapshot, None), or (None, 403) when the user may see it but not change it."""
    snap = access.fetch(Snapshot, snap_id)
    if not access.current().can_edit(snap):
        return None, _err("You can only change snapshots you created.", 403)
    return snap, None


def _source_edit_error():
    """403 unless the user may pick sources. Otherwise editing a snapshot and
    recalling or scheduling it would do what "Change sources" was denied for."""
    if access.current().can("sources_route"):
        return None
    return _err("You can't change sources, so saved sources can't be edited.", 403)


@snapshots_api_bp.route("/snapshots", methods=["GET"])
def list_snapshots():
    snaps = access.query(Snapshot).order_by(Snapshot.created_at.desc()).all()
    return jsonify([s.to_dict() for s in snaps])


@snapshots_api_bp.route("/snapshots", methods=["POST"])
def create_snapshot():
    body = request.get_json(silent=True) or {}
    ok, name = valid_name(body.get("name"))
    if not ok:
        return _err("name is required (max 100 characters)")

    # Determine which receivers to include. receiver_ids and group_ids are
    # unioned; omit both to capture every receiver.
    receiver_ids = list(body.get("receiver_ids") or [])
    group_ids = list(body.get("group_ids") or [])

    if group_ids:
        groups = access.query(ReceiverGroup).filter(ReceiverGroup.id.in_(group_ids)).all()
        missing_groups = set(group_ids) - {g.id for g in groups}
        if missing_groups:
            return _err(f"Unknown group ids: {sorted(missing_groups)}")
        for g in groups:
            receiver_ids.extend(r.id for r in g.receivers)

    if receiver_ids or group_ids:
        unique_ids = list(dict.fromkeys(receiver_ids))  # preserve order, dedupe
        receivers = access.query(NDIReceiver).filter(NDIReceiver.id.in_(unique_ids)).all()
        if body.get("receiver_ids"):
            missing = set(body["receiver_ids"]) - {r.id for r in receivers}
            if missing:
                return _err(f"Unknown receiver ids: {sorted(missing)}")
    else:
        receivers = access.query(NDIReceiver).all()
        if not receivers and not access.current().unrestricted:
            return _err("You have no receivers to capture.")

    snap = Snapshot(
        name=name,
        description=(body.get("description") or "").strip()[:MAX_DESCRIPTION],
        owner_user_id=access.current().owner_id,
    )
    db.session.add(snap)
    db.session.flush()  # get snap.id

    for recv in receivers:
        entry = SnapshotEntry(
            snapshot_id=snap.id,
            receiver_id=recv.id,
            source_name=recv.current_source or "",
        )
        db.session.add(entry)

    db.session.commit()
    return jsonify(snap.to_dict(include_entries=True)), 201


@snapshots_api_bp.route("/snapshots/<int:snap_id>", methods=["GET"])
def get_snapshot(snap_id: int):
    snap = access.fetch(Snapshot, snap_id)
    return jsonify(snap.to_dict(include_entries=True))


@snapshots_api_bp.route("/snapshots/<int:snap_id>/recall", methods=["POST"])
def recall_snapshot(snap_id: int):
    """
    Apply saved sources to devices concurrently.
    Optional body: {"receiver_ids": [1,2]} to restore only a subset.
    Skips offline devices and entries with empty source_name.
    """
    snap = access.fetch(Snapshot, snap_id)
    body = request.get_json(silent=True) or {}
    filter_ids = set(body.get("receiver_ids", []))

    entries = access.current().entries(snap)
    if filter_ids:
        entries = [e for e in entries if e.receiver_id in filter_ids]

    # Only send to online receivers that have a non-empty saved source
    to_apply = [
        e for e in entries
        if e.source_name and e.receiver and e.receiver.status != "offline"
    ]

    cfg = current_app.config

    async def _recall_all():
        async def _one(entry):
            recv = entry.receiver
            try:
                client = client_from_receiver(recv, cfg)
                code, _ = await client.set_connect_to(entry.source_name)
            except Exception:
                code = 0
            return {
                "receiver_id": recv.id,
                "source_name": entry.source_name,
                "status": code,
                "ok": code == 200,
            }

        tasks = [asyncio.create_task(_one(e)) for e in to_apply]
        return await asyncio.gather(*tasks, return_exceptions=False)

    results = run_async(_recall_all())

    # Persist successful applies
    ok_map = {r["receiver_id"]: r["source_name"] for r in results if r.get("ok")}
    failed_map = {r["receiver_id"]: r for r in results if not r.get("ok")}
    now = datetime.utcnow()

    recv_by_id = {e.receiver_id: e.receiver for e in to_apply}
    for recv in NDIReceiver.query.filter(NDIReceiver.id.in_(ok_map)).all():
        old_source = recv.current_source
        recv.current_source = ok_map[recv.id]
        recv.updated_at = now
        snapshot_source_changed(
            recv.display_name,
            recv.ip_address, old_source, ok_map[recv.id], snap.name,
        )
    for recv_id, result in failed_map.items():
        recv = recv_by_id.get(recv_id)
        if recv:
            device_error(recv.ip_address, "snapshot_recall", result.get("status", 0))
    db.session.commit()

    snapshot_recalled(snap.name, len(to_apply), len(ok_map))

    return jsonify({
        "snapshot": snap.name,
        "attempted": len(to_apply),
        "succeeded": len(ok_map),
        "skipped": len(entries) - len(to_apply),
        "results": results,
    })


@snapshots_api_bp.route("/snapshots/<int:snap_id>", methods=["DELETE"])
def delete_snapshot(snap_id: int):
    snap, error = _editable(snap_id)
    if error:
        return error
    db.session.delete(snap)
    db.session.commit()
    return jsonify({"deleted": snap_id})


@snapshots_api_bp.route("/snapshots/<int:snap_id>/entries/<int:entry_id>", methods=["PATCH"])
def update_entry(snap_id: int, entry_id: int):
    """Update the saved source_name on a single snapshot entry."""
    snap, error = _editable(snap_id)
    error = error or _source_edit_error()
    if error:
        return error
    entry = next((e for e in access.current().entries(snap) if e.id == entry_id), None)
    if entry is None:
        return _err("Unknown entry", 404)
    body = request.get_json(silent=True) or {}
    entry.source_name = str(body.get("source_name", "")).strip()
    db.session.commit()
    return jsonify(entry.to_dict())


def _entries_from_body(snap: Snapshot, body: dict):
    """Resolve body['entry_ids'] to this snapshot's entries, or an error response."""
    raw_ids = body.get("entry_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return None, _err("entry_ids is required (non-empty list)")
    try:
        entry_ids = [int(i) for i in raw_ids]
    except (TypeError, ValueError):
        return None, _err("entry_ids must be a list of integers")

    entries = [e for e in access.current().entries(snap) if e.id in set(entry_ids)]
    missing = set(entry_ids) - {e.id for e in entries}
    if missing:
        return None, _err(f"Unknown entry ids: {sorted(missing)}")
    return entries, None


@snapshots_api_bp.route("/snapshots/<int:snap_id>/entries", methods=["PATCH"])
def bulk_update_entries(snap_id: int):
    """Set the same saved source_name on multiple snapshot entries at once."""
    snap, error = _editable(snap_id)
    error = error or _source_edit_error()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    entries, error = _entries_from_body(snap, body)
    if error:
        return error

    source_name = str(body.get("source_name", "")).strip()
    for entry in entries:
        entry.source_name = source_name
    db.session.commit()

    return jsonify({
        "snapshot": snap.name,
        "updated": [e.to_dict() for e in entries],
    })


@snapshots_api_bp.route("/snapshots/<int:snap_id>/entries", methods=["DELETE"])
def bulk_delete_entries(snap_id: int):
    """Remove receivers (entries) from a snapshot."""
    snap, error = _editable(snap_id)
    if error:
        return error
    body = request.get_json(silent=True) or {}
    entries, error = _entries_from_body(snap, body)
    if error:
        return error

    deleted_ids = [e.id for e in entries]
    for entry in entries:
        db.session.delete(entry)
    db.session.commit()

    return jsonify({
        "snapshot": snap.name,
        "deleted": deleted_ids,
        "entry_count": snap.entry_count,
    })
