"""Tests for the cross-exchange, triangular and basis detectors on hand-built books.

Written by Roman Baranov.
"""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from arb_radar.cex.detectors import (
    TRANSFER_ESTIMATES,
    detect_basis,
    detect_cross,
    detect_triangle,
    find_cycles,
    max_profitable_size,
)
from arb_radar.cex.models import Level, OrderBook, Symbol

FEE = D("0.001")


def book(
    exchange: str, symbol: str, bids: list[tuple[str, str]], asks: list[tuple[str, str]]
) -> OrderBook:
    def side(rows: list[tuple[str, str]]) -> tuple[Level, ...]:
        return tuple((D(p), D(s)) for p, s in rows)

    return OrderBook(exchange, Symbol.parse(symbol), side(bids), side(asks), 0)


def test_cross_gross_and_net() -> None:
    a = book("a", "ABC/USD", [("99", "100")], [("100", "100")])
    b = book("b", "ABC/USD", [("101", "100")], [("102", "100")])
    opp = detect_cross(a, b, [D(1000)], FEE, FEE)
    assert opp is not None
    assert opp.naive_bps == D(100)
    q = opp.quotes[0]
    assert q.gross_bps == D(100)
    # 10 units less 0.1%, sold at 101, less 0.1% again
    assert q.filled == D(1000)
    assert q.profit == D(10) * D("0.999") * D(101) * D("0.999") - D(1000)
    assert q.net_bps == q.profit / D(1000) * D(10000)
    assert D("79.8") < q.net_bps < D("79.9")
    assert q.limiting == "none" and q.full


def test_cross_fees_can_eat_the_whole_spread() -> None:
    a = book("a", "ABC/USD", [("99", "100")], [("100", "100")])
    b = book("b", "ABC/USD", [("100.5", "100")], [("102", "100")])
    opp = detect_cross(a, b, [D(1000)], D("0.004"), D("0.004"))
    assert opp is not None
    assert opp.naive_bps == D(50)
    assert opp.quotes[0].gross_bps == D(50)
    assert opp.quotes[0].net_bps < 0
    assert opp.profitable_size == 0


def test_cross_depth_makes_size_worse() -> None:
    a = book("a", "ABC/USD", [("99", "1")], [("100", "5"), ("101", "5"), ("103", "500")])
    b = book("b", "ABC/USD", [("102", "5"), ("100", "500")], [("104", "1")])
    opp = detect_cross(a, b, [D(500), D(10000)], D(0), D(0))
    assert opp is not None
    small, large = opp.quotes
    assert small.net_bps == D(200)
    assert large.net_bps < 0 < small.net_bps
    assert large.full


def test_cross_limited_by_the_selling_book() -> None:
    a = book("a", "ABC/USD", [("99", "100")], [("100", "100")])
    b = book("b", "ABC/USD", [("101", "5")], [("102", "100")])
    opp = detect_cross(a, b, [D(1000)], FEE, FEE)
    assert opp is not None
    q = opp.quotes[0]
    assert q.limiting == "sell book" and not q.full
    # only 5 can be sold, so only 5 / 0.999 is bought
    assert q.filled == D(5) / D("0.999") * D(100)
    assert q.profit == D(5) * D(101) * D("0.999") - q.filled


def test_cross_limited_by_the_buying_book() -> None:
    a = book("a", "ABC/USD", [("99", "100")], [("100", "5")])
    b = book("b", "ABC/USD", [("101", "100")], [("102", "100")])
    opp = detect_cross(a, b, [D(1000)], FEE, FEE)
    assert opp is not None
    assert opp.quotes[0].limiting == "buy book"
    assert opp.quotes[0].filled == D(500)


def test_cross_needs_the_same_market() -> None:
    a = book("a", "BTC/USD", [("99", "1")], [("100", "1")])
    b = book("b", "BTC/USDT", [("101", "1")], [("102", "1")])
    with pytest.raises(ValueError):
        detect_cross(a, b, [D(1000)], FEE, FEE)


def test_cross_empty_side_gives_none() -> None:
    a = book("a", "BTC/USD", [("99", "1")], [])
    b = book("b", "BTC/USD", [("101", "1")], [("102", "1")])
    assert detect_cross(a, b, [D(1000)], FEE, FEE) is None


def test_max_profitable_size_stops_where_the_edge_ends() -> None:
    asks = ((D(100), D(1)), (D(101), D(1)), (D(103), D(1)))
    bids = ((D(102), D(5)),)
    assert max_profitable_size(asks, bids, D(0), D(0)) == D(201)
    # with 0.5% per leg the 101 level no longer pays: 102 * 0.995 * 0.995 = 100.98
    assert max_profitable_size(asks, bids, D("0.005"), D("0.005")) == D(100)
    assert max_profitable_size(asks, ((D(99), D(5)),), D(0), D(0)) == 0


def test_transfer_variant_is_worse_than_the_inventory_variant() -> None:
    a = book("a", "BTC/USD", [("39990", "5")], [("40000", "5")])
    b = book("b", "BTC/USD", [("40400", "5")], [("40410", "5")])
    opp = detect_cross(a, b, [D(1000)], FEE, FEE)
    assert opp is not None and opp.transfer is not None
    fee_units, minutes = TRANSFER_ESTIMATES["BTC"]
    assert opp.transfer.withdraw_fee == fee_units and opp.transfer.minutes == minutes
    assert opp.transfer.net_bps < opp.quotes[0].net_bps
    # 0.0002 BTC at about 40400 is about 8 dollars on 1000, about 80 bps
    assert D(75) < opp.quotes[0].net_bps - opp.transfer.net_bps < D(85)


def test_find_cycles_lists_both_directions() -> None:
    markets = [Symbol.parse(s) for s in ("BTC/USD", "ETH/USD", "ETH/BTC")]
    assert find_cycles(markets) == [("USD", "BTC", "ETH"), ("USD", "ETH", "BTC")]


def test_find_cycles_does_not_repeat_rotations() -> None:
    markets = [
        Symbol.parse(s)
        for s in ("BTC/USD", "ETH/USD", "ETH/BTC", "USDT/USD", "BTC/USDT", "ETH/USDT")
    ]
    cycles = find_cycles(markets)
    assert len(cycles) == len(set(cycles))
    # USD first: its cycles may pass through USDT
    assert ("USD", "USDT", "BTC") in cycles and ("USD", "BTC", "USDT") in cycles
    # USDT cycles never hold USD, those were already listed from the USD side
    usdt = [c for c in cycles if c[0] == "USDT"]
    assert usdt == [("USDT", "BTC", "ETH"), ("USDT", "ETH", "BTC")]
    assert len(cycles) == 8


def test_find_cycles_needs_three_linked_markets() -> None:
    assert find_cycles([Symbol.parse("BTC/USD"), Symbol.parse("ETH/USD")]) == []


def tri_books() -> dict[Symbol, OrderBook]:
    books = [
        book("x", "BTC/USD", [("99", "1000")], [("100", "1000")]),
        book("x", "ETH/BTC", [("0.09", "100000")], [("0.1", "100000")]),
        book("x", "ETH/USD", [("10.2", "100000")], [("10.3", "100000")]),
    ]
    return {b.symbol: b for b in books}


def test_triangle_known_answer() -> None:
    opp = detect_triangle("x", tri_books(), ("USD", "BTC", "ETH"), [D(1000)], FEE)
    assert opp is not None
    assert opp.path == ("USD", "BTC", "ETH", "USD")
    # 1000 USD buys 10 BTC, which buys 100 ETH, which sells for 1020 USD
    assert opp.naive_bps == D(200)
    q = opp.quotes[0]
    assert q.gross_bps == D(200)
    assert q.profit == D(1020) * D("0.999") ** 3 - D(1000)
    assert D("169.4") < q.net_bps < D("169.5")
    assert q.full and q.filled == D(1000)


def test_triangle_other_direction_loses() -> None:
    opp = detect_triangle("x", tri_books(), ("USD", "ETH", "BTC"), [D(1000)], FEE)
    assert opp is not None
    assert opp.naive_bps < 0 and opp.quotes[0].net_bps < opp.quotes[0].gross_bps < 0


def test_triangle_three_fees_are_charged() -> None:
    free = detect_triangle("x", tri_books(), ("USD", "BTC", "ETH"), [D(1000)], D(0))
    paid = detect_triangle("x", tri_books(), ("USD", "BTC", "ETH"), [D(1000)], D("0.01"))
    assert free is not None and paid is not None
    ratio = (D(1000) + paid.quotes[0].profit) / (D(1000) + free.quotes[0].profit)
    assert ratio == D("0.99") ** 3


def test_triangle_shrinks_when_a_leg_is_thin() -> None:
    books = tri_books()
    thin = book("x", "ETH/BTC", [("0.09", "20")], [("0.1", "20")])
    books[thin.symbol] = thin
    opp = detect_triangle("x", books, ("USD", "BTC", "ETH"), [D(1000)], FEE)
    assert opp is not None
    q = opp.quotes[0]
    assert not q.full
    # 20 ETH costs 2 BTC, about 200 USD
    assert D(190) < q.filled < D(201)
    assert q.net_bps > 0


def test_triangle_missing_market_gives_none() -> None:
    books = tri_books()
    del books[Symbol.parse("ETH/BTC")]
    assert detect_triangle("x", books, ("USD", "BTC", "ETH"), [D(1000)], FEE) is None


def test_basis_implied_against_direct() -> None:
    books = [
        book("x", "BTC/USD", [("39990", "1")], [("40010", "1")]),
        book("x", "BTC/USDT", [("40030", "1")], [("40050", "1")]),
        book("x", "USDT/USD", [("0.9989", "1000")], [("0.9991", "1000")]),
    ]
    rows = detect_basis("x", {b.symbol: b for b in books})
    assert len(rows) == 1
    row = rows[0]
    assert (row.base, row.quote_a, row.quote_b) == ("BTC", "USD", "USDT")
    assert row.implied == D(40000) / D(40040)
    assert row.direct == D("0.9990")
    assert D(-10) < row.basis_bps < D("-9.9")  # USDT trades about 10 bps under a dollar
    assert row.residual_bps is not None and abs(row.residual_bps) < D("0.02")


def test_basis_without_a_direct_market() -> None:
    books = [
        book("x", "BTC/USDT", [("40030", "1")], [("40050", "1")]),
        book("x", "BTC/USDC", [("39990", "1")], [("40010", "1")]),
    ]
    rows = detect_basis("x", {b.symbol: b for b in books})
    assert len(rows) == 1
    assert (rows[0].quote_a, rows[0].quote_b) == ("USDT", "USDC")
    assert rows[0].direct is None and rows[0].residual_bps is None
    assert rows[0].basis_bps > 0
