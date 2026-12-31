"""In-flight Auction House snapshot diff engine with strict sale-evidence classification.

Evidence hierarchy (never mixed silently):
  - Tier 1 (PROVEN_PARTIAL_FILL): Same auction_id persists with 0 < curr_qty < prev_qty.
    Because WoW does not allow partial cancellation of an auction, this is 100% proof of a sale
    at that exact unit_price.
  - Tier 2 (CLEARING_IMPLIED): Commodity auction with time_left in (LONG, VERY_LONG) vanishes
    at a unit_price STRICTLY BELOW an item's Tier-1 proven partial fill in the same hourly window.
    Because WoW enforces strict cheapest-first commodity buying, buyers had to clear it.
  - Tier 3 (DISAPPEARED_NON_EXPIRED): Auction with time_left in (LONG, VERY_LONG) vanishes without
    a Tier-2 clearing proof and without matching a cancel-repost signature. Ambiguous (sale OR
    seller cancellation).
  - Tier 4 (SHORT_OR_EXPIRED): Auction with time_left in (SHORT, MEDIUM) vanishes — could easily
    have expired during the ~1h snapshot interval. Excluded from all sale metrics.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.ingestion.state_store import ActiveAuctionRow

_NON_EXPIRED_TIME_LEFT = frozenset({"LONG", "VERY_LONG"})
_SHORT_TIME_LEFT = frozenset({"SHORT", "MEDIUM"})


@dataclass(slots=True, frozen=True)
class CommodityHourlyRow:
    bucket_at: datetime
    item_id: int
    listing_count: int
    total_qty: int
    min_copper: int
    p10_copper: int
    p25_copper: int
    p50_copper: int
    p75_copper: int
    p90_copper: int
    depth_5pct_qty: int
    depth_10pct_qty: int
    cost_buy_10_copper: int | None
    cost_buy_100_copper: int | None
    cost_buy_1000_copper: int | None
    hhi_concentration: float
    has_prev_snapshot: bool
    t1_sales_count: int
    t1_units_sold: int
    t1_min_copper: int | None
    t1_p50_copper: int | None
    t1_max_copper: int | None
    t2_clearing_count: int
    t2_units_cleared: int
    t2_p50_copper: int | None
    t3_disappeared_count: int
    t3_disappeared_units: int
    cancel_repost_count: int
    t4_short_expired_count: int


@dataclass(slots=True, frozen=True)
class ProvenSaleBucketRow:
    bucket_at: datetime
    item_id: int
    unit_price_copper: int
    trade_count: int
    units_sold: int


@dataclass(slots=True, frozen=True)
class CommodityDiffResult:
    hourly_rows: list[CommodityHourlyRow]
    proven_sales: list[ProvenSaleBucketRow]
    next_state: list[ActiveAuctionRow]
    total_auctions: int
    total_t1_sales: int
    total_t1_units: int


@dataclass(slots=True, frozen=True)
class RealmItemCurrentRow:
    connected_realm_id: int
    item_id: int
    variant_key: str
    bucket_at: datetime
    min_buyout_copper: int
    p50_buyout_copper: int
    listing_count: int
    total_qty: int
    cheapest_auction_id: int
    min_time_left: str
    t3_disappeared_last_hour: int
    cancel_repost_last_hour: int
    depth_10pct_qty: int = 1
    avg_buy_10pct_copper: int | None = None


@dataclass(slots=True, frozen=True)
class RealmDisappearanceRow:
    bucket_at: datetime
    connected_realm_id: int
    item_id: int
    variant_key: str
    buyout_copper: int
    disappeared_count: int
    listed_hours_p50: float | None = None
    tracked_from_post: bool = False


@dataclass(slots=True, frozen=True)
class RealmDiffResult:
    current_rows: list[RealmItemCurrentRow]
    disappearances: list[RealmDisappearanceRow]
    next_state: list[ActiveAuctionRow]
    total_auctions: int


def weighted_quantile_sorted(pairs: list[tuple[int, int]], q: float) -> int:
    """Compute discrete weighted quantile on [(price, qty)] already sorted by price ascending."""
    if not pairs:
        return 0
    total = sum(qty for _, qty in pairs)
    if total <= 0:
        return pairs[0][0]
    target = q * total
    cum = 0
    for price, qty in pairs:
        cum += qty
        if cum >= target:
            return price
    return pairs[-1][0]


def order_book_fill_cost(sorted_levels: list[tuple[int, int]], desired_qty: int) -> int | None:
    """Weighted average unit price to buy `desired_qty` units walking the cheapest asks."""
    if desired_qty <= 0 or not sorted_levels:
        return None
    remaining = desired_qty
    spent = 0
    for price, qty in sorted_levels:
        take = min(remaining, qty)
        spent += take * price
        remaining -= take
        if remaining == 0:
            return int(round(spent / desired_qty))
    return None


def compute_top_book_hhi(sorted_listings: list[ActiveAuctionRow], top_share: float = 0.25) -> float:
    """Compute Herfindahl-Hirschman Index (0..1) over the cheapest `top_share` of total qty.

    High HHI (e.g., > 0.5) means 1-2 giant listings dominate the front of the order book,
    indicating single-player control or price-wall manipulation risk.
    """
    if not sorted_listings:
        return 0.0
    total_qty = sum(a.quantity for a in sorted_listings)
    if total_qty <= 0:
        return 0.0
    cutoff = max(1, int(total_qty * top_share))
    qtys: list[int] = []
    acc = 0
    for auc in sorted_listings:
        take = min(auc.quantity, cutoff - acc)
        if take > 0:
            qtys.append(take)
            acc += take
        if acc >= cutoff:
            break
    if acc <= 0:
        return 0.0
    return round(sum((q / acc) ** 2 for q in qtys), 4)


def parse_commodity_auctions(raw_auctions: list[dict[str, Any]]) -> list[ActiveAuctionRow]:
    parsed: list[ActiveAuctionRow] = []
    for raw in raw_auctions:
        auc_id = raw.get("id")
        item_obj = raw.get("item") or {}
        item_id = item_obj.get("id")
        unit_price = raw.get("unit_price")
        quantity = raw.get("quantity", 1)
        time_left = str(raw.get("time_left") or "")
        if (
            auc_id is None
            or item_id is None
            or unit_price is None
            or int(unit_price) <= 0
            or int(quantity) <= 0
        ):
            continue
        parsed.append(
            ActiveAuctionRow(
                auction_id=int(auc_id),
                item_id=int(item_id),
                variant_key="base",
                unit_price=int(unit_price),
                quantity=int(quantity),
                time_left=time_left,
            )
        )
    return parsed


def build_realm_variant_key(item_obj: dict[str, Any]) -> str:
    """Build a canonical variant key.

    Battle pets share item_id=82800 so we preserve species/quality/level bucket (`pet:...`).
    Cosmetic/scaling modifier IDs (`m9` player drop level, `m42` crafter seed on bags/decor/gear)
    are collapsed into `'base'` so functionally equivalent items share one clean EU distribution.
    """
    pet_species = item_obj.get("pet_species_id")
    if pet_species is not None:
        quality = int(item_obj.get("pet_quality_id") or 0)
        level = int(item_obj.get("pet_level") or 1)
        level_bucket = "25" if level >= 25 else "low"
        return f"pet:{int(pet_species)}:q{quality}:l{level_bucket}"
    return "base"


def parse_realm_auctions(raw_auctions: list[dict[str, Any]]) -> list[ActiveAuctionRow]:
    """Parse connected-realm auctions with explicit buyout > 0 (ignoring bid-only listings)."""
    parsed: list[ActiveAuctionRow] = []
    for raw in raw_auctions:
        auc_id = raw.get("id")
        item_obj = raw.get("item") or {}
        item_id = item_obj.get("id")
        buyout = raw.get("buyout") or raw.get("unit_price")
        quantity = raw.get("quantity", 1)
        time_left = str(raw.get("time_left") or "")
        if (
            auc_id is None
            or item_id is None
            or buyout is None
            or int(buyout) <= 0
            or int(quantity) <= 0
        ):
            continue
        parsed.append(
            ActiveAuctionRow(
                auction_id=int(auc_id),
                item_id=int(item_id),
                variant_key=build_realm_variant_key(item_obj),
                unit_price=int(buyout),
                quantity=int(quantity),
                time_left=time_left,
            )
        )
    return parsed


def diff_commodities(
    prev_state: dict[int, ActiveAuctionRow],
    curr_rows: list[ActiveAuctionRow],
    bucket_at: datetime,
) -> CommodityDiffResult:
    """Compute hourly ask distributions + Tier-1/2/3/4 sale-evidence diffs for EU commodities."""
    has_prev = len(prev_state) > 0
    curr_by_id: dict[int, ActiveAuctionRow] = {r.auction_id: r for r in curr_rows}
    curr_by_item: dict[int, list[ActiveAuctionRow]] = defaultdict(list)
    new_by_item: dict[int, list[ActiveAuctionRow]] = defaultdict(list)

    for row in curr_rows:
        curr_by_item[row.item_id].append(row)
        if has_prev and row.auction_id not in prev_state:
            new_by_item[row.item_id].append(row)

    # 1. Detect Tier-1 PROVEN_PARTIAL_FILL events (100% guaranteed sales)
    #    Map: item_id -> list of (unit_price, sold_qty)
    t1_events_by_item: dict[int, list[tuple[int, int]]] = defaultdict(list)
    t1_buckets: dict[tuple[int, int], list[int]] = defaultdict(lambda: [0, 0])
    max_t1_price_by_item: dict[int, int] = {}
    vanished_by_item: dict[int, list[ActiveAuctionRow]] = defaultdict(list)

    if has_prev:
        for auc_id, prev in prev_state.items():
            curr = curr_by_id.get(auc_id)
            if curr is not None:
                if 0 < curr.quantity < prev.quantity:
                    sold_qty = prev.quantity - curr.quantity
                    t1_events_by_item[prev.item_id].append((prev.unit_price, sold_qty))
                    b = t1_buckets[(prev.item_id, prev.unit_price)]
                    b[0] += 1
                    b[1] += sold_qty
                    prev_max = max_t1_price_by_item.get(prev.item_id, 0)
                    if prev.unit_price > prev_max:
                        max_t1_price_by_item[prev.item_id] = prev.unit_price
            else:
                vanished_by_item[prev.item_id].append(prev)

    # 2. Classify vanished auctions into Tier-2 clearing, cancel-repost, Tier-3 ambiguous, Tier-4
    t2_events_by_item: dict[int, list[tuple[int, int]]] = defaultdict(list)
    t3_counts: dict[int, tuple[int, int]] = {}  # item_id -> (count, units)
    cancel_repost_counts: dict[int, int] = defaultdict(int)
    t4_counts: dict[int, int] = defaultdict(int)

    if has_prev:
        for item_id, vanished_list in vanished_by_item.items():
            t1_clear_ceiling = max_t1_price_by_item.get(item_id, 0)
            # Candidate new listings for greedy 1-to-1 cancel-repost matching
            candidates = list(new_by_item.get(item_id, ()))
            used_candidate_idx: set[int] = set()
            t3_c = 0
            t3_u = 0

            for prev in vanished_list:
                if prev.time_left in _SHORT_TIME_LEFT:
                    t4_counts[item_id] += 1
                    continue
                if prev.time_left not in _NON_EXPIRED_TIME_LEFT:
                    t4_counts[item_id] += 1
                    continue

                # Strict price-priority proof: if a more expensive auction partially sold,
                # this strictly cheaper non-expired auction had to be bought through first.
                if t1_clear_ceiling > 0 and prev.unit_price < t1_clear_ceiling:
                    t2_events_by_item[item_id].append((prev.unit_price, prev.quantity))
                    continue

                # Check for cancel-repost signature: same quantity re-listed at 85%..102% of price
                matched_idx: int | None = None
                low_p = int(prev.unit_price * 0.85)
                high_p = int(prev.unit_price * 1.02)
                for idx, cand in enumerate(candidates):
                    if idx in used_candidate_idx:
                        continue
                    if cand.quantity == prev.quantity and low_p <= cand.unit_price <= high_p:
                        matched_idx = idx
                        break

                if matched_idx is not None:
                    used_candidate_idx.add(matched_idx)
                    cancel_repost_counts[item_id] += 1
                else:
                    t3_c += 1
                    t3_u += prev.quantity

            if t3_c > 0:
                t3_counts[item_id] = (t3_c, t3_u)

    # 3. Build hourly summary rows for all items present in current snapshot
    hourly_rows: list[CommodityHourlyRow] = []
    for item_id, listings in curr_by_item.items():
        listings.sort(key=lambda r: r.unit_price)
        levels = [(r.unit_price, r.quantity) for r in listings]
        total_qty = sum(q for _, q in levels)
        min_p = levels[0][0]
        depth_5 = sum(q for p, q in levels if p <= int(min_p * 1.05))
        depth_10 = sum(q for p, q in levels if p <= int(min_p * 1.10))

        t1_ev = sorted(t1_events_by_item.get(item_id, ()), key=lambda x: x[0])
        t1_sales_count = len(t1_ev)
        t1_units = sum(q for _, q in t1_ev)
        t1_min = t1_ev[0][0] if t1_ev else None
        t1_p50 = weighted_quantile_sorted(t1_ev, 0.50) if t1_ev else None
        t1_max = t1_ev[-1][0] if t1_ev else None

        t2_ev = sorted(t2_events_by_item.get(item_id, ()), key=lambda x: x[0])
        t2_count = len(t2_ev)
        t2_units = sum(q for _, q in t2_ev)
        t2_p50 = weighted_quantile_sorted(t2_ev, 0.50) if t2_ev else None

        t3_c, t3_u = t3_counts.get(item_id, (0, 0))

        hourly_rows.append(
            CommodityHourlyRow(
                bucket_at=bucket_at,
                item_id=item_id,
                listing_count=len(listings),
                total_qty=total_qty,
                min_copper=min_p,
                p10_copper=weighted_quantile_sorted(levels, 0.10),
                p25_copper=weighted_quantile_sorted(levels, 0.25),
                p50_copper=weighted_quantile_sorted(levels, 0.50),
                p75_copper=weighted_quantile_sorted(levels, 0.75),
                p90_copper=weighted_quantile_sorted(levels, 0.90),
                depth_5pct_qty=depth_5,
                depth_10pct_qty=depth_10,
                cost_buy_10_copper=order_book_fill_cost(levels, 10),
                cost_buy_100_copper=order_book_fill_cost(levels, 100),
                cost_buy_1000_copper=order_book_fill_cost(levels, 1000),
                hhi_concentration=compute_top_book_hhi(listings),
                has_prev_snapshot=has_prev,
                t1_sales_count=t1_sales_count,
                t1_units_sold=t1_units,
                t1_min_copper=t1_min,
                t1_p50_copper=t1_p50,
                t1_max_copper=t1_max,
                t2_clearing_count=t2_count,
                t2_units_cleared=t2_units,
                t2_p50_copper=t2_p50,
                t3_disappeared_count=t3_c,
                t3_disappeared_units=t3_u,
                cancel_repost_count=cancel_repost_counts.get(item_id, 0),
                t4_short_expired_count=t4_counts.get(item_id, 0),
            )
        )

    proven_sales = [
        ProvenSaleBucketRow(
            bucket_at=bucket_at,
            item_id=item_id,
            unit_price_copper=unit_price,
            trade_count=counts[0],
            units_sold=counts[1],
        )
        for (item_id, unit_price), counts in sorted(t1_buckets.items())
    ]

    return CommodityDiffResult(
        hourly_rows=hourly_rows,
        proven_sales=proven_sales,
        next_state=curr_rows,
        total_auctions=len(curr_rows),
        total_t1_sales=sum(r.trade_count for r in proven_sales),
        total_t1_units=sum(r.units_sold for r in proven_sales),
    )


def diff_realm_auctions(
    connected_realm_id: int,
    prev_state: dict[int, ActiveAuctionRow],
    curr_rows: list[ActiveAuctionRow],
    bucket_at: datetime,
) -> RealmDiffResult:
    """Diff a connected realm snapshot to produce per-(item, variant) current state,
    observed list durations (first_seen_at -> vanished), and filtered T3 disappearances.
    """
    has_prev = len(prev_state) > 0
    bucket_ts = int(bucket_at.timestamp())

    # Preserve original first_seen_at / tracked_from_post across hourly snapshots
    stamped_curr: list[ActiveAuctionRow] = []
    for row in curr_rows:
        prev = prev_state.get(row.auction_id)
        if prev is not None:
            stamped_curr.append(
                ActiveAuctionRow(
                    auction_id=row.auction_id,
                    item_id=row.item_id,
                    variant_key=row.variant_key,
                    unit_price=row.unit_price,
                    quantity=row.quantity,
                    time_left=row.time_left,
                    first_seen_at=prev.first_seen_at or bucket_ts,
                    tracked_from_post=prev.tracked_from_post,
                )
            )
        else:
            stamped_curr.append(
                ActiveAuctionRow(
                    auction_id=row.auction_id,
                    item_id=row.item_id,
                    variant_key=row.variant_key,
                    unit_price=row.unit_price,
                    quantity=row.quantity,
                    time_left=row.time_left,
                    first_seen_at=bucket_ts,
                    # Only mark tracked_from_post=True when we had a previous snapshot and
                    # witnessed this auction appear fresh (avoids Snapshot #1 censoring bias!).
                    tracked_from_post=has_prev,
                )
            )

    curr_by_id = {r.auction_id: r for r in stamped_curr}
    curr_by_key: dict[tuple[int, str], list[ActiveAuctionRow]] = defaultdict(list)
    new_by_key: dict[tuple[int, str], list[ActiveAuctionRow]] = defaultdict(list)

    def _norm_vkey(vkey: str) -> str:
        return "base" if vkey.startswith(("m42:", "m9:")) else vkey

    for row in stamped_curr:
        key = (row.item_id, _norm_vkey(row.variant_key))
        curr_by_key[key].append(row)
        if has_prev and row.auction_id not in prev_state:
            new_by_key[key].append(row)

    t3_disappeared: dict[tuple[int, str], int] = defaultdict(int)
    # Map (item_id, variant_key, buyout_copper) -> list of (listed_hours | None, tracked_from_post)
    t3_price_events: dict[tuple[int, str, int], list[tuple[float | None, bool]]] = defaultdict(list)
    cancel_reposts: dict[tuple[int, str], int] = defaultdict(int)

    if has_prev:
        vanished_by_key: dict[tuple[int, str], list[ActiveAuctionRow]] = defaultdict(list)
        for auc_id, prev in prev_state.items():
            if auc_id not in curr_by_id and prev.time_left in _NON_EXPIRED_TIME_LEFT:
                vanished_by_key[(prev.item_id, _norm_vkey(prev.variant_key))].append(prev)

        for key, vanished_list in vanished_by_key.items():
            persisted_min_price = min(
                (r.unit_price for r in curr_by_key.get(key, ()) if r.auction_id in prev_state),
                default=None,
            )
            candidates = list(new_by_key.get(key, ()))
            used_idx: set[int] = set()
            for prev in vanished_list:
                # Filter 1 (Cheapest-on-realm rule)
                if persisted_min_price is not None and prev.unit_price > int(
                    persisted_min_price * 1.05
                ):
                    cancel_reposts[key] += 1
                    continue

                low_p = int(prev.unit_price * 0.75)
                high_p = int(prev.unit_price * 1.05)
                matched: int | None = None
                for idx, cand in enumerate(candidates):
                    if idx in used_idx:
                        continue
                    if low_p <= cand.unit_price <= high_p:
                        matched = idx
                        break

                if matched is not None:
                    used_idx.add(matched)
                    cancel_reposts[key] += 1
                    continue

                t3_disappeared[key] += 1
                listed_hrs: float | None = None
                if prev.first_seen_at > 0 and bucket_ts >= prev.first_seen_at:
                    # Midpoint of the 1h snapshot interval (+0.5h if vanished within 1st hour)
                    listed_hrs = round(max(0.5, (bucket_ts - prev.first_seen_at) / 3600.0), 2)
                t3_price_events[(key[0], key[1], prev.unit_price)].append(
                    (listed_hrs, prev.tracked_from_post)
                )

    disappearances: list[RealmDisappearanceRow] = []
    for (iid, vkey, price), ev_list in sorted(t3_price_events.items()):
        fresh_hours = sorted(h for h, fresh in ev_list if fresh and h is not None)
        all_hours = sorted(h for h, _ in ev_list if h is not None)
        if fresh_hours:
            p50_hrs: float | None = fresh_hours[len(fresh_hours) // 2]
            tracked_fresh = True
        elif all_hours:
            p50_hrs = all_hours[len(all_hours) // 2]
            tracked_fresh = False
        else:
            p50_hrs = None
            tracked_fresh = False
        disappearances.append(
            RealmDisappearanceRow(
                bucket_at=bucket_at,
                connected_realm_id=connected_realm_id,
                item_id=iid,
                variant_key=vkey,
                buyout_copper=price,
                disappeared_count=len(ev_list),
                listed_hours_p50=p50_hrs,
                tracked_from_post=tracked_fresh,
            )
        )

    current_rows: list[RealmItemCurrentRow] = []
    for key, listings in curr_by_key.items():
        listings.sort(key=lambda r: r.unit_price)
        levels = [(r.unit_price, r.quantity) for r in listings]
        cheapest = listings[0]
        cap_10pct = int(cheapest.unit_price * 1.10)
        cheap_levels = [(p, q) for p, q in levels if p <= cap_10pct]
        depth_10_qty = sum(q for _, q in cheap_levels)
        avg_10_copper = (
            int(round(sum(p * q for p, q in cheap_levels) / depth_10_qty))
            if depth_10_qty > 0
            else cheapest.unit_price
        )
        current_rows.append(
            RealmItemCurrentRow(
                connected_realm_id=connected_realm_id,
                item_id=key[0],
                variant_key=key[1],
                bucket_at=bucket_at,
                min_buyout_copper=cheapest.unit_price,
                p50_buyout_copper=weighted_quantile_sorted(levels, 0.50),
                listing_count=len(listings),
                total_qty=sum(r.quantity for r in listings),
                cheapest_auction_id=cheapest.auction_id,
                min_time_left=cheapest.time_left,
                t3_disappeared_last_hour=t3_disappeared.get(key, 0),
                cancel_repost_last_hour=cancel_reposts.get(key, 0),
                depth_10pct_qty=max(1, depth_10_qty),
                avg_buy_10pct_copper=avg_10_copper,
            )
        )

    return RealmDiffResult(
        current_rows=current_rows,
        disappearances=disappearances,
        next_state=stamped_curr,
        total_auctions=len(stamped_curr),
    )
