"""Tape tests: exact round trip, thinning, and replay determinism on the bundled recording.

Written by Roman Baranov.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal as D
from pathlib import Path

from arb_radar.cex.engine import CexConfig, CexEngine
from arb_radar.cex.models import Event, OrderBook, StatusEvent, Symbol
from arb_radar.cex.report import summarise
from arb_radar.cex.tape import TapeWriter, decode, demo_tape_path, encode, read_tape, replay

BTC_USD = Symbol("BTC", "USD")


def book(ts: int, bid: str = "44597.90000000", size: str = "0.00074000") -> OrderBook:
    return OrderBook("kraken", BTC_USD, ((D(bid), D(size)),), ((D("44598.26"), D("1e-8")),), ts)


def test_round_trip_is_exact() -> None:
    original = book(1797324850002)
    copy = decode(encode(original))
    assert copy == original
    assert isinstance(copy, OrderBook)
    assert copy.asks[0][1] == D("0.00000001")
    line = encode(original)
    assert '"44597.9"' in line and '"0.00000001"' in line  # short text, same value
    status = StatusEvent("okx", False, 5, "ConnectionClosed")
    assert decode(encode(status)) == status


def test_writer_skips_unchanged_books_and_respects_depth(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl.gz"
    deep = OrderBook(
        "kraken", BTC_USD,
        tuple((D(100 - i), D(1)) for i in range(5)),
        tuple((D(101 + i), D(1)) for i in range(5)),
        10,
    )  # fmt: skip
    with TapeWriter(path, depth=2) as tape:
        assert tape.write(deep)
        assert not tape.write(OrderBook("kraken", BTC_USD, deep.bids, deep.asks, 20))
        # a change below the kept depth is not a change on the tape
        changed_deep = (*deep.bids[:4], (D(1), D(9)))
        assert not tape.write(OrderBook("kraken", BTC_USD, changed_deep, deep.asks, 30))
        assert tape.write(book(40))
        assert tape.write(StatusEvent("kraken", False, 50, "x"))
        assert tape.write(book(60))  # after a drop the same book is written again
    events = list(read_tape(path))
    assert [e.ts_ms for e in events] == [10, 40, 50, 60]
    first = events[0]
    assert isinstance(first, OrderBook) and len(first.bids) == 2 and len(first.asks) == 2


def test_writer_value_cap_keeps_only_the_levels_that_matter(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    bids = tuple((D(100 - i), D(10)) for i in range(10))
    asks = tuple((D(101 + i), D(10)) for i in range(10))
    with TapeWriter(path, depth=8, value_caps={"USD": D(2500)}) as tape:
        tape.write(OrderBook("kraken", BTC_USD, bids, asks, 1))
        tape.write(OrderBook("kraken", Symbol("ETH", "BTC"), bids, asks, 2))
    capped, uncapped = read_tape(path)
    assert isinstance(capped, OrderBook) and isinstance(uncapped, OrderBook)
    # 1000 + 990 + 980 passes 2500 on the third level
    assert len(capped.bids) == 3 and len(capped.asks) == 3
    assert len(uncapped.bids) == 8  # no cap for BTC quoted markets, depth applies


def test_writer_min_interval(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    with TapeWriter(path, min_interval_ms=500) as tape:
        times = (0, 100, 499, 500, 900, 1000)
        written = [tape.write(book(ts, bid=str(40000 + ts))) for ts in times]
    assert written == [True, False, False, True, False, True]
    assert len(list(read_tape(path))) == 3


def test_replay_feeds_events_in_order_and_can_stop(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl.gz"
    with TapeWriter(path) as tape:
        for ts in range(0, 50, 10):
            tape.write(book(ts, bid=str(40000 + ts)))
    seen: list[Event] = []
    assert asyncio.run(replay(path, seen.append)) == 5
    assert [e.ts_ms for e in seen] == [0, 10, 20, 30, 40]

    async def looped() -> list[int]:
        stop = asyncio.Event()
        out: list[int] = []

        def on_event(event: Event) -> None:
            out.append(event.ts_ms)
            if len(out) == 12:
                stop.set()

        await replay(path, on_event, speed=1000.0, stop=stop, loop=True)
        return out

    times = asyncio.run(looped())
    assert len(times) == 12
    assert times == sorted(times) and len(set(times)) == 12  # the clock never goes back


def _run_demo() -> CexEngine:
    engine = CexEngine(CexConfig())
    asyncio.run(replay(demo_tape_path(), engine.on_event))
    engine.finish()
    return engine


def test_demo_tape_is_small_and_real() -> None:
    path = demo_tape_path()
    assert path.exists()
    assert path.stat().st_size < 800_000
    events = list(read_tape(path))
    venues = {e.exchange for e in events}
    assert venues == {"kraken", "coinbase", "binanceus", "okx"}
    times = [e.ts_ms for e in events]
    assert times == sorted(times)
    assert 180_000 < times[-1] - times[0] < 400_000
    books = [e for e in events if isinstance(e, OrderBook)]
    assert all(b.bids and b.asks for b in books)
    assert {str(b.symbol) for b in books} >= {"BTC/USD", "BTC/USDT", "ETH/BTC", "USDT/USD"}


def test_demo_replay_is_deterministic() -> None:
    first, second = _run_demo(), _run_demo()

    def fingerprint(engine: CexEngine) -> list[tuple[object, ...]]:
        return [
            (e.key, e.first_seen, e.ended_at, e.samples, tuple(sorted(e.peak.items())))
            for e in engine.tracker.closed
        ]

    assert first.evaluations == second.evaluations > 100
    assert fingerprint(first) == fingerprint(second)
    assert first.snapshot() == second.snapshot()
    summary = summarise(first.tracker.closed, first.config.eval_interval_ms)
    assert summary == summarise(second.tracker.closed, second.config.eval_interval_ms)
    # the funnel can only narrow
    assert summary["gross"] >= summary["survive_fees_1000"]
    assert summary["survive_fees_1000"] >= summary["survive_fees_10000_full_fill"]
