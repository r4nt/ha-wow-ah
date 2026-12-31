"""Unit tests verifying TimescaleDB hypertable, compression, retention, and CAGG DDL flow."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from psycopg import sql

from app.config import Settings
from app.db.migrate import _configure_timescaledb_or_fallback


class _FakeResult:
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self._row = row

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row


class _FakeConn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, query: Any, params: Any = None) -> _FakeResult:
        text = query.as_string(None) if isinstance(query, sql.Composable) else str(query)
        self.executed.append((text, params))
        if "pg_extension" in text:
            return _FakeResult((1,))
        if "timescaledb_information.continuous_aggregates" in text:
            return _FakeResult(None)
        return _FakeResult(None)


def _dummy_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        db_host="localhost",
        db_port=5432,
        db_name="wow_ah",
        db_ingestor_user="ha_wow_ah_ingestor",
        db_ingestor_password="pw",
        db_agent_user="ha_wow_ah_agent_api",
        db_agent_password="pw2",
        blizzard_region="eu",
        blizzard_locale="en_GB",
        sync_commodities_enabled=True,
        sync_connected_realms_enabled=True,
        poll_interval_minutes=15,
        realm_sync_concurrency=6,
        metadata_refresh_hours=24,
        retention_days_hourly=90,
        retention_days_proven_sales=120,
        ingress_host="127.0.0.1",
        ingress_port=8109,
        agent_host="127.0.0.1",
        agent_port=8180,
        log_level="info",
        dev_mode=True,
        supervisor_token="",
    )


def test_timescaledb_bootstrap_configures_hypertables_compression_retention_and_cagg(
    tmp_path: Path,
) -> None:
    fake = _FakeConn()
    with patch("app.db.migrate._connect_with_retry", return_value=fake):
        enabled = _configure_timescaledb_or_fallback(_dummy_settings(tmp_path))

    assert enabled is True
    sql_log = "\n".join(q for q, _ in fake.executed)
    assert sql_log.count("create_hypertable") == 4
    assert sql_log.count("timescaledb.compress,") == 4
    assert sql_log.count("timescaledb.compress_segmentby") == 4
    assert sql_log.count("add_compression_policy") == 4
    assert sql_log.count("add_retention_policy") == 4
    assert "CREATE MATERIALIZED VIEW wow_ah.cagg_commodity_daily_evidence" in sql_log
    assert "WITH (timescaledb.continuous)" in sql_log
    assert "add_continuous_aggregate_policy" in sql_log
    assert "CREATE OR REPLACE VIEW wow_ah.v_commodity_daily_evidence" in sql_log

    # Check configured retention days passed cleanly for hourly (90) vs proven_sales (120)
    retention_calls = [p for q, p in fake.executed if "add_retention_policy" in q]
    assert ("wow_ah.commodity_hourly_stats", 90) in retention_calls
    assert ("wow_ah.commodity_proven_sales", 120) in retention_calls
    assert ("wow_ah.realm_item_eu_hourly", 90) in retention_calls
    assert ("wow_ah.realm_disappearances", 120) in retention_calls
