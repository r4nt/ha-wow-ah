"""Next Actions Ledger: highest-impact payouts, missing-data scans, leveling playbooks,
and recipe acquisition guide.

Strictly enforces data honesty:
  - Immediate payouts come ONLY from verified opportunities (exact verified mat costs or
    strictly gated EU arbitrage/hard floors) with full g/min & Delve-multiple ranges.
  - Unverified professions are ranked by TOTAL EU REGION MARKET VOLUME (explicitly labeled
    as gross EU buyer volume, never personal profit!) so you scan the biggest markets first.
  - Profession Leveling & Setup Playbooks give concrete Option A / Option B paths grounded
    in live EU base reagent prices and real cheap (<500g) AH scrolls for instant First-Craft
    Knowledge Points & skill-ups.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from app.analytics.crafting import _NON_CONCENTRATION_PROFESSIONS, classify_profession_tree
from app.domain.models import Opportunity, format_gold, opportunity_roi_time_sort_key

# Curated Midnight casual leveling & KP-efficiency playbooks (grounded in live EU data at runtime)
_PROFESSION_PLAYBOOKS: dict[str, dict[str, Any]] = {
    "Enchanting": {
        "base_reagent_names": ["Eversinging Dust", "Radiant Shard", "Dawn Crystal"],
        "kp_focus": "Weapon & Armor Enchants + Ingenuity / Concentration efficiency",
        "patron_tip": "Buy cheapest T1 mats on EU Commodity AH (44%–49% off T2 right now)",
        "fast_steps": [
            (
                "Train baseline Midnight enchants and craft each once for First-Craft KP "
                "(+1 KP each) using T1 dust/shards."
            ),
            (
                "Buy cheap (<500g) EU AH Formula scrolls listed below for extra First-Craft KP "
                "+ orange skill-ups."
            ),
            (
                "Disenchant cheap Midnight BoE greens/blues or buy T1 Eversinging Dust to push "
                "past 50+ skill via Shattering & basic enchants."
            ),
            (
                "Rush Ingenuity & Weapon/Armor Enchant nodes so Concentration crafts drop "
                "toward 50–100 Conc."
            ),
        ],
        "budget_steps": [
            "Collect one-time Midnight Enchanting treasures + weekly Treatise + weekly quest.",
            "Only craft First-Craft bonuses using cheap T1 dust/shards (skip Dawn Crystal crafts).",
            "Park at 50–65 skill and dump Concentration every 4 days on verified T2 enchants.",
        ],
    },
    "Alchemy": {
        "base_reagent_names": ["Sanguithorn", "Mana Lily", "Argentleaf"],
        "kp_focus": "Alchemical Mastery + Flasks & Phials (highest EU raid-night liquidity)",
        "patron_tip": "Buy T1 herbs on EU Commodity AH (88%–98% cheaper than T2!)",
        "fast_steps": [
            (
                "Craft trainer potions/flasks once for First-Craft KP using dirt-cheap T1 herbs, "
                "then run Experimentation to unlock Flask recipes."
            ),
            "Buy cheap (<500g) AH Recipe scrolls below for fast First-Craft KP without herb burn.",
            (
                "Spec into Flasks & Phials + Multicraft / Resourcefulness (2× base flask output "
                "multiplies Concentration value)."
            ),
            "Time T2 Flask sales for Wednesday/Thursday EU raid-night peaks.",
        ],
        "budget_steps": [
            "Use cheap T1 Sanguithorn / Mana Lily for daily Experimentation & First-Craft KP.",
            "Grab Midnight Alchemy treasures + weekly Treatise before buying expensive mats.",
            "Once Flasks unlock, spend Concentration every 4 days for 2-minute instant-sell gold.",
        ],
    },
    "Jewelcrafting": {
        "base_reagent_names": ["Dusk-Shrouded Stone", "Glimmering Gemdust", "Kaleidoscopic Prism"],
        "kp_focus": "Gem Cutting (broadest T2 market) + Shaping / Concentration efficiency",
        "patron_tip": "Use cheapest T1 ore/stone/gemdust on EU Commodity AH for First-Craft KP",
        "fast_steps": [
            (
                "Prospect cheap T1 Midnight ore or buy T1 base gems for First-Craft KP on every "
                "trainer cut."
            ),
            "Grab cheap (<500g) AH Design scrolls below for easy First-Craft KP + skill-ups.",
            "Prioritize Gem Cutting nodes covering the highest-volume secondary stat cuts.",
            "Scan Jewelcrafting in-game with HaWowAhCompanion to verify exact slot counts.",
        ],
        "budget_steps": [
            "Grab weekly Treatise + Midnight JC treasures + cheap T1 First-Craft cuts only.",
            (
                "Avoid buying expensive (>5k) Design scrolls until verified net profit pays back "
                "the scroll in <4 weeks."
            ),
        ],
    },
}


def classify_recipe_acquisition(
    *,
    source_text: str = "",
    scroll_name: str | None = None,
    scroll_eu_min_copper: int | None = None,
    scroll_eu_p50_copper: int | None = None,
    scroll_vendor_copper: int | None = None,
    scroll_realms_listed: int = 0,
) -> tuple[str, str, str]:
    """Classify (acquisition_kind, difficulty, human_summary) from in-game source & AH scrolls.

    Difficulty levels:
      - 'easy': Trainer, starter quest, cheap vendor, or AH BoE scroll < 5,000g
      - 'moderate': KP Specialization unlock, Discovery, Dungeon/Delve drop, or AH scroll 5k-25k
      - 'hard': Renown/Reputation grind, Raid/Mythic/PvP/Honor grind, or AH scroll > 25,000g
      - 'unknown': Not yet scanned in-game and no BoE scroll listed on EU AH
    """
    src = (source_text or "").strip()
    src_l = src.lower()

    # 1. Explicit in-game Blizzard source text (from HaWowAhCompanion scan)
    if src:
        if any(
            kw in src_l for kw in ("renown", "reputation", "exalted", "revered", "quartermaster")
        ):
            return "renown_vendor", "hard", src
        if any(kw in src_l for kw in ("raid", "mythic", "pvp", "conquest", "honor", "gladiator")):
            return "raid_or_pvp", "hard", src
        if any(kw in src_l for kw in ("specialization", "knowledge", "talent")):
            return "specialization", "moderate", src
        if any(kw in src_l for kw in ("acuity", "moxie", "artisan", "consortium")):
            return "artisan_vendor", "moderate", src
        if any(kw in src_l for kw in ("dungeon", "delve", "world boss", "world quest", "treasure")):
            return "drop_or_world", "moderate", src
        if "discovery" in src_l or "experimentation" in src_l:
            return "discovery", "moderate", src
        if "trainer" in src_l:
            return "trainer", "easy", src
        if "vendor" in src_l:
            if scroll_eu_p50_copper and scroll_eu_p50_copper > 250_000_000:
                return "vendor", "hard", src
            return "vendor", "easy", src
        if "drop" in src_l:
            if scroll_eu_p50_copper and scroll_eu_p50_copper > 250_000_000:
                return "ah_boe_drop", "hard", f"{src} (AH ~{format_gold(scroll_eu_p50_copper)})"
            if scroll_eu_p50_copper and scroll_eu_p50_copper >= 50_000_000:
                return "ah_boe_drop", "moderate", f"{src} (AH ~{format_gold(scroll_eu_p50_copper)})"
            return "drop_or_world", "moderate", src

    # 2. Live EU AH BoE recipe scroll (Formula:/Design:/Pattern:/Plans:/Recipe:/Technique:)
    if scroll_name and scroll_realms_listed > 0 and scroll_eu_min_copper:
        ref_price = scroll_eu_p50_copper or scroll_eu_min_copper
        if ref_price > 250_000_000:  # > 25,000g
            diff = "hard"
        elif ref_price >= 50_000_000:  # 5,000g - 25,000g
            diff = "moderate"
        else:
            diff = "easy"
        return (
            "ah_boe_drop",
            diff,
            f"AH BoE drop: {scroll_name} ({scroll_realms_listed} EU realms)",
        )

    if scroll_name and scroll_vendor_copper and scroll_vendor_copper > 0:
        return (
            "vendor_or_rep",
            "moderate",
            f"Bind-on-pickup scroll ({scroll_name}, vendor base {format_gold(scroll_vendor_copper)}"
            " — scan profession in-game for exact Renown/vendor reqs)",
        )

    return (
        "unknown",
        "unknown",
        "Trainer, Specialization tree, or soulbound unlock (scan profession in-game to confirm)",
    )


def build_next_actions(
    *,
    recipes: list[dict[str, Any]],
    proven_sales_by_item: dict[int, list[dict[str, Any]]],
    items_by_id: dict[int, dict[str, Any]],
    scroll_market_by_item: dict[int, dict[str, Any]],
    learned_recipe_ids: set[int],
    observed_hours: int,
    character_count: int,
    near_cap_alerts: list[dict[str, Any]],
    top_opportunities: list[Opportunity] | None = None,
    character_professions: list[dict[str, Any]] | None = None,
    commodity_latest_by_name: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the Next Actions Ledger: highest-impact payouts, options, scans & recipe sources."""
    obs_days = max(1.0 / 24.0, max(1, observed_hours) / 24.0)

    # Precompute daily EU Tier-1 proven gross market volume per item_id
    item_t1_stats: dict[int, dict[str, Any]] = {}
    for iid, rows in proven_sales_by_item.items():
        trades = sum(int(r["trade_count"]) for r in rows)
        units = sum(int(r["units_sold"]) for r in rows)
        gold_vol = sum(int(r["unit_price_copper"]) * int(r["units_sold"]) for r in rows)
        item_t1_stats[iid] = {
            "trades": trades,
            "daily_units": round(units / obs_days, 1),
            "daily_gold_copper": int(round(gold_vol / obs_days)),
        }

    # 1. Rank professions to scan in-game & build Recipe Acquisition Guide
    by_prof: dict[str, list[dict[str, Any]]] = defaultdict(list)
    recipe_guide_rows: list[dict[str, Any]] = []
    cheap_scrolls_by_prof: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for rec in recipes:
        prof = str(rec.get("profession_name") or "").strip()
        if not prof or prof.lower() in _NON_CONCENTRATION_PROFESSIONS:
            continue
        rid = int(rec["recipe_id"])
        high_id = (
            rec.get("crafted_item_id_r3")
            or rec.get("crafted_item_id_r2")
            or rec.get("crafted_item_id")
        )
        t2_stats = item_t1_stats.get(int(high_id)) if high_id else None
        daily_gold = int(t2_stats["daily_gold_copper"]) if t2_stats else 0
        daily_units = float(t2_stats["daily_units"]) if t2_stats else 0.0
        trades = int(t2_stats["trades"]) if t2_stats else 0
        is_unverified = bool(rec.get("has_unquantified_slots", False))

        high_meta = items_by_id.get(int(high_id)) if high_id else None
        tree = classify_profession_tree(
            prof, str(rec.get("name") or ""), str((high_meta or {}).get("item_subclass") or "")
        )
        by_prof[prof].append(
            {
                "recipe_id": rid,
                "name": str(rec.get("name") or f"Recipe #{rid}"),
                "tree": tree,
                "is_unverified": is_unverified,
                "has_tiers": bool(rec.get("crafted_item_id_r2") or rec.get("crafted_item_id_r3")),
                "daily_gold_copper": daily_gold,
                "daily_units": daily_units,
                "trades": trades,
                "high_item_id": int(high_id) if high_id else None,
            }
        )

        scroll_id = rec.get("recipe_scroll_item_id")
        scroll_mkt = scroll_market_by_item.get(int(scroll_id)) if scroll_id else None
        scroll_meta = items_by_id.get(int(scroll_id)) if scroll_id else None
        source_text = str(rec.get("source_text") or "").strip()

        if (
            scroll_id is not None
            and scroll_mkt
            and scroll_meta
            and int(scroll_mkt["eu_min_copper"]) <= 5_000_000
        ):
            cheap_scrolls_by_prof[prof].append(
                {
                    "recipe_id": rid,
                    "recipe_name": str(rec.get("name") or f"Recipe #{rid}"),
                    "scroll_item_id": int(scroll_id),
                    "scroll_name": str(scroll_meta["name"]),
                    "eu_min_copper": int(scroll_mkt["eu_min_copper"]),
                    "eu_p50_copper": int(scroll_mkt["eu_p50_copper"]),
                    "cheapest_realm": scroll_mkt.get("cheapest_realm_name") or "",
                    "learned": rid in learned_recipe_ids,
                }
            )

        if daily_gold <= 0 and not scroll_mkt and not source_text:
            continue

        acq_kind, acq_diff, acq_summary = classify_recipe_acquisition(
            source_text=source_text,
            scroll_name=str(scroll_meta["name"]) if scroll_meta else None,
            scroll_eu_min_copper=int(scroll_mkt["eu_min_copper"]) if scroll_mkt else None,
            scroll_eu_p50_copper=int(scroll_mkt["eu_p50_copper"]) if scroll_mkt else None,
            scroll_vendor_copper=int(scroll_meta.get("purchase_price_copper") or 0)
            if scroll_meta
            else None,
            scroll_realms_listed=int(scroll_mkt["realms_listed"]) if scroll_mkt else 0,
        )
        recipe_guide_rows.append(
            {
                "recipe_id": rid,
                "recipe_name": str(rec.get("name") or f"Recipe #{rid}"),
                "profession_name": prof,
                "tree_name": tree,
                "high_item_id": int(high_id) if high_id else None,
                "is_verified": not is_unverified,
                "is_learned": rid in learned_recipe_ids,
                "eu_daily_gold_copper": daily_gold,
                "eu_daily_units": daily_units,
                "t1_trades": trades,
                "acquisition_kind": acq_kind,
                "acquisition_difficulty": acq_diff,
                "acquisition_summary": acq_summary,
                "scroll_item_id": int(scroll_id) if scroll_id else None,
                "scroll_name": str(scroll_meta["name"]) if scroll_meta else None,
                "scroll_eu_min_copper": int(scroll_mkt["eu_min_copper"]) if scroll_mkt else None,
                "scroll_eu_p50_copper": int(scroll_mkt["eu_p50_copper"]) if scroll_mkt else None,
                "scroll_cheapest_realm": scroll_mkt.get("cheapest_realm_name")
                if scroll_mkt
                else None,
                "scroll_cheapest_locale": scroll_mkt.get("cheapest_realm_locale")
                if scroll_mkt
                else None,
                "scroll_realms_listed": int(scroll_mkt["realms_listed"]) if scroll_mkt else 0,
            }
        )

    profession_scan_queue: list[dict[str, Any]] = []
    for prof, recs in by_prof.items():
        unverified = [r for r in recs if r["is_unverified"]]
        verified = [r for r in recs if not r["is_unverified"]]
        unv_tiered = [r for r in unverified if r["has_tiers"]]
        unv_daily_gold = sum(r["daily_gold_copper"] for r in unverified)
        unv_daily_units = round(sum(r["daily_units"] for r in unverified), 1)
        top_waiting = sorted(unverified, key=lambda r: -r["daily_gold_copper"])[:3]
        top_trees = list(
            dict.fromkeys(r["tree"] for r in top_waiting if r["daily_gold_copper"] > 0)
        )
        profession_scan_queue.append(
            {
                "profession_name": prof,
                "total_recipes": len(recs),
                "verified_recipes": len(verified),
                "unverified_recipes": len(unverified),
                "unverified_tiered_recipes": len(unv_tiered),
                "needs_scan": len(unverified) > 0,
                "unverified_eu_daily_gold_copper": unv_daily_gold,
                "unverified_eu_daily_units": unv_daily_units,
                "top_waiting_items": [
                    {
                        "name": r["name"],
                        "item_id": r["high_item_id"],
                        "daily_gold_copper": r["daily_gold_copper"],
                    }
                    for r in top_waiting
                    if r["daily_gold_copper"] > 0
                ],
                "top_trees": top_trees,
            }
        )

    profession_scan_queue.sort(
        key=lambda p: (
            p["needs_scan"],
            p["unverified_eu_daily_gold_copper"],
            p["unverified_tiered_recipes"],
        ),
        reverse=True,
    )

    recipe_guide_rows.sort(
        key=lambda r: (
            r["eu_daily_gold_copper"],
            r["scroll_eu_p50_copper"] or 0,
        ),
        reverse=True,
    )

    # 2. Build Highest-Impact Next Actions Ledger (with concrete Option A / B playbooks!)
    ledger: list[dict[str, Any]] = []
    mat_prices = commodity_latest_by_name or {}

    # 2a. Near-cap Concentration alerts (urgent free gold about to be wasted!)
    if near_cap_alerts:
        alert_names = ", ".join(
            f"{a['character_key']} ({a['profession_name']}: {a['pct_full']}%)"
            for a in near_cap_alerts[:3]
        )
        ledger.append(
            {
                "rank_score": 10_000,
                "category": "IMMEDIATE PAYOUT",
                "badge_class": "badge-tv-great",
                "title": f"Dump near-cap Concentration ({len(near_cap_alerts)} profession(s))",
                "payout_headline": "Prevents wasted 4-day Concentration regen",
                "effort_summary": "~2m craft & post",
                "why": f"Near 1,000 cap right now: {alert_names}.",
                "options": [
                    {
                        "label": "Option A — Copy shopping list & craft top T2",
                        "steps": [
                            "Open Characters & KP to copy the Auctionator/TSM reagent list.",
                            "Buy verified mats on EU Commodity AH, craft top play, and post.",
                        ],
                    }
                ],
                "action_href": "/characters",
                "action_label": "Open Concentration Plans",
            }
        )

    # 2b. Top live verified money-makers right now (beats 4 delves/hr!)
    valid_opps = sorted(
        (
            o
            for o in (top_opportunities or [])
            if o.time_value.beats_delves and o.batch_profit.pessimistic_copper > 0
        ),
        key=opportunity_roi_time_sort_key,
        reverse=True,
    )
    if valid_opps:
        best_opp = valid_opps[0]
        btv = best_opp.time_value
        alt_opps = valid_opps[1:3]
        options = [
            {
                "label": f"Option A — Top ROI/time right now ({best_opp.item_name})",
                "steps": [
                    best_opp.action_summary,
                    (
                        f"Expected payout: {format_gold(best_opp.batch_profit.pessimistic_copper)}"
                        f" – {format_gold(best_opp.batch_profit.median_copper)} "
                        f"({format_gold(btv.median_copper_per_min)}/m · "
                        f"{btv.delve_multiple_p50:.1f}× delves, {btv.effort_label})."
                    ),
                ],
            }
        ]
        if alt_opps:
            options.append(
                {
                    "label": "Option B — Runner-up live verified plays",
                    "steps": [
                        (
                            f"{o.item_name}: {format_gold(o.batch_profit.pessimistic_copper)}"
                            f"–{format_gold(o.batch_profit.median_copper)} "
                            f"({format_gold(o.time_value.median_copper_per_min)}/m · "
                            f"{o.time_value.delve_multiple_p50:.1f}× delves)"
                        )
                        for o in alt_opps
                    ],
                }
            )
        ledger.append(
            {
                "rank_score": 8_000 + int(btv.delve_multiple_p50 * 100),
                "category": "LIVE PAYOUT",
                "badge_class": "badge-tv-great",
                "title": (
                    f"Execute top verified play: {best_opp.item_name} "
                    f"({btv.delve_multiple_p50:.1f}× delves)"
                ),
                "payout_headline": (
                    f"{format_gold(best_opp.batch_profit.pessimistic_copper)} – "
                    f"{format_gold(best_opp.batch_profit.median_copper)} batch "
                    f"({format_gold(btv.effective_copper_per_min)}/m eff.)"
                ),
                "effort_summary": btv.effort_label,
                "why": (
                    f"{len(valid_opps)} verified live play(s) currently beat your casual "
                    "4-delves/hr (~117g/m) baseline at positive p10."
                ),
                "options": options,
                "action_href": "/",
                "action_label": "View on Dashboard",
            }
        )

    # 2c. Highest-impact missing-data unlock (scan top professions in-game!)
    unverified_profs = [p for p in profession_scan_queue if p["needs_scan"]]
    if unverified_profs:
        top3 = unverified_profs[:3]
        top3_names = ", ".join(p["profession_name"] for p in top3)
        top3_str = ", ".join(
            f"{p['profession_name']} ({format_gold(p['unverified_eu_daily_gold_copper'])}/d EU vol)"
            for p in top3
        )
        ledger.append(
            {
                "rank_score": 9_000,
                "category": "UNLOCK VERIFIED PROFIT",
                "badge_class": "badge-realm",
                "title": f"Scan {top3_names} in-game to unlock verified crafting profits",
                "payout_headline": (
                    f"Unlocks exact mat costs for "
                    f"{sum(p['unverified_recipes'] for p in top3)} recipes"
                ),
                "effort_summary": "~3m one-time addon scan",
                "why": (
                    f"Blizzard's web API omits slotted reagent quantities. Scanning {top3_str} "
                    "first targets the largest EU markets (total EU buyer volume, not personal "
                    "profit) so ha-wow-ah can compute true net crafting & Concentration profit."
                ),
                "options": [
                    {
                        "label": "Option A — 3-minute unlock (open professions once)",
                        "steps": [
                            "Download HaWowAhCompanion.zip into _retail_/Interface/AddOns/.",
                            (
                                f"Log in, open {top3_names} once (auto-scans learned + unlearned "
                                "recipes & exact sources), then /reload."
                            ),
                            "Upload SavedVariables/HaWowAhCompanion.lua on Characters & KP.",
                        ],
                    },
                    {
                        "label": "Option B — Auto-sync in background while playing",
                        "steps": [
                            (
                                "Run scripts/sync_savedvars.py to auto-upload "
                                "HaWowAhCompanion.lua on every /reload or logout."
                            ),
                            (
                                "Bonus: imports your realms so arbitrage drops from 12m "
                                "(new alt) to 5m (existing alt)!"
                            ),
                        ],
                    },
                ],
                "action_href": "/characters",
                "action_label": "Download Addon & Upload Lua",
            }
        )

    # 2d. Concrete Profession Leveling & Setup Playbooks (Option A Fast / Option B Budget)
    prof_by_name = {p["profession_name"]: p for p in profession_scan_queue}
    level_targets: list[tuple[str, str]] = []
    for cp in character_professions or []:
        pname = str(cp.get("profession_name") or "")
        cur_sk = int(cp.get("skill_level") or 0)
        max_sk = int(cp.get("max_skill_level") or 100)
        if pname in _PROFESSION_PLAYBOOKS and max_sk > 0 and cur_sk < max_sk:
            ckey = str(cp.get("character_key") or "your character")
            level_targets.append((pname, f"{ckey}: {cur_sk}/{max_sk} skill"))
    if not level_targets:
        for p in profession_scan_queue[:3]:
            if p["profession_name"] in _PROFESSION_PLAYBOOKS:
                level_targets.append(
                    (
                        p["profession_name"],
                        f"Top EU market ({format_gold(p['unverified_eu_daily_gold_copper'])}/d "
                        "gross EU vol)",
                    )
                )

    for idx, (pname, ctx_label) in enumerate(level_targets[:3]):
        pb = _PROFESSION_PLAYBOOKS[pname]
        reagent_pills: list[str] = []
        for rname in pb["base_reagent_names"]:
            minfo = mat_prices.get(rname.lower())
            if not minfo:
                continue
            cheapest_c = int(minfo["cheapest_copper"])
            tier_tag = f" T{minfo['cheapest_tier']}" if minfo.get("cheapest_tier") else ""
            alt_c = int(minfo.get("other_tier_copper") or 0)
            save_txt = (
                f" (-{round((1.0 - cheapest_c / alt_c) * 100):.0f}% vs other tier)"
                if alt_c > cheapest_c > 0
                else ""
            )
            reagent_pills.append(f"{rname}{tier_tag}: {format_gold(cheapest_c)}{save_txt}")
        reagent_line = (
            "Cheapest EU Commodity AH mats (same price on all EU realms — buy cheapest tier): "
            + " · ".join(reagent_pills)
            if reagent_pills
            else "All base mats are EU-wide commodities (same AH price on any EU realm)."
        )
        cheap_scrolls = sorted(
            (s for s in cheap_scrolls_by_prof.get(pname, []) if not s["learned"]),
            key=lambda s: s["eu_min_copper"],
        )[:4]
        scroll_step = (
            "Cheapest EU scrolls for instant First-Craft KP right now: "
            + "; ".join(
                f"{s['scroll_name']} ({format_gold(s['eu_min_copper'])} on {s['cheapest_realm']})"
                for s in cheap_scrolls
            )
            if cheap_scrolls
            else "Check the Recipe Acquisition table below for any cheap (<500g) AH scrolls."
        )
        pinfo = prof_by_name.get(pname) or {}
        ledger.append(
            {
                "rank_score": 6_500 - idx * 250,
                "category": "LEVELING PLAYBOOK",
                "badge_class": "badge-tv-ok",
                "title": f"Level & Spec {pname} ({ctx_label})",
                "payout_headline": f"Target tree: {pb['kp_focus']}",
                "effort_summary": "15–30m setup → 2m/4d passive Conc",
                "why": (
                    f"{reagent_line}. {pb['patron_tip']} "
                    f"({pinfo.get('verified_recipes', 0)}/{pinfo.get('total_recipes', 0)} "
                    "recipes currently mat-verified)."
                ),
                "options": [
                    {
                        "label": "Option A — Fastest Leveling & KP Speed (small mat spend)",
                        "steps": [*pb["fast_steps"], scroll_step],
                    },
                    {
                        "label": "Option B — Low-Gold Casual Route (T1 First-Crafts + Weekly KP)",
                        "steps": list(pb["budget_steps"]),
                    },
                ],
                "action_href": "/crafting",
                "action_label": f"Inspect {pname} Trees",
            }
        )

    # 2e. Data warm-up reminder if < 72h collected
    if observed_hours < 72:
        ledger.append(
            {
                "rank_score": 2_000,
                "category": "PASSIVE DATA WARM-UP",
                "badge_class": "badge-effort",
                "title": f"Keep collecting EU snapshots ({observed_hours}h / 72h+ for cycles)",
                "payout_headline": "Unlocks Wed/Thu EU raid-night Commodity Cycles",
                "effort_summary": "0m (automatic background sync)",
                "why": (
                    "Commodity dip-buying needs multiple weekdays of Tier-1 proven sales to "
                    "prove statistically significant raid-night peaks (95% CI above median)."
                ),
                "options": [
                    {
                        "label": "Option A — Let ha-wow-ah run continuously through reset",
                        "steps": [
                            (
                                "No manual work needed — hourly EU commodity & 93-realm diffs "
                                "accumulate automatically."
                            ),
                        ],
                    }
                ],
                "action_href": "/commodities",
                "action_label": "View Commodities",
            }
        )

    ledger.sort(key=lambda item: item["rank_score"], reverse=True)

    return {
        "observed_hours": observed_hours,
        "observed_days": round(obs_days, 2),
        "character_count": character_count,
        "ledger": ledger,
        "profession_scan_queue": profession_scan_queue,
        "recipe_acquisition_guide": recipe_guide_rows[:60],
    }
