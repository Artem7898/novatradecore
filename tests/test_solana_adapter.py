"""Offline Solana balance decoding and batch replay."""

import json
from fractions import Fraction
from pathlib import Path

import pytest

from trades.adapters.solana import decode_transaction, main
from trades.schemas.requests import TradeSchemaIn

SAMPLE = Path(__file__).parent / "fixtures" / "solana" / "transactions.json"


@pytest.fixture
def transaction():
    return json.loads(SAMPLE.read_bytes())[0]


def test_four_transactions_and_exact_api_prices(capsys):
    assert main([str(SAMPLE)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["chain_verified"] is False
    assert report["processed"] == 4 and not report["rejected"] and not report["duplicates"]
    swaps = report["swaps"]
    assert len({s["signature"] for s in swaps}) == 4
    assert [(s["side"], s["quantity"], s["quote_usdc"], s["price"]) for s in swaps] == [
        ("BUY", "1.000000000", "150.000000", "150.000000000"),
        ("SELL", "2.000000000", "301.000000", "150.500000000"),
        ("BUY", "0.000000001", "0.000001", "1000.000000000"),
        ("SELL", "3.000000000", "400.000000", None),
    ]
    for swap in swaps:
        assert Fraction(swap["quantity"]) * Fraction(swap["price_ratio"]) == Fraction(swap["quote_usdc"])
        if swap["price"] is not None:
            trade = TradeSchemaIn.model_validate(
                {key: swap[key] for key in ("symbol", "side", "quantity", "price")}
                | {"exchange_id": "solana", "trade_id": swap["signature"]}
            )
            assert Fraction(trade.price) == Fraction(swap["price_ratio"])
    assert swaps[-1]["price_ratio"] == "400/3"


def test_match_accounts_by_index_and_ignore_lossy_ui_amounts(transaction):
    meta = transaction["meta"]
    meta["postTokenBalances"].reverse()
    for balance in meta["postTokenBalances"]:
        balance["uiTokenAmount"]["uiAmount"] = 0.0
    swap = decode_transaction(transaction)
    assert swap.owner == transaction["transaction"]["message"]["accountKeys"][0]
    assert (swap.wsol_delta, swap.usdc_delta) == (10**9, -150_000_000)


def test_v0_uses_loaded_addresses_and_validates_all_keys(transaction):
    expected = decode_transaction(transaction)
    keys = transaction["transaction"]["message"]["accountKeys"]
    transaction["meta"]["loadedAddresses"] = {"writable": keys[3:], "readonly": []}
    del keys[3:]
    assert decode_transaction(transaction) == expected
    keys[1] = keys[2]
    with pytest.raises(ValueError, match="invalid_account_keys"):
        decode_transaction(transaction)
    keys[1] = None
    with pytest.raises(ValueError, match="invalid_base58"):
        decode_transaction(transaction)


def test_reject_non_signing_fee_payer():
    parsed = json.loads(SAMPLE.read_bytes())[1]
    parsed["transaction"]["message"]["accountKeys"][0]["signer"] = False
    with pytest.raises(ValueError, match="invalid_fee_payer"):
        decode_transaction(parsed)


@pytest.mark.parametrize("amount", [True, 1, "-1", "1e3", "1.2", "00", str(2**64)])
def test_invalid_raw_amounts(transaction, amount):
    transaction["meta"]["preTokenBalances"][0]["uiTokenAmount"]["amount"] = amount
    with pytest.raises(ValueError, match="invalid_amount"):
        decode_transaction(transaction)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("accountIndex", 2, "invalid_account_index"),
        ("accountIndex", True, "invalid_account_index"),
        ("accountIndex", 5, "invalid_account_index"),
        ("mint", "unknown", "unsupported_token"),
        ("uiTokenAmount", {"amount": "1", "decimals": 6}, "unsupported_token"),
        ("uiTokenAmount", {"amount": "6000000001", "decimals": 9}, "unbalanced_swap"),
    ],
)
def test_bad_balance_metadata_or_inconsistent_flows(transaction, field, value, reason):
    transaction["meta"]["postTokenBalances"][0][field] = value
    with pytest.raises(ValueError, match=reason):
        decode_transaction(transaction)


def test_reject_failed_transaction_and_missing_status(transaction):
    meta = transaction["meta"]
    meta["err"] = {"InstructionError": [1, "InvalidArgument"]}
    with pytest.raises(ValueError, match="unsuccessful_transaction"):
        decode_transaction(transaction)
    del meta["err"]
    with pytest.raises(ValueError, match="unsuccessful_transaction"):
        decode_transaction(transaction)


def test_unmatched_or_changed_accounts(transaction):
    meta = transaction["meta"]
    post = meta["postTokenBalances"]
    post[0]["owner"] = post[2]["owner"]
    with pytest.raises(ValueError, match="account_changed"):
        decode_transaction(transaction)
    post.pop()
    with pytest.raises(ValueError, match="unmatched_accounts"):
        decode_transaction(transaction)


def test_ambiguous_token_accounts(transaction):
    for snapshot in ("preTokenBalances", "postTokenBalances"):
        balances = transaction["meta"][snapshot]
        balances[2]["owner"] = balances[0]["owner"]
    with pytest.raises(ValueError, match="ambiguous_accounts"):
        decode_transaction(transaction)


def test_reject_invalid_slot(transaction):
    with pytest.raises(ValueError, match="invalid_slot"):
        decode_transaction({**transaction, "slot": True})


def test_reject_two_incoming_transfers(transaction):
    post = transaction["meta"]["postTokenBalances"]
    post[1]["uiTokenAmount"]["amount"] = "1150000000"
    post[3]["uiTokenAmount"]["amount"] = "29850000000"
    with pytest.raises(ValueError, match="unsupported_swap_shape"):
        decode_transaction(transaction)


@pytest.mark.parametrize("signature", ["", "0" * 88, "1" * 65, "2" * 87 + "O", None])
def test_invalid_signature(transaction, signature):
    transaction["transaction"]["signatures"] = [signature]
    with pytest.raises(ValueError, match="invalid_base58"):
        decode_transaction(transaction)


def test_mixed_batch_and_conflict(transaction, tmp_path, capsys):
    path = tmp_path / "batch.json"
    path.write_text(json.dumps([None, transaction, transaction]))
    assert main([str(path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["processed"] == report["duplicates"] == 1
    assert report["rejected"] == [{"index": 0, "reason": "expected_object"}]

    path.write_text(json.dumps([transaction, {**transaction, "slot": 111}]))
    with pytest.raises(SystemExit) as error:
        main([str(path)])
    assert error.value.code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("content", ["", "[]", "{}", "[bad input]", "[NaN]", '[{"slot":1,"slot":2}]'])
def test_invalid_file(tmp_path, content):
    path = tmp_path / "batch.json"
    path.write_text(content)
    with pytest.raises(SystemExit) as error:
        main([str(path)])
    assert error.value.code == 2


def test_zero_movement_is_not_a_swap(transaction):
    meta = transaction["meta"]
    meta["postTokenBalances"] = meta["preTokenBalances"]
    with pytest.raises(ValueError, match="unsupported_swap_shape"):
        decode_transaction(transaction)


@pytest.mark.parametrize(
    ("content", "limit"),
    [(None, 100), (json.dumps([0] * 10_001), 100_000), ("[null]", 5)],
    ids=["missing", "count", "size"],
)
def test_file_limits(tmp_path, monkeypatch, content, limit):
    path = tmp_path / "input.json"
    if content is not None:
        path.write_text(content)
    monkeypatch.setattr("trades.adapters.solana._MAX_BYTES", limit)
    with pytest.raises(SystemExit) as error:
        main([str(path)])
    assert error.value.code == 2
