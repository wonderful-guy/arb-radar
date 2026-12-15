"""Runs the live adapters and forwards every event to one callback.

Written by Roman Baranov.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable

from .adapters import BaseAdapter, build_adapters
from .adapters.base import now_ms
from .engine import CexConfig
from .fees import FeeSchedule
from .models import Event, StatusEvent, Symbol


async def _run_one(
    adapter: BaseAdapter, wanted: list[Symbol], on_event: Callable[[Event], None]
) -> None:
    """Find which of the wanted markets this venue lists, then stream them."""
    backoff = 2.0
    while True:
        try:
            listed = set(await adapter.list_markets())
            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            on_event(StatusEvent(adapter.name, False, now_ms(), f"markets: {type(exc).__name__}"))
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)
    symbols = [s for s in wanted if s in listed]
    if not symbols:
        on_event(StatusEvent(adapter.name, False, now_ms(), "no wanted markets listed"))
        return
    async for event in adapter.stream(symbols):
        on_event(event)


async def run_live(
    config: CexConfig, on_event: Callable[[Event], None], stop: asyncio.Event
) -> None:
    """Stream all configured venues until `stop` is set."""
    wanted = [Symbol.parse(s) for s in config.symbols]
    adapters = build_adapters(config.exchanges, config.depth, FeeSchedule(config.fees))
    tasks = [asyncio.create_task(_run_one(a, wanted, on_event)) for a in adapters]
    try:
        await stop.wait()
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
