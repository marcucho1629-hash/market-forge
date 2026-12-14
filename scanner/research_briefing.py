"""Preview-only authenticated reads from the isolated research database."""
import hmac
import json
import os
from datetime import date

import psycopg
from fastapi import HTTPException, Query, Request, Response

from .early_underlyings import tracked_symbols
from .preopen.core import config
from .preview_runtime import PREVIEW_ENDPOINT
from .research_receipts import candidate, scalar

DATABASE = "forge_research_dec11"
ROLE = "forge_dec11_scanner"
DESTINATIONS = ("private", "subscriber")
DELIVERY_STATUSES = {
    "sent", "failed", "uncertain", "preview_disabled", "configuration_missing",
    "internal_only", "subscriber_only", "not_eligible", "filtered_top20",
    "legacy_confirmation_retired", "skipped", "pending", "attempting", "expired",
    "uncertain_or_failed",
}


def check_auth(request):
    if os.getenv("VERCEL_ENV") != "preview":
        raise HTTPException(404, "Not found")
    secret = os.getenv("RESEARCH_BRIEFING_SECRET", "")
    header = request.headers.get("authorization", "")
    if not secret or not hmac.compare_digest(header.encode(), ("Bearer " + secret).encode()):
        raise HTTPException(401, "Unauthorized")


def delivery_status(value):
    return value if isinstance(value, str) and value in DELIVERY_STATUSES else None


def counts(value):
    if not isinstance(value, dict):
        return None
    return {key: n for key, n in value.items() if scalar(key) is not None and type(n) is int and n >= 0}


def receipt(row):
    decision_id, raw, outbox, raw_delivery = row
    data = json.loads(raw)
    destinations = json.loads(raw_delivery) if raw_delivery else {}
    policy = data.get("destination_policy") or {}
    result = {key: scalar(data.get(key)) for key in (
        "observed_at", "bar_cutoff", "mode", "status", "stage", "feed", "remaining",
    )}
    result.update(decision_id=decision_id, candidates=[candidate(x) for x in data.get("candidates", [])],
                  rejections=counts(data.get("rejections")), quota=counts(data.get("quota")),
                  outbox_status=delivery_status(outbox),
                  destinations={key: {
                      "policy": delivery_status(policy.get(key)),
                      "receipt_status": delivery_status((destinations.get(key) or {}).get("status")),
                  } for key in DESTINATIONS})
    return result


def isolated_read(storage, operation):
    try:
        store = storage()
        params = store.connection_parameters or {}
        if params.get("dbname") != DATABASE or params.get("user") != ROLE:
            raise HTTPException(503, "Research binding unavailable")
        with store.connect(autocommit=True) as connection, connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            identity = connection.execute(
                "SELECT current_database(), current_user, "
                "has_database_privilege(current_user, 'neondb', 'CONNECT')"
            ).fetchone()
            if identity != (DATABASE, ROLE, False):
                raise HTTPException(503, "Research isolation unverified")
            return operation(connection)
    except (psycopg.Error, ValueError, OSError, RuntimeError):
        raise HTTPException(503, "Research data unavailable") from None


def install(app, storage):
    @app.get("/research/v1/runtime", include_in_schema=False)
    def runtime(request: Request, response: Response):
        check_auth(request)
        response.headers["Cache-Control"] = "no-store"
        return isolated_read(storage, lambda _: {
            "status": "ready", "endpoint_id": PREVIEW_ENDPOINT,
            "database": DATABASE, "role": ROLE, "old_database_connect": False,
            "read_only": True, "deployment": os.getenv("VERCEL_DEPLOYMENT_ID"),
            "revision": os.getenv("VERCEL_GIT_COMMIT_SHA"),
            "bigdata_paid_enabled": os.getenv("BIGDATA_PAID_SEARCH_ENABLED", "").lower() != "false",
        })

    @app.get("/research/v1/universe", include_in_schema=False)
    def universe(request: Request, response: Response):
        check_auth(request)
        response.headers["Cache-Control"] = "no-store"
        return {"candidates": sorted(tracked_symbols(config()["symbols"])),
                "market_benchmarks": ["SPY", "QQQ"],
                "context_only": ["XLB", "XLC", "XLE", "XLF", "XLI", "XLK",
                                 "XLP", "XLRE", "XLU", "XLV", "XLY"]}

    @app.get("/research/v1/{section}", include_in_schema=False)
    def read(request: Request, response: Response, section: str, day: date,
             limit: int = Query(20, ge=1, le=50), after: str = Query("", max_length=128)):
        check_auth(request)
        response.headers["Cache-Control"] = "no-store"
        if section not in {"market", "decisions", "performance", "swing"}:
            raise HTTPException(404, "Not found")

        def select(connection):
            if section == "performance":
                row = connection.execute(
                    "SELECT value FROM mf_kv WHERE key=%s", (f"research:verified-performance:{day}",)
                ).fetchone()
                result = json.loads(row[0]) if row else {}
                if result.get("verified") is not True or result.get("mode") not in {"live", "replay"}:
                    return {"status": "unavailable", "reason": "verified_outcomes_not_materialized"}
                cohorts = []
                for entry in result.get("cohorts", [])[:8]:
                    if entry.get("direction") not in {"BULLISH", "BEARISH"} or entry.get("minutes") not in {5, 15, 30, 60}:
                        continue
                    if type(entry.get("n")) is not int or entry["n"] < 0:
                        continue
                    cohorts.append({key: scalar(entry.get(key)) for key in (
                        "direction", "minutes", "n", "positive", "median_directional_return_pct",
                    )})
                return {"status": "observed", "mode": result["mode"], "feed": scalar(result.get("feed")),
                        "cohorts": cohorts}
            if section == "market":
                row = connection.execute(
                    "SELECT value FROM mf_kv WHERE key=%s", (f"intraday-v3:{day}:latest",)
                ).fetchone()
                if not row:
                    return {"status": "unavailable"}
                snapshot = json.loads(row[0])
                return {"status": "observed", "feed": scalar(snapshot.get("feed")),
                        "cutoff": scalar(snapshot.get("bar_cutoff")),
                        "spy_recent_change_pct": scalar(snapshot.get("spy_recent_change_pct")),
                        "ready_count": scalar(snapshot.get("ready_count"))}
            query = """
                SELECT e.id, e.payload, o.status, r.value FROM mf_events e
                LEFT JOIN mf_outbox o ON o.id = e.payload::jsonb->>'outbox_id'
                LEFT JOIN mf_kv r ON r.key = 'telegram:delivery:' || o.id
                WHERE e.session = ANY(%s) AND e.id > %s
                  AND (%s = false OR e.payload::jsonb->>'stage' = 'swing_preclose')
                ORDER BY e.id LIMIT %s
            """
            rows = connection.execute(query, (
                [f"preview-decisions:{day}", f"preview-low-decisions:{day}"],
                after, section == "swing", limit + 1,
            )).fetchall()
            return {"status": "observed" if rows else "unavailable",
                    "records": [receipt(row) for row in rows[:limit]],
                    "next_after": rows[limit-1][0] if len(rows) > limit else None}

        return {"day": day.isoformat(), **isolated_read(storage, select)}
