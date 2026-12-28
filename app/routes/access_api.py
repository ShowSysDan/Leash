"""
Access API — who may do what in Leash. Admin only.

GET    /api/access/users          every account that can sign in, with its Leash access
GET    /api/access/users/<id>     one account
PUT    /api/access/users/<id>     replace its access:
                                  {"level": "none|restricted|full",
                                   "capabilities": ["sources_route", ...],
                                   "all_resources": false,
                                   "receiver_ids": [], "group_ids": [], "layout_ids": [],
                                   "updated_at": "..."}
                                  updated_at is optional: send the value you last read
                                  and a change made since then answers 409 instead of
                                  being overwritten.
DELETE /api/access/users/<id>     forget its access (same as no access)

Accounts themselves (names, passwords, is_app_user, is_app_admin) belong to the
shared users table and are never written here. With APP_ACCESS_ENFORCE=1 the two
flags in the replies are 321Theater's answer for Leash (list_accounts()).
"""
from datetime import datetime

from flask import Blueprint, g, jsonify, request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app import db
from app.models import (
    AccessProfile, Layout, NDIReceiver, ReceiverGroup,
    access_group_grants, access_layout_grants, access_receiver_grants,
)
from app.routes._helpers import admin_required, err as _err
from app.services import access
from app.services.audit_log import access_changed
from app.services.auth_service import list_accounts

access_api_bp = Blueprint("access_api", __name__)


def _user_dict(user: dict, profile: AccessProfile | None) -> dict:
    return {
        **user,
        "level": profile.level if profile else "none",
        "configured": profile is not None,
        "capabilities": sorted(access.expand_capabilities(profile.capability_list())) if profile else [],
        "all_resources": bool(profile and profile.all_resources),
        "receiver_ids": sorted(r.id for r in profile.receivers) if profile else [],
        "group_ids": sorted(x.id for x in profile.groups) if profile else [],
        "layout_ids": sorted(x.id for x in profile.layouts) if profile else [],
        "updated_at": profile.updated_at.isoformat() if profile and profile.updated_at else None,
        "updated_by": profile.updated_by if profile else None,
    }


def users_payload() -> list[dict]:
    """Accounts that can sign in, plus any others that still have a profile."""
    profiles = {p.user_id: p for p in AccessProfile.query.filter(
        AccessProfile.user_id != access.MARKER_USER_ID)}
    out = []
    for user in list_accounts():
        profile = profiles.pop(user["id"], None)
        if user["is_app_user"] or profile:
            out.append({**_user_dict(user, profile), "deleted": False})
    for profile in profiles.values():     # account gone from the shared table
        out.append({**_user_dict({
            "id": profile.user_id, "username": profile.username,
            "display_name": profile.username, "is_app_user": False, "is_app_admin": False,
        }, profile), "deleted": True})
    return out


def _summary(profile: AccessProfile | None) -> str:
    """One line for the audit log."""
    if profile is None or profile.level == "none":
        return "none"
    if profile.level == "full":
        return "full"
    scope = "everything" if profile.all_resources else "receivers={} groups={} layouts={}".format(
        *(",".join(str(x.id) for x in sorted(rows, key=lambda x: x.id)) or "-"
          for rows in (profile.receivers, profile.groups, profile.layouts)))
    return f"restricted can={profile.capabilities or '-'} {scope}"


def _rows(body: dict, key: str, model) -> tuple[list | None, str | None]:
    ids = body.get(key, [])
    if not isinstance(ids, list) or not all(type(i) is int for i in ids):
        return None, f"{key} must be a list of integers"
    rows = model.query.filter(model.id.in_(ids)).all()
    missing = set(ids) - {r.id for r in rows}
    if missing:
        return None, f"{key}: unknown ids {sorted(missing)}"
    return rows, None


def _conflict(user: dict, profile: AccessProfile | None):
    return jsonify({
        "error": "Something changed since this page was loaded. Nothing was saved.",
        "user": _user_dict(user, profile),
    }), 409


@access_api_bp.route("/access/users", methods=["GET"])
@admin_required
def list_access():
    return jsonify(users_payload())


@access_api_bp.route("/access/users/<int:user_id>", methods=["GET"])
@admin_required
def get_access(user_id: int):
    user = next((u for u in users_payload() if u["id"] == user_id), None)
    return jsonify(user) if user else _err("Unknown user", 404)


@access_api_bp.route("/access/users/<int:user_id>", methods=["PUT"])
@admin_required
def set_access(user_id: int):
    user = next((u for u in list_accounts() if u["id"] == user_id), None)
    if user is None:
        return _err("Unknown user", 404)

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _err("Expected a JSON object")
    level = body.get("level")
    if level not in access.LEVELS:
        return _err(f"level must be one of: {', '.join(access.LEVELS)}")
    caps = body.get("capabilities", [])
    if not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
        return _err("capabilities must be a list of strings")
    unknown = sorted(set(caps) - set(access.CAPABILITIES))
    if unknown:
        return _err(f"Unknown capabilities: {', '.join(unknown)}")
    all_resources = body.get("all_resources", False)
    if not isinstance(all_resources, bool):
        return _err("all_resources must be true or false")
    grants = {}
    for key, attr, model in (("receiver_ids", "receivers", NDIReceiver),
                             ("group_ids", "groups", ReceiverGroup),
                             ("layout_ids", "layouts", Layout)):
        grants[attr], error = _rows(body, key, model)
        if error:
            return _err(error)

    profile = db.session.get(AccessProfile, user_id, with_for_update=True)
    if "updated_at" in body:
        now = profile.updated_at.isoformat() if profile and profile.updated_at else None
        if body["updated_at"] != now:
            return _conflict(user, profile)
    before = _summary(profile)
    if profile is None:
        # Grants without a profile can only be leftovers; don't revive them.
        for table in (access_receiver_grants, access_group_grants, access_layout_grants):
            db.session.execute(table.delete().where(table.c.user_id == user_id))
        profile = AccessProfile(user_id=user_id)
        db.session.add(profile)
    profile.username = user["username"]
    profile.level = level
    profile.capabilities = ",".join(c for c in access.CAPABILITIES
                                    if c in access.expand_capabilities(caps))
    profile.all_resources = all_resources
    for attr, rows in grants.items():
        setattr(profile, attr, rows)
    profile.updated_by = (g.get("current_user") or {}).get("username")
    profile.updated_at = datetime.utcnow()     # onupdate misses grant-only changes
    after = _summary(profile)
    try:
        db.session.commit()
    except (IntegrityError, StaleDataError):
        # Two admins set up a new user at once, or a granted receiver, group or
        # layout was deleted while saving.
        db.session.rollback()
        return _conflict(user, db.session.get(AccessProfile, user_id))
    access_changed(user_id, user["username"], before, after)
    return jsonify(_user_dict(user, profile))


@access_api_bp.route("/access/users/<int:user_id>", methods=["DELETE"])
@admin_required
def delete_access(user_id: int):
    if user_id == access.MARKER_USER_ID:
        return _err("Unknown user", 404)
    profile = db.session.get(AccessProfile, user_id, with_for_update=True)
    if profile is None:
        return _err("Unknown user", 404)
    before, username = _summary(profile), profile.username
    db.session.delete(profile)
    try:
        db.session.commit()
    except StaleDataError:
        db.session.rollback()
        return _err("Something changed while removing. Try again.", 409)
    access_changed(user_id, username, before, "none")
    return jsonify({"deleted": user_id})
