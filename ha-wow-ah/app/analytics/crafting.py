"""Strategy 2: Crafting & Concentration profit ranges strictly anchored to Tier-1 proven sales.

INTEGRITY RULES FOR MODERN RETAIL (DRAGONFLIGHT / TWW / MIDNIGHT):
  1. Standard Crafting ONLY evaluates recipes whose reagent quantities are 100% known
     (`has_unquantified_slots == False`). Recipes with Blizzard `modified_crafting_slots`
     (where Blizzard's API omits reagent quantities) are NEVER shown with fake partial-reagent
     profits!
  2. Concentration Value supports BOTH 3-tier (R2 -> R3) and Midnight 2-tier (T1 -> T2) crafts:
     - When all reagent quantities are known (`has_unquantified_slots == False`), reports full
       net craft profit `(high_tier_proven * 0.95 - reagents) / conc_cost`.
     - When `modified_crafting_slots` quantities are omitted (`has_unquantified_slots == True`),
       reagent costs cancel out in the incremental tier jump: reports the exact proven
       incremental premium `(high_tier_proven - low_tier_proven) * 0.95 / conc_cost`, clearly
       labeled as a tier-jump spread!
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from app.analytics.stats import compute_price_distribution, compute_profit_range, scalar_quantiles
from app.domain.models import (
    AH_CUT_FACTOR,
    CASUAL_DELVE_BASELINE_COPPER_PER_MIN,
    CasualEffort,
    ManipulationFlag,
    Opportunity,
    PriceDistribution,
    ProfitRange,
    SaleEvidenceTier,
    StrategyKind,
    format_gold,
)


def _reagent_buy_price(
    reagent_latest: dict[str, Any] | None, needed_total_qty: int
) -> tuple[int | None, str]:
    if not reagent_latest:
        return None, "missing"
    if needed_total_qty >= 100 and reagent_latest.get("cost_buy_100_copper"):
        return int(reagent_latest["cost_buy_100_copper"]), "cost_buy_100"
    if needed_total_qty >= 10 and reagent_latest.get("cost_buy_10_copper"):
        return int(reagent_latest["cost_buy_10_copper"]), "cost_buy_10"
    min_c = reagent_latest.get("min_copper")
    return (int(min_c), "min_ask") if min_c else (None, "missing")


def _build_item_proven_dist_and_vol(
    sales_rows: list[dict[str, Any]],
) -> tuple[PriceDistribution, tuple[float | None, float | None, float | None]]:
    if not sales_rows:
        return compute_price_distribution([]), (None, None, None)
    pairs = [(int(r["unit_price_copper"]), int(r["trade_count"])) for r in sales_rows]
    total_units = sum(int(r["units_sold"]) for r in sales_rows)
    daily: dict[str, int] = defaultdict(int)
    for r in sales_rows:
        b: datetime = r["bucket_at"]
        daily[b.strftime("%Y-%m-%d")] += int(r["units_sold"])
    return (
        compute_price_distribution(pairs, total_qty=total_units, min_samples_warning=10),
        scalar_quantiles(list(daily.values())),
    )


_NON_CONCENTRATION_PROFESSIONS = frozenset(
    {"herbalism", "mining", "skinning", "fishing", "cooking"}
)


def _concentration_tier_pair(recipe: dict[str, Any]) -> tuple[int, int, str] | None:
    """Return (low_tier_item_id, high_tier_item_id, jump_label) for 3-tier or 2-tier recipes."""
    r1 = recipe.get("crafted_item_id_r1")
    r2 = recipe.get("crafted_item_id_r2")
    r3 = recipe.get("crafted_item_id_r3")
    if r2 and r3:
        return int(r2), int(r3), "T2->T3"
    if r1 and r2:
        return int(r1), int(r2), "T1->T2"
    return None


def analyze_crafting_and_concentration(
    *,
    recipes: list[dict[str, Any]],
    reagents_by_recipe: dict[int, list[dict[str, Any]]],
    latest_by_item: dict[int, dict[str, Any]],
    proven_sales_by_item: dict[int, list[dict[str, Any]]],
    items_by_id: dict[int, dict[str, Any]],
    resourcefulness_pct: float = 0.0,
    multicraft_pct: float = 0.0,
    default_concentration_cost: int = 150,
    batch_crafts: int = 10,
    min_proven_trades: int = 4,
    limit: int = 50,
) -> tuple[list[Opportunity], list[Opportunity]]:
    """Return (crafting_opportunities, concentration_opportunities) with full statistical ranges."""
    crafting_opps: list[Opportunity] = []
    concentration_opps: list[Opportunity] = []

    reagent_mult = max(0.5, 1.0 - 0.30 * (max(0.0, min(60.0, resourcefulness_pct)) / 100.0))
    output_mult = 1.0 + 1.10 * (max(0.0, min(60.0, multicraft_pct)) / 100.0)

    dist_cache: dict[
        int, tuple[PriceDistribution, tuple[float | None, float | None, float | None]]
    ] = {}

    def _get_dist(
        iid: int,
    ) -> tuple[PriceDistribution, tuple[float | None, float | None, float | None]]:
        if iid not in dist_cache:
            dist_cache[iid] = _build_item_proven_dist_and_vol(proven_sales_by_item.get(iid, []))
        return dist_cache[iid]

    for recipe in recipes:
        recipe_id = int(recipe["recipe_id"])
        has_unquantified = bool(recipe.get("has_unquantified_slots", False))
        reagents = [r for r in reagents_by_recipe.get(recipe_id, []) if not r.get("is_optional")]

        avg_base_qty = (
            float(recipe.get("crafted_qty_min") or 1.0)
            + float(recipe.get("crafted_qty_max") or 1.0)
        ) / 2.0
        effective_output_qty = avg_base_qty * output_mult

        # 1. Calculate exact depth-adjusted reagent cost ONLY when all reagent quantities are known
        raw_reagent_cost = 0
        reagent_breakdown: list[dict[str, Any]] = []
        reagent_flags: list[ManipulationFlag] = []
        reagents_complete = not has_unquantified and len(reagents) > 0

        if reagents_complete:
            for r in reagents:
                r_item_id = int(r["item_id"])
                r_qty = int(r["quantity"])
                r_latest = latest_by_item.get(r_item_id)
                unit_buy, price_src = _reagent_buy_price(r_latest, r_qty * batch_crafts)
                if unit_buy is None:
                    reagents_complete = False
                    break
                r_dist, _ = _get_dist(r_item_id)
                if (
                    r_dist.p75_copper
                    and r_dist.mad_copper is not None
                    and unit_buy > r_dist.p75_copper + 3 * max(r_dist.mad_copper, 1)
                ):
                    reagent_flags.append(ManipulationFlag.POSSIBLE_RESET_SPIKE)
                line_cost = unit_buy * r_qty
                raw_reagent_cost += line_cost
                r_name = (items_by_id.get(r_item_id) or {}).get("name") or f"Item #{r_item_id}"
                reagent_breakdown.append(
                    {
                        "item_id": r_item_id,
                        "item_name": r_name,
                        "quantity": r_qty,
                        "unit_cost_copper": unit_buy,
                        "line_cost_copper": line_cost,
                        "source": price_src,
                        "proven_p50_copper": r_dist.p50_copper,
                    }
                )

        effective_reagent_cost = int(round(raw_reagent_cost * reagent_mult))

        # 2. Standard Crafting — STRICTLY requires complete, exact reagent quantities!
        if reagents_complete and raw_reagent_cost > 0:
            output_candidates: list[tuple[str, int]] = []
            for rank_label, col in (
                ("Tier 3", "crafted_item_id_r3"),
                ("Tier 2", "crafted_item_id_r2"),
                ("Tier 1", "crafted_item_id_r1"),
                ("Base", "crafted_item_id"),
            ):
                out_id = recipe.get(col)
                if out_id and int(out_id) not in {cid for _, cid in output_candidates}:
                    output_candidates.append((rank_label, int(out_id)))

            for rank_label, out_id in output_candidates:
                out_dist, (v25, v50, v75) = _get_dist(out_id)
                if out_dist.n < min_proven_trades or not out_dist.p50_copper:
                    continue

                unit_profit, batch_profit = compute_profit_range(
                    effective_reagent_cost,
                    out_dist,
                    ah_cut_factor=AH_CUT_FACTOR,
                    output_qty=effective_output_qty,
                    batch_qty=batch_crafts,
                )
                base_unit_profit, _ = compute_profit_range(
                    raw_reagent_cost,
                    out_dist,
                    ah_cut_factor=AH_CUT_FACTOR,
                    output_qty=avg_base_qty,
                    batch_qty=1,
                )
                if unit_profit.median_copper <= 0:
                    continue

                flags = list(dict.fromkeys([*out_dist.flags, *reagent_flags]))
                sample_factor = min(1.0, out_dist.n / 60.0)
                pess_bonus = 0.25 if unit_profit.pessimistic_copper > 0 else 0.0
                conf = round(
                    max(
                        0.10,
                        min(0.98, 0.55 * sample_factor + 0.20 + pess_bonus - 0.10 * len(flags)),
                    ),
                    2,
                )

                out_name = (items_by_id.get(out_id) or {}).get(
                    "name"
                ) or f"{recipe['name']} ({rank_label})"
                crafting_opps.append(
                    Opportunity(
                        strategy=StrategyKind.CRAFTING,
                        item_id=out_id,
                        item_name=out_name,
                        variant_key=rank_label.lower().replace(" ", "_"),
                        evidence_tier=SaleEvidenceTier.TIER1_PROVEN_PARTIAL,
                        casual_effort=CasualEffort.LOW,
                        action_summary=(
                            f"Craft {batch_crafts}× {out_name} ({recipe['profession_name']}): "
                            f"reagents {format_gold(effective_reagent_cost)} -> "
                            f"proven p50 {format_gold(out_dist.p50_copper)}"
                        ),
                        buy_cost_copper=effective_reagent_cost,
                        buy_cost_context=(
                            f"Depth-weighted reagents for {batch_crafts} crafts "
                            f"(Res {resourcefulness_pct:.0f}%, MC {multicraft_pct:.0f}%)"
                        ),
                        sell_distribution=out_dist,
                        unit_profit=unit_profit,
                        batch_qty=batch_crafts,
                        batch_profit=batch_profit,
                        proven_daily_volume_p25=v25,
                        proven_daily_volume_p50=v50,
                        proven_daily_volume_p75=v75,
                        sample_size=out_dist.n,
                        confidence_score=conf,
                        manipulation_flags=flags,
                        details={
                            "recipe_id": recipe_id,
                            "recipe_name": recipe["name"],
                            "profession_name": recipe["profession_name"],
                            "rank_label": rank_label,
                            "raw_reagent_cost_copper": raw_reagent_cost,
                            "zero_proc_median_profit_copper": base_unit_profit.median_copper,
                            "reagents": reagent_breakdown,
                        },
                    )
                )

        # 3. Concentration Value (supports both 3-tier T2->T3 and Midnight 2-tier T1->T2!)
        if (
            str(recipe.get("profession_name") or "").strip().lower()
            in _NON_CONCENTRATION_PROFESSIONS
        ):
            continue
        tier_pair = _concentration_tier_pair(recipe)
        if tier_pair is None:
            continue
        low_id, high_id, jump_label = tier_pair
        low_dist, _ = _get_dist(low_id)
        high_dist, (v25, v50, v75) = _get_dist(high_id)
        conc_cost = int(recipe.get("concentration_cost") or default_concentration_cost)
        if (
            conc_cost <= 0
            or low_dist.n < min_proven_trades
            or high_dist.n < min_proven_trades
            or not low_dist.p50_copper
            or not high_dist.p50_copper
        ):
            continue

        full_bar_crafts = max(1, 1000 // conc_cost)
        high_name = (items_by_id.get(high_id) or {}).get(
            "name"
        ) or f"{recipe['name']} ({jump_label})"

        if reagents_complete and raw_reagent_cost > 0:
            unit_conc_profit, _ = compute_profit_range(
                effective_reagent_cost,
                high_dist,
                ah_cut_factor=AH_CUT_FACTOR,
                output_qty=effective_output_qty,
                batch_qty=1,
            )
            buy_cost_c = effective_reagent_cost
            buy_ctx = f"Reagents + {conc_cost} Conc ({recipe['profession_name']})"
            basis_mode = "full_net_profit"
        else:
            # Unquantified Blizzard modified_crafting_slots: reagent costs cancel out in the
            # incremental jump from low_tier -> high_tier! Compute exact cross-quantile spread:
            #   pessimistic = high_p10 * 0.95 - low_p75 * 0.95
            #   median      = high_p50 * 0.95 - low_p50 * 0.95
            #   optimistic  = high_p90 * 0.95 - low_p25 * 0.95
            low_p25 = low_dist.p25_copper or low_dist.p50_copper
            low_p50 = low_dist.p50_copper
            low_p75 = low_dist.p75_copper or low_dist.p50_copper
            high_p10 = high_dist.p10_copper or high_dist.p50_copper
            high_p50 = high_dist.p50_copper
            high_p90 = high_dist.p90_copper or high_dist.p50_copper

            pess_delta = int(round((high_p10 - low_p75) * effective_output_qty * AH_CUT_FACTOR))
            med_delta = int(round((high_p50 - low_p50) * effective_output_qty * AH_CUT_FACTOR))
            opt_delta = int(round((high_p90 - low_p25) * effective_output_qty * AH_CUT_FACTOR))
            opp_cost = int(round(low_p50 * effective_output_qty * AH_CUT_FACTOR))
            unit_conc_profit = ProfitRange(
                pessimistic_copper=pess_delta,
                median_copper=med_delta,
                optimistic_copper=opt_delta,
                pessimistic_roi_pct=round((pess_delta / max(1, opp_cost)) * 100.0, 1),
                median_roi_pct=round((med_delta / max(1, opp_cost)) * 100.0, 1),
                optimistic_roi_pct=round((opt_delta / max(1, opp_cost)) * 100.0, 1),
            )
            buy_cost_c = opp_cost
            buy_ctx = (
                f"{jump_label} incremental premium (forgone low-tier net {format_gold(opp_cost)}; "
                f"Blizzard omits slotted reagent qtys)"
            )
            basis_mode = "tier_jump_premium"

        if unit_conc_profit.median_copper <= 0:
            continue

        gpc_pess = int(round(unit_conc_profit.pessimistic_copper / conc_cost))
        gpc_med = int(round(unit_conc_profit.median_copper / conc_cost))
        gpc_opt = int(round(unit_conc_profit.optimistic_copper / conc_cost))

        batch_profit = ProfitRange(
            pessimistic_copper=unit_conc_profit.pessimistic_copper * full_bar_crafts,
            median_copper=unit_conc_profit.median_copper * full_bar_crafts,
            optimistic_copper=unit_conc_profit.optimistic_copper * full_bar_crafts,
            pessimistic_roi_pct=unit_conc_profit.pessimistic_roi_pct,
            median_roi_pct=unit_conc_profit.median_roi_pct,
            optimistic_roi_pct=unit_conc_profit.optimistic_roi_pct,
        )
        flags = list(dict.fromkeys([*high_dist.flags, *low_dist.flags, *reagent_flags]))
        sample_factor = min(1.0, min(low_dist.n, high_dist.n) / 50.0)
        pess_bonus = 0.25 if unit_conc_profit.pessimistic_copper > 0 else 0.0
        conf = round(
            max(0.10, min(0.98, 0.55 * sample_factor + 0.20 + pess_bonus - 0.10 * len(flags))),
            2,
        )
        prefix = (
            f"Spend {conc_cost} Conc ({full_bar_crafts}× / 4d) on {high_name}"
            if basis_mode == "full_net_profit"
            else f"{jump_label} Conc ({conc_cost} Conc, {full_bar_crafts}× / 4d) on {high_name}"
        )
        concentration_opps.append(
            Opportunity(
                strategy=StrategyKind.CONCENTRATION,
                item_id=high_id,
                item_name=high_name,
                variant_key=f"conc_{jump_label.lower().replace('->', '_')}",
                evidence_tier=SaleEvidenceTier.TIER1_PROVEN_PARTIAL,
                casual_effort=CasualEffort.TRIVIAL,
                action_summary=(
                    f"{prefix}: {format_gold(gpc_med)}/conc "
                    f"({format_gold(gpc_pess)}–{format_gold(gpc_opt)})"
                ),
                buy_cost_copper=buy_cost_c,
                buy_cost_context=buy_ctx,
                sell_distribution=high_dist,
                unit_profit=unit_conc_profit,
                batch_qty=full_bar_crafts,
                batch_profit=batch_profit,
                proven_daily_volume_p25=v25,
                proven_daily_volume_p50=v50,
                proven_daily_volume_p75=v75,
                sample_size=min(low_dist.n, high_dist.n),
                confidence_score=conf,
                manipulation_flags=flags,
                details={
                    "recipe_id": recipe_id,
                    "profession_name": recipe["profession_name"],
                    "basis_mode": basis_mode,
                    "jump_label": jump_label,
                    "concentration_cost": conc_cost,
                    "crafts_per_1000_conc": full_bar_crafts,
                    "copper_per_concentration": {
                        "pessimistic": gpc_pess,
                        "median": gpc_med,
                        "optimistic": gpc_opt,
                    },
                    "low_tier_item_id": low_id,
                    "low_tier_proven_p50_copper": low_dist.p50_copper,
                    "unquantified_slot_names": list(recipe.get("unquantified_slot_names") or []),
                    "reagents": reagent_breakdown,
                },
            )
        )

    crafting_opps.sort(
        key=lambda o: (
            o.unit_profit.pessimistic_copper > 0,
            o.confidence_score * max(0, o.batch_profit.median_copper),
        ),
        reverse=True,
    )
    concentration_opps.sort(
        key=lambda o: (
            o.unit_profit.pessimistic_copper > 0,
            o.details["copper_per_concentration"]["median"] * o.confidence_score,
        ),
        reverse=True,
    )
    return crafting_opps[:limit], concentration_opps[:limit]


def classify_profession_tree(profession_name: str, recipe_name: str, item_subclass: str) -> str:
    """Map a tiered crafting recipe to its human-readable Midnight specialization tree."""
    prof = profession_name.strip()
    name = recipe_name.strip()
    sub = item_subclass.strip()
    if prof == "Alchemy":
        if "Flask" in name or "Phial" in name or "Flask" in sub:
            return "Flasks & Phials"
        if any(
            kw in name
            for kw in ("Potion", "Draught", "Serum", "Tincture", "Preservation", "Potential")
        ):
            return "Potions"
        return "Reagents & Transmutes"
    if prof == "Enchanting":
        if "Weapon" in name:
            return "Weapon Enchants"
        if any(kw in name for kw in ("Chest", "Helm", "Shoulders", "Boots", "Cloak", "Bracer")):
            return "Armor Enchants (Helm/Chest/Shoulders/Boots)"
        if "Ring" in name:
            return "Ring Enchants"
        if "Tool" in name:
            return "Profession Tool Enchants"
        return "Oils & Reagents"
    if prof == "Jewelcrafting":
        gem_subs = {
            "Intellect",
            "Agility",
            "Strength",
            "Stamina",
            "Critical Strike",
            "Haste",
            "Mastery",
            "Versatility",
            "Multiple Stats",
            "Other",
            "Prismatic",
        }
        gem_words = (
            "Peridot",
            "Amethyst",
            "Lapis",
            "Garnet",
            "Diamond",
            "Amber",
            "Ruby",
            "Emerald",
        )
        if sub in gem_subs or any(w in name for w in gem_words):
            return "Gem Cutting"
        return "Prisms, Settings & Reagents"
    if prof == "Inscription":
        if "Missive" in name:
            return "Missives"
        if "Contract" in name:
            return "Contracts"
        if any(kw in name for kw in ("Ink", "Cipher", "Pigment", "Azeroot")):
            return "Inks & Milling"
        if "Vantus" in name or "Darkmoon" in name:
            return "Vantus & Darkmoon"
        return sub or "General"
    if prof == "Blacksmithing":
        if "Alloy" in name:
            return "Alloys & Smelting"
        if any(kw in name for kw in ("Stone", "Weightstone", "Whetstone")):
            return "Weapon Stones"
        return sub or "General"
    if prof == "Tailoring":
        if "Spellthread" in name:
            return "Spellthreads"
        if "Bolt" in name:
            return "Bolts & Weaving"
        if "Lining" in name or "Optional" in sub:
            return "Embellishments & Linings"
        return sub or "General"
    if prof == "Leatherworking":
        if "Armor Kit" in name:
            return "Armor Kits"
        if any(kw in name for kw in ("Hide", "Leather", "Chitin")):
            return "Hides & Tanning"
        return sub or "General"
    if prof == "Engineering":
        if any(kw in name for kw in ("Cogwheel", "Tinker", "Scope")):
            return "Cogwheels, Tinkers & Scopes"
        return "Parts & Reagents"
    return sub or "General"


def rank_profession_trees(
    *,
    recipes: list[dict[str, Any]],
    latest_by_item: dict[int, dict[str, Any]],
    proven_sales_by_item: dict[int, list[dict[str, Any]]],
    items_by_id: dict[int, dict[str, Any]],
    observed_hours: int = 24,
    default_concentration_cost: int = 150,
    min_high_tier_trades: int = 2,
) -> dict[str, Any]:
    """Rank crafting professions and specialization trees by live EU T1->T2 spreads & turnover."""
    obs_days = max(1.0 / 24.0, max(1, observed_hours) / 24.0)
    full_bar_crafts = max(1, 1000 // max(10, default_concentration_cost))

    dist_cache: dict[
        int, tuple[PriceDistribution, tuple[float | None, float | None, float | None]]
    ] = {}
    gold_vol_cache: dict[int, int] = {}

    def _get_item_stats(iid: int) -> tuple[PriceDistribution, int]:
        if iid not in dist_cache:
            sales = proven_sales_by_item.get(iid, [])
            dist_cache[iid] = _build_item_proven_dist_and_vol(sales)
            gold_vol_cache[iid] = sum(
                int(r["unit_price_copper"]) * int(r["units_sold"]) for r in sales
            )
        return dist_cache[iid][0], gold_vol_cache[iid]

    by_tree: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    by_prof: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for recipe in recipes:
        prof = str(recipe.get("profession_name") or "").strip()
        if not prof or prof.lower() in _NON_CONCENTRATION_PROFESSIONS:
            continue
        tier_pair = _concentration_tier_pair(recipe)
        if tier_pair is None:
            continue
        low_id, high_id, jump_label = tier_pair
        high_dist, high_gold_vol = _get_item_stats(high_id)
        if high_dist.n < min_high_tier_trades or not high_dist.p50_copper:
            continue

        low_dist, _ = _get_item_stats(low_id)
        low_p25 = low_dist.p25_copper or low_dist.p50_copper
        low_p50 = low_dist.p50_copper
        low_p75 = low_dist.p75_copper or low_dist.p50_copper
        low_proven = low_p50 is not None
        if not low_p50:
            low_latest = latest_by_item.get(low_id)
            min_ask = int((low_latest or {}).get("min_copper") or 0)
            if min_ask <= 0:
                continue
            low_p25 = low_p50 = low_p75 = min_ask

        assert low_p25 is not None and low_p50 is not None and low_p75 is not None
        high_p25 = high_dist.p25_copper or high_dist.p50_copper
        high_p50 = high_dist.p50_copper
        high_p75 = high_dist.p75_copper or high_dist.p50_copper

        avg_qty = (
            float(recipe.get("crafted_qty_min") or 1.0)
            + float(recipe.get("crafted_qty_max") or 1.0)
        ) / 2.0
        spread_p25 = int(round((high_p25 - low_p75) * avg_qty * AH_CUT_FACTOR))
        spread_p50 = int(round((high_p50 - low_p50) * avg_qty * AH_CUT_FACTOR))
        spread_p75 = int(round((high_p75 - low_p25) * avg_qty * AH_CUT_FACTOR))

        item_meta = items_by_id.get(high_id) or {}
        tree = classify_profession_tree(
            prof, str(recipe.get("name") or ""), str(item_meta.get("item_subclass") or "")
        )
        entry = {
            "recipe_id": int(recipe["recipe_id"]),
            "recipe_name": str(recipe.get("name") or f"Recipe #{recipe['recipe_id']}"),
            "profession_name": prof,
            "tree_name": tree,
            "jump_label": jump_label,
            "low_item_id": low_id,
            "high_item_id": high_id,
            "low_price_p50": low_p50,
            "high_price_p50": high_p50,
            "low_proven": low_proven,
            "low_n": low_dist.n,
            "high_n": high_dist.n,
            "spread_p25": spread_p25,
            "spread_p50": spread_p50,
            "spread_p75": spread_p75,
            "t2_daily_units": high_dist.total_qty / obs_days,
            "t2_daily_gold_copper": high_gold_vol / obs_days,
            "has_unquantified_slots": bool(recipe.get("has_unquantified_slots", False)),
        }
        by_tree[(prof, tree)].append(entry)
        by_prof[prof].append(entry)

    delve_base = float(CASUAL_DELVE_BASELINE_COPPER_PER_MIN)

    def _summarize_group(
        prof: str, tree: str | None, entries: list[dict[str, Any]]
    ) -> dict[str, Any]:
        pos = sorted((e for e in entries if e["spread_p50"] > 0), key=lambda x: -x["spread_p50"])
        best = pos[0] if pos else max(entries, key=lambda x: x["spread_p50"])
        top3 = pos[:3]
        top3_avg = int(round(sum(x["spread_p50"] for x in top3) / len(top3))) if top3 else 0
        bar_p25 = best["spread_p25"] * full_bar_crafts
        bar_p50 = best["spread_p50"] * full_bar_crafts
        bar_p75 = best["spread_p75"] * full_bar_crafts
        top3_bar_p50 = top3_avg * full_bar_crafts
        daily_gold = int(round(sum(x["t2_daily_gold_copper"] for x in entries)))
        daily_units = round(sum(x["t2_daily_units"] for x in entries), 1)
        total_n = sum(int(x["high_n"]) for x in entries)
        # 2-minute session every 4 days -> copper/min vs casual 4-delves/hr baseline
        delve_mult = round((bar_p50 / 2.0) / delve_base, 1) if bar_p50 > 0 else 0.0
        caveat = (
            "1× conservative unit spread (actual flasks/potions often craft 2×–5× + Multicraft)"
            if prof == "Alchemy" and best["has_unquantified_slots"]
            else ""
        )
        return {
            "profession_name": prof,
            "tree_name": tree,
            "active_recipes": len(entries),
            "profitable_recipes": len(pos),
            "best_spread_p25_copper": best["spread_p25"],
            "best_spread_p50_copper": best["spread_p50"],
            "best_spread_p75_copper": best["spread_p75"],
            "top3_avg_spread_copper": top3_avg,
            "crafts_per_bar": full_bar_crafts,
            "best_bar_p25_copper": bar_p25,
            "best_bar_p50_copper": bar_p50,
            "best_bar_p75_copper": bar_p75,
            "top3_bar_p50_copper": top3_bar_p50,
            "delve_multiple_p50": delve_mult,
            "eu_t2_daily_gold_copper": daily_gold,
            "eu_t2_daily_units": daily_units,
            "total_t1_samples": total_n,
            "leader_item_id": best["high_item_id"],
            "leader_recipe_name": best["recipe_name"],
            "leader_low_copper": best["low_price_p50"],
            "leader_high_copper": best["high_price_p50"],
            "leader_low_proven": best["low_proven"],
            "leader_n": best["high_n"],
            "yield_caveat": caveat,
        }

    professions = [_summarize_group(prof, None, entries) for prof, entries in by_prof.items()]
    professions.sort(
        key=lambda p: (
            p["profitable_recipes"] > 0,
            p["top3_bar_p50_copper"],
            p["eu_t2_daily_gold_copper"],
        ),
        reverse=True,
    )

    trees = [
        _summarize_group(prof, tree, entries)
        for (prof, tree), entries in by_tree.items()
        if any(e["spread_p50"] > 0 for e in entries)
    ]
    trees.sort(
        key=lambda t: (
            t["best_bar_p50_copper"],
            t["eu_t2_daily_gold_copper"],
        ),
        reverse=True,
    )

    return {
        "observed_hours": observed_hours,
        "observed_days": round(obs_days, 2),
        "default_concentration_cost": default_concentration_cost,
        "crafts_per_bar": full_bar_crafts,
        "professions": professions,
        "trees": trees,
    }
