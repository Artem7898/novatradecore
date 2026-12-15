"""Mainnet captures and explicit synthetic mutations of the resolved Raydium calls."""

import json
from dataclasses import replace
from pathlib import Path
from struct import pack

import pytest

from trades.adapters.raydium import PROGRAMS, decode
from trades.adapters.solana import USDC, WSOL
from trades.adapters.solana_instructions import SPL_2022_ID, SPL_LEGACY_ID, Instruction, Leg, instructions

_FIXTURES = Path(__file__).parent / "fixtures" / "solana"


def _calls(name: str) -> list[Instruction]:
    result = json.loads((_FIXTURES / f"raydium_{name}.json").read_text(encoding="utf-8"))
    return [ix for ix in instructions(result) if ix.program in PROGRAMS]


def test_cpmm_three_swaps_in_router_order() -> None:
    target = "Dfh5DzRgSvvCFDoYc2ciTkMrbDfRKybA4SoFbPmApump"
    intermediate = "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"
    assert [decode(ix) for ix in _calls("cpmm")] == [
        Leg("raydium_cpmm", "2VhaFEYL1exY86u8tTisfRjNwtCkX8bNbupHvSKzJuQJ", WSOL, target, 9, 6, 851111, 3788666),
        Leg(
            "raydium_cpmm", "3WYho5XjXfAzGsXdwdkFHw84rH6kCGCQnSYg6wHqypQo", WSOL, intermediate, 9, 9, 636739, 1163813842
        ),
        Leg(
            "raydium_cpmm",
            "DEHrWvTA1npSrcVt7xnWoyxdEgtpD4ZstmEeB2QLgFJj",
            intermediate,
            target,
            9,
            6,
            1163813842,
            2843080,
        ),
    ]


@pytest.mark.parametrize(
    ("variant", "pool", "paid", "received"),
    [
        ("clmm", "CYbD9RaToYMtWKA7QZyoLahnHdWq553Vm62Lh6qWtuxq", 8582023, 154079401),
        ("clmm_v2", "3ucNos4NbumPLZNWztqGHNFFgkHeRMBQAVemeeomsUxv", 379275626, 6809205301),
    ],
)
def test_clmm_cpi_swap(variant: str, pool: str, paid: int, received: int) -> None:
    (ix,) = _calls(variant)
    assert ix.depth == 2
    assert decode(ix) == Leg("raydium_clmm", pool, USDC, WSOL, 6, 9, paid, received)


@pytest.mark.parametrize("variant", ["cpmm", "clmm", "clmm_v2"])
def test_specified_amount_and_slippage_limits(variant: str) -> None:
    ix = _calls(variant)[0]
    expected = decode(ix)
    paid, received = expected.amount_in, expected.amount_out

    def exact_input(amount: int, minimum: int) -> Instruction:
        return replace(ix, data=ix.data[:8] + pack("<QQ", amount, minimum) + ix.data[24:])

    def exact_output(maximum: int, amount: int) -> Instruction:
        if variant == "cpmm":
            return replace(ix, data=bytes.fromhex("37d96256a34ab4ad") + pack("<QQ", maximum, amount))
        return replace(ix, data=ix.data[:8] + pack("<QQ", amount, maximum) + bytes(17))

    assert decode(exact_input(paid, received)) == expected
    assert decode(exact_output(paid, received)) == expected
    for bad in (
        exact_input(paid + 1, received),
        exact_input(paid, received + 1),
        exact_output(paid - 1, received),
        exact_output(paid, received - 1),
    ):
        with pytest.raises(ValueError, match="invalid_amount"):
            decode(bad)


@pytest.mark.parametrize("variant", ["cpmm", "clmm", "clmm_v2"])
def test_reject_invalid_evidence(variant: str) -> None:
    ix = _calls(variant)[0]
    t, u = ix.transfers
    mint, decimals, owner, delta = ix.balances[t.destination]
    for bad in (
        replace(ix, program=SPL_LEGACY_ID),
        replace(ix, data=bytes(len(ix.data))),
        replace(ix, data=ix.data + b"\x00"),
        replace(ix, accounts=ix.accounts[:9]),
        replace(ix, accounts=ix.accounts[:1] + ix.accounts),
        replace(ix, accounts=ix.accounts[:-1] + (ix.accounts[0],)),
        replace(ix, transfers=(u, t)),
        replace(ix, transfers=(replace(t, mint=u.mint), u)),
        replace(ix, transfers=(replace(t, amount=0), u)),
        replace(ix, transfers=(t,)),
        replace(ix, transfers=(replace(t, authority=u.authority), u)),
        replace(ix, transfers=(t, replace(u, authority=t.authority))),
        replace(ix, transfers=(replace(t, destination=u.source), u)),
        replace(ix, transfers=(replace(t, depth=t.depth + 1), u)),
        replace(ix, transfers=(replace(t, program=SPL_2022_ID), u)),
        replace(ix, child_programs=(SPL_LEGACY_ID, SPL_LEGACY_ID, SPL_LEGACY_ID)),
        replace(ix, direct_programs=(SPL_LEGACY_ID,)),
        replace(ix, balances={}),
        replace(ix, balances={**ix.balances, t.source: (mint, decimals, owner, -delta)}),
        replace(ix, balances={**ix.balances, t.source: (u.mint, decimals, t.authority, -delta)}),
        replace(ix, persistent_tokens=ix.persistent_tokens - {u.source}),
        replace(ix, balances={**ix.balances, t.destination: (mint, decimals, owner, delta + 1)}),
        replace(ix, balances={**ix.balances, t.destination: (mint, decimals, t.authority, delta)}),
        replace(ix, balances={**ix.balances, t.destination: (u.mint, decimals, owner, delta)}),
    ):
        with pytest.raises(ValueError):
            decode(bad)


@pytest.mark.parametrize(
    ("variant", "position"), [("cpmm", 1), ("cpmm", 9), ("cpmm", 10), ("clmm_v2", 10), ("clmm_v2", 11)]
)
def test_program_and_mint_slots(variant: str, position: int) -> None:
    ix = _calls(variant)[0]
    accounts = list(ix.accounts)
    accounts[position] = next(program for program in PROGRAMS if program != ix.program)
    with pytest.raises(ValueError, match="invalid_account_layout"):
        decode(replace(ix, accounts=tuple(accounts)))


def test_clmm_rejects_invalid_direction_or_possible_partial_fill() -> None:
    (ix,) = _calls("clmm_v2")
    legacy = _calls("clmm")[0]
    with pytest.raises(ValueError, match="invalid_account_layout"):
        decode(replace(ix, data=legacy.data))
    for data in [ix.data[:-1] + b"\x02", ix.data[:24] + b"\x01" + ix.data[25:]]:
        with pytest.raises(ValueError):
            decode(replace(ix, data=data))


def test_top_level_requires_payer_signature() -> None:
    (ix,) = _calls("clmm_v2")
    top = replace(ix, depth=1, inner=None, transfers=tuple(replace(t, depth=2) for t in ix.transfers))
    assert decode(replace(top, signers=(ix.accounts[0],))) == decode(ix)
    with pytest.raises(ValueError, match="invalid_account_layout"):
        decode(replace(top, signers=()))
