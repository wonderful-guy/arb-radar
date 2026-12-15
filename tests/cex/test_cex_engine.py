"""Engine and lifetime tracking tests on a fake exchange made of hand-built books.

Written by Roman Baranov.
"""

from __future__ import annotations

import json
from decimal import Decimal as D

from arb_radar.cex.engine import CexConfig, CexEngine
from arb_radar.cex.models import Level, OrderBook, StatusEvent, Symbol


def book(exchange: str, symbol: str, bid: str, ask: str, ts: int, size: str = "1000") -> OrderBook:
    bids: tuple[Level, ...] = ((D(bid), D(size)),)
    asks: tuple[Level, ...] = ((D(ask), D(size)),)
    return OrderBook(exchange, Symbol.parse(symbol), bids, asks, ts)


def engine(**overrides: object) -> CexEngine:
    config = CexConfig(
        exchanges=("alpha", "beta"),
        symbols=("ABC/USD",),
        fees={"alpha": D("0.001"), "beta": D("0.001")},
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return CexEngine(config)


def test_episode_opens_and_closes_with_lifetime() -> None:
    eng = engine()
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 0))
    eng.on_event(book("beta", "ABC/USD", "101", "102", 10))  # too soon for a new evaluation
    assert eng.tracker.open_episodes() == []
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 250))
    (ep,) = eng.tracker.open_episodes()
    assert ep.key == "cross|ABC/USD|alpha>beta"
    assert ep.kind == "cross" and ep.first_seen == 250
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 500))
    eng.on_event(book("beta", "ABC/USD", "99.5", "100.5", 1000))  # the spread is gone
    assert eng.tracker.open_episodes() == []
    (closed,) = eng.tracker.closed
    assert closed.ended_at == 1000 and closed.lifetime == 750
    assert closed.samples == 2
    assert closed.peak["naive_bps"] == D(100)
    assert closed.peak["gross_bps@1000"] == D(100)
    assert D("79.8") < closed.peak["net_bps@1000"] < D("79.9")
    assert closed.peak["filled@10000"] == 1
    assert closed.peak["survives@10000"] == 1
    assert set(closed.peak) >= {
        "naive_bps", "gross_bps@1000", "net_bps@1000", "gross_bps@10000", "net_bps@10000",
        "filled@10000",
    }  # fmt: skip


def test_gross_episode_that_does_not_survive_fees() -> None:
    eng = engine(fees={"alpha": D("0.004"), "beta": D("0.004")})
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 0))
    eng.on_event(book("beta", "ABC/USD", "100.5", "102", 300))
    eng.finish()
    (ep,) = eng.tracker.closed
    assert ep.peak["naive_bps"] == D(50)
    assert ep.peak["net_bps@1000"] < 0
    assert ep.peak["survives@10000"] == 0


def test_thin_book_does_not_survive_at_large_size() -> None:
    eng = engine()
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 0, size="20"))
    eng.on_event(book("beta", "ABC/USD", "101", "102", 300, size="20"))
    eng.finish()
    (ep,) = eng.tracker.closed
    assert ep.peak["net_bps@1000"] > 0
    assert ep.peak["filled@10000"] == 0 and ep.peak["survives@10000"] == 0


def test_disconnect_drops_books_and_closes_episodes() -> None:
    eng = engine()
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 0))
    eng.on_event(book("beta", "ABC/USD", "101", "102", 300))
    assert len(eng.tracker.open_episodes()) == 1
    eng.on_event(StatusEvent("beta", False, 700, "ConnectionClosed"))
    assert eng.tracker.open_episodes() == []
    assert eng.tracker.closed[0].lifetime == 400
    assert eng.mid("beta", "ABC/USD") is None
    health = eng.snapshot()["health"]
    assert health["beta"]["connected"] is False and health["beta"]["books"] == 0
    eng.on_event(StatusEvent("beta", True, 800, "connected"))
    eng.on_event(StatusEvent("beta", False, 900, "x"))
    eng.on_event(StatusEvent("beta", True, 1000, "connected"))
    assert eng.snapshot()["health"]["beta"]["reconnects"] == 2


def test_silent_venue_is_ignored() -> None:
    eng = engine(stale_ms=1000)
    eng.on_event(book("beta", "ABC/USD", "101", "102", 0))
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 300))
    assert len(eng.tracker.open_episodes()) == 1
    # beta says nothing for two seconds, so its old price is not trusted any more
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 2300))
    assert eng.tracker.open_episodes() == []
    assert eng.snapshot()["cross"] == []


def test_triangle_episode_is_tracked() -> None:
    eng = CexEngine(CexConfig(exchanges=("x",), fees={"x": D("0.001")}))
    eng.on_event(book("x", "BTC/USD", "99", "100", 0, size="100000"))
    eng.on_event(book("x", "ETH/BTC", "0.09", "0.1", 1, size="100000"))
    eng.on_event(book("x", "ETH/USD", "10.2", "10.3", 300, size="100000"))
    (ep,) = eng.tracker.open_episodes()
    assert ep.key == "tri|x|USD>BTC>ETH>USD" and ep.kind == "tri"
    assert ep.peak["naive_bps"] == D(200)
    assert ep.peak["net_bps@10000"] > 0


def test_snapshot_shape_and_json() -> None:
    eng = engine()
    eng.on_event(book("alpha", "ABC/USD", "99", "100", 0))
    eng.on_event(book("beta", "ABC/USD", "101", "102", 300))
    snap = eng.snapshot()
    json.dumps(snap)  # must be plain JSON types
    assert set(snap) >= {"ts_ms", "cross", "triangles", "basis", "heatmap", "health"}
    assert snap["ts_ms"] == 300
    best, worst = snap["cross"]
    assert (best["buy"], best["sell"]) == ("alpha", "beta")
    assert D(best["quotes"][0]["net_bps"]) > 0 > D(worst["quotes"][0]["net_bps"])
    assert best["age_ms"] == 0 and worst["age_ms"] is None
    heat = snap["heatmap"]["ABC/USD"]
    assert heat["venues"] == ["alpha", "beta"]
    assert heat["net_bps"][0][0] is None and heat["net_bps"][1][1] is None
    assert heat["net_bps"][0][1] == best["quotes"][0]["net_bps"]
    assert snap["health"]["alpha"]["connected"] is True
    assert eng.mid("alpha", "ABC/USD") == D("99.5")
    assert eng.mid("alpha", "XYZ/USD") is None


def test_time_comes_from_events_only() -> None:
    """The same events give the same episodes, whenever they are fed."""

    def run() -> list[tuple[str, int, int | None, int]]:
        eng = engine()
        for ts in range(0, 5000, 100):
            eng.on_event(book("alpha", "ABC/USD", "99", "100", ts))
            bid = "101" if (ts // 1000) % 2 == 0 else "99.5"
            eng.on_event(book("beta", "ABC/USD", bid, "102", ts + 1))
        eng.finish()
        return [(e.key, e.first_seen, e.ended_at, e.samples) for e in eng.tracker.closed]

    first, second = run(), run()
    assert first == second
    assert len(first) == 3
