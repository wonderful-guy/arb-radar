"""Tests for market name normalisation.

Written by Roman Baranov.
"""

from __future__ import annotations

import pytest

from arb_radar.cex.models import Symbol
from arb_radar.cex.symbols import normalise_asset, parse_symbol


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("BTC/USD", "BTC/USD"),
        ("XBT/USD", "BTC/USD"),
        ("btc-usd", "BTC/USD"),
        ("BTC_USDT", "BTC/USDT"),
        ("BTCUSDT", "BTC/USDT"),
        ("BTCUSD", "BTC/USD"),
        ("XXBTZUSD", "BTC/USD"),
        ("XETHXXBT", "ETH/BTC"),
        ("ETH/XBT", "ETH/BTC"),
        ("ETHXBT", "ETH/BTC"),
        ("XBTUSDT", "BTC/USDT"),
        ("USDTZUSD", "USDT/USD"),
        ("USDCUSD", "USDC/USD"),
        ("USDCUSDT", "USDC/USDT"),
        ("XDG/USD", "DOGE/USD"),
        ("XDGUSD", "DOGE/USD"),
        ("SOLBTC", "SOL/BTC"),
    ],
)
def test_parse_symbol_forms(raw: str, expected: str) -> None:
    assert str(parse_symbol(raw)) == expected


def test_dollar_assets_stay_distinct() -> None:
    usd, usdt, usdc = (parse_symbol(f"BTC/{q}") for q in ("USD", "USDT", "USDC"))
    assert len({usd, usdt, usdc}) == 3
    assert normalise_asset("USDT") == "USDT"
    assert normalise_asset("USDC") == "USDC"
    assert normalise_asset("ZUSD") == "USD"


def test_unknown_assets_pass_through() -> None:
    assert normalise_asset("xtz") == "XTZ"
    assert normalise_asset("XRPL") == "XRPL"


def test_parse_symbol_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        parse_symbol("???")
    with pytest.raises(ValueError):
        Symbol.parse("BTCUSD")


def test_symbol_round_trip() -> None:
    assert Symbol.parse("eth/usdt") == Symbol("ETH", "USDT")
    assert str(Symbol("ETH", "USDT")) == "ETH/USDT"
