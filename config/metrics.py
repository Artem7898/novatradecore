"""Optional pull endpoint. Disabled until a dedicated scraper credential is set."""

from secrets import compare_digest

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.http import require_GET


@require_GET
def metrics(request: HttpRequest) -> HttpResponse:
    from trades.telemetry import metrics_text

    token: str = settings.NOVA_METRICS_TOKEN
    if len(token) < 32:
        return HttpResponse(status=404)
    header = request.headers.get("Authorization", "").encode()
    if not compare_digest(header, ("Bearer " + token).encode()):
        return HttpResponse(status=401)
    return HttpResponse(
        metrics_text(), content_type="text/plain; version=0.0.4; charset=utf-8", headers={"Cache-Control": "no-store"}
    )
