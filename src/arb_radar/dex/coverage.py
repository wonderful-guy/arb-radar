"""Coverage report: which listed DEXes the registry can read, by chain.

Written by Roman Baranov.

The list of DEXes and their 30 day volume comes from DefiLlama's public API
(no key). The registry says which of them we support. The share is "volume
on venues we can read", which is an upper bound on what is actually watched:
we only follow pools of the curated tokens, and for Uniswap V4 only pools
without hooks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from .registry import Registry

LLAMA_URL = ("https://api.llama.fi/overview/dexs/{chain}"
             "?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true")
LLAMA_ALL = ("https://api.llama.fi/overview/dexs"
             "?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true")
# Our chain name -> the name DefiLlama uses.
LLAMA_CHAINS = {"ethereum": "Ethereum", "base": "Base", "arbitrum": "Arbitrum", "bnb": "BSC",
                "polygon": "Polygon", "optimism": "OP Mainnet"}
# DefiLlama lists more than swap venues under "dexs". Only this category counts.
SWAP_CATEGORY = "Dexs"


@dataclass
class ChainCoverage:
    chain: str
    listed: int = 0  # swap venues with volume in the last 30 days
    total_volume: float = 0.0
    supported_volume: float = 0.0
    excluded_volume: float = 0.0  # prediction markets, cards, bridges and so on
    supported: list[tuple[str, float]] = field(default_factory=list)
    unsupported: list[tuple[str, float, str]] = field(default_factory=list)

    @property
    def share(self) -> float:
        return 100.0 * self.supported_volume / self.total_volume if self.total_volume else 0.0


def classify(registry: Registry, chain: str, protocols: list[dict[str, Any]]) -> ChainCoverage:
    """Split one chain's DefiLlama protocol list into supported and not."""
    ours = {name for dex in registry.chain_dexes(chain) for name in dex.llama}
    reasons = {name: u.reason for u in registry.unsupported for name in u.llama}
    cov = ChainCoverage(chain)
    for proto in protocols:
        volume = float(proto.get("total30d") or 0)
        if volume <= 0:
            continue
        name = str(proto.get("name", ""))
        if proto.get("category") != SWAP_CATEGORY:
            cov.excluded_volume += volume
            continue
        cov.listed += 1
        cov.total_volume += volume
        if name in ours:
            cov.supported_volume += volume
            cov.supported.append((name, volume))
        else:
            cov.unsupported.append((name, volume, reasons.get(name, "Not reviewed yet.")))
    cov.supported.sort(key=lambda x: -x[1])
    cov.unsupported.sort(key=lambda x: -x[1])
    return cov


async def fetch_coverage(registry: Registry, client: httpx.AsyncClient | None = None) -> tuple[
        list[ChainCoverage], dict[str, Any]]:
    """Pull the current lists and classify every supported chain."""
    own = client or httpx.AsyncClient(timeout=30.0)
    try:
        out: list[ChainCoverage] = []
        for chain in registry.chains:
            resp = await own.get(LLAMA_URL.format(chain=LLAMA_CHAINS[chain]))
            resp.raise_for_status()
            out.append(classify(registry, chain, resp.json()["protocols"]))
        resp = await own.get(LLAMA_ALL)
        resp.raise_for_status()
        protocols = resp.json()["protocols"]
        active = [p for p in protocols if float(p.get("total30d") or 0) > 0]
        swap = [p for p in active if p.get("category") == SWAP_CATEGORY]
        total = sum(float(p["total30d"]) for p in swap)
        overall = {
            "listed": len(protocols), "active": len(active), "swap_venues": len(swap),
            "swap_volume": total,
            "our_chains_volume": sum(c.total_volume for c in out),
            "supported_volume": sum(c.supported_volume for c in out),
        }
        return out, overall
    finally:
        if client is None:
            await own.aclose()
