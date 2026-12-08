"""Offline Reversal Ignition cohorts and forward-only confirmation study."""
import argparse
import csv
import json
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path
from statistics import median
from unittest.mock import patch

from . import technical_replay
from ..calendar import schedule
from ..free_iex import DENVER
from ..preopen.core import stamp

MINUTE = timedelta(minutes=1)
HORIZONS = (3, 5, 15, 30)


def load(directory, frame):
    packed = list(directory.glob(f"{frame}-*.jsonl"))
    if not packed:
        return {p.stem[len(frame)+1:]: json.loads(p.read_text())
                for p in directory.glob(f"{frame}-*.json")}
    result = {}
    for path in packed:
        for line in path.read_text().splitlines():
            ticker, rows = json.loads(line)
            result[ticker] = [dict(zip(("t","o","h","l","c","v","n","vw"), row))
                              for row in rows]
    return result


def features(candles, cutoff, direction):
    bars = [candles.get(cutoff - i * MINUTE) for i in range(8, -1, -1)]
    if any(bar is None for bar in bars):
        return None
    prior, impulse = bars[:6], bars[6:]
    sign = 1 if direction == "BULLISH" else -1
    price = impulse[-1]["c"]
    latest_drift = (price - prior[-1]["c"]) / 3
    preceding_drift = (prior[-1]["c"] - prior[-4]["c"]) / 3
    acceleration = sign * (latest_drift - preceding_drift) / prior[-1]["c"] * 100
    volume = sum(b["v"] for b in prior)
    if volume <= 0:
        return None
    relative_volume = 2 * sum(b["v"] for b in impulse) / volume
    breakout = (price > max(b["h"] for b in prior) if sign == 1
                else price < min(b["l"] for b in prior))
    return dict(acceleration=acceleration, relative_volume=relative_volume, breakout=breakout)


def outcomes(candles, cutoff, direction, closed):
    base = candles.get(cutoff)
    if base is None:
        return {}
    sign = 1 if direction == "BULLISH" else -1
    price = base["c"]
    result = {}
    complete = True
    highs, lows = [], []
    for step in range(1, 31):
        end = cutoff + step * MINUTE
        bar = candles.get(end) if end <= closed else None
        complete = complete and bar is not None
        if bar:
            highs.append(bar["h"])
            lows.append(bar["l"])
        if step not in HORIZONS:
            continue
        result[f"return_{step}m"] = sign * 100 * (bar["c"] / price - 1) if bar else None
        favorable = (max(highs) if sign == 1 else min(lows)) if complete else None
        adverse = (min(lows) if sign == 1 else max(highs)) if complete else None
        result[f"mfe_{step}m"] = max(0, sign * 100 * (favorable / price - 1)) if complete else None
        result[f"mae_{step}m"] = max(0, -sign * 100 * (adverse / price - 1)) if complete else None
    return result


def episode_numbers(events, gap=15):
    """Same day, ticker and side. Window measured from each episode's first hit."""
    anchors = {}
    repetitions = []
    for event in events:
        key = event["day"], event["ticker"], event["direction"]
        when = stamp(event["cutoff"])
        anchor, count = anchors.get(key, (when, 0))
        if when - anchor > gap * MINUTE:
            anchor, count = when, 0
        anchors[key] = anchor, count + 1
        repetitions.append(count + 1)
    return repetitions


def first_confirmation(event, candles, scans, stop):
    when = stamp(event["cutoff"])
    side = event["direction"]
    first_raw = None
    for offset in range(7):
        check = when + offset * MINUTE
        if check >= stop:
            break
        row = scans.get(check)
        if not row or row["direction"] != side or (row["score"] or 0) < 70:
            continue
        metrics = features(candles, check, side)
        if not metrics or not (metrics["acceleration"] > 0
                               and metrics["relative_volume"] >= 1
                               and metrics["breakout"]):
            continue
        if row["reason"] not in ("qualified", "chase_high", "chase_med"):
            continue
        if first_raw is None:
            first_raw = row
        if row["eligible"]:
            return first_raw, row
    return first_raw, None


def analyze_day(day, one, five):
    candles = {ticker: {stamp(bar["t"]) + MINUTE: bar for bar in bars}
               for ticker, bars in one.items()}
    close = stamp(schedule(day)["close"])
    scans = defaultdict(dict)
    events = []
    baseline_scan = technical_replay.scan

    def capture(*args, **kwargs):
        states, rows, detected = baseline_scan(*args, **kwargs)
        for row in rows:
            scans[row["ticker"]][stamp(row["cutoff"])] = row
        events.extend(e for e in detected if e["phase"] == "MOMENTUM_IGNITION")
        return states, rows, detected

    with patch.object(technical_replay, "scan", capture):
        coverage = technical_replay.replay(day, one, five)
    output_a, output_b = [], []
    stop_by_index = {}
    next_for_ticker = {}
    for i in reversed(range(len(events))):
        ticker = events[i]["ticker"]
        stop_by_index[i] = next_for_ticker.get(ticker, close)
        next_for_ticker[ticker] = stamp(events[i]["cutoff"])
    for i, e in enumerate(events):
        ticker, side = e["ticker"], e["direction"]
        when = stamp(e["cutoff"])
        raw, accepted = first_confirmation(e, candles[ticker], scans[ticker], stop_by_index[i])
        base = dict(day=day, ticker=ticker, direction=side, cutoff=e["cutoff"],
                    mt=when.astimezone(DENVER).isoformat(), price=e["price"], score=e["score"],
                    block=e["reason"], chase=e["chase"],
                    confirmation_attempt_chase=raw["chase"] if raw else None)
        base.update(features(candles[ticker], when, side) or {})
        base.update(outcomes(candles[ticker], when, side, close))
        output_a.append(base)
        if not accepted:
            continue
        at = stamp(accepted["cutoff"])
        sign = 1 if side == "BULLISH" else -1
        output_b.append(dict(day=day, ticker=ticker, direction=side, cutoff=accepted["cutoff"],
                             mt=at.astimezone(DENVER).isoformat(), price=accepted["price"],
                             score=accepted["score"], chase=accepted["chase"], source=e["cutoff"],
                             delay_minutes=(at-when)/MINUTE,
                             entry_drift_pct=sign*100*(accepted["price"]/e["price"]-1),
                             **outcomes(candles[ticker], at, side, close)))
    for row, number in zip(output_a, episode_numbers(output_a)):
        row["episode_hit"] = number
    return output_a, output_b, dict(day=day, universe=coverage["universe"],
                                   missing=coverage["no_bars"], scans=coverage["scans"])


def summarize(rows):
    out = {"signals": len(rows)}
    for n in HORIZONS:
        returns = [r[f"return_{n}m"] for r in rows if r.get(f"return_{n}m") is not None]
        mfe = [r[f"mfe_{n}m"] for r in rows if r.get(f"mfe_{n}m") is not None]
        mae = [r[f"mae_{n}m"] for r in rows if r.get(f"mae_{n}m") is not None]
        out[str(n)] = dict(endpoints=len(returns), win=sum(x>0 for x in returns),
                           loss=sum(x<0 for x in returns), flat=sum(x==0 for x in returns),
                           median_return=median(returns) if returns else None,
                           complete_paths=len(mfe), median_mfe=median(mfe) if mfe else None,
                           median_mae=median(mae) if mae else None)
    return out


def study(a, b):
    baseline_by_key = {(r["day"],r["ticker"],r["cutoff"]):r for r in a}
    matched = [baseline_by_key[r["day"],r["ticker"],r["source"]] for r in b]
    paired = {}
    for n in HORIZONS:
        key = f"return_{n}m"
        values = [(original[key], filtered[key]) for original, filtered in zip(matched, b)
                  if original.get(key) is not None and filtered.get(key) is not None]
        deltas = [new - old for old, new in values]
        paired[n] = dict(evaluable=len(values), before_adverse=sum(old<0 for old, _ in values),
                         after_adverse=sum(new<0 for _, new in values),
                         better=sum(delta>0 for delta in deltas),
                         worse=sum(delta<0 for delta in deltas),
                         median_delta=median(deltas) if deltas else None)
    categories = {
        "time": lambda r: "before_10_MT" if r["mt"][11:13] < "10" else "from_10_MT",
        "score": lambda r: f"{int(r['score']//10)*10}-{int(r['score']//10)*10+9}",
        "acceleration": lambda r: "positive" if r["acceleration"] > 0 else "nonpositive",
        "relative_volume": lambda r: "<1" if r["relative_volume"] < 1 else
                                                    "1-1.49" if r["relative_volume"] < 1.5 else ">=1.5",
        "breakout": lambda r: "yes" if r["breakout"] else "no",
    }
    cohorts = {}
    for name, classify in categories.items():
        groups = defaultdict(list)
        for row in a:
            if "acceleration" in row:
                groups[classify(row)].append(row)
        cohorts[name] = {key: summarize(group) for key, group in sorted(groups.items())}
    delay = Counter(row["delay_minutes"] for row in b)
    repeats_by_symbol = Counter((row["day"],row["ticker"]) for row in a)
    delayed = [row for row in b if row["delay_minutes"]>0]
    return dict(baseline=summarize(a), first_in_episode=summarize([r for r in a if r["episode_hit"]==1]),
                same_sample_baseline=summarize(matched), confirmation=summarize(b), paired=paired,
                repeated_ticker_sessions=sum(n>1 for n in repeats_by_symbol.values()),
                repeat_counts={gap:sum(x>1 for x in episode_numbers(a,gap)) for gap in (5,15,30)},
                delays=dict(delay), raw_confirmation_chase=dict(Counter(r["confirmation_attempt_chase"]
                    or "NO_CONFIRMATION" for r in a)), cohorts=cohorts,
                median_entry_drift_pct=median(r["entry_drift_pct"] for r in b) if b else None,
                delayed_median_entry_drift_pct=median(r["entry_drift_pct"] for r in delayed) if delayed else None,
                median_nonzero_delay=median(r["delay_minutes"] for r in delayed) if delayed else None)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--session", action="append", nargs=2, metavar=("DATE","DIRECTORY"), required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    a, b, coverage = [], [], []
    for day, directory in sorted(args.session):
        baseline, confirmation, report = analyze_day(day, load(Path(directory),"1Min"), load(Path(directory),"5Min"))
        a.extend(baseline)
        b.extend(confirmation)
        coverage.append(report)
    args.output.mkdir(parents=True, exist_ok=True)
    for name, rows in (("baseline",a),("confirmation",b)):
        if rows:
            with (args.output / f"{name}.csv").open("w") as f:
                writer = csv.DictWriter(f, list(dict.fromkeys(k for row in rows for k in row)))
                writer.writeheader()
                writer.writerows(rows)
    summary = dict(coverage=coverage, pooled=study(a,b),
                   preceding_sessions=study([r for r in a if r["day"]!="2026-12-01"],
                                            [r for r in b if r["day"]!="2026-12-01"]),
                   sessions={c["day"]:study([r for r in a if r["day"]==c["day"]],
                                           [r for r in b if r["day"]==c["day"]]) for c in coverage})
    (args.output/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")


if __name__ == "__main__":
    main()
