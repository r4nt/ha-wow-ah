"""Strategy 1: Commodity raid-night/weekly cycles & dip-buying backed by Tier-1 proven sales."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from app.analytics.stats import compute_price_distribution, compute_profit_range, scalar_quantiles
from app.domain.models import (
    AH_CUT_FACTOR,
    CasualEffort,
    ManipulationFlag,
    Opportunity,
    SaleEvidenceTier,
    StrategyKind,
    format_gold,
)

WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def compute_weekday_seasonality(
    proven_sales_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute per-weekday (UTC) Tier-1 proven-sale price & volume distributions."""
    by_dow: dict[int, list[tuple[int, int]]] = defaultdict(list)
    units_by_dow: dict[int, int] = defaultdict(int)
    for row in proven_sales_rows:
        bucket: datetime = row["bucket_at"]
        dow = bucket.weekday()
        by_dow[dow].append((int(row["unit_price_copper"]), int(row["trade_count"])))
        units_by_dow[dow] += int(row["units_sold"])

    result: list[dict[str, Any]] = []
    for dow in range(7):
        dist = compute_price_distribution(by_dow.get(dow, ()), total_qty=units_by_dow.get(dow, 0))
        result.append(
            {
                "weekday_index": dow,
                "weekday": WEEKDAY_NAMES[dow],
                "is_eu_raid_peak": dow in (2, 3, 6),  # Wed reset, Thu, Sun EU raid nights
                "proven_units": units_by_dow.get(dow, 0),
                "distribution": dist.to_summary_dict(),
            }
        )
    return result


def analyze_commodity_cycles(
    *,
    latest_rows: list[dict[str, Any]],
    proven_sales_by_item: dict[int, list[dict[str, Any]]],
    min_proven_trades: int = 12,
    min_median_roi_pct: float = 8.0,
    min_batch_profit_copper: int = 500_000,  # 50g minimum median batch profit for casual time
    limit: int = 40,
) -> list[Opportunity]:
    """Identify low-effort commodity dips & weekly cycles using ONLY Tier-1 proven partial fills."""
    opportunities: list[Opportunity] = []

    for latest in latest_rows:
        item_id = int(latest["item_id"])
        sales = proven_sales_by_item.get(item_id)
        if not sales:
            continue

        weighted_trades = [(int(r["unit_price_copper"]), int(r["trade_count"])) for r in sales]
        total_units = sum(int(r["units_sold"]) for r in sales)
        overall_dist = compute_price_distribution(
            weighted_trades, total_qty=total_units, min_samples_warning=min_proven_trades
        )
        if overall_dist.n < min_proven_trades or not overall_dist.p50_copper:
            continue

        # Daily proven volume distribution across distinct calendar days observed
        daily_units: dict[str, int] = defaultdict(int)
        by_dow: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for r in sales:
            b: datetime = r["bucket_at"]
            daily_units[b.strftime("%Y-%m-%d")] += int(r["units_sold"])
            by_dow[b.weekday()].append((int(r["unit_price_copper"]), int(r["trade_count"])))

        vol_p25, vol_p50, vol_p75 = scalar_quantiles(list(daily_units.values()))
        # Casual batch size: <= 15% of conservative daily T1 proven volume AND <= live +10% book
        # depth (up to 1 full 1,000-unit WoW commodity stack) so you clear cleanly in 1 posting.
        conservative_daily = vol_p25 or 0.0
        avail_depth = max(1, int(latest.get("depth_10pct_qty") or 1))
        target_qty = max(1, min(1000, avail_depth, int(max(1.0, conservative_daily * 0.15))))

        # Depth-adjusted acquisition cost (never trust a 1-unit bait listing!)
        if target_qty >= 1000 and latest.get("cost_buy_1000_copper"):
            batch_qty = 1000
            buy_cost = int(latest["cost_buy_1000_copper"])
            buy_ctx = "Depth-weighted cost to buy 1,000 units right now"
        elif target_qty >= 100 and latest.get("cost_buy_100_copper"):
            batch_qty = min(target_qty, 999)
            buy_cost = int(latest["cost_buy_100_copper"])
            buy_ctx = f"Depth-weighted cost to buy {batch_qty} units right now (100+ depth)"
        elif latest.get("cost_buy_10_copper"):
            batch_qty = min(target_qty, 99)
            buy_cost = int(latest["cost_buy_10_copper"])
            buy_ctx = f"Depth-weighted cost to buy {batch_qty} units right now (10+ depth)"
        else:
            batch_qty = min(target_qty, 9)
            buy_cost = int(latest["min_copper"])
            buy_ctx = "Current min buyout (thin book < 10 units)"

        if buy_cost <= 0:
            continue

        # Check if a specific weekday (e.g. Wed/Thu/Sun raid peak) has strong proven-sale premium
        best_target_dist = overall_dist
        target_label = "14d Tier-1 proven sale distribution"
        peak_weekday_name: str | None = None
        for dow, dow_pairs in by_dow.items():
            dow_dist = compute_price_distribution(dow_pairs, min_samples_warning=8)
            if (
                dow_dist.n >= 8
                and dow_dist.p50_copper
                and dow_dist.p50_copper > (best_target_dist.p50_copper or 0) * 1.06
                and (dow_dist.ci95_low_copper or 0) > (overall_dist.p50_copper or 0)
            ):
                best_target_dist = dow_dist
                peak_weekday_name = WEEKDAY_NAMES[dow]
                target_label = (
                    f"{peak_weekday_name} UTC Tier-1 proven sales (CI above overall median)"
                )

        unit_profit, batch_profit = compute_profit_range(
            buy_cost,
            best_target_dist,
            ah_cut_factor=AH_CUT_FACTOR,
            batch_qty=batch_qty,
        )

        if (
            unit_profit.median_roi_pct is None
            or unit_profit.median_roi_pct < min_median_roi_pct
            or batch_profit.median_copper < min_batch_profit_copper
        ):
            continue

        # Collect manipulation & liquidity flags honestly
        flags = list(best_target_dist.flags)
        min_ask = int(latest["min_copper"])
        if min_ask > 0 and buy_cost > int(min_ask * 1.15):
            flags.append(ManipulationFlag.THIN_DEPTH)
        if float(latest.get("hhi_concentration") or 0.0) > 0.50:
            flags.append(ManipulationFlag.HIGH_CONCENTRATION)
        if (
            overall_dist.p75_copper
            and overall_dist.mad_copper is not None
            and min_ask > overall_dist.p75_copper + 3 * max(overall_dist.mad_copper, 1)
        ):
            flags.append(ManipulationFlag.POSSIBLE_RESET_SPIKE)
        flags = list(dict.fromkeys(flags))

        # Confidence score favors large Tier-1 sample size, positive pessimistic profit, low flags
        sample_factor = min(1.0, best_target_dist.n / 80.0)
        pessimistic_bonus = 0.25 if unit_profit.pessimistic_copper > 0 else 0.0
        flag_penalty = 0.12 * len(flags)
        confidence = round(
            max(0.10, min(0.98, 0.55 * sample_factor + 0.20 + pessimistic_bonus - flag_penalty)), 2
        )

        item_name = str(latest.get("item_name") or f"Item #{item_id}")
        if peak_weekday_name:
            action = (
                f"Buy {batch_qty}× at ~{format_gold(buy_cost)}/ea now; "
                f"sell on {peak_weekday_name} peak "
                f"(proven p50 {format_gold(best_target_dist.p50_copper)})"
            )
        else:
            action = (
                f"Dip buy {batch_qty}× at ~{format_gold(buy_cost)}/ea "
                f"(below proven p50 {format_gold(best_target_dist.p50_copper)})"
            )

        opportunities.append(
            Opportunity(
                strategy=StrategyKind.COMMODITY_CYCLE,
                item_id=item_id,
                item_name=item_name,
                evidence_tier=SaleEvidenceTier.TIER1_PROVEN_PARTIAL,
                casual_effort=CasualEffort.LOW,
                action_summary=action,
                buy_cost_copper=buy_cost,
                buy_cost_context=buy_ctx,
                sell_distribution=best_target_dist,
                unit_profit=unit_profit,
                batch_qty=batch_qty,
                batch_profit=batch_profit,
                proven_daily_volume_p25=vol_p25,
                proven_daily_volume_p50=vol_p50,
                proven_daily_volume_p75=vol_p75,
                sample_size=best_target_dist.n,
                confidence_score=confidence,
                manipulation_flags=flags,
                details={
                    "target_basis": target_label,
                    "peak_weekday": peak_weekday_name,
                    "overall_14d_distribution": overall_dist.to_summary_dict(),
                    "hhi_concentration": round(float(latest.get("hhi_concentration") or 0.0), 4),
                    "depth_10pct_qty": int(latest.get("depth_10pct_qty") or 0),
                },
            )
        )

    opportunities.sort(
        key=lambda o: (
            o.unit_profit.pessimistic_copper > 0,
            o.confidence_score * max(0, o.batch_profit.median_copper),
        ),
        reverse=True,
    )
    return opportunities[:limit]
