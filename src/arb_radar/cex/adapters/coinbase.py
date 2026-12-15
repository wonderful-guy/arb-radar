"""Coinbase Exchange adapter: public REST and the level2_batch WebSocket channel.

Written by Roman Baranov.

Docs: https://docs.cdp.coinbase.com/exchange/reference/exchangerestapi_getproducts
      https://docs.cdp.coinbase.com/exchange/reference/exchangerestapi_getproductbook
      https://docs.cdp.coinbase.com/exchange/docs/websocket-channels

level2_batch needs no login. It sends one full snapshot, then batched changes.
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
    """Products response to symbols. Only products that can trade."""
    out = []
    for item in payload:
        if item.get("status") != "online" or item.get("trading_disabled"):
            continue
        out.append(
            Symbol(normalise_asset(item["base_currency"]), normalise_asset(item["quote_currency"]))
        )
    return sorted(set(out))


def parse_rest_book(payload: Any, symbol: Symbol, depth: int, ts_ms: int) -> OrderBook:
    """Level 2 book response: [price, size, order count] rows, best first."""
    return OrderBook(
        "coinbase", symbol, to_levels(payload["bids"], depth), to_levels(payload["asks"], depth),
        ts_ms,
    )  # fmt: skip


class CoinbaseAdapter(BaseAdapter):
    name = "coinbase"
    rest_url = "https://api.exchange.coinbase.com"
    ws_url = "wss://ws-feed.exchange.coinbase.com"

    def native(self, symbol: Symbol) -> str:
        return f"{symbol.base}-{symbol.quote}"

    async def list_markets(self) -> list[Symbol]:
        return parse_markets(await self._get("/products"))

    async def fetch_book(self, symbol: Symbol, depth: int = 25) -> OrderBook:
        payload = await self._get(f"/products/{self.native(symbol)}/book", {"level": "2"})
        return parse_rest_book(payload, symbol, depth, now_ms())

    def subscribe_messages(self, symbols: Sequence[Symbol]) -> list[str]:
        return [
            json.dumps(
                {
                    "type": "subscribe",
                    "product_ids": [self.native(s) for s in symbols],
                    "channels": ["level2_batch"],
                }
            )
        ]

    def handle_message(self, raw: str, ts_ms: int) -> list[Event]:
        msg = loads(raw)
        kind = msg.get("type")
        if kind == "snapshot":
            symbol = parse_symbol(msg["product_id"])
            book = self._books.setdefault(symbol, LocalBook())
            book.reset(to_levels(msg["bids"]), to_levels(msg["asks"]))
            return self._emit(symbol, ts_ms, force=True)
        if kind == "l2update":
            symbol = parse_symbol(msg["product_id"])
            known = self._books.get(symbol)
            if known is None:
                return []  # a change before its snapshot cannot be applied
            for side, price, size in msg["changes"]:
                known.apply(side == "buy", Decimal(price), Decimal(size))
            return self._emit(symbol, ts_ms)
        if kind == "error":
            raise ValueError(f"coinbase error: {msg.get('message')}")
        return []
