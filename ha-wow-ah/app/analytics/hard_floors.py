"""Strategy 4: Hard-Floor Opportunities, Built-In Deterministic Transforms & Darkmoon Decks.

Covers four untrickable, zero-profession-required (or deterministic-rule) gold strategies:
  1. Commodity & Realm NPC Vendor Floors (buy below NPC `sell_price_copper`; zero AH cut).
  2. Built-In Deterministic Item Transforms (auto-matched by canonical WoW names):
     - 10x Mote -> 1x Primal (TBC) & 10x Mote of Harmony -> 1x Spirit of Harmony (MoP)
     - 10x Crystallized <-> 1x Eternal (WotLK, bidirectional)
     - 10x Rousing <-> 1x Awakened (Dragonflight, bidirectional)
     - 3x Lesser Essence <-> 1x Greater Essence (Classic-MoP Enchanting, bidirectional)
     Output sell price is strictly double-capped at `min(T1_proven, current_live_ask)` and
     batch size is bounded by both input `+10%` book depth and `<=20%` of output daily T1 volume!
  3. Auto-Detected Darkmoon Deck Assembly (8 EU Commodity cards Ace..Eight -> 1 Realm Deck):
     Strictly gated by multi-realm vanished sales (`>=5` across `>=3` realms), `<=35%` 14d
     cancel-repost ratio, `<=21d` expected clear time, and double-capped vanished/EU ask prices.
  4. User-configured deterministic shuffle rules in `wow_ah.shuffle_rules`.
"""

from __future__ import annotations

from typing import Any

from app.analytics.stats import compute_price_distribution, compute_profit_range
from app.domain.models import (
    AH_CUT_FACTOR,
    CasualEffort,
    ManipulationFlag,
    Opportunity,
    PriceDistribution,
    ProfitRange,
    SaleEvidenceTier,
    StrategyKind,
    format_gold,
    opportunity_roi_time_sort_key,
)

# Canonical Blizzard right-click bag combine/split mechanics:
# (input_name, input_qty, output_name, output_qty, bidirectional)
_BUILTIN_COMMODITY_TRANSFORMS: tuple[tuple[str, int, str, int, bool], ...] = (
    # TBC Motes -> Primals (one-way 10 -> 1)
    ("Mote of Fire", 10, "Primal Fire", 1, False),
    ("Mote of Air", 10, "Primal Air", 1, False),
    ("Mote of Water", 10, "Primal Water", 1, False),
    ("Mote of Earth", 10, "Primal Earth", 1, False),
    ("Mote of Shadow", 10, "Primal Shadow", 1, False),
    ("Mote of Mana", 10, "Primal Mana", 1, False),
    ("Mote of Life", 10, "Primal Life", 1, False),
    # MoP Harmony (one-way 10 -> 1)
    ("Mote of Harmony", 10, "Spirit of Harmony", 1, False),
    # WotLK Crystallized <-> Eternals (bidirectional 10 <-> 1)
    ("Crystallized Fire", 10, "Eternal Fire", 1, True),
    ("Crystallized Air", 10, "Eternal Air", 1, True),
    ("Crystallized Earth", 10, "Eternal Earth", 1, True),
    ("Crystallized Water", 10, "Eternal Water", 1, True),
    ("Crystallized Life", 10, "Eternal Life", 1, True),
    ("Crystallized Shadow", 10, "Eternal Shadow", 1, True),
    # Dragonflight Rousing <-> Awakened (bidirectional 10 <-> 1)
    ("Rousing Fire", 10, "Awakened Fire", 1, True),
    ("Rousing Frost", 10, "Awakened Frost", 1, True),
    ("Rousing Air", 10, "Awakened Air", 1, True),
    ("Rousing Earth", 10, "Awakened Earth", 1, True),
    ("Rousing Order", 10, "Awakened Order", 1, True),
    ("Rousing Decay", 10, "Awakened Decay", 1, True),
    ("Rousing Ire", 10, "Awakened Ire", 1, True),
    # Classic–MoP Enchanting Essences (bidirectional 3 <-> 1)
    ("Lesser Magic Essence", 3, "Greater Magic Essence", 1, True),
    ("Lesser Astral Essence", 3, "Greater Astral Essence", 1, True),
    ("Lesser Mystic Essence", 3, "Greater Mystic Essence", 1, True),
    ("Lesser Nether Essence", 3, "Greater Nether Essence", 1, True),
    ("Lesser Eternal Essence", 3, "Greater Eternal Essence", 1, True),
    ("Lesser Planar Essence", 3, "Greater Planar Essence", 1, True),
    ("Lesser Cosmic Essence", 3, "Greater Cosmic Essence", 1, True),
    ("Lesser Celestial Essence", 3, "Greater Celestial Essence", 1, True),
    ("Lesser Mysterious Essence", 3, "Greater Mysterious Essence", 1, True),
)

_DARKMOON_RANKS: tuple[str, ...] = (
    "Ace",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
    "Eight",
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


def _norm_locale(locale: str | None) -> str:
    return (locale or "").replace("_", "").replace("-", "").strip().lower()


def _commodity_fill_cost(latest: dict[str, Any], needed_qty: int) -> int:
    if needed_qty >= 1000 and latest.get("cost_buy_1000_copper"):
        return int(latest["cost_buy_1000_copper"])
    if needed_qty >= 100 and latest.get("cost_buy_100_copper"):
        return int(latest["cost_buy_100_copper"])
    if needed_qty >= 10 and latest.get("cost_buy_10_copper"):
        return int(latest["cost_buy_10_copper"])
    return int(latest.get("min_copper") or 0)


def analyze_hard_floors(
    *,
    commodity_latest: list[dict[str, Any]],
    realm_current_rows: list[dict[str, Any]],
    items_by_id: dict[int, dict[str, Any]],
    realms_by_id: dict[int, dict[str, Any]],
    shuffle_rules: list[dict[str, Any]],
    proven_sales_by_item: dict[int, list[dict[str, Any]]],
    deck_probable_sales: dict[int, dict[str, Any]] | None = None,
    deck_realm_rows_by_item: dict[int, list[dict[str, Any]]] | None = None,
    observed_hours: int = 24,
    excluded_locales: tuple[str, ...] = ("ruru",),
    limit: int = 40,
) -> list[Opportunity]:
    """Detect zero-risk vendor floors, built-in deterministic transforms & Darkmoon Decks."""
    opportunities: list[Opportunity] = []
    latest_by_item = {int(r["item_id"]): r for r in commodity_latest}
    obs_days = max(1.0 / 24.0, max(1, observed_hours) / 24.0)

    # Index items by canonical name (prefer highest item_id for Retail equivalents)
    id_by_name: dict[str, int] = {}
    for iid, meta in items_by_id.items():
        nm = str(meta.get("name") or "").strip()
        if nm and (nm not in id_by_name or iid > id_by_name[nm]):
            id_by_name[nm] = iid

    # 1. Commodity vendor-price floors (buy from EU AH < NPC vendor sell_price; zero AH cut!)
    for row in commodity_latest:
        item_id = int(row["item_id"])
        item_meta = items_by_id.get(item_id)
        if not item_meta:
            continue
        vendor_price = int(item_meta.get("sell_price_copper") or 0)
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
        item_name = str(item_meta.get("name") or f"Item #{item_id}")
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
        r_meta = items_by_id.get(item_id)
        if not r_meta:
            continue
        vendor_price = int(r_meta.get("sell_price_copper") or 0)
        min_buyout = int(row.get("min_buyout_copper") or 0)
        if vendor_price <= 0 or min_buyout <= 0 or min_buyout >= vendor_price:
            continue
        unit_gain = vendor_price - min_buyout
        if unit_gain < 50_000:  # ignore < 5g realm-hop vendor scraps
            continue
        roi = round((unit_gain / min_buyout) * 100.0, 1)
        realm_id = int(row["connected_realm_id"])
        realm_name = (realms_by_id.get(realm_id) or {}).get("primary_name", f"Realm #{realm_id}")
        item_name = str(r_meta.get("name") or f"Item #{item_id}")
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

    # 3. Built-in deterministic right-click commodity transforms (10x <-> 1x, 3x <-> 1x)
    expanded_transforms: list[tuple[str, int, str, int]] = []
    for in_name, in_q, out_name, out_q, bidir in _BUILTIN_COMMODITY_TRANSFORMS:
        expanded_transforms.append((in_name, in_q, out_name, out_q))
        if bidir:
            expanded_transforms.append((out_name, out_q, in_name, in_q))

    for in_name, in_qty, out_name, out_qty in expanded_transforms:
        in_id = id_by_name.get(in_name)
        out_id = id_by_name.get(out_name)
        if not in_id or not out_id:
            continue
        in_latest = latest_by_item.get(in_id)
        out_latest = latest_by_item.get(out_id)
        if not in_latest or not out_latest:
            continue
        out_live_ask = int(out_latest.get("min_copper") or 0)
        if out_live_ask <= 0:
            continue

        sales = proven_sales_by_item.get(out_id, [])
        out_dist = compute_price_distribution(
            [(int(r["unit_price_copper"]), int(r["trade_count"])) for r in sales],
            total_qty=sum(int(r["units_sold"]) for r in sales),
            min_samples_warning=10,
        )
        if out_dist.n < 4 or not out_dist.p50_copper or not out_dist.p10_copper:
            continue

        # Double-cap output sell quantiles at current live ask (immune to stale yesterday spikes!)
        cap_p10 = min(out_dist.p10_copper, out_live_ask)
        cap_p50 = min(out_dist.p50_copper, out_live_ask)
        cap_p90 = min(out_dist.p90_copper or out_dist.p50_copper, out_live_ask)
        capped_dist = out_dist.model_copy(
            update={
                "p10_copper": cap_p10,
                "p50_copper": cap_p50,
                "p90_copper": cap_p90,
            }
        )

        # Bound batch strictly by BOTH live input +10% depth AND <=20% of output daily T1 volume!
        in_depth = max(0, int(in_latest.get("depth_10pct_qty") or 0))
        max_by_depth = in_depth // in_qty
        out_daily_units = out_dist.total_qty / obs_days
        max_by_demand = int(max(1.0, (out_daily_units * 0.20) / out_qty))
        batch_qty = min(max_by_depth, max_by_demand, 50)
        if batch_qty < 1:
            continue

        in_unit_cost = _commodity_fill_cost(in_latest, batch_qty * in_qty)
        if in_unit_cost <= 0:
            continue
        cost_per_convert = in_unit_cost * in_qty
        unit_pr, batch_pr = compute_profit_range(
            cost_per_convert,
            capped_dist,
            ah_cut_factor=AH_CUT_FACTOR,
            output_qty=float(out_qty),
            batch_qty=batch_qty,
        )
        # Gate on positive pessimistic profit AND >= 200g median batch win (worth 2 minutes!)
        if unit_pr.pessimistic_copper <= 0 or batch_pr.median_copper < 2_000_000:
            continue

        verb = "Combine" if in_qty > out_qty else "Split"
        opportunities.append(
            Opportunity(
                strategy=StrategyKind.HARD_FLOOR,
                item_id=out_id,
                item_name=f"{verb}: {in_qty}× {in_name} -> {out_qty}× {out_name}",
                variant_key=f"transform:{in_id}:{out_id}",
                evidence_tier=SaleEvidenceTier.TIER1_PROVEN_PARTIAL,
                casual_effort=CasualEffort.TRIVIAL,
                action_summary=(
                    f"{verb} {batch_qty}× ({batch_qty * in_qty} {in_name} @ "
                    f"{format_gold(in_unit_cost)}/ea -> {batch_qty * out_qty} {out_name}, "
                    f"capped sell {format_gold(cap_p50)}, T1 n={out_dist.n})"
                ),
                buy_cost_copper=cost_per_convert,
                buy_cost_context=(
                    f"{in_qty}× {in_name} on EU Commodity AH (avail depth: {in_depth})"
                ),
                sell_distribution=capped_dist,
                unit_profit=unit_pr,
                batch_qty=batch_qty,
                batch_profit=batch_pr,
                proven_daily_volume_p50=round(out_daily_units, 1),
                sample_size=out_dist.n,
                confidence_score=0.90 if out_dist.n >= 10 else 0.78,
                manipulation_flags=list(out_dist.flags),
                details={
                    "floor_type": "deterministic_transform",
                    "input_item_id": in_id,
                    "input_qty": in_qty,
                    "output_item_id": out_id,
                    "output_qty": out_qty,
                    "output_live_ask_copper": out_live_ask,
                },
            )
        )

    # 4. Auto-detected Darkmoon Deck Assembly (8 EU Commodity cards Ace..Eight -> 1 Realm Deck)
    excluded_loc_set = {_norm_locale(loc) for loc in excluded_locales}
    deck_ps_map = deck_probable_sales or {}
    deck_realms_map = deck_realm_rows_by_item or {}

    for nm, deck_id in id_by_name.items():
        if not nm.startswith("Darkmoon Deck: "):
            continue
        suit = nm.removeprefix("Darkmoon Deck: ").strip()
        card_entries: list[tuple[str, int, dict[str, Any]]] = []
        for rank in _DARKMOON_RANKS:
            cid = id_by_name.get(f"{rank} of {suit}") or id_by_name.get(f"{rank} of the {suit}")
            if not cid or cid not in latest_by_item:
                break
            card_entries.append((rank, cid, latest_by_item[cid]))
        if len(card_entries) != 8:
            continue

        ps = deck_ps_map.get(deck_id)
        if not ps:
            continue
        van_14d = int(ps.get("vanished_14d") or 0)
        van_realms = int(ps.get("vanished_realms_14d") or 0)
        cancel_ratio = float(ps.get("cancel_ratio_14d") or 0.0)
        if van_14d < 5 or van_realms < 3 or cancel_ratio > 0.35:
            continue

        realm_list = [
            r for r in deck_realms_map.get(deck_id, []) if int(r.get("min_buyout_copper") or 0) > 0
        ]
        if len(realm_list) < 10:
            continue

        eu_ask_dist = compute_price_distribution(
            [(int(r["min_buyout_copper"]), 1) for r in realm_list], min_samples_warning=15
        )
        if not eu_ask_dist.p25_copper or not eu_ask_dist.p50_copper or not eu_ask_dist.p75_copper:
            continue

        sale_p25 = int(ps.get("sale_p25_copper") or 0)
        sale_p50 = int(ps.get("sale_p50_copper") or 0)
        sale_p75 = int(ps.get("sale_p75_copper") or 0)
        if sale_p25 <= 0 or sale_p50 <= 0 or sale_p75 <= 0:
            continue

        eff_p25 = min(sale_p25, eu_ask_dist.p25_copper)
        eff_p50 = min(sale_p50, eu_ask_dist.p50_copper)
        eff_p75 = min(sale_p75, eu_ask_dist.p75_copper)

        obs_hrs = max(1, int(ps.get("observed_hours_14d") or 1))
        daily_eu_sales = van_14d / max(1.0 / 24.0, obs_hrs / 24.0)
        per_realm_daily = daily_eu_sales / max(1, len(realm_list))
        avg_active = float(ps.get("avg_active_listings") or len(realm_list))
        unit_days = round(avg_active / daily_eu_sales, 1) if daily_eu_sales > 0 else 10.0
        if unit_days > 21.0:
            continue

        # Tightest card depth across all 8 cards + <=21d clear time on 1 sell realm!
        min_card_depth = min(
            max(1, int(cl.get("depth_10pct_qty") or 1)) for _, _, cl in card_entries
        )
        max_by_velocity = max(1, 1 + int(max(0.0, 21.0 - unit_days) * per_realm_daily))
        batch_qty = min(min_card_depth, max_by_velocity, 10)
        deck_cost = sum(_commodity_fill_cost(cl, batch_qty) for _, _, cl in card_entries)
        if deck_cost <= 0:
            continue

        sell_dist = PriceDistribution(
            n=van_14d,
            total_qty=van_14d,
            min_copper=eff_p25,
            p10_copper=eff_p25,
            p25_copper=eff_p25,
            p50_copper=eff_p50,
            p75_copper=eff_p75,
            p90_copper=eff_p75,
            max_copper=eff_p75,
            iqr_copper=max(0, eff_p75 - eff_p25),
            mad_copper=max(0, (eff_p75 - eff_p25) // 2),
            ci95_low_copper=eff_p25,
            ci95_high_copper=eff_p75,
            trimmed_mean_copper=eff_p50,
            flags=[ManipulationFlag.LOW_SAMPLE_SIZE] if van_14d < 10 else [],
        )
        unit_pr, batch_pr = compute_profit_range(
            deck_cost, sell_dist, ah_cut_factor=AH_CUT_FACTOR, batch_qty=batch_qty
        )
        batch_sell_days = round(unit_days + (batch_qty - 1) / max(0.01, per_realm_daily), 1)
        if unit_pr.pessimistic_copper <= 0 or batch_pr.median_copper < 5_000_000:
            continue

        # Suggest top non-ruRU target sell realms priced around eff_p50..eff_p75
        target_realms: list[dict[str, Any]] = []
        for r in sorted(realm_list, key=lambda x: int(x["min_buyout_copper"])):
            rid = int(r["connected_realm_id"])
            rmeta = realms_by_id.get(rid) or {}
            if _norm_locale(rmeta.get("locale")) in excluded_loc_set:
                continue
            p = int(r["min_buyout_copper"])
            if p >= eff_p50:
                target_realms.append(
                    {
                        "connected_realm_id": rid,
                        "realm_name": rmeta.get("primary_name", f"Realm #{rid}"),
                        "local_min_copper": p,
                    }
                )
            if len(target_realms) >= 3:
                break

        sell_names = (
            ", ".join(tr["realm_name"] for tr in target_realms[:2])
            if target_realms
            else "your realm"
        )
        opportunities.append(
            Opportunity(
                strategy=StrategyKind.HARD_FLOOR,
                item_id=deck_id,
                item_name=f"Assemble: {nm}",
                variant_key="darkmoon_deck",
                evidence_tier=SaleEvidenceTier.TIER3_INFERRED_DISAPPEARANCE,
                casual_effort=CasualEffort.LOW,
                action_summary=(
                    f"Buy {batch_qty}× Ace–Eight of {suit} on EU Commodity AH "
                    f"({format_gold(deck_cost)}/deck) -> 1-click combine -> sell {nm} on "
                    f"{sell_names} (vanished p50 {format_gold(eff_p50)}, n={van_14d}, "
                    f"~{batch_sell_days}d clear, {cancel_ratio * 100:.0f}% cancels)"
                ),
                buy_cost_copper=deck_cost,
                buy_cost_context=(
                    f"8 EU Commodity cards (Ace..Eight of {suit}; tightest card depth: "
                    f"{min_card_depth})"
                ),
                sell_distribution=sell_dist,
                unit_profit=unit_pr,
                batch_qty=batch_qty,
                batch_profit=batch_pr,
                proven_daily_volume_p50=round(daily_eu_sales, 1),
                sample_size=van_14d,
                confidence_score=round(min(0.72, 0.40 + 0.32 * min(1.0, van_14d / 30.0)), 2),
                manipulation_flags=list(sell_dist.flags),
                details={
                    "floor_type": "darkmoon_deck_assembly",
                    "suit": suit,
                    "card_item_ids": [cid for _, cid, _ in card_entries],
                    "target_realms": target_realms,
                    "cancel_repost_ratio": round(cancel_ratio, 3),
                    "expected_days_to_sell_littles_law": unit_days,
                    "expected_batch_sell_days": batch_sell_days,
                },
            )
        )

    # 5. User-configured deterministic shuffle rules (vendor craft or guaranteed conversion)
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
            rule_out_qty = float(rule.get("output_qty") or 1.0)
            sales = proven_sales_by_item.get(out_id, [])
            out_dist = compute_price_distribution(
                [(int(r["unit_price_copper"]), int(r["trade_count"])) for r in sales],
                total_qty=sum(int(r["units_sold"]) for r in sales),
                min_samples_warning=10,
            )
            if out_dist.n < 8 or not out_dist.p50_copper:
                continue
            unit_pr, batch_pr = compute_profit_range(
                total_cost,
                out_dist,
                ah_cut_factor=AH_CUT_FACTOR,
                output_qty=rule_out_qty,
                batch_qty=20,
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
                        f"{rule_out_qty:g}× {out_name} (proven p50 "
                        f"{format_gold(out_dist.p50_copper)})"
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

    opportunities.sort(key=opportunity_roi_time_sort_key, reverse=True)
    return opportunities[:limit]
