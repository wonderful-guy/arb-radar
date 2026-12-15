"""On-chain sanity check for every registry entry. Development tool, needs network.

Written by Roman Baranov.

For each DEX: the factory and quoter have code, a pool for the wrapped native
and USD token exists, the pool points back at the factory, its tokens match,
and a quote of one native token lands near the chain median price. For each
token: decimals on chain match the registry. Only eth_call style reads.

    python scripts/verify_registry.py            # check and print
    python scripts/verify_registry.py --write    # also set verified/checked in the TOML
"""

from __future__ import annotations

import asyncio
import datetime as dt
import statistics
import sys
from dataclasses import replace

from arb_radar.dex.abi import address_word, decode_string, selector, word
from arb_radar.dex.discovery import discover_pools
from arb_radar.dex.pools import parse_quote, parse_state, quote_call, quote_local, state_calls
from arb_radar.dex.registry import default_path, load_registry
from arb_radar.dex.rpc import HttpTransport, RpcClient, rpc_urls


async def check_chain(name: str) -> dict[str, tuple[bool, str]]:
    reg = load_registry()
    chain = reg.chains[name]
    out: dict[str, tuple[bool, str]] = {}
    for url in chain.rpc:
        t = HttpTransport([url])
        try:
            cid = await RpcClient(t).chain_id()
            print(f"  rpc {url}: chain id {cid} {'ok' if cid == chain.id else 'WRONG'}")
        except Exception as exc:
            print(f"  rpc {url}: FAILED {str(exc)[:80]}")
        await t.close()
    transport = HttpTransport(rpc_urls(name, chain.rpc))
    rpc = RpcClient(transport)
    block = await rpc.block_number() - 2
    tokens = reg.chain_tokens(name)
    res = await rpc.multicall(
        [c for t in tokens for c in ((t.address, selector("decimals()")),
                                     (t.address, selector("symbol()")))], block)
    for i, tk in enumerate(tokens):
        onchain = word(res[2 * i][1], 0)
        sym = decode_string(res[2 * i + 1][1])
        flag = "ok" if onchain == tk.decimals else "DECIMALS MISMATCH"
        print(f"  token {tk.symbol:7} {tk.address} decimals {onchain} "
              f"on-chain symbol {sym!r} {flag}")
    wrapped, usd = reg.token(name, chain.wrapped), reg.token(name, chain.usd)
    dec = {t.address: t.decimals for t in tokens}
    prices: dict[str, list[float]] = {}
    notes: dict[str, str] = {}
    for dex in reg.chain_dexes(name, verified_only=False):
        try:
            codes = [await transport.request("eth_getCode", [a, hex(block)])
                     for a in (dex.factory, dex.quoter) if a]
            if any(len(str(c)) < 10 for c in codes):
                out[dex.name] = (False, "no code at factory or quoter")
                continue
            if dex.family == "slipstream":
                raw = await rpc.call(dex.factory, selector("tickSpacings()"), block)
                n = word(raw, 1)
                spacings = sorted(word(raw, 2 + i) for i in range(n))
                notes[dex.name] = f"tickSpacings on chain {spacings}"
                dex = replace(dex, tick_spacings=tuple(spacings))
            pools = await discover_pools(rpc, tokens, [dex], block, wrapped=wrapped.address)
            main = [p for p in pools if {p.token0, p.token1} == {wrapped.address, usd.address}]
            if not main:
                out[dex.name] = (
                    False, f"no {wrapped.symbol}/{usd.symbol} pool ({len(pools)} pools)")
                continue
            best: list[float] = []
            for p in main:
                if p.family == "univ4":
                    # No pool contract. The id is derived, and StateView confirmed it exists.
                    r = [(True, b""), (True, b""), (True, b""),
                         *await rpc.multicall(state_calls(p, dec[p.token0], dec[p.token1]),
                                              block)]
                else:
                    r = await rpc.multicall(
                        [(p.address, selector("factory()")), (p.address, selector("token0()")),
                         (p.address, selector("token1()")),
                         *state_calls(p, dec[p.token0], dec[p.token1])], block)
                if p.family == "univ4":
                    pass
                elif address_word(r[0][1], 0) != dex.factory:
                    out[dex.name] = (False, f"pool {p.address} factory mismatch")
                    break
                if p.family != "univ4" and (
                        address_word(r[1][1], 0), address_word(r[2][1], 0)) != (p.token0, p.token1):
                    out[dex.name] = (False, f"pool {p.address} token mismatch")
                    break
                st = parse_state(p, block, r[3:], dec[p.token0])
                if st is None:
                    continue
                amount = 10 ** wrapped.decimals // 100
                local = quote_local(p, st, wrapped.address, amount)
                if local is None:
                    ok, data = (await rpc.multicall([quote_call(p, wrapped.address, amount)],
                                                    block, heavy=True))[0]
                    q = parse_quote(p, ok, data)
                    local = q.amount_out if q else 0
                if local:
                    best.append(local * 100 / 10 ** usd.decimals)
            else:
                if best:
                    prices[dex.name] = best
                    extra = ""
                    if dex.family == "univ2":
                        code = str(await transport.request(
                            "eth_getCode", [main[0].address, hex(block)]))
                        extra = (f" bytecode: PUSH 1000 x{code.count('6103e8')}, "
                                 f"PUSH 10000 x{code.count('612710')}, "
                                 f"PUSH1 25 x{code.count('6019')}")
                    out[dex.name] = (
                        True, f"{len(pools)} pools, native price {max(best):.2f}{extra}")
                else:
                    out[dex.name] = (False, "pool found but no usable quote")
        except Exception as exc:
            out[dex.name] = (False, f"error {type(exc).__name__}: {str(exc)[:100]}")
    flat = [max(v) for v in prices.values()]
    median = statistics.median(flat) if flat else 0.0
    for dex_name, (ok, msg) in out.items():
        if ok and median and abs(max(prices[dex_name]) / median - 1) > 0.5:
            out[dex_name] = (False, msg + f" (off chain median {median:.2f} by more than 50%)")
    for dex_name, (ok, msg) in out.items():
        print(f"  dex {dex_name:22} {'OK  ' if ok else 'FAIL'} {msg} {notes.get(dex_name, '')}")
    await transport.close()
    return out


async def main() -> None:
    reg = load_registry()
    results: dict[tuple[str, str], bool] = {}
    for name in reg.chains:
        print(name)
        for dex_name, (ok, _) in (await check_chain(name)).items():
            results[(name, dex_name)] = ok
    if "--write" in sys.argv:
        today = dt.datetime.now(dt.UTC).date().isoformat()
        blocks = default_path().read_text().split("\n[[dex]]\n")
        for i in range(1, len(blocks)):
            lines = dict(line.split(" = ", 1) for line in blocks[i].splitlines() if " = " in line)
            key = (lines["chain"].strip('"'), lines["name"].strip('"'))
            ok = results.get(key, False)
            new = []
            for line in blocks[i].splitlines():
                if line.startswith("verified = "):
                    line = f"verified = {'true' if ok else 'false'}"
                elif line.startswith("checked = "):
                    line = f'checked = "{today}"'
                new.append(line)
            blocks[i] = "\n".join(new) + "\n"
        default_path().write_text("\n[[dex]]\n".join(blocks))
        print("registry updated")


if __name__ == "__main__":
    asyncio.run(main())
