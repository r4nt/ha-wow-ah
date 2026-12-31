-- Track exact buyout prices of non-expired, non-cancel-repost realm auction disappearances
-- so EU cross-realm arbitrage anchors to actual vanished-listing price distributions rather
-- than easily spoofed 9,999,999g TSM wall asks.

CREATE TABLE IF NOT EXISTS wow_ah.realm_disappearances (
    bucket_at TIMESTAMPTZ NOT NULL,
    connected_realm_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    variant_key TEXT NOT NULL DEFAULT 'base',
    buyout_copper BIGINT NOT NULL CHECK (buyout_copper > 0),
    disappeared_count INTEGER NOT NULL CHECK (disappeared_count > 0),
    PRIMARY KEY (bucket_at, connected_realm_id, item_id, variant_key, buyout_copper)
);

CREATE INDEX IF NOT EXISTS idx_realm_disappearances_item_time
    ON wow_ah.realm_disappearances (item_id, variant_key, bucket_at DESC);
