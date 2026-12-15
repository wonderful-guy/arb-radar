"""USD prices and pool depth from the same block snapshot.

Written by Roman Baranov.

"USD" here means the chain's reference stablecoin (USDC, or USDT on BNB
Chain). A token is priced through its deepest pool against that stablecoin,
or failing that through the wrapped native token. Prices are Decimals.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal

from .pools import Pool, PoolState


def whole(amount: int, decimals: int) -> Decimal:
    """Raw integer amount as a Decimal count of whole tokens."""
    return Decimal(amount).scaleb(-decimals)


def pool_price(pool: Pool, state: PoolState, base: str, decimals: Mapping[str, int]) -> Decimal:
    """Marginal pre-fee price of one whole `base` token in whole units of the other token."""
    raw = Decimal(state.price_num) / Decimal(state.price_den)  # raw token1 per raw token0
    scale = Decimal(10) ** (decimals[pool.token0] - decimals[pool.token1])
    price01 = raw * scale
    return price01 if base == pool.token0 else Decimal(1) / price01


def _reserve(pool: Pool, state: PoolState, token: str) -> int:
    return state.reserve0 if token == pool.token0 else state.reserve1


def usd_prices(pools: Sequence[Pool], states: Mapping[str, PoolState],
               decimals: Mapping[str, int], usd: str, wrapped: str) -> dict[str, Decimal]:
    """USD price of one whole token, keyed by token address."""
    prices: dict[str, Decimal] = {usd: Decimal(1)}
    for ref in (usd, wrapped):
        if ref not in prices:
            continue
        best: dict[str, tuple[int, Decimal]] = {}
        for pool in pools:
            state = states.get(pool.id)
            if state is None or ref not in (pool.token0, pool.token1):
                continue
            token = pool.other(ref)
            if token in prices:
                continue
            depth = _reserve(pool, state, ref)
            if token not in best or depth > best[token][0]:
                best[token] = (depth, pool_price(pool, state, token, decimals) * prices[ref])
        for token, (_, price) in best.items():
            prices[token] = price
    return prices


def pool_depth_usd(pool: Pool, state: PoolState, decimals: Mapping[str, int],
                   prices: Mapping[str, Decimal]) -> Decimal:
    """Twice the smaller side in USD. For concentrated pools this is in-range depth."""
    sides: list[Decimal] = []
    for token, reserve in ((pool.token0, state.reserve0), (pool.token1, state.reserve1)):
        if token in prices:
            sides.append(whole(reserve, decimals[token]) * prices[token])
    return min(sides) * 2 if sides else Decimal(0)
