"""Candidate search on small hand-built token graphs. Written by Roman Baranov."""

from __future__ import annotations

import math

from helpers import A, B, C, D, v2_pool, v2_state

from arb_radar.dex.graph import (
    Hop,
    Route,
    best_edges,
    cycle_candidates,
    marginal_rate,
    negative_cycles,
    route_edge,
    triangle_candidates,
    two_pool_candidates,
)


def test_marginal_rate_includes_the_fee() -> None:
    pool = v2_pool(1, A, B, fee_bps=30)
    state = v2_state(1_000, 2_000)
    assert math.isclose(marginal_rate(pool, state, A), 2.0 * 0.997)
    assert math.isclose(marginal_rate(pool, state, B), 0.5 * 0.997)


def test_two_pool_candidates_rank_the_real_gap_first() -> None:
    cheap, rich, same = v2_pool(1, A, B), v2_pool(2, A, B), v2_pool(3, A, B)
    states = {cheap.id: v2_state(10**6, 2_000 * 10**6), rich.id: v2_state(10**6, 2_100 * 10**6),
              same.id: v2_state(10**6, 2_000 * 10**6)}
    cands = two_pool_candidates([cheap, rich, same], states, priority=[B])
    assert len(cands) == 6  # every ordered pair of the three pools
    top = cands[0]
    assert top.route.start == B
    assert [h.pool.id for h in top.route.hops] in ([cheap.id, rich.id], [same.id, rich.id])
    # 5% gap less two 0.30% fees is about 437 bps.
    assert 430 < top.edge_bps < 445
    assert cands[-1].edge < 1.0
    assert top.route.kind == "2pool"


def test_pools_without_state_are_ignored() -> None:
    one, two = v2_pool(1, A, B), v2_pool(2, A, B)
    assert two_pool_candidates([one, two], {one.id: v2_state(10, 10)}, [B]) == []


def test_bellman_ford_finds_the_planted_cycle() -> None:
    # A -> B -> C -> A multiplies to 1.05. Every other loop loses.
    edges = [("A", "B", 2.0, "ab"), ("B", "A", 0.49, "ba"),
             ("B", "C", 3.0, "bc"), ("C", "B", 0.33, "cb"),
             ("C", "A", 0.175, "ca"), ("A", "C", 5.6, "ac"),
             ("C", "D", 1.0, "cd"), ("D", "C", 0.99, "dc")]
    cycles = negative_cycles(edges)
    assert cycles, "the profitable loop must be found"
    for cycle in cycles:
        product = math.prod(edges[i][2] for i in cycle)
        assert product > 1.0
        # A cycle is closed: each edge starts where the previous one ended.
        for prev, cur in zip(cycle, cycle[1:] + cycle[:1], strict=True):
            assert edges[prev][1] == edges[cur][0]
    assert any({edges[i][3] for i in cycle} == {"ab", "bc", "ca"} for cycle in cycles)


def test_bellman_ford_reports_nothing_on_a_fair_market() -> None:
    edges = [("A", "B", 2.0 * 0.997, None), ("B", "A", 0.5 * 0.997, None),
             ("B", "C", 3.0 * 0.997, None), ("C", "B", 0.997 / 3.0, None),
             ("C", "A", 0.997 / 6.0, None), ("A", "C", 6.0 * 0.997, None)]
    assert negative_cycles(edges) == []


def test_bellman_ford_respects_the_hop_limit() -> None:
    # One loop of five hops with a 10% gain.
    names = ["A", "B", "C", "D", "E"]
    edges = [(names[i], names[(i + 1) % 5], 1.1 if i == 0 else 1.0, None) for i in range(5)]
    assert negative_cycles(edges, max_hops=4) == []
    assert len(negative_cycles(edges, max_hops=5)) == 1


def triangle() -> tuple[list[object], dict[str, object]]:
    # Prices: 1 A = 2 B, 1 B = 3 C, and A/C trades at 6.4 C instead of the fair 6.
    ab, bc, ac = v2_pool(1, A, B), v2_pool(2, B, C), v2_pool(3, A, C)
    states = {ab.id: v2_state(10**9, 2 * 10**9), bc.id: v2_state(10**9, 3 * 10**9),
              ac.id: v2_state(10**9, 64 * 10**8)}
    return [ab, bc, ac], dict(states)


def test_triangle_candidates_find_the_mispriced_leg() -> None:
    pools, states = triangle()
    cands = triangle_candidates(pools, states, priority=[C])  # type: ignore[arg-type]
    top = cands[0]
    assert top.route.kind == "cycle" and len(top.route.hops) == 3
    assert top.route.start == C
    # Fair value is 6, the pool pays 6.4: 6.67% less three 0.30% fees.
    assert 560 < top.edge_bps < 580
    assert math.isclose(top.edge, route_edge(top.route, states))  # type: ignore[arg-type]
    # The same triangle the other way round loses.
    assert cands[-1].edge < 1.0


def test_cycle_candidates_merge_search_and_triangles_without_duplicates() -> None:
    pools, states = triangle()
    extra = v2_pool(4, C, D)
    states[extra.id] = v2_state(10**9, 10**9)
    cands = cycle_candidates([*pools, extra], states, priority=[C])  # type: ignore[arg-type, list-item]
    keys = [c.route.key for c in cands]
    assert len(keys) == len(set(keys))
    assert cands[0].edge > 1.05
    assert all(len(c.route.hops) >= 3 for c in cands)


def test_best_edges_pick_the_better_pool_per_direction() -> None:
    low, high = v2_pool(1, A, B), v2_pool(2, A, B)
    states = {low.id: v2_state(1_000, 2_000), high.id: v2_state(1_000, 2_100)}
    best = best_edges([low, high], states)
    assert best[(A, B)][1].id == high.id  # selling A: the higher price wins
    assert best[(B, A)][1].id == low.id   # buying A: the lower price wins


def test_route_rotation_and_key() -> None:
    pools, _ = triangle()
    ab, bc, ac = pools
    route = Route((Hop(ab, A), Hop(bc, B), Hop(ac, C)))  # type: ignore[arg-type]
    turned = route.rotated(C)
    assert turned.start == C and len(turned.hops) == 3
    assert [h.token_in for h in turned.hops] == [C, A, B]
    assert turned.key != route.key
    assert route.hops[0].token_out == B
