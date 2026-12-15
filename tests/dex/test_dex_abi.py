"""Keccak, selectors, checksums and ABI coding against well known values.

Written by Roman Baranov.
"""

from __future__ import annotations

import pytest

from arb_radar.dex.abi import (
    address_word,
    checksum,
    decode_aggregate3,
    decode_string,
    enc_address,
    enc_bool,
    enc_bytes,
    enc_int,
    enc_uint,
    encode_aggregate3,
    selector,
    signed_word,
    word,
)
from arb_radar.dex.keccak import keccak256
from arb_radar.dex.pools import v4_pool_id


def test_keccak_known_vectors() -> None:
    # Empty input and "abc", from the Keccak reference test vectors.
    assert keccak256(b"").hex() == (
        "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470")
    assert keccak256(b"abc").hex() == (
        "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45")


def test_keccak_longer_than_one_block() -> None:
    # 200 bytes spans two 136 byte blocks. Hashing must not depend on how the input is built.
    data = bytes(range(200))
    assert keccak256(data) == keccak256(bytes(bytearray(data)))
    assert len(keccak256(data)) == 32
    assert keccak256(data) != keccak256(data[:-1])


def test_selectors_match_published_values() -> None:
    assert selector("transfer(address,uint256)").hex() == "a9059cbb"
    assert selector("getReserves()").hex() == "0902f1ac"
    assert selector("balanceOf(address)").hex() == "70a08231"
    assert selector("aggregate3((address,bool,bytes)[])").hex() == "82ad56cb"
    assert selector("getAmountsOut(uint256,address[])").hex() == "d06ca61f"


def test_eip55_checksum_examples() -> None:
    # Examples from the EIP-55 text.
    for good in ("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
                 "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359",
                 "0xdbF03B407c01E7cD3CBea99509d93f8DDDC8C6FB"):
        assert checksum(good.lower()) == good


def test_checksum_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        checksum("0x1234")


def test_encoders_are_32_byte_words() -> None:
    assert enc_uint(1) == bytes(31) + b"\x01"
    assert enc_bool(True) == enc_uint(1)
    assert enc_int(-1) == b"\xff" * 32
    assert signed_word(enc_int(-60), 0) == -60
    addr = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
    assert address_word(enc_address(addr), 0) == addr
    assert word(enc_uint(7) + enc_uint(9), 1) == 9
    packed = enc_bytes(b"\x01\x02\x03")
    assert len(packed) == 64 and word(packed, 0) == 3


def test_word_rejects_short_data() -> None:
    with pytest.raises(ValueError):
        word(b"\x00" * 31, 0)


def test_decode_string() -> None:
    raw = enc_uint(0x20) + enc_bytes(b"USDC")
    assert decode_string(raw) == "USDC"


def test_aggregate3_round_trip() -> None:
    calls = [("0xdAC17F958D2ee523a2206206994597C13D831ec7", b"\x09\x02\xf1\xac"),
             ("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", b"")]
    data = encode_aggregate3(calls)
    assert data[:4].hex() == "82ad56cb"
    assert word(data[4:], 1) == 2  # array length
    # Build the answer a node would give: (bool, bytes)[] with one failure.
    items = [enc_uint(1) + enc_uint(0x40) + enc_bytes(enc_uint(42)),
             enc_uint(0) + enc_uint(0x40) + enc_bytes(b"")]
    offsets, pos = [], len(items) * 32
    for item in items:
        offsets.append(enc_uint(pos))
        pos += len(item)
    answer = enc_uint(0x20) + enc_uint(len(items)) + b"".join(offsets) + b"".join(items)
    decoded = decode_aggregate3(answer)
    assert decoded == [(True, enc_uint(42)), (False, b"")]


def test_v4_pool_id_is_stable_and_order_sensitive() -> None:
    eth = "0x0000000000000000000000000000000000000000"
    usdc = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
    pid = v4_pool_id(eth, usdc, 500, 10)
    assert pid.startswith("0x") and len(pid) == 66
    assert pid == v4_pool_id(eth, usdc, 500, 10)
    assert pid != v4_pool_id(eth, usdc, 3000, 60)
    assert pid != v4_pool_id(eth, usdc, 500, 10, hooks=usdc)
