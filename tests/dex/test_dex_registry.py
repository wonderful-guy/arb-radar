"""The DEX registry file must be well formed, because it is the only place
addresses live.

Written by Roman Baranov.
"""

from __future__ import annotations

import copy
import tomllib
from typing import Any

import pytest

from arb_radar.dex.abi import checksum
from arb_radar.dex.registry import (
    FAMILIES,
    RegistryError,
    default_path,
    load_registry,
    parse_registry,
)

CHAINS = {"ethereum": 1, "base": 8453, "arbitrum": 42161, "bnb": 56, "polygon": 137,
          "optimism": 10}


def raw() -> dict[str, Any]:
    with default_path().open("rb") as fh:
        return tomllib.load(fh)


def test_bundled_registry_loads() -> None:
    reg = load_registry()
    assert {name: c.id for name, c in reg.chains.items()} == CHAINS
    assert len([d for d in reg.dexes if d.verified]) >= 40
    assert reg.unsupported, "known but unsupported DEXes must be listed with a reason"


def test_every_address_is_checksummed_and_sourced() -> None:
    reg = load_registry()
    for token in reg.tokens:
        assert checksum(token.address) == token.address, token
        assert token.source.startswith("https://"), token
        assert 0 < token.decimals <= 18
    for dex in reg.dexes:
        assert dex.family in FAMILIES, dex
        assert dex.source.startswith("https://"), dex
        for address in (dex.factory, dex.quoter, dex.state_view):
            if address:
                assert checksum(address) == address, dex
        if dex.verified:
            assert dex.checked, f"{dex.key} is verified but has no check date"


def test_family_specific_fields() -> None:
    reg = load_registry()
    for dex in reg.dexes:
        if dex.family == "univ2":
            assert 0 < dex.fee_bps < 100 and not dex.quoter
        if dex.family == "univ3":
            assert dex.quoter and dex.fee_tiers
        if dex.family == "slipstream":
            assert dex.quoter and dex.tick_spacings
        if dex.family == "univ4":
            assert dex.quoter and dex.state_view
            assert len(dex.fee_tiers) == len(dex.tick_spacings)


def test_every_chain_has_wrapped_and_usd_tokens_and_a_dex() -> None:
    reg = load_registry()
    for name, chain in reg.chains.items():
        assert reg.token(name, chain.wrapped).decimals == 18
        assert reg.token(name, chain.usd).decimals in (6, 18)
        assert reg.chain_dexes(name), name
        assert chain.explorer.startswith("https://")
        assert all(url.startswith("https://") for url in chain.rpc)


def test_unverified_entries_are_not_scanned() -> None:
    reg = load_registry()
    pending = [d for d in reg.dexes if not d.verified]
    for dex in pending:
        assert dex not in reg.chain_dexes(dex.chain)
        assert dex in reg.chain_dexes(dex.chain, verified_only=False)


def test_dex_filter_accepts_names_and_slugs() -> None:
    reg = load_registry()
    by_name = reg.chain_dexes("ethereum", names=frozenset({"Uniswap V3"}))
    by_slug = reg.chain_dexes("ethereum", names=frozenset({"uniswap-v3"}))
    assert [d.name for d in by_name] == ["Uniswap V3"] == [d.name for d in by_slug]


def test_adding_a_fork_is_only_a_registry_entry() -> None:
    data = raw()
    template = next(d for d in data["dex"] if d["family"] == "univ2")
    fork = copy.deepcopy(template)
    fork["name"] = "Example Fork"
    data["dex"].append(fork)
    reg = parse_registry(data)
    assert any(d.name == "Example Fork" and d.family == "univ2" for d in reg.dexes)


@pytest.mark.parametrize("field, value", [
    ("family", "made-up"),
    ("factory", "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f"),  # not checksummed
    ("factory", "0x1234"),
    ("source", ""),
])
def test_bad_dex_entries_are_rejected(field: str, value: str) -> None:
    data = raw()
    data["dex"][0][field] = value
    with pytest.raises(RegistryError):
        parse_registry(data)


def test_bad_token_address_is_rejected() -> None:
    data = raw()
    data["token"][0]["address"] = data["token"][0]["address"].lower()
    with pytest.raises(RegistryError):
        parse_registry(data)
