"""Records normalised events to a gzip JSONL tape and plays them back.

Written by Roman Baranov.

One line per event:

    {"t": 1797324850002, "x": "kraken", "s": "BTC/USD", "b": [["p","s"],..], "a": [..]}
    {"t": 1797324850100, "x": "okx", "st": 0, "d": "ConnectionClosed"}

Prices and sizes are stored as strings, so no precision is lost on the way.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import IO, Any, cast

from .models import Event, Level, OrderBook, StatusEvent, Symbol


def _num(value: Decimal) -> str:
    """Shortest exact text for a Decimal: 44597.90000000 becomes 44597.9."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def encode(event: Event, depth: int | None = None) -> str:
    if isinstance(event, StatusEvent):
        payload: dict[str, Any] = {
            "t": event.ts_ms, "x": event.exchange, "st": 1 if event.connected else 0,
            "d": event.detail,
        }  # fmt: skip
    else:
        payload = {
            "t": event.ts_ms,
            "x": event.exchange,
            "s": str(event.symbol),
            "b": [[_num(p), _num(s)] for p, s in event.bids[:depth]],
            "a": [[_num(p), _num(s)] for p, s in event.asks[:depth]],
        }
    return json.dumps(payload, separators=(",", ":"))


def _levels(raw: list[list[str]]) -> tuple[Level, ...]:
    return tuple((Decimal(p), Decimal(s)) for p, s in raw)


def decode(line: str) -> Event:
    data = json.loads(line)
    if "st" in data:
        return StatusEvent(data["x"], bool(data["st"]), int(data["t"]), str(data.get("d", "")))
    return OrderBook(
        exchange=data["x"],
        symbol=Symbol.parse(data["s"]),
        bids=_levels(data["b"]),
        asks=_levels(data["a"]),
        ts_ms=int(data["t"]),
    )


def _open(path: Path, mode: str) -> IO[str]:
    if path.suffix == ".gz":
        return cast(IO[str], gzip.open(path, mode + "t", encoding="utf-8"))
    return path.open(mode, encoding="utf-8")


def trim_side(levels: Sequence[Level], depth: int, value_cap: Decimal | None) -> tuple[Level, ...]:
    """Keep at most `depth` levels, and stop once they hold `value_cap` in quote units."""
    if value_cap is None:
        return tuple(levels[:depth])
    kept: list[Level] = []
    total = Decimal(0)
    for price, size in levels[:depth]:
        kept.append((price, size))
        total += price * size
        if total >= value_cap:
            break
    return tuple(kept)


class TapeWriter:
    """Appends events to a tape. A book is written only when it changed.

    `min_interval_ms` thins the tape further: at most one line per book in that time.
    `value_caps` maps a quote asset to the value each side needs to hold, for
    example {"USD": 30000}. Levels past that are dropped, which keeps deep books
    short on the tape while thin books keep all `depth` levels.
    """

    def __init__(
        self,
        path: str | Path,
        depth: int = 25,
        min_interval_ms: int = 0,
        value_caps: Mapping[str, Decimal] | None = None,
    ) -> None:
        self.path = Path(path)
        self.depth = depth
        self.min_interval_ms = min_interval_ms
        self.value_caps = dict(value_caps or {})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file: IO[str] | None = _open(self.path, "w")
        self._last: dict[tuple[str, Symbol], tuple[int, tuple[Level, ...], tuple[Level, ...]]] = {}
        self.written = 0

    def write(self, event: Event) -> bool:
        """Returns True when a line was written."""
        if self._file is None:
            raise ValueError("tape is closed")
        if isinstance(event, OrderBook):
            key = (event.exchange, event.symbol)
            cap = self.value_caps.get(event.symbol.quote)
            bids = trim_side(event.bids, self.depth, cap)
            asks = trim_side(event.asks, self.depth, cap)
            event = OrderBook(event.exchange, event.symbol, bids, asks, event.ts_ms)
            last = self._last.get(key)
            if last is not None:
                if event.ts_ms - last[0] < self.min_interval_ms:
                    return False
                if last[1] == bids and last[2] == asks:
                    return False
            self._last[key] = (event.ts_ms, bids, asks)
        else:
            # After a drop the next book must be written even if it looks the same.
            for key in [k for k in self._last if k[0] == event.exchange]:
                del self._last[key]
        self._file.write(encode(event, self.depth) + "\n")
        self.written += 1
        return True

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def __enter__(self) -> TapeWriter:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:  # fmt: skip
        self.close()


def read_tape(path: str | Path) -> Iterator[Event]:
    """Yields every event on a tape, in file order."""
    with _open(Path(path), "r") as handle:
        for line in handle:
            if line.strip():
                yield decode(line)


def _shift(event: Event, offset: int) -> Event:
    if offset == 0:
        return event
    if isinstance(event, StatusEvent):
        return StatusEvent(event.exchange, event.connected, event.ts_ms + offset, event.detail)
    return OrderBook(event.exchange, event.symbol, event.bids, event.asks, event.ts_ms + offset)


async def replay(
    path: str | Path,
    on_event: Callable[[Event], None],
    speed: float | None = None,
    stop: asyncio.Event | None = None,
    loop: bool = False,
) -> int:
    """Feed a tape to `on_event`. Returns the number of events sent.

    speed None plays as fast as possible. 1.0 plays in real time, 2.0 twice as fast.
    With loop=True the tape restarts at the end and timestamps keep moving forward.
    """
    sent = 0
    offset = 0
    while True:
        first: int | None = None
        last = 0
        for event in read_tape(path):
            if stop is not None and stop.is_set():
                return sent
            if first is None:
                first = event.ts_ms
            elif speed is not None and event.ts_ms > last:
                await asyncio.sleep((event.ts_ms - last) / 1000 / speed)
            elif sent % 500 == 0:
                await asyncio.sleep(0)  # let other tasks run during a fast replay
            last = max(last, event.ts_ms)
            on_event(_shift(event, offset))
            sent += 1
        if not loop or first is None:
            return sent
        offset += last - first + 1000


def demo_tape_path() -> Path:
    """The recorded tape that ships with the package."""
    return Path(__file__).resolve().parent.parent / "data" / "cex_demo.jsonl.gz"
