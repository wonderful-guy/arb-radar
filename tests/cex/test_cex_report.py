"""Tests for the summary and the lifetime histogram.

Written by Roman Baranov.
"""

from __future__ import annotations

from decimal import Decimal as D

from arb_radar.cex.report import histogram, summarise
from arb_radar.tracker import Episode


def episode(kind: str, life: int, net_small: str, survives_large: bool) -> Episode:
    return Episode(
        key=f"{kind}|{life}|{net_small}",
        kind=kind,
        label="test",
        first_seen=1000,
        last_seen=1000 + life,
        ended_at=1000 + life,
        samples=1,
        peak={
            "naive_bps": D(5),
            "net_bps@1000": D(net_small),
            "net_bps@10000": D(net_small) - 1,
            "filled@10000": D(1),
            "survives@10000": D(1 if survives_large else 0),
        },
    )


EPISODES = [
    episode("cross", 250, "-70", False),
    episode("cross", 250, "-60", False),
    episode("cross", 500, "-10", False),
    episode("cross", 4000, "1.5", False),
    episode("cross", 9000, "3.25", True),
    episode("tri", 750, "-25", False),
]


def test_summary_counts_the_funnel() -> None:
    out = summarise(EPISODES, 250)
    assert out["gross"] == 6
    assert out["survive_fees_1000"] == 2
    assert out["survive_fees_10000_full_fill"] == 1
    assert out["resolution_ms"] == 250
    assert out["median_lifetime_ms"] == 500
    assert out["p90_lifetime_ms"] == 9000
    assert out["max_lifetime_ms"] == 9000
    assert out["median_lifetime_ms_survivors"] == 4000
    assert out["best_peak_net_bps_1000"] == "3.25"
    assert out["by_kind"]["cross"]["gross"] == 5
    assert out["by_kind"]["tri"]["gross"] == 1
    assert out["by_kind"]["tri"]["survive_fees_1000"] == 0


def test_summary_of_nothing() -> None:
    out = summarise([], 250)
    assert out["gross"] == 0
    assert out["median_lifetime_ms"] is None
    assert out["best_peak_net_bps_1000"] is None


def test_histogram_buckets() -> None:
    buckets = histogram(EPISODES, (500, 1000, 5000))
    assert [b["label"] for b in buckets] == ["0-500 ms", "500-1000 ms", "1000-5000 ms", "5000+ ms"]
    assert [b["count"] for b in buckets] == [2, 2, 1, 1]
    assert [b["survivors"] for b in buckets] == [0, 0, 1, 1]
    assert sum(b["count"] for b in buckets) == len(EPISODES)
