"""Replay the dashboard's saved Solana examples and optionally recheck one via RPC."""

import json
import sys
from pathlib import Path
from time import perf_counter
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from trades import solana_verify, telemetry
from trades.adapters.solana import as_object, reject_constant, unique_fields
from trades.dashboard import allowed

_SOURCE_EXAMPLES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "solana"
_DIRECTORY = _SOURCE_EXAMPLES if _SOURCE_EXAMPLES.is_dir() else Path(sys.prefix) / "share" / "novatradecore" / "solana"
_NAMES = (
    "orca_swap",
    "orca_swap_v2",
    "raydium_cpmm",
    "raydium_clmm",
    "raydium_clmm_v2",
    "meteora_dlmm_orca",
    "meteora_swap2",
    "jupiter_route",
    "jupiter_route_v2",
    "jupiter_shared_accounts_route",
    "jupiter_shared_accounts_route_v2",
)
_LIMIT_KEY = "dashboard:solana:rpc"
_MAX_BODY = 1024


def _load(name: str) -> dict[str, Any] | None:
    if name not in _NAMES:
        return None
    try:
        raw = (_DIRECTORY / f"{name}.json").read_text(encoding="utf-8")
        tx: object = json.loads(raw, object_pairs_hook=unique_fields, parse_constant=reject_constant)
        report = solana_verify.replay(tx)
    except (OSError, ValueError, RecursionError):
        return None
    if type(report.get("slot")) is not int or type(report.get("block_time")) is not int:
        return None
    if not isinstance(report.get("signature"), str):
        return None
    return {"name": name, **report}


def _admit() -> JsonResponse | None:
    # One atomic counter for every visitor and every fixture. Redis shares it
    # between workers. Increments keep the initial 60-second expiry.
    try:
        count = 1 if cache.add(_LIMIT_KEY, 1, timeout=60) else cache.incr(_LIMIT_KEY)
    except Exception:
        return JsonResponse({"error": "cache_unavailable"}, status=503)
    if count > 6:
        return JsonResponse({"error": "rate_limited"}, status=429, headers={"Retry-After": "60"})
    return None


@never_cache
@require_http_methods(["GET", "POST"])
@csrf_protect
def examples(request: HttpRequest) -> JsonResponse:
    """Never accept user-provided transactions, slots, signatures, URLs or paths."""
    if not allowed(request):
        return JsonResponse({"error": "forbidden"}, status=403)
    if request.GET:
        return JsonResponse({"error": "invalid_request"}, status=400)
    if request.method == "GET":
        return JsonResponse({"examples": [item for name in _NAMES if (item := _load(name)) is not None]})
    if getattr(settings, "NOVA_DEMO_RPC", False) is not True:
        return JsonResponse({"error": "rpc_disabled"}, status=403)
    if request.content_type != "application/json":
        return JsonResponse({"error": "invalid_content_type"}, status=415)
    body = request.read(_MAX_BODY + 1)
    if len(body) > _MAX_BODY:
        return JsonResponse({"error": "request_too_large"}, status=413)
    try:
        payload = as_object(
            json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant)
        )
    except (ValueError, RecursionError):
        return JsonResponse({"error": "invalid_request"}, status=400)
    name = payload.get("name")
    if set(payload) != {"name"} or not isinstance(name, str):
        return JsonResponse({"error": "invalid_request"}, status=400)
    saved = _load(name)
    if saved is None:
        return JsonResponse({"error": "unknown_example"}, status=404)
    blocked = _admit()
    if blocked is not None:
        return blocked

    # All entries are historical. Their age does not measure live ingestion lag.
    with telemetry.span("rpc"):
        start = perf_counter()
        report = solana_verify.verify(saved["signature"], expected_slot=saved["slot"])
        telemetry.observe_rpc(perf_counter() - start, bool(report["chain_verified"]))
    return JsonResponse({"name": name, **report})
