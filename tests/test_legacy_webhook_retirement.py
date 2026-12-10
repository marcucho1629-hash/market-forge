import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

import index
from api import index as alternate


class LegacyWebhookRetirement(unittest.TestCase):
    def assert_retired(self, *requests):
        with patch.object(index, "storage") as storage, \
                patch.object(index, "send_telegram") as send, \
                patch("requests.post") as outbound:
            for app in (index.app, alternate.app):
                client = TestClient(app)
                for payload in requests:
                    response = client.post("/webhook", **payload)
                    self.assertEqual(response.status_code, 410)
                    self.assertEqual(response.json(), {"detail": "Legacy webhook retired"})
            storage.assert_not_called()
            send.assert_not_called()
            outbound.assert_not_called()

    def test_unauthenticated_alerts_are_retired(self):
        self.assert_retired(*(
            {"json": {"ticker": "SPY", "action": action}}
            for action in ("MC", "SCMP", "X", "SX", "HX")
        ))

    def test_historical_and_repeated_confirmations_are_retired(self):
        payload = {"json": {
            "ticker": "SPY", "action": "MC", "confirmed": True,
            "bar_end": "2000-01-01T20:59:00Z", "event_id": "fixture",
            "secret": "fixture",
        }}
        with patch.dict("os.environ", TRADINGVIEW_WEBHOOK_SECRET="fixture"):
            self.assert_retired(payload, payload)

    def test_missing_and_malformed_bodies_are_retired(self):
        self.assert_retired({}, {"content": b"{", "headers": {
            "Content-Type": "application/json",
        }}, {"json": ["malformed"]})

    def test_active_webhook_routes_keep_authentication_and_dispatch(self):
        client = TestClient(index.app)
        paths = (
            ("/webhook/research-v136-live", "scanner.v136_live.runtime.ingest",
             "scanner.v136_live.launch_shadow.deliver_and_record", {}),
            ("/webhook/swing-bank-v1", "scanner.swing_compare.ingest_bank",
             "scanner.swing_compare.drain", {}),
            ("/webhook/scanner-v3", "scanner.engine_relay.ingest",
             "scanner.engine_relay.delivery", {}),
        )
        index.storage.cache_clear()
        self.addCleanup(index.storage.cache_clear)
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "CHART_NEWS_WEBHOOK_SECRET": "fixture",
            "TRADINGVIEW_WEBHOOK_SECRET": "fixture",
            "SCANNER_DATABASE_URL": directory + "/scanner.sqlite",
        }, clear=True), patch("requests.post") as outbound:
            for path, handler, dispatch, payload in paths:
                with self.subTest(path=path), patch(handler, return_value={"accepted": 0}) as ingest, \
                        patch(dispatch) as worker:
                    self.assertEqual(client.post(path, json=payload).status_code, 401)
                    ingest.assert_not_called()
                    worker.assert_not_called()
                    response = client.post(path, json={**payload, "secret": "fixture"})
                    self.assertEqual(response.status_code, 200, response.text)
                    ingest.assert_called_once()
                    worker.assert_called_once()
            outbound.assert_not_called()
