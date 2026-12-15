"""Exact route quoting and the search for the best input size.

Written by Roman Baranov.

Profit as a function of input size rises, peaks and falls:

    profit
      |        .--*--.            * = optimum
      |     .-'       '-.
      |   .'             '.
      |--'-----------------'----- size
      0

Loops made only of constant product pools have a closed form (see
pools.Mobius). When a concentrated liquidity pool is involved the only
correct quote is the DEX's own quoter, so we search numerically: a coarse
geometric grid, then two rounds that zoom in around the best point. It is
ternary search run in parallel, so each round costs one batched eth_call
per hop instead of one request per probe.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from .graph import Route
from .pools import Mobius, PoolState, parse_quote, quote_call, quote_local
from .rpc import RpcClient


@dataclass(frozen=True)
class RouteQuote:
    """Exact amounts along a route for one input size."""

    amounts: tuple[int, ...]  # input, then the output of each hop
    ticks: tuple[int, ...]

    @property
    def amount_in(self) -> int:
        return self.amounts[0]

    @property
    def amount_out(self) -> int:
        return self.amounts[-1]

    @property
    def profit(self) -> int:
        return self.amounts[-1] - self.amounts[0]


@dataclass(frozen=True)
class Sized:
    """Result of the size search for one route."""

    route: Route
    best: RouteQuote
    curve: tuple[tuple[int, int], ...]  # (input, profit) points, sorted by input
    method: str  # "closed-form" or "grid"


async def quote_routes(rpc: RpcClient | None, states: Mapping[str, PoolState],
                       items: Sequence[tuple[Route, int]],
                       block: int | None) -> list[RouteQuote | None]:
    """Quote many (route, input) pairs. All hops at depth h go out in one batch."""
    amounts: list[list[int]] = [[amount] for _, amount in items]
    ticks: list[list[int]] = [[] for _ in items]
    alive = [amount > 0 for _, amount in items]
    depth = max((len(route.hops) for route, _ in items), default=0)
    for h in range(depth):
        remote: list[int] = []
        calls: list[tuple[str, bytes]] = []
        for i, (route, _) in enumerate(items):
            if not alive[i] or h >= len(route.hops):
                continue
            hop = route.hops[h]
            local = quote_local(hop.pool, states[hop.pool.id], hop.token_in, amounts[i][-1])
            if local is not None:
                amounts[i].append(local)
                ticks[i].append(0)
                alive[i] = local > 0
            else:
                remote.append(i)
                calls.append(quote_call(hop.pool, hop.token_in, amounts[i][-1]))
        if not calls:
            continue
        if rpc is None:
            raise RuntimeError("route needs an on-chain quote but no RPC client was given")
        results = await rpc.multicall(calls, block, heavy=True)
        for i, (ok, data) in zip(remote, results, strict=True):
            quote = parse_quote(items[i][0].hops[h].pool, ok, data)
            if quote is None or quote.amount_out == 0:
                alive[i] = False
            else:
                amounts[i].append(quote.amount_out)
                ticks[i].append(quote.ticks_crossed)
    return [RouteQuote(tuple(amounts[i]), tuple(ticks[i])) if alive[i] else None
            for i in range(len(items))]


def geometric(lo: int, hi: int, points: int) -> list[int]:
    """`points` integers from lo to hi, evenly spaced in ratio."""
    if lo >= hi or points < 2:
        return [max(lo, 1)]
    ratio = Decimal(hi) / Decimal(lo)
    out: list[int] = []
    for i in range(points):
        value = int(Decimal(lo) * ratio ** (Decimal(i) / Decimal(points - 1)))
        if not out or value > out[-1]:
            out.append(max(value, 1))
    return out


def is_constant_product(route: Route) -> bool:
    return all(hop.pool.family == "univ2" for hop in route.hops)


def closed_form_input(route: Route, states: Mapping[str, PoolState]) -> int:
    """Best input for a loop of constant product pools. 0 when there is no profit."""
    curve: Mobius | None = None
    for hop in route.hops:
        state = states[hop.pool.id]
        zero_in = hop.token_in == hop.pool.token0
        r_in, r_out = ((state.reserve0, state.reserve1) if zero_in
                       else (state.reserve1, state.reserve0))
        step = Mobius.swap(r_in, r_out, hop.pool.fee_pips // 100)
        curve = step if curve is None else curve.then(step)
    return curve.optimal_input() if curve is not None else 0


async def size_routes(rpc: RpcClient | None, states: Mapping[str, PoolState],
                      routes: Sequence[Route], bounds: Sequence[tuple[int, int]],
                      block: int | None, points: int = 9, rounds: int = 2) -> list[Sized | None]:
    """Find the profit-maximising input for each route.

    bounds gives (smallest, largest) input to consider per route, in raw units
    of the start token. Returns None for a route that cannot be quoted.
    """
    grids: list[list[int]] = [geometric(lo, hi, points) for lo, hi in bounds]
    seen: list[dict[int, RouteQuote]] = [{} for _ in routes]
    method = ["grid"] * len(routes)
    for i, route in enumerate(routes):
        if is_constant_product(route):
            best_x = closed_form_input(route, states)
            method[i] = "closed-form"
            if best_x > 0:
                grids[i].extend(x for x in (best_x - 1, best_x, best_x + 1) if x > 0)
    for round_no in range(rounds + 1):
        owners = [i for i in range(len(routes)) for x in grids[i] if x not in seen[i]]
        items = [(routes[i], x) for i in range(len(routes)) for x in grids[i] if x not in seen[i]]
        quotes = await quote_routes(rpc, states, items, block)
        for owner, (_, x), quote in zip(owners, items, quotes, strict=True):
            if quote is not None:
                seen[owner][x] = quote
        if round_no == rounds:
            break
        for i in range(len(routes)):
            grids[i] = []
            if method[i] == "closed-form" or not seen[i]:
                continue
            xs = sorted(seen[i])
            top = max(range(len(xs)), key=lambda k: seen[i][xs[k]].profit)
            lo = xs[max(top - 1, 0)]
            hi = xs[min(top + 1, len(xs) - 1)]
            grids[i] = [x for x in geometric(lo, hi, points) if x not in seen[i]]
    out: list[Sized | None] = []
    for i, route in enumerate(routes):
        if not seen[i]:
            out.append(None)
            continue
        xs = sorted(seen[i])
        best = max((seen[i][x] for x in xs), key=lambda q: (q.profit, -q.amount_in))
        out.append(Sized(route, best, tuple((x, seen[i][x].profit) for x in xs), method[i]))
    return out
