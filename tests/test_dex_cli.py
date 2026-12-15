"""Exercise offline replay, file integrity and strict API exit statuses."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from trades.reconcile_dex import MAX_LOGS, main

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "uniswap_v2"
CLEAN = FIXTURES / "clean.json"
ANOMALIES = FIXTURES / "anomalies.json"
MANIFEST = FIXTURES / "manifest.json"


def test_repeated_offline_cli_is_byte_stable_without_site_packages(capsys: pytest.CaptureFixture[str]) -> None:
    args = [str(CLEAN), "--manifest", str(MANIFEST)]
    assert main(args) == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["ok"] is True and report["api_compatible"] is False
    assert main([*args, "--require-api"]) == 3
    assert capsys.readouterr().out == output

    # Execute the real module entry point in a clean interpreter. No project dependencies,
    # Django initialization, database connections or network connections are needed.
    guarded_run = """
import runpy, sys
def deny_io(event, args):
    if event.startswith(("socket.", "sqlite3.", "subprocess.")):
        raise AssertionError(event)
    if event == "import" and args[0].split(".", 1)[0] in {"django", "psycopg", "redis"}:
        raise AssertionError(args[0])
sys.addaudithook(deny_io)
runpy.run_module("trades.reconcile_dex", run_name="__main__")
"""
    run = subprocess.run(
        [sys.executable, "-B", "-S", "-c", guarded_run, *args],
        cwd=ROOT,
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert run.stderr == b""
    assert run.stdout == output.encode()


def test_exit_codes_and_unverified_provenance(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(ANOMALIES), "--manifest", str(MANIFEST), "--require-api"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    logs = json.loads(CLEAN.read_bytes())
    path = tmp_path / "input.json"
    path.write_text(json.dumps(logs[:2]), encoding="utf-8")
    assert main([str(path), "--require-api"]) == 0
    verified_money = json.loads(capsys.readouterr().out)
    assert verified_money["api_compatible"] is True
    assert verified_money["source_kind"] == "unverified"
    assert verified_money["chain_verified"] is False
    path.write_text("[null]", encoding="utf-8")
    assert main([str(path)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def assert_input_error(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err
    assert "private-detail" not in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    "contents",
    [
        b"",
        b"[]",
        b"{}",
        b"private-detail",
        b"[\xff]",
        b"[NaN]",
        b"[Infinity]",
        b"[1e999]",
        b'[{"chainId":2,"chainId":1}]',
        b"[" + b"0," * MAX_LOGS + b"0]",
    ],
)
def test_bad_input_is_not_a_clean_replay(tmp_path: Path, capsys: pytest.CaptureFixture[str], contents: bytes) -> None:
    path = tmp_path / "private-detail.json"
    path.write_bytes(contents)
    assert_input_error([str(path)], capsys)


def test_files_must_exist_and_be_bounded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "private-detail.json"
    assert_input_error([str(path)], capsys)
    monkeypatch.setattr("trades.reconcile_dex.MAX_BYTES", CLEAN.stat().st_size)
    path.write_bytes(CLEAN.read_bytes() + b" ")
    assert_input_error([str(path)], capsys)
    assert_input_error([str(CLEAN), "--manifest", str(path)], capsys)


@pytest.mark.parametrize(
    "change",
    [
        {"source_kind": "public"},
        {"chain_id": True},
        {"chain_verified": 0},
        {"schema_version": 2},
        {"pool": "private-detail"},
        {"token1": {"decimals": 6}},
        {"files": {}},
        {"files": {"clean.json": {"sha256": "0" * 64}}},
    ],
)
def test_manifest_contract_is_strict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: dict[str, object]
) -> None:
    path = tmp_path / "manifest.json"
    manifest = json.loads(MANIFEST.read_bytes())
    path.write_text(json.dumps(manifest | change), encoding="utf-8")
    assert_input_error([str(CLEAN), "--manifest", str(path)], capsys)


def test_manifest_covers_exact_bytes_and_filename(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    changed = tmp_path / CLEAN.name
    changed.write_bytes(CLEAN.read_bytes() + b" ")
    renamed = tmp_path / "other.json"
    renamed.write_bytes(CLEAN.read_bytes())
    for path in (changed, renamed):
        assert_input_error([str(path), "--manifest", str(MANIFEST)], capsys)


@pytest.mark.parametrize("digest", [None, "0" * 64])
def test_manifest_must_pin_expected_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], digest: str | None
) -> None:
    path = tmp_path / "manifest.json"
    manifest = json.loads(MANIFEST.read_bytes())
    manifest["files"]["clean.json"]["report_sha256"] = digest
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert_input_error([str(CLEAN), "--manifest", str(path)], capsys)
