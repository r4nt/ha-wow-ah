"""Strategy 4: Hard-Floor Opportunities (untrickable vendor floors & deterministic shuffles)."""

from __future__ import annotations

from typing import Any

from app.analytics.stats import compute_price_distribution, compute_profit_range
from app.domain.models import (
    AH_CUT_FACTOR,
    CasualEffort,
    Opportunity,
    PriceDistribution,
    ProfitRange,
    SaleEvidenceTier,
    StrategyKind,
    format_gold,
)


def _exact_vendor_distribution(vendor_copper: int) -> PriceDistribution:
    return PriceDistribution(
        n=1,
        total_qty=1,
        min_copper=vendor_copper,
        p10_copper=vendor_copper,
        p25_copper=vendor_copper,
        p50_copper=vendor_copper,
        p75_copper=vendor_copper,
        p90_copper=vendor_copper,
        max_copper=vendor_copper,
        iqr_copper=0,
        mad_copper=0,
        ci95_low_copper=vendor_copper,
        ci95_high_copper=vendor_copper,
        trimmed_mean_copper=vendor_copper,
        flags=[],
    )


def analyze_hard_floors(
    *,
    commodity_latest: list[dict[str, Any]],
    realm_current_rows: list[dict[str, Any]],
    items_by_id: dict[int, dict[str, Any]],
    realms_by_id: dict[int, dict[str, Any]],
    shuffle_rules: list[dict[str, Any]],
    proven_sales_by_item: dict[int, list[dict[str, Any]]],
    limit: int = 40,
) -> list[Opportunity]:
    """Detect zero-risk NPC vendor-price floors and deterministic shuffle conversions."""
    opportunities: list[Opportunity] = []
    latest_by_item = {int(r["item_id"]): r for r in commodity_latest}

    # 1. Commodity vendor-price floors (buy from EU AH < NPC vendor sell_price; zero AH cut!)
    for row in commodity_latest:
        item_id = int(row["item_id"])
        meta = items_by_id.get(item_id)
        if not meta:
            continue
        vendor_price = int(meta.get("sell_price_copper") or 0)
        min_ask = int(row.get("min_copper") or 0)
        if vendor_price <= 0 or min_ask <= 0 or min_ask >= vendor_price:
            continue

        # Conservative batch: actual depth within +5% (up to 1 full 1,000-unit WoW stack)
        est_qty = max(1, min(1000, int(row.get("depth_5pct_qty") or 1)))
        buy_cost = min_ask
        if (
            est_qty >= 1000
            and row.get("cost_buy_1000_copper")
            and int(row["cost_buy_1000_copper"]) < vendor_price
        ):
            buy_cost = int(row["cost_buy_1000_copper"])
        elif (
            est_qty >= 100
            and row.get("cost_buy_100_copper")
            and int(row["cost_buy_100_copper"]) < vendor_price
        ):
            buy_cost = int(row["cost_buy_100_copper"])
            est_qty = min(est_qty, 999)
        elif (
            est_qty >= 10
            and row.get("cost_buy_10_copper")
            and int(row["cost_buy_10_copper"]) < vendor_price
        ):
            buy_cost = int(row["cost_buy_10_copper"])
            est_qty = min(est_qty, 99)
        else:
            est_qty = 1

        unit_gain = vendor_price - buy_cost
        roi = round((unit_gain / buy_cost) * 100.0, 1)
        unit_profit = ProfitRange(
            pessimistic_copper=unit_gain,
            median_copper=unit_gain,
            optimistic_copper=unit_gain,
            pessimistic_roi_pct=roi,
            median_roi_pct=roi,
            optimistic_roi_pct=roi,
        )
        batch_profit = ProfitRange(
            pessimistic_copper=unit_gain * est_qty,
            median_copper=unit_gain * est_qty,
            optimistic_copper=unit_gain * est_qty,
            pessimistic_roi_pct=roi,
            median_roi_pct=roi,
            optimistic_roi_pct=roi,
        )
        item_name = str(meta.get("name") or f"Item #{item_id}")
        opportunities.append(
            Opportunity(
                strategy=StrategyKind.HARD_FLOOR,
                item_id=item_id,
                item_name=item_name,
                variant_key="vendor_commodity",
                evidence_tier=SaleEvidenceTier.HARD_FLOOR,
                casual_effort=CasualEffort.TRIVIAL,
                action_summary=(
                    f"Risk-free NPC vendor floor: buy {est_qty}× {item_name} "
                    f"at {format_gold(buy_cost)} "
                    f"-> vendor at {format_gold(vendor_price)} (+{format_gold(unit_gain)}/ea)"
                ),
                buy_cost_copper=buy_cost,
                buy_cost_context="EU commodity AH strictly below NPC vendor price",
                sell_distribution=_exact_vendor_distribution(vendor_price),
                unit_profit=unit_profit,
                batch_qty=est_qty,
                batch_profit=batch_profit,
                sample_size=est_qty,
                confidence_score=1.0,
                manipulation_flags=[],
                details={
                    "floor_type": "commodity_vendor_floor",
                    "vendor_price_copper": vendor_price,
                },
            )
        )

    # 2. Realm auction vendor-price floors (BoE gear/items listed below NPC vendor value!)
    for row in realm_current_rows:
        item_id = int(row["item_id"])
        meta = items_by_id.get(item_id)
        if not meta:
            continue
        vendor_price = int(meta.get("sell_price_copper") or 0)
        min_buyout = int(row.get("min_buyout_copper") or 0)
        if vendor_price <= 0 or min_buyout <= 0 or min_buyout >= vendor_price:
            continue
        unit_gain = vendor_price - min_buyout
        if unit_gain < 50_000:  # ignore < 5g realm-hop vendor scraps
            continue
        roi = round((unit_gain / min_buyout) * 100.0, 1)
        realm_id = int(row["connected_realm_id"])
        realm_name = (realms_by_id.get(realm_id) or {}).get("primary_name", f"Realm #{realm_id}")
        item_name = str(meta.get("name") or f"Item #{item_id}")
        pr = ProfitRange(
            pessimistic_copper=unit_gain,
            median_copper=unit_gain,
            optimistic_copper=unit_gain,
            pessimistic_roi_pct=roi,
            median_roi_pct=roi,
            optimistic_roi_pct=roi,
        )
        opportunities.append(
            Opportunity(
                strategy=StrategyKind.HARD_FLOOR,
                item_id=item_id,
                item_name=item_name,
                variant_key=str(row.get("variant_key") or "base"),
                evidence_tier=SaleEvidenceTier.HARD_FLOOR,
                casual_effort=CasualEffort.TRIVIAL,
                action_summary=(
                    f"Risk-free realm vendor floor on {realm_name}: buy {item_name} at "
                    f"{format_gold(min_buyout)} -> vendor at {format_gold(vendor_price)}"
                ),
                buy_cost_copper=min_buyout,
                buy_cost_context=f"Buyout on {realm_name} below NPC vendor price",
                sell_distribution=_exact_vendor_distribution(vendor_price),
                unit_profit=pr,
                batch_qty=1,
                batch_profit=pr,
                sample_size=1,
                confidence_score=1.0,
                manipulation_flags=[],
                details={
                    "floor_type": "realm_vendor_floor",
                    "connected_realm_id": realm_id,
                    "realm_name": realm_name,
                    "vendor_price_copper": vendor_price,
                },
            )
        )

    # 3. Configured deterministic shuffle rules (vendor craft or guaranteed conversion)
    for rule in shuffle_rules:
        if not rule.get("enabled", True):
            continue
        in_id = int(rule["input_item_id"])
        in_qty = int(rule["input_qty"])
        extra = int(rule.get("extra_copper_cost") or 0)
        in_latest = latest_by_item.get(in_id)
        if not in_latest:
            continue
        in_unit = int(
            in_latest.get("cost_buy_100_copper")
            or in_latest.get("cost_buy_10_copper")
            or in_latest.get("min_copper")
            or 0
        )
        if in_unit <= 0:
            continue
        total_cost = in_unit * in_qty + extra
        in_name = (items_by_id.get(in_id) or {}).get("name") or f"Item #{in_id}"

        if rule["rule_type"] == "vendor_craft" and rule.get("fixed_vendor_copper"):
            vendor_val = int(rule["fixed_vendor_copper"])
            gain = vendor_val - total_cost
            if gain <= 0:
                continue
            roi = round((gain / total_cost) * 100.0, 1)
            unit_pr = ProfitRange(
                pessimistic_copper=gain,
                median_copper=gain,
                optimistic_copper=gain,
                pessimistic_roi_pct=roi,
                median_roi_pct=roi,
                optimistic_roi_pct=roi,
            )
            batch_qty = 50
            batch_pr = ProfitRange(
                pessimistic_copper=gain * batch_qty,
                median_copper=gain * batch_qty,
                optimistic_copper=gain * batch_qty,
                pessimistic_roi_pct=roi,
                median_roi_pct=roi,
                optimistic_roi_pct=roi,
            )
            opportunities.append(
                Opportunity(
                    strategy=StrategyKind.HARD_FLOOR,
                    item_id=in_id,
                    item_name=str(rule["name"]),
                    variant_key=f"shuffle:{rule['slug']}",
                    evidence_tier=SaleEvidenceTier.HARD_FLOOR,
                    casual_effort=CasualEffort.TRIVIAL,
                    action_summary=(
                        f"Vendor shuffle '{rule['name']}': "
                        f"{in_qty}× {in_name} ({format_gold(total_cost)}) "
                        f"-> NPC vendor {format_gold(vendor_val)} (+{format_gold(gain)}/craft)"
                    ),
                    buy_cost_copper=total_cost,
                    buy_cost_context=f"{in_qty}× {in_name} + {format_gold(extra)} extras",
                    sell_distribution=_exact_vendor_distribution(vendor_val),
                    unit_profit=unit_pr,
                    batch_qty=batch_qty,
                    batch_profit=batch_pr,
                    sample_size=batch_qty,
                    confidence_score=1.0,
                    manipulation_flags=[],
                    details={"floor_type": "vendor_shuffle", "rule_slug": rule["slug"]},
                )
            )
        elif rule["rule_type"] == "guaranteed_conversion" and rule.get("output_item_id"):
            out_id = int(rule["output_item_id"])
            out_qty = float(rule.get("output_qty") or 1.0)
            sales = proven_sales_by_item.get(out_id, [])
            out_dist = compute_price_distribution(
                [(int(r["unit_price_copper"]), int(r["trade_count"])) for r in sales],
                total_qty=sum(int(r["units_sold"]) for r in sales),
                min_samples_warning=10,
            )
            if out_dist.n < 8 or not out_dist.p50_copper:
                continue
            unit_pr, batch_pr = compute_profit_range(
                total_cost, out_dist, ah_cut_factor=AH_CUT_FACTOR, output_qty=out_qty, batch_qty=20
            )
            if unit_pr.median_copper <= 0:
                continue
            out_name = (items_by_id.get(out_id) or {}).get("name") or f"Item #{out_id}"
            opportunities.append(
                Opportunity(
                    strategy=StrategyKind.HARD_FLOOR,
                    item_id=out_id,
                    item_name=str(rule["name"]),
                    variant_key=f"shuffle:{rule['slug']}",
                    evidence_tier=SaleEvidenceTier.TIER1_PROVEN_PARTIAL,
                    casual_effort=CasualEffort.LOW,
                    action_summary=(
                        f"Deterministic shuffle '{rule['name']}': {in_qty}× {in_name} -> "
                        f"{out_qty:g}× {out_name} (proven p50 {format_gold(out_dist.p50_copper)})"
                    ),
                    buy_cost_copper=total_cost,
                    buy_cost_context=f"{in_qty}× {in_name} + {format_gold(extra)} extras",
                    sell_distribution=out_dist,
                    unit_profit=unit_pr,
                    batch_qty=20,
                    batch_profit=batch_pr,
                    sample_size=out_dist.n,
                    confidence_score=0.90 if unit_pr.pessimistic_copper > 0 else 0.65,
                    manipulation_flags=list(out_dist.flags),
                    details={"floor_type": "guaranteed_conversion", "rule_slug": rule["slug"]},
                )
            )

    opportunities.sort(
        key=lambda o: (
            o.evidence_tier == SaleEvidenceTier.HARD_FLOOR,
            o.batch_profit.pessimistic_copper,
        ),
        reverse=True,
    )
    return opportunities[:limit]
