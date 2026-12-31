#!/usr/bin/env python3
"""Run ha-wow-ah locally WITHOUT Home Assistant or Docker using embedded pgserver.

All state (Postgres data, encrypted /data/vault, active_auctions.sqlite) lives under
./data/local_dev/ which is excluded by .gitignore.

Usage:
    .venv/bin/python scripts/dev_local.py             # empty DB (connect real Battle.net EU creds)
    .venv/bin/python scripts/dev_local.py --seed-demo # seed 14d synthetic Retail EU market data
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pgserver
import psycopg
from psycopg import sql

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "ha-wow-ah"))

from app.config import Settings, load_settings  # noqa: E402
from app.db.migrate import run_migrations  # noqa: E402
from app.db.pool import DualRolePools  # noqa: E402
from app.db.repositories import IngestorRepository  # noqa: E402
from app.domain.models import ShuffleRuleInput  # noqa: E402
from app.ingestion.diff_engine import (  # noqa: E402
    CommodityDiffResult,
    CommodityHourlyRow,
    ProvenSaleBucketRow,
    RealmDiffResult,
    RealmDisappearanceRow,
    RealmItemCurrentRow,
)
from app.runner import run_services  # noqa: E402

DEV_INGESTOR_PW = "local_dev_wow_ingestor_pw"  # noqa: S105
DEV_AGENT_PW = "local_dev_wow_agent_pw"  # noqa: S105

DEMO_EU_REALMS: list[tuple[int, str, str]] = [
    (3391, "Silvermoon", "en_GB"),
    (1403, "Draenor", "en_GB"),
    (1305, "Kazzak", "en_GB"),
    (3686, "Antonidas", "de_DE"),
    (3691, "Blackhand", "de_DE"),
    (1084, "Tarren Mill", "en_GB"),
    (3674, "Twisting Nether", "en_GB"),
    (1329, "Ravencrest", "en_GB"),
    (1390, "Hyjal", "fr_FR"),
    (1301, "Outland", "en_GB"),
    (581, "Blackrock", "de_DE"),
    (3682, "Ragnaros", "en_GB"),
    (1379, "Sanguino", "es_ES"),
    (1316, "Nemesis", "it_IT"),
    (1402, "Eredar", "de_DE"),
    (1096, "Scarshield Legion", "en_GB"),
    (1303, "Grim Batol", "en_GB"),
    (1596, "Karazhan", "en_GB"),
    (1393, "Bronze Dragonflight", "en_GB"),
    (1408, "Norgannon", "de_DE"),
]


def _bootstrap_roles(server: pgserver.PostgresServer) -> None:
    with psycopg.connect(server.get_uri(database="postgres"), autocommit=True) as conn:
        for role, attrs, pw in (
            ("ha_wow_ah_ingestor", "LOGIN CREATEDB", DEV_INGESTOR_PW),
            ("ha_wow_ah_agent_api", "LOGIN", DEV_AGENT_PW),
        ):
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
            if not exists:
                conn.execute(
                    sql.SQL("CREATE ROLE {} " + attrs + " PASSWORD {}").format(
                        sql.Identifier(role),
                        sql.Literal(pw),
                    )
                )


async def seed_demo_data(settings: Settings) -> None:
    """Populate realistic 14-day Retail EU synthetic data exercising all 4 strategies."""
    rng = random.Random(42)  # noqa: S311
    pools = DualRolePools(settings)
    await pools.open()
    try:
        repo = IngestorRepository(pools)

        # 1. Connected Realms
        await repo.upsert_connected_realms(
            [
                {
                    "connected_realm_id": rid,
                    "region": "eu",
                    "realm_names": [name],
                    "primary_name": name,
                    "locale": loc,
                    "population_type": "HIGH",
                    "status_type": "UP",
                }
                for rid, name, loc in DEMO_EU_REALMS
            ]
        )

        # 2. Items (reagents, tiered consumables, BoEs/mounts/pets, below-vendor item)
        demo_items = [
            # Reagents
            (
                210796,
                "Mycobloom | Tier 2",
                "COMMON",
                "Tradeskill",
                "Herb",
                1500,
                True,
                2,
                "Mycobloom",
            ),
            (
                210802,
                "Blessing Blossom | Tier 2",
                "COMMON",
                "Tradeskill",
                "Herb",
                2000,
                True,
                2,
                "Blessing Blossom",
            ),
            (
                211806,
                "Gilded Vial | Tier 2",
                "COMMON",
                "Tradeskill",
                "Optional Reagents",
                1000,
                True,
                2,
                "Gilded Vial",
            ),
            (
                210931,
                "Bismuth | Tier 2",
                "COMMON",
                "Tradeskill",
                "Metal & Stone",
                2500,
                True,
                2,
                "Bismuth",
            ),
            (
                222808,
                "Weavercloth | Tier 1",
                "COMMON",
                "Tradeskill",
                "Cloth",
                1200,
                True,
                1,
                "Weavercloth",
            ),
            # Tiered Consumables
            (
                212276,
                "Flask of Tempered Versatility | Tier 2",
                "UNCOMMON",
                "Consumable",
                "Flask",
                25000,
                True,
                2,
                "Flask of Tempered Versatility",
            ),
            (
                212277,
                "Flask of Tempered Versatility | Tier 3",
                "RARE",
                "Consumable",
                "Flask",
                25000,
                True,
                3,
                "Flask of Tempered Versatility",
            ),
            (
                212264,
                "Tempered Potion | Tier 2",
                "UNCOMMON",
                "Consumable",
                "Potion",
                10000,
                True,
                2,
                "Tempered Potion",
            ),
            (
                212265,
                "Tempered Potion | Tier 3",
                "RARE",
                "Consumable",
                "Potion",
                10000,
                True,
                3,
                "Tempered Potion",
            ),
            # Manipulated / thin commodity
            (
                219999,
                "Suspicious Thin Reagent",
                "UNCOMMON",
                "Tradeskill",
                "Other",
                1000,
                True,
                None,
                None,
            ),
            # Vendor-floor commodity (sell_price = 12g, listed at 9g50s!)
            (
                220500,
                "Undersold Vendor Silk",
                "COMMON",
                "Tradeskill",
                "Cloth",
                120_000,
                True,
                None,
                None,
            ),
            # Cross-realm Warband Bank arbitrage items (non-commodities)
            (
                161134,
                "Mecha-Mogul Mk2",
                "EPIC",
                "Miscellaneous",
                "Mount",
                250_000,
                False,
                None,
                None,
            ),
            (223501, "Cinderbee Hatchling", "RARE", "Battle Pets", "Flying", 0, False, None, None),
            (
                225900,
                "Pattern: Duskweave Bag",
                "RARE",
                "Recipe",
                "Tailoring",
                500_000,
                False,
                None,
                None,
            ),
            # Spoofed 2-realm item (should be rejected by min_realms=10 anti-spoofing!)
            (
                229999,
                "Dead-Realm Bait Sword",
                "EPIC",
                "Weapon",
                "Sword",
                600_000,
                False,
                None,
                None,
            ),
            # 9,999,999g TSM wall junk across 20 realms with 0 vanishings (MUST be rejected!)
            (
                83794,
                "Gold-Cap TSM Wall Transmog",
                "UNCOMMON",
                "Armor",
                "Cloth",
                10_000,
                False,
                None,
                None,
            ),
        ]
        await repo.upsert_items(
            [
                {
                    "item_id": iid,
                    "name": name,
                    "quality": qual,
                    "item_class": icls,
                    "item_subclass": isub,
                    "inventory_type": "",
                    "item_level": 80,
                    "sell_price_copper": sell_c,
                    "purchase_price_copper": sell_c * 4,
                    "is_stackable": is_comm,
                    "is_commodity": is_comm,
                    "craft_tier": tier,
                    "base_item_name": base,
                    "icon_url": "",
                }
                for iid, name, qual, icls, isub, sell_c, is_comm, tier, base in demo_items
            ]
        )

        # 3. Recipes (Alchemy Flask & Potion with R2 -> R3 concentration!)
        await repo.upsert_recipes(
            [
                {
                    "recipe_id": 430590,
                    "profession_id": 171,
                    "profession_name": "Alchemy",
                    "skill_tier_id": 2871,
                    "skill_tier_name": "Khaz Algar Alchemy",
                    "name": "Flask of Tempered Versatility",
                    "crafted_item_id": 212276,
                    "crafted_item_id_r1": None,
                    "crafted_item_id_r2": 212276,
                    "crafted_item_id_r3": 212277,
                    "crafted_qty_min": 2.0,
                    "crafted_qty_max": 2.0,
                    "concentration_cost": 140,
                    "has_unquantified_slots": False,
                    "unquantified_slot_names": [],
                },
                {
                    "recipe_id": 430595,
                    "profession_id": 171,
                    "profession_name": "Alchemy",
                    "skill_tier_id": 2871,
                    "skill_tier_name": "Khaz Algar Alchemy",
                    "name": "Tempered Potion",
                    "crafted_item_id": 212264,
                    "crafted_item_id_r1": None,
                    "crafted_item_id_r2": 212264,
                    "crafted_item_id_r3": 212265,
                    "crafted_qty_min": 5.0,
                    "crafted_qty_max": 5.0,
                    "concentration_cost": 120,
                    "has_unquantified_slots": False,
                    "unquantified_slot_names": [],
                },
            ],
            [
                {"recipe_id": 430590, "item_id": 210796, "quantity": 6, "is_optional": False},
                {"recipe_id": 430590, "item_id": 210802, "quantity": 4, "is_optional": False},
                {"recipe_id": 430590, "item_id": 211806, "quantity": 2, "is_optional": False},
                {"recipe_id": 430595, "item_id": 210796, "quantity": 4, "is_optional": False},
                {"recipe_id": 430595, "item_id": 210802, "quantity": 2, "is_optional": False},
                {"recipe_id": 430595, "item_id": 211806, "quantity": 5, "is_optional": False},
            ],
        )

        # 4. Deterministic Shuffle Rule (Weavercloth vendor bracer shuffle!)
        await repo.upsert_shuffle_rule(
            ShuffleRuleInput(
                slug="weavercloth-bracer-vendor",
                name="Weavercloth Bracer NPC Vendor Shuffle",
                rule_type="vendor_craft",
                input_item_id=222808,
                input_qty=5,
                fixed_vendor_copper=420_000,  # 42g vendor value
                extra_copper_cost=10_000,  # 1g spool thread
                notes="Buy Weavercloth <= 8g, craft bracers, vendor for 42g risk-free.",
            )
        )

        # 5. Synthesize 14 days of 3-hourly snapshots with realistic EU raid-night cycles
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        # Base prices in copper (10,000 = 1g)
        commodity_profiles: dict[int, tuple[int, float, int, float]] = {
            # item_id: (base_copper, raid_peak_mult, avg_units_per_slot, current_discount_mult)
            210796: (220_000, 1.06, 900, 0.96),  # Mycobloom ~22g
            210802: (340_000, 1.08, 650, 0.95),  # Blessing Blossom ~34g
            211806: (90_000, 1.04, 1500, 0.98),  # Gilded Vial ~9g
            210931: (480_000, 1.15, 700, 0.80),  # Bismuth ~48g, currently dipped 20%!
            222808: (
                68_000,
                1.03,
                1800,
                0.95,
            ),  # Weavercloth ~6.8g (profitable for 42g vendor shuffle!)
            212276: (1_450_000, 1.14, 180, 0.96),  # Flask R2 ~145g
            212277: (3_150_000, 1.24, 240, 0.83),  # Flask R3 ~315g, huge Wed/Thu/Sun raid surge!
            212264: (380_000, 1.12, 400, 0.94),  # Tempered Potion R2 ~38g
            212265: (
                860_000,
                1.22,
                520,
                0.81,
            ),  # Tempered Potion R3 ~86g, raid surge + current dip!
            219999: (2_500_000, 1.05, 4, 0.60),  # Suspicious thin item (few trades, high HHI)
            220500: (100_000, 1.00, 120, 0.95),  # Undersold Vendor Silk ~9.5g < 12g vendor floor!
        }

        total_slots = 14 * 8  # every 3 hours for 14 days
        for slot in range(total_slots):
            bucket = now - timedelta(hours=(total_slots - 1 - slot) * 3)
            is_last = slot == total_slots - 1
            is_raid_peak = bucket.weekday() in (2, 3, 6)  # Wed, Thu, Sun
            hourly_rows: list[CommodityHourlyRow] = []
            proven_rows: list[ProvenSaleBucketRow] = []

            for iid, (base_c, peak_m, avg_u, cur_disc) in commodity_profiles.items():
                mult = peak_m if is_raid_peak else 0.95
                if is_last:
                    mult = cur_disc
                jitter = rng.uniform(0.95, 1.05)
                center = int(round(base_c * mult * jitter))
                min_c = int(center * 0.97)
                p50_c = int(center * 1.04)
                p90_c = int(center * 1.18)
                hhi = 0.78 if iid == 219999 else round(rng.uniform(0.06, 0.19), 4)
                cost10 = int(min_c * (1.25 if iid == 219999 else 1.01))
                cost100 = None if iid == 219999 else int(min_c * 1.03)
                cost1000 = None if iid == 219999 else int(min_c * 1.08)

                # Generate Tier-1 proven partial-stack sales
                if iid == 219999 and slot % 20 != 0:
                    t1_trades, t1_units = 0, 0
                    t1_min = t1_p50 = t1_max = None
                else:
                    t1_trades = 1 if iid == 219999 else rng.randint(2, 6)
                    t1_units = max(1, int(avg_u * rng.uniform(0.6, 1.4)))
                    t1_p50 = center
                    t1_min = int(center * 0.96)
                    t1_max = int(center * 1.05)
                    proven_rows.append(
                        ProvenSaleBucketRow(
                            bucket_at=bucket,
                            item_id=iid,
                            unit_price_copper=t1_p50,
                            trade_count=t1_trades,
                            units_sold=t1_units,
                        )
                    )

                hourly_rows.append(
                    CommodityHourlyRow(
                        bucket_at=bucket,
                        item_id=iid,
                        listing_count=4 if iid == 219999 else rng.randint(45, 220),
                        total_qty=18 if iid == 219999 else rng.randint(4000, 35000),
                        min_copper=min_c,
                        p10_copper=int(center * 0.99),
                        p25_copper=int(center * 1.01),
                        p50_copper=p50_c,
                        p75_copper=int(center * 1.10),
                        p90_copper=p90_c,
                        depth_5pct_qty=8 if iid == 219999 else rng.randint(250, 2500),
                        depth_10pct_qty=12 if iid == 219999 else rng.randint(600, 6000),
                        cost_buy_10_copper=cost10,
                        cost_buy_100_copper=cost100,
                        cost_buy_1000_copper=cost1000,
                        hhi_concentration=hhi,
                        has_prev_snapshot=slot > 0,
                        t1_sales_count=t1_trades,
                        t1_units_sold=t1_units,
                        t1_min_copper=t1_min,
                        t1_p50_copper=t1_p50,
                        t1_max_copper=t1_max,
                        t2_clearing_count=rng.randint(1, 5) if t1_trades else 0,
                        t2_units_cleared=int(t1_units * 0.4) if t1_trades else 0,
                        t2_p50_copper=t1_min,
                        t3_disappeared_count=rng.randint(0, 3),
                        t3_disappeared_units=rng.randint(0, 80),
                        cancel_repost_count=rng.randint(1, 8),
                        t4_short_expired_count=rng.randint(0, 4),
                    )
                )

            await repo.record_commodity_snapshot(
                CommodityDiffResult(
                    hourly_rows=hourly_rows,
                    proven_sales=proven_rows,
                    next_state=[],
                    total_auctions=sum(r.listing_count for r in hourly_rows),
                    total_t1_sales=sum(r.trade_count for r in proven_rows),
                    total_t1_units=sum(r.units_sold for r in proven_rows),
                ),
                last_modified=bucket,
                last_modified_raw=bucket.strftime("%a, %d %b %Y %H:%M:%S GMT"),
            )

        # 6. Seed 20 EU connected realms with cross-realm Warband Bank arbitrage opportunities
        for idx, (rid, _name, _loc) in enumerate(DEMO_EU_REALMS):
            # Mecha-Mogul Mk2: EU median ~145,000g, cheap on Silvermoon (idx=0) at 82,000g!
            mogul_price = 820_000_000 if idx == 0 else int(rng.uniform(128_000, 172_000) * 10_000)
            # Cinderbee pet: EU median ~38,000g, cheap on Draenor (idx=1) at 19,500g!
            pet_price = 195_000_000 if idx == 1 else int(rng.uniform(33_000, 46_000) * 10_000)
            # Pattern: Duskweave Bag: EU median ~19,000g, cheap on Kazzak (idx=2) at 10,500g!
            pat_price = 105_000_000 if idx == 2 else int(rng.uniform(16_000, 24_000) * 10_000)

            rows = [
                RealmItemCurrentRow(
                    connected_realm_id=rid,
                    item_id=161134,
                    variant_key="base",
                    bucket_at=now,
                    min_buyout_copper=mogul_price,
                    p50_buyout_copper=int(mogul_price * 1.06),
                    listing_count=rng.randint(2, 6),
                    total_qty=rng.randint(2, 6),
                    cheapest_auction_id=100_000 + rid,
                    min_time_left="VERY_LONG",
                    t3_disappeared_last_hour=1 if idx % 5 == 0 else 0,
                    cancel_repost_last_hour=1 if idx == 10 else 0,
                ),
                RealmItemCurrentRow(
                    connected_realm_id=rid,
                    item_id=223501,
                    variant_key="pet:4412:q3:l25",
                    bucket_at=now,
                    min_buyout_copper=pet_price,
                    p50_buyout_copper=int(pet_price * 1.08),
                    listing_count=rng.randint(3, 9),
                    total_qty=rng.randint(3, 9),
                    cheapest_auction_id=200_000 + rid,
                    min_time_left="LONG",
                    t3_disappeared_last_hour=1 if idx % 4 == 0 else 0,
                    cancel_repost_last_hour=1 if idx == 12 else 0,
                ),
                RealmItemCurrentRow(
                    connected_realm_id=rid,
                    item_id=225900,
                    variant_key="base",
                    bucket_at=now,
                    min_buyout_copper=pat_price,
                    p50_buyout_copper=int(pat_price * 1.05),
                    listing_count=rng.randint(2, 5),
                    total_qty=rng.randint(2, 5),
                    cheapest_auction_id=300_000 + rid,
                    min_time_left="VERY_LONG",
                    t3_disappeared_last_hour=0,
                    cancel_repost_last_hour=2 if idx % 3 == 0 else 0,
                ),
            ]
            # 9,999,999g TSM wall across all 20 realms, 0 vanishings -> MUST be rejected!
            rows.append(
                RealmItemCurrentRow(
                    connected_realm_id=rid,
                    item_id=83794,
                    variant_key="base",
                    bucket_at=now,
                    min_buyout_copper=450_000 if idx == 0 else 99_999_990_000,
                    p50_buyout_copper=450_000 if idx == 0 else 99_999_990_000,
                    listing_count=1,
                    total_qty=1,
                    cheapest_auction_id=500_000 + rid,
                    min_time_left="VERY_LONG",
                    t3_disappeared_last_hour=0,
                    cancel_repost_last_hour=0,
                )
            )
            # Dead-realm spoofed item only on 2 realms (should be rejected by anti-spoofing!)
            if idx in (0, 1):
                rows.append(
                    RealmItemCurrentRow(
                        connected_realm_id=rid,
                        item_id=229999,
                        variant_key="base",
                        bucket_at=now,
                        min_buyout_copper=10_000_000 if idx == 0 else 5_000_000_000,
                        p50_buyout_copper=10_000_000 if idx == 0 else 5_000_000_000,
                        listing_count=1,
                        total_qty=1,
                        cheapest_auction_id=400_000 + rid,
                        min_time_left="VERY_LONG",
                        t3_disappeared_last_hour=0,
                        cancel_repost_last_hour=0,
                    )
                )

            # Seed realistic 14d non-expired vanishings ONLY for genuine liquid items
            disappearances: list[RealmDisappearanceRow] = []
            if idx % 2 == 0:
                disappearances.append(
                    RealmDisappearanceRow(
                        bucket_at=now - timedelta(days=idx % 7 + 1),
                        connected_realm_id=rid,
                        item_id=161134,
                        variant_key="base",
                        buyout_copper=int(rng.uniform(135_000, 158_000) * 10_000),
                        disappeared_count=1,
                    )
                )
            if idx % 2 == 1:
                disappearances.append(
                    RealmDisappearanceRow(
                        bucket_at=now - timedelta(days=idx % 7 + 1),
                        connected_realm_id=rid,
                        item_id=223501,
                        variant_key="pet:4412:q3:l25",
                        buyout_copper=int(rng.uniform(35_000, 42_000) * 10_000),
                        disappeared_count=1,
                    )
                )

            await repo.record_realm_snapshot(
                rid,
                RealmDiffResult(
                    current_rows=rows,
                    disappearances=disappearances,
                    next_state=[],
                    total_auctions=len(rows) * 3,
                ),
                last_modified=now,
                last_modified_raw=now.strftime("%a, %d %b %Y %H:%M:%S GMT"),
            )

        await repo.rollup_eu_realm_hourly(now)
    finally:
        await pools.close()


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Run ha-wow-ah locally with embedded pgserver")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=REPO_ROOT / "data" / "local_dev",
        help="Persistent gitignored directory for pgdata, vault, and active state",
    )
    parser.add_argument(
        "--seed-demo",
        action="store_true",
        help="Seed 14-day synthetic Retail EU market data covering all 4 strategies",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--ingress-port", type=int, default=8109)
    parser.add_argument("--agent-port", type=int, default=8180)
    args = parser.parse_args()

    pgdata = args.state_dir / "pgdata"
    app_data = args.state_dir / "app_data"
    pgdata.mkdir(parents=True, exist_ok=True)
    app_data.mkdir(parents=True, exist_ok=True)

    print(f"[dev_local] Starting embedded PostgreSQL in {pgdata} ...")
    server = pgserver.get_server(pgdata, cleanup_mode="stop")
    try:
        pm = server.get_postmaster_info()
        assert pm is not None
        host = str(pm.socket_dir) if pm.socket_dir else (pm.hostname or "127.0.0.1")
        port = int(pm.port or 5432)

        _bootstrap_roles(server)

        os.environ.update(
            {
                "HA_WOW_AH_DATA_DIR": str(app_data),
                "HA_WOW_AH_DB_HOST": host,
                "HA_WOW_AH_DB_PORT": str(port),
                "HA_WOW_AH_DB_NAME": "wow_ah",
                "HA_WOW_AH_DB_INGESTOR_USER": "ha_wow_ah_ingestor",
                "HA_WOW_AH_DB_INGESTOR_PASSWORD": DEV_INGESTOR_PW,
                "HA_WOW_AH_DB_AGENT_USER": "ha_wow_ah_agent_api",
                "HA_WOW_AH_DB_AGENT_PASSWORD": DEV_AGENT_PW,
                "HA_WOW_AH_INGRESS_HOST": args.host,
                "HA_WOW_AH_INGRESS_PORT": str(args.ingress_port),
                "HA_WOW_AH_AGENT_HOST": args.host,
                "HA_WOW_AH_AGENT_PORT": str(args.agent_port),
                "HA_WOW_AH_DEV_MODE": "true",
                # Skip background polling in synthetic demo without Blizzard creds
                "HA_WOW_AH_SYNC_COMMODITIES": "false" if args.seed_demo else "true",
                "HA_WOW_AH_SYNC_REALMS": "false" if args.seed_demo else "true",
            }
        )

        settings = load_settings()
        applied = run_migrations(settings)
        print(f"[dev_local] Migrations ready (applied: {applied or 'up-to-date'})")

        if args.seed_demo:
            asyncio.run(seed_demo_data(settings))
            print("[dev_local] Seeded 14d synthetic EU commodities, recipes, shuffles & 20 realms")

        print(f"[dev_local] Ingress UI         : http://{args.host}:{args.ingress_port}/")
        print(f"[dev_local] Agent REST Docs    : http://{args.host}:{args.agent_port}/api/v1/docs")
        print(f"[dev_local] Agent MCP Endpoint : http://{args.host}:{args.agent_port}/mcp")
        print("[dev_local] Press Ctrl+C to stop cleanly.")
        asyncio.run(run_services())
    finally:
        server.cleanup()


if __name__ == "__main__":
    main()
