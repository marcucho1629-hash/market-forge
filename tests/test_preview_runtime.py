import errno
import socket
import ssl
import unittest
from unittest.mock import call, patch

import certifi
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
                self.assertEqual(response.json()["failure_stage"], "ENDPOINT_VALIDATION")
                self.assertEqual(response.json()["failure_category"], "UNEXPECTED_ENDPOINT")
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
        self.assertEqual(params["sslrootcert"], certifi.where())
        self.assertEqual(params["sslsni"], "1")
        self.assertEqual(params["connect_timeout"], 5)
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
        with patch.dict("os.environ", PREOPEN_MARKET_DATA_FEED="secret-like-value"), \
                self.assertLogs("scanner.preview_runtime", level="WARNING") as logs:
            response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {
            "endpoint_id": PREVIEW, "isolation": "fail", "connectivity": "failed",
            "preopen_feed": "invalid", "failure_stage": "CONNECTION_SETUP",
            "failure_category": "UNKNOWN",
        })
        self.assertEqual(logs.output, [
            "WARNING:scanner.preview_runtime:PREVIEW_RUNTIME_FAILURE stage=CONNECTION_SETUP category=UNKNOWN"
        ])

    def test_missing_binding_reports_binding_resolution(self):
        with patch.dict("os.environ", SCANNER_PREVIEW_DATABASE_URL=""):
            response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["failure_stage"], "BINDING_RESOLUTION")
        self.assertEqual(response.json()["failure_category"], "BINDING_UNAVAILABLE")
        self.connect.assert_not_called()

    def test_unsupported_libpq_reports_driver_configuration_without_connecting(self):
        with patch("psycopg.pq.version", return_value=160000):
            response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["failure_stage"], "DRIVER_CONFIGURATION")
        self.assertEqual(response.json()["failure_category"], "UNSUPPORTED_DRIVER_FEATURE")
        self.connect.assert_not_called()

    def test_structured_connection_errors(self):
        cases = (
            (socket.gaierror(socket.EAI_NONAME, "private"), "CONNECTION_SETUP", "DNS"),
            (psycopg.errors.ConnectionTimeout("private"), "CONNECTION_SETUP", "TIMEOUT"),
            (OSError(errno.ECONNREFUSED, "private"), "CONNECTION_SETUP", "NETWORK"),
            (ssl.SSLCertVerificationError("private"), "TLS_VERIFICATION", "CERTIFICATE_VERIFICATION"),
        )
        for cause, stage, category in cases:
            with self.subTest(category=category):
                wrapped = psycopg.OperationalError("private")
                wrapped.__cause__ = cause
                self.connect.side_effect = wrapped
                with self.assertLogs("scanner.preview_runtime", level="WARNING") as logs:
                    response = self.client.get(PATH, headers=AUTH)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["failure_stage"], stage)
                self.assertEqual(response.json()["failure_category"], category)
                self.assertNotIn("private", response.text)
                self.assertNotIn("private", str(logs.output))

    def test_transaction_and_select_failures_have_distinct_stages(self):
        conn = self.connect.return_value.__enter__.return_value
        for errors, stage in (
            ([psycopg.OperationalError("private")], "READ_ONLY_TRANSACTION"),
            ([None, psycopg.OperationalError("private")], "SELECT_EXECUTION"),
        ):
            with self.subTest(stage=stage):
                conn.execute.side_effect = errors
                response = self.client.get(PATH, headers=AUTH)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["failure_stage"], stage)
                self.assertEqual(response.json()["failure_category"], "UNKNOWN")

    def test_unavailable_ca_fails_closed_without_connecting(self):
        with patch("certifi.where", side_effect=OSError("private certificate path")):
            response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["failure_stage"], "DRIVER_CONFIGURATION")
        self.assertEqual(response.json()["failure_category"], "CA_BUNDLE_UNAVAILABLE")
        self.assertNotIn("private", response.text)
        self.connect.assert_not_called()

    def test_hostname_verification_error_remains_fail_closed(self):
        error = ssl.SSLCertVerificationError("private hostname mismatch")
        error.verify_code = 62
        self.connect.side_effect = error
        response = self.client.get(PATH, headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["isolation"], "fail")
        self.assertEqual(response.json()["failure_stage"], "TLS_VERIFICATION")
        self.assertEqual(response.json()["failure_category"], "CERTIFICATE_VERIFICATION")
        self.assertNotIn("private", response.text)
