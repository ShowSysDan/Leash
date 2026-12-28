import logging
import os
from pathlib import Path

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate

from app.extensions import limiter
from config import config

db = SQLAlchemy()
migrate = Migrate()

logger = logging.getLogger(__name__)




def _ensure_pg_schema(app: Flask) -> None:
    """If running on Postgres, CREATE SCHEMA IF NOT EXISTS for DATABASE_SCHEMA.

    Must run before any migrations / table creation so that the search_path
    on the connection has somewhere to point to.  No-op on SQLite.
    """
    uri = app.config.get("SQLALCHEMY_DATABASE_URI") or ""
    if not uri.startswith("postgresql"):
        return

    schema = app.config.get("DATABASE_SCHEMA") or "leash"
    # Quote the identifier defensively even though we control the value.
    safe_schema = schema.replace('"', '""')
    from sqlalchemy import text
    with db.engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{safe_schema}"'))
        conn.commit()
    logger.info("Leash: Postgres schema '%s' ready", schema)


def _auto_migrate(app: Flask) -> None:
    """Apply any pending Alembic migrations on startup.

    Handles three cases:
    1. No migrations/ directory yet  → init + generate initial migration + upgrade
    2. migrations/ exists but no version files → generate initial migration + upgrade
    3. Normal case → detect schema drift, generate migration if needed, upgrade
    """
    from flask_migrate import upgrade
    from flask_migrate import init as flask_db_init
    from flask_migrate import migrate as flask_db_migrate

    migrations_dir = Path(app.root_path).parent / "migrations"
    versions_dir = migrations_dir / "versions"

    try:
        _ensure_pg_schema(app)

        if not migrations_dir.exists():
            logger.info("Leash: initialising migrations directory")
            flask_db_init()
            flask_db_migrate(message="initial schema")
        elif not versions_dir.exists() or not list(versions_dir.glob("*.py")):
            logger.info("Leash: generating initial migration")
            flask_db_migrate(message="initial schema")
        else:
            # Apply any pending migrations FIRST so the DB is at head before
            # running autogenerate. Alembic refuses to create a new revision
            # while the DB is behind ("Target database is not up to date"),
            # so a half-finished previous deploy would otherwise wedge boot.
            logger.info("Leash: applying pending migrations")
            upgrade()
            if _schema_has_changes(app):
                logger.info("Leash: schema drift detected — generating migration")
                flask_db_migrate(message="auto schema update")

        logger.info("Leash: applying pending migrations")
        upgrade()
    except Exception:
        _enable_loggers()
        logger.exception("Leash: auto-migration failed — check the database connection")
        raise
    _enable_loggers()


def _enable_loggers() -> None:
    """Alembic's logging setup switches off every logger that already exists,
    including the audit log. Switch ours back on."""
    for name, log in logging.root.manager.loggerDict.items():
        if name.split(".")[0] in ("app", "leash", "theater_access") and isinstance(log, logging.Logger):
            log.disabled = False


def _schema_has_changes(app: Flask) -> bool:
    """Return True if SQLAlchemy models differ from the current DB schema."""
    try:
        from alembic.runtime.migration import MigrationContext
        from alembic.autogenerate import compare_metadata
        with db.engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            diffs = compare_metadata(ctx, db.metadata)
            return bool(diffs)
    except Exception:
        return False


def create_app(config_name: str = "default") -> Flask:
    app = Flask(__name__)
    app.config.from_object(config[config_name])

    cfg = config[config_name]
    if hasattr(cfg, "init_app"):
        cfg.init_app(app)

    from app.services.proxy import TrustedProxyFix
    app.wsgi_app = TrustedProxyFix(app.wsgi_app, app.config["TRUSTED_PROXY_IPS"])

    from app.services.auth_service import limit_connect_wait
    limit_connect_wait(app)
    db.init_app(app)
    migrate.init_app(app, db)
    limiter.init_app(app)

    # Server-side sessions backed by the shared <AUTH_DB_SCHEMA>.app_sessions
    # table. The cookie holds only a random sid, so two apps pointed at the
    # same Postgres + auth schema share login state. Skipped automatically in
    # dev (no AUTH_DB_SCHEMA / SQLite) or when DISABLE_DB_SESSIONS=1.
    from app.services.session_service import init_db_sessions
    with app.app_context():
        init_db_sessions(app, db)

    # Belt-and-suspenders: if a request raises, roll back any pending SA state
    # so the next request starts on a clean session. Flask-SQLAlchemy already
    # calls session.remove() on teardown, but an explicit rollback on error
    # makes the intent clear and guards against any future custom commits.
    @app.teardown_request
    def _rollback_on_error(exc):
        if exc is not None:
            db.session.rollback()

    from app.routes.auth import auth_bp, init_auth
    from app.routes.main import main_bp
    from app.routes.api import api_bp
    from app.routes.cameras_api import cameras_api_bp
    from app.routes.groups_api import groups_api_bp
    from app.routes.layouts_api import layouts_api_bp
    from app.routes.snapshots_api import snapshots_api_bp
    from app.routes.external_api import v1_bp
    from app.routes.schedules_api import schedules_api_bp
    from app.routes.settings_api import settings_api_bp
    from app.routes.project_api import project_api_bp
    from app.routes.access_api import access_api_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(api_bp, url_prefix="/api")
    app.register_blueprint(cameras_api_bp, url_prefix="/api")
    app.register_blueprint(groups_api_bp, url_prefix="/api")
    app.register_blueprint(layouts_api_bp, url_prefix="/api")
    app.register_blueprint(snapshots_api_bp, url_prefix="/api")
    app.register_blueprint(v1_bp, url_prefix="/api/v1")
    app.register_blueprint(schedules_api_bp, url_prefix="/api")
    app.register_blueprint(settings_api_bp, url_prefix="/api")
    app.register_blueprint(project_api_bp, url_prefix="/api")
    app.register_blueprint(access_api_bp, url_prefix="/api")

    from app.__version__ import __version__
    app.config["LEASH_VERSION"] = __version__

    # Register auth before_request hooks and context processors
    init_auth(app)

    with app.app_context():
        _auto_migrate(app)
        # Load DB-persisted settings into app.config (seeds defaults on first boot).
        # Settings rows already present means this isn't a brand-new install.
        from app.models import AppSetting
        existing_install = AppSetting.query.first() is not None
        from app.services.settings_service import load_into_app as _load_settings
        _load_settings(app)
        from app.services.access import bootstrap as _bootstrap_access
        _bootstrap_access(app, existing_install)
        # Attach syslog handler now that SYSLOG_* settings are in app.config.
        from app.services.syslog_service import apply_syslog_config
        apply_syslog_config(app)
        # After syslog, so that its first lines get there.
        from app.services.auth_service import init_app_access
        init_app_access(app)

    # Start the background scheduler — only in the real worker process, not
    # Flask's reloader monitor parent (which never serves requests).
    if not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        from app.services.scheduler import init_scheduler
        init_scheduler(app)

    return app
