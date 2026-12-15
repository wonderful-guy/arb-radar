"""The adapter interface and the shared plumbing: REST, WebSocket loop, local books.

Written by Roman Baranov.

Adapters only read public market data. There is no login, no key and no order code.

    connect --> subscribe --> messages --> handle_message --> OrderBook events
       ^                          |
       +--- wait, longer each ----+  on any error or a silent socket
            time, up to 30 s
"""

from __future__ import annotations

import asyncio
import heapq
import json
import random
import time
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

import httpx
from websockets.asyncio.client import ClientConnection, connect

from ..fees import FeeSchedule
from ..models import Event, Level, OrderBook, StatusEvent, Symbol

USER_AGENT = "arb-radar/0.1 (read-only public market data)"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def loads(raw: str | bytes) -> Any:
    """JSON with every number that has a decimal point kept exact as Decimal."""
    return json.loads(raw, parse_float=Decimal)


def to_levels(rows: Sequence[Sequence[Any]], depth: int | None = None) -> tuple[Level, ...]:
    """[[price, size, ...], ...] to Decimal pairs, dropping empty levels."""
    out: list[Level] = []
    for row in rows:
        size = Decimal(str(row[1]))
        if size > 0:
            out.append((Decimal(str(row[0])), size))
            if depth is not None and len(out) >= depth:
                break
    return tuple(out)


class LocalBook:
    """A book kept up to date from snapshot and delta messages."""

    def __init__(self) -> None:
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}

    def reset(self, bids: Sequence[Level], asks: Sequence[Level]) -> None:
        self.bids = dict(bids)
        self.asks = dict(asks)

    def apply(self, is_bid: bool, price: Decimal, size: Decimal) -> None:
        """Set one level. Size zero removes it."""
        side = self.bids if is_bid else self.asks
        if size <= 0:
            side.pop(price, None)
        else:
            side[price] = size

    def truncate(self, depth: int) -> None:
        """Drop levels beyond `depth`. Needed for feeds that only track a fixed depth."""
        if len(self.bids) > depth:
            self.bids = {p: self.bids[p] for p in heapq.nlargest(depth, self.bids)}
        if len(self.asks) > depth:
            self.asks = {p: self.asks[p] for p in heapq.nsmallest(depth, self.asks)}

    def top(self, exchange: str, symbol: Symbol, depth: int, ts_ms: int) -> OrderBook:
        bids = tuple((p, self.bids[p]) for p in heapq.nlargest(depth, self.bids))
        asks = tuple((p, self.asks[p]) for p in heapq.nsmallest(depth, self.asks))
        return OrderBook(exchange, symbol, bids, asks, ts_ms)


@runtime_checkable
class ExchangeAdapter(Protocol):
    """What the rest of the code needs from a venue."""

    name: str

    @property
    def taker_fee(self) -> Decimal: ...

    async def list_markets(self) -> list[Symbol]: ...

    async def fetch_book(self, symbol: Symbol, depth: int = 25) -> OrderBook: ...

    def stream(self, symbols: Sequence[Symbol]) -> AsyncIterator[Event]: ...


class BaseAdapter:
    """Shared behaviour. A venue adapter fills in the URLs and the parsing."""

    name = "base"
    rest_url = ""
    ws_url = ""
    rest_min_interval = 0.5  # seconds between REST calls, far below every public limit
    silence_timeout = 30.0  # reconnect when the socket says nothing for this long
    heartbeat_text: str | None = None  # text frame some venues want as a keepalive
    heartbeat_interval = 20.0
    emit_interval_ms = 100  # at most one book event per market in this time
    backoff_start = 1.0  # first wait before a reconnect, doubled each time up to 30 s

    def __init__(self, depth: int = 25, fees: FeeSchedule | None = None) -> None:
        self.depth = depth
        self._fees = fees or FeeSchedule()
        self._rest_lock = asyncio.Lock()
        self._last_rest = 0.0
        self._books: dict[Symbol, LocalBook] = {}
        self._last_emit: dict[Symbol, int] = {}
        self.reconnects = 0

    @property
    def taker_fee(self) -> Decimal:
        return self._fees.taker(self.name)

    # ------------------------------------------------------------------- REST

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        """One polite GET. Calls to the same venue are spaced out."""
        async with self._rest_lock:
            wait = self._last_rest + self.rest_min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            async with httpx.AsyncClient(
                base_url=self.rest_url, headers={"User-Agent": USER_AGENT}, timeout=15.0
            ) as client:
                response = await client.get(path, params=params)
            self._last_rest = time.monotonic()
        response.raise_for_status()
        return loads(response.content)

    async def list_markets(self) -> list[Symbol]:
        """Every market the venue lists as tradable right now."""
        raise NotImplementedError

    async def fetch_book(self, symbol: Symbol, depth: int = 25) -> OrderBook:
        """One REST snapshot of a book."""
        raise NotImplementedError

    # -------------------------------------------------------------- WebSocket

    def native(self, symbol: Symbol) -> str:
        """The venue's own name for a market."""
        raise NotImplementedError

    def stream_url(self, symbols: Sequence[Symbol]) -> str:
        return self.ws_url

    def subscribe_messages(self, symbols: Sequence[Symbol]) -> list[str]:
        return []

    def handle_message(self, raw: str, ts_ms: int) -> list[Event]:
        """Parse one frame, update local books, return the events it produced."""
        raise NotImplementedError

    def reset_state(self) -> None:
        self._books.clear()
        self._last_emit.clear()

    def _emit(self, symbol: Symbol, ts_ms: int, force: bool = False) -> list[Event]:
        """Book event for `symbol`, unless one was sent a moment ago."""
        if not force and ts_ms - self._last_emit.get(symbol, 0) < self.emit_interval_ms:
            return []
        self._last_emit[symbol] = ts_ms
        return [self._books[symbol].top(self.name, symbol, self.depth, ts_ms)]

    async def _heartbeat(self, ws: ClientConnection) -> None:
        while self.heartbeat_text is not None:
            await asyncio.sleep(self.heartbeat_interval)
            await ws.send(self.heartbeat_text)

    async def stream(self, symbols: Sequence[Symbol]) -> AsyncIterator[Event]:
        """Live books for `symbols`. Reconnects for ever, waiting longer after each failure."""
        backoff = self.backoff_start
        while True:
            self.reset_state()
            beat: asyncio.Task[None] | None = None
            detail = "closed"
            try:
                async with connect(
                    self.stream_url(symbols), max_size=None, open_timeout=15,
                    user_agent_header=USER_AGENT,
                ) as ws:  # fmt: skip
                    for message in self.subscribe_messages(symbols):
                        await ws.send(message)
                    beat = asyncio.create_task(self._heartbeat(ws))
                    yield StatusEvent(self.name, True, now_ms(), "connected")
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), self.silence_timeout)
                        text = raw if isinstance(raw, str) else raw.decode()
                        for event in self.handle_message(text, now_ms()):
                            backoff = (
                                self.backoff_start
                            )  # real data arrived, so the link is healthy
                            yield event
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # any network or parse error: drop and reconnect
                detail = type(exc).__name__
            finally:
                if beat is not None:
                    beat.cancel()
            self.reconnects += 1
            yield StatusEvent(self.name, False, now_ms(), detail)
            await asyncio.sleep(backoff + random.uniform(0, 0.5))
            backoff = min(backoff * 2, 30.0)
