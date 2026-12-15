"""Pool model and the four pool families behind one small interface.

Written by Roman Baranov.

Each family knows how to
  1. ask a factory whether a pool exists for a token pair,
  2. read the cheap per-block state (reserves or price and liquidity),
  3. quote an exact input, either locally (constant product) or by an
     eth_call to the DEX's own quoter, which is correct across ticks.

All amounts are integers in the token's smallest unit. Nothing here can
trade: the quoters are called with eth_call, which never changes state.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isqrt

from .abi import (
    ZERO_ADDRESS,
    address_word,
    enc_address,
    enc_bool,
    enc_int,
    enc_uint,
    selector,
    word,
)
from .keccak import keccak256
from .registry import Dex

PIPS = 1_000_000  # fee unit: 1 pip = 0.0001%, the unit Uniswap V3 uses
Q96 = 1 << 96

Call = tuple[str, bytes]


@dataclass(frozen=True)
class Pool:
    """One liquidity pool. token0 < token1 by address, as the contracts sort them."""

    chain: str
    dex: str
    family: str
    address: str
    token0: str
    token1: str
    fee_pips: int
    variant: str = ""
    quoter: str = ""
    param: int = 0  # fee tier (univ3, univ4) or tick spacing (slipstream)
    stable: bool = False
    # Uniswap V4 only. Pools live inside one PoolManager and are named by an id,
    # so `address` holds the 32 byte pool id. currency0/1 are the real PoolKey
    # currencies: native ETH is the zero address there, while token0/1 use the
    # wrapped token so the pool joins the same graph as every other pool.
    currency0: str = ""
    currency1: str = ""
    tick_spacing: int = 0
    state_view: str = ""

    @property
    def id(self) -> str:
        return self.address.lower()

    def other(self, token: str) -> str:
        return self.token1 if token == self.token0 else self.token0

    def to_json(self) -> dict[str, object]:
        return {"chain": self.chain, "dex": self.dex, "family": self.family,
                "address": self.address, "token0": self.token0, "token1": self.token1,
                "fee_pips": self.fee_pips, "variant": self.variant, "quoter": self.quoter,
                "param": self.param, "stable": self.stable, "currency0": self.currency0,
                "currency1": self.currency1, "tick_spacing": self.tick_spacing,
                "state_view": self.state_view}

    @classmethod
    def from_json(cls, raw: dict[str, object]) -> Pool:
        return cls(chain=str(raw["chain"]), dex=str(raw["dex"]), family=str(raw["family"]),
                   address=str(raw["address"]), token0=str(raw["token0"]),
                   token1=str(raw["token1"]), fee_pips=int(str(raw["fee_pips"])),
                   variant=str(raw["variant"]), quoter=str(raw["quoter"]),
                   param=int(str(raw["param"])), stable=bool(raw["stable"]),
                   currency0=str(raw.get("currency0", "")),
                   currency1=str(raw.get("currency1", "")),
                   tick_spacing=int(str(raw.get("tick_spacing", 0))),
                   state_view=str(raw.get("state_view", "")))


@dataclass(frozen=True)
class PoolState:
    """State of a pool at one block.

    reserve0/reserve1 are real reserves for constant product pools and virtual
    reserves (liquidity around the current price) for concentrated pools.
    price_num/price_den is the marginal price before fees, in raw token1 per
    raw token0.
    """

    block: int
    reserve0: int
    reserve1: int
    price_num: int
    price_den: int
    liquidity: int = 0
    sqrt_price_x96: int = 0


@dataclass(frozen=True)
class Quote:
    amount_out: int
    ticks_crossed: int = 0
    gas_estimate: int = 0


def fee_label(pips: int) -> str:
    text = f"{pips / 10000:.4f}".rstrip("0").rstrip(".")
    return text + "%"


# ---- constant product math (Uniswap V2 and forks) -------------------------


def v2_amount_out(amount_in: int, reserve_in: int, reserve_out: int, fee_bps: int) -> int:
    """Exact output of a V2 swap, rounded down like the pair contract.

    Uniswap writes it as in*997*Rout / (Rin*1000 + in*997). With a 10000 scale
    the quotient is the same rational number, so the floor is the same too, and
    forks with other fees (PancakeSwap 0.25%) need no special case.
    """
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0
    with_fee = amount_in * (10000 - fee_bps)
    return with_fee * reserve_out // (reserve_in * 10000 + with_fee)


@dataclass(frozen=True)
class Mobius:
    """A chain of V2 swaps folded into one curve out(x) = a*x / (b + c*x).

    One swap is  out = g*x*Rout / (Rin*10000 + g*x)  with g = 10000 - fee_bps,
    so a = g*Rout, b = Rin*10000, c = g. Feeding one curve into the next gives
    a curve of the same shape, which is what makes a closed form possible.
    """

    a: int
    b: int
    c: int

    @classmethod
    def swap(cls, reserve_in: int, reserve_out: int, fee_bps: int) -> Mobius:
        g = 10000 - fee_bps
        return cls(g * reserve_out, reserve_in * 10000, g)

    def then(self, nxt: Mobius) -> Mobius:
        return Mobius(nxt.a * self.a, nxt.b * self.b, nxt.b * self.c + nxt.c * self.a)

    def out(self, x: int) -> int:
        return self.a * x // (self.b + self.c * x)

    def optimal_input(self) -> int:
        """Input that maximises out(x) - x: x* = (sqrt(a*b) - b) / c, or 0 if no profit."""
        if self.a <= self.b:
            return 0
        return (isqrt(self.a * self.b) - self.b) // self.c


# ---- family behaviour -----------------------------------------------------


def sort_tokens(a: str, b: str) -> tuple[str, str]:
    return (a, b) if int(a, 16) < int(b, 16) else (b, a)


def discovery_calls(dex: Dex, token_a: str, token_b: str) -> list[tuple[Call, int, bool]]:
    """Factory lookups for one token pair. Returns (call, param, stable) per variant."""
    a, b = sort_tokens(token_a, token_b)
    pair = enc_address(a) + enc_address(b)
    if dex.family == "univ2":
        return [((dex.factory, selector("getPair(address,address)") + pair), 0, False)]
    if dex.family == "univ3":
        sel = selector("getPool(address,address,uint24)")
        return [((dex.factory, sel + pair + enc_uint(fee)), fee, False) for fee in dex.fee_tiers]
    if dex.family == "slipstream":
        sel = selector("getPool(address,address,int24)")
        return [((dex.factory, sel + pair + enc_int(ts)), ts, False) for ts in dex.tick_spacings]
    if dex.family == "solidly":
        sel = selector("getPool(address,address,bool)")
        return [((dex.factory, sel + pair + enc_bool(stable)), 0, stable)
                for stable in (False, True)]
    raise ValueError(f"unknown family {dex.family}")


def fee_call(dex: Dex, pool_address: str, stable: bool) -> Call | None:
    """Call that reads a pool's current fee, for families where it is not fixed."""
    if dex.family == "slipstream":
        return (pool_address, selector("fee()"))
    if dex.family == "solidly":
        return (dex.factory, selector("getFee(address,bool)") + enc_address(pool_address)
                + enc_bool(stable))
    return None


def fee_from_result(dex: Dex, param: int, data: bytes | None) -> int:
    """Pool fee in pips."""
    if dex.family == "univ2":
        return dex.fee_bps * 100
    if dex.family == "univ3":
        return param
    if data is None:
        raise ValueError("fee result missing")
    value = word(data, 0)
    return value if dex.family == "slipstream" else value * 100  # solidly returns bps


def variant_label(dex: Dex, param: int, stable: bool, fee_pips: int) -> str:
    if dex.family == "solidly":
        return ("stable " if stable else "volatile ") + fee_label(fee_pips)
    if dex.family == "slipstream":
        return f"{fee_label(fee_pips)} ts{param}"
    return fee_label(fee_pips)


def state_calls(pool: Pool, decimals0: int, decimals1: int) -> list[Call]:
    """Cheap per-block reads for one pool."""
    if pool.family == "univ2":
        return [(pool.address, selector("getReserves()"))]
    if pool.family in ("univ3", "slipstream"):
        return [(pool.address, selector("slot0()")), (pool.address, selector("liquidity()"))]
    if pool.family == "univ4":
        pool_id = bytes.fromhex(pool.address[2:])
        return [(pool.state_view, selector("getSlot0(bytes32)") + pool_id),
                (pool.state_view, selector("getLiquidity(bytes32)") + pool_id)]
    if pool.family == "solidly":
        calls = [(pool.address, selector("getReserves()"))]
        if pool.stable:
            # The stable curve has no simple spot price, so probe it with one whole token.
            sel = selector("getAmountOut(uint256,address)")
            calls.append((pool.address, sel + enc_uint(10 ** decimals0)
                          + enc_address(pool.token0)))
        return calls
    raise ValueError(f"unknown family {pool.family}")


def parse_state(pool: Pool, block: int, results: list[tuple[bool, bytes]],
                decimals0: int) -> PoolState | None:
    """Turn the answers to state_calls into a PoolState. None if the pool is unusable."""
    if any(not ok or not data for ok, data in results):
        return None
    if pool.family == "univ2" or (pool.family == "solidly" and not pool.stable):
        r0, r1 = word(results[0][1], 0), word(results[0][1], 1)
        if r0 == 0 or r1 == 0:
            return None
        return PoolState(block, r0, r1, r1, r0)
    if pool.family == "solidly":
        r0, r1 = word(results[0][1], 0), word(results[0][1], 1)
        out = word(results[1][1], 0)
        if r0 == 0 or r1 == 0 or out == 0:
            return None
        # The probe result is after the fee. Undo it to get the pre-fee price.
        probe = 10 ** decimals0
        return PoolState(block, r0, r1, out * PIPS, probe * (PIPS - pool.fee_pips))
    sqrt_price = word(results[0][1], 0)
    liquidity = word(results[1][1], 0)
    if sqrt_price == 0 or liquidity == 0:
        return None
    # Virtual reserves at the current price: x = L / sqrtP, y = L * sqrtP.
    r0 = liquidity * Q96 // sqrt_price
    r1 = liquidity * sqrt_price // Q96
    if r0 == 0 or r1 == 0:
        return None
    return PoolState(block, r0, r1, sqrt_price * sqrt_price, Q96 * Q96,
                     liquidity=liquidity, sqrt_price_x96=sqrt_price)


def quote_local(pool: Pool, state: PoolState, token_in: str, amount_in: int) -> int | None:
    """Exact local quote where the pool math is simple. None means ask the chain."""
    if pool.family != "univ2":
        return None
    if token_in == pool.token0:
        return v2_amount_out(amount_in, state.reserve0, state.reserve1, pool.fee_pips // 100)
    return v2_amount_out(amount_in, state.reserve1, state.reserve0, pool.fee_pips // 100)


def quote_call(pool: Pool, token_in: str, amount_in: int) -> Call:
    """eth_call that asks the DEX itself for the output of an exact input swap."""
    token_out = pool.other(token_in)
    if pool.family == "univ3":
        sel = selector("quoteExactInputSingle((address,address,uint256,uint24,uint160))")
        return (pool.quoter, sel + enc_address(token_in) + enc_address(token_out)
                + enc_uint(amount_in) + enc_uint(pool.param) + enc_uint(0))
    if pool.family == "slipstream":
        sel = selector("quoteExactInputSingle((address,address,uint256,int24,uint160))")
        return (pool.quoter, sel + enc_address(token_in) + enc_address(token_out)
                + enc_uint(amount_in) + enc_int(pool.param) + enc_uint(0))
    if pool.family == "solidly":
        return (pool.address, selector("getAmountOut(uint256,address)") + enc_uint(amount_in)
                + enc_address(token_in))
    if pool.family == "univ4":
        # quoteExactInputSingle(QuoteExactSingleParams{PoolKey, zeroForOne, exactAmount,
        # hookData}). The struct holds dynamic bytes, so it is passed by offset.
        sel = selector("quoteExactInputSingle(((address,address,uint24,int24,address),"
                       "bool,uint128,bytes))")
        zero_for_one = token_in == pool.token0
        return (pool.quoter, sel + enc_uint(0x20) + enc_address(pool.currency0)
                + enc_address(pool.currency1) + enc_uint(pool.param)
                + enc_int(pool.tick_spacing) + enc_address(ZERO_ADDRESS)
                + enc_bool(zero_for_one) + enc_uint(amount_in) + enc_uint(0x100) + enc_uint(0))
    if pool.family == "univ2":
        raise ValueError("univ2 pools are quoted locally")
    raise ValueError(f"unknown family {pool.family}")


def parse_quote(pool: Pool, ok: bool, data: bytes) -> Quote | None:
    """Decode a quoter answer. A revert (for example not enough liquidity) gives None."""
    if not ok or len(data) < 32:
        return None
    if pool.family == "solidly":
        return Quote(word(data, 0))
    if pool.family == "univ4":
        return Quote(word(data, 0), gas_estimate=word(data, 1)) if len(data) >= 64 else None
    if len(data) < 128:
        return None
    return Quote(word(data, 0), ticks_crossed=word(data, 2), gas_estimate=word(data, 3))


def v4_pool_id(currency0: str, currency1: str, fee: int, tick_spacing: int,
               hooks: str = ZERO_ADDRESS) -> str:
    """Uniswap V4 pool id: keccak256(abi.encode(PoolKey))."""
    key = (enc_address(currency0) + enc_address(currency1) + enc_uint(fee)
           + enc_int(tick_spacing) + enc_address(hooks))
    return "0x" + keccak256(key).hex()


def pool_address_from(data: bytes) -> str | None:
    """Address returned by a factory lookup, or None for the zero address."""
    if len(data) < 32:
        return None
    address = address_word(data, 0)
    return None if address.lower() == ZERO_ADDRESS else address
