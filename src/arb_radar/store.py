"""SQLite storage for tracked opportunities and per-block scan results.

Written by Roman Baranov.

Three small tables. `episodes` has one row per opportunity from first seen to
gone, for both sides (clock is milliseconds for exchanges, block numbers on
chain). `blocks` has one row per scanned block. `books` keeps exchange order
book snapshots. Decimals are stored as text so nothing is rounded.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from .tracker import Episode

SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY,
    domain TEXT NOT NULL,
    key TEXT NOT NULL,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    ended_at INTEGER,
    samples INTEGER NOT NULL,
    peak TEXT NOT NULL,
    last TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS episodes_domain ON episodes (domain);
CREATE TABLE IF NOT EXISTS blocks (
    chain TEXT NOT NULL,
    block INTEGER NOT NULL,
    timestamp INTEGER NOT NULL,
    gas_gwei TEXT NOT NULL,
    pools INTEGER NOT NULL,
    candidates INTEGER NOT NULL,
    net_positive INTEGER NOT NULL,
    frame TEXT NOT NULL,
    PRIMARY KEY (chain, block)
);
CREATE TABLE IF NOT EXISTS books (
    ts_ms INTEGER NOT NULL,
    exchange TEXT NOT NULL,
    symbol TEXT NOT NULL,
    bids TEXT NOT NULL,
    asks TEXT NOT NULL
);
"""


def _dump(values: Mapping[str, Decimal]) -> str:
    return json.dumps({k: format(v, "f") for k, v in values.items()}, sort_keys=True)


def _load(text: str) -> dict[str, Decimal]:
    return {k: Decimal(v) for k, v in json.loads(text).items()}


class Store:
    """A thin wrapper around one SQLite file."""

    def __init__(self, path: Path | str) -> None:
        self._db = sqlite3.connect(str(path))
        self._db.executescript(SCHEMA)
        self._pending = 0

    def close(self) -> None:
        self._db.commit()
        self._db.close()

    def _tick(self) -> None:
        self._pending += 1
        if self._pending >= 200:
            self.commit()

    def commit(self) -> None:
        self._db.commit()
        self._pending = 0

    def save_episode(self, domain: str, ep: Episode) -> None:
        self._db.execute(
            "INSERT INTO episodes (domain, key, kind, label, first_seen, last_seen, ended_at,"
            " samples, peak, last, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (domain, ep.key, ep.kind, ep.label, ep.first_seen, ep.last_seen, ep.ended_at,
             ep.samples, _dump(ep.peak), _dump(ep.last), json.dumps(ep.detail, sort_keys=True)))
        self._tick()

    def episodes(self, domain_prefix: str = "") -> dict[str, list[Episode]]:
        """Episodes grouped by domain, for example 'cex' or 'dex:ethereum'."""
        out: dict[str, list[Episode]] = {}
        rows = self._db.execute(
            "SELECT domain, key, kind, label, first_seen, last_seen, ended_at, samples, peak,"
            " last, detail FROM episodes WHERE domain LIKE ? ORDER BY id",
            (domain_prefix + "%",))
        for row in rows:
            out.setdefault(row[0], []).append(Episode(
                key=row[1], kind=row[2], label=row[3], first_seen=row[4], last_seen=row[5],
                ended_at=row[6], samples=row[7], peak=_load(row[8]), last=_load(row[9]),
                detail=json.loads(row[10])))
        return out

    def save_block(self, frame: Mapping[str, Any]) -> None:
        opps = frame["opportunities"]
        gas = Decimal(frame["gas"]["base_gwei"]) + Decimal(frame["gas"]["priority_gwei"])
        slim = {k: frame[k] for k in ("chain", "block", "timestamp", "gas", "opportunities",
                                      "near")}
        self._db.execute(
            "INSERT OR REPLACE INTO blocks VALUES (?,?,?,?,?,?,?,?)",
            (frame["chain"], frame["block"], frame["timestamp"], format(gas, "f"),
             frame["pools_watched"], len(opps),
             sum(1 for o in opps if Decimal(o["net_usd"]) > 0),
             json.dumps(slim, separators=(",", ":"))))
        self._tick()

    def block_stats(self) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT chain, COUNT(*), MIN(block), MAX(block), MIN(timestamp), MAX(timestamp),"
            " SUM(candidates), SUM(net_positive), AVG(pools) FROM blocks GROUP BY chain"
            " ORDER BY chain")
        return [{"chain": r[0], "blocks": r[1], "first_block": r[2], "last_block": r[3],
                 "first_ts": r[4], "last_ts": r[5], "candidate_sightings": r[6],
                 "net_positive_sightings": r[7], "pools": round(r[8])} for r in rows]

    def save_book(self, ts_ms: int, exchange: str, symbol: str,
                  bids: list[list[str]], asks: list[list[str]]) -> None:
        self._db.execute("INSERT INTO books VALUES (?,?,?,?,?)",
                         (ts_ms, exchange, symbol, json.dumps(bids), json.dumps(asks)))
        self._tick()

    def book_count(self) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM books").fetchone()
        return int(row[0])
