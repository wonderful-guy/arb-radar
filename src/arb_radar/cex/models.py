"""Plain data types shared by the exchange side: symbols, order books, status events.

Written by Roman Baranov.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

# One price level: (price, size in base units).
Level = tuple[Decimal, Decimal]


@dataclass(frozen=True, order=True)
class Symbol:
    """A market in normalised form, for example BTC/USD."""

    base: str
    quote: str

    def __str__(self) -> str:
        return f"{self.base}/{self.quote}"

    @classmethod
    def parse(cls, text: str) -> Symbol:
        """Parse the normalised "BASE/QUOTE" form only. Raw venue names go through symbols.py."""
        base, sep, quote = text.partition("/")
        if not sep or not base or not quote:
            raise ValueError(f"not a BASE/QUOTE symbol: {text!r}")
        return cls(base.upper(), quote.upper())


@dataclass(frozen=True)
class OrderBook:
    """Top of one order book. Bids and asks are best first."""

    exchange: str
    symbol: Symbol
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    ts_ms: int

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        if not self.bids or not self.asks:
            return None
        return (self.bids[0][0] + self.asks[0][0]) / 2

    @property
    def usable(self) -> bool:
        """True when both sides exist and the book is not crossed with itself."""
        return bool(self.bids) and bool(self.asks) and self.bids[0][0] < self.asks[0][0]


@dataclass(frozen=True)
class StatusEvent:
    """A connection went up or down."""

    exchange: str
    connected: bool
    ts_ms: int
    detail: str = ""


Event = OrderBook | StatusEvent
