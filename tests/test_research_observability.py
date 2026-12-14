from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import requests

from diagnostics import cloud_research_dispatcher as dispatcher
from scanner import research_briefing as briefing
from scanner.research_receipts import record
from scanner.store import Store

NOW = datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)


class ReceiptTests(unittest.TestCase):
    def test_immutable_durable_payload_for_each_stage(self):
        with tempfile.TemporaryDirectory() as root:
            database = str(Path(root) / "receipts.sqlite")
            stages = ("momentum_0733", "opening_watch", "confirmed_flip", "weakness", "swing_preclose")
            with patch.dict("os.environ", VERCEL_ENV="preview"), Store(database).transaction() as tx:
                for stage in stages:
                    record(tx, stage, "2026-12-15", NOW, NOW, [{
                        "ticker": "SPY", "side": "BULLISH", "price": 123, "score": 80,
                        "chase": "LOW", "choppy": False, "decision": "selected",
                        "raw_payload": "omit-this", "plan": {"target_1": 125},
                    }], rejections={"quality": 2}, quota={"remaining": 3})
                    record(tx, stage, "2026-12-15", NOW, NOW, [])
            with patch.dict("os.environ", VERCEL_ENV="production"), Store(database).transaction() as tx:
                record(tx, "other", "2026-12-15", NOW, NOW, [])
                rows = tx.events("preview-decisions:2026-12-15")
            self.assertEqual({r["stage"] for r in rows}, set(stages))
            for row in rows:
                self.assertEqual(row["bar_cutoff"], NOW.isoformat())
                self.assertEqual(row["quota"]["remaining"], 3)
                self.assertEqual(row["destination_policy"]["subscriber"], "preview_disabled")
                self.assertEqual(row["candidates"][0]["price"], 123)
                self.assertNotIn("omit-this", json.dumps(row))


class BriefingTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.connection.transaction.return_value = nullcontext()
        self.store = MagicMock()
        self.store.connection_parameters = {"dbname": briefing.DATABASE, "user": briefing.ROLE}
        self.store.connect.return_value = nullcontext(self.connection)
        app = FastAPI()
        self.storage = MagicMock(return_value=self.store)
        briefing.install(app, self.storage)
        self.client = TestClient(app)
        self.headers = {"Authorization": "Bearer fixture"}
        self.enterContext(patch.dict("os.environ", VERCEL_ENV="preview", RESEARCH_BRIEFING_SECRET="fixture"))

    def test_auth_and_production_rejection_do_not_connect(self):
        self.assertEqual(self.client.get("/research/v1/runtime").status_code, 401)
        with patch.dict("os.environ", VERCEL_ENV="production"):
            self.assertEqual(self.client.get("/research/v1/runtime", headers=self.headers).status_code, 404)
        self.storage.assert_not_called()

    def test_destination_statuses_and_read_only_sql(self):
        identity = MagicMock()
        identity.fetchone.return_value = (briefing.DATABASE, briefing.ROLE, False)
        query = MagicMock()
        query.fetchall.return_value = [("research:decision", json.dumps({
            "stage": "swing_preclose", "candidates": [{"ticker": "SPY", "plan": {"target_1": 100}}],
            "destination_policy": {"private": "preview_disabled"}, "payload": "must-not-escape",
        }), "uncertain_or_failed", json.dumps({
            "private": {"status": "preview_disabled", "message": "must-not-escape"},
        }))]
        self.connection.execute.side_effect = [None, identity, query]
        response = self.client.get("/research/v1/swing?day=2026-12-15", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        result = response.json()["records"][0]
        self.assertEqual(result["destinations"]["private"]["receipt_status"], "preview_disabled")
        self.assertIsNone(result["destinations"]["subscriber"]["receipt_status"])
        self.assertEqual(result["candidates"][0]["plan"]["target_1"], 100)
        self.assertNotIn("must-not-escape", response.text)
        self.assertEqual(self.connection.execute.call_args_list[0].args[0], "SET TRANSACTION READ ONLY")

    def test_old_database_access_fails_closed(self):
        self.connection.execute.return_value.fetchone.return_value = (
            briefing.DATABASE, briefing.ROLE, True)
        self.assertEqual(self.client.get("/research/v1/runtime", headers=self.headers).status_code, 503)
        self.assertEqual(self.connection.execute.call_count, 2)


class DispatcherTests(unittest.TestCase):
    def test_durable_claim_timeout_and_no_backfill(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "dispatch.sqlite"
            journal = dispatcher.Journal(path)
            journal.beat("session", NOW)
            client = MagicMock()
            job = (NOW, dispatcher.INTRADAY)
            close = NOW + timedelta(hours=1)
            client.dispatch.side_effect = requests.Timeout
            self.assertEqual(dispatcher.observe(job, NOW, close, journal, client, "session", lambda: NOW),
                             "ambiguous_timeout")
            self.assertEqual(dispatcher.observe(job, NOW, close, dispatcher.Journal(path), client,
                                                "session", lambda: NOW), "duplicate")
            client.dispatch.assert_called_once()
            missed = (NOW - timedelta(minutes=1), dispatcher.SWING)
            self.assertEqual(dispatcher.observe(missed, NOW, close, journal, client, "session", lambda: NOW),
                             "missed")

    def test_production_pin_and_wrong_runtime_rejected(self):
        with self.assertRaises(ValueError):
            dispatcher.Preview("https://market-forge-olive.vercel.app", "dpl_example", "a"*40, "a", "b")
        pinned = dispatcher.Preview("https://market-forge-example-market-forge-ai.vercel.app",
                                    "dpl_example", "a"*40, "a", "b")
        with patch.object(pinned, "get", return_value=(None, {"status": "ready", "deployment": "dpl_other"})):
            with self.assertRaisesRegex(ValueError, "runtime_preflight_failed"):
                pinned.check()
