import asyncio
import unittest
from unittest.mock import patch

import index
from api import index as legacy


class PreviewIsolation(unittest.TestCase):
    def setUp(self):
        index.storage.cache_clear()
        self.addCleanup(index.storage.cache_clear)

    def test_both_telegram_paths_block_in_preview(self):
        with patch.dict("os.environ", {"VERCEL_ENV": "preview",
                                        "TELEGRAM_BOT_TOKEN": "fixture",
                                        "TELEGRAM_CHAT_ID": "fixture"}, clear=True):
            with patch("requests.post") as send:
                with self.assertRaisesRegex(RuntimeError, "disabled in Preview"):
                    index.send_telegram("SPY MC")
                self.assertEqual(asyncio.run(legacy.webhook(None)),
                                 {"status": "preview_delivery_disabled"})
                send.assert_not_called()

    def test_preview_requires_an_explicit_isolated_database(self):
        production_url = "postgresql://fixture/production"
        with patch.dict("os.environ", {"VERCEL_ENV": "preview", "VERCEL": "1",
                                        "SCANNER_DATABASE_URL": production_url}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "Isolated"):
                index.storage()
            with patch.dict("os.environ", {"SCANNER_PREVIEW_DATABASE_URL": production_url}):
                with self.assertRaisesRegex(RuntimeError, "Isolated"):
                    index.storage()
            preview_url = "postgresql://fixture/preview"
            with patch.dict("os.environ", {"SCANNER_PREVIEW_DATABASE_URL": preview_url}):
                self.assertEqual(index.storage().url, preview_url)
            index.storage.cache_clear()
            with patch.dict("os.environ", {"VERCEL_ENV": "production"}):
                self.assertEqual(index.storage().url, production_url)
