"""Gas accounting: units per route, price per unit, and the L2 data fee.

Written by Roman Baranov.

The unit costs are assumptions, not measurements of a real arbitrage contract.
They are the heuristic constants of the Uniswap smart order router:

  V2 single swap 135,000, each extra hop 50,000
    https://github.com/Uniswap/smart-order-router/blob/main/src/routers/alpha-router/gas-models/v2/v2-heuristic-gas-model.ts
  V3 hop 80,000, each initialized tick crossed 31,000
    https://github.com/Uniswap/smart-order-router/blob/main/src/routers/alpha-router/gas-models/gas-costs.ts

We split the V2 figure into a fixed 85,000 overhead (transaction base cost,
calldata, token transfers in and out) plus 50,000 per constant product hop,
and use 80,000 plus crossed ticks for a concentrated liquidity hop.

    gas units = 85,000 + sum(hop cost)
    cost wei  = units * (base fee + priority fee) + L1 data fee (rollups)
    cost USD  = cost wei / 1e18 * native token price from the WETH/USDC pool
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from .abi import enc_bytes, enc_uint, selector, word
from .keccak import keccak256

OVERHEAD_GAS = 85_000
V2_HOP_GAS = 50_000
V3_HOP_GAS = 80_000
V3_TICK_GAS = 31_000

# OP Stack GasPriceOracle predeploy (Base, OP Mainnet).
# Source: https://docs.optimism.io/stack/transactions/fees
OP_GAS_ORACLE = "0x420000000000000000000000000000000000000F"
# Arbitrum ArbGasInfo precompile.
# Source: https://docs.arbitrum.io/build-decentralized-apps/precompiles/reference
ARB_GAS_INFO = "0x000000000000000000000000000000000000006C"

# Assumed size of the signed transaction, in bytes.
TX_BYTES_BASE = 164
TX_BYTES_PER_HOP = 96
PROBE_BYTES = 356  # size of the sample we ask the OP oracle to price (two hops)


def hop_gas(family: str, ticks_crossed: int = 0) -> int:
    if family in ("univ3", "univ4", "slipstream"):
        return V3_HOP_GAS + V3_TICK_GAS * ticks_crossed
    return V2_HOP_GAS


def route_gas(hops: Sequence[tuple[str, int]]) -> int:
    """Gas units for a route. hops is (family, ticks crossed) per swap."""
    return OVERHEAD_GAS + sum(hop_gas(family, ticks) for family, ticks in hops)


def tx_bytes(hops: int) -> int:
    return TX_BYTES_BASE + TX_BYTES_PER_HOP * hops


def _probe_payload() -> bytes:
    """Bytes that do not compress, so the oracle prices them at full size."""
    out = b""
    seed = b"arb-radar"
    while len(out) < PROBE_BYTES:
        seed = keccak256(seed)
        out += seed
    return out[:PROBE_BYTES]


def l1_fee_call(model: str) -> tuple[str, bytes] | None:
    """The read that tells us what rollup data costs right now."""
    if model == "op":
        return (OP_GAS_ORACLE, selector("getL1Fee(bytes)") + enc_uint(0x20)
                + enc_bytes(_probe_payload()))
    if model == "arbitrum":
        return (ARB_GAS_INFO, selector("getPricesInWei()"))
    return None


def l1_wei_per_byte(model: str, data: bytes) -> Decimal:
    """Wei of L1 data fee per transaction byte, from the oracle answer."""
    if model == "op":
        return Decimal(word(data, 0)) / Decimal(PROBE_BYTES)
    if model == "arbitrum":
        # getPricesInWei returns (perL2Tx, perL1CalldataByte, perStorage, ...).
        return Decimal(word(data, 1))
    return Decimal(0)


@dataclass(frozen=True)
class GasContext:
    """Gas prices of one block."""

    base_fee_wei: int
    priority_fee_wei: int
    native_usd: Decimal
    l1_wei_per_byte: Decimal = Decimal(0)
    l1_included: bool = True

    @property
    def gas_price_wei(self) -> int:
        return self.base_fee_wei + self.priority_fee_wei

    def cost_wei(self, gas_units: int, hops: int) -> Decimal:
        return Decimal(gas_units * self.gas_price_wei) + self.l1_wei_per_byte * tx_bytes(hops)

    def cost_usd(self, gas_units: int, hops: int) -> Decimal:
        return self.cost_wei(gas_units, hops).scaleb(-18) * self.native_usd
