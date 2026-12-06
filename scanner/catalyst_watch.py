"""Distribute recently reviewed Bigdata evidence on the exchange schedule."""
import hmac
import json
import os
from datetime import timedelta

from fastapi import HTTPException, Request

from .bigdata_watchlist import collect, preview_status
from .calendar import schedule
from .early_underlyings import tracked_symbols
from .free_iex import DENVER, ET, utc
from .preopen.core import config, stamp
from .store import drain

PREFIX = "catalyst-watch:"
PAID_INTAKE_ENABLED = False
MIN_SCORE = 80
MAX_AGE = timedelta(hours=3)


def eligible_evidence(tx, ticker, direction, cutoff):
    key = f"quality-evidence:{ticker}:{direction}:catalyst"
    latest = tx.get(key)
    candidates = tx.get(key + ":pool", [latest] if latest else [])
    return [
        item for item in candidates
        if item.get("source") == "Bigdata.com"
        and item.get("score", 0) >= MIN_SCORE
        and timedelta(0) <= cutoff - stamp(item["published_at"]) <= MAX_AGE
        and stamp(item["published_at"]) <= stamp(item["first_seen_at"]) <= stamp(item["known_at"]) <= cutoff
    ]


def evidence_for(tx, ticker, direction, cutoff):
    return max(eligible_evidence(tx, ticker, direction, cutoff),
               key=lambda item: (item["score"], item["known_at"]), default=None)


def worker(store, send, now):
    session = schedule(now.astimezone(ET).date().isoformat())
    local = now.astimezone(DENVER)
    start = local.replace(hour=5, minute=30, second=0, microsecond=0)
    cutoff = local.replace(second=0, microsecond=0)
    if (not session["is_open"] or not start <= cutoff <= stamp(session["close"])
            or local.minute % 15 != 0):
        return {"status": "outside_catalyst_window"}
    key = PREFIX + cutoff.isoformat()
    core_symbols = config()["symbols"]
    symbols = tracked_symbols(core_symbols)
    with store.transaction() as tx:
        if tx.get(key) is not None:
            return {"status": "already_scanned", "asof": key[len(PREFIX):]}
    intake = (collect(store, session["date"], cutoff, now, core_symbols) if PAID_INTAKE_ENABLED
              else {"api_status": "paid_intake_disabled", "bigdata_api_calls": 0})
    with store.transaction() as tx:
        previous = tx.get(key)
        if previous is not None:
            return {"status": "already_scanned", "asof": key[len(PREFIX):]}
        candidates = []
        for ticker in symbols:
            for side in ("LONG", "SHORT"):
                candidates.extend(dict(item, ticker=ticker, direction=side)
                                  for item in eligible_evidence(tx, ticker, side, cutoff))
        candidates.sort(key=lambda item: (-item["score"], item["ticker"]))
        picks = []
        for item in candidates:
            event_key = PREFIX + "seen:" + item["event_id"]
            if tx.get(event_key) is not None:
                continue
            picks.append(item)
            tx.put(event_key, {"ticker": item["ticker"], "known_at": item["known_at"]})
        result = dict(status="reviewed_evidence_scan", asof=cutoff.isoformat(), universe=len(symbols),
                      strong=len(candidates), new=len(picks), duplicates=len(candidates)-len(picks),
                      bigdata_api_calls=0, bigdata_cost_usd=0, ingestion="reviewed_evidence")
        result.update(intake)
        if intake.get("bigdata_api_calls") and "bigdata_cost_usd" not in intake:
            result["bigdata_cost_usd"] = None
        tx.put(key, dict(result, events=[item["event_id"] for item in picks]))
        if picks and send is not None:
            for i in range(0, len(picks), 20):
                lines = [f"MARKET FORGE | BIGDATA CATALYST {local:%H:%M} MT"]
                lines.extend(f'{item["ticker"]} {item["direction"]} · {item["score"]:.0f} · '
                             + " ".join(item["rationale"].split())[:115] for item in picks[i:i+20])
                tx.enqueue(f"{key}:telegram:{i:03}", {"text": "\n".join(lines),
                           "expires_at": (now + timedelta(minutes=14)).isoformat()})
    result["delivery"] = [row["status"] for row in drain(store, send, prefix=key + ":telegram:",
                          now=now, limit=16)] if send is not None else []
    return result


def install(app, storage, send):
    def authorize(request):
        secret = os.getenv("CRON_SECRET", "")
        if not secret or not hmac.compare_digest(request.headers.get("authorization", ""), "Bearer " + secret):
            raise HTTPException(401, "Unauthorized")

    @app.get("/scanner/diagnostics/preview-bigdata")
    def diagnose(request: Request):
        authorize(request)
        if os.getenv("VERCEL_ENV") != "preview":
            raise HTTPException(404, "Not found")
        return preview_status(config()["symbols"])

    @app.get("/scanner/catalyst-watch/worker")
    def cron(request: Request):
        authorize(request)
        delivery = None if os.getenv("VERCEL_ENV") == "preview" else send
        result = worker(storage(), delivery, utc())
        print("CATALYST_WATCH " + json.dumps(result, sort_keys=True), flush=True)
        return result
