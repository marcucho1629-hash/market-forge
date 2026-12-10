"""Authenticated Preview diagnostics with no scanner database mutations."""
import errno
import logging
import os
import re
import socket
import ssl

import certifi
import psycopg
from psycopg.conninfo import conninfo_to_dict

PREVIEW_ENDPOINT = "ep-rapid-wildflower-aux8c0eq"
NEON_HOST = re.compile(r"(ep-[a-z0-9]+(?:-[a-z0-9]+)*?)(?:-pooler)?(?:\.[a-z0-9-]+)+\.neon\.tech")
ALLOWED_PARAMETERS = {"host", "port", "dbname", "user", "password", "sslmode", "channel_binding"}
AMBIENT_ROUTING = ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS", "PGSSLSNI", "PGSSLNEGOTIATION")


log = logging.getLogger(__name__)
NETWORK_ERRNOS = {errno.ECONNREFUSED, errno.ECONNRESET, errno.ENETDOWN,
                  errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EPIPE}


def connection_failure(error):
    """Classify structured evidence only. libpq often exposes no typed cause."""
    cause = error
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "TLS_VERIFICATION", "CERTIFICATE_VERIFICATION"
        if isinstance(cause, socket.gaierror):
            return "CONNECTION_SETUP", "DNS"
        if (isinstance(cause, (TimeoutError, psycopg.errors.ConnectionTimeout))
                or isinstance(cause, OSError) and cause.errno == errno.ETIMEDOUT):
            return "CONNECTION_SETUP", "TIMEOUT"
        if isinstance(cause, OSError) and cause.errno in NETWORK_ERRNOS:
            return "CONNECTION_SETUP", "NETWORK"
        if isinstance(cause, psycopg.NotSupportedError):
            return "DRIVER_CONFIGURATION", "UNSUPPORTED_DRIVER_FEATURE"
        cause = cause.__cause__
    return "CONNECTION_SETUP", "UNKNOWN"


class PreviewBindingError(RuntimeError):
    def __init__(self, stage, category, status=409):
        super().__init__("Isolated Preview database binding required")
        self.stage, self.category, self.status = stage, category, status


def connection_parameters(url, production_url):
    if not url.startswith(("postgresql://", "postgres://")) or url == production_url:
        raise PreviewBindingError("BINDING_RESOLUTION", "BINDING_UNAVAILABLE")
    if any(os.environ.get(key) for key in AMBIENT_ROUTING):
        raise PreviewBindingError("ENDPOINT_VALIDATION", "AMBIGUOUS_ROUTING")
    try:
        parameters = conninfo_to_dict(url)
    except (ValueError, psycopg.Error):
        raise PreviewBindingError("BINDING_RESOLUTION", "INVALID_CONNECTION_SETTINGS")

    host = parameters.get("host", "")
    match = NEON_HOST.fullmatch(host)
    if (set(parameters) - ALLOWED_PARAMETERS
            or parameters.get("port", "5432") != "5432"
            or ("port" not in parameters and os.getenv("PGPORT", "5432") != "5432")):
        raise PreviewBindingError("ENDPOINT_VALIDATION", "AMBIGUOUS_ROUTING")
    if not match:
        raise PreviewBindingError("ENDPOINT_VALIDATION", "INVALID_ENDPOINT")
    if not all(parameters.get(key) for key in ("user", "dbname", "password")):
        raise PreviewBindingError("BINDING_RESOLUTION", "INCOMPLETE_CONNECTION_SETTINGS")
    if match.group(1) != PREVIEW_ENDPOINT:
        raise PreviewBindingError("ENDPOINT_VALIDATION", "UNEXPECTED_ENDPOINT")

    # Keep the validated libpq floor for the Preview probe.
    if psycopg.pq.version() < 170000:
        raise PreviewBindingError("DRIVER_CONFIGURATION", "UNSUPPORTED_DRIVER_FEATURE", 503)
    try:
        ca_bundle = certifi.where()
        # Validate that the packaged bundle exists and can be read as trust roots.
        ssl.create_default_context(cafile=ca_bundle)
    except (OSError, ValueError):
        raise PreviewBindingError("DRIVER_CONFIGURATION", "CA_BUNDLE_UNAVAILABLE", 503)
    parameters.update(port="5432", sslmode="verify-full", sslrootcert=ca_bundle,
                      sslsni="1", gssencmode="disable", connect_timeout=5)
    return parameters


def inspect_runtime(storage):
    result = {"endpoint_id": None, "isolation": "fail", "connectivity": "not_attempted"}

    def fail(stage, category, status=409):
        log.warning("PREVIEW_RUNTIME_FAILURE stage=%s category=%s", stage, category)
        return result | {"failure_stage": stage, "failure_category": category}, status

    try:
        store = storage()
    except PreviewBindingError as error:
        return fail(error.stage, error.category, error.status)
    result.update(endpoint_id=PREVIEW_ENDPOINT, connectivity="failed")
    stage = "CONNECTION_SETUP"
    try:
        # Store.transaction() performs schema setup, so use a separate connection.
        with store.connect(autocommit=True) as connection:
            stage = "READ_ONLY_TRANSACTION"
            with connection.transaction():
                connection.execute("SET TRANSACTION READ ONLY")
                stage = "SELECT_EXECUTION"
                row = connection.execute("SELECT 1").fetchone()
                stage = "READ_ONLY_TRANSACTION"
    except (psycopg.Error, OSError, ValueError) as error:
        if stage == "CONNECTION_SETUP":
            return fail(*connection_failure(error), status=503)
        return fail(stage, "UNKNOWN", 503)
    if row != (1,):
        return fail("SELECT_EXECUTION", "UNEXPECTED_RESULT", 503)
    return result | {"isolation": "pass", "connectivity": "read_only_ok"}, 200
