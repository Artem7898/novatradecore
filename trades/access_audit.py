"""Optional access receipts for API decisions. Do not record bodies, paths or JWTs."""

from collections.abc import Awaitable, Callable
from inspect import iscoroutinefunction
from typing import cast

from asgiref.sync import sync_to_async
from django.db import DatabaseError
from django.http import HttpRequest, HttpResponseBase, JsonResponse
from django.utils.crypto import salted_hmac
from django.utils.decorators import sync_and_async_middleware

from trades.models import AccessRecord
from trades.telemetry import correlation_id

_Sync = Callable[[HttpRequest], HttpResponseBase]
_Async = Callable[[HttpRequest], Awaitable[HttpResponseBase]]
_ACTIONS = {"/api/v1/trades/ingest/": "v1.ingest", "/api/v2/trades/": "v2.list"}


def _tag(label: str, value: str) -> str:
    return salted_hmac("api-access." + label, value, algorithm="sha256").hexdigest()


def record(request: HttpRequest, response: HttpResponseBase) -> HttpResponseBase:
    from trades.api.security import current_access

    access = current_access(request)
    try:
        AccessRecord.objects.create(
            action=_ACTIONS[request.path_info],
            actor=_tag("client", access.subject) if access else "",
            tenant=_tag("tenant", access.tenant) if access else "",
            status=response.status_code,
            correlation_id=correlation_id(),
        )
    except DatabaseError:
        # Write may have committed already. A retry must use the original event key.
        return JsonResponse({"error": "Access journal unavailable"}, status=503)
    return response


@sync_and_async_middleware
def ActionMiddleware(get_response: _Sync | _Async) -> _Sync | _Async:
    if iscoroutinefunction(get_response):
        async_handler = cast(_Async, get_response)

        async def dispatch_async(request: HttpRequest) -> HttpResponseBase:
            result = await async_handler(request)
            if request.path_info in _ACTIONS:
                return await sync_to_async(record)(request, result)
            return result

        return dispatch_async
    handler = cast(_Sync, get_response)

    def dispatch(request: HttpRequest) -> HttpResponseBase:
        response = handler(request)
        return record(request, response) if request.path_info in _ACTIONS else response

    return dispatch
