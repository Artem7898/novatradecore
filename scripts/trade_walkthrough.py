"""Replay fictional fills through Django's HTTP handlers in a fresh, in-memory process."""

import argparse
import json
import logging
import os
import secrets
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import django
import structlog
from django.conf import settings
from django.core.management import call_command
from django.test import Client

WRITE = "/api/v1/trades/ingest/"
READ = "/api/v2/trades/"
SOURCE = "demo-exchange"
SYMBOL = "SOL/USDC"
TRADES: tuple[dict[str, str], ...] = (
    dict(exchange_id=SOURCE, symbol=SYMBOL, trade_id="demo-001", side="BUY", quantity="10", price="150.25"),
    dict(exchange_id=SOURCE, symbol=SYMBOL, trade_id="demo-002", side="SELL", quantity="4", price="155"),
    dict(exchange_id=SOURCE, symbol=SYMBOL, trade_id="demo-004", side="BUY", quantity="8000", price="150"),
)


def _run() -> dict[str, Any]:
    if settings.configured:
        raise RuntimeError("Запустите сценарий отдельной командой из корня проекта.")
    policy = {
        "tenants": {"demo": {"exchanges": [SOURCE], "limit": 100}},
        "clients": {"walkthrough": {"tenant": "demo", "scopes": ["trades:write", "trades:read"]}},
    }
    # Never inherit deployment settings, API keys or database/cache connections.
    env = {
        "PYTHON_DOTENV_DISABLED": "1",
        "DJANGO_SETTINGS_MODULE": "config.settings.test",
        "TEST_DATABASE_ENGINE": "sqlite",
        "NOVA_ACCESS_POLICY": json.dumps(policy),
    }
    with patch.dict(os.environ, env, clear=True):
        django.setup()
        db = settings.DATABASES["default"]
        if db["ENGINE"] != "django.db.backends.sqlite3" or db["NAME"] != ":memory:":
            raise RuntimeError("Для демонстрации разрешена только SQLite в памяти.")
        structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
        token = secrets.token_urlsafe(36)
        settings.INGEST_API_TOKENS = {"walkthrough": token}
        call_command("migrate", interactive=False, verbosity=0)
        client = Client(headers={"Authorization": f"Bearer {token}"})
        return _steps(client)


def _steps(client: Client) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    buy, sell, high = TRADES
    examples = [
        ("buy", "Запишите покупку", buy, 201, "Сохраните UUID сделки из поля id."),
        ("sell", "Запишите продажу", sell, 201, "У второго исполнения свой trade_id."),
        ("replay", "Повторите покупку", buy, 200, "Сервер вернул исходный UUID. Второй записи нет."),
        (
            "conflict",
            "Измените цену с тем же ключом",
            dict(buy, price="151"),
            409,
            "Проверьте исходный отчёт. Цена первой покупки сохранилась.",
        ),
        (
            "invalid",
            "Проверьте нулевое количество",
            dict(buy, trade_id="demo-003", quantity="0"),
            422,
            "Количество должно быть больше нуля. Запись отклонена.",
        ),
        (
            "risk",
            "Проверьте крупную сделку",
            high,
            201,
            "Объём выше 1 000 000 USDC. Сделка записана с флагом высокого риска.",
        ),
    ]
    for key, title, payload, status, note in examples:
        response = client.post(WRITE, payload, content_type="application/json", secure=True)
        if response.status_code != status:
            raise RuntimeError(f"Шаг {key} вернул HTTP {response.status_code}, ожидался {status}.")
        steps.append(
            dict(
                id=key,
                title=title,
                method="POST",
                path=WRITE,
                request=payload,
                status=response.status_code,
                response=response.json(),
                note=note,
            )
        )
    query = {"exchange_id": SOURCE, "symbol": SYMBOL}
    history = client.get(READ, query, secure=True)
    if history.status_code != 200:
        raise RuntimeError(f"История недоступна. HTTP {history.status_code}.")
    page = history.json()
    count = len(page["items"])
    if count != 3 or page["next_cursor"] is not None or steps[0]["response"]["id"] != steps[2]["response"]["id"]:
        raise RuntimeError("Не удалось подтвердить число сделок и повтор записи.")
    steps.append(
        dict(
            id="history",
            title="Сверьте историю",
            method="GET",
            path=READ,
            request=query,
            status=history.status_code,
            response=page,
            note="В истории три сделки. Повтор и ошибки не добавили строк.",
        )
    )
    return {"mode": "sqlite-memory", "steps": steps, "count": count}


def _money(value: str) -> str:
    return f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",")


def _print(report: dict[str, Any]) -> None:
    print("NovaTradeCore · Учёт исполненных сделок · SOL/USDC")
    print("Учебные данные в памяти. Заявки на биржу не отправляются.")
    print(f"Запись исполнений  ·  POST {WRITE}")
    for index, step in enumerate(report["steps"], 1):
        data, result = step["request"], step["response"]
        print(f"\n{index}. {step['title']}  ·  HTTP {step['status']}")
        if step["method"] == "GET":
            print(f"   GET {READ}")
            for item in result["items"]:
                print(
                    f"   {item['trade_id']}  {item['side']:<4}  {Decimal(item['quantity']).normalize():f} SOL  ·  {_money(item['notional'])} USDC"
                )
        else:
            print(f"   {data['trade_id']}  {data['side']}  {data['quantity']} SOL × {data['price']} USDC")
            if "error" in result:
                print(f"   {result['error']}")
            else:
                risk = result["risk"]
                print(f"   Объём {_money(result['notional'])} USDC  ·  риск {int(Decimal(risk['risk_score']))}/100")
                print(f"   id  {result['id']}")
        print(f"   {step['note']}")
    print("\nДемонстрация завершена. После выхода учебная база исчезнет.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Учёт исполненных сделок без подключения к бирже.")
    parser.add_argument("--json", action="store_true", help="Вывести запросы и ответы в формате JSON.")
    args = parser.parse_args()
    report = _run()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print(report)


if __name__ == "__main__":
    main()
