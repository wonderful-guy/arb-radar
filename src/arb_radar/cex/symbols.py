"""Turns each venue's market names into one normalised BASE/QUOTE form.

Written by Roman Baranov.

USD, USDT and USDC are three different assets here. They are never merged,
because the gap between them is exactly what makes many "spreads" look real.
"""

from __future__ import annotations

from .models import Symbol

# Venue specific codes for the same asset.
_ALIASES = {"XBT": "BTC", "XDG": "DOGE"}

# Kraken's legacy four letter codes: X for crypto, Z for fiat.
_KRAKEN_LEGACY = {
    "XXBT": "BTC", "XETH": "ETH", "XXDG": "DOGE", "XLTC": "LTC", "XXRP": "XRP",
    "XXLM": "XLM", "XETC": "ETC", "XXMR": "XMR", "XZEC": "ZEC", "XREP": "REP",
    "XMLN": "MLN", "ZUSD": "USD", "ZEUR": "EUR", "ZGBP": "GBP", "ZJPY": "JPY",
    "ZCAD": "CAD", "ZAUD": "AUD",
}  # fmt: skip

# Quote assets we can split a glued name on. Longest match wins, so BTCUSDT is
# BTC/USDT and never BTCU/SDT or BTCUSD/T.
_QUOTES = (
    "ZUSD", "ZEUR", "ZGBP", "ZJPY", "ZCAD", "ZAUD", "XXBT", "XETH",
    "USDT", "USDC", "USD", "EUR", "GBP", "XBT", "BTC", "ETH", "DAI",
)  # fmt: skip
_QUOTES_BY_LENGTH = tuple(sorted(_QUOTES, key=len, reverse=True))

# Assets that try to track one US dollar. Used for sizing and for the basis view only.
DOLLAR_LIKE = ("USD", "USDT", "USDC")


def normalise_asset(code: str) -> str:
    """BTC for XBT or XXBT, USD for ZUSD, and so on. Unknown codes pass through upper cased."""
    code = code.strip().upper()
    if code in _KRAKEN_LEGACY:
        return _KRAKEN_LEGACY[code]
    return _ALIASES.get(code, code)


def parse_symbol(raw: str) -> Symbol:
    """Accepts BTC/USD, XBT/USD, BTC-USD, BTC_USD, BTCUSDT and XXBTZUSD."""
    text = raw.strip().upper()
    for sep in ("/", "-", "_"):
        if sep in text:
            base, _, quote = text.partition(sep)
            if not base or not quote:
                break
            return Symbol(normalise_asset(base), normalise_asset(quote))
    for quote in _QUOTES_BY_LENGTH:
        if text.endswith(quote) and len(text) > len(quote):
            return Symbol(normalise_asset(text[: -len(quote)]), normalise_asset(quote))
    raise ValueError(f"cannot parse market name: {raw!r}")
