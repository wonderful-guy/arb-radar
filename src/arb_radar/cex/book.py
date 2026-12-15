"""Walks an order book to see what a market order of a given size would really get.

Written by Roman Baranov.

    asks (we buy)          spend 1000 quote
    price   size
    100     4      take 4 for 400      left 600
    101     5      take 5 for 505      left  95
    102     9      take 95/102         left   0
                   average price = 1000 / base bought

The taker fee is taken from what we receive. Venues differ on which side they
charge, but the result differs only by about fee squared, far below one bps.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from .models import Level, OrderBook

ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal(10000)


@dataclass(frozen=True)
class Fill:
    """Result of one simulated market order."""

    spent: Decimal  # what left our hands (quote when buying, base when selling)
    received: Decimal  # what we got, after the fee
    fee: Decimal  # fee amount, in units of the received asset
    avg_price: Decimal | None  # quote per base before fees, None when nothing filled
    levels: int  # price levels touched
    exhausted: bool  # True when the book ran out before the order was filled


def buy_with_quote(asks: Sequence[Level], quote_amount: Decimal, fee: Decimal = ZERO) -> Fill:
    """Spend `quote_amount` lifting asks. Receive base."""
    remaining = quote_amount
    base = ZERO
    levels = 0
    for price, size in asks:
        if remaining <= 0:
            break
        levels += 1
        cost = price * size
        if cost <= remaining:
            base += size
            remaining -= cost
        else:
            base += remaining / price
            remaining = ZERO
    spent = quote_amount - remaining
    fee_amount = base * fee
    return Fill(
        spent=spent,
        received=base - fee_amount,
        fee=fee_amount,
        avg_price=spent / base if base > 0 else None,
        levels=levels,
        exhausted=remaining > 0,
    )


def sell_base(bids: Sequence[Level], base_amount: Decimal, fee: Decimal = ZERO) -> Fill:
    """Sell `base_amount` hitting bids. Receive quote."""
    remaining = base_amount
    quote = ZERO
    levels = 0
    for price, size in bids:
        if remaining <= 0:
            break
        levels += 1
        take = size if size <= remaining else remaining
        quote += take * price
        remaining -= take
    sold = base_amount - remaining
    fee_amount = quote * fee
    return Fill(
        spent=sold,
        received=quote - fee_amount,
        fee=fee_amount,
        avg_price=quote / sold if sold > 0 else None,
        levels=levels,
        exhausted=remaining > 0,
    )


def quote_cost_for_base(asks: Sequence[Level], base_amount: Decimal) -> tuple[Decimal, bool]:
    """Quote needed to buy exactly `base_amount` before fees. Second value: book ran out."""
    remaining = base_amount
    cost = ZERO
    for price, size in asks:
        if remaining <= 0:
            break
        take = size if size <= remaining else remaining
        cost += take * price
        remaining -= take
    return cost, remaining > 0


def convert(book: OrderBook, from_asset: str, amount: Decimal, fee: Decimal = ZERO) -> Fill:
    """Turn `amount` of one side of the market into the other side, as a taker."""
    if from_asset == book.symbol.quote:
        return buy_with_quote(book.asks, amount, fee)
    if from_asset == book.symbol.base:
        return sell_base(book.bids, amount, fee)
    raise ValueError(f"{from_asset} is not part of {book.symbol}")


def top_rate(book: OrderBook, from_asset: str) -> Decimal | None:
    """Best price for a tiny order, as units received per unit given. No fee."""
    if from_asset == book.symbol.quote:
        return ONE / book.asks[0][0] if book.asks else None
    if from_asset == book.symbol.base:
        return book.bids[0][0] if book.bids else None
    raise ValueError(f"{from_asset} is not part of {book.symbol}")


def bps(out: Decimal, start: Decimal) -> Decimal:
    """Return on `start` in basis points. 1 bps is 0.01 percent."""
    return (out - start) / start * BPS
