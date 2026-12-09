# Changelog

All notable changes to this repository. Format loosely follows Keep a Changelog.

## [0.2.1] — 2026-12-09 — OWUI 0.14 compatibility + DR gate fix

- **OWUI 0.14 async entry points**: `pipes()` is now `async def` — 0.14's
  `upgrade_source` only auto-converts classes literally named `Pipe`, so the
  `ManifoldPipe` alias bypassed it and `require_async_methods` rejected the
  manifold with HTTP 400, unregistering the pipe entirely (selector showed
  only the ghost custom-model row → `Model '' was not found`).
- **DR gate no longer strands research-style health/analysis queries**: Deep
  Research fired only on `domain=research + depth=heavy`; "проведи детальное
  исследование параметров ребёнка" classified `health|work/light` was routed
  to flash. Added `RESEARCH_INTENT_RE` (explicit research phrasing) which
  lifts `depth` to `heavy` and opens the gate for non-chat domains on heavy+
  intent; health/analysis also enter DR on heavy+fresh. Everyday health
  questions without an explicit research ask still take the light path.
- **Attached-file context no longer crowds out the instruction**: OWUI injects
  RAG docs as `<attached_files>…</attached_files>` at the head of the last
  user message; `_last_user` kept only the first 4000 chars = pure document
  dump, so "проведи детальное исследование" never reached the classifier or
  `RESEARCH_INTENT_RE` (chat 3dab60e7 retried -> health/light again). Now
  attached_files is stripped for classify/intent and rotated to the tail of
  the DR query (instruction first, docs after, 60k cap) — DR still reads the
  documents.
- **RAG template (the real culprit)**: with retrieval on, OWUI rewrites the
  last user message to `rag_template(…<context>docs</context>) + "\n" +
  original text` (`middleware.add_or_update_user_message append=False`) —
  the classifier saw the English task template + 9-doc dump and kept voting
  health/light. Now the message is split at the LAST `</context>`: the text
  after it is the query (classifier/intent), the blob is rotated to the tail
  of the DR query so the engine still reads the sources. Verified live with
  the prod rag.template replica: work/heavy -> want_dr=True.
- Verified live: research request → `deep_ok=True want_dr=True`, engine
  `mode=deep`; light chat → `want_dr=False`.

## [0.2.0] — 2026-12-02 — release (prod), squashed master

- **Adaptive report structure (rc7i/j/k)**: the planner now designs the report
  skeleton per query (`structure` in plan JSON, shown as an editable
  «Структура отчёта» block on the plan card); synthesis must follow it as
  `## ` markdown headings with report-language titles.
- **Report beautification (rc7k)**: H1 title, direct answer in blockquote,
  bold key facts, lists for criteria/steps, tables for 3+ comparisons.
- **Deep budget (rc7h)**: dr_timeout 1500s, wave guard wall_clock 1020s,
  synth chain 240/180/150; critic/factcheck run without thinking (JSON
  hygiene), AT-MOST-6 caps, unclosed-fence salvage.
- **Statuses in Russian**, sources block on every report, 0 hallucinated
  citations in live tests (citation pass strips invented ones).
- Display name no longer carries a version: OWUI shows «Авто Режим · авто»
  (+ · чат/· код/…); project version 0.2.0 lives in the manifest + CHANGELOG.

## [5.1.0-rc7d] — 2026-12-01 — canary+prod, evals 8/8 PASS (median 30.1s, all P→P)

- **Synthesis retry chain 3 deep**: main → `M_MID` → `cfg.cheap_model` (20b).
  A live pu'er chat died to mechanical assembly because 9router account-level
  concurrency ceiling (8) returned 503 on both synth models within 5 s
  (chat 4cca0375, concurrent load came from smoke runs). Cheap model is the
  last-resort queue under the same JSON contract.
- **DR default concurrency 4 → 3** (valve `dr_concurrency`) — a single chat
  plus helper calls was edging into the account ceiling.
- **Model-ownership guard** in `pipe()`: OWUI imports each function copy as
  `function_<id>_<uuid>`; a copy now passes through (yields body unchanged)
  on requests whose model prefix is the *other* copy's id. Protects against
  double-fire if either copy is ever made global.
- Prod+canary md5 `f140ba4bf7250c41d89adabfc3ee252a`; canary `ndrouter_v51`
  set `is_active=false` afterwards (duplicate of prod in the model list —
  ManifoldPipe display name is hardcoded in code). Re-enable before the next
  pre-prod gate run.

## [5.1.0-rc7b] — 2026-12-01 — canary+prod, evals 8/8 PASS

- **Forward path line-splitting bug** (root cause of raw-SSE leaking into
  user messages, 46–64K chars observed on /dr-off): `async for raw in
  resp.content` iterates TCP chunks, not lines — a chunk containing several
  `data:` lines failed JSON parsing and was yielded verbatim. Now a strict
  `\n`-buffered splitter with trailing-fragment handling. This also explains
  the earlier prod-smoke "report_has_sources" FAIL previously misattributed
  to the checker.
- **`_unwrap_sse_text` safety net** in `_llm` and `_internal_completion`:
  9router/vLLM occasionally returns the upstream SSE body inside `content`
  for `stream=false` calls to reasoning models — it is now unwrapped,
  reasoning channel discarded (64K blob → 1.3K clean text on real samples).
- **Evals**: negative cases (`expect_report=False`) now match only
  pipe-mechanical markers — the census answer's own «## Источники» section
  was flaking `override-dr-off` under the loose marker list.

## [5.1.0-rc7] — 2026-12-01 — canary

- **Synthesis runs in JSON mode** (`{"report": "<markdown>"}` via the proven
  response_format=json_object path). Real-incident root cause (chat
  ec0230dd, pu'er query): with `reasoning_effort` set, gpt-oss-120b dumped its
  entire English chain-of-thought into `content` («Documented Gaps / Map to
  Structure / Draft Generation»), burned the whole 4000-token budget and never
  generated the report — the user received plan text + monologue + headings
  with an empty body («результата нет, но ход рисерча есть»). JSON mode is the
  only reliable guard observed on this stack (same medicine that fixed planner
  JSON calls). Budget raised to 6000 tokens.
- **`_parse_synth`**: parses the JSON contract, falls back to the monologue
  sanitizer for non-JSON output, and rejects unusable results (<300 chars
  after cleaning) → retry on gpt-oss-20b → mechanical assembly. A truncated
  monologue-only output can never reach the user as a «report» again.
- **`_strip_synth_monologue`**: Cyrillic-ratio gate — only touches outputs
  that start Latin; cuts everything before the last direct-answer heading
  (handles `# 1. Прямой ответ`, bold and quoted variants) or after the last
  monologue marker (`Draft structure`, `Self-Correction`, `Let's …`).
- **Plan-review card flow no longer merges plan into the report message**:
  the brief is no longer streamed as content in card mode (it used to
  concatenate with the report into one message); the card question now carries
  a ≤400-char digest (target + areas + mode). Choosing «Хочу поправить» or
  losing the WS card emits the full brief with the visible `[[DR-PLAN]]`
  marker as before.

## [5.1.0-rc6d/rc6e] — 2026-12-01 — canary, evals 8/8 PASS (gate cleared)

- **rc6d**: every DR report now ends with a compact `## Источники` block (deduped URLs from
  sources_list, `[n] url` format matching the citation-pass host-line convention). Product
  bug found via evals: once the debug footer was hidden (rc5), LLM-synthesis reports carried
  NO source URLs at all — unverifiable reports (fallback path always listed them; synthesis
  never did). Also restores eval DR-evidence markers.
- **rc6e**: forward path non-stream retry when the upstream stream yields empty content
  (measured: qwen3.8 reasoning-only stream → user receives a silent 1-char reply).
- **rc6c**: backoff retries on 9router account-level throttling (429/503, shared ceiling
  of 8 concurrent requests) in DR `_llm`, forward POST and `_internal_completion`;
  evals treat throttled/empty responses as infra and retry the case.
- **Evals**: baseline regenerated from rc6e green run (ndrouter_v51.auto, 8/8,
  median 21.0s — higher than the pre-rc5 8.4s baseline BY DESIGN: synthesis gets a real
  300s budget + throttle backoff instead of the old 90s-timeout mechanical fallbacks).

## [5.1.0-rc6b] — 2026-12-01 — canary (card-flow plan detection)

- Plan-brief detection (`_last_assistant_has_plan`) now recognizes the card-flow brief
  by its hidden DRQ comment (visible `[[DR-PLAN]]` is hidden in card mode since rc5) —
  restores the «Хочу поправить» text-edit continuation.
- Guard: a merged brief+report message (card flow appends the report into the same
  message) is NOT a pending plan — requires absence of report markers and len < 1500,
  otherwise every next user message after a report would re-trigger DR.
- Text fallback when the native card is unavailable now appends the visible marker
  (measured: `__event_call__` exists on API turns but the card dies with
  "Client session disconnected" → brief ended without marker → eval + next-turn
  detection both broke).
- evals: REPORT_MARKERS tightened to DR-report-only signals (## Источники,
  [источник](, сборка без LLM-синтеза, legacy footer strings) — generic
  «источник» false-fired expect_dr_evidence=False on honest chat answers.

## [5.1.0-rc5/rc5b/rc6] — 2026-12-01 — canary `ndrouter_v51` (DEPLOYED to canary; prod gate: evals)

Output-quality release for user complaint «мусора куча» + synthesis reliability.

### Changed — `pipelines/nd_router_v4.py`
- **rc5**: debug footer (Gates A–G, timing, tokens, support/citation lines) hidden behind
  new valve `dr_debug_footer` (default **off**) — users get the clean report only.
- **rc5**: synthesis no longer dies on the generic 90s timeout: one 300s attempt on the
  main model, then one 180s retry on M_MID (observed before fix: synth=272s → 3 retries →
  mechanical «сборка без LLM-синтеза» fallback every time). `_llm` gained `timeout_s`/`attempts`.
- **rc5/rc5b**: user-visible strings localized — gap lines («достигнут лимит раундов
  поиска», «бюджет исчерпан, смежная область пропущена…»), fact-check gap, fallback report
  tiers («утверждение (уверенность: низкая) — …» instead of raw `[CLAIM/low]`).
- **rc5**: card flow embeds DRQ as invisible HTML comment only; visible `[[DR-PLAN]]`
  marker remains in text-fallback mode (`_format_plan_brief(visible_marker=not use_card)`).
- **rc6**: classifier example added — «подбери подарок ребёнку 8 лет на 3000 рублей» ->
  research (measured flake: 3×chat votes on a product-selection query that passed baseline).

### Fixed — `evals/run_evals.py`
- DR-evidence markers (`support pass`, `ledger=`) lived in the now-hidden debug footer →
  expect_dr_evidence false-fails. Markers extended: + «источник»/sources/«verified through».
- `--compare` crashed on invalid `%+,d` format spec (never exercised before).

### Verified
- Live DR (coffee/espresso, standard, `ndrouter_v51.auto`): 6/6 hygiene checks PASS —
  LLM synthesis present, no debug footer, no `[[DR-PLAN]]`, no English gaps, no tier tokens.
- Canary DB md5 == git HEAD at each push (rc5 `9be98b6a`, rc5b `2b8c3df9`, rc6 `7e24df93`).

## [1.1.0-rc1] — 2026-11-30 — v5 Auto-Mode branch (feat/dr-v5-plan-review-support, NOT deployed)

Deep-research parity with ChatGPT Deep Research + thinking, per the three agreed criteria:
editable research brief, claim-source verification, OWUI-native features.

### Added — `pipelines/nd_router_v4.py` (v5 in-place; new valves safe-by-default)
- **Plan review (Phase 3.6)**: standard/deep pause after planning and emit a readable
  research brief (target, key questions, areas + planned queries, forbidden assumptions,
  budget). Original query rides back in a hidden `[[DR-PLAN]]<!--DRQ:b64-->` comment, so the
  clarify -> plan -> confirm chain is stateless-safe; "ok" = approved, anything else =
  binding plan edits (P_PLANNER honors them). One round; valve `dr_plan_review` auto|off.
- **Support pass (Phase 7.5)**: separate adjudication claim-quote (cheap model, <=48 rows,
  batches of 12): supports / insufficient / contradicted. insufficient -> confidence
  downgrade; contradicted -> low + contradiction row + surfaced in synthesis and gates
  footer. Attacks the measured industry gap: actual citation support 39-77% vs >94% formal
  citation validity.
- **Thinking (`dr_thinking` valve, default medium)**: reasoning_effort passthrough for
  synthesis + critic calls; non-200 retry drops the param (backend-safe).
- Clarify/plan markers now scan last 4 assistant messages (chain-safe).

### Changed
- Synthesis prompt: support=insufficient|contradicted claims are never presented as
  established (caveats/contradictions only). Gates footer gained the support-pass line.

### Skill (`skills/deep-research`, validator green)
- Methodology: Phase 3.6 plan approval, Phase 7.5 support adjudication; ledger template
  support statuses; SKILL.md citation-laundering rule (quote must ESTABLISH the claim),
  plan-skip pitfall.

### Verified
- py_compile OK; standalone import; unit checks: DRQ roundtrip (UTF-8/special chars),
  plan-ok regex, brief formatting, support verdict application, marker blob scan.

## [1.0.0] - 2026-11-29
### Deployed
- `pipelines/deep_research.py` installed into prod OWUI (ns owui) as function `deep-research`,
  type=pipe, is_active/is_global=true; loaded from DB, exposed to all users as model "Deep Research".
- Valves: main_model=nd/gpt-oss-120b, cheap_model=nd/gpt-oss-20b, mode=auto.
- E2E smoke (in-pod direct invoke, quick mode): structured report, sources, gates A-G,
  critic-loop footer line, 1 search + 4 fetches.
- Deployment notes: OWUI deploy pinned to node proxmox (nodeSelector) — pod had drifted to opi6
  and began pulling the image over NFS.

## [0.14.0] — 2026-11-29 — Deep Research Skill: three waves + critique

### Added
- Wave structure (Wave I core → Wave II adjacent expansion → Wave III assembly).
- Phase 10 Core critique (Pass 1): 8-check adversarial review + adjacent-expansion
  decision with one-sentence relevance trace per candidate.
- Phase 11 Adjacent-area expansion: bounded mini-cycles (≤3 areas standard, ≤4 deep)
  with per-area Pass 2 mini-critique; ledger rows tagged [adjacent].
- Phase 13 Answer critique (Pass 3) + bounded gap-fill loop (≤5 targeted queries
  standard; ≤10 and ≤2 rounds deep) with reported loop line.
- `references/critique-pass.md`; Gate G «Critique» in completion criteria
  (quick mode satisfies via mini Pass 3).

### Changed
- Synthesis renumbered Phase 10 → 12; gates reported B–G.
- SKILL.md: expansion/gap-fill consume mode budgets; pitfalls «expansion drift»,
  «critic theater»; validator OK (12,527 chars, 13 refs, 0 warnings).

## [Unreleased] — 2026-11-10

### Added — Deep Research Skill (`skills/deep-research/`)
- `SKILL.md` — Open WebUI-native skill (frontmatter limited to documented keys
  `name`/`description`; OWUI standard body sections; ~10.5k chars, within the
  documented 20,000-char read limit). Adaptive modes quick/standard/deep with hard
  tool budgets; 10-phase research procedure; evidence-ledger discipline; completion
  gates A–F; honest tool-availability degradation.
- `references/research-methodology.md` — full phase specification including query
  perspectives and falsification rounds.
- `references/source-evaluation.md` — contextual source hierarchy, evaluation
  criteria, decision rules, confidence labels.
- `references/fact-checking.md` — Phase-9 independent verification checklist
  (universal + software-version-specific + scientific evidence ladder).
- `references/citation-policy.md` — Open WebUI citation mechanics (v0.13.3: only
  `fetch_url`-read pages become citations; snippets not citable) + integrity rules
  + anti-patterns.
- `references/openwebui-integration.md` — verified capability matrix, exact built-in
  tool names/signatures (`search_web`, `fetch_url`, KB tools, `delegate_task`),
  provider & loader notes, admin minimum-configuration checklist. Grounded in
  official docs, verified 2026-11-10 against v0.13.3.
- `references/research-completion-criteria.md` — gates A–F detail, mode-specific
  expectations, budget-exhaustion rule.
- `templates/research-plan.md`, `templates/evidence-ledger.md`,
  `templates/final-report.md` — reusable working artifacts.
- `examples/technical-research.md`, `examples/comparative-research.md`,
  `examples/current-information-research.md` — illustrative walkthroughs
  (explicitly marked as teaching material, not run results).
- `tools/validate_skill.py` — structural validator (frontmatter spec, section
  completeness, bundled-file reachability, size limits). Executed: passes.
- `evaluation/scenarios.md` — 10-scenario evaluation suite with 12-criterion,
  24-point rubric and an execution status log (EXECUTED / SIMULATED / REQUIRES-OWUI).

### Documentation
- `README.md` rewritten sections: project now spans two independent capabilities —
  Auto Tool Permissions (shim + docs/) and the Deep Research Skill — with an
  explicit four-way distinction (Auto Tool Permissions vs Deep Research Skill vs
  Open WebUI native web search vs optional sub-agents), import instructions, and a
  capability checklist.
- `docs/04-skill-separation.md` — design decision record: why the skill and the
  permission shim stay architecturally independent.

### Preserved (audit)
- `shim/` (app.py, test_app.py, Dockerfile, deployment.yaml, requirements.txt,
  runserver.py) and `docs/00–03, plan, report` untouched — zero diff. Baseline
  `pytest shim/test_app.py`: 12 passed (re-confirmed 2026-11-10 after skill work).


## v4.0.0 (2026-11-30) — Авто Режим v4: merged single-pipe (nd-router + embedded Deep Research)
- pipelines/nd_router_v4.py: единый самодостаточный пайп «Авто Режим v4.0.0» — DR-движок встроен
  (DeepResearchEngine), function-to-function вызов удалён (нет dr_function_id/двойного хопа).
- v4 improvements: параллельные волны I/II (asyncio.gather + semaphore dr_concurrency 2..8,
  45s на страницу), clarify-раунд (dr_clarify auto|off, маркер [[DR-CLARIFY]], 1 раунд),
  citation pass (механический strip [n] без fetched-url + cheap-JSON drop pass),
  метрики в футере (timing по фазам + токены), effort-scaling/source-quality в P_PLANNER,
  search_budget_month (legacy search_budget_day fallback), log.info на всех DR-гейтах.
- deep_research.py остаётся как standalone-функция для селектора моделей; прод nd-router
  будет переведён на v4 после канареечных live-проб (canary id nd-router-canary).


### classifier tweak (2026-11-30, live)
- QUESTIONS.domain.research критерии расширены: «подбор и рекомендации (чай/товар/книга/хобби,
  идеи подарков) — если опираемся на реальный ассортимент, цены и отзывы». Такие вопросы
  теперь получают domain=research и при depth>=medium сами уходят в Deep Research
  (проверено живьём: «какой ещё чай» -> research/medium/personal; чат и матмодель не изменились).
- `dr_trigger_depth` default `heavy` -> `medium` (plan v4 п.2 — builder не донёс; теперь по спецификации).
- Zero-source guard: если DR-отчёт собран с ledger=0 (ни одного загруженного источника),
  роутер считает DR провалившимся и отдаёт обычный ответ вместо бесполезного
  «невозможно определить» (проверено живьём на чайном запросе: 76.6s, чистый ответ без футера).
- Прод: db md5 9f223b5fdd1c403155c1b94c83341bc6 == репо.
- Классификатор: self-consistency (3 параллельных вызова /decisions, мажоритарный
  домен, приоритет research при ничьей) + явное исключение в критерии psychology
  («подбор товаров/напитков/хобби — не психология»). Причина: линейный вызов
  нестабилен — чайный запрос живьём улетел в psychology/light и DR не запустился.
  После фикса 5/5 прогонов = research/medium. Прод md5 27f4ff886b8d9bb7fdfb2ab5292ba062.
- Honcho read-side hygiene: _mem_sync skips gateway-internal stubs
  ("[INTERNAL NOTIFICATION", "[OUT-OF-BAND", "[SKILL_PRUNED]", "[CONTEXT COMPACTION")
  that Hermes TG stores under the user peer — keeps unified per-person memory
  (user design) but out of OWUI prompt context. Prod md5 в выводе.
- nosearch mode now also suppresses Deep Research (DR has its own search
  backend and previously ignored the mode gate). Verified: same tea query in
  nd-router.nosearch -> no DR, 19.9s, pure-model answer. Prod md5 d60ba1f7.
