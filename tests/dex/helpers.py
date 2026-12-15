"""Shared builders for the DEX tests. Written by Roman Baranov."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from arb_radar.dex.pools import Pool, PoolState

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# Made-up token addresses, sorted so that A < B < C < D like on chain.
# Route keys use the leading bytes of an address, so these differ at the front.
A = "0x0A" + "00" * 19
B = "0x0b" + "00" * 19
C = "0x0C" + "00" * 19
D = "0x0d" + "00" * 19


def v2_pool(n: int, token0: str, token1: str, fee_bps: int = 30, dex: str = "TestSwap") -> Pool:
    return Pool(chain="test", dex=dex, family="univ2", address=f"0x{n:08x}" + "00" * 16,
                token0=token0, token1=token1, fee_pips=fee_bps * 100, variant=f"{fee_bps / 100}%")


def v2_state(reserve0: int, reserve1: int, block: int = 1) -> PoolState:
    return PoolState(block, reserve0, reserve1, reserve1, reserve0)


def family_fixture() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / "family_quotes.json").read_text())
    return data
