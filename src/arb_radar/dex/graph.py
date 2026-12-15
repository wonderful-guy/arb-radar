"""Token graph, marginal rates and the candidate search.

Written by Roman Baranov.

A pool is two directed edges between its tokens. The edge rate is the marginal
price after the pool fee, so a loop whose rates multiply to more than 1 would
be profitable for a vanishingly small trade:

        r1          r2          r3
    A ------> B ------> C ------> A        r1 * r2 * r3 > 1  ?

Taking w = -log(rate) turns "product above 1" into "negative cycle", which
Bellman-Ford finds. Floats are used here on purpose: this step only picks
candidates. Every candidate is then quoted exactly with integers.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .pools import PIPS, Pool, PoolState, sort_tokens


@dataclass(frozen=True)
class Hop:
    """One swap: put token_in into pool, get the pool's other token."""

    pool: Pool
    token_in: str

    @property
    def token_out(self) -> str:
        return self.pool.other(self.token_in)


@dataclass(frozen=True)
class Route:
    """A closed loop of swaps that starts and ends in the same token."""

    hops: tuple[Hop, ...]

    @property
    def start(self) -> str:
        return self.hops[0].token_in

    @property
    def key(self) -> str:
        return self.start[2:8].lower() + ":" + ">".join(h.pool.id[2:10] for h in self.hops)

    @property
    def kind(self) -> str:
        return "2pool" if len(self.hops) == 2 else "cycle"

    def rotated(self, start: str) -> Route:
        """Same loop, started at another of its tokens."""
        for i, hop in enumerate(self.hops):
            if hop.token_in == start:
                return Route(self.hops[i:] + self.hops[:i])
        raise ValueError("token not on route")


@dataclass(frozen=True)
class Candidate:
    route: Route
    edge: float  # product of marginal rates after fees; above 1 means a gap exists

    @property
    def edge_bps(self) -> float:
        return (self.edge - 1.0) * 10000.0


def marginal_rate(pool: Pool, state: PoolState, token_in: str) -> float:
    """Raw units out per raw unit in for a tiny trade, after the pool fee."""
    keep = (PIPS - pool.fee_pips) / PIPS
    if token_in == pool.token0:
        return state.price_num / state.price_den * keep
    return state.price_den / state.price_num * keep


def route_edge(route: Route, states: Mapping[str, PoolState]) -> float:
    edge = 1.0
    for hop in route.hops:
        edge *= marginal_rate(hop.pool, states[hop.pool.id], hop.token_in)
    return edge


def _anchor(tokens: Sequence[str], priority: Sequence[str]) -> str:
    """Pick the start token: the first of the priority list that is on the loop."""
    for token in priority:
        if token in tokens:
            return token
    return min(tokens)


def two_pool_candidates(pools: Sequence[Pool], states: Mapping[str, PoolState],
                        priority: Sequence[str]) -> list[Candidate]:
    """Every ordered pair of pools on the same token pair, best edge first."""
    by_pair: dict[tuple[str, str], list[Pool]] = {}
    for pool in pools:
        if pool.id in states:
            by_pair.setdefault(sort_tokens(pool.token0, pool.token1), []).append(pool)
    out: list[Candidate] = []
    for (t0, t1), group in by_pair.items():
        start = _anchor((t0, t1), priority)
        other = t1 if start == t0 else t0
        for first in group:
            for second in group:
                if first.id == second.id:
                    continue
                route = Route((Hop(first, start), Hop(second, other)))
                out.append(Candidate(route, route_edge(route, states)))
    out.sort(key=lambda c: (-c.edge, c.route.key))
    return out


def best_edges(pools: Sequence[Pool],
               states: Mapping[str, PoolState]) -> dict[tuple[str, str], tuple[float, Pool]]:
    """Best marginal rate and its pool for every directed token pair."""
    best: dict[tuple[str, str], tuple[float, Pool]] = {}
    for pool in pools:
        state = states.get(pool.id)
        if state is None:
            continue
        for token_in in (pool.token0, pool.token1):
            key = (token_in, pool.other(token_in))
            rate = marginal_rate(pool, state, token_in)
            if key not in best or rate > best[key][0]:
                best[key] = (rate, pool)
    return best


def triangle_candidates(pools: Sequence[Pool], states: Mapping[str, PoolState],
                        priority: Sequence[str]) -> list[Candidate]:
    """All three-token loops over the best pool of each directed pair."""
    best = best_edges(pools, states)
    tokens = sorted({t for pair in best for t in pair})
    out: list[Candidate] = []
    for i, a in enumerate(tokens):
        for b in tokens[i + 1:]:
            for c in tokens[i + 1:]:
                if c == b:
                    continue
                legs = ((a, b), (b, c), (c, a))
                if any(leg not in best for leg in legs):
                    continue
                route = Route(tuple(Hop(best[leg][1], leg[0]) for leg in legs))
                route = route.rotated(_anchor((a, b, c), priority))
                out.append(Candidate(route, route_edge(route, states)))
    out.sort(key=lambda c: (-c.edge, c.route.key))
    return out


def negative_cycles(edges: Sequence[tuple[str, str, float, object]],
                    max_hops: int = 4) -> list[list[int]]:
    """Bellman-Ford negative cycle search.

    edges: (from, to, rate, tag). Returns cycles as lists of edge indexes, each
    with rate product above 1. Starts with distance 0 everywhere (a virtual
    source), relaxes n times, and walks predecessor links back from any node
    that still improved in the last pass.
    """
    nodes = sorted({e[0] for e in edges} | {e[1] for e in edges})
    weights = [-math.log(e[2]) if e[2] > 0 else math.inf for e in edges]
    dist = dict.fromkeys(nodes, 0.0)
    pred: dict[str, int] = {}
    changed: list[str] = []
    for _ in range(len(nodes)):
        changed = []
        for i, (src, dst, _, _) in enumerate(edges):
            if dist[src] + weights[i] < dist[dst] - 1e-12:
                dist[dst] = dist[src] + weights[i]
                pred[dst] = i
                changed.append(dst)
        if not changed:
            return []
    found: list[list[int]] = []
    seen: set[frozenset[int]] = set()
    for node in changed:
        cur = node
        for _ in range(len(nodes)):  # step back far enough to be inside the cycle
            cur = edges[pred[cur]][0]
        cycle: list[int] = []
        walk = cur
        while True:
            idx = pred[walk]
            cycle.append(idx)
            walk = edges[idx][0]
            if walk == cur or len(cycle) > len(nodes):
                break
        cycle.reverse()
        ident = frozenset(cycle)
        if walk != cur or ident in seen or len(cycle) > max_hops:
            continue
        if sum(weights[i] for i in cycle) < 0:
            seen.add(ident)
            found.append(cycle)
    return found


def cycle_candidates(pools: Sequence[Pool], states: Mapping[str, PoolState],
                     priority: Sequence[str], max_hops: int = 4) -> list[Candidate]:
    """Loops of three or more hops: Bellman-Ford hits plus all triangles."""
    best = best_edges(pools, states)
    edges = [(src, dst, rate, pool) for (src, dst), (rate, pool) in sorted(
        best.items(), key=lambda kv: kv[0])]
    out: dict[str, Candidate] = {}
    for cycle in negative_cycles(edges, max_hops):
        if len(cycle) < 3:
            continue  # two-hop loops belong to the two-pool detector
        hops = tuple(Hop(best[(edges[i][0], edges[i][1])][1], edges[i][0]) for i in cycle)
        route = Route(hops).rotated(_anchor([h.token_in for h in hops], priority))
        out[route.key] = Candidate(route, route_edge(route, states))
    for cand in triangle_candidates(pools, states, priority):
        out.setdefault(cand.route.key, cand)
    return sorted(out.values(), key=lambda c: (-c.edge, c.route.key))
