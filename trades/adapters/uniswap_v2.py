"""Decode saved Ethereum Uniswap V2 USDC/WETH Swap logs without a network or database."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Literal, TypeGuard

CHAIN_ID = 1
POOL = "0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc"
USDC_ADDRESS = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"  # token0
WETH_ADDRESS = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"  # token1
USDC_DECIMALS = 6
WETH_DECIMALS = 18
# Ethereum Keccak-256 of Swap(address,uint256,uint256,uint256,uint256,address).
SWAP_TOPIC = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"

_FIELDS = frozenset(
    {"chainId", "address", "blockNumber", "blockHash", "transactionHash", "logIndex", "topics", "data", "removed"}
)
_HEX_DATA = re.compile(r"0x[0-9a-fA-F]+")
_HEX_QUANTITY = re.compile(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})")


def _decimal(raw: int, decimals: int) -> Decimal:
    """Construct the exact value without applying the caller's precision or rounding."""
    whole, remainder = divmod(raw, 10**decimals)
    return Decimal(f"{whole}.{remainder:0{decimals}d}")


@dataclass(frozen=True, slots=True)
class Swap:
    """A single two-token pool flow. BUY and SELL refer to WETH from the taker's perspective."""

    chain_id: int
    pool: str
    block_number: int
    block_hash: str
    tx_hash: str
    log_index: int
    removed: bool
    sender: str
    recipient: str
    amount0_in: int
    amount1_in: int
    amount0_out: int
    amount1_out: int
    transaction_index: int | None = None

    @property
    def side(self) -> Literal["BUY", "SELL"]:
        return "BUY" if self.amount1_out else "SELL"

    @property
    def base_raw(self) -> int:
        return self.amount1_out or self.amount1_in

    @property
    def quote_raw(self) -> int:
        return self.amount0_in or self.amount0_out

    @property
    def quantity(self) -> Decimal:
        return _decimal(self.base_raw, WETH_DECIMALS)

    @property
    def quote(self) -> Decimal:
        return _decimal(self.quote_raw, USDC_DECIMALS)

    @property
    def price(self) -> Fraction:
        """Return USDC per WETH, including prices without a finite decimal expansion."""
        return Fraction(self.quote_raw * 10 ** (WETH_DECIMALS - USDC_DECIMALS), self.base_raw)

    @property
    def api_status(self) -> Literal["exact", "unsupported_precision", "unsupported_range"]:
        """Can both positive operands fit the ingest API's numeric(20, 9) without rounding?"""
        price = self.price
        if self.base_raw >= 10 ** (11 + WETH_DECIMALS) or price >= 10**11:
            return "unsupported_range"
        if self.base_raw % 10 ** (WETH_DECIMALS - 9) or 10**9 % price.denominator:
            return "unsupported_precision"
        return "exact"


def _hex_data(value: object, size: int) -> str:
    if not isinstance(value, str) or len(value) != size * 2 + 2 or not _HEX_DATA.fullmatch(value):
        raise ValueError("invalid_hex_data")
    return value.lower()


def _quantity(value: object) -> int:
    if not isinstance(value, str) or not _HEX_QUANTITY.fullmatch(value):
        raise ValueError("invalid_quantity")
    return int(value, 16)


def _indexed_address(topic: object) -> str:
    word = _hex_data(topic, 32)
    if word[2:26] != "0" * 24:
        raise ValueError("invalid_address_padding")
    return "0x" + word[26:]


def _is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def decode_swap(log: Mapping[str, object]) -> Swap:
    """Validate one mined eth_getLogs record enriched with integer chainId.

    transactionIndex is optional. Hex data has a 0x prefix and fixed byte width;
    quantities are minimal unsigned hex. Preserve removed records for reorg checks.
    """
    if frozenset(log) not in (_FIELDS, _FIELDS | {"transactionIndex"}):
        raise ValueError("invalid_fields")
    chain = log["chainId"]
    if type(chain) is not int or chain != CHAIN_ID:
        raise ValueError("unsupported_chain")
    if _hex_data(log["address"], 20) != POOL:
        raise ValueError("unsupported_pool")
    removed = log["removed"]
    if not isinstance(removed, bool):
        raise ValueError("invalid_removed")
    topics = log["topics"]
    if not _is_list(topics) or len(topics) != 3 or _hex_data(topics[0], 32) != SWAP_TOPIC:
        raise ValueError("invalid_topics")

    data = _hex_data(log["data"], 128)
    amount0_in, amount1_in, amount0_out, amount1_out = (int(data[i : i + 64], 16) for i in range(2, len(data), 64))
    buy = amount0_in > 0 and amount1_out > 0 and amount1_in == amount0_out == 0
    sell = amount1_in > 0 and amount0_out > 0 and amount0_in == amount1_out == 0
    if not (buy or sell):
        raise ValueError("unsupported_swap_shape")
    return Swap(
        chain_id=chain,
        pool=POOL,
        block_number=_quantity(log["blockNumber"]),
        block_hash=_hex_data(log["blockHash"], 32),
        tx_hash=_hex_data(log["transactionHash"], 32),
        log_index=_quantity(log["logIndex"]),
        removed=removed,
        sender=_indexed_address(topics[1]),
        recipient=_indexed_address(topics[2]),
        amount0_in=amount0_in,
        amount1_in=amount1_in,
        amount0_out=amount0_out,
        amount1_out=amount1_out,
        transaction_index=_quantity(log["transactionIndex"]) if "transactionIndex" in log else None,
    )
