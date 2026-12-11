"""Offline validation of preclose price plans against later regular sessions."""
import argparse
import json
from collections import Counter
from pathlib import Path

from ..calendar import schedule
from ..swing_scanner_shadow import PRECLOSE_HORIZONS, clean, completed_session, dt, rank
from datetime import timedelta

SESSIONS = {"Overnight": 1, "2-5": 5, "5-10": 10}


def outcome(plan, side, bars, complete):
    """Daily OHLC cannot establish order of multiple intrabar touches."""
    if not plan or plan["target_1"] is None:
        return "no_observed_plan", False
    entered = first = False
    bullish = side == "BULLISH"
    for bar in bars:
        favorable = bar["h"] if bullish else bar["l"]
        adverse = bar["l"] if bullish else bar["h"]
        sign = 1 if bullish else -1
        trigger = sign * (favorable - plan["entry_trigger"]) >= 0
        stop = sign * (adverse - plan["invalidation"]) <= 0
        target = sign * (favorable - plan["target_1"]) >= 0
        second = (plan["target_2"] is not None and
                  sign * (favorable - plan["target_2"]) >= 0)
        if not entered:
            if not trigger:
                continue
            if stop or target:
                return "ambiguous_trigger_bar", False
            entered = True
        elif stop and (target if not first else second):
            return "ambiguous_exit_bar", first
        elif stop:
            return "invalidation_after_target_1" if first else "invalidation_first", first
        elif second:
            return "target_2", True
        elif target:
            first = True
    if first:
        return "target_1", True
    if not complete:
        return "right_censored", False
    return "no_resolution" if entered else "not_triggered", False


def evaluate(data, days, available_through):
    rows = []
    saturation = {}
    coverage = {}
    for day in days:
        cutoff = dt(schedule(day)["close"])-timedelta(minutes=5)
        prior, _ = completed_session(cutoff)
        opened = dt(schedule(day)["open"])
        report = rank(data, day, cutoff, daily_day=prior, preclose=True,
                      min_session_hours=max(1,min(4,int((cutoff-opened).total_seconds()//3600))))
        coverage[day] = sum(item["daily"]>=60 and item["hourly"]>=9
                            for item in report["coverage"].values())
        if coverage[day]<50:
            continue
        saturation[day] = {h: sum(r["score"] == 100 for r in report["rows"] if r["horizon"] == h)
                           for h in PRECLOSE_HORIZONS}
        for row in report["picks"]:
            symbol = row["ticker"]
            plan = row["intelligence"]["plan"]
            end = dt(schedule(available_through)["close"])
            future = [b for b in clean(data["day"].get(symbol,[]), available_through, "day", end)
                      if b["_day"]>day]
            expected = []
            cursor = dt(day).date()
            while len(expected) < SESSIONS[row["horizon"]] and cursor.isoformat() < available_through:
                cursor += timedelta(days=1)
                candidate = cursor.isoformat()
                if schedule(candidate)["is_open"]:
                    expected.append(candidate)
            by_day = {bar["_day"]: bar for bar in future}
            available = [by_day[d] for d in expected if d in by_day]
            if len(available) != len(expected):
                status, touched = "missing_forward_bars",False
            else:
                status, touched = outcome(plan,row["direction"],available,
                                          len(expected)==SESSIONS[row["horizon"]])
            rows.append(dict(day=day,horizon=row["horizon"],ticker=symbol,direction=row["direction"],
                             chase=row["chase"],classification=row["intelligence"]["classification"],
                             meets_2r=plan["target_1_meets_2r"] if plan else None,
                             outcome=status,target_1_hit=touched,observed_sessions=len(available)))
    cohorts = {}
    for row in rows:
        key = f'{row["horizon"]}/{row["chase"]}'
        cohorts.setdefault(key, Counter())[row["outcome"]] += 1
        if row["target_1_hit"]:
            cohorts[key]["target_1_hit_including_target_2"] += 1
    return dict(rows=rows,cohorts=cohorts,scores_at_100=saturation,coverage=coverage,available_through=available_through)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    parser.add_argument("available_through")
    parser.add_argument("days",nargs="+")
    args=parser.parse_args()
    data={kind:{p.stem.removeprefix(prefix+"-"):json.loads(p.read_text())
                for p in args.directory.glob(f"{prefix}-*.json")}
          for kind,prefix in (("day","forge-swingday"),("hour","forge-swinghour"))}
    print(json.dumps(evaluate(data,args.days,args.available_through),indent=2))
