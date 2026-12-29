"""Run the non-streaming ingest view and its Django middleware on one worker thread."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from time import perf_counter
from typing import IO, Any

from django.core import signals
from django.core.exceptions import RequestAborted
from django.core.handlers.asgi import ASGIHandler, get_script_prefix
from django.core.handlers.base import BaseHandler
from django.http import HttpResponseBase, JsonResponse
from django.urls import set_script_prefix

from trades.telemetry import observe_ingest_overload

Message = Mapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


class IngestApplication:
    """Use Django's request, URL resolution, middleware and response encoding unchanged."""

    def __init__(self, default: ASGIHandler, workers: int) -> None:
        self.default = default
        self.handler = BaseHandler()
        self.handler.load_middleware(is_async=False)
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ingest")
        self.slots = asyncio.Semaphore(workers)
        # Bound uploads and queued bodies even if the ASGI server has no limit.
        self.max_pending = 64
        self.pending = 0

    def close(self) -> None:
        self.pool.shutdown(wait=True)

    def _process(self, scope: dict[str, Any], body: IO[bytes]) -> HttpResponseBase:
        # The worker owns all request resources even if its ASGI caller is canceled.
        with body:
            set_script_prefix(get_script_prefix(scope))
            response: HttpResponseBase | None = None
            try:
                signals.request_started.send(sender=ASGIHandler, scope=scope)
                request, error = self.default.create_request(scope, body)
                if request is None:
                    if error is None:
                        raise RuntimeError("missing_django_response")
                    response = error
                else:
                    response = self.handler.get_response(request)
                if response.streaming:
                    raise RuntimeError("ingest_requires_buffered_response")
                return response
            finally:
                if response is None:
                    signals.request_finished.send(sender=ASGIHandler)
                else:
                    # Buffered response bytes stay available after Django releases the
                    # request and returns its thread-local database connection.
                    response._handler_class = ASGIHandler  # pyright: ignore[reportAttributeAccessIssue]
                    response.close()

    async def _acquire(self, receive: Receive) -> bool:
        """Drop disconnected requests in the queue. Once started, a transaction owns its slot."""
        if not self.slots.locked():
            return await self.slots.acquire()

        grant = asyncio.create_task(self.slots.acquire())
        disconnected = asyncio.ensure_future(receive())
        claimed = False
        try:
            await asyncio.wait((grant, disconnected), return_when=asyncio.FIRST_COMPLETED)
            if disconnected.done():
                # After the final body frame the only valid message is http.disconnect.
                disconnected.result()
                return False
            claimed = grant.result()
            return claimed
        finally:
            disconnected.cancel()
            if not grant.done():
                grant.cancel()
            elif not claimed and not grant.cancelled() and grant.result():
                # Cancellation and a newly available slot can arrive on the same tick.
                self.slots.release()

    async def _admit(self, receive: Receive) -> IO[bytes] | None:
        self.pending += 1
        try:
            body = await self.default.read_body(receive)
            try:
                if await self._acquire(receive):
                    return body
            except BaseException:
                body.close()
                raise
            body.close()
            return None
        except RequestAborted:
            return None
        finally:
            self.pending -= 1

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("path") != "/api/v1/trades/ingest/"
            or scope.get("method") != "POST"
            or get_script_prefix(scope)
        ):
            await self.default(scope, receive, send)
            return
        if self.pending >= self.max_pending:
            started = perf_counter()
            busy = JsonResponse({"error": "Ingest queue full"}, status=503, headers={"Retry-After": "1"})
            # This rejection never enters Django's telemetry middleware.
            observe_ingest_overload(perf_counter() - started)
            await self.default.send_response(busy, send)
            return
        body = await self._admit(receive)
        if body is None:
            return
        try:
            loop = asyncio.get_running_loop()
            context = copy_context()
            task = loop.run_in_executor(self.pool, lambda: context.run(self._process, scope, body))
        except BaseException:
            self.slots.release()
            body.close()
            raise
        task.add_done_callback(lambda _: self.slots.release())
        response = await asyncio.shield(task)
        await self.default.send_response(response, send)
