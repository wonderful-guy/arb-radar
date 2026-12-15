"""Default taker fees per exchange, from each venue's public fee page.

Written by Roman Baranov.

These are the base tier rates a new account pays, read on 2026-12-15.
High volume accounts pay less. Override any of them in the config.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from .models import Symbol
from .symbols import DOLLAR_LIKE

# Kraken Pro, spot, tier 1 ($0+): 0.80% taker.
# Source: https://www.kraken.com/pro/fees
# Binance.US, base tier, all pairs except the tier 0 pair: 0.02% taker.
# Source: https://www.binance.us/fees
# Coinbase Exchange, $0K to $10K tier: 60 bps taker.
# Source: https://support.coinbase.com/en/exchange/trading-and-funding/exchange-fees
# OKX, spot, regular user: 0.1% taker.
# Source: https://www.okx.com/help/trading-fee-rules-faq
DEFAULT_TAKER_FEES: dict[str, Decimal] = {
    "kraken": Decimal("0.0080"),
    "coinbase": Decimal("0.0060"),
    "binanceus": Decimal("0.0002"),
    "okx": Decimal("0.0010"),
}

# Some venues price stablecoin markets on their own schedule.
# Kraken: stablecoin base, pegged token and FX pairs, tier 1: 0.20% both sides (same page).
# Coinbase Exchange: stable pairs, users outside the liquidity program: 0.45 bps taker (same page).
STABLE_PAIR_TAKER_FEES: dict[str, Decimal] = {
    "kraken": Decimal("0.0020"),
    "coinbase": Decimal("0.000045"),
}

# Used when a venue is not in the table. High on purpose, so nothing looks better than it is.
FALLBACK_TAKER_FEE = Decimal("0.0100")


def is_stable_pair(symbol: Symbol) -> bool:
    """True for markets like USDT/USD where both sides track the dollar."""
    return symbol.base in DOLLAR_LIKE and symbol.quote in DOLLAR_LIKE


class FeeSchedule:
    """Looks up the taker fee for a venue and market. Overrides win over defaults."""

    def __init__(self, overrides: Mapping[str, Decimal] | None = None) -> None:
        self._overrides = {k.lower(): Decimal(v) for k, v in (overrides or {}).items()}

    def taker(self, exchange: str, symbol: Symbol | None = None) -> Decimal:
        name = exchange.lower()
        if name in self._overrides:
            return self._overrides[name]
        if symbol is not None and is_stable_pair(symbol) and name in STABLE_PAIR_TAKER_FEES:
            return STABLE_PAIR_TAKER_FEES[name]
        return DEFAULT_TAKER_FEES.get(name, FALLBACK_TAKER_FEE)
