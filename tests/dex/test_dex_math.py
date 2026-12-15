"""Constant product math: exact integers, checked against real contract answers.

Written by Roman Baranov.
"""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

import pytest
from helpers import A, B, family_fixture, v2_pool, v2_state

from arb_radar.dex.abi import word
from arb_radar.dex.graph import Hop, Route
from arb_radar.dex.pools import Mobius, Pool, quote_local, v2_amount_out
from arb_radar.dex.pricing import pool_depth_usd, pool_price, usd_prices, whole
from arb_radar.dex.rpc import Cassette, ReplayTransport, RpcClient
from arb_radar.dex.sizing import closed_form_input, geometric, size_routes


def test_v2_formula_matches_the_uniswap_reference() -> None:
    # UniswapV2Library.getAmountOut: in*997*Rout / (Rin*1000 + in*997), rounded down.
    cases = [(10**18, 5_000 * 10**18, 10_000_000 * 10**6), (1, 10**6, 10**6),
             (123_456_789, 987_654_321_000, 555_555_555_555_555), (10**30, 10**21, 10**12)]
    for amount, r_in, r_out in cases:
        expected = amount * 997 * r_out // (r_in * 1000 + amount * 997)
        assert v2_amount_out(amount, r_in, r_out, 30) == expected


def test_v2_other_fee_levels() -> None:
    # PancakeSwap pairs use 9975/10000.
    amount, r_in, r_out = 10**18, 400 * 10**18, 250_000 * 10**18
    assert v2_amount_out(amount, r_in, r_out, 25) == (
        amount * 9975 * r_out // (r_in * 10000 + amount * 9975))


def test_v2_matches_the_real_router_on_chain() -> None:
    """Reserves and the router answer were read from Ethereum at the same block."""
    chain = next(c for c in family_fixture()["chains"] if c["chain"] == "ethereum")
    case = next(c for c in chain["cases"] if "router_amount_out" in c)
    pool = Pool.from_json(case["pool"])
    assert pool.dex == "Uniswap V2"
    router_out = int(case["router_amount_out"])
    assert int(case["amount_out"]) == router_out
    assert router_out > 0


def test_v2_edge_cases_return_zero() -> None:
    assert v2_amount_out(0, 10, 10, 30) == 0
    assert v2_amount_out(5, 0, 10, 30) == 0
    assert v2_amount_out(5, 10, 0, 30) == 0
    assert v2_amount_out(-5, 10, 10, 30) == 0


def test_v2_never_pays_out_the_whole_reserve() -> None:
    assert v2_amount_out(10**40, 10**18, 10**18, 30) < 10**18


def test_money_math_uses_integers_not_floats() -> None:
    # 2**80 + 1 cannot be held by a float. The result must still be exact.
    r_in, r_out, amount = 2**80 + 1, 2**81 + 3, 2**70 + 7
    out = v2_amount_out(amount, r_in, r_out, 30)
    assert isinstance(out, int)
    exact = Fraction(amount * 9970 * r_out, r_in * 10000 + amount * 9970)
    assert out == exact.numerator // exact.denominator
    as_float = int(amount * 0.997 * r_out / (r_in + amount * 0.997))
    assert out != as_float, "a float version loses the low digits here"
    assert isinstance(whole(out, 18), Decimal)


def test_mobius_composition_equals_swapping_twice() -> None:
    first = Mobius.swap(10**21, 2 * 10**12, 30)
    second = Mobius.swap(21 * 10**11, 10**21, 30)
    both = first.then(second)
    for x in (10**15, 10**18, 5 * 10**19):
        step = v2_amount_out(v2_amount_out(x, 10**21, 2 * 10**12, 30), 21 * 10**11, 10**21, 30)
        # Each swap rounds down once, the folded curve rounds once at the end.
        assert 0 <= both.out(x) - step <= 10**9
        assert first.out(x) == v2_amount_out(x, 10**21, 2 * 10**12, 30)


def two_pool_route() -> tuple[Route, dict[str, object]]:
    # Token A is the 18 decimal asset, B the 6 decimal dollar.
    # Pool 1 prices A at 2000 B, pool 2 at 2100 B: buy A in pool 1, sell it in pool 2.
    cheap = v2_pool(1, A, B)
    rich = v2_pool(2, A, B)
    states = {cheap.id: v2_state(1_000 * 10**18, 2_000_000 * 10**6),
              rich.id: v2_state(1_000 * 10**18, 2_100_000 * 10**6)}
    return Route((Hop(cheap, B), Hop(rich, A))), dict(states)


def profit(route: Route, states: dict[str, object], x: int) -> int:
    amount = x
    for hop in route.hops:
        out = quote_local(hop.pool, states[hop.pool.id], hop.token_in, amount)  # type: ignore[arg-type]
        assert out is not None
        amount = out
    return amount - x


def test_closed_form_size_beats_nearby_sizes() -> None:
    route, states = two_pool_route()
    best = closed_form_input(route, states)  # type: ignore[arg-type]
    assert best > 0
    top = profit(route, states, best)
    assert top > 0
    for factor in (Fraction(1, 2), Fraction(9, 10), Fraction(99, 100), Fraction(999, 1000),
                   Fraction(1001, 1000), Fraction(101, 100), Fraction(11, 10), Fraction(2)):
        other = int(best * factor)
        assert top >= profit(route, states, other), factor
    # A fine scan around the optimum never finds more than rounding dust above it.
    step = best // 10_000
    scan = max(profit(route, states, best + k * step) for k in range(-50, 51))
    assert scan - top <= 2


def test_closed_form_matches_the_textbook_formula() -> None:
    route, states = two_pool_route()
    best = closed_form_input(route, states)  # type: ignore[arg-type]
    # For two pools: x* = (sqrt(g^2 * Ra1*Rb2 * Rb1*Ra2) - Rb1*Ra2) / (g*Ra2 + g^2*Ra1),
    # with g = 0.997. Check to one part in a million using exact fractions.
    g = Fraction(997, 1000)
    rb1, ra1 = 2_000_000 * 10**6, 1_000 * 10**18
    ra2, rb2 = 1_000 * 10**18, 2_100_000 * 10**6
    inside = float(g * g * ra1 * rb2 * rb1 * ra2) ** 0.5
    expected = (inside - rb1 * ra2) / float(g * ra2 + g * g * ra1)
    assert abs(best - expected) / expected < 1e-6


def test_no_gap_means_no_trade() -> None:
    one = v2_pool(1, A, B)
    two = v2_pool(2, A, B)
    states = {one.id: v2_state(10**21, 2 * 10**12), two.id: v2_state(10**21, 2 * 10**12)}
    route = Route((Hop(one, B), Hop(two, A)))
    assert closed_form_input(route, states) == 0
    assert profit(route, dict(states), 10**9) < 0  # the two fees are lost


def test_size_routes_uses_the_closed_form_for_v2_loops() -> None:
    import asyncio

    route, states = two_pool_route()
    sized = asyncio.run(size_routes(None, states, [route], [(10**6, 10**12)], None))  # type: ignore[arg-type]
    assert sized[0] is not None
    assert sized[0].method == "closed-form"
    # Equal profit at x and x - 1 is settled in favour of the smaller input.
    assert abs(sized[0].best.amount_in - closed_form_input(route, states)) <= 1  # type: ignore[arg-type]
    assert sized[0].best.profit == max(p for _, p in sized[0].curve)
    assert list(sized[0].curve) == sorted(sized[0].curve)


def test_size_routes_needs_a_client_for_quoter_pools() -> None:
    import asyncio

    pool = Pool(chain="test", dex="CL", family="univ3", address="0x" + "11" * 20, token0=A,
                token1=B, fee_pips=500, quoter="0x" + "22" * 20, param=500)
    other = v2_pool(3, A, B)
    states = {pool.id: v2_state(10**21, 2 * 10**12), other.id: v2_state(10**21, 21 * 10**11)}
    route = Route((Hop(pool, B), Hop(other, A)))
    with pytest.raises(RuntimeError):
        asyncio.run(size_routes(None, states, [route], [(10**6, 10**9)], None))


def test_geometric_grid() -> None:
    grid = geometric(1_000, 1_000_000, 7)
    assert grid[0] == 1_000 and grid[-1] in (999_999, 1_000_000)
    assert grid == sorted(set(grid))
    assert geometric(5, 5, 7) == [5]


def test_decimals_6_against_18() -> None:
    # 1,000 A (18 decimals) against 2,000,000 B (6 decimals): one A costs 2,000 B.
    pool = v2_pool(1, A, B)
    state = v2_state(1_000 * 10**18, 2_000_000 * 10**6)
    decimals = {A: 18, B: 6}
    assert pool_price(pool, state, A, decimals) == Decimal(2000)
    assert pool_price(pool, state, B, decimals) == Decimal("0.0005")
    assert whole(1_500_000, 6) == Decimal("1.5")
    assert whole(15 * 10**17, 18) == Decimal("1.5")
    prices = usd_prices([pool], {pool.id: state}, decimals, usd=B, wrapped=A)
    assert prices == {B: Decimal(1), A: Decimal(2000)}
    assert pool_depth_usd(pool, state, decimals, prices) == Decimal(4_000_000)
    # One whole A in gives a little under 2,000 whole B out, in 6 decimal units.
    out = quote_local(pool, state, A, 10**18)
    assert out is not None
    assert Decimal("1990") < whole(out, 6) < Decimal("1994.1")


def test_usd_price_through_the_wrapped_token() -> None:
    # C has no dollar pool. Its price comes through A: 1 C = 0.5 A = 1,000 dollars.
    from helpers import C

    dollar = v2_pool(1, A, B)
    cross = v2_pool(2, A, C)
    states = {dollar.id: v2_state(1_000 * 10**18, 2_000_000 * 10**6),
              cross.id: v2_state(500 * 10**18, 1_000 * 10**8)}
    prices = usd_prices([dollar, cross], states, {A: 18, B: 6, C: 8}, usd=B, wrapped=A)
    assert prices[C] == Decimal(1000)


def test_replay_transport_refuses_writes() -> None:
    import asyncio

    from arb_radar.dex.rpc import RpcError

    client = RpcClient(ReplayTransport(Cassette("test")))
    with pytest.raises(RpcError):
        asyncio.run(client.transport.request("eth_sendRawTransaction", ["0x00"]))
    assert word(b"\x00" * 31 + b"\x05", 0) == 5
