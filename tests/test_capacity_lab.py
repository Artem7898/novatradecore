"""Capacity harness checks with no processes, network, real DB or Docker daemon."""

import json
from contextlib import ExitStack
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scripts import capacity_lab as lab


def report(
    rate: int = 300, seconds: int = 30, *, errors: int = 0, tail: float = 0, p95: int = 80, p99: int = 160
) -> lab.Report:
    total = rate * seconds
    success = total - errors
    elapsed = seconds + tail
    return dict(
        run="fa0e1723-05ea-413d-a77c-e30b8ca7828b",
        started="2026-01-01T00:00:00Z",
        rate=rate,
        seconds=seconds,
        replicas=3,
        total=total,
        dispatched=total,
        elapsed=elapsed,
        success=success,
        successful_rps=success / elapsed,
        inside_window=success - int(tail > 0),
        error_rate=errors / total,
        max_in_flight=15,
        dispatch_p99_ms=2,
        p50=15,
        p95=p95,
        p99=p99,
        codes={"201": success, "503": errors},
        unavailable={"unknown": errors} if errors else {},
        passed=success / elapsed >= 300 and errors / total < 0.01 and p95 < 250 and p99 < 500,
    )


def test_profiles_and_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    args = ["--output", "new.json"]
    for name in ("NOVA_INGEST_WORKERS", "NOVA_REDIS_COUNTER"):
        monkeypatch.delenv(name, raising=False)
    path, plan = lab.parse(args)
    assert path == Path("new.json") and plan == lab.Plan()
    assert plan.stages() == [("warmup", 30, 2), ("normal", 100, 12), ("peak", 300, 30), ("recovery", 30, 5)]
    monkeypatch.setenv("NOVA_INGEST_WORKERS", "16")
    monkeypatch.setenv("NOVA_REDIS_COUNTER", "false")
    assert lab.parse(args)[1] == lab.Plan(workers=16, redis_counter=False)
    assert lab.parse([*args, "--workers", "1", "--redis-counter"])[1] == lab.Plan(workers=1)
    baseline = lab.parse([*args, "--baseline", "--extended"])[1]
    assert baseline == lab.Plan(workers=0, redis_counter=False, extended=True)
    assert baseline.stages()[3:5] == [("repeat", 300, 60), ("headroom", 310, 30)]
    monkeypatch.setenv("NOVA_REDIS_COUNTER", "true")
    assert not lab.parse([*args, "--no-redis-counter"])[1].redis_counter


@pytest.mark.parametrize(
    "args",
    [
        ["--ports", "9399"],
        ["--ports", "9411"],
        ["--ports", "9400", "9400"],
        ["--workers", "-1"],
        ["--workers", "17"],
        ["--pool-max", "65"],
        ["--concurrency", "0"],
        ["--concurrency", "1"],
        ["--soak-minutes", "-1"],
        ["--soak-minutes", "61"],
        ["--ports", "9401", "--companion"],
        ["--burst-size", "0"],
        ["--burst-size", "257"],
    ],
)
def test_bounds_before_launch(args: list[str]) -> None:
    with pytest.raises(lab.LabError):
        lab.parse(["--output", "out.json", *args])


def test_soak_runs_after_peak_on_the_same_stack_with_separate_checks() -> None:
    plan = lab.parse(["--output", "soak.json", "--extended", "--soak-minutes", "2"])[1]
    assert plan.stages()[-4:] == [
        ("headroom", 310, 30),
        ("soak_01", 100, 60),
        ("soak_02", 100, 60),
        ("recovery", 30, 5),
    ]
    assert lab.Plan(soak_minutes=60).stages()[-2] == ("soak_60", 100, 60)
    out = StringIO()
    runs = {
        name: dict(lab.validate_report(report(rate, seconds), rate, seconds, 3), consistent=True)
        for name, rate, seconds in plan.stages()
    }
    assert lab.snapshot(out, plan, {}, runs, True)
    results = json.loads(out.getvalue())
    assert results["conditions"]["soak_minutes"] == 2
    assert results["schema"] == lab.MIGRATIONS[-1]
    assert results["peak_summary"]["total"] == 36300
    runs["soak_01"]["p99"] = 500
    assert not lab.snapshot(out, plan, {}, runs, True)
    assert json.loads(out.getvalue())["failed_stages"] == ["soak_01"]
    del runs["soak_01"]
    assert not lab.snapshot(out, plan, {}, runs, True)


def test_generated_settings_exclude_external_endpoints_and_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in (
        "REDIS_URL",
        "DATABASE_PASSWORD",
        "DATABASE_NAME",
        "DATABASE_HOST",
        "SECRET_KEY",
        "INGEST_API_TOKENS",
        "PGHOSTADDR",
        "NOVA_ACCESS_POLICY",
    ):
        monkeypatch.setenv(k, "external-value")
    app, release = lab.environments(lab.Plan(), "db", "15432", "redis://127.0.0.1:15151/0")
    assert "external-value" not in [*app.values(), *release.values()]
    assert app["DATABASE_HOST"] == "127.0.0.1" and app["ALLOWED_HOSTS"] == "127.0.0.1"
    assert app["PYTHON_DOTENV_DISABLED"] == "1" and app["NOVA_PG_INSERT"] == "true"
    assert app["NOVA_INGEST_WORKERS"] == "4" and app["NOVA_REDIS_COUNTER"] == "true"
    assert app["DATABASE_USER"] != release["DATABASE_USER"]
    assert app["DATABASE_PASSWORD"] != release["DATABASE_PASSWORD"]
    assert app["DATABASE_POOL_ENABLED"] == "true" and release["DATABASE_POOL_ENABLED"] == "false"
    assert app["NOVA_OUTBOX_ENABLED"] == app["NOVA_ACCESS_AUDIT"] == "false"


def test_container_owned_label_and_binding() -> None:
    cid = "b" * 64
    with patch.object(lab, "docker", side_effect=[cid, "0.0.0.0:1234", "mine", ""]) as docker:
        with pytest.raises(lab.LabError, match="loopback"), ExitStack() as stack:
            lab.start_container(stack, "mine", "redis", 6379, "test")
        launch = docker.call_args_list[0].args
        assert "--pull=never" in launch and "--rm" in launch and "127.0.0.1::6379" in launch
        assert any("@sha256:" in token for token in launch)
        assert docker.call_args_list[-1].args == ("stop", cid)
    with patch.object(lab, "docker", return_value="somebody-else") as docker:
        with pytest.raises(lab.LabError, match="unrelated"):
            lab.stop_container(cid, "mine")
        assert docker.call_count == 1


def test_slo_never_rounds_up_even_if_last_response_only_just_missed() -> None:
    measured = lab.validate_report(report(tail=0.00001), 300, 30, 3)
    assert measured["tail_ms"] == pytest.approx(0.01) and measured["late_successes"] == 1
    assert 299.999 < measured["successful_rps"] < 300 and measured["inside_window_rps"] == 8999 / 30
    assert measured["tail_only_shortfall"] and not measured["passed"]
    assert not lab.validate_report(report(errors=1, tail=0.00001), 300, 30, 3)["tail_only_shortfall"]
    for example in (report(310, p95=250), report(310, p99=500), report(310, errors=93)):
        result = lab.validate_report(example, 310, 30, 3)
        assert not result["passed"] and not result["tail_only_shortfall"]
    assert lab.validate_report(report(310, errors=92), 310, 30, 3)["passed"]


@pytest.mark.parametrize(
    "key,value", [("run", "%"), ("dispatched", 1), ("passed", False), ("successful_rps", 301), ("codes", {"201": 1})]
)
def test_reject_bad_accounting(key: str, value: object) -> None:
    with pytest.raises((lab.LabError, ValueError)):
        lab.validate_report({**report(), key: value}, 300, 30, 3)


@pytest.mark.parametrize(
    "counts",
    [{}, {"storage": 1}, {"leaked-message": 2}, {"uvicorn": -1, "admission": 3}, {"ingest_queue": True, "unknown": 1}],
)
def test_reject_invalid_503_counts(counts: dict[str, int]) -> None:
    with pytest.raises(lab.LabError, match="503 source"):
        lab.validate_report({**report(errors=2), "unavailable": counts}, 300, 30, 3)


def test_503_diagnostics_preserve_failures_and_status_totals() -> None:
    counts = {"uvicorn": 2, "ingest_queue": 1, "admission": 1, "storage": 1, "outbox": 1, "audit": 1, "unknown": 1}
    measured = lab.validate_report({**report(errors=8), "unavailable": counts}, 300, 30, 3)
    assert measured["unavailable"] == counts
    assert measured["codes"]["503"] == 8 and measured["success"] == 8992
    assert not measured["passed"]


def test_companion_failures_are_visible_and_cannot_hide_or_add_to_peak_successes() -> None:
    _, plan = lab.parse(["--output", "out.json", "--companion", "--burst-size", "192"])
    assert plan.companion and plan.burst_size == 192
    out = StringIO()

    def measured(app: dict[str, str], config: lab.Plan, rate: int, seconds: int) -> lab.Report:
        other = config.ports == lab.COMPANION_PORTS
        assert other == (app["name"] == "companion")
        if other:
            assert rate <= 100 and config.burst_size == 1
        sample = report(rate, seconds, errors=int(other and seconds == 30))
        return dict(lab.validate_report(sample, rate, seconds, 3), consistent=True)

    stacks = [({"name": name}, {}, lambda: True) for name in ("main", "companion")]
    with patch.object(lab, "launch", side_effect=stacks), patch.object(lab, "measure", side_effect=measured):
        assert not lab.run(plan, out)
    result = json.loads(out.getvalue())
    assert result["failed_stages"] == ["peak.companion"]
    assert result["peak_summary"]["success"] == 9000
    assert result["runs"]["peak"]["companion"]["codes"]["503"] == 1


def test_burst_profile_verifies_generator_schedule_before_row_checks() -> None:
    app = {"PATH": "/bin", "INGEST_API_TOKENS": "test-client"}
    with patch.object(lab, "call", return_value=json.dumps(report())) as call:
        with pytest.raises(lab.LabError, match="arrival pattern"):
            lab.measure(app, lab.Plan(burst_size=192), 300, 30)
    assert call.call_args.kwargs["env"]["NOVA_LAB_BURST"] == "192"


def test_client_data_and_database_counts() -> None:
    app = {"PATH": "/bin", "INGEST_API_TOKENS": "test-client", "DATABASE_PASSWORD": "not-for-node"}
    with (
        patch.object(lab, "call", return_value=json.dumps({**report(), "unknown": "sensitive"})) as call,
        patch.object(lab, "connect") as db,
    ):
        execute = db.return_value.__enter__.return_value.execute
        execute.return_value.fetchone.return_value = (9000, 8999)
        measured = lab.measure(app, lab.Plan(), 300, 30)
        assert "unknown" not in measured and not measured["consistent"]
        assert measured["rows"] == {"trade": 9000, "decision": 8999}
        assert call.call_args.args[0] == ["node", "scripts/capacity.mjs", "300", "30", "9406", "9407", "9408"]
        assert set(call.call_args.kwargs["env"]) == {"PATH", "INGEST_API_TOKENS", "NOVA_LOAD_LAB"}
        assert "trades_riskdecision" in execute.call_args.args[0]
        assert execute.call_args.args[1] == (measured["run"] + "-%",)


def test_complete_report_does_not_mask_failed_peak_or_copy_secrets() -> None:
    out = StringIO()

    def fake_measure(app: dict[str, str], plan: lab.Plan, rate: int, seconds: int) -> lab.Report:
        result = lab.validate_report(
            report(rate, seconds, tail=0.01 if rate == 300 and seconds == 30 else 0), rate, seconds, 3
        )
        return dict(result, consistent=True)

    with (
        patch.object(lab.socket, "socket") as sock,
        patch.object(lab, "provision", return_value=({"DATABASE_PASSWORD": "fake-credential"}, {"pg": "16"})),
        patch.object(lab, "start_workers", return_value=lambda: True),
        patch.object(lab, "measure", side_effect=fake_measure),
    ):
        assert not lab.run(lab.Plan(extended=True), out)
        assert sock.call_count == 3
    result = json.loads(out.getvalue())
    assert "fake-credential" not in out.getvalue() and result["complete"] and not result["passed"]
    assert result["peak_summary"]["passed_series"] == ["repeat", "headroom"]
    assert result["peak_summary"]["successful_rps"] == pytest.approx(36300 / 120.01)


def test_inconsistent_run_leaves_partial_report_and_tears_down() -> None:
    out = StringIO()
    cleanup = MagicMock()

    def setup(stack: ExitStack, plan: lab.Plan) -> tuple[dict[str, str], dict[str, str]]:
        stack.callback(cleanup)
        return {}, {}

    first = {**report(30, 2), "consistent": False}
    with (
        patch.object(lab.socket, "socket"),
        patch.object(lab, "provision", side_effect=setup),
        patch.object(lab, "start_workers", return_value=lambda: True),
        patch.object(lab, "measure", return_value=first) as measure,
    ):
        with pytest.raises(lab.LabError, match="RiskDecision"):
            lab.run(lab.Plan(), out)
        assert measure.call_count == 1
    cleanup.assert_called_once()
    result = json.loads(out.getvalue())
    assert not result["complete"] and not result["passed"] and list(result["runs"]) == ["warmup"]


def test_no_overwrite_and_no_credential_diagnostics(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "result.json"
    path.write_text("keep")
    with patch.object(lab, "run", side_effect=OSError("private-credential")) as run:
        assert lab.main(["--output", str(path)]) == 1
        assert path.read_text() == "keep" and not run.called
        assert lab.main(["--output", str(tmp_path / "new.json")]) == 1
    assert "private-credential" not in capsys.readouterr().err


@pytest.mark.parametrize("wrong_schema", [False, True])
def test_provision_uses_stdin_and_separate_credentials(wrong_schema: bool) -> None:
    name = "nt_capacity_" + "0" * 16
    with (
        patch.object(
            lab.secrets, "token_hex", side_effect=["0" * 16, "r" * 64, "s" * 80, "a" * 64, "b" * 64, "c" * 64]
        ),
        patch.object(lab, "start_container", side_effect=[("pg", "12501"), ("redis", "12502")]),
        patch.object(lab, "docker", side_effect=["", "ready", "", "", "Redis server v=7.4.11"]) as docker,
        patch.object(lab, "call", side_effect=["", "v24.22.3", "5.2.20"]) as command,
        patch.object(lab, "connect") as connection,
        ExitStack() as stack,
    ):
        conn = connection.return_value.__enter__.return_value
        migrations = ["0001_other", *lab.MIGRATIONS[1:]] if wrong_schema else lab.MIGRATIONS
        conn.execute.return_value.fetchone.side_effect = [(name, migrations), (0,)]
        conn.info.server_version = 160015
        if wrong_schema:
            with pytest.raises(lab.LabError, match="Unexpected database or schema"):
                lab.provision(stack, lab.Plan())
            return
        app, versions = lab.provision(stack, lab.Plan())
    assert versions["pg"] == "16.15"
    assert app["DATABASE_USER"] == name + "_app" and app["DATABASE_PASSWORD"] == "b" * 64
    migration = command.call_args_list[0]
    assert migration.kwargs["env"]["DATABASE_USER"] == name + "_release"
    assert migration.kwargs["env"]["DATABASE_PASSWORD"] == "c" * 64
    assert "r" * 64 in docker.call_args_list[0].kwargs["stdin"]
    assert "b" * 64 in docker.call_args_list[3].kwargs["stdin"]
    for invocation in [*command.call_args_list, *docker.call_args_list]:
        for marker in ("a", "b", "c", "r", "s"):
            assert marker * 64 not in str(invocation.args)
            assert marker * 64 not in str(versions)


def test_asgi_inherits_owned_descriptor_and_stops_on_exception() -> None:
    sock = MagicMock()
    sock.fileno.return_value = 41
    with patch.object(lab.subprocess, "Popen") as popen, patch.object(lab, "HTTPConnection") as http:
        worker = popen.return_value
        worker.poll.return_value = None
        http.return_value.getresponse.return_value.status = 200
        with pytest.raises(RuntimeError, match="later failure"), ExitStack() as stack:
            ready = lab.start_workers(stack, [sock], {}, lab.Plan(ports=(9407,)))
            assert ready()
            raise RuntimeError("later failure")
        assert popen.call_args.kwargs["pass_fds"] == (41,)
        assert "config.asgi:application" in popen.call_args.args[0][2]
        http.assert_called_with("127.0.0.1", 9407, timeout=2)
        worker.terminate.assert_called_once()
        worker.wait.assert_called_once()


def test_docker_transport_is_pinned_to_local_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_HOST", "tcp://elsewhere.invalid")
    with patch.object(lab, "call", return_value="ok") as call:
        assert lab.docker("version") == "ok"
        assert call.call_args.args[0] == ["docker", "--host=unix:///var/run/docker.sock", "version"]
        assert set(call.call_args.kwargs["env"]) == {"PATH"}


def test_minimum_concurrency_allows_readiness() -> None:
    assert lab.parse(["--output", "new.json", "--concurrency", "2"])[1].concurrency == 2


@pytest.mark.parametrize(
    "stage,errors,p95,p99",
    [
        ("warmup", 1, 40, 90),
        ("normal", 1, 40, 90),
        ("normal", 0, 250, 350),
        ("normal", 0, 120, 500),
        ("headroom", 1, 40, 90),
        ("recovery", 150, 40, 90),
        ("recovery", 0, 250, 350),
        ("recovery", 0, 120, 500),
    ],
)
def test_whole_run_requires_error_free_stages_and_recovery_latency(stage: str, errors: int, p95: int, p99: int) -> None:
    plan = lab.Plan(extended=True)
    runs: dict[str, lab.Report] = {}
    for name, rate, seconds in plan.stages():
        raw = report(rate, seconds, errors=errors, p95=p95, p99=p99) if name == stage else report(rate, seconds)
        if not raw["success"]:
            raw.update(p50=None, p95=None, p99=None)
        runs[name] = dict(lab.validate_report(raw, rate, seconds, len(plan.ports)), consistent=True)
    out = StringIO()
    assert not lab.snapshot(out, plan, {}, runs, True)
    aggregate = json.loads(out.getvalue())
    assert aggregate["failed_stages"] == [stage]
    assert aggregate["peak_summary"]["passed_series"] == ["peak", "repeat", "headroom"]
    assert aggregate["runs"]["peak"]["passed"]


def test_complete_error_free_profile_can_pass_with_slow_warmup() -> None:
    plan = lab.Plan()
    runs: dict[str, lab.Report] = {}
    for name, rate, seconds in plan.stages():
        raw = report(rate, seconds, p95=300, p99=600) if name == "warmup" else report(rate, seconds, p95=249, p99=499)
        runs[name] = dict(lab.validate_report(raw, rate, seconds, len(plan.ports)), consistent=True)
    out = StringIO()
    assert lab.snapshot(out, plan, {}, runs, True)
    assert not json.loads(out.getvalue())["failed_stages"]
    del runs["recovery"]
    assert not lab.snapshot(out, plan, {}, runs, True)
