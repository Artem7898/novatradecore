"""Fixed, reproducible example policy. Explicitly constructed by the local simulator."""

from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

from trades.controls.gate import Feed, Policy
from trades.controls.journal import Request
from trades.controls.limits import Funds, LimitBook, Rule
from trades.controls.market import Instrument, MarketData, Quote, ReferenceData
from trades.controls.oms import PaperOMS
from trades.controls.rollout import RolloutStore
from trades.controls.venue import PaperVenue

START = datetime(2026, 1, 5, 12, tzinfo=UTC)
EXAMPLE = Request(
    client_id="order-1",
    owner="account-1",
    venue="paper",
    venue_symbol="SOLUSDC",
    firm="sandbox",
    desk="spot",
    strategy="demo",
    trader="operator",
    side="BUY",
    price=D("150"),
    quantity=D("2"),
)


def sandbox(directory: Path) -> PaperOMS:
    flags = RolloutStore(directory / "flags.sqlite3")
    if not flags.history():
        flags.configure("demo", enabled=True, actor="ops", reason="isolated exercise")
    instrument = Instrument("paper", "SOL/USDC", "SOLUSDC", D("0.01"), D("0.1"), taker_fee_bps=D(10))
    rules = (
        Rule("firm", "sandbox", D(1000), D(100000), D(300000), 60, 200),
        Rule("desk", "spot", D(500), D(50000), D(200000), 40, 150),
        Rule("strategy", "demo", D(200), D(25000), D(90000), 30, 100),
        Rule("trader", "operator", D(100), D(12000), D(50000), 20, 100),
        Rule("instrument", "SOL/USDC", D(100), D(13000), D(60000), 30, 100),
    )
    pending = LimitBook(frozenset({"maker"}), frozenset({"checker"})).propose(
        "maker", rules, reason="paper limits", at_s=1
    )
    approved = pending.review("checker", pending.head, approve=True, reason="test account only", at_s=2)
    feed = Feed(
        MarketData("paper", instrument.symbol, mark=Quote(D(150), START), last=Quote(D(150), START)), Quote(D(1), START)
    )
    policy = Policy(
        ReferenceData([instrument]),
        flags,
        approved,
        {"account-1": Funds(D(10000), D(10000), D(0))},
        {("paper", instrument.symbol): feed},
    )
    return PaperOMS("sandbox", PaperVenue(), policy, clock=lambda: START)
