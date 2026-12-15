"""Gas accounting. Written by Roman Baranov."""

from __future__ import annotations

from decimal import Decimal

from arb_radar.dex.abi import enc_uint, selector
from arb_radar.dex.gas import (
    ARB_GAS_INFO,
    OP_GAS_ORACLE,
    OVERHEAD_GAS,
    PROBE_BYTES,
    V2_HOP_GAS,
    V3_HOP_GAS,
    V3_TICK_GAS,
    GasContext,
    hop_gas,
    l1_fee_call,
    l1_wei_per_byte,
    route_gas,
    tx_bytes,
)


def test_per_hop_assumptions() -> None:
    assert (OVERHEAD_GAS, V2_HOP_GAS, V3_HOP_GAS, V3_TICK_GAS) == (85_000, 50_000, 80_000, 31_000)
    assert hop_gas("univ2") == hop_gas("solidly") == 50_000
    assert hop_gas("univ3") == hop_gas("univ4") == hop_gas("slipstream") == 80_000
    assert hop_gas("univ3", ticks_crossed=2) == 80_000 + 2 * 31_000
    assert hop_gas("univ2", ticks_crossed=5) == 50_000  # ticks mean nothing for V2


def test_route_gas_adds_overhead_once() -> None:
    assert route_gas([("univ2", 0), ("univ2", 0)]) == 185_000
    assert route_gas([("univ2", 0), ("univ3", 1)]) == 85_000 + 50_000 + 80_000 + 31_000
    assert route_gas([("univ3", 0)] * 3) == 85_000 + 240_000


def test_cost_is_base_fee_plus_tip_times_units() -> None:
    # 20 gwei base, 1 gwei tip, 185,000 units, ETH at 2,000 dollars.
    ctx = GasContext(base_fee_wei=20 * 10**9, priority_fee_wei=10**9, native_usd=Decimal(2000))
    assert ctx.gas_price_wei == 21 * 10**9
    assert ctx.cost_wei(185_000, hops=2) == Decimal(185_000 * 21 * 10**9)
    assert ctx.cost_usd(185_000, hops=2) == Decimal("7.77")


def test_rollup_data_fee_is_added_per_byte() -> None:
    ctx = GasContext(base_fee_wei=10**7, priority_fee_wei=0, native_usd=Decimal(2000),
                     l1_wei_per_byte=Decimal(10**9))
    l2_part = Decimal(185_000 * 10**7)
    l1_part = Decimal(10**9) * tx_bytes(2)
    assert ctx.cost_wei(185_000, hops=2) == l2_part + l1_part
    assert tx_bytes(3) - tx_bytes(2) == 96
    assert ctx.cost_usd(185_000, hops=3) > ctx.cost_usd(185_000, hops=2)


def test_gas_cost_is_decimal_not_float() -> None:
    ctx = GasContext(base_fee_wei=123_456_789, priority_fee_wei=1, native_usd=Decimal("1371.86"))
    cost = ctx.cost_usd(245_000, hops=2)
    assert isinstance(cost, Decimal)
    assert cost == Decimal(245_000 * 123_456_790).scaleb(-18) * Decimal("1371.86")


def test_l1_fee_calls_go_to_the_documented_contracts() -> None:
    assert l1_fee_call("none") is None
    op = l1_fee_call("op")
    arb = l1_fee_call("arbitrum")
    assert op is not None and arb is not None
    assert op[0] == OP_GAS_ORACLE and op[1][:4] == selector("getL1Fee(bytes)")
    assert arb == (ARB_GAS_INFO, selector("getPricesInWei()"))


def test_l1_fee_parsing() -> None:
    # OP oracle prices the whole probe. Arbitrum reports wei per calldata byte in word 1.
    assert l1_wei_per_byte("op", enc_uint(PROBE_BYTES * 1000)) == Decimal(1000)
    assert l1_wei_per_byte("arbitrum", enc_uint(5) + enc_uint(77) + enc_uint(9)) == Decimal(77)
    assert l1_wei_per_byte("none", b"") == Decimal(0)
