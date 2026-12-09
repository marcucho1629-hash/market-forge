"""Telegram routing shared by the scanner and legacy webhook."""
import logging
import os
import re
from datetime import datetime, timezone

import requests

from .delivery_class import ClassifiedMessage, SignalClass

log = logging.getLogger("market_forge")


def _send(token, chat, message):
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": message},
            timeout=20,
        )
        if response.status_code == 200 and response.json().get("ok"):
            return response.status_code
    except (requests.RequestException, ValueError, AttributeError):
        pass
    raise RuntimeError("Telegram delivery failed")


class DeliveryStatus(int):
    def __new__(cls, status, receipts):
        result = super().__new__(cls, status)
        result.destination_receipts = receipts
        return result


class DeliveryFailure(RuntimeError):
    def __init__(self, message, receipts):
        super().__init__(message)
        self.destination_receipts = receipts


def deliver(message, *, signal_class=None):
    receipts = {}
    if os.getenv("VERCEL_ENV") == "preview":
        receipts = dict.fromkeys(("private", "subscriber"), {"status": "preview_disabled"})
        raise DeliveryFailure("Telegram delivery disabled in Preview", receipts)
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    private_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        receipts = dict.fromkeys(("private", "subscriber"), {"status": "configuration_missing"})
        raise DeliveryFailure("Telegram configuration missing", receipts)

    subscriber_only = False
    if isinstance(message, ClassifiedMessage):
        signal_class = message.signal_class
        subscriber_only = message.subscriber_only
    subscriber = os.getenv("TELEGRAM_SUBSCRIBER_CHAT_ID", "").strip()
    subscriber_skip = None
    if not isinstance(signal_class, SignalClass):
        subscriber_skip = "private_classification"
    elif not subscriber:
        subscriber_skip = "not_configured"
    elif subscriber == private_chat:
        subscriber_skip = "same_destination"
    elif not re.fullmatch(r"-100[1-9][0-9]*", subscriber):
        log.warning("Telegram subscriber channel ID is invalid")
        subscriber_skip = "invalid_destination"

    def attempt(destination, chat):
        started = datetime.now(timezone.utc).isoformat()
        status = "uncertain_or_failed"
        try:
            code = _send(token, chat, message)
            status = "sent"
            return code
        finally:
            receipts[destination] = {
                "status": status, "attempted_at": started,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }

    result = 200
    failure = None
    if subscriber_only:
        receipts["private"] = {"status": "subscriber_only"}
    elif not private_chat:
        receipts["private"] = {"status": "configuration_missing"}
        failure = RuntimeError("Telegram configuration missing")
    else:
        try:
            result = attempt("private", private_chat)
        except RuntimeError as exc:
            failure = exc

    if subscriber_skip:
        receipts["subscriber"] = {"status": subscriber_skip}
    else:
        try:
            subscriber_status = attempt("subscriber", subscriber)
            if subscriber_only:
                result = subscriber_status
        except RuntimeError as exc:
            if subscriber_only:
                failure = exc
            else:
                log.warning("Telegram subscriber delivery failed")

    if failure is not None:
        raise DeliveryFailure(str(failure), receipts) from None
    return DeliveryStatus(result, receipts)
