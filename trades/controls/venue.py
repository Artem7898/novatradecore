"""Order transport boundary and deterministic, process-local paper venue.

Acknowledgements track submission and cancellation. The OMS owns fills.
"""

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from re import fullmatch
from threading import Lock
from time import monotonic_ns
from typing import Literal, Protocol

Action = Literal["submit", "cancel"]
Fault = Literal["before_send", "lost_ack", "reject"]


class VenueError(ValueError):
    """An uncertain outcome requires a status check before any further action."""

    def __init__(self, code: str, *, uncertain: bool = False, retry_after_ms: int | None = None) -> None:
        self.code = code
        self.uncertain = uncertain
        self.retry_after_ms = retry_after_ms
        super().__init__(code)


def _valid_amount(value: object) -> bool:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        return False
    exponent = value.as_tuple().exponent
    return isinstance(exponent, int) and exponent >= -18 and value.adjusted() < 20


def _identifier(value: object) -> bool:
    return isinstance(value, str) and fullmatch(r"[A-Za-z0-9_./:-]{1,64}", value) is not None


@dataclass(frozen=True, slots=True)
class VenueOrder:
    client_order_id: str
    symbol: str
    side: Literal["BUY", "SELL"]
    quantity: Decimal
    price: Decimal

    def __post_init__(self) -> None:
        if not (
            _identifier(self.client_order_id)
            and type(self.symbol) is str
            and fullmatch(r"[A-Z0-9](?:[A-Z0-9_./:-]{0,62}[A-Z0-9])?", self.symbol)
            and self.side in ("BUY", "SELL")
            and _valid_amount(self.quantity)
            and _valid_amount(self.price)
        ):
            raise VenueError("invalid_order")


@dataclass(frozen=True, slots=True)
class VenueAck:
    client_order_id: str
    venue_order_id: str
    status: Literal["ACKED", "CANCELED"]
    replay: bool = False


class VenueAdapter(Protocol):
    """One account per adapter. Returning an ACK never implies a fill."""

    @property
    def name(self) -> str: ...
    def submit(self, order: VenueOrder) -> VenueAck: ...
    def cancel(self, client_order_id: str) -> VenueAck: ...
    def lookup(self, client_order_id: str) -> VenueAck | None: ...
    def disconnect(self) -> tuple[VenueAck, ...]: ...
    def reconnect(self) -> None: ...


def resolve_uncertain(venue: VenueAdapter, client_order_id: str, action: Action) -> VenueAck:
    """Read-only reconciliation. A failed lookup never authorizes a second submission."""
    if action not in ("submit", "cancel") or not _identifier(client_order_id):
        raise VenueError("invalid_lookup")
    try:
        ack = venue.lookup(client_order_id)
    except (VenueError, OSError) as exc:
        retry = exc.retry_after_ms if isinstance(exc, VenueError) else None
        raise VenueError("unresolved", uncertain=True, retry_after_ms=retry) from None
    if (
        ack is None
        or ack.client_order_id != client_order_id
        or not ack.venue_order_id
        or ack.status not in ("ACKED", "CANCELED")
        or (action == "cancel" and ack.status != "CANCELED")
    ):
        raise VenueError("unresolved", uncertain=True)
    return replace(ack, replay=True)


@dataclass(frozen=True, slots=True)
class VenueLimits:
    """Separate rolling quotas preserve capacity for cancellations and reconciliation."""

    submits: int = 100
    cancels: int = 100
    lookups: int = 100
    window_ms: int = 1_000

    def __post_init__(self) -> None:
        if any(type(i) is not int or i <= 0 for i in (self.submits, self.cancels, self.lookups, self.window_ms)):
            raise VenueError("invalid_limits")


def _clock() -> int:
    return monotonic_ns() // 1_000_000


class VenueThrottle:
    """Share this object across adapters using the same quota in a single process."""

    def __init__(self, limits: VenueLimits = VenueLimits(), *, now_ms: Callable[[], int] = _clock) -> None:
        self._limits = {"submit": limits.submits, "cancel": limits.cancels, "lookup": limits.lookups}
        self._attempts: dict[str, deque[int]] = {key: deque() for key in self._limits}
        self._window_ms = limits.window_ms
        self._clock = now_ms
        self._last = 0
        self._until = 0
        self._lock = Lock()

    def _now(self) -> int:
        now = self._clock()
        if type(now) is not int or now < self._last:
            raise VenueError("invalid_clock")
        self._last = now
        return now

    def ban_for(self, milliseconds: int) -> None:
        if type(milliseconds) is not int or milliseconds <= 0:
            raise VenueError("invalid_ban")
        with self._lock:
            self._until = max(self._until, self._now() + milliseconds)

    def admit(self, action: Literal["submit", "cancel", "lookup"]) -> None:
        with self._lock:
            now = self._now()
            if now < self._until:
                raise VenueError("banned", retry_after_ms=self._until - now)
            recent = self._attempts[action]
            while recent and recent[0] <= now - self._window_ms:
                recent.popleft()
            if len(recent) >= self._limits[action]:
                raise VenueError("rate_limited", retry_after_ms=recent[0] + self._window_ms - now)
            recent.append(now)


class PaperVenue:
    """A deterministic limit-order transport. No filesystem, signing or exchange I/O."""

    def __init__(
        self,
        name: str = "paper",
        *,
        cancel_on_disconnect: bool = True,
        throttle: VenueThrottle | None = None,
    ) -> None:
        if not _identifier(name) or type(cancel_on_disconnect) is not bool:
            raise VenueError("invalid_configuration")
        self._name = name
        self._cancel_on_disconnect = cancel_on_disconnect
        self._throttle = throttle or VenueThrottle()
        self._orders: dict[str, tuple[VenueOrder, VenueAck]] = {}
        self._faults: dict[Action, deque[Fault]] = {"submit": deque(), "cancel": deque()}
        self._connected = True
        self._degraded = False
        self._lock = Lock()

    @property
    def name(self) -> str:
        return self._name

    def ban_for(self, milliseconds: int) -> None:
        self._throttle.ban_for(milliseconds)

    def set_degraded(self, degraded: bool) -> None:
        if type(degraded) is not bool:
            raise VenueError("invalid_configuration")
        with self._lock:
            self._degraded = degraded

    def inject_fault(self, action: Action, fault: Fault) -> None:
        if action not in self._faults or fault not in ("before_send", "lost_ack", "reject"):
            raise VenueError("invalid_fault")
        with self._lock:
            self._faults[action].append(fault)

    def _admit(self, action: Literal["submit", "cancel", "lookup"]) -> None:
        if not self._connected:
            raise VenueError("disconnected")
        if self._degraded and action == "submit":
            raise VenueError("degraded")
        self._throttle.admit(action)

    def _before(self, action: Action) -> bool:
        faults = self._faults[action]
        fault = faults.popleft() if faults else None
        if fault == "before_send":
            raise VenueError("before_send")
        if fault == "reject":
            raise VenueError("rejected")
        return fault == "lost_ack"

    def _apply(self, order: VenueOrder, ack: VenueAck, action: Action) -> VenueAck:
        lose_ack = self._before(action)
        self._orders[order.client_order_id] = (order, ack)
        if lose_ack:
            raise VenueError("lost_ack", uncertain=True)
        return ack

    def submit(self, order: VenueOrder) -> VenueAck:
        with self._lock:
            self._admit("submit")
            previous = self._orders.get(order.client_order_id)
            if previous:
                if previous[0] != order:
                    raise VenueError("id_conflict")
                return replace(previous[1], replay=True)
            venue_id = f"{self.name}-{len(self._orders) + 1}"
            return self._apply(order, VenueAck(order.client_order_id, venue_id, "ACKED"), "submit")

    def cancel(self, client_order_id: str) -> VenueAck:
        with self._lock:
            self._admit("cancel")
            previous = self._orders.get(client_order_id)
            if previous is None:
                raise VenueError("unknown_order")
            order, ack = previous
            if ack.status == "CANCELED":
                return replace(ack, replay=True)
            return self._apply(order, replace(ack, status="CANCELED"), "cancel")

    def matches(self, order: VenueOrder) -> bool:
        """Compare the complete original request locally, including after cancellation."""
        with self._lock:
            previous = self._orders.get(order.client_order_id)
            return previous is not None and previous[0] == order

    def lookup(self, client_order_id: str) -> VenueAck | None:
        with self._lock:
            self._admit("lookup")
            previous = self._orders.get(client_order_id)
            return previous[1] if previous else None

    def disconnect(self) -> tuple[VenueAck, ...]:
        """Simulate venue-side cancel-on-disconnect, independent of client quotas."""
        with self._lock:
            self._connected = False
            canceled: list[VenueAck] = []
            if self._cancel_on_disconnect:
                for key, (order, ack) in self._orders.items():
                    if ack.status == "ACKED":
                        final = replace(ack, status="CANCELED")
                        self._orders[key] = order, final
                        canceled.append(final)
            return tuple(canceled)

    def reconnect(self) -> None:
        with self._lock:
            self._connected = True
