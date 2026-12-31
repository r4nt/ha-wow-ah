-- Store observed list duration before disappearance (time-on-market) on realm_disappearances
-- and expose a read-only analytical view of probable realm sales with list-time distributions.

ALTER TABLE wow_ah.realm_disappearances
    ADD COLUMN IF NOT EXISTS listed_hours_p50 DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS tracked_from_post BOOLEAN NOT NULL DEFAULT FALSE;

CREATE OR REPLACE VIEW wow_ah.v_probable_realm_sales AS
WITH dis_agg AS (
    SELECT
        d.item_id,
        d.variant_key,
        SUM(d.disappeared_count)::INTEGER AS vanished_14d,
        COUNT(DISTINCT d.connected_realm_id)::INTEGER AS vanished_realms_14d,
        percentile_disc(0.10) WITHIN GROUP (ORDER BY d.buyout_copper) AS sale_p10_copper,
        percentile_disc(0.25) WITHIN GROUP (ORDER BY d.buyout_copper) AS sale_p25_copper,
        percentile_disc(0.50) WITHIN GROUP (ORDER BY d.buyout_copper) AS sale_p50_copper,
        percentile_disc(0.75) WITHIN GROUP (ORDER BY d.buyout_copper) AS sale_p75_copper,
        percentile_disc(0.90) WITHIN GROUP (ORDER BY d.buyout_copper) AS sale_p90_copper,
        percentile_cont(0.25) WITHIN GROUP (ORDER BY d.listed_hours_p50)
            FILTER (WHERE d.tracked_from_post AND d.listed_hours_p50 IS NOT NULL)
            AS observed_list_hours_p25,
        percentile_cont(0.50) WITHIN GROUP (ORDER BY d.listed_hours_p50)
            FILTER (WHERE d.tracked_from_post AND d.listed_hours_p50 IS NOT NULL)
            AS observed_list_hours_p50,
        percentile_cont(0.75) WITHIN GROUP (ORDER BY d.listed_hours_p50)
            FILTER (WHERE d.tracked_from_post AND d.listed_hours_p50 IS NOT NULL)
            AS observed_list_hours_p75,
        COUNT(*) FILTER (WHERE d.tracked_from_post AND d.listed_hours_p50 IS NOT NULL)::INTEGER
            AS list_time_samples
    FROM wow_ah.realm_disappearances d
    WHERE d.bucket_at >= now() - INTERVAL '14 days'
    GROUP BY d.item_id, d.variant_key
),
hourly_agg AS (
    SELECT
        h.item_id,
        h.variant_key,
        COUNT(DISTINCT h.bucket_at)::INTEGER AS observed_hours_14d,
        SUM(h.t3_disappeared_count)::INTEGER AS hourly_t3_14d,
        SUM(h.cancel_repost_count)::INTEGER AS cancel_reposts_14d,
        AVG(h.total_listings)::DOUBLE PRECISION AS avg_active_listings
    FROM wow_ah.realm_item_eu_hourly h
    WHERE h.bucket_at >= now() - INTERVAL '14 days'
    GROUP BY h.item_id, h.variant_key
)
SELECT
    d.item_id,
    d.variant_key,
    COALESCE(i.name, 'Item #' || d.item_id::text) AS item_name,
    d.vanished_14d,
    d.vanished_realms_14d,
    COALESCE(h.cancel_reposts_14d, 0) AS cancel_reposts_14d,
    ROUND(
        (
            COALESCE(h.cancel_reposts_14d, 0)::NUMERIC
            / GREATEST(1, COALESCE(h.cancel_reposts_14d, 0) + d.vanished_14d)
        ),
        3
    ) AS cancel_ratio_14d,
    COALESCE(h.observed_hours_14d, 1) AS observed_hours_14d,
    ROUND(COALESCE(h.avg_active_listings, 0)::NUMERIC, 1) AS avg_active_listings,
    d.sale_p10_copper,
    d.sale_p25_copper,
    d.sale_p50_copper,
    d.sale_p75_copper,
    d.sale_p90_copper,
    d.observed_list_hours_p25,
    d.observed_list_hours_p50,
    d.observed_list_hours_p75,
    d.list_time_samples
FROM dis_agg d
LEFT JOIN hourly_agg h ON h.item_id = d.item_id AND h.variant_key = d.variant_key
LEFT JOIN wow_ah.items i ON i.item_id = d.item_id;
