"""The three exchange detectors: cross-exchange spread, triangular cycles, quote basis.

Written by Roman Baranov.

Every result is a simulation on public order books. Nothing here can trade.

Cross-exchange, same market on two venues:

    venue A asks                      venue B bids
    quote --buy, fee A--> base  ....  base --sell, fee B--> quote
                                 ^
          no transfer is assumed here: you would need quote on A and base on B
          before the trade, and you end up with the inventory the other way round

Triangular, three markets on one venue:

    USD --BTC/USD--> BTC --ETH/BTC--> ETH --ETH/USD--> USD     three taker fees
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise

from .book import (
    BPS,
    ONE,
    ZERO,
    bps,
    buy_with_quote,
    convert,
    quote_cost_for_base,
    sell_base,
    top_rate,
)
from .models import Level, OrderBook, Symbol
from .symbols import DOLLAR_LIKE

# --------------------------------------------------------------------------- cross


@dataclass(frozen=True)
class CrossQuote:
    """Buy on one venue, sell on the other, at one target size."""

    notional: Decimal  # target size in quote units
    filled: Decimal  # quote actually spent, lower when a book ran out
    gross_bps: Decimal  # return with no fees, on the filled size
    net_bps: Decimal  # return after both taker fees
    profit: Decimal  # net result in quote units, usually negative
    limiting: str  # "none", "buy book" or "sell book"

    @property
    def full(self) -> bool:
        return self.limiting == "none"


@dataclass(frozen=True)
class TransferEstimate:
    """What moving the bought coins to the selling venue would add. A rough estimate."""

    asset: str
    withdraw_fee: Decimal  # in asset units
    minutes: int
    net_bps: Decimal  # net return at the first notional after the withdrawal fee


@dataclass(frozen=True)
class CrossOpportunity:
    symbol: Symbol
    buy: str
    sell: str
    best_ask: Decimal
    best_bid: Decimal
    naive_bps: Decimal  # top of book only, no fees, no size: what naive scanners print
    quotes: tuple[CrossQuote, ...]
    profitable_size: Decimal  # quote size up to which each extra unit still pays after fees
    transfer: TransferEstimate | None = None


# Rough network withdrawal costs and arrival times. These are estimates for
# illustration only. Each venue sets its own fee per asset and network and
# changes it often, so check the venue's fee page before trusting any of them.
TRANSFER_ESTIMATES: dict[str, tuple[Decimal, int]] = {
    "BTC": (Decimal("0.0002"), 40),
    "ETH": (Decimal("0.002"), 6),
    "SOL": (Decimal("0.01"), 2),
    "USDT": (Decimal("3"), 6),
    "USDC": (Decimal("3"), 6),
}


def _run_cross(
    asks: Sequence[Level],
    bids: Sequence[Level],
    notional: Decimal,
    fee_buy: Decimal,
    fee_sell: Decimal,
    base_haircut: Decimal = ZERO,
) -> tuple[Decimal, Decimal, str]:
    """Returns (quote spent, quote received, limiting side)."""
    limiting = "none"
    buy = buy_with_quote(asks, notional, fee_buy)
    if buy.exhausted:
        limiting = "buy book"
    base = buy.received - base_haircut
    if base <= 0:
        return buy.spent, ZERO, limiting
    sell = sell_base(bids, base, fee_sell)
    if sell.exhausted:
        # The selling book is too thin. Shrink the buy so we only buy what we can sell.
        limiting = "sell book"
        gross_base = (sell.spent + base_haircut) / (ONE - fee_buy)
        cost, _ = quote_cost_for_base(asks, gross_base)
        return cost, sell.received, limiting
    return buy.spent, sell.received, limiting


def max_profitable_size(
    asks: Sequence[Level], bids: Sequence[Level], fee_buy: Decimal, fee_sell: Decimal
) -> Decimal:
    """Quote size up to which the next unit still makes money after both fees.

    Walks both books level by level and stops at the first pair of levels
    where bid * (1 - fee) * (1 - fee) is not above the ask.
    """
    keep = (ONE - fee_buy) * (ONE - fee_sell)
    total = ZERO
    i = j = 0
    ask_left = asks[0][1] if asks else ZERO
    bid_left = bids[0][1] if bids else ZERO
    while i < len(asks) and j < len(bids):
        ask_price, bid_price = asks[i][0], bids[j][0]
        if bid_price * keep <= ask_price:
            break
        # Buying q base gross leaves q * (1 - fee_buy) to sell.
        sellable_gross = bid_left / (ONE - fee_buy)
        take = ask_left if ask_left <= sellable_gross else sellable_gross
        total += take * ask_price
        ask_left -= take
        bid_left -= take * (ONE - fee_buy)
        if ask_left <= 0:
            i += 1
            ask_left = asks[i][1] if i < len(asks) else ZERO
        if bid_left <= 0:
            j += 1
            bid_left = bids[j][1] if j < len(bids) else ZERO
    return total


def naive_cross_bps(buy_book: OrderBook, sell_book: OrderBook) -> Decimal | None:
    """Best bid on the selling venue against best ask on the buying venue. No fees, no size."""
    if not buy_book.asks or not sell_book.bids:
        return None
    ask = buy_book.asks[0][0]
    return (sell_book.bids[0][0] - ask) / ask * BPS


def detect_cross(
    buy_book: OrderBook,
    sell_book: OrderBook,
    notionals: Sequence[Decimal],
    fee_buy: Decimal,
    fee_sell: Decimal,
    with_transfer: bool = True,
) -> CrossOpportunity | None:
    """Price buying on `buy_book` and selling on `sell_book`. None when a side is empty."""
    if buy_book.symbol != sell_book.symbol:
        raise ValueError("cross detector needs the same market on both venues")
    naive = naive_cross_bps(buy_book, sell_book)
    if naive is None:
        return None
    quotes: list[CrossQuote] = []
    for notional in notionals:
        spent, got, limiting = _run_cross(
            buy_book.asks, sell_book.bids, notional, fee_buy, fee_sell
        )
        if spent <= 0:
            continue
        g_spent, g_got, _ = _run_cross(buy_book.asks, sell_book.bids, spent, ZERO, ZERO)
        quotes.append(
            CrossQuote(
                notional=notional,
                filled=spent,
                gross_bps=bps(g_got, g_spent) if g_spent > 0 else ZERO,
                net_bps=bps(got, spent),
                profit=got - spent,
                limiting=limiting,
            )
        )
    transfer: TransferEstimate | None = None
    base = buy_book.symbol.base
    if with_transfer and notionals and base in TRANSFER_ESTIMATES:
        fee_units, minutes = TRANSFER_ESTIMATES[base]
        spent, got, _ = _run_cross(
            buy_book.asks, sell_book.bids, notionals[0], fee_buy, fee_sell, base_haircut=fee_units
        )
        if spent > 0:
            transfer = TransferEstimate(base, fee_units, minutes, bps(got, spent))
    return CrossOpportunity(
        symbol=buy_book.symbol,
        buy=buy_book.exchange,
        sell=sell_book.exchange,
        best_ask=buy_book.asks[0][0],
        best_bid=sell_book.bids[0][0],
        naive_bps=naive,
        quotes=tuple(quotes),
        profitable_size=max_profitable_size(buy_book.asks, sell_book.bids, fee_buy, fee_sell),
        transfer=transfer,
    )


# ---------------------------------------------------------------------- triangular

Cycle = tuple[str, str, str]  # (anchor, second, third); the path returns to the anchor


def find_cycles(markets: Iterable[Symbol], anchors: Sequence[str] = DOLLAR_LIKE) -> list[Cycle]:
    """All 3-leg cycles that start and end in an anchor currency. Both directions.

    A cycle that holds two anchors (USD > USDT > BTC > USD) is listed once,
    from the anchor that comes first in `anchors`, not once per rotation.
    """
    linked: dict[str, set[str]] = {}
    for m in markets:
        linked.setdefault(m.base, set()).add(m.quote)
        linked.setdefault(m.quote, set()).add(m.base)
    rank = {a: i for i, a in enumerate(anchors)}
    cycles: list[Cycle] = []
    for anchor in anchors:
        for x in sorted(linked.get(anchor, ())):
            for y in sorted(linked.get(x, ())):
                if y == anchor or anchor not in linked.get(y, ()):
                    continue
                if any(rank.get(c, len(rank)) < rank[anchor] for c in (x, y)):
                    continue
                cycles.append((anchor, x, y))
    return cycles


@dataclass(frozen=True)
class TriQuote:
    notional: Decimal  # target size in anchor units
    filled: Decimal  # anchor units actually sent round, lower when a book ran out
    gross_bps: Decimal
    net_bps: Decimal
    profit: Decimal
    full: bool


@dataclass(frozen=True)
class TriOpportunity:
    exchange: str
    path: tuple[str, str, str, str]
    naive_bps: Decimal
    quotes: tuple[TriQuote, ...]


def _market(books: Mapping[Symbol, OrderBook], a: str, b: str) -> OrderBook | None:
    return books.get(Symbol(a, b)) or books.get(Symbol(b, a))


def _run_cycle(
    legs: Sequence[tuple[OrderBook, str, Decimal]], amount: Decimal, with_fees: bool
) -> tuple[Decimal, Decimal | None]:
    """Send `amount` round the legs. Returns (output, None) or (0, scale) when a book ran out.

    `scale` is the fraction of the starting amount the thin leg could take.
    """
    current = amount
    for book, from_asset, fee in legs:
        fill = convert(book, from_asset, current, fee if with_fees else ZERO)
        if fill.exhausted:
            return ZERO, (fill.spent / current if current > 0 else ZERO)
        current = fill.received
    return current, None


def detect_triangle(
    exchange: str,
    books: Mapping[Symbol, OrderBook],
    cycle: Cycle,
    notionals: Sequence[Decimal],
    fee_for: Mapping[Symbol, Decimal] | Decimal,
) -> TriOpportunity | None:
    """Price one cycle on one venue. None when a market or a book side is missing."""
    path = (cycle[0], cycle[1], cycle[2], cycle[0])
    legs: list[tuple[OrderBook, str, Decimal]] = []
    naive = ONE
    for src, dst in pairwise(path):
        book = _market(books, src, dst)
        if book is None:
            return None
        rate = top_rate(book, src)
        if rate is None or not book.usable:
            return None
        naive *= rate
        fee = fee_for if isinstance(fee_for, Decimal) else fee_for[book.symbol]
        legs.append((book, src, fee))
    quotes: list[TriQuote] = []
    for notional in notionals:
        amount = notional
        out = ZERO
        full = True
        # When a leg is too thin, shrink the start and try again. A few rounds are enough.
        for _ in range(6):
            out, scale = _run_cycle(legs, amount, with_fees=True)
            if scale is None:
                break
            full = False
            amount = amount * scale * Decimal("0.999")
            if amount <= 0:
                break
        else:
            continue
        if amount <= 0:
            continue
        gross_out, gross_scale = _run_cycle(legs, amount, with_fees=False)
        if gross_scale is not None:
            # Without fees the later legs carry a little more, which a thin book may not take.
            gross_out = out
        quotes.append(
            TriQuote(
                notional=notional,
                filled=amount,
                gross_bps=bps(gross_out, amount),
                net_bps=bps(out, amount),
                profit=out - amount,
                full=full,
            )
        )
    return TriOpportunity(exchange, path, (naive - ONE) * BPS, tuple(quotes))


# --------------------------------------------------------------------------- basis


@dataclass(frozen=True)
class BasisRow:
    """One coin priced in two quote currencies on one venue.

    implied = mid(BASE/quote_a) / mid(BASE/quote_b) is the price of one quote_b
    in quote_a that the two markets agree on. basis_bps is how far that is from
    1.0. residual_bps compares it with the direct quote_b/quote_a market.
    """

    exchange: str
    base: str
    quote_a: str
    quote_b: str
    mid_a: Decimal
    mid_b: Decimal
    implied: Decimal
    basis_bps: Decimal
    direct: Decimal | None
    residual_bps: Decimal | None


def detect_basis(
    exchange: str, books: Mapping[Symbol, OrderBook], quotes: Sequence[str] = DOLLAR_LIKE
) -> list[BasisRow]:
    rows: list[BasisRow] = []
    bases = sorted({s.base for s in books if s.base not in quotes})
    for base in bases:
        for i, qa in enumerate(quotes):
            for qb in quotes[i + 1 :]:
                book_a, book_b = books.get(Symbol(base, qa)), books.get(Symbol(base, qb))
                if book_a is None or book_b is None:
                    continue
                mid_a, mid_b = book_a.mid, book_b.mid
                if mid_a is None or mid_b is None or mid_b == 0:
                    continue
                implied = mid_a / mid_b
                direct: Decimal | None = None
                straight, inverse = books.get(Symbol(qb, qa)), books.get(Symbol(qa, qb))
                if straight is not None and straight.mid:
                    direct = straight.mid
                elif inverse is not None and inverse.mid:
                    direct = ONE / inverse.mid
                rows.append(
                    BasisRow(
                        exchange=exchange,
                        base=base,
                        quote_a=qa,
                        quote_b=qb,
                        mid_a=mid_a,
                        mid_b=mid_b,
                        implied=implied,
                        basis_bps=(implied - ONE) * BPS,
                        direct=direct,
                        residual_bps=(implied / direct - ONE) * BPS if direct else None,
                    )
                )
    return rows
