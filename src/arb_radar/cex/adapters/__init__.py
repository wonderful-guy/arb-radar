"""Exchange adapters over public endpoints only.

Written by Roman Baranov.
"""

from __future__ import annotations

from collections.abc import Sequence

from ..fees import FeeSchedule
from .base import BaseAdapter, ExchangeAdapter, LocalBook
from .binanceus import BinanceUsAdapter
from .coinbase import CoinbaseAdapter
from .kraken import KrakenAdapter
from .okx import OkxAdapter

ADAPTERS: dict[str, type[BaseAdapter]] = {
    "kraken": KrakenAdapter,
    "coinbase": CoinbaseAdapter,
    "binanceus": BinanceUsAdapter,
    "okx": OkxAdapter,
}


def build_adapters(
    names: Sequence[str], depth: int = 25, fees: FeeSchedule | None = None
) -> list[BaseAdapter]:
    """Adapters for the given venue names. Unknown names raise ValueError."""
    out = []
    for name in names:
        cls = ADAPTERS.get(name.lower())
        if cls is None:
            raise ValueError(f"unknown exchange {name!r}, known: {', '.join(sorted(ADAPTERS))}")
        out.append(cls(depth=depth, fees=fees))
    return out


__all__ = [
    "ADAPTERS",
    "BaseAdapter",
    "BinanceUsAdapter",
    "CoinbaseAdapter",
    "ExchangeAdapter",
    "KrakenAdapter",
    "LocalBook",
    "OkxAdapter",
    "build_adapters",
]
