"""The whole scan pipeline replayed from recorded RPC answers.

The bundled cassette holds a few real blocks of Ethereum and Base. Replaying it
runs discovery, state reads, candidate search, quoting, sizing and gas maths
with a fake RPC, so the result must be the same every time.

Written by Roman Baranov.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

import pytest

from arb_radar.dex.rpc import Cassette, load_cassettes
from arb_radar.dex.scanner import ChainScanner
from arb_radar.runtime import demo_cassette_path, replay_cassette

CASSETTES = {c.chain: c for c in load_cassettes(demo_cassette_path())}


def run(cassette: Cassette) -> tuple[list[dict[str, Any]], ChainScanner]:
    frames: list[dict[str, Any]] = []
    scanner = asyncio.run(replay_cassette(cassette, frames.append))
    return frames, scanner


@pytest.fixture(scope="module")
def replays() -> dict[str, tuple[list[dict[str, Any]], ChainScanner]]:
    return {chain: run(cassette) for chain, cassette in CASSETTES.items()}


def test_cassette_is_small_and_covers_two_chains() -> None:
    assert set(CASSETTES) == {"ethereum", "base"}
    assert demo_cassette_path().stat().st_size < 400_000


def test_replay_is_deterministic(replays: dict[str, Any]) -> None:
    for chain, cassette in CASSETTES.items():
        first = replays[chain][0]
        second, _ = run(cassette)
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True), chain
        assert len(first) >= 3


def test_frames_have_the_shape_the_dashboard_reads(replays: dict[str, Any]) -> None:
    for chain, (frames, scanner) in replays.items():
        blocks = [f["block"] for f in frames]
        assert blocks == sorted(set(blocks))
        for frame in frames:
            assert frame["type"] == "dex" and frame["chain"] == chain
            assert frame["pools_watched"] <= frame["pools_found"]
            assert frame["pools_watched"] > 20
            assert Decimal(frame["gas"]["native_usd"]) > 100  # ETH priced from a real pool
            assert Decimal(frame["gas"]["two_hop_usd"]) > 0
            assert frame["matrix"] and frame["graph"]["nodes"]
            assert frame["rpc"]["ok"] is True
        assert scanner.last_block == blocks[-1]


def test_discovery_found_every_family(replays: dict[str, Any]) -> None:
    eth = {p.family for p in replays["ethereum"][1].pools}
    base = {p.family for p in replays["base"][1].pools}
    assert eth == {"univ2", "univ3", "univ4"}
    assert base == {"univ2", "univ3", "univ4", "solidly", "slipstream"}


def test_net_is_gross_minus_gas(replays: dict[str, Any]) -> None:
    seen = 0
    for frames, _ in replays.values():
        for frame in frames:
            for opp in frame["opportunities"]:
                seen += 1
                gross, gas, net = (Decimal(opp[k]) for k in ("gross_usd", "gas_usd", "net_usd"))
                # Each figure is rounded for display on its own, so allow that much.
                assert abs(gross - gas - net) <= Decimal("0.00015")
                assert gross > 0, "a candidate is a route with profit before gas"
                assert opp["gas_units"] >= 85_000 + 2 * 50_000
                assert len(opp["hops"]) in (2, 3, 4)
                # The loop closes: each hop starts with the token the last one paid out.
                tokens = [h["token_in"] for h in opp["hops"]] + [opp["hops"][0]["token_in"]]
                assert [h["token_out"] for h in opp["hops"]] == tokens[1:]
                assert opp["blocks_alive"] >= 1 and opp["verdict"]
    assert seen > 0, "the recording contains candidates"


def test_recorded_candidates_did_not_beat_gas(replays: dict[str, Any]) -> None:
    """A fact about this recording, and the usual outcome."""
    nets = [Decimal(o["net_usd"]) for frames, _ in replays.values()
            for f in frames for o in f["opportunities"]]
    assert max(nets) < 0


def test_near_misses_are_ranked_and_below_break_even(replays: dict[str, Any]) -> None:
    for frames, _ in replays.values():
        for frame in frames:
            edges = [n["edge_bps"] for n in frame["near"]]
            assert edges == sorted(edges, reverse=True)
            assert all(e <= 0 for e in edges)


def test_lifetimes_come_from_the_tracker(replays: dict[str, Any]) -> None:
    frames, scanner = replays["ethereum"]
    episodes = scanner.tracker.closed + scanner.tracker.open_episodes()
    assert frames[-1]["stats"]["candidates"] == len(episodes)
    for ep in episodes:
        assert frames[0]["block"] <= ep.first_seen <= ep.last_seen <= frames[-1]["block"]
