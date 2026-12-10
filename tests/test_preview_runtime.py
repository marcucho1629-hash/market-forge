import os
import ssl
import unittest
from unittest.mock import MagicMock, call, patch

from fastapi.testclient import TestClient

import index
from scanner.preview_runtime import PREVIEW_ENDPOINT

PATH = "/scanner/diagnostics/preview-runtime"
PREVIEW_URL = f"postgresql://fixture:fake@{PREVIEW_ENDPOINT}-pooler.region.aws.neon.tech/db?sslmode=require"
AUTH = {"Authorization": "Bearer fixture"}


class PreviewRuntime(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "VERCEL_ENV": "preview", "CRON_SECRET": "fixture",
            "SCANNER_PREVIEW_DATABASE_URL": PREVIEW_URL,
        }))
        index.storage.cache_clear()
        self.addCleanup(index.storage.cache_clear)
        self.client = TestClient(index.app)
        self.connect = self.enterContext(patch("psycopg.connect"))

    def test_authentication_and_production_rejection(self):
        self.assertEqual(self.client.get(PATH).status_code, 401)
        with patch.dict(os.environ, VERCEL_ENV="production"):
            self.assertEqual(self.client.get(PATH, headers=AUTH).status_code, 404)
        self.connect.assert_not_called()

    def test_diagnostic_uses_scanner_tls_without_schema_setup(self):
        conn = self.connect.return_value.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = (1,)
        response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "endpoint_id": PREVIEW_ENDPOINT, "isolation": "pass",
            "connectivity": "read_only_ok",
        })
        self.assertEqual(conn.execute.call_args_list, [
            call("SET TRANSACTION READ ONLY"), call("SELECT 1"),
        ])
        conn.transaction.assert_called_once_with()
        params = self.connect.call_args.kwargs.copy()
        self.assertTrue(params.pop("autocommit"))
        self.assertEqual(params["sslmode"], "verify-full")
        self.assertEqual(params["sslsni"], "1")
        self.assertEqual(params["connect_timeout"], 5)
        import certifi
        self.assertEqual(params["sslrootcert"], certifi.where())
        self.connect.reset_mock()
        self.connect.return_value = MagicMock()
        with index.storage().transaction():
            pass
        self.connect.assert_called_once_with(**params)

    def test_bad_routing_fails_before_connecting(self):
        for url in (PREVIEW_URL.replace(PREVIEW_ENDPOINT, "ep-restless-fire-au3mkm70"),
                    PREVIEW_URL + "&hostaddr=127.0.0.1"):
            with self.subTest(url=url), patch.dict(os.environ, SCANNER_PREVIEW_DATABASE_URL=url):
                self.assertEqual(self.client.get(PATH, headers=AUTH).status_code, 409)
        self.connect.assert_not_called()

    def test_missing_ca_fails_closed(self):
        with patch("certifi.where", side_effect=OSError("private path")):
            response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["failure_category"], "CA_BUNDLE_UNAVAILABLE")
        self.assertNotIn("private path", response.text)
        self.connect.assert_not_called()

    def test_certificate_rejection_is_sanitized(self):
        self.connect.side_effect = ssl.SSLCertVerificationError("hostname mismatch")
        response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["failure_category"], "CERTIFICATE_VERIFICATION")
        self.assertNotIn("hostname mismatch", response.text)
