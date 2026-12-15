"""Minimal ABI encoding and decoding for the handful of read calls we make.

Written by Roman Baranov.

Only static types and one dynamic shape (Multicall3 aggregate3) are needed,
so this stays small on purpose. There is no transaction encoding here.
"""

from __future__ import annotations

from functools import lru_cache

from .keccak import keccak256

WORD = 32
ZERO_ADDRESS = "0x" + "00" * 20


@lru_cache(maxsize=256)
def selector(signature: str) -> bytes:
    """First four bytes of keccak256 of a signature such as 'getReserves()'."""
    return keccak256(signature.encode())[:4]


def checksum(address: str) -> str:
    """EIP-55 mixed case form of an address."""
    raw = address.lower().removeprefix("0x")
    if len(raw) != 40:
        raise ValueError(f"bad address: {address}")
    digest = keccak256(raw.encode()).hex()
    return "0x" + "".join(c.upper() if int(digest[i], 16) >= 8 else c for i, c in enumerate(raw))


def enc_uint(value: int) -> bytes:
    if value < 0:
        raise ValueError("unsigned value expected")
    return value.to_bytes(WORD, "big")


def enc_int(value: int) -> bytes:
    return value.to_bytes(WORD, "big", signed=True)


def enc_address(address: str) -> bytes:
    return bytes(12) + bytes.fromhex(address.removeprefix("0x"))


def enc_bool(value: bool) -> bytes:
    return enc_uint(1 if value else 0)


def enc_bytes(data: bytes) -> bytes:
    """Length prefixed bytes padded to a whole word."""
    pad = (-len(data)) % WORD
    return enc_uint(len(data)) + data + bytes(pad)


def word(data: bytes, index: int) -> int:
    """Unsigned integer in word `index` of `data`."""
    chunk = data[index * WORD:(index + 1) * WORD]
    if len(chunk) != WORD:
        raise ValueError("return data too short")
    return int.from_bytes(chunk, "big")


def signed_word(data: bytes, index: int) -> int:
    value = word(data, index)
    return value - (1 << 256) if value >> 255 else value


def address_word(data: bytes, index: int) -> str:
    return checksum("0x" + data[index * WORD + 12:(index + 1) * WORD].hex())


def decode_string(data: bytes) -> str:
    """Decode a `string` return value. Also accepts the old bytes32 form (MKR style)."""
    if len(data) == WORD:
        return data.rstrip(b"\x00").decode("utf-8", "replace")
    offset = word(data, 0)
    length = int.from_bytes(data[offset:offset + WORD], "big")
    return data[offset + WORD:offset + WORD + length].decode("utf-8", "replace")


def encode_aggregate3(calls: list[tuple[str, bytes]]) -> bytes:
    """Calldata for Multicall3.aggregate3((address,bool,bytes)[]) with allowFailure on.

        selector | 0x20 | n | offset_1 .. offset_n | tuple_1 .. tuple_n
        tuple = target | allowFailure | 0x60 | len | data
    """
    tuples = [
        enc_address(to) + enc_bool(True) + enc_uint(0x60) + enc_bytes(data) for to, data in calls
    ]
    offsets: list[bytes] = []
    cursor = WORD * len(tuples)
    for item in tuples:
        offsets.append(enc_uint(cursor))
        cursor += len(item)
    body = enc_uint(len(tuples)) + b"".join(offsets) + b"".join(tuples)
    return selector("aggregate3((address,bool,bytes)[])") + enc_uint(0x20) + body


def decode_aggregate3(data: bytes) -> list[tuple[bool, bytes]]:
    """Decode the (bool success, bytes returnData)[] result of aggregate3."""
    base = word(data, 0)
    count = int.from_bytes(data[base:base + WORD], "big")
    start = base + WORD
    out: list[tuple[bool, bytes]] = []
    for i in range(count):
        item = start + int.from_bytes(data[start + i * WORD:start + (i + 1) * WORD], "big")
        ok = int.from_bytes(data[item:item + WORD], "big") == 1
        rel = int.from_bytes(data[item + WORD:item + 2 * WORD], "big")
        length = int.from_bytes(data[item + rel:item + rel + WORD], "big")
        out.append((ok, data[item + rel + WORD:item + rel + WORD + length]))
    return out
