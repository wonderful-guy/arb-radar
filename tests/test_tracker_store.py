"""Lifetime tracking and the SQLite store. Written by Roman Baranov."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from arb_radar.dex.scanner import summarise_episodes
from arb_radar.store import Store
from arb_radar.tracker import Episode, Observation, Tracker


def obs(net: str, gross: str = "1") -> Observation:
    return Observation("2pool", "USDC > WETH > USDC",
                       {"net_usd": Decimal(net), "gross_usd": Decimal(gross)}, {"pool": "0xabc"})


def test_episode_opens_updates_and_closes() -> None:
    closed: list[Episode] = []
    tracker = Tracker(on_close=closed.append)
    assert tracker.observe(100, {"k": obs("-0.5")}) == []
    tracker.observe(101, {"k": obs("0.2")})
    tracker.observe(102, {"k": obs("-0.1")})
    ep = tracker.get("k")
    assert ep is not None and ep.samples == 3
    assert ep.peak["net_usd"] == Decimal("0.2")   # the best value seen
    assert ep.last["net_usd"] == Decimal("-0.1")  # the latest value seen
    gone = tracker.observe(105, {})
    assert gone == closed and len(closed) == 1
    assert closed[0].first_seen == 100 and closed[0].last_seen == 102
    assert closed[0].ended_at == 105
    assert tracker.open_episodes() == [] and tracker.get("k") is None


def test_lifetime_counts_blocks_seen() -> None:
    tracker = Tracker()
    for block in (10, 11, 12):
        tracker.observe(block, {"a": obs("0")})
    tracker.observe(13, {})
    ep = tracker.closed[0]
    assert ep.lifetime == ep.ended_at - ep.first_seen == 3  # type: ignore[operator]


def test_a_gap_then_return_is_a_new_episode() -> None:
    tracker = Tracker()
    tracker.observe(1, {"a": obs("0")})
    tracker.observe(2, {})
    tracker.observe(3, {"a": obs("0")})
    assert len(tracker.closed) == 1 and len(tracker.open_episodes()) == 1
    assert tracker.close_all(4)[0].first_seen == 3
    assert len(tracker.closed) == 2


def episode(key: str, first: int, end: int, net: str, gross: str = "0.5") -> Episode:
    return Episode(key=key, kind="2pool", label=key, first_seen=first, last_seen=end - 1,
                   ended_at=end, samples=end - first,
                   peak={"net_usd": Decimal(net), "gross_usd": Decimal(gross)},
                   last={"net_usd": Decimal(net)}, detail={"hops": "2"})


def test_summary_is_honest_about_gas() -> None:
    episodes = [episode("a", 1, 2, "-0.04"), episode("b", 1, 4, "-0.01"),
                episode("c", 5, 45, "0.30", gross="0.90"), episode("d", 7, 8, "-0.02")]
    s = summarise_episodes(episodes)
    assert s["candidates"] == 4 and s["net_positive"] == 1
    assert s["survive_gas_pct"] == "25.0"
    assert s["one_block"] == 2 and s["max_blocks"] == 40
    assert s["median_blocks"] == 2.0
    assert s["best_net_usd"] == "0.3000" and s["best_gross_usd"] == "0.9000"
    assert sum(b["count"] for b in s["hist"]) == 4


def test_summary_of_nothing() -> None:
    s = summarise_episodes([])
    assert s["candidates"] == 0 and s["survive_gas_pct"] == "0.0" and s["median_blocks"] == 0


def frame(chain: str, block: int, nets: list[str]) -> dict[str, object]:
    return {"type": "dex", "chain": chain, "block": block, "timestamp": 1_800_000_000 + block,
            "gas": {"base_gwei": "0.5", "priority_gwei": "0.1"}, "pools_watched": 40,
            "opportunities": [{"net_usd": n} for n in nets], "near": []}


def test_store_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite"
    store = Store(path)
    store.save_episode("dex:base", episode("a", 1, 3, "-0.0123456789"))
    store.save_episode("dex:base", episode("b", 2, 9, "1.5"))
    store.save_episode("cex", episode("c", 1000, 1600, "-2"))
    store.save_block(frame("base", 1, ["-0.01", "0.2"]))
    store.save_block(frame("base", 2, []))
    store.save_block(frame("base", 2, ["-0.5"]))  # the same block again replaces the row
    store.save_book(1, "kraken", "BTC/USD", [["1", "2"]], [["3", "4"]])
    store.close()

    again = Store(path)
    by_domain = again.episodes()
    assert set(by_domain) == {"dex:base", "cex"}
    a = by_domain["dex:base"][0]
    assert a.peak["net_usd"] == Decimal("-0.0123456789")  # stored as text, no float drift
    assert isinstance(a.peak["net_usd"], Decimal)
    assert a.lifetime == 2 and a.detail == {"hops": "2"}
    assert list(again.episodes("dex")) == ["dex:base"]
    stats = again.block_stats()
    assert stats == [{"chain": "base", "blocks": 2, "first_block": 1, "last_block": 2,
                      "first_ts": 1_800_000_001, "last_ts": 1_800_000_002,
                      "candidate_sightings": 3, "net_positive_sightings": 1, "pools": 40}]
    assert again.book_count() == 1
    again.close()
