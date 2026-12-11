"""Compare completed-bar Shadow detections with the legacy IEX 5m selector."""
import argparse
import json
from collections import Counter
from datetime import timedelta
from pathlib import Path

from ..calendar import schedule
from ..early_underlyings import tracked_symbols
from ..free_iex import DENVER
from ..intraday_v3 import change, evaluate, select
from ..preopen.core import config, stamp, validate
from ..technical_shadow import MINUTE, scan
from ..v21_direction import step_direction


def replay(day, minutes, fives):
    session = schedule(day)
    opened, closed = stamp(session["open"]), stamp(session["close"])
    symbols = tracked_symbols(config()["symbols"])
    state, legacy_state = {}, {}
    first_shadow, first_legacy = {}, {}
    first_flip, first_legacy_flip = {}, {}
    audits = {ticker: Counter() for ticker in symbols}
    phases = Counter()
    high_score_blocks = {ticker: Counter() for ticker in symbols}
    latest_shadow = {}
    first_veto = {}
    legacy_context = {}
    missing = [ticker for ticker in symbols if not minutes.get(ticker) or not fives.get(ticker)]
    scan_count = 0
    for step in range(1, int((closed - opened) / MINUTE) + 1):
        cutoff = opened + step * MINUTE
        if step % 5 == 0 and 30 <= step < int((closed - opened) / MINUTE):
            spy = validate(fives.get("SPY", []), 5, opened, cutoff)
            spy_move = change([bar["c"] for bar in spy]) if len(spy) >= 7 else None
            rows = [evaluate(ticker, fives.get(ticker, []), opened, cutoff, spy_move)
                    for ticker in symbols]
            for row in rows:
                entry = legacy_state.get(row["ticker"])
                if entry is None:
                    continue
                _, kind = step_direction(entry, row, cutoff)
                if kind == "CONFIRMED_FLIP":
                    entry["flipped"] = True
                    key = row["ticker"], row["direction"]
                    first_legacy_flip.setdefault(key, (cutoff + 4 * MINUTE).isoformat())
            for row in select(rows, strong=True):
                key = row["ticker"], row["direction"]
                if key not in first_legacy:
                    first_legacy[key] = (cutoff + 2 * MINUTE).isoformat()
                    legacy_context[key] = latest_shadow.get(row["ticker"])
                # The proxy starts from modeled Strong LOW selections. V21 in
                # production starts from verified Telegram sends across stages.
                if row["ticker"] not in legacy_state:
                    legacy_state[row["ticker"]] = dict(side=row["direction"])

        chosen = symbols if step % 3 == 0 else [
            ticker for ticker, saved in state.items() if cutoff.astimezone(DENVER).hour >= 10
            and saved.get("warning") and timedelta(0) < cutoff - stamp(saved["warning"]) <= 12 * MINUTE
        ]
        if step < 9 or not chosen:
            continue
        window_start = max(opened, cutoff - 75 * MINUTE)
        structures = {ticker: evaluate(ticker, fives.get(ticker, []), window_start, cutoff)
                      for ticker in chosen}
        state, rows, events = scan(chosen, minutes, fives, opened, cutoff, state,
                                   structures=structures)
        scan_count += 1
        for row in rows:
            audits[row["ticker"]][row["reason"]] += 1
            latest_shadow[row["ticker"]] = {key: row[key]
                                             for key in ("cutoff", "direction", "score", "chase", "reason")}
            if not row["eligible"] and (row["score"] or 0) >= 70:
                high_score_blocks[row["ticker"]][row["reason"]] += 1
                if row["reason"] in ("choppy_chart", "chase_high", "chase_med") and row["direction"]:
                    key = row["ticker"], row["direction"], row["reason"]
                    first_veto.setdefault(key, dict(ticker=key[0], direction=key[1],
                                                   reason=key[2], cutoff=row["cutoff"]))
            if row["eligible"]:
                key = row["ticker"], row["direction"]
                first_shadow.setdefault(key, row["cutoff"])
        for event in events:
            phases[event["phase"]] += 1
            if event["phase"] == "MOMENTUM_IGNITION":
                key = event["ticker"], event["direction"]
                first_flip.setdefault(key, event["cutoff"])

    def compare(shadow, legacy):
        pairs = []
        for ticker, side in sorted(shadow.keys() | legacy.keys()):
            key = ticker, side
            a, b = shadow.get(key), legacy.get(key)
            pairs.append(dict(ticker=ticker, direction=side, shadow=a, legacy_model=b,
                              minutes_earlier=(stamp(b) - stamp(a)) / MINUTE if a and b else None))
        return pairs

    return dict(day=day, feed="IEX", universe=len(symbols), no_bars=missing, scans=scan_count,
                phases=dict(phases), reasons={ticker: dict(counts) for ticker, counts in audits.items()},
                score_70_plus_blocked={ticker: dict(counts) for ticker, counts in high_score_blocks.items()},
                momentum=compare(first_shadow, first_legacy), reversal=compare(first_flip, first_legacy_flip),
                first_high_score_vetoes=list(first_veto.values()),
                legacy_momentum_missed=[
                    dict(ticker=ticker, direction=side, legacy_model=first_legacy[ticker, side],
                         preceding_shadow=legacy_context[ticker, side])
                    for ticker, side in sorted(first_legacy.keys() - first_shadow.keys())
                ],
                baseline="Legacy 5m Strong LOW and V21 proxy; authenticated Telegram receipts are not replay inputs.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day")
    parser.add_argument("directory", type=Path, help="Directory with 1Min-TICKER.json and 5Min-TICKER.json files")
    args = parser.parse_args()
    data = []
    for frame in ("1Min", "5Min"):
        data.append({path.stem[len(frame)+1:]: json.loads(path.read_text())
                     for path in args.directory.glob(f"{frame}-*.json")})
    print(json.dumps(replay(args.day, *data), indent=2))


if __name__ == "__main__":
    main()
