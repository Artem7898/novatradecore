"""Pretrade snapshots, delegated approval and scenario checks. No live orders."""

from dataclasses import replace
from decimal import Decimal, Inexact, localcontext
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trades.controls.limits import (
    Drawdown,
    Funds,
    Holding,
    LimitBook,
    Order,
    Rule,
    Scope,
    drawdown,
    historical_var,
    pretrade,
    stress,
    what_if,
)

_S = Scope("f", "d", "s", "t", "ABC")
_T = replace(_S, trader="t2", strategy="s2", instrument="XYZ")
_BUY = Order(_S, "owner", "BUY", Decimal(2), Decimal(100))
_SELL = replace(_BUY, side="SELL")
_MARK = Decimal(100)
_F = Funds(Decimal(5000), Decimal(5000), Decimal(20), margin_bps=2500)
_R = Rule("firm", "f", Decimal(10), Decimal(1000), Decimal(2000), 3, 500)
_BOOK = LimitBook(frozenset({"maker"}), frozenset({"checker"}))


def test_hierarchy_restricts_across_owners_and_instruments() -> None:
    rules = (
        replace(_R, level="instrument", key="ABC", max_quantity=Decimal(1)),
        replace(_R, level="desk", key="d", max_gross_usd=Decimal(699)),
        _R,
        replace(_R, level="strategy", key="s", max_orders_60s=1),
        replace(_R, level="trader", key="t", max_order_usd=Decimal(199)),
        replace(_R, level="trader", key="unrelated", max_order_usd=Decimal(0)),
    )
    existing = replace(_BUY, scope=_T, owner="other")
    external = replace(_BUY, scope=replace(_S, firm="external"))
    position = Holding(_T, "other", Decimal(-3), _MARK)
    d = pretrade(
        _BUY, mark=_MARK, funds=_F, rules=rules, active=(existing, external), holdings=(position,), recent=(_S, _T)
    )
    assert not d.allowed and d.reasons == (
        "desk.max_gross_usd",
        "strategy.max_orders_60s",
        "trader.max_order_usd",
        "instrument.max_quantity",
    )
    assert [(e.gross_before, e.gross_after, e.orders_60s) for e in d.exposures] == [
        (500, 700, 3),
        (500, 700, 3),
        (0, 200, 2),
        (0, 200, 2),
        (0, 200, 2),
    ]
    assert d.total_cash == d.reserved_cash == 200


def test_no_matching_firm_fails_closed_and_duplicate_rule_is_invalid() -> None:
    d = pretrade(_BUY, mark=_MARK, funds=_F, rules=(replace(_R, key="other"),))
    assert not d.allowed and "missing_firm_limit" in d.reasons
    with pytest.raises(ValueError, match="one_firm_required"):
        pretrade(_BUY, mark=_MARK, funds=_F, rules=())
    with pytest.raises(ValueError, match="duplicate_limit"):
        pretrade(_BUY, mark=_MARK, funds=_F, rules=(_R, _R))


def test_boundary_equality_and_rates() -> None:
    at_limit = replace(_BUY, price=Decimal(105))
    rule = replace(_R, max_quantity=Decimal(2), max_order_usd=Decimal(210), max_gross_usd=Decimal(210))
    assert pretrade(at_limit, mark=_MARK, funds=_F, rules=(rule,), recent=(_S, _T)).allowed
    high = replace(at_limit, price=Decimal("105.000000000000000001"))
    denied = pretrade(high, mark=_MARK, funds=_F, rules=(rule,), recent=(_S, _T, _S))
    assert set(denied.reasons) == {"firm.fat_finger", "firm.max_order_usd", "firm.max_gross_usd", "firm.max_orders_60s"}
    low = replace(_BUY, price=Decimal("94.999"))
    assert pretrade(low, mark=_MARK, funds=_F, rules=(_R,)).reasons == ("firm.fat_finger",)


def test_reservations_include_fees_and_existing_orders_in_other_symbols() -> None:
    order = replace(_BUY, fee_bps=Decimal(10))
    existing = replace(order, scope=_T, quantity=Decimal(1))
    d = pretrade(
        order, mark=_MARK, funds=Funds(Decimal(300), Decimal(75), Decimal(0), 2500), rules=(_R,), active=(existing,)
    )
    assert d.reasons == ("buying_power", "margin")
    assert d.reserved_cash == Decimal("200.2") and d.total_cash == Decimal("300.3")
    assert d.reserved_margin == Decimal("50.2") and d.total_margin == Decimal("75.3")
    tiny = replace(order, quantity=Decimal("1e-18"), fee_bps=Decimal(1))
    assert pretrade(tiny, mark=_MARK, funds=_F, rules=(_R,)).reserved_cash == Decimal("101e-18")


def test_available_inventory_is_consumed_only_once() -> None:
    active = (replace(_SELL, quantity=Decimal(4)), replace(_SELL, scope=_T))
    positions = (Holding(_S, "owner", Decimal(3), _MARK), Holding(_S, "other", Decimal(40), _MARK))
    d = pretrade(
        _SELL, mark=_MARK, funds=replace(_F, locate_qty=Decimal(2)), rules=(_R,), active=active, holdings=positions
    )
    assert "short_locate" in d.reasons
    assert d.reserved_locate == 2 and d.total_locate == 3
    assert d.total_cash == 0 and d.total_margin == 200
    d = pretrade(_SELL, mark=_MARK, funds=_F, rules=(_R,), holdings=positions[:1])
    assert d.allowed and d.total_locate == 0


def test_instrument_locates_are_a_snapshot_and_do_not_fall_back_to_scalar() -> None:
    schedule = {"ABC": Decimal(2), "XYZ": Decimal(1)}
    funds = replace(_F, locate_by_instrument=schedule)
    schedule["XYZ"] = Decimal(3)
    assert pretrade(_SELL, mark=_MARK, funds=funds, rules=(_R,)).allowed
    for symbol in ("XYZ", "UNLISTED"):
        sell = replace(_SELL, scope=replace(_S, instrument=symbol))
        assert pretrade(sell, mark=_MARK, funds=funds, rules=(_R,)).reasons == ("short_locate",)
    assert pretrade(_SELL, mark=_MARK, funds=_F, rules=(_R,)).allowed
    no_shorts = replace(_F, locate_by_instrument={})
    assert not pretrade(_SELL, mark=_MARK, funds=no_shorts, rules=(_R,)).allowed
    inventory = (Holding(_S, "owner", Decimal(2), _MARK),)
    assert pretrade(_SELL, mark=_MARK, funds=no_shorts, rules=(_R,), holdings=inventory).allowed


@pytest.mark.parametrize(
    "schedule",
    [{"": Decimal(1)}, {"ABC ": Decimal(1)}, {"ABC": Decimal(-1)}, {"XYZ": Decimal("NaN")}, {"XYZ": 2}, []],
)
def test_invalid_instrument_locates_are_rejected(schedule: object) -> None:
    with pytest.raises(ValueError):
        replace(_F, locate_by_instrument=cast(dict[str, Decimal], schedule))


@given(inventory=st.integers(-10, 10), reserved=st.integers(1, 12), qty=st.integers(1, 12))
def test_locate_conservation(inventory: int, reserved: int, qty: int) -> None:
    d = pretrade(
        replace(_SELL, quantity=Decimal(qty)),
        mark=_MARK,
        funds=_F,
        rules=(_R,),
        active=(replace(_SELL, quantity=Decimal(reserved)),),
        holdings=(Holding(_S, "owner", Decimal(inventory), _MARK),),
    )
    assert d.total_locate == max(0, reserved + qty - max(inventory, 0))
    assert d.reserved_locate == d.total_locate - max(0, reserved - max(inventory, 0))


def test_self_cross_and_related_owners_both_directions() -> None:
    group = replace(_SELL, owner="related", wash_group="same")
    buy = replace(_BUY, wash_group="same")
    crossing = pretrade(buy, mark=_MARK, funds=_F, rules=(_R,), active=(_SELL, group))
    assert crossing.reasons == ("self_cross", "wash_trade")
    assert pretrade(group, mark=_MARK, funds=_F, rules=(_R,), active=(buy,)).reasons == ("wash_trade",)
    ok = pretrade(
        buy, mark=_MARK, funds=_F, rules=(_R,), active=(replace(_SELL, price=Decimal(101)), replace(_SELL, scope=_T))
    )
    assert ok.allowed


def test_stress_and_hypothetical_fill_are_separate_from_approval() -> None:
    held = (Holding(_S, "owner", Decimal(5), _MARK), Holding(_T, "owner", Decimal(-2), Decimal(50)))
    shocks = {"ABC": -1000, "XYZ": 2000}
    r = stress(held, shocks)
    assert (r.net_before, r.net_after, r.gross_after, r.pnl) == (400, 330, 570, -70)
    result = what_if(
        replace(_BUY, fee_bps=Decimal(10)),
        mark=_MARK,
        funds=replace(_F, buying_power=Decimal(0)),
        rules=(_R,),
        shocks_bps=shocks,
        holdings=held,
    )
    assert not result.decision.allowed
    assert result.current_stress == r and result.incremental_pnl == Decimal("-20.2")
    assert result.projected_pnl == Decimal("-90.2")
    assert held[0].mark == _MARK
    assert stress(held, {"ABC": -10000}).pnl == -500
    with pytest.raises(ValueError):
        stress(held, {"ABC": -10001})


def test_historical_var_and_peak_trough_statistics() -> None:
    assert historical_var([Decimal(-i) for i in range(1, 101)]) == 95
    assert historical_var([Decimal(5), Decimal(3)]) == 0
    assert drawdown([Decimal(100), Decimal(50), Decimal(400), Decimal(320)]) == Drawdown(Decimal(80), Decimal(5000))
    assert drawdown([Decimal(50), Decimal(-10)]).max_bps == 12000
    with pytest.raises(ValueError):
        historical_var([])
    with pytest.raises(ValueError):
        historical_var([Decimal(1)], 0)
    with pytest.raises(ValueError):
        drawdown([])
    with pytest.raises(ValueError):
        drawdown([Decimal(0)])


def test_maker_checker_journal_and_verified_restore() -> None:
    pending = _BOOK.propose("maker", (_R,), reason="change-1", at_s=1)
    with pytest.raises(ValueError, match="no_approved_limits"):
        _ = pending.active
    approved = pending.review("checker", pending.head, approve=True, reason="ok", at_s=2)
    assert approved.active.rules == (_R,) and approved.active.version == 1
    changed = approved.propose("maker", (replace(_R, max_orders_60s=2),), reason="change-2", at_s=3)
    assert changed.active == approved.active
    rejected = changed.review("checker", changed.head, approve=False, reason="reject", at_s=4)
    assert rejected.active == approved.active
    assert LimitBook.restore(_BOOK.makers, _BOOK.checkers, rejected.dump(), expected_head=rejected.head) == rejected
    with pytest.raises(ValueError):
        LimitBook.restore(
            _BOOK.makers, _BOOK.checkers, rejected.dump().replace(b"change-1", b"change-X"), expected_head=rejected.head
        )
    with pytest.raises(ValueError, match="untrusted_limit_history"):
        LimitBook.restore(_BOOK.makers, _BOOK.checkers, approved.dump(), expected_head=rejected.head)


def test_workflow_rejects_self_approval_stale_or_unordered_changes() -> None:
    with pytest.raises(ValueError, match="roles_must_be_disjoint"):
        LimitBook(_BOOK.makers, _BOOK.makers)
    with pytest.raises(ValueError, match="invalid_proposer"):
        _BOOK.propose("checker", (_R,), reason="change", at_s=1)
    pending = _BOOK.propose("maker", (_R,), reason="change", at_s=4)
    with pytest.raises(ValueError, match="invalid_reviewer"):
        pending.review("maker", pending.head, approve=True, reason="ok", at_s=5)
    with pytest.raises(ValueError, match="stale_proposal"):
        pending.review("checker", "old", approve=True, reason="ok", at_s=5)
    with pytest.raises(ValueError, match="invalid_change_history"):
        pending.review("checker", pending.head, approve=True, reason="ok", at_s=3)
    with pytest.raises(ValueError, match="pending_change"):
        pending.propose("maker", (_R,), reason="also", at_s=4)


def test_only_valid_bounded_decimals_and_context_independence() -> None:
    for invalid in (
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-1"),
        Decimal(0),
        cast(Decimal, "500"),
        Decimal("1e-37"),
    ):
        with pytest.raises(ValueError):
            pretrade(_BUY, mark=invalid, funds=_F, rules=(_R,))
    with pytest.raises(ValueError):
        replace(_BUY, quantity=Decimal("-1"))
    with pytest.raises(ValueError):
        replace(_R, max_orders_60s=True)
    with pytest.raises(ValueError):
        replace(_R, key="")
    with localcontext() as ctx:
        ctx.prec = 3
        ctx.traps[Inexact] = True
        result = pretrade(replace(_BUY, quantity=Decimal("1.23456789")), mark=_MARK, funds=_F, rules=(_R,))
        assert result.notional == Decimal("123.456789")
