"""Offline completed-bar block bootstrap. This module has no live callers."""
from datetime import timedelta
from math import isfinite
from random import Random
from statistics import fmean

HORIZONS = (5, 15, 30, 60)
PATHS = 10_000


def estimate(bars, *, cutoff, entry, direction, target, stop, seed=0):
    """Sample five-minute return blocks and score minute-close barrier touches.

    Bars are (aware close timestamp, close price) from eligible historical
    sessions. Supply only bars known by cutoff and a time-of-day/regime sample
    appropriate to the research question. Blocks never bridge missing minutes.
    """
    if cutoff.utcoffset() is None or direction not in ("BULLISH", "BEARISH"):
        raise ValueError("aware cutoff and valid direction required")
    if not all(isfinite(p) and p > 0 for p in (entry, target, stop)):
        raise ValueError("positive finite prices required")
    side = 1 if direction == "BULLISH" else -1
    if side * (target - entry) <= 0 or side * (entry - stop) <= 0:
        raise ValueError("barriers must straddle entry in the signal direction")
    series = list(bars)
    for t, price in series:
        if t.utcoffset() is None or t > cutoff or not isfinite(price) or price <= 0:
            raise ValueError("only valid completed bars at or before cutoff are eligible")
    if any(a[0] >= b[0] for a, b in zip(series, series[1:])):
        raise ValueError("timestamps must be strictly increasing")
    blocks = []
    for i in range(len(series) - 5):
        window = series[i:i + 6]
        if window[-1][0] - window[0][0] == timedelta(minutes=5) and all(
            b[0] - a[0] == timedelta(minutes=1) for a, b in zip(window, window[1:])
        ):
            blocks.append(tuple(b[1] / a[1] for a, b in zip(window, window[1:])))
    if not blocks:
        raise ValueError("no complete historical return blocks")
    rng = Random(seed)
    outcomes = {h: [] for h in HORIZONS}
    hits = {"target": 0, "stop": 0, "neither": 0}
    for _ in range(PATHS):
        price, first_hit, minute = entry, "neither", 0
        for _ in range(12):
            for ratio in rng.choice(blocks):
                minute += 1
                price *= ratio
                if first_hit == "neither":
                    if side * (price - target) >= 0:
                        first_hit = "target"
                    elif side * (price - stop) <= 0:
                        first_hit = "stop"
                if minute in outcomes:
                    outcomes[minute].append(side * (price / entry - 1))
        hits[first_hit] += 1
    return {
        "paths": PATHS, "seed": seed, "historical_blocks": len(blocks),
        "target_before_stop_60m": hits["target"] / PATHS,
        "stop_before_target_60m": hits["stop"] / PATHS,
        "neither_60m": hits["neither"] / PATHS,
        "horizons": {h: {"positive_probability": sum(r > 0 for r in values) / PATHS,
                         "expected_directional_return": fmean(values),
                         "directional_return_p05": sorted(values)[PATHS // 20 - 1]}
                     for h, values in outcomes.items()},
    }
