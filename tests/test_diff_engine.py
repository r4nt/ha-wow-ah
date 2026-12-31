"""Unit tests for the in-flight snapshot diff engine and strict sale-evidence tiers."""

from __future__ import annotations

from datetime import UTC, datetime

from app.ingestion.diff_engine import (
    diff_commodities,
    diff_realm_auctions,
    parse_commodity_auctions,
    parse_realm_auctions,
)
from app.ingestion.state_store import ActiveAuctionRow


def test_commodity_diff_separates_t1_t2_cancel_repost_t3_and_t4() -> None:
    t0 = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 30, 13, 0, tzinfo=UTC)

    # Snapshot at t0 for item 212277:
    # - auc 1: 90g, qty 50, LONG -> vanishes at t1 below auc 2's 100g T1 fill => TIER 2 CLEARING!
    # - auc 2: 100g, qty 200, VERY_LONG -> shrinks to 140 at t1 => TIER 1 PROVEN (60 @ 100g)!
    # - auc 3: 110g, qty 80, LONG -> vanishes, NEW auc 10 at 108g qty 80 => CANCEL-REPOST!
    # - auc 4: 120g, qty 25, VERY_LONG -> vanishes with NO repost => TIER 3 DISAPPEARED!
    # - auc 5: 130g, qty 10, SHORT -> vanishes => TIER 4 SHORT/EXPIRED (ignored)!
    prev_rows = parse_commodity_auctions(
        [
            {
                "id": 1,
                "item": {"id": 212277},
                "unit_price": 900_000,
                "quantity": 50,
                "time_left": "LONG",
            },
            {
                "id": 2,
                "item": {"id": 212277},
                "unit_price": 1_000_000,
                "quantity": 200,
                "time_left": "VERY_LONG",
            },
            {
                "id": 3,
                "item": {"id": 212277},
                "unit_price": 1_100_000,
                "quantity": 80,
                "time_left": "LONG",
            },
            {
                "id": 4,
                "item": {"id": 212277},
                "unit_price": 1_200_000,
                "quantity": 25,
                "time_left": "VERY_LONG",
            },
            {
                "id": 5,
                "item": {"id": 212277},
                "unit_price": 1_300_000,
                "quantity": 10,
                "time_left": "SHORT",
            },
        ]
    )
    prev_state = {r.auction_id: r for r in prev_rows}

    curr_rows = parse_commodity_auctions(
        [
            {
                "id": 2,
                "item": {"id": 212277},
                "unit_price": 1_000_000,
                "quantity": 140,
                "time_left": "VERY_LONG",
            },
            {
                "id": 10,
                "item": {"id": 212277},
                "unit_price": 1_080_000,
                "quantity": 80,
                "time_left": "VERY_LONG",
            },
        ]
    )
    _ = t0
    diff = diff_commodities(prev_state, curr_rows, t1)

    assert len(diff.hourly_rows) == 1
    h = diff.hourly_rows[0]
    assert h.item_id == 212277
    assert h.has_prev_snapshot is True

    # Tier 1: exact 60 units proven sold at 1,000,000 copper
    assert h.t1_sales_count == 1
    assert h.t1_units_sold == 60
    assert h.t1_p50_copper == 1_000_000
    assert len(diff.proven_sales) == 1
    assert diff.proven_sales[0].units_sold == 60
    assert diff.proven_sales[0].unit_price_copper == 1_000_000

    # Tier 2: auc 1 (90g < 100g clearing ceiling, LONG)
    assert h.t2_clearing_count == 1
    assert h.t2_units_cleared == 50
    assert h.t2_p50_copper == 900_000

    # Cancel-repost: auc 3 matched 1-to-1 with auc 10 (qty 80, 108g in [85%, 102%] of 110g)
    assert h.cancel_repost_count == 1

    # Tier 3: auc 4 (LONG/VERY_LONG, above T1 ceiling, not cancel-reposted)
    assert h.t3_disappeared_count == 1
    assert h.t3_disappeared_units == 25

    # Tier 4: auc 5 (SHORT time_left)
    assert h.t4_short_expired_count == 1

    # Depth & order-book fill cost
    assert h.cost_buy_10_copper == 1_000_000
    assert h.cost_buy_100_copper == 1_000_000
    assert h.cost_buy_1000_copper is None  # only 220 units total in book


def test_commodity_top_book_hhi_detects_single_wall_dominance() -> None:
    t1 = datetime(2026, 12, 30, 13, 0, tzinfo=UTC)
    # One whale controls 100% of the cheapest 25% of the book
    whale_rows = [
        ActiveAuctionRow(1, 999, "base", 100_000, 500, "VERY_LONG"),
        ActiveAuctionRow(2, 999, "base", 120_000, 500, "VERY_LONG"),
    ]
    diff_whale = diff_commodities({}, whale_rows, t1)
    assert diff_whale.hourly_rows[0].hhi_concentration == 1.0

    # Ten equal sellers share the top of the book
    competitive_rows = [
        ActiveAuctionRow(i, 999, "base", 100_000 + i, 50, "VERY_LONG") for i in range(1, 41)
    ]
    diff_comp = diff_commodities({}, competitive_rows, t1)
    assert diff_comp.hourly_rows[0].hhi_concentration <= 0.15


def test_realm_diff_filters_cancel_repost_and_preserves_pet_variants() -> None:
    t1 = datetime(2026, 12, 30, 13, 0, tzinfo=UTC)
    prev = {
        r.auction_id: r
        for r in parse_realm_auctions(
            [
                # Level 25 rare pet vanishes and gets reposted 5% cheaper -> cancel-repost
                {
                    "id": 501,
                    "item": {
                        "id": 82800,
                        "pet_species_id": 4412,
                        "pet_quality_id": 3,
                        "pet_level": 25,
                    },
                    "buyout": 400_000_000,
                    "quantity": 1,
                    "time_left": "VERY_LONG",
                },
                # Another pet vanishes with no repost -> T3 disappeared
                {
                    "id": 502,
                    "item": {
                        "id": 82800,
                        "pet_species_id": 4412,
                        "pet_quality_id": 3,
                        "pet_level": 25,
                    },
                    "buyout": 410_000_000,
                    "quantity": 1,
                    "time_left": "LONG",
                },
                # Bid-only auction (no buyout) should be ignored
                {
                    "id": 503,
                    "item": {"id": 161134},
                    "bid": 500_000,
                    "quantity": 1,
                    "time_left": "LONG",
                },
            ]
        )
    }
    curr = parse_realm_auctions(
        [
            {
                "id": 601,
                "item": {"id": 82800, "pet_species_id": 4412, "pet_quality_id": 3, "pet_level": 25},
                "buyout": 380_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            }
        ]
    )
    diff = diff_realm_auctions(3391, prev, curr, t1)
    assert len(diff.current_rows) == 1
    row = diff.current_rows[0]
    assert row.variant_key == "pet:4412:q3:l25"
    assert row.cancel_repost_last_hour == 1
    assert row.t3_disappeared_last_hour == 1
    assert len(diff.disappearances) == 1
    assert diff.disappearances[0].buyout_copper == 410_000_000
    assert diff.disappearances[0].disappeared_count == 1


def test_realm_diff_rejects_overpriced_vanish_when_cheaper_listing_persists() -> None:
    t1 = datetime(2026, 12, 31, 3, 0, tzinfo=UTC)
    prev = {
        r.auction_id: r
        for r in parse_realm_auctions(
            [
                # Cheap 300k copy stays untouched on this realm
                {
                    "id": 1,
                    "item": {"id": 163928},
                    "buyout": 3_000_000_000,
                    "quantity": 1,
                    "time_left": "VERY_LONG",
                },
                # Overpriced 1.5M copy vanishes -> MUST be counted as cancellation, not sale!
                {
                    "id": 2,
                    "item": {"id": 163928},
                    "buyout": 15_000_000_000,
                    "quantity": 1,
                    "time_left": "VERY_LONG",
                },
            ]
        )
    }
    curr = parse_realm_auctions(
        [
            {
                "id": 1,
                "item": {"id": 163928},
                "buyout": 3_000_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
        ]
    )
    diff = diff_realm_auctions(1305, prev, curr, t1)
    assert diff.disappearances == []
    assert diff.current_rows[0].t3_disappeared_last_hour == 0
    assert diff.current_rows[0].cancel_repost_last_hour == 1


def test_realm_diff_collapses_m42_m9_computes_bulk_depth_and_tracks_list_hours() -> None:
    t0 = datetime(2026, 12, 31, 1, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 31, 2, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 31, 6, 0, tzinfo=UTC)

    # Snapshot 0 -> Snapshot 1: auc 100 appears fresh at t1 (tracked_from_post=True),
    # Housing Decor auc 200 (m42:140) and transmog auc 300 (m9:35) BOTH collapse to 'base',
    # and 3 cheap bags within +10% (1000g, 1020g, 1080g) + 1 expensive bag (1400g)
    # compute depth_10pct_qty == 3!
    s0_state = {
        999: ActiveAuctionRow(999, 1, "base", 10_000, 1, "VERY_LONG", int(t0.timestamp()), False)
    }
    s1_rows = parse_realm_auctions(
        [
            {
                "id": 100,
                "item": {"id": 161134},
                "buyout": 500_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 200,
                "item": {"id": 262454, "modifiers": [{"type": 42, "value": 140}]},
                "buyout": 50_784_900,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 300,
                "item": {"id": 14192, "modifiers": [{"type": 9, "value": 35}]},
                "buyout": 20_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            # Bulk bags with differing m42 values -> collapsed to 'base' with depth_10pct_qty == 3
            {
                "id": 401,
                "item": {"id": 222857, "modifiers": [{"type": 42, "value": 10}]},
                "buyout": 10_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 402,
                "item": {"id": 222857, "modifiers": [{"type": 42, "value": 11}]},
                "buyout": 10_200_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 403,
                "item": {"id": 222857, "modifiers": [{"type": 42, "value": 12}]},
                "buyout": 10_800_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 404,
                "item": {"id": 222857, "modifiers": [{"type": 42, "value": 13}]},
                "buyout": 14_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
        ]
    )
    assert all(r.variant_key == "base" for r in s1_rows)
    diff1 = diff_realm_auctions(3391, s0_state, s1_rows, t1)
    s1_state = {r.auction_id: r for r in diff1.next_state}
    assert s1_state[100].tracked_from_post is True
    assert s1_state[100].first_seen_at == int(t1.timestamp())
    bag_row = next(r for r in diff1.current_rows if r.item_id == 222857)
    assert bag_row.variant_key == "base"
    assert bag_row.listing_count == 4
    assert bag_row.depth_10pct_qty == 3
    assert bag_row.avg_buy_10pct_copper == int(round((10_000_000 + 10_200_000 + 10_800_000) / 3))

    # Simulate legacy SQLite state having m42:140 on auc 200 to verify seamless upgrade transition!
    s1_state[200] = ActiveAuctionRow(
        200, 262454, "m42:140", 50_784_900, 1, "VERY_LONG", int(t1.timestamp()), True
    )

    # Snapshot 2 (4 hours later at t2):
    # - auc 100 vanishes cleanly -> probable sale with listed_hours_p50 == 4.0!
    # - auc 200 (legacy m42:140 @ 5078.49g) vanishes, while auc 201 (collapsed base @ 5078.33g)
    #   appears -> caught as cancel-repost!
    # - auc 300 (m9:35 -> base) persists
    s2_rows = parse_realm_auctions(
        [
            {
                "id": 201,
                "item": {"id": 262454, "modifiers": [{"type": 42, "value": 105}]},
                "buyout": 50_783_300,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 300,
                "item": {"id": 14192, "modifiers": [{"type": 9, "value": 35}]},
                "buyout": 20_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 401,
                "item": {"id": 222857, "modifiers": [{"type": 42, "value": 10}]},
                "buyout": 10_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 402,
                "item": {"id": 222857, "modifiers": [{"type": 42, "value": 11}]},
                "buyout": 10_200_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 403,
                "item": {"id": 222857, "modifiers": [{"type": 42, "value": 12}]},
                "buyout": 10_800_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
            {
                "id": 404,
                "item": {"id": 222857, "modifiers": [{"type": 42, "value": 13}]},
                "buyout": 14_000_000,
                "quantity": 1,
                "time_left": "VERY_LONG",
            },
        ]
    )
    diff2 = diff_realm_auctions(3391, s1_state, s2_rows, t2)
    assert len(diff2.disappearances) == 1
    d = diff2.disappearances[0]
    assert d.item_id == 161134
    assert d.listed_hours_p50 == 4.0
    assert d.tracked_from_post is True


def test_state_store_is_thread_safe_under_concurrent_realm_syncs() -> None:
    from concurrent.futures import ThreadPoolExecutor

    from app.ingestion.state_store import ActiveAuctionStateStore

    store = ActiveAuctionStateStore(":memory:")
    try:

        def _worker(realm_idx: int) -> int:
            scope = f"realm:{realm_idx}"
            rows = [
                ActiveAuctionRow(
                    auction_id=realm_idx * 1000 + i,
                    item_id=161134,
                    variant_key="base",
                    unit_price=100_000 + i,
                    quantity=1,
                    time_left="VERY_LONG",
                )
                for i in range(50)
            ]
            store.replace_scope(scope, rows)
            loaded = store.load_scope(scope)
            return len(loaded)

        with ThreadPoolExecutor(max_workers=8) as pool:
            counts = list(pool.map(_worker, range(1, 33)))
        assert counts == [50] * 32
    finally:
        store.close()


async def test_rolling_rate_limiter_enforces_background_pacing_and_counts() -> None:
    import time

    from app.blizzard.client import RollingRateLimiter

    limiter = RollingRateLimiter(
        max_per_second=80,
        max_per_hour=29_500,
        background_hourly_cap=27_000,
        background_per_second=20.0,  # 50ms spacing for fast test
    )
    t0 = time.monotonic()
    for _ in range(4):
        await limiter.acquire(background=True)
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.13  # 3 intervals * 50ms = ~150ms
    st = limiter.stats()
    assert st["requests_last_hour"] == 4
    assert st["hourly_limit"] == 29_500
    assert st["per_second_limit"] == 80
