"""Telegram routing shared by the scanner and legacy webhook."""
import logging
import os
import re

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
    except (requests.RequestException, ValueError):
        pass
    raise RuntimeError("Telegram delivery failed")


def deliver(message, *, signal_class=None):
    if os.getenv("VERCEL_ENV") == "preview":
        raise RuntimeError("Telegram delivery disabled in Preview")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    private_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not private_chat:
        raise RuntimeError("Telegram configuration missing")

    subscriber_only = False
    if isinstance(message, ClassifiedMessage):
        signal_class = message.signal_class
        subscriber_only = message.subscriber_only
    subscriber = os.getenv("TELEGRAM_SUBSCRIBER_CHAT_ID", "").strip()
    send_subscriber = (isinstance(signal_class, SignalClass)
                       and subscriber and subscriber != private_chat)
    if send_subscriber and not re.fullmatch(r"-100[1-9][0-9]*", subscriber):
        log.warning("Telegram subscriber channel ID is invalid")
        send_subscriber = False

    if subscriber_only:
        return _send(token, subscriber, message) if send_subscriber else 200

    try:
        return _send(token, private_chat, message)
    finally:
        if send_subscriber:
            try:
                _send(token, subscriber, message)
            except RuntimeError:
                log.warning("Telegram subscriber delivery failed")
