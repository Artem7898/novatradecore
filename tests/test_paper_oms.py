from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from threading import Barrier

import pytest
from django.db import IntegrityError, connection, connections, transaction

from trades.controls.journal import decode, fold, read_events, verify
from trades.controls.market import Quote, ReferenceData
from trades.controls.sandbox import EXAMPLE, START, sandbox
from trades.controls.venue import VenueError
from trades.models import PaperBook, PaperEvent, PaperOrder, Trade

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def desk(tmp_path):
    return sandbox(tmp_path)


def request(key="o", **changes):
    return EXAMPLE.model_copy(update={"client_id": key, **changes})


def test_lifecycle_duplicate_replay_and_replacement(desk):
    assert desk.create(request()).state == "created"
    assert desk.create(request(quantity=D("2.00"))).revision == 1
    with pytest.raises(ValueError, match="client_id_conflict"):
        desk.create(request(price=D(151)))
    assert desk.submit("o").state == "acked"
    assert desk.submit("o").revision == 3
    partial = desk.fill("o", "fill1", quantity=D("0.5"), price=D("149"))
    assert partial.state == "partially_filled" and partial.fees_usd == D("0.0745")
    assert desk.fill("o", "fill1", quantity=D(".5"), price=D("149.00")) == partial
    with pytest.raises(ValueError, match="event_conflict"):
        desk.fill("o", "fill1", quantity=D("0.6"), price=D(149))
    with pytest.raises(ValueError, match="invalid_replacement"):
        desk.replace("o", "o2", quantity=D(2), price=D(149))
    new = desk.replace("o", "o2", quantity=D("1.5"), price=D(149))
    assert desk.replace("o", "o2", quantity=D("1.5"), price=D(149)) == new
    assert desk.snapshot("o").state == "canceled"
    assert desk.snapshot("o").filled == D(".5") and new.state == "created"
    with pytest.raises(ValueError, match="invalid_replacement"):
        desk.replace("o", "o3", quantity=D(1), price=D(149))
    desk.submit("o2")
    with pytest.raises(ValueError, match="event_conflict"):
        desk.fill("o2", "fill1", quantity=D("0.5"), price=D(149))
    final = desk.fill("o2", "fill2", quantity=D("1.5"), price=D(149))
    assert final.turnover_usd == D("223.5") and final.state == "filled"
    with pytest.raises(ValueError, match="terminal"):
        desk.cancel("o2")
    assert desk.disconnect() == []
    assert verify("sandbox") == {"o": desk.snapshot("o"), "o2": final}
    assert len(list(read_events("sandbox", after=5))) == 4
    assert Trade.objects.count() == 0


@pytest.mark.parametrize(
    ("quantity", "price", "error"),
    [("3", "150", "size"), ("1.01", "150", "size"), ("1", "149.999", "tick"), ("1", "151", "outside_limit")],
)
def test_bad_fill_never_changes_journal(desk, quantity, price, error):
    desk.create(request())
    with pytest.raises(ValueError, match="fill_without_ack"):
        desk.fill("o", "f", quantity=D(1), price=D(150))
    ack = desk.submit("o")
    with pytest.raises(ValueError, match=error):
        desk.fill("o", "f", quantity=D(quantity), price=D(price))
    assert verify("sandbox")["o"] == ack


def test_recover_lost_ack_and_cancel_without_resubmit(desk):
    desk.create(request())
    desk.venue.inject_fault("submit", "lost_ack")
    with pytest.raises(VenueError, match="lost_ack"):
        desk.submit("o")
    assert desk.snapshot("o").state == "sent"
    assert desk.submit("o").state == "acked"
    desk.venue.inject_fault("cancel", "lost_ack")
    with pytest.raises(VenueError, match="lost_ack"):
        desk.replace("o", "o2", quantity=D(1), price=D(149))
    assert PaperOrder.objects.count() == 1
    assert desk.reconcile("o").state == "canceled"
    assert desk.cancel("o").state == "canceled"
    assert [e.data.kind for e in read_events("sandbox")] == ["created", "sent", "acked", "canceled"]


def test_expire_rejection_disconnect_and_authority(desk):
    desk.create(request())
    assert desk.expire("o").state == "expired"
    assert desk.submit("o").state == "expired"
    desk.create(request("r"))
    desk.venue.inject_fault("submit", "reject")
    assert desk.submit("r").state == "rejected"
    desk.create(request("c"))
    assert desk.cancel("c").state == "canceled"
    desk.create(request("live"))
    desk.submit("live")
    with pytest.raises(ValueError, match="no_longer_local"):
        desk.expire("live")
    assert desk.disconnect()[0].state == "canceled"
    assert verify(desk.firm)["live"].state == "canceled"


def test_risk_rechecks_limits_and_existing_reservations(desk):
    with pytest.raises(ValueError, match="wrong_venue"):
        desk.create(request(venue="other"))
    with pytest.raises(ValueError, match="short_locate"):
        desk.create(request(side="SELL"))
    desk.create(request(quantity=D(60)))
    with pytest.raises(ValueError, match="self_cross"):
        desk.create(request("s", side="SELL"))
    with pytest.raises(ValueError, match="buying_power"):
        desk.create(request("b", quantity=D(7)))
    desk.submit("o")
    desk.fill("o", "f", quantity=D(60), price=D(150))
    with pytest.raises(ValueError, match="buying_power"):
        desk.create(request("b", quantity=D(7)))
    desk.create(request("s", side="SELL"))
    desk.submit("s")
    assert desk.fill("s", "f2", quantity=D(2), price=D(151)).state == "filled"


def test_short_locates_are_per_owner_and_canonical_instrument(desk):
    policy = desk.policy
    sol = policy.instruments.resolve("paper", "SOLUSDC")
    other = replace(sol, symbol="ABC/USDC", venue_symbol="ABCUSDC", multiplier=D(2))
    source = policy.quotes["paper", sol.symbol]
    feed = replace(source, market=replace(source.market, symbol=other.symbol))
    funds = replace(policy.capital[EXAMPLE.owner], locate_by_instrument={sol.symbol: D(2), other.symbol: D(1)})
    policy = replace(
        policy,
        instruments=ReferenceData([sol, other]),
        capital={EXAMPLE.owner: funds, "second": replace(funds, locate_by_instrument={sol.symbol: D(1)})},
        quotes={**policy.quotes, ("paper", other.symbol): feed},
    )
    desk = replace(desk, policy=policy)
    desk.create(request("sol", side="SELL"))
    desk.submit("sol")
    desk.fill("sol", "f1", quantity=D("0.5"), price=D(150))
    with pytest.raises(ValueError, match="short_locate"):
        desk.create(request("over", side="SELL", quantity=D("0.1")))
    desk.create(request("second", side="SELL", owner="second", quantity=D(1)))
    with pytest.raises(ValueError, match="short_locate"):
        desk.create(request("other-owner", side="SELL", owner="second", venue_symbol="ABCUSDC", quantity=D("0.1")))
    with pytest.raises(ValueError, match="short_locate"):
        desk.create(request("too-many", side="SELL", venue_symbol="ABCUSDC", quantity=D("0.6")))
    desk.create(request("abc", side="SELL", venue_symbol="ABCUSDC", quantity=D("0.5")))
    restricted = replace(policy, capital={EXAMPLE.owner: replace(funds, locate_by_instrument={sol.symbol: D(2)})})
    with pytest.raises(ValueError, match="short_locate"):
        replace(desk, policy=restricted).submit("abc")
    assert desk.venue.lookup("abc") is None
    desk.cancel("sol")
    with pytest.raises(ValueError, match="short_locate"):
        desk.create(request("still-short", side="SELL", quantity=D("1.6")))
    assert desk.create(request("remaining", side="SELL", quantity=D("1.5"))).state == "created"


def test_gate_before_dispatch(desk):
    desk.create(request())
    policy = desk.policy
    with pytest.raises(ValueError, match="invalid_fx_age"):
        replace(desk, clock=lambda: START + timedelta(minutes=1)).submit("o")
    key = ("paper", "SOL/USDC")
    feed = policy.quotes[key]
    bad = replace(feed, market=replace(feed.market, last=Quote(D(100), START)))
    with pytest.raises(ValueError, match="last_price_deviation"):
        replace(desk, policy=replace(policy, quotes={key: bad})).submit("o")
    policy.flags.halt(actor="ops", reason="shutdown")
    with pytest.raises(ValueError, match="halted"):
        desk.submit("o")
    assert desk.venue.lookup("o") is None
    assert desk.cancel("o").state == "canceled"


def test_event_registry_sequence_and_projection(desk):
    desk.create(request())
    desk.submit("o")
    events = list(read_events("sandbox"))
    encoded = events[0].model_dump(mode="json")
    assert decode(encoded) == events[0]
    with pytest.raises(ValueError, match="unknown_event_version"):
        decode(dict(encoded, version=2))
    with pytest.raises(ValueError, match="broken_sequence"):
        fold("sandbox", events[1:])
    with pytest.raises(ValueError, match="broken_sequence"):
        fold("sandbox", [events[0], events[0]])
    with pytest.raises(ValueError, match="negative_cursor"):
        list(read_events("sandbox", after=-1))
    PaperOrder.objects.update(state="canceled")
    with pytest.raises(ValueError, match="projection_mismatch"):
        verify("sandbox")


@pytest.mark.postgresql
def test_pg_append_only(desk):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL trigger")
    desk.create(request())
    with pytest.raises(IntegrityError), transaction.atomic():
        PaperEvent.objects.update(sequence=2)
    with pytest.raises(IntegrityError), transaction.atomic():
        PaperEvent.objects.all().delete()


@pytest.mark.postgresql
@pytest.mark.django_db(transaction=True)
def test_concurrent_reservation(desk):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks")
    barrier = Barrier(2)

    def reserve(name):
        try:
            barrier.wait(timeout=5)
            return desk.create(request(name, quantity=D(50))).state
        except ValueError as exc:
            return str(exc)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, ["one", "two"]))
    assert results.count("created") == 1 and any("buying_power" in s for s in results)
    assert len(verify("sandbox")) == 1 and PaperBook.objects.get().revision == 1


def test_venue_writes_require_commit_boundary(desk):
    desk.create(request())
    with transaction.atomic(), pytest.raises(RuntimeError, match="requires_autocommit"):
        desk.submit("o")
    assert desk.venue.lookup("o") is None
    desk.submit("o")
    with transaction.atomic(), pytest.raises(RuntimeError, match="requires_autocommit"):
        desk.cancel("o")
    with transaction.atomic(), pytest.raises(RuntimeError, match="requires_autocommit"):
        desk.disconnect()
    assert desk.venue.lookup("o").status == "ACKED"


def test_foreign_venue_order_not_adopted_or_canceled(desk):
    from trades.controls.venue import VenueOrder

    desk.venue.submit(VenueOrder("o", "SOL/USDC", "BUY", D("9"), D(150)))
    desk.create(request())
    for _ in range(2):
        with pytest.raises(VenueError, match="id_conflict"):
            desk.submit("o")
    with pytest.raises(VenueError, match="unresolved"):
        desk.cancel("o")
    assert desk.snapshot("o").state == "sent" and desk.venue.lookup("o").status == "ACKED"


def test_replay_rejects_different_owner_and_oversized_replace(desk):
    desk.create(request())
    desk.replace("o", "n", quantity=D(2), price=D(150))
    *history, created = list(read_events(desk.firm))
    for update in [{"quantity": D(3)}, {"owner": "other"}, {"firm": "other"}]:
        raw = created.model_dump(mode="json")
        raw["data"]["request"].update({k: str(v) for k, v in update.items()})
        with pytest.raises(ValueError, match="invalid_replacement|invalid_creation"):
            fold(desk.firm, [*history, decode(raw)])
