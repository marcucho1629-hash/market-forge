import unittest
from unittest.mock import call, patch

import psycopg
from fastapi.testclient import TestClient

import index


PATH = "/scanner/diagnostics/preview-runtime"
AUTH = {"Authorization": "Bearer test-cron"}
PREVIEW = "ep-rapid-wildflower-aux8c0eq"
PRODUCTION = "ep-restless-fire-au3mkm70"


def binding(host=PREVIEW, query="sslmode=require"):
    return f"postgresql://test_user:test_password@{host}.us-east-2.aws.neon.tech/test_db?{query}"


class PreviewRuntimeTests(unittest.TestCase):
    def setUp(self):
        index.storage.cache_clear()
        self.addCleanup(index.storage.cache_clear)
        env = patch.dict("os.environ", {
            "VERCEL_ENV": "preview",
            "CRON_SECRET": "test-cron",
            "SCANNER_PREVIEW_DATABASE_URL": binding(),
            "PREOPEN_MARKET_DATA_FEED": "sip",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        connect = patch("psycopg.connect")
        self.connect = connect.start()
        self.addCleanup(connect.stop)
        self.client = TestClient(index.app)

    def test_authentication_rejects_missing_and_wrong_bearer(self):
        for headers in ({}, {"Authorization": "Bearer incorrect"}):
            self.assertEqual(self.client.get(PATH, headers=headers).status_code, 401)
        self.connect.assert_not_called()

    def test_preview_only(self):
        with patch.dict("os.environ", VERCEL_ENV="production"):
            self.assertEqual(self.client.get(PATH, headers=AUTH).status_code, 404)
        self.connect.assert_not_called()

    def test_rejects_production_and_unexpected_endpoints_before_connecting(self):
        for host in (PRODUCTION, "ep-unexpected-123"):
            with self.subTest(host=host), patch.dict("os.environ", SCANNER_PREVIEW_DATABASE_URL=binding(host)):
                index.storage.cache_clear()
                response = self.client.get(PATH, headers=AUTH)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()["isolation"], "fail")
        self.connect.assert_not_called()

    def test_rejects_ambiguous_dsn_and_ambient_routing(self):
        urls = (
            binding(query="hostaddr=192.0.2.1"),
            binding(query="service=other-cluster"),
            binding(query="options=endpoint%3Dother-cluster"),
            f"postgresql://test_user:test_password@{PREVIEW}.aws.neon.tech,{PRODUCTION}.aws.neon.tech/test_db",
            f"postgresql://test_user:test_password@{PREVIEW}.neon.tech.example.com/test_db",
        )
        for url in urls:
            with patch.dict("os.environ", SCANNER_PREVIEW_DATABASE_URL=url):
                index.storage.cache_clear()
                self.assertEqual(self.client.get(PATH, headers=AUTH).status_code, 409)
        with patch.dict("os.environ", SCANNER_PREVIEW_DATABASE_URL=binding(), PGSERVICE="other-cluster"):
            index.storage.cache_clear()
            self.assertEqual(self.client.get(PATH, headers=AUTH).status_code, 409)
        self.connect.assert_not_called()

    def test_tls_and_read_only_probe_using_exact_scanner_binding(self):
        conn = self.connect.return_value.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = (1,)
        with patch.dict("os.environ", SCANNER_PREVIEW_DATABASE_URL=binding(PREVIEW + "-pooler")):
            response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json(), {
            "endpoint_id": PREVIEW, "isolation": "pass", "connectivity": "read_only_ok",
            "preopen_feed": "sip",
        })
        params = self.connect.call_args.kwargs
        self.assertEqual(params["sslmode"], "verify-full")
        self.assertEqual(params["sslrootcert"], "system")
        self.assertEqual(params["gssencmode"], "disable")
        self.assertEqual(params["host"], PREVIEW + "-pooler.us-east-2.aws.neon.tech")
        self.assertEqual(conn.mock_calls, [
            call.transaction(),
            call.transaction().__enter__(),
            call.execute("SET TRANSACTION READ ONLY"),
            call.execute("SELECT 1"),
            call.execute().fetchone(),
            call.transaction().__exit__(None, None, None),
        ])

    def test_connect_failure_and_invalid_feed_are_sanitized(self):
        self.connect.side_effect = psycopg.OperationalError("raw driver details and password")
        with patch.dict("os.environ", PREOPEN_MARKET_DATA_FEED="secret-like-value"):
            response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {
            "endpoint_id": PREVIEW, "isolation": "fail", "connectivity": "failed",
            "preopen_feed": "invalid",
        })
