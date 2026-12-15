"""Turns tracked episodes into the honest summary: how many, how many survive, how long.

Written by Roman Baranov.

    gross episodes            top of book spread was positive at some point
      survive fees at $1k     net of taker fees, walking the books for $1,000
        survive at $10k       same at $10,000, and the books could fill all of it
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from ..tracker import Episode

DEFAULT_EDGES_MS = (250, 500, 1000, 2000, 5000, 10000, 30000)


def _percentile(values: Sequence[int], pct: int) -> int | None:
    """Nearest rank percentile on integers. No floats, no interpolation."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * pct // 100))  # ceil
    return ordered[rank - 1]


def _survives(ep: Episode, label: str) -> bool:
    return ep.peak.get(f"survives@{label}", Decimal(0)) > 0


def _block(episodes: Sequence[Episode], small: str, large: str) -> dict[str, Any]:
    lifetimes = [ep.lifetime for ep in episodes]
    winners = [ep for ep in episodes if ep.peak.get(f"net_bps@{small}", Decimal(-1)) > 0]
    best = max((ep.peak.get(f"net_bps@{small}", Decimal(-10000)) for ep in episodes), default=None)
    return {
        "gross": len(episodes),
        f"survive_fees_{small}": len(winners),
        f"survive_fees_{large}_full_fill": sum(1 for ep in episodes if _survives(ep, large)),
        "median_lifetime_ms": _percentile(lifetimes, 50),
        "p90_lifetime_ms": _percentile(lifetimes, 90),
        "max_lifetime_ms": max(lifetimes, default=None),
        "median_lifetime_ms_survivors": _percentile([ep.lifetime for ep in winners], 50),
        "p90_lifetime_ms_survivors": _percentile([ep.lifetime for ep in winners], 90),
        "best_peak_naive_bps": _fmt(max((ep.peak["naive_bps"] for ep in episodes), default=None)),
        f"best_peak_net_bps_{small}": _fmt(best),
    }


def _fmt(value: Decimal | None) -> str | None:
    return None if value is None else str(value.quantize(Decimal("0.01")))


def summarise(
    episodes: Sequence[Episode], resolution_ms: int, notionals: Sequence[int] = (1000, 10000)
) -> dict[str, Any]:
    """Counts and lifetimes for a set of episodes.

    `resolution_ms` is how often the detectors ran. Lifetimes cannot be finer than that.
    """
    small, large = str(notionals[0]), str(notionals[-1])
    out = _block(episodes, small, large)
    out["resolution_ms"] = resolution_ms
    out["by_kind"] = {
        kind: _block([ep for ep in episodes if ep.kind == kind], small, large)
        for kind in ("cross", "tri")
    }
    return out


def histogram(
    episodes: Sequence[Episode], edges_ms: Sequence[int] = DEFAULT_EDGES_MS
) -> list[dict[str, Any]]:
    """Lifetime buckets. The last bucket is open ended."""
    edges = sorted(edges_ms)
    buckets: list[dict[str, Any]] = []
    lo = 0
    for hi in edges:
        buckets.append({"lo": lo, "hi": hi, "label": f"{lo}-{hi} ms", "count": 0, "survivors": 0})
        lo = hi
    buckets.append({"lo": lo, "hi": None, "label": f"{lo}+ ms", "count": 0, "survivors": 0})
    for ep in episodes:
        for bucket in buckets:
            if bucket["hi"] is None or ep.lifetime < bucket["hi"]:
                bucket["count"] += 1
                if any(k.startswith("net_bps@") and v > 0 for k, v in ep.peak.items()):
                    bucket["survivors"] += 1
                break
    return buckets
