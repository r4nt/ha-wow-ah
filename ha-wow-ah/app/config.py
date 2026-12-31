"""Configuration loader supporting HA /data/options.json and env overrides."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote


def _read_options_json(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "options.json"
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _env_or_opt(
    options: dict[str, Any],
    opt_key: str,
    env_key: str,
    default: Any,
) -> Any:
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val != "":
        return env_val
    if opt_key in options and options[opt_key] is not None and options[opt_key] != "":
        return options[opt_key]
    return default


def _as_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_host: str
    db_port: int
    db_name: str
    db_ingestor_user: str
    db_ingestor_password: str
    db_agent_user: str
    db_agent_password: str
    blizzard_region: str
    blizzard_locale: str
    sync_commodities_enabled: bool
    sync_connected_realms_enabled: bool
    poll_interval_minutes: int
    realm_sync_concurrency: int
    metadata_refresh_hours: int
    retention_days_hourly: int
    retention_days_proven_sales: int
    ingress_host: str
    ingress_port: int
    agent_host: str
    agent_port: int
    log_level: str
    dev_mode: bool
    supervisor_token: str

    @property
    def vault_dir(self) -> Path:
        return self.data_dir / "vault"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "snapshot_state"

    @property
    def ingestor_dsn(self) -> str:
        return self._build_dsn(self.db_ingestor_user, self.db_ingestor_password, self.db_name)

    @property
    def ingestor_maintenance_dsn(self) -> str:
        return self._build_dsn(self.db_ingestor_user, self.db_ingestor_password, "postgres")

    @property
    def agent_dsn(self) -> str:
        return self._build_dsn(self.db_agent_user, self.db_agent_password, self.db_name)

    def _build_dsn(self, user: str, password: str, dbname: str) -> str:
        u = quote(user, safe="")
        p = quote(password, safe="")
        d = quote(dbname, safe="")
        if self.db_host.startswith("/"):
            sock = quote(self.db_host, safe="/")
            return f"postgresql://{u}:{p}@/{d}?host={sock}&port={self.db_port}"
        return f"postgresql://{u}:{p}@{self.db_host}:{self.db_port}/{d}"


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("HA_WOW_AH_DATA_DIR", "/data"))
    opts = _read_options_json(data_dir)
    return Settings(
        data_dir=data_dir,
        db_host=str(_env_or_opt(opts, "db_host", "HA_WOW_AH_DB_HOST", "77b2833f-timescaledb")),
        db_port=int(_env_or_opt(opts, "db_port", "HA_WOW_AH_DB_PORT", 5432)),
        db_name=str(_env_or_opt(opts, "db_name", "HA_WOW_AH_DB_NAME", "wow_ah")),
        db_ingestor_user=str(
            _env_or_opt(
                opts, "db_ingestor_user", "HA_WOW_AH_DB_INGESTOR_USER", "ha_wow_ah_ingestor"
            )
        ),
        db_ingestor_password=str(
            _env_or_opt(opts, "db_ingestor_password", "HA_WOW_AH_DB_INGESTOR_PASSWORD", "")
        ),
        db_agent_user=str(
            _env_or_opt(opts, "db_agent_user", "HA_WOW_AH_DB_AGENT_USER", "ha_wow_ah_agent_api")
        ),
        db_agent_password=str(
            _env_or_opt(opts, "db_agent_password", "HA_WOW_AH_DB_AGENT_PASSWORD", "")
        ),
        blizzard_region=str(
            _env_or_opt(opts, "blizzard_region", "HA_WOW_AH_BLIZZARD_REGION", "eu")
        ).lower(),
        blizzard_locale=str(
            _env_or_opt(opts, "blizzard_locale", "HA_WOW_AH_BLIZZARD_LOCALE", "en_GB")
        ),
        sync_commodities_enabled=_as_bool(
            _env_or_opt(opts, "sync_commodities_enabled", "HA_WOW_AH_SYNC_COMMODITIES", True)
        ),
        sync_connected_realms_enabled=_as_bool(
            _env_or_opt(opts, "sync_connected_realms_enabled", "HA_WOW_AH_SYNC_REALMS", True)
        ),
        poll_interval_minutes=int(
            _env_or_opt(opts, "poll_interval_minutes", "HA_WOW_AH_POLL_INTERVAL_MINUTES", 15)
        ),
        realm_sync_concurrency=int(
            _env_or_opt(opts, "realm_sync_concurrency", "HA_WOW_AH_REALM_CONCURRENCY", 6)
        ),
        metadata_refresh_hours=int(
            _env_or_opt(opts, "metadata_refresh_hours", "HA_WOW_AH_METADATA_REFRESH_HOURS", 24)
        ),
        retention_days_hourly=int(
            _env_or_opt(opts, "retention_days_hourly", "HA_WOW_AH_RETENTION_DAYS_HOURLY", 90)
        ),
        retention_days_proven_sales=int(
            _env_or_opt(
                opts, "retention_days_proven_sales", "HA_WOW_AH_RETENTION_DAYS_PROVEN_SALES", 90
            )
        ),
        ingress_host=str(os.environ.get("HA_WOW_AH_INGRESS_HOST", "0.0.0.0")),  # noqa: S104
        ingress_port=int(os.environ.get("HA_WOW_AH_INGRESS_PORT", "8109")),
        agent_host=str(os.environ.get("HA_WOW_AH_AGENT_HOST", "0.0.0.0")),  # noqa: S104
        agent_port=int(os.environ.get("HA_WOW_AH_AGENT_PORT", "8180")),
        log_level=str(_env_or_opt(opts, "log_level", "HA_WOW_AH_LOG_LEVEL", "info")),
        dev_mode=_as_bool(os.environ.get("HA_WOW_AH_DEV_MODE", "false")),
        supervisor_token=str(os.environ.get("SUPERVISOR_TOKEN", "")),
    )
