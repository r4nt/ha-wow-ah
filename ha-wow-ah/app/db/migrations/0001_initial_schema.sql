-- ha-wow-ah initial PostgreSQL schema (pure PostgreSQL 14+; TimescaleDB hypertables optional).

CREATE TABLE IF NOT EXISTS wow_ah.connected_realms (
    connected_realm_id INTEGER PRIMARY KEY,
    region TEXT NOT NULL DEFAULT 'eu',
    realm_names TEXT[] NOT NULL DEFAULT '{}',
    primary_name TEXT NOT NULL,
    locale TEXT NOT NULL DEFAULT '',
    population_type TEXT NOT NULL DEFAULT '',
    status_type TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS wow_ah.items (
    item_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    quality TEXT NOT NULL DEFAULT 'COMMON',
    item_class TEXT NOT NULL DEFAULT '',
    item_subclass TEXT NOT NULL DEFAULT '',
    inventory_type TEXT NOT NULL DEFAULT '',
    item_level INTEGER NOT NULL DEFAULT 0,
    sell_price_copper BIGINT NOT NULL DEFAULT 0,
    purchase_price_copper BIGINT NOT NULL DEFAULT 0,
    is_stackable BOOLEAN NOT NULL DEFAULT FALSE,
    is_commodity BOOLEAN NOT NULL DEFAULT FALSE,
    craft_tier SMALLINT,
    base_item_name TEXT,
    icon_url TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_items_name_lower ON wow_ah.items (lower(name));
CREATE INDEX IF NOT EXISTS idx_items_base_name ON wow_ah.items (base_item_name) WHERE base_item_name IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_items_sell_price ON wow_ah.items (sell_price_copper) WHERE sell_price_copper > 0;

CREATE TABLE IF NOT EXISTS wow_ah.recipes (
    recipe_id INTEGER PRIMARY KEY,
    profession_id INTEGER NOT NULL,
    profession_name TEXT NOT NULL,
    skill_tier_id INTEGER NOT NULL DEFAULT 0,
    skill_tier_name TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    crafted_item_id INTEGER,
    crafted_item_id_r1 INTEGER,
    crafted_item_id_r2 INTEGER,
    crafted_item_id_r3 INTEGER,
    crafted_qty_min DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    crafted_qty_max DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    concentration_cost INTEGER,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS wow_ah.recipe_reagents (
    recipe_id INTEGER NOT NULL REFERENCES wow_ah.recipes(recipe_id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    is_optional BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (recipe_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_recipe_reagents_item ON wow_ah.recipe_reagents (item_id);

CREATE TABLE IF NOT EXISTS wow_ah.shuffle_rules (
    slug TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    rule_type TEXT NOT NULL CHECK (rule_type IN ('vendor_craft', 'guaranteed_conversion')),
    input_item_id INTEGER NOT NULL,
    input_qty INTEGER NOT NULL CHECK (input_qty > 0),
    output_item_id INTEGER,
    output_qty DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    fixed_vendor_copper BIGINT,
    extra_copper_cost BIGINT NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS wow_ah.snapshot_cursors (
    scope_key TEXT PRIMARY KEY,
    last_modified TIMESTAMPTZ,
    last_modified_raw TEXT,
    last_polled_at TIMESTAMPTZ,
    last_ingested_at TIMESTAMPTZ,
    last_status TEXT NOT NULL DEFAULT 'never',
    auctions_seen INTEGER NOT NULL DEFAULT 0,
    t1_proven_sales INTEGER NOT NULL DEFAULT 0,
    t1_proven_units BIGINT NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS wow_ah.commodity_hourly_stats (
    bucket_at TIMESTAMPTZ NOT NULL,
    item_id INTEGER NOT NULL,
    listing_count INTEGER NOT NULL,
    total_qty BIGINT NOT NULL,
    min_copper BIGINT NOT NULL,
    p10_copper BIGINT NOT NULL,
    p25_copper BIGINT NOT NULL,
    p50_copper BIGINT NOT NULL,
    p75_copper BIGINT NOT NULL,
    p90_copper BIGINT NOT NULL,
    depth_5pct_qty BIGINT NOT NULL DEFAULT 0,
    depth_10pct_qty BIGINT NOT NULL DEFAULT 0,
    cost_buy_10_copper BIGINT,
    cost_buy_100_copper BIGINT,
    cost_buy_1000_copper BIGINT,
    hhi_concentration DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    has_prev_snapshot BOOLEAN NOT NULL DEFAULT FALSE,
    t1_sales_count INTEGER NOT NULL DEFAULT 0,
    t1_units_sold BIGINT NOT NULL DEFAULT 0,
    t1_min_copper BIGINT,
    t1_p50_copper BIGINT,
    t1_max_copper BIGINT,
    t2_clearing_count INTEGER NOT NULL DEFAULT 0,
    t2_units_cleared BIGINT NOT NULL DEFAULT 0,
    t2_p50_copper BIGINT,
    t3_disappeared_count INTEGER NOT NULL DEFAULT 0,
    t3_disappeared_units BIGINT NOT NULL DEFAULT 0,
    cancel_repost_count INTEGER NOT NULL DEFAULT 0,
    t4_short_expired_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_at, item_id)
);

CREATE INDEX IF NOT EXISTS idx_commodity_hourly_item_time
    ON wow_ah.commodity_hourly_stats (item_id, bucket_at DESC);

CREATE TABLE IF NOT EXISTS wow_ah.commodity_proven_sales (
    bucket_at TIMESTAMPTZ NOT NULL,
    item_id INTEGER NOT NULL,
    unit_price_copper BIGINT NOT NULL,
    trade_count INTEGER NOT NULL CHECK (trade_count > 0),
    units_sold BIGINT NOT NULL CHECK (units_sold > 0),
    PRIMARY KEY (bucket_at, item_id, unit_price_copper)
);

CREATE INDEX IF NOT EXISTS idx_commodity_proven_sales_item_time
    ON wow_ah.commodity_proven_sales (item_id, bucket_at DESC);

CREATE TABLE IF NOT EXISTS wow_ah.commodity_latest (
    item_id INTEGER PRIMARY KEY,
    bucket_at TIMESTAMPTZ NOT NULL,
    listing_count INTEGER NOT NULL,
    total_qty BIGINT NOT NULL,
    min_copper BIGINT NOT NULL,
    p10_copper BIGINT NOT NULL,
    p25_copper BIGINT NOT NULL,
    p50_copper BIGINT NOT NULL,
    p75_copper BIGINT NOT NULL,
    p90_copper BIGINT NOT NULL,
    depth_5pct_qty BIGINT NOT NULL DEFAULT 0,
    depth_10pct_qty BIGINT NOT NULL DEFAULT 0,
    cost_buy_10_copper BIGINT,
    cost_buy_100_copper BIGINT,
    cost_buy_1000_copper BIGINT,
    hhi_concentration DOUBLE PRECISION NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS wow_ah.realm_item_current (
    connected_realm_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    variant_key TEXT NOT NULL DEFAULT 'base',
    bucket_at TIMESTAMPTZ NOT NULL,
    min_buyout_copper BIGINT NOT NULL,
    p50_buyout_copper BIGINT NOT NULL,
    listing_count INTEGER NOT NULL,
    total_qty INTEGER NOT NULL,
    cheapest_auction_id BIGINT NOT NULL DEFAULT 0,
    min_time_left TEXT NOT NULL DEFAULT '',
    t3_disappeared_last_hour INTEGER NOT NULL DEFAULT 0,
    cancel_repost_last_hour INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (connected_realm_id, item_id, variant_key)
);

CREATE INDEX IF NOT EXISTS idx_realm_item_current_item
    ON wow_ah.realm_item_current (item_id, variant_key, min_buyout_copper ASC);

CREATE TABLE IF NOT EXISTS wow_ah.realm_item_eu_hourly (
    bucket_at TIMESTAMPTZ NOT NULL,
    item_id INTEGER NOT NULL,
    variant_key TEXT NOT NULL DEFAULT 'base',
    realm_count INTEGER NOT NULL,
    total_listings INTEGER NOT NULL,
    eu_min_copper BIGINT NOT NULL,
    p10_realm_min_copper BIGINT NOT NULL,
    p25_realm_min_copper BIGINT NOT NULL,
    p50_realm_min_copper BIGINT NOT NULL,
    p75_realm_min_copper BIGINT NOT NULL,
    p90_realm_min_copper BIGINT NOT NULL,
    cheapest_realm_id INTEGER NOT NULL,
    t3_disappeared_count INTEGER NOT NULL DEFAULT 0,
    cancel_repost_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_at, item_id, variant_key)
);

CREATE INDEX IF NOT EXISTS idx_realm_item_eu_hourly_item_time
    ON wow_ah.realm_item_eu_hourly (item_id, variant_key, bucket_at DESC);

-- Helpful read-only analytical views for Agents & SQL inspection
CREATE OR REPLACE VIEW wow_ah.v_commodity_14d_proven_summary AS
SELECT
    s.item_id,
    COALESCE(i.name, 'Item #' || s.item_id::text) AS item_name,
    i.craft_tier,
    i.sell_price_copper,
    COUNT(DISTINCT s.bucket_at) AS active_hours_14d,
    SUM(s.trade_count)::BIGINT AS t1_trade_count_14d,
    SUM(s.units_sold)::BIGINT AS t1_units_sold_14d,
    MIN(s.unit_price_copper) AS t1_min_copper_14d,
    percentile_disc(0.10) WITHIN GROUP (ORDER BY s.unit_price_copper) AS t1_p10_copper_14d,
    percentile_disc(0.25) WITHIN GROUP (ORDER BY s.unit_price_copper) AS t1_p25_copper_14d,
    percentile_disc(0.50) WITHIN GROUP (ORDER BY s.unit_price_copper) AS t1_p50_copper_14d,
    percentile_disc(0.75) WITHIN GROUP (ORDER BY s.unit_price_copper) AS t1_p75_copper_14d,
    percentile_disc(0.90) WITHIN GROUP (ORDER BY s.unit_price_copper) AS t1_p90_copper_14d,
    MAX(s.unit_price_copper) AS t1_max_copper_14d
FROM wow_ah.commodity_proven_sales s
LEFT JOIN wow_ah.items i ON i.item_id = s.item_id
WHERE s.bucket_at >= now() - INTERVAL '14 days'
GROUP BY s.item_id, i.name, i.craft_tier, i.sell_price_copper;

CREATE OR REPLACE VIEW wow_ah.v_realm_eu_latest_spread AS
SELECT
    c.item_id,
    c.variant_key,
    COALESCE(i.name, 'Item #' || c.item_id::text) AS item_name,
    COALESCE(i.sell_price_copper, 0) AS sell_price_copper,
    COUNT(DISTINCT c.connected_realm_id)::INTEGER AS realm_count,
    SUM(c.listing_count)::INTEGER AS total_listings,
    MIN(c.min_buyout_copper) AS eu_min_copper,
    percentile_disc(0.10) WITHIN GROUP (ORDER BY c.min_buyout_copper) AS p10_realm_min_copper,
    percentile_disc(0.25) WITHIN GROUP (ORDER BY c.min_buyout_copper) AS p25_realm_min_copper,
    percentile_disc(0.50) WITHIN GROUP (ORDER BY c.min_buyout_copper) AS p50_realm_min_copper,
    percentile_disc(0.75) WITHIN GROUP (ORDER BY c.min_buyout_copper) AS p75_realm_min_copper,
    percentile_disc(0.90) WITHIN GROUP (ORDER BY c.min_buyout_copper) AS p90_realm_min_copper
FROM wow_ah.realm_item_current c
LEFT JOIN wow_ah.items i ON i.item_id = c.item_id
WHERE c.bucket_at >= now() - INTERVAL '6 hours'
GROUP BY c.item_id, c.variant_key, i.name, i.sell_price_copper;
