# Сверка обмена Meteora DLMM

[Декодер](../trades/adapters/meteora.py) проверяет одну инструкцию `swap` или `swap2` с заданной суммой входа. Он возвращает `Leg` с идентификатором `meteora_dlmm`, адресом пула, mint обоих токенов, числом десятичных знаков и целыми суммами в минимальных единицах. При обмене через агрегатор вызов описывает только соответствующий участок маршрута.

## Запуск без сети

Из корня проекта выполните команды в настроенном окружении Python 3.12 или 3.13.

```bash
python -m pytest -q tests/test_meteora.py --no-cov
python - <<'PY'
import json
from pathlib import Path
from trades.adapters.meteora import PROGRAMS, decode
from trades.adapters.solana_instructions import instructions

for name, outer, inner in [
    ("meteora_dlmm_orca", 3, 7),
    ("meteora_swap2", 2, 3),
    ("jupiter_shared_accounts_route_v2", 2, 7),
    ("jupiter_shared_accounts_route_v2", 2, 11),
]:
    tx = json.loads(Path(f"tests/fixtures/solana/{name}.json").read_bytes())
    ix, = (i for i in instructions(tx) if i.program in PROGRAMS and (i.outer, i.inner) == (outer, inner))
    leg = decode(ix)
    print(name, leg.input_mint, leg.amount_in, leg.output_mint, leg.amount_out)
PY
```

## Происхождение примеров

В [каталоге данных](../tests/fixtures/solana/) сохранены объекты в формате `result` метода `getTransaction` с кодировкой `json`. Все номера инструкций и позиций отсчитываются с нуля. Сокращения mint в таблице служат только для чтения. В [тестах](../tests/test_meteora.py) закреплены полные адреса пулов и токенов.

| Запись и подпись в Explorer | Слот | Внешняя / внутренняя | Вход | Выход |
|---|---:|---|---:|---:|
| [meteora_dlmm_orca.json](https://explorer.solana.com/tx/eEWaGsbRPoiD36Xf3epzSMmdtXX36va76b13YfsDV3ncsxQHBTjC68zZ8mbzFXTNWy3n3qKUAHjgHBconX4Gu1i) | 438873646 | 3 / 7 | 2738183783 `4sWN…` | 81555062 USDC |
| [meteora_swap2.json](https://explorer.solana.com/tx/2QtpPSAqmnsP9AA1MjCuFoUXtkuBSRTJqVHXCgXCYbesMP8t2Y8qTnN3zP2K2rQcxSUJfwb4WFHwp7eqTHc3kiep) | 481200000 | 2 / 3 | 497750000 WSOL | 8816456 `DJTu…` |
| [jupiter_shared_accounts_route_v2.json](https://explorer.solana.com/tx/567ykRbTNCaN9f2q3oYUVK3VEm33A4pnBvkeP3vhpDw2aNXcrtwSWxSZNoopFBPD5wgNBcom9wwfkdD6GW6Uuqoh) | 415700000 | 2 / 7 | 2303955 `KMNo…` | 531149 WSOL |
| Та же транзакция Jupiter | 415700000 | 2 / 11 | 1155328 WSOL | 6095481 `SKRb…` |

В первой записи использован объект `cases[1].rpc` из [исторической выборки sol-parser-sdk-nodejs](https://github.com/0xfnzero/sol-parser-sdk-nodejs/blob/33afc827322d80d8c5aced4583986a95912cf395/src/fixtures/signed_dex_replay_20261009.json). Транзакция преобразована из Base64 в JSON с помощью `@solana/web3.js`. Два других объекта извлечены из сохранённых ответов Solana mainnet-beta `getBlock` с `commitment=finalized`, позиции 75 и 366 соответственно. К ним добавлены `slot` и `blockTime` блока. Каждый из четырёх результатов в тестах дополнительно сопоставляется с суммами и направлением события `Swap` из той же транзакции.

## Условия и ограничения

1. Программа `LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo`, дискриминаторы и позиции счетов заданы по [IDL Meteora](https://github.com/MeteoraAg/dlmm-sdk/blob/1532e540db41ac405dbf4c5bb2ddfceaa1f98ff1/idls/dlmm.json). После фиксированной части нужен хотя бы один счёт массива ценовых интервалов. Для `swap2` поддержан только пустой вектор дополнительных групп счетов.
2. Два перевода SPL должны быть непосредственными дочерними вызовами с ожидаемыми программами, счетами и полномочиями. Допускается наблюдаемый порядок одного или двух вызовов DLMM для событий. В прямой инструкции полномочия на списание сверяются с подписантами. Вложенный вызов может использовать PDA агрегатора.
3. Проверяются mint, десятичные знаки, владелец каждого хранилища и изменение его баланса между двумя снимками. Списание должно совпасть с заданным входом, выдача должна достигать минимального выхода. Промежуточный счёт маршрута может иметь нулевое итоговое изменение. Временный счёт WSOL может отсутствовать на обоих снимках.
4. Для `swap` поддерживается классический SPL Token. Для `swap2` допускается также Token-2022. Возвращаются суммы переводов. Комиссии Token-2022 у получателя не рассчитываются. Переводы с hooks, отдельная выплата host fee, частичное исполнение, заданный выход и повторное использование хранилища с другой суммарной дельтой выходят за рамки проверки.

Сверка не восстанавливает состояние ценовых интервалов или oracle, не выводит PDA хранилищ и не проверяет содержимое событий в рабочем декодере. Подпись, источник данных и финальность локальным разбором не подтверждаются. Для другой программы возвращается `unsupported_program`, для неизвестной инструкции — `unsupported_instruction`, для несовместимых счетов и сумм — `invalid_account_layout`.
