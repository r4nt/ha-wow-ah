"""Pure-psycopg forward-only SQL migration runner with auto-DB creation & TimescaleDB features."""

from __future__ import annotations

import hashlib
import logging
import sys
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


class DatabaseSetupError(RuntimeError):
    """Raised when PostgreSQL configuration/roles/database need one-time operator setup."""


def _is_missing_database_error(exc: psycopg.OperationalError) -> bool:
    msg = str(exc).lower()
    return "does not exist" in msg and "database" in msg


def _is_auth_or_role_error(exc: psycopg.OperationalError) -> bool:
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "password authentication failed",
            "no password supplied",
            "fe_sendauth",
            "pg_hba.conf",
            "role ",
        )
    ) and ("does not exist" in msg or "password" in msg or "fe_sendauth" in msg or "pg_hba" in msg)


def format_postgres_setup_guide(cfg: Settings, reason: str) -> str:
    """Return a copy-paste setup guide for Home Assistant add-on logs (never leaks passwords)."""
    bar = "=" * 78
    ing = cfg.db_ingestor_user.replace("'", "''")
    agt = cfg.db_agent_user.replace("'", "''")
    lines = [
        "",
        bar,
        "ha-wow-ah PostgreSQL Setup Required",
        bar,
        f"Problem: {reason}",
        "",
        f"Target:  {cfg.db_host}:{cfg.db_port} / database '{cfg.db_name}'",
        f"Roles:   ingestor='{cfg.db_ingestor_user}', read-only agent='{cfg.db_agent_user}'",
        "",
        "You ONLY need to create the two PostgreSQL roles — ha-wow-ah automatically",
        f"creates database '{cfg.db_name}', schema, tables, indexes, & read-only grants.",
        "",
        "1) Paste this into your PostgreSQL console (psql or pgAdmin as 'postgres').",
        "   It generates strong 64-char passwords, creates/updates both roles, and prints",
        "   a 2-row results table ready to copy-paste back into Home Assistant:",
        "",
        "--- COPY SQL BELOW ---",
        "CREATE TEMP TABLE IF NOT EXISTS _ha_wow_ah_setup (config_key text, value text);",
        "TRUNCATE _ha_wow_ah_setup;",
        "DO $$",
        "DECLARE",
        "    ing_pw TEXT := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');",
        "    agt_pw TEXT := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');",
        "BEGIN",
        f"    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ing}') THEN",  # noqa: S608
        f"        EXECUTE format('CREATE ROLE %I LOGIN CREATEDB PASSWORD %L', '{ing}', ing_pw);",
        "    ELSE",
        f"        EXECUTE format('ALTER ROLE %I LOGIN CREATEDB PASSWORD %L', '{ing}', ing_pw);",
        "    END IF;",
        f"    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{agt}') THEN",  # noqa: S608
        f"        EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L', '{agt}', agt_pw);",
        "    ELSE",
        f"        EXECUTE format('ALTER ROLE %I LOGIN PASSWORD %L', '{agt}', agt_pw);",
        "    END IF;",
        "    INSERT INTO _ha_wow_ah_setup VALUES",
        "        ('db_ingestor_password', ing_pw),",
        "        ('db_agent_password', agt_pw);",
        "    RAISE NOTICE 'db_ingestor_password: %', ing_pw;",
        "    RAISE NOTICE 'db_agent_password:    %', agt_pw;",
        "END $$;",
        "SELECT config_key, value FROM _ha_wow_ah_setup;",
        "--- END SQL ---",
        "",
        "2) Paste those two values into Home Assistant -> ha-wow-ah -> Configuration:",
        f"   - db_host:              {cfg.db_host}",
        "   - db_ingestor_password: <value from row 1>",
        "   - db_agent_password:    <value from row 2>",
        "   Save and start ha-wow-ah — everything else is fully automated!",
        "",
        "(Optional: to enable 5x-15x TimescaleDB compression after first boot, add",
        f" '{cfg.db_name}' to your TimescaleDB add-on's 'timescaledb_databases' option,",
        f" or run `CREATE EXTENSION IF NOT EXISTS timescaledb;` once in '{cfg.db_name}'",
        " as 'postgres' and restart ha-wow-ah.)",
        bar,
        "",
    ]
    return "\n".join(lines)


def _validate_db_config(cfg: Settings) -> None:
    """Fail fast before connecting if required TCP database settings are blank."""
    if cfg.db_host.startswith("/"):
        # Local Unix socket (embedded pgserver dev/test mode)
        return
    missing: list[str] = []
    if not cfg.db_host.strip():
        missing.append("db_host")
    if not cfg.db_ingestor_password.strip():
        missing.append("db_ingestor_password")
    if not cfg.db_agent_password.strip():
        missing.append("db_agent_password")
    if missing:
        raise DatabaseSetupError(
            format_postgres_setup_guide(
                cfg,
                f"Missing required add-on configuration field(s): {', '.join(missing)}.",
            )
        )


def _connect_with_retry(
    dsn: str, *, max_wait_sec: float = 60.0, autocommit: bool = False
) -> psycopg.Connection:
    deadline = time.monotonic() + max(0.0, max_wait_sec)
    delay = 0.5
    while True:
        try:
            return psycopg.connect(dsn, autocommit=autocommit)
        except psycopg.OperationalError as exc:
            if _is_missing_database_error(exc) or _is_auth_or_role_error(exc):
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
    try:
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
            except pg_errors.InsufficientPrivilege as exc:
                raise DatabaseSetupError(
                    format_postgres_setup_guide(
                        cfg,
                        f"Database '{cfg.db_name}' does not exist and role "
                        f"'{cfg.db_ingestor_user}' lacks CREATEDB privilege ({exc}).",
                    )
                ) from exc
    except psycopg.OperationalError as exc:
        raise DatabaseSetupError(
            format_postgres_setup_guide(
                cfg,
                f"Could not connect to maintenance database 'postgres' to create "
                f"'{cfg.db_name}': {exc}",
            )
        ) from exc


def _connect_or_bootstrap(
    cfg: Settings, *, max_wait_sec: float = 60.0, autocommit: bool = False
) -> psycopg.Connection:
    try:
        return _connect_with_retry(
            cfg.ingestor_dsn, max_wait_sec=max_wait_sec, autocommit=autocommit
        )
    except psycopg.OperationalError as exc:
        if _is_missing_database_error(exc):
            _ensure_database_exists(cfg, max_wait_sec=max_wait_sec)
            try:
                return _connect_with_retry(
                    cfg.ingestor_dsn, max_wait_sec=max_wait_sec, autocommit=autocommit
                )
            except psycopg.OperationalError as retry_exc:
                raise DatabaseSetupError(
                    format_postgres_setup_guide(
                        cfg,
                        f"Created database '{cfg.db_name}' but failed to connect as "
                        f"'{cfg.db_ingestor_user}': {retry_exc}",
                    )
                ) from retry_exc
        if _is_auth_or_role_error(exc):
            raise DatabaseSetupError(
                format_postgres_setup_guide(
                    cfg,
                    f"PostgreSQL authentication/role error for '{cfg.db_ingestor_user}': {exc}",
                )
            ) from exc
        raise DatabaseSetupError(
            format_postgres_setup_guide(
                cfg,
                f"Could not reach PostgreSQL at {cfg.db_host}:{cfg.db_port} "
                f"(is your PostgreSQL/TimescaleDB add-on running and is db_host correct?): {exc}",
            )
        ) from exc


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
            try:
                conn.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
                ext = conn.execute(
                    "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'"
                ).fetchone()
            except (
                pg_errors.InsufficientPrivilege,
                pg_errors.UndefinedFile,
                pg_errors.FeatureNotSupported,
            ):
                ext = None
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
        raise DatabaseSetupError(
            format_postgres_setup_guide(
                cfg,
                f"Read-only agent PostgreSQL role '{cfg.db_agent_user}' does not exist.",
            )
        )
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


def _verify_agent_connection(cfg: Settings) -> None:
    """Confirm the read-only agent DB role can authenticate before starting the web servers."""
    try:
        with psycopg.connect(cfg.agent_dsn, autocommit=True) as conn:
            conn.execute("SELECT 1")
    except psycopg.OperationalError as exc:
        raise DatabaseSetupError(
            format_postgres_setup_guide(
                cfg,
                f"Read-only agent role '{cfg.db_agent_user}' failed to authenticate: {exc}",
            )
        ) from exc


def run_migrations(
    settings: Settings | None = None,
    *,
    max_wait_sec: float = 60.0,
) -> list[str]:
    cfg = settings or load_settings()
    _validate_db_config(cfg)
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

    _verify_agent_connection(cfg)

    return applied_now


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        run_migrations()
    except DatabaseSetupError as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(1)
