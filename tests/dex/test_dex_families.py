"""Discovery and quoting for every pool family, replayed from real RPC answers.

The fixture was recorded once from public nodes by scripts/record_fixtures.py.
Here a fake RPC serves the same answers, so nothing touches the network.

Written by Roman Baranov.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import pytest
from helpers import family_fixture

from arb_radar.dex.discovery import discover_pools, load_cached, save_cache
from arb_radar.dex.pools import (
    Pool,
    PoolState,
    parse_quote,
    parse_state,
    quote_call,
    quote_local,
    state_calls,
)
from arb_radar.dex.pricing import pool_price, whole
from arb_radar.dex.registry import load_registry
from arb_radar.dex.rpc import Cassette, ExecutionError, ReplayTransport, RpcClient

FIXTURE = family_fixture()
CASES = [(c["chain"], case) for c in FIXTURE["chains"] for case in c["cases"]]


def chain_data(chain: str) -> dict[str, Any]:
    return next(c for c in FIXTURE["chains"] if c["chain"] == chain)


def client(chain: str) -> RpcClient:
    return RpcClient(ReplayTransport(Cassette.from_json(chain_data(chain)["cassette"])))


def read_state(rpc: RpcClient, chain: str, pool: Pool, block: int,
               decimals: dict[str, int]) -> PoolState:
    """State of one pool. The recording read all pools in one batch, so replay does too."""
    pools = [Pool.from_json(p) for p in chain_data(chain)["pools"]]
    sizes = [len(state_calls(p, decimals[p.token0], decimals[p.token1])) for p in pools]
    calls = [c for p in pools for c in state_calls(p, decimals[p.token0], decimals[p.token1])]
    results = asyncio.run(rpc.multicall(calls, block))
    start = sum(sizes[:pools.index(pool)])
    state = parse_state(pool, block, results[start:start + sizes[pools.index(pool)]],
                        decimals[pool.token0])
    assert state is not None
    return state


def test_fixture_covers_every_family() -> None:
    assert {case["pool"]["family"] for _, case in CASES} == {
        "univ2", "univ3", "univ4", "solidly", "slipstream"}


@pytest.mark.parametrize("chain", ["ethereum", "base"])
def test_discovery_against_the_fake_rpc(chain: str) -> None:
    registry = load_registry()
    data = chain_data(chain)
    weth, usdc = registry.token(chain, "WETH"), registry.token(chain, "USDC")
    pools = asyncio.run(discover_pools(client(chain), [weth, usdc], registry.chain_dexes(chain),
                                       data["block"], weth.address))
    assert [p.to_json() for p in pools] == data["pools"]
    assert len(pools) >= 15
    for pool in pools:
        assert {pool.token0, pool.token1} == {weth.address, usdc.address}
        if pool.family == "univ4":
            # V4 sorts by currency, and native ETH (the zero address) always comes first.
            assert int(pool.currency0, 16) < int(pool.currency1, 16)
        else:
            assert int(pool.token0, 16) < int(pool.token1, 16)
        assert pool.fee_pips > 0
    families = {p.family for p in pools}
    assert {"univ2", "univ3", "univ4"} <= families
    if chain == "base":
        assert {"solidly", "slipstream"} <= families


def test_v4_discovery_finds_native_eth_pools() -> None:
    pools = [Pool.from_json(p) for p in chain_data("ethereum")["pools"]]
    native = [p for p in pools if p.family == "univ4" and "native" in p.variant]
    assert native, "the ETH/USDC V4 pools use native ETH, not WETH"
    for pool in native:
        assert pool.currency0 == "0x0000000000000000000000000000000000000000"
        assert len(pool.address) == 66  # a pool id, not a contract address


@pytest.mark.parametrize("chain, case", CASES,
                         ids=[f"{chain}-{case['pool']['family']}" for chain, case in CASES])
def test_quote_per_family_matches_the_recorded_chain_answer(chain: str,
                                                           case: dict[str, Any]) -> None:
    registry = load_registry()
    pool = Pool.from_json(case["pool"])
    rpc = client(chain)
    weth, usdc = registry.token(chain, "WETH"), registry.token(chain, "USDC")
    decimals = {weth.address: weth.decimals, usdc.address: usdc.decimals}
    state = read_state(rpc, chain, pool, case["block"], decimals)
    amount_in = int(case["amount_in"])
    local = quote_local(pool, state, case["token_in"], amount_in)
    if pool.family == "univ2":
        assert local is not None
        amount_out = local
    else:
        assert local is None, "only constant product pools are quoted locally"
        ok, data = asyncio.run(rpc.multicall([quote_call(pool, case["token_in"], amount_in)],
                                             case["block"], heavy=True))[0]
        quote = parse_quote(pool, ok, data)
        assert quote is not None
        amount_out = quote.amount_out
        if pool.family in ("univ3", "slipstream"):
            assert quote.ticks_crossed == case["ticks_crossed"]
    assert amount_out == int(case["amount_out"])
    # Independent check: a small trade must land just under the pool's own spot
    # price. This would catch swapped tokens, wrong decimals or a wrong fee unit.
    spot = pool_price(pool, state, weth.address, decimals)
    paid = whole(amount_out, usdc.decimals) / whole(amount_in, weth.decimals)
    fee = Decimal(pool.fee_pips) / Decimal(1_000_000)
    assert spot * (1 - fee) * Decimal("0.995") < paid <= spot * (1 - fee) * Decimal("1.0001")


def test_all_families_agree_on_the_price_of_eth() -> None:
    """Five different contracts, one asset. Their quotes must be within 2% of each other."""
    for data in FIXTURE["chains"]:
        outs = [int(case["amount_out"]) for case in data["cases"]]
        assert max(outs) / min(outs) < 1.02, data["chain"]


def test_a_reverted_quote_is_reported_not_raised() -> None:
    pool = Pool.from_json(next(c for _, c in CASES if c["pool"]["family"] == "univ3")["pool"])
    assert parse_quote(pool, False, b"") is None
    assert parse_quote(pool, True, b"\x00" * 64) is None  # too short for a V3 quoter answer


def test_unusable_state_is_none() -> None:
    pool = Pool.from_json(next(c for _, c in CASES if c["pool"]["family"] == "univ2")["pool"])
    assert parse_state(pool, 1, [(False, b"")], 18) is None
    assert parse_state(pool, 1, [(True, b"\x00" * 96)], 18) is None  # empty reserves


def test_missing_answers_fail_like_a_reverted_call() -> None:
    rpc = client("ethereum")
    with pytest.raises(ExecutionError):
        asyncio.run(rpc.call("0x" + "00" * 20, b"\x01\x02\x03\x04", 1))
    # Through Multicall the same thing becomes one failed entry, not an exception.
    assert asyncio.run(rpc.multicall([("0x" + "00" * 20, b"\x01")], 1)) == [(False, b"")]


def test_pool_cache_round_trip(tmp_path: Any) -> None:
    registry = load_registry()
    tokens = registry.chain_tokens("base")
    dexes = registry.chain_dexes("base")
    pools = [Pool.from_json(p) for p in chain_data("base")["pools"]]
    assert load_cached(tmp_path, "base", tokens, dexes) is None
    save_cache(tmp_path, "base", tokens, dexes, pools)
    assert load_cached(tmp_path, "base", tokens, dexes) == pools
    # A different DEX set must not reuse the file.
    assert load_cached(tmp_path, "base", tokens, dexes[:1]) is None
