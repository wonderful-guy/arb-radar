"""Tracks each opportunity from first seen to gone.

Written by Roman Baranov.

The clock is a plain integer. The exchange side passes milliseconds, the
on-chain side passes block numbers. The tracker does not care which.

    observe(t1, {A})      A opens, first_seen = t1
    observe(t2, {A, B})   A still open, B opens
    observe(t3, {B})      A closes, ended_at = t3, lifetime = t3 - t1

An episode ends at the first observation where its key is missing, so a
lifetime is an upper bound that is at most one observation interval too long.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal


@dataclass(frozen=True)
class Observation:
    """One sighting of an opportunity at one clock value."""

    kind: str
    label: str
    metrics: Mapping[str, Decimal]
    detail: Mapping[str, str] = field(default_factory=dict)


@dataclass
class Episode:
    """The life of one opportunity key."""

    key: str
    kind: str
    label: str
    first_seen: int
    last_seen: int
    ended_at: int | None = None
    samples: int = 0
    peak: dict[str, Decimal] = field(default_factory=dict)
    last: dict[str, Decimal] = field(default_factory=dict)
    detail: dict[str, str] = field(default_factory=dict)

    @property
    def lifetime(self) -> int:
        """Clock units from first seen to gone (or to last seen if still open)."""
        end = self.ended_at if self.ended_at is not None else self.last_seen
        return end - self.first_seen


class Tracker:
    """Opens, updates and closes episodes as observations arrive."""

    def __init__(self, on_close: Callable[[Episode], None] | None = None) -> None:
        self._open: dict[str, Episode] = {}
        self.closed: list[Episode] = []
        self._on_close = on_close

    def observe(self, clock: int, active: Mapping[str, Observation]) -> list[Episode]:
        """Feed everything that is active at `clock`. Returns episodes that just closed."""
        for key, obs in active.items():
            ep = self._open.get(key)
            if ep is None:
                ep = Episode(key=key, kind=obs.kind, label=obs.label,
                             first_seen=clock, last_seen=clock)
                self._open[key] = ep
            ep.last_seen = clock
            ep.samples += 1
            ep.last = dict(obs.metrics)
            ep.detail = dict(obs.detail)
            for name, value in obs.metrics.items():
                if name not in ep.peak or value > ep.peak[name]:
                    ep.peak[name] = value
        gone = [key for key in self._open if key not in active]
        return [self._close(key, clock) for key in gone]

    def close_all(self, clock: int) -> list[Episode]:
        """Close every open episode, for example at the end of a replay."""
        return [self._close(key, clock) for key in list(self._open)]

    def open_episodes(self) -> list[Episode]:
        return list(self._open.values())

    def get(self, key: str) -> Episode | None:
        return self._open.get(key)

    def _close(self, key: str, clock: int) -> Episode:
        ep = self._open.pop(key)
        ep.ended_at = clock
        self.closed.append(ep)
        if self._on_close is not None:
            self._on_close(ep)
        return ep
