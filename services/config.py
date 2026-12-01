"""
Centralized configuration module for RICO backend.
Loads all environment variables from .env file.
"""
import os
import logging
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# ─── Database Configuration ──────────────────────────────────────────
DB_CONFIG = {
    "host":     os.environ.get("DB_HOST", ""),
    "port":     int(os.environ.get("DB_PORT", "5432")),
    "dbname":   os.environ.get("DB_NAME", "postgres"),
    "user":     os.environ.get("DB_USER", ""),
    "password": os.environ.get("DB_PASSWORD", ""),
    "options":  f"-c search_path={os.environ.get('DB_SCHEMA', 'rico')}",
}

# ─── JWT Configuration ───────────────────────────────────────────────
JWT_SECRET_KEY              = os.environ.get("JWT_SECRET_KEY", "fallback-secret-change-in-production")
JWT_ALGORITHM               = os.environ.get("JWT_ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.environ.get("ACCESS_TOKEN_EXPIRE_MINUTES", "1440"))

# ─── App Configuration ───────────────────────────────────────────────
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")
COOKIE_NAME  = "rico_access_token"


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        logger.warning("Invalid int for %s=%r — using default %s", name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        logger.warning("Invalid float for %s=%r — using default %s", name, raw, default)
        return default


# ─── IoT Sync (plant PLC / vendor API) ────────────────────────────────
# Auth base includes "/api" (no trailing slash). Example:
#   http://14.195.222.243:9090/api
IOT_BASE_URL = os.environ.get("IOT_BASE_URL", "http://14.195.222.243:9090/api").rstrip("/")
# Data fetch base. Defaults to same host without :9090 to match current plant routing.
# Override to IOT_BASE_URL if both auth + data are on :9090.
IOT_DATA_BASE_URL = os.environ.get(
    "IOT_DATA_BASE_URL",
    "http://14.195.222.243/api",
).rstrip("/")
IOT_USERNAME = os.environ.get("IOT_USERNAME", "")
IOT_PASSWORD = os.environ.get("IOT_PASSWORD", "")
IOT_SHOT_USERNAME = os.environ.get("IOT_SHOT_USERNAME", "")
IOT_SHOT_PASSWORD = os.environ.get("IOT_SHOT_PASSWORD", "")
IOT_MACHINE_IP = os.environ.get("IOT_MACHINE_IP", "192.168.117.201")
IOT_AUTH_TIMEOUT = _env_int("IOT_AUTH_TIMEOUT", 15)
IOT_DATA_TIMEOUT = _env_int("IOT_DATA_TIMEOUT", 30)
IOT_AUTH_PATH_SHOT = os.environ.get("IOT_AUTH_PATH_SHOT", "")
IOT_AUTH_PATH = os.environ.get("IOT_AUTH_PATH", "")


# Backend scheduler (replaces frontend BackgroundUpdater)
# Keep false on laptop/dev when plant IoT is unreachable.
IOT_SYNC_ENABLED = _env_bool("IOT_SYNC_ENABLED", False)
IOT_SYNC_INTERVAL_SECONDS = max(30, _env_int("IOT_SYNC_INTERVAL_SECONDS", 60))
IOT_SHOT_OVERLAP_SECONDS = max(1, _env_int("IOT_SHOT_OVERLAP_SECONDS", 900))
# Also run legacy /reports historical sync from predictor.py
IOT_SYNC_INCLUDE_LEGACY = _env_bool("IOT_SYNC_INCLUDE_LEGACY", False)
IOT_LEGACY_SYNC_INTERVAL_SECONDS = max(30, _env_int("IOT_LEGACY_SYNC_INTERVAL_SECONDS", 300))

# ─── Prediction + monitor scheduler ──────────────────────────────────
# Controls only the interval job that calls predictions(die) and
# monitor_data(die) for each die. Shot sync always queues a per-part run
# on save, independent of this flag.
PREDICT_MONITOR_ENABLED = _env_bool("PREDICT_MONITOR_ENABLED", True)
PREDICT_MONITOR_INTERVAL_SECONDS = max(
    30, _env_int("PREDICT_MONITOR_INTERVAL_SECONDS", 60)
)
PREDICT_MONITOR_RECONCILE_ENABLED = _env_bool("PREDICT_MONITOR_RECONCILE_ENABLED", True)
PREDICT_MONITOR_RECONCILE_INTERVAL_SECONDS = max(
    60, _env_int("PREDICT_MONITOR_RECONCILE_INTERVAL_SECONDS", 300)
)
PREDICT_MONITOR_RECONCILE_BATCH_SIZE = max(
    1, _env_int("PREDICT_MONITOR_RECONCILE_BATCH_SIZE", 100)
)
PREDICT_MONITOR_OUTBOX_ENABLED = _env_bool("PREDICT_MONITOR_OUTBOX_ENABLED", True)
PREDICT_MONITOR_OUTBOX_INTERVAL_SECONDS = max(
    5, _env_int("PREDICT_MONITOR_OUTBOX_INTERVAL_SECONDS", 10)
)
PREDICT_MONITOR_OUTBOX_BATCH_SIZE = max(
    1, _env_int("PREDICT_MONITOR_OUTBOX_BATCH_SIZE", 50)
)
PREDICT_MONITOR_OUTBOX_MAX_ATTEMPTS = max(
    1, _env_int("PREDICT_MONITOR_OUTBOX_MAX_ATTEMPTS", 5)
)

PREDICTION_CALIBRATION_ENABLED = _env_bool("PREDICTION_CALIBRATION_ENABLED", True)
PREDICTION_CALIBRATION_K = _env_float("PREDICTION_CALIBRATION_K", 0.02041)
