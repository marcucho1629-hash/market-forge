"""Completed-bar technical momentum and reversal research."""
import hmac
import json
import os
from collections import Counter
from datetime import timedelta

from fastapi import HTTPException, Request

from .calendar import current_session
from .catalyst_watch import evidence_for
from .early_underlyings import tracked_symbols
from .free_iex import DENVER, utc
from .intraday_v3 import clamp, evaluate, gather
from .preopen.core import config, stamp, validate

PREFIX = "technical-shadow:"
MIN_SCORE = 70
MINUTE = timedelta(minutes=1)
SIDES = {1: "BULLISH", -1: "BEARISH"}


def assess(ticker, one, five, opened, cutoff, structure=None):
    context = structure if structure is not None else evaluate(
        ticker, five, max(opened, cutoff - 75 * MINUTE), cutoff)
    row = dict(ticker=ticker, direction=None, score=None, chase=None, eligible=False,
               cutoff=cutoff.isoformat(), structure=context.get("reason"))
    try:
        minute = validate(one, 1, max(opened, cutoff - 9 * MINUTE), cutoff)
    except (KeyError, TypeError, ValueError):
        return row | dict(reason="invalid_1m")
    if [stamp(b["t"]) for b in minute] != [cutoff - i * MINUTE for i in range(9, 0, -1)]:
        return row | dict(reason="missing_completed_1m")
    prior, recent = minute[:6], minute[6:]
    price = recent[-1]["c"]
    start = prior[-1]["c"]
    baseline = sum(b["c"] for b in prior) / len(prior)
    atr = sum(max(b["h"] - b["l"], abs(b["h"] - p["c"]), abs(b["l"] - p["c"]))
              for p, b in zip(minute[:5], prior[1:])) / 5
    if atr <= 0 or price < 5:
        return row | dict(reason="invalid_atr_or_price")

    move = price - start
    sign = 1 if move > 0 else -1
    range_high = max(b["h"] for b in recent)
    range_low = min(b["l"] for b in recent)
    position = (price - range_low) / (range_high - range_low) if range_high > range_low else .5
    path = sum(abs(b["c"] - p["c"]) for p, b in zip(minute[5:], recent))
    impulse = abs(move) / atr
    efficiency = abs(move) / path if path else 0
    volume_ratio = 2 * sum(b["v"] for b in recent) / sum(b["v"] for b in prior)
    extension = sign * (price - baseline) / atr
    score = round(30 * clamp(impulse / 1.5) + 25 * efficiency
                  + 20 * clamp(sign * (position - .5) * 2)
                  + 15 * clamp(volume_ratio / 1.5)
                  + 10 * clamp(extension / 1.5), 1)
    chase = "HIGH" if impulse > 3 or extension > 3.5 else (
        "MED" if impulse > 2.4 or extension > 2.75 else "LOW")
    row.update(direction=SIDES[sign] if move else None, score=score, chase=chase,
               price=price, baseline=round(baseline, 4), atr=round(atr, 4),
               previous_direction=context.get("direction"))
    if context.get("choppy"):
        reason = "choppy_chart"
    elif context["quality"] != "READY":
        reason = "five_min_" + context["reason"]
    elif chase != "LOW":
        reason = "chase_" + chase.lower()
    elif score < MIN_SCORE or not move:
        reason = "score_below_minimum"
    else:
        reason = "qualified"
    return row | dict(eligible=reason == "qualified", reason=reason)


def reversal(row, previous):
    """Track a trend, its invalidation, and independent opposite momentum."""
    state = dict(previous)
    side = state.get("side")
    direction = row["direction"]
    cutoff = stamp(row["cutoff"])
    if not side:
        original = row.get("previous_direction")
        if original in SIDES.values() and row.get("structure") != "choppy_chart":
            state["side"] = original
        return state, None

    opposite = next(value for value in SIDES.values() if value != side)
    sign = 1 if side == "BULLISH" else -1
    if row.get("price") is None:
        return state, None
    invalidated = sign * (row["price"] - row["baseline"]) < -.25 * row["atr"]
    opposing_momentum = direction == opposite and row["eligible"]
    warning = state.get("warning")
    if warning and cutoff - stamp(warning) > 12 * MINUTE:
        state.pop("warning")
        state.pop("flip", None)
        warning = None

    if not invalidated:
        state.pop("warning", None)
        state.pop("flip", None)
        return state, None

    if not warning:
        state["warning"] = row["cutoff"]
        phase = "EARLY_WARNING"
    elif not state.get("flip") and direction == opposite:
        state["flip"] = row["cutoff"]
        phase = "FLIP_DETECTION"
    elif state.get("flip") and opposing_momentum:
        phase = "MOMENTUM_IGNITION"
        state = {"side": opposite}
    else:
        return state, None
    return state, dict(row, phase=phase, original=side, target=opposite,
                       original_invalidated=invalidated, opposing_momentum=opposing_momentum)


def scan(symbols, minutes, fives, opened, cutoff, previous, *, structures=None):
    states = dict(previous)
    rows, events = [], []
    for ticker in symbols:
        row = assess(ticker, minutes.get(ticker, []), fives.get(ticker, []), opened, cutoff,
                     structures.get(ticker) if structures else None)
        state, event = reversal(row, states.get(ticker, {}))
        states[ticker] = state
        rows.append(row)
        if event:
            events.append(event)
    return states, rows, events


def worker(store, now):
    session, active = current_session(now)
    if not active and not (session["is_open"] and
                           stamp(session["close"]) <= now < stamp(session["close"]) + MINUTE):
        return {"status": "outside_regular_session"}
    opened = stamp(session["open"])
    cutoff = now.replace(second=0, microsecond=0)
    elapsed = int((cutoff - opened) / MINUTE)
    if elapsed < 9:
        return {"status": "waiting_for_completed_bars"}
    prefix = PREFIX + session["date"]
    with store.transaction() as tx:
        previous = tx.get(prefix + ":state", {})
    if previous.get("cutoff", "") >= cutoff.isoformat():
        return {"status": "already_scanned"}
    full = elapsed % 3 == 0
    state = previous.get("tickers", {})
    local = cutoff.astimezone(DENVER)
    focused = local.hour >= 10
    # Before 10 MT the three-minute sweep still covers the entire universe.
    universe = tracked_symbols(config()["symbols"])
    symbols = universe if full else [
        s for s in universe if focused and (saved := state.get(s, {})).get("warning")
        and timedelta(0) < cutoff - stamp(saved["warning"]) <= 12 * MINUTE]
    if not symbols:
        return {"status": "no_focused_candidates"}
    try:
        minutes = gather_minutes(symbols, cutoff)
        fives = gather(symbols, max(opened, cutoff - 75 * MINUTE), cutoff)
    except Exception as exc:
        return {"status": "provider_error", "error_type": type(exc).__name__}
    with store.transaction() as tx:
        latest = tx.get(prefix + ":state", {})
        if latest.get("cutoff", "") >= cutoff.isoformat():
            return {"status": "already_scanned"}
        states, rows, events = scan(symbols, minutes, fives, opened, cutoff,
                                    latest.get("tickers", {}))
        for row in rows:
            if row["eligible"]:
                side = "LONG" if row["direction"] == "BULLISH" else "SHORT"
                catalyst = evidence_for(tx, row["ticker"], side, cutoff)
                row["catalyst_status"] = "VERIFIED" if catalyst else "NOT_VERIFIED"
                row["catalyst_score"] = catalyst["score"] if catalyst else None
        for event in events:
            if event["phase"] == "MOMENTUM_IGNITION":
                side = "LONG" if event["direction"] == "BULLISH" else "SHORT"
                catalyst = evidence_for(tx, event["ticker"], side, cutoff)
                event["catalyst_status"] = "VERIFIED" if catalyst else "NOT_VERIFIED"
        rows.sort(key=lambda row: (not row["eligible"], -(row.get("catalyst_score") or 0),
                                  -(row["score"] or 0), row["ticker"]))
        summary = dict(status="captured", cutoff=cutoff.isoformat(), full=full,
                       covered=len(rows), eligible=sum(r["eligible"] for r in rows),
                       reasons=dict(Counter(r["reason"] for r in rows)),
                       phases=dict(Counter(e["phase"] for e in events)), orders=0)
        tx.put(prefix + ":state", dict(cutoff=cutoff.isoformat(), tickers=states))
        tx.event(prefix + ":" + cutoff.isoformat(), prefix, dict(summary, rows=rows, events=events))
    return summary


def gather_minutes(symbols, cutoff):
    from .day_v32_shadow import load_1m

    return load_1m(symbols, cutoff - 9 * MINUTE, cutoff)


def install(app, storage):
    @app.get("/scanner/technical-shadow/worker")
    def cron(request: Request):
        secret = os.getenv("CRON_SECRET", "")
        if not secret or not hmac.compare_digest(request.headers.get("authorization", ""), "Bearer " + secret):
            raise HTTPException(401, "Unauthorized")
        result = worker(storage(), utc())
        print("TECHNICAL_SHADOW " + json.dumps(result, sort_keys=True), flush=True)
        return result
