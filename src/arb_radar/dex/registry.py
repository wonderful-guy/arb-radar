"""Loads and validates the DEX registry (data/dexes.toml).

Written by Roman Baranov.

The registry is data, not code: chains, a curated token list and one entry per
DEX with its family, factory, quoter and the source of each address. Tokens are
looked up by address only, so a look-alike token with the same symbol can never
be picked up by accident.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .abi import checksum

FAMILIES = ("univ2", "univ3", "univ4", "solidly", "slipstream")
L1_FEE_MODELS = ("none", "op", "arbitrum")


class RegistryError(ValueError):
    """The registry file is malformed."""


@dataclass(frozen=True)
class Token:
    chain: str
    symbol: str
    address: str
    decimals: int
    source: str
    # Fee-on-transfer tokens break the pool math. Any token flagged here is skipped.
    fee_on_transfer: bool = False


@dataclass(frozen=True)
class Chain:
    name: str
    id: int
    native: str
    wrapped: str
    usd: str
    block_time: float
    poll_seconds: float
    l1_fee: str
    explorer: str
    rpc: tuple[str, ...]


@dataclass(frozen=True)
class Dex:
    chain: str
    name: str
    family: str
    factory: str
    source: str
    quoter: str = ""
    fee_bps: int = 0
    fee_tiers: tuple[int, ...] = ()
    tick_spacings: tuple[int, ...] = ()
    state_view: str = ""
    llama: tuple[str, ...] = ()
    verified: bool = False
    checked: str = ""

    @property
    def key(self) -> str:
        return f"{self.chain}:{self.name}"


@dataclass(frozen=True)
class Unsupported:
    name: str
    reason: str
    chains: tuple[str, ...] = ()
    llama: tuple[str, ...] = ()


@dataclass
class Registry:
    chains: dict[str, Chain] = field(default_factory=dict)
    tokens: list[Token] = field(default_factory=list)
    dexes: list[Dex] = field(default_factory=list)
    unsupported: list[Unsupported] = field(default_factory=list)

    def chain_tokens(self, chain: str) -> list[Token]:
        return [t for t in self.tokens if t.chain == chain and not t.fee_on_transfer]

    def chain_dexes(self, chain: str, verified_only: bool = True,
                    names: frozenset[str] | None = None) -> list[Dex]:
        out = [d for d in self.dexes if d.chain == chain and (d.verified or not verified_only)]
        if names:
            wanted = {n.lower() for n in names}
            out = [d for d in out if d.name.lower() in wanted
                   or d.name.lower().replace(" ", "-") in wanted]
        return out

    def token(self, chain: str, symbol: str) -> Token:
        for t in self.tokens:
            if t.chain == chain and t.symbol == symbol:
                return t
        raise RegistryError(f"no token {symbol} on {chain}")


def default_path() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "dexes.toml"


def _address(value: Any, where: str) -> str:
    text = str(value)
    try:
        good = checksum(text)
    except ValueError as exc:
        raise RegistryError(f"{where}: {exc}") from exc
    if good != text:
        raise RegistryError(f"{where}: address is not checksummed: {text}")
    return text


def parse_registry(raw: dict[str, Any]) -> Registry:
    """Validate the parsed TOML and build the registry. Raises RegistryError."""
    reg = Registry()
    for name, c in raw.get("chains", {}).items():
        if c["l1_fee"] not in L1_FEE_MODELS:
            raise RegistryError(f"chain {name}: unknown l1_fee {c['l1_fee']}")
        if not c["rpc"]:
            raise RegistryError(f"chain {name}: no rpc urls")
        reg.chains[name] = Chain(
            name=name, id=int(c["id"]), native=str(c["native"]), wrapped=str(c["wrapped"]),
            usd=str(c["usd"]), block_time=float(c["block_time"]),
            poll_seconds=float(c["poll_seconds"]), l1_fee=str(c["l1_fee"]),
            explorer=str(c["explorer"]), rpc=tuple(str(u) for u in c["rpc"]))
    seen: set[tuple[str, str]] = set()
    for t in raw.get("token", []):
        where = f"token {t.get('symbol')} on {t.get('chain')}"
        if t["chain"] not in reg.chains:
            raise RegistryError(f"{where}: unknown chain")
        if not str(t.get("source", "")).startswith("https://"):
            raise RegistryError(f"{where}: source URL missing")
        address = _address(t["address"], where)
        if (t["chain"], address) in seen:
            raise RegistryError(f"{where}: duplicate address")
        seen.add((t["chain"], address))
        reg.tokens.append(Token(
            chain=str(t["chain"]), symbol=str(t["symbol"]), address=address,
            decimals=int(t["decimals"]), source=str(t["source"]),
            fee_on_transfer=bool(t.get("fee_on_transfer", False))))
    for d in raw.get("dex", []):
        where = f"dex {d.get('name')} on {d.get('chain')}"
        if d["chain"] not in reg.chains:
            raise RegistryError(f"{where}: unknown chain")
        if d["family"] not in FAMILIES:
            raise RegistryError(f"{where}: unknown family {d['family']}")
        if not str(d.get("source", "")).startswith("https://"):
            raise RegistryError(f"{where}: source URL missing")
        family = str(d["family"])
        quoter = _address(d["quoter"], where) if d.get("quoter") else ""
        if family == "univ4" and not (d.get("state_view") and d.get("tick_spacings")
                                      and len(d["tick_spacings"]) == len(d.get("fee_tiers", []))):
            raise RegistryError(f"{where}: univ4 needs state_view and matching fee_tiers "
                                "and tick_spacings")
        if family in ("univ3", "univ4", "slipstream") and not quoter:
            raise RegistryError(f"{where}: quoter missing")
        if family == "univ2" and not 0 < int(d.get("fee_bps", 0)) < 1000:
            raise RegistryError(f"{where}: fee_bps missing")
        if family == "univ3" and not d.get("fee_tiers"):
            raise RegistryError(f"{where}: fee_tiers missing")
        if family == "slipstream" and not d.get("tick_spacings"):
            raise RegistryError(f"{where}: tick_spacings missing")
        reg.dexes.append(Dex(
            chain=str(d["chain"]), name=str(d["name"]), family=family,
            factory=_address(d["factory"], where), source=str(d["source"]), quoter=quoter,
            fee_bps=int(d.get("fee_bps", 0)),
            fee_tiers=tuple(int(x) for x in d.get("fee_tiers", [])),
            tick_spacings=tuple(int(x) for x in d.get("tick_spacings", [])),
            state_view=_address(d["state_view"], where) if d.get("state_view") else "",
            llama=tuple(str(x) for x in d.get("llama", [])),
            verified=bool(d.get("verified", False)), checked=str(d.get("checked", ""))))
    for chain in reg.chains.values():
        for symbol in (chain.wrapped, chain.usd):
            reg.token(chain.name, symbol)
    for u in raw.get("unsupported", []):
        if not u.get("reason"):
            raise RegistryError(f"unsupported {u.get('name')}: reason missing")
        reg.unsupported.append(Unsupported(
            name=str(u["name"]), reason=str(u["reason"]),
            chains=tuple(str(x) for x in u.get("chains", [])),
            llama=tuple(str(x) for x in u.get("llama", []))))
    return reg


def load_registry(path: Path | None = None) -> Registry:
    with (path or default_path()).open("rb") as fh:
        return parse_registry(tomllib.load(fh))
