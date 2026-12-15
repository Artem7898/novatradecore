# Офлайн-проверка обменов Raydium

[Декодер](../trades/adapters/raydium.py) читает одну инструкцию Raydium из сохранённого ответа Solana RPC. Функция `instructions(result)` принимает объект `result` метода [getTransaction](https://solana.com/docs/rpc/http/gettransaction) с кодировкой `json`. Декодер возвращает один `Leg` с адресом пула, токенами и суммами в минимальных единицах. В одной транзакции может быть несколько таких обменов.

## Запуск из корня проекта

```bash
python - <<'PY'
import json
from pathlib import Path
from trades.adapters.raydium import PROGRAMS, decode
from trades.adapters.solana_instructions import instructions

for path in sorted(Path("tests/fixtures/solana").glob("raydium*.json")):
    result = json.loads(path.read_text(encoding="utf-8"))
    for ix in instructions(result):
        if ix.program in PROGRAMS:
            print(path.name, ix.outer, ix.inner, decode(ix))
PY
```

## Примеры из mainnet

| Файл | Слот и транзакция | Инструкция | Вход → выход в минимальных единицах |
|---|---|---|---|
| [raydium_clmm.json](../tests/fixtures/solana/raydium_clmm.json) | [481914833](https://explorer.solana.com/tx/2Ma887Hc83NqqbmLbZCKYteH8jtdkSNatsFcvm3wyUpH1cwYVYfYyz6GVLQM55FPTx2ZLgnSC31oCPpeQzB9m1H) | CLMM `swap` | 8582023 USDC → 154079401 WSOL |
| [raydium_clmm_v2.json](../tests/fixtures/solana/raydium_clmm_v2.json) | [481914859](https://explorer.solana.com/tx/42ScFLTk1YSZdBiigSCFz8wpk8xurpiqG3ZQVK75N8YNsXv1GU8UwJ11vD81qnXBUvR5Fe3BNzbcZhoePc9AovTu) | CLMM `swap_v2` | 379275626 USDC → 6809205301 WSOL |
| [raydium_cpmm.json](../tests/fixtures/solana/raydium_cpmm.json) | [438881024](https://explorer.solana.com/tx/4v27ccyrAgpCdCHLvjvn8smFn4Fb4HGcRVTSt952eNcF5jg5niA5bKRLPoGrzxXZdZULEZujgA5TXdESNbwmFYE8) | CPMM `swap_base_input`, три вызова | 851111 → 3788666, 636739 → 1163813842, 1163813842 → 2843080 |

Оба примера CLMM сохранены через публичный RPC mainnet с параметрами `commitment=finalized`, `maxSupportedTransactionVersion=1`. Пример CPMM взят из поля `cases[0].rpc` [публичного набора sol-parser-sdk-nodejs](https://github.com/0xfnzero/sol-parser-sdk-nodejs/blob/33afc827322d80d8c5aced4583986a95912cf395/src/fixtures/signed_dex_replay_20261009.json). Все пять обменов выполнены через вложенные вызовы программ (CPI) с фиксированной входной суммой. Проверки фиксированного выхода и вызова верхнего уровня в [тестах](../tests/test_raydium.py) используют искусственные изменения исходных инструкций.

## Сверка данных

- Декодер сопоставляет идентификатор программы mainnet, восьмибайтовый дискриминатор Anchor, длину данных и порядок счетов с исходниками Raydium для [CPMM](https://github.com/raydium-io/raydium-cp-swap/tree/3d69122790e97cd6aff24e8ba95940793773f58c/programs/cp-swap/src/instructions) и [CLMM](https://github.com/raydium-io/raydium-clmm/tree/6d7a0f82d2f293c553c69aaf943377367c6c4cc6/programs/amm/src/instructions).
- Внутри обмена должно быть ровно два непосредственных перевода SPL Token в порядке списания и выплаты. Для каждого проверяются адреса, полномочия, mint, число десятичных знаков и сумма. Для CPMM используется фиксированный адрес полномочий, для CLMM эту роль выполняет пул.
- Оба хранилища пула должны присутствовать в балансах до и после транзакции. Изменения их балансов за всю транзакцию должны точно совпадать с переводами этого шага. Промежуточный счёт маршрутизатора может использоваться повторно, а временный счёт WSOL может исчезнуть.
- Для фиксированного входа проверяются точная сумма списания и минимальная выплата. Для `swap_base_output` и фиксированного выхода CLMM проверяются максимальное списание и точная выплата.

## Ограничения

1. Поддерживаются классические переводы SPL Token и нулевой предел цены CLMM. Переводы Token-2022, дополнительные CPI внутри обмена, частичное исполнение и Raydium AMM v4 выходят за рамки декодера.
2. При повторном использовании хранилища пула в одной транзакции суммарное изменение его баланса может отличаться от суммы шага. В таком случае декодер отклоняет шаг. Входной счёт с известным владельцем требует совпадения владельца с плательщиком обмена.
3. Декодер проверяет согласованность сохранённого JSON. Он не загружает состояние пула, не выводит PDA, не проверяет содержимое tick arrays, подлинность подписей и финальность. Адреса конфигурации и наблюдений проверяются только структурно. Полученный результат описывает отдельный шаг без расчёта общего итога маршрута.

Запуск проверки в настроенной среде — `python -m pytest tests/test_raydium.py --no-cov`.
