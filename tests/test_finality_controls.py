"""Run real decoders and JSON-RPC clients against scripted HTTPS responses only."""

import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.request import Request

import pytest

from trades.adapters.solana_rpc import MAINNET_GENESIS_HASH
from trades.controls.finality import Observation, observe_evm, observe_solana, replay_evm, replay_solana

FIXTURES = Path(__file__).parent / "fixtures"
TX = json.loads((FIXTURES / "solana/meteora_swap2.json").read_text())
SIGNATURE = TX["transaction"]["signatures"][0]
SLOT = TX["slot"]
SOL_STATUS: dict[str, Any] = {
    "context": {"slot": SLOT + 5},
    "value": [{"slot": SLOT, "confirmationStatus": "finalized", "confirmations": None, "err": None}],
}
SOL: list[object] = [MAINNET_GENESIS_HASH, SOL_STATUS, TX, SOL_STATUS]
LOG = json.loads((FIXTURES / "uniswap_v2/clean.json").read_text())[0]
HASH = LOG["transactionHash"]
HEIGHT = int(LOG["blockNumber"], 16)
GENESIS = {"number": "0x0", "hash": "0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3"}
OTHER = "0x" + "5" * 64


class Response(BytesIO):
    status = 200


class Script:
    def __init__(self) -> None:
        self.replies: list[object] = []
        self.methods: list[str] = []
        self.params: list[list[object]] = []
        self.hosts: list[str] = []

    @contextmanager
    def reply(self, request: Request, *, timeout: float) -> Generator[Response]:
        assert request.get_method() == "POST" and timeout == 5
        assert isinstance(request.data, bytes)
        call = json.loads(request.data)
        self.hosts.append(request.host)
        self.methods.append(call["method"])
        self.params.append(call["params"])
        result = self.replies.pop(0)
        if isinstance(result, Exception):
            raise result
        data = (
            result
            if isinstance(result, bytes)
            else json.dumps({"jsonrpc": "2.0", "id": call["id"], "result": result}).encode()
        )
        yield Response(data)


@pytest.fixture(autouse=True)
def rpc(monkeypatch: pytest.MonkeyPatch) -> Iterator[Script]:
    script = Script()
    monkeypatch.setenv("SOLANA_RPC_URLS", "https://solana.invalid")
    monkeypatch.setenv("SOLANA_RPC_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("SOLANA_RPC_ATTEMPTS", "1")
    monkeypatch.setenv("EVM_RPC_URL", "https://eth.invalid")
    with patch("urllib.request.OpenerDirector.open", side_effect=script.reply):
        yield script


def evm_replies(depth: int = 12, /, **changes: Any) -> list[Any]:
    log = {k: v for k, v in {**LOG, **changes}.items() if k != "chainId"}
    receipt = {
        "status": "0x1",
        "transactionHash": HASH,
        "blockHash": log["blockHash"],
        "blockNumber": log["blockNumber"],
        "transactionIndex": "0x1",
        "logs": [log],
    }
    block = {"number": log["blockNumber"], "hash": log["blockHash"], "transactions": [OTHER, HASH]}
    return ["0x1", GENESIS, receipt, block, hex(HEIGHT + depth - 1), block, receipt]


def test_no_offline_provenance_or_route_pool_double_count(rpc: Script) -> None:
    route = replay_solana(TX, scope="route", outer=2, inner=2)
    pool = replay_solana(TX, scope="pool", outer=2, inner=3)
    evm = replay_evm(LOG)
    assert route.fingerprint != pool.fingerprint
    for result in (route, pool, evm):
        assert not result.chain_verified and result.reason == "offline" and result.commitment is None
    with pytest.raises(ValueError, match="event_not_found"):
        replay_solana(TX, scope="route", outer=2, inner=3)
    with pytest.raises(ValueError, match="not_verified"):
        replay_solana({}, scope="pool", outer=2)
    with pytest.raises(ValueError, match="different_event"):
        observe_solana(SIGNATURE, scope="pool", outer=2, inner=3, previous=route)
    with pytest.raises(ValueError, match="different_event"):
        observe_evm(HASH, log_index=8, previous=evm)
    assert not rpc.methods


def test_solana_real_verify_replay_and_rollback(rpc: Script) -> None:
    rpc.replies = SOL + SOL + SOL + [MAINNET_GENESIS_HASH, {"value": [{"slot": SLOT + 1}]}]
    history = replay_solana(TX, scope="pool", outer=2, inner=3)
    live = observe_solana(SIGNATURE, scope="pool", outer=2, inner=3, previous=history)
    assert live.chain_verified and live.height == SLOT and live.commitment == "finalized"
    route = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    assert route.chain_verified and route.fingerprint != live.fingerprint
    mismatch = observe_solana(SIGNATURE, scope="route", outer=2, inner=3)
    assert not mismatch.chain_verified and mismatch.reason == "event_not_found"
    changed = observe_solana(SIGNATURE, scope="pool", outer=2, inner=3, previous=live)
    assert changed.revoked and changed.rollback and not changed.chain_verified and changed.reason == "reorg_detected"


@pytest.mark.parametrize("commitment", ["processed", "confirmed"])
def test_solana_finality_regression(rpc: Script, commitment: str) -> None:
    rpc.replies = SOL + [
        MAINNET_GENESIS_HASH,
        {**SOL_STATUS, "value": [{**SOL_STATUS["value"][0], "confirmationStatus": commitment}]},
    ]
    previous = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    current = observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=previous)
    assert current.commitment == commitment and current.revoked and current.rollback
    assert not current.chain_verified and current.reason == "insufficient_finality"


@pytest.mark.parametrize("slot,reason", [(SLOT, "disappeared"), (SLOT - 1, "rpc_unavailable")])
def test_solana_disappeared_vs_lag(rpc: Script, slot: int, reason: str) -> None:
    missing = {"context": {"slot": slot}, "value": [None]}
    rpc.replies = SOL + [MAINNET_GENESIS_HASH, missing] * 2
    previous = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    current = observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=previous)
    assert current.revoked and not current.chain_verified and current.reason == reason
    assert current.rollback == (slot == SLOT)


def test_solana_first_absence_can_recover_on_retry(rpc: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc.replies = SOL + [MAINNET_GENESIS_HASH, {"context": {"slot": SLOT}, "value": [None]}] + SOL
    initial = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    monkeypatch.setenv("SOLANA_RPC_ATTEMPTS", "2")
    with patch("trades.adapters.solana_rpc.time.sleep"):
        assert observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=initial) == initial
    assert not rpc.replies


def corroborate(previous: Observation | None = None) -> Observation:
    return observe_solana(SIGNATURE, scope="route", outer=2, inner=2, min_providers=2, previous=previous)


def test_corroboration_uses_distinct_hosts_and_full_finality_checks(
    rpc: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "SOLANA_RPC_URLS",
        "https://one.invalid/a?token=private,https://ONE.invalid.:8443/b,https://two.invalid",
    )
    rpc.replies = SOL * 3
    single = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    assert single.chain_verified and single.min_providers == 1
    confirmed = corroborate(single)
    assert confirmed.chain_verified and confirmed.min_providers == 2 and confirmed.commitment == "finalized"
    assert confirmed.fingerprint == single.fingerprint and confirmed.height == SLOT
    assert rpc.hosts == ["one.invalid"] * 8 + ["two.invalid"] * 4
    assert rpc.methods == ["getGenesisHash", "getSignatureStatuses", "getTransaction", "getSignatureStatuses"] * 3
    assert "private" not in repr(confirmed) and not rpc.replies
    with pytest.raises(ValueError, match="weaker_policy"):
        observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=confirmed)


@pytest.mark.parametrize(
    "urls,reason",
    [
        ("https://one.invalid", "insufficient_providers"),
        ("https://one.invalid/a,https://ONE.invalid.:8443/b?key=private", "insufficient_providers"),
        ("https://[::1],https://[0:0:0:0:0:0:0:1]", "insufficient_providers"),
        ("https://127.0.0.1,https://[::ffff:127.0.0.1]", "insufficient_providers"),
        ("https://127.0.0.1,https://127.1", "rpc_unavailable"),
        ("https://one.invalid,http://two.invalid", "rpc_unavailable"),
        ("https://one.invalid,https://user@two.invalid", "rpc_unavailable"),
        ("https://one.invalid,https://%6Fne.invalid", "rpc_unavailable"),
    ],
)
def test_corroboration_rejects_insufficient_or_unsafe_hosts_before_io(
    rpc: Script, monkeypatch: pytest.MonkeyPatch, urls: str, reason: str
) -> None:
    monkeypatch.setenv("SOLANA_RPC_URLS", urls)
    result = corroborate()
    assert not result.chain_verified and result.reason == reason and result.min_providers == 2
    assert "private" not in repr(result) and not rpc.methods


@pytest.mark.parametrize("count", [True, 0, 9, 2.5])
def test_corroboration_rejects_invalid_counts(rpc: Script, count: object) -> None:
    with pytest.raises(ValueError, match="invalid_provider_count"):
        observe_solana(SIGNATURE, scope="route", outer=2, inner=2, min_providers=count)
    assert not rpc.methods


@pytest.mark.parametrize(
    "alternative,reason",
    [
        ([TimeoutError("provider-private")], "rpc_unavailable"),
        (["other-network"], "rpc_unavailable"),
        ([MAINNET_GENESIS_HASH, {"context": {"slot": SLOT}, "value": [None]}], "provider_disagreement"),
        (SOL[:2] + [{**TX, "blockTime": TX["blockTime"] + 1}, SOL_STATUS], "provider_disagreement"),
        (SOL[:2] + [{**TX, "transaction": {"signatures": ["other"]}}], "provider_disagreement"),
        (SOL[:2] + [{**TX, "meta": {**TX["meta"], "innerInstructions": []}}, SOL_STATUS], "provider_disagreement"),
        (
            SOL[:3] + [{**SOL_STATUS, "value": [{**SOL_STATUS["value"][0], "confirmationStatus": "confirmed"}]}],
            "provider_disagreement",
        ),
    ],
)
def test_corroboration_failure_preserves_pin_and_policy_without_asserting_rollback(
    rpc: Script, monkeypatch: pytest.MonkeyPatch, alternative: list[object], reason: str
) -> None:
    monkeypatch.setenv("SOLANA_RPC_URLS", "https://one.invalid,https://two.invalid,https://three.invalid")
    monkeypatch.setenv("SOLANA_RPC_ATTEMPTS", "8")
    rpc.replies = SOL * 3 + alternative + SOL * 2
    initial = corroborate()
    failed = corroborate(initial)
    assert failed.reason == reason and not failed.chain_verified and failed.revoked and not failed.rollback
    assert failed.height == SLOT and failed.fingerprint == initial.fingerprint and failed.min_providers == 2
    assert "private" not in repr(failed) and "three.invalid" not in rpc.hosts
    with pytest.raises(ValueError, match="weaker_policy"):
        observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=failed)
    assert corroborate(failed) == initial and not rpc.replies


def test_corroboration_compares_slots_before_pinning_and_requires_unanimous_rollback(
    rpc: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOLANA_RPC_URLS", "https://one.invalid,https://two.invalid")
    status = {**SOL_STATUS, "value": [{**SOL_STATUS["value"][0], "slot": SLOT + 1}]}
    moved = [MAINNET_GENESIS_HASH, status, {**TX, "slot": SLOT + 1}, status]
    absent = [MAINNET_GENESIS_HASH, {"context": {"slot": SLOT}, "value": [None]}]
    rpc.replies = SOL + moved + SOL * 3 + moved * 3 + absent * 2
    split = corroborate()
    assert split.reason == "provider_disagreement" and split.fingerprint is None and not split.chain_verified
    original = corroborate(split)
    disputed = corroborate(original)
    assert disputed.reason == "provider_disagreement" and disputed.revoked and not disputed.rollback
    changed = corroborate(disputed)
    assert changed.reason == "reorg_detected" and changed.rollback and changed.height == SLOT
    assert changed.fingerprint == original.fingerprint and not changed.chain_verified
    missing = corroborate(original)
    assert missing.reason == "disappeared" and missing.revoked and missing.rollback and not rpc.replies


def test_quorum_rejects_same_error_codes_with_conflicting_evidence(
    rpc: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOLANA_RPC_URLS", "https://one.invalid,https://two.invalid")
    rpc.replies = SOL * 2
    pinned = corroborate()
    assert pinned.chain_verified

    def status(**changes: Any) -> dict[str, Any]:
        return {**SOL_STATUS, "value": [{**SOL_STATUS["value"][0], **changes}]}

    def missing_instruction(slot: int, block_time: int) -> list[object]:
        record = {**TX, "slot": slot, "blockTime": block_time, "meta": {**TX["meta"], "innerInstructions": []}}
        return [MAINNET_GENESIS_HASH, status(slot=slot), record, status(slot=slot)]

    absent = missing_instruction(SLOT, TX["blockTime"])
    for left, right in (
        (SOL[:2] + [{**TX, "slot": SLOT + 1}], SOL[:3] + [status(slot=SLOT + 2)]),
        (absent, missing_instruction(SLOT + 1, TX["blockTime"])),
        (absent, missing_instruction(SLOT, TX["blockTime"] + 1)),
        ([MAINNET_GENESIS_HASH, status(err="failed")], [MAINNET_GENESIS_HASH, status(err="failed", slot=SLOT + 1)]),
        (
            [MAINNET_GENESIS_HASH, status(confirmationStatus="processed")],
            [MAINNET_GENESIS_HASH, status(confirmationStatus="confirmed")],
        ),
    ):
        rpc.replies = left + right
        failed = corroborate(pinned)
        assert failed.reason == "provider_disagreement" and failed.revoked and not failed.rollback
        assert failed.fingerprint == pinned.fingerprint and failed.height == SLOT and not rpc.replies

    rpc.replies = absent * 2
    agreed = corroborate(pinned)
    assert agreed.reason == "disappeared" and agreed.rollback and not rpc.replies


def test_quorum_rejects_lag_after_a_newer_first_read(rpc: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLANA_RPC_URLS", "https://one.invalid,https://two.invalid")
    status = {**SOL_STATUS, "value": [{**SOL_STATUS["value"][0], "slot": SLOT + 1}]}
    missing = {"context": {"slot": SLOT}, "value": [None]}
    rpc.replies = SOL * 2 + [MAINNET_GENESIS_HASH, status, {**TX, "slot": SLOT + 1}, missing] * 2
    failed = corroborate(corroborate())
    assert failed.reason == "rpc_unavailable" and failed.revoked and not failed.rollback and not rpc.replies


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"excluded": None}, "not_verified"),
        ({"routes": [{"outer": 2, "inner": 2}] * 2}, "ambiguous_event"),
        ({"signature": "other"}, "not_verified"),
        ({"slot": True}, "invalid_slot"),
    ],
)
def test_solana_inconsistent_report_cannot_prove_disappearance(
    rpc: Script, changes: dict[str, object], reason: str
) -> None:
    rpc.replies = SOL.copy()
    initial = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    report = dict(signature=SIGNATURE, slot=SLOT, chain_verified=True, commitment="finalized", routes=[], swaps=[])
    with patch("trades.solana_verify.verify", return_value={**report, **changes}):
        result = observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=initial)
    assert result.reason == reason and result.revoked and not result.rollback and not result.chain_verified
    assert result.fingerprint == initial.fingerprint


@pytest.mark.parametrize("missing", ["one", "all", "status"])
def test_solana_disappearance_preserves_the_original_pin_until_recovery(rpc: Script, missing: str) -> None:
    changed = deepcopy(TX)
    if missing == "one":
        # Replace the Jupiter instruction with an unrelated program. The pool still decodes.
        changed["meta"]["innerInstructions"][1]["instructions"][2]["programIdIndex"] = 0
    elif missing == "all":
        changed["meta"]["innerInstructions"] = []
    after = {"context": {"slot": SLOT}, "value": [None]} if missing == "status" else SOL_STATUS
    rpc.replies = SOL + [MAINNET_GENESIS_HASH, SOL_STATUS, changed, after, TimeoutError()] + SOL
    initial = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    absent = observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=initial)
    assert absent.reason == "disappeared" and absent.rollback and absent.revoked and not absent.chain_verified
    unknown = observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=absent)
    assert unknown.reason == "rpc_unavailable" and unknown.rollback and unknown.revoked
    for result in [absent, unknown]:
        assert result.height == SLOT and result.fingerprint == initial.fingerprint
    assert observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=unknown) == initial
    assert not rpc.replies


def test_missing_offline_instruction_does_not_revoke_an_unconfirmed_pin(rpc: Script) -> None:
    missing = {**TX, "meta": {**TX["meta"], "innerInstructions": []}}
    rpc.replies = [MAINNET_GENESIS_HASH, SOL_STATUS, missing, SOL_STATUS] * 2
    offline = replay_solana(TX, scope="pool", outer=2, inner=3)
    first = observe_solana(SIGNATURE, scope="pool", outer=2, inner=3)
    assert first.reason == "unsupported_program" and not first.rollback
    absent = observe_solana(SIGNATURE, scope="pool", outer=2, inner=3, previous=offline)
    assert absent.reason == "disappeared" and absent.fingerprint == offline.fingerprint
    assert not absent.rollback and not absent.revoked and not absent.chain_verified


@pytest.mark.parametrize("context", [{}, {"slot": SLOT - 1}, {"slot": True}])
def test_missing_status_from_lagging_or_malformed_recheck_is_inconclusive(rpc: Script, context: object) -> None:
    rpc.replies = SOL + SOL[:3] + [{"context": context, "value": [None]}]
    previous = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    latest = observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=previous)
    assert latest.reason == "rpc_unavailable" and latest.revoked and not latest.chain_verified and not latest.rollback


@pytest.mark.parametrize("data,reason", [("1", "not_verified"), ("0", "invalid_instruction_data")])
def test_decoder_errors_do_not_prove_solana_disappearance(rpc: Script, data: str, reason: str) -> None:
    changed = deepcopy(TX)
    changed["meta"]["innerInstructions"][1]["instructions"][2]["data"] = data
    rpc.replies = SOL + [MAINNET_GENESIS_HASH, SOL_STATUS, changed, SOL_STATUS]
    previous = observe_solana(SIGNATURE, scope="route", outer=2, inner=2)
    latest = observe_solana(SIGNATURE, scope="route", outer=2, inner=2, previous=previous)
    assert latest.reason == reason
    assert latest.revoked and not latest.rollback and not latest.chain_verified


def test_evm_read_only_depth_boundary_and_decrease(rpc: Script) -> None:
    rpc.replies = evm_replies(11) + evm_replies() + evm_replies(1)
    pending = observe_evm(HASH, log_index=4, previous=replay_evm(LOG))
    assert not pending.chain_verified and pending.reason == "insufficient_finality" and pending.confirmations == 11
    assert rpc.methods == [
        "eth_chainId",
        "eth_getBlockByNumber",
        "eth_getTransactionReceipt",
        "eth_getBlockByNumber",
        "eth_blockNumber",
        "eth_getBlockByNumber",
        "eth_getTransactionReceipt",
    ]
    confirmed = observe_evm(HASH, log_index=4, previous=pending)
    assert confirmed.chain_verified and confirmed.confirmations == 12 and confirmed.block_hash == LOG["blockHash"]
    regressed = observe_evm(HASH, log_index=4, previous=confirmed)
    assert regressed.rollback and regressed.revoked and regressed.confirmations == 1
    with pytest.raises(ValueError, match="weaker_policy"):
        observe_evm(HASH, log_index=4, min_confirmations=1, previous=regressed)


@pytest.mark.parametrize("change", [{"blockHash": OTHER}, {"data": LOG["data"][:-1] + "1"}])
def test_evm_reinclusion_or_changed_amount_never_replaces_pin(rpc: Script, change: dict[str, str]) -> None:
    rpc.replies = evm_replies() + evm_replies(**change) * 2
    initial = observe_evm(HASH, log_index=4)
    latest = initial
    for _ in range(2):
        latest = observe_evm(HASH, log_index=4, previous=latest)
        assert latest.reason == "reorg_detected" and latest.revoked and latest.rollback and not latest.chain_verified
        assert latest.fingerprint == initial.fingerprint and latest.block_hash == initial.block_hash


R = evm_replies()[2]
B = evm_replies()[3]


@pytest.mark.parametrize(
    "step,result,reason",
    [
        (0, "0x5", "unsupported_chain"),
        (1, {**GENESIS, "hash": OTHER}, "unsupported_chain"),
        (2, None, "disappeared"),
        (2, {**R, "transactionHash": OTHER}, "not_verified"),
        (2, {**R, "status": "0x0"}, "unsuccessful_transaction"),
        (2, {**R, "logs": []}, "disappeared"),
        (2, {**R, "logs": [LOG, LOG]}, "ambiguous_event"),
        (2, {**R, "logs": [{**LOG, "removed": True}]}, "reorg_detected"),
        (2, {**R, "logs": [{**LOG, "transactionHash": OTHER}]}, "reorg_detected"),
        (2, {**R, "logs": [{**LOG, "address": "0x" + "a" * 40}]}, "unsupported_pool"),
        (3, None, "disappeared"),
        (3, {**B, "transactions": [HASH, OTHER]}, "reorg_detected"),
        (4, "0x00", "invalid_quantity"),
        (4, hex(HEIGHT - 1), "reorg_detected"),
        (5, {**B, "hash": OTHER}, "reorg_detected"),
        (6, None, "disappeared"),
        (6, evm_replies(blockHash=OTHER)[2], "reorg_detected"),
        (0, b'{"jsonrpc":"2.0","id":1,"id":1,"result":"0x1"}', "rpc_unavailable"),
        (0, b'{"jsonrpc":"2.0","id":false,"result":"0x1"}', "rpc_unavailable"),
        (1, TimeoutError("provider-private"), "rpc_unavailable"),
        (0, b"x" * (4 * 1024 * 1024 + 1), "rpc_unavailable"),
    ],
)
def test_evm_rollback_and_unavailable(rpc: Script, step: int, result: object, reason: str) -> None:
    second = evm_replies()
    second[step] = result
    rpc.replies = evm_replies() + second
    initial = observe_evm(HASH, log_index=4)
    latest = observe_evm(HASH, log_index=4, previous=initial)
    assert latest.revoked and not latest.chain_verified and latest.reason == reason
    if reason == "rpc_unavailable":
        assert not latest.rollback and "provider-private" not in repr(latest)


def test_fail_closed_input_and_endpoint(rpc: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVM_RPC_URL", "http://secret.invalid")
    assert observe_evm(HASH, log_index=4).reason == "rpc_unavailable"
    with pytest.raises(ValueError, match="invalid_index"):
        observe_evm(HASH, log_index=True)
    with pytest.raises(ValueError, match="invalid_depth"):
        observe_evm(HASH, log_index=4, min_confirmations=0)
    with pytest.raises(ValueError, match="invalid_hash"):
        observe_evm("0x01", log_index=4)
    assert not rpc.methods


@pytest.mark.parametrize(
    "failure",
    [
        [TimeoutError()],
        [MAINNET_GENESIS_HASH, SOL_STATUS, None, SOL_STATUS],
        [MAINNET_GENESIS_HASH, {"context": {"slot": SLOT}, "value": [None]}, TimeoutError()],
        [MAINNET_GENESIS_HASH, {"context": {"slot": SLOT}, "value": [None]}, "another-network"],
    ],
)
def test_solana_unavailable_does_not_prove_rollback(rpc: Script, failure: list[object]) -> None:
    rpc.replies = SOL + failure
    previous = observe_solana(SIGNATURE, scope="pool", outer=2, inner=3)
    unknown = observe_solana(SIGNATURE, scope="pool", outer=2, inner=3, previous=previous)
    assert unknown.reason == "rpc_unavailable" and unknown.revoked and not unknown.rollback
    assert not rpc.replies


def test_evm_first_absence_and_race_are_distinct(rpc: Script) -> None:
    rpc.replies.extend(["0x1", GENESIS, None] + evm_replies()[:6] + [None])
    assert observe_evm(HASH, log_index=4).reason == "not_found"
    assert observe_evm(HASH, log_index=4).reason == "disappeared"


def test_evm_provider_recovery_revalidates_original_log(rpc: Script) -> None:
    rpc.replies = evm_replies() + [TimeoutError()] + evm_replies()
    previous = observe_evm(HASH, log_index=4)
    unknown = observe_evm(HASH, log_index=4, previous=previous)
    assert unknown.fingerprint == previous.fingerprint
    assert not unknown.chain_verified and unknown.revoked and not unknown.rollback
    assert observe_evm(HASH, log_index=4, previous=unknown) == previous


def tagged_replies(tag: object, depth: int = 12) -> list[Any]:
    replies = evm_replies(depth)
    replies.insert(5, tag)
    return replies


def test_finalized_policy_is_pinned_across_rechecks_and_outages(rpc: Script) -> None:
    rpc.replies = (
        tagged_replies(B) + tagged_replies(None)[:6] + tagged_replies({"number": hex(HEIGHT - 1), "hash": OTHER})
    )
    initial = observe_evm(HASH, log_index=4, require_finalized=True)
    assert initial.chain_verified and initial.commitment == "finalized" and initial.finalized_height == HEIGHT
    assert rpc.params[5] == ["finalized", False] and rpc.methods[5] == "eth_getBlockByNumber"
    with pytest.raises(ValueError, match="weaker_policy"):
        observe_evm(HASH, log_index=4, previous=initial)
    outage = observe_evm(HASH, log_index=4, require_finalized=True, previous=initial)
    assert not outage.chain_verified and outage.require_finalized and outage.revoked
    assert outage.reason == "rpc_unavailable" and not outage.rollback
    with pytest.raises(ValueError, match="weaker_policy"):
        observe_evm(HASH, log_index=4, require_finalized=False, previous=outage)
    rollback = observe_evm(HASH, log_index=4, require_finalized=True, previous=outage)
    assert not rollback.chain_verified and rollback.revoked and rollback.rollback
    assert rollback.reason == "insufficient_finality" and rollback.finalized_height == HEIGHT - 1


@pytest.mark.parametrize(
    "tag,depth,reason",
    [
        ({"number": hex(HEIGHT + 1), "hash": OTHER}, 12, "verified"),
        ({"number": hex(HEIGHT), "hash": OTHER}, 12, "reorg_detected"),
        ({"number": hex(HEIGHT + 12), "hash": OTHER}, 12, "reorg_detected"),
        (B, 11, "insufficient_finality"),
        ({"number": "0x00", "hash": OTHER}, 12, "invalid_quantity"),
        ({"number": hex(HEIGHT)}, 12, "invalid_hash"),
    ],
)
def test_finalized_requires_consistent_rpc_tag_and_depth(rpc: Script, tag: object, depth: int, reason: str) -> None:
    rpc.replies = tagged_replies(tag, depth)
    obs = observe_evm(HASH, log_index=4, require_finalized=True)
    assert obs.reason == reason and obs.chain_verified == (reason == "verified")
    assert obs.require_finalized


def test_pruned_node_replays_and_requires_fixed_canonical_checkpoint(rpc: Script) -> None:
    special, swap = json.loads((FIXTURES / "eth-mainnet-controls.json").read_text())
    with pytest.raises(ValueError, match="unsupported_swap_shape"):
        replay_evm(special)
    local = replay_evm(swap)
    assert local.height == 26638150 and not local.chain_verified
    anchor = {"number": hex(26638000), "hash": "0x001d0801037415fdeab4be4b5a43011503c8f1f7a38cd2fdaeffb1f74ca371b2"}
    block = {"number": swap["blockNumber"], "hash": swap["blockHash"], "transactions": [HASH, OTHER, local.transaction]}
    receipt = {k: swap[k] for k in ["transactionHash", "transactionIndex", "blockHash", "blockNumber"]}
    receipt.update(status="0x1", logs=[{k: v for k, v in swap.items() if k != "chainId"}])
    rpc.replies = ["0x1", anchor, receipt, block, hex(26638250), block, block, receipt]
    verified = observe_evm(local.transaction, log_index=12, use_checkpoint=True, require_finalized=True, previous=local)
    assert verified.chain_verified and verified.confirmations == 101 and verified.anchor_height == 26638000
    assert rpc.params[1] == [hex(26638000), False]
    with pytest.raises(ValueError, match="changed_chain_anchor"):
        observe_evm(local.transaction, log_index=12, require_finalized=True, previous=verified)
    rpc.replies = ["0x1", {**anchor, "hash": OTHER}]
    bad = observe_evm(local.transaction, log_index=12, use_checkpoint=True, require_finalized=True, previous=verified)
    assert bad.revoked and not bad.chain_verified and bad.reason == "unsupported_chain"
    with pytest.raises(ValueError, match="invalid_quantity"):
        replay_evm({**swap, "blockTimestamp": "yesterday"})
