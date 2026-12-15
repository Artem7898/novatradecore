"""Read-only staff views for UTC trade activity and process metrics."""

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import TypedDict, cast

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDay, TruncHour, TruncMinute
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from trades.models import Trade
from trades.telemetry import snapshot


class _Group(TypedDict):
    bucket: datetime
    symbol: str
    quote_currency: str
    total: int
    buys: int
    high_risk: int
    turnover: Decimal


def _demo() -> bool:
    return getattr(settings, "NOVA_DEMO_DASHBOARD", False) is True


def allowed(request: HttpRequest) -> bool:
    """Allow authorized active staff, plus anonymous readers in the isolated demo."""
    user = cast(User | AnonymousUser, request.user)
    if user.is_anonymous:
        return _demo()
    return user.is_authenticated and user.is_active and user.is_staff and user.has_perm("trades.view_trade")


def _days(request: HttpRequest) -> int | None:
    if not request.GET:
        return 7
    if len(request.GET) == 1 and request.GET.getlist("minutes") == ["60"]:
        return 0
    days = request.GET.getlist("days")
    if len(request.GET) != 1 or len(days) != 1 or days[0] not in {"1", "7", "30"}:
        return None
    return int(days[0])


def _groups(start: datetime, end: datetime, hourly: bool, *, minutes: bool = False) -> Iterator[_Group]:
    # One grouped query keeps every chart on the same database snapshot.
    truncate = TruncMinute if minutes else (TruncHour if hourly else TruncDay)
    rows = (
        Trade.objects.filter(created_at__gte=start, created_at__lte=end)
        .order_by()
        .values("symbol", "quote_currency", bucket=truncate("created_at", tzinfo=UTC))
        .annotate(
            total=Count("id"),
            buys=Count("id", filter=Q(side="BUY")),
            high_risk=Count("id", filter=Q(is_high_risk=True)),
            turnover=Sum("notional"),
        )
        .iterator(chunk_size=1000)
    )
    return cast(Iterator[_Group], rows)


def _amount(value: Decimal) -> str:
    whole, _, fraction = format(value, "f").partition(".")
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if fraction else whole


def _summary(days: int, now: datetime) -> dict[str, object]:
    hourly = days == 1
    count = 24 if hourly else days
    step = timedelta(hours=1) if hourly else timedelta(days=1)
    current = now.replace(hour=now.hour if hourly else 0, minute=0, second=0, microsecond=0)
    minutes = days == 0
    if minutes:
        count = 30
        step = timedelta(minutes=2)
        current = now.replace(minute=now.minute // 2 * 2, second=0, microsecond=0)
    first = current - step * (count - 1)
    buckets = [first + step * i for i in range(count)]
    totals: Counter[datetime] = Counter()
    risks: Counter[datetime] = Counter()
    pairs: Counter[str] = Counter()
    pair_risks: Counter[str] = Counter()
    turnover: dict[str, Decimal] = {}
    buys = 0
    with localcontext() as ctx:
        # The stored product has up to 40 digits. Allow room for accumulation.
        ctx.prec = 64
        for row in _groups(first, now, hourly, minutes=minutes):
            bucket, symbol, currency = row["bucket"], row["symbol"], row["quote_currency"]
            if minutes:
                bucket = bucket.replace(minute=bucket.minute // 2 * 2)
            buys += row["buys"]
            totals[bucket] += row["total"]
            risks[bucket] += row["high_risk"]
            pairs[symbol] += row["total"]
            pair_risks[symbol] += row["high_risk"]
            turnover[currency] = turnover.get(currency, Decimal(0)) + row["turnover"]
    total = totals.total()
    return {
        **({"minutes": 60} if minutes else {"days": days}),
        "as_of": now.isoformat().replace("+00:00", "Z"),
        "total": total,
        "buys": buys,
        "sells": total - buys,
        "high_risk": risks.total(),
        "turnover": [{"currency": code, "amount": _amount(turnover[code])} for code in sorted(turnover)],
        "series": [
            {
                "label": bucket.strftime("%H:%M" if hourly or minutes else "%d.%m"),
                "total": totals[bucket],
                "high_risk": risks[bucket],
            }
            for bucket in buckets
        ],
        "symbols": [
            {"symbol": name, "total": pairs[name], "high_risk": pair_risks[name]}
            for name in sorted(pairs, key=lambda name: (-pairs[name], name))[:8]
        ],
    }


@never_cache
@require_GET
def dashboard(request: HttpRequest) -> HttpResponse:
    if not allowed(request):
        return HttpResponse(status=403)
    if _days(request) is None:
        return HttpResponse(status=400)
    return render(request, "trades/dashboard.html", {"demo": _demo()})


@never_cache
@require_GET
def data(request: HttpRequest) -> JsonResponse:
    if not allowed(request):
        return JsonResponse({"error": "forbidden"}, status=403)
    days = _days(request)
    if days is None:
        return JsonResponse({"error": "invalid_days"}, status=400)
    payload = _summary(days, timezone.now().astimezone(UTC))
    payload["metrics"] = snapshot()
    return JsonResponse(payload)
