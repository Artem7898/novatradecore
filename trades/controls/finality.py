"""Read-only, event-scoped observations. Pass the last result into each recheck."""

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from http.client import HTTPException, HTTPResponse
from typing import Literal
from urllib.parse import urlsplit
from urllib.request import HTTPErrorProcessor, Request, build_opener

from trades import solana_verify
from trades.adapters.solana import as_array, as_object, reject_constant, unique_fields, validate_signature
from trades.adapters.solana_rpc import MAINNET_GENESIS_HASH, ProviderFailure, fetch_independent
from trades.adapters.uniswap_v2 import CHAIN_ID, Swap, decode_swap

Scope = Literal["route", "pool"]
_ETH_GENESIS = "0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3"
# Pinned independently via Blockscout and PublicNode. Use on pruned nodes only.
_MAINNET_CHECKPOINT = (26638000, "0x001d0801037415fdeab4be4b5a43011503c8f1f7a38cd2fdaeffb1f74ca371b2")
_LIMIT = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Observation:
    """An event and its pinned evidence. A failed recheck never replaces the pin."""

    chain: Literal["solana-mainnet", "ethereum-mainnet"]
    transaction: str
    scope: Scope
    index: int
    inner: int | None = None
    height: int | None = None
    block_hash: str | None = None
    fingerprint: str | None = None
    commitment: str | None = None
    confirmations: int | None = None
    min_confirmations: int | None = None
    require_finalized: bool = False
    finalized_height: int | None = None
    reason: str = "offline"
    anchor_height: int | None = None
    chain_verified: bool = False
    revoked: bool = False
    rollback: bool = False
    min_providers: int = 1


def _index(value: int) -> int:
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError("invalid_index")
    return value


def _check_key(key: Observation, previous: Observation | None) -> None:
    if previous is None:
        return
    if (key.chain, key.transaction, key.scope, key.index, key.inner) != (
        previous.chain,
        previous.transaction,
        previous.scope,
        previous.index,
        previous.inner,
    ):
        raise ValueError("different_event")
    if previous.anchor_height is not None and key.anchor_height != previous.anchor_height:
        raise ValueError("changed_chain_anchor")
    if key.min_providers < previous.min_providers:
        raise ValueError("weaker_policy")
    if (previous.require_finalized and not key.require_finalized) or (key.min_confirmations or 0) < (
        previous.min_confirmations or 0
    ):
        raise ValueError("weaker_policy")


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _decide(current: Observation, previous: Observation | None, reason: str) -> Observation:
    if previous and previous.fingerprint:
        if reason == "event_not_found":
            reason = "disappeared"
        if current.fingerprint and (current.height, current.block_hash, current.fingerprint) != (
            previous.height,
            previous.block_hash,
            previous.fingerprint,
        ):
            reason = "reorg_detected"
        # Require explicit reconciliation before accepting a different inclusion.
        current = replace(
            current, height=previous.height, block_hash=previous.block_hash, fingerprint=previous.fingerprint
        )
    verified = reason == "verified"
    revoked = not verified and previous is not None and (previous.chain_verified or previous.revoked)
    rollback = revoked and (
        reason in {"reorg_detected", "disappeared", "unsuccessful_transaction", "insufficient_finality"}
        or (previous is not None and previous.rollback)
    )
    return replace(current, chain_verified=verified, reason=reason, revoked=revoked, rollback=rollback)


class _Direct(HTTPErrorProcessor):
    def https_response(self, request: Request, response: HTTPResponse) -> HTTPResponse:
        return response


def _rpc(url: str, method: str, params: list[object], seq: int) -> object:
    """Fixed HTTPS transport for internally selected read methods. No redirects."""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.port == 0
            or parts.username is not None
            or "#" in url
            or not url.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)
        ):
            raise ValueError
        payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": seq}
        request = Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with build_opener(_Direct()).open(request, timeout=5) as response:
            if response.status != 200:
                raise ValueError
            raw: bytes = response.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise ValueError
        obj = as_object(json.loads(raw.decode(), object_pairs_hook=unique_fields, parse_constant=reject_constant))
        if obj.get("jsonrpc") != "2.0" or type(obj.get("id")) is not int or obj["id"] != seq or "error" in obj:
            raise ValueError
        return obj["result"]
    except (ValueError, KeyError, OSError, HTTPException, RecursionError, OverflowError):
        raise ValueError("rpc_unavailable") from None


def _missing_solana(signature: str, slot: int) -> bool:
    # The existing client intentionally treats a null first read as unavailable.
    # Distinguish a second explicit historical absence from a timeout or lag.
    url = os.getenv("SOLANA_RPC_URLS", "https://api.mainnet-beta.solana.com").split(",")[0].strip()
    try:
        if _rpc(url, "getGenesisHash", [], 1) != MAINNET_GENESIS_HASH:
            return False
        status = as_object(_rpc(url, "getSignatureStatuses", [[signature], {"searchTransactionHistory": True}], 2))
        tip = as_object(status.get("context")).get("slot")
        return type(tip) is int and slot <= tip < 2**64 and status.get("value") == [None]
    except ValueError:
        return False


def _solana_key(signature: str, scope: Scope, outer: int, inner: int | None) -> Observation:
    if scope not in ("route", "pool"):
        raise ValueError("invalid_scope")
    return Observation(
        "solana-mainnet", validate_signature(signature), scope, _index(outer), None if inner is None else _index(inner)
    )


def _matches(key: Observation, items: object) -> list[dict[str, object]]:
    return [
        ix
        for obj in as_array(items, allow_empty=True)
        if (ix := as_object(obj)).get("outer") == key.index and ix.get("inner") == key.inner
    ]


def _instruction(key: Observation, report: Mapping[str, object]) -> Observation:
    if report.get("signature") != key.transaction:
        raise ValueError("not_verified")
    slot = report.get("slot")
    if type(slot) is not int:
        raise ValueError("invalid_slot")
    selected = _matches(key, report.get("routes" if key.scope == "route" else "swaps"))
    if not selected:
        raise ValueError("event_not_found")
    if len(selected) > 1:
        raise ValueError("ambiguous_event")
    return replace(
        key,
        height=_index(slot),
        fingerprint=_digest([key.transaction, key.scope, report.get("block_time"), selected[0]]),
    )


def replay_solana(tx: object, *, scope: Scope, outer: int, inner: int | None = None) -> Observation:
    """Decode one recorded instruction. No RPC or offline assertion of finality."""
    report = solana_verify.replay(tx)
    if "signature" not in report:
        raise ValueError("not_verified")
    return _instruction(_solana_key(report["signature"], scope, outer, inner), report)


def _corroborate_solana(key: Observation, previous: Observation | None) -> Observation:
    """Compare unpinned event evidence before applying the previous observation's pin."""
    slot = previous.height if previous else None
    results: list[Observation | ProviderFailure] = []
    try:
        for tx in fetch_independent(key.transaction, count=key.min_providers, expected_slot=slot):
            if isinstance(tx, ProviderFailure):
                results.append(tx)
                continue
            report = solana_verify.replay(tx)
            if "signature" not in report or _matches(key, report["excluded"]):
                results.append(ProviderFailure("not_verified"))
                continue
            try:
                results.append(_instruction(key, report))
            except ValueError as exc:
                reason = str(exc)
                if reason == "event_not_found" and slot is not None:
                    reason = "disappeared"
                results.append(ProviderFailure(reason, report["slot"], "finalized", report["block_time"]))
    except ValueError as exc:
        return _decide(key, previous, str(exc))

    if len(results) != key.min_providers or ProviderFailure("rpc_unavailable") in results:
        return _decide(key, previous, "rpc_unavailable")
    first = results[0]
    if any(other != first for other in results[1:]):
        return _decide(key, previous, "provider_disagreement")
    if isinstance(first, ProviderFailure):
        return _decide(replace(key, commitment=first.commitment), previous, first.reason)
    return _decide(replace(first, commitment="finalized"), previous, "verified")


def observe_solana(
    signature: str,
    *,
    scope: Scope,
    outer: int,
    inner: int | None = None,
    previous: Observation | None = None,
    min_providers: int = 1,
) -> Observation:
    """Require matching finalized event evidence from the first N distinct configured RPC hosts."""
    if type(min_providers) is not int or not 1 <= min_providers <= 8:
        raise ValueError("invalid_provider_count")
    key = replace(_solana_key(signature, scope, outer, inner), min_providers=min_providers)
    _check_key(key, previous)
    if min_providers > 1:
        return _corroborate_solana(key, previous)
    slot = previous.height if previous else None
    report = solana_verify.verify(signature, expected_slot=slot)
    key = replace(key, commitment=report.get("commitment"))
    # The verifier marks the whole report unverified if its last supported event is gone.
    # A decoder rejection at the selected position is not evidence of absence.
    if (
        previous
        and previous.fingerprint
        and key.commitment == "finalized"
        and report.get("signature") == signature
        and report.get("slot") == slot
    ):
        try:
            excluded = _matches(key, report.get("excluded", []))
        except ValueError:
            return _decide(key, previous, "not_verified")
        if excluded:
            return _decide(key, previous, "not_verified")
        if report.get("swaps") == [] and report.get("routes") == []:
            return _decide(key, previous, "event_not_found")
    if report.get("chain_verified") is not True or key.commitment != "finalized":
        reason = report.get("reason", "not_verified")
        if reason == "verified":
            reason = "insufficient_finality"
        if previous and previous.fingerprint and "missing_status_current" in report:
            # A null status after a finalized status is already a second observation.
            absent = report["missing_status_current"] is True and (
                reason == "reorg_detected" or (slot is not None and _missing_solana(signature, slot))
            )
            reason = "disappeared" if absent else "rpc_unavailable"
        return _decide(key, previous, reason)
    try:
        current = _instruction(key, report)
    except ValueError as exc:
        return _decide(key, previous, str(exc))
    return _decide(current, previous, "verified")


def _hash(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", value):
        raise ValueError("invalid_hash")
    return value.lower()


def _number(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,15})", value):
        raise ValueError("invalid_quantity")
    return int(value, 16)


def _pool(swap: Swap) -> Observation:
    if swap.removed:
        raise ValueError("reorg_detected")
    return Observation(
        "ethereum-mainnet",
        swap.tx_hash,
        "pool",
        swap.log_index,
        height=swap.block_number,
        block_hash=swap.block_hash,
        fingerprint=_digest(asdict(swap)),
    )


def _swap(log: Mapping[str, object]) -> Swap:
    # Some Ethereum nodes now add a timestamp. It is not part of the Swap identity.
    normalized = dict(log)
    if "blockTimestamp" in normalized:
        _number(normalized.pop("blockTimestamp"))
    return decode_swap(normalized)


def replay_evm(log: Mapping[str, object]) -> Observation:
    """Decode one recorded Ethereum USDC/WETH log without trusting a supplied receipt."""
    return _pool(_swap(log))


def _receipt(value: object, key: Observation) -> tuple[Observation, int]:
    if value is None:
        raise ValueError("disappeared")
    receipt = as_object(value)
    if _hash(receipt.get("transactionHash")) != key.transaction:
        raise ValueError("not_verified")
    if receipt.get("status") != "0x1":
        raise ValueError("unsuccessful_transaction" if receipt.get("status") == "0x0" else "not_verified")
    height = _number(receipt.get("blockNumber"))
    block = _hash(receipt.get("blockHash"))
    position = _number(receipt.get("transactionIndex"))
    logs = [as_object(obj) for obj in as_array(receipt.get("logs"), allow_empty=True)]
    selected = [log for log in logs if _number(log.get("logIndex")) == key.index]
    if not selected:
        raise ValueError("event_not_found")
    if len(selected) != 1:
        raise ValueError("ambiguous_event")
    swap = _swap({"chainId": CHAIN_ID, **selected[0]})
    if (swap.tx_hash, swap.block_number, swap.block_hash, swap.transaction_index) != (
        key.transaction,
        height,
        block,
        position,
    ):
        raise ValueError("reorg_detected")
    return _pool(swap), position


def _canonical(value: object, current: Observation, position: int) -> None:
    if value is None:
        raise ValueError("disappeared")
    block = as_object(value)
    if _number(block.get("number")) != current.height or _hash(block.get("hash")) != current.block_hash:
        raise ValueError("reorg_detected")
    hashes = as_array(block.get("transactions"), allow_empty=True)
    if position >= len(hashes) or _hash(hashes[position]) != current.transaction:
        raise ValueError("reorg_detected")


def observe_evm(
    tx_hash: str,
    *,
    log_index: int,
    min_confirmations: int = 12,
    require_finalized: bool = False,
    use_checkpoint: bool = False,
    previous: Observation | None = None,
) -> Observation:
    """Confirm a mainnet pool log by depth, optionally requiring the RPC finalized tag too."""
    if type(require_finalized) is not bool or type(use_checkpoint) is not bool:
        raise ValueError("invalid_finality_policy")
    anchor, expected_hash = _MAINNET_CHECKPOINT if use_checkpoint else (0, _ETH_GENESIS)
    key = Observation(
        "ethereum-mainnet",
        _hash(tx_hash),
        "pool",
        _index(log_index),
        min_confirmations=min_confirmations,
        require_finalized=require_finalized,
        anchor_height=anchor,
    )
    if _index(min_confirmations) == 0:
        raise ValueError("invalid_depth")
    _check_key(key, previous)
    url = os.getenv("EVM_RPC_URL", "")
    seen = previous is not None and previous.fingerprint is not None
    try:
        if _rpc(url, "eth_chainId", [], 1) != hex(CHAIN_ID):
            raise ValueError("unsupported_chain")
        pinned = as_object(_rpc(url, "eth_getBlockByNumber", [hex(anchor), False], 2))
        if pinned.get("number") != hex(anchor) or _hash(pinned.get("hash")) != expected_hash:
            raise ValueError("unsupported_chain")
        current, position = _receipt(_rpc(url, "eth_getTransactionReceipt", [key.transaction], 3), key)
        seen = True
        height = current.height
        if height is None or height < anchor:
            raise ValueError("not_verified")
        _canonical(_rpc(url, "eth_getBlockByNumber", [hex(height), False], 4), current, position)
        tip = _number(_rpc(url, "eth_blockNumber", [], 5))
        finalized_height = None
        if require_finalized:
            tagged = _rpc(url, "eth_getBlockByNumber", ["finalized", False], 6)
            if tagged is None:
                raise ValueError("rpc_unavailable")
            finalized = as_object(tagged)
            finalized_height = _number(finalized.get("number"))
            finalized_hash = _hash(finalized.get("hash"))
            if finalized_height > tip or (finalized_height == height and finalized_hash != current.block_hash):
                raise ValueError("reorg_detected")
        next_id = 7 if require_finalized else 6
        _canonical(_rpc(url, "eth_getBlockByNumber", [hex(height), False], next_id), current, position)
        if (
            _receipt(_rpc(url, "eth_getTransactionReceipt", [key.transaction], next_id + 1), key) != (current, position)
            or tip < height
        ):
            raise ValueError("reorg_detected")
        depth = tip - height + 1
        finalized_ok = finalized_height is not None and finalized_height >= height
        current = replace(
            current,
            confirmations=depth,
            min_confirmations=min_confirmations,
            require_finalized=require_finalized,
            anchor_height=anchor,
            finalized_height=finalized_height,
            commitment="finalized" if finalized_ok else None,
        )
        meets_policy = depth >= min_confirmations and (not require_finalized or finalized_ok)
        return _decide(current, previous, "verified" if meets_policy else "insufficient_finality")
    except ValueError as exc:
        reason = str(exc)
        if reason == "event_not_found" and seen:
            reason = "disappeared"
        if reason == "disappeared" and not seen:
            reason = "not_found"
        return _decide(key, previous, reason)
