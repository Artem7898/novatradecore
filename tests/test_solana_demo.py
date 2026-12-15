"""Dashboard reads local examples and permits bounded, explicit RPC rechecks."""

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import Client, override_settings

from trades import solana_demo, solana_verify, telemetry

_URL = "/dashboard/solana/"
_JSON = "application/json"
_CASE = {"name": "meteora_swap2"}
_FIXTURES = Path(__file__).parent / "fixtures" / "solana"


@pytest.fixture(autouse=True)
def _demo_settings() -> Iterator[None]:
    with override_settings(NOVA_DEMO_DASHBOARD=True, NOVA_DEMO_RPC=True):
        yield


def test_get_is_offline_even_with_live_mode_enabled(client: Client) -> None:
    with patch.object(solana_verify, "fetch_finalized") as fetch:
        response = client.get(_URL)
        fetch.assert_not_called()
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    items = response.json()["examples"]
    assert len(items) == 11
    assert {row["name"] for row in items} == {
        "orca_swap",
        "orca_swap_v2",
        "jupiter_route",
        "jupiter_route_v2",
        "jupiter_shared_accounts_route",
        "jupiter_shared_accounts_route_v2",
        "raydium_cpmm",
        "raydium_clmm",
        "raydium_clmm_v2",
        "meteora_dlmm_orca",
        "meteora_swap2",
    }
    for row in items:
        assert row["chain_verified"] is False and row["reason"] == "not_verified"
        assert row["signature"] and row["slot"] > 0 and row["block_time"] > 0
        assert row["swaps"] or row["routes"]
        assert "excluded" in row
    assert b"logMessages" not in response.content and b'"transaction"' not in response.content


def test_only_named_available_examples(client: Client, tmp_path: Path) -> None:
    with patch.object(solana_demo, "_DIRECTORY", tmp_path):
        assert client.get(_URL).json() == {"examples": []}
        assert client.post(_URL, _CASE, content_type=_JSON).status_code == 404
        record = (_FIXTURES / "orca_swap.json").read_bytes()
        (tmp_path / "other.json").write_bytes(record)
        (tmp_path / "orca_swap.json").write_bytes(record)
        (tmp_path / "raydium_cpmm.json").write_text("bad json")
        (tmp_path / "meteora_swap2.json").write_text("{}")
        assert [row["name"] for row in client.get(_URL).json()["examples"]] == ["orca_swap"]
        assert client.post(_URL, {"name": "other"}, content_type=_JSON).status_code == 404


def test_permissions_and_rpc_toggle(client: Client) -> None:
    with patch.object(solana_verify, "verify") as verify:
        with override_settings(NOVA_DEMO_DASHBOARD=False):
            assert client.get(_URL).status_code == 403
            assert client.post(_URL, _CASE, content_type=_JSON).status_code == 403
        with override_settings(NOVA_DEMO_RPC=False):
            assert client.get(_URL).status_code == 200
            assert client.post(_URL, _CASE, content_type=_JSON).status_code == 403
        assert client.put(_URL).status_code == 405
        assert client.post(_URL, _CASE).status_code == 415
        assert client.get(_URL, {"signature": "override"}).status_code == 400
        verify.assert_not_called()


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ("[]", 400),
        ("{}", 400),
        ("not JSON", 400),
        ('{"name": ["meteora_swap2"]}', 400),
        ('{"name":"meteora_swap2","name":"orca_swap"}', 400),
        ('{"name":"meteora_swap2","signature":"override"}', 400),
        ('{"name":"meteora_swap2","slot":123}', 400),
        ('{"name":"../solana/meteora_swap2"}', 404),
        ('{"name":"transactions"}', 404),
        ("x" * 1025, 413),
    ],
)
def test_invalid_requests_do_not_trigger_rpc(client: Client, payload: str, status: int) -> None:
    with patch.object(solana_verify, "verify") as verify:
        response = client.post(_URL, payload, content_type=_JSON)
        assert response.status_code == status
        assert "no-store" in response["Cache-Control"]
        verify.assert_not_called()


def test_csrf_and_pinned_rpc_report() -> None:
    client = Client(enforce_csrf_checks=True)
    tx = json.loads((_FIXTURES / "meteora_swap2.json").read_bytes())
    with (
        patch.object(solana_verify, "fetch_finalized", return_value=tx) as fetch,
        patch.object(telemetry, "observe_rpc") as observe,
        patch.object(telemetry, "set_lag") as lag,
    ):
        assert client.post(_URL, _CASE, content_type=_JSON).status_code == 403
        fetch.assert_not_called()
        assert client.get("/dashboard/").status_code == 200
        token = client.cookies["csrftoken"].value
        result = client.post(_URL, _CASE, content_type=_JSON, HTTP_X_CSRFTOKEN=token)
        fetch.assert_called_once_with(tx["transaction"]["signatures"][0], expected_slot=tx["slot"])
        observe.assert_called_once()
        assert observe.call_args.args[0] >= 0 and observe.call_args.args[1] is True
        lag.assert_not_called()
    assert result.status_code == 200 and "no-store" in result["Cache-Control"]
    report = result.json()
    assert report["name"] == _CASE["name"] and report["chain_verified"] is True
    assert report["commitment"] == "finalized" and report["slot"] == tx["slot"]
    assert b"logMessages" not in result.content and b'"transaction"' not in result.content
    refreshed = next(row for row in client.get(_URL).json()["examples"] if row["name"] == _CASE["name"])
    assert refreshed["chain_verified"] is False


def test_six_checks_shared_between_cases_and_clients(client: Client) -> None:
    with (
        patch.object(solana_verify, "fetch_finalized", side_effect=ValueError("rpc_unavailable")) as fetch,
        patch.object(telemetry, "observe_rpc") as observed,
    ):
        for _ in range(6):
            result = client.post(_URL, _CASE, content_type=_JSON)
            assert result.status_code == 200 and result.json()["reason"] == "rpc_unavailable"
            assert result.json()["chain_verified"] is False
        block = Client().post(_URL, {"name": "orca_swap"}, content_type=_JSON)
        assert block.status_code == 429 and int(block["Retry-After"]) > 0
        assert fetch.call_count == observed.call_count == 6
        assert observed.call_args.args[1] is False
        assert client.get(_URL).status_code == 200


def test_cache_error_is_generic_and_blocks_rpc(client: Client) -> None:
    with (
        patch.object(cache, "add", side_effect=OSError("backend detail")),
        patch.object(solana_verify, "verify") as verify,
    ):
        result = client.post(_URL, _CASE, content_type=_JSON)
        assert result.status_code == 503 and result.json() == {"error": "cache_unavailable"}
        verify.assert_not_called()
