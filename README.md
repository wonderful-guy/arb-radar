# arb-radar

A read-only scanner for price gaps between DEX pools on six EVM chains, with a
second view for exchange order books. It finds the gaps, sizes them with exact
quotes, subtracts gas, and tracks how long each one lives.

**Live demo:** https://wonderful-guy.github.io/arb-radar/

The hosted demo replays data recorded on 2026-12-15. It does not read any chain.
Run the tool locally to see live data.

![Dashboard](docs/screenshot.png)

Click a row to open it full screen:

![Opportunity view](docs/detail.png)

## What it is not

It does not trade. There is no order placement, no private endpoint, no API key
handling, no wallet, no signing and no transaction code. It makes public reads
only: `eth_call`, `eth_blockNumber`, `eth_getBlockByNumber`,
`eth_maxPriorityFeePerGas` style JSON-RPC calls and public exchange market data.

It is not financial advice and it is not a way to make money. The main thing it
shows is why the gaps you can see from the outside are not worth taking.

## Install and run

You need Python 3.11 or newer.

macOS and Linux:

```sh
git clone https://github.com/wonderful-guy/arb-radar.git
cd arb-radar
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
arb-radar serve --demo
```

Windows (PowerShell):

```powershell
git clone https://github.com/wonderful-guy/arb-radar.git
cd arb-radar
py -3 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e .
arb-radar serve --demo
```

Then open the address it prints. `--demo` needs no network. Drop it to read live
chains and exchanges. `scripts/run.sh` and `scripts/run.ps1` do the same steps,
and there is a `Dockerfile`.

## Commands

| Command | What it does |
| --- | --- |
| `arb-radar serve [--demo]` | Web dashboard. Picks a free port if 8000 is taken. |
| `arb-radar scan [--demo]` | The same data as a terminal table. |
| `arb-radar record --minutes 5` | Scan and store candidates and lifetimes in SQLite. |
| `arb-radar report [--demo]` | Summary of a recording. |
| `arb-radar replay [FILE] [--demo]` | Run a recording through the detectors again, offline. |
| `arb-radar dexes` | Coverage table from the registry and DefiLlama volumes. |
| `arb-radar export-demo DIR` | Write the static demo site. |

`scan`, `serve` and `record` take `--chain base` (repeatable), `--dex "Uniswap V3"`
(repeatable) and `--no-cex`.

Dashboard keys: `?` help, `F` monitor mode, `P` pause, `1` to `7` chain, arrows and
`Enter` to open a row, `Esc` to close.

## The detectors

### Two pools, same pair

```
            pool A: 1 WETH = 2,000 USDC
   USDC ───────────────────────────────▶ WETH
     ▲                                     │
     └─────────────────────────────────────┘
            pool B: 1 WETH = 2,100 USDC
```

Buy where it is cheap, sell where it is dear. The price moves against you as you
trade, so there is one best size. For two constant product pools it has a closed
form. With reserves 2,000,000 USDC / 1,000 WETH in A, 1,000 WETH / 2,100,000 USDC
in B and a 0.30% fee in both:

```
x* = (sqrt(g² · Ra1 · Rb2 · Rb1 · Ra2) − Rb1 · Ra2) / (g · Ra2 + g² · Ra1),  g = 0.997
x* ≈ 21,718.63 USDC in, 22,188.21 USDC out, profit ≈ 469.58 USDC before gas
```

That example is made up to show the maths (it is a test in
`tests/dex/test_dex_math.py`). Real gaps are thousands of times smaller, see
below. For concentrated liquidity pools there is no closed form, so the tool asks
the DEX's own quoter contract at a grid of sizes and refines around the best one.

### Cycles of three or four hops

```
        WETH ──▶ DAI
          ▲       │
          │       ▼
          └──── WBTC
```

Each pool gives a rate. A loop is a candidate when the product of its rates,
after pool fees, is above 1. Taking `−log(rate)` as the edge weight turns that
into a negative cycle search (Bellman-Ford), and all triangles are also checked
directly. Candidates are then quoted exactly and sized.

A real one from the recording, Ethereum block 26,634,972:

```
0.005094 WETH ─▶ 6.99662 DAI ─▶ 0.00015600 WBTC ─▶ 0.005100 WETH
   Uniswap V3 0.05%   Uniswap V2 0.3%    Uniswap V4 0.01%

size $6.99   gross +$0.0072   gas $0.069 (295,000 units)   net −$0.062
```

### CEX vs DEX and exchange order books (information only)

The on-chain price next to exchange mids, and cross-exchange, triangular and
USD/USDT/USDC basis spreads on Kraken, Coinbase Exchange, Binance.US and OKX.
Order books are walked level by level to $1,000 and $10,000 and taker fees are
subtracted. A cross-exchange trade needs money on both venues beforehand. This
view is a reference, not a trade list.

## Why most of these are not free money

Recorded on 2026-12-15 from 10:00:55 to 10:06:05 UTC (5 minutes, 257 block scans,
408 pools above the liquidity floor, six chains):

| Chain | Scans | Candidates | Net above zero | Best gross | Best net |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethereum | 26 | 69 | 1 | $0.1361 | +$0.0584 |
| BNB Chain | 44 | 83 | 1 | $0.0066 | +$0.0014 |
| Arbitrum | 31 | 67 | 0 | $0.0055 | −$0.0019 |
| Base | 54 | 24 | 0 | $0.0020 | −$0.0002 |
| Polygon | 48 | 17 | 0 | $0.0011 | −$0.0028 |
| OP Mainnet | 54 | 1 | 0 | $0.0001 | −$0.0005 |

261 candidates, 2 above zero after gas, worth six cents together. The larger one
was USDC > USDT > WETH > USDC through three Uniswap V4 pools: $129 in, $0.136
gross, $0.078 gas. It was seen in one scan and was gone in the next. Five minutes
is a small sample. Run `arb-radar record` for longer and check for yourself.

Even those two are numbers on paper. The reasons:

- **Searcher bots.** Professional bots watch every pool and close a gap in the
  block it appears. What is left for a public scanner is dust: the typical best
  size above was $1 to $15.
- **Private order flow and builders.** The profitable trades go to block builders
  through private channels. A transaction in the public mempool is too late, and
  it can be copied.
- **Gas auctions.** When a gap is real, bots bid most of the profit away as
  priority fee. The gas figure here is base fee plus the node's suggested tip,
  which is the cheapest possible case.
- **Stale state.** This tool polls. One scan takes a few seconds, so on fast
  chains it sees about one block in thirty (Arbitrum and Base in this recording). "Blocks alive" is an upper bound for the
  same reason.
- **Slippage and sandwiches.** A quote holds only for the exact state it was made
  on. Any trade landing first changes the result, and a visible trade invites
  one.
- **Odd tokens and pools.** Fee-on-transfer and look-alike tokens break pool
  maths. Tokens come from a curated list matched by address, and thin pools are
  dropped, but a wrong-looking price is still more often a broken pool than a
  gift.

Exchange side, same five minutes: 2,039 top-of-book spreads, median life 512 ms,
1 above zero after default taker fees (USDT/USD, buy on Coinbase, sell on
Binance.US, 0.45 bps, which is 45 cents on $10,000). It needs dollars and USDT
already on both venues, and the default fee table is an assumption, not your
account's tier. The bundled exchange tape (09:01:29 UTC, 249.5 s, 15,185 events)
has 965 spreads and none above zero.

## DEX coverage

Verified deployments, each checked on chain on 2026-12-15:

| Chain | Verified | Families | Share of the chain's 30-day DEX volume |
| --- | ---: | --- | ---: |
| Ethereum | 7 | V2, V3, V4 | 58.9% |
| Base | 11 | V2, V3, V4, Solidly, Slipstream | 42.4% |
| Arbitrum | 7 | V2, V3, V4 | 65.6% |
| BNB Chain | 7 | V2, V3, V4 | 67.9% |
| Polygon | 6 | V2, V3, V4 | 50.6% |
| OP Mainnet | 7 | V2, V3, V4, Solidly, Slipstream | 39.6% |

Volumes are from DefiLlama on 2026-12-15, counting only protocols in its "Dexs"
category. The six chains carry about 57% of that volume across all chains, and
the supported DEXes about 32%. `arb-radar dexes` prints the current figures.

Known and not supported, with the reason in the registry: the new Aero
Slipstream deployment (different quoter), Curve, PancakeSwap Infinity, Balancer,
Algebra based DEXes, Fluid, market-maker and oracle pools, and Uniswap V4 pools
with hooks (only hookless pools are scanned).

Out of scope: non-EVM chains (Solana, Tron, Sui, Starknet), order book venues
such as Hyperliquid, and RFQ or aggregator flow. Non-EVM chains may be a later
phase. That is not a promise.

### How to add a DEX

A fork of a supported family is one entry in `src/arb_radar/data/dexes.toml`:

```toml
[[dex]]
chain = "base"
name = "Example Swap"
family = "univ2"            # univ2, univ3, univ4, solidly or slipstream
factory = "0x..."           # checksummed
fee_bps = 30
source = "https://docs.example/deployments"   # where the address is published
llama = ["Example Swap"]
verified = false
```

Then run `python scripts/verify_registry.py --write`. It checks the chain id,
the factory, a real pool's back-pointer and tokens, and a sample quote against
the chain's median price, and sets `verified` only when all pass. Unverified
entries are never scanned. Do not add an address without a source.

## Configuration

| Setting | Where | Default |
| --- | --- | --- |
| RPC endpoint per chain | env `RPC_URL_ETHEREUM`, `RPC_URL_BASE`, `RPC_URL_ARBITRUM`, `RPC_URL_BNB`, `RPC_URL_POLYGON`, `RPC_URL_OPTIMISM` | keyless public nodes with fallbacks |
| Chains | `--chain` | all six |
| DEXes | `--dex` | all verified |
| Exchange view | `--no-cex` | on |
| Port | `--port` | 8000, or a free one |
| Liquidity floor per pool | `ScanConfig.min_pool_usd` | $5,000 |
| Routes sized per block | `ScanConfig.max_candidates` | 6 |
| Size search range | `ScanConfig.min_size_usd`, `max_size_usd` | $1 to $500,000 |
| Longest cycle | `ScanConfig.max_hops` | 4 |
| Exchange notionals | `CexConfig.notionals` | $1,000 and $10,000 |
| Taker fees | `CexConfig.fees` | public base tiers, see `cex/fees.py` |
| Chains, tokens, DEXes | `data/dexes.toml` | bundled |

Public nodes are rate limited. Set your own endpoint in the environment variable
for faster scans. No `.env` file is read.

Gas model: 85,000 units of overhead, 50,000 per V2 or Solidly hop, 80,000 per
concentrated liquidity hop and 31,000 per initialised tick crossed (the constants
of the Uniswap smart order router), priced at base fee plus suggested tip. On
Base, OP Mainnet and Arbitrum the rollup data fee is read from the chain's gas
oracle and added. USD values go through the deepest WETH/stablecoin pool.

## Architecture

```
 public RPC nodes                               public exchange APIs
       │ eth_call via Multicall3                        │ REST + WebSocket
       ▼                                                ▼
 ┌───────────┐  pools   ┌───────────┐            ┌─────────────┐
 │ discovery │────────▶ │  scanner  │            │ CEX engine  │
 │ (registry)│          │ per block │            │ order books │
 └───────────┘          └─────┬─────┘            └──────┬──────┘
                 state ▶ graph search ▶ exact quotes    │
                 ▶ best size ▶ gas ▶ lifetime tracker   │
                              │ frames (plain JSON)     │
                              ▼                         ▼
                        ┌─────────────────────────────────┐
                        │               Hub               │
                        └──┬─────────┬──────────┬─────────┘
                           ▼         ▼          ▼
                       terminal   SQLite    FastAPI + SSE ──▶ dashboard
                                  recorder                    (static files)

 demo: recorded frames ──▶ same Hub        static site: demo.json ──▶ same dashboard code
```

All money maths uses integers or `Decimal`. Floats appear only when ranking
candidates before the exact quote, and in the browser for drawing.

## Development

```sh
pip install -e ".[dev]"
ruff check . && mypy && pytest
```

No test touches the network. DEX tests replay real RPC answers through a fake
RPC (`tests/dex/fixtures`, recorded by `scripts/record_fixtures.py`), and
exchange adapters are tested against saved real payloads.

## Limitations

- It polls public nodes. It will always be behind anyone running their own node.
- Uniswap V4 pools with hooks, Curve, Balancer and Algebra pools are not scanned.
- Only a short curated token list per chain is watched.
- Gas units are estimates from fixed per-hop constants, not simulations.
- Exchange fees are public base tiers. Withdrawal and transfer figures are rough
  estimates. Kraken book checksums are not validated.
- The recorded numbers cover five minutes of one day. They are an example, not a
  study.

## Licence

MIT. See [LICENSE](LICENSE).

Written by Roman Baranov.
[GitHub](https://github.com/wonderful-guy) ·
[LinkedIn](https://www.linkedin.com/in/deserwantus) ·
[Portfolio](https://wonderful-guy.github.io)
