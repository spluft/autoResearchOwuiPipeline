# Авто Режим v4.0.0 — OWUI pipe install

Single production pipe for Open WebUI v0.13.5 (`ghcr.io/open-webui/open-webui:v0.13.5`).
`nd_router_v4.py` = manifold router (domain/depth classifier via nd-adapter `/decisions`,
3-vote self-consistency) + Honcho per-person memory read/write + web-search route +
**embedded Deep Research engine** (13 phases / 3 waves, gates A-G, citation pass,
ledger, clarify, `/dr` `/dr-off` directives). No cross-function calls, no separate
`deep-research` function required.

## Install

1. Admin -> Workspace -> Functions -> Add Function -> Add Pipe.
2. Paste the whole content of `nd_router_v4.py`. Save (module-level `Pipe` alias).
3. Valves (all optional — prod runs on defaults):
   - `main_model` / `cheap_model` — DR synthesis / aux models.
   - `dr_trigger_depth` — `medium` (default): research+medium queries go to DR;
     `heavy` = only heavy ones.
   - `enable_decisions`, `enable_honcho`, `enable_search`, `enable_distill` — subsystem toggles.
   - `search_budget_month` — monthly search quota.
4. The function id must stay `nd_router_pipe` if reusing an existing DB binding.
5. Deploy = update function content in OWUI (or directly in postgres `function` table,
   `id='nd-router'`), then verify md5 round-trip and run a live probe (AST/compile does
   not catch runtime log-arity bugs — see CHANGELOG 2026-11-30).

## Notes

- Honcho: unified per-person memory — OWUI users map by email to workspaces
  (`hermes-spluft`, `hermes-wifu`, `hermes-family`); reads filter gateway-internal stubs.
- DR with zero fetched sources is treated as failure -> normal-route answer instead of
  an empty report.
- `pipelines/archive/` holds superseded standalone `deep_research.py` (v1) and
  `nd_router.py` (v3); the DB function `deep-research` is deactivated (2026-11-30).
