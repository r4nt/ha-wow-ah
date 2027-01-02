# ha-wow-ah

A **Home Assistant App (Add-on)** that continuously downloads **World of Warcraft Retail EU** Auction House snapshots (region-wide commodities + all EU connected realms), diffs them in-flight to isolate **manipulation-resistant sale signals**, stores compact statistical time-series in your existing Home Assistant **PostgreSQL / TimescaleDB** server (`wow_ah` database), and computes **range-valued casual gold-making opportunities** across an Ingress Web UI (`:8109`) and a read-only Agent REST + MCP API (`:8180`).

---

## Anti-Manipulation & Statistical Philosophy

Most WoW AH tools compress prices into single-point averages (`DBMarket`) that are trivially spoofed by posting one 10M gold listing or running cancel-scan loops. `ha-wow-ah` enforces two hard rules:

1. **Every number is a range with uncertainty, never a bare point:**
   - Full quantile distributions: `min`, `p10`, `p25`, `p50 (median)`, `p75`, `p90`, `max`, `IQR`, `MAD`, and `10% trimmed mean`.
   - **Distribution-free 95% confidence interval for the median** (exact binomial order-statistics for `n <= 20`, normal approximation above) so small sample sizes automatically display wide, honest intervals.
   - **Depth-weighted acquisition costs** (`cost_buy_10`, `cost_buy_100`, `cost_buy_1000`) and **top-of-book Herfindahl concentration (HHI)** so 1-unit bait listings or single-seller walls cannot fake profits.
   - Explicit machine-readable `manipulation_flags` (`low_sample_size`, `no_proven_sales`, `thin_depth`, `high_spread`, `possible_reset_spike`, `high_concentration`, `cancel_repost_heavy`, `sparse_realm_coverage`, `high_deposit_risk`, `wide_confidence_interval`).

2. **Strict Sale Evidence Hierarchy (never conflated):**
   - **`HARD FLOOR`**: Guaranteed mathematical profit (AH buyout < NPC vendor `sell_price_copper`, or deterministic vendor-craft shuffle). Zero market risk, 0% AH fee.
   - **`T1 PROVEN` (`tier1_proven_partial`)**: **100% proven real sale** on EU commodities. Detected when the exact same `auction_id` persists across consecutive hourly snapshots with `0 < curr_qty < prev_qty`. Because WoW does not allow partial auction cancellations, this quantity delta is guaranteed sold at `unit_price`.
   - **`T2 CLEARING` (`tier2_clearing_implied`)**: Non-expired (`LONG`/`VERY_LONG`) commodity listing that vanished strictly below an item's `T1 PROVEN` partial-fill price in the same hour (strict cheapest-first buying rule). Tracked separately for transparency.
   - **`T3 INFERRED` (`tier3_inferred_disappearance`)**: Non-expired (`LONG`/`VERY_LONG`) disappearance after greedy 1-to-1 cancel-repost filtering. Used for non-stackable connected-realm items (mounts, pets, BoEs, recipes) where partial-stack proof cannot exist — confidence is strictly capped and displayed with a 95% Wilson CI and cancel-repost ratio.
   - **`T4 EXPIRED`**: `SHORT`/`MEDIUM` vanishings are strictly excluded from all sale estimates.

---

## Casual Gold-Making Strategies

1. **Hard Floors & Deterministic Shuffles** — Below-vendor AH buys (0% risk) + configurable deterministic shuffle rules.
2. **Concentration Gold-per-Point** — 2-minute sessions every ~4 days converting reagents + Concentration into Rank 3 outputs priced strictly via `T1 PROVEN` sales.
3. **Commodity Cycles & Dip-Buying** — EU Wednesday reset + Wed/Thu/Sun raid-night cycles and dip buys using depth-weighted buy costs vs. `T1 PROVEN` sale distributions (with daily proven volume `p25–p50–p75` so casual batches sell without cancel-scanning).
4. **Crafting Profit Ranges** — Recipe profit ranges with conservative 0% Resourcefulness/Multicraft baseline (adjustable in UI/API).
5. **Cross-Realm EU Warband Bank Arbitrage** — Anchored to EU-wide `p25 / p50 / p75` across `>= 10` EU connected realms (rejects dead-realm spoofing), clearly labeled `T3 INFERRED`, with 48h deposit & cancel-repost checks.

---

## Home Assistant OS Setup

1. **Create only the two least-privilege PostgreSQL roles** on your HA TimescaleDB/PostgreSQL server (see [docs/timescaledb-setup.sql](docs/timescaledb-setup.sql)). Paste this block in your PostgreSQL console (`psql` or pgAdmin) as `postgres` — it generates strong 64-char CSPRNG passwords using built-in `gen_random_uuid()` and returns a 2-row table ready to copy-paste back into Home Assistant:
   ```sql
   CREATE TEMP TABLE IF NOT EXISTS _ha_wow_ah_setup (config_key text, value text);
   TRUNCATE _ha_wow_ah_setup;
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
       INSERT INTO _ha_wow_ah_setup VALUES
           ('db_ingestor_password', ing_pw),
           ('db_agent_password', agt_pw);
       RAISE NOTICE 'db_ingestor_password: %', ing_pw;
       RAISE NOTICE 'db_agent_password:    %', agt_pw;
   END $$;
   SELECT config_key, value FROM _ha_wow_ah_setup;
   ```
   On first boot, `ha-wow-ah` automatically creates the `wow_ah` database, locks down `PUBLIC` access, applies SQL migrations, upgrades the 4 time-series tables to **7-day TimescaleDB hypertables** with **3-day columnar compression** (`segmentby = item_id`), configures native chunk-drop retention, creates `cagg_commodity_daily_evidence` (when `timescaledb` is enabled in `wow_ah`, falling back cleanly to a plain PostgreSQL view otherwise), and grants strictly read-only `SELECT` privileges to `ha_wow_ah_agent_api`.
2. **Install the App** in Home Assistant using this repository (`repository.yaml`), enter your DB host/passwords in Add-on Configuration, and start the app.
3. **Connect Battle.net EU API** in the **Setup & Sync** tab of the Ingress UI (Client ID & Secret from `develop.battle.net`, stored Fernet-encrypted in `/data/vault`).
4. **Install the WoW Companion Addon & Auto-Sync on Your Gaming PC:**
   - Generate a dedicated write-only `COMPANION_UPLOAD_TOKEN` (`haw_sync_...`) on the **Characters & KP** tab.
   - Follow [docs/gaming-pc-agent-setup.md](docs/gaming-pc-agent-setup.md) (or simply point an AI agent on your gaming PC at this repo — see [AGENTS.md](AGENTS.md)) to install `HaWowAhCompanion` and register `scripts/sync_savedvars.py --watch` as a background service.

---

## Local Development & Testing (No HA or Docker Required)

`scripts/dev_local.py` starts an embedded PostgreSQL instance (`pgserver`) under gitignored `data/local_dev/`, runs migrations, and launches both servers:

```bash
# Seed 14-day realistic Retail EU demo data (all 4 strategies + manipulated/spoofed test cases):
.venv/bin/python scripts/dev_local.py --seed-demo

# Or start empty to connect live Battle.net EU credentials:
.venv/bin/python scripts/dev_local.py
```

- Ingress UI: `http://127.0.0.1:8109/`
- Agent REST Docs: `http://127.0.0.1:8180/api/v1/docs`
- Agent MCP Endpoint: `http://127.0.0.1:8180/mcp`

### Verification Suite

```bash
.venv/bin/ruff format --check ha-wow-ah tests scripts
.venv/bin/ruff check ha-wow-ah tests scripts
.venv/bin/mypy ha-wow-ah/app
.venv/bin/pytest -v
```

---

## Privacy & Blizzard ToS

- Strictly **read-only** Battle.net Game Data API ingestion and **advisory** analytics — zero in-game automation.
- Battle.net credentials and `AGENT_TOKEN` hashes live strictly in `/data/vault` (Fernet-encrypted, `0600`) and never enter PostgreSQL or Git.

## License

MIT — see [LICENSE](./LICENSE).
