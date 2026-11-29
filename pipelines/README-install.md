# Deep Research v1.0.0 — OWUI pipe install

Server-side implementation of the Deep Research pipeline (13 phases / 3 waves) as an
Open WebUI v0.13.5 Pipe function. Verified against image
`ghcr.io/open-webui/open-webui:v0.13.5`.

## Install

1. Admin → **Workspace → Functions** (older UI: Developer → Pipes) → **Add Function** → **Add Pipe**.
2. Paste the whole content of `deep_research.py`. Save. The loader
   (`utils/plugin.py:load_function_module_by_id`) picks up the module-level `Pipe`
   alias; the function registers as type `pipe` with title **Deep Research v1.0.0**.
3. Open the function's **Valves** editor and set at minimum:
   - `main_model` — synthesis model id (any model OWUI itself can call: an OpenAI
     connection model id or a workspace model id). **Required.**
   - `cheap_model` — classify/search-extract/fact-check model (defaults to `main_model`).
   - `planner_model` / `critic_model` — optional overrides (default to `cheap_model`).
   Optional:
   - `mode` — `auto|quick|standard|deep` (`auto` = cheap_model classifies each query).
   - `max_fetches_quick|standard|deep` — fetch caps per mode, hard-capped 4/15/30.
   - `searxng_url` — optional SearXNG query-URL override (`https://…/search?q=<query>&format=json`);
     empty = OWUI's configured `web.search.engine`. The valve URL is validated
     (https-only + SSRF deny-list) before use; an invalid value falls back to the OWUI engine.
   - `report_language` — `auto|ru|en`.
   - `enable_gap_fill` — critic gap-fill loop (default on).
   - `llm_timeout`, `wall_clock_seconds` — robustness budgets (see below).
4. Toggle the function **enabled** (per-user toggle in Workspace; global kill-switch:
   Admin Settings → Functions → ENABLE FUNCTIONS).

### Availability to all users

Pipes are admin-level objects: the model `Deep Research v1.0.0` (plus any sub-pipes)
appears in the model picker for every user once the function is enabled and the user's
role can see functions/models per normal OWUI access control. Non-admin users cannot
edit valves — they get the admin valves; per-user overrides only if a `UserValves`
class is added later. Model access itself is checked against the underlying model
access rules.

## How it talks to the network (security stance)

The pipe runs as server code and, like all OWUI pipes, is **not** covered by the
tool-approval gate (`requires_tool_approval` in `execute_tool_call` covers tools, not
pipes/valves — see docs/05-compat, F4). It is therefore built read-only-by-construction:

- **Search**: only via OWUI's own search entry point
  `open_webui.routers.retrieval.search_web` — the same path the built-in `search_web`
  tool uses; engine/SearXNG backend stays under admin config.
- **Page fetch**: only via `open_webui.retrieval.utils.get_content_from_url` (same path
  as built-in `fetch_url`), behind a mandatory URL pre-check `_url_ok`:
  https-only; `file:` and all other schemes denied; literal IPv4/IPv6 in
  RFC1918/loopback/link-local/reserved/multicast blocked (incl. `169.254.169.254`);
  `localhost`, `*.local`, `*.internal`, `metadata.google.internal` blocked.
  v0.13.5 has **no** `SearchValve`/`WebValve` valve classes in the image
  (the task brief's assumed file paths `pipes.py` / `valves/builtin.py` do not exist
  in this version); these two retrieval entry points are the equivalent sanctioned
  path. Residual risk: DNS rebinding is not defended (URLs are checked by literal
  host, not by resolved IP); acceptable since the fetcher is OWUI's own loader, not a
  raw socket.
- **LLM**: OpenAI-compatible `/chat/completions` against OWUI-registered connections
  only, resolved through `routers.openai.get_openai_connection(urlIdx)` +
  `strip_provider_model_prefix` — the same resolution `generate_chat_completion` uses.
  `aiohttp` in this file is used exclusively for those registered endpoints. No
  `requests`/`httpx`, no arbitrary-URL socket, no embedded keys.
- **Logging**: query text is never logged (only counts and a sha256 12-char hash).
- **Read-only**: no DB writes, no file writes, no events beyond `status` progress.

### Interaction with Auto Mode

The pipe is invoked as an action/function-call style server-side model
(model-id dispatch in `functions.py`), which the Auto-Mode tool gate never sees —
hence the read-only-by-construction requirements above are what make that acceptable.
Auto Mode's scorer neither approves nor blocks this pipe; the pipe's only external
calls are the two retrieval primitives and registered LLM completions.

## Robustness (enforced in code)

- Every LLM call: `asyncio.wait_for(llm_timeout)` + one retry (JSON mode retried
  without `response_format` for backends that reject it).
- JSON parse failures → conservative defaults + a "major" finding documented in the
  footer; never a crash.
- Search rounds and fetches are hard-capped per mode (SKILL.md budgets: quick 2/4,
  standard 3/15, deep 5/30); adjacent areas (≤3 standard, ≤4 deep) drop tail-first
  under budget pressure; gap-fill ≤5 queries (standard), ≤10 and ≤2 rounds (deep).
- Wall-clock guard `wall_clock_seconds` (default 480s): at 45s remaining the pipe stops
  researching and concludes with what was gathered; gaps listed in the report. If the
  synthesizer itself dies, a mechanical ledger-only report is produced. Never a hard
  failure mid-research.
- Report footer always contains the loop line
  `critic loop: N findings, M fixed, K downgraded` and the gates A–G one-line block,
  plus `verified through <date>`.

## Test plan

Run each as a normal chat with the `Deep Research v1.0.0` model selected
(Workspace → Functions enabled; watch the status events for wave progress).

1. **`Что такое чай пуэр?`** — expect: report in Russian (`report_language=auto`),
   Wave II executed with **≥2 adjacent areas** (e.g. fermentation/microbiology,
   storage & aging, market/fake grading), each area's ledger rows tagged adjacent,
   footer shows searches ≤3 (standard) and the critic-loop line.
2. **Trivia, e.g. `In what year was the first espresso machine patented?`** — expect:
   classified **quick**, ≤2 search rounds, ≤4 fetches, no Wave II, Pass 3 as a single
   checklist read (loop line shows `quick: checklist read only`), short cited answer.
3. **Technical/versioned, e.g. `Does Open WebUI v0.13.5 support tool approval for
   built-in tools?`** — expect: standard/deep, fetched primary source (the OWUI repo /
   docs, not snippets), contradiction section present, sources list contains only
   URLs the pipe fetched.

Negative checks:

- Leave `main_model` empty → pipe returns the valve hint, no crash.
- Set `searxng_url` to `http://192.168.1.200/…` → valve rejected in log, OWUI engine
  used, run continues.
- Pipe output must contain `verified through` and the gates block in all three runs.

## What was verified / not verified

- Verified against the deployed v0.13.5 image: dispatch path (`functions.py`
  `load_function_module_by_id`/`get_function_params`), `search_web` and
  `get_content_from_url` signatures, `get_openai_connection`/`get_all_models`/
  `strip_provider_model_prefix`, `Config.get_many`, module executes under the
  container interpreter, SSRF table + budget tests pass locally.
- Not verified here (would require mutating prod): an end-to-end chat run against the
  live OWUI (creates a function in the production DB — left for the operator),
  actual search-engine quality, per-backend `response_format` support (handled by retry).


## Prod status (2026-11-29)
Installed in prod ns/owui via direct function-table insert (same row shape as nd-router).
Update procedure: edit repo file -> `kubectl cp`/cat to pod -> re-run INSERT ... ON CONFLICT UPDATE (deploy script in git history of this session) -> `rollout restart`.
