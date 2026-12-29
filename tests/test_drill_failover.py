"""Exercise fencing and cleanup decisions without connecting to Docker or a database."""

from threading import Event
from unittest.mock import MagicMock, Mock, call, patch

import pytest

from scripts import drill_failover as drill


@pytest.mark.parametrize(
    "status,final_state,digest,message",
    [
        ((False, True), "exited", "ok", "replayed"),
        ((True, False), "exited", "ok", "replayed"),
        ((True, None), "exited", "ok", "replayed"),
        ((True, True), "exited", "different", "digest mismatch"),
        ((True, True), "running", "ok", "fence lost"),
    ],
)
def test_no_promotion_without_fence_and_replay(
    status: tuple[bool, bool | None], final_state: str, digest: str, message: str
) -> None:
    pair = MagicMock(spec=drill.Pair)
    pair.state.side_effect = ["running", "exited", "running", final_state]
    replica = pair.connect.return_value.__enter__.return_value
    replica.execute.return_value.fetchone.return_value = status
    armed = Event()
    with patch.object(drill, "snapshot", return_value={"sha256": digest}), pytest.raises(RuntimeError, match=message):
        drill.detect_and_promote(pair, "p", "s", "0/10", {"sha256": "ok"}, armed)
    assert armed.is_set()
    assert replica.execute.call_count == 1
    assert replica.execute.call_args.args[1] == ("0/10",)


def test_watchdog_waits_for_exit_and_checks_fence_again_before_promotion() -> None:
    pair = MagicMock(spec=drill.Pair)
    pair.state.side_effect = ["running", "running", "exited", "running", "exited"]
    replica = pair.connect.return_value.__enter__.return_value
    replica.execute.return_value.fetchone.side_effect = [(True, True), (True,), (False, "off")]
    with patch.object(drill, "snapshot", return_value={"rows": 128}), patch.object(drill.time, "sleep") as sleep:
        fenced, writable = drill.detect_and_promote(pair, "p", "s", "0/10", {"rows": 128}, Event())
    sleep.assert_called_once_with(0.1)
    assert pair.state.call_args_list == [call("p"), call("p"), call("p"), call("s"), call("p")]
    assert replica.execute.call_args_list[1] == call("SELECT pg_promote(true, 15)")
    assert fenced <= writable


@pytest.mark.parametrize(
    "identity,restart,status",
    [
        ("other", "no", "exited false"),
        ("p", "always", "exited false"),
        ("p", "no", "paused true"),
        ("p", "no", "exited true"),
    ],
)
def test_ambiguous_container_state_blocks_fencing(identity: str, restart: str, status: str) -> None:
    pair = drill.Pair()
    pair.ids.append("p")
    with patch.object(drill, "docker", return_value=f"{identity} {pair.name} {restart} {status}") as docker:
        with pytest.raises(RuntimeError):
            pair.crash("p")
    assert docker.call_count == 1 and docker.call_args.args[:2] == ("container", "inspect")


def test_cleanup_skips_foreign_container_and_keeps_its_network() -> None:
    pair = drill.Pair()
    pair.ids = ["s", "p"]
    pair.network = "network-id"
    docker = Mock(side_effect=["p other no exited false", f"s {pair.name} no running true", "s"])
    with patch.object(drill, "docker", docker), pytest.raises(ExceptionGroup, match="cleanup incomplete"):
        pair.cleanup()
    assert pair.ids == ["p"] and pair.network == "network-id"
    assert docker.call_args_list[-1] == call("container", "rm", "--force", "--volumes", "s")
    assert len(docker.call_args_list) == 3


def test_cleanup_checks_network_identity_even_if_startup_failed() -> None:
    pair = drill.Pair()
    pair.network = "network-id"
    with patch.object(drill, "docker", return_value="network-id foreign") as docker:
        with pytest.raises(RuntimeError, match="network mismatch"):
            pair.cleanup()
        assert docker.call_count == 1 and docker.call_args.args[:2] == ("network", "inspect")
        docker.return_value = f"network-id {pair.name}"
        pair.cleanup()
        docker.assert_called_with("network", "rm", "network-id")
        assert pair.network is None
