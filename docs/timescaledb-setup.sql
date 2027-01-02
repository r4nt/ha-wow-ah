-- One-time PostgreSQL role setup for Home Assistant (e.g., Expaso TimescaleDB Add-on).
--
-- You ONLY need to create the two least-privilege roles. On first boot, ha-wow-ah
-- automatically creates the 'wow_ah' database, locks down PUBLIC, creates the 'wow_ah'
-- schema, applies all SQL migrations, grants strictly read-only SELECT access to
-- 'ha_wow_ah_agent_api', and configures TimescaleDB hypertables/compression if enabled.
--
-- Step 1: Connect as superuser 'postgres' and run this block. It generates two 64-char
-- CSPRNG passwords using built-in PostgreSQL 13+ gen_random_uuid() (no extensions needed)
-- and prints them as NOTICE lines to paste into ha-wow-ah's Home Assistant Configuration:

DO $$
DECLARE
    ing_pw TEXT := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
    agt_pw TEXT := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ha_wow_ah_ingestor') THEN
        EXECUTE format('CREATE ROLE %I LOGIN CREATEDB PASSWORD %L', 'ha_wow_ah_ingestor', ing_pw);
    ELSE
        EXECUTE format('ALTER ROLE %I LOGIN CREATEDB PASSWORD %L', 'ha_wow_ah_ingestor', ing_pw);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ha_wow_ah_agent_api') THEN
        EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L', 'ha_wow_ah_agent_api', agt_pw);
    ELSE
        EXECUTE format('ALTER ROLE %I LOGIN PASSWORD %L', 'ha_wow_ah_agent_api', agt_pw);
    END IF;
    RAISE NOTICE 'Paste into HA ha-wow-ah Configuration:';
    RAISE NOTICE '  db_ingestor_password: %', ing_pw;
    RAISE NOTICE '  db_agent_password:    %', agt_pw;
END $$;

-- Optional (recommended for 5x-15x TimescaleDB columnar compression & daily CAGG):
-- After first boot creates 'wow_ah', either add 'wow_ah' to the Expaso TimescaleDB add-on's
-- 'timescaledb_databases' list, OR connect to 'wow_ah' as 'postgres' and run once:
--
--   CREATE EXTENSION IF NOT EXISTS timescaledb;
--
-- Then restart ha-wow-ah to automatically upgrade the 4 time-series tables to hypertables.
--
-- Optional extra hardening after first boot:
--   ALTER ROLE ha_wow_ah_ingestor NOCREATEDB;
