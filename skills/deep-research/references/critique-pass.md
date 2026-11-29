# Critique Passes — adversarial review at three points

A critique pass is an evaluation, not a rewrite: the critic produces FINDINGS; the
editor (you, in a separate step) applies them. Run each pass by re-reading the
ledger/draft — never from memory of how good the research felt. A pass that found
nothing without inspecting specific rows did not run.

Independence ladder: sequential fresh-eyes re-read (always) → separate
`delegate_task` for Pass 3 in deep mode when the tool exists (true independence;
give it the draft + ledger only, no search notes — its claims arrive as CLAIMS).

## Finding format

`{id, pass, severity, location, problem, evidence, fix_action}`

- severity: **blocker** (a conclusion is wrong or unsupported) · **major** (material
  gap a reader would be harmed by) · **minor** (polish).
- fix_action: `query` (new targeted search) · `downgrade` (FACT→CLAIM→HYPOTHESIS or
  lower confidence) · `remove` · `restructure` (text edit, no new evidence).
- Blocker/major findings must be fixed, downgraded or moved to Unresolved questions —
  never dropped silently. Minor findings: fix if cheap.

## Pass 1 — Core critique (Phase 10, after fact-check, before expansion)

Against the core findings + ledger, row by row:

1. **Right question?** Conclusions answer the Phase-1 real question, not the phrasing.
2. **Overclaiming** — every conclusion's strength ≤ its ledger evidence tier.
3. **Single-source load-bearing facts** — flagged, or corroboration found.
4. **Missing counterargument** — state the strongest steelman against your own
   conclusion; if it holds, the report must carry it.
5. **Causal leaps** — correlation reported as cause; who actually claims the link?
6. **Time/version/entity drift** — historical facts with today's framing; v2 docs
   certifying v3 behavior; same-name entities.
7. **Hidden assumptions** — anything the conclusion relies on that Phase 1 did not
   list.
8. **Falsifiability** — name what evidence would change the conclusion; if nothing
   could, the conclusion is unfalsifiable rhetoric — flag it.

Then DECIDE Wave II: which adjacent areas are needed to answer the real question
(causes, mechanisms, comparisons, risks/practice, adjacent entities)? Each candidate
must trace to the original question in one sentence — that sentence is the drift
check. Candidates that fail it are cut, not researched.

## Pass 2 — Area mini-critique (Phase 11, per adjacent area)

Five checks only: relevance-trace still holds; no single-source load-bearing fact;
no overclaiming vs tier; recency adequate; citations match fetched pages. Findings
beyond these five mean the area is actually core work — fold it into Wave I findings.

## Pass 3 — Answer critique (Phase 13, after synthesis)

Against the assembled draft:

1. **Answer-first**: the first sentences answer the original question directly —
   details follow, not bury it.
2. **Summary integrity** — executive summary introduces no claim stronger than the
   body; every summary sentence citable.
3. **Strength match** — hedging/confidence in prose equals ledger confidence; no
   "studies show" without a study row.
4. **Contradictions visible** — registered disputes shown as disputes; not smoothed
   into false consensus; agreed-on topics NOT given fake controversy.
5. **Citation integrity** — cite adjacent to its claim; every cited URL was fetched
   and contains the support; no homepages for specific claims.
6. **Recommendations tagged** and separated from findings; no marketing adjectives
   (powerful/robust/seamless...).
7. **Reader's next question** — what would the reader immediately ask that the report
   doesn't address? If answerable within budget → gap-fill query; else Unresolved.
8. **Proportionate length** — mode ceremony matches mode (a quick answer wearing a
   deep report is a lie about effort).

## Gap-fill loop (Phase 13)

Findings with `fix_action=query` → targeted queries (≤5 standard; ≤10 and ≤2 loop
rounds deep). New evidence goes through the normal ledger + fact-check before being
used; then re-check only the affected findings. Loop ends when no blocker/major
remains or budget is exhausted — on exhaustion, downgrade/remove the affected claims
and list them under Unresolved. Report one line: `critic loop: N findings, M fixed,
K downgraded` — an unreported loop is an unexecuted loop.
