"""Exercise JSON-RPC on a scripted transport. These tests never contact a live provider."""

import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from io import BytesIO
from unittest.mock import patch
from urllib.request import Request

import pytest

from trades.adapters.solana_rpc import MAINNET_GENESIS_HASH, FinalityError, fetch_finalized

SIGNATURE = "1" * 63 + "2"
MAINNET = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"
SLOT = 310000001
FIRST = "https://first.example.org"
SECOND = "https://second.example.org"


def status(slot: int = SLOT, commitment: str = "finalized", **changes: object) -> dict[str, object]:
    item = {"slot": slot, "confirmationStatus": commitment, "confirmations": None, "err": None, **changes}
    return {"context": {"slot": slot + 5}, "value": [item]}


def transaction(**changes: object) -> dict[str, object]:
    return {
        "slot": SLOT,
        "blockTime": 1700000000,
        "transaction": {"signatures": [SIGNATURE]},
        "meta": {"err": None, "innerInstructions": []},
        **changes,
    }


def success() -> list[object]:
    return [MAINNET, status(), transaction(), status()]


class Response(BytesIO):
    status = 200


class Script:
    def __init__(self) -> None:
        self.replies: list[object] = []
        self.calls: list[dict[str, object]] = []
        self.urls: list[str] = []
        self.timeouts: list[float] = []
        self.sleeps: list[float] = []

    @contextmanager
    def reply(self, request: Request, *, timeout: float) -> Generator[Response, None, None]:
        assert request.get_method() == "POST"
        assert request.get_header("Content-type") == "application/json"
        assert isinstance(request.data, bytes)
        body: dict[str, object] = json.loads(request.data)
        assert body["jsonrpc"] == "2.0"
        self.calls.append(body)
        self.urls.append(request.full_url)
        self.timeouts.append(timeout)
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, bytes):
            yield Response(item)
        else:
            yield Response(json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": item}).encode())


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> Iterator[Script]:
    monkeypatch.setenv("SOLANA_RPC_URLS", FIRST)
    monkeypatch.setenv("SOLANA_RPC_ATTEMPTS", "1")
    monkeypatch.setenv("SOLANA_RPC_TIMEOUT_SECONDS", "1.5")
    transport = Script()
    with (
        patch("urllib.request.OpenerDirector.open", side_effect=transport.reply),
        patch("trades.adapters.solana_rpc.time.sleep", side_effect=transport.sleeps.append),
    ):
        yield transport


def test_finalized_mainnet_only(script: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOLANA_RPC_URLS")
    assert MAINNET_GENESIS_HASH == MAINNET
    script.replies = success()
    assert fetch_finalized(SIGNATURE, expected_slot=SLOT) == transaction()
    assert script.urls == ["https://api.mainnet-beta.solana.com"] * 4
    assert script.timeouts == [1.5] * 4
    assert [call["method"] for call in script.calls] == [
        "getGenesisHash",
        "getSignatureStatuses",
        "getTransaction",
        "getSignatureStatuses",
    ]
    assert [call["id"] for call in script.calls] == [1, 2, 3, 4]
    assert script.calls[0]["params"] == []
    assert script.calls[1]["params"] == script.calls[3]["params"] == [[SIGNATURE], {"searchTransactionHistory": True}]
    assert script.calls[2]["params"] == [
        SIGNATURE,
        {"commitment": "finalized", "encoding": "json", "maxSupportedTransactionVersion": 1},
    ]


@pytest.mark.parametrize("commitment", ["processed", "confirmed", "unknown"])
def test_only_finalized_permits_transaction_read(script: Script, commitment: str) -> None:
    script.replies = [MAINNET, status(commitment=commitment)]
    with pytest.raises(ValueError, match="^insufficient_finality$") as info:
        fetch_finalized(SIGNATURE)
    if commitment in ("processed", "confirmed"):
        assert isinstance(info.value, FinalityError)
        assert info.value.commitment == commitment
    assert len(script.calls) == 2


@pytest.mark.parametrize(
    "replies, reason",
    [
        ([MAINNET, status(SLOT + 1)], "reorg_detected"),
        ([MAINNET, status(), transaction(slot=SLOT + 1)], "reorg_detected"),
        ([MAINNET, status(), transaction(), status(SLOT - 1)], "reorg_detected"),
        ([MAINNET, status(), transaction(), {"value": [None]}], "reorg_detected"),
        ([MAINNET, status(), transaction(), status(commitment="confirmed")], "reorg_detected"),
        ([MAINNET, status(err={"InstructionError": [0, "Custom"]})], "unsuccessful_transaction"),
        ([MAINNET, status(), transaction(meta={"err": "AccountNotFound"})], "unsuccessful_transaction"),
        ([MAINNET, status(), transaction(), status(err="InstructionError")], "unsuccessful_transaction"),
        ([MAINNET, status(), transaction(transaction={"signatures": ["different", SIGNATURE]})], "not_verified"),
        ([MAINNET, status(), transaction(transaction={"signatures": []})], "not_verified"),
        ([MAINNET, status(), transaction(blockTime=None)], "not_verified"),
        ([MAINNET, status(), transaction(blockTime=-1)], "not_verified"),
        ([MAINNET, status(), transaction(blockTime=True)], "not_verified"),
        ([MAINNET, status(), transaction(blockTime=2**63)], "not_verified"),
        ([MAINNET, status(confirmations=1)], "insufficient_finality"),
        ([MAINNET, {"value": list[object]()}], "rpc_unavailable"),
        ([MAINNET, {"value": [None]}], "rpc_unavailable"),
        ([MAINNET, {**status(), "context": {"slot": SLOT - 1}}], "rpc_unavailable"),
        ([MAINNET, status(), transaction(meta={})], "rpc_unavailable"),
        ([MAINNET, status(), transaction(slot=True)], "rpc_unavailable"),
        ([MAINNET, status(), None, status()], "rpc_unavailable"),
        ([MAINNET, status(), None, {"value": [None]}], "reorg_detected"),
        (["wrong-cluster"], "rpc_unavailable"),
    ],
)
def test_reject_incomplete_or_contradictory_evidence(script: Script, replies: list[object], reason: str) -> None:
    script.replies = replies
    with pytest.raises(ValueError, match=f"^{reason}$"):
        fetch_finalized(SIGNATURE, expected_slot=SLOT)
    assert not script.replies


@pytest.mark.parametrize(
    "response",
    [
        b"not json",
        b"[]",
        b'{"id":1,"result":1}',
        b'{"jsonrpc":"2.0","id":2,"result":null}',
        b'{"jsonrpc":"2.0","id":true,"result":null}',
        b'{"jsonrpc":"2.0","id":1,"error":{"message":"omitted"}}',
        b'{"jsonrpc":"2.0","id":1,"result":null,"result":"x"}',
        b'{"jsonrpc":"2.0","id":1,"result":NaN}',
        b" " * (4 * 1024 * 1024 + 1),
    ],
    ids=["json", "array", "version", "id", "bool-id", "rpc-error", "duplicate", "nan", "size"],
)
def test_protocol_failures(script: Script, response: bytes) -> None:
    script.replies = [response]
    with pytest.raises(ValueError, match="^rpc_unavailable$"):
        fetch_finalized(SIGNATURE)


def test_failover_restarts_observation(script: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLANA_RPC_URLS", f"{FIRST}, {SECOND}")
    monkeypatch.setenv("SOLANA_RPC_ATTEMPTS", "2")
    script.replies = [MAINNET, status(), transaction(), TimeoutError(), *success()]
    assert fetch_finalized(SIGNATURE) == transaction()
    assert script.urls == [FIRST] * 4 + [SECOND] * 4
    assert len(script.sleeps) == 1 and 0.125 <= script.sleeps[0] <= 0.25


def test_partial_observation_pins_slot_across_providers(script: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLANA_RPC_URLS", f"{FIRST},{SECOND}")
    monkeypatch.setenv("SOLANA_RPC_ATTEMPTS", "2")
    script.replies = [MAINNET, status(), TimeoutError(), MAINNET, status(SLOT + 1)]
    with pytest.raises(ValueError, match="^reorg_detected$"):
        fetch_finalized(SIGNATURE)


def test_timeout_has_bounded_backoff_and_no_provider_details(
    script: Script, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SOLANA_RPC_ATTEMPTS")
    script.replies = [TimeoutError(FIRST)] * 3
    with patch("trades.adapters.solana_rpc.secrets.randbelow", side_effect=[0, 500]):
        with pytest.raises(ValueError, match="^rpc_unavailable$") as info:
            fetch_finalized(SIGNATURE)
    assert info.value.__context__ is None
    assert script.sleeps == [0.125, 0.5]
    assert script.timeouts == [1.5] * 3
    assert capsys.readouterr() == ("", "")


def test_redirect_is_rejected_without_following_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLANA_RPC_URLS", FIRST)
    monkeypatch.setenv("SOLANA_RPC_ATTEMPTS", "1")
    response = Response(b"")
    response.status = 302
    with patch("urllib.request.HTTPSHandler.https_open", return_value=response) as send:
        with pytest.raises(ValueError, match="^rpc_unavailable$"):
            fetch_finalized(SIGNATURE)
    assert send.call_count == 1
    assert response.closed


@pytest.mark.parametrize("signature", ["", "1" * 63, "1" * 65, "0" * 88])
def test_invalid_signature_never_queried(script: Script, signature: str) -> None:
    with pytest.raises(ValueError, match="^invalid_signature$"):
        fetch_finalized(signature)
    assert not script.calls


@pytest.mark.parametrize("slot", [True, -1, 2**64])
def test_invalid_expected_slot_never_queried(script: Script, slot: int) -> None:
    with pytest.raises(ValueError, match="^invalid_slot$"):
        fetch_finalized(SIGNATURE, expected_slot=slot)
    assert not script.calls


@pytest.mark.parametrize(
    "name, value",
    [
        ("SOLANA_RPC_URLS", ""),
        ("SOLANA_RPC_URLS", "http://example.org"),
        ("SOLANA_RPC_URLS", FIRST + ":99999"),
        ("SOLANA_RPC_URLS", FIRST + "#reference"),
        ("SOLANA_RPC_URLS", "https://user@example.org"),
        ("SOLANA_RPC_TIMEOUT_SECONDS", "nan"),
        ("SOLANA_RPC_TIMEOUT_SECONDS", "0"),
        ("SOLANA_RPC_ATTEMPTS", "0"),
        ("SOLANA_RPC_ATTEMPTS", "9"),
    ],
)
def test_invalid_configuration_never_queried(
    script: Script, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="^rpc_unavailable$"):
        fetch_finalized(SIGNATURE)
    assert not script.calls
