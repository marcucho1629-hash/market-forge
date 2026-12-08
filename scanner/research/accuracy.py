"""Offline outcome measurement for the existing point-in-time Technical replay."""
import argparse
import json
from collections import Counter
from datetime import timedelta
from pathlib import Path
from statistics import median

from ..calendar import schedule
from ..preopen.core import stamp
from .technical_replay import replay

FIELDS = ("t", "o", "h", "l", "c", "v", "n", "vw")
HORIZONS = (5, 15, 30, 60)


def read_bars(directory, frame):
    result = {}
    for path in sorted(directory.glob(f"{frame}-*.json")):
        result[path.stem[len(frame)+1:]] = json.loads(path.read_text())
    for path in sorted(directory.glob(f"{frame}-*.jsonl")):
        for line in path.read_text().splitlines():
            ticker, rows = json.loads(line)
            result.setdefault(ticker, []).extend(dict(zip(FIELDS, row)) for row in rows)
    return {ticker: list({row["t"]: row for row in rows}.values())
            for ticker, rows in result.items()}


def outcomes(event, engine, indexed, close):
    decision = stamp(event[engine])
    bars = indexed.get(event["ticker"], {})
    entry = bars.get(decision)
    if not entry or entry["o"] <= 0:
        return {}
    sign = 1 if event["direction"] == "BULLISH" else -1
    result = {}
    for horizon in HORIZONS:
        end = decision + timedelta(minutes=horizon)
        mark = bars.get(end - timedelta(minutes=1))
        if mark and end <= close:
            result[horizon] = 100 * sign * (mark["c"] / entry["o"] - 1)
    return result


def compare(day, minute, five):
    report = replay(day, minute, five)
    close = stamp(schedule(day)["close"])
    indexed = {symbol: {stamp(bar["t"]): bar for bar in bars} for symbol, bars in minute.items()}
    summary = dict(day=day, coverage=report["universe"]-len(report["no_bars"]),
                   universe=report["universe"], phases=report["phases"], scans=report["scans"])
    for key in ("momentum", "reversal"):
        rows = report[key]
        pairs = [r["minutes_earlier"] for r in rows if r["minutes_earlier"] is not None]
        group = dict(overlap=len(pairs), median_minutes_earlier=median(pairs) if pairs else None)
        for engine in ("legacy_model", "shadow"):
            counts = {h: Counter() for h in HORIZONS}
            alerts = [r for r in rows if r[engine]]
            for alert in alerts:
                for h, move in outcomes(alert, engine, indexed, close).items():
                    counts[h]["observed"] += 1
                    counts[h]["favorable"] += move > 0
            group[engine] = dict(signals=len(alerts), horizons=counts)
        summary[key] = group
    blocks = Counter()
    for reasons in report["score_70_plus_blocked"].values():
        blocks.update(reasons)
    summary["high_score_blocks"] = blocks
    summary["legacy_only"] = [dict(row, outcomes=outcomes(row, "legacy_model", indexed, close))
                              for row in report["legacy_momentum_missed"]]
    counterfactual = {}
    for row in report["first_high_score_vetoes"]:
        counts = counterfactual.setdefault(row["reason"], {h: Counter() for h in HORIZONS})
        for horizon, move in outcomes(row, "cutoff", indexed, close).items():
            counts[horizon]["observed"] += 1
            counts[horizon]["favorable"] += move > 0
    summary["high_score_veto_counterfactuals"] = counterfactual
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.day, read_bars(args.directory, "1Min"),
                             read_bars(args.directory, "5Min")), indent=2))
