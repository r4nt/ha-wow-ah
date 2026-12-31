-- One-time role & TimescaleDB setup for your Home Assistant PostgreSQL server
-- (e.g., Expaso TimescaleDB Add-on at host '77b2833f-timescaledb').
--
-- RECOMMENDED SETUP (enables 5x-15x TimescaleDB columnar compression, instant chunk-drop
-- retention, and exact daily evidence continuous aggregates automatically on first boot!):
--
-- Step 1: Connect as the 'postgres' superuser to the 'postgres' database and run:
--
--   CREATE ROLE ha_wow_ah_ingestor LOGIN CREATEDB PASSWORD 'change_me_ingestor';
--   CREATE ROLE ha_wow_ah_agent_api LOGIN PASSWORD 'change_me_agent';
--   CREATE DATABASE wow_ah OWNER ha_wow_ah_ingestor;
--
-- Step 2: Connect as the 'postgres' superuser to the newly created 'wow_ah' database and run:
--
--   CREATE EXTENSION IF NOT EXISTS timescaledb;
--   REVOKE ALL ON DATABASE wow_ah FROM PUBLIC;
--   REVOKE ALL ON SCHEMA public FROM PUBLIC;
--   GRANT CONNECT ON DATABASE wow_ah TO ha_wow_ah_ingestor, ha_wow_ah_agent_api;
--
-- (Note: Even if you skip Step 2 and let ha-wow-ah auto-create 'wow_ah' on plain PostgreSQL,
-- everything works identically; running `CREATE EXTENSION timescaledb;` later and restarting
-- the add-on automatically upgrades the 3 time-series tables to compressed hypertables!)

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ha_wow_ah_ingestor') THEN
        CREATE ROLE ha_wow_ah_ingestor LOGIN CREATEDB PASSWORD 'change_me_ingestor';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ha_wow_ah_agent_api') THEN
        CREATE ROLE ha_wow_ah_agent_api LOGIN PASSWORD 'change_me_agent';
    END IF;
END
$$;

-- If connected directly to 'wow_ah' as superuser, enable TimescaleDB & lockdown PUBLIC:
DO $$
BEGIN
    IF current_database() = 'wow_ah' THEN
        CREATE EXTENSION IF NOT EXISTS timescaledb;
        REVOKE ALL ON DATABASE wow_ah FROM PUBLIC;
        REVOKE ALL ON SCHEMA public FROM PUBLIC;
        CREATE SCHEMA IF NOT EXISTS wow_ah AUTHORIZATION ha_wow_ah_ingestor;
        GRANT CONNECT ON DATABASE wow_ah TO ha_wow_ah_ingestor, ha_wow_ah_agent_api;
        GRANT ALL PRIVILEGES ON SCHEMA wow_ah TO ha_wow_ah_ingestor;
        GRANT USAGE ON SCHEMA wow_ah TO ha_wow_ah_agent_api;
    END IF;
END
$$;

-- Optional extra hardening after first boot:
--   ALTER ROLE ha_wow_ah_ingestor NOCREATEDB;
