# Research Methodology — full phase specification

Load this at the start of standard/deep mode. SKILL.md holds the compact version;
this file is the authority when detail matters.

## Research waves (v0.14)

Wave I — core (Phases 1–9): answer the core question with evidence.
Wave II — expansion (Phases 10–11): critique core findings, then research only the
adjacent areas the real question needs.
Wave III — assembly (Phases 12–13): synthesize, critique the answer, gap-fill within
budget, finalize. A wave is not entered until the previous wave's findings are in the
ledger. Quick mode: skip Wave II; run Pass 3 as a single checklist read with no
gap-fill queries.

## Phase 1 — Understand the request

Before searching anything, establish:

- **The actual research question.** Restate it in one sentence. Users often ask a
  proxy question ("is X good?") for a real decision ("should we migrate?"). Answer
  the real one; note the distinction.
- **Key entities & terminology:** products, projects, people, orgs, standards,
  acronyms, non-English synonyms worth querying.
- **Temporal scope:** "current" as of what date? Which versions/releases are in
  play? Historical questions need the time of the event, not today's framing.
- **Geographic/organizational scope** where it changes the answer.
- **Required evidence level:** a snippet suffices for trivia; version-specific
  technical claims need official docs or source code; scientific claims need study
  designs.
- **Ambiguity:** alternative interpretations. If one interpretation is 90% likely,
  proceed and state the reading; if genuinely 50/50 and expensive, ask one targeted
  question.
- **Forbidden assumptions:** what you must NOT assume (that a feature exists in the
  user's version, that a vendor's claim is current, that two same-named things are
  the same thing).
- **Pre-conditions:** what must be established before anything else makes sense
  (e.g. "which product is actually meant", "what version is deployed").

## Phase 2 — Decompose

Split complex questions into 2–6 independent research areas. For each:

- objective (one sentence), key questions (bullets), relevant terminology,
  likely primary sources, required evidence (what closes the area),
  potential contradictions, expected output.

Reject subtasks that do not contribute to the main question — a decomposition into
ten decorative buckets is worse than three honest ones. For complex topics, build a
**dependency map**: which questions must be answered before others can be scoped
(e.g. you cannot compare "performance" before you know which versions are compared).

## Phase 3 — Search strategy generation

Several complementary queries per area; every query has a stated purpose and a
distinct perspective from this list:

1. **General concept** — how the topic is discussed at large.
2. **Exact terminology / named entities** — quoted phrases, official names, acronyms,
   translations, common misspellings.
3. **Official documentation & primary sources** — `site:`-style limits if the engine
   supports them; "official documentation", "specification", "RFC", "whitepaper".
4. **Technical implementation / source code** — repository paths, issue tracker terms,
   commit/release-note wording, config key names.
5. **Scientific papers / formal studies** — when the domain has them: study names,
   "meta-analysis", "randomized", journal/preprint venues.
6. **Independent analysis / expert commentary** — practitioners unaffiliated with the
   vendor.
7. **Critical perspectives & documented failures** — "problems with", "limitations
   of", "why X failed", "security issues", "known bugs".
8. **Recency / version-specific** — year, release name, "changelog", "breaking
   changes".

Do not repeat a query with cosmetic rewording. If a query returns junk, change the
perspective, not the adjectives. Include at least one **falsification query** per
critical claim — search for evidence the claim is WRONG.

## Phase 3.6 — Plan approval (v5)

In standard/deep modes the pipeline shows the user an editable research brief before
spending the fetch budget: target, key questions, areas with planned queries, forbidden
assumptions, mode/budget limits. The user confirms ("ok") or edits scope; edits are
binding instructions for the re-planned search. One approval round per research; the
approved direction must survive re-planning. If the surface has no approval round, skip.

## Phase 4 — Initial discovery

Run the first round. For each hit judge: relevance to the actual question, authority
of the publisher, recency, originality (is this the origin or a copy), source
independence (two outlets reprinting one wire story = one source), presence of primary
evidence, detectable bias (vendor blog, affiliate content). Build a preliminary
source map: strong primary candidates / useful secondary / community signal / missing
areas / suspected contradictions / pages that must be fetched.

Search snippets are discovery material, never evidence for complex claims.

## Phase 5 — Full-page source investigation

Fetch relevant sources and read the original documents. Per inspected source record:
exact title, publisher/author, URL, publication date, last-updated if available,
access date, source type, relevant findings, specific supporting evidence,
limitations, conflicts of interest, your confidence.

Rules:

- Never infer page contents from title or snippet.
- Inaccessible (paywall, 403, JS-required, truncated): log in the ledger's
  rejected-sources table with consequence; never write as if it were read.
- Follow links discovered inside fetched pages when they lead to the primary source
  (the doc page links the RFC; fetch the RFC).
- For software: prefer the project's own repo/docs/issues over third-party tutorials
  explaining the feature.

## Phase 6 — Evidence extraction (ledger)

Maintain the ledger continuously (see `templates/evidence-ledger.md`). Keep strictly
distinct: established facts, claims made by a source, interpretations, hypotheses,
recommendations, unverified assumptions. Consequence of blurring them: the report
launders an opinion into a fact.

## Phase 7 — Iterative research and gap detection

After each round, audit every area:

- Have all key questions been answered?
- Are sources authoritative enough for the evidence level set in Phase 1?
- Have primary sources been located (not just articles about them)?
- Any claim resting on a single source that matters?
- Is the information current enough for the question?
- Any unresolved technical detail a practitioner would notice?
- Any contradiction still unexplained?

Turn each gap into a targeted query: find the original spec behind the secondary
article; the actual source-code implementation behind a documentation claim; known
limitations and failure reports; whether a feature exists in the EXACT version
asked about; independent evidence challenging the attractive conclusion; whether an
apparent contradiction is just a version difference.

Stop when additional searches are unlikely to materially change the conclusion, or
when remaining gaps are explicitly documented. Respect mode budgets (SKILL.md table);
budget exhaustion forces "document gaps and conclude", not silent overrun.

## Phase 7.5 — Support adjudication (v5)

Before contradiction analysis, re-check each ledger row that has a quote: does the quote
actually establish the claim, or is it merely topically related? Mark every cited row
`supports` / `insufficient` / `contradicted`. A claim more specific than its quote is
`insufficient`, not `supports`. Downgrade confidence for `insufficient`, cap
`contradicted` at low and route both into the contradiction table or documented gaps.
This pass exists because formally valid citations are usually not actually supportive:
real citation-support rates in deep-research systems measure 39–77%, not 100%.

## Phase 8 — Contradiction analysis

Actively attempt to disprove preliminary conclusions — do not optimize for confirming
the first hypothesis. For each important disputed claim: enumerate the competing
explanations; inspect the evidence behind each; compare source dates and versions;
check genuine independence (did both sides use the same original measurement?);
identify methodology/context differences; state which explanation is better
supported and why. If reliable sources simply agree, do not stage a fake debate. If
the contradiction survives your analysis, keep it visible in the report.

## Phase 9 — Independent fact-checking

A dedicated pass BEFORE final synthesis — an independent evaluation of the research,
not a restatement of conclusions. See `references/fact-checking.md` for the full
checklist. Log what was checked and what failed/downgraded.

## Phase 10 — Core critique (Pass 1)

After fact-checking, before any expansion: re-read findings against the ledger using
`references/critique-pass.md` Pass 1 (eight checks incl. steelman and falsifiability).
Produce findings in the finding format; then decide Wave II from surviving gaps:
adjacent areas that contribute to answering the real question (causes, mechanisms,
comparisons, risks/practice, adjacent entities). One-sentence relevance trace per
candidate — fail means cut. Quick mode ends the core wave at Phase 9.

## Phase 11 — Adjacent-area expansion

For each approved adjacent area (≤3 standard, ≤4 deep): mini-cycle — 2–3 targeted
queries (Phase 3 perspectives), fetch ≤5 sources, ledger rows tagged [adjacent],
mini fact-check + Pass 2 mini-critique. Delegatable per area via `delegate_task`;
returned findings stay CLAIM until spot-checked. Costs count against the mode budget —
on shortage drop areas tail-first and document. Adjacent findings enrich context; a
core conclusion changes only through Phase 12's contradiction analysis.

## Phase 12 — Synthesis

Answer the ORIGINAL question; explain how findings relate; do not emit a string of
source summaries. Follow `templates/final-report.md`; adjacent context gets its own
subsections, never mixed silently into core findings. No new claims may appear in
Conclusions that are not established above. Citations sit next to the claims they
support and point to fetched documents. State "verified through <date>". Run gates
B–G and report them.

## Phase 13 — Answer critique, gap-fill, finalize

Read the assembled draft as an adversary (`references/critique-pass.md` Pass 3; deep
mode: optionally a fresh `delegate_task` given draft + ledger only, its output is a
CLAIM). Every blocker/major finding gets an action: restructure/downgrade/remove
immediately; `fix_action=query` goes to bounded gap-fill (≤5 targeted queries
standard; ≤10 and ≤2 rounds deep) whose new evidence passes the ledger + fact-check
before use. Converge (no blocker/major left) or exhaust budget — on exhaustion
downgrade/remove affected claims and list them under Unresolved. Report the loop line
(`critic loop: N findings, M fixed, K downgraded`); run Gate G before delivering.
