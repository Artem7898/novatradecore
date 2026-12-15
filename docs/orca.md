# Проверка одного обмена Orca Whirlpools

[Декодер](../trades/adapters/orca.py) проверяет отдельно взятую инструкцию `swap` или `swap_v2` по сохранённому ответу Solana RPC. Входом служит объект `result` метода `getTransaction` с `encoding=json`. Для записи из `getBlock` добавьте к объекту транзакции поля `slot` и `blockTime` блока. Поддержаны прямые и вложенные вызовы (CPI).

## Воспроизведение без сети

Запустите из корня репозитория с Python 3.12 или 3.13.

```bash
python -m pytest -q tests/test_orca.py
python - <<'PY'
import json
from pathlib import Path
from trades.adapters.orca import PROGRAMS, decode
from trades.adapters.solana_instructions import instructions

for path in sorted(Path("tests/fixtures/solana").glob("orca_*.json")):
    tx = json.loads(path.read_bytes())
    for ix in instructions(tx):
        if ix.program in PROGRAMS:
            leg = decode(ix)
            print(path.name, ix.outer, ix.inner, leg.amount_in, leg.amount_out)
PY
```

Две [записи](../tests/fixtures/solana/) взяты из публичных блоков Solana mainnet-beta, запрос `getBlock` с `commitment=finalized`, `encoding=json`, `maxSupportedTransactionVersion=1`. Столбец «Позиция» отсчитывается с нуля в массиве транзакций блока. Внешняя и внутренняя инструкции также нумеруются с нуля. Суммы указаны в минимальных единицах токена.

| Файл и исходная транзакция | Слот | Позиция | Внешняя / внутренняя | Вход | Выход |
|---|---:|---:|---|---:|---:|
| [orca_swap.json](https://explorer.solana.com/tx/46yyLsVp34XDWyVKrgNWfnLkN4KCpBSfob9Bef2CtAhoTx1B6maHRDb2Ct6fjjGUnJLZxsmui8LYvboq4fwHkzei) | 408200000 | 1575 | 2 / прямая | 2000000000 WSOL | 172818910 USDC |
| [orca_swap_v2.json](https://explorer.solana.com/tx/4fRpUdY1KT9EgmDiE7cosxFhYKnKsPFmpqxFgNjUWjMVmv3z93RZjbMk5FFzpzvScvj24FTFMZoARJfhTJKW4JDW) | 448700000 | 1828 | 4 / 0 | 217738025 USDC | 2013875281 WSOL |

## Условия приёма

Проверка ограничена [одним пулом WSOL/USDC](https://api.orca.so/v2/solana/pools/Czfq3xZZDmsdGdUyrNLtRhGc47cXcZtLG4crryfu44zE). Идентификаторы закреплены в модуле. Сетевой доступ в декодере отсутствует.

| Роль | Адрес |
|---|---|
| Программа Orca Whirlpools | `whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc` |
| Пул | `Czfq3xZZDmsdGdUyrNLtRhGc47cXcZtLG4crryfu44zE` |
| Хранилище A, WSOL, 9 знаков | `EUuUbDcafPrmVTD5M6qoJAoyyNbihBhugADAxRMn5he9` |
| Хранилище B, USDC, 6 знаков | `2WLWEuKDgkDUccTpbwYp1GToYktiSB1cXvreHUwiSUVP` |
| Oracle | `FoKYKtRpD25TKzBMndysKpgPqbj8AdLXjfpYHXn9PGTX` |

1. Общий разбор отклоняет неуспешные транзакции, разрешает индексы ключей с учётом загруженных адресов и выделяет поддерево вызова.
2. Декодер сверяет программу, восьмибайтовый дискриминатор Anchor, поля данных, роли счетов, адреса пула, oracle и двух хранилищ. Для [swap](https://github.com/orca-so/whirlpools/blob/main/programs/whirlpool/src/instructions/swap.rs) требуется 11 счетов. Для [swap_v2](https://github.com/orca-so/whirlpools/blob/main/programs/whirlpool/src/instructions/v2/swap.rs) требуются 15 основных счетов, включая mint обоих токенов и Memo. Допускается одна группа от одного до трёх дополнительных TickArray. При отсутствии группы допустимы `00` и обнаруженный в исторических данных вариант `00 00 00 00`.
3. Проверяются два непосредственных перевода SPL Token, их порядок, полномочия, направление, счета и целые суммы. У прямого вызова полномочия на списание сверяются со списком подписантов. При CPI вызывающая программа может подписывать от имени своего PDA.
4. Оба хранилища должны существовать до и после операции. Их владельцем служит пул. Изменения балансов должны в точности совпасть с входом и выходом. Для заданного входа проверяются максимальный расход и минимальное поступление. Для заданного выхода проверяются максимальный расход и запрошенный объём выдачи. [Частичное исполнение](https://github.com/orca-so/whirlpools/blob/main/programs/whirlpool/src/manager/swap_manager.rs) учитывается по фактическим переводам. При заданном выходе без явного ограничения цены он должен быть исполнен полностью.

Для чужой программы возвращается ошибка `unsupported_program`, для другой инструкции Orca — `unsupported_instruction`. Несогласованные счета, пределы или переводы отклоняются с `invalid_account_layout`. Общий разбор может вернуть более конкретную ошибку до вызова декодера.

## Ограничения и проверочный срез

Результат `Leg` описывает вход и выход пула. Это один участок возможного маршрута. Из него нельзя вывести итог по кошельку пользователя, комиссии всего маршрута или P&L. Повторное использование одного хранилища в других инструкциях может изменить суммарную дельту и привести к отказу. Содержимое TickArray, соответствие каждого TickArray его PDA и расчёт цены из состояния ликвидности не проверяются. Переводы Token-2022, transfer hooks и другие пулы не входят в этот режим.

Локальное воспроизведение не подтверждает подлинность исходного ответа RPC, подписи, кластер или текущую финальность. Декодер самостоятельно не присваивает `chain_verified=true`.

При разработке дополнительно проверены 670 исторических транзакций из выборок B и D ранее подготовленного сравнения. В 60 целевых вызовах (21 прямой и 39 вложенных) направление и обе суммы совпали с независимым разбором хранилищ и событием `Traded` из той же записи. Остальные 610 не дали принятого обмена (280 неуспешных, 329 без целевого вызова, один с несовместимыми дельтами хранилищ). Это результат на выбранном срезе. В репозитории воспроизводятся два примера из таблицы и негативные тесты. Для повторения полного среза нужен исходный архив сравнения.
