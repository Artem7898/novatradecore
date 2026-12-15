"""Run in fresh processes so that simulated orders cannot enter the caller's database."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*args, code=0):
    result = subprocess.run(
        [sys.executable, "-m", "scripts.paper_session", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=45,
        env={**os.environ, "TEST_DATABASE_ENGINE": "postgresql", "DATABASE_HOST": "not-used.invalid"},
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    return result.stdout if code == 0 else result.stderr


def test_sandbox_deterministic_and_verified(tmp_path):
    out = tmp_path / "run.json"
    digest = run("--output", str(out)).strip()
    a = json.loads(out.read_text())
    assert a["head"] == digest and a["mode"] == "paper" and a["comparison"] == "not_requested"
    assert json.loads(run()) == a
    assert len(a["events"]) == 17
    assert [r["quantity"] for r in a["statement"][-2:]] == ["1", "9852.0505"]
    assert a["steps"][2]["result"] == {"uncertain": "lost_ack"}
    assert a["surveillance"]["summary"]["benchmarked"] == 3
    assert json.loads(run("--replay", str(out), "--head", digest))["orders"] == 4
    assert "untrusted_head" in run("--replay", str(out), "--head", "0" * 64, code=2)
    a["statement"][-1]["quantity"] = "0"
    out.write_text(json.dumps(a))
    assert "statement_mismatch" in run("--replay", str(out), "--head", digest, code=2)


def test_user_program_and_breaks(tmp_path):
    scene = tmp_path / "scenario.json"
    venue = tmp_path / "venue.json"
    scene.write_text(
        json.dumps(
            [["create", "client-1", "BUY", "1", "150"], ["submit", "client-1"], ["fill", "client-1", "f", "1", "150"]]
        )
    )
    report = json.loads(run("--scenario", str(scene)))
    records = report["statement"]
    assert records[0]["status"] == "FILLED"
    records[-1]["quantity"] = "9999"
    venue.write_text(json.dumps(records))
    mismatch = json.loads(run("--scenario", str(scene), "--venue", str(venue)))
    assert mismatch["comparison"] == "provided_snapshot"
    assert len(mismatch["breaks"]) == 1 and mismatch["breaks"][0]["state"] == "open"
    scene.write_text('[["create","client-1","BUY","0.123","150"]]')
    assert "step 1" in run("--scenario", str(scene), code=2)
