"""Deterministic, offline reconciliation of one Ethereum Uniswap V2 pool."""

import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
from typing import cast

from trades.adapters.uniswap_v2 import (
    CHAIN_ID,
    POOL,
    SWAP_TOPIC,
    USDC_ADDRESS,
    USDC_DECIMALS,
    WETH_ADDRESS,
    WETH_DECIMALS,
    Swap,
    decode_swap,
)


def canonical_json(value: object) -> str:
    """Serialize the report without timestamps, locale or input-order dependencies."""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: object) -> str:
    return sha256(canonical_json(value).encode("ascii")).hexdigest()


def metadata() -> dict[str, object]:
    """Describe the pinned decoder contract shared with the fixture manifest."""
    return {
        "schema_version": 1,
        "adapter_version": 1,
        "chain_id": CHAIN_ID,
        "pool": POOL,
        "token0": {"symbol": "USDC", "address": USDC_ADDRESS, "decimals": USDC_DECIMALS},
        "token1": {"symbol": "WETH", "address": WETH_ADDRESS, "decimals": WETH_DECIMALS},
        "swap_topic": SWAP_TOPIC,
    }


# Chain and pool are constant within one reconciliation and validated by decode_swap.
type EventKey = tuple[str, int]


def _key(swap: Swap) -> EventKey:
    return swap.tx_hash, swap.log_index


def _misordered_blocks(swaps: Counter[Swap]) -> set[str]:
    """Logs must follow transaction order even if some log positions are absent."""
    indices: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for swap in swaps:
        if swap.transaction_index is not None:
            indices[swap.block_hash].append((swap.log_index, swap.transaction_index))
    bad: set[str] = set()
    for block, pairs in indices.items():
        latest = -1
        for _, index in sorted(pairs):
            if index < latest:
                bad.add(block)
                break
            latest = index
    return bad


def _classify(swaps: Counter[Swap]) -> tuple[set[EventKey], set[EventKey], list[int]]:
    """Quarantine contradictory observations without picking a winning fork or payload."""
    variants: dict[EventKey, set[Swap]] = defaultdict(set)
    hashes: dict[int, set[str]] = defaultdict(set)
    heights: dict[str, set[int]] = defaultdict(set)
    inclusions: dict[str, set[str]] = defaultdict(set)
    positions: dict[tuple[str, int], set[str]] = defaultdict(set)
    tx_indices: dict[tuple[str, str], set[int]] = defaultdict(set)
    tx_positions: dict[tuple[str, int], set[str]] = defaultdict(set)
    removed_blocks: set[str] = set()
    for s in swaps:
        # Removal is a change in canonicality, not an edit to the Swap payload.
        variants[_key(s)].add(replace(s, removed=False))
        hashes[s.block_number].add(s.block_hash)
        heights[s.block_hash].add(s.block_number)
        inclusions[s.tx_hash].add(s.block_hash)
        positions[s.block_hash, s.log_index].add(s.tx_hash)
        if s.transaction_index is not None:
            tx_indices[s.block_hash, s.tx_hash].add(s.transaction_index)
            tx_positions[s.block_hash, s.transaction_index].add(s.tx_hash)
        if s.removed:
            removed_blocks.add(s.block_hash)

    misordered = _misordered_blocks(swaps)
    competing = {height for height, values in hashes.items() if len(values) > 1}
    conflicts: set[EventKey] = set()
    reorg: set[EventKey] = set()
    for s in swaps:
        if (
            s.block_hash in misordered
            or len(variants[_key(s)]) > 1
            or len(positions[s.block_hash, s.log_index]) > 1
            or len(tx_indices[s.block_hash, s.tx_hash]) > 1
            or (s.transaction_index is not None and len(tx_positions[s.block_hash, s.transaction_index]) > 1)
        ):
            conflicts.add(_key(s))
        if (
            s.block_hash in removed_blocks
            or s.block_number in competing
            or len(heights[s.block_hash]) > 1
            or len(inclusions[s.tx_hash]) > 1
        ):
            reorg.add(_key(s))
    return conflicts, reorg, sorted(competing)


def _observation(s: Swap, copies: int, conflict: bool, reorg: bool) -> dict[str, object]:
    """Retain the full evidence, including quarantined variants and all four ABI words."""
    quantity = format(s.quantity, "f")
    quote = format(s.quote, "f")
    # Reconstruct the integer units from the actual serialized values. Never round a ratio.
    exact = (
        Fraction(quantity) * 10**WETH_DECIMALS == s.base_raw
        and Fraction(quote) * 10**USDC_DECIMALS == s.quote_raw
        and Fraction(quantity) * s.price == Fraction(quote)
    )
    return {
        "event_id": _digest([s.chain_id, s.pool, s.tx_hash, hex(s.log_index)]),
        "block_number": hex(s.block_number),
        "block_hash": s.block_hash,
        "tx_hash": s.tx_hash,
        "transaction_index": None if s.transaction_index is None else hex(s.transaction_index),
        "log_index": hex(s.log_index),
        "sender": s.sender,
        "recipient": s.recipient,
        "removed": s.removed,
        "occurrences": copies,
        "conflict": conflict,
        "reorg": reorg,
        "amounts_raw": {
            "amount0In": str(s.amount0_in),
            "amount1In": str(s.amount1_in),
            "amount0Out": str(s.amount0_out),
            "amount1Out": str(s.amount1_out),
        },
        "side": s.side,
        "quantity_weth": quantity,
        "quote_usdc": quote,
        "price": f"{s.price.numerator}/{s.price.denominator}",
        "exact": exact,
        "api_status": s.api_status,
    }


def _decode(log: object) -> Swap:
    if not isinstance(log, dict):
        raise ValueError("invalid_record")
    return decode_swap(cast(dict[str, object], log))


def reconcile(logs: Sequence[object], *, source_kind: str = "unverified") -> dict[str, object]:
    """Check saved logs as a multiset, preserving all distinct variants and rejecting bad input."""
    if source_kind not in ("synthetic", "unverified") or not logs:
        raise ValueError("invalid_source_or_empty_batch")
    swaps: Counter[Swap] = Counter()
    rejected: list[dict[str, str]] = []
    for log in logs:
        try:
            swaps[_decode(log)] += 1
        except ValueError as exc:
            rejected.append({"sha256": _digest(log), "reason": str(exc)})

    conflicts, reorg, competing = _classify(swaps)
    observations: list[dict[str, object]] = []
    statuses: Counter[str] = Counter()
    for swap, copies in swaps.items():
        key = _key(swap)
        entry = _observation(swap, copies, key in conflicts, key in reorg)
        observations.append(entry)
        if key not in conflicts and key not in reorg and entry["exact"]:
            statuses[swap.api_status] += 1

    def order(entry: dict[str, object]) -> tuple[int, int, str]:
        return int(str(entry["block_number"]), 16), int(str(entry["log_index"]), 16), canonical_json(entry)

    exact_count = sum(1 for entry in observations if entry["exact"])
    ok = not (conflicts or reorg or rejected) and exact_count == len(observations)
    result: dict[str, object] = {
        **metadata(),
        "source_kind": source_kind,
        "chain_verified": False,
        "ok": ok,
        "api_compatible": ok and statuses["exact"] == statuses.total(),
        "counts": {
            "total": len(logs),
            "unique": len({_key(s) for s in swaps}),
            "duplicates": swaps.total() - len(swaps),
            "conflicts": len(conflicts),
            "removed": sum(n for s, n in swaps.items() if s.removed),
            "competing_heights": len(competing),
            "reorg": len(reorg),
            "rejected": len(rejected),
            "exact_observations": exact_count,
            "uncontested": statuses.total(),
            "api_exact": statuses["exact"],
            "unsupported_precision": statuses["unsupported_precision"],
            "unsupported_range": statuses["unsupported_range"],
        },
        "competing_heights": [hex(height) for height in competing],
        "observations": sorted(observations, key=order),
        "rejected": sorted(rejected, key=canonical_json),
    }
    return {**result, "report_sha256": _digest(result)}
