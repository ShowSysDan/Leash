"""
Minimal startup configuration.

Only DATABASE_URL and SECRET_KEY stay here — everything else is stored in
the app_settings DB table and loaded by settings_service.load_into_app()
after the DB is ready.

The values below serve as fallbacks during the very first boot (before the
DB has been seeded) or in test environments where the DB might not exist.
They are overwritten by the DB-persisted values on every subsequent startup.
"""
import os
from datetime import timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "change-me-in-production")
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # PostgreSQL schema name to use when the DB is shared with other apps.
    # Ignored when DATABASE_URL points at SQLite (SQLite has no schemas).
    DATABASE_SCHEMA = os.environ.get("DATABASE_SCHEMA", "leash")

    @classmethod
    def init_app(cls, app):
        """Common URL normalization and Postgres schema wiring.

        Subclasses should call super().init_app(app) before adding their own logic.
        """
        uri = app.config.get("SQLALCHEMY_DATABASE_URI") or ""
        # Heroku/Render style postgres:// → SQLAlchemy needs postgresql://
        if uri.startswith("postgres://"):
            uri = uri.replace("postgres://", "postgresql://", 1)
            app.config["SQLALCHEMY_DATABASE_URI"] = uri

        # On Postgres, pin every new connection's search_path to our schema so
        # all unqualified CREATE TABLE statements (including alembic_version)
        # land in DATABASE_SCHEMA.  No effect on SQLite.
        if uri.startswith("postgresql"):
            schema = app.config.get("DATABASE_SCHEMA") or "leash"
            engine_opts = app.config.setdefault("SQLALCHEMY_ENGINE_OPTIONS", {})
            connect_args = engine_opts.setdefault("connect_args", {})
            connect_args["options"] = f"-csearch_path={schema},public"

    # --- Fallback values used before DB settings are loaded ---
    # These are seeded into the DB on first boot.  After that, the DB wins.
    NDI_SUBNET_PREFIX   = os.environ.get("NDI_SUBNET_PREFIX",   "10.1.248.")
    NDI_SCAN_RANGES     = os.environ.get("NDI_SCAN_RANGES",     "")
    NDI_DEVICE_PORT     = int(os.environ.get("NDI_DEVICE_PORT",     "8080"))
    NDI_DEVICE_PASSWORD = os.environ.get("NDI_DEVICE_PASSWORD",     "birddog")
    HTTP_TIMEOUT        = int(os.environ.get("HTTP_TIMEOUT",         "5"))
    RECALL_CONCURRENCY  = int(os.environ.get("RECALL_CONCURRENCY",   "10"))
    ENFORCEMENT_INTERVAL  = int(os.environ.get("ENFORCEMENT_INTERVAL",   "60"))
    SOURCE_POLL_INTERVAL  = int(os.environ.get("SOURCE_POLL_INTERVAL",   "60"))
    RECEIVER_POLL_INTERVAL = int(os.environ.get("RECEIVER_POLL_INTERVAL", "15"))
    TRACTUS_MV_HOSTS = [
        h.strip() for h in
        os.environ.get("TRACTUS_MV_HOSTS", "10.1.248.191,10.1.248.192").split(",")
        if h.strip()
    ]
    TRACTUS_MV_PORT = int(os.environ.get("TRACTUS_MV_PORT", "8901"))
    API_KEY = os.environ.get("API_KEY") or None

    # Authentication — cross-schema user lookup.
    # Set to the Postgres schema name where the shared users table lives.
    # Leave empty to disable authentication (dev/SQLite mode).
    AUTH_DB_SCHEMA = os.environ.get("AUTH_DB_SCHEMA", "")
    # URL of the external auth app shown on login page and in password-change warnings.
    # Overridden at runtime by the DB setting AUTH_FORGOT_PASSWORD_URL.
    AUTH_FORGOT_PASSWORD_URL = os.environ.get("AUTH_FORGOT_PASSWORD_URL", "")

    # 321Theater's user manager (Settings → Connected Apps there).
    # Off: is_app_user / is_app_admin decide who gets in, and Leash logs who the
    # user manager would refuse. On: the user manager decides. Turn it on only
    # after Leash's users are selected in 321Theater; see README.
    APP_ACCESS_ENFORCE = os.environ.get("APP_ACCESS_ENFORCE", "0") in ("1", "true", "True", "yes")
    # Permanent id. A different key is a different app with no users, which is
    # what a test copy needs (e.g. leash-test).
    APP_ACCESS_KEY = os.environ.get("APP_ACCESS_KEY") or "leash"
    APP_ACCESS_NAME = os.environ.get("APP_ACCESS_NAME") or "Leash"
    # This Leash's own address, shown in the app list.
    LEASH_URL = os.environ.get("LEASH_URL", "").strip()
    # Link back to 321Theater on the "no access" page.
    THEATER_URL = os.environ.get("THEATER_URL", "").strip()

    # Feature flag: PTZ camera support.
    # The cameras feature is currently shelved — set to False so the UI nav,
    # /cameras pages, /api/cameras endpoints, scanner camera detection, and
    # camera-type schedules are all hidden / paused.  All the underlying code
    # is left in place so the feature can be re-enabled later by flipping
    # this flag (or setting CAMERAS_ENABLED=1 in the environment).
    CAMERAS_ENABLED = os.environ.get("CAMERAS_ENABLED", "0") in ("1", "true", "True", "yes")

    # HTTPS proxies whose X-Forwarded-For header is believed (comma-separated).
    # The default covers a proxy on this machine.
    TRUSTED_PROXY_IPS = os.environ.get("TRUSTED_PROXY_IPS", "127.0.0.1,::1")

    # Session security
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(hours=12)
    # When sharing DB-backed sessions with a sibling app on a different
    # subdomain, set this to a common parent (e.g. ".example.com") so the
    # browser sends the cookie to both. Leave unset for same-host setups.
    SESSION_COOKIE_DOMAIN = os.environ.get("SESSION_COOKIE_DOMAIN") or None


class DevelopmentConfig(Config):
    DEBUG = True
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL",
        f"sqlite:///{BASE_DIR / 'leash_dev.db'}",
    )


class ProductionConfig(Config):
    DEBUG = False
    SQLALCHEMY_DATABASE_URI = os.environ.get("DATABASE_URL")
    # Default to plain-HTTP cookies so existing internal deployments keep
    # working after upgrade.  Set SESSION_COOKIE_SECURE=1 in the environment
    # the moment Leash is fronted by HTTPS — that prevents the session
    # cookie from leaking on the wire.
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "0") in ("1", "true", "True", "yes")

    @classmethod
    def init_app(cls, app):
        if app.config.get("SECRET_KEY") in (None, "", "change-me-in-production"):
            raise RuntimeError(
                "SECRET_KEY must be set to a secure random value in production. "
                "Set the SECRET_KEY environment variable before starting Leash."
            )
        super().init_app(app)


config = {
    "development": DevelopmentConfig,
    "production":  ProductionConfig,
    "default":     DevelopmentConfig,
}
