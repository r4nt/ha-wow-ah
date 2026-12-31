"""Live Concentration tracking, per-character craft plans, Knowledge Advisor, & shopping lists."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from app.analytics.crafting import analyze_crafting_and_concentration
from app.domain.models import Opportunity, format_gold

DEFAULT_CONC_MAX = 1000
DEFAULT_CONC_REGEN_HOURS = 96.0  # 1,000 Concentration over 4 days (96h)


def estimate_live_concentration(
    prof_row: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    """Calculate live regenerated Concentration right now from the last in-game capture."""
    saved_qty = prof_row.get("concentration_qty")
    max_qty = int(prof_row.get("concentration_max") or DEFAULT_CONC_MAX)
    captured_at = prof_row.get("concentration_captured_at")
    if saved_qty is None or captured_at is None or max_qty <= 0:
        return {
            "known": False,
            "current": None,
            "max": max_qty,
            "pct_full": 0.0,
            "hours_to_cap": None,
            "status": "unknown",
        }

    ref_now = now or datetime.now(UTC)
    if isinstance(captured_at, str):
        captured_at = datetime.fromisoformat(captured_at)
    elapsed_sec = max(0.0, (ref_now - captured_at).total_seconds())

    cycle_ms = int(prof_row.get("recharge_cycle_ms") or 0)
    per_cycle = int(prof_row.get("recharge_amount") or 0)
    if cycle_ms > 0 and per_cycle > 0:
        rate_per_sec = per_cycle / (cycle_ms / 1000.0)
    else:
        rate_per_sec = max_qty / (DEFAULT_CONC_REGEN_HOURS * 3600.0)

    gained = int(math.floor(elapsed_sec * rate_per_sec))
    current = min(max_qty, max(0, int(saved_qty) + gained))
    missing = max(0, max_qty - current)
    hours_to_cap = round((missing / rate_per_sec) / 3600.0, 1) if rate_per_sec > 0 else None

    if current >= max_qty:
        status = "capped"
    elif hours_to_cap is not None and hours_to_cap <= 12.0:
        status = "near_cap"
    else:
        status = "charging"

    return {
        "known": True,
        "current": current,
        "saved": int(saved_qty),
        "max": max_qty,
        "pct_full": round((current / max_qty) * 100.0, 1),
        "hours_to_cap": hours_to_cap,
        "status": status,
        "captured_at": captured_at.isoformat(),
    }


def _classify_node_lever(
    name: str, description: str, perks: list[dict[str, Any]]
) -> tuple[str, str]:
    """Identify the primary gold-making lever of a KP spec node from its official tooltip text."""
    blob = " ".join([name, description, *(str(p.get("description") or "") for p in perks)]).lower()
    if "ingenuity" in blob or "concentration" in blob:
        return "concentration_efficiency", "Reduces Concentration cost or refunds Concentration"
    if "multicraft" in blob:
        return "multicraft", "Increases Multicraft procs on finished goods"
    if "resourcefulness" in blob:
        return "resourcefulness", "Saves expensive reagents via Resourcefulness"
    if "learn" in blob or "unlock" in blob or "recipe" in blob:
        return "recipe_unlock", "Unlocks new recipes or sub-specialization crafts"
    if "skill" in blob:
        return "skill_boost", "Raises Skill (directly lowers Concentration cost per craft)"
    return "general_mastery", "General profession specialization mastery"


def build_character_action_plans(
    *,
    characters: list[dict[str, Any]],
    professions: list[dict[str, Any]],
    char_recipes: list[dict[str, Any]],
    all_recipes: list[dict[str, Any]],
    reagents_by_recipe: dict[int, list[dict[str, Any]]],
    latest_by_item: dict[int, dict[str, Any]],
    proven_sales_by_item: dict[int, list[dict[str, Any]]],
    items_by_id: dict[int, dict[str, Any]],
    min_proven_trades: int = 5,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build per-alt live Concentration craft plans + copyable Auctionator/TSM shopping lists."""
    recipes_by_id = {int(r["recipe_id"]): r for r in all_recipes}
    profs_by_char: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in professions:
        profs_by_char[str(p["character_key"])].append(p)

    learned_by_char_prof: dict[tuple[str, int], dict[int, dict[str, Any]]] = defaultdict(dict)
    for cr in char_recipes:
        if cr.get("learned"):
            learned_by_char_prof[(str(cr["character_key"]), int(cr["skill_line_id"]))][
                int(cr["recipe_id"])
            ] = cr

    plans: list[dict[str, Any]] = []
    shopping_qty_by_item: dict[int, int] = defaultdict(int)
    near_cap_alerts: list[dict[str, Any]] = []

    for ch in characters:
        ckey = str(ch["character_key"])
        char_profs_out: list[dict[str, Any]] = []

        for prof in profs_by_char.get(ckey, []):
            sl_id = int(prof["skill_line_id"])
            live_conc = estimate_live_concentration(prof, now=now)
            if live_conc["status"] in ("capped", "near_cap"):
                near_cap_alerts.append(
                    {
                        "character_key": ckey,
                        "profession_name": prof["profession_name"],
                        "current": live_conc["current"],
                        "max": live_conc["max"],
                        "hours_to_cap": live_conc["hours_to_cap"],
                        "status": live_conc["status"],
                    }
                )

            learned_map = learned_by_char_prof.get((ckey, sl_id), {})
            # Build character-specific recipe list with exact per-character Concentration cost
            char_recipe_defs: list[dict[str, Any]] = []
            for rid, cr_row in learned_map.items():
                base_rec = recipes_by_id.get(rid)
                if not base_rec:
                    continue
                rec_copy = dict(base_rec)
                exact_cc = int(cr_row.get("exact_conc_cost") or 0)
                if exact_cc > 0:
                    rec_copy["concentration_cost"] = exact_cc
                char_recipe_defs.append(rec_copy)

            craft_opps, conc_opps = analyze_crafting_and_concentration(
                recipes=char_recipe_defs,
                reagents_by_recipe=reagents_by_recipe,
                latest_by_item=latest_by_item,
                proven_sales_by_item=proven_sales_by_item,
                items_by_id=items_by_id,
                resourcefulness_pct=float(prof.get("resourcefulness_pct") or 0.0),
                multicraft_pct=float(prof.get("multicraft_pct") or 0.0),
                min_proven_trades=min_proven_trades,
                limit=8,
            )

            # Attach live-affordable crafts for the top Concentration recommendation
            live_now_val = live_conc.get("current") or 0
            best_conc_action: dict[str, Any] | None = None
            if conc_opps:
                top_c = conc_opps[0]
                ccost = max(1, int(top_c.details.get("concentration_cost") or 150))
                can_craft_now = live_now_val // ccost if live_conc["known"] else 0
                best_conc_action = {
                    "opportunity": top_c.model_dump(mode="json"),
                    "can_craft_now": can_craft_now,
                    "now_profit_p10_copper": top_c.unit_profit.pessimistic_copper * can_craft_now,
                    "now_profit_p50_copper": top_c.unit_profit.median_copper * can_craft_now,
                    "now_profit_p90_copper": top_c.unit_profit.optimistic_copper * can_craft_now,
                }
                # Add required reagents for `can_craft_now` to the consolidated shopping list
                if can_craft_now > 0:
                    for reag in top_c.details.get("reagents") or []:
                        shopping_qty_by_item[int(reag["item_id"])] += (
                            int(reag["quantity"]) * can_craft_now
                        )

            char_profs_out.append(
                {
                    "skill_line_id": sl_id,
                    "profession_name": prof["profession_name"],
                    "skill_tier_name": prof.get("skill_tier_name") or prof["profession_name"],
                    "skill_level": int(prof.get("skill_level") or 0),
                    "max_skill_level": int(prof.get("max_skill_level") or 0),
                    "unspent_kp": int(prof.get("unspent_kp") or 0),
                    "resourcefulness_pct": round(float(prof.get("resourcefulness_pct") or 0.0), 1),
                    "multicraft_pct": round(float(prof.get("multicraft_pct") or 0.0), 1),
                    "ingenuity_pct": round(float(prof.get("ingenuity_pct") or 0.0), 1),
                    "learned_recipe_count": len(learned_map),
                    "live_concentration": live_conc,
                    "best_concentration_action": best_conc_action,
                    "top_concentration_opps": [o.model_dump(mode="json") for o in conc_opps[:5]],
                    "top_crafting_opps": [o.model_dump(mode="json") for o in craft_opps[:5]],
                }
            )

        char_profs_out.sort(
            key=lambda p: (
                p["live_concentration"]["status"] == "capped",
                p["live_concentration"]["pct_full"],
            ),
            reverse=True,
        )
        plans.append(
            {
                "character_key": ckey,
                "name": ch["name"],
                "realm": ch.get("realm") or "",
                "class_name": ch.get("class_name") or "UNKNOWN",
                "level": int(ch.get("level") or 0),
                "last_import_at": ch.get("last_import_at"),
                "professions": char_profs_out,
            }
        )

    # Build consolidated copyable shopping list (Auctionator + TSM + structured JSON for addon)
    shopping_items: list[dict[str, Any]] = []
    auctionator_terms: list[str] = []
    tsm_terms: list[str] = []
    for iid, qty in sorted(shopping_qty_by_item.items(), key=lambda kv: kv[1], reverse=True):
        meta = items_by_id.get(iid) or {}
        name = str(meta.get("name") or f"Item #{iid}")
        base_name = str(meta.get("base_item_name") or name)
        latest = latest_by_item.get(iid) or {}
        unit_c = int(latest.get("cost_buy_10_copper") or latest.get("min_copper") or 0)
        shopping_items.append(
            {
                "item_id": iid,
                "name": name,
                "quantity": qty,
                "est_unit_copper": unit_c,
                "est_total_copper": unit_c * qty,
            }
        )
        auctionator_terms.append(f'"{base_name}"')
        tsm_terms.append(f"i:{iid}")

    return {
        "characters": plans,
        "near_cap_alerts": near_cap_alerts,
        "shopping_list": {
            "items": shopping_items,
            "auctionator_search": ";".join(dict.fromkeys(auctionator_terms)),
            "tsm_group_string": ",".join(tsm_terms),
            "total_est_copper": sum(it["est_total_copper"] for it in shopping_items),
        },
    }


def build_knowledge_investment_advice(
    *,
    professions: list[dict[str, Any]],
    spec_nodes: list[dict[str, Any]],
    all_recipes: list[dict[str, Any]],
    reagents_by_recipe: dict[int, list[dict[str, Any]]],
    latest_by_item: dict[int, dict[str, Any]],
    proven_sales_by_item: dict[int, list[dict[str, Any]]],
    items_by_id: dict[int, dict[str, Any]],
    min_proven_trades: int = 5,
) -> list[dict[str, Any]]:
    """Rank unmaxed Knowledge Point nodes per character profession using live T1 PROVEN data."""
    # Compute EU-wide profession benchmarks once using Tier-1 proven sales
    craft_opps, conc_opps = analyze_crafting_and_concentration(
        recipes=all_recipes,
        reagents_by_recipe=reagents_by_recipe,
        latest_by_item=latest_by_item,
        proven_sales_by_item=proven_sales_by_item,
        items_by_id=items_by_id,
        min_proven_trades=min_proven_trades,
        limit=100,
    )
    conc_by_prof: dict[str, list[Opportunity]] = defaultdict(list)
    for o in conc_opps:
        conc_by_prof[str(o.details.get("profession_name") or "").lower()].append(o)
    craft_by_prof: dict[str, list[Opportunity]] = defaultdict(list)
    for o in craft_opps:
        craft_by_prof[str(o.details.get("profession_name") or "").lower()].append(o)

    nodes_by_char_prof: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for nd in spec_nodes:
        nodes_by_char_prof[(str(nd["character_key"]), int(nd["skill_line_id"]))].append(nd)

    advice_groups: list[dict[str, Any]] = []
    lever_weight = {
        "concentration_efficiency": 1.35,
        "skill_boost": 1.25,
        "recipe_unlock": 1.15,
        "multicraft": 1.10,
        "resourcefulness": 1.05,
        "general_mastery": 0.75,
    }

    for prof in professions:
        ckey = str(prof["character_key"])
        sl_id = int(prof["skill_line_id"])
        pname = str(prof["profession_name"])
        unspent = int(prof.get("unspent_kp") or 0)
        nodes = nodes_by_char_prof.get((ckey, sl_id), [])
        if not nodes:
            continue

        by_id = {int(n["node_id"]): n for n in nodes}
        prof_conc = conc_by_prof.get(pname.lower(), [])
        prof_craft = craft_by_prof.get(pname.lower(), [])
        top_conc = prof_conc[0] if prof_conc else None

        recommendations: list[dict[str, Any]] = []
        for nd in nodes:
            cur_rank = int(nd.get("current_rank") or 0)
            max_rank = int(nd.get("max_rank") or 0)
            if max_rank <= 0 or cur_rank >= max_rank:
                continue

            parent_id = int(nd.get("parent_node_id") or 0)
            parent = by_id.get(parent_id)
            parent_ready = parent is None or int(parent.get("current_rank") or 0) > 0
            remaining_kp = max_rank - cur_rank

            perks = list(nd.get("perks_json") or [])
            locked_perks = sorted(
                (
                    p
                    for p in perks
                    if not p.get("unlocked") and int(p.get("unlock_rank") or 0) > cur_rank
                ),
                key=lambda p: int(p.get("unlock_rank") or 0),
            )
            next_perk = locked_perks[0] if locked_perks else None
            kp_to_next_perk = (
                max(1, int(next_perk["unlock_rank"]) - cur_rank) if next_perk else remaining_kp
            )

            lever, lever_reason = _classify_node_lever(
                str(nd.get("name") or ""),
                str(nd.get("description") or ""),
                locked_perks or perks,
            )

            # Check if this node's name/tab/description directly mentions a top proven craft
            node_text = (
                f"{nd.get('tab_name', '')} {nd.get('name', '')} {nd.get('description', '')}"
            ).lower()
            matched_opp: Opportunity | None = None
            for cand in (*prof_conc, *prof_craft):
                words = [w for w in cand.item_name.lower().split() if len(w) >= 5]
                if any(w in node_text for w in words):
                    matched_opp = cand
                    break
            anchor_opp = matched_opp or top_conc

            # Conservative priority score: prefers immediately unlockable nodes with close
            # next-perk milestones that directly boost proven Concentration / Skill / Multicraft
            base_val = 0.0
            market_anchor_text = "Waiting for >=5 Tier-1 proven sales in this profession"
            if anchor_opp is not None:
                gpc = anchor_opp.details.get("copper_per_concentration") or {}
                med_bar = max(0, anchor_opp.batch_profit.median_copper)
                p10_bar = anchor_opp.batch_profit.pessimistic_copper
                base_val = (med_bar / max(1, kp_to_next_perk)) * (
                    1.25 if matched_opp is not None else 0.70
                )
                if gpc:
                    market_anchor_text = (
                        f"Anchored to {anchor_opp.item_name} (n={anchor_opp.sample_size} T1 fills: "
                        f"{format_gold(gpc.get('pessimistic'))}–{format_gold(gpc.get('median'))}–"
                        f"{format_gold(gpc.get('optimistic'))}/conc)"
                    )
                else:
                    market_anchor_text = (
                        f"Anchored to {anchor_opp.item_name} (n={anchor_opp.sample_size} T1 fills: "
                        f"batch {format_gold(p10_bar)}–{format_gold(med_bar)})"
                    )

            readiness_mult = (
                1.2
                if (parent_ready and unspent >= kp_to_next_perk)
                else (1.0 if parent_ready else 0.55)
            )
            score = round(
                lever_weight.get(lever, 0.8) * readiness_mult * (base_val / 10_000.0 + 10.0), 1
            )

            recommendations.append(
                {
                    "tab_name": nd.get("tab_name") or "",
                    "node_id": int(nd["node_id"]),
                    "name": nd["name"],
                    "current_rank": cur_rank,
                    "max_rank": max_rank,
                    "remaining_kp": remaining_kp,
                    "kp_to_next_perk": kp_to_next_perk,
                    "can_invest_now": parent_ready and unspent > 0,
                    "can_hit_next_perk_now": parent_ready and unspent >= kp_to_next_perk,
                    "lever": lever,
                    "lever_reason": lever_reason,
                    "next_perk_rank": int(next_perk["unlock_rank"]) if next_perk else None,
                    "next_perk_desc": str(next_perk.get("description") or "") if next_perk else "",
                    "market_anchor": market_anchor_text,
                    "matched_directly": matched_opp is not None,
                    "priority_score": score,
                }
            )

        recommendations.sort(
            key=lambda r: (r["can_hit_next_perk_now"], r["priority_score"]), reverse=True
        )
        advice_groups.append(
            {
                "character_key": ckey,
                "profession_name": pname,
                "skill_tier_name": prof.get("skill_tier_name") or pname,
                "unspent_kp": unspent,
                "total_nodes": len(nodes),
                "unmaxed_nodes": len(recommendations),
                "recommendations": recommendations[:12],
            }
        )

    return advice_groups
