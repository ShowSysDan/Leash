from flask import Blueprint, abort, current_app, render_template

from app.models import NDIReceiver, NDISource, PTZCamera, ProjectCue, ReceiverGroup, Layout, Snapshot, ScheduledRecall
from app.routes._helpers import admin_required
from app.routes.access_api import users_payload
from app.services import access
from app.services.auth_service import enforcing
from app.services.settings_service import SETTINGS_SCHEMA, all_settings_dicts

main_bp = Blueprint("main", __name__)


def _cameras_enabled() -> bool:
    return bool(current_app.config.get("CAMERAS_ENABLED", False))


def _online_sources():
    """Sources visible on the network right now, ordered by stable index."""
    return NDISource.query.filter_by(discovered=True).order_by(NDISource.source_index).all()


@main_bp.route("/")
def index():
    receivers = access.query(NDIReceiver).order_by(NDIReceiver.index).all()
    sources = _online_sources()
    groups = access.query(ReceiverGroup).order_by(ReceiverGroup.name).all()
    return render_template("index.html", receivers=receivers, sources=sources, groups=groups)


@main_bp.route("/receivers/<int:receiver_id>")
def receiver_detail(receiver_id: int):
    receiver = access.fetch(NDIReceiver, receiver_id)
    sources = _online_sources()
    groups = access.query(ReceiverGroup).order_by(ReceiverGroup.name).all()
    return render_template("receiver_detail.html", receiver=receiver, sources=sources, groups=groups)


@main_bp.route("/sources")
def sources():
    # Show all sources with full status so operators can see what's offline
    all_sources = NDISource.query.order_by(NDISource.source_index).all()
    return render_template("sources.html", sources=all_sources)


@main_bp.route("/groups")
def groups():
    all_groups = access.query(ReceiverGroup).order_by(ReceiverGroup.name).all()
    all_receivers = access.query(NDIReceiver).order_by(NDIReceiver.index).all()
    sources = _online_sources()
    return render_template("groups.html", groups=all_groups, receivers=all_receivers, sources=sources)


@main_bp.route("/layouts")
def layouts():
    all_layouts = access.query(Layout).order_by(Layout.sort_order, Layout.name).all()
    return render_template("layouts.html", layouts=all_layouts)


@main_bp.route("/layouts/<int:layout_id>")
def layout_view(layout_id: int):
    layout = access.fetch(Layout, layout_id)
    all_receivers = access.query(NDIReceiver).order_by(NDIReceiver.index).all()
    sources = _online_sources()
    return render_template("layout_view.html", layout=layout, receivers=all_receivers, sources=sources)


@main_bp.route("/snapshots")
def snapshots():
    all_snaps = access.query(Snapshot).order_by(Snapshot.created_at.desc()).all()
    all_receivers = access.query(NDIReceiver).order_by(NDIReceiver.index).all()
    all_groups = access.query(ReceiverGroup).order_by(ReceiverGroup.name).all()
    sources = _online_sources()
    return render_template(
        "snapshots.html",
        snapshots=all_snaps,
        receivers=all_receivers,
        groups=all_groups,
        sources=sources,
    )


@main_bp.route("/cameras")
def cameras():
    if not _cameras_enabled():
        abort(404)
    all_cameras = PTZCamera.query.order_by(PTZCamera.index).all()
    return render_template("cameras.html", cameras=all_cameras)


@main_bp.route("/cameras/<int:camera_id>")
def camera_detail(camera_id: int):
    if not _cameras_enabled():
        abort(404)
    cam = PTZCamera.query.get_or_404(camera_id)
    preset_map = {p.preset_number: p.name for p in cam.presets}
    return render_template("camera_detail.html", camera=cam, preset_map=preset_map)


@main_bp.route("/schedules")
def schedules():
    all_schedules = access.query(ScheduledRecall).order_by(ScheduledRecall.time_of_day).all()
    active = [s for s in all_schedules if not s.is_past()]
    # Most-recently-elapsed first so the latest history is at the top.
    past = sorted(
        (s for s in all_schedules if s.is_past()),
        key=lambda s: (s.run_date or s.end_date or s.last_run.date(), s.time_of_day),
        reverse=True,
    )
    all_snapshots = access.query(Snapshot).order_by(Snapshot.name).all()
    all_cameras = PTZCamera.query.order_by(PTZCamera.index).all()
    return render_template(
        "schedules.html",
        schedules=active,
        past_schedules=past,
        snapshots=all_snapshots,
        cameras=all_cameras,
        concurrency=current_app.config.get("RECALL_CONCURRENCY", 10),
        enforcement_interval=current_app.config.get("ENFORCEMENT_INTERVAL", 60),
    )


@main_bp.route("/project")
def project():
    """Tractus projector: live viewers, manual project, and the cue playlist."""
    cues = ProjectCue.query.order_by(ProjectCue.sort_order, ProjectCue.name).all()
    return render_template(
        "project.html",
        cues=cues,
        sources=_online_sources(),
        # Cues may be armed for a source that is only up during an event
        # (e.g. weather radar), so the cue editor also offers offline ones.
        offline_sources=NDISource.query.filter_by(discovered=False)
                                      .order_by(NDISource.name).all(),
        tractus_hosts=current_app.config.get("TRACTUS_MV_HOSTS") or [],
    )


@main_bp.route("/operator")
def operator():
    """Streamlined mobile-first control surface for operators on the move.

    Renders one page with tabbed sections (Receivers / Snapshots / Groups /
    PTZ) and a sticky search bar. Same data as /, /snapshots, /groups,
    /cameras — just laid out for thumbs and one-tap actions.
    """
    receivers = access.query(NDIReceiver).order_by(NDIReceiver.index).all()
    sources = _online_sources()
    groups = access.query(ReceiverGroup).order_by(ReceiverGroup.name).all()
    snapshots = access.query(Snapshot).order_by(Snapshot.created_at.desc()).all()
    cameras = []
    if _cameras_enabled():
        cameras = PTZCamera.query.order_by(PTZCamera.index).all()
    return render_template(
        "operator.html",
        receivers=receivers,
        sources=sources,
        groups=groups,
        snapshots=snapshots,
        cameras=cameras,
    )


@main_bp.route("/settings")
def settings():
    settings_list = all_settings_dicts(mask_sensitive=True)
    # Group by group_name for the template
    groups: dict[str, list] = {}
    for s in settings_list:
        groups.setdefault(s["group"], []).append(s)
    return render_template("settings.html", setting_groups=groups)


@main_bp.route("/access")
@admin_required
def access_control():
    """Admin page: which users may control what."""
    return render_template(
        "access.html",
        users=users_payload(),
        capabilities=access.CAPABILITIES,
        implies={c: sorted(access.expand_capabilities([c]) - {c}) for c in access.CAPABILITIES},
        receivers=NDIReceiver.query.order_by(NDIReceiver.index).all(),
        groups=ReceiverGroup.query.order_by(ReceiverGroup.name).all(),
        layouts=Layout.query.order_by(Layout.sort_order, Layout.name).all(),
        theater_decides=enforcing(),
        api_key_missing=not current_app.config.get("API_KEY"),
    )
