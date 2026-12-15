"""Command line entry point.

Written by Roman Baranov.

    arb-radar scan         live terminal table
    arb-radar serve        web dashboard
    arb-radar record       scan for a while and store what was seen
    arb-radar report       the honest summary of a recording
    arb-radar replay FILE  run a recording through the detectors again, offline
    arb-radar dexes        which DEXes are covered, by chain
    arb-radar export-demo  write the static demo site

Everything here reads public data. There is no command that trades.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import gzip
import signal
import socket
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from rich.console import Console, Group
from rich.live import Live
from rich.table import Table
from rich.text import Text

from . import __version__
from .cex.engine import CexConfig, CexEngine
from .cex.models import OrderBook, StatusEvent
from .cex.report import summarise
from .cex.tape import TapeWriter, demo_tape_path, read_tape
from .dex.coverage import fetch_coverage
from .dex.registry import load_registry
from .dex.rpc import Cassette, load_cassettes, save_cassettes
from .dex.scanner import ChainScanner, summarise_episodes
from .runtime import (
    Frame,
    FrameRecorder,
    Hub,
    demo_cassette_path,
    demo_frames_path,
    load_frames,
    play_frames,
    replay_cassette,
    run_cex_live,
    run_dex_live,
)
from .store import Store
from .tracker import Episode

GREEN, RED, AMBER, BLUE, DIM = "#2dd4a0", "#ff5c7a", "#f5b84a", "#5b7cff", "#8a93a8"
console = Console()


def _chains(args: argparse.Namespace) -> list[str]:
    registry = load_registry()
    chosen = args.chain or list(registry.chains)
    for name in chosen:
        if name not in registry.chains:
            raise SystemExit(f"unknown chain: {name}. Known: {', '.join(registry.chains)}")
    return list(chosen)


def _dex_filter(args: argparse.Namespace) -> frozenset[str] | None:
    return frozenset(args.dex) if getattr(args, "dex", None) else None


def _install_stop(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, ValueError):  # Windows has no handlers
            loop.add_signal_handler(sig, stop.set)


def free_port(preferred: int) -> int:
    """Return `preferred` if it is free, otherwise any free port."""
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return int(sock.getsockname()[1])
    return preferred


# ---- terminal view ---------------------------------------------------------


def _money(text: str | None, places: int = 4) -> Text:
    if text is None:
        return Text("-", style=DIM)
    value = Decimal(text)
    return Text(f"{value:+.{places}f}", style=GREEN if value > 0 else RED)


def render(hub: Hub, only_chain: str | None = None) -> Group:
    """Build the terminal tables from the latest frames."""
    frames = [f for k, f in sorted(hub.latest.items()) if k.startswith("dex:")]
    if only_chain:
        frames = [f for f in frames if f["chain"] == only_chain]
    head = Table(box=None, pad_edge=False, expand=True)
    for col in ("chain", "block", "gas gwei", "2-hop gas $", "pools", "open", "seen",
                "beat gas", "median blocks", "rpc"):
        head.add_column(col, style=DIM, justify="right" if col != "chain" else "left")
    for f in frames:
        gas = Decimal(f["gas"]["base_gwei"]) + Decimal(f["gas"]["priority_gwei"])
        rpc = f.get("rpc", {})
        head.add_row(
            Text(f["chain"], style=f"bold {BLUE}"), str(f["block"]), f"{gas:.4f}",
            f["gas"]["two_hop_usd"], str(f["pools_watched"]), str(len(f["opportunities"])),
            str(f["stats"]["candidates"]), str(f["stats"]["net_positive"]),
            str(f["stats"]["median_blocks"]),
            Text(f"{rpc.get('latency_ms', 0)} ms", style=GREEN if rpc.get("ok") else RED))
    table = Table(title="On-chain candidates (gross above zero before gas)", expand=True,
                  title_style=f"bold {BLUE}", header_style=DIM, border_style="#232b40")
    for col, just in (("chain", "left"), ("route", "left"), ("via", "left"), ("size $", "right"),
                      ("gross $", "right"), ("gas $", "right"), ("net $", "right"),
                      ("blocks", "right")):
        table.add_column(col, justify=just, no_wrap=col != "via")  # type: ignore[arg-type]
    rows = [o for f in frames for o in f["opportunities"]]
    rows.sort(key=lambda o: -Decimal(o["net_usd"]))
    for o in rows[:18]:
        via = " > ".join(f"{h['dex']} {h['variant']}" for h in o["hops"])
        table.add_row(o["chain"], o["label"], Text(via, style=DIM), o["size_usd"],
                      _money(o["gross_usd"]), Text(o["gas_usd"], style=AMBER),
                      _money(o["net_usd"]), str(o["blocks_alive"]))
    parts: list[Any] = [head, table]
    if not rows:
        near = Table(title="Nothing open. Nearest misses (marginal edge after fees, bps)",
                     expand=True, title_style=f"bold {AMBER}", header_style=DIM,
                     border_style="#232b40")
        for col in ("chain", "route", "via", "edge bps"):
            near.add_column(col, justify="right" if col == "edge bps" else "left")
        misses = [(f["chain"], n) for f in frames for n in f["near"]]
        misses.sort(key=lambda x: -x[1]["edge_bps"])
        for chain, n in misses[:10]:
            via = " > ".join(f"{h['dex']} {h['variant']}" for h in n["hops"])
            near.add_row(chain, n["label"], Text(via, style=DIM),
                         Text(f"{n['edge_bps']:+.2f}", style=RED))
        parts.append(near)
    cex = hub.latest.get("cex")
    if cex:
        ct = Table(title="Exchange order books (secondary view, net of taker fees)",
                   expand=True, title_style=f"bold {BLUE}", header_style=DIM,
                   border_style="#232b40")
        for col in ("market", "buy on", "sell on", "naive bps", "net bps @1k", "net bps @10k"):
            ct.add_column(col, justify="right" if "bps" in col else "left")
        for row in cex["cross"][:6]:
            q = row["quotes"]
            ct.add_row(row["symbol"], row["buy"], row["sell"], _money(row["naive_bps"], 2),
                       _money(q[0]["net_bps"], 2), _money(q[-1]["net_bps"], 2))
        parts.append(ct)
    return Group(*parts)


async def _scan(args: argparse.Namespace) -> None:
    hub = Hub()
    stop = asyncio.Event()
    _install_stop(stop)
    tasks: list[asyncio.Task[None]] = []
    if args.demo:
        tasks.append(asyncio.create_task(play_frames(hub, load_frames(), stop, speed=args.speed)))
    else:
        tasks.append(asyncio.create_task(run_dex_live(
            hub, _chains(args), stop, _dex_filter(args), max_blocks=args.blocks)))
        if args.cex:
            tasks.append(asyncio.create_task(run_cex_live(hub, stop)))
    only = args.chain[0] if args.chain and len(args.chain) == 1 and args.demo else None
    with Live(render(hub, only), console=console, refresh_per_second=2, screen=False) as live:
        while not stop.is_set() and not tasks[0].done():
            await asyncio.sleep(0.5)
            live.update(render(hub, only))
        live.update(render(hub, only))
    stop.set()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ---- serve -----------------------------------------------------------------


def _serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .server import create_app

    hub = Hub()
    starters: list[Any] = []
    if args.demo:
        data = load_frames()

        async def demo(h: Hub, stop: asyncio.Event) -> None:
            await play_frames(h, data, stop, speed=args.speed)

        starters.append(demo)
    else:
        chains, dexes = _chains(args), _dex_filter(args)
        hub.meta.update({"mode": "live", "chains": chains})

        async def dex(h: Hub, stop: asyncio.Event) -> None:
            await run_dex_live(h, chains, stop, dexes)

        starters.append(dex)
        if args.cex:
            async def cex(h: Hub, stop: asyncio.Event) -> None:
                await run_cex_live(h, stop)

            starters.append(cex)
    port = free_port(args.port)
    console.print(f"arb-radar dashboard on http://{args.host}:{port}/  "
                  f"({'demo, recorded data' if args.demo else 'live, read-only'})")
    uvicorn.run(create_app(hub, starters), host=args.host, port=port, log_level="warning")


# ---- record ----------------------------------------------------------------


async def _record(args: argparse.Namespace) -> None:
    hub = Hub()
    stop = asyncio.Event()
    _install_stop(stop)
    store = Store(args.db)
    recorder = FrameRecorder()
    cassettes: dict[str, Cassette] | None = {} if args.cassette else None
    scanners: dict[str, ChainScanner] = {}
    engines: list[CexEngine] = []
    tape = TapeWriter(args.tape) if args.tape else None
    blocks = 0

    def on_frame(frame: Frame) -> None:
        nonlocal blocks
        recorder.add(frame)
        if frame["type"] == "dex":
            store.save_block(frame)
            blocks += 1

    def on_book(event: OrderBook | StatusEvent) -> None:
        if tape is not None:
            tape.write(event)
        if isinstance(event, OrderBook) and args.books:
            store.save_book(event.ts_ms, event.exchange, str(event.symbol),
                            [[format(p, "f"), format(s, "f")] for p, s in event.bids[:10]],
                            [[format(p, "f"), format(s, "f")] for p, s in event.asks[:10]])

    hub.listen(on_frame)
    tasks = [asyncio.create_task(run_dex_live(
        hub, _chains(args), stop, _dex_filter(args), max_blocks=args.blocks,
        on_close=lambda chain, ep: store.save_episode(f"dex:{chain}", ep),
        cassettes=cassettes, scanners_out=scanners))]
    if args.cex:
        tasks.append(asyncio.create_task(run_cex_live(hub, stop, on_event=on_book,
                                                      engine_out=engines)))
    deadline = asyncio.get_running_loop().time() + args.minutes * 60
    with console.status("recording") as status:
        while not stop.is_set() and not tasks[0].done():
            await asyncio.sleep(1.0)
            left = int(deadline - asyncio.get_running_loop().time())
            status.update(f"recording: {blocks} blocks scanned, {max(left, 0)} s left")
            if left <= 0:
                break
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    for chain, scanner in scanners.items():
        for ep in scanner.tracker.close_all(scanner.last_block + 1):
            del ep  # close_all already called on_close, which stored the episode
        del chain
    for engine in engines:
        engine.finish()
        for ep in engine.tracker.closed:
            store.save_episode("cex", ep)
    store.close()
    if tape is not None:
        tape.close()
    if args.frames:
        recorder.save(Path(args.frames))
    if cassettes is not None and args.cassette:
        save_cassettes(Path(args.cassette), list(cassettes.values()))
    console.print(f"stored {blocks} blocks in {args.db}")
    _report_db(Path(args.db))


# ---- report ----------------------------------------------------------------


def _dex_table(title: str, rows: Sequence[tuple[str, dict[str, Any], str]]) -> Table:
    table = Table(title=title, title_style=f"bold {BLUE}", header_style=DIM,
                  border_style="#232b40", padding=(0, 1), collapse_padding=True)
    for col in ("chain", "scans", "cands", ">gas", ">gas %", "1scan", "med bl", "max bl",
                "gross $", "net $"):
        table.add_column(col, justify="left" if col == "chain" else "right",
                         min_width=9 if col == "chain" else None)
    for chain, s, blocks in rows:
        none = s["candidates"] == 0
        table.add_row(chain, blocks, str(s["candidates"]), str(s["net_positive"]),
                      s["survive_gas_pct"], str(s["one_block"]), str(s["median_blocks"]),
                      str(s["max_blocks"]), "-" if none else s["best_gross_usd"],
                      "-" if none else _money(s["best_net_usd"], 4))
    return table


LEGEND = Text(
    "cands = candidates, >gas = net above zero after gas, 1scan = seen in one scan only, "
    "bl = blocks from first seen to gone (an upper bound: the scanner polls, so it can miss "
    "the block where a gap closed), gross $ and net $ = best seen.", style=DIM)


def _cex_table(summary: dict[str, Any]) -> Table:
    table = Table(title="Exchange order books", title_style=f"bold {BLUE}", header_style=DIM,
                  border_style="#232b40")
    for col in ("kind", "spreads", "net>0 @1k", "net>0 @10k", "median ms", "p90 ms",
                "best net bps"):
        table.add_column(col, justify="left" if col == "kind" else "right", no_wrap=True)
    blocks = [("all", summary), *summary.get("by_kind", {}).items()]
    for name, b in blocks:
        def pick(prefix: str, block: dict[str, Any] = b) -> str:
            for key, value in block.items():
                if key.startswith(prefix):
                    return "-" if value is None else str(value)
            return "-"

        table.add_row(name, pick("gross"), pick("survive_fees_1000"),
                      pick("survive_fees_10000"), pick("median_lifetime_ms"),
                      pick("p90_lifetime_ms"), pick("best_peak_net_bps"))
    return table


def _report_db(path: Path) -> None:
    store = Store(path)
    by_domain = store.episodes()
    block_stats = {b["chain"]: b for b in store.block_stats()}
    rows = []
    for chain, info in block_stats.items():
        episodes = by_domain.get(f"dex:{chain}", [])
        span = str(info["blocks"])
        rows.append((chain, summarise_episodes(episodes), span))
    if rows:
        console.print(_dex_table("On-chain candidates, from first seen to gone", rows))
        first = min(b["first_ts"] for b in block_stats.values())
        last = max(b["last_ts"] for b in block_stats.values())
        console.print(Text(
            f"recorded {dt.datetime.fromtimestamp(first, dt.UTC):%Y-%m-%d %H:%M} to "
            f"{dt.datetime.fromtimestamp(last, dt.UTC):%H:%M} UTC. A candidate is a route "
            "whose exact quote shows a profit before gas.", style=DIM))
        console.print(LEGEND)
    if "cex" in by_domain:
        console.print(_cex_table(summarise(by_domain["cex"], 250)))
    store.close()


def _report(args: argparse.Namespace) -> None:
    if args.demo:
        _replay_file(demo_frames_path())
        _replay_file(demo_tape_path())
        return
    if not Path(args.db).exists():
        raise SystemExit(f"{args.db} not found. Run `arb-radar record` first, or use --demo.")
    _report_db(Path(args.db))


# ---- replay ----------------------------------------------------------------


def _replay_file(path: Path) -> None:
    if not path.exists():
        raise SystemExit(f"{path} not found")
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        head = fh.read(200)
    if '"cassettes"' in head:
        rows = []
        for cassette in load_cassettes(path):
            frames: list[Frame] = []
            scanner = asyncio.run(replay_cassette(cassette, frames.append))
            episodes: list[Episode] = scanner.tracker.closed + scanner.tracker.open_episodes()
            span = str(len(frames))
            rows.append((cassette.chain, summarise_episodes(episodes), span))
            console.print(Text(f"{cassette.chain}: recorded {cassette.recorded_at}", style=DIM))
        console.print(_dex_table("Replay of recorded RPC answers (no network)", rows))
        console.print(LEGEND)
    elif '"frames"' in head:
        data = load_frames(path)
        last: dict[str, Frame] = {}
        for frame in data["frames"]:
            if frame["type"] == "dex":
                last[frame["chain"]] = frame
        rows = []
        for chain, f in sorted(last.items()):
            mine = [x for x in data["frames"] if x.get("chain") == chain]
            opps = [o for x in mine for o in x["opportunities"]]
            # Best values come from the opportunities themselves, at full precision.
            stats = dict(f["stats"])
            if opps:
                stats["best_net_usd"] = max(opps, key=lambda o: Decimal(o["net_usd"]))["net_usd"]
                stats["best_gross_usd"] = format(
                    max(Decimal(o["gross_usd"]) for o in opps).quantize(Decimal("0.0001")), "f")
            rows.append((chain, stats, str(len(mine))))
        console.print(_dex_table(f"Recorded frames from {data['recorded_at']}", rows))
        console.print(LEGEND)
    else:
        engine = CexEngine(CexConfig())
        count = 0
        for event in read_tape(path):
            engine.on_event(event)
            count += 1
        engine.finish()
        console.print(Text(f"{count} order book events replayed", style=DIM))
        console.print(_cex_table(summarise(engine.tracker.closed, engine.config.eval_interval_ms)))


# ---- dexes -----------------------------------------------------------------


def _dexes(args: argparse.Namespace) -> None:
    registry = load_registry()
    reg = Table(title="Registry", title_style=f"bold {BLUE}", header_style=DIM,
                border_style="#232b40")
    for col in ("chain", "verified DEX deployments", "families"):
        reg.add_column(col)
    for chain in registry.chains:
        dexes = registry.chain_dexes(chain)
        reg.add_row(chain, ", ".join(d.name for d in dexes),
                    ", ".join(sorted({d.family for d in dexes})))
    console.print(reg)
    if args.offline:
        for u in registry.unsupported:
            console.print(Text(f"not supported: {u.name}. {u.reason}", style=DIM))
        return
    coverage, overall = asyncio.run(fetch_coverage(registry))
    table = Table(title=f"Coverage by 30 day volume (DefiLlama, {dt.date.today()})",
                  title_style=f"bold {BLUE}", header_style=DIM, border_style="#232b40")
    for col in ("chain", "swap venues listed", "volume $bn", "supported", "share %",
                "largest not supported"):
        table.add_column(col, justify="left" if col in ("chain", "largest not supported")
                         else "right")
    for c in coverage:
        missing = ", ".join(f"{n} {100 * v / c.total_volume:.1f}%" for n, v, _ in
                            c.unsupported[:3])
        table.add_row(c.chain, str(c.listed), f"{c.total_volume / 1e9:.2f}",
                      str(len(c.supported)), f"{c.share:.1f}", missing)
    console.print(table)
    console.print(Text(
        f"DefiLlama lists {overall['listed']} protocols under DEXes, {overall['active']} with "
        f"volume in 30 days, {overall['swap_venues']} of them swap venues. The six supported "
        f"chains carry {100 * overall['our_chains_volume'] / overall['swap_volume']:.1f}% of "
        f"swap venue volume. Supported DEXes carry "
        f"{100 * overall['supported_volume'] / overall['swap_volume']:.1f}% of it.", style=DIM))
    if args.verbose:
        for c in coverage:
            for name, volume, reason in c.unsupported[:12]:
                console.print(Text(f"{c.chain}: {name} ({100 * volume / c.total_volume:.1f}%) "
                                   f"{reason}", style=DIM))


def _export(args: argparse.Namespace) -> None:
    from .server import export_demo

    info = export_demo(Path(args.out))
    console.print(f"wrote {len(info['files'])} files, {info['bytes'] / 1e6:.2f} MB, "
                  f"{info['frames']} frames to {args.out}")


# ---- parser ----------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arb-radar",
        description="Read-only arbitrage scanner for DEX pools and exchange order books.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--chain", action="append",
                       help="chain to scan, repeatable (default: all in the registry)")
        p.add_argument("--dex", action="append",
                       help='DEX name to include, repeatable, for example "Uniswap V3"')
        p.add_argument("--no-cex", dest="cex", action="store_false",
                       help="skip the exchange order book view")

    p = sub.add_parser("scan", help="live terminal table")
    common(p)
    p.add_argument("--demo", action="store_true", help="replay the recorded demo, no network")
    p.add_argument("--blocks", type=int, default=None, help="stop after this many blocks")
    p.add_argument("--speed", type=float, default=1.0, help="demo playback speed")

    p = sub.add_parser("serve", help="web dashboard")
    common(p)
    p.add_argument("--demo", action="store_true", help="replay the recorded demo, no network")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000,
                   help="preferred port, a free one is picked if it is taken")
    p.add_argument("--speed", type=float, default=1.0, help="demo playback speed")

    p = sub.add_parser("record", help="scan for a while and store the results")
    common(p)
    p.add_argument("--minutes", type=float, default=5.0)
    p.add_argument("--blocks", type=int, default=None, help="stop after this many blocks")
    p.add_argument("--db", default="arb-radar.sqlite")
    p.add_argument("--frames", help="also write dashboard frames for the offline demo")
    p.add_argument("--cassette", help="also write raw RPC answers for exact replay")
    p.add_argument("--tape", help="also write exchange order book events")
    p.add_argument("--books", action="store_true",
                   help="store exchange book snapshots in the database")

    p = sub.add_parser("report", help="summary of a recording")
    p.add_argument("--db", default="arb-radar.sqlite")
    p.add_argument("--demo", action="store_true", help="report on the bundled recordings")

    p = sub.add_parser("replay", help="replay a recording offline")
    p.add_argument("file", nargs="?", help="cassette, frames or tape file")
    p.add_argument("--demo", action="store_true", help="use the bundled recordings")

    p = sub.add_parser("dexes", help="DEX coverage table")
    p.add_argument("--offline", action="store_true", help="registry only, no DefiLlama call")
    p.add_argument("--verbose", action="store_true", help="list reasons per unsupported DEX")

    p = sub.add_parser("export-demo", help="write the static demo site")
    p.add_argument("out")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "scan":
            asyncio.run(_scan(args))
        elif args.command == "serve":
            _serve(args)
        elif args.command == "record":
            asyncio.run(_record(args))
        elif args.command == "report":
            _report(args)
        elif args.command == "replay":
            if args.demo or not args.file:
                _replay_file(demo_cassette_path())
                _replay_file(demo_tape_path())
            else:
                _replay_file(Path(args.file))
        elif args.command == "dexes":
            _dexes(args)
        elif args.command == "export-demo":
            _export(args)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
