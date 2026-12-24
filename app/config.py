from pathlib import Path
from typing import List, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


# `.env` lives next to run.py, wherever the server is started from.
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    """All runtime configuration. Override any value in a `.env` file next to run.py."""

    # --- Storage -----------------------------------------------------------
    DATA_STORE_PATH: str = "data/data_store.json"
    DATABASE_PATH: str = "data/app_database.db"
    TICK_INTERVAL_SEC: float = 0.2

    # --- Server ------------------------------------------------------------
    # The kiosk UI runs on the same device, so only listen locally by default.
    # Set HOST=0.0.0.0 in .env to reach the API from another machine.
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    RELOAD: bool = False
    # Browser origins allowed to call the API (the Flutter desktop app needs none).
    CORS_ORIGINS: List[str] = []
    # Serve the interactive API docs at /docs (development only).
    ENABLE_DOCS: bool = False
    LOG_LEVEL: str = "INFO"

    # --- Security ----------------------------------------------------------
    # Leave empty to have a random key generated once and kept in data/.secret_key
    SECRET_KEY: str = ""
    BCRYPT_ROUNDS: int = 12
    MIN_PASSWORD_LENGTH: int = 8
    DEFAULT_SESSION_TIMEOUT_SEC: int = 3600
    MIN_SESSION_TIMEOUT_SEC: int = 60
    MAX_SESSION_TIMEOUT_SEC: int = 86400
    LOGIN_MAX_FAILED_ATTEMPTS: int = 5
    LOGIN_LOCKOUT_SEC: int = 300
    DB_POOL_SIZE: int = 5
    # A user with a temporary or expired password may only change it; every other
    # request is refused with 403 "PASSWORD_CHANGE_REQUIRED" until they do.
    ENFORCE_PASSWORD_CHANGE: bool = True
    # Changes to users, roles, sensors, alert limits and calibration buffers need a reason
    # (10-500 characters) sent in the `X-Change-Reason` header (or a `reason` field).
    REQUIRE_CHANGE_REASONS: bool = True
    # A new installation has no accounts: the first administrator is created on the
    # first-run screen (POST /api/auth/setup). False seeds `admin` with a factory
    # password that must be changed at first login.
    FIRST_RUN_SETUP: bool = True

    # Shared with the Support recovery panel (32+ characters). Empty turns the "Forgot
    # password?" recovery of administrators off. Set it with tools/set_recovery_secret.py.
    RECOVERY_SHARED_SECRET: str = ""

    # --- Sensors -----------------------------------------------------------
    # The pH sensors this instrument has, in display order.
    SENSOR_IDS: List[str] = ["PH-001", "PH-002", "PH-003", "PH-004"]
    # Wiring used when a sensor row is first created: "<i2c address>:<ADS1115 channel>".
    # Existing rows keep whatever is stored in the `sensors` table.
    SENSOR_DEFAULT_WIRING: List[str] = ["0x48:0", "0x48:1", "0x48:2", "0x48:3"]
    # ADS1115 channel of the LM35 fallback thermometer, or -1 if none is fitted.
    # It is ignored automatically when a pH sensor is wired to the same input.
    LM35_ADC_ADDRESS: str = "0x48"
    LM35_ADC_CHANNEL: int = 3

    # --- Calibration -------------------------------------------------------
    # Ideal electrode slope after the amplifier, in mV per pH unit (100 % slope).
    IDEAL_SLOPE_MV_PER_PH: float = 234.0
    # Amplifier output expected at pH 7. Leave unset to report no offset.
    PH7_IDEAL_MV: Optional[float] = None
    # Largest spread (mV) of recent samples for a reading to count as stable.
    CAPTURE_STABILITY_MV: float = 3.0

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
