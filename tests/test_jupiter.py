"""Offline Jupiter v6 replay and fail-closed layout checks."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from trades.adapters.jupiter import PROGRAMS, decode
from trades.adapters.solana import USDC, WSOL
from trades.adapters.solana_instructions import Instruction, Leg, instructions

_FIXTURES = Path(__file__).parent / "fixtures" / "solana"
_JUPITER = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"


def _load(name: str) -> Instruction:
    filename = "meteora_swap2.json" if name == "cpi_route_v2" else f"jupiter_{name}.json"
    tx: object = json.loads((_FIXTURES / filename).read_bytes())
    return next(ix for ix in instructions(tx) if ix.program in PROGRAMS)


@pytest.mark.parametrize(
    ("name", "mint_in", "mint_out", "di", "do", "paid", "received"),
    [
        ("route", USDC, WSOL, 6, 9, 308_333_576, 4_740_135_125),
        ("shared_accounts_route", "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh", WSOL, 8, 9, 119_307, 969_171_587),
        ("route_v2", USDC, "7M4JXANsFVBB7MwF3BGE13Fr86k1nTAb2oKZvTDBSXaC", 6, 6, 300_000_000, 8_219_265_958_598),
        ("shared_accounts_route_v2", USDC, "SKRbvo6Gf7GondiT3BbTfuRDPqLWei4j2Qy2NPGZhW3", 6, 6, 100_000, 6_095_481),
        ("cpi_route_v2", WSOL, "DJTu7vi8norVzdVAffgvb39VP7wjKeTsgaMBJrzfxvoF", 9, 6, 497_750_000, 8_816_456),
    ],
)
def test_exact_in(name: str, mint_in: str, mint_out: str, di: int, do: int, paid: int, received: int) -> None:
    ix = _load(name)
    assert decode(ix) == Leg("jupiter_v6", _JUPITER, mint_in, mint_out, di, do, paid, received)


def test_cpi_ignores_later_spending_in_sibling_call() -> None:
    ix = _load("cpi_route_v2")
    assert (ix.outer, ix.inner, ix.depth) == (2, 2, 2)
    assert ix.balances[ix.accounts[2]][3] == 0
    assert decode(ix).amount_out == 8_816_456


def test_shared_split_includes_input_fee_once() -> None:
    ix = _load("shared_accounts_route_v2")
    assert [t.amount for t in ix.transfers if t.source == ix.accounts[2]] == [99_900, 100]
    assert decode(ix).amount_in == 100_000
    assert decode(ix).amount_out != int.from_bytes(ix.data[17:25], "little")


def test_wrong_program_discriminator_and_unknown_swap_tag() -> None:
    ix = _load("route")
    with pytest.raises(ValueError, match="unsupported_program"):
        decode(replace(ix, program=ix.accounts[9]))
    for data in (bytes(8) + ix.data[8:], bytes.fromhex("e445a52e51cb9a1d"), ix.data[:12] + b"\xff" + ix.data[13:]):
        with pytest.raises(ValueError, match="unsupported_instruction"):
            decode(replace(ix, data=data))


@pytest.mark.parametrize("name", ["route", "route_v2", "shared_accounts_route", "shared_accounts_route_v2"])
def test_incomplete_or_extended_data(name: str) -> None:
    ix = _load(name)
    for length in range(len(ix.data)):
        with pytest.raises(ValueError):
            decode(replace(ix, data=ix.data[:length]))
    with pytest.raises(ValueError):
        decode(replace(ix, data=ix.data + b"\0"))


@pytest.mark.parametrize("offset", [8, 13, 14, 15, 16, 17, 34])
def test_invalid_route_count_flag_percent_indices_amount_slippage(offset: int) -> None:
    ix = _load("route")
    with pytest.raises(ValueError, match="invalid_account_layout"):
        decode(replace(ix, data=ix.data[:offset] + b"\xff" + ix.data[offset + 1 :]))


@pytest.mark.parametrize("index", [0, 1, 2, 3, 4, 5, 7, 8, 9])
def test_invalid_route_account(index: int) -> None:
    ix = _load("route")
    with pytest.raises(ValueError, match="invalid_account_layout"):
        decode(replace(ix, accounts=ix.accounts[:index] + (USDC,) + ix.accounts[index + 1 :]))


def test_missing_signer_dex_or_events() -> None:
    ix = _load("route_v2")
    for bad in (
        replace(ix, signers=()),
        replace(ix, direct_programs=ix.direct_programs[:-1]),
        replace(ix, direct_programs=ix.direct_programs[::-1]),
        replace(ix, accounts=ix.accounts[:8]),
    ):
        with pytest.raises(ValueError, match="invalid_account_layout"):
            decode(bad)


def test_shared_authority_and_missing_receipt() -> None:
    ix = _load("shared_accounts_route")
    for bad in (
        replace(ix, data=ix.data[:8] + bytes(1) + ix.data[9:]),
        replace(ix, transfers=ix.transfers[:-1]),
        replace(ix, transfers=ix.transfers[1:]),
    ):
        with pytest.raises(ValueError, match="invalid_account_layout"):
            decode(bad)


def test_shared_split_must_follow_declared_proportions() -> None:
    ix = _load("shared_accounts_route_v2")
    data = bytearray(ix.data)
    data[36:38] = data[42:44] = (5000).to_bytes(2, "little")
    with pytest.raises(ValueError, match="invalid_account_layout"):
        decode(replace(ix, data=bytes(data)))


def test_reject_tampered_spl_transfers_or_reserve_delta() -> None:
    ix = _load("route")
    debit, credit = ix.transfers
    for bad in (
        replace(debit, amount=0),
        replace(debit, amount=debit.amount - 1),
        replace(debit, mint=WSOL),
        replace(debit, depth=2),
        replace(debit, authority=credit.authority),
        replace(debit, decimals=7),
        replace(debit, source=ix.accounts[3]),
        replace(debit, program=ix.program),
    ):
        with pytest.raises(ValueError, match="invalid_account_layout"):
            decode(replace(ix, transfers=(bad, credit)))
    with pytest.raises(ValueError, match="invalid_account_layout"):
        decode(replace(ix, transfers=(debit, replace(credit, amount=credit.amount + 1))))


def test_shared_output_fee_self_transfer_is_out_of_scope() -> None:
    tx: object = json.loads((_FIXTURES / "meteora_dlmm_orca.json").read_bytes())
    ix = next(ix for ix in instructions(tx) if ix.program in PROGRAMS)
    assert any(t.source == t.destination for t in ix.transfers)
    with pytest.raises(ValueError):
        decode(ix)
