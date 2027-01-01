"""Isolated Scoped Agent REST + MCP ASGI app (:8180, strictly read-only DB role)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.agent_mcp import build_agent_mcp_server
from app.characters.lua_parser import MAX_LUA_BYTES, LuaParseError, parse_companion_db
from app.db.repositories import IngestorRepository, MarketReadRepository
from app.security.auth import AgentBearerAuthMiddleware
from app.security.vault import AgentTokenManager, CompanionTokenManager


class _McpPathNormalizer:
    """Serve MCP directly on both /mcp and /mcp/ without 307 redirects."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") == "/mcp/":
            scope = {**scope, "path": "/mcp"}
        await self._app(scope, receive, send)


def create_agent_app(
    *,
    read_repo: MarketReadRepository,
    token_manager: AgentTokenManager,
    ingestor_repo: IngestorRepository | None = None,
    companion_token_manager: CompanionTokenManager | None = None,
) -> FastAPI:
    mcp_server = build_agent_mcp_server(read_repo)
    mcp_asgi = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with mcp_server.session_manager.run():
            yield

    app = FastAPI(
        title="ha-wow-ah Scoped Agent API",
        version="0.1.0",
        docs_url="/api/v1/docs",
        openapi_url="/api/v1/openapi.json",
        lifespan=lifespan,
    )
    app.add_middleware(
        AgentBearerAuthMiddleware,
        token_manager=token_manager,
        companion_token_manager=companion_token_manager,
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "surface": "agent_api"}

    @app.get("/api/v1/overview")
    async def overview() -> dict[str, Any]:
        return await read_repo.get_market_overview()

    @app.get("/api/v1/realms")
    async def realms() -> list[dict[str, Any]]:
        return await read_repo.list_connected_realms()

    @app.get("/api/v1/items")
    async def search_items(
        q: str = Query(default="", max_length=120),
        commodities_only: bool = False,
        limit: int = Query(default=25, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        return await read_repo.search_items(query=q, commodities_only=commodities_only, limit=limit)

    @app.get("/api/v1/items/{item_id}/statistics")
    async def item_statistics(
        item_id: int,
        days: int = Query(default=14, ge=1, le=90),
    ) -> dict[str, Any]:
        return await read_repo.get_item_statistics(item_id, days=days)

    @app.get("/api/v1/opportunities/commodity-cycles")
    async def commodity_cycles(
        days: int = Query(default=14, ge=3, le=60),
        min_proven_trades: int = Query(default=12, ge=3, le=500),
        min_median_roi_pct: float = Query(default=8.0, ge=1.0, le=500.0),
        min_batch_profit_gold: int = Query(default=50, ge=1, le=1_000_000),
        limit: int = Query(default=30, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        opps = await read_repo.find_commodity_cycle_opportunities(
            days=days,
            min_proven_trades=min_proven_trades,
            min_median_roi_pct=min_median_roi_pct,
            min_batch_profit_gold=min_batch_profit_gold,
            limit=limit,
        )
        return [o.model_dump(mode="json") for o in opps]

    @app.get("/api/v1/opportunities/crafting")
    async def crafting(
        days: int = Query(default=14, ge=3, le=60),
        resourcefulness_pct: float = Query(default=0.0, ge=0.0, le=60.0),
        multicraft_pct: float = Query(default=0.0, ge=0.0, le=60.0),
        default_concentration_cost: int = Query(default=150, ge=10, le=1000),
        batch_crafts: int = Query(default=10, ge=1, le=500),
        min_proven_trades: int = Query(default=8, ge=3, le=200),
        limit: int = Query(default=30, ge=1, le=100),
    ) -> dict[str, list[dict[str, Any]]]:
        res = await read_repo.find_crafting_opportunities(
            days=days,
            resourcefulness_pct=resourcefulness_pct,
            multicraft_pct=multicraft_pct,
            default_concentration_cost=default_concentration_cost,
            batch_crafts=batch_crafts,
            min_proven_trades=min_proven_trades,
            limit=limit,
        )
        return {
            "crafting": [o.model_dump(mode="json") for o in res["crafting"]],
            "concentration": [o.model_dump(mode="json") for o in res["concentration"]],
        }

    @app.get("/api/v1/crafting/tree-rankings")
    async def crafting_tree_rankings(
        days: int = Query(default=14, ge=3, le=60),
        default_concentration_cost: int = Query(default=150, ge=10, le=1000),
    ) -> dict[str, Any]:
        return await read_repo.get_profession_tree_rankings(
            days=days,
            default_concentration_cost=default_concentration_cost,
        )

    @app.get("/api/v1/opportunities/arbitrage")
    async def arbitrage(
        min_realms: int = Query(default=10, ge=5, le=80),
        min_vanished_sales: int = Query(default=5, ge=2, le=100),
        min_median_profit_gold: int = Query(default=1500, ge=100, le=1_000_000),
        min_roi_pct: float = Query(default=20.0, ge=5.0, le=500.0),
        max_sell_days: int = Query(default=21, ge=3, le=90),
        include_ru_realms: bool = Query(default=False),
        limit: int = Query(default=30, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        opps = await read_repo.find_arbitrage_opportunities(
            min_realms=min_realms,
            min_vanished_sales=min_vanished_sales,
            min_median_profit_gold=min_median_profit_gold,
            min_roi_pct=min_roi_pct,
            max_sell_days=max_sell_days,
            include_ru_realms=include_ru_realms,
            limit=limit,
        )
        return [o.model_dump(mode="json") for o in opps]

    @app.get("/api/v1/realm-sales")
    async def probable_realm_sales(
        min_vanished: int = Query(default=3, ge=1, le=100),
        max_cancel_ratio: float = Query(default=0.35, ge=0.0, le=1.0),
        limit: int = Query(default=40, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        return await read_repo.list_probable_realm_sales(
            min_vanished=min_vanished,
            max_cancel_ratio=max_cancel_ratio,
            limit=limit,
        )

    @app.get("/api/v1/opportunities/hard-floors")
    async def hard_floors(limit: int = Query(default=30, ge=1, le=100)) -> list[dict[str, Any]]:
        opps = await read_repo.find_hard_floor_opportunities(limit=limit)
        return [o.model_dump(mode="json") for o in opps]

    @app.get("/api/v1/characters")
    async def list_characters() -> list[dict[str, Any]]:
        return await read_repo.list_characters()

    @app.get("/api/v1/characters/plans")
    async def character_plans(
        days: int = Query(default=14, ge=3, le=60),
        min_proven_trades: int = Query(default=5, ge=2, le=200),
    ) -> dict[str, Any]:
        return await read_repo.get_character_action_plans(
            days=days, min_proven_trades=min_proven_trades
        )

    @app.get("/api/v1/characters/knowledge-advice")
    async def knowledge_advice(
        days: int = Query(default=14, ge=3, le=60),
        min_proven_trades: int = Query(default=5, ge=2, le=200),
    ) -> list[dict[str, Any]]:
        return await read_repo.get_knowledge_investment_advice(
            days=days, min_proven_trades=min_proven_trades
        )

    @app.get("/api/v1/next-actions")
    async def next_actions(
        days: int = Query(default=14, ge=3, le=60),
        include_ru_realms: bool = Query(default=False),
    ) -> dict[str, Any]:
        return await read_repo.get_next_actions(days=days, include_ru_realms=include_ru_realms)

    @app.post("/api/v1/companion/import")
    async def companion_import(
        lua_file: UploadFile = File(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Dedicated write-only SavedVariables import (authenticated strictly via
        COMPANION_UPLOAD_TOKEN; read-only AGENT_TOKEN is rejected by middleware)."""
        if ingestor_repo is None:
            raise HTTPException(status_code=503, detail="Companion import is not enabled")
        raw_bytes = await lua_file.read(MAX_LUA_BYTES + 1)
        if len(raw_bytes) > MAX_LUA_BYTES:
            raise HTTPException(status_code=413, detail="Uploaded file exceeds 25 MiB limit")
        try:
            chars = parse_companion_db(raw_bytes.decode("utf-8", errors="replace"))
            stats = await ingestor_repo.import_companion_characters(chars)
        except LuaParseError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid Lua file: {exc}") from exc
        return {"status": "ok", **stats}

    app.mount("/", _McpPathNormalizer(mcp_asgi))
    return app
