"""Wires the scanners, the exchange engine and the consumers together.

Written by Roman Baranov.

    chain scanners --+
                     +--> Hub.publish(frame) --> subscribers (dashboard stream,
    exchange engine -+                           terminal view, recorder)
    demo player -----+

Every producer emits the same JSON frames, so a consumer does not know or
care whether the data is live or a replay of the recorded demo.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import gzip
import json
import time
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from .cex.engine import CexConfig, CexEngine
from .cex.live import run_live
from .cex.models import OrderBook, StatusEvent
from .cex.report import histogram, summarise
from .dex.discovery import default_cache_dir
from .dex.registry import Registry, load_registry
from .dex.rpc import (
    Cassette,
    HttpTransport,
    RecordingTransport,
    ReplayTransport,
    RpcClient,
    Transport,
    rpc_urls,
)
from .dex.scanner import ChainScanner, ScanConfig
from .tracker import Episode

Frame = dict[str, Any]
CEX_FRAME_SECONDS = 2.0
# Limits for the recorded demo file. The live stream is not trimmed.
CEX_RECORD_SECONDS = 4.0
MATRIX_PAIRS = 5
MATRIX_POOLS = 7
NEAR_HOP_KEYS = ("dex", "family", "variant", "pool", "token_in", "token_out", "fee_bps")
# Reference markets for the CEX vs DEX view: on-chain symbol -> exchange base asset.
CEX_BASES = {"WETH": "ETH", "WBTC": "BTC", "cbBTC": "BTC"}


def demo_frames_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "demo_frames.json.gz"


def demo_cassette_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "demo_cassette.json.gz"


class Hub:
    """Keeps the latest frame per source and fans frames out to subscribers."""

    def __init__(self) -> None:
        self.latest: dict[str, Frame] = {}
        self.meta: dict[str, Any] = {}
        self._subscribers: set[asyncio.Queue[Frame]] = set()
        self._listeners: list[Callable[[Frame], None]] = []

    @staticmethod
    def key(frame: Frame) -> str:
        return "cex" if frame["type"] == "cex" else f"dex:{frame['chain']}"

    def listen(self, fn: Callable[[Frame], None]) -> None:
        self._listeners.append(fn)

    def subscribe(self) -> asyncio.Queue[Frame]:
        queue: asyncio.Queue[Frame] = asyncio.Queue(maxsize=200)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Frame]) -> None:
        self._subscribers.discard(queue)

    def publish(self, frame: Frame) -> None:
        if frame["type"] == "dex" and "cexdex" not in frame:
            frame["cexdex"] = cex_dex_basis(frame, self.latest.get("cex"))
        self.latest[self.key(frame)] = frame
        for fn in self._listeners:
            fn(frame)
        for queue in list(self._subscribers):
            if queue.full():  # a slow reader loses old frames, never blocks the scan
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(frame)


def cex_dex_basis(frame: Frame, cex: Frame | None) -> list[dict[str, Any]]:
    """On-chain price against exchange mids. Information only, not a trade idea:
    the two sides settle in different places and in different dollars."""
    if not cex:
        return []
    rows: list[dict[str, Any]] = []
    usd = frame["usd_symbol"]
    for entry in frame["matrix"]:
        base, quote = entry["pair"].split("/")
        if quote != usd or base not in CEX_BASES or not entry["pools"]:
            continue
        dex_price = Decimal(entry["pools"][0]["price"])
        for market, venues in cex.get("mids", {}).items():
            c_base, c_quote = market.split("/")
            if c_base != CEX_BASES[base] or c_quote not in ("USD", usd):
                continue
            for venue, mid in venues.items():
                rows.append({
                    "token": base, "dex_quote": usd, "dex": entry["pools"][0]["dex"],
                    "dex_price": entry["pools"][0]["price"], "venue": venue,
                    "market": market, "cex_price": mid,
                    "bps": format(((dex_price / Decimal(mid) - 1) * 10000).quantize(
                        Decimal("0.01")), "f")})
    return rows


def cex_frame(engine: CexEngine) -> Frame:
    """Trimmed exchange snapshot for the dashboard."""
    snap = engine.snapshot()
    episodes = engine.tracker.closed + engine.tracker.open_episodes()
    mids: dict[str, dict[str, str]] = {}
    for symbol in engine.config.symbols:
        if symbol.split("/")[0] not in ("ETH", "BTC") or symbol.split("/")[1] == "BTC":
            continue
        for venue in engine.config.exchanges:
            mid = engine.mid(venue, symbol)
            if mid is not None:
                mids.setdefault(symbol, {})[venue] = format(mid, "f")
    return {
        "type": "cex", "ts_ms": snap["ts_ms"], "notionals": snap["notionals"],
        "cross": snap["cross"][:14], "triangles": snap["triangles"][:8],
        "basis": snap["basis"], "heatmap": snap["heatmap"], "health": snap["health"],
        "mids": mids,
        "stats": summarise(episodes, engine.config.eval_interval_ms),
        "hist": histogram(episodes),
    }


# ---- live sources ---------------------------------------------------------


def make_scanner(registry: Registry, chain: str, transport: Transport,
                 config: ScanConfig | None = None, dex_names: frozenset[str] | None = None,
                 cache_dir: Path | None = None,
                 on_close: Callable[[Episode], None] | None = None) -> ChainScanner:
    return ChainScanner(registry, chain, RpcClient(transport), config, dex_names, cache_dir,
                        on_close)


async def run_dex_live(hub: Hub, chains: Sequence[str], stop: asyncio.Event,
                       dex_names: frozenset[str] | None = None,
                       config: ScanConfig | None = None, max_blocks: int | None = None,
                       on_close: Callable[[str, Episode], None] | None = None,
                       cassettes: dict[str, Cassette] | None = None,
                       scanners_out: dict[str, ChainScanner] | None = None) -> None:
    """Scan every chain until stopped. One task per chain, each with its own pacing."""
    registry = load_registry()
    transports: list[HttpTransport] = []
    tasks: list[asyncio.Task[int]] = []
    for chain in chains:
        http = HttpTransport(rpc_urls(chain, registry.chains[chain].rpc))
        transports.append(http)
        transport: Transport = http
        cache_dir: Path | None = default_cache_dir()
        if cassettes is not None:
            cassettes[chain] = Cassette(chain, dt.datetime.now(dt.UTC).isoformat(
                timespec="seconds"))
            transport = RecordingTransport(http, cassettes[chain])
            cache_dir = None  # a cassette must contain discovery too

        def closer(ep: Episode, chain: str = chain) -> None:
            if on_close is not None:
                on_close(chain, ep)

        scanner = make_scanner(registry, chain, transport, config, dex_names, cache_dir, closer)
        if scanners_out is not None:
            scanners_out[chain] = scanner
        tasks.append(asyncio.create_task(scanner.run(hub.publish, stop, max_blocks)))
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        for http in transports:
            await http.close()


async def run_cex_live(hub: Hub, stop: asyncio.Event, config: CexConfig | None = None,
                       on_event: Callable[[OrderBook | StatusEvent], None] | None = None,
                       engine_out: list[CexEngine] | None = None) -> None:
    """Stream exchange books into the engine and publish a frame every two seconds."""
    engine = CexEngine(config)
    if engine_out is not None:
        engine_out.append(engine)

    def handle(event: OrderBook | StatusEvent) -> None:
        engine.on_event(event)
        if on_event is not None:
            on_event(event)

    async def ticker() -> None:
        while not stop.is_set():
            await asyncio.sleep(CEX_FRAME_SECONDS)
            hub.publish(cex_frame(engine))

    task = asyncio.create_task(ticker())
    try:
        await run_live(engine.config, handle, stop)
    finally:
        task.cancel()


# ---- recorded frames (demo) -----------------------------------------------


class FrameRecorder:
    """Collects published frames with their time offset, for the offline demo."""

    def __init__(self) -> None:
        self.started = time.time()
        self.started_iso = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        self.frames: list[Frame] = []
        self._last_cex = 0.0

    def add(self, frame: Frame) -> None:
        """Keep what the dashboard draws and drop the rest, so the demo file stays small."""
        slim = {k: v for k, v in frame.items() if k not in ("series",)}
        now = time.time()
        if slim["type"] == "dex":
            slim["matrix"] = [
                {**m, "pools": [{k: v for k, v in p.items() if k != "pool"}
                                for p in m["pools"][:MATRIX_POOLS]]}
                for m in slim["matrix"][:MATRIX_PAIRS]]
            slim["near"] = [
                {**n, "hops": [{k: h[k] for k in NEAR_HOP_KEYS if k in h} for h in n["hops"]]}
                for n in slim["near"][:6]]
            slim["cexdex"] = slim.get("cexdex", [])[:8]
            slim["opportunities"] = [{k: v for k, v in o.items() if k != "history"}
                                     for o in slim["opportunities"]]
        else:
            if now - self._last_cex < CEX_RECORD_SECONDS:
                return
            self._last_cex = now
            slim = {k: v for k, v in slim.items() if k not in ("heatmap", "hist", "mids")}
            slim["cross"] = slim["cross"][:6]
            slim["triangles"] = slim["triangles"][:4]
            slim["basis"] = slim["basis"][:4]
        slim["t"] = round(now - self.started, 2)
        self.frames.append(slim)

    def payload(self) -> dict[str, Any]:
        chains = sorted({f["chain"] for f in self.frames if f["type"] == "dex"})
        return {"version": 1, "recorded_at": self.started_iso,
                "duration_s": round(self.frames[-1]["t"], 1) if self.frames else 0,
                "chains": chains, "frames": self.frames}

    def save(self, path: Path) -> None:
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            json.dump(self.payload(), fh, separators=(",", ":"))


def load_frames(path: Path | None = None) -> dict[str, Any]:
    with gzip.open(path or demo_frames_path(), "rt", encoding="utf-8") as fh:
        data: dict[str, Any] = json.load(fh)
    return data


async def play_frames(hub: Hub, data: dict[str, Any], stop: asyncio.Event,
                      speed: float | None = 1.0, loop: bool = True) -> None:
    """Publish recorded frames at their original pace. speed None means no waiting."""
    hub.meta.update({"mode": "demo", "recorded_at": data["recorded_at"],
                     "duration_s": data["duration_s"], "chains": data["chains"]})
    while not stop.is_set():
        last = 0.0
        for frame in data["frames"]:
            if stop.is_set():
                return
            if speed is not None and frame["t"] > last:
                await asyncio.sleep((frame["t"] - last) / speed)
            last = frame["t"]
            hub.publish({k: v for k, v in frame.items() if k != "t"})
        if not loop:
            return
        await asyncio.sleep(0 if speed is None else 1.0)


# ---- cassette replay (deterministic, no network) ---------------------------


async def replay_cassette(cassette: Cassette, on_frame: Callable[[Frame], None] | None = None,
                          config: ScanConfig | None = None) -> ChainScanner:
    """Run the full scan pipeline against recorded RPC answers."""
    registry = load_registry()
    transport = ReplayTransport(cassette)
    scanner = make_scanner(registry, cassette.chain, transport, config)
    await scanner.setup()
    while transport.remaining("eth_blockNumber"):
        head = await scanner.rpc.block_number()
        if head <= scanner.last_block:
            continue
        frame = await scanner.scan_block(head)
        if on_frame is not None:
            on_frame(frame)
    return scanner
