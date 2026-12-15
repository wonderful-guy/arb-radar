"""Adapter parsing tests against payloads saved from the real public APIs.

Written by Roman Baranov.

The fixtures were captured on 2026-12-15. Long snapshots were cut to their
first levels to keep the files small. Nothing here opens a connection.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from arb_radar.cex.adapters import (
    BaseAdapter,
    BinanceUsAdapter,
    CoinbaseAdapter,
    ExchangeAdapter,
    KrakenAdapter,
    LocalBook,
    OkxAdapter,
    binanceus,
    build_adapters,
    coinbase,
    kraken,
    okx,
)
from arb_radar.cex.adapters import base as base_module
from arb_radar.cex.models import Event, OrderBook, StatusEvent, Symbol

FIXTURES = Path(__file__).parent / "fixtures"
BTC_USD = Symbol("BTC", "USD")
BTC_USDT = Symbol("BTC", "USDT")


def load(name: str) -> Any:
    return base_module.loads((FIXTURES / name).read_text(encoding="utf-8"))


def lines(name: str) -> list[str]:
    return [x for x in (FIXTURES / name).read_text(encoding="utf-8").splitlines() if x]


def feed(adapter: BaseAdapter, frames: list[str]) -> list[OrderBook]:
    adapter.emit_interval_ms = 0
    out: list[OrderBook] = []
    for i, frame in enumerate(frames):
        out.extend(e for e in adapter.handle_message(frame, 1000 + i) if isinstance(e, OrderBook))
    return out


def assert_sorted(book: OrderBook) -> None:
    bid_prices = [p for p, _ in book.bids]
    ask_prices = [p for p, _ in book.asks]
    assert bid_prices == sorted(bid_prices, reverse=True)
    assert ask_prices == sorted(ask_prices)
    assert all(isinstance(v, D) for level in book.bids + book.asks for v in level)
    assert all(size > 0 for _, size in book.bids + book.asks)
    assert book.usable


# ------------------------------------------------------------------- kraken


def test_kraken_markets() -> None:
    markets = kraken.parse_markets(load("kraken_assetpairs.json"))
    names = {str(m) for m in markets}
    assert {"BTC/USD", "ETH/USD", "ETH/BTC", "BTC/USDT", "USDT/USD", "DOGE/USD"} <= names
    assert not any("XBT" in n or "XDG" in n for n in names)


def test_kraken_rest_book() -> None:
    book = kraken.parse_rest_book(load("kraken_depth.json"), BTC_USD, 5, 7)
    assert book.exchange == "kraken" and book.symbol == BTC_USD and book.ts_ms == 7
    assert book.best_bid == D("44559.30000") and book.best_ask == D("44559.40000")
    assert len(book.bids) == 5 and len(book.asks) == 5
    assert_sorted(book)


def test_kraken_ws_snapshot_and_updates() -> None:
    adapter = KrakenAdapter(depth=10)
    books = feed(adapter, lines("kraken_ws.txt"))
    assert len(books) == 4  # one snapshot, three updates; status and ack are ignored
    first = books[0]
    assert first.symbol == BTC_USD
    # prices arrive as JSON numbers and must still be exact
    assert first.bids[0] == (D("44559.3"), D("0.92218479"))
    assert len(first.bids) == 10
    assert books[1].bids[0] == (D("44559.3"), D("1.32154608"))
    assert (D("44556.3"), D("1.16734080")) in books[3].bids
    for b in books:
        assert_sorted(b)
        assert len(b.bids) <= 10 and len(b.asks) <= 10


def test_kraken_subscribe_message() -> None:
    adapter = KrakenAdapter(depth=25)
    (message,) = adapter.subscribe_messages([BTC_USD, Symbol("ETH", "BTC")])
    assert json.loads(message) == {
        "method": "subscribe",
        "params": {"channel": "book", "symbol": ["BTC/USD", "ETH/BTC"], "depth": 25},
    }


# ----------------------------------------------------------------- coinbase


def test_coinbase_markets_skip_delisted() -> None:
    payload = load("coinbase_products.json")
    assert any(p["status"] != "online" for p in payload)
    markets = coinbase.parse_markets(payload)
    assert len(markets) == sum(1 for p in payload if p["status"] == "online")
    assert BTC_USD in markets


def test_coinbase_rest_book() -> None:
    book = coinbase.parse_rest_book(load("coinbase_book.json"), BTC_USD, 10, 1)
    assert book.best_bid == D("44558.28")
    assert len(book.bids) == 10
    assert_sorted(book)


def test_coinbase_ws_snapshot_and_changes() -> None:
    adapter = CoinbaseAdapter(depth=25)
    frames = lines("coinbase_ws.txt")
    books = feed(adapter, frames)
    assert len(books) == 3
    assert books[0].asks[0] == (D("44572.14"), D("0.75671157"))
    local = adapter._books[BTC_USD]
    # the last frame's changes must all be reflected in the local book
    for side, price, size in json.loads(frames[-1])["changes"]:
        levels = local.bids if side == "buy" else local.asks
        if D(size) == 0:
            assert D(price) not in levels
        else:
            assert levels[D(price)] == D(size)
    for b in books:
        assert len(b.bids) <= 25 and len(b.asks) <= 25
        bid_prices = [p for p, _ in b.bids]
        assert bid_prices == sorted(bid_prices, reverse=True)


def test_coinbase_change_before_snapshot_is_ignored() -> None:
    adapter = CoinbaseAdapter()
    assert adapter.handle_message(lines("coinbase_ws.txt")[2], 1) == []


def test_coinbase_error_frame_raises() -> None:
    with pytest.raises(ValueError):
        CoinbaseAdapter().handle_message('{"type":"error","message":"nope"}', 1)


# ---------------------------------------------------------------- binance.us


def test_binanceus_markets_skip_halted() -> None:
    payload = load("binanceus_exchangeinfo.json")
    markets = binanceus.parse_markets(payload)
    assert len(markets) == sum(1 for s in payload["symbols"] if s["status"] == "TRADING")
    assert BTC_USDT in markets and BTC_USD in markets


def test_binanceus_rest_book() -> None:
    book = binanceus.parse_book(load("binanceus_depth.json"), BTC_USDT, 5, 1)
    assert book.bids[0] == (D("44597.90000000"), D("0.00074000"))
    assert book.asks[0] == (D("44598.26000000"), D("0.00073000"))
    assert_sorted(book)


def test_binanceus_ws_partial_depth() -> None:
    adapter = BinanceUsAdapter(depth=25)
    url = adapter.stream_url([BTC_USDT])
    assert url == "wss://stream.binance.us:9443/stream?streams=btcusdt@depth20@100ms"
    books = feed(adapter, lines("binanceus_ws.txt"))
    assert len(books) == 2  # the middle frame is a command reply
    assert books[0].bids[0] == (D("44609.12000000"), D("0.01930000"))
    assert len(books[0].bids) == 20
    for b in books:
        assert_sorted(b)


# ----------------------------------------------------------------------- okx


def test_okx_markets() -> None:
    markets = okx.parse_markets(load("okx_instruments.json"))
    assert BTC_USDT in markets and Symbol("ETH", "BTC") in markets


def test_okx_rest_book() -> None:
    book = okx.parse_rest_book(load("okx_books.json"), BTC_USDT, 5, 1)
    assert book.asks[0] == (D("44598.1"), D("0.62377076"))
    assert book.bids[0] == (D("44598"), D("0.21082598"))
    assert_sorted(book)


def test_okx_rest_error_raises() -> None:
    with pytest.raises(ValueError):
        okx.parse_rest_book({"code": "51001", "msg": "bad", "data": []}, BTC_USDT, 5, 1)


def test_okx_ws_snapshot_and_update() -> None:
    adapter = OkxAdapter(depth=25)
    frames = lines("okx_ws.txt")
    assert adapter.handle_message("pong", 1) == []
    books = feed(adapter, frames)
    assert len(books) == 2  # notice and subscribe reply are ignored
    assert books[0].asks[0] == (D("44631.1"), D("0.46125476"))
    assert books[1].asks[0] == (D("44631.1"), D("0.2107"))
    for b in books:
        assert_sorted(b)
    (message,) = adapter.subscribe_messages([BTC_USDT])
    assert json.loads(message)["args"] == [{"channel": "books", "instId": "BTC-USDT"}]


# -------------------------------------------------------------------- shared


def test_local_book_apply_and_truncate() -> None:
    book = LocalBook()
    book.reset([(D(10), D(1)), (D(9), D(1)), (D(8), D(1))], [(D(11), D(1)), (D(12), D(1))])
    book.apply(True, D(9), D(0))
    book.apply(True, D("9.5"), D(2))
    book.apply(False, D(11), D(3))
    book.apply(False, D(99), D(0))  # removing an unknown level is fine
    top = book.top("x", BTC_USD, 2, 5)
    assert top.bids == ((D(10), D(1)), (D("9.5"), D(2)))
    assert top.asks == ((D(11), D(3)), (D(12), D(1)))
    book.truncate(1)
    assert list(book.bids) == [D(10)] and list(book.asks) == [D(11)]


def test_build_adapters() -> None:
    adapters = build_adapters(["kraken", "Coinbase", "binanceus", "okx"], depth=10)
    assert [a.name for a in adapters] == ["kraken", "coinbase", "binanceus", "okx"]
    assert all(isinstance(a, ExchangeAdapter) for a in adapters)
    assert adapters[0].taker_fee == D("0.0080")
    with pytest.raises(ValueError):
        build_adapters(["bybit"])


def test_native_names() -> None:
    assert KrakenAdapter().native(BTC_USD) == "BTC/USD"
    assert CoinbaseAdapter().native(BTC_USD) == "BTC-USD"
    assert BinanceUsAdapter().native(BTC_USDT) == "BTCUSDT"
    assert OkxAdapter().native(BTC_USDT) == "BTC-USDT"


class _FakeSocket:
    """Stands in for a WebSocket: plays a script, then fails like a dropped link."""

    def __init__(self, frames: list[str]) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []

    async def __aenter__(self) -> _FakeSocket:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def recv(self) -> str:
        if not self.frames:
            raise ConnectionError("dropped")
        return self.frames.pop(0)


def test_stream_reconnects_after_a_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = lines("kraken_ws.txt")
    sockets: list[_FakeSocket] = []

    def fake_connect(url: str, **kwargs: object) -> _FakeSocket:
        assert url == "wss://ws.kraken.com/v2"
        sockets.append(_FakeSocket(frames))
        return sockets[-1]

    monkeypatch.setattr(base_module, "connect", fake_connect)
    monkeypatch.setattr("arb_radar.cex.adapters.base.random.uniform", lambda a, b: 0.0)
    adapter = KrakenAdapter(depth=10)
    adapter.backoff_start = 0.001
    adapter.emit_interval_ms = 0

    async def run() -> list[Event]:
        seen: list[Event] = []
        async for event in adapter.stream([BTC_USD]):
            seen.append(event)
            if len(sockets) == 2 and isinstance(event, OrderBook):
                break
        return seen

    events = asyncio.run(run())
    statuses = [e for e in events if isinstance(e, StatusEvent)]
    assert [s.connected for s in statuses] == [True, False, True]
    assert statuses[1].detail == "ConnectionError"
    assert adapter.reconnects == 1
    assert sockets[0].sent and "subscribe" in sockets[0].sent[0]
    # after the reconnect the first book is a fresh snapshot, not a leftover
    assert isinstance(events[-1], OrderBook) and len(events[-1].bids) == 10
