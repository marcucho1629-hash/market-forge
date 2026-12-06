"""Shared equity universe for premarket SIP and regular-session scans."""

from .preopen.core import config

SYMBOLS = tuple(config()["symbols"])


def tracked_symbols(base):
    """Keep the configured equity universe without appending legacy underlyings."""
    return list(dict.fromkeys(base))
