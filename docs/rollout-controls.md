# Включение стратегий и хранение котировок

Используйте два отдельных локальных файла SQLite. [RolloutStore](../trades/controls/rollout.py) принимает решения о допуске стратегии, [QuoteStore](../trades/controls/retention.py) хранит временные ряды bid и ask. Оба модуля работают на стандартной библиотеке Python 3.12 или 3.13. Им не нужны миграции Django. У каждого файла свой идентификатор SQLite. Передавайте новые пути в существующем каталоге или файлы, созданные соответствующим модулем.

## Флаг, канареечный выпуск и переключение blue/green

Пример создаёт временную конфигурацию. Для использования между запусками выберите постоянный путь на локальном диске.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from trades.controls.rollout import RolloutStore, bucket

with TemporaryDirectory() as directory:
    file = Path(directory) / "flags.sqlite"
    flags = RolloutStore(file)
    assert not flags.decide("trend", "account-42").allowed
    first = flags.configure(
        "trend",
        enabled=True,
        active="blue",
        canary_bps=500,
        actor="ops",
        reason="pilot",
        expected_revision=0,
    )
    assert bucket("trend", "account-42") == 2062
    assert flags.decide("trend", "account-42").color == "blue"
    flags.configure(
        "trend",
        enabled=True,
        active="blue",
        canary_bps=2500,
        actor="ops",
        reason="expand",
        expected_revision=first,
    )
    assert flags.decide("trend", "account-42").color == "green"
    flags.configure("trend", enabled=True, active="green", actor="ops", reason="promote")
    stop = flags.halt(actor="ops", reason="delayed feed")
    assert RolloutStore(file).decide("trend", "account-42").reason == "halted"
    flags.resume(actor="ops", reason="feed restored", expected_revision=stop)
    flags.configure("trend", enabled=True, active="blue", actor="ops", reason="rollback")
    assert flags.decide("trend", "account-42").color == "blue"
    print([(change.revision, change.action, change.reason) for change in flags.history()])
```

- Каждая запись `configure` полностью задаёт состояние стратегии. Неизвестная или отключённая стратегия получает отказ. Без явных значений выбираются `active="blue"` и `canary_bps=0`. При `enabled=False` ни одна группа не получает допуска.
- Вход функции распределения состоит из имени стратегии, нулевого байта и стабильного идентификатора владельца в UTF-8. Первые восемь байт SHA-256 интерпретируются как целое число в порядке big-endian по модулю 10 000. Группа с номером строго меньше `canary_bps` получает противоположный цвет. При 500 это целевые 5 % групп. Фактическая доля заявок зависит от активности владельцев.
- `halt` запрещает новые допуски всех стратегий до явного `resume`, включая стратегии, изменённые во время остановки. После возобновления действуют последние конфигурации. Ошибка чтения SQLite возвращает отказ `controls_unavailable`.
- Каждое изменение добавляет в журнал глобальную ревизию, время Unix в наносекундах, оператора, причину и параметры. Параметр `expected_revision` сравнивается с последней ревизией всего файла под блокировкой SQLite. При `stale_revision` перечитайте `history()` до следующей попытки. Возврат к прежней конфигурации оформляйте новой записью.
- [Симулятор OMS](../trades/controls/oms.py) вызывает [проверку](../trades/controls/gate.py) при создании заявки и резервировании отправки. В журнал заявки попадают ревизия и цвет. Запуск процессов разных версий и маршрутизация сетевого трафика остаются за оператором. Уже разрешённая отправка может завершиться после остановки. Для существующих заявок доступны отдельные действия отмены и сверки.

## Архивирование и восстановление

`Quote` в этом примере содержит пару bid и ask для конкретной площадки. В модуле [market](market-controls.md) используется отдельная модель цены mark, index или last. Образец охватывает оба хранилища котировок, рабочее и восстановленное.

```python
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from trades.controls.retention import Quote, QuoteStore

with TemporaryDirectory() as directory:
    root = Path(directory)
    store = QuoteStore(root / "quotes.sqlite")
    point = Quote("SOL/USDC", "paper", 1_700_000_000_000_000_000, Decimal("150.000000000000000001"), Decimal("150.10"))
    assert store.append(point)
    assert not store.append(point)
    cutoff = point.ts_ns + 1
    archive = root / "quotes-001.jsonl"
    store.set_hold(point.symbol, True, actor="reviewer", reason="open case")
    assert store.active_holds() == (point.symbol,)
    assert store.archive(archive, before_ns=cutoff, actor="ops") is None
    store.set_hold(point.symbol, False, actor="reviewer", reason="case closed")
    receipt = store.archive(archive, before_ns=cutoff, actor="ops")
    assert receipt and receipt.count == 1
    assert store.query(point.symbol) == []
    recovered = QuoteStore(root / "recovered.sqlite")
    assert recovered.restore(archive, expected_sha256=receipt.sha256, actor="ops") == 1
    assert recovered.query(point.symbol, start_ns=point.ts_ns, end_ns=cutoff) == [point]
    assert recovered.restore(archive, expected_sha256=receipt.sha256, actor="ops") == 0
```

1. `append` различает наблюдения по тройке «символ, площадка, наносекунды Unix». Равные десятичные значения с разными конечными нулями считаются повтором. Иные цены для того же ключа дают `quote_conflict`. Цены положительны, bid не превышает ask. Хранятся до 20 целых и 18 дробных знаков без преобразования в float.
2. `query` возвращает данные из полуоткрытого интервала `[start_ns, end_ns)` по времени и площадке. Фильтр `venue` необязателен. Запись и чтение допускают поступление точек вне хронологического порядка.
3. Ответственный за данные задаёт дату отсечения в соответствии с [правилами хранения](governance.md). Автоматического удаления по таймеру нет. Юридический запрет на удаление (legal hold) действует на все площадки и будущие точки символа. Фиксируйте запрет до запуска архивирования. Изменения запрета и архивирование сериализованы. Учёт ранее созданных внешних копий остаётся за оператором.
4. Один вызов `archive` выбирает до 10 000 самых старых доступных точек строго раньше `before_ns`. При пустой выборке возвращается `None`. Повторяйте с новым именем файла до завершения. Существующие файлы не перезаписываются.
5. В транзакции записи создаётся JSONL версии 1. После заголовка идут массивы `[symbol,venue,ts_ns,bid,ask]` с ценами в виде строк. Выполняются `fsync`, повторное чтение, проверка SHA-256, порядка, формата и равенства исходным точкам. Только после этого цены исключаются из рабочего ряда. В базе остаются ключи и хеши для дедупликации. Размер файла SQLite автоматически не уменьшается.
6. Сохраните хеш из квитанции в доверенном месте отдельно от архива. `history()` содержит события запрета, архивирования и восстановления. После сбоя до фиксации может остаться файл без записи в журнале. Сначала сверьте журнал и рабочий ряд. Если операция не завершилась, повторите её с новым именем.
7. `restore` проверяет хеш из квитанции и формат, затем загружает точки одной транзакцией. Конфликт отменяет всю загрузку. Можно вернуть цены в исходный ряд или проверить восстановление в новом файле. Архив содержит только точки, поэтому для переноса журнала и запретов нужна также резервная копия исходной базы.

Файлы рассчитаны на один узел. Решения и журналы не реплицируются между машинами. Параметр `actor` передаёт вызывающее приложение. Управление доступом, независимое хранение журнала и защита копий остаются ответственностью оператора. Контрольная сумма проверяет соответствие доверенной квитанции. Она сама по себе не устанавливает автора данных.

## Проверка

```bash
uv run --frozen pytest -q tests/test_rollout_controls.py tests/test_retention_controls.py --no-cov
```
