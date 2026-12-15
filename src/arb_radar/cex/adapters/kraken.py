"""Kraken adapter: REST v0 public endpoints and the WebSocket v2 book channel.

Written by Roman Baranov.

Docs: https://docs.kraken.com/api/docs/rest-api/get-tradable-asset-pairs
      https://docs.kraken.com/api/docs/rest-api/get-order-book
      https://docs.kraken.com/api/docs/websocket-v2/book

WebSocket v2 sends prices as JSON numbers, so frames are parsed with Decimal
to keep every digit. It names bitcoin BTC, while REST still says XBT.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from ..models import Event, OrderBook, Symbol
from ..symbols import normalise_asset, parse_symbol
from .base import BaseAdapter, LocalBook, loads, now_ms, to_levels

_WS_DEPTHS = (10, 25, 100, 500, 1000)
_REST_CODES = {"BTC": "XBT", "DOGE": "XDG"}


def parse_markets(payload: Any) -> list[Symbol]:
    """AssetPairs response to symbols. Only markets that are online."""
    out = []
    for info in payload["result"].values():
        if info.get("status", "online") != "online":
            continue
        name = info.get("wsname")
        if name:
            out.append(parse_symbol(name))
        else:
            out.append(Symbol(normalise_asset(info["base"]), normalise_asset(info["quote"])))
    return sorted(set(out))


def parse_rest_book(payload: Any, symbol: Symbol, depth: int, ts_ms: int) -> OrderBook:
    """Depth response. The result has one key, Kraken's own pair name."""
    if payload.get("error"):
        raise ValueError(f"kraken error: {payload['error']}")
    (book,) = payload["result"].values()
    return OrderBook(
        "kraken", symbol, to_levels(book["bids"], depth), to_levels(book["asks"], depth), ts_ms
    )


class KrakenAdapter(BaseAdapter):
    name = "kraken"
    rest_url = "https://api.kraken.com"
    ws_url = "wss://ws.kraken.com/v2"

    def native(self, symbol: Symbol) -> str:
        return str(symbol)  # WebSocket v2 uses BTC/USD as is

    def _ws_depth(self) -> int:
        return next((d for d in _WS_DEPTHS if d >= self.depth), _WS_DEPTHS[-1])

    async def list_markets(self) -> list[Symbol]:
        return parse_markets(await self._get("/0/public/AssetPairs"))

    async def fetch_book(self, symbol: Symbol, depth: int = 25) -> OrderBook:
        pair = _REST_CODES.get(symbol.base, symbol.base) + _REST_CODES.get(
            symbol.quote, symbol.quote
        )
        payload = await self._get("/0/public/Depth", {"pair": pair, "count": str(depth)})
        return parse_rest_book(payload, symbol, depth, now_ms())

    def subscribe_messages(self, symbols: Sequence[Symbol]) -> list[str]:
        params = {
            "channel": "book",
            "symbol": [self.native(s) for s in symbols],
            "depth": self._ws_depth(),
        }
        return [json.dumps({"method": "subscribe", "params": params})]

    def handle_message(self, raw: str, ts_ms: int) -> list[Event]:
        msg = loads(raw)
        if msg.get("channel") != "book":
            return []  # status, heartbeat and subscribe replies
        events: list[Event] = []
        is_snapshot = msg.get("type") == "snapshot"
        for item in msg["data"]:
            symbol = parse_symbol(item["symbol"])
            book = self._books.setdefault(symbol, LocalBook())
            if is_snapshot:
                book.reset((), ())
            for is_bid, key in ((True, "bids"), (False, "asks")):
                for level in item.get(key, ()):
                    book.apply(is_bid, Decimal(str(level["price"])), Decimal(str(level["qty"])))
            # Kraken tracks a fixed depth. Levels pushed past it must be dropped by the client.
            book.truncate(self._ws_depth())
            events.extend(self._emit(symbol, ts_ms, force=is_snapshot))
        return events
