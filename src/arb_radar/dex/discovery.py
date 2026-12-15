"""Finds the pools of each registry DEX for the curated token set.

Written by Roman Baranov.

    for every DEX, every token pair, every fee tier (or tick spacing, or
    stable flag):  factory.getPair / getPool  ->  pool address or zero

All lookups for a chain go out in a few Multicall3 requests. The result is
cached on disk so later runs start fast and stay gentle on public RPCs.
"""

from __future__ import annotations

import hashlib
import json
import time
from itertools import combinations
from pathlib import Path

from .abi import ZERO_ADDRESS, selector, word
from .pools import (
    Pool,
    discovery_calls,
    fee_call,
    fee_from_result,
    fee_label,
    pool_address_from,
    sort_tokens,
    v4_pool_id,
    variant_label,
)
from .registry import Dex, Registry, Token
from .rpc import RpcClient

CACHE_TTL_SECONDS = 24 * 3600


async def discover_pools(rpc: RpcClient, tokens: list[Token], dexes: list[Dex],
                         block: int | None = None, wrapped: str = "") -> list[Pool]:
    """Ask every factory for every pair. Pools are returned in a stable order."""
    v4_pools = await _discover_v4(rpc, tokens, [d for d in dexes if d.family == "univ4"],
                                  wrapped, block)
    dexes = [d for d in dexes if d.family != "univ4"]
    lookups: list[tuple[Dex, str, str, int, bool]] = []
    calls: list[tuple[str, bytes]] = []
    for dex in dexes:
        for ta, tb in combinations(tokens, 2):
            t0, t1 = sort_tokens(ta.address, tb.address)
            for call, param, stable in discovery_calls(dex, t0, t1):
                lookups.append((dex, t0, t1, param, stable))
                calls.append(call)
    if not calls:
        return v4_pools
    results = await rpc.multicall(calls, block)
    found: list[tuple[Dex, str, str, int, bool, str]] = []
    for (dex, t0, t1, param, stable), (ok, data) in zip(lookups, results, strict=True):
        address = pool_address_from(data) if ok else None
        if address is not None:
            found.append((dex, t0, t1, param, stable, address))
    fee_calls: list[tuple[int, tuple[str, bytes]]] = []
    for i, f in enumerate(found):
        extra = fee_call(f[0], f[5], f[4])
        if extra is not None:
            fee_calls.append((i, extra))
    fee_results = await rpc.multicall([c for _, c in fee_calls], block) if fee_calls else []
    fee_data: dict[int, bytes | None] = {
        i: (data if ok and data else None)
        for (i, _), (ok, data) in zip(fee_calls, fee_results, strict=True)}
    pools: list[Pool] = []
    for i, (dex, t0, t1, param, stable, address) in enumerate(found):
        if i in fee_data and fee_data[i] is None:
            continue  # fee could not be read, so the pool cannot be quoted safely
        fee = fee_from_result(dex, param, fee_data.get(i))
        pools.append(Pool(chain=dex.chain, dex=dex.name, family=dex.family, address=address,
                          token0=t0, token1=t1, fee_pips=fee,
                          variant=variant_label(dex, param, stable, fee), quoter=dex.quoter,
                          param=param, stable=stable))
    pools.extend(v4_pools)
    pools.sort(key=lambda p: (p.dex, p.token0, p.token1, p.param, p.stable, p.address))
    return pools


async def _discover_v4(rpc: RpcClient, tokens: list[Token], dexes: list[Dex], wrapped: str,
                       block: int | None) -> list[Pool]:
    """Uniswap V4 has no factory lookup. Derive the ids of the standard pools and
    keep those that the StateView contract reports as initialised.

    Only pools with no hooks are considered. A hook can change swap behaviour in
    ways a generic scanner cannot model, so those pools are left out.
    """
    found: list[Pool] = []
    for dex in dexes:
        guesses: list[Pool] = []
        for ta, tb in combinations(tokens, 2):
            # Try the pair as listed, and with native ETH in place of the wrapped token.
            variants = [(ta.address, tb.address)]
            if wrapped in (ta.address, tb.address):
                variants.append(tuple(ZERO_ADDRESS if t == wrapped else t  # type: ignore[arg-type]
                                      for t in (ta.address, tb.address)))
            for ca, cb in variants:
                c0, c1 = sort_tokens(ca, cb)
                t0 = wrapped if c0 == ZERO_ADDRESS else c0
                t1 = wrapped if c1 == ZERO_ADDRESS else c1
                for fee, spacing in zip(dex.fee_tiers, dex.tick_spacings, strict=True):
                    label = fee_label(fee) + (" native" if ZERO_ADDRESS in (c0, c1) else "")
                    guesses.append(Pool(
                        chain=dex.chain, dex=dex.name, family="univ4",
                        address=v4_pool_id(c0, c1, fee, spacing), token0=t0, token1=t1,
                        fee_pips=fee, variant=label, quoter=dex.quoter, param=fee,
                        currency0=c0, currency1=c1, tick_spacing=spacing,
                        state_view=dex.state_view))
        if not guesses:
            continue
        sel = selector("getSlot0(bytes32)")
        results = await rpc.multicall(
            [(dex.state_view, sel + bytes.fromhex(g.address[2:])) for g in guesses], block)
        for guess, (ok, data) in zip(guesses, results, strict=True):
            if ok and len(data) >= 32 and word(data, 0) != 0:
                found.append(guess)
    return found


def default_cache_dir() -> Path:
    return Path.home() / ".cache" / "arb-radar"


def _cache_key(tokens: list[Token], dexes: list[Dex]) -> str:
    blob = json.dumps([[t.address for t in tokens],
                       [[d.name, d.factory, d.quoter, d.fee_tiers, d.tick_spacings, d.state_view]
                        for d in dexes]], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def load_cached(cache_dir: Path, chain: str, tokens: list[Token],
                dexes: list[Dex]) -> list[Pool] | None:
    path = cache_dir / f"pools-{chain}.json"
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if raw.get("key") != _cache_key(tokens, dexes):
        return None
    if time.time() - float(raw.get("saved", 0)) > CACHE_TTL_SECONDS:
        return None
    return [Pool.from_json(p) for p in raw["pools"]]


def save_cache(cache_dir: Path, chain: str, tokens: list[Token], dexes: list[Dex],
               pools: list[Pool]) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"pools-{chain}.json"
    path.write_text(json.dumps({"key": _cache_key(tokens, dexes), "saved": time.time(),
                                "pools": [p.to_json() for p in pools]}))


async def pools_for_chain(rpc: RpcClient, registry: Registry, chain: str,
                          dex_names: frozenset[str] | None = None,
                          cache_dir: Path | None = None) -> list[Pool]:
    """Pools for a chain, from the disk cache when it is fresh."""
    tokens = registry.chain_tokens(chain)
    dexes = registry.chain_dexes(chain, names=dex_names)
    if cache_dir is not None:
        cached = load_cached(cache_dir, chain, tokens, dexes)
        if cached is not None:
            return cached
    wrapped = registry.token(chain, registry.chains[chain].wrapped).address
    pools = await discover_pools(rpc, tokens, dexes, wrapped=wrapped)
    if cache_dir is not None:
        save_cache(cache_dir, chain, tokens, dexes, pools)
    return pools
