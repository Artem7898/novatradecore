"""Resolved Solana instructions and raw token transfers, in transaction order."""

import re
from dataclasses import dataclass
from typing import Never

from trades.adapters.solana import USDC, WSOL, account_keys, as_array, as_object, validate_base58, validate_signature


def reject(reason: str = "invalid_account_layout") -> Never:
    raise ValueError(reason)


@dataclass(frozen=True)
class Transfer:
    source: str
    destination: str
    authority: str
    mint: str
    decimals: int
    amount: int
    program: str
    depth: int


@dataclass(frozen=True)
class Leg:
    protocol: str
    pool: str
    input_mint: str
    output_mint: str
    input_decimals: int
    output_decimals: int
    amount_in: int
    amount_out: int


@dataclass(frozen=True)
class Instruction:
    program: str
    accounts: tuple[str, ...]
    data: bytes
    outer: int
    inner: int | None
    depth: int
    transfers: tuple[Transfer, ...]
    # Token account -> (mint, decimals, owner, signed post-minus-pre delta)
    balances: dict[str, tuple[str, int, str, int]]
    signers: tuple[str, ...]
    child_programs: tuple[str, ...]
    direct_programs: tuple[str, ...] = ()
    persistent_tokens: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Call:
    program: str
    accounts: tuple[str, ...]
    data: bytes
    depth: int
    transfer: Transfer | None


# Public Solana program addresses for the original SPL Token program and Token-2022.
SPL_LEGACY_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
SPL_2022_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
_ALPHA = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_Metadata = dict[str, tuple[str, int, str, int]]


def _uint(value: object, limit: int) -> int:
    if type(value) is not int or not 0 <= value < limit:
        reject()
    return value


def _decode(value: object) -> bytes:
    if not isinstance(value, str) or len(value) > 2048:
        reject("invalid_instruction_data")
    n = 0
    for char in value:
        digit = _ALPHA.find(char)
        if digit < 0:
            reject("invalid_instruction_data")
        n = n * 58 + digit
    return bytes(len(value) - len(value.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")


def _tokens(meta: dict[str, object], keys: list[str]) -> tuple[_Metadata, dict[str, str], frozenset[str]]:
    # Join by resolved token account. New/closed accounts have a zero missing side.
    result: _Metadata = {}
    decimals_by_mint = {WSOL: 9, USDC: 6}
    programs: dict[str, str] = {}
    persistent: set[str] = set()
    for label, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
        seen: set[str] = set()
        for item in as_array(meta.get(label), allow_empty=True):
            row = as_object(item)
            key = keys[_uint(row.get("accountIndex"), len(keys))]
            owner = validate_base58(row.get("owner"), 32)
            mint = validate_base58(row.get("mint"), 32)
            program = validate_base58(row.get("programId", SPL_LEGACY_ID), 32)
            if key in seen or programs.setdefault(key, program) != program:
                reject()
            seen.add(key)
            info = as_object(row.get("uiTokenAmount"))
            decimals = _uint(info.get("decimals"), 256)
            if decimals_by_mint.setdefault(mint, decimals) != decimals:
                reject("invalid_decimals")
            amount = info.get("amount")
            if not isinstance(amount, str) or not re.fullmatch(r"0|[1-9][0-9]{0,19}", amount) or int(amount) >= 2**64:
                reject("invalid_amount")
            if key in result:
                persistent.add(key)
            old = result.get(key, (mint, decimals, owner, 0))
            if old[:3] != (mint, decimals, owner):
                reject()
            result[key] = (mint, decimals, owner, old[3] + sign * int(amount))
    return result, programs, frozenset(persistent)


def _transfer(
    program: str, accounts: tuple[str, ...], data: bytes, depth: int, tokens: _Metadata, programs: dict[str, str]
) -> Transfer | None:
    if program not in (SPL_LEGACY_ID, SPL_2022_ID) or not data or data[0] not in (3, 12):
        return None
    checked = int(data[0] == 12)
    if len(data) != 9 + checked or len(accounts) < 3 + checked:
        reject()
    src, dst, authority = accounts[0], accounts[1 + checked], accounts[2 + checked]
    candidates = {tokens[a][:2] for a in (src, dst) if a in tokens}
    if checked:
        candidates.add((accounts[1], data[9]))
    if len(candidates) != 1 or any(programs.get(a, program) != program for a in (src, dst)):
        reject("invalid_token_metadata")
    mint, decimals = candidates.pop()
    if (mint == WSOL and decimals != 9) or (mint == USDC and decimals != 6):
        reject("invalid_decimals")
    return Transfer(src, dst, authority, mint, decimals, int.from_bytes(data[1:9], "little"), program, depth)


def instructions(tx: object) -> list[Instruction]:
    """Resolve raw JSON getTransaction results, retaining boundaries of every CPI subtree."""
    record = as_object(tx)
    _uint(record.get("slot"), 2**64)
    meta = as_object(record.get("meta"))
    if "err" not in meta or meta["err"] is not None:
        reject("unsuccessful_transaction")
    transaction = as_object(record.get("transaction"))
    signatures = as_array(transaction.get("signatures"))
    for signature in signatures:
        validate_signature(signature)
    msg = as_object(transaction.get("message"))
    keys = account_keys(msg, meta)
    static = as_array(msg.get("accountKeys"))
    required = _uint(as_object(msg.get("header")).get("numRequiredSignatures"), len(static) + 1)
    if required != len(signatures):
        reject()
    signers = tuple(keys[:required])
    tokens, programs, persistent = _tokens(meta, keys)
    outer = as_array(msg.get("instructions"), allow_empty=True)
    nested: dict[int, list[object]] = {}
    for block in as_array(meta.get("innerInstructions"), allow_empty=True):
        group = as_object(block)
        pos = _uint(group.get("index"), len(outer))
        if pos in nested:
            reject()
        nested[pos] = as_array(group.get("instructions"), allow_empty=True)
    if len(outer) + sum(map(len, nested.values())) > 2048:
        reject()
    result: list[Instruction] = []
    for i, top in enumerate(outer):
        calls: list[_Call] = []
        for j, value in enumerate([top, *nested.get(i, [])]):
            raw = as_object(value)
            depth = _uint(raw.get("stackHeight") if j else raw.get("stackHeight", 1), 65)
            if (not j and depth != 1) or (j and not 2 <= depth <= calls[-1].depth + 1):
                reject("invalid_instruction_depth")
            program = keys[_uint(raw.get("programIdIndex"), len(keys))]
            accounts = tuple(keys[_uint(a, len(keys))] for a in as_array(raw.get("accounts"), allow_empty=True))
            data = _decode(raw.get("data"))
            calls.append(
                _Call(program, accounts, data, depth, _transfer(program, accounts, data, depth, tokens, programs))
            )
        for j, call in enumerate(calls):
            end = j + 1
            while end < len(calls) and calls[end].depth > call.depth:
                end += 1
            children = calls[j + 1 : end]
            result.append(
                Instruction(
                    call.program,
                    call.accounts,
                    call.data,
                    i,
                    j - 1 if j else None,
                    call.depth,
                    tuple(c.transfer for c in children if c.transfer is not None),
                    tokens,
                    signers,
                    tuple(c.program for c in children),
                    tuple(c.program for c in children if c.depth == call.depth + 1),
                    persistent,
                )
            )
    return result
