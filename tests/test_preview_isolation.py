import unittest
from unittest.mock import patch

import index
from api import index as legacy
from fastapi.testclient import TestClient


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
                self.assertEqual(TestClient(legacy.app).post("/webhook").status_code, 410)
                send.assert_not_called()

    def test_alpaca_diagnostic_checks_all_benchmarks_and_map_readiness(self):
        import json
        from unittest.mock import Mock
        from scanner.early_underlyings import SYMBOLS

        sector_etfs="XLB XLC XLE XLF XLI XLK XLP XLRE XLU XLV XLY".split()
        symbols=set(sector_etfs)|{"SPY","QQQ"}
        mapping=dict(zip((s for s in SYMBOLS if s not in symbols),sector_etfs))
        def respond(url, params, **kwargs):
            if url.endswith("/calendar"):
                return Mock(status_code=200, **{"json.return_value":[{}]})
            self.assertEqual(set(params["symbols"].split(",")),symbols)
            return Mock(status_code=200, **{"json.return_value":{"bars":{s:[{}] for s in symbols}}})
        with patch.dict("os.environ",{"VERCEL_ENV":"preview","APCA_API_KEY_ID":"fixture",
                                     "APCA_API_SECRET_KEY":"fixture",
                                     "SCANNER_SECTOR_MAP":json.dumps(mapping)},clear=True), \
                patch("index.requests.get",side_effect=respond):
            result=index.diagnose_preview_alpaca()
        self.assertEqual(result["universe"],{"symbols":154,"spy_qqq_eligible":True,"sector_etfs_excluded":True})
        self.assertEqual(result["sector_map"],{"valid":True,"covered":sorted(sector_etfs),"missing":[]})
        for feed in ("sip","iex"):
            self.assertEqual(result["requests"][feed]["benchmark_records"],dict.fromkeys(symbols,1))

    def test_preview_requires_an_explicit_isolated_database(self):
        production_url = "postgresql://fixture/production"
        with patch.dict("os.environ", {"VERCEL_ENV": "preview", "VERCEL": "1",
                                        "SCANNER_DATABASE_URL": production_url}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "Isolated"):
                index.storage()
            with patch.dict("os.environ", {"SCANNER_PREVIEW_DATABASE_URL": production_url}):
                with self.assertRaisesRegex(RuntimeError, "Isolated"):
                    index.storage()
            preview_url = "postgresql://fixture:fake@ep-rapid-wildflower-aux8c0eq.region.aws.neon.tech/db"
            with patch.dict("os.environ", {"SCANNER_PREVIEW_DATABASE_URL": preview_url}):
                self.assertEqual(index.storage().url, preview_url)
            index.storage.cache_clear()
            with patch.dict("os.environ", {"VERCEL_ENV": "production"}):
                self.assertEqual(index.storage().url, production_url)
