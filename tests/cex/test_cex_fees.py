"""Tests for the taker fee table.

Written by Roman Baranov.
"""

from __future__ import annotations

from decimal import Decimal as D

from arb_radar.cex.fees import DEFAULT_TAKER_FEES, FALLBACK_TAKER_FEE, FeeSchedule
from arb_radar.cex.models import Symbol


def test_defaults_are_decimals_for_every_venue() -> None:
    assert set(DEFAULT_TAKER_FEES) == {"kraken", "coinbase", "binanceus", "okx"}
    assert all(isinstance(v, D) and D(0) < v < D("0.02") for v in DEFAULT_TAKER_FEES.values())


def test_default_lookup() -> None:
    fees = FeeSchedule()
    assert fees.taker("kraken", Symbol("BTC", "USD")) == D("0.0080")
    assert fees.taker("Coinbase") == D("0.0060")


def test_stable_pairs_use_their_own_rate() -> None:
    fees = FeeSchedule()
    assert fees.taker("kraken", Symbol("USDT", "USD")) == D("0.0020")
    assert fees.taker("coinbase", Symbol("USDT", "USD")) == D("0.000045")
    assert fees.taker("okx", Symbol("USDT", "USD")) == DEFAULT_TAKER_FEES["okx"]


def test_override_wins_everywhere() -> None:
    fees = FeeSchedule({"kraken": D("0.0010")})
    assert fees.taker("kraken", Symbol("BTC", "USD")) == D("0.0010")
    assert fees.taker("kraken", Symbol("USDT", "USD")) == D("0.0010")


def test_unknown_venue_gets_a_high_fallback() -> None:
    assert FeeSchedule().taker("nowhere") == FALLBACK_TAKER_FEE
    assert max(DEFAULT_TAKER_FEES.values()) <= FALLBACK_TAKER_FEE
