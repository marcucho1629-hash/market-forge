import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scanner import catalyst_watch, early_options_0530, swing_scanner_shadow
from scanner.alpaca import AlpacaProvider
from scanner.preopen.core import config
from scanner.store import Store


class Core150V2Universe(TestCase):
    def test_shared_equity_watchlist_and_separate_options_policy(self):
        equity = config()["symbols"]
        self.assertEqual(len(equity), 154)
        self.assertEqual(len(set(equity)), 154)
        self.assertTrue({"RCL", "BILI", "DUK", "NXPI", "TME"} <= set(equity))
        self.assertNotIn("ANT", equity)
        self.assertEqual(list(early_options_0530.SYMBOLS), equity)
        self.assertEqual(swing_scanner_shadow.UNIVERSE, equity)
        with patch.dict(os.environ, {
            "APCA_API_KEY_ID": "fake", "APCA_API_SECRET_KEY": "fake",
            "APCA_API_BASE_URL": "https://paper-api.alpaca.markets",
            "SCANNER_MASTER_UNIVERSE": "ANT,F",
        }):
            self.assertEqual(AlpacaProvider(http=object()).master, equity)

        policy = json.loads((Path(__file__).parents[1] / "scanner/options_eligibility.json").read_text())
        self.assertFalse(policy["trading_enabled"])
        self.assertEqual(policy["approved_symbols"], [])
        self.assertEqual(policy["min_average_daily_contracts"], 5000)
        self.assertEqual(len(set(policy["priority_validation_candidates"])), 47)
        self.assertTrue(set(policy["priority_validation_candidates"]) <= set(equity))
        self.assertEqual(policy["on_hold"], ["ANT"])

    def test_bigdata_worker_keeps_paid_intake_disabled(self):
        with TemporaryDirectory() as temp, patch.object(catalyst_watch, "collect") as collect:
            store = Store(temp + "/watch.db")
            now = datetime.fromisoformat("2026-12-04T16:30:00+00:00")
            result = catalyst_watch.worker(store, None, now)
        collect.assert_not_called()
        self.assertEqual(result["api_status"], "paid_intake_disabled")
        self.assertEqual(result["bigdata_api_calls"], 0)
        self.assertEqual(result["universe"], 154)
