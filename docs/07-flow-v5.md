# Flow v5 — план-ревью, support-pass, thinking (ветка feat/dr-v5-plan-review-support)

Три критерия апгрейда (research 2026-11-30, см. scratch `trends-2026.md`, `owui-features.md`):
редактируемый бриф до траты бюджета → проверка «цитата реально подтверждает claim» →
нативные фичи OWUI 0.13.5. Ниже — что изменилось в потоке v4.

## 1. План-ревью (vendor-паттерн №1: clarify → editable plan → run)

    запрос → classify → [clarify?] → planner → ПОКАЗ ПЛАНА (Phase 3.6, 1 раз, standard/deep)
                                               target / key questions / области+запросы
                                               forbidden assumptions / бюджет режима
                                 «ок»    → запуск волн (план подтверждён)
                                 правки  → ре-план с правками как обязательными

- Состояния нигде не хранится: исходный запрос (и режим) возвращаются скрытым
  комментарием `[[DR-PLAN]]<!--DRQ:<b64url(query\0mode)>-->` — OWUI сам носит историю,
  пайп остаётся stateless. Цепочка clarify→plan→confirm не теряет оригинал.
- «ок/го/запускай/…» = подтверждение; любой другой текст = `правки плана: …`, и P_PLANNER
  трактует их как binding scope.
- Маркеры clarify/plan ищутся по последним 4 сообщениям ассистента, чтобы цепочка из двух
  раундов не ловила повторный clarify.
- Valve: `dr_plan_review` = auto (default) | off.

## 2. Support-pass (Phase 7.5): цитата ДОЛЖНА устанавливать claim

После волн поиска/чтения и gap-раундов, до fact-check — отдельная адъюдикация дешёвой
моделью: `supports / insufficient / contradicted` по паре claim↔quote (≤48 строк, батчи по
12, конкурентно). insufficient → downgrade confidence; contradicted → low + строка в
противоречия + gap. Синтез по промпту не вправе подавать такие claims как установленные.
Итог — строкой в gates footer: `support pass: N checked, M downgraded, K contradicted`.

Зачем: у всех vendor-систем формальные ссылки ≥94%, а фактическая поддержка цитат —
39–77% (DeepTRACE / DeepResearch Bench FACT). Самая измеримая точка роста.

## 3. Thinking + OWUI 0.13.5

- Valve `dr_thinking` (off|low|medium|high, default medium): `reasoning_effort` в запросах
  синтеза и критика (gpt-oss через 9router понимает). При не-200 ретрай уходит БЕЗ
  reasoning_effort — бэкенд не сломает отчёт.
- SearXNG (`WEB_SEARCH_ENGINE=searxng`) и playwright-loader (`WEB_LOADER_ENGINE`) — конфиг
  админа, код DR от движка не зависит; включать на стенде перед test-drive.
- `ENABLE_SKILL_LAZY_LOADING=true` — скиллы (deep-research) грузятся лениво.
- Нативные фичи 0.13.5, которые используем «бесплатно»: статус-трепы (Status → Threads),
  citations beside chat для ответов с tool-calls (обычный роут). Фоновые sub-agents для
  DR-волн через delegate_task оставлены на v5.1 (несовместимо с единым aiohttp-движком
  без переноса фаз в скилл).

## Известные компромиссы v5.0

- После «ок» пайп перепланирует запрос заново (тот же промпт + правки) — план может слегка
  отличаться от показанного. Побочный эффект statelessness; правки соблюдаются.
- DRQ-комментарий живёт в тексте сообщения ассистента (виден в raw-редакторе OWUI).
- quick-режим план-ревью не делает (быстрые вопросы), support-pass делает.
- Deploy: ветка не накатана в прод. Test-drive: импортировать `pipelines/nd_router_v4.py`
  вторым pipe-function («ND Router v5-rc»), прод v1.0.0 не трогая.
