import unittest
from unittest.mock import Mock, patch

import requests

from scanner.delivery_class import SignalClass
from scanner.telegram_delivery import deliver


class TelegramDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict("os.environ", {
            "TELEGRAM_BOT_TOKEN": "fixture",
            "TELEGRAM_CHAT_ID": "-1001111111111",
            "TELEGRAM_SUBSCRIBER_CHAT_ID": "-1005818462781",
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        post = patch("scanner.telegram_delivery.requests.post")
        self.post = post.start()
        self.addCleanup(post.stop)
        self.post.return_value = Mock(status_code=200, **{"json.return_value": {"ok": True}})

    def chats(self):
        return [call.kwargs["json"]["chat_id"] for call in self.post.call_args_list]

    def test_one_copy_per_destination(self):
        self.assertEqual(deliver("signal", signal_class=SignalClass.TRADINGVIEW), 200)
        self.assertEqual(self.chats(), ["-1001111111111", "-1005818462781"])

    def test_duplicate_destination_is_sent_once(self):
        with patch.dict("os.environ", TELEGRAM_SUBSCRIBER_CHAT_ID=" -1001111111111 "):
            self.assertEqual(deliver("signal", signal_class=SignalClass.TRADINGVIEW), 200)
        self.assertEqual(self.chats(), ["-1001111111111"])

    def test_private_only(self):
        self.assertEqual(deliver("diagnostic"), 200)
        self.assertEqual(self.chats(), ["-1001111111111"])

    def test_unconfigured_subscriber_keeps_private_route(self):
        with patch.dict("os.environ", TELEGRAM_SUBSCRIBER_CHAT_ID=""):
            self.assertEqual(deliver("signal", signal_class=SignalClass.TRADINGVIEW), 200)
        self.assertEqual(self.chats(), ["-1001111111111"])

    def test_invalid_subscriber_keeps_private_route(self):
        with patch.dict("os.environ", TELEGRAM_SUBSCRIBER_CHAT_ID="@unverified"):
            with self.assertLogs("market_forge", "WARNING"):
                self.assertEqual(deliver("signal", signal_class=SignalClass.TRADINGVIEW), 200)
        self.assertEqual(self.chats(), ["-1001111111111"])

    def test_subscriber_failure_does_not_trigger_private_retry(self):
        self.post.side_effect = [self.post.return_value, requests.Timeout("sensitive")]
        with self.assertLogs("market_forge", "WARNING") as logs:
            self.assertEqual(deliver("signal", signal_class=SignalClass.TRADINGVIEW), 200)
        self.assertNotIn("sensitive", str(logs.output))
        self.assertEqual(self.chats(), ["-1001111111111", "-1005818462781"])

    def test_private_failure_still_attempts_subscriber(self):
        self.post.side_effect = [Mock(status_code=403), self.post.return_value]
        with self.assertRaisesRegex(RuntimeError, "^Telegram delivery failed$"):
            deliver("signal", signal_class=SignalClass.TRADINGVIEW)
        self.assertEqual(self.chats(), ["-1001111111111", "-1005818462781"])

    def test_preview_blocks_both_destinations(self):
        with patch.dict("os.environ", VERCEL_ENV="preview"):
            with self.assertRaisesRegex(RuntimeError, "disabled in Preview"):
                deliver("signal", signal_class=SignalClass.TRADINGVIEW)
        self.post.assert_not_called()

    def test_authenticated_tradingview_signal_opts_in(self):
        import index

        with patch.dict("os.environ", TRADINGVIEW_WEBHOOK_SECRET="fixture"), \
                patch.object(index, "storage"), patch.object(index, "log_tradingview"):
            result = index.webhook({
                "ticker": "ABC", "action": "X", "price": "123", "secret": "fixture",
            })
        self.assertEqual(result["telegram_status"], 200)
        self.assertEqual(self.chats(), ["-1001111111111", "-1005818462781"])

    def test_shared_worker_sender_keeps_diagnostics_private(self):
        import index

        self.assertEqual(index.send_telegram("Swing delivery health diagnostic"), 200)
        self.assertEqual(self.chats(), ["-1001111111111"])

    def test_outbox_classes_broadcast_once_and_unclassified_messages_stay_private(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        import index
        from scanner.store import Store, drain

        with TemporaryDirectory() as directory:
            store = Store(str(Path(directory) / "outbox.db"))
            with store.transaction() as tx:
                for category in SignalClass:
                    tx.enqueue(category, {"text": "approved signal", "signal_class": category})
                tx.enqueue("shadow", {"text": "shadow report"})
                tx.enqueue("shadow", {"text": "duplicate shadow report"})
            self.assertEqual(len(drain(store, index.send_telegram, limit=20)), len(SignalClass) + 1)
            self.assertEqual(drain(store, index.send_telegram), [])
        self.assertEqual(self.chats().count("-1005818462781"), len(SignalClass))
        self.assertEqual(self.chats().count("-1001111111111"), len(SignalClass) + 1)

    def test_primary_webhook_keeps_unconfirmed_and_test_signals_private(self):
        import index

        with patch.dict("os.environ", TRADINGVIEW_WEBHOOK_SECRET="fixture"), \
                patch.object(index, "storage"), patch.object(index, "log_tradingview"):
            for extra in ({"confirmed": False}, {"test": True}, {"shadow": True}):
                index.webhook({
                    "ticker": "ABC", "action": "X", "price": "123", "secret": "fixture", **extra,
                })
        self.assertEqual(self.chats(), ["-1001111111111"] * 3)

    def test_primary_webhook_replay_does_not_repeat_either_destination(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        import index
        from scanner.store import Store

        data = {"ticker": "ABC", "action": "X", "price": "123",
                "secret": "fixture", "event_id": "test-123"}
        with TemporaryDirectory() as directory, \
                patch.dict("os.environ", TRADINGVIEW_WEBHOOK_SECRET="fixture"), \
                patch.object(index, "storage", return_value=Store(str(Path(directory) / "outbox.db"))):
            index.webhook(data)
            self.assertEqual(index.webhook(data)["status"], "duplicate_suppressed")
        self.assertEqual(self.chats(), ["-1001111111111", "-1005818462781"])

    def test_subscriber_only_outbox_does_not_repeat_private_delivery(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        import index
        from scanner.store import Store, drain

        with TemporaryDirectory() as directory:
            store = Store(str(Path(directory) / "outbox.db"))
            with store.transaction() as tx:
                tx.enqueue("confirmed", {"text": "confirmed signal",
                                         "signal_class": SignalClass.TRADINGVIEW,
                                         "subscriber_only": True})
            self.assertEqual(drain(store, index.send_telegram)[0]["status"], "sent")
            self.assertEqual(drain(store, index.send_telegram), [])
        self.assertEqual(self.chats(), ["-1005818462781"])

    def test_legacy_pending_watchlist_and_confirmation_are_not_replayed(self):
        from tempfile import TemporaryDirectory
        from scanner.store import Store, drain

        with TemporaryDirectory() as directory:
            store = Store(directory + "/audit.db")
            with store.transaction() as tx:
                tx.enqueue("preopen-watch-v1:2026-12-09:watchlist", {"text": "watch"})
                tx.enqueue("mf131:fixture:subscriber", {"text": "old", "subscriber_only": True})
            self.assertEqual([r["status"] for r in drain(store, deliver)], ["skipped", "skipped"])
            self.assertEqual(drain(store, deliver), [])
        self.post.assert_not_called()

    def test_outbox_stores_each_delivery_outcome_and_never_retries(self):
        from tempfile import TemporaryDirectory
        from scanner.store import Store, drain

        self.post.side_effect = [requests.Timeout("private"), self.post.return_value]
        with TemporaryDirectory() as directory:
            store = Store(directory + "/audit.db")
            with store.transaction() as tx:
                tx.enqueue("signal-now", {"text": "signal", "signal_class": SignalClass.CORE150})
            self.assertEqual(drain(store, deliver)[0]["status"], "uncertain_or_failed")
            self.assertEqual(drain(store, deliver), [])
            with store.transaction() as tx:
                receipts = tx.get("telegram:delivery:signal-now")
        self.assertEqual(receipts["private"]["status"], "uncertain_or_failed")
        self.assertEqual(receipts["subscriber"]["status"], "sent")
        self.assertEqual(self.chats(), ["-1001111111111", "-1005818462781"])

    def test_historical_webhook_is_not_sent_to_either_destination(self):
        import index

        with patch.dict("os.environ", TRADINGVIEW_WEBHOOK_SECRET="fixture"), \
                patch.object(index, "storage"), patch.object(index, "log_tradingview"):
            result = index.webhook({
                "ticker": "ABC", "action": "X", "price": "123", "secret": "fixture",
                "bar_end": "2000-01-01T20:59:00Z",
            })
        self.assertEqual(result["status"], "historical_suppressed")
        self.post.assert_not_called()

    def test_missing_private_binding_still_attempts_subscriber(self):
        with patch.dict("os.environ", TELEGRAM_CHAT_ID=""):
            with self.assertRaisesRegex(RuntimeError, "configuration missing") as exc:
                deliver("signal", signal_class=SignalClass.CORE150)
        self.assertEqual(exc.exception.destination_receipts["private"]["status"], "configuration_missing")
        self.assertEqual(exc.exception.destination_receipts["subscriber"]["status"], "sent")
        self.assertEqual(self.chats(), ["-1005818462781"])
