"""Record the small real-data fixtures used by the DEX tests. Written by Roman Baranov.

Development tool. It reads public RPC nodes (read-only calls) and writes
tests/dex/fixtures/family_quotes.json:

    for Ethereum and Base, for the WETH/USDC pair only
      1. discover pools on every verified DEX            (factory lookups)
      2. read each pool's state                          (reserves or slot0)
      3. quote one fixed input on one pool per family    (local math or quoter)
      4. on Ethereum also ask the Uniswap V2 router      (independent check)

Every raw answer goes into a cassette, so the tests replay the same calls with
no network and compare against the numbers written here.

    python scripts/record_fixtures.py
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path
from typing import Any

from arb_radar.dex.abi import enc_address, enc_uint, selector, word
from arb_radar.dex.discovery import discover_pools
from arb_radar.dex.pools import parse_quote, parse_state, quote_call, quote_local, state_calls
from arb_radar.dex.registry import load_registry
from arb_radar.dex.rpc import Cassette, HttpTransport, RecordingTransport, RpcClient, rpc_urls

OUT = Path(__file__).resolve().parent.parent / "tests" / "dex" / "fixtures" / "family_quotes.json"
CHAINS = ("ethereum", "base")
# Uniswap V2 Router02 on Ethereum.
# Source: https://docs.uniswap.org/contracts/v2/reference/smart-contracts/v2-deployments
UNISWAP_V2_ROUTER = "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D"


def router_call(amount_in: int, token_in: str, token_out: str) -> tuple[str, bytes]:
    """getAmountsOut(uint256,address[]) for a one hop path."""
    data = (selector("getAmountsOut(uint256,address[])") + enc_uint(amount_in) + enc_uint(0x40)
            + enc_uint(2) + enc_address(token_in) + enc_address(token_out))
    return (UNISWAP_V2_ROUTER, data)


async def record_chain(chain: str) -> dict[str, Any]:
    registry = load_registry()
    http = HttpTransport(rpc_urls(chain, registry.chains[chain].rpc))
    cassette = Cassette(chain, dt.datetime.now(dt.UTC).isoformat(timespec="seconds"))
    rpc = RpcClient(RecordingTransport(http, cassette))
    try:
        weth = registry.token(chain, "WETH")
        usdc = registry.token(chain, "USDC")
        decimals = {weth.address: weth.decimals, usdc.address: usdc.decimals}
        block = await rpc.block_number() - 2  # a little behind the head, so every node has it
        pools = await discover_pools(rpc, [weth, usdc], registry.chain_dexes(chain), block,
                                     weth.address)
        calls = [c for p in pools for c in state_calls(p, decimals[p.token0], decimals[p.token1])]
        results = await rpc.multicall(calls, block)
        states = {}
        pos = 0
        for pool in pools:
            n = len(state_calls(pool, decimals[pool.token0], decimals[pool.token1]))
            state = parse_state(pool, block, results[pos:pos + n], decimals[pool.token0])
            pos += n
            if state is not None:
                states[pool.id] = state
        amount_in = 10 ** 16  # 0.01 WETH, small enough for any live pool
        cases: list[dict[str, Any]] = []
        for family in ("univ2", "univ3", "univ4", "solidly", "slipstream"):
            live = [p for p in pools if p.family == family and p.id in states]
            if not live:
                continue
            if family == "univ2":  # the router check needs the Uniswap pair itself
                live = [p for p in live if p.dex == "Uniswap V2"] or live
            pool = max(live, key=lambda p: states[p.id].reserve0)
            local = quote_local(pool, states[pool.id], weth.address, amount_in)
            case: dict[str, Any] = {"chain": chain, "block": block, "pool": pool.to_json(),
                                    "token_in": weth.address, "amount_in": str(amount_in)}
            if local is not None:
                case["amount_out"] = str(local)
                if pool.dex == "Uniswap V2" and chain == "ethereum":
                    raw = await rpc.call(*router_call(amount_in, weth.address, usdc.address),
                                         block)
                    # Returns uint256[]: offset, length, then the amounts.
                    case["router_amount_out"] = str(word(raw, 3))
            else:
                ok, data = (await rpc.multicall([quote_call(pool, weth.address, amount_in)],
                                                block, heavy=True))[0]
                quote = parse_quote(pool, ok, data)
                if quote is None:
                    continue
                case["amount_out"] = str(quote.amount_out)
                case["ticks_crossed"] = quote.ticks_crossed
            cases.append(case)
        return {"chain": chain, "block": block, "pools": [p.to_json() for p in pools],
                "live_pools": len(states), "cases": cases, "cassette": cassette.to_json()}
    finally:
        await http.close()


async def main() -> None:
    chains = [await record_chain(chain) for chain in CHAINS]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"version": 1, "chains": chains}, separators=(",", ":")) + "\n")
    for item in chains:
        print(item["chain"], "block", item["block"], "pools", len(item["pools"]),
              "cases", [(c["pool"]["family"], c["amount_out"]) for c in item["cases"]])
    print("wrote", OUT, OUT.stat().st_size, "bytes")


if __name__ == "__main__":
    asyncio.run(main())
