"""OKX adapter: public REST v5 and the WebSocket books channel.

Written by Roman Baranov.

Docs: https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments
      https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-order-book
      https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-order-book-channel

The books channel sends a 400 level snapshot, then changes. The socket wants a
text "ping" at least every 30 seconds and answers "pong".
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from ..models import Event, OrderBook, Symbol
from ..symbols import normalise_asset, parse_symbol
from .base import BaseAdapter, LocalBook, loads, now_ms, to_levels


def parse_markets(payload: Any) -> list[Symbol]:
    """Instruments response to symbols. Only live spot instruments."""
    if payload.get("code") != "0":
        raise ValueError(f"okx error: {payload.get('msg')}")
    out = []
    for item in payload["data"]:
        if item.get("state") != "live":
            continue
        out.append(Symbol(normalise_asset(item["baseCcy"]), normalise_asset(item["quoteCcy"])))
    return sorted(set(out))


def parse_rest_book(payload: Any, symbol: Symbol, depth: int, ts_ms: int) -> OrderBook:
    """Books response: [price, size, deprecated, order count] rows, best first."""
    if payload.get("code") != "0":
        raise ValueError(f"okx error: {payload.get('msg')}")
    book = payload["data"][0]
    return OrderBook(
        "okx", symbol, to_levels(book["bids"], depth), to_levels(book["asks"], depth), ts_ms
    )


class OkxAdapter(BaseAdapter):
    name = "okx"
    rest_url = "https://www.okx.com"
    ws_url = "wss://ws.okx.com/ws/v5/public"
    heartbeat_text = "ping"

    def native(self, symbol: Symbol) -> str:
        return f"{symbol.base}-{symbol.quote}"

    async def list_markets(self) -> list[Symbol]:
        payload = await self._get("/api/v5/public/instruments", {"instType": "SPOT"})
        return parse_markets(payload)

    async def fetch_book(self, symbol: Symbol, depth: int = 25) -> OrderBook:
        payload = await self._get(
            "/api/v5/market/books", {"instId": self.native(symbol), "sz": str(depth)}
        )
        return parse_rest_book(payload, symbol, depth, now_ms())

    def subscribe_messages(self, symbols: Sequence[Symbol]) -> list[str]:
        args = [{"channel": "books", "instId": self.native(s)} for s in symbols]
        return [json.dumps({"op": "subscribe", "args": args})]

    def handle_message(self, raw: str, ts_ms: int) -> list[Event]:
        if raw == "pong":
            return []
        msg = loads(raw)
        if msg.get("event") == "error":
            raise ValueError(f"okx error: {msg.get('msg')}")
        if "data" not in msg or msg.get("arg", {}).get("channel") != "books":
            return []  # subscribe replies and notices
        symbol = parse_symbol(msg["arg"]["instId"])
        book = self._books.setdefault(symbol, LocalBook())
        is_snapshot = msg.get("action") == "snapshot"
        for item in msg["data"]:
            if is_snapshot:
                book.reset(to_levels(item["bids"]), to_levels(item["asks"]))
                continue
            for is_bid, key in ((True, "bids"), (False, "asks")):
                for row in item.get(key, ()):
                    book.apply(is_bid, Decimal(row[0]), Decimal(row[1]))
        return self._emit(symbol, ts_ms, force=is_snapshot)
