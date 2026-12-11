import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from scanner.bigdata_watchlist import RESERVATION_KEY, collect
from scanner.store import Store


DAY = "2026-12-01"
CUTOFF = datetime.fromisoformat(DAY+"T12:30:00+00:00")
CONFIG = {
    "BIGDATA_PAID_SEARCH_ENABLED": "true",
    "BIGDATA_API_KEY": "test-only",
    "BIGDATA_CORE_ENTITY_IDS": '{"AAA":"A1"}',
    "BIGDATA_UNIT_PRICES_CENTS": '{"premium_news_tokens":"0.01"}',
    "BIGDATA_SLOT_MAX_COST_CENTS": "5.70",
}


class BigdataBudgetTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(temp+"/usage.sqlite")
        self.enterContext(patch.dict("os.environ", CONFIG))
        self.balance = self.enterContext(patch("scanner.bigdata_watchlist.prepaid_balance", return_value=1000))
        self.post = self.enterContext(patch("scanner.bigdata_watchlist.requests.post"))

    def run_slot(self, cutoff=CUTOFF):
        return collect(self.store, DAY, cutoff, cutoff, ["AAA"])

    def test_default_disabled_never_contacts_provider(self):
        with patch.dict("os.environ", {"BIGDATA_PAID_SEARCH_ENABLED": ""}):
            self.assertEqual(self.run_slot()["api_status"], "paid_search_disabled")
        self.balance.assert_not_called()
        self.post.assert_not_called()

    def test_top_level_usage_is_metered(self):
        with patch.dict("os.environ", {"BIGDATA_UNIT_PRICES_CENTS": '{"api_query_units":"2.50"}'}):
            self.post.return_value = Mock(status_code=200)
            self.post.return_value.json.return_value = {
                "metadata": {"request_id": "request"},
                "usage": {"api_query_units": 0.2},
                "results": [],
            }
            result = self.run_slot()
        self.assertEqual(result["api_status"], "api_success")
        self.assertEqual(result["charge_cents"], "0.500")

    def test_conflicting_usage_halts_later_slots(self):
        self.post.return_value = Mock(status_code=200)
        self.post.return_value.json.return_value = {
            "metadata": {"request_id": "request", "usage": {"premium_news_tokens": 1}},
            "usage": {"premium_news_tokens": 2},
            "results": [],
        }
        self.assertEqual(self.run_slot()["api_status"], "unverified_usage")
        self.assertEqual(self.run_slot(CUTOFF + timedelta(minutes=15))["api_status"],
                         "unreconciled_prior_attempt")
        self.post.assert_called_once()

    def test_zero_price_fails_before_provider_access(self):
        with patch.dict("os.environ", {"BIGDATA_UNIT_PRICES_CENTS": '{"api_query_units":"0"}'}):
            self.assertEqual(self.run_slot()["api_status"],
                             "coverage_or_prepaid_rate_configuration_missing")
        self.balance.assert_not_called()
        self.post.assert_not_called()

    def test_insufficient_prepaid_credits_skip_search(self):
        self.balance.return_value = 5
        self.assertEqual(self.run_slot()["api_status"], "prepaid_balance_unavailable_or_low")
        self.post.assert_not_called()

    def test_daily_cap_blocks_search_before_network(self):
        with self.store.transaction() as tx:
            tx.put(RESERVATION_KEY+DAY, {"prior":{"api_status":"api_success","charge_cents":"195"}})
        self.assertEqual(self.run_slot()["api_status"], "daily_budget_reached")
        self.post.assert_not_called()

    def test_unexpected_cost_is_recorded_and_stops_later_slots(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            "metadata":{"request_id":"request","usage":{"premium_news_tokens":600}},
            "results":[],
        }
        self.post.return_value = response
        result = self.run_slot()
        self.assertEqual(result["api_status"], "cost_bound_exceeded")
        self.assertEqual(result["bigdata_cost_usd"], .06)
        self.assertEqual(self.run_slot(CUTOFF+timedelta(minutes=15))["api_status"],
                         "unreconciled_prior_attempt")
        self.post.assert_called_once()
