"""Pure-psycopg forward-only SQL migration runner with auto-DB creation & TimescaleDB features."""

from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path

import psycopg
from psycopg import errors as pg_errors
from psycopg import sql

from app.config import Settings, load_settings

logger = logging.getLogger(__name__)
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_LOCK_KEY = 7731948201

_HYPERTABLE_SPECS: tuple[tuple[str, str, str, str], ...] = (
    # (qualified_table, chunk_interval, segmentby, retention_field)
    ("wow_ah.commodity_hourly_stats", "7 days", "item_id", "hourly"),
    ("wow_ah.commodity_proven_sales", "7 days", "item_id", "proven_sales"),
    ("wow_ah.realm_item_eu_hourly", "7 days", "item_id, variant_key", "hourly"),
    ("wow_ah.realm_disappearances", "7 days", "item_id, variant_key", "proven_sales"),
)


def _is_missing_database_error(exc: psycopg.OperationalError) -> bool:
    msg = str(exc).lower()
    return "does not exist" in msg and "database" in msg


def _connect_with_retry(
    dsn: str, *, max_wait_sec: float = 60.0, autocommit: bool = False
) -> psycopg.Connection:
    deadline = time.monotonic() + max(0.0, max_wait_sec)
    delay = 0.5
    while True:
        try:
            return psycopg.connect(dsn, autocommit=autocommit)
        except psycopg.OperationalError as exc:
            if _is_missing_database_error(exc):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            sleep_for = min(delay, remaining)
            logger.warning("Postgres not ready yet; retrying in %.1fs...", sleep_for)
            time.sleep(sleep_for)
            delay = min(delay * 2.0, 5.0)


def _ensure_database_exists(cfg: Settings, *, max_wait_sec: float = 60.0) -> bool:
    logger.info(
        "Database %r does not exist; attempting auto-creation as %r",
        cfg.db_name,
        cfg.db_ingestor_user,
    )
    with _connect_with_retry(
        cfg.ingestor_maintenance_dsn, max_wait_sec=max_wait_sec, autocommit=True
    ) as maint_conn:
        try:
            maint_conn.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(cfg.db_name),
                    sql.Identifier(cfg.db_ingestor_user),
                )
            )
            logger.info("Created PostgreSQL database %r", cfg.db_name)
            return True
        except pg_errors.DuplicateDatabase:
            return False


def _connect_or_bootstrap(
    cfg: Settings, *, max_wait_sec: float = 60.0, autocommit: bool = False
) -> psycopg.Connection:
    try:
        return _connect_with_retry(
            cfg.ingestor_dsn, max_wait_sec=max_wait_sec, autocommit=autocommit
        )
    except psycopg.OperationalError as exc:
        if not _is_missing_database_error(exc):
            raise
        _ensure_database_exists(cfg, max_wait_sec=max_wait_sec)
        return _connect_with_retry(
            cfg.ingestor_dsn, max_wait_sec=max_wait_sec, autocommit=autocommit
        )


def _ensure_db_grants_and_schema(conn: psycopg.Connection, cfg: Settings) -> None:
    owner_row = conn.execute(
        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()"
    ).fetchone()
    if owner_row and str(owner_row[0]) == cfg.db_ingestor_user:
        conn.execute(
            sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(cfg.db_name))
        )
        try:
            with conn.transaction():
                conn.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        except pg_errors.InsufficientPrivilege:
            logger.debug("Skipping REVOKE ON SCHEMA public")

        agent_exists = conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (cfg.db_agent_user,)
        ).fetchone()
        if agent_exists:
            conn.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(cfg.db_name),
                    sql.Identifier(cfg.db_agent_user),
                )
            )

    schema_exists = conn.execute(
        "SELECT 1 FROM information_schema.schemata WHERE schema_name = 'wow_ah'"
    ).fetchone()
    if not schema_exists:
        conn.execute("CREATE SCHEMA wow_ah")


def _configure_timescaledb_or_fallback(cfg: Settings, *, max_wait_sec: float = 60.0) -> bool:
    """Configure hypertables, 3-day compression, chunk retention, & daily continuous aggregate.

    Runs in autocommit mode because TimescaleDB continuous aggregates cannot be created inside
    an explicit transaction block. On plain PostgreSQL (without timescaledb), creates an
    equivalent standard SQL view wow_ah.v_commodity_daily_evidence.
    """
    with _connect_with_retry(cfg.ingestor_dsn, max_wait_sec=max_wait_sec, autocommit=True) as conn:
        ext = conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'").fetchone()
        if not ext:
            conn.execute(
                """
                CREATE OR REPLACE VIEW wow_ah.v_commodity_daily_evidence AS
                SELECT
                    date_trunc('day', bucket_at) AS day_bucket,
                    item_id,
                    COUNT(*)::INTEGER AS observed_hours,
                    SUM(t1_sales_count)::BIGINT AS t1_sales_count,
                    SUM(t1_units_sold)::BIGINT AS t1_units_sold,
                    SUM(t2_clearing_count)::BIGINT AS t2_clearing_count,
                    SUM(t2_units_cleared)::BIGINT AS t2_units_cleared,
                    SUM(t3_disappeared_count)::BIGINT AS t3_disappeared_count,
                    SUM(t3_disappeared_units)::BIGINT AS t3_disappeared_units,
                    SUM(cancel_repost_count)::BIGINT AS cancel_repost_count,
                    SUM(t4_short_expired_count)::BIGINT AS t4_short_expired_count,
                    AVG(hhi_concentration) AS avg_hhi_concentration
                FROM wow_ah.commodity_hourly_stats
                GROUP BY date_trunc('day', bucket_at), item_id
                """
            )
            return False

        logger.info("TimescaleDB extension detected — configuring hypertables, compression & CAGGs")
        for table_name, chunk_interval, segmentby, retention_kind in _HYPERTABLE_SPECS:
            retention_days = max(
                14,
                cfg.retention_days_hourly
                if retention_kind == "hourly"
                else cfg.retention_days_proven_sales,
            )
            try:
                conn.execute(
                    "SELECT create_hypertable(%s, 'bucket_at', "
                    "chunk_time_interval => %s::interval, if_not_exists => TRUE, "
                    "migrate_data => TRUE)",
                    (table_name, chunk_interval),
                )
            except Exception as exc:
                logger.warning("Hypertable setup skipped for %s: %s", table_name, exc)
                continue

            # Enable columnar compression segmented by item_id (5x-15x storage reduction)
            try:
                schema_part, tbl_part = table_name.split(".", 1)
                conn.execute(
                    sql.SQL(
                        "ALTER TABLE {}.{} SET ("
                        "timescaledb.compress, "
                        "timescaledb.compress_segmentby = {}, "
                        "timescaledb.compress_orderby = 'bucket_at DESC'"
                        ")"
                    ).format(
                        sql.Identifier(schema_part),
                        sql.Identifier(tbl_part),
                        sql.Literal(segmentby),
                    )
                )
                conn.execute(
                    "SELECT add_compression_policy(%s, INTERVAL '3 days', if_not_exists => TRUE)",
                    (table_name,),
                )
            except Exception as exc:
                logger.warning("Compression policy skipped for %s: %s", table_name, exc)

            # Sync native chunk-drop retention policy with configured retention_days
            try:
                conn.execute(
                    "SELECT remove_retention_policy(%s, if_exists => TRUE)",
                    (table_name,),
                )
                conn.execute(
                    "SELECT add_retention_policy(%s, make_interval(days => %s), "
                    "if_not_exists => TRUE)",
                    (table_name, retention_days),
                )
            except Exception as exc:
                logger.warning("Retention policy skipped for %s: %s", table_name, exc)

        # Exact daily proven-volume & evidence continuous aggregate (no quantile approximation!)
        try:
            cagg_exists = conn.execute(
                """
                SELECT 1
                FROM timescaledb_information.continuous_aggregates
                WHERE view_schema = 'wow_ah' AND view_name = 'cagg_commodity_daily_evidence'
                """
            ).fetchone()
            if not cagg_exists:
                conn.execute(
                    """
                    CREATE MATERIALIZED VIEW wow_ah.cagg_commodity_daily_evidence
                    WITH (timescaledb.continuous) AS
                    SELECT
                        time_bucket(INTERVAL '1 day', bucket_at) AS day_bucket,
                        item_id,
                        COUNT(*)::INTEGER AS observed_hours,
                        SUM(t1_sales_count)::BIGINT AS t1_sales_count,
                        SUM(t1_units_sold)::BIGINT AS t1_units_sold,
                        SUM(t2_clearing_count)::BIGINT AS t2_clearing_count,
                        SUM(t2_units_cleared)::BIGINT AS t2_units_cleared,
                        SUM(t3_disappeared_count)::BIGINT AS t3_disappeared_count,
                        SUM(t3_disappeared_units)::BIGINT AS t3_disappeared_units,
                        SUM(cancel_repost_count)::BIGINT AS cancel_repost_count,
                        SUM(t4_short_expired_count)::BIGINT AS t4_short_expired_count,
                        AVG(hhi_concentration) AS avg_hhi_concentration
                    FROM wow_ah.commodity_hourly_stats
                    GROUP BY time_bucket(INTERVAL '1 day', bucket_at), item_id
                    WITH NO DATA
                    """
                )
            conn.execute(
                """
                SELECT add_continuous_aggregate_policy(
                    'wow_ah.cagg_commodity_daily_evidence',
                    start_offset => INTERVAL '7 days',
                    end_offset => INTERVAL '1 hour',
                    schedule_interval => INTERVAL '1 hour',
                    if_not_exists => TRUE
                )
                """
            )
            conn.execute(
                """
                CREATE OR REPLACE VIEW wow_ah.v_commodity_daily_evidence AS
                SELECT * FROM wow_ah.cagg_commodity_daily_evidence
                """
            )
        except Exception as exc:
            logger.warning("Continuous aggregate setup skipped; using standard view: %s", exc)
            conn.execute(
                """
                CREATE OR REPLACE VIEW wow_ah.v_commodity_daily_evidence AS
                SELECT
                    date_trunc('day', bucket_at) AS day_bucket,
                    item_id,
                    COUNT(*)::INTEGER AS observed_hours,
                    SUM(t1_sales_count)::BIGINT AS t1_sales_count,
                    SUM(t1_units_sold)::BIGINT AS t1_units_sold,
                    SUM(t2_clearing_count)::BIGINT AS t2_clearing_count,
                    SUM(t2_units_cleared)::BIGINT AS t2_units_cleared,
                    SUM(t3_disappeared_count)::BIGINT AS t3_disappeared_count,
                    SUM(t3_disappeared_units)::BIGINT AS t3_disappeared_units,
                    SUM(cancel_repost_count)::BIGINT AS cancel_repost_count,
                    SUM(t4_short_expired_count)::BIGINT AS t4_short_expired_count,
                    AVG(hhi_concentration) AS avg_hhi_concentration
                FROM wow_ah.commodity_hourly_stats
                GROUP BY date_trunc('day', bucket_at), item_id
                """
            )
        return True


def _ensure_agent_grants(conn: psycopg.Connection, cfg: Settings) -> None:
    """Grant strictly read-only SELECT access to cfg.db_agent_user across wow_ah."""
    if cfg.db_agent_user == cfg.db_ingestor_user:
        raise RuntimeError("db_agent_user must differ from db_ingestor_user")
    role_flags = conn.execute(
        """
        SELECT rolsuper, rolbypassrls, rolcreaterole,
               pg_has_role(rolname, %s, 'MEMBER')
        FROM pg_roles
        WHERE rolname = %s
        """,
        (cfg.db_ingestor_user, cfg.db_agent_user),
    ).fetchone()
    if not role_flags:
        logger.warning("Agent DB role %r does not exist yet; skipping grants", cfg.db_agent_user)
        return
    if any(bool(flag) for flag in role_flags):
        raise RuntimeError(f"Refusing over-privileged agent DB role {cfg.db_agent_user!r}")

    role = sql.Identifier(cfg.db_agent_user)
    conn.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA wow_ah FROM {}").format(role))
    conn.execute(sql.SQL("REVOKE ALL ON SCHEMA wow_ah FROM {}").format(role))
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA wow_ah TO {}").format(role))
    conn.execute(
        sql.SQL(
            """
            GRANT SELECT ON
                wow_ah.connected_realms,
                wow_ah.items,
                wow_ah.recipes,
                wow_ah.recipe_reagents,
                wow_ah.shuffle_rules,
                wow_ah.snapshot_cursors,
                wow_ah.commodity_hourly_stats,
                wow_ah.commodity_proven_sales,
                wow_ah.commodity_latest,
                wow_ah.realm_item_current,
                wow_ah.realm_item_eu_hourly,
                wow_ah.realm_disappearances,
                wow_ah.characters,
                wow_ah.character_professions,
                wow_ah.character_recipes,
                wow_ah.character_spec_nodes,
                wow_ah.recipe_slot_reagents,
                wow_ah.v_commodity_14d_proven_summary,
                wow_ah.v_commodity_daily_evidence,
                wow_ah.v_realm_eu_latest_spread,
                wow_ah.v_probable_realm_sales
            TO {}
            """
        ).format(role)
    )
    has_cagg = conn.execute(
        """
        SELECT 1 FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'wow_ah' AND c.relname = 'cagg_commodity_daily_evidence'
        """
    ).fetchone()
    if has_cagg:
        conn.execute(
            sql.SQL("GRANT SELECT ON wow_ah.cagg_commodity_daily_evidence TO {}").format(role)
        )


def run_migrations(
    settings: Settings | None = None,
    *,
    max_wait_sec: float = 60.0,
) -> list[str]:
    cfg = settings or load_settings()
    sql_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    applied_now: list[str] = []

    with _connect_or_bootstrap(cfg, max_wait_sec=max_wait_sec) as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK_KEY,))
        _ensure_db_grants_and_schema(conn, cfg)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS wow_ah.schema_migrations (
                version TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        existing = {
            str(r[0]): str(r[1])
            for r in conn.execute("SELECT version, sha256 FROM wow_ah.schema_migrations").fetchall()
        }

        for sql_path in sql_files:
            version = sql_path.stem
            sql_text = sql_path.read_text(encoding="utf-8")
            digest = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()

            if version in existing:
                if existing[version] != digest:
                    raise RuntimeError(
                        f"Migration checksum drift detected for {version}: "
                        f"db={existing[version][:12]} != file={digest[:12]}"
                    )
                continue

            logger.info("Applying SQL migration %s", version)
            conn.execute(sql_text)
            conn.execute(
                "INSERT INTO wow_ah.schema_migrations (version, sha256) VALUES (%s, %s)",
                (version, digest),
            )
            applied_now.append(version)

    # Configure TimescaleDB hypertables/compression/retention/CAGG (or plain PG view fallback)
    _configure_timescaledb_or_fallback(cfg, max_wait_sec=max_wait_sec)

    # Reconcile strictly read-only agent grants across all tables, views, and CAGGs
    with (
        _connect_with_retry(cfg.ingestor_dsn, max_wait_sec=max_wait_sec) as conn,
        conn.transaction(),
    ):
        _ensure_agent_grants(conn, cfg)

    return applied_now


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_migrations()
