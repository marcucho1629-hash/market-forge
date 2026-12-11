"""Scheduled Bigdata REST intake with a prepaid-credit gate and usage receipts."""
import json
import os
import re
from datetime import timedelta
from decimal import Decimal, DecimalException

import requests

from .bigdata import api_timestamp
from .news import import_documents
from .preopen.core import stamp

BASE_URL = "https://api.bigdata.com"
DAILY_CENTS = Decimal("200")
RESERVATION_KEY = "bigdata-watchlist:"


def prepaid_balance(headers):
    response = requests.get(BASE_URL + "/v1/credits/balance", headers=headers,
                            timeout=(4, 8), allow_redirects=False)
    if response.status_code != 200:
        return None
    balance = response.json()["results"]["credits_remaining"]
    return balance if type(balance) is int and balance >= 0 else None


def preview_status(core_symbols):
    """Read account access and metering without a billable search."""
    encoded = os.getenv("BIGDATA_CORE_ENTITY_IDS", "{}")
    try:
        mapping = json.loads(encoded)
        mapped = sum(isinstance(mapping.get(t), str) and bool(mapping[t]) for t in core_symbols)
    except (ValueError, AttributeError, TypeError, KeyError):
        mapped = 0
    key = os.getenv("BIGDATA_API_KEY")
    result = dict(core_symbols=len(core_symbols), mapped_symbols=mapped, api_key_configured=bool(key),
                  rates_configured=bool(os.getenv("BIGDATA_UNIT_PRICES_CENTS")),
                  slot_bound_configured=bool(os.getenv("BIGDATA_SLOT_MAX_COST_CENTS")),
                  search_calls=0)
    if not key:
        return result
    headers = {"X-API-KEY": key}
    for name, path in (("balance", "/v1/credits/balance"),
                       ("quotas", "/v1/subscription/quotas")):
        try:
            response = requests.get(BASE_URL+path, headers=headers,
                                    timeout=(4, 8), allow_redirects=False)
            result[name+"_http"] = response.status_code
            if response.status_code != 200:
                continue
            payload = response.json()
            if name == "balance":
                value = payload.get("results", {}).get("credits_remaining")
                if type(value) is int:
                    result["credits_remaining_cents"] = value
            else:
                rates = {}
                def inspect(node, label=""):
                    if isinstance(node, dict):
                        unit = node.get("unit") or node.get("name") or label
                        value = node.get("units_price")
                        if isinstance(unit, str) and type(value) in (int, float):
                            rates[unit] = value
                        for k, v in node.items():
                            inspect(v, k)
                    elif isinstance(node, list):
                        for item in node:
                            inspect(item, label)
                inspect(payload)
                result["unit_prices_cents"] = rates
        except (ValueError, AttributeError, requests.RequestException):
            result[name+"_error"] = "provider_transport_or_payload_error"
    return result


def collect(store, session, cutoff, now, core_symbols):
    if os.getenv("BIGDATA_PAID_SEARCH_ENABLED") != "true":
        return {"api_status": "paid_search_disabled", "bigdata_api_calls": 0}
    key = os.getenv("BIGDATA_API_KEY")
    if not key:
        return {"api_status": "api_key_missing", "bigdata_api_calls": 0}
    try:
        mapping = json.loads(os.getenv("BIGDATA_CORE_ENTITY_IDS", "{}"))
        prices = {k: Decimal(str(v)) for k, v in
                  json.loads(os.getenv("BIGDATA_UNIT_PRICES_CENTS", "{}")).items()}
        ceiling = Decimal(os.getenv("BIGDATA_SLOT_MAX_COST_CENTS", "0"))
        if (not isinstance(mapping, dict) or set(mapping) != set(core_symbols)
                or not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9]{1,64}", v)
                           for v in mapping.values())
                or not prices or any(not p.is_finite() or p <= 0 for p in prices.values())
                or not ceiling.is_finite() or not 0 < ceiling <= DAILY_CENTS / 35):
            raise ValueError()
    except (ValueError, TypeError, AttributeError, DecimalException):
        return {"api_status": "coverage_or_prepaid_rate_configuration_missing", "bigdata_api_calls": 0}

    headers = {"X-API-KEY": key}
    try:
        balance = prepaid_balance(headers)
    except (ValueError, KeyError, TypeError, requests.RequestException):
        balance = None
    if balance is None or Decimal(balance) < ceiling:
        return {"api_status": "prepaid_balance_unavailable_or_low", "bigdata_api_calls": 0}

    day_key = RESERVATION_KEY + session
    slot = cutoff.isoformat()
    with store.transaction() as tx:
        ledger = tx.get(day_key, {})
        if slot in ledger:
            return dict(ledger[slot], bigdata_api_calls=0, reused_receipt=True)
        if any(r["api_status"] in ("reserved", "unverified_usage", "cost_bound_exceeded")
               for r in ledger.values()):
            return {"api_status": "unreconciled_prior_attempt", "bigdata_api_calls": 0}
        charged = sum((Decimal(r["charge_cents"]) for r in ledger.values()), Decimal(0))
        if charged + ceiling > DAILY_CENTS:
            return {"api_status": "daily_budget_reached", "bigdata_api_calls": 0}
        ledger[slot] = {"api_status": "reserved", "charge_cents": str(ceiling)}
        tx.put(day_key, ledger)

    receipt = {"api_status": "unverified_usage", "charge_cents": str(ceiling),
               "bigdata_api_calls": 1, "prepaid_balance_cents": balance}
    start = cutoff - timedelta(minutes=15)
    request = {
        "watchlists": [{"entities": sorted(set(mapping.values())), "scope": "all"}],
        "max_chunks": {"value": 10, "per_entity": False},
        "query": {"text": "New material company announcements, earnings surprises, guidance changes, "
                          "mergers, major contracts or regulatory decisions",
                  "filters": {"timestamp": {"start": start.isoformat(), "end": cutoff.isoformat()}}},
    }
    try:
        response = requests.post(BASE_URL + "/v1/search/watchlist", headers=headers, json=request,
                                 timeout=(4, 16), allow_redirects=False)
        receipt["http_status"] = response.status_code
        if response.status_code == 200:
            data = response.json()
            metadata = data["metadata"]
            usage = data.get("usage", metadata.get("usage"))
            if "usage" in data and "usage" in metadata and usage != metadata["usage"]:
                raise ValueError()
            if not isinstance(usage, dict) or not usage or usage.keys() - prices.keys():
                raise ValueError()
            counts = {k: Decimal(str(v)) for k, v in usage.items()}
            if any(not v.is_finite() or v < 0 for v in counts.values()):
                raise ValueError()
            cost = sum((counts[k] * prices[k] for k in counts), Decimal(0))
            if not cost.is_finite():
                raise ValueError()
            receipt.update(api_status="cost_bound_exceeded" if cost > ceiling else "api_success",
                           request_id=metadata["request_id"], usage=usage, charge_cents=str(cost),
                           bigdata_cost_usd=float(cost / 100))
            docs = {}
            for group in data["results"]:
                for item in group.get("documents", []):
                    published = api_timestamp(item["timestamp"])
                    if not start <= stamp(published) <= cutoff:
                        continue
                    text = "\n\n".join(c["text"] for c in item.get("chunks", [])
                                         if isinstance(c.get("text"), str))
                    docs[item["id"]] = dict(id=item["id"], title=item["headline"], timestamp=published,
                                             url=item["url"], text=text or None)
            imported = import_documents(store, list(docs.values()), now)["documents"] if docs else []
            receipt.update(documents=len(imported), new_documents=sum(not d["duplicate"] for d in imported),
                           duplicate_documents=sum(d["duplicate"] for d in imported))
    except (KeyError, TypeError, AttributeError, ValueError, DecimalException, requests.RequestException):
        if receipt["api_status"] in ("api_success", "cost_bound_exceeded"):
            receipt["ingestion_error"] = "invalid_provider_documents"
    with store.transaction() as tx:
        ledger = tx.get(day_key)
        ledger[slot] = receipt
        tx.put(day_key, ledger)
    return receipt
