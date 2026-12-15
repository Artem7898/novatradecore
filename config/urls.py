from django.conf import settings

# Django's helper exposes an untyped default view in its third-party stub.
from django.conf.urls.static import static  # pyright: ignore[reportUnknownVariableType]
from django.contrib import admin
from django.urls import include, path
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.generic import RedirectView

from config.health import live, ready
from config.metrics import metrics
from trades.api.v2 import list_trades
from trades.dashboard import dashboard, data
from trades.solana_demo import examples

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="dashboard")),
    path("dashboard/", ensure_csrf_cookie(dashboard), name="dashboard"),
    path("dashboard/data/", data, name="dashboard_data"),
    path("dashboard/solana/", examples, name="dashboard_solana"),
    path("metrics/", metrics, name="metrics"),
    path("health/live/", live, name="health_live"),
    path("health/ready/", ready, name="health_ready"),
    path("admin/", admin.site.urls),
    path("api/v1/trades/", include("trades.api.v1")),
    path("api/v2/trades/", list_trades, name="list_trades"),
]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
