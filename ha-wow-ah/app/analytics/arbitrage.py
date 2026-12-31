"""Strategy 3: Strict Evidence-Gated EU Cross-Realm Arbitrage via Warband Bank (Bulk-Aware).

ANTI-SPOOFING & HIGH-SALE-PROBABILITY RULES:
  1. ZERO listing-only arbitrage: requires sustained non-expired, non-cancel-repost disappearances
     across multiple EU realms (`min_vanished_sales` and `min_vanished_realms`).
  2. Immune to 9,999,999g TSM wall asks AND synchronized cross-realm cancel-sweep bots.
  3. Cumulative 14-day cancel-repost gate (`cancel_ratio <= 0.35`).
  4. Real-depth bulk-buy evaluation: inspects each cheap realm's actual `depth_10pct_qty` and
     `avg_buy_10pct_copper` (capped by Warband Bank slot budget <=25 and casual sell-through
     liquidity <= 2 days of EU sales) so high-velocity items like bags can qualify as bulk wins
     without ever faking 1-unit snipes as bulk!
  5. Ranks fast-turnover bulk wins (low Little's Law expected days to sell) ahead of slow flips.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from app.analytics.stats import (
    compute_price_distribution,
    compute_profit_range,
    scalar_quantiles,
    wilson_score_interval,
)
from app.domain.models import (
    AH_CUT_FACTOR,
    CasualEffort,
    ManipulationFlag,
    Opportunity,
    ProfitRange,
    SaleEvidenceTier,
    StrategyKind,
    format_gold,
)


def _norm_variant(vkey: str) -> str:
    if vkey.startswith(("m42:", "m9:")):
        return "base"
    return vkey


def _norm_locale(locale: str | None) -> str:
    return (locale or "").replace("_", "").replace("-", "").strip().lower()


def analyze_cross_realm_arbitrage(
    *,
    realm_current_rows: list[dict[str, Any]],
    disappearances_by_key: dict[tuple[int, str], list[dict[str, Any]]],
    realms_by_id: dict[int, dict[str, Any]],
    items_by_id: dict[int, dict[str, Any]],
    hourly_totals_by_key: dict[tuple[int, str], dict[str, Any]] | None = None,
    min_realms: int = 10,
    min_vanished_sales: int = 5,
    min_vanished_realms: int = 3,
    max_sync_realms_same_price: int = 4,
    max_cancel_ratio: float = 0.35,
    max_vanished_spread_ratio: float = 0.65,
    min_batch_profit_copper: int = 15_000_000,  # 1,500g min median profit per Warband Bank trip
    min_weekly_profit_copper: int = 10_000_000,  # 1,000g/week min median throughput
    max_sell_days: float = 21.0,  # Reject slow items taking >3 weeks to clear on target realm
    min_roi_pct: float = 20.0,
    max_warband_batch: int = 25,
    excluded_locales: tuple[str, ...] = ("ruru",),
    owned_realm_ids: set[int] | None = None,
    limit: int = 40,
) -> list[Opportunity]:
    """Find bulk-aware cross-realm EU Warband Bank deals backed by clean vanished-price history."""
    # Collapse legacy m42:* rows per (item_id, norm_variant, connected_realm_id)
    merged_realm_rows: dict[tuple[int, str, int], dict[str, Any]] = {}
    for row in realm_current_rows:
        iid = int(row["item_id"])
        vkey = _norm_variant(str(row["variant_key"]))
        rid = int(row["connected_realm_id"])
        min_b = int(row.get("min_buyout_copper") or 0)
        if min_b <= 0:
            continue
        mkey = (iid, vkey, rid)
        existing = merged_realm_rows.get(mkey)
        d10 = int(row.get("depth_10pct_qty") or 1)
        avg10 = int(row.get("avg_buy_10pct_copper") or min_b)
        if existing is None:
            merged_realm_rows[mkey] = {
                **row,
                "variant_key": vkey,
                "depth_10pct_qty": d10,
                "avg_buy_10pct_copper": avg10,
            }
        else:
            existing["listing_count"] = int(existing["listing_count"]) + int(
                row.get("listing_count") or 0
            )
            existing["total_qty"] = int(existing["total_qty"]) + int(row.get("total_qty") or 0)
            existing["t3_disappeared_last_hour"] = int(
                existing.get("t3_disappeared_last_hour") or 0
            ) + int(row.get("t3_disappeared_last_hour") or 0)
            existing["cancel_repost_last_hour"] = int(
                existing.get("cancel_repost_last_hour") or 0
            ) + int(row.get("cancel_repost_last_hour") or 0)
            old_min = int(existing["min_buyout_copper"])
            if min_b < old_min:
                # If the older min is still within +10% of the new min, combine depth!
                if old_min <= int(min_b * 1.10):
                    tot_q = d10 + int(existing["depth_10pct_qty"])
                    tot_cost = avg10 * d10 + int(existing["avg_buy_10pct_copper"]) * int(
                        existing["depth_10pct_qty"]
                    )
                    existing["depth_10pct_qty"] = tot_q
                    existing["avg_buy_10pct_copper"] = int(round(tot_cost / max(1, tot_q)))
                else:
                    existing["depth_10pct_qty"] = d10
                    existing["avg_buy_10pct_copper"] = avg10
                existing["min_buyout_copper"] = min_b
            elif min_b <= int(old_min * 1.10):
                tot_q = d10 + int(existing["depth_10pct_qty"])
                tot_cost = avg10 * d10 + int(existing["avg_buy_10pct_copper"]) * int(
                    existing["depth_10pct_qty"]
                )
                existing["depth_10pct_qty"] = tot_q
                existing["avg_buy_10pct_copper"] = int(round(tot_cost / max(1, tot_q)))

    by_key: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for (iid, vkey, _rid), mrow in merged_realm_rows.items():
        by_key[(iid, vkey)].append(mrow)

    # Normalize disappearances_by_key & hourly_totals_by_key for legacy m42:* rows too
    norm_dis: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for (iid, vkey), evs in disappearances_by_key.items():
        norm_dis[(iid, _norm_variant(vkey))].extend(evs)

    norm_hourly: dict[tuple[int, str], dict[str, Any]] = {}
    for (iid, vkey), ht in (hourly_totals_by_key or {}).items():
        nk = (iid, _norm_variant(vkey))
        if nk not in norm_hourly:
            norm_hourly[nk] = dict(ht)
        else:
            cur_ht = norm_hourly[nk]
            cur_ht["observed_hours_14d"] = max(
                int(cur_ht.get("observed_hours_14d") or 1), int(ht.get("observed_hours_14d") or 1)
            )
            cur_ht["hourly_t3_14d"] = int(cur_ht.get("hourly_t3_14d") or 0) + int(
                ht.get("hourly_t3_14d") or 0
            )
            cur_ht["cancel_reposts_14d"] = int(cur_ht.get("cancel_reposts_14d") or 0) + int(
                ht.get("cancel_reposts_14d") or 0
            )
            cur_ht["avg_active_listings"] = float(cur_ht.get("avg_active_listings") or 0.0) + float(
                ht.get("avg_active_listings") or 0.0
            )

    excluded_loc_set = {_norm_locale(loc) for loc in excluded_locales}
    owned_rids = owned_realm_ids or set()

    def _is_realm_eligible(rid: int) -> bool:
        if not excluded_loc_set:
            return True
        loc = _norm_locale((realms_by_id.get(rid) or {}).get("locale"))
        return loc not in excluded_loc_set

    opportunities: list[Opportunity] = []
    for key, realm_rows in by_key.items():
        item_id, variant_key = key
        realm_count = len(realm_rows)
        if realm_count < min_realms:
            continue

        # 1. STRICT DEMAND GATE: Must have real non-expired, non-cancel-repost vanishings!
        raw_vanished = norm_dis.get(key)
        if not raw_vanished:
            continue

        # Filter 2 (Synchronized bot-sweep filter)
        sync_realms_by_slot: dict[tuple[str, int], set[int]] = defaultdict(set)
        for ev in raw_vanished:
            b = ev.get("bucket_at")
            if b is not None:
                b_key = b.isoformat() if hasattr(b, "isoformat") else str(b)
                sync_realms_by_slot[(b_key, int(ev["buyout_copper"]))].add(
                    int(ev["connected_realm_id"])
                )

        vanished_events: list[dict[str, Any]] = []
        bot_sweep_filtered = 0
        for ev in raw_vanished:
            b = ev.get("bucket_at")
            if b is not None:
                b_key = b.isoformat() if hasattr(b, "isoformat") else str(b)
                if (
                    len(sync_realms_by_slot[(b_key, int(ev["buyout_copper"]))])
                    >= max_sync_realms_same_price
                ):
                    bot_sweep_filtered += int(ev.get("disappeared_count") or 1)
                    continue
            vanished_events.append(ev)

        if not vanished_events:
            continue

        total_raw_vanished = bot_sweep_filtered + sum(
            int(ev.get("disappeared_count") or 1) for ev in vanished_events
        )
        if bot_sweep_filtered > 0 and (bot_sweep_filtered / max(1, total_raw_vanished)) > 0.25:
            continue

        curr_min_by_realm = {
            int(r["connected_realm_id"]): int(r["min_buyout_copper"])
            for r in realm_rows
            if int(r["min_buyout_copper"]) > 0
        }
        vanished_events = [
            ev
            for ev in vanished_events
            if int(ev["connected_realm_id"]) not in curr_min_by_realm
            or int(ev["buyout_copper"])
            <= int(curr_min_by_realm[int(ev["connected_realm_id"])] * 1.05)
        ]
        if not vanished_events:
            continue

        vanished_pairs = [
            (int(ev["buyout_copper"]), int(ev["disappeared_count"]))
            for ev in vanished_events
            if int(ev["buyout_copper"]) > 0 and int(ev["disappeared_count"]) > 0
        ]
        vanished_realms = {int(ev["connected_realm_id"]) for ev in vanished_events}
        vanished_dist = compute_price_distribution(vanished_pairs, min_samples_warning=10)

        if (
            vanished_dist.n < min_vanished_sales
            or len(vanished_realms) < min_vanished_realms
            or not vanished_dist.p25_copper
            or not vanished_dist.p50_copper
            or not vanished_dist.p75_copper
        ):
            continue

        if (
            vanished_dist.spread_ratio is not None
            and vanished_dist.spread_ratio > max_vanished_spread_ratio
        ):
            continue

        # 2. Current EU cross-realm ask distribution (1 observation per realm)
        realm_mins = sorted(
            (
                (int(r["min_buyout_copper"]), r)
                for r in realm_rows
                if int(r["min_buyout_copper"]) > 0
            ),
            key=lambda x: x[0],
        )
        if len(realm_mins) < min_realms:
            continue

        eu_ask_dist = compute_price_distribution(
            [(p, 1) for p, _ in realm_mins],
            total_qty=sum(int(r.get("total_qty") or 1) for _, r in realm_mins),
            min_samples_warning=15,
        )
        if not eu_ask_dist.p25_copper or not eu_ask_dist.p50_copper or not eu_ask_dist.p75_copper:
            continue

        # 3. Cumulative 14-day cancel-repost gate
        ht = norm_hourly.get(key) or {}
        cum_cancels = int(ht.get("cancel_reposts_14d") or 0)
        cum_t3 = int(ht.get("hourly_t3_14d") or 0)
        recent_t3 = sum(int(r.get("t3_disappeared_last_hour") or 0) for _, r in realm_mins)
        recent_cancels = sum(int(r.get("cancel_repost_last_hour") or 0) for _, r in realm_mins)

        eff_cancels = max(cum_cancels, recent_cancels)
        eff_t3 = max(cum_t3, vanished_dist.n, recent_t3)
        if (eff_t3 + eff_cancels) >= 3:
            cancel_ratio = eff_cancels / (eff_t3 + eff_cancels)
            if cancel_ratio > max_cancel_ratio:
                continue
        else:
            cancel_ratio = 0.0

        fresh_list_hours = [
            float(ev["listed_hours_p50"])
            for ev in vanished_events
            if ev.get("tracked_from_post") and ev.get("listed_hours_p50") is not None
        ]
        obs_hrs_p25, obs_hrs_p50, obs_hrs_p75 = scalar_quantiles(fresh_list_hours)

        observed_hours_14d = max(1, int(ht.get("observed_hours_14d") or 1))
        avg_active_listings = float(ht.get("avg_active_listings") or 0.0) or float(
            sum(int(r.get("listing_count") or 1) for _, r in realm_mins)
        )
        observed_days = max(1.0 / 24.0, observed_hours_14d / 24.0)
        est_daily_sales = vanished_dist.n / observed_days
        per_realm_daily_sales = est_daily_sales / max(1, realm_count)
        expected_days_med = (
            round(avg_active_listings / est_daily_sales, 1) if est_daily_sales > 0 else None
        )
        # Reject slow dust collectors whose single-unit Little's Law wait exceeds max_sell_days
        if expected_days_med is not None and expected_days_med > max_sell_days:
            continue

        # 4. Double-capped realistic sell anchor
        eff_p25 = min(vanished_dist.p25_copper, eu_ask_dist.p25_copper)
        eff_p50 = min(vanished_dist.p50_copper, eu_ask_dist.p50_copper)
        eff_p75 = min(vanished_dist.p75_copper, eu_ask_dist.p75_copper)

        anchored_sell = vanished_dist.model_copy(
            update={
                "p10_copper": eff_p25,
                "p25_copper": eff_p25,
                "p50_copper": eff_p50,
                "p75_copper": eff_p75,
                "p90_copper": eff_p75,
            }
        )

        # 5. Bulk-buy evaluation: pick the best eligible buy realm using its REAL `depth_10pct_qty`
        #    and `avg_buy_10pct_copper`, capped by Warband slots AND realistic per-realm clear time
        #    within `max_sell_days` (never recommends 13 copies of a 25-day pet!).
        #    Excludes inaccessible locales (e.g. ruRU on non-Russian clients) from buy/sell realms,
        #    and accounts for 5m (existing alt) vs 12m (new bank alt) + repost effort!
        eligible_realm_mins = [
            (p, r) for p, r in realm_mins if _is_realm_eligible(int(r["connected_realm_id"]))
        ]
        if len(eligible_realm_mins) < 2:
            continue

        base_unit_days = expected_days_med if expected_days_med is not None else 3.0
        remaining_days = max(0.0, max_sell_days - base_unit_days)
        max_liquid_batch = max(
            1,
            min(
                max_warband_batch,
                1 + int(remaining_days * per_realm_daily_sales),
            ),
        )
        best_candidate: (
            tuple[float, dict[str, Any], int, int, float, ProfitRange, ProfitRange] | None
        ) = None
        for min_p, r_row in eligible_realm_mins:
            if min_p >= eff_p50:
                break
            avail_qty = max(1, int(r_row.get("depth_10pct_qty") or 1))
            buy_qty = min(avail_qty, max_liquid_batch)
            unit_buy = int(r_row.get("avg_buy_10pct_copper") or r_row["min_buyout_copper"])
            if unit_buy <= 0:
                continue
            u_prof, b_prof = compute_profit_range(
                unit_buy, anchored_sell, ah_cut_factor=AH_CUT_FACTOR, batch_qty=buy_qty
            )
            batch_sell_days = round(
                base_unit_days + (buy_qty - 1) / max(0.01, per_realm_daily_sales), 1
            )
            weeks_to_clear = max(1.0, batch_sell_days / 7.0)
            median_weekly = b_prof.median_copper / weeks_to_clear
            if (
                u_prof.pessimistic_copper <= 0
                or u_prof.median_roi_pct is None
                or u_prof.median_roi_pct < min_roi_pct
                or b_prof.median_copper < min_batch_profit_copper
                or median_weekly < min_weekly_profit_copper
            ):
                continue
            # Rank candidate buy realms by pessimistic weekly profit per active minute
            # (existing bank alt ~5m beats creating a brand-new alt ~12m + reposts!)
            cand_rid = int(r_row["connected_realm_id"])
            repost_mins = int(max(0.0, batch_sell_days - 1.0) // 2.0) * 0.5
            trip_mins = (5.0 if cand_rid in owned_rids else 12.0) + repost_mins
            rank_val = (b_prof.pessimistic_copper / weeks_to_clear) / trip_mins
            if best_candidate is None or rank_val > best_candidate[0]:
                best_candidate = (
                    rank_val,
                    r_row,
                    buy_qty,
                    unit_buy,
                    batch_sell_days,
                    u_prof,
                    b_prof,
                )

        if best_candidate is None:
            continue

        _, buy_row, batch_qty, buy_unit_copper, batch_sell_days, unit_profit, batch_profit = (
            best_candidate
        )
        second_cheapest_price = eligible_realm_mins[1][0]

        target_realms = [
            {
                "connected_realm_id": int(r["connected_realm_id"]),
                "realm_name": (realms_by_id.get(int(r["connected_realm_id"])) or {}).get(
                    "primary_name", f"Realm #{r['connected_realm_id']}"
                ),
                "local_min_copper": p,
            }
            for p, r in eligible_realm_mins
            if eff_p50 <= p <= int(eff_p75 * 1.15)
        ][:3]
        if not target_realms:
            target_realms = [
                {
                    "connected_realm_id": int(r["connected_realm_id"]),
                    "realm_name": (realms_by_id.get(int(r["connected_realm_id"])) or {}).get(
                        "primary_name", f"Realm #{r['connected_realm_id']}"
                    ),
                    "local_min_copper": p,
                }
                for p, r in eligible_realm_mins
                if p >= eff_p50
            ][:3]
        if not target_realms:
            continue

        total_listings = sum(int(r.get("listing_count") or 1) for _, r in realm_mins)
        vanish_rate_ci = wilson_score_interval(
            vanished_dist.n, max(total_listings, vanished_dist.n)
        )

        flags = list(vanished_dist.flags)
        if realm_count < 20:
            flags.append(ManipulationFlag.SPARSE_REALM_COVERAGE)

        item_meta = items_by_id.get(item_id) or {}
        vendor_sell = int(item_meta.get("sell_price_copper") or 0)
        deposit_48h = int(round(vendor_sell * 0.60))
        if deposit_48h * 10 > max(1, int(unit_profit.median_copper * 0.15)):
            flags.append(ManipulationFlag.HIGH_DEPOSIT_RISK)
        flags = list(dict.fromkeys(flags))

        buy_realm_id = int(buy_row["connected_realm_id"])
        buy_realm_name = (realms_by_id.get(buy_realm_id) or {}).get(
            "primary_name", f"Realm #{buy_realm_id}"
        )
        sell_realm_names = ", ".join(tr["realm_name"] for tr in target_realms[:2])
        item_name = str(item_meta.get("name") or f"Item #{item_id}")

        sample_factor = min(1.0, vanished_dist.n / 25.0)
        realm_factor = min(1.0, len(vanished_realms) / 10.0)
        confidence = round(
            max(
                0.15,
                min(0.72, 0.35 * sample_factor + 0.27 * realm_factor + 0.10 - 0.08 * len(flags)),
            ),
            2,
        )

        exp_txt = f", ~{batch_sell_days}d to clear batch"
        qty_prefix = f"{batch_qty}× bulk " if batch_qty > 1 else ""
        opportunities.append(
            Opportunity(
                strategy=StrategyKind.CROSS_REALM_ARBITRAGE,
                item_id=item_id,
                item_name=item_name,
                variant_key=variant_key,
                evidence_tier=SaleEvidenceTier.TIER3_INFERRED_DISAPPEARANCE,
                casual_effort=CasualEffort.MODERATE,
                action_summary=(
                    f"Buy {qty_prefix}on {buy_realm_name} at ~{format_gold(buy_unit_copper)}/ea -> "
                    f"Warband Bank -> sell on {sell_realm_names} "
                    f"(vanished p50 {format_gold(vanished_dist.p50_copper)}, "
                    f"n={vanished_dist.n}{exp_txt})"
                ),
                buy_cost_copper=buy_unit_copper,
                buy_cost_context=(
                    f"{batch_qty}× within +10% on {buy_realm_name} "
                    f"(avail: {int(buy_row.get('depth_10pct_qty') or 1)}, "
                    f"2nd realm min {format_gold(second_cheapest_price)})"
                ),
                sell_distribution=anchored_sell,
                unit_profit=unit_profit,
                batch_qty=batch_qty,
                batch_profit=batch_profit,
                proven_daily_volume_p50=round(est_daily_sales, 1),
                sample_size=vanished_dist.n,
                confidence_score=confidence,
                manipulation_flags=flags,
                details={
                    "buy_realm_id": buy_realm_id,
                    "buy_realm_name": buy_realm_name,
                    "buy_realm_locale": (realms_by_id.get(buy_realm_id) or {}).get("locale", ""),
                    "has_char_on_buy_realm": buy_realm_id in owned_rids,
                    "buy_realm_depth_10pct": int(buy_row.get("depth_10pct_qty") or 1),
                    "second_cheapest_copper": second_cheapest_price,
                    "target_realms": target_realms,
                    "eu_realm_count": realm_count,
                    "eu_total_listings": total_listings,
                    "vanished_events_14d": vanished_dist.n,
                    "vanished_realms_14d": len(vanished_realms),
                    "bot_sweep_events_filtered": bot_sweep_filtered,
                    "cancel_reposts_14d": eff_cancels,
                    "vanished_price_p50_copper": vanished_dist.p50_copper,
                    "eu_ask_p50_copper": eu_ask_dist.p50_copper,
                    "cancel_repost_ratio": round(cancel_ratio, 3),
                    "vanish_rate_ci95": list(vanish_rate_ci),
                    "observed_list_hours": {
                        "p25": obs_hrs_p25,
                        "p50": obs_hrs_p50,
                        "p75": obs_hrs_p75,
                        "n_fresh": len(fresh_list_hours),
                    },
                    "expected_days_to_sell_littles_law": expected_days_med,
                    "expected_batch_sell_days": batch_sell_days,
                    "per_realm_daily_sales": round(per_realm_daily_sales, 2),
                    "est_daily_eu_sales": round(est_daily_sales, 2),
                    "estimated_48h_deposit_copper": deposit_48h,
                },
            )
        )

    # Prioritize fast-clearing, high-gold/week, high-gold/min bulk wins!
    opportunities.sort(
        key=lambda o: (
            o.confidence_score
            * max(0, o.time_value.pessimistic_copper_per_week or 0)
            / max(1.0, o.time_value.estimated_minutes),
            o.sample_size,
        ),
        reverse=True,
    )
    return opportunities[:limit]
