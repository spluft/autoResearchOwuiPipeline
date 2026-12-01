# Evals: Open WebUI «Авто Режим» (nd-router.auto)

Golden-сет из 10 кейсов (`queries.json`) + раннер `run_evals.py` (stdlib-only)
против `POST /api/chat/completions` на `http://192.168.1.203:30333`.

Пайп проверяется по маркерам: план-бриф DR содержит `[[DR-PLAN]]` (и скрытый
`DRQ:`), финальный DR-отчёт — строки `support pass`, `ledger=`, `citation pass`.

## Быстрый старт

```bash
cd evals
python3 run_evals.py                      # ТОЛЬКО quick-кейсы (дёшево, безопасный дефолт)
python3 run_evals.py --yes-costly         # все кейсы, включая DR-отчёты (см. «Что дорого»)
python3 run_evals.py --case math-simple   # один кейс
python3 run_evals.py --model nd-router.auto --base-url http://192.168.1.203:30333
python3 run_evals.py --list               # список кейсов и тегов
```

Ключ API: `--key-file` (по умолчанию
`/opt/data/profiles/spluft/cache/scratch/dr-research/.eval_key`). Если ключ
протух (`401 session expired`) — вставьте новый ключ в `api_key` таблицы
`openwebui_db` (см. `scratch/dr-research/get_key.py` как образец) и обновите файл.

## Что дорого

Полный DR-отчёт (двухраундовые кейсы с `expect_report`) запускает support/citation
проходы с веб-поиском и **жжёт месячный бюджет поиска**. Такие кейсы помечены
тегом `costly` и по умолчанию НЕ запускаются — нужен `--yes-costly`.
Кейсы, где проверяется только роутинг/план (`quick`), поиска почти не тратят.
Таймаут запроса 1200 с (как в probe6), 1 ретрай на сетевые ошибки.

## Вывод

Таблица `case | status | latency | len | reasons`. В `reasons` — конкретные
нарушенные ассерты (отсутствует план/маркеры отчёта, `ledger=0`, вышел за
min/max_len, запрещённая строка). Код возврата: 0 если всё PASS, иначе 1.

## Baseline: промоушен и сравнение

```bash
python3 run_evals.py --baseline            # промоутнуть текущий прогон в baseline.json
python3 run_evals.py --compare             # дельты по latency/len/pass; exit 1 при
                                           # регрессии pass->fail или median latency +50%
```

`--baseline` пишет `evals/baseline.json` (latency/len/passes по каждому кейсу)
и мержит с существующим — прогон только quick не затирает costly-записи.
Промоутить baseline стоит сразу после зелёного прогона на известной хорошей
версии пайпа (например, после выката канарейки). Для честного сравнения гоняйте
`--compare --yes-costly`, если в baseline есть costly-кейсы, иначе дельты будут
только по quick-подмножеству.

## Как добавлять кейсы

1. Отредактируйте `queries.json` → `cases[]`:
   - `id` — уникальный; `tags` — `quick` ИЛИ `costly` (+ `routing`/`dr-flow`/`override`);
   - `messages_mode` — `single` или `two_round` (второй раунд шлёт `confirm_word`
     как ответ на план-бриф);
   - `asserts`: `expect_dr_plan`/`expect_report` (bool, `null` = не проверять),
     `min_len`/`max_len` (по финальному тексту), `must_contain`/`must_not_contain`
     (регистронезависимо), `ledger_gt_zero` (регулярка `ledger=(\d+)`, >0).
2. Дешёвые роутинг-проверки — в `quick`; всё, где DR доходит до отчёта — в `costly`.
3. Проверьте синтаксис: `python3 -c "import json;json.load(open('queries.json'))"`
   и `python3 run_evals.py --case <new-id>`.
