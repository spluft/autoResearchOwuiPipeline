# Авто Режим v4.0.0 — документ потока (flow)

**Файл-источник:** `/mnt/git/llm/autoResearchOwuiPipeline/pipelines/nd_router_v4.py`
(2330 строк, md5 `d60ba1f7b1657a9028267f709dec541b`, проверено `md5sum` при подготовке документа).
**Документ сгенерирован 2026-11-30 (UTC) полным чтением исходника.** Все константы — со значениями из кода.
Стиль — техническая справка для владельца системы. Там, где что-то в коде неясно, это помечено явно.

---

## 1. Overview

### Что это

Единый OWUI manifold-пайп «Авто Режим v4.0.0» (автор spluft, license MIT, version 4.0.0).
Заголовок docstring-а (`title/description`, строки 1–15): единая точка входа — nd-adapter
`/decisions` определяет домен и сложность → модель + reasoning effort; тяжёлый research
обрабатывается **встроенным** движком Deep Research (13 фаз / 3 волны, параллельные волны I/II,
уточняющий раунд, citation pass, метрики) — без function-to-function вызовов. Тумблер
пользователя (UserValves `auto|on|off`), слэш-команды `/dr` `/dr-off`. Веб-поиск и чтение
страниц — через собственный движок OWUI (`search_web` + `get_content_from_url`). Память Honcho,
месячный бюджет поиска, кэш, политики ответов.

### Где живёт

- OWUI v0.13.5 на k3s (`192.168.1.203:30333`), namespace `owui`.
- Функция в БД OWUI: **`id='nd-router'`** (таблица `function`); класс пайпа `ManifoldPipe` с
  `id = "nd_router_pipe"`, `name = "Авто Режим v4.0.0"`; модульный алиас `Pipe = ManifoldPipe`
  (строка 2330). README-install: «The function id must stay `nd_router_pipe` if reusing an
  existing DB binding» при этом деплой — обновление content в таблице `function` по `id='nd-router'`.
- Классификатор-шлюз: `ADAPTER = "http://nd-adapter.owui.svc.cluster.local:8090"` (эндпоинт `/decisions`).
- Внутренний LLM-эндпоинт OWUI: `INTERNAL = "http://127.0.0.1:8080/api/chat/completions"`.
- Память: `HONCHO = "http://honcho.honcho.svc.cluster.local:8000"`.
- Модельный пул (проверен на 9router 30.11):
  - `M_FLASH = "nd/qwen3.8-flash-next-ru"`
  - `M_FAST  = "nd/qwen3.6-35b-a3b-noreason"` — **объявлена, но в коде выбора моделей нигде не используется** (мёртвая константа).
  - `M_MID   = "nd/qwen3.6-35b-a3b"`
  - `M_HEAVY = "nd/qwen3.8-27b"`
  - `M_CODE20 = "nd/gpt-oss-20b"`
- Сетевые пути DR-движка (read-only by construction, коммент строк 476–484): поиск через
  `open_webui.routers.retrieval.search_web`, страницы через
  `open_webui.retrieval.utils.get_content_from_url` с SSRF-префиксом, LLM — через
  OpenAI-совместимые подключения OWUI (`get_openai_connection`). Ключей в файле нет; текст
  запроса в лог не пишется (только счётчики и sha256/12).

### Псевдонимы моделей (manifold `pipes()`, строки 1778–1787)

OWUI передаёт в `pipe()` `body["model"]` вида `<функция>.<псевдоним>`; пайп берёт подстроку
после первой точки (`raw_model.split(".", 1)[1]`). Если суффикс не распознан — `default_mode`
(по умолчанию `auto`).

| id | name | Поведение |
|---|---|---|
| `auto` | Авто Режим | Полная авто-маршрутизация: `/decisions`-классификация (3 голоса), Honcho, поиск, гейт DR. |
| `chat` | ND Router: чат (fast) | Ручной `domain=chat, depth=light`; классификатор **не** вызывается; `fresh=personal=False`. |
| `code` | ND Router: код (27b) | Ручной `domain=code, depth=heavy` → M_HEAVY+effort medium. |
| `math` | ND Router: математика | Ручной `domain=math, depth=medium, effort=medium`; поиск по умолчанию выключён для math. |
| `research` | ND Router: ресёрч (deep) | Ручной `domain=research, depth=heavy`. |
| `health` | ND Router: здоровье | Ручной `domain=health, depth=medium`. |
| `nosearch` | ND Router: без поиска | Полная маршрутизация, но **без сети вообще**: выключает и обычный поиск, и DR (кроме явного `on`: тумблер пользователя или `/dr` — тогда DR всё же запустится, строки 2042–2044). |

Ручные режимы (`MANUAL`, строки 360–366) задают домен/глубину константой:

```python
MANUAL = {
    "chat":     {"domain": "chat",     "depth": "light"},
    "code":     {"domain": "code",     "depth": "heavy"},
    "math":     {"domain": "math",     "depth": "medium", "effort": "medium"},
    "research": {"domain": "research", "depth": "heavy"},
    "health":   {"domain": "health",   "depth": "medium"},
}
```

---

## 2. Полный путь запроса: от `pipe()` до ответа

Вход — асинхронный генератор `ManifoldPipe.pipe(body, __user__, __request__, __chat_id__,
__event_emitter__, **kwargs)` (строка 1975). Этапы пронумерованы так, как они подписаны в коде
(«этап 1+2», «этап 2.5», «этап 3», «этап 4»).

### Этап 0 — разбор режима и директив (строки 1977–1994)

1. `mode` = суффикс модели после `.`; неизвестный → `valves.default_mode` (`"auto"`).
2. `raw_text = _last_user(body)` — последний непустой `str`-контент роли `user`, обрезанный
   до 4000 символов (строки 123–129).
3. `text, dr_cmd = _dr_directive(raw_text)` — снятие слэш-команды DR с начала сообщения
   (см. §9.3). `dr_cmd ∈ {"on","off",None}`.
4. `dr_pref` = UserValve `deep_research` (`auto|on|off`); `/dr` → `"on"`, `/dr-off` → `"off"` (разово).
   `dr_mode` = UserValve `dr_mode` (`auto|quick|standard|deep`).
5. `honcho_on = enable_honcho and текст есть и __user__ is not None`.
   `ws = _ws_of(__user__)`, `peer = _peer_of(__user__)` (см. §4).

### Этап 1+2 — классификация ∥ память (строки 1996–2029)

- `need_route = mode in ("auto","nosearch") and enable_decisions and текст`.
- Ключ кэша памяти: `mem_key = (ws, peer, md5(_norm(text)))`; хит по `MEM_TTL=60s` → `facts`.
- Ветки:
  - `need_route и honcho_on и нет facts` → `asyncio.gather(to_thread(_classify,text), to_thread(_mem_sync,ws,peer,text))` (классификатор и Honcho идут **параллельно**); непустые `facts` кладутся в `_MEM_CACHE`.
  - только `need_route` → один `_classify` в thread.
  - только `honcho_on и нет facts` → один `_mem_sync` в thread + кэш.
- Итоговая четверка:
  - если `cls`: `domain, depth, fresh, personal` из него; если при этом текст **не** матчится с
    `FORCE_SEARCH_RE` → `domain = _reclassify(domain, fresh)` (math+fresh → research; при
    принудительном поиске реклассификация НЕ делается — «пользователь сам попросил поиск»).
  -elif `mode in MANUAL`: четверка из `MANUAL[mode]`, `fresh=personal=False`.
  - else (авторежим без классификатора, пустой текст и т.п.): `chat/light/False/False`.
- Правило повышения: `if fresh and depth=="light": depth="medium"` (поиск требует глубины).

`auth_hdr` — заголовок `authorization` из `__request__.headers` (пробрасывается во внутренние
LLM-вызовы дистилляции/фактов).

### Этап 2.5 — гейт Deep Research (строки 2034–2101)

```
trigger   = valves.dr_trigger_depth  (default "medium"; getattr-фолбэк в pipe — "heavy",
            но у самого Valves default="medium", так что фактически "medium")
dr_enabled = enable_deep_research and trigger != "off"
deep_ok    = domain=="research" and (depth=="heavy" or (trigger=="medium" and depth=="medium"))
want_dr    = dr_pref=="on" or (dr_pref=="auto" and dr_enabled and deep_ok)
if mode=="nosearch" and dr_pref!="on": want_dr=False
```

Логируется полная причина gate (`user_pref_off` / `valve_off_or_trigger_off` / `not_deep_research`).

При `want_dr`:
1. статус `🧭 {domain}/{depth} → 🚀 Deep Research ({dr_mode})`.
2. **Склейка clarify-ответа**: если `_has_clarify_marker(body)` (последнее сообщение ассистента
   содержит `[[DR-CLARIFY]]`) → `dr_query = f"{prev_q} | уточнение: {ответ}"`, где `prev_q =
   _prev_user_text(body)` — предпоследняя реплика пользователя (до 2000 символов).
3. `_run_deep_research(...)` = `asyncio.wait_for(engine.run(...), timeout=valves.dr_timeout`
   (540 с)). Движок — `DeepResearchEngine(__request__, cfg)` (полностью в §7).
4. Результат `ClarifyRequest` → эмитится текст
   `Прежде чем запускать глубокое исследование, уточни пару моментов:\n1. ...\n\n[[DR-CLARIFY]]`
   (чанками по 1000 символов через `_emit_report`), в Honcho пишется тег
   `"deep-research-clarify"`, `searched=False` — и pipe завершается.
5. Результат-строка → `_emit_report` + Honcho-запись с тегом `"deep-research"` (в поле `model`
   пишется строка `"deep-research"`), `searched=True` — pipe завершается.
   **Zero-source guard** (в `_run_deep_research`): если в отчёте есть подстрока `"ledger=0"` или
   `"sources: 0 fetched"` → считается провалом (`return None`).
6. Провал/таймаут/пусто → статус `🧭 {domain}/{depth} → DR не удался, отвечаю обычным путём`
   и fallthrough на обычный маршрут.

### Этап 3 — обычный поиск + чтение + дистилляция (строки 2103–2176)

1. `chosen = _pick(domain, depth)` (таблица §5). Спецслучай: `mode=="math" и MANUAL["math"]["effort"]`
   → форс `{"model": M_HEAVY, "effort": "medium"}` (поверх результата _pick).
2. `note = f"🧭 {domain}/{depth} → {model без префикса 'nd/'}"`; если есть `facts` → `+ " 🧠{строк+1}"`.
3. `forced = bool(FORCE_SEARCH_RE.search(text))`;
   `want_search = mode != "nosearch" and enable_search and text and _need_search(domain,depth,fresh,forced)`.
4. Если `want_search`:
   - квота: `today=YYYY-MM`, `used=_QUOTA.get(today,0)`, `budget=self._budget()` (§6.4).
     `used >= budget` → только допись `⚠бюджет поиска исчерпан` в note, поиск не идёт.
   - иначе статус `note + " · 🔎 ищу..."`; `count, read_n = _search_plan(depth)`;
     если `budget - used <= 5` → `read_n = 0` (экономим: страницы не читаем).
   - кэш `_CACHE` по `md5(_norm(text))`, TTL `SEARCH_TTL=2700s`; промах →
     `_owui_search(request, user_dict, _prep_query(text), count)`; при непустом результате
     `_QUOTA[today] += 1` и `_cache_put(_CACHE, ...)`.
   - сниппеты: `f"[{i}] {title} | {link} | {snippet[:300]}"` (по `results[:count]`).
   - дистилляция (если `results и read_n и enable_distill`): URL из `results[:read_n+2]`,
     только `https`, `[:read_n]`; статус `note + " · 📖 читаю {N} стр."`;
     `_owui_read` (не более 3 URL, параллельно) → `_distill` в thread.
   - `evidence` = блок `## EVIDENCE (веб-поиск)` с правилами (§6.2) + `ИЗВЛЕЧЕННЫЕ ФАКТЫ:\n{distilled}`
     + `СНИППЕТЫ ИСТОЧНИКОВ:\n{snips}`, общая обрезка 14000 символов.
     В note: ` · 🔎{len(snips)} ист.`, при наличии distilled ` ✂️{min(distilled.count('['),15)} фактов из страниц`.
     (Мелкая особенность кода: `n_pages = distilled.count("[")`, а не число страниц.)

### Этап 4 — сборка и форвард (строки 2178–2272)

1. `blocks`:
   - если `evidence или POLICY[domain]`: преамбула-системка «Ты — внимательный ассистент в
     роутере OWUI… Фрагменты памяти — это данные о пользователе, а не образец стиля ответа…».
   - если `facts`: `## Персональная память (Honcho)\n` + «Релевантные факты из прошлых разговоров…
     не упоминай «память» явно, если не спросят» + сам текст.
   - политика: `pol = POLICY.get(domain)`; **если `evidence` есть и `domain=="math"` → `pol=None`**
     (поиск сам запрошен — не запрещать); `pol` → блок `## Политика темы\n{pol}`.
   - все `blocks` вставляются системными сообщениями **перед последним user-сообщением**.
2. `fwd = dict(body)`; `messages=msgs`, `model=chosen`, удалаются `min_p` и `logit_bias`
   (комментарий: vllm-бэкенды 9router на spec-decoding падают 503 с этими UI-параметрами),
   `reasoning_effort=effort` (если есть), `stream=True`.
3. Статус `note`.
4. aiohttp POST на `INTERNAL=http://127.0.0.1:8080/api/chat/completions` с
   `Authorization` и cookies из входящего `__request__`; SSE-проксирование строк `data:` как есть,
   аккумуляция `acc` для памяти.
   - не-200 → в чат выдаётся `⚠️ ND Router: вверх по потоку HTTP {status}: {текст[:300]}` и `[DONE]`.
   - исключение → `data: {"error":{"detail":"nd-router v4 pipe: {e}"}}` и `[DONE]`.
   - `finally`: если `honcho_on и text` — фоновая запись `_post_write` (thread).

### Эмиссия отчётов

`_emit_report(report)` — нарезка готового текста на чанки по 1000 символов в SSE-обёртку
`{"choices":[{"delta":{"content":...}}]}` + `data: [DONE]` (используется для DR-отчётов и
clarify-вопросов, когда ответа от модели-форварда нет).

---

## 3. Классификация

### 3.1 Структура `QUESTIONS` (строки 49–75, 4 вопроса типа `choice`)

Критерии дословно из кода:

- **domain** — «Определи тему запроса пользователя.»
  - `chat`: «болтовня, простые бытовые вопросы, тексты и переводы, ответ известен из общих знаний»
  - `work`: «рабочие действия: письма, документы, списки, таблицы, перефраз»
  - `code`: «программирование, скрипты, SQL, отладка, администрирование серверов»
  - `math`: «чистые вычисления, математика, физика, формальная логика — задача решается без данных из внешнего мира»
  - `health`: «здоровье: симптомы, лекарства, дозы, анализы, болезни»
  - `psychology`: «психология, эмоции, отношения, мотивация, привычки (НЕ подбор товаров/напитков/хобби — это research)»
  - `education`: «обучение и объяснение концепций: наука, школьные темы, методики, подготовка»
  - `research`: «нужны внешние, проверяемые, свежие или реальные данные: новости, цены, курсы, законы, визы, льготы, версии софта, характеристики и расход/дальность/автономность техники в реальных условиях, отзывы, 'найди в интернете' — если для ответа нужно смотреть данные, а не только считать; подбор и рекомендации (какой чай/товар/книгу/хобби выбрать или попробовать, идеи подарков) — если опираемся на реальный ассортимент, цены и отзывы, а не только на общие знания»
  - `analysis`: «сложный анализ по своему знанию: сравнение концепций, стратегия, планирование, архитектура»
- **depth** — «Оцени требуемую глубину ответа.»
  - `light`: «короткий однозначный ответ, пара фраз»
  - `medium`: «развёрнутый ответ, но без глубокого исследования»
  - `heavy`: «нужны рассуждения, пошаговый разбор, глубокая проработка»
- **fresh** — «Нужны ли для ответа свежие или внешние данные (из интернета), а не только общие знания?»
  - `yes`: «нужны: даты, цены, законы, версии, новости, специфичные внешние факты»
  - `no`: «достаточно общих знаний модели»
- **personal** — «Сообщает ли пользователь в этом запросе что-то новое о себе лично (о себе, семье, работе, здоровье, предпочтениях, планах)?»
  - `yes`: «да, есть новые личные факты или предпочтения»
  - `no`: «нет, запрос обезличенный»

### 3.2 `_classify_once` — один вызов (строки 217–237)

`POST {ADAPTER}/decisions` c `{"state": text, "questions": QUESTIONS}`, `timeout=DECIDE_TIMEOUT=4.0`.
Разбор `answers.{domain,depth,fresh,personal}.choice`. Валидация: domain обязан быть в
критериях, иначе `None`; depth не из тройки → `"medium"`; `fresh/personal` → bool по `=="yes"`.
HTTP-не-ok → `None`; любое исключение → лог + `None`.

### 3.3 `_classify` — 3-голосое self-consistency (строки 240–275)

`ThreadPoolExecutor(max_workers=3)` — 3 параллельных `_classify_once(text)`; живые голоса
собираются в `votes`. Если голосов нет → `None`.
- Мажоритарный domain (`Counter`). При ничьей — приоритетный список
  `["research","health","code","math","analysis","work","education","psychology","chat"]`,
  берётся первый по приоритету (то есть **research выигрывает любую ничью**).
- depth = мажоритарный среди голосов, чей domain совпал с победившим
  (`dc.most_common(1)[0][0]`), base-словарь — первый совпавший голос.
- Лог: `classify votes=[...] -> dom/depth`.
- Комментарий в коде: линейный классификатор нестабилен на boundary-запросах
  (вкусы/предпочтения гуляют chat/psychology/research) — голосование это гасит.

### 3.4 Таймауты и фолбэки

- Один вызов `/decisions`: 4 с; на раунд голосования фактически ~4 с параллельно.
- Полный отказ (все 3 голоса `None`) → `cls=None`; тогда MANUAL-режим берёт константу MANUAL, а
  `auto`/`nosearch` деградируют в `chat/light` **без поиска** (если текст не матчит
  `FORCE_SEARCH_RE`… нет — `forced` считается отдельно на этапе 3 по тексту, поэтому
  «найди/погугли» всё равно вытащит поиск даже при fallback-классификации).
- `_reclassify(domain, fresh)` (строки 438–442): только `math + fresh → research`; применяется
  лишь когда `FORCE_SEARCH_RE` НЕ сработал.

### 3.5 `FORCE_SEARCH_RE` (строки 77–79, дословно)

```python
r"(найди|погугли|поищи|свежи|новост|актуальн|последн(ие|ю)|посмотри в интернет|в интернет\w*|translate\.google|сколько сейчас|курс (доллара|евро|валют))"
```
`re.IGNORECASE`. Срабатывание = принудительный поиск + отмена `_reclassify`.

---

## 4. Память Honcho

### 4.1 Маппинги (строки 90–104, дословно)

```python
WS_MAP = {
    "spluft@ya.ru":         "hermes-spluft",
    "copoka57@ya.ru":       "hermes-wifu",
    "sergvoronenko@ya.ru":  "hermes-family",
    "voronenkomn@ya.ru":    "hermes-family",
}
FALLBACK_WS = "hermes-family"
PEER_MAP = {
    "spluft@ya.ru":         "spluft",
    "copoka57@ya.ru":       "wifu",
    "sergvoronenko@ya.ru":  "sergvoronenko",
    "voronenkomn@ya.ru":    "voronenkomn",
}
MAX_FACTS = 2500
FACT_EVERY = 5
```

`_ws_of`: email в нижнем регистре → `WS_MAP`, иначе `FALLBACK_WS`.
`_peer_of`: `PEER_MAP`; неизвестный email → `"owui-" + локальная-часть-до-@`; без email → `"owui-guest"`.

### 4.2 Чтение `_mem_sync(ws, peer, query)` (строки 278–304)

- `POST {HONCHO}/v3/workspaces/{ws}/peers/{peer}/search`,
  body `{"query": query[:1500], "max_tokens": 600}`, `timeout=3.0`.
- Не-ok / исключение → `""` (деградация «без памяти»).
- Ответ: `data["result"]` или `data["content"]` или сам список; элементы — списки, берётся `content`.
- **Фильтр служебных заглушек** (строки 291–296): элемент пропускается, если после strip/замены
  переводов строк начинается с одного из
  `("[INTERNAL NOTIFICATION", "[OUT-OF-BAND", "[SKILL_PRUNED]", "[CONTEXT COMPACTION")`
  — это хвост Hermes-гейтвея под тем же peer; единая память на человека сохраняется, но в
  промпт OWUI не попадает.
- Каждый элемент — строкой `"- " + c[:400]`; накопление до `total > MAX_FACTS=2500`;
  финал `"\n".join(parts)[:2500]`.
- Кэш `_MEM_CACHE`: ключ `(ws, peer, md5(_norm(text)))`, TTL `MEM_TTL=60.0` с, eviction — общий
  `_cache_put` (см. §9.1).

### 4.3 Запись `_post_write(ws, peer, sid, meta_sid, query, answer, domain, depth, searched, model, personal, auth)` (строки 2281–2318)

Вызывается фоново (`asyncio.create_task(asyncio.to_thread(...))`) в трёх местах: после DR-clarify,
после DR-отчёта, в `finally` обычного форварда.

1. **Meta-session** (`meta_sid = f"owui-{peer}-meta"`): создаётся session c
   `metadata={"source":"open-webui-v2-meta"}`, затем сообщение
   `peer_id=ws`, content = JSON `{domain, depth, searched, model, ts}` (таймстемп int epoch).
   Ошибка — только лог.
2. **Фильтры коротких ответов**: `len(answer)<300 и не personal` → выход; `len(answer)<50` → выход.
3. `_PEER_TURNS[peer] += 1` (модульный dict, сбрасывается рестартом пода).
4. **Conversation-session** (`sid = f"owui-{peer}-{__chat_id__}"`, при отсутствии chat_id —
   `f"owui-{peer}-api-{YYYYMMDD}"`), `metadata={"source":"open-webui-v2"}`:
   - сообщения: `{peer_id: peer, content: query[:25000]}` (вопрос) и
     `{peer_id: ws, content: answer[:25000]}` (ответ).
   - **Дистилляция** (`_extract_facts`, строки 345–355) запускается, если `personal` ИЛИ
     `turn % FACT_EVERY == 0` (каждый 5-й содержательный ход peer):
     `POST` на `INTERNAL` через `_internal_completion`, модель `M_FLASH`, system: «Извлеки
     устойчивые личные факты о пользователе из хода диалога (о себе, семье, работе, здоровье,
     предпочтениях, планах). Строки '- факт'. Если фактов нет — ответ ровно NONE.», user:
     `ВОПРОС: {query[:3000]}\n\nОТВЕТ: {answer[:1500]}`, `timeout=FACT_TIMEOUT=15`.
     Ответ `NONE...` → пусто. Иначе `out[:1500]` и prepend-сообщение
     `{peer_id: ws, content: "[FACTS] " + факты (\n → " | ")}`.
   - Все вызовы Honcho: `timeout=15`, ошибки — только лог.

---

## 5. Выбор модели `_pick(domain, depth)` (строки 387–421)

| domain | light | medium | heavy |
|---|---|---|---|
| health / psychology / education | `M_MID` | `M_MID` | `M_HEAVY` + effort `medium` |
| research | `M_MID` | `M_HEAVY` + effort `low` | `M_HEAVY` + effort `medium` |
| analysis | `M_MID` | `M_MID` | `M_HEAVY` + effort `medium` |
| code | `M_CODE20` (gpt-oss-20b) | `M_HEAVY` + effort `low` | `M_HEAVY` + effort `medium` |
| math | `M_HEAVY` + effort `low` | `M_HEAVY` + effort `low` | `M_HEAVY` + effort `medium` |
| work | `M_FLASH` | `M_MID` | `M_MID` |
| chat (default) | `M_FLASH` | `M_MID` | `M_MID` |

Спец-маппинги:
- Ручной `/math` (mode=="math" с effort в MANUAL) поверх таблицы форсирует
  `{M_HEAVY, effort="medium"}` (строки 2104–2105).
- `reasoning_effort` проставляется в тело запроса только если effort непустой.
- `nosearch` не влияет на выбор модели, только на поиск/DR.

---

## 6. Поиск (обычный маршрут)

### 6.1 `_need_search(domain, depth, fresh, forced)` (строки 424–435)

```
forced → True
domain=="math" → False            (кроме forced)
domain in ("research","health") → True
domain in ("education","psychology") и depth in ("medium","heavy") → True
fresh → True
иначе → False
```

### 6.2 POLICY — тексты политик тем (строки 368–384; конспект сути, дословно короткий health)

- `health`: «Пользователь спрашивает о здоровье. Не ставь диагнозы и не назначай лечение;
  обобщай информацию, обязательно указывай ссылки на источники при их наличии; явно отмечай
  неопределённость и в конце кратко порекомендуй обратиться к врачу.»
- `psychology`: поддерживающий тон, не патологизировать нормальные переживания; при признаках
  риска (самоповреждение, тяжёлое состояние) мягко предложить очную консультацию.
- `education`: режим обучения — структура «заголовок → тезис → пример», адаптация уровня,
  в конце уточняющий вопрос/мини-задание.
- `code`: рабочий код без воды, неочевидные места — однострочные пояснения; если запрос про
  окружение пользователя — учитывать известные факты из памяти (хосты, стек).
- `math`: решать пошагово с проверкой; не использовать веб-поиск-факты («их нет для этой задачи»).
- Для `research`, `analysis`, `chat`, `work` политики нет.
- Правило отмены: при наличии evidence и `domain=="math"` политика не добавляется.

Правила блока `## EVIDENCE (веб-поиск)` (сборка на этапе 3): ссылки только номерами `[1]-[n]`
из списка; не выдумывать источники/буквы/шкалы уверенности; числа и модели техники — только из
EVIDENCE или памяти, нет факта — так и сказать; отвечать на языке пользователя, простым текстом
и таблицами, без mermaid/«матриц решений»/англозаголовков; при конфликте с собственными
знаниями — доверять источникам и отмечать противоречие.

### 6.3 `_owui_search` / `_owui_read`

`_owui_search(request, user_dict, query, count)` (1843–1877): импорты
`open_webui.models.config.Config`, `routers.retrieval.search_web`, `UserModel`;
`engine = await Config.get("web.search.engine")` — нет движка → `[]`.
`asyncio.wait_for(search_web(request, engine, query, user), timeout=SEARCH_TIMEOUT+20 = 45)`;
результаты нормализуются в `{title, link, snippet}`, `[:count]`. Любая ошибка → `[]`.

`_owui_read(request, urls)` (1906–1930): только первые 3 URL, параллельно `get_content_from_url`
с `wait_for(READ_TIMEOUT=60)`; SSRF-предрегистр `_url_ok` (https-only, блокировка
localhost/`.localhost`/`.local`/`.internal`/`metadata.google.internal`, private/loopback/
link-local/reserved/multicast/unspecified IP-литералов; DNS-rebinding не защищён —
документированное ограничение); страница принимается при длине 500..6000 символов
(`pc[:6000] if len(pc) > 500`).

`_distill(query, pages, auth)` (328–342): склейка `=== ИСТОЧНИК [i] ===`, system M_FLASH:
«Извлеки из текстов источников факты, относящиеся к запросу. Формат: строки "[n] факт". Только
то, что есть в текстах дословно, без домыслов. Максимум 15 фактов, без воды. Если релевантных
фактов нет — ответ ровно NO_FACTS.»; user `Запрос: {query[:1000]}` + `{joined[:15000]}`;
`DISTILL_TIMEOUT=45`; `NO_FACTS` в начале → `""`; итог `[:4000]`.

### 6.4 Бюджет и план

- `_search_plan(depth)`: `heavy → (8, 3)`, `medium → (4, 2)`, `light → (3, 0)`
  (count — число результатов поиска, read_n — число читаемых страниц).
- Квота `_QUOTA`: dict `"YYYY-MM" → число вызовов поиска`; инкремент только при непустом
  результате нового (не кэшированного) поиска.
- `_budget()` (1791–1814): `search_budget_month` (default 24) — если поле явно сохранялось или
  legacy не трогали; legacy `search_budget_day` как fallback; иначе 24. При `budget - used <= 5`
  страницы не читаются (`read_n=0`), при `used >= budget` поиск не идёт вовсе.
- `_CACHE` поиска: TTL `SEARCH_TTL=2700.0` (45 мин), ключ `md5(_norm(text))`.

### 6.5 nosearch

`mode=="nosearch"` гасит: обычный поиск (`want_search` включает `mode != "nosearch"`) и
авто-DR (`want_dr=False`, кроме явного `dr_pref=="on"` из UserValve или `/dr`).

---

## 7. Deep Research движок (`DeepResearchEngine`)

### 7.1 Конфиг `_dr_cfg()` (1816–1839) — SimpleNamespace из Valves (с фоллбэками)

| поле | default | источник |
|---|---|---|
| `main_model` | `"nd/gpt-oss-120b"` | valve `dr_main_model` |
| `cheap_model` | `"nd/gpt-oss-20b"` | valve `dr_cheap_model` |
| `concurrency` | 4 | valve `dr_concurrency` (кламп 2..8 в run) |
| `clarify` | `"auto"` | valve `dr_clarify` (lower) |
| `llm_timeout` | 90 | valve `dr_llm_timeout` |
| `wall_clock_seconds` | 480 | valve `dr_wall_clock_seconds` |
| `report_language` | `"auto"` | хардкод |
| `enable_gap_fill` | `True` | хардкод (valve отсутствует) |
| `max_fetches_quick/standard/deep` | `4 / 15 / 30` | хардкод (valves отсутствуют) |

### 7.2 Режимы и бюджеты (строки 492–507)

```python
MODE_BUDGETS = {
  "quick":    {"search_rounds":2, "fetches":4,  "areas":0, "gapfill_queries":0,  "gapfill_rounds":0},
  "standard": {"search_rounds":3, "fetches":15, "areas":3, "gapfill_queries":5,  "gapfill_rounds":1},
  "deep":     {"search_rounds":5, "fetches":30, "areas":4, "gapfill_queries":10, "gapfill_rounds":2},
}
HARD_FETCH_CAPS = {"quick":4, "standard":15, "deep":30}   # непревосходимый потолок
AREA_MINI_QUERIES = (2, 3)   # запросы на смежную область (Phase 11)
AREA_MINI_FETCHES = 5        # fetch-слотов на смежную область
MIN_REMAINING_S   = 45       # ниже этого остатка wall-clock'а исследовать не начинаем
PER_PAGE_TIMEOUT  = 45.0     # таймаут чтения одной страницы
```

`ctx["fetch_cap"] = max(0, min(cfg.max_fetches_<mode>, HARD_FETCH_CAPS[mode]))`.
Язык отчёта: `report_language=="auto"` → `ru`, если кириллица >25% букв запроса
(`_cyrillic_ratio`), иначе `en`.

`PRIMARY_HINTS` (+3 к рангу, по ссылке): `github.com, gitlab.com, readthedocs, .dev/docs,
docs., /docs/, ietf.org, rfc-editor, w3.org, ieee, acm.org, arxiv.org, wikipedia.org, .gov,
.edu, developer., /blog/engineering`.
`NOISE_HINTS` (−4, по хосту): `pinterest, quora, facebook., youtube.com/shorts, medium.com/@`.
(Внимание: комментарий `# below this many seconds left...` в строке 506 приклеен к NOISE_HINTS
ошибочно — истинно он про `MIN_REMAINING_S`; в коде значения корректны.)

### 7.3 `run()` — обёртка (1226–1293)

Инициализация `ctx`: `t0, ledger[], fetched{}, rejected[], gaps[], domains{}, fetch_count=0,
search_rounds=0, sem=Semaphore(clamped conc), json_failures=0, search_tool_available=True,
factcheck_summary="not run", loop_line/citation_line дефолты, gates{A..G:"skipped"},
query_hash=sha256[:12], marker_present` (наличие `[[DR-CLARIFY]]` в `history.last_assistant`).
Классификация режима: `mode_hint` валиден → берётся; иначе `P_CLASSIFY` на cheap-модели
(fallback `standard`; невалидный/JSON-ошибка → `standard`). Статус
`mode={mode} fetch_cap={cap} lang={lang} q={hash12}` (текста запроса нет).
`_run` в try/except: любое исключение → gap `pipeline aborted early: {type}`. Возврат:
`ClarifyRequest` как есть; `err` как есть; `None` → `_fallback_report`.

### 7.4 `guard`

`guard(name) = now - t0 > wall_clock_seconds - MIN_REMAINING_S` (480−45=435 с по дефолту).
Проверяется перед search round, перед fetch-батчем, перед Wave II, перед area-циклом, перед
gapfill-циклом. Также `_search_round`/`_fetch_and_extract` дополнительно скидывают работу по
этому же порогу с записью в gaps (`time guard: search queries dropped`, `time guard: fetches skipped`).

### 7.5 `_run` по фазам

**Wave I**

1. **Planner (фазы 1–3)** — статус `wave I: planning`. `P_PLANNER` на planner-модели, user
   `Question: {query[:1500]}`; JSON: `{target, key_questions[], areas[{objective,
   queries[{query,purpose,perspective}]}], forbidden_assumptions[]}`; fallback — одноarea-план
   из запроса. JSON-ошибка → gap «planner JSON failed — conservative fallback plan used (major)».
   **Gate A** = `passed` / `degraded (fallback plan)`.
   `plan_context` = `RESEARCH TARGET: ... KEY QUESTIONS: [до 6]`.
   `target_words` = слова ≥4 символов (латиница/кириллица/цифры/дефис) из target+query.
2. **Clarify gate (фаза 3.5)** — `_clarify_gate`: только при `cfg.clarify=="auto"` и
   `mode in ("standard","deep")`. `P_CLARIFY` на cheap по query[:1200]+outline плана. Если
   `clarify=true` и есть непустые вопросы и **маркера уточнения в истории нет** →
   `ClarifyRequest` (≤2 вопросов) — прогон завершается без отчёта. Если маркер уже был
   (`marker_present`) — не переспрашиваем (максимум 1 раунд). JSON-ошибка → продолжаем без
   вопросов. Статус при запросе: `wave I: clarify requested — asking user`.
   Поведение роутера при ClarifyRequest — §2 этап 2.5 п.4 (маркер `[[DR-CLARIFY]]` в конце
   сообщения; следующий ход пользователя склеивается: `"{prev_q} | уточнение: {ответ}"`).
3. **Core search+fetch (фазы 4–7)** — статус `wave I: discovering (queries=N)`.
   `core_queries` — из `areas[:6]` по `queries[:3]` (dict/str), максимум 8; если пусто —
   `[query[:150]]`. `_search_round` (tag `wave1`): если `search_rounds >= round_cap` — gap
   «search round budget exhausted»; иначе +1 раунд, все запросы параллельно под семафором
   (`asyncio.gather`, return_exceptions); `res is None` → `search_tool_available=False` + gap
   «search backend unavailable — findings UNVERIFIED». Затем `_rank` и `_fetch_and_extract` (tag `core`).
   `_fetch_and_extract`: кандидаты — до 4 ссылок с доменом <2 использованных страниц; предвыделение
   fetch-слотов синхронно до диспатча (атомарно в event loop, `HARD_FETCH_CAPS` непревосходимы;
   перерасход → gap «fetch budget exhausted; some sources not inspected»); страницы параллельно под
   семафором (`_fetch`: SSRF, дедуп, `len<120` → rejected `empty_or_truncated`, `+fetch_count`);
   экстракция батчами по 3 страницы (`P_EXTRACT` на cheap, max_tokens 1800); **строка лиджера
   принимается только если её url реально в `ctx["fetched"]`** (hallucinated url — drop);
   `r["tag"]=tag`, `r["id"]=len(ledger)`.
4. **Gap round (фаза 7-iterative)** — только `mode!="quick"`, есть остаток раундов и нет guard:
   planner (инлайн-промпт: «до 3 НОВЫХ целевых запросов, иные перспективы, включая фальсификацию,
   JSON {"queries"}») по лиджеру (до 40 строк) → `_search_round`/`_fetch_and_extract` tag `wave1-gap`.
5. **Fact-check (фазы 8–9)** — статус `wave I: fact-check`. `P_FACTCHECK` на critic-модели по
   non-REJECTED строкам (до 60, с row_id/claim/tier/confidence/url).
   `_apply_factcheck`: `drop` → `tier="REJECTED"` + `drop_reason`; `downgrade` → тир вниз по
   порядку `FACT→CLAIM→INTERPRETATION→HYPOTHESIS` (min к концу) + `confidence="low"`;
   итоговая строка `"{d} dropped, {g} downgraded"` → `factcheck_summary`, **Gate E**=`passed`.
   JSON-ошибка → gap «fact-check JSON failed — claims capped at CLAIM (major)»,
   summary `JSON failed → conservative` (E остаётся skipped).
   **Gate B** = есть хоть одна `tag=="core"` строка, иначе `gap-documented`.
   **Gate C** = `fetch_count>0`, иначе `no fetched evidence`. **Gate D** = fact-check без JSON-ошибки.
   Статус `wave I done: ledger=N fetches=M`.

**Wave II** (только `mode!="quick"`, нет guard, есть раунды; статус `wave II: adjacent areas`)

`P_ADJACENT` на planner (`MAX_HINT` → `budget["areas"]`); области ≤ budget.areas, обязателен
queries. **Синхронное предвыделение**: раунды резервируются по одной (переполнение → gap
«budget: adjacent area dropped: ...»), общий волновой fetch-бюджет
`wave_cap = min(fetch_cap − fetch_count, AREA_MINI_FETCHES × max(1,planned))`.
Области исполняются параллельно (`area_cycle`): search round (`wave2`) → `_rank` →
предвыделение ≤5 слотов области → параллельный fetch → экстракция батчами по 3 (`P_EXTRACT`,
тег `adjacent`, url-валидация) → **mini fact-check на область** (инлайн-промпт 5 проверок по
последним 12 adjacent-строкам, keep/downgrade/drop). Статус `wave II done: ledger=N`.

**Wave III** (статус `wave III: synthesizing`)

1. Если `json_failures>0` → gap «N LLM JSON failure(s) — affected claims downgraded».
2. `_report_sources`: пронумерованный список url из non-REJECTED строк лиджера;
   `sources_list` — уникальные url, которые есть в `fetched`.
3. **Synthesis**: `P_SYNTH` на `cfg.main_model`, temperature 0.3, max_tokens 4000. Промпт:
   ORIGINAL QUESTION (query[:1200]) + RESEARCH TARGET + LEDGER (до 120 строк: claim[:220],
   quote[:160], url, tier, confidence, tag) + «FETCHED URLS (only these may be cited)» +
   REJECTED/UNREAD причины ([:10]) + DOCUMENTED GAPS (уникальные, [:12]) + `{LANG}`→Russian/English.
   `report=None` → `_fallback_report(target,...)`. **Gate F** = ledger непустой, иначе `no ledger`.
4. **Critic (Pass 3)**: `P_CRITIC` на critic-модели по `report[:9000]`.
   - quick: одиночный checklist-проход, gap-fill нет; blocker/major → gaps;
     loop_line `(quick: checklist read only)`.
   - standard/deep: `remaining = blocker|major`; луп gap-fill: `rounds < gapfill_rounds`,
     `q_budget = budget.gapfill_queries` (если `cfg.enable_gap_fill`), нет guard. Для findings
     с `fix_action=="query"` (≤ q_budget за раунд): `P_GAPFIX` (≤2 запроса) → search round →
     fetch/extract (`gapfill`). Если новых строк нет — break. `P_RECHECK` по remaining + новые
     строки (≤20): `fixed`/`downgrade`/`remove` убирают finding; JSON-ошибка recheck → break.
     Истощение: оставшиеся blocker/major → gaps («unresolved {severity}: ...») — документировано,
     не молча. loop_line `critic loop: {N} findings, {F} fixed, {D} downgraded`.
   **Gate G** = `passed`, иначе `partial — N blocker/major in Unresolved`.
5. **Citation pass** (`_citation_pass`, после синтеза/критика, до футера):
   (a) механика: каждый `[n]`, не входящий в `1..len(sources_list)`, вырезается (текст остаётся);
   (b) один cheap-проход `P_CITATION` (SOURCES + LEDGER BRIEF ≤80 строк + REPORT[:9000]) →
   `{"drop":[...]}` — индексы ошибочных атрибуций вырезаются, **кроме строк-заголовков
   источников** вида `^[">#*+-]*[n] https?://` (нумерация списка не трогается).
   JSON-ошибка = только механика. `citation_line = "citation pass: N stripped"`.
6. **Футер** (append к отчёту):

```
---
verified through {YYYY-MM-DD} | mode={mode} | searches={rounds} fetches={fetch_count} ledger={N}
{loop_line}
{citation_line}
timing: {фаза=сек,...}
tokens: {usage_tokens}
sources: {уникальные non-REJECTED url} fetched
- Gate A: ... (A..G; к Gate E дописывается factcheck_summary в скобках)
```

quick-режим: `Gate B/D: n/a (quick)` вместо skipped. Без `search_tool_available` —
`WARNING: search backend unavailable — all factual claims UNVERIFIED.`
Финальный статус: `done: {t}s | ledger={N} | tokens={T}`.
Zero-source guard роутера срабатывает по подстрокам `ledger=0` / `sources: 0 fetched` этого футера.

7. **`_fallback_report`** (сборка без LLM-синтеза; используется при отказе synthesis и при
   abort раннего прогона): заголовок `# Отчёт (сборка без LLM-синтеза)` (ru) /
   `# Report (assembled without synthesis model)` (en), `Target: ...`, до 60 строк
   `- [TIER/conf] claim (url)`, `## Пробелы` (уникальные gaps), `## Sources` (нумерованный список).

### 7.6 Ранжирование `_rank` (896–924)

Дедуп ссылок (в т.ч. уже fetched), хост обязателен. Скор: `+min(overlap,6)` (сколько target_words
встретилось в title+snippet), `+3` при совпадении с `PRIMARY_HINTS` по ссылке, `−4` при
`NOISE_HINTS` по хосту, `−3` если с домена уже взято ≥2 страниц. Сортировка: скор desc, затем
url asc.

### 7.7 LLM-путь движка `_llm` (680–772)

Резолв модели: `Models.get_model_by_id` (учёт `base_model_id`) → `request.app.state.OPENAI_MODELS`;
при отсутствии — `get_all_models` refresh; `get_openai_connection(urlIdx)`;
`strip_provider_model_prefix` (fallback — ручной срез `prefix_id.`); `Authorization: Bearer {key}`;
POST `{base}/chat/completions`, `temperature=0.2` (по умолчанию), `max_tokens=1600`, `stream=False`.
Таймаут `cfg.llm_timeout` (90 с), **2 попытки** (первая с `response_format={"type":"json_object"}`
при json_mode, вторая без — для бэкендов, отвергающих response_format). Копит `usage.total_tokens`
в `self.usage_tokens`. Провал → `None` (вызывающий код деградирует).
`_llm_json` = `_llm(json_mode)` + `_parse_json` (снятие ```json```-обёртки, затем поиск
первого `[...]`/`{...}`); провал → `(fallback, True)` — флаг `failed` для учёта `json_failures`.

### 7.8 Роли моделей `_model_for(role)`

`main → cfg.main_model`; `cheap`, `planner`, `critic` → первый непустой из `[cheap_model, main_model]`.

### 7.9 PROMPT-константы — конспект сути (строки 796–892)

| Константа | Суть |
|---|---|
| `P_CLASSIFY` | Классификатор режима: выбрать **самый дешёвый** режим, способный надёжно ответить: quick=single-fact/trivia; standard=technical/comparative/multi-dimension; deep=явный deep research, сложные многообластные, спорные утверждения. Только JSON `{mode, reason}`. |
| `P_PLANNER` | План исследования: вскрыть РЕАЛЬНОЕ решение за вопросом (proxy-вопросы скрывают настоящие); сущности/термины включая не-английские синонимы; временны́е/версионные рамки; forbidden assumptions; 2–6 честных areas (декоративные корзины отбраковать); 2–5 запроса на область с РАЗНЫМИ перспективами (concept / exact term / official docs / source code+issues / papers / expert analysis / criticism+failures / recency); минимум один фальсифицирующий запрос; effort-scaling (простой факт — 1 ветка 3–10 вызовов; сравнение — 2–4 ветки 10–15; сложное — 4 ветки с ролями основная/критическая/смежная/проверочная); start wide → narrow; качество источников: первоисточники github/arxiv/.gov/док-я/инженерные блоги, избегать SEO-ферм/агрегаторов/форумов. JSON `{target, key_questions, areas[{objective,queries[{query,purpose,perspective}]}], forbidden_assumptions}`. |
| `P_CLARIFY` | Решение об уточняющем раунде ДО траты бюджета: спрашивать только если 1–2 ответа существенно сменят направление (аудитория, кейс, объём, регион, период, критерии); не спрашивать при уже конкретном/фактологическом вопросе; ≤2 коротких вопроса на языке пользователя, опционально 2–4 варианта ответа в скобках. JSON `{clarify, questions}`. |
| `P_EXTRACT` | Извлечение доказательств из текстов страниц: только то, что страницы реально говорят, без знаний из обучения; мнение источника — всегда CLAIM, не FACT; критические одноисточниковые заявления — потолок confidence medium. JSON `{rows:[{claim, quote ≤40 слов дословно, url, tier FACT|CLAIM|INTERPRETATION|HYPOTHESIS, confidence high|medium|low}]}`. |
| `P_FACTCHECK` | Независимый фактчекер строк лиджера: правдоподобие имён/дат/версий, цитаты действительно поддерживают claim, tier vs сила заявления, load-bearing одноисточниковые, устаревание, дрейф однофамильцев. JSON `{issues:[{row_id, problem, action keep|downgrade|drop}], notes}`. |
| `P_ADJACENT` | Wave-II expansion: смежные области из выживших пробелов, которые РЕАЛЬНО нужны исходному вопросу (причины, механизмы, сравнения, риски/практика, смежные сущности); каждая — трассируема к вопросу одним предложением, слабая трассировка — вырезать; не больше MAX_HINT. JSON `{areas:[{objective, relevance_trace, queries}]}`. |
| `P_CRITIC` | Адверсариальный критик готового отчёта: answer-first; summary не сильнее тела; confidence соответствует лиджеру; противоречия видны, не сглажены; каждый цитируемый URL правдоподобно поддерживает предложение; без маркетинговых прилагательных; очевидный следующий вопрос читателя; плюс overclaiming, load-bearing single-source, time/version/entity drift, unfalsifiable conclusions. JSON `{findings:[{id, severity blocker|major|minor, location, problem, evidence, fix_action query|downgrade|remove|restructure}]}`. |
| `P_RECHECK` | Перепроверка ранее флагнутых findings после прихода новых строк: разрешён ли каждый. JSON `{resolutions:[{id, action fixed|downgrade|remove|unresolved}]}`. |
| `P_SYNTH` | Редактор отчёта: ответить на ОРИГИНАЛЬНЫЙ вопрос, только строки лиджера и fetched-страницы, без новых утверждений. Структура: 1) прямой ответ (2–4 предложения), 2) key findings, 3) adjacent context подразделами, 4) детальный разбор по областям (не по источникам), 5) противоречия и ограничения, 6) выводы (ничего не установленного выше — нельзя), 7) рекомендации только если просили, тег `[recommendation]`, 8) unresolved questions, 9) нумерованный список источников (только fetched, с назначением). Цитаты `[n]` рядом с утверждениями. Язык `{LANG}`. Футер дописывается механически — не писать. Plain markdown. |
| `P_GAPFIX` | Точечный добор: критик флагнул blocker/major, нужен новый evidence — не больше 2 узких запросов. JSON `{queries}`. |
| `P_CITATION` | Аудит цитат: для каждого `[n]` проверить, что источник под этим номером правдоподобно поддерживает предложения, где процитирован. JSON `{drop:[индексы ошибочных атрибуций]}`. |

---

## 8. Валвы

### `Valves` (админские; 1716–1759)

| Имя | Тип | Default | Влияние |
|---|---|---|---|
| `enable_decisions` | bool | `True` | Вызывать `/decisions`-классификацию в auto/nosearch. False → chat/light fallback (или MANUAL для ручных). |
| `enable_honcho` | bool | `True` | Чтение/запись Honcho (и `_post_write`, и `_mem_sync`). |
| `enable_search` | bool | `True` | Обычный веб-поиск на этапе 3. |
| `enable_distill` | bool | `True` | Чтение страниц + дистилляция фактов поверх сниппетов. |
| `search_budget_month` | int | `24` | Квота `/search`-вызовов на календарный месяц (ключ `YYYY-MM` в `_QUOTA`). |
| `search_budget_day` | int\|None | `None` | LEGACY: fallback-источник квоты, если month не сохранялся. |
| `default_mode` | str | `"auto"` | Режим при нераспознанном суффиксе модели. |
| `enable_deep_research` | bool | `True` | Разрешить авторoute в DR. |
| `dr_trigger_depth` | select | `"medium"` | `heavy` — только research/heavy; `medium` — также research/medium; `off` — DR никогда (getattr-фолбэк в pipe, впрочем, `"heavy"`). |
| `dr_timeout` | int | `540` | Таймаут `engine.run` через `asyncio.wait_for`; по истечении — обычный маршрут. |
| `dr_main_model` | str | `"nd/gpt-oss-120b"` | DR-модель синтеза отчёта. |
| `dr_cheap_model` | str | `"nd/gpt-oss-20b"` | DR-модель classify/plan/extract/factcheck/clarify/citation (цепочка `[cheap, main]`). |
| `dr_concurrency` | int | `4` (ge=2, le=8) | Семафор параллельности поиска/чтения/экстракции (клампится 2..8 в run). |
| `dr_clarify` | select | `"auto"` | `auto` — cheap-модель решает (standard/deep); `off` — никогда не спрашивать. |
| `dr_llm_timeout` | int | `90` | Таймаут одного LLM-вызова DR (с одним ретраем). |
| `dr_wall_clock_seconds` | int | `480` | Общий бюджет DR; при остатке <45 с новые фазы не начинаются. |

### `UserValves` (1761–1773)

| Имя | Тип | Default | Влияние |
|---|---|---|---|
| `deep_research` | select | `"auto"` | `auto` — роутер сам решает для тяжёлого research; `on` — всегда DR; `off` — никогда. Разовые override: `/dr`, `/dr-off` в начале сообщения. |
| `dr_mode` | select | `"auto"` | Глубина DR: `auto` (решит cheap-модель по P_CLASSIFY), `quick`, `standard`, `deep`. |

---

## 9. Обслуживание

### 9.1 Кеши и их eviction

Модульный стейт (строки 106–114), сбрасывается рестартом пода — допустимо:

```python
_QUOTA     = {}   # "YYYY-MM" -> число /search вызовов (без TTL; сброс по смене месяца ключом)
_CACHE     = {}   # md5(query) -> (ts, results-list)      TTL SEARCH_TTL=2700 с
_MEM_CACHE = {}   # (ws, peer, md5(query)) -> (ts, facts)  TTL MEM_TTL=60 с
_PEER_TURNS = {}  # peer -> счётчик содержательных ходов (для FACT_EVERY)
CACHE_MAX  = 200
```

`_cache_put` (132–139): при `len(store) > CACHE_MAX` — сначала вычищаются записи старее
3 часов, если всё ещё переполнен — выкидывается первая (древнейшая по вставке) запись.
`_cache_get` — хит при возрасте < ttl.

### 9.2 `_prep_query` — нормализация поискового запроса (445–460)

Поисковики ищут literal («найди X» ищет сайт «Найди»), поэтому режутся команды/filler:
регулярка `_QUERY_STRIP_RE` снимает с начала (итеративно, пока меняется) слова
`найди|погугли|поищи|ищи|посмотри|посмотрите|проверь|уточни|подскажи|расскажи|объясни|сколько|насколько|как|мне|пожалуйста|нужно|надо|сейчас|сегодня|актуально`
(+ разделители), предварительно срезаны концевые `.!?`. Затем лимит 14 слов, 120 символов;
если осталось ≤3 символов — отдаётся исходный `text[:120]`.

### 9.3 `_dr_directive` — слэш-команды (81–87, 149–159)

- `DR_OFF_RE = ^\s*/(dr-off|fast|no-dr|быстро|др-офф)\b[:\s,]*` проверяется **раньше** ON
  (иначе `/dr-off` матчился бы как `/dr`).
- `DR_ON_RE = ^\s*/(dr|research|deep|др)\b[:\s,]*`.
- Возврат `(чистый текст, "on"|"off"|None)`; префикс вырезается из текста, остальное — запрос.

### 9.4 Continue-after-clarify

- `_has_clarify_marker(body)`: последнее `assistant`-сообщение (list-контент склеивается из
  text-чанков) содержит `CLARIFY_RE = \[\[DR-CLARIFY\]\]`.
- `_prev_user_text(body)`: предпоследняя непустая user-реплика (`[:2000]`) — для склейки
  «`{исходный запрос} | уточнение: {ответ}`» при следующем DR-прогоне.
- Сам движок против двойного уточнения использует `ctx["marker_present"]`
  (тот же `CLARIFY_RE` по `history.last_assistant`) — максимум 1 раунд.

### 9.5 Статус-сообщения, которые видит пользователь (event emitter)

Роутер (`_status`, `done:True`):
- `🧭 {domain}/{depth} → 🚀 Deep Research ({dr_mode})`
- `🧭 {domain}/{depth} → DR не удался, отвечаю обычным путём`
- `🧭 {domain}/{depth} → {модель}` (финальный note; суффиксы: ` 🧠N`, ` ⚠бюджет поиска исчерпан`,
  ` · 🔎 ищу...`, ` · 📖 читаю N стр.`, ` · 🔎N ист.`, ` ✂️N фактов из страниц`)

DR-движок (`_status`, `done:False`; никогда не содержит текст запроса):
- `mode={m} fetch_cap={c} lang={l} q={sha12}`
- `wave I: planning`
- `wave I: clarify requested — asking user`
- `wave I: discovering (queries=N)`
- `wave I: gap round`
- `wave I: fact-check`
- `wave I done: ledger=N fetches=M`
- `wave II: adjacent areas`
- `wave II done: ledger=N`
- `wave III: synthesizing`
- `done: {t}s | ledger=N | tokens=T`

### 9.6 Обработка ошибок и деградации (сводно)

| Сбой | Куда деградирует |
|---|---|
| `/decisions` недоступен/битый | auto/nosearch → `chat/light`, `fresh=personal=False`; поиск тогда возможен только по `FORCE_SEARCH_RE` (forced). MANUAL-режимы от классификатора не зависят. |
| Honcho search упал/timeout | ответ без персональной памяти (`facts=""`). |
| Honcho write упал | только лог (`log.exception`), ответ не страдает. |
| DR исключение/таймаут/пусто/zero-sources | fallthrough на обычный маршрут + статус «DR не удался...». |
| DR JSON-ошибки (planner/factcheck/clarify/critic/recheck/citation) | `json_failures++`, консервативные фоллбэки (fallback-план, claims→CLAIM cap, без вопросов, «unreviewed caveat», механический citation strip), всё документировано в gaps/футере. |
| Search backend недоступен (OWUI движок) | DR: `search_tool_available=False` → футер `WARNING ... UNVERIFIED`; обычный поиск: `results=[]` → ответ без evidence. |
| Страница <120 симв. (DR) / <500 (роутер) | rejected (`empty_or_truncated`) / пропуск. |
| SSRF-хост | rejected `blocked:{reason}` (DR) / skip + лог (роутер). |
| Внутренний форвард не-200 | SSE-сообщение `⚠️ ND Router: вверх по потоку HTTP {code}: ...`. |
| Исключение форварда | SSE `{"error":{"detail":"nd-router v4 pipe: {e}"}}`. |
| `min_p`/`logit_bias` | вырезаются из fwd-тела (503 на vllm/9router spec-decoding). |

### 9.7 Прочее

- `_internal_completion(model, messages, timeout, effort, auth)` — POST на `INTERNAL`
  (`stream=False`), ошибки → `""`; используется `_distill` (M_FLASH, 45 с) и `_extract_facts`
  (M_FLASH, 15 с).
- Логгер `logging.getLogger("nd_router")`; текст запроса в лог не пишется (только sha256[:12]/
  счётчики/хосты) — заявлено и соблюдается в DR-ветке.
- `nosearch`: не влияет на Honcho, классификацию и выбор модели — только сеть.

---

## 10. Развёртывание (прод)

По `pipelines/README-install.md` и CHANGELOG:

1. Прод — OWUI `v0.13.5` (`ghcr.io/open-webui/open-webui:v0.13.5`), k3s `192.168.1.203:30333`.
   Функция-пайп в реестре OWUI имеет **id `nd-router`** (запись таблицы `function`); класс
   пайпа — `id="nd_router_pipe"`, `name="Авто Режим v4.0.0"`, алиас модуля `Pipe` обязателен.
2. Установка через UI: Admin → Workspace → Functions → Add Function → Add Pipe → вставить весь
   файл → Save.
3. Обновление прод-контента — либо через UI OWUI, либо напрямую в postgres: `UPDATE function
   SET content=... WHERE id='nd-router'` (путь через psql: pod postgres OWUI / pg-сервис в ns
   `owui`; в README это зафиксировано как «directly in postgres function table, id='nd-router'»).
   Точная команда psql в репозитории не документирована — не выдумываю.
4. **md5 round-trip проверка обязательна**: после записи прочитать content из БД и сверить
   `md5sum` с репозиторным (`d60ba1f7b1657a9028267f709dec541b` на момент документа; в CHANGELOG
   предыдущие продовые md5: `9f223b5f...`, `27f4ff88...`, финальный v4 — `d60ba1f7...`).
   AST/compile-проверка не ловит runtime-баги (например log-arity) — поэтому нужен и live-probe.
5. Live-probe после деплоя: прогнать канареечный/боевой запрос через `nd-router.auto` (история
   делала это через canary id `nd-router-canary`), убедиться в статус-строках, DR-футере,
   Honcho-записи.
6. Valve-конфиг прода — дефолты (README-install: «prod runs on defaults»): main/cheap =
   gpt-oss-120b/20b, `dr_trigger_depth=medium`, бюджеты 4/15/30, квота 24/мес.
7. `pipelines/archive/` содержит снятые с боя standalone `deep_research.py` (v1) и
   `nd_router.py` (v3); БД-функция `deep-research` деактивирована (2026-11-30).
8. OWUI deploy закреплён на ноде proxmox (nodeSelector) — под дрейфовал на opi6 и начинал
   тянуть образ по NFS (CHANGELOG 1.0.0).

---

## История изменений (кратко, из CHANGELOG.md)

- **v4.0.0 (2026-11-30)** — единый самодостаточный пайп «Авто Режим v4.0.0»: DR-движок встроен
  (`DeepResearchEngine`), function-to-function вызов удалён. Параллельные волны I/II
  (asyncio.gather + semaphore `dr_concurrency` 2..8, 45 с/страница), clarify-раунд
  (`dr_clarify auto|off`, маркер `[[DR-CLARIFY]]`, 1 раунд), citation pass (механический strip
  + cheap-JSON drop), метрики в футере (timing по фазам + токены), effort-scaling/source-quality
  в P_PLANNER, `search_budget_month` (legacy `search_budget_day` fallback), log.info на всех
  DR-гейтах. Standalone `deep_research.py` остаётся для селектора моделей; прод переведён на v4
  после канареечных прогонов.
- **Classifier tweak (2026-11-30, live)**: критерий `domain.research` расширен подбором/рекомендациями
  (чай/товар/книга/хобби, идеи подарков при опоре на ассортимент/цены/отзывы);
  `dr_trigger_depth` default `heavy → medium`; zero-source guard (`ledger=0`/`sources: 0 fetched`
  → обычный маршрут); **self-consistency классификатора** (3 параллельных вызова, мажоритарный
  домен, приоритет research при ничьей) + исключение подбора товаров из `psychology`; Honcho
  read-фильтр служебных заглушек (`[INTERNAL NOTIFICATION`, `[OUT-OF-BAND`, `[SKILL_PRUNED]`,
  `[CONTEXT COMPACTION`); **nosearch гасит и DR** (кроме явного on). Прод md5 `d60ba1f7`.
- **1.0.0 (2026-11-29)** — standalone `deep_research.py` установлен в прод как функция
  `deep-research` (type=pipe, global), valves gpt-oss-120b/20b, E2E smoke пройден; OWUI
  закреплён на ноде proxmox.
- **0.14.0 (2026-11-29)** — Deep Research Skill: три волны, core-critique (Pass 1),
  adjacent expansion (Pass 2, ≤3/≤4 области), answer critique + bounded gap-fill (Pass 3,
  ≤5/≤10 запросов), гейты B–G.
- **Unreleased / 2026-11-10** — создание Deep Research Skill (SKILL.md + references +
  templates + examples, валидатор, evaluation suite) и исследования Auto Tool Permissions;
  shim/ (decisions-shim) написан и протестирован (12/12).
