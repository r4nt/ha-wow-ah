"""Domain models with first-class statistical distributions and sale-evidence tiers."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, computed_field

COPPER_PER_SILVER = 100
COPPER_PER_GOLD = 10_000
AH_CUT_FACTOR = 0.95  # 5% Blizzard Auction House fee

# Casual endgame Delve benchmark: ~4 delves/hr (15m each) @ ~4k-10k g/hr -> 7,000g/hr midpoint
CASUAL_DELVE_BASELINE_GOLD_PER_HOUR = 7_000
CASUAL_DELVE_BASELINE_COPPER_PER_MIN = int(
    round(CASUAL_DELVE_BASELINE_GOLD_PER_HOUR * COPPER_PER_GOLD / 60.0)
)


def format_gold(copper: int | float | None) -> str:
    """Format copper integer as human-readable WoW gold string (e.g. '1,245g 50s')."""
    if copper is None:
        return "—"
    sign = "-" if copper < 0 else ""
    abs_c = int(round(abs(copper)))
    gold = abs_c // COPPER_PER_GOLD
    silver = (abs_c % COPPER_PER_GOLD) // COPPER_PER_SILVER
    rem_copper = abs_c % COPPER_PER_SILVER
    if gold >= 100:
        return f"{sign}{gold:,}g"
    if gold > 0:
        return f"{sign}{gold:,}g {silver:02d}s" if silver else f"{sign}{gold:,}g"
    if silver > 0:
        return f"{sign}{silver}s {rem_copper:02d}c" if rem_copper else f"{sign}{silver}s"
    return f"{sign}{rem_copper}c"


class SaleEvidenceTier(StrEnum):
    """Explicit evidentiary certainty for any price or demand signal."""

    HARD_FLOOR = "hard_floor"  # Guaranteed NPC vendor / deterministic mathematical floor
    TIER1_PROVEN_PARTIAL = "tier1_proven_partial"  # Partial stack depletion (100% certain sale)
    TIER2_CLEARING_IMPLIED = "tier2_clearing_implied"  # Cheaper listing cleared below a T1 fill
    TIER3_INFERRED_DISAPPEARANCE = "tier3_inferred_disappearance"  # Non-expired vanish (unproven)
    LISTING_ONLY = "listing_only"  # Ask prices only; zero confirmed sale evidence


class ManipulationFlag(StrEnum):
    """Machine-readable data quality and market-manipulation warnings."""

    LOW_SAMPLE_SIZE = "low_sample_size"
    NO_PROVEN_SALES = "no_proven_sales"
    THIN_DEPTH = "thin_depth"
    HIGH_SPREAD = "high_spread"
    POSSIBLE_RESET_SPIKE = "possible_reset_spike"
    HIGH_CONCENTRATION = "high_concentration"
    CANCEL_REPOST_HEAVY = "cancel_repost_heavy"
    SPARSE_REALM_COVERAGE = "sparse_realm_coverage"
    HIGH_DEPOSIT_RISK = "high_deposit_risk"
    WIDE_CONFIDENCE_INTERVAL = "wide_confidence_interval"


class PriceDistribution(BaseModel):
    """Manipulation-resistant statistical summary of copper prices (ranges, never a point)."""

    n: int = Field(ge=0, description="Number of observations/events")
    total_qty: int = Field(ge=0, default=0, description="Total item units across observations")
    min_copper: int | None = None
    p10_copper: int | None = None
    p25_copper: int | None = None
    p50_copper: int | None = None
    p75_copper: int | None = None
    p90_copper: int | None = None
    max_copper: int | None = None
    iqr_copper: int | None = None
    mad_copper: int | None = None
    ci95_low_copper: int | None = None
    ci95_high_copper: int | None = None
    trimmed_mean_copper: int | None = None
    flags: list[ManipulationFlag] = Field(default_factory=list)

    @property
    def spread_ratio(self) -> float | None:
        if self.iqr_copper is None or not self.p50_copper or self.p50_copper <= 0:
            return None
        return round(self.iqr_copper / self.p50_copper, 4)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            **self.model_dump(mode="json"),
            "spread_ratio": self.spread_ratio,
            "formatted": {
                "p10": format_gold(self.p10_copper),
                "p25": format_gold(self.p25_copper),
                "p50": format_gold(self.p50_copper),
                "p75": format_gold(self.p75_copper),
                "p90": format_gold(self.p90_copper),
                "ci95": (
                    f"{format_gold(self.ci95_low_copper)} – {format_gold(self.ci95_high_copper)}"
                    if self.ci95_low_copper is not None and self.ci95_high_copper is not None
                    else "—"
                ),
            },
        }


class ProfitRange(BaseModel):
    """Range-valued expected profit after 5% AH cut (pessimistic / median / optimistic)."""

    pessimistic_copper: int  # Typically sell_p10 * 0.95 - buy_cost
    median_copper: int  # Typically sell_p50 * 0.95 - buy_cost
    optimistic_copper: int  # Typically sell_p90 * 0.95 - buy_cost
    pessimistic_roi_pct: float | None = None
    median_roi_pct: float | None = None
    optimistic_roi_pct: float | None = None

    def formatted_range(self) -> str:
        return (
            f"{format_gold(self.pessimistic_copper)} / "
            f"{format_gold(self.median_copper)} / "
            f"{format_gold(self.optimistic_copper)}"
        )


class StrategyKind(StrEnum):
    COMMODITY_CYCLE = "commodity_cycle"
    CRAFTING = "crafting"
    CONCENTRATION = "concentration"
    CROSS_REALM_ARBITRAGE = "cross_realm_arbitrage"
    HARD_FLOOR = "hard_floor"


class CasualEffort(StrEnum):
    TRIVIAL = "trivial"  # < 2 min, zero relisting (vendor floor, concentration craft)
    LOW = "low"  # 5-10 min/week, high-liquidity commodity cycle or craft
    MODERATE = "moderate"  # Warband bank transfer + realm hop + periodic repost


class TimeValueEstimate(BaseModel):
    """Realistic gold-per-minute & gold-per-week ranges vs. casual 4-delves/hr (~7,000g/hr)."""

    estimated_minutes: float
    repost_minutes: float = 0.0
    effort_label: str
    expected_sell_days: float | None = None
    pessimistic_copper_per_min: int
    median_copper_per_min: int
    optimistic_copper_per_min: int
    pessimistic_copper_per_week: int | None = None
    median_copper_per_week: int | None = None
    effective_copper_per_min: int = 0  # Velocity-adjusted g/min = (g/wk) / active_minutes
    delve_multiple_p10: float
    delve_multiple_p50: float
    beats_delves: bool
    repeat_minutes: float | None = None
    repeat_median_copper_per_min: int | None = None


class Opportunity(BaseModel):
    """Unified casual gold-making opportunity with explicit ranges, evidence, and risk flags."""

    strategy: StrategyKind
    item_id: int
    item_name: str
    variant_key: str = "base"
    evidence_tier: SaleEvidenceTier
    casual_effort: CasualEffort
    action_summary: str
    buy_cost_copper: int
    buy_cost_context: str
    sell_distribution: PriceDistribution
    unit_profit: ProfitRange
    batch_qty: int = 1
    batch_profit: ProfitRange
    proven_daily_volume_p25: float | None = None
    proven_daily_volume_p50: float | None = None
    proven_daily_volume_p75: float | None = None
    sample_size: int = 0
    confidence_score: float = Field(ge=0.0, le=1.0)
    manipulation_flags: list[ManipulationFlag] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def time_value(self) -> TimeValueEstimate:
        """Compute honest g/min (incl. reposts), g/week velocity, and Delve multiple."""
        repeat_base_mins: float | None = None
        sell_days: float | None = None
        if self.strategy == StrategyKind.CONCENTRATION:
            base_mins = 2.0
            label = "2m craft (4d cd)"
            sell_days = 1.0
        elif self.strategy == StrategyKind.HARD_FLOOR:
            ftype = str(self.details.get("floor_type") or "")
            if ftype == "darkmoon_deck_assembly":
                raw_days = self.details.get("expected_batch_sell_days") or self.details.get(
                    "expected_days_to_sell_littles_law"
                )
                sell_days = round(float(raw_days), 1) if raw_days is not None else 7.0
                base_mins = 4.0
                label = "4m buy 8 cards + assemble"
            elif ftype in ("deterministic_transform", "guaranteed_conversion"):
                base_mins = 2.0
                label = "2m buy + 1-click combine"
                sell_days = 1.0
            elif self.details.get("realm_name"):
                base_mins = 5.0
                label = "5m realm buy + vendor"
                sell_days = 0.0
            else:
                base_mins = 2.0
                label = "2m buy + vendor/craft"
                sell_days = 0.0
        elif self.strategy == StrategyKind.COMMODITY_CYCLE:
            base_mins = 3.0
            label = "3m dip-buy + peak post"
            sell_days = 3.5
        elif self.strategy == StrategyKind.CRAFTING:
            base_mins = 4.0
            label = "4m craft + post batch"
            sell_days = 1.0
        elif self.strategy == StrategyKind.CROSS_REALM_ARBITRAGE:
            raw_days = self.details.get("expected_batch_sell_days") or self.details.get(
                "expected_days_to_sell_littles_law"
            )
            sell_days = round(float(raw_days), 1) if raw_days is not None else None
            if self.details.get("has_char_on_buy_realm"):
                base_mins = 5.0
                label = "5m alt"
            else:
                base_mins = 12.0
                label = "12m new alt"
                repeat_base_mins = 5.0
        else:
            base_mins = 5.0
            label = "5m est."

        # Account for 48h repost cycles (~0.5m each) whenever expected sell time > 2 days
        repost_mins = 0.0
        if sell_days is not None and sell_days > 2.0:
            repost_cycles = int((sell_days - 1.0) // 2.0)
            repost_mins = round(repost_cycles * 0.5, 1)
            if repost_mins > 0:
                label = f"{label} + {repost_mins:g}m reposts"

        total_mins = round(base_mins + repost_mins, 1)
        p10_cpm = int(round(self.batch_profit.pessimistic_copper / total_mins))
        p50_cpm = int(round(self.batch_profit.median_copper / total_mins))
        p90_cpm = int(round(self.batch_profit.optimistic_copper / total_mins))
        base = float(CASUAL_DELVE_BASELINE_COPPER_PER_MIN)

        # Conservative gold/week velocity (never inflates <7d flips beyond 1-week batch payout)
        p10_cpw: int | None = None
        p50_cpw: int | None = None
        if sell_days is not None:
            weeks = max(1.0, sell_days / 7.0)
            p10_cpw = int(round(self.batch_profit.pessimistic_copper / weeks))
            p50_cpw = int(round(self.batch_profit.median_copper / weeks))

        eff_cpm = int(
            round(
                (p50_cpw if p50_cpw is not None else self.batch_profit.median_copper) / total_mins
            )
        )
        repeat_total = round(repeat_base_mins + repost_mins, 1) if repeat_base_mins else None
        return TimeValueEstimate(
            estimated_minutes=total_mins,
            repost_minutes=repost_mins,
            effort_label=label,
            expected_sell_days=sell_days,
            pessimistic_copper_per_min=p10_cpm,
            median_copper_per_min=p50_cpm,
            optimistic_copper_per_min=p90_cpm,
            pessimistic_copper_per_week=p10_cpw,
            median_copper_per_week=p50_cpw,
            effective_copper_per_min=eff_cpm,
            delve_multiple_p10=round(p10_cpm / base, 1),
            delve_multiple_p50=round(p50_cpm / base, 1),
            beats_delves=p50_cpm >= CASUAL_DELVE_BASELINE_COPPER_PER_MIN,
            repeat_minutes=repeat_total,
            repeat_median_copper_per_min=(
                int(round(self.batch_profit.median_copper / repeat_total))
                if repeat_total is not None
                else None
            ),
        )


def opportunity_roi_time_sort_key(opp: Opportunity) -> tuple[bool, int, int, float, int]:
    """Unified ROI/time ranking key (higher is better):
    1. Positive pessimistic profit (safe at p10) ahead of speculative plays
    2. Velocity-adjusted median gold/min: (gold/week) / active_minutes (incl. alt setup + reposts)
    3. Pessimistic gold/min
    4. Confidence score
    5. Sample size
    """
    tv = opp.time_value
    return (
        opp.batch_profit.pessimistic_copper > 0,
        tv.effective_copper_per_min,
        tv.pessimistic_copper_per_min,
        opp.confidence_score,
        opp.sample_size,
    )


class ShuffleRuleInput(BaseModel):
    """Deterministic or proven-market item conversion rule."""

    slug: str = Field(min_length=2, max_length=80)
    name: str = Field(min_length=2, max_length=160)
    rule_type: str = Field(pattern="^(vendor_craft|guaranteed_conversion)$")
    input_item_id: int = Field(gt=0)
    input_qty: int = Field(gt=0)
    output_item_id: int | None = None
    output_qty: float = Field(gt=0, default=1.0)
    fixed_vendor_copper: int | None = Field(default=None, ge=0)
    extra_copper_cost: int = Field(default=0, ge=0)
    notes: str = ""
    enabled: bool = True


class SyncStatusSummary(BaseModel):
    scope_key: str
    last_modified: datetime | None = None
    last_polled_at: datetime | None = None
    last_status: str = "never"
    auctions_seen: int = 0
    t1_proven_sales: int = 0
    t1_proven_units: int = 0
    error_message: str | None = None
