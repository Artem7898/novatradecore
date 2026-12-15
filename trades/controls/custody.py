"""Offline custody boundary. External ports receive a simulated limit-order envelope only.

No network transport, API credentials, key material, transfer operation or order broadcasting.
"""

import base64
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from time import time_ns
from typing import Literal, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from trades.controls.venue import Action, VenueOrder


class CustodyError(ValueError):
    def __init__(self, code: str, *, uncertain: bool = False) -> None:
        self.code = code
        self.uncertain = uncertain
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class KeyBinding:
    """Pin this grant locally. The provider must attest to exactly the same current grant."""

    provider: Literal["vault", "mpc"]
    venue: str
    account: str
    key_id: str
    version: int
    public_key: bytes
    permissions: frozenset[str]


@dataclass(frozen=True, slots=True)
class Simulation:
    payload_sha256: str
    approved: bool
    valid_until_ms: int


@dataclass(frozen=True, slots=True)
class SignedIntent:
    nonce: int
    expires_at_ms: int
    payload_sha256: str
    payload: bytes = field(repr=False)
    signature: bytes = field(repr=False)


class Simulator(Protocol):
    def simulate(self, payload: bytes) -> Simulation: ...


class NonceStore(Protocol):
    def reserve(self, venue: str, account: str) -> int:
        """Atomically consume a strictly increasing account nonce, including on failures."""
        ...


class MemoryNonces:
    """Single-process sandbox only. Deployments require a shared durable implementation."""

    def __init__(self) -> None:
        self._values: dict[tuple[str, str], int] = {}
        self._lock = Lock()

    def reserve(self, venue: str, account: str) -> int:
        with self._lock:
            key = (venue, account)
            self._values[key] = self._values.get(key, 0) + 1
            return self._values[key]


class VaultClient(Protocol):
    """Trusted service port. Fetch live permission metadata and sign via Vault Transit."""

    def describe(self, key_id: str) -> KeyBinding: ...
    def sign_data(self, *, name: str, key_version: int, input: str) -> str:
        """Sign the decoded bytes with Ed25519. Return data.signature from Transit."""
        ...


class MpcClient(Protocol):
    """The external coordinator runs the MPC protocol and verifies membership."""

    def describe(self, key_id: str) -> KeyBinding: ...
    def sign_threshold(self, key_id: str, version: int, payload: bytes) -> tuple[bytes, tuple[str, ...]]:
        """Return the combined Ed25519 signature and authenticated participant IDs."""
        ...


@dataclass(frozen=True, slots=True)
class VaultTransit:
    """Adapter for a version-pinned Ed25519 Transit signing client."""

    client: VaultClient = field(repr=False)


@dataclass(frozen=True, slots=True)
class ThresholdMpc:
    """Validate the configured quorum in the coordinator's reply."""

    client: MpcClient = field(repr=False)
    members: frozenset[str]
    quorum: int

    def __post_init__(self) -> None:
        if (
            type(self.members) is not frozenset
            or type(self.quorum) is not int
            or not 2 <= self.quorum <= len(self.members)
            or not all(_valid_id(member) for member in self.members)
        ):
            raise CustodyError("invalid_quorum")


def _sign_provider(adapter: VaultTransit | ThresholdMpc, binding: KeyBinding, payload: bytes) -> bytes:
    if isinstance(adapter, VaultTransit):
        if binding.provider != "vault":
            raise CustodyError("provider_mismatch")
        signature = adapter.client.sign_data(
            name=binding.key_id, key_version=binding.version, input=base64.b64encode(payload).decode("ascii")
        )
        prefix = f"vault:v{binding.version}:"
        if not signature.startswith(prefix):
            raise CustodyError("wrong_key_version", uncertain=True)
        return base64.b64decode(signature[len(prefix) :], validate=True)
    if binding.provider != "mpc":
        raise CustodyError("provider_mismatch")
    signature, voters = adapter.client.sign_threshold(binding.key_id, binding.version, payload)
    if (
        type(voters) is not tuple
        or len(voters) != len(set(voters))
        or len(voters) < adapter.quorum
        or not set(voters) <= adapter.members
    ):
        raise CustodyError("unconfirmed_quorum", uncertain=True)
    return signature


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def _check_binding(grant: KeyBinding) -> None:
    if (
        grant.provider not in ("vault", "mpc")
        or not all(_valid_id(value) for value in (grant.venue, grant.account, grant.key_id))
        or type(grant.version) is not int
        or grant.version <= 0
        or type(grant.public_key) is not bytes
        or len(grant.public_key) != 32
        or not any(grant.public_key)
        or type(grant.permissions) is not frozenset
        or not grant.permissions
        or not grant.permissions <= {"submit", "cancel"}
    ):
        raise CustodyError("unsafe_key_binding")


def _payload(binding: KeyBinding, order: VenueOrder, action: Action, nonce: int, expires: int) -> bytes:
    document = {
        "domain": "novatradecore.limit-order.v1",
        "venue": binding.venue,
        "account": binding.account,
        "provider": binding.provider,
        "key": binding.key_id,
        "version": binding.version,
        "permissions": sorted(binding.permissions),
        "action": action,
        "nonce": nonce,
        "expires_at_ms": expires,
        "client_order_id": order.client_order_id,
        "symbol": order.symbol,
        "side": order.side,
        "price": format(order.price, "f"),
        "quantity": format(order.quantity, "f"),
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _epoch_ms() -> int:
    return time_ns() // 1_000_000


class SigningGate:
    """Only sign a typed, simulated request against a live least-privilege grant."""

    def __init__(
        self,
        binding: KeyBinding,
        provider: VaultTransit | ThresholdMpc,
        simulator: Simulator,
        nonces: NonceStore,
        *,
        ttl_ms: int = 5_000,
        now_ms: Callable[[], int] = _epoch_ms,
    ) -> None:
        _check_binding(binding)
        if type(ttl_ms) is not int or not 1 <= ttl_ms <= 60_000:
            raise CustodyError("invalid_ttl")
        self._binding = binding
        self._public_key = Ed25519PublicKey.from_public_bytes(binding.public_key)
        self._provider = provider
        self._simulator = simulator
        self._nonces = nonces
        self._last_nonce = 0
        self._clock = now_ms
        self._ttl = ttl_ms
        self._lock = Lock()

    def _check_provider(self) -> None:
        live = self._provider.client.describe(self._binding.key_id)
        _check_binding(live)
        if live != self._binding:
            raise CustodyError("key_binding_changed")

    def sign(self, order: VenueOrder, action: Action = "submit") -> SignedIntent:
        if (
            type(order) is not VenueOrder
            or action not in ("submit", "cancel")
            or action not in self._binding.permissions
        ):
            raise CustodyError("operation_denied")
        with self._lock:
            try:
                self._check_provider()
                now = self._clock()
                if type(now) is not int or now < 0:
                    raise CustodyError("invalid_clock")
                expires = now + self._ttl
                nonce = self._nonces.reserve(self._binding.venue, self._binding.account)
                if type(nonce) is not int or not self._last_nonce < nonce <= 2**63 - 1:
                    raise CustodyError("nonce_not_increasing")
                self._last_nonce = nonce
                payload = _payload(self._binding, order, action, nonce, expires)
                digest = hashlib.sha256(payload).hexdigest()
                receipt = self._simulator.simulate(payload)
                if (
                    receipt.approved is not True
                    or receipt.payload_sha256 != digest
                    or type(receipt.valid_until_ms) is not int
                    or receipt.valid_until_ms < expires
                ):
                    raise CustodyError("simulation_denied")
                self._check_provider()
                before = self._clock()
                if type(before) is not int or not now <= before < expires:
                    raise CustodyError("simulation_expired")
            except CustodyError:
                raise
            except Exception:
                raise CustodyError("preflight_unavailable") from None

            try:
                signature = _sign_provider(self._provider, self._binding, payload)
                if type(signature) is not bytes or len(signature) != 64:
                    raise CustodyError("invalid_signature", uncertain=True)
                self._public_key.verify(signature, payload)
                after = self._clock()
                if type(after) is not int or not before <= after < expires:
                    raise CustodyError("expired_after_signing", uncertain=True)
            except CustodyError:
                raise
            except InvalidSignature:
                raise CustodyError("invalid_signature", uncertain=True) from None
            except Exception:
                raise CustodyError("signing_outcome_unknown", uncertain=True) from None
            return SignedIntent(nonce, expires, digest, payload, signature)


class FileNonces:
    """Atomic local multi-process counters. Each key has to be provisioned explicitly."""

    def __init__(self, path: Path) -> None:
        self._path = path.resolve()

    def initialize(self, venue: str, account: str, *, last_consumed: int) -> None:
        """Only for new accounts, after checking the external high-water mark."""
        if (
            not _valid_id(venue)
            or not _valid_id(account)
            or type(last_consumed) is not int
            or not 0 <= last_consumed < 2**63
        ):
            raise CustodyError("invalid_nonce_start")
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            if app == 0 and db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None:
                db.execute("PRAGMA application_id=1314145089")
                db.execute("""CREATE TABLE nonces (venue TEXT NOT NULL, account TEXT NOT NULL,
                           last INTEGER NOT NULL CHECK(typeof(last)='integer' AND last>=0),PRIMARY KEY(venue,account))""")
            elif app != 1314145089:
                raise CustodyError("invalid_nonce_store")
            if db.execute("INSERT OR IGNORE INTO nonces VALUES (?,?,?)", (venue, account, last_consumed)).rowcount != 1:
                raise CustodyError("nonce_already_provisioned")

    def reserve(self, venue: str, account: str) -> int:
        # Open an existing file only. Missing state must never reset a counter.
        with closing(sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA application_id").fetchone()[0] != 1314145089:
                raise CustodyError("invalid_nonce_store")
            row = db.execute("SELECT last FROM nonces WHERE venue=? AND account=?", (venue, account)).fetchone()
            if not row or type(row[0]) is not int or not 0 <= row[0] < 2**63 - 1:
                raise CustodyError("missing_or_exhausted_nonce")
            value = int(row[0]) + 1
            db.execute("UPDATE nonces SET last=? WHERE venue=? AND account=?", (value, venue, account))
            return value
