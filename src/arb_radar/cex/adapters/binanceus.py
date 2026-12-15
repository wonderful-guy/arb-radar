"""Binance.US adapter: public REST and the partial book depth WebSocket streams.

Written by Roman Baranov.

Docs: https://docs.binance.us/#get-order-book-depth
      https://docs.binance.us/#partial-order-book-depth-stream

The <symbol>@depth20@100ms stream sends the top 20 levels in full each time,
so there is no local book to maintain. Depth is capped at 20 on this venue.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..models import Event, OrderBook, Symbol
from ..symbols import normalise_asset
from .base import BaseAdapter, loads, now_ms, to_levels

_STREAM_DEPTH = 20
_REST_LIMITS = (5, 10, 20, 50, 100, 500, 1000, 5000)


def parse_markets(payload: Any) -> list[Symbol]:
    """exchangeInfo response to symbols. Only markets in TRADING state."""
    out = []
    for item in payload["symbols"]:
        if item.get("status") != "TRADING":
            continue
        out.append(Symbol(normalise_asset(item["baseAsset"]), normalise_asset(item["quoteAsset"])))
    return sorted(set(out))


def parse_book(payload: Any, symbol: Symbol, depth: int, ts_ms: int) -> OrderBook:
    """REST depth response and stream payload share this shape."""
    return OrderBook(
        "binanceus", symbol, to_levels(payload["bids"], depth), to_levels(payload["asks"], depth),
        ts_ms,
    )  # fmt: skip


class BinanceUsAdapter(BaseAdapter):
    name = "binanceus"
    rest_url = "https://api.binance.us"
    ws_url = "wss://stream.binance.us:9443"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._by_stream: dict[str, Symbol] = {}

    def native(self, symbol: Symbol) -> str:
        return f"{symbol.base}{symbol.quote}"

    def _stream_name(self, symbol: Symbol) -> str:
        return f"{self.native(symbol).lower()}@depth{_STREAM_DEPTH}@100ms"

    async def list_markets(self) -> list[Symbol]:
        return parse_markets(await self._get("/api/v3/exchangeInfo"))

    async def fetch_book(self, symbol: Symbol, depth: int = 25) -> OrderBook:
        limit = next((n for n in _REST_LIMITS if n >= depth), _REST_LIMITS[-1])
        payload = await self._get(
            "/api/v3/depth", {"symbol": self.native(symbol), "limit": str(limit)}
        )
        return parse_book(payload, symbol, depth, now_ms())

    def stream_url(self, symbols: Sequence[Symbol]) -> str:
        self._by_stream = {self._stream_name(s): s for s in symbols}
        return f"{self.ws_url}/stream?streams=" + "/".join(self._by_stream)

    def handle_message(self, raw: str, ts_ms: int) -> list[Event]:
        msg = loads(raw)
        symbol = self._by_stream.get(msg.get("stream", ""))
        if symbol is None:
            return []
        last = self._last_emit.get(symbol, 0)
        if ts_ms - last < self.emit_interval_ms:
            return []
        self._last_emit[symbol] = ts_ms
        return [parse_book(msg["data"], symbol, self.depth, ts_ms)]
