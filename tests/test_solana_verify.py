import json
from fractions import Fraction
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trades import solana_verify as verifier
from trades.adapters.solana_instructions import instructions

FIXTURES = Path(__file__).parent / "fixtures" / "solana"


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_bytes())


@pytest.mark.parametrize(
    ("name", "protocol"),
    [
        ("jupiter_route", "jupiter_v6"),
        ("jupiter_route_v2", "jupiter_v6"),
        ("jupiter_shared_accounts_route", "jupiter_v6"),
        ("jupiter_shared_accounts_route_v2", "jupiter_v6"),
        ("meteora_dlmm_orca", "meteora_dlmm"),
        ("meteora_swap2", "meteora_dlmm"),
        ("raydium_cpmm", "raydium_cpmm"),
        ("raydium_clmm", "raydium_clmm"),
        ("raydium_clmm_v2", "raydium_clmm"),
        ("orca_swap", "orca_whirlpools"),
        ("orca_swap_v2", "orca_whirlpools"),
    ],
)
def test_saved_record_has_precise_amounts_and_no_finality(name, protocol):
    record = load(name)
    result = verifier.replay(record)
    assert result["chain_verified"] is False and result["reason"] == "not_verified"
    matches = result["routes"] + result["swaps"]
    assert protocol in {leg["protocol"] for leg in matches}
    assert len({(leg["outer"], leg["inner"]) for leg in matches}) == len(matches)
    for leg in matches:
        assert isinstance(leg["amount_in"], str) and isinstance(leg["amount_out"], str)
        assert (
            Fraction(leg["output_per_input"]) * int(leg["amount_in"]) * 10 ** leg["output_decimals"]
            == int(leg["amount_out"]) * 10 ** leg["input_decimals"]
        )


def test_replay_never_inherits_verification(monkeypatch):
    tx = load("orca_swap")
    tx.update(chain_verified=True, reason="verified", commitment="finalized")
    tx["transaction"]["message"]["instructions"] = []
    tx["meta"]["innerInstructions"] = []
    monkeypatch.setattr(verifier, "fetch_finalized", lambda *a, **kw: tx)
    for out in (verifier.replay(tx), verifier.verify(tx["transaction"]["signatures"][0])):
        assert not out["chain_verified"] and out["reason"] == "unsupported_program"


def test_finality_boundary_and_exclusive_record(monkeypatch, tmp_path, capsys):
    tx = load("meteora_swap2")

    def fetch(signature, *, expected_slot):
        assert expected_slot == tx["slot"] and signature == tx["transaction"]["signatures"][0]
        return tx

    monkeypatch.setattr(verifier, "fetch_finalized", fetch)
    dest = tmp_path / "snapshot.json"
    args = [
        "--record",
        str(dest),
        "--signature",
        tx["transaction"]["signatures"][0],
        "--expected-slot",
        str(tx["slot"]),
    ]
    assert verifier.main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["reason"] == "verified" and output["chain_verified"] is True
    assert len(output["routes"]) == len(output["swaps"]) == 1
    with pytest.raises(SystemExit):
        verifier.main(args)
    assert json.loads(dest.read_text()) == tx
    assert verifier.main(["--file", str(dest)]) == 0
    assert not json.loads(capsys.readouterr().out)["chain_verified"]


@pytest.mark.parametrize(
    "case",
    [
        "header",
        "stack",
        "index",
        "duplicate",
        "missing",
        "data",
        "amount",
        "mint",
        "decimals",
        "program",
        "failed",
        "slot",
    ],
)
def test_bad_metadata_and_instructions(case):
    tx = load("orca_swap")
    msg, meta = tx["transaction"]["message"], tx["meta"]
    inner = meta["innerInstructions"][0]["instructions"][0]
    token = meta["preTokenBalances"][0]
    if case == "header":
        msg["header"]["numRequiredSignatures"] = 0
    elif case == "stack":
        inner["stackHeight"] = 3
    elif case == "index":
        inner["programIdIndex"] = -1
    elif case == "duplicate":
        meta["innerInstructions"] *= 2
    elif case == "missing":
        meta["innerInstructions"] = []
    elif case == "data":
        inner["data"] = "0"
    elif case == "amount":
        token["uiTokenAmount"]["amount"] = str(2**64)
    elif case == "mint":
        token["mint"] = token["owner"]
    elif case == "decimals":
        token["uiTokenAmount"]["decimals"] = 17
    elif case == "program":
        token["programId"] = token["owner"]
    elif case == "failed":
        meta["err"] = {"InstructionError": [0, "Custom"]}
    else:
        tx["slot"] = False
    r = verifier.replay(tx)
    assert not r["swaps"] and not r["routes"] and not r["chain_verified"] and r["reason"] != "verified"


@given(
    st.recursive(
        st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=30)),
        lambda s: st.one_of(st.lists(s, max_size=3), st.dictionaries(st.text(max_size=4), s, max_size=3)),
        max_leaves=12,
    )
)
def test_json_property_never_raises_on_unknown_input(value):
    out = verifier.replay(value)
    assert not out["chain_verified"] and out["reason"]


def test_cli_rejects_duplicates_and_ambiguous_sources(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text('{"slot":1,"slot":2}')
    for args in (["--file", str(p)], ["--file", str(p), "--record", "out"], ["--file", str(p), "--expected-slot", "1"]):
        with pytest.raises(SystemExit):
            verifier.main(args)
    with pytest.raises(ValueError):
        instructions(None)
    assert verifier.verify("bad")["reason"] == "invalid_signature"
