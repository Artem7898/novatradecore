"""Access controls, UTC windows and aggregation for the read-only dashboard."""

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser, Permission, User
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from trades.dashboard import dashboard, data
from trades.models import Trade

_NOW = datetime(2026, 1, 2, 2, 37, 19, tzinfo=UTC)
_METRICS = {"requests": 25, "p95_ms": 0.25}


def _request(query: str = "", user: User | None = None) -> HttpRequest:
    request = RequestFactory().get("/dashboard/data/" + query)
    request.user = user if user is not None else AnonymousUser()
    return request


def _payload(request: HttpRequest) -> dict[str, Any]:
    with (
        patch("trades.dashboard.timezone.now", return_value=_NOW),
        patch("trades.dashboard.snapshot", return_value=_METRICS),
    ):
        response = data(request)
    assert isinstance(response, JsonResponse) and response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    return json.loads(response.content)


def _staff(*, active: bool, staff: bool, permitted: bool) -> User:
    user = User.objects.create(username="report-reader", is_staff=staff, is_active=active)
    if permitted:
        user.user_permissions.add(Permission.objects.get(content_type__app_label="trades", codename="view_trade"))
    return user


def _trade(
    name: str, when: datetime, *, symbol: str = "SOL/USDC", price: str = "0.10", side: str = "BUY", risk: bool = False
) -> None:
    trade = Trade.objects.create(
        symbol=symbol,
        side=side,
        price=Decimal(price),
        quantity=Decimal(1),
        notional=Decimal(price),
        quote_currency=symbol.split("/")[1],
        exchange_id="private-venue",
        trade_id=name,
        is_high_risk=risk,
        risk_reason="private risk details",
        risk_score=Decimal(95 if risk else 0),
    )
    Trade.objects.filter(id=trade.id).update(created_at=when)


@override_settings(NOVA_DEMO_DASHBOARD=False)
def test_anonymous_requests_denied_before_processing_query() -> None:
    for view in (dashboard, data):
        result = view(_request("?days=3"))
        assert result.status_code == 403
        assert "no-store" in result.headers["Cache-Control"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("active", "staff", "permitted"), [(False, True, True), (True, False, True), (True, True, False)]
)
@pytest.mark.parametrize("demo", [False, True])
def test_authenticated_user_requires_all_permissions(active: bool, staff: bool, permitted: bool, demo: bool) -> None:
    user = _staff(active=active, staff=staff, permitted=permitted)
    with override_settings(NOVA_DEMO_DASHBOARD=demo):
        for view in (dashboard, data):
            assert view(_request(user=user)).status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize("demo", [False, True])
def test_staff_or_explicit_anonymous_demo_get_only(demo: bool) -> None:
    user = None if demo else _staff(active=True, staff=True, permitted=True)
    request = _request(user=user)
    with (
        override_settings(NOVA_DEMO_DASHBOARD=demo),
        patch("trades.dashboard.render", return_value=HttpResponse()) as render,
    ):
        response = dashboard(request)
        assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
        render.assert_called_once_with(request, "trades/dashboard.html", {"demo": demo})
        payload = _payload(request)
        assert payload["days"] == 7 and payload["metrics"] == _METRICS
        assert payload["total"] == payload["buys"] == payload["sells"] == payload["high_risk"] == 0
        assert payload["turnover"] == payload["symbols"] == []
        assert len(payload["series"]) == 7
        request.method = "POST"
        for view in (dashboard, data):
            denied = view(request)
            assert denied.status_code == 405 and "no-store" in denied.headers["Cache-Control"]


@pytest.mark.parametrize(
    "query", ["?days=0", "?days=2", "?days=07", "?days=1&days=1", "?days=7&extra=1", "?days=", "?symbol=SOL"]
)
@override_settings(NOVA_DEMO_DASHBOARD=True)
def test_invalid_window(query: str) -> None:
    for view in (dashboard, data):
        response = view(_request(query))
        assert response.status_code == 400
        assert "no-store" in response.headers["Cache-Control"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("days", "count", "first", "last"),
    [(1, 24, "03:00", "02:00"), (7, 7, "27.12", "02.01"), (30, 30, "04.12", "02.01")],
)
@override_settings(NOVA_DEMO_DASHBOARD=True)
def test_utc_buckets_omit_old_and_future_rows(days: int, count: int, first: str, last: str) -> None:
    start = (
        _NOW.replace(minute=0, second=0) - timedelta(hours=23)
        if days == 1
        else _NOW.replace(hour=0, minute=0, second=0) - timedelta(days=days - 1)
    )
    _trade("excluded-start", start - timedelta(microseconds=1))
    _trade("included-start", start, risk=True)
    _trade("included-end", _NOW, side="SELL")
    _trade("excluded-future", _NOW + timedelta(microseconds=1))
    with timezone.override("America/Montevideo"), CaptureQueriesContext(connection) as queries:
        result = _payload(_request(f"?days={days}"))
    assert len(queries) == 1
    assert result["as_of"] == "2026-01-02T02:37:19Z" and result["days"] == days
    assert result["total"] == 2 and result["buys"] == result["sells"] == result["high_risk"] == 1
    series = result["series"]
    assert len(series) == count
    assert series[0] == {"label": first, "total": 1, "high_risk": 1}
    assert series[-1] == {"label": last, "total": 1, "high_risk": 0}
    assert all(item["total"] == item["high_risk"] == 0 for item in series[1:-1])


@pytest.mark.django_db
@override_settings(NOVA_DEMO_DASHBOARD=True)
def test_aggregates_exclude_identifiers_and_keep_quote_currencies_separate() -> None:
    _trade("private-reference", _NOW, price="0.1", risk=True)
    _trade("second", _NOW, price="0.2", side="SELL")
    _trade("third", _NOW, symbol="BTC/USD", price="10", side="SELL")
    _trade("fourth", _NOW - timedelta(days=1), symbol="ETH/USDC", price="0.01", risk=True)
    result = _payload(_request())
    assert set(result) == {
        "days",
        "as_of",
        "total",
        "buys",
        "sells",
        "high_risk",
        "turnover",
        "series",
        "symbols",
        "metrics",
    }
    assert "private" not in json.dumps(result)
    assert result["total"] == 4 and result["buys"] == result["sells"] == result["high_risk"] == 2
    assert result["symbols"] == [
        {"symbol": "SOL/USDC", "total": 2, "high_risk": 1},
        {"symbol": "BTC/USD", "total": 1, "high_risk": 0},
        {"symbol": "ETH/USDC", "total": 1, "high_risk": 1},
    ]
    assert all(isinstance(row["amount"], str) for row in result["turnover"])
    assert [(r["currency"], Decimal(r["amount"])) for r in result["turnover"]] == [
        ("USD", Decimal("10")),
        ("USDC", Decimal("0.31")),
    ]


@pytest.mark.django_db
@override_settings(NOVA_DEMO_DASHBOARD=True)
def test_eight_most_frequent_pairs_without_truncating_totals() -> None:
    for i in range(10):
        _trade(str(i), _NOW, symbol=f"COIN{i}/USD")
    _trade("extra", _NOW, symbol="COIN9/USD", risk=True)
    result = _payload(_request())
    assert result["total"] == 11
    assert [r["symbol"] for r in result["symbols"]] == ["COIN9/USD", *[f"COIN{i}/USD" for i in range(7)]]


@pytest.mark.django_db
@override_settings(NOVA_DEMO_DASHBOARD=True)
def test_real_snapshot_has_numeric_values_and_fixed_point_turnover() -> None:
    _trade("tiny", _NOW, price="0.000000001")
    _trade("whole", _NOW, price="1000", symbol="ETH/USD")
    with patch("trades.dashboard.timezone.now", return_value=_NOW):
        response = data(_request())
    assert isinstance(response, JsonResponse)
    payload = json.loads(response.content)
    assert {"requests", "p95_ms"} <= payload["metrics"].keys()
    assert all(type(v) in (int, float) for v in payload["metrics"].values())
    assert payload["turnover"] == [{"currency": "USD", "amount": "1000"}, {"currency": "USDC", "amount": "0.000000001"}]


@pytest.mark.django_db
@override_settings(NOVA_DEMO_DASHBOARD=True)
def test_last_hour_groups_pairs_of_minutes() -> None:
    _trade("start", _NOW.replace(minute=36, second=0) - timedelta(minutes=58))
    _trade("middle", _NOW - timedelta(minutes=1))
    _trade("end", _NOW)
    result = _payload(_request("?minutes=60"))
    assert result["minutes"] == 60 and result["total"] == 3
    assert len(result["series"]) == 30
    assert result["series"][0]["label"] == "01:38"
    assert result["series"][-1] == {"label": "02:36", "total": 2, "high_risk": 0}


@pytest.mark.django_db
@pytest.mark.postgresql
def test_lab_snapshot_is_reproducible_and_rolls_back() -> None:
    from scripts.demo_report import DESTINATION, render
    from trades.models import LedgerBook

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL exact NUMERIC lab")
    assert render() == DESTINATION.read_text(encoding="utf-8")
    assert not LedgerBook.objects.exists()


@override_settings(NOVA_DEMO_DASHBOARD=True)
def test_demo_capacity_table_matches_saved_client_measurements() -> None:
    measurements = Path(__file__).resolve().parents[1] / "docs" / "measurements"
    before = json.loads((measurements / "ingest-before.json").read_text(encoding="utf-8"))
    after = json.loads((measurements / "ingest-after.json").read_text(encoding="utf-8"))
    page = dashboard(_request()).content.decode()
    assert 'id="capacity-test"' in page
    runs = {"before": before["runs"]["peak"], **{key: after["runs"][key] for key in ("peak", "repeat", "headroom")}}
    for name, run in runs.items():
        row = re.search(rf'<tr data-run="{name}">(.*?)</tr>', page, re.DOTALL)
        assert row is not None
        assert f"{run['seconds']} с" in row[1]
        assert re.findall(r"<td [^>]*>([^<]*)</td>", row[1]) == [
            f"{run['rate']}/с",
            f"{run['success']:,} / {run['total']:,}".replace(",", " "),
            f"{run['codes'].get('503', 0):,}".replace(",", " "),
            f"{run['successful_rps']:.4f}".replace(".", ","),
            f"{run['p95']} / {run['p99']} мс",
        ]
    assert after["complete"] and not after["passed"]
    assert after["peak_summary"]["passed_series"] == ["headroom"]
    assert "Общий критерий не выполнен" in page
    for name in ("peak", "repeat"):
        run = runs[name]
        assert run["late_successes"] == 1 and run["tail_only_shortfall"]
        assert f"{run['tail_ms']:.2f} мс".replace(".", ",") in page
    assert "1 000 из 1 000 · p95 16 мс" in page
    assert "4 364 из 6 000 · p95 941 мс" in page
    assert "1 636 запросов с кодом 503" in page


@pytest.mark.django_db
@override_settings(NOVA_DEMO_DASHBOARD=False)
def test_staff_dashboard_omits_lab_capacity_numbers() -> None:
    user = _staff(active=True, staff=True, permitted=True)
    page = dashboard(_request(user=user)).content.decode()
    assert 'id="capacity-test"' not in page and 'data-run="peak"' not in page
    assert "4 364 из 6 000" not in page and 'id="measure"' in page
