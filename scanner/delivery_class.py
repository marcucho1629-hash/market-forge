"""Subscriber eligibility is assigned by the signal producer, never by message text."""
from enum import StrEnum


class SignalClass(StrEnum):
    TRADINGVIEW = "tradingview"
    EARLY_MOMENTUM = "early_momentum"
    CORE150 = "core150"
    DIRECTION_MONITOR = "confirmed_flip_or_actionable_weakness"


TRADINGVIEW_ACTIONS = frozenset({"MC", "SCMP", "X", "SX", "HX"})


class ClassifiedMessage(str):
    """Preserve existing one-argument sender contracts while carrying outbox metadata."""

    def __new__(cls, text, signal_class, subscriber_only=False):
        message = super().__new__(cls, text)
        message.signal_class = SignalClass(signal_class)
        message.subscriber_only = subscriber_only
        return message
