"""Shadow only. Do not feed results into CandidateBuilder or Scoring."""

from __future__ import annotations

from collections import Counter
from decimal import ROUND_CEILING, Decimal

from app.domain.models import Market, SecurityType
from app.domain.price_ticks import calculate_limit_up_price, get_tick_size


def summarize(day, master, twse, tpex):
    stat = Counter(
        {
            "up": 0,
            "down": 0,
            "flat": 0,
            "estimated_up": 0,
            "estimated_down": 0,
            "excluded": 0,
            "invalid": 0,
            "twse": 0,
            "tpex": 0,
            "limits_excluded": 0,
        }
    )
    seen = set()
    for market, prices in ((Market.TWSE, twse), (Market.TPEX, tpex)):
        for p in prices:
            if p.trading_date != day or p.stock_id in seen:
                raise ValueError("stale or duplicate row")
            seen.add(p.stock_id)
            s = master.get(p.stock_id)
            if (
                not s
                or s.market != market
                or not s.is_active
                or s.security_type != SecurityType.COMMON_STOCK
            ):
                stat["excluded"] += 1
                continue
            close, ref = p.close_price, p.reference_price
            if (
                not p.data_quality_ok
                or not close
                or not ref
                or min(close, ref) <= 0
                or (p.volume or 0) <= 0
            ):
                stat["invalid"] += 1
                continue
            stat[market.value.lower()] += 1
            stat["up" if close > ref else "down" if close < ref else "flat"] += 1
            if not p.has_price_limit_today:
                stat["limits_excluded"] += 1
                continue
            raw = ref * Decimal("0.90")
            tick = get_tick_size(raw)
            low = (raw / tick).to_integral_value(rounding=ROUND_CEILING) * tick
            high = p.limit_up_price or calculate_limit_up_price(ref)
            if not low < ref < high or not low <= close <= high:
                stat["limits_excluded"] += 1
                continue
            stat["estimated_up"] += int(close == high)
            stat["estimated_down"] += int(close == low)
    changed = stat["up"] + stat["down"]
    ok = bool(changed and stat["twse"] and stat["tpex"])
    return {
        "trading_date": str(day),
        "mode": "shadow_estimate",
        "counts": dict(stat),
        "down_ratio": stat["down"] / changed if ok else None,
        "breadth_trigger": 10 * stat["down"] >= 7 * changed if ok else None,
        "limits_trigger_estimate": stat["estimated_down"] > stat["estimated_up"]
        if ok
        else None,
        "verification_required": [
            "security_type",
            "reference_price",
            "price_limit_exceptions",
            "coverage",
        ],
    }
