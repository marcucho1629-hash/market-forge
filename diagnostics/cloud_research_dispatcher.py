"""Standalone one-session Preview dispatcher. Default mode prints a plan only."""
import argparse
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

import requests

from scanner.calendar import schedule
from scanner.research_briefing import DATABASE, ROLE, PREVIEW_ENDPOINT

ORIGIN = re.compile(r"https://market-forge-[a-z0-9]+-market-forge-ai\.vercel\.app")
INTRADAY = "/scanner/intraday-v3/worker"
DIRECTION = "/scanner/v21/monitor-worker"
WEAKNESS_SHADOW = "/scanner/v22/weakness-3m-shadow/worker"
SWING = "/scanner/swing-preclose/worker"
EARLY = "/scanner/early-schedule-shadow/worker"
STATUS = re.compile(r"[a-z0-9_]{1,64}")
ALERT_STAGES = (3, 5, 10, 15)


def agenda(session, *, paired_weakness=False):
    opened = datetime.fromisoformat(session["open"])
    closed = datetime.fromisoformat(session["close"])
    jobs = [(opened+timedelta(minutes=m, seconds=12), EARLY) for m in ALERT_STAGES]
    jobs += [(opened+timedelta(minutes=m, seconds=16), INTRADAY)
             for m in range(7, int((closed-opened).total_seconds()/60), 5)]
    jobs += [(opened+timedelta(minutes=m, seconds=16), DIRECTION)
             for m in range(34, int((closed-opened).total_seconds()/60), 5)]
    if paired_weakness:
        jobs += [(opened+timedelta(minutes=m, seconds=20), WEAKNESS_SHADOW)
                 for m in range(30, int((closed-opened).total_seconds()/60), 15)]
    jobs.append((closed-timedelta(minutes=5)+timedelta(seconds=12), SWING))
    return sorted(jobs), closed


class Journal:
    def __init__(self, path):
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.path = path
        with self.connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS claims(id TEXT PRIMARY KEY, state TEXT, receipt TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS heartbeat_history("
                       "id TEXT, observed TEXT, PRIMARY KEY(id, observed))")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def claim(self, key):
        with self.connection() as db:
            return db.execute("INSERT OR IGNORE INTO claims VALUES (?, 'claimed', NULL)", (key,)).rowcount == 1

    def finish(self, key, state, receipt):
        with self.connection() as db:
            db.execute("UPDATE claims SET state=?, receipt=? WHERE id=? AND state='claimed'",
                       (state, json.dumps(receipt), key))

    def beat(self, run, now):
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO heartbeat_history VALUES (?, ?)", (run, now.isoformat()))

    def report(self, run):
        with self.connection() as db:
            slots = db.execute("SELECT id,state,receipt FROM claims WHERE id=? OR id LIKE ? ORDER BY id",
                               (run, run + "|%")).fetchall()
            beats = db.execute("SELECT observed FROM heartbeat_history WHERE id=? ORDER BY observed",
                               (run,)).fetchall()
        times = [datetime.fromisoformat(row[0]) for row in beats]
        return {"slots": [{"id": key, "state": state, "receipt": json.loads(raw) if raw else None}
                          for key, state, raw in slots],
                "heartbeats": len(times),
                "heartbeat_gaps_seconds": [(b-a).total_seconds() for a,b in zip(times,times[1:])
                                           if (b-a).total_seconds() > 30]}


class Preview:
    def __init__(self, origin, deployment, revision, briefing, worker, protection=None):
        if not ORIGIN.fullmatch(origin) or not re.fullmatch(r"dpl_[A-Za-z0-9]+", deployment):
            raise ValueError("preview_pin_invalid")
        if not re.fullmatch(r"[0-9a-f]{40}", revision) or not briefing or not worker:
            raise ValueError("preview_configuration_invalid")
        self.origin, self.deployment, self.revision = origin, deployment, revision
        self.briefing, self.worker, self.protection = briefing, worker, protection
        self.http = requests.Session()
        self.http.trust_env = False

    def get(self, path, bearer):
        headers = {"Authorization": "Bearer " + bearer}
        if self.protection:
            headers["x-vercel-protection-bypass"] = self.protection
        res = self.http.get(self.origin+path, headers=headers, allow_redirects=False, timeout=(3, 10))
        res.raise_for_status()
        if res.status_code != 200:
            raise ValueError("unexpected_http_response")
        return res, res.json()

    def check(self):
        _, record = self.get("/research/v1/runtime", self.briefing)
        required = {"status": "ready", "endpoint_id": PREVIEW_ENDPOINT,
                    "database": DATABASE, "role": ROLE, "old_database_connect": False,
                    "read_only": True, "bigdata_paid_enabled": False,
                    "deployment": self.deployment, "revision": self.revision}
        if any(record.get(key) != val for key, val in required.items()):
            raise ValueError("runtime_preflight_failed")

    def dispatch(self, path):
        if path not in {INTRADAY, DIRECTION, SWING, EARLY, WEAKNESS_SHADOW}:
            raise ValueError("route_not_allowed")
        response, record = self.get(path, self.worker)
        status = record.get("status")
        if not isinstance(status, str) or not STATUS.fullmatch(status):
            raise ValueError("worker_status_unverified")
        for part in (record, record.get("extra_momentum") or {}):
            for key in ("delivery", "delivery_states", "early_delivery", "live_delivery"):
                if any(item == "sent" or isinstance(item, dict) and item.get("status") == "sent"
                       for item in part.get(key, [])):
                    raise ValueError("unexpected_delivery")
            if any(part.get(key) for key in ("orders", "bigdata_calls", "bigdata_api_calls", "telegram_sent")):
                raise ValueError("unexpected_side_effect")
        request_id = response.headers.get("x-vercel-id", "")
        return {"status": status, "http": 200,
                "request_id": request_id if re.fullmatch(r"[A-Za-z0-9:_-]{1,140}", request_id) else None}


def observe(job, now, closed, journal, client, run, clock):
    when, path = job
    claim = f"{run}|{when.isoformat()}|{path}"
    if not journal.claim(claim):
        return "duplicate"
    receipt = {"scheduled_at": when.isoformat(), "observed_at": now.isoformat(), "route": path}
    state = "missed"
    if when <= now <= when+timedelta(seconds=40) and now < closed:
        try:
            client.check()
            if clock() <= when+timedelta(seconds=40) and clock() < closed:
                receipt.update(client.dispatch(path))
                state = "observed"
        except requests.Timeout:
            state = "ambiguous_timeout"
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            state = "failed_closed"
    journal.finish(claim, state, receipt)
    return state


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("--origin")
    parser.add_argument("--deployment")
    parser.add_argument("--revision")
    parser.add_argument("--journal", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--activate", action="store_true")
    mode.add_argument("--report", action="store_true")
    parser.add_argument("--paired-weakness", action="store_true",
                        help="Add Weakness every 15 minutes from open +30m20s (178 total on a full day).")
    args = parser.parse_args(argv)
    if args.report:
        if not all((args.deployment, args.revision, args.journal)) or not args.journal.is_file():
            parser.error("Report requires deployment, revision, and an existing journal.")
        run = f"{args.deployment}|{args.revision}|{args.day}"
        print(json.dumps(Journal(args.journal).report(run), indent=2))
        return 0
    session = schedule(args.day.isoformat())
    if not session.get("is_open"):
        print("No exchange session.")
        return 0
    jobs, closed = agenda(session, paired_weakness=args.paired_weakness)
    if not args.activate:
        print(json.dumps([{"at": at.isoformat(), "path": path} for at, path in jobs], indent=2))
        return 0
    if not all((args.origin, args.deployment, args.revision, args.journal)):
        parser.error("Activation requires origin, deployment, revision, and private journal path.")
    client = Preview(args.origin, args.deployment, args.revision,
                     os.getenv("RESEARCH_BRIEFING_SECRET"), os.getenv("RESEARCH_PREVIEW_CRON_SECRET"),
                     os.getenv("RESEARCH_EXISTING_VERCEL_BYPASS"))
    journal = Journal(args.journal)
    run = f"{args.deployment}|{args.revision}|{args.day}"
    if not journal.claim(run):
        print("Session already claimed.")
        return 1
    clock = lambda: datetime.now(timezone.utc)
    for job in jobs:
        now = clock()
        while now < job[0]:
            journal.beat(run, now)
            time.sleep(min(10, (job[0]-now).total_seconds()))
            now = clock()
        journal.beat(run, now)
        state = observe(job, now, closed, journal, client, run, clock)
        if state in {"ambiguous_timeout", "failed_closed"}:
            journal.finish(run, state, {})
            return 1
    journal.finish(run, "closed", {})
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error):
        print("Dispatcher configuration or local journal unavailable.", file=sys.stderr)
        sys.exit(1)
