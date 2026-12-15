"""Offline Uniswap V2 decoding, wire validation and exactness at boundary values."""

from decimal import ROUND_DOWN, ROUND_UP, Decimal, Inexact, localcontext
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trades.adapters.uniswap_v2 import POOL, SWAP_TOPIC, decode_swap

_UINT256_MAX = 2**256 - 1
_SENDER = "0x" + "00" * 12 + "AA" * 20
_TO = "0x" + "00" * 12 + "BB" * 20


def _log(*amounts: int) -> dict[str, object]:
    return {
        "chainId": 1,
        "address": "0x" + POOL[2:].upper(),
        "blockNumber": "0xA",
        "blockHash": "0x" + "CD" * 32,
        "transactionHash": "0x" + "EF" * 32,
        "transactionIndex": "0x1",
        "logIndex": "0x2",
        "removed": False,
        "topics": [SWAP_TOPIC, _SENDER, _TO],
        "data": "0x" + "".join(f"{amount:064X}" for amount in amounts),
    }


def test_decode_buy_and_normalize_log_metadata() -> None:
    buy = decode_swap(_log(2_500_000_000, 0, 0, 10**18))
    assert buy.chain_id == 1 and buy.pool == POOL
    assert (buy.block_number, buy.transaction_index, buy.log_index) == (10, 1, 2)
    assert (buy.block_hash, buy.tx_hash) == ("0x" + "cd" * 32, "0x" + "ef" * 32)
    assert (buy.sender, buy.recipient) == ("0x" + "aa" * 20, "0x" + "bb" * 20)
    assert buy.side == "BUY" and not buy.removed
    assert (buy.amount0_in, buy.amount1_in, buy.amount0_out, buy.amount1_out) == (2_500_000_000, 0, 0, 10**18)
    assert (buy.quantity, buy.quote, buy.price) == (Decimal(1), Decimal(2500), Fraction(2500))
    assert buy.api_status == "exact"


def test_preserve_removed_sell_without_transaction_index() -> None:
    log = _log(0, 2 * 10**18, 4_999_000_000, 0)
    del log["transactionIndex"]
    sell = decode_swap({**log, "removed": True, "logIndex": "0x0"})
    assert sell.transaction_index is None and sell.log_index == 0
    assert sell.side == "SELL" and sell.removed
    assert (sell.amount0_in, sell.amount1_in, sell.amount0_out, sell.amount1_out) == (0, 2 * 10**18, 4_999_000_000, 0)
    assert (sell.quantity, sell.quote, sell.price) == (Decimal(2), Decimal(4999), Fraction(4999, 2))
    assert sell.api_status == "exact"


@pytest.mark.parametrize(
    ("usdc_raw", "weth_raw", "status"),
    [
        (1, 10**9, "exact"),  # minimum representable quantity
        (1, 10**21, "exact"),  # minimum representable price
        (10**20 - 1, (10**20 - 1) * 10**9, "exact"),  # maximum quantity, price = 1000
        (10**20 - 1, 10**21, "exact"),  # maximum price
        (10**20, 10**29, "unsupported_range"),  # 10^11 WETH
        (10**20, 10**21, "unsupported_range"),  # 10^11 USDC per WETH
        (10**10 + 1, 10**18 + 10**8, "unsupported_precision"),  # exact price, quantity needs ten digits
        (1, 10**22, "unsupported_precision"),  # price needs ten digits
    ],
)
def test_exact_api_bounds(usdc_raw: int, weth_raw: int, status: str) -> None:
    assert decode_swap(_log(usdc_raw, 0, 0, weth_raw)).api_status == status


def test_preserve_nonterminating_price_and_single_wei() -> None:
    third = decode_swap(_log(10**6, 0, 0, 3 * 10**18))
    assert third.price == Fraction(1, 3) and third.quote == Decimal(1)
    extra_wei = decode_swap(_log(2_500_000_000, 0, 0, 10**18 + 1))
    assert extra_wei.quantity == Decimal("1.000000000000000001")
    assert third.api_status == extra_wei.api_status == "unsupported_precision"


@pytest.mark.parametrize(("precision", "rounding"), [(6, ROUND_UP), (28, ROUND_DOWN)])
def test_maximum_uint256_is_independent_of_decimal_context(precision: int, rounding: str) -> None:
    with localcontext() as context:
        context.prec = precision
        context.rounding = rounding
        context.traps[Inexact] = True
        swap = decode_swap(_log(0, _UINT256_MAX, _UINT256_MAX, 0))
        assert Fraction(swap.quantity) * 10**18 == _UINT256_MAX
        assert Fraction(swap.quote) * 10**6 == _UINT256_MAX
        assert swap.price == Fraction(10**12)
        assert swap.api_status == "unsupported_range"


@given(usdc=st.integers(1, _UINT256_MAX), weth=st.integers(1, _UINT256_MAX))
def test_raw_round_trip_and_price_identity(usdc: int, weth: int) -> None:
    swap = decode_swap(_log(usdc, 0, 0, weth))
    assert Fraction(swap.quantity) * 10**18 == weth
    assert Fraction(swap.quote) * 10**6 == usdc
    assert Fraction(swap.quantity) * swap.price == Fraction(swap.quote)


@pytest.mark.parametrize(
    "changes",
    [
        {"unknown": True},
        {"chainId": True},
        {"chainId": 1.0},
        {"chainId": "0x1"},
        {"chainId": 137},
        {"address": "0x" + "ab" * 20},
        {"address": POOL[2:]},
        {"blockNumber": "0x00"},
        {"blockHash": None},
        {"transactionHash": "0x" + "gg" * 32},
        {"transactionIndex": -1},
        {"logIndex": "0x" + "1" * 65},
        {"removed": 0},
        {"removed": "true"},
        {"topics": None},
        {"topics": [SWAP_TOPIC, _SENDER]},
        {"topics": [SWAP_TOPIC, _SENDER, _TO, _TO]},
        {"topics": ["0x" + "00" * 32, _SENDER, _TO]},
        {"topics": [SWAP_TOPIC, _SENDER[:-2], _TO]},
        {"topics": [SWAP_TOPIC, _SENDER, "0x" + "fe" * 32]},
        {"data": "0x" + "00" * 127},
        {"data": "0x" + "00" * 129},
        {"data": "0x" + "00" * 127 + " 0"},
    ],
)
def test_reject_invalid_wire_fields(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        decode_swap({**_log(1, 0, 0, 1), **changes})


def test_require_explicit_removed_flag() -> None:
    log = _log(1, 0, 0, 1)
    del log["removed"]
    with pytest.raises(ValueError, match="invalid_fields"):
        decode_swap(log)


@pytest.mark.parametrize("amounts", [(0, 0, 0, 0), (1, 0, 1, 0), (0, 1, 0, 1), (1, 1, 0, 1), (0, 1, 1, 1)])
def test_reject_zero_one_sided_and_ambiguous_swap_shapes(amounts: tuple[int, ...]) -> None:
    with pytest.raises(ValueError, match="unsupported_swap_shape"):
        decode_swap(_log(*amounts))
