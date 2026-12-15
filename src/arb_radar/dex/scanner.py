"""Per-block scan of one chain: snapshot, detect, size, subtract gas, track.

Written by Roman Baranov.

    eth_blockNumber
         |
         v
    snapshot at block N  (one Multicall3 batch: every pool, same block)
         |
         v
    marginal rates -> candidates (two-pool, cycles)        cheap, local
         |
         v
    exact quotes and best size for the top candidates      quoter eth_calls
         |
         v
    gross - gas = net  ->  tracker (blocks alive)  ->  frame for the UI

A frame is a plain JSON dict. The dashboard, the terminal view, the recorder
and the static demo all consume the same frames.
"""

from __future__ import annotations

import asyncio
import statistics
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..tracker import Episode, Observation, Tracker
from .abi import enc_address, selector, word
from .discovery import pools_for_chain
from .gas import GasContext, l1_fee_call, l1_wei_per_byte, route_gas
from .graph import Candidate, Route, cycle_candidates, marginal_rate, two_pool_candidates
from .pools import (
    Pool,
    PoolState,
    parse_quote,
    parse_state,
    quote_call,
    sort_tokens,
    state_calls,
)
from .pricing import pool_depth_usd, pool_price, usd_prices, whole
from .registry import Chain, Registry, Token
from .rpc import RpcClient, RpcError, RpcHealth
from .sizing import Sized, quote_routes, size_routes

HISTORY = 60  # blocks kept for the small charts
LIFETIME_BUCKETS = ((1, 1, "1"), (2, 3, "2-3"), (4, 7, "4-7"), (8, 15, "8-15"),
                    (16, 31, "16-31"), (32, 10**9, "32+"))


@dataclass
class ScanConfig:
    """Tunable parts of a scan."""

    min_pool_usd: Decimal = Decimal(5000)  # liquidity floor per pool
    max_candidates: int = 6  # routes sized exactly per block
    near_misses: int = 8  # closest-to-break-even routes shown when nothing is open
    min_size_usd: Decimal = Decimal(1)
    max_size_usd: Decimal = Decimal(500000)
    grid_points: int = 7
    refine_rounds: int = 2
    max_hops: int = 4


def _q(value: Decimal, places: str = "0.0001") -> str:
    """Decimal to a short plain string for JSON."""
    return format(value.quantize(Decimal(places)), "f")


def summarise_episodes(episodes: Sequence[Episode]) -> dict[str, Any]:
    """The honest summary: how many candidates, how many beat gas, how long they live."""
    lifetimes = [max(e.lifetime, 1) for e in episodes]
    net_pos = [e for e in episodes if e.peak.get("net_usd", Decimal(-1)) > 0]
    best = max((e.peak.get("net_usd", Decimal(0)) for e in episodes), default=Decimal(0))
    hist = [{"label": label, "count": sum(1 for v in lifetimes if lo <= v <= hi)}
            for lo, hi, label in LIFETIME_BUCKETS]
    return {
        "candidates": len(episodes),
        "net_positive": len(net_pos),
        "survive_gas_pct": _q(Decimal(100 * len(net_pos)) / Decimal(len(episodes)), "0.1")
        if episodes else "0.0",
        "median_blocks": statistics.median(lifetimes) if lifetimes else 0,
        "max_blocks": max(lifetimes, default=0),
        "one_block": sum(1 for v in lifetimes if v <= 1),
        "best_net_usd": _q(best, "0.0001"),
        "best_gross_usd": _q(max((e.peak.get("gross_usd", Decimal(0)) for e in episodes),
                                 default=Decimal(0)), "0.0001"),
        "hist": hist,
    }


class ChainScanner:
    """Scans one chain block by block and produces frames."""

    def __init__(self, registry: Registry, chain: str, rpc: RpcClient,
                 config: ScanConfig | None = None, dex_names: frozenset[str] | None = None,
                 cache_dir: Path | None = None,
                 on_close: Callable[[Episode], None] | None = None) -> None:
        self.registry = registry
        self.chain: Chain = registry.chains[chain]
        self.rpc = rpc
        self.config = config or ScanConfig()
        self._dex_names = dex_names
        self._cache_dir = cache_dir
        self.tokens: dict[str, Token] = {t.address: t for t in registry.chain_tokens(chain)}
        self.decimals: dict[str, int] = {a: t.decimals for a, t in self.tokens.items()}
        self.usd = registry.token(chain, self.chain.usd).address
        self.wrapped = registry.token(chain, self.chain.wrapped).address
        # Loops start at the reference stablecoin if they can, then the native token.
        rest = sorted(a for a in self.tokens if a not in (self.usd, self.wrapped))
        self.priority: list[str] = [self.usd, self.wrapped, *rest]
        self.pools: list[Pool] = []
        self.all_pools = 0
        self.tracker = Tracker(on_close=on_close)
        self.last_block = 0
        self._history: dict[str, deque[dict[str, Any]]] = {}
        self._series: deque[dict[str, Any]] = deque(maxlen=HISTORY)
        self._floor_done = False

    # ---- setup -----------------------------------------------------------

    async def setup(self) -> None:
        """Discover pools (or load them from the disk cache)."""
        pools = await pools_for_chain(self.rpc, self.registry, self.chain.name,
                                      self._dex_names, self._cache_dir)
        self.pools = [p for p in pools if p.token0 in self.tokens and p.token1 in self.tokens]
        self.all_pools = len(self.pools)

    def symbol(self, token: str) -> str:
        return self.tokens[token].symbol

    # ---- one block -------------------------------------------------------

    async def snapshot(self, block: int) -> tuple[dict[str, PoolState], bytes | None]:
        """Read every pool at `block`. Also returns the rollup fee oracle answer."""
        calls: list[tuple[str, bytes]] = []
        spans: list[tuple[Pool, int, int]] = []
        for pool in self.pools:
            mine = state_calls(pool, self.decimals[pool.token0], self.decimals[pool.token1])
            spans.append((pool, len(calls), len(mine)))
            calls.extend(mine)
        extra = l1_fee_call(self.chain.l1_fee)
        if extra is not None:
            calls.append(extra)
        results = await self.rpc.multicall(calls, block)
        states: dict[str, PoolState] = {}
        for pool, start, count in spans:
            state = parse_state(pool, block, results[start:start + count],
                                self.decimals[pool.token0])
            if state is not None:
                states[pool.id] = state
        l1_data = results[-1][1] if extra is not None and results[-1][0] else None
        return states, l1_data

    async def scan_block(self, block: int) -> dict[str, Any]:
        """Run the whole pipeline for one block and return its frame."""
        cfg = self.config
        header = await self.rpc.block_header(block)
        priority_fee = await self.rpc.priority_fee()
        states, l1_data = await self.snapshot(block)
        prices = usd_prices(self.pools, states, self.decimals, self.usd, self.wrapped)
        if not self._floor_done:
            await self._apply_floor(states, prices, block)
        live = [p for p in self.pools if p.id in states]
        gas = GasContext(
            base_fee_wei=int(str(header.get("baseFeePerGas", "0x0")), 16),
            priority_fee_wei=priority_fee,
            native_usd=prices.get(self.wrapped, Decimal(0)),
            l1_wei_per_byte=l1_wei_per_byte(self.chain.l1_fee, l1_data) if l1_data else Decimal(0),
            l1_included=self.chain.l1_fee == "none" or l1_data is not None)

        two = two_pool_candidates(live, states, self.priority)
        cycles = cycle_candidates(live, states, self.priority, cfg.max_hops)
        ranked = sorted(two + cycles, key=lambda c: (-c.edge, c.route.key))
        positive = [c for c in ranked if c.edge > 1.0][:cfg.max_candidates]
        near = [c for c in ranked if c.edge <= 1.0][:cfg.near_misses]

        sized = await self._size(positive, states, prices, block)
        opportunities: list[dict[str, Any]] = []
        active: dict[str, Observation] = {}
        for cand, result in zip(positive, sized, strict=True):
            if result is None or result.best.profit <= 0:
                continue
            row, obs = self._opportunity(cand, result, states, prices, gas, block)
            opportunities.append(row)
            active[row["id"]] = obs
        self.tracker.observe(block, active)
        for row in opportunities:
            ep = self.tracker.get(row["id"])
            first = ep.first_seen if ep else block
            hist = self._history.setdefault(row["id"], deque(maxlen=HISTORY))
            hist.append({"block": block, "gross": row["gross_usd"], "gas": row["gas_usd"],
                         "net": row["net_usd"]})
            row["first_block"] = first
            row["blocks_alive"] = block - first + 1
            row["history"] = list(hist)
            row["verdict"] = self._verdict(row)
        for key in [k for k in self._history if k not in active]:
            del self._history[key]
        opportunities.sort(key=lambda r: -Decimal(r["net_usd"]))

        self.last_block = block
        episodes = self.tracker.closed + self.tracker.open_episodes()
        self._series.append({
            "block": block, "gas_gwei": _q(Decimal(gas.gas_price_wei).scaleb(-9), "0.000001"),
            "candidates": len(opportunities),
            "net_positive": sum(1 for r in opportunities if Decimal(r["net_usd"]) > 0),
            "best_net": opportunities[0]["net_usd"] if opportunities else None,
            "best_edge_bps": round(ranked[0].edge_bps, 2) if ranked else None})
        two_hop_gas = route_gas([("univ2", 0), ("univ3", 0)])
        health = getattr(self.rpc.transport, "health", None)
        return {
            "type": "dex", "chain": self.chain.name, "chain_id": self.chain.id,
            "explorer": self.chain.explorer, "usd_symbol": self.chain.usd,
            "block": block, "timestamp": int(str(header.get("timestamp", "0x0")), 16),
            "gas": {
                "base_gwei": _q(Decimal(gas.base_fee_wei).scaleb(-9), "0.000001"),
                "priority_gwei": _q(Decimal(gas.priority_fee_wei).scaleb(-9), "0.000001"),
                "native": self.chain.native, "native_usd": _q(gas.native_usd, "0.01"),
                "two_hop_usd": _q(gas.cost_usd(two_hop_gas, 2), "0.0001"),
                "l1_fee": self.chain.l1_fee, "l1_included": gas.l1_included},
            "pools_watched": len(live), "pools_found": self.all_pools,
            "dexes": sorted({p.dex for p in live}),
            "opportunities": opportunities,
            "near": [self._near_row(c, states) for c in near],
            "matrix": self._matrix(live, states, prices),
            "graph": self._graph(live, opportunities),
            "series": list(self._series),
            "stats": summarise_episodes(episodes),
            "rpc": health.as_dict() if isinstance(health, RpcHealth) else {},
        }

    # ---- helpers ---------------------------------------------------------

    async def _apply_floor(self, states: Mapping[str, PoolState],
                           prices: Mapping[str, Decimal], block: int) -> None:
        """Drop dust pools once, by the tokens the pool really holds.

        In-range liquidity is not enough for a concentrated pool: a dead pool can
        show a price and liquidity in one tick and hold almost nothing. So the
        floor uses balanceOf(pool) for both tokens. Fewer reads per block after.
        """
        sel = selector("balanceOf(address)")
        candidates = [p for p in self.pools if p.id in states]
        pools = [p for p in candidates if p.family != "univ4"]
        calls = [(token, sel + enc_address(p.address))
                 for p in pools for token in (p.token0, p.token1)]
        results = await self.rpc.multicall(calls, block) if calls else []
        kept: list[Pool] = await self._v4_floor(
            [p for p in candidates if p.family == "univ4"], prices, block)
        for i, pool in enumerate(pools):
            sides: list[Decimal] = []
            for j, token in enumerate((pool.token0, pool.token1)):
                ok, data = results[2 * i + j]
                if ok and len(data) >= 32 and token in prices:
                    sides.append(whole(word(data, 0), self.decimals[token]) * prices[token])
            if len(sides) == 2 and min(sides) * 2 >= self.config.min_pool_usd:
                kept.append(pool)
        order = {p.id: i for i, p in enumerate(self.pools)}
        self.pools = sorted(kept, key=lambda p: order[p.id])
        self._floor_done = True

    async def _v4_floor(self, pools: Sequence[Pool], prices: Mapping[str, Decimal],
                        block: int) -> list[Pool]:
        """Uniswap V4 pools hold no tokens themselves (one PoolManager holds all), so
        depth is tested with a quote: half the floor in must return at least half its
        value. A constant product pool exactly at the floor would return about half.
        """
        probes: list[tuple[Pool, int, Decimal]] = []
        half = self.config.min_pool_usd / 2
        for pool in pools:
            p0, p1 = prices.get(pool.token0), prices.get(pool.token1)
            if p0 and p1:
                amount = int(half / p0 * Decimal(10) ** self.decimals[pool.token0])
                probes.append((pool, amount, p1))
        if not probes:
            return []
        results = await self.rpc.multicall(
            [quote_call(pool, pool.token0, amount) for pool, amount, _ in probes],
            block, heavy=True)
        kept: list[Pool] = []
        for (pool, _, p1), (ok, data) in zip(probes, results, strict=True):
            quote = parse_quote(pool, ok, data)
            if quote and whole(quote.amount_out, self.decimals[pool.token1]) * p1 >= half / 2:
                kept.append(pool)
        return kept

    async def _size(self, cands: Sequence[Candidate], states: Mapping[str, PoolState],
                    prices: Mapping[str, Decimal], block: int) -> list[Sized | None]:
        cfg = self.config
        routes: list[Route] = []
        bounds: list[tuple[int, int]] = []
        for cand in cands:
            start = cand.route.start
            price = prices.get(start, Decimal(0))
            if price <= 0:
                bounds.append((1, 1))
            else:
                unit = Decimal(10) ** self.decimals[start] / price  # raw units per USD
                bounds.append((max(int(cfg.min_size_usd * unit), 1),
                               max(int(cfg.max_size_usd * unit), 2)))
            routes.append(cand.route)
        if not routes:
            return []
        # Profit is concave and zero at zero input, so a route that loses at the
        # smallest size loses at every size. One cheap probe round drops those.
        probes = await quote_routes(self.rpc, states,
                                    [(r, b[0]) for r, b in zip(routes, bounds, strict=True)],
                                    block)
        keep = [i for i, q in enumerate(probes) if q is not None and q.profit > 0]
        out: list[Sized | None] = [None] * len(routes)
        if keep:
            sized = await size_routes(self.rpc, states, [routes[i] for i in keep],
                                      [bounds[i] for i in keep], block,
                                      cfg.grid_points, cfg.refine_rounds)
            for i, item in zip(keep, sized, strict=True):
                out[i] = item
        return out

    def _hop_rows(self, route: Route, states: Mapping[str, PoolState],
                  amounts: Sequence[int] | None, prices: Mapping[str, Decimal]) -> list[
                      dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for i, hop in enumerate(route.hops):
            state = states[hop.pool.id]
            row: dict[str, Any] = {
                "dex": hop.pool.dex, "family": hop.pool.family, "variant": hop.pool.variant,
                "pool": hop.pool.address, "token_in": self.symbol(hop.token_in),
                "token_out": self.symbol(hop.token_out),
                "fee_bps": _q(Decimal(hop.pool.fee_pips) / 100, "0.01"),
                "depth_usd": _q(pool_depth_usd(hop.pool, state, self.decimals, prices), "1"),
                "reserve_in": _q(whole(
                    state.reserve0 if hop.token_in == hop.pool.token0 else state.reserve1,
                    self.decimals[hop.token_in]), "0.0001"),
                "reserve_out": _q(whole(
                    state.reserve1 if hop.token_in == hop.pool.token0 else state.reserve0,
                    self.decimals[hop.token_out]), "0.0001"),
                "virtual": hop.pool.family in ("univ3", "univ4", "slipstream"),
            }
            if amounts is not None:
                a_in, a_out = amounts[i], amounts[i + 1]
                row["amount_in"] = _q(whole(a_in, self.decimals[hop.token_in]), "0.000001")
                row["amount_out"] = _q(whole(a_out, self.decimals[hop.token_out]), "0.000001")
                # Price impact: how much worse than the marginal rate this size trades.
                marginal = Decimal(marginal_rate(hop.pool, state, hop.token_in))
                if a_in > 0 and marginal > 0:
                    impact = (Decimal(1) - Decimal(a_out) / Decimal(a_in) / marginal) * 10000
                    row["impact_bps"] = _q(max(impact, Decimal(0)), "0.01")
            rows.append(row)
        return rows

    def _opportunity(self, cand: Candidate, sized: Sized, states: Mapping[str, PoolState],
                     prices: Mapping[str, Decimal], gas: GasContext,
                     block: int) -> tuple[dict[str, Any], Observation]:
        route, best = sized.route, sized.best
        start = route.start
        dec = self.decimals[start]
        price = prices.get(start, Decimal(0))
        gross = whole(best.profit, dec) * price
        size = whole(best.amount_in, dec) * price
        units = route_gas([(h.pool.family, t) for h, t in zip(route.hops, best.ticks,
                                                              strict=True)])
        gas_usd = gas.cost_usd(units, len(route.hops))
        net = gross - gas_usd
        label = " > ".join([self.symbol(h.token_in) for h in route.hops] + [self.symbol(start)])
        row: dict[str, Any] = {
            "id": f"{self.chain.name}|{route.key}", "chain": self.chain.name,
            "kind": route.kind, "label": label, "block": block,
            "start": self.symbol(start), "method": sized.method,
            "edge_bps": round(cand.edge_bps, 2),
            "size": _q(whole(best.amount_in, dec), "0.000001"), "size_usd": _q(size, "0.01"),
            "gross": _q(whole(best.profit, dec), "0.00000001"),
            "gross_usd": _q(gross), "gas_units": units, "gas_usd": _q(gas_usd),
            "net_usd": _q(net),
            "gross_bps": _q(Decimal(best.profit * 10000) / Decimal(best.amount_in), "0.01"),
            "hops": self._hop_rows(route, states, best.amounts, prices),
            "curve": [[_q(whole(x, dec) * price, "0.01"), _q(whole(p, dec) * price)]
                      for x, p in sized.curve],
        }
        obs = Observation(kind=route.kind, label=label,
                          metrics={"gross_usd": gross, "gas_usd": gas_usd, "net_usd": net,
                                   "size_usd": size},
                          detail={"chain": self.chain.name,
                                  "dexes": ", ".join(h.pool.dex for h in route.hops)})
        return row, obs

    def _verdict(self, row: Mapping[str, Any]) -> str:
        net, gross = Decimal(row["net_usd"]), Decimal(row["gross_usd"])
        alive = int(row["blocks_alive"])
        if net <= 0:
            if gross < Decimal(row["gas_usd"]) / 10:
                return ("Gas costs many times the whole price gap. Net is negative at every "
                        "size, so nobody will ever close this gap.")
            return "Net is below gas at the best size. Not worth a transaction."
        if alive <= 1:
            return ("Net positive on paper in this block. Searcher bots that act inside the "
                    "block see this before any polling scanner does, so expect it to be gone "
                    "in the next block.")
        return (f"Net positive on paper for {alive} blocks. A gap that bots leave open usually "
                "means the quote cannot be executed as shown, not that it is free money.")

    def _near_row(self, cand: Candidate, states: Mapping[str, PoolState]) -> dict[str, Any]:
        route = cand.route
        return {
            "id": f"{self.chain.name}|{route.key}", "kind": route.kind,
            "label": " > ".join([self.symbol(h.token_in) for h in route.hops]
                                + [self.symbol(route.start)]),
            "edge_bps": round(cand.edge_bps, 2),
            "hops": [{"dex": h.pool.dex, "variant": h.pool.variant, "pool": h.pool.address,
                      "token_in": self.symbol(h.token_in), "token_out": self.symbol(h.token_out),
                      "fee_bps": _q(Decimal(h.pool.fee_pips) / 100, "0.01")}
                     for h in route.hops],
        }

    def _matrix(self, pools: Sequence[Pool], states: Mapping[str, PoolState],
                prices: Mapping[str, Decimal]) -> list[dict[str, Any]]:
        """Price of each pair on every pool, with the deviation from the deepest pool."""
        by_pair: dict[tuple[str, str], list[Pool]] = {}
        for pool in pools:
            by_pair.setdefault(sort_tokens(pool.token0, pool.token1), []).append(pool)
        out: list[dict[str, Any]] = []
        for (t0, t1), group in by_pair.items():
            if len(group) < 2:
                continue
            # Quote the pair in its higher-priority token, for example WETH in USDC.
            quote = t0 if self.priority.index(t0) < self.priority.index(t1) else t1
            base = t1 if quote == t0 else t0
            cells = []
            for pool in group:
                state = states[pool.id]
                cells.append((pool_depth_usd(pool, state, self.decimals, prices),
                              pool_price(pool, state, base, self.decimals), pool))
            cells.sort(key=lambda c: -c[0])
            ref = cells[0][1]
            out.append({
                "pair": f"{self.symbol(base)}/{self.symbol(quote)}",
                "depth_usd": _q(sum((c[0] for c in cells), Decimal(0)), "1"),
                "pools": [{"dex": pool.dex, "variant": pool.variant, "pool": pool.address,
                           "price": format(price.normalize() if price == 0 else
                                           price.quantize(Decimal(10) ** (
                                               price.adjusted() - 7)), "f"),
                           "dev_bps": _q((price / ref - 1) * 10000, "0.01"),
                           "fee_bps": _q(Decimal(pool.fee_pips) / 100, "0.01"),
                           "depth_usd": _q(depth, "1")}
                          for depth, price, pool in cells]})
        out.sort(key=lambda m: -Decimal(m["depth_usd"]))
        return out

    def _graph(self, pools: Sequence[Pool], opportunities: Sequence[Mapping[str, Any]]) -> dict[
            str, Any]:
        counts: dict[tuple[str, str], int] = {}
        for pool in pools:
            t0, t1 = sort_tokens(pool.token0, pool.token1)
            key = (self.symbol(t0), self.symbol(t1))
            counts[key] = counts.get(key, 0) + 1
        nodes = [self.symbol(t) for t in self.priority
                 if any(t in (p.token0, p.token1) for p in pools)]
        best = opportunities[0] if opportunities else None
        return {"nodes": nodes,
                "edges": [{"a": a, "b": b, "pools": n} for (a, b), n in sorted(counts.items())],
                "best": [[h["token_in"], h["token_out"]] for h in best["hops"]] if best else []}

    # ---- loop ------------------------------------------------------------

    async def run(self, on_frame: Callable[[dict[str, Any]], Awaitable[None] | None],
                  stop: asyncio.Event, max_blocks: int | None = None,
                  sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> int:
        """Poll for new blocks until stopped. Returns the number of blocks scanned."""
        if not self.pools:
            await self.setup()
        done = 0
        failures = 0
        while not stop.is_set() and (max_blocks is None or done < max_blocks):
            try:
                head = await self.rpc.block_number()
                if head > self.last_block:
                    frame = await self.scan_block(head)
                    result = on_frame(frame)
                    if result is not None:
                        await result
                    done += 1
                    failures = 0
            except RpcError:
                # Public nodes sometimes lag a block or rate limit. Back off and retry.
                failures += 1
                if max_blocks is not None and failures > 20:
                    break
                await sleep(min(2.0 * failures, 30.0))
                continue
            await sleep(self.chain.poll_seconds)
        return done
