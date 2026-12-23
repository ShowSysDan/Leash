"""
Access API — who may do what in Leash. Admin only.

GET    /api/access/users          every account that can sign in, with its Leash access
GET    /api/access/users/<id>     one account
PUT    /api/access/users/<id>     replace its access:
                                  {"level": "none|restricted|full",
                                   "capabilities": ["sources_route", ...],
                                   "all_resources": false,
                                   "receiver_ids": [], "group_ids": [], "layout_ids": []}
DELETE /api/access/users/<id>     forget its access (same as no access)

Accounts themselves (names, passwords, is_app_user, is_app_admin) belong to the
shared users table and are never written here.
"""
from flask import Blueprint, g, jsonify, request

from app import db
from app.models import AccessProfile, Layout, NDIReceiver, ReceiverGroup
from app.routes._helpers import admin_required, err as _err
from app.services import access
from app.services.audit_log import access_changed
from app.services.auth_service import list_users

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
    profiles = {p.user_id: p for p in AccessProfile.query.all()}
    out = []
    for user in list_users():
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
    user = next((u for u in list_users() if u["id"] == user_id), None)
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

    profile = db.session.get(AccessProfile, user_id)
    before = _summary(profile)
    if profile is None:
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
    after = _summary(profile)
    db.session.commit()
    access_changed(user_id, user["username"], before, after)
    return jsonify(_user_dict(user, profile))


@access_api_bp.route("/access/users/<int:user_id>", methods=["DELETE"])
@admin_required
def delete_access(user_id: int):
    profile = db.get_or_404(AccessProfile, user_id)
    before, username = _summary(profile), profile.username
    db.session.delete(profile)
    db.session.commit()
    access_changed(user_id, username, before, "none")
    return jsonify({"deleted": user_id})
