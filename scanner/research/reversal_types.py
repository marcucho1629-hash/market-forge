"""Independent, offline labels for reversal, bounce, and post-10 MT range breaks."""
import argparse
import csv
import json
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path
from statistics import median
from unittest.mock import patch

from . import technical_replay
from .reversal_study import MINUTE, load, outcomes, summarize
from ..calendar import schedule
from ..free_iex import DENVER
from ..preopen.core import stamp


def window(candles, cutoff, length, interval=MINUTE):
    bars = [candles.get(cutoff-i*interval) for i in range(length-1,-1,-1)]
    return bars if all(bar is not None for bar in bars) else None


def outside(price, bars, direction):
    return (price > max(bar["h"] for bar in bars) if direction=="BULLISH"
            else price < min(bar["l"] for bar in bars))


def established_trend(bars, old_direction):
    moves = [b["c"]-a["c"] for a,b in zip(bars,bars[1:])]
    total = sum(abs(move) for move in moves)
    sign = 1 if old_direction=="BULLISH" else -1
    return total > 0 and sign*sum(moves)/total >= .45


def classify_reversal(candles, context, event):
    cutoff = stamp(event["cutoff"])
    before = cutoff - 3 * MINUTE
    aligned = before - (before.minute % 5) * MINUTE
    trend = window(context, aligned, 5, 5 * MINUTE)
    pivot = window(candles, before, 6)
    if not trend or not pivot or not established_trend(trend, event["original"]):
        return "insufficient_prior_trend"
    return ("Trend Reversal" if outside(event["price"], pivot, event["direction"])
            else "Temporary Bounce")

def range_break(candles, cutoff, row):
    bars=window(candles,cutoff,30)
    if not bars or row.get("direction") not in ("BULLISH","BEARISH"):
        return None
    if row.get("reason") not in ("qualified","chase_high","chase_med","choppy_chart"):
        return None
    reference, consolidation, impulse=bars[:15],bars[15:-3],bars[-3:]
    ref_width=max(b["h"] for b in reference)-min(b["l"] for b in reference)
    width=max(b["h"] for b in consolidation)-min(b["l"] for b in consolidation)
    if ref_width<=0 or width/ref_width>.65:
        return None
    if not outside(bars[-1]["c"],consolidation,row["direction"]):
        return None
    return next(cutoff-(2-i)*MINUTE for i,bar in enumerate(impulse)
                if outside(bar["c"],consolidation,row["direction"]))


def detect_day(day, directory):
    one,five=load(directory,"1Min"),load(directory,"5Min")
    candles={t:{stamp(row["t"])+MINUTE:row for row in bars} for t,bars in one.items()}
    context={t:{stamp(row["t"])+5*MINUTE:row for row in bars} for t,bars in five.items()}
    session=schedule(day)
    opened,closed=stamp(session["open"]),stamp(session["close"])
    kept,excluded=[],Counter()
    baseline=technical_replay.scan
    last_break={}

    def record(ticker,row,kind,trigger):
        cutoff=stamp(row["cutoff"])
        result=dict(day=day,ticker=ticker,kind=kind,direction=row["direction"],cutoff=row["cutoff"],
                    cutoff_mt=cutoff.astimezone(DENVER).isoformat(),score=row["score"],
                    chase=row["chase"],frozen_gate=row["reason"],delay_minutes=(cutoff-trigger)/MINUTE)
        result.update(outcomes(candles[ticker],cutoff,row["direction"],closed))
        kept.append(result)

    def capture(*args,**kwargs):
        state,rows,events=baseline(*args,**kwargs)
        for event in events:
            if event["phase"]!="MOMENTUM_IGNITION":
                continue
            ticker=event["ticker"]
            kind=classify_reversal(candles[ticker],context.get(ticker,{}),event)
            if kind=="insufficient_prior_trend":
                excluded[kind]+=1
                continue
            cutoff=stamp(event["cutoff"])
            warning=args[-1].get(ticker,{}).get("warning")
            record(ticker,event,kind,stamp(warning) if warning else cutoff)
        for row in rows:
            cutoff=stamp(row["cutoff"])
            if cutoff.astimezone(DENVER).hour<10 or (cutoff-opened) % (3*MINUTE):
                continue
            ticker=row["ticker"]
            trigger=range_break(candles[ticker],cutoff,row) if ticker in candles else None
            if trigger is None:
                continue
            key=ticker,row["direction"]
            prior=last_break.get(key)
            if prior and cutoff-prior<15*MINUTE:
                continue
            last_break[key]=cutoff
            record(ticker,row,"Consolidation Breakout",trigger)
        return state,rows,events

    with patch.object(technical_replay,"scan",capture):
        technical_replay.replay(day,one,five)
    return kept,excluded


def grouped(rows):
    groups=defaultdict(list)
    for row in rows:
        groups[row["kind"]].append(row)
    return {kind:dict(outcomes=summarize(group),
                      chase=dict(Counter(row["chase"] or "UNCLASSIFIED" for row in group)),
                      frozen_gate=dict(Counter(row["frozen_gate"] for row in group)),
                      median_delay_minutes=median(row["delay_minutes"] for row in group))
            for kind,group in groups.items()}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session",action="append",nargs=2,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    rows,days,excluded=[],{},{}
    for day,path in sorted(args.session):
        batch,limits=detect_day(day,Path(path))
        rows.extend(batch)
        days[day]=grouped(batch)
        excluded[day]=dict(limits)
    args.output.mkdir(parents=True,exist_ok=True)
    with (args.output/"events.csv").open("w") as f:
        writer=csv.DictWriter(f,list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)
    summary=dict(pooled=grouped(rows),days=days,unclassified_reversals=excluded,
                 trigger_clock={"reversal_types":"A warning to A ignition",
                                "breakouts":"first of three closed bars through the frozen range to the full scan"})
    (args.output/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")


if __name__=="__main__":
    main()
