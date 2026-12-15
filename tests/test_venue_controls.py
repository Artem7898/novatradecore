"""No network. Public Ed25519 vectors cover both signing adapters and two actions."""

import base64
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import cast

import pytest

from trades.controls.custody import (
    CustodyError,
    KeyBinding,
    MemoryNonces,
    SigningGate,
    Simulation,
    ThresholdMpc,
    VaultTransit,
)
from trades.controls.venue import (
    Action,
    PaperVenue,
    VenueAdapter,
    VenueError,
    VenueLimits,
    VenueOrder,
    VenueThrottle,
    resolve_uncertain,
)

ORDER = VenueOrder("trade-1", "SOL/USDC", "BUY", Decimal("2"), Decimal("150"))
OTHER = replace(ORDER, client_order_id="trade-2")


def _conformance(venue: VenueAdapter) -> None:
    assert venue.lookup("trade-1") is None
    ack = venue.submit(ORDER)
    assert ack.client_order_id == "trade-1" and ack.status == "ACKED" and not ack.replay
    assert venue.lookup("trade-1") == ack
    assert venue.submit(replace(ORDER, price=Decimal("150.00"))) == replace(ack, replay=True)
    with pytest.raises(VenueError, match="id_conflict"):
        venue.submit(replace(ORDER, side="SELL"))
    canceled = venue.cancel("trade-1")
    assert canceled == replace(ack, status="CANCELED")
    assert venue.cancel("trade-1") == replace(canceled, replay=True)
    assert venue.submit(ORDER) == replace(canceled, replay=True)
    assert venue.submit(OTHER).venue_order_id != ack.venue_order_id
    with pytest.raises(VenueError, match="unknown_order"):
        venue.cancel("missing")


def test_paper_conformance() -> None:
    _conformance(PaperVenue())


def test_concurrent_submission_has_one_ack() -> None:
    venue = PaperVenue()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(venue.submit, [ORDER] * 32))
    assert len({ack.venue_order_id for ack in results}) == 1
    assert sum(not ack.replay for ack in results) == 1


@pytest.mark.parametrize("amount", ["-1", "0", "NaN", "sNaN", "Infinity", "1e-19", "1e20"])
def test_exact_positive_decimals(amount: str) -> None:
    with pytest.raises(VenueError, match="invalid_order"):
        replace(ORDER, quantity=Decimal(amount))


def test_no_unknown_outcome_retries() -> None:
    venue = PaperVenue()
    venue.inject_fault("submit", "before_send")
    venue.inject_fault("submit", "reject")
    for code in ("before_send", "rejected"):
        with pytest.raises(VenueError, match=code) as caught:
            venue.submit(ORDER)
        assert not caught.value.uncertain and venue.lookup("trade-1") is None
    with pytest.raises(VenueError, match="unresolved") as caught:
        resolve_uncertain(venue, "trade-1", "submit")
    assert caught.value.uncertain
    venue.inject_fault("submit", "lost_ack")
    with pytest.raises(VenueError, match="lost_ack") as caught:
        venue.submit(ORDER)
    assert caught.value.uncertain
    resolved = resolve_uncertain(venue, "trade-1", "submit")
    assert resolved.status == "ACKED" and resolved.replay
    with pytest.raises(VenueError, match="unresolved"):
        resolve_uncertain(venue, "trade-1", "cancel")
    venue.inject_fault("cancel", "lost_ack")
    with pytest.raises(VenueError, match="lost_ack"):
        venue.cancel("trade-1")
    assert resolve_uncertain(venue, "trade-1", "cancel") == replace(resolved, status="CANCELED")
    assert venue.submit(OTHER).venue_order_id == "paper-2"


def test_disconnect_respects_state_and_bans() -> None:
    now = 0
    venue = PaperVenue(throttle=VenueThrottle(now_ms=lambda: now))
    venue.submit(ORDER)
    second = venue.submit(OTHER)
    venue.set_degraded(True)
    with pytest.raises(VenueError, match="degraded"):
        venue.submit(ORDER)
    assert venue.cancel("trade-1").status == "CANCELED"
    venue.ban_for(1000)
    venue.ban_for(10)
    assert venue.disconnect() == (replace(second, status="CANCELED"),)
    assert venue.disconnect() == ()
    with pytest.raises(VenueError, match="disconnected"):
        venue.lookup("trade-1")
    venue.reconnect()
    with pytest.raises(VenueError, match="unresolved") as unknown:
        resolve_uncertain(venue, "trade-2", "cancel")
    assert unknown.value.retry_after_ms == 1000 and unknown.value.uncertain
    now = 1000
    assert venue.lookup("trade-2") == replace(second, status="CANCELED")
    with pytest.raises(VenueError, match="degraded"):
        venue.submit(ORDER)
    venue.set_degraded(False)
    assert venue.submit(ORDER).status == "CANCELED"


def test_disconnect_opt_out_retains_order() -> None:
    venue = PaperVenue(cancel_on_disconnect=False)
    ack = venue.submit(ORDER)
    assert venue.disconnect() == ()
    venue.reconnect()
    assert venue.lookup("trade-1") == ack


def test_shared_rolling_quota_and_cancel_capacity() -> None:
    now = 100
    throttle = VenueThrottle(VenueLimits(submits=1, window_ms=500), now_ms=lambda: now)
    first, second = PaperVenue(throttle=throttle), PaperVenue(throttle=throttle)
    first.submit(ORDER)
    now = 550
    with pytest.raises(VenueError, match="rate_limited") as limited:
        second.submit(OTHER)
    assert limited.value.retry_after_ms == 50
    first.cancel("trade-1")
    assert first.lookup("trade-1") is not None
    now = 600
    second.submit(OTHER)
    now = 599
    with pytest.raises(VenueError, match="invalid_clock"):
        first.submit(ORDER)


def test_invalid_options() -> None:
    with pytest.raises(VenueError, match="invalid_limits"):
        VenueLimits(submits=0)
    with pytest.raises(VenueError, match="invalid_configuration"):
        PaperVenue(name="")
    with pytest.raises(VenueError, match="invalid_ban"):
        PaperVenue().ban_for(-1)


# Signatures for the deterministic test envelope. No private key or live provider in the fixture.
PIN = bytes.fromhex("b85f11e5deb4a37e1febdb2b84782ebb7ee44fafe4ffc899124c1d2a284333e6")
VAULT = KeyBinding("vault", "paper", "accountA", "key-A", 2, PIN, frozenset({"submit", "cancel"}))
MPC = replace(VAULT, provider="mpc")
VAULT_SIG = (
    "ymudv28+2RhyIPN9l7HjxRn922it3PJloyfxBPzmUoVnUaQ4w5odYqh4Wcvpe3QXxKlMNkAi2sTAdCTN3O43DQ==",
    "4qe5EmQ0R6yCMisAGabIM9RUSzRZgm3MS14ixiHzVhnfYQwlkH001Vtx08tus5bacWKXOFYhnMDuK1ROg469CQ==",
)
MPC_SIG = (
    "Hk2dBV7sPYiSRGqrnuz2+wJjo2UcXh5px5qgxNgRbcW4BOk2WpuRGkXApCdVd8+8zI5syM56HM2HErvr34prAA==",
    "RchQBH3iE19a6I2Q+Wjs3fG/B3kqTnfLc/TKm6fEtW/5WxgoHDdCBFjRN87cRdLiapdU7h7iPEstRrSSt/sjCA==",
)


@dataclass
class FakeService:
    binding: KeyBinding = VAULT
    simulated: list[bytes] = field(default_factory=list[bytes])
    signed: list[bytes] = field(default_factory=list[bytes])
    voters: tuple[str, ...] = ("alice", "bob")
    fault: str = ""
    now: int = 1000

    def describe(self, key_id: str) -> KeyBinding:
        assert key_id == "key-A"
        return self.binding

    def simulate(self, payload: bytes) -> Simulation:
        self.simulated.append(payload)
        if self.fault == "offline":
            raise TimeoutError("provider details")
        if self.fault == "revoked":
            self.binding = replace(self.binding, permissions=frozenset({"submit", "withdraw"}))
        if self.fault == "rotated":
            self.binding = replace(self.binding, version=3)
        if self.fault == "slow":
            self.now = 6000
        digest = hashlib.sha256(payload).hexdigest()
        return Simulation(
            "other" if self.fault == "digest" else digest,
            self.fault != "denied",
            5999 if self.fault == "stale" else 6000,
        )

    def sign_data(self, *, name: str, key_version: int, input: str) -> str:
        assert name == "key-A" and key_version == 2
        self.signed.append(base64.b64decode(input, validate=True))
        if self.fault == "timeout":
            raise TimeoutError("provider details")
        if self.fault == "late":
            self.now = 6000
        prefix = "vault:v3:" if self.fault == "wrong_version" else "vault:v2:"
        return prefix + VAULT_SIG[len(self.signed) - 1]

    def sign_threshold(self, key_id: str, version: int, payload: bytes) -> tuple[bytes, tuple[str, ...]]:
        assert key_id == "key-A" and version == 2
        self.signed.append(payload)
        return base64.b64decode(MPC_SIG[len(self.signed) - 1]), self.voters


def _gate(service: FakeService) -> SigningGate:
    provider = (
        VaultTransit(service)
        if service.binding.provider == "vault"
        else ThresholdMpc(service, frozenset({"alice", "bob", "carol"}), 2)
    )
    return SigningGate(service.binding, provider, service, MemoryNonces(), now_ms=lambda: service.now)


@pytest.mark.parametrize("binding", [VAULT, MPC])
def test_signed_bytes_are_exact_simulated_bytes(binding: KeyBinding) -> None:
    service = FakeService(binding)
    gate = _gate(service)
    for nonce, action in enumerate(("submit", "cancel"), 1):
        result = gate.sign(ORDER, action)
        assert service.simulated[-1] == service.signed[-1] == result.payload
        assert result.nonce == nonce and result.expires_at_ms == 6000
        assert hashlib.sha256(result.payload).hexdigest() == result.payload_sha256
        data = json.loads(result.payload)
        assert data["action"] == action and data["permissions"] == ["cancel", "submit"]
        assert data["quantity"] == "2" and data["price"] == "150" and data["nonce"] == nonce
        assert data["account"] == "accountA" and data["venue"] == "paper"


@pytest.mark.parametrize("fault", ["digest", "denied", "stale", "offline", "slow", "revoked", "rotated"])
def test_failed_simulation_or_changed_policy_never_signs(fault: str) -> None:
    service = FakeService(fault=fault)
    with pytest.raises(CustodyError) as denied:
        _gate(service).sign(ORDER)
    assert not denied.value.uncertain and not service.signed
    assert "provider details" not in str(denied.value)


def test_operation_and_withdrawal_restrictions() -> None:
    with pytest.raises(CustodyError, match="unsafe_key_binding"):
        _gate(FakeService(replace(VAULT, permissions=frozenset({"submit", "withdraw"}))))
    service = FakeService(replace(VAULT, permissions=frozenset({"cancel"})))
    gate = _gate(service)
    for op in ("submit", "withdraw", "transfer"):
        with pytest.raises(CustodyError, match="operation_denied"):
            gate.sign(ORDER, cast(Action, op))
    assert not service.simulated and not service.signed


@pytest.mark.parametrize("fault", ["timeout", "late", "wrong_version"])
def test_signer_failure_never_retries(fault: str) -> None:
    service = FakeService(fault=fault)
    with pytest.raises(CustodyError) as unknown:
        _gate(service).sign(ORDER)
    assert len(service.signed) == 1 and unknown.value.uncertain
    assert "provider details" not in str(unknown.value)


def test_altered_payload_fails_pinned_signature_check() -> None:
    service = FakeService()
    with pytest.raises(CustodyError, match="invalid_signature"):
        _gate(service).sign(replace(ORDER, price=Decimal("150.01")))


@pytest.mark.parametrize("voters", [("alice",), ("alice", "alice"), ("alice", "outsider")])
def test_threshold_requires_distinct_allowed_voters(voters: tuple[str, ...]) -> None:
    with pytest.raises(CustodyError, match="unconfirmed_quorum"):
        _gate(FakeService(MPC, voters=voters)).sign(ORDER)


def test_denied_nonce_is_burned_and_replay_is_blocked() -> None:
    class StuckNonces:
        def reserve(self, venue: str, account: str) -> int:
            return 42

    service = FakeService(fault="denied")
    gate = SigningGate(VAULT, VaultTransit(service), service, StuckNonces(), now_ms=lambda: 1000)
    with pytest.raises(CustodyError, match="simulation_denied"):
        gate.sign(ORDER)
    service.fault = ""
    with pytest.raises(CustodyError, match="nonce_not_increasing"):
        gate.sign(ORDER)
    assert len(service.simulated) == 1 and not service.signed


def test_nonce_shared_by_account_across_callers() -> None:
    nonces = MemoryNonces()

    def reserve(_: int) -> int:
        return nonces.reserve("p", "a")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(reserve, range(50)))
    assert sorted(results) == list(range(1, 51))
    assert nonces.reserve("p", "b") == 1


def test_invalid_control_messages() -> None:
    venue = PaperVenue()
    with pytest.raises(VenueError, match="invalid_lookup"):
        resolve_uncertain(venue, "", "submit")
    with pytest.raises(VenueError, match="invalid_configuration"):
        venue.set_degraded(cast(bool, object()))
    with pytest.raises(VenueError, match="invalid_fault"):
        venue.inject_fault(cast(Action, "other"), "reject")


def test_invalid_key_route_clock_and_quorum() -> None:
    service = FakeService()
    with pytest.raises(CustodyError, match="invalid_quorum"):
        ThresholdMpc(service, frozenset({"a"}), 2)
    with pytest.raises(CustodyError, match="invalid_ttl"):
        SigningGate(VAULT, VaultTransit(service), service, MemoryNonces(), ttl_ms=0)
    with pytest.raises(CustodyError, match="invalid_clock"):
        SigningGate(VAULT, VaultTransit(service), service, MemoryNonces(), now_ms=lambda: -1).sign(ORDER)
    with pytest.raises(CustodyError, match="provider_mismatch"):
        SigningGate(
            VAULT, ThresholdMpc(service, frozenset({"a", "b"}), 2), service, MemoryNonces(), now_ms=lambda: 1000
        ).sign(ORDER)
    service.binding = MPC
    with pytest.raises(CustodyError, match="provider_mismatch"):
        SigningGate(MPC, VaultTransit(service), service, MemoryNonces(), now_ms=lambda: 1000).sign(ORDER)
    assert not service.signed


def test_incomplete_signature_rejected() -> None:
    class ShortReply(FakeService):
        def sign_data(self, *, name: str, key_version: int, input: str) -> str:
            return "vault:v2:AA=="

    with pytest.raises(CustodyError, match="invalid_signature"):
        _gate(ShortReply()).sign(ORDER)


def test_matches_original_body_after_lost_ack_and_cancel() -> None:
    venue = PaperVenue()
    assert not venue.matches(ORDER)
    venue.inject_fault("submit", "lost_ack")
    with pytest.raises(VenueError, match="lost_ack"):
        venue.submit(ORDER)
    assert venue.matches(ORDER)
    assert not venue.matches(OTHER)
    assert not venue.matches(replace(ORDER, symbol="BTC/USDC"))
    assert not venue.matches(replace(ORDER, side="SELL"))
    assert not venue.matches(replace(ORDER, quantity=Decimal("1")))
    assert not venue.matches(replace(ORDER, price=Decimal("149.99")))
    venue.cancel(ORDER.client_order_id)
    assert venue.matches(ORDER)


def test_default_clock_rejects_historical_simulation() -> None:
    service = FakeService()
    with pytest.raises(CustodyError, match="simulation_denied"):
        SigningGate(VAULT, VaultTransit(service), service, MemoryNonces()).sign(ORDER)
    assert not service.signed


def test_durable_nonce_handles_restart_and_concurrent_writers(tmp_path):
    import sqlite3

    from trades.controls.custody import FileNonces

    path = tmp_path / "nonces.sqlite"
    store = FileNonces(path)
    with pytest.raises(sqlite3.OperationalError):
        store.reserve("paper", "demo")
    store.initialize("paper", "demo", last_consumed=41)
    with pytest.raises(CustodyError, match="already_provisioned"):
        store.initialize("paper", "demo", last_consumed=0)
    with ThreadPoolExecutor(max_workers=4) as pool:
        result = list(pool.map(lambda _: FileNonces(path).reserve("paper", "demo"), range(20)))
    assert sorted(result) == list(range(42, 62))
    assert FileNonces(path).reserve("paper", "demo") == 62
    with pytest.raises(CustodyError, match="missing_or_exhausted"):
        store.reserve("paper", "unknown")
    with pytest.raises(CustodyError, match="invalid_nonce_start"):
        store.initialize("paper", "demo", last_consumed=-1)
