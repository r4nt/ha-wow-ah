"""Read-only Scoped MCP server exposing statistically rigorous WoW EU AH analytics."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from app.db.repositories import MarketReadRepository

_METHODOLOGY_MD = """# ha-wow-ah Statistical & Anti-Manipulation Methodology

Every price and profit number returned by `ha-wow-ah` is backed by explicit statistical
distributions (`min, p10, p25, p50, p75, p90, iqr, mad, ci95_low, ci95_high, trimmed_mean, n`)
and an explicit `evidence_tier` so neither you nor the user can be tricked by manipulated listings.

## Sale Evidence Tiers (Never Conflated)
1. `hard_floor`: Guaranteed mathematical floor (NPC vendor `sell_price_copper` > AH buyout or
   deterministic vendor craft). Zero market risk, zero AH fee.
2. `tier1_proven_partial`: **100% Proven Sale** on EU commodities. Occurs when the exact same
   `auction_id` persists across consecutive hourly snapshots with `0 < curr_qty < prev_qty`.
   Because WoW does not allow partial auction cancellations, the shrinkage is guaranteed sold
   at `unit_price_copper`.
3. `tier2_clearing_implied`: Commodity auction with `time_left` in (`LONG`, `VERY_LONG`) that
   vanished at a price strictly cheaper than a `tier1_proven_partial` fill in the same hour.
   Recorded separately for transparency; core profit ranges still anchor on Tier 1.
4. `tier3_inferred_disappearance`: Non-expired (`LONG`/`VERY_LONG`) disappearance after filtering
   1-to-1 cancel-repost signatures. Used for non-stackable connected-realm items (mounts, pets,
   BoEs, recipes) where partial-stack proof cannot exist. Always capped in confidence and shown
   with a 95% Wilson CI and cancel-repost ratio.
5. `listing_only`: Ask prices only; zero confirmed sale or disappearance signal.

## Casual Gold-Making Guidelines
- Prefer opportunities where `unit_profit.pessimistic_copper > 0` (profitable even at `p10`
  proven sell price after the 5% AH cut!) and `sample_size >= 20`.
- Always report ranges (`p10 / p50 / p90` and `95% median CI`) rather than a single number.
- Always surface any `manipulation_flags` (`low_sample_size`, `thin_depth`, `high_concentration`,
  `possible_reset_spike`, `cancel_repost_heavy`, `high_deposit_risk`, `sparse_realm_coverage`).
"""


def build_agent_mcp_server(repo: MarketReadRepository) -> MCPServer:
    mcp = MCPServer(
        name="ha-wow-ah-agent",
        instructions=(
            "Read-only WoW Retail EU Auction House analytics MCP server. "
            "Read ha-wow-ah://methodology first. Always report statistical ranges (p10/p50/p90 "
            "and 95% median CI), sample sizes (n), evidence tiers, and manipulation flags."
        ),
    )

    @mcp.resource(
        "ha-wow-ah://methodology",
        name="Statistical & Anti-Manipulation Methodology",
        description="Evidence tiers, order-statistic CIs, and anti-manipulation rules.",
        mime_type="text/markdown",
    )
    def read_methodology() -> str:
        return _METHODOLOGY_MD

    @mcp.tool()
    async def get_market_overview() -> dict[str, Any]:
        """Return EU sync status, tracked item/realm/recipe counts, and 24h/14d proven sales."""
        return await repo.get_market_overview()

    @mcp.tool()
    async def search_items(
        query: Annotated[str, Field(max_length=120)] = "",
        commodities_only: bool = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> list[dict[str, Any]]:
        """Search items by name or numeric item_id with latest price and 14d Tier-1 trade counts."""
        return await repo.search_items(query=query, commodities_only=commodities_only, limit=limit)

    @mcp.tool()
    async def get_item_statistics(
        item_id: Annotated[int, Field(gt=0)],
        days: Annotated[int, Field(ge=1, le=90)] = 14,
    ) -> dict[str, Any]:
        """Full statistical breakdown for one item: Tier-1 proven sales distribution, 95% CI,
        evidence breakdown (T1/T2/T3/cancel-reposts/T4), weekday seasonality, and EU realms."""
        return await repo.get_item_statistics(item_id, days=days)

    @mcp.tool()
    async def find_commodity_cycle_opportunities(
        days: Annotated[int, Field(ge=3, le=60)] = 14,
        min_proven_trades: Annotated[int, Field(ge=3, le=500)] = 12,
        min_median_roi_pct: Annotated[float, Field(ge=1.0, le=500.0)] = 8.0,
        min_batch_profit_gold: Annotated[int, Field(ge=1, le=1_000_000)] = 50,
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> list[dict[str, Any]]:
        """Find commodity dip-buy and EU raid-night/weekly cycle opportunities backed strictly by
        Tier-1 proven partial-stack sales."""
        opps = await repo.find_commodity_cycle_opportunities(
            days=days,
            min_proven_trades=min_proven_trades,
            min_median_roi_pct=min_median_roi_pct,
            min_batch_profit_gold=min_batch_profit_gold,
            limit=limit,
        )
        return [o.model_dump(mode="json") for o in opps]

    @mcp.tool()
    async def find_crafting_opportunities(
        days: Annotated[int, Field(ge=3, le=60)] = 14,
        resourcefulness_pct: Annotated[float, Field(ge=0.0, le=60.0)] = 0.0,
        multicraft_pct: Annotated[float, Field(ge=0.0, le=60.0)] = 0.0,
        default_concentration_cost: Annotated[int, Field(ge=10, le=1000)] = 150,
        batch_crafts: Annotated[int, Field(ge=1, le=500)] = 10,
        min_proven_trades: Annotated[int, Field(ge=3, le=200)] = 8,
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return both standard crafting and Concentration (gold/point) profit ranges backed by
        Tier-1 proven partial-stack sales."""
        res = await repo.find_crafting_opportunities(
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

    @mcp.tool()
    async def get_profession_tree_rankings(
        days: Annotated[int, Field(ge=3, le=60)] = 14,
        default_concentration_cost: Annotated[int, Field(ge=10, le=1000)] = 150,
    ) -> dict[str, Any]:
        """Rank crafting professions and specialization trees by live EU Tier-1 proven T1->T2
        Concentration spreads (p25/p50/p75) and real EU daily proven gold turnover."""
        return await repo.get_profession_tree_rankings(
            days=days,
            default_concentration_cost=default_concentration_cost,
        )

    @mcp.tool()
    async def find_arbitrage_opportunities(
        min_realms: Annotated[int, Field(ge=5, le=80)] = 10,
        min_vanished_sales: Annotated[int, Field(ge=2, le=100)] = 5,
        min_median_profit_gold: Annotated[int, Field(ge=100, le=1_000_000)] = 1500,
        min_roi_pct: Annotated[float, Field(ge=5.0, le=500.0)] = 20.0,
        max_sell_days: Annotated[int, Field(ge=3, le=90)] = 21,
        include_ru_realms: bool = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> list[dict[str, Any]]:
        """Find EU Cross-Realm Warband Bank arbitrage strictly backed by vanished-listing prices
        across multiple EU realms (excludes ruRU realms by default, caps batch size to realistic
        per-realm clear time <= max_sell_days, and gates on gold/week velocity)."""
        opps = await repo.find_arbitrage_opportunities(
            min_realms=min_realms,
            min_vanished_sales=min_vanished_sales,
            min_median_profit_gold=min_median_profit_gold,
            min_roi_pct=min_roi_pct,
            max_sell_days=max_sell_days,
            include_ru_realms=include_ru_realms,
            limit=limit,
        )
        return [o.model_dump(mode="json") for o in opps]

    @mcp.tool()
    async def list_probable_realm_sales(
        min_vanished: Annotated[int, Field(ge=1, le=100)] = 3,
        max_cancel_ratio: Annotated[float, Field(ge=0.0, le=1.0)] = 0.35,
        limit: Annotated[int, Field(ge=1, le=100)] = 30,
    ) -> list[dict[str, Any]]:
        """List non-commodity EU items with clean probable sales (low 14d cancel-repost ratio),
        vanished price ranges, observed list hours before sale, and Little's Law expected days."""
        return await repo.list_probable_realm_sales(
            min_vanished=min_vanished,
            max_cancel_ratio=max_cancel_ratio,
            limit=limit,
        )

    @mcp.tool()
    async def find_hard_floor_opportunities(
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> list[dict[str, Any]]:
        """Find risk-free NPC vendor-price floors and deterministic shuffle conversions."""
        opps = await repo.find_hard_floor_opportunities(limit=limit)
        return [o.model_dump(mode="json") for o in opps]

    @mcp.tool()
    async def list_connected_realms() -> list[dict[str, Any]]:
        """List all tracked EU connected realms with their latest AH sync status."""
        return await repo.list_connected_realms()

    @mcp.tool()
    async def list_characters() -> list[dict[str, Any]]:
        """List imported WoW characters and their professions, Concentration, and unspent KP."""
        return await repo.list_characters()

    @mcp.tool()
    async def get_character_action_plans(
        days: Annotated[int, Field(ge=3, le=60)] = 14,
        min_proven_trades: Annotated[int, Field(ge=2, le=200)] = 5,
    ) -> dict[str, Any]:
        """Return live regenerated Concentration per alt, immediate best crafts (p10/p50/p90),
        near-cap alerts, and copyable Auctionator/TSM reagent shopping lists."""
        return await repo.get_character_action_plans(days=days, min_proven_trades=min_proven_trades)

    @mcp.tool()
    async def get_knowledge_investment_advice(
        days: Annotated[int, Field(ge=3, le=60)] = 14,
        min_proven_trades: Annotated[int, Field(ge=2, le=200)] = 5,
    ) -> list[dict[str, Any]]:
        """Rank unmaxed Knowledge Point specialization nodes per character profession anchored
        to live EU Tier-1 proven partial-stack sales."""
        return await repo.get_knowledge_investment_advice(
            days=days, min_proven_trades=min_proven_trades
        )

    @mcp.tool()
    async def get_next_actions(
        days: Annotated[int, Field(ge=3, le=60)] = 14,
        include_ru_realms: bool = False,
    ) -> dict[str, Any]:
        """Return prioritized missing-data profession scan queue (ranked by live EU T2 turnover)
        and high-value recipe acquisition guide (where to obtain, live EU AH scroll cost,
        and Easy/Moderate/Hard difficulty)."""
        return await repo.get_next_actions(days=days, include_ru_realms=include_ru_realms)

    return mcp
