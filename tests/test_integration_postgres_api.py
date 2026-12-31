"""End-to-end integration tests against real embedded PostgreSQL (pgserver)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pgserver
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from scripts.dev_local import seed_demo_data

from app.api.agent_rest import create_agent_app
from app.api.ingress_ui import create_ingress_app
from app.blizzard.client import BlizzardClient
from app.config import Settings
from app.db.migrate import run_migrations
from app.db.pool import DualRolePools
from app.db.repositories import IngestorRepository, MarketReadRepository
from app.ha.supervisor import HASupervisorClient
from app.ingestion.state_store import ActiveAuctionStateStore
from app.scheduler.runner import MarketSyncOrchestrator
from app.security.vault import AgentTokenManager, BlizzardCredentialStore, SecretVault


@pytest.fixture(scope="module")
def pg_settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    root = tmp_path_factory.mktemp("ha_wow_ah_pg")
    pgdata = root / "pgdata"
    app_data = root / "app_data"
    pgdata.mkdir()
    app_data.mkdir()

    server = pgserver.get_server(pgdata, cleanup_mode="delete")
    pm = server.get_postmaster_info()
    assert pm is not None
    host = str(pm.socket_dir) if pm.socket_dir else (pm.hostname or "127.0.0.1")
    port = int(pm.port or 5432)

    with psycopg.connect(server.get_uri(database="postgres"), autocommit=True) as conn:
        for role, attrs, pw in (
            ("ha_wow_ah_ingestor", "LOGIN CREATEDB", "test_ing_pw"),
            ("ha_wow_ah_agent_api", "LOGIN", "test_agt_pw"),
        ):
            conn.execute(
                sql.SQL("CREATE ROLE {} " + attrs + " PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(pw)
                )
            )

    cfg = Settings(
        data_dir=app_data,
        db_host=host,
        db_port=port,
        db_name="wow_ah",
        db_ingestor_user="ha_wow_ah_ingestor",
        db_ingestor_password="test_ing_pw",
        db_agent_user="ha_wow_ah_agent_api",
        db_agent_password="test_agt_pw",
        blizzard_region="eu",
        blizzard_locale="en_GB",
        sync_commodities_enabled=False,
        sync_connected_realms_enabled=False,
        poll_interval_minutes=15,
        realm_sync_concurrency=4,
        metadata_refresh_hours=24,
        retention_days_hourly=90,
        retention_days_proven_sales=90,
        ingress_host="127.0.0.1",
        ingress_port=8109,
        agent_host="127.0.0.1",
        agent_port=8180,
        log_level="warning",
        dev_mode=True,
        supervisor_token="",
    )
    applied = run_migrations(cfg, max_wait_sec=15.0)
    assert applied == [
        "0001_initial_schema",
        "0002_realm_disappearances",
        "0003_recipe_slots_and_tiers",
        "0004_characters_and_knowledge",
        "0005_sale_list_time",
        "0006_realm_bulk_depth",
        "0007_recipe_acquisition",
    ]
    # Running migrations a second time is idempotent
    assert run_migrations(cfg, max_wait_sec=15.0) == []

    asyncio.run(seed_demo_data(cfg))
    yield cfg
    server.cleanup()


def test_agent_db_role_is_strictly_read_only(pg_settings: Settings) -> None:
    with psycopg.connect(pg_settings.agent_dsn) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM wow_ah.items").fetchone()
        assert cnt is not None and cnt[0] > 0

        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM wow_ah.items")
        conn.rollback()

        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO wow_ah.shuffle_rules "
                "(slug, name, rule_type, input_item_id, input_qty) "
                "VALUES ('bad', 'Bad', 'vendor_craft', 1, 1)"
            )
        conn.rollback()


async def test_ingress_ui_and_agent_rest_mcp_end_to_end(
    pg_settings: Settings, tmp_path: Path
) -> None:
    pools = DualRolePools(pg_settings)
    await pools.open()
    try:
        vault = SecretVault(tmp_path / "vault")
        token_mgr = AgentTokenManager(vault.scoped(AgentTokenManager.NAMESPACE))
        cred_store = BlizzardCredentialStore(vault.scoped(BlizzardCredentialStore.NAMESPACE))
        state_store = ActiveAuctionStateStore(":memory:")
        ingestor_repo = IngestorRepository(pools)
        ingress_read = MarketReadRepository(pools.ingestor_conn)
        agent_read = MarketReadRepository(pools.agent_conn)
        blizzard = BlizzardClient(cred_store)
        ha_client = HASupervisorClient(pg_settings)
        orchestrator = MarketSyncOrchestrator(
            settings=pg_settings,
            blizzard=blizzard,
            ingestor_repo=ingestor_repo,
            read_repo=ingress_read,
            state_store=state_store,
            ha_client=ha_client,
        )

        # Verify all 4 analytics pipelines return real seeded opportunities via read-only agent role
        overview = await agent_read.get_market_overview()
        assert overview["counts"]["proven_trades_14d"] > 100
        assert overview["counts"]["known_connected_realms"] == 20
        assert overview["timescaledb"]["enabled"] is False  # plain pgserver fallback

        # Verify unified daily evidence view is readable by agent role & prune_old_history works
        async with pools.agent_conn() as conn:
            daily_rows = await (
                await conn.execute(
                    "SELECT * FROM wow_ah.v_commodity_daily_evidence WHERE item_id = 212277"
                )
            ).fetchall()
            assert len(daily_rows) >= 10
            assert sum(int(r["t1_units_sold"]) for r in daily_rows) > 0

        prune_res = await ingestor_repo.prune_old_history(hourly_days=90, proven_sales_days=90)
        assert prune_res["mode"] == "postgres_delete"

        # Verify consecutive-ID Midnight tier reconciliation ignores non-consecutive duplicates
        await ingestor_repo.upsert_items(
            [
                {
                    "item_id": 271889,
                    "name": "Alluring Nostrum",
                    "quality": "COMMON",
                    "item_class": "Consumable",
                    "item_subclass": "Potion",
                    "inventory_type": "",
                    "item_level": 80,
                    "sell_price_copper": 1000,
                    "purchase_price_copper": 4000,
                    "is_stackable": True,
                    "is_commodity": True,
                    "craft_tier": None,
                    "base_item_name": None,
                    "icon_url": "",
                },
                {
                    "item_id": 271890,
                    "name": "Alluring Nostrum",
                    "quality": "COMMON",
                    "item_class": "Consumable",
                    "item_subclass": "Potion",
                    "inventory_type": "",
                    "item_level": 80,
                    "sell_price_copper": 1000,
                    "purchase_price_copper": 4000,
                    "is_stackable": True,
                    "is_commodity": True,
                    "craft_tier": None,
                    "base_item_name": None,
                    "icon_url": "",
                },
                # Midnight reversed-ID Flask: lower item_id (241322) has HIGHER ilvl (295=T2)
                {
                    "item_id": 241322,
                    "name": "Flask of the Magisters",
                    "quality": "COMMON",
                    "item_class": "Consumable",
                    "item_subclass": "Flasks & Phials",
                    "inventory_type": "",
                    "item_level": 295,
                    "sell_price_copper": 1000,
                    "purchase_price_copper": 4000,
                    "is_stackable": True,
                    "is_commodity": True,
                    "craft_tier": None,
                    "base_item_name": None,
                    "icon_url": "",
                },
                {
                    "item_id": 241323,
                    "name": "Flask of the Magisters",
                    "quality": "COMMON",
                    "item_class": "Consumable",
                    "item_subclass": "Flasks & Phials",
                    "inventory_type": "",
                    "item_level": 278,
                    "sell_price_copper": 1000,
                    "purchase_price_copper": 4000,
                    "is_stackable": True,
                    "is_commodity": True,
                    "craft_tier": None,
                    "base_item_name": None,
                    "icon_url": "",
                },
                {
                    "item_id": 155610,
                    "name": "Stinging Nettle",
                    "quality": "COMMON",
                    "item_class": "Tradeskill",
                    "item_subclass": "Herb",
                    "inventory_type": "",
                    "item_level": 45,
                    "sell_price_copper": 100,
                    "purchase_price_copper": 400,
                    "is_stackable": True,
                    "is_commodity": True,
                    "craft_tier": None,
                    "base_item_name": None,
                    "icon_url": "",
                },
                {
                    "item_id": 284577,
                    "name": "Stinging Nettle",
                    "quality": "COMMON",
                    "item_class": "Tradeskill",
                    "item_subclass": "Herb",
                    "inventory_type": "",
                    "item_level": 45,
                    "sell_price_copper": 100,
                    "purchase_price_copper": 400,
                    "is_stackable": True,
                    "is_commodity": True,
                    "craft_tier": None,
                    "base_item_name": None,
                    "icon_url": "",
                },
            ]
        )
        await ingestor_repo.upsert_recipes(
            [
                {
                    "recipe_id": 58278,
                    "profession_id": 171,
                    "profession_name": "Alchemy",
                    "skill_tier_id": 2900,
                    "skill_tier_name": "Midnight Alchemy",
                    "name": "Alluring Nostrum",
                    "crafted_item_id": None,
                    "crafted_item_id_r1": None,
                    "crafted_item_id_r2": None,
                    "crafted_item_id_r3": None,
                    "crafted_qty_min": 1.0,
                    "crafted_qty_max": 1.0,
                    "concentration_cost": None,
                    "has_unquantified_slots": True,
                    "unquantified_slot_names": ["Sunglass Vial"],
                }
            ],
            [],
        )
        rec_stats = await ingestor_repo.reconcile_craft_tiers_and_recipes()
        assert rec_stats["items_tiered"] == 4
        assert rec_stats["tiered_recipes_linked"] == 1
        async with pools.agent_conn() as conn:
            tiers = {
                int(r["item_id"]): r["craft_tier"]
                for r in await (
                    await conn.execute(
                        "SELECT item_id, craft_tier FROM wow_ah.items "
                        "WHERE item_id IN (271889, 271890, 241322, 241323, 155610, 284577)"
                    )
                ).fetchall()
            }
            assert tiers == {
                271889: 1,
                271890: 2,
                241323: 1,  # ilvl 278 = T1 even though item_id is higher!
                241322: 2,  # ilvl 295 = T2!
                155610: None,
                284577: None,
            }
            rec_row = await (
                await conn.execute(
                    "SELECT crafted_item_id_r1, crafted_item_id_r2 "
                    "FROM wow_ah.recipes WHERE recipe_id = 58278"
                )
            ).fetchone()
            assert rec_row is not None
            assert (rec_row["crafted_item_id_r1"], rec_row["crafted_item_id_r2"]) == (
                271889,
                271890,
            )

        cycles = await agent_read.find_commodity_cycle_opportunities()
        assert len(cycles) >= 1
        assert cycles[0].sell_distribution.ci95_low_copper is not None

        craft_res = await agent_read.find_crafting_opportunities()
        assert len(craft_res["concentration"]) >= 1

        arb = await agent_read.find_arbitrage_opportunities()
        assert len(arb) >= 1
        # Spoofed 2-realm bait (229999) & 9,999,999g TSM wall (83794) MUST be excluded!
        assert all(o.item_id not in (229999, 83794) for o in arb)

        floors = await agent_read.find_hard_floor_opportunities()
        assert len(floors) >= 2

        # Verify Ingress UI routes render cleanly with CSP
        ingress_app = create_ingress_app(
            settings=pg_settings,
            ingestor_repo=ingestor_repo,
            read_repo=ingress_read,
            orchestrator=orchestrator,
            blizzard=blizzard,
            cred_store=cred_store,
            token_manager=token_mgr,
        )
        # Verify Agent REST + MCP auth
        agent_app = create_agent_app(read_repo=agent_read, token_manager=token_mgr)
        agent_token = token_mgr.rotate_token()

        import httpx

        transport_ing = httpx.ASGITransport(app=ingress_app)
        async with httpx.AsyncClient(transport=transport_ing, base_url="http://test") as client:
            for path in (
                "/",
                "/next-actions",
                "/commodities",
                "/item/212277",
                "/crafting",
                "/arbitrage",
                "/hard-floors",
                "/setup",
                "/static/app.css",
            ):
                resp = await client.get(path)
                assert resp.status_code == 200, f"GET {path} failed: {resp.status_code}"
                assert "script-src 'none'" in resp.headers.get("Content-Security-Policy", "")
            # Check item detail SVG chart & T1 evidence rendered
            item_html = (await client.get("/item/212277")).text
            assert "<svg" in item_html
            assert "T1 PROVEN" in item_html

        transport_agt = httpx.ASGITransport(app=agent_app)
        async with httpx.AsyncClient(transport=transport_agt, base_url="http://test") as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/api/v1/overview")).status_code == 401
            hdr = {"Authorization": f"Bearer {agent_token}"}
            r_ov = await client.get("/api/v1/overview", headers=hdr)
            assert r_ov.status_code == 200
            assert r_ov.json()["counts"]["known_connected_realms"] == 20

            r_cyc = await client.get("/api/v1/opportunities/commodity-cycles", headers=hdr)
            assert r_cyc.status_code == 200
            assert len(r_cyc.json()) >= 1

            r_fl = await client.get("/api/v1/opportunities/hard-floors", headers=hdr)
            assert r_fl.status_code == 200
            assert len(r_fl.json()) >= 2

        await orchestrator.shutdown()
    finally:
        await pools.close()


def test_agent_mcp_tools_initialize_and_list(pg_settings: Settings, tmp_path: Path) -> None:
    """Verify Streamable HTTP MCP /mcp endpoint responds to initialize + tools/list."""
    vault = SecretVault(tmp_path / "vault_mcp")
    token_mgr = AgentTokenManager(vault.scoped(AgentTokenManager.NAMESPACE))
    token = token_mgr.rotate_token()
    pools = DualRolePools(pg_settings)
    agent_app = create_agent_app(
        read_repo=MarketReadRepository(pools.agent_conn),
        token_manager=token_mgr,
    )
    with TestClient(agent_app) as client:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        init_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        tools_resp = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert tools_resp.status_code == 200
        tool_names = {t["name"] for t in tools_resp.json()["result"]["tools"]}
        assert {
            "get_market_overview",
            "get_item_statistics",
            "find_commodity_cycle_opportunities",
            "find_crafting_opportunities",
            "find_arbitrage_opportunities",
            "find_hard_floor_opportunities",
        }.issubset(tool_names)
