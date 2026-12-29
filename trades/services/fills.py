"""Opt-in fill processing inside the caller's trade claim transaction."""

from django.db import DatabaseError, transaction

from trades.models import FillRecord, LedgerEntry, ShadowState, Trade
from trades.schemas.fills import AccountedTrade, BookRoute, FillContext, FillPolicy
from trades.schemas.ledger import Movement
from trades.services.ledger import post
from trades.services.risk_v2 import Limits, Observation, ShadowBook, evaluate_fill


class InvalidFill(ValueError):
    """The fill cannot be reconciled. Never return raw account data in an error."""


def matches_fill(trade: Trade, data: AccountedTrade, route: BookRoute) -> bool:
    saved = FillRecord.objects.select_related("entry__book").filter(trade=trade).first()
    return (
        saved is not None
        and saved.entry.book.account == route.account
        and saved.entry.book.method == route.method
        and saved.context["tenant"] == route.tenant
        and FillContext.model_validate(saved.context["fill"]) == data.fill
    )


@transaction.atomic(savepoint=False)
def process_fill(trade: Trade, data: AccountedTrade, policy: FillPolicy) -> tuple[bool, bool]:
    route = policy.exchanges[data.exchange_id]
    try:
        observation = Observation.model_validate(
            {
                **data.fill.model_dump(mode="json", exclude={"before", "after", "fee_quote"}),
                "account": route.account,
                "trade": data.model_dump(mode="json", exclude={"fill"}),
                "fill_price": format(data.price, "f"),
                "fill_quantity": format(data.quantity, "f"),
            }
        )
        movement = Movement.model_validate(
            {
                "event_id": f"trade:{trade.pk}",
                "kind": data.side,
                "asset": data.symbol.split("/")[0],
                "quote": data.quote_currency,
                "quantity": format(data.quantity, "f"),
                "gross_quote": format(trade.notional, "f"),
                **data.fill.model_dump(mode="json", include={"before", "after", "fee_quote", "fx_usd"}),
            }
        )
        # post locks the book until the outer transaction commits, including the state update.
        (report,) = post(route.account, route.method, [movement], from_ingestion=True)
        if report["replay"]:
            raise InvalidFill
        entry = LedgerEntry.objects.select_related("book").get(book__account=route.account, event_id=movement.event_id)
        return _record_shadow(trade, data, route, entry, observation, policy.limits)
    except ValueError:
        raise InvalidFill from None


def _record_shadow(
    trade: Trade, data: AccountedTrade, route: BookRoute, entry: LedgerEntry, observation: Observation, limits: Limits
) -> tuple[bool, bool]:
    state = ShadowState.objects.filter(book=entry.book).first()
    if state is None:
        if entry.sequence != 1 or ShadowState.objects.filter(exchange_id=data.exchange_id).exists():
            raise InvalidFill
        book = ShadowBook()
        state = ShadowState(book=entry.book, exchange_id=data.exchange_id, tenant=route.tenant)
    else:
        if (state.exchange_id, state.tenant, state.sequence + 1) != (data.exchange_id, route.tenant, entry.sequence):
            raise InvalidFill
        try:
            book = ShadowBook.model_validate(state.snapshot)
            if book.model_fields_set != ShadowBook.model_fields.keys() or not book.recent:
                raise DatabaseError("Incomplete shadow state")
        except ValueError:
            raise DatabaseError("Invalid shadow state") from None

    asset = data.symbol.split("/")[0]
    if book.units.get(asset, 0) != data.fill.before:
        raise DatabaseError("Shadow inventory differs from ledger")
    decision = evaluate_fill(book, observation, limits)
    state.sequence = entry.sequence
    state.snapshot = book.model_dump(mode="json")
    state.save()
    FillRecord.objects.create(
        trade=trade,
        entry=entry,
        context={
            "tenant": route.tenant,
            "fill": data.fill.model_dump(mode="json"),
            "observation": observation.model_dump(mode="json"),
        },
        decision={"mode": "shadow", "version": limits.version, "policy_sha256": limits.digest, **decision},
    )
    return decision["post"]["action"] == "breach", decision["pre"]["action"] == "review"
