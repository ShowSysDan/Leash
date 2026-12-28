"""
Per-user access control.

Accounts live in the shared users table (read-only for Leash). What each
account may do *inside Leash* is stored here, in Leash's own schema, keyed by
the shared user id (AccessProfile). Levels:

  admin       An administrator according to the shared directory (321Theater's
              answer, or is_app_admin; see auth_service.py). Everything, plus
              this page.
  full        Everything except the admin-only pages.
  restricted  Only the receivers / groups / layouts an admin granted, and only
              the capabilities an admin ticked. Shown as "Limited" in the UI.
  none        No access. Also what a user without a profile gets.

A restricted user has to pass two independent checks:

  1. ENDPOINT_POLICY — an allow-list applied before every request. An endpoint
     that is not listed is refused, so a newly added route is closed to
     restricted users until someone decides otherwise.
  2. Object scope — handlers read rows through query() / fetch(), which hide
     everything outside the user's grants (404, not 403, so ids can't be probed).

The profile is read from the database on every request, so a change made by an
admin applies to the user's next click.
"""
import logging
from functools import cached_property

from flask import current_app, g, has_request_context, request

logger = logging.getLogger(__name__)

LEVELS = ("none", "restricted", "full")

# key → (section, label, help). Order is the order shown to the admin.
CAPABILITIES: dict[str, tuple[str, str, str]] = {
    "sources_route": (
        "Receivers", "Change sources",
        "Pick the NDI source on their receivers and send a source to their groups."),
    "receivers_restart": (
        "Receivers", "Restart and reboot devices",
        "Restart video or reboot their receivers, one at a time."),
    "receivers_configure": (
        "Receivers", "Device settings",
        "Read and change BirdDog device settings on their receivers."),
    "receivers_ip": (
        "Receivers", "See IP addresses",
        "Show the network addresses of their receivers. Leave this off to hide them."),
    "snapshots_recall": (
        "Snapshots (presets)", "Recall snapshots",
        "Recall snapshots that only touch their receivers."),
    "snapshots_create": (
        "Snapshots (presets)", "Create snapshots",
        "Capture what their receivers show now, and edit or delete the snapshots they "
        "created. Changing a saved source also needs Change sources."),
    "snapshots_manage": (
        "Snapshots (presets)", "Edit anyone's snapshots",
        "Also edit and delete other people's snapshots that only touch their receivers."),
    "schedules_view": (
        "Schedules", "View schedules",
        "See schedules that only touch their receivers."),
    "schedules_create": (
        "Schedules", "Create schedules",
        "Schedule recalls on their receivers, and edit or delete the schedules they created."),
    "schedules_manage": (
        "Schedules", "Edit anyone's schedules",
        "Also edit, pause and delete other people's schedules that only touch their receivers."),
}

_IMPLIES = {
    "receivers_configure": ("receivers_ip",),     # device settings contain addresses
    "snapshots_manage": ("snapshots_create",),
    "schedules_manage": ("schedules_create",),
    "schedules_create": ("schedules_view",),
}

_SNAPSHOT_VIEW = ("snapshots_recall", "snapshots_create")

# Endpoints a restricted user may reach → capabilities, any one of which is
# enough (empty = no capability needed, object scope still applies).
ENDPOINT_POLICY: dict[str, tuple[str, ...]] = {
    # Pages
    "main.index": (),
    "main.receiver_detail": (),
    "main.groups": (),
    "main.layouts": (),
    "main.layout_view": (),
    "main.operator": (),
    "main.snapshots": _SNAPSHOT_VIEW,
    "main.schedules": ("schedules_view",),
    # Receivers and sources
    "api.version": (),
    "api.list_receivers": (),
    "api.get_receiver": (),
    "api.poll_receiver_status": (),
    "api.bulk_reload": (),
    "api.receiver_history": (),
    "api.list_sources": (),
    # The pseudo-source "Reboot" goes through set_source; the handler tells the
    # two apart.
    "api.set_source": ("sources_route", "receivers_restart"),
    "api.reboot_receiver": ("receivers_restart",),
    "api.restart_receiver": ("receivers_restart",),
    "api.get_settings": ("receivers_configure",),
    "api.set_settings": ("receivers_configure",),
    # Groups and layouts: use only. Membership decides who controls what, so
    # editing it stays with full users.
    "groups_api.list_groups": (),
    "groups_api.get_group": (),
    "groups_api.set_group_source": ("sources_route",),
    "layouts_api.list_layouts": (),
    "layouts_api.get_layout": (),
    # Snapshots (own-or-manage is checked in the handlers)
    "snapshots_api.list_snapshots": _SNAPSHOT_VIEW,
    "snapshots_api.get_snapshot": _SNAPSHOT_VIEW,
    "snapshots_api.create_snapshot": ("snapshots_create",),
    "snapshots_api.recall_snapshot": ("snapshots_recall",),
    "snapshots_api.delete_snapshot": ("snapshots_create",),
    "snapshots_api.update_entry": ("snapshots_create",),
    "snapshots_api.bulk_update_entries": ("snapshots_create",),
    "snapshots_api.bulk_delete_entries": ("snapshots_create",),
    # Schedules (own-or-manage is checked in the handlers)
    "schedules_api.list_schedules": ("schedules_view",),
    "schedules_api.get_schedule": ("schedules_view",),
    "schedules_api.list_occurrences": ("schedules_view",),
    "schedules_api.create_schedule": ("schedules_create",),
    "schedules_api.duplicate_schedule": ("schedules_create",),
    "schedules_api.update_schedule": ("schedules_create",),
    "schedules_api.delete_schedule": ("schedules_create",),
    "schedules_api.toggle_schedule": ("schedules_create",),
    "schedules_api.stop_enforcement": ("schedules_create",),
    "schedules_api.reschedule": ("schedules_create",),
}


def expand_capabilities(caps) -> frozenset[str]:
    """Known capabilities in `caps`, plus everything they imply."""
    out: set[str] = set()
    todo = [c for c in caps if c in CAPABILITIES]
    while todo:
        cap = todo.pop()
        if cap not in out:
            out.add(cap)
            todo.extend(_IMPLIES.get(cap, ()))
    return frozenset(out)


# ---------------------------------------------------------------------------
# Access — what one user may do
# ---------------------------------------------------------------------------

class Access:
    """One user's effective permissions. Grants are resolved lazily."""

    def __init__(self, user_id=None, level="none", capabilities=(), profile=None):
        self.user_id = user_id
        self.level = level
        self.capabilities = expand_capabilities(capabilities)
        self._profile = profile

    @property
    def unrestricted(self) -> bool:
        return self.level == "full"

    def can(self, capability: str) -> bool:
        if capability not in CAPABILITIES:
            raise KeyError(f"unknown capability {capability!r}")
        return self.unrestricted or (
            self.level == "restricted" and capability in self.capabilities)

    def allows(self, endpoint: str) -> bool:
        """May this user reach the endpoint at all? (Object scope is separate.)"""
        if self.unrestricted:
            return True
        if self.level != "restricted" or endpoint not in ENDPOINT_POLICY:
            return False
        needed = ENDPOINT_POLICY[endpoint]
        return not needed or any(self.can(c) for c in needed)

    # Only meaningful for restricted users; unrestricted ones are never filtered.

    @cached_property
    def group_ids(self) -> frozenset[int]:
        from app import db
        from app.models import ReceiverGroup, access_group_grants as t
        return self._granted(db.select(ReceiverGroup.id), t.c.group_id, t.c.user_id)

    @cached_property
    def layout_ids(self) -> frozenset[int]:
        from app import db
        from app.models import Layout, access_layout_grants as t
        return self._granted(db.select(Layout.id), t.c.layout_id, t.c.user_id)

    @cached_property
    def receiver_ids(self) -> frozenset[int]:
        """Granted directly, or through a granted group or layout."""
        from app import db
        from app.models import (
            LayoutPosition, NDIReceiver, access_receiver_grants as t,
            receiver_group_membership as m,
        )
        ids = set(self._granted(db.select(NDIReceiver.id), t.c.receiver_id, t.c.user_id))
        if self.group_ids:
            ids.update(db.session.scalars(
                db.select(m.c.receiver_id).where(m.c.group_id.in_(self.group_ids))))
        if self.layout_ids:
            ids.update(db.session.scalars(
                db.select(LayoutPosition.receiver_id)
                .where(LayoutPosition.layout_id.in_(self.layout_ids))))
        return frozenset(ids)

    def _granted(self, everything, id_col, user_col) -> frozenset[int]:
        from app import db
        if self.level != "restricted" or self._profile is None:
            return frozenset()
        if self._profile.all_resources:
            return frozenset(db.session.scalars(everything))
        return frozenset(db.session.scalars(
            db.select(id_col).where(user_col == self.user_id)))

    def entries(self, snapshot) -> list:
        """The snapshot's entries this user may see and apply."""
        if self.unrestricted:
            return list(snapshot.entries)
        return [e for e in snapshot.entries if e.receiver_id in self.receiver_ids]

    def groups_of(self, receiver) -> list:
        """The receiver's groups, minus any this user wasn't granted."""
        if self.unrestricted:
            return list(receiver.groups)
        return [grp for grp in receiver.groups if grp.id in self.group_ids]

    def can_edit(self, obj) -> bool:
        """May this user change this Snapshot / ScheduledRecall?"""
        from app.models import Snapshot
        kind = "snapshots" if isinstance(obj, Snapshot) else "schedules"
        if self.can(f"{kind}_manage"):
            return True             # query() already hid what is out of scope
        return (self.can(f"{kind}_create")
                and obj.owner_user_id is not None
                and obj.owner_user_id == self.user_id)

    @property
    def owner_id(self) -> int | None:
        """Value for owner_user_id on rows this user creates (None = unrestricted)."""
        return None if self.unrestricted else self.user_id


FULL_ACCESS = Access(level="full")
NO_ACCESS = Access(level="none")


# ---------------------------------------------------------------------------
# Resolving a user
# ---------------------------------------------------------------------------

def auth_enabled() -> bool:
    return bool((current_app.config.get("AUTH_DB_SCHEMA") or "").strip())


def load(user_id: int, is_admin: bool) -> Access:
    """Access for a signed-in user. Database errors propagate (fail closed)."""
    from app import db
    from app.models import AccessProfile

    if is_admin:
        return Access(user_id, "full")
    profile = db.session.get(AccessProfile, int(user_id))
    if profile is None or profile.level not in LEVELS:
        return Access(user_id, "none")
    return Access(profile.user_id, profile.level, profile.capability_list(), profile)


def current() -> Access:
    """Access for whoever is behind the current request."""
    if not has_request_context():
        return FULL_ACCESS        # background job; see for_owner() for schedules
    acc = g.get("access")
    if acc is not None:
        return acc
    if not auth_enabled():
        return FULL_ACCESS
    if (request.endpoint or "").startswith("v1."):
        return FULL_ACCESS        # external API: its own key, no user
    return NO_ACCESS


def for_owner(owner_user_id: int | None) -> Access:
    """Access to apply when a schedule fires with nobody signed in.

    Rows created by a restricted user carry that user's id, and only do what
    the user could still do today: losing a receiver, the scheduling right or
    the account itself stops the schedule from touching it.
    """
    from app.services.auth_service import enforcing, refresh_user_flags, theater_answer

    if owner_user_id is None or not auth_enabled():
        return FULL_ACCESS
    who = "(schedule owner)"
    if enforcing():
        answer = theater_answer(owner_user_id, who, fresh=True)
        if not answer.allowed:
            return NO_ACCESS
        is_admin = answer.is_admin
    else:
        flags = refresh_user_flags(owner_user_id, raise_on_error=True)
        if not flags or not flags["is_app_user"]:
            return NO_ACCESS
        is_admin = flags["is_app_admin"]
        theater_answer(owner_user_id, who, old_admin=is_admin)     # only for the log
    acc = load(owner_user_id, is_admin)
    return acc if acc.can("schedules_create") else NO_ACCESS


# ---------------------------------------------------------------------------
# Scoped queries — the only way handlers open to restricted users read rows
# ---------------------------------------------------------------------------

def _snapshot_in_scope(acc: Access):
    """Snapshots that touch nothing outside the user's receivers."""
    from app import db
    from app.models import Snapshot, SnapshotEntry
    return db.and_(
        Snapshot.entries.any(),
        ~Snapshot.entries.any(SnapshotEntry.receiver_id.notin_(acc.receiver_ids)),
    )


def query(model):
    """model.query limited to the rows the current user may see."""
    from app import db
    from app.models import Layout, NDIReceiver, ReceiverGroup, ScheduledRecall, Snapshot

    acc = current()
    if acc.unrestricted:
        return model.query
    if acc.level != "restricted":
        return model.query.filter(db.false())
    if model is NDIReceiver:
        return model.query.filter(NDIReceiver.id.in_(acc.receiver_ids))
    if model is ReceiverGroup:
        return model.query.filter(ReceiverGroup.id.in_(acc.group_ids))
    if model is Layout:
        return model.query.filter(Layout.id.in_(acc.layout_ids))
    if model is Snapshot:
        return model.query.filter(db.or_(
            Snapshot.owner_user_id == acc.user_id, _snapshot_in_scope(acc)))
    if model is ScheduledRecall:
        return model.query.filter(
            ScheduledRecall.schedule_type == "ndi",
            db.or_(
                ScheduledRecall.owner_user_id == acc.user_id,
                # Not "or their own snapshot": someone else's schedule isn't
                # capped by this user's access, so it would still switch
                # receivers the snapshot has but the user has lost.
                ScheduledRecall.snapshot.has(_snapshot_in_scope(acc)),
            ),
        )
    return model.query.filter(db.false())


def fetch(model, obj_id: int, lock: bool = False):
    """One row by id, or 404 when it doesn't exist or isn't the user's to see.

    lock=True holds the row until commit, for handlers that decide something
    from its current values.
    """
    q = query(model).filter(model.id == obj_id)
    if lock:
        q = q.with_for_update(of=model).populate_existing()
    return q.first_or_404()


# ---------------------------------------------------------------------------
# First start after the upgrade
# ---------------------------------------------------------------------------

# Profile row that records "first start done". No account has id 0. It lives in
# the table it describes so that the two can only be lost together: after a
# rollback has dropped the table, the next upgrade must run this again.
MARKER_USER_ID = 0


def bootstrap(app, existing_install: bool) -> None:
    """Keep today's users working when this feature first arrives.

    Before profiles existed, is_app_user alone meant full control. On the first
    start of an existing install those accounts get a "full" profile, once.
    Accounts enabled later have no profile, so no access until an admin acts.
    """
    from app import db
    from app.models import AccessProfile
    from app.services.auth_service import list_users

    try:
        if db.session.get(AccessProfile, MARKER_USER_ID):
            return
        kept = 0
        if existing_install and auth_enabled():
            for user in list_users():
                if (user["is_app_user"] and not user["is_app_admin"]
                        and db.session.get(AccessProfile, user["id"]) is None):
                    db.session.add(AccessProfile(
                        user_id=user["id"], username=user["username"],
                        level="full", updated_by="upgrade"))
                    kept += 1
        db.session.add(AccessProfile(
            user_id=MARKER_USER_ID, username="(first start done)", level="none"))
        db.session.commit()
        logger.info("access: first start — %d existing user(s) kept at full access", kept)
    except Exception:
        # Without profiles non-admins are locked out, not let in. Retried on
        # the next start.
        db.session.rollback()
        logger.exception("access: could not set up existing users")
