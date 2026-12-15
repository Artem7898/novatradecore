"""Single-threaded, read-only viewer for the three trade walkthrough examples."""

import logging
import os
from collections.abc import Iterable
from unittest.mock import patch
from wsgiref.simple_server import make_server
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

import django
import structlog
from django.conf import settings
from django.core.management import call_command
from django.core.wsgi import get_wsgi_application

from scripts.trade_walkthrough import TRADES

_PATHS = frozenset({"/", "/dashboard/", "/dashboard/data/", "/dashboard/solana/", "/health/live/", "/health/ready/"})
_ENV = {
    "PYTHON_DOTENV_DISABLED": "1",
    "DJANGO_SETTINGS_MODULE": "config.settings.test",
    "TEST_DATABASE_ENGINE": "sqlite",
    "NOVA_DEMO_DASHBOARD": "true",
    "NOVA_DEMO_RPC": "false",
    "NOVA_OUTBOX_ENABLED": "false",
    "NOVA_ACCESS_AUDIT": "false",
    "NOVA_PG_INSERT": "false",
}


def _read_only(app: WSGIApplication) -> WSGIApplication:
    def serve(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        path = environ.get("PATH_INFO")
        if path not in _PATHS:
            start_response("404 Not Found", [("Content-Length", "0")])
        elif environ.get("REQUEST_METHOD") == "GET":
            return app(environ, start_response)
        elif path == "/dashboard/solana/" and environ.get("REQUEST_METHOD") == "POST":
            # The dashboard maps 403 to its explicit "RPC disabled" message.
            start_response("403 Forbidden", [("Content-Length", "0")])
        else:
            start_response("405 Method Not Allowed", [("Allow", "GET"), ("Content-Length", "0")])
        return []

    return serve


def build_app() -> WSGIApplication:
    if settings.configured:
        raise RuntimeError("Запустите демонстрацию в отдельном процессе.")
    with patch.dict(os.environ, _ENV, clear=True):
        django.setup()
        db = settings.DATABASES["default"]
        if db["ENGINE"] != "django.db.backends.sqlite3" or db["NAME"] != ":memory:":
            raise RuntimeError("Для демонстрации разрешена только SQLite в памяти.")
        settings.INGEST_API_TOKENS = {}
        settings.ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
        structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))

        from django.db import connection

        from trades.schemas.requests import TradeSchemaIn
        from trades.services.ingest_trade import IngestTradeService

        call_command("migrate", interactive=False, verbosity=0)
        service = IngestTradeService()
        for example in TRADES:
            service.persist(TradeSchemaIn.model_validate(example))
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA query_only=ON")
        return _read_only(get_wsgi_application())


def main() -> None:
    # Keep the SQLite connection and the Django WSGI handler on the same thread.
    with make_server("127.0.0.1", 8042, build_app()) as server:
        print("Панель с тремя учебными сделками · http://127.0.0.1:8042/dashboard/ · Ctrl+C для остановки", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
