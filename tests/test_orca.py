"""Orca legs from two saved mainnet blocks. Mutations below are negative controls."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from trades.adapters.orca import POOL, PROGRAMS, decode
from trades.adapters.solana import USDC, WSOL
from trades.adapters.solana_instructions import SPL_2022_ID, SPL_LEGACY_ID, Instruction, Leg, instructions

_SAMPLES = Path(__file__).parent / "fixtures" / "solana"


def _sample(name: str) -> Instruction:
    tx = json.loads((_SAMPLES / f"orca_{name}.json").read_bytes())
    (ix,) = [item for item in instructions(tx) if item.program in PROGRAMS]
    return ix


def _reject(ix: Instruction, reason: str = "invalid_account_layout") -> None:
    with pytest.raises(ValueError, match=f"^{reason}$"):
        decode(ix)


def test_direct_swap() -> None:
    ix = _sample("swap")
    assert (ix.outer, ix.inner, ix.depth) == (2, None, 1)
    assert decode(ix) == Leg("orca_whirlpools", POOL, WSOL, USDC, 9, 6, 2_000_000_000, 172_818_910)


def test_cpi_swap_v2_with_program_authority() -> None:
    ix = _sample("swap_v2")
    assert (ix.outer, ix.inner, ix.depth) == (4, 0, 2)
    assert ix.accounts[3] not in ix.signers
    assert decode(ix) == Leg("orca_whirlpools", POOL, USDC, WSOL, 6, 9, 217_738_025, 2_013_875_281)


@pytest.mark.parametrize("name", ["swap", "swap_v2"])
def test_program_instruction_and_arguments(name: str) -> None:
    ix = _sample(name)
    _reject(replace(ix, program=SPL_LEGACY_ID), "unsupported_program")
    _reject(replace(ix, data=bytes(8) + ix.data[8:]), "unsupported_instruction")
    _reject(replace(ix, data=ix.data[:-1]))
    _reject(replace(ix, data=ix.data + b"\xff"))
    _reject(replace(ix, accounts=ix.accounts[:-1]))
    _reject(replace(ix, data=ix.data[:40] + b"\x02" + ix.data[41:]))
    _reject(replace(ix, data=ix.data[:41] + b"\x02" + ix.data[42:]))
    _reject(replace(ix, data=ix.data[:41] + bytes([1 - ix.data[41]]) + ix.data[42:]))
    _reject(replace(ix, data=ix.data[:24] + bytes([1]) * 16 + ix.data[40:]))


@pytest.mark.parametrize("name", ["swap", "swap_v2"])
def test_account_roles(name: str) -> None:
    ix = _sample(name)
    # Program, authority, pool, mints, user accounts, vaults and oracle must match.
    for i in [*range(len(ix.accounts) - 4), len(ix.accounts) - 1]:
        _reject(replace(ix, accounts=(*ix.accounts[:i], ix.program, *ix.accounts[i + 1 :])))
    _reject(replace(ix, accounts=(*ix.accounts[:-2], POOL, ix.accounts[-1])))
    _reject(replace(ix, accounts=(*ix.accounts[:-8], ix.accounts[-6], *ix.accounts[-7:])))
    if ix.inner is None:
        _reject(replace(ix, signers=()))


@pytest.mark.parametrize("name", ["swap", "swap_v2"])
def test_vault_invariants(name: str) -> None:
    ix = _sample(name)
    for vault in (ix.transfers[0].destination, ix.transfers[1].source):
        _reject(replace(ix, persistent_tokens=ix.persistent_tokens - {vault}))
        mint, decimals, owner, delta = ix.balances[vault]
        for bad in [
            (mint, decimals, owner, delta + 1),
            (mint, decimals, owner, -delta),
            (mint, decimals + 1, owner, delta),
            (mint, decimals, ix.program, delta),
            (ix.program, decimals, owner, delta),
        ]:
            _reject(replace(ix, balances={**ix.balances, vault: bad}))


@pytest.mark.parametrize("name", ["swap", "swap_v2"])
def test_two_direct_coupled_transfers(name: str) -> None:
    ix = _sample(name)
    first, second = ix.transfers
    _reject(replace(ix, child_programs=(SPL_LEGACY_ID, SPL_2022_ID)))
    _reject(replace(ix, transfers=(first,)))
    _reject(replace(ix, transfers=(second, first)))
    _reject(replace(ix, transfers=(replace(first, authority=POOL), second)))
    _reject(replace(ix, transfers=(first, replace(second, authority=first.authority))))
    _reject(replace(ix, transfers=(replace(first, amount=0), second)))
    _reject(replace(ix, transfers=(first, replace(second, depth=ix.depth + 2))))
    _reject(replace(ix, transfers=(first, replace(second, program=SPL_2022_ID))))
    _reject(replace(ix, transfers=(first, replace(second, mint=first.mint))))


def test_swap_amount_bounds_and_partial_execution() -> None:
    ix = _sample("swap")
    data = ix.data
    paid, received = ix.transfers
    # Exact-in may stop at the price limit before spending the requested amount.
    larger = (paid.amount + 1).to_bytes(8, "little")
    assert decode(replace(ix, data=data[:8] + larger + data[16:])).amount_in == paid.amount
    _reject(replace(ix, data=data[:8] + (paid.amount - 1).to_bytes(8, "little") + data[16:]))
    _reject(replace(ix, data=data[:16] + (received.amount + 1).to_bytes(8, "little") + data[24:]))
    # In exact-out mode and without a price limit the output must be filled.
    exact_out = (
        data[:8] + received.amount.to_bytes(8, "little") + paid.amount.to_bytes(8, "little") + bytes(17) + data[41:]
    )
    assert decode(replace(ix, data=exact_out)).amount_out == received.amount
    _reject(replace(ix, data=exact_out[:8] + (received.amount + 1).to_bytes(8, "little") + exact_out[16:]))
    _reject(replace(ix, data=exact_out[:16] + (paid.amount - 1).to_bytes(8, "little") + exact_out[24:]))


def test_swap_v2_remaining_account_layout() -> None:
    ix = _sample("swap_v2")
    assert decode(replace(ix, data=ix.data + bytes(3))) == decode(ix)
    extra = ix.data[:42] + bytes([1, 1, 0, 0, 0, 6, 1])
    _reject(replace(ix, data=extra))
    accounts = (*ix.accounts, _sample("swap").accounts[7])
    assert decode(replace(ix, data=extra, accounts=accounts)) == decode(ix)
    _reject(replace(ix, data=extra[:-2] + bytes([0, 1]), accounts=accounts))
    _reject(replace(ix, data=extra[:-1] + b"\x04", accounts=accounts))
