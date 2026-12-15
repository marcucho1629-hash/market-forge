"""Sanitized and immutable decision receipts for isolated Preview scans."""
import math
import os
import re

FIELDS = ("ticker", "direction", "price", "score", "chase", "choppy", "late_chase",
          "horizon", "reason", "state", "kind", "decision", "original", "quota_class")
LEVELS = ("entry_trigger", "target_1", "target_2", "invalidation",
          "target_1_move_pct", "target_1_reward_to_risk")
LABEL = re.compile(r"[A-Za-z0-9_. :/+\-]{1,64}")


def scalar(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if type(value) in (int, bool):
        return value
    return value if isinstance(value, str) and LABEL.fullmatch(value) else None


def candidate(row):
    item = {key: scalar(row.get(key)) for key in FIELDS}
    item["direction"] = scalar(row.get("direction") or row.get("side") or row.get("current"))
    intelligence = row.get("intelligence") or {}
    plan = row.get("plan") or (intelligence.get("plan") if isinstance(intelligence, dict) else None)
    if isinstance(plan, dict):
        item["plan"] = {key: scalar(plan.get(key)) for key in LEVELS}
    return item


def record(tx, stage, day, observed, cutoff, rows, *, rejections=None,
           quota=None, outbox_id=None, feed=None, mode="live"):
    if os.getenv("VERCEL_ENV") != "preview":
        return
    decision_id = f"research:{stage}:{mode}:{cutoff.isoformat()}"
    tx.event(decision_id, f"preview-decisions:{day}", {
        "schema_version": 1, "decision_id": decision_id, "stage": stage,
        "observed_at": observed.isoformat(), "bar_cutoff": cutoff.isoformat(),
        "mode": mode, "feed": feed, "candidates": [candidate(row) for row in rows],
        "rejections": rejections, "quota": quota, "outbox_id": outbox_id,
        "destination_policy": {"private": "preview_disabled", "subscriber": "preview_disabled"},
    })
