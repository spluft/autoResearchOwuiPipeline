# 05. Совместимость Авто Режима с внешними проектами Deep Research

Анализ 2026-11-29. Объекты: 4 внешних проекта auto-research для OWUI. Деплой — решения
отложены; это карта совместимости. Основано на проверенной механике v0.13.3
(`01-code-anatomy.md`, `report.md`) и README проектов (fetch 2026-11-29).

## Напоминание механики авто-режима (проверено по коду)

- Единственная точка гейта — `requires_tool_approval` в `execute_tool_call`
  (`middleware.py:3206`): накрывает function/MCP/**builtin**/terminal инструменты.
- **Не** накрываются: pipes/valves, `ask_user`, `search_tools`, channel-чаты.
- Evidence для скорера: текущие + 4 последних **user** сообщения + спека инструмента
  + аргументы вызова (tool-результаты в evidence не попадают — anti-injection).
- Вердикты не кэшируются (дедуп только approved+fingerprint); auto-ветка строго
  последовательная → до ~5 с ревью на каждый tool-вызов.
- Shim fail-closed: любой сбой 9router/SystemOne → 502 → OWUI уходит к человеку.

## Вердикт по проектам

### 1. `YevheniiSemendiak/open-webui-gpt-researcher` — ортогонален, не конфликтует
- Архитектура: Deep Research **Pipe** → gateway + PostgreSQL → research Job (K8s `batch/v1`
  или subprocess) → GPT Researcher runner → **SearXNG** (бандлится в Helm-чарте) + Chromium
  для чтения страниц. Приватные источники — через OWUI API.
- Модельный доступ — через OWUI → провайдер остаётся 9router ✓ (единственный LLM-выход политики).
- Tool-permissions **не участвуют**: runner ходит в сеть сам, вне `execute_tool_call`;
  pipe гейтом не накрывается (F4). Авто-режим ни не помогает, ни не мешает — у движка
  свои лимиты (hard ceiling на дерево запросов, admin cap).
- Вывод: сосуществование. Это Тир 2 (тяжёлые фоновые отчёты 5–71 запросов, вложения,
  Knowledge-итерации). Требует: Postgres + gateway + runner (Helm-чарт есть), SearXNG в k3s.
- Риск: второй путь выхода в интернет (Chromium runner'а) мимо OWUI — продумать egress
  отдельно от панели.

### 2. `assafelovic/gpt-researcher` (standalone) — вне OWUI, частично избыточен
- Свой LLM-слой: OpenAI-compatible → 9router подходит (свой ключ, как для gorecomendarr/kidsedu).
- Поиск: нужен бэкенд (Tavily/Bing/SearXNG). **Только SearXNG** укладывается в «без новых
  внешних ключей»; Tavily — внешний API.
- Нет интеграции с чатами/Knowledge/вложениями OWUI — всё это уже есть в варианте 1.
- Вывод: брать только если нужен рисёрч **вне** OWUI (CLI/API-джобы). Иначе — вариант 1.

### 3. `Haervwe/open-webui-tools` — частично совместим (инструменты ✓, pipes — мимо гейта)
- **Tools** (arXiv Search — без ключа; Perplexica Search — нужен self-hosted Perplexica;
  Serply/SerpBase — внешние ключи): вызываются моделью как обычные tools →
  проходят `execute_tool_call` → гейтятся авто-режимом ✓.
- **Pipes** (Planner Agent v3, arXiv Research MCTS): серверный код, гейтом не накрываются
  (F4) — автономны по дизайну, авто-режим к ним неприменим.
- Вывод: косметический аддон Тира 3. Внутренне противоречив (у Haervwe свой agent-layer),
  для homelab ценность низкая. Если брать — только arXiv Search tool.

### 4. Нативный Agentic Search OWUI (`search_web`/`fetch_url`) — основной кейс симбиоза
- Встроенные инструменты идут через `execute_tool_call` → гейтятся авто-режимом ✓.
- Целевой сценарий: deep-research skill (этот репо) + native search + auto mode =
  необслуживаемый цикл «search → fetch → evaluate» без человека.
- Ценовые эффекты (из механики выше):
  - до ~5 с ревью на вызов; цикл рисёрча = десятки вызовов → минуты накладных;
  - дедуп помогает только повторным идентичным вызовам;
  - при деградации 9router(SystemOne) — всё встаёт на «спроси человека» (fail-closed, ок).
- Доработка shim (не обязательна, но оправдана): allow-list read-only инструментов —
  `search_web` без условий; `fetch_url` — **кроме** URL в RFC1918/loopback/link-local/
  metadata (иначе скорер из user-evidence может одобрить SSRF в домашнюю сеть:
  arg-URL попадает в evidence, но гарантия отсутствует — нужен жёсткий deny-list в шиме).
  Реализация — таблица соответствий до вызова upstream (audit-лог с event=`allowlist`),
  fail-closed семантика не трогается.

## Итоговая матрица

| Проект | Через tool-gate? | Авто-режим нужен? | 9router-совместим | Цена развёртывания |
|---|---|---|---|---|
| #1 gpt-researcher-интеграция | нет (pipe+runner) | не участвует | ✓ (моделей даёт OWUI) | Postgres+Helm+SearXNG |
| #2 gpt-researcher standalone | нет (вне OWUI) | не участвует | ✓ (свой ключ) | контейнер + SearXNG |
| #3 Haervwe tools | tools ✓ / pipes ✗ | помогает для tools | ✓ (arXiv без ключей) | 1 импорт на тул |
| #4 native agentic search | ✓ полностью | **да, ядро** | ✓ | 0 (env OWUI) |

Прямых связей shim ↔ research-проекты не планируется (решение `04-skill-separation.md`
сохраняется): точка встречи — только OWUI.
