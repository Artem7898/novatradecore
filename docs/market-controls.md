# Инструменты и проверка цены заявки

[Модуль market](../trades/controls/market.py) проверяет параметры заявки по справочнику инструментов и снимку котировок. Это локальный расчёт для симулятора. Вызывающий код передаёт цены, расписание, состояние площадки и время проверки. Модуль не подключается к бирже или поставщику котировок.

## Проверка одного инструмента

Запустите из корня проекта на Python 3.12 или 3.13. Для примера достаточно стандартной библиотеки.

```python
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from trades.controls.market import Instrument, MarketData, Quote, ReferenceData, valid_price

at = datetime(2026, 7, 6, 14, 0, tzinfo=UTC)
refs = ReferenceData(
    [
        Instrument(
            venue="paper",
            symbol="SOL/USDC",
            venue_symbol="SOLUSDC",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("0.01"),
            multiplier=Decimal("1"),
            taker_fee_bps=Decimal("5"),
            maker_fee_bps=Decimal("-1"),
        )
    ]
)
instrument = refs.resolve("paper", "SOLUSDC")
price, quantity = Decimal("150.25"), Decimal("10")
instrument.validate_order(price, quantity, at)
market = MarketData(
    instrument.venue,
    instrument.symbol,
    mark=Quote(Decimal("149"), at - timedelta(seconds=31)),
    index=Quote(Decimal("150"), at - timedelta(seconds=2)),
    last=Quote(Decimal("150.05"), at),
)
reference = valid_price(instrument, price, market, at)
assert reference.source == "index" and reference.fallback
assert reference.price == Decimal("150")
assert instrument.notional(price, quantity) == Decimal("1502.50")
assert instrument.fee(price, quantity) == Decimal("0.75125")
assert instrument.fee(price, quantity, maker=True) == Decimal("-0.15025")
```

Здесь `mark` старше 30 секунд. Следующая по приоритету цена `index` получена две секунды назад. При допуске 100 базисных пунктов разрешены цены от 148,50 до 151,50 USDC включительно, если они кратны шагу 0,05.

## Справочник и расчёты

- `resolve(venue, venue_symbol)` ищет точную пару с учётом регистра. Обратный поиск `canonical(venue, symbol)` использует единый код инструмента в верхнем регистре. В пределах площадки оба ключа должны быть однозначны. Между площадками один код может иметь разные шаги цены и объёма.
- `validate_order` проверяет состояние площадки, расписание, положительную цену и количество. Цена должна быть кратна `tick_size`, количество контрактов кратно `lot_size`. Автоматического округления нет.
- Передавайте конечные `Decimal` с максимум 20 целыми и 18 дробными разрядами. Для линейного контракта сумма равна `price × quantity × multiplier`. Комиссия равна этой сумме, умноженной на ставку в базисных пунктах и делённой на 10 000. Методы возвращают точные значения в валюте котировки. Округление до единиц расчёта площадки и конвертация в USD остаются у вызывающего кода.
- Taker-ставка лежит в пределах 0–10 000 б.п. Для maker допускается отрицательная ставка до −10 000 б.п., означающая возврат части комиссии. В `fee` по умолчанию применяется taker-ставка. Функции суммы и комиссии проверяют кратность, но не проверяют время торгов.
- `venue_state` по умолчанию равен `open`. Состояния `halted`, `maintenance` и `closed` запрещают новые заявки. Состояние должно совпадать для всех инструментов одной площадки в одном справочнике. Для смены условий передайте обновлённый справочник.

## Календарь

По умолчанию торги доступны круглосуточно в UTC. Для будней с 09:30 до 16:00 по Нью-Йорку создайте календарь и передайте его в `Instrument(calendar=...)`.

```python
from datetime import date, time

from trades.controls.market import TradingCalendar

calendar = TradingCalendar(
    timezone="America/New_York",
    weekdays=frozenset(range(5)),
    opens_at=time(9, 30),
    closes_at=time(16),
    holidays=frozenset({date(2026, 12, 25)}),
)
```

Часовые пояса IANA требуют установленной базы часовых поясов. Ноль означает понедельник. Часы открытия и закрытия задавайте в местном времени без `tzinfo`. Открытие включается, закрытие исключается. `closes_at=None` означает конец суток. Сессия через полночь принадлежит дате начала. Праздник закрывает календарные сутки и отменяет сессию, начинающуюся в этот день. Биржевые выходные и сокращённые сессии автоматически не загружаются.

## Источник и свежесть цены

`Quote` хранит положительную цену и время получения в UTC. Используйте время с часовым поясом. Для неоднозначного местного времени при переводе часов задайте `fold` либо передайте UTC. Несуществующее местное время отклоняется.

`MarketData.select` последовательно рассматривает `mark`, `index` и `last`. Возвращается первое доступное наблюдение возрастом не более `max_age` включительно. По умолчанию это 30 секунд. С `fallback=False` разрешён только `mark`. Устаревшие и отсутствующие источники пропускаются. Встреченная при выборе котировка из будущего вызывает ошибку. Результат содержит цену, источник, время наблюдения и возраст.

`valid_price` проверяет площадку, инструмент, сессию и шаг цены. Затем проверяет отклонение от одной выбранной цены по формуле `abs(price − reference) × 10 000 ≤ reference × collar_bps`. Допуск по умолчанию равен 100 б.п. Нарушение границы не вызывает перехода к следующему источнику. Возраст и корректность метки времени не доказывают достоверность поставщика. Проверку количества выполняйте отдельно через `validate_order`.

При отказе обработайте `ValueError`. Например, `off_tick` и `off_lot` требуют сверки сетки, `missing_market_data` и `stale_market_data` требуют обновления котировок, а `price_outside_collar` означает выход за допустимое отклонение.

Проверка без сетевых запросов выполняется командой `uv run --frozen pytest -q tests/test_market_controls.py`.
