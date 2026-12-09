"""Authenticated Preview diagnostics with no scanner database mutations."""
import os
import re

import psycopg
from psycopg.conninfo import conninfo_to_dict

PREVIEW_ENDPOINT = "ep-rapid-wildflower-aux8c0eq"
NEON_HOST = re.compile(r"(ep-[a-z0-9]+(?:-[a-z0-9]+)*?)(?:-pooler)?(?:\.[a-z0-9-]+)+\.neon\.tech")
ALLOWED_PARAMETERS = {"host", "port", "dbname", "user", "password", "sslmode", "channel_binding"}
AMBIENT_ROUTING = ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS", "PGSSLSNI", "PGSSLNEGOTIATION")


def inspect_runtime(storage):
    feed = os.getenv("PREOPEN_MARKET_DATA_FEED", "iex")
    result = {
        "endpoint_id": None, "isolation": "fail", "connectivity": "not_attempted",
        "preopen_feed": feed if feed in {"iex", "sip"} else "invalid",
    }
    try:
        store = storage()
        if not store.pg or any(os.environ.get(key) for key in AMBIENT_ROUTING):
            return result, 409
        parameters = conninfo_to_dict(store.url)
    except (RuntimeError, ValueError, psycopg.Error):
        return result, 409

    host = parameters.get("host", "")
    match = NEON_HOST.fullmatch(host)
    if (not match or set(parameters) - ALLOWED_PARAMETERS
            or parameters.get("port", "5432") != "5432"
            or ("port" not in parameters and os.getenv("PGPORT", "5432") != "5432")
            or not all(parameters.get(key) for key in ("user", "dbname", "password"))):
        return result, 409
    result["endpoint_id"] = match.group(1)
    if result["endpoint_id"] != PREVIEW_ENDPOINT:
        return result, 409

    # Reuse the resolved database and credentials but strengthen TLS for this probe.
    parameters.update(port="5432", sslmode="verify-full", sslrootcert="system",
                      sslsni="1", gssencmode="disable", connect_timeout=5)
    try:
        # Store.transaction() performs schema setup, so this probe uses a separate connection.
        with psycopg.connect(**parameters, autocommit=True) as connection:
            with connection.transaction():
                connection.execute("SET TRANSACTION READ ONLY")
                if connection.execute("SELECT 1").fetchone() == (1,):
                    return result | {"isolation": "pass", "connectivity": "read_only_ok"}, 200
    except (psycopg.Error, OSError, ValueError):
        pass
    return result | {"connectivity": "failed"}, 503
