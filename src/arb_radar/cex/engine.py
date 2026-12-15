"""Keeps the latest book per venue and market, runs the detectors, feeds the tracker.

Written by Roman Baranov.

    adapters or tape --> on_event --> books --+--> detectors --> tracker (lifetimes)
                                              |
                                              +--> snapshot() for the table and dashboard

Time comes only from event timestamps, never from the wall clock, so replaying
the same tape always gives the same episodes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..tracker import Observation, Tracker
from .detectors import (
    CrossOpportunity,
    Cycle,
    TriOpportunity,
    detect_basis,
    detect_cross,
    detect_triangle,
    find_cycles,
    naive_cross_bps,
)
from .fees import FeeSchedule
from .models import OrderBook, StatusEvent, Symbol

DEFAULT_EXCHANGES = ("kraken", "coinbase", "binanceus", "okx")
DEFAULT_SYMBOLS = (
    "BTC/USD", "ETH/USD", "SOL/USD", "BTC/USDT", "ETH/USDT", "SOL/USDT",
    "ETH/BTC", "USDT/USD", "USDC/USD",
)  # fmt: skip

_CENT = Decimal("0.01")
_ZERO = Decimal(0)
_ONE = Decimal(1)


@dataclass
class CexConfig:
    """Settings for the exchange side."""

    exchanges: tuple[str, ...] = DEFAULT_EXCHANGES
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS
    notionals: tuple[Decimal, ...] = (Decimal(1000), Decimal(10000))
    fees: dict[str, Decimal] = field(default_factory=dict)  # taker fee overrides per venue
    eval_interval_ms: int = 250  # run the detectors at most this often, in event time
    depth: int = 25  # price levels kept per side
    stale_ms: int = 5000  # ignore a venue that has been silent this long


@dataclass
class _Health:
    connected: bool = False
    last_ms: int = 0
    reconnects: int = 0
    seen: bool = False
    detail: str = ""


def _q(value: Decimal, exp: Decimal = _CENT) -> str:
    return str(value.quantize(exp))


def _label(notional: Decimal) -> str:
    return str(int(notional)) if notional == notional.to_integral_value() else str(notional)


class CexEngine:
    """Order book state plus detectors for a set of venues."""

    def __init__(self, config: CexConfig | None = None) -> None:
        self.config = config or CexConfig()
        self.fees = FeeSchedule(self.config.fees)
        self.tracker = Tracker()
        self._books: dict[tuple[str, Symbol], OrderBook] = {}
        self._health: dict[str, _Health] = {name: _Health() for name in self.config.exchanges}
        self._now = 0
        self._last_eval: int | None = None
        self._cycles: dict[str, tuple[frozenset[Symbol], list[Cycle]]] = {}
        self.evaluations = 0

    # ------------------------------------------------------------------ input

    def on_event(self, event: OrderBook | StatusEvent) -> None:
        health = self._health.setdefault(event.exchange, _Health())
        if isinstance(event, StatusEvent):
            if event.connected and health.seen:
                health.reconnects += 1
            if event.connected:
                health.seen = True
            else:
                # Books from a dead connection are stale. Drop them at once.
                for key in [k for k in self._books if k[0] == event.exchange]:
                    del self._books[key]
            health.connected = event.connected
            health.detail = event.detail
        else:
            self._books[(event.exchange, event.symbol)] = event
            health.connected = True
            health.seen = True
        health.last_ms = max(health.last_ms, event.ts_ms)
        self._now = max(self._now, event.ts_ms)
        if self._last_eval is None or self._now - self._last_eval >= self.config.eval_interval_ms:
            self.evaluate(self._now)

    def finish(self) -> None:
        """Close every open episode at the last event time. Call at the end of a replay."""
        self.tracker.close_all(self._now)

    # --------------------------------------------------------------- detectors

    def _fresh(self, now: int) -> dict[str, dict[Symbol, OrderBook]]:
        """Usable books per venue, leaving out venues that are down or silent."""
        out: dict[str, dict[Symbol, OrderBook]] = {}
        for (exchange, symbol), book in self._books.items():
            health = self._health[exchange]
            if not health.connected or now - health.last_ms > self.config.stale_ms:
                continue
            if book.usable:
                out.setdefault(exchange, {})[symbol] = book
        return out

    def _cycles_for(self, exchange: str, books: Mapping[Symbol, OrderBook]) -> list[Cycle]:
        markets = frozenset(books)
        cached = self._cycles.get(exchange)
        if cached is None or cached[0] != markets:
            cached = (markets, find_cycles(sorted(markets)))
            self._cycles[exchange] = cached
        return cached[1]

    def _fee_map(self, exchange: str, books: Mapping[Symbol, OrderBook]) -> dict[Symbol, Decimal]:
        return {symbol: self.fees.taker(exchange, symbol) for symbol in books}

    def _cross(
        self, fresh: Mapping[str, Mapping[Symbol, OrderBook]], only_positive: bool
    ) -> list[CrossOpportunity]:
        found: list[CrossOpportunity] = []
        venues = sorted(fresh)
        for buy in venues:
            for sell in venues:
                if buy == sell:
                    continue
                for symbol, buy_book in fresh[buy].items():
                    sell_book = fresh[sell].get(symbol)
                    if sell_book is None:
                        continue
                    if only_positive:
                        naive = naive_cross_bps(buy_book, sell_book)
                        if naive is None or naive <= 0:
                            continue
                    opp = detect_cross(
                        buy_book,
                        sell_book,
                        self.config.notionals,
                        self.fees.taker(buy, symbol),
                        self.fees.taker(sell, symbol),
                        with_transfer=not only_positive,
                    )
                    if opp is not None:
                        found.append(opp)
        return found

    def _triangles(self, fresh: Mapping[str, Mapping[Symbol, OrderBook]]) -> list[TriOpportunity]:
        found: list[TriOpportunity] = []
        for exchange in sorted(fresh):
            books = fresh[exchange]
            fee_map = self._fee_map(exchange, books)
            for cycle in self._cycles_for(exchange, books):
                opp = detect_triangle(exchange, books, cycle, self.config.notionals, fee_map)
                if opp is not None:
                    found.append(opp)
        return found

    def _metrics(
        self, naive: Decimal, quotes: Mapping[Decimal, tuple[Decimal, Decimal, bool]]
    ) -> dict[str, Decimal]:
        metrics = {"naive_bps": naive}
        for notional in self.config.notionals:
            label = _label(notional)
            gross, net, full = quotes.get(notional, (Decimal(-10000), Decimal(-10000), False))
            metrics[f"gross_bps@{label}"] = gross
            metrics[f"net_bps@{label}"] = net
            metrics[f"filled@{label}"] = _ONE if full else _ZERO
            # 1 only when the full size is filled and still pays after fees, at the same moment.
            metrics[f"survives@{label}"] = _ONE if full and net > 0 else _ZERO
        return metrics

    def evaluate(self, now: int) -> None:
        """Run the detectors once and tell the tracker what is alive right now.

        An episode is alive while the naive top of book spread is positive.
        That is the widest definition, the one a naive scanner would use.
        """
        self._last_eval = now
        self.evaluations += 1
        fresh = self._fresh(now)
        active: dict[str, Observation] = {}
        for c in self._cross(fresh, only_positive=True):
            key = f"cross|{c.symbol}|{c.buy}>{c.sell}"
            quotes = {q.notional: (q.gross_bps, q.net_bps, q.full) for q in c.quotes}
            active[key] = Observation(
                kind="cross",
                label=f"{c.symbol} {c.buy} > {c.sell}",
                metrics=self._metrics(c.naive_bps, quotes),
                detail={"symbol": str(c.symbol), "buy": c.buy, "sell": c.sell},
            )
        for t in self._triangles(fresh):
            if t.naive_bps <= 0:
                continue
            route = ">".join(t.path)
            tri_quotes = {q.notional: (q.gross_bps, q.net_bps, q.full) for q in t.quotes}
            active[f"tri|{t.exchange}|{route}"] = Observation(
                kind="tri",
                label=f"{t.exchange} {route}",
                metrics=self._metrics(t.naive_bps, tri_quotes),
                detail={"exchange": t.exchange, "path": route},
            )
        self.tracker.observe(now, active)

    # ------------------------------------------------------------------ output

    def mid(self, exchange: str, symbol: str) -> Decimal | None:
        book = self._books.get((exchange, Symbol.parse(symbol)))
        return book.mid if book is not None and book.usable else None

    def _age(self, key: str, now: int) -> int | None:
        ep = self.tracker.get(key)
        return now - ep.first_seen if ep is not None else None

    def snapshot(self) -> dict[str, Any]:
        """Everything the table and the dashboard need, as plain JSON types."""
        now = self._now
        fresh = self._fresh(now)
        first = self.config.notionals[0] if self.config.notionals else Decimal(1000)

        cross_rows: list[tuple[Decimal, dict[str, Any]]] = []
        heat: dict[str, dict[str, dict[str, str]]] = {}
        for c in self._cross(fresh, only_positive=False):
            if not c.quotes:
                continue
            head = next((q for q in c.quotes if q.notional == first), c.quotes[0])
            heat.setdefault(str(c.symbol), {}).setdefault(c.buy, {})[c.sell] = _q(head.net_bps)
            cross_rows.append(
                (
                    head.net_bps,
                    {
                        "symbol": str(c.symbol),
                        "buy": c.buy,
                        "sell": c.sell,
                        "best_ask": str(c.best_ask),
                        "best_bid": str(c.best_bid),
                        "naive_bps": _q(c.naive_bps),
                        "fee_buy_bps": _q(self.fees.taker(c.buy, c.symbol) * 10000),
                        "fee_sell_bps": _q(self.fees.taker(c.sell, c.symbol) * 10000),
                        "quotes": [
                            {
                                "notional": _label(q.notional),
                                "filled": _q(q.filled),
                                "gross_bps": _q(q.gross_bps),
                                "net_bps": _q(q.net_bps),
                                "profit": _q(q.profit),
                                "limiting": q.limiting,
                                "full": q.full,
                            }
                            for q in c.quotes
                        ],
                        "profitable_size": _q(c.profitable_size),
                        "age_ms": self._age(f"cross|{c.symbol}|{c.buy}>{c.sell}", now)
                        if c.naive_bps > 0
                        else None,
                        "transfer": None
                        if c.transfer is None
                        else {
                            "asset": c.transfer.asset,
                            "withdraw_fee": str(c.transfer.withdraw_fee),
                            "minutes": c.transfer.minutes,
                            "net_bps": _q(c.transfer.net_bps),
                            "note": "estimate",
                        },
                    },
                )
            )
        cross_rows.sort(key=lambda item: item[0], reverse=True)

        tri_rows: list[tuple[Decimal, dict[str, Any]]] = []
        for t in self._triangles(fresh):
            if not t.quotes:
                continue
            route = ">".join(t.path)
            tri_rows.append(
                (
                    t.quotes[0].net_bps,
                    {
                        "exchange": t.exchange,
                        "path": list(t.path),
                        "naive_bps": _q(t.naive_bps),
                        "quotes": [
                            {
                                "notional": _label(q.notional),
                                "filled": _q(q.filled),
                                "gross_bps": _q(q.gross_bps),
                                "net_bps": _q(q.net_bps),
                                "profit": _q(q.profit),
                                "full": q.full,
                            }
                            for q in t.quotes
                        ],
                        "age_ms": self._age(f"tri|{t.exchange}|{route}", now)
                        if t.naive_bps > 0
                        else None,
                    },
                )
            )
        tri_rows.sort(key=lambda item: item[0], reverse=True)

        basis_rows: list[dict[str, Any]] = []
        for exchange in sorted(fresh):
            for b in detect_basis(exchange, fresh[exchange]):
                basis_rows.append(
                    {
                        "exchange": b.exchange,
                        "base": b.base,
                        "quote_a": b.quote_a,
                        "quote_b": b.quote_b,
                        "mid_a": str(b.mid_a),
                        "mid_b": str(b.mid_b),
                        "implied": _q(b.implied, Decimal("0.000001")),
                        "basis_bps": _q(b.basis_bps),
                        "direct": None if b.direct is None else _q(b.direct, Decimal("0.000001")),
                        "residual_bps": None if b.residual_bps is None else _q(b.residual_bps),
                    }
                )

        venues = sorted(self._health)
        heatmap = {
            symbol: {
                "venues": venues,
                "notional": _label(first),
                # rows are the buying venue, columns the selling venue, values net bps
                "net_bps": [
                    [None if b == s else matrix.get(b, {}).get(s) for s in venues] for b in venues
                ],
            }
            for symbol, matrix in sorted(heat.items())
        }

        health = {}
        for name in venues:
            h = self._health[name]
            health[name] = {
                "connected": h.connected and h.seen and now - h.last_ms <= self.config.stale_ms,
                "last_ms": h.last_ms,
                "age_ms": now - h.last_ms if h.seen else None,
                "books": sum(1 for key in self._books if key[0] == name),
                "reconnects": h.reconnects,
                "detail": h.detail,
            }

        return {
            "ts_ms": now,
            "notionals": [_label(n) for n in self.config.notionals],
            "cross": [row for _, row in cross_rows],
            "triangles": [row for _, row in tri_rows],
            "basis": basis_rows,
            "heatmap": heatmap,
            "health": health,
            "open_episodes": len(self.tracker.open_episodes()),
            "closed_episodes": len(self.tracker.closed),
        }
