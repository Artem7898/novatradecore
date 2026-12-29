"""Read a finalized mainnet transaction. DEX verification belongs to the caller."""

import json
import os
import secrets
import time
from http.client import HTTPException, HTTPResponse
from typing import Literal, cast
from urllib.parse import urlsplit
from urllib.request import HTTPErrorProcessor, Request, build_opener

from trades.adapters.solana import reject_constant, unique_fields, validate_signature

MAINNET_GENESIS_HASH = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"
_DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_Method = Literal["getGenesisHash", "getSignatureStatuses", "getTransaction"]


class FinalityError(ValueError):
    """Preserve the provisional commitment separately from the rejection code."""

    def __init__(self, commitment: Literal["processed", "confirmed"], *, recheck: bool) -> None:
        super().__init__("reorg_detected" if recheck else "insufficient_finality")
        self.commitment = commitment


class MissingStatusError(ValueError):
    """Preserve the RPC error code and whether a null status came from an up-to-date node."""

    def __init__(self, *, recheck: bool, current: bool) -> None:
        super().__init__("reorg_detected" if recheck else "rpc_unavailable")
        self.recheck = recheck
        self.current = current


class _Unavailable(Exception):
    """A transport, protocol or historical-data error. Retry the whole observation."""


class _NoRedirect(HTTPErrorProcessor):
    """Return all HTTPS statuses directly, bypassing urllib's redirect handling."""

    def https_response(self, request: Request, response: HTTPResponse) -> HTTPResponse:
        return response


def _config() -> tuple[list[str], float, int]:
    urls = [entry.strip() for entry in os.getenv("SOLANA_RPC_URLS", _DEFAULT_RPC).split(",")]
    try:
        timeout = float(os.getenv("SOLANA_RPC_TIMEOUT_SECONDS", "5"))
        attempts = int(os.getenv("SOLANA_RPC_ATTEMPTS", str(max(3, len(urls)))))
        if not (0.1 <= timeout <= 30 and 1 <= len(urls) <= 8 and 1 <= attempts <= 8):
            raise ValueError
        for url in urls:
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.port == 0
                or parsed.username is not None
                or "#" in url
                or not url.isascii()
                or any(ord(c) <= 32 or ord(c) == 127 for c in url)
            ):
                raise ValueError
    except ValueError:
        raise ValueError("rpc_unavailable") from None
    return urls, timeout, attempts


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _Unavailable
    return cast(dict[str, object], value)


def _call(url: str, timeout: float, method: _Method, params: list[object], request_id: int) -> object:
    body = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}).encode()
    try:
        request = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            if response.status != 200:
                raise _Unavailable
            raw: bytes = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise _Unavailable
        data = _object(json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant))
    except (HTTPException, OSError, ValueError, RecursionError, OverflowError):
        # Provider errors can echo the full URL, including credentials. Never forward those details.
        raise _Unavailable from None
    if (
        data.get("jsonrpc") != "2.0"
        or type(data.get("id")) is not int
        or data["id"] != request_id
        or "result" not in data
        or "error" in data
    ):
        raise _Unavailable
    return data["result"]


def _slot(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**64:
        raise _Unavailable
    return value


def _check_success(record: dict[str, object]) -> None:
    if "err" not in record:
        raise _Unavailable
    if record["err"] is not None:
        raise ValueError("unsuccessful_transaction")


def _status(result: object, expected_slot: int | None, *, recheck: bool) -> int:
    data = _object(result)
    values = data.get("value")
    if not isinstance(values, list) or len(cast(list[object], values)) != 1:
        raise _Unavailable
    value = cast(list[object], values)[0]
    if value is None:
        try:
            tip = _slot(_object(data.get("context")).get("slot"))
        except _Unavailable:
            raise MissingStatusError(recheck=recheck, current=False) from None
        raise MissingStatusError(recheck=recheck, current=expected_slot is not None and tip >= expected_slot)
    status = _object(value)
    observed_slot = _slot(status.get("slot"))
    if expected_slot is not None and observed_slot != expected_slot:
        raise ValueError("reorg_detected")
    if _slot(_object(data.get("context")).get("slot")) < observed_slot:
        raise _Unavailable
    _check_success(status)
    commitment = status.get("confirmationStatus")
    if commitment in ("processed", "confirmed"):
        raise FinalityError(commitment, recheck=recheck)
    if commitment != "finalized" or status.get("confirmations") is not None:
        raise ValueError("insufficient_finality")
    return observed_slot


def _transaction(result: object, signature: str, expected_slot: int) -> dict[str, object]:
    record = _object(result)
    if _slot(record.get("slot")) != expected_slot:
        raise ValueError("reorg_detected")
    signatures = _object(record.get("transaction")).get("signatures")
    if not isinstance(signatures, list) or not signatures or cast(list[object], signatures)[0] != signature:
        raise ValueError("not_verified")
    _check_success(_object(record.get("meta")))
    timestamp = record.get("blockTime")
    if type(timestamp) is not int or not 0 <= timestamp < 2**63:
        raise ValueError("not_verified")
    return record


def fetch_finalized(signature: str, *, expected_slot: int | None = None) -> dict[str, object]:
    """Read one transaction bracketed by two finalized statuses on the same mainnet RPC.

    A slot seen before a transport failure stays pinned across providers and retries.
    Raises ValueError with a stable reason code only. No signing or submission.
    """
    try:
        validate_signature(signature)
    except ValueError:
        raise ValueError("invalid_signature") from None
    if expected_slot is not None and (type(expected_slot) is not int or not 0 <= expected_slot < 2**64):
        raise ValueError("invalid_slot")

    urls, timeout, attempts = _config()
    status_params: list[object] = [[signature], {"searchTransactionHistory": True}]
    tx_params: list[object] = [
        signature,
        {"commitment": "finalized", "encoding": "json", "maxSupportedTransactionVersion": 1},
    ]
    for attempt in range(attempts):
        if attempt:
            # Bounded exponential backoff with equal jitter, in seconds.
            ceiling = min(0.25 * 2 ** (attempt - 1), 4.0)
            time.sleep(ceiling * (0.5 + secrets.randbelow(501) / 1000))
        url = urls[attempt % len(urls)]
        start_id = attempt * 4 + 1
        try:
            if _call(url, timeout, "getGenesisHash", [], start_id) != MAINNET_GENESIS_HASH:
                raise _Unavailable
            before = _call(url, timeout, "getSignatureStatuses", status_params, start_id + 1)
            expected_slot = _status(before, expected_slot, recheck=False)
            result = _call(url, timeout, "getTransaction", tx_params, start_id + 2)
            # Preserve contradictory evidence even if a subsequent transport request would fail.
            transaction = _transaction(result, signature, expected_slot) if result is not None else None
            after = _call(url, timeout, "getSignatureStatuses", status_params, start_id + 3)
            _status(after, expected_slot, recheck=True)
            if transaction is None:
                raise _Unavailable
            return transaction
        except MissingStatusError as exc:
            # A first-read absence is retryable. Preserve a contradiction after a finalized read.
            if exc.recheck or attempt + 1 == attempts:
                raise
        except _Unavailable:
            continue
    raise ValueError("rpc_unavailable")
