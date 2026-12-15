"""Async JSON-RPC client for read calls, with fallbacks, pacing and Multicall3.

Written by Roman Baranov.

Only read methods are allowed. The allow list below is checked on every
request, so there is no way to send a transaction through this client.

    scanner -> RpcClient -> Transport (httpx | cassette replay)
                  |
                  +- multicall(): many eth_call reads in one request,
                     all pinned to the same block number
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from .abi import decode_aggregate3, encode_aggregate3

# Source: https://github.com/mds1/multicall3 (same address on every supported chain).
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"

READ_METHODS = frozenset({
    "eth_call", "eth_blockNumber", "eth_chainId", "eth_gasPrice", "eth_getLogs",
    "eth_maxPriorityFeePerGas", "eth_getBlockByNumber", "eth_getCode",
})


class RpcError(Exception):
    """The node answered with an error or every endpoint failed."""


class ExecutionError(RpcError):
    """The call itself failed on the node (revert, out of gas). Retrying will not help."""


_EXECUTION_HINTS = ("out of gas", "execution reverted", "gas required exceeds", "revert",
                    "invalid opcode", "stack")


class Transport(Protocol):
    """Sends one JSON-RPC request and returns its result."""

    async def request(self, method: str, params: list[Any]) -> Any: ...


@dataclass
class RpcHealth:
    """What the dashboard shows about the connection to one chain."""

    url: str = ""
    ok: bool = False
    latency_ms: int = 0
    requests: int = 0
    errors: int = 0
    last_error: str = ""

    def as_dict(self) -> dict[str, Any]:
        host = self.url.split("//")[-1].split("/")[0]
        return {"host": host, "ok": self.ok, "latency_ms": self.latency_ms,
                "requests": self.requests, "errors": self.errors, "last_error": self.last_error}


def rpc_urls(chain: str, defaults: Sequence[str]) -> list[str]:
    """Endpoints for a chain. RPC_URL_<CHAIN> in the environment goes first."""
    override = os.environ.get(f"RPC_URL_{chain.upper()}", "").strip()
    return ([override] if override else []) + list(defaults)


class HttpTransport:
    """Talks to public endpoints. Rotates to the next URL when one fails.

    min_interval is the pause between requests. Public endpoints are shared,
    so the default keeps us well under five requests a second per chain.
    """

    def __init__(self, urls: Sequence[str], min_interval: float = 0.2,
                 timeout: float = 12.0, client: httpx.AsyncClient | None = None) -> None:
        if not urls:
            raise ValueError("at least one RPC URL is needed")
        self._urls = list(urls)
        self._index = 0
        self._min_interval = min_interval
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._id = 0
        self.health = RpcHealth(url=self._urls[0])

    async def close(self) -> None:
        await self._client.aclose()

    async def request(self, method: str, params: list[Any]) -> Any:
        if method not in READ_METHODS:
            raise RpcError(f"method not allowed: {method}")
        last: Exception | None = None
        for attempt in range(len(self._urls) + 1):
            url = self._urls[self._index]
            async with self._lock:
                wait = self._last + self._min_interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last = time.monotonic()
            self._id += 1
            started = time.monotonic()
            self.health.requests += 1
            self.health.url = url
            try:
                resp = await self._client.post(
                    url, json={"jsonrpc": "2.0", "id": self._id, "method": method,
                               "params": params})
                payload = resp.json()
                if not isinstance(payload, dict) or "result" not in payload:
                    text = str(payload.get("error") if isinstance(payload, dict)
                               else payload)[:200]
                    if method == "eth_call" and any(h in text.lower() for h in _EXECUTION_HINTS):
                        self.health.ok = True
                        raise ExecutionError(text)
                    raise RpcError(text)
                if payload["result"] is None:
                    raise RpcError("empty result")
                self.health.ok = True
                self.health.latency_ms = int((time.monotonic() - started) * 1000)
                return payload["result"]
            except ExecutionError:
                raise
            except (httpx.HTTPError, ValueError, RpcError) as exc:
                last = exc
                self.health.errors += 1
                self.health.ok = False
                self.health.last_error = f"{type(exc).__name__}: {exc}"[:160]
                self._index = (self._index + 1) % len(self._urls)
                await asyncio.sleep(min(0.25 * (attempt + 1), 1.0))
        raise RpcError(f"all endpoints failed for {method}: {last}")


def _key(method: str, params: list[Any]) -> str:
    blob = json.dumps([method, params], separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:20]


# Methods whose answer changes between identical calls. They are replayed in order.
_SEQUENTIAL = frozenset({"eth_blockNumber", "eth_maxPriorityFeePerGas", "eth_gasPrice"})


@dataclass
class Cassette:
    """Recorded answers of one chain, enough to replay a scan with no network.

    keyed: eth_call and friends, looked up by a hash of method and params
           (the block number is part of the params, so answers never mix).
    queued: head-of-chain style calls, replayed first in first out.
    """

    chain: str
    recorded_at: str = ""
    keyed: dict[str, Any] = field(default_factory=dict)
    queued: dict[str, list[Any]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"chain": self.chain, "recorded_at": self.recorded_at,
                "keyed": self.keyed, "queued": self.queued}

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Cassette:
        return cls(chain=str(raw["chain"]), recorded_at=str(raw.get("recorded_at", "")),
                   keyed=dict(raw["keyed"]), queued={k: list(v) for k, v in raw["queued"].items()})


def save_cassettes(path: Path, cassettes: Sequence[Cassette]) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump({"version": 1, "cassettes": [c.to_json() for c in cassettes]}, fh,
                  separators=(",", ":"))


def load_cassettes(path: Path) -> list[Cassette]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        raw = json.load(fh)
    return [Cassette.from_json(item) for item in raw["cassettes"]]


class RecordingTransport:
    """Passes requests through and keeps every answer in a cassette."""

    def __init__(self, inner: Transport, cassette: Cassette) -> None:
        self._inner = inner
        self.cassette = cassette

    @property
    def health(self) -> RpcHealth:
        health = getattr(self._inner, "health", None)
        return health if isinstance(health, RpcHealth) else RpcHealth()

    async def request(self, method: str, params: list[Any]) -> Any:
        result = await self._inner.request(method, params)
        if method in _SEQUENTIAL:
            self.cassette.queued.setdefault(method, []).append(result)
        else:
            self.cassette.keyed[_key(method, params)] = result
        return result


class ReplayTransport:
    """The fake RPC. Answers only from a cassette and never opens a socket."""

    def __init__(self, cassette: Cassette) -> None:
        self._keyed = cassette.keyed
        self._queues = {k: deque(v) for k, v in cassette.queued.items()}
        self.health = RpcHealth(url="replay://" + cassette.chain, ok=True)

    def remaining(self, method: str) -> int:
        return len(self._queues.get(method, ()))

    async def request(self, method: str, params: list[Any]) -> Any:
        if method not in READ_METHODS:
            raise RpcError(f"method not allowed: {method}")
        self.health.requests += 1
        if method in _SEQUENTIAL:
            queue = self._queues.get(method)
            if not queue:
                raise RpcError(f"cassette exhausted: {method}")
            return queue.popleft()
        key = _key(method, params)
        if key not in self._keyed:
            # A call that failed while recording was never stored. Fail the same way.
            raise ExecutionError(f"not in cassette: {method}")
        return self._keyed[key]


class RpcClient:
    """Typed helpers on top of a transport."""

    def __init__(self, transport: Transport, chunk: int = 150, quote_chunk: int = 40) -> None:
        self.transport = transport
        self._chunk = chunk
        self._quote_chunk = quote_chunk

    async def block_number(self) -> int:
        return int(await self.transport.request("eth_blockNumber", []), 16)

    async def chain_id(self) -> int:
        return int(await self.transport.request("eth_chainId", []), 16)

    async def priority_fee(self) -> int:
        """Suggested tip in wei. Zero when the node does not support the method."""
        try:
            return int(await self.transport.request("eth_maxPriorityFeePerGas", []), 16)
        except RpcError:
            return 0

    async def block_header(self, block: int) -> dict[str, Any]:
        header = await self.transport.request("eth_getBlockByNumber", [hex(block), False])
        if not isinstance(header, dict):
            raise RpcError("block not found")
        return header

    async def call(self, to: str, data: bytes, block: int | None = None) -> bytes:
        tag = hex(block) if block is not None else "latest"
        raw = await self.transport.request("eth_call", [{"to": to, "data": "0x" + data.hex()}, tag])
        return bytes.fromhex(str(raw).removeprefix("0x"))

    async def multicall(self, calls: Sequence[tuple[str, bytes]], block: int | None = None,
                        heavy: bool = False) -> list[tuple[bool, bytes]]:
        """Run many reads through Multicall3 at one block.

        heavy=True uses smaller chunks. Quoter calls simulate a whole swap each,
        and public nodes cap the gas of a single eth_call.
        """
        size = self._quote_chunk if heavy else self._chunk
        chunks = [list(calls[i:i + size]) for i in range(0, len(calls), size)]
        parts = await asyncio.gather(*(self._chunk_call(chunk, block) for chunk in chunks))
        return [item for part in parts for item in part]

    async def _chunk_call(self, chunk: list[tuple[str, bytes]],
                          block: int | None) -> list[tuple[bool, bytes]]:
        """One Multicall3 request. If the node rejects it, split it and try the halves.

        A single broken pool can burn all the gas of a batch. Splitting isolates
        it, and it is then reported as a failed call instead of sinking the scan.
        """
        try:
            return decode_aggregate3(await self.call(MULTICALL3, encode_aggregate3(chunk), block))
        except ExecutionError:
            if len(chunk) == 1:
                return [(False, b"")]
            mid = len(chunk) // 2
            left = await self._chunk_call(chunk[:mid], block)
            return left + await self._chunk_call(chunk[mid:], block)
