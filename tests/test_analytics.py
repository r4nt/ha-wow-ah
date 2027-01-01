"""Unit tests for statistical robustness, anti-manipulation, and all 4 casual gold strategies."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.analytics.arbitrage import analyze_cross_realm_arbitrage
from app.analytics.commodity_cycles import analyze_commodity_cycles
from app.analytics.crafting import analyze_crafting_and_concentration, rank_profession_trees
from app.analytics.hard_floors import analyze_hard_floors
from app.analytics.next_actions import build_next_actions, classify_recipe_acquisition
from app.analytics.stats import compute_price_distribution, wilson_score_interval
from app.domain.models import (
    CasualEffort,
    ManipulationFlag,
    Opportunity,
    ProfitRange,
    SaleEvidenceTier,
    StrategyKind,
    opportunity_roi_time_sort_key,
)


def test_price_distribution_is_immune_to_single_listing_10m_gold_outlier() -> None:
    # 25 honest trades around 100g + 1 absurd 10,000,000g outlier
    samples = [(1_000_000 + (i % 5) * 10_000, 1) for i in range(25)] + [(100_000_000_000, 1)]
    dist = compute_price_distribution(samples)
    assert dist.n == 26
    assert dist.p50_copper is not None
    assert 1_000_000 <= dist.p50_copper <= 1_050_000
    assert dist.trimmed_mean_copper is not None
    assert (
        dist.trimmed_mean_copper < 1_100_000
    )  # 10% trimmed mean completely rejects the 10M spike!
    assert dist.ci95_low_copper is not None and dist.ci95_high_copper is not None
    assert dist.ci95_low_copper <= dist.p50_copper <= dist.ci95_high_copper


def test_small_sample_produces_wide_honest_ci_and_warning_flag() -> None:
    dist = compute_price_distribution([(100_000, 1), (150_000, 1), (500_000, 1)])
    assert dist.n == 3
    assert dist.ci95_low_copper == 100_000
    assert dist.ci95_high_copper == 500_000
    assert ManipulationFlag.LOW_SAMPLE_SIZE in dist.flags
    assert ManipulationFlag.WIDE_CONFIDENCE_INTERVAL in dist.flags


def test_wilson_score_interval_bounds() -> None:
    lo, hi = wilson_score_interval(5, 100)
    assert 0.01 < lo < 0.05 < hi < 0.12
    assert wilson_score_interval(0, 0) == (0.0, 1.0)


def test_commodity_cycles_detects_raid_peak_using_only_t1_proven_sales() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)  # Monday
    sales = []
    for d in range(14):
        dt = now - timedelta(days=d)
        # Wed (2) & Thu (3) raid nights sell at ~300g, other days ~210g
        price = 3_000_000 if dt.weekday() in (2, 3) else 2_100_000
        for h in (16, 18, 20):
            sales.append(
                {
                    "bucket_at": dt.replace(hour=h),
                    "unit_price_copper": price,
                    "trade_count": 3,
                    "units_sold": 120,
                }
            )
    latest = [
        {
            "item_id": 212277,
            "item_name": "Flask of Tempered Versatility | Tier 3",
            "min_copper": 1_850_000,
            "cost_buy_10_copper": 1_880_000,
            "cost_buy_100_copper": 1_900_000,
            "hhi_concentration": 0.12,
            "depth_10pct_qty": 1200,
        }
    ]
    opps = analyze_commodity_cycles(
        latest_rows=latest,
        proven_sales_by_item={212277: sales},
        min_proven_trades=12,
    )
    assert len(opps) == 1
    o = opps[0]
    assert o.evidence_tier == SaleEvidenceTier.TIER1_PROVEN_PARTIAL
    assert o.unit_profit.pessimistic_copper > 0
    assert o.unit_profit.median_copper > 500_000
    assert o.details["peak_weekday"] in ("Wed", "Thu")


def test_crafting_and_concentration_ranges() -> None:
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    recipes = [
        {
            "recipe_id": 1,
            "profession_name": "Alchemy",
            "name": "Test Flask",
            "crafted_item_id": 100,
            "crafted_item_id_r2": 100,
            "crafted_item_id_r3": 101,
            "crafted_qty_min": 2.0,
            "crafted_qty_max": 2.0,
            "concentration_cost": 100,
        }
    ]
    reagents = {1: [{"item_id": 10, "quantity": 5, "is_optional": False}]}
    latest = {
        10: {
            "item_id": 10,
            "min_copper": 200_000,
            "cost_buy_10_copper": 205_000,
            "cost_buy_100_copper": 210_000,
        },
    }
    proven = {
        100: [
            {
                "bucket_at": now - timedelta(hours=i),
                "unit_price_copper": 650_000,
                "trade_count": 2,
                "units_sold": 30,
            }
            for i in range(10)
        ],
        101: [
            {
                "bucket_at": now - timedelta(hours=i),
                "unit_price_copper": 1_500_000,
                "trade_count": 2,
                "units_sold": 40,
            }
            for i in range(10)
        ],
    }
    items = {10: {"name": "Herb"}, 100: {"name": "Flask R2"}, 101: {"name": "Flask R3"}}

    craft, conc = analyze_crafting_and_concentration(
        recipes=recipes,
        reagents_by_recipe=reagents,
        latest_by_item=latest,
        proven_sales_by_item=proven,
        items_by_id=items,
    )
    assert len(craft) >= 1
    assert len(conc) == 1
    # 5*20.5g = 102.5g cost -> 2 * 150g * 0.95 = 285g net -> ~182.5g profit / 100 conc = ~1.82g/conc
    assert conc[0].details["copper_per_concentration"]["median"] > 15_000
    assert conc[0].evidence_tier == SaleEvidenceTier.TIER1_PROVEN_PARTIAL


def test_midnight_2tier_unquantified_slots_excluded_from_crafting_but_valid_for_conc_jump() -> None:
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    recipes = [
        {
            "recipe_id": 58278,
            "profession_name": "Alchemy",
            "name": "Alluring Nostrum",
            "crafted_item_id": 271889,
            "crafted_item_id_r1": 271889,
            "crafted_item_id_r2": 271890,
            "crafted_item_id_r3": None,
            "crafted_qty_min": 1.0,
            "crafted_qty_max": 1.0,
            "concentration_cost": 150,
            "has_unquantified_slots": True,
            "unquantified_slot_names": ["Sunglass Vial", "Peacebloom"],
        }
    ]
    proven = {
        271889: [
            {
                "bucket_at": now - timedelta(hours=i),
                "unit_price_copper": 100_000,
                "trade_count": 2,
                "units_sold": 30,
            }
            for i in range(10)
        ],
        271890: [
            {
                "bucket_at": now - timedelta(hours=i),
                "unit_price_copper": 840_000,
                "trade_count": 2,
                "units_sold": 25,
            }
            for i in range(10)
        ],
    }
    items = {
        271889: {"name": "Alluring Nostrum [T1]"},
        271890: {"name": "Alluring Nostrum [T2]"},
    }
    craft, conc = analyze_crafting_and_concentration(
        recipes=recipes,
        reagents_by_recipe={},
        latest_by_item={},
        proven_sales_by_item=proven,
        items_by_id=items,
    )
    # BOTH Standard Crafting AND Concentration MUST refuse to fabricate net profit when
    # slotted reagent quantities are missing (prevents fake profit when T1 is dumped at a loss!).
    assert craft == []
    assert conc == []

    # Gathering professions (e.g. Skinning) must NOT appear as Concentration crafts!
    skinning_rec = [{**recipes[0], "recipe_id": 52022, "profession_name": "Skinning"}]
    _, skin_conc = analyze_crafting_and_concentration(
        recipes=skinning_rec,
        reagents_by_recipe={},
        latest_by_item={},
        proven_sales_by_item=proven,
        items_by_id=items,
    )
    assert skin_conc == []

    # Profession tree rankings flag unverified mats honestly (no fake delve multiple!),
    # rank by EU T2 daily turnover, and completely exclude Skinning!
    tree_recs = [
        {
            "recipe_id": 52947,
            "profession_name": "Enchanting",
            "name": "Enchant Weapon - Jan'alai's Precision",
            "crafted_item_id_r1": 244010,
            "crafted_item_id_r2": 244011,
            "crafted_item_id_r3": None,
            "crafted_qty_min": 1.0,
            "crafted_qty_max": 1.0,
            "has_unquantified_slots": True,
        },
        *recipes,
        *skinning_rec,
    ]
    tree_proven = {
        **proven,
        244010: [
            {
                "bucket_at": now - timedelta(hours=i),
                "unit_price_copper": 4_440_000,
                "trade_count": 2,
                "units_sold": 10,
            }
            for i in range(4)
        ],
        244011: [
            {
                "bucket_at": now - timedelta(hours=i),
                "unit_price_copper": 16_480_000,
                "trade_count": 3,
                "units_sold": 25,
            }
            for i in range(4)
        ],
    }
    tree_items = {
        **items,
        244010: {"name": "Enchant Weapon - Jan'alai's Precision", "item_subclass": "Weapon"},
        244011: {"name": "Enchant Weapon - Jan'alai's Precision", "item_subclass": "Weapon"},
    }
    ranking = rank_profession_trees(
        recipes=tree_recs,
        latest_by_item={},
        proven_sales_by_item=tree_proven,
        items_by_id=tree_items,
        observed_hours=24,
        default_concentration_cost=150,
    )
    assert [t["profession_name"] for t in ranking["trees"]] == ["Enchanting", "Alchemy"]
    assert ranking["trees"][0]["tree_name"] == "Weapon Enchants"
    assert ranking["trees"][0]["is_verified"] is False
    assert ranking["trees"][0]["delve_multiple_p50"] is None  # Never fake delves on unverified!
    assert all(p["profession_name"] != "Skinning" for p in ranking["professions"])

    # Next Actions ranks professions to scan by unverified EU T2 turnover & classifies recipe costs!
    assert classify_recipe_acquisition(source_text="Vendor: Silvermoon (Renown 14)")[:2] == (
        "renown_vendor",
        "hard",
    )
    assert classify_recipe_acquisition(
        scroll_name="Formula: Enchant Weapon - Worldsoul Cradle",
        scroll_eu_min_copper=358_000_000,
        scroll_eu_p50_copper=699_940_000,
        scroll_realms_listed=57,
    )[:2] == ("ah_boe_drop", "hard")
    actions = build_next_actions(
        recipes=[
            {
                **tree_recs[0],
                "recipe_scroll_item_id": 256750,
                "source_text": "",
            },
            recipes[0],
        ],
        proven_sales_by_item=tree_proven,
        items_by_id={
            **tree_items,
            256750: {"name": "Formula: Enchant Weapon - Jan'alai's Precision"},
        },
        scroll_market_by_item={
            256750: {
                "eu_min_copper": 358_000_000,
                "eu_p50_copper": 699_940_000,
                "realms_listed": 57,
                "cheapest_realm_name": "Blackhand",
                "cheapest_realm_locale": "deDE",
            }
        },
        learned_recipe_ids=set(),
        observed_hours=24,
        character_count=0,
        near_cap_alerts=[],
    )
    assert actions["profession_scan_queue"][0]["profession_name"] == "Enchanting"
    assert actions["recipe_acquisition_guide"][0]["acquisition_difficulty"] == "hard"
    assert actions["recipe_acquisition_guide"][0]["scroll_cheapest_realm"] == "Blackhand"
    # Ledger includes both missing-data unlock AND Option A/B profession leveling playbooks!
    assert len(actions["ledger"]) >= 2
    playbooks = [i for i in actions["ledger"] if i["category"] == "LEVELING PLAYBOOK"]
    assert len(playbooks) >= 1
    assert len(playbooks[0]["options"]) == 2


def test_cross_realm_arbitrage_rejects_tsm_walls_and_requires_vanished_price_history() -> None:
    # Item 161134: listed on 15 EU realms, cheap on realm 1 (50k), median ~120k across EU,
    # AND has 8 actual non-expired vanishings across 6 realms around 115k-130k -> VALID!
    rows = [
        {
            "connected_realm_id": i,
            "item_id": 161134,
            "variant_key": "base",
            "min_buyout_copper": 500_000_000 if i == 1 else (1_100_000_000 + i * 15_000_000),
            "listing_count": 3,
            "total_qty": 3,
            "t3_disappeared_last_hour": 1 if i in (2, 3) else 0,
            "cancel_repost_last_hour": 0,
        }
        for i in range(1, 16)
    ]
    # Item 83794: 9,999,999g TSM wall across 15 realms, 45g on realm 1, ZERO vanishings -> REJECT!
    rows.extend(
        {
            "connected_realm_id": i,
            "item_id": 83794,
            "variant_key": "base",
            "min_buyout_copper": 450_000 if i == 1 else 99_999_990_000,
            "listing_count": 1,
            "total_qty": 1,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        }
        for i in range(1, 16)
    )
    # Item 83795: 9,999,999g TSM wall across 15 realms, 45g on realm 1, ONLY cheap 45g-80g copies
    # ever vanished (never the 9.99M walls!) -> vanished p50 is ~60g -> REJECT!
    rows.extend(
        {
            "connected_realm_id": i,
            "item_id": 83795,
            "variant_key": "base",
            "min_buyout_copper": 450_000 if i == 1 else 99_999_990_000,
            "listing_count": 1,
            "total_qty": 1,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        }
        for i in range(1, 16)
    )
    disappearances = {
        (161134, "base"): [
            {
                "connected_realm_id": i,
                "buyout_copper": 1_150_000_000 + i * 10_000_000,
                "disappeared_count": 1,
            }
            for i in range(2, 10)
        ],
        (83795, "base"): [
            {"connected_realm_id": i, "buyout_copper": 500_000 + i * 20_000, "disappeared_count": 1}
            for i in range(2, 10)
        ],
    }
    realms = {i: {"primary_name": f"Realm-{i}"} for i in range(1, 16)}
    items = {
        161134: {"name": "Mecha-Mogul Mk2", "sell_price_copper": 250_000},
        83794: {"name": "TSM Wall Zero Sales", "sell_price_copper": 10_000},
        83795: {"name": "TSM Wall Cheap Vanishes Only", "sell_price_copper": 10_000},
    }
    opps = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        realms_by_id=realms,
        items_by_id=items,
        min_realms=10,
        min_vanished_sales=5,
        min_vanished_realms=3,
    )
    assert [o.item_id for o in opps] == [161134]
    assert opps[0].evidence_tier == SaleEvidenceTier.TIER3_INFERRED_DISAPPEARANCE
    assert opps[0].confidence_score <= 0.72  # strictly capped without Tier-1 proof
    assert opps[0].unit_profit.pessimistic_copper > 0


def test_cross_realm_arbitrage_rejects_synchronized_bot_cancel_sweep() -> None:
    sweep_hour = datetime(2026, 12, 31, 3, 0, tzinfo=UTC)
    rows = [
        {
            "connected_realm_id": i,
            "item_id": 163928,
            "variant_key": "base",
            "min_buyout_copper": 1_800_000_000 if i == 1 else 7_000_000_000,
            "listing_count": 2,
            "total_qty": 2,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        }
        for i in range(1, 16)
    ]
    # 10 realms ALL vanish at the exact same 1,500,000g price in the exact same 03:00 UTC hour!
    disappearances = {
        (163928, "base"): [
            {
                "bucket_at": sweep_hour,
                "connected_realm_id": i,
                "buyout_copper": 15_000_000_000,
                "disappeared_count": 1,
            }
            for i in range(2, 12)
        ]
    }
    realms = {i: {"primary_name": f"Realm-{i}"} for i in range(1, 16)}
    items = {163928: {"name": "Stinkrot Smasher", "sell_price_copper": 500_000}}
    opps = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        realms_by_id=realms,
        items_by_id=items,
        min_realms=10,
        min_vanished_sales=5,
    )
    assert opps == []


def test_cross_realm_arbitrage_rejects_high_14d_cumulative_cancel_ratio() -> None:
    rows = [
        {
            "connected_realm_id": i,
            "item_id": 262454,
            "variant_key": "m42:140",
            "min_buyout_copper": 24_000_000 if i == 1 else 51_000_000,
            "listing_count": 3,
            "total_qty": 3,
            # Quiet morning hour: 0 cancels right now, but 51 cancels in the 14d history!
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        }
        for i in range(1, 16)
    ]
    disappearances = {
        (262454, "m42:140"): [
            {
                "bucket_at": datetime(2026, 12, 30, 22, 0, tzinfo=UTC) + timedelta(hours=i % 3),
                "connected_realm_id": i,
                "buyout_copper": 50_780_000 + i * 1000,
                "disappeared_count": 1,
                "listed_hours_p50": 5.0,
                "tracked_from_post": True,
            }
            for i in range(2, 10)
        ]
    }
    hourly_totals = {
        (262454, "m42:140"): {
            "observed_hours_14d": 11,
            "hourly_t3_14d": 21,
            "cancel_reposts_14d": 51,  # 71% cancel-repost war -> MUST REJECT!
            "avg_active_listings": 265.0,
        }
    }
    realms = {i: {"primary_name": f"Realm-{i}"} for i in range(1, 16)}
    items = {262454: {"name": "Shining Sin'dorei Hourglass", "sell_price_copper": 0}}
    opps = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        hourly_totals_by_key=hourly_totals,
        realms_by_id=realms,
        items_by_id=items,
        min_realms=10,
        min_vanished_sales=5,
    )
    assert opps == []


def test_cross_realm_arbitrage_uses_real_bulk_depth_and_collapses_m42_m9() -> None:
    # Liquid bag (222857): EU vanished/ask median ~1,100g.
    # - Realm 1 has ONLY 1 cheap bag at 780g (+265g profit -> 265g total < 1,500g min batch!).
    # - Realm 2 has 12 bulk bags within +10% at avg 800g (+245g/ea -> 2,940g batch >= 1,500g!).
    # - Legacy m42:* rows on realms 3..15 should collapse seamlessly into 'base'.
    # Also include a second item (222999, legacy m9:*) with only 1 cheap copy on Realm 1 ->
    # MUST be rejected because 1× (+265g) cannot meet the 1,500g bulk-batch floor!
    rows = [
        {
            "connected_realm_id": 1,
            "item_id": 222857,
            "variant_key": "m42:10",
            "min_buyout_copper": 7_800_000,
            "depth_10pct_qty": 1,
            "avg_buy_10pct_copper": 7_800_000,
            "listing_count": 5,
            "total_qty": 5,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        },
        {
            "connected_realm_id": 2,
            "item_id": 222857,
            "variant_key": "m42:12",
            "min_buyout_copper": 7_900_000,
            "depth_10pct_qty": 12,
            "avg_buy_10pct_copper": 8_000_000,
            "listing_count": 15,
            "total_qty": 15,
            "t3_disappeared_last_hour": 1,
            "cancel_repost_last_hour": 0,
        },
    ] + [
        {
            "connected_realm_id": i,
            "item_id": 222857,
            "variant_key": f"m42:{i}",
            "min_buyout_copper": 11_000_000 + i * 50_000,
            "depth_10pct_qty": 4,
            "avg_buy_10pct_copper": 11_100_000 + i * 50_000,
            "listing_count": 6,
            "total_qty": 6,
            "t3_disappeared_last_hour": 1,
            "cancel_repost_last_hour": 0,
        }
        for i in range(3, 16)
    ]
    # Single-copy item 222999 (m9:* legacy): only 1 cheap copy on Realm 1 -> rejected!
    rows.extend(
        {
            "connected_realm_id": i,
            "item_id": 222999,
            "variant_key": f"m9:{20 + i}",
            "min_buyout_copper": 7_800_000 if i == 1 else 11_000_000 + i * 50_000,
            "depth_10pct_qty": 1,
            "avg_buy_10pct_copper": 7_800_000 if i == 1 else 11_000_000 + i * 50_000,
            "listing_count": 2,
            "total_qty": 2,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        }
        for i in range(1, 16)
    )
    disappearances = {
        (222857, "m42:10"): [
            {
                "connected_realm_id": i,
                "buyout_copper": 11_000_000 + i * 30_000,
                "disappeared_count": 2,
            }
            for i in range(3, 11)
        ],
        (222999, "m9:25"): [
            {
                "connected_realm_id": i,
                "buyout_copper": 11_000_000 + i * 30_000,
                "disappeared_count": 2,
            }
            for i in range(3, 11)
        ],
    }
    hourly_totals = {
        (222857, "m42:10"): {
            "observed_hours_14d": 12,
            "hourly_t3_14d": 16,
            "cancel_reposts_14d": 2,
            "avg_active_listings": 80.0,
        },
        (222999, "m9:25"): {
            "observed_hours_14d": 12,
            "hourly_t3_14d": 16,
            "cancel_reposts_14d": 2,
            "avg_active_listings": 80.0,
        },
    }
    realms = {i: {"primary_name": f"Realm-{i}"} for i in range(1, 16)}
    items = {
        222857: {"name": "Weavercloth Bag", "sell_price_copper": 50_000},
        222999: {"name": "Single Copy Transmog", "sell_price_copper": 50_000},
    }
    opps = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        hourly_totals_by_key=hourly_totals,
        realms_by_id=realms,
        items_by_id=items,
        min_realms=10,
        min_vanished_sales=5,
        min_batch_profit_copper=15_000_000,  # 1,500g batch floor
    )
    assert [o.item_id for o in opps] == [222857]
    bag = opps[0]
    assert bag.variant_key == "base"
    assert bag.details["buy_realm_id"] == 2  # Picked Realm-2 (12x bulk) over Realm-1 (1x snipe)!
    assert bag.batch_qty == 12
    assert bag.batch_profit.median_copper >= 25_000_000  # ~2,940g batch win!
    # Time-value estimate budgets 12m new bank alt + 1.5m reposts over 7.7d = 13.5m (repeat 6.5m)!
    assert bag.time_value.expected_sell_days == 7.7
    assert bag.time_value.repost_minutes == 1.5
    assert bag.time_value.estimated_minutes == 13.5
    assert bag.time_value.repeat_minutes == 6.5
    assert bag.time_value.beats_delves is True
    assert bag.time_value.delve_multiple_p50 >= 2.0


def test_cross_realm_arbitrage_excludes_ruru_by_default_and_credits_existing_alts() -> None:
    # Realm 1 is ruRU (cheapest at 3,500g), Realm 2 is deDE (4,000g), Realm 3 is enGB (4,200g)
    rows = [
        {
            "connected_realm_id": 1,
            "item_id": 128313,
            "variant_key": "base",
            "min_buyout_copper": 35_000_000,
            "depth_10pct_qty": 1,
            "avg_buy_10pct_copper": 35_000_000,
            "listing_count": 2,
            "total_qty": 2,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        },
        {
            "connected_realm_id": 2,
            "item_id": 128313,
            "variant_key": "base",
            "min_buyout_copper": 40_000_000,
            "depth_10pct_qty": 1,
            "avg_buy_10pct_copper": 40_000_000,
            "listing_count": 2,
            "total_qty": 2,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        },
        {
            "connected_realm_id": 3,
            "item_id": 128313,
            "variant_key": "base",
            "min_buyout_copper": 42_000_000,
            "depth_10pct_qty": 1,
            "avg_buy_10pct_copper": 42_000_000,
            "listing_count": 2,
            "total_qty": 2,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        },
    ] + [
        {
            "connected_realm_id": i,
            "item_id": 128313,
            "variant_key": "base",
            "min_buyout_copper": 80_000_000 + i * 500_000,
            "depth_10pct_qty": 1,
            "avg_buy_10pct_copper": 80_000_000 + i * 500_000,
            "listing_count": 3,
            "total_qty": 3,
            "t3_disappeared_last_hour": 1,
            "cancel_repost_last_hour": 0,
        }
        for i in range(4, 16)
    ]
    disappearances = {
        (128313, "base"): [
            {
                "connected_realm_id": i,
                "buyout_copper": 80_000_000 + i * 200_000,
                "disappeared_count": 1,
            }
            for i in range(4, 12)
        ]
    }
    realms = {
        1: {"primary_name": "Azuregos", "locale": "ruRU"},
        2: {"primary_name": "Blackhand", "locale": "deDE"},
        3: {"primary_name": "Silvermoon", "locale": "enGB"},
        **{i: {"primary_name": f"Realm-{i}", "locale": "enGB"} for i in range(4, 16)},
    }
    items = {128313: {"name": "Huge Ogre Cache", "sell_price_copper": 0}}

    # Default: excludes ruRU -> picks Realm 2 (Blackhand, 12m new bank alt)
    opps_default = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        realms_by_id=realms,
        items_by_id=items,
        min_realms=10,
        min_vanished_sales=5,
    )
    assert len(opps_default) == 1
    assert opps_default[0].details["buy_realm_name"] == "Blackhand"
    assert opps_default[0].time_value.estimated_minutes == 12.0

    # With an existing character on Silvermoon (Realm 3), Silvermoon (5m trip) wins on g/min!
    opps_owned = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        realms_by_id=realms,
        items_by_id=items,
        min_realms=10,
        min_vanished_sales=5,
        owned_realm_ids={3},
    )
    assert len(opps_owned) == 1
    assert opps_owned[0].details["buy_realm_name"] == "Silvermoon"
    assert opps_owned[0].details["has_char_on_buy_realm"] is True
    assert opps_owned[0].time_value.estimated_minutes == 5.0
    assert opps_owned[0].time_value.repeat_minutes is None

    # Explicitly enabling ruRU picks Azuregos
    opps_with_ru = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        realms_by_id=realms,
        items_by_id=items,
        min_realms=10,
        min_vanished_sales=5,
        excluded_locales=(),
    )
    assert opps_with_ru[0].details["buy_realm_name"] == "Azuregos"


def test_cross_realm_arbitrage_rejects_slow_pets_and_caps_batch_by_per_realm_velocity() -> None:
    # Slow pet with 13 copies listed cheaply on Realm 1 (3,000g/ea profit),
    # BUT Little's Law expected sell time is 25d/unit (300 active listings, 12 EU sales/day)!
    rows = [
        {
            "connected_realm_id": i,
            "item_id": 82800,
            "variant_key": "pet:5134:q2:llow",
            "min_buyout_copper": 60_000_000 if i == 1 else 95_000_000,
            "depth_10pct_qty": 13 if i == 1 else 2,
            "avg_buy_10pct_copper": 60_000_000 if i == 1 else 95_000_000,
            "listing_count": 4,
            "total_qty": 4,
            "t3_disappeared_last_hour": 0,
            "cancel_repost_last_hour": 0,
        }
        for i in range(1, 86)
    ]
    disappearances = {
        (82800, "pet:5134:q2:llow"): [
            {
                "connected_realm_id": i,
                "buyout_copper": 95_000_000,
                "disappeared_count": 1,
            }
            for i in range(2, 8)
        ]
    }
    hourly_totals = {
        (82800, "pet:5134:q2:llow"): {
            "observed_hours_14d": 12,  # 6 sales in 0.5d = 12/day EU -> 300/12 = 25d per unit!
            "hourly_t3_14d": 6,
            "cancel_reposts_14d": 1,
            "avg_active_listings": 300.0,
        }
    }
    realms = {i: {"primary_name": f"Realm-{i}", "locale": "deDE"} for i in range(1, 86)}
    items = {82800: {"name": "Pet Cage", "sell_price_copper": 0}}

    # Default max_sell_days=21 MUST reject this 25-day pet completely!
    opps_default = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        hourly_totals_by_key=hourly_totals,
        realms_by_id=realms,
        items_by_id=items,
    )
    assert opps_default == []

    # Even if user raises max_sell_days=30 & lowers min_weekly_profit, it MUST cap batch_qty to 1
    # (NOT 13!) and account for 48h repost time + ~847g/week throughput!
    opps_relaxed = analyze_cross_realm_arbitrage(
        realm_current_rows=rows,
        disappearances_by_key=disappearances,
        hourly_totals_by_key=hourly_totals,
        realms_by_id=realms,
        items_by_id=items,
        max_sell_days=30.0,
        min_weekly_profit_copper=5_000_000,
    )
    assert len(opps_relaxed) == 1
    pet = opps_relaxed[0]
    assert pet.batch_qty == 1  # Never recommends 13 copies of a 25-day pet!
    assert pet.time_value.expected_sell_days == 25.0
    assert pet.time_value.repost_minutes == 6.0  # 12 repost cycles * 0.5m
    assert pet.time_value.estimated_minutes == 18.0  # 12m new alt + 6m reposts
    assert pet.time_value.median_copper_per_week is not None
    assert pet.time_value.median_copper_per_week < 10_000_000  # < 1,000g/week!


def test_hard_floors_detects_vendor_floor_and_vendor_shuffle() -> None:
    comm_latest = [
        {
            "item_id": 500,
            "min_copper": 90_000,
            "cost_buy_10_copper": 95_000,
            "cost_buy_100_copper": 98_000,
            "depth_5pct_qty": 120,
        },
        {
            "item_id": 501,
            "min_copper": 60_000,
            "cost_buy_10_copper": 62_000,
            "cost_buy_100_copper": 65_000,
            "depth_5pct_qty": 500,
        },
    ]
    items = {
        500: {"name": "Cheap Silk", "sell_price_copper": 120_000},
        501: {"name": "Cloth", "sell_price_copper": 10_000},
    }
    shuffles = [
        {
            "slug": "cloth-bracer",
            "name": "Cloth Bracer Vendor Shuffle",
            "rule_type": "vendor_craft",
            "input_item_id": 501,
            "input_qty": 5,
            "fixed_vendor_copper": 400_000,
            "extra_copper_cost": 10_000,
            "enabled": True,
        }
    ]
    opps = analyze_hard_floors(
        commodity_latest=comm_latest,
        realm_current_rows=[],
        items_by_id=items,
        realms_by_id={},
        shuffle_rules=shuffles,
        proven_sales_by_item={},
    )
    assert len(opps) == 2
    assert all(o.evidence_tier == SaleEvidenceTier.HARD_FLOOR for o in opps)
    assert all(o.confidence_score == 1.0 for o in opps)
    assert all(
        o.unit_profit.pessimistic_copper == o.unit_profit.optimistic_copper > 0 for o in opps
    )


def test_hard_floors_auto_detects_10x_mote_transforms_and_clean_darkmoon_decks() -> None:
    now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    # 10x Mote of Life (1g 80s) -> 1x Primal Life (live ask 170g, T1 proven 200g -> capped at 170g!)
    # 8 Blood cards (~115g) -> Darkmoon Deck: Blood (clean 34% cancels, 686g p50 -> PASS!)
    # And 8 cards of Rot (total ~112g) -> Darkmoon Deck: Rot (94% cancels -> REJECT!)
    ranks = ("Ace", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight")
    items: dict[int, dict[str, object]] = {
        22575: {"name": "Mote of Life", "sell_price_copper": 0},
        21886: {"name": "Primal Life", "sell_price_copper": 0},
        245855: {"name": "Darkmoon Deck: Blood", "sell_price_copper": 0},
        245846: {"name": "Darkmoon Deck: Rot", "sell_price_copper": 0},
    }
    comm_latest: list[dict[str, object]] = [
        {
            "item_id": 22575,
            "min_copper": 15_000,
            "cost_buy_10_copper": 16_000,
            "cost_buy_100_copper": 18_000,
            "depth_10pct_qty": 120,
        },
        {
            "item_id": 21886,
            "min_copper": 1_700_000,
            "cost_buy_10_copper": 1_710_000,
            "cost_buy_100_copper": 1_720_000,
            "depth_10pct_qty": 90,
        },
    ]
    for idx, r in enumerate(ranks):
        bid = 245856 + idx
        rid = 245847 + idx
        items[bid] = {"name": f"{r} of Blood", "sell_price_copper": 0}
        items[rid] = {"name": f"{r} of Rot", "sell_price_copper": 0}
        price = 900_000 if r == "Ace" else 35_000
        comm_latest.append(
            {
                "item_id": bid,
                "min_copper": price,
                "cost_buy_10_copper": price,
                "depth_10pct_qty": 15,
            }
        )
        comm_latest.append(
            {
                "item_id": rid,
                "min_copper": price,
                "cost_buy_10_copper": price,
                "depth_10pct_qty": 15,
            }
        )

    proven = {
        21886: [
            {
                "bucket_at": now - timedelta(hours=i),
                "unit_price_copper": 2_000_000,
                "trade_count": 2,
                "units_sold": 30,
            }
            for i in range(6)
        ]
    }
    deck_ps = {
        245855: {
            "vanished_14d": 43,
            "vanished_realms_14d": 23,
            "cancel_ratio_14d": 0.34,
            "observed_hours_14d": 16,
            "avg_active_listings": 500.0,
            "sale_p25_copper": 3_990_000,
            "sale_p50_copper": 6_860_000,
            "sale_p75_copper": 15_490_000,
        },
        245846: {
            "vanished_14d": 18,
            "vanished_realms_14d": 11,
            "cancel_ratio_14d": 0.94,  # Cancel-war trap -> MUST reject!
            "observed_hours_14d": 16,
            "avg_active_listings": 500.0,
            "sale_p25_copper": 2_850_000,
            "sale_p50_copper": 4_440_000,
            "sale_p75_copper": 8_980_000,
        },
    }
    deck_realms = {
        245855: [
            {
                "connected_realm_id": i,
                "item_id": 245855,
                "min_buyout_copper": 10_000_000 + i * 100_000,
            }
            for i in range(1, 20)
        ],
        245846: [
            {
                "connected_realm_id": i,
                "item_id": 245846,
                "min_buyout_copper": 10_000_000 + i * 100_000,
            }
            for i in range(1, 20)
        ],
    }
    realms = {i: {"primary_name": f"Realm-{i}", "locale": "deDE"} for i in range(1, 20)}

    opps = analyze_hard_floors(
        commodity_latest=comm_latest,
        realm_current_rows=[],
        items_by_id=items,
        realms_by_id=realms,
        shuffle_rules=[],
        proven_sales_by_item=proven,
        deck_probable_sales=deck_ps,
        deck_realm_rows_by_item=deck_realms,
        observed_hours=24,
    )
    by_id = {o.item_id: o for o in opps}
    assert 21886 in by_id  # 10x Mote of Life -> Primal Life
    assert by_id[21886].sell_distribution.p50_copper == 1_700_000  # Capped at live ask 170g!
    assert by_id[21886].evidence_tier == SaleEvidenceTier.TIER1_PROVEN_PARTIAL
    assert 245855 in by_id  # Clean Darkmoon Deck: Blood
    assert by_id[245855].evidence_tier == SaleEvidenceTier.TIER3_INFERRED_DISAPPEARANCE
    assert 245846 not in by_id  # 94% cancel-war Darkmoon Deck: Rot MUST be rejected!


def test_opportunity_roi_time_sort_key_orders_by_velocity_adjusted_gold_per_min() -> None:
    dist = compute_price_distribution([(10_000_000, 10)])
    fast_conc = Opportunity(
        strategy=StrategyKind.CONCENTRATION,
        item_id=1,
        item_name="Fast Enchant",
        evidence_tier=SaleEvidenceTier.TIER1_PROVEN_PARTIAL,
        casual_effort=CasualEffort.TRIVIAL,
        action_summary="2m conc",
        buy_cost_copper=1_000_000,
        buy_cost_context="conc",
        sell_distribution=dist,
        unit_profit=ProfitRange(
            pessimistic_copper=2_500_000, median_copper=2_600_000, optimistic_copper=2_700_000
        ),
        batch_qty=6,
        batch_profit=ProfitRange(
            pessimistic_copper=15_000_000, median_copper=15_600_000, optimistic_copper=16_200_000
        ),
        sample_size=10,
        confidence_score=0.8,
    )
    fast_bag = Opportunity(
        strategy=StrategyKind.CROSS_REALM_ARBITRAGE,
        item_id=2,
        item_name="Fast Bag",
        evidence_tier=SaleEvidenceTier.TIER3_INFERRED_DISAPPEARANCE,
        casual_effort=CasualEffort.MODERATE,
        action_summary="4.7d bag",
        buy_cost_copper=800_000,
        buy_cost_context="bulk",
        sell_distribution=dist,
        unit_profit=ProfitRange(
            pessimistic_copper=300_000, median_copper=700_000, optimistic_copper=900_000
        ),
        batch_qty=25,
        batch_profit=ProfitRange(
            pessimistic_copper=7_500_000, median_copper=17_500_000, optimistic_copper=22_500_000
        ),
        sample_size=50,
        confidence_score=0.7,
        details={"expected_batch_sell_days": 4.7},
    )
    slow_cache = Opportunity(
        strategy=StrategyKind.CROSS_REALM_ARBITRAGE,
        item_id=3,
        item_name="21-Day Cache",
        evidence_tier=SaleEvidenceTier.TIER3_INFERRED_DISAPPEARANCE,
        casual_effort=CasualEffort.MODERATE,
        action_summary="21d cache",
        buy_cost_copper=40_000_000,
        buy_cost_context="bulk",
        sell_distribution=dist,
        unit_profit=ProfitRange(
            pessimistic_copper=6_000_000, median_copper=15_000_000, optimistic_copper=20_000_000
        ),
        batch_qty=4,
        batch_profit=ProfitRange(
            pessimistic_copper=24_000_000, median_copper=60_000_000, optimistic_copper=80_000_000
        ),
        sample_size=30,
        confidence_score=0.7,
        details={"expected_batch_sell_days": 21.0},
    )
    ordered = sorted(
        [slow_cache, fast_bag, fast_conc], key=opportunity_roi_time_sort_key, reverse=True
    )
    # 1. fast_conc (~780g/m in 2m, 1d), 2. fast_bag (~140g/m in 12.5m, 4.7d),
    # 3. slow_cache (6,000g / 3wks = 2,000g/wk / 17m = ~118g/m·wk)
    assert [o.item_name for o in ordered] == ["Fast Enchant", "Fast Bag", "21-Day Cache"]
