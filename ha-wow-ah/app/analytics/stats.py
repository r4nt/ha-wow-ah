"""Manipulation-resistant statistical primitives: quantiles, MAD, order-statistic CIs, Wilson CI."""

from __future__ import annotations

import math
from collections.abc import Sequence

from app.domain.models import AH_CUT_FACTOR, ManipulationFlag, PriceDistribution, ProfitRange

# Exact two-sided >=95% order-statistic indices (1-based lower, upper) for median CI for small n.
# Derived from Binomial(n, 0.5) tail probabilities <= 0.025.
_SMALL_N_MEDIAN_CI_BOUNDS: dict[int, tuple[int, int]] = {
    1: (1, 1),
    2: (1, 2),
    3: (1, 3),
    4: (1, 4),
    5: (1, 5),
    6: (1, 6),
    7: (1, 7),
    8: (1, 8),
    9: (2, 8),
    10: (2, 9),
    11: (2, 10),
    12: (3, 10),
    13: (3, 11),
    14: (3, 12),
    15: (4, 12),
    16: (4, 13),
    17: (5, 13),
    18: (5, 14),
    19: (5, 15),
    20: (6, 15),
}


def _weighted_quantile_from_sorted(pairs: Sequence[tuple[int, int]], q: float) -> int:
    total_w = sum(w for _, w in pairs)
    if total_w <= 0:
        return pairs[0][0]
    target = q * total_w
    acc = 0
    for val, w in pairs:
        acc += w
        if acc >= target:
            return val
    return pairs[-1][0]


def _order_stat_at_rank(pairs: Sequence[tuple[int, int]], rank_1based: int) -> int:
    acc = 0
    for val, w in pairs:
        acc += w
        if acc >= rank_1based:
            return val
    return pairs[-1][0]


def compute_median_ci95(pairs_sorted: Sequence[tuple[int, int]]) -> tuple[int | None, int | None]:
    """Distribution-free 95% confidence interval for the median using order statistics."""
    if not pairs_sorted:
        return None, None
    n = sum(w for _, w in pairs_sorted)
    if n <= 0:
        return None, None
    if n in _SMALL_N_MEDIAN_CI_BOUNDS:
        lo_idx, hi_idx = _SMALL_N_MEDIAN_CI_BOUNDS[n]
    else:
        half_width = 1.96 * math.sqrt(n) / 2.0
        lo_idx = max(1, int(math.floor(n / 2.0 - half_width)))
        hi_idx = min(n, int(math.ceil(n / 2.0 + half_width)) + 1)
    return (
        _order_stat_at_rank(pairs_sorted, lo_idx),
        _order_stat_at_rank(pairs_sorted, hi_idx),
    )


def compute_weighted_trimmed_mean(
    pairs_sorted: Sequence[tuple[int, int]], trim_frac: float = 0.10
) -> int | None:
    """Compute symmetrically trimmed weighted mean (immune to extreme single-listing outliers)."""
    if not pairs_sorted:
        return None
    total_w = sum(w for _, w in pairs_sorted)
    if total_w <= 0:
        return None
    drop = int(math.floor(total_w * trim_frac))
    keep_start = drop + 1
    keep_end = total_w - drop
    if keep_start > keep_end:
        return _weighted_quantile_from_sorted(pairs_sorted, 0.50)

    acc = 0
    kept_sum = 0
    kept_w = 0
    for val, w in pairs_sorted:
        seg_start = acc + 1
        seg_end = acc + w
        acc = seg_end
        overlap_start = max(seg_start, keep_start)
        overlap_end = min(seg_end, keep_end)
        if overlap_end >= overlap_start:
            cnt = overlap_end - overlap_start + 1
            kept_sum += val * cnt
            kept_w += cnt
    if kept_w <= 0:
        return _weighted_quantile_from_sorted(pairs_sorted, 0.50)
    return int(round(kept_sum / kept_w))


def compute_price_distribution(
    weighted_prices: Sequence[tuple[int, int]],
    *,
    total_qty: int | None = None,
    min_samples_warning: int = 10,
) -> PriceDistribution:
    """Compute full robust price distribution from [(price_copper, event_weight)] pairs.

    NOTE: Pass trade_count (distinct auction sales / distinct realms) as `event_weight` so one
    giant 5,000-unit trade does not artificially collapse the 95% confidence interval!
    """
    cleaned = sorted((int(p), int(w)) for p, w in weighted_prices if p > 0 and w > 0)
    if not cleaned:
        return PriceDistribution(
            n=0, total_qty=total_qty or 0, flags=[ManipulationFlag.NO_PROVEN_SALES]
        )

    n = sum(w for _, w in cleaned)
    min_p = cleaned[0][0]
    max_p = cleaned[-1][0]
    p10 = _weighted_quantile_from_sorted(cleaned, 0.10)
    p25 = _weighted_quantile_from_sorted(cleaned, 0.25)
    p50 = _weighted_quantile_from_sorted(cleaned, 0.50)
    p75 = _weighted_quantile_from_sorted(cleaned, 0.75)
    p90 = _weighted_quantile_from_sorted(cleaned, 0.90)
    iqr = p75 - p25

    # Median Absolute Deviation (MAD) around p50
    abs_devs = sorted((abs(p - p50), w) for p, w in cleaned)
    mad = _weighted_quantile_from_sorted(abs_devs, 0.50)

    ci_lo, ci_hi = compute_median_ci95(cleaned)
    tmean = compute_weighted_trimmed_mean(cleaned, trim_frac=0.10)

    flags: list[ManipulationFlag] = []
    if n < min_samples_warning:
        flags.append(ManipulationFlag.LOW_SAMPLE_SIZE)
    if p50 > 0 and (iqr / p50) > 0.35:
        flags.append(ManipulationFlag.HIGH_SPREAD)
    if ci_lo is not None and ci_hi is not None and p50 > 0 and ((ci_hi - ci_lo) / p50) > 0.25:
        flags.append(ManipulationFlag.WIDE_CONFIDENCE_INTERVAL)

    return PriceDistribution(
        n=n,
        total_qty=total_qty if total_qty is not None else n,
        min_copper=min_p,
        p10_copper=p10,
        p25_copper=p25,
        p50_copper=p50,
        p75_copper=p75,
        p90_copper=p90,
        max_copper=max_p,
        iqr_copper=iqr,
        mad_copper=mad,
        ci95_low_copper=ci_lo,
        ci95_high_copper=ci_hi,
        trimmed_mean_copper=tmean,
        flags=flags,
    )


def compute_profit_range(
    buy_cost_copper: int,
    sell_dist: PriceDistribution,
    *,
    ah_cut_factor: float = AH_CUT_FACTOR,
    output_qty: float = 1.0,
    batch_qty: int = 1,
) -> tuple[ProfitRange, ProfitRange]:
    """Compute unit & batch profit ranges [p10, p50, p90] net of AH cut."""
    p10 = sell_dist.p10_copper or 0
    p50 = sell_dist.p50_copper or 0
    p90 = sell_dist.p90_copper or 0

    def _unit_profit(sell_copper: int) -> int:
        return int(round(sell_copper * output_qty * ah_cut_factor)) - buy_cost_copper

    def _roi(profit: int) -> float | None:
        if buy_cost_copper <= 0:
            return None
        return round((profit / buy_cost_copper) * 100.0, 1)

    up_pess = _unit_profit(p10)
    up_med = _unit_profit(p50)
    up_opt = _unit_profit(p90)

    unit_range = ProfitRange(
        pessimistic_copper=up_pess,
        median_copper=up_med,
        optimistic_copper=up_opt,
        pessimistic_roi_pct=_roi(up_pess),
        median_roi_pct=_roi(up_med),
        optimistic_roi_pct=_roi(up_opt),
    )
    batch_range = ProfitRange(
        pessimistic_copper=up_pess * batch_qty,
        median_copper=up_med * batch_qty,
        optimistic_copper=up_opt * batch_qty,
        pessimistic_roi_pct=unit_range.pessimistic_roi_pct,
        median_roi_pct=unit_range.median_roi_pct,
        optimistic_roi_pct=unit_range.optimistic_roi_pct,
    )
    return unit_range, batch_range


def wilson_score_interval(successes: int, trials: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score confidence interval for a binomial proportion (e.g. sell-through rate)."""
    if trials <= 0:
        return (0.0, 1.0)
    p = max(0.0, min(1.0, successes / trials))
    z2 = z * z
    denom = 1.0 + z2 / trials
    center = (p + z2 / (2.0 * trials)) / denom
    margin = (z / denom) * math.sqrt((p * (1.0 - p) + z2 / (4.0 * trials)) / trials)
    return (round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4))


def scalar_quantiles(values: Sequence[float]) -> tuple[float | None, float | None, float | None]:
    """Return (p25, p50, p75) for a sequence of floats (e.g., daily proven unit volumes)."""
    if not values:
        return None, None, None
    s = sorted(float(v) for v in values)
    n = len(s)

    def _at(q: float) -> float:
        idx = min(n - 1, max(0, int(math.floor(q * (n - 1)))))
        return round(s[idx], 1)

    return _at(0.25), _at(0.50), _at(0.75)
