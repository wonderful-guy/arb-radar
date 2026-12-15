"""Tests for order book walking and for exact decimal math.

Written by Roman Baranov.
"""

from __future__ import annotations

import ast
from decimal import Decimal as D
from pathlib import Path

import pytest

import arb_radar.cex as cex_pkg
from arb_radar.cex.book import (
    bps,
    buy_with_quote,
    convert,
    quote_cost_for_base,
    sell_base,
    top_rate,
)
from arb_radar.cex.models import OrderBook, Symbol

ASKS = ((D(100), D(4)), (D(101), D(5)), (D(102), D(9)))
BIDS = ((D(99), D(2)), (D(98), D(3)), (D(95), D(10)))


def test_buy_walks_three_levels() -> None:
    fill = buy_with_quote(ASKS, D(1000))
    # 400 at 100, 505 at 101, the last 95 at 102
    assert fill.received == D(4) + D(5) + D(95) / D(102)
    assert fill.spent == D(1000)
    assert fill.levels == 3
    assert not fill.exhausted
    assert fill.avg_price == D(1000) / fill.received
    assert D(100) < fill.avg_price < D(102)


def test_buy_fee_comes_out_of_what_is_received() -> None:
    fill = buy_with_quote(ASKS, D(400), D("0.004"))
    assert fill.received == D("3.984")
    assert fill.fee == D("0.016")
    assert fill.avg_price == D(100)


def test_buy_reports_a_book_that_runs_out() -> None:
    fill = buy_with_quote(ASKS, D(5000))
    assert fill.exhausted
    assert fill.spent == D(400) + D(505) + D(918)
    assert fill.received == D(18)


def test_sell_walks_bids() -> None:
    fill = sell_base(BIDS, D(4), D("0.001"))
    gross = D(2) * D(99) + D(2) * D(98)
    assert fill.spent == D(4)
    assert fill.received == gross * D("0.999")
    assert fill.avg_price == gross / D(4)
    assert fill.levels == 2
    assert not fill.exhausted


def test_sell_reports_a_book_that_runs_out() -> None:
    fill = sell_base(BIDS, D(20))
    assert fill.exhausted
    assert fill.spent == D(15)


def test_empty_book_fills_nothing() -> None:
    fill = buy_with_quote((), D(100))
    assert fill.exhausted and fill.received == 0 and fill.avg_price is None
    assert sell_base((), D(1)).avg_price is None


def test_quote_cost_for_base() -> None:
    assert quote_cost_for_base(ASKS, D(6)) == (D(400) + D(202), False)
    assert quote_cost_for_base(ASKS, D(100)) == (D(400) + D(505) + D(918), True)


def test_convert_picks_the_side_from_the_asset() -> None:
    book = OrderBook("x", Symbol("ETH", "BTC"), ((D("0.05"), D(10)),), ((D("0.06"), D(10)),), 0)
    assert convert(book, "BTC", D("0.6")).received == D(10)
    assert convert(book, "ETH", D(2)).received == D("0.10")
    assert top_rate(book, "ETH") == D("0.05")
    assert top_rate(book, "BTC") == D(1) / D("0.06")
    with pytest.raises(ValueError):
        convert(book, "USD", D(1))


def test_bps() -> None:
    assert bps(D("1001"), D("1000")) == D(10)
    assert bps(D("999"), D("1000")) == D(-10)


def test_decimal_is_exact_where_float_is_not() -> None:
    """Sell 0.1 + 0.2 into a bid of exactly 0.3.

    With floats the sum is 0.30000000000000004, the order is larger than the
    bid and the book looks exhausted. With Decimal it fits to the last digit.
    """
    bids = ((D("1"), D("0.3")),)
    exact = sell_base(bids, D("0.1") + D("0.2"))
    assert not exact.exhausted
    assert exact.received == D("0.3")
    assert 0.1 + 0.2 > 0.3  # what binary floats would have fed in
    wrong = sell_base(bids, D(0.1 + 0.2))
    assert wrong.exhausted


def test_large_and_tiny_amounts_keep_every_digit() -> None:
    asks = ((D("0.00000123"), D("1000000000")),)
    fill = buy_with_quote(asks, D("1230"))
    assert fill.received == D("1000000000")
    assert fill.spent == D("1230")
    assert not fill.exhausted


def test_money_modules_hold_no_floats() -> None:
    """No float literal and no float() call in the modules that do money math."""
    root = Path(cex_pkg.__file__).parent
    for name in ("book.py", "detectors.py", "fees.py", "models.py", "report.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant):
                assert not isinstance(node.value, float), f"float literal in {name}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"float() call in {name}"
