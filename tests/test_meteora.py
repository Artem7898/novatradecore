"""Reconcile recorded DLMM calls, then alter one piece of evidence at a time."""

import json
from dataclasses import replace
from pathlib import Path
from struct import unpack_from

import pytest

from trades.adapters.meteora import PROGRAMS, decode
from trades.adapters.solana import USDC, WSOL
from trades.adapters.solana_instructions import SPL_2022_ID, SPL_LEGACY_ID, Instruction, Leg, instructions

_FIXTURES = Path(__file__).parent / "fixtures" / "solana"


def _call(name: str = "meteora_dlmm_orca", inner: int = 7) -> Instruction:
    tx = json.loads((_FIXTURES / f"{name}.json").read_bytes())
    matches = [ix for ix in instructions(tx) if ix.program in PROGRAMS and ix.inner == inner]
    assert len(matches) == 1
    return matches[0]


def _invalid(ix: Instruction) -> None:
    with pytest.raises(ValueError, match="^invalid_account_layout$"):
        decode(ix)


def test_swap_isolated_from_sibling_orca_and_raydium_calls() -> None:
    ix = _call()
    assert (ix.outer, ix.depth) == (3, 2)
    assert decode(ix) == Leg(
        "meteora_dlmm",
        "6t5fJwGxmTy2gWiq6CiLw2roZc93UanvANypMYQYHKGh",
        "4sWNB8zGWHkh6UnmwiEtzNxL4XrN7uK9tosbESbJFfVs",
        USDC,
        6,
        6,
        2_738_183_783,
        81_555_062,
    )


def test_swap2_token_2022_reverse_direction_with_temporary_wsol() -> None:
    ix = _call("meteora_swap2", 3)
    assert (ix.outer, ix.depth) == (2, 3)
    assert ix.accounts[4] not in ix.balances
    assert ix.accounts[11:13] == (SPL_2022_ID, SPL_LEGACY_ID)
    assert decode(ix) == Leg(
        "meteora_dlmm",
        "8AW7UaDsPZCshkAXVn2uGvLixZHZy9dHgKc43rVHnCPt",
        WSOL,
        "DJTu7vi8norVzdVAffgvb39VP7wjKeTsgaMBJrzfxvoF",
        9,
        6,
        497_750_000,
        8_816_456,
    )


def test_separate_legs_of_one_jupiter_route() -> None:
    first = _call("jupiter_shared_accounts_route_v2", 7)
    second = _call("jupiter_shared_accounts_route_v2", 11)
    assert first.accounts[5] == second.accounts[4]
    assert decode(first) == Leg(
        "meteora_dlmm",
        "DqwDrSibfaPq7gL52VdcMAjzQY7vkc9tTz4KrUumHsNw",
        "KMNo3nJsBXfcpJTVhZcXLW7RmTwTt4GVFE7suUBo9sS",
        WSOL,
        6,
        9,
        2_303_955,
        531_149,
    )
    assert decode(second) == Leg(
        "meteora_dlmm",
        "BCv5Ggg5563AYfkrErdXok2hKfjgUNtQ1A4yKuNbTjQ9",
        WSOL,
        "SKRbvo6Gf7GondiT3BbTfuRDPqLWei4j2Qy2NPGZhW3",
        9,
        6,
        1_155_328,
        6_095_481,
    )
    _invalid(replace(first, transfers=second.transfers))


@pytest.mark.parametrize(
    ("fixture", "swap", "event"),
    [
        ("meteora_dlmm_orca", 7, 10),
        ("meteora_swap2", 3, 4),
        ("jupiter_shared_accounts_route_v2", 7, 10),
        ("jupiter_shared_accounts_route_v2", 11, 14),
    ],
)
def test_recorded_amounts_and_direction_match_dlmm_swap_event(fixture: str, swap: int, event: int) -> None:
    ix = _call(fixture, swap)
    leg = decode(ix)
    data = _call(fixture, event).data
    # Anchor event CPI tag + Swap discriminator, two pubkeys, two i32 bin IDs, then u64/u64/bool.
    assert data[:16] == bytes.fromhex("e445a52e51cb9a1d516ce3becdd00ac4")
    assert unpack_from("<QQ?", data, 88) == (leg.amount_in, leg.amount_out, leg.output_mint == ix.accounts[7])


def test_discriminator_program_and_self_cpi() -> None:
    ix = _call()
    with pytest.raises(ValueError, match="^unsupported_program$"):
        decode(replace(ix, program=SPL_LEGACY_ID))
    with pytest.raises(ValueError, match="^unsupported_instruction$"):
        decode(replace(ix, data=bytes(8) + ix.data[8:]))
    with pytest.raises(ValueError, match="^unsupported_instruction$"):
        decode(_call(inner=10))


@pytest.mark.parametrize("index", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15])
def test_invalid_or_aliased_account(index: int) -> None:
    ix = _call()
    accounts = list(ix.accounts)
    accounts[index] = accounts[2 if index != 2 else 3]
    _invalid(replace(ix, accounts=tuple(accounts)))


def test_disallow_extra_fee_hooks_bad_token_program_or_missing_memo() -> None:
    ix = _call("meteora_swap2", 3)
    _invalid(replace(ix, data=ix.data[:-4] + b"\x01\0\0\0\0\x01"))
    for index in (9, 11, 13):
        accounts = list(ix.accounts)
        accounts[index] = ix.accounts[4]
        _invalid(replace(ix, accounts=tuple(accounts)))
    _invalid(replace(ix, accounts=ix.accounts[:16]))


def test_exact_input_and_minimum_output() -> None:
    ix = _call()
    actual = ix.transfers[1].amount
    _invalid(replace(ix, data=ix.data[:-1]))
    _invalid(replace(ix, data=ix.data[:8] + bytes(16)))
    _invalid(replace(ix, data=ix.data[:16] + (actual + 1).to_bytes(8, "little")))
    assert decode(replace(ix, data=ix.data[:16] + actual.to_bytes(8, "little"))) == decode(ix)


def test_transfer_order_depth_and_authorities() -> None:
    ix = _call()
    pay, receive = ix.transfers
    _invalid(replace(ix, transfers=(pay,)))
    _invalid(replace(ix, transfers=(receive, pay)))
    _invalid(replace(ix, transfers=(pay, receive, receive)))
    _invalid(replace(ix, direct_programs=ix.direct_programs[:-1]))
    foreign_children = (*ix.child_programs, ix.accounts[6])
    _invalid(replace(ix, direct_programs=foreign_children, child_programs=foreign_children))
    _invalid(replace(ix, transfers=(pay, replace(receive, authority=pay.authority))))
    _invalid(replace(ix, transfers=(pay, replace(receive, amount=0))))
    _invalid(replace(ix, transfers=(replace(pay, depth=ix.depth + 2), receive)))
    _invalid(replace(ix, transfers=(replace(pay, mint=receive.mint), receive)))
    _invalid(replace(ix, depth=1, inner=None, signers=()))


@pytest.mark.parametrize("index", [2, 3])
def test_both_reserves_must_match_persistent_balances(index: int) -> None:
    ix = _call()
    vault = ix.accounts[index]
    mint, decimals, owner, amount = ix.balances[vault]
    _invalid(replace(ix, persistent_tokens=ix.persistent_tokens - {vault}))
    for altered in (
        (mint, decimals, owner, -amount),
        (mint, decimals, owner, amount + 1),
        (mint, decimals + 1, owner, amount),
        (mint, decimals, ix.accounts[10], amount),
        (ix.accounts[0], decimals, owner, amount),
    ):
        _invalid(replace(ix, balances={**ix.balances, vault: altered}))


def test_user_account_token_mismatch() -> None:
    ix = _call()
    account = ix.accounts[4]
    _invalid(replace(ix, balances={**ix.balances, account: (USDC, 6, ix.accounts[10], 0)}))
    _invalid(replace(ix, balances={**ix.balances, account: (ix.accounts[6], 6, ix.accounts[0], 0)}))
