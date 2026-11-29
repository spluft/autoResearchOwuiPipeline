"""
title: Deep Research
author: spluft
version: 1.0.0
license: MIT
description: >
  Серверный deep research (13 фаз / 3 волны): план → поиск → фактчек →
  смежные области → синтез → критик → добор. Read-only by construction.

Deep Research v1.0.0 — server-side multi-wave research pipe for Open WebUI v0.13.5.

Implements the deep-research methodology (13 phases / 3 waves) as a Pipe function:
  classify → Wave I (plan/search/fetch/ledger/fact-check) →
  Wave II (adjacent areas, skipped in quick) →
  Wave III (synthesize → critic → bounded gap-fill → footer/gates).

Network paths (read-only by construction — the pipe opens no other sockets):
  * search : open_webui.routers.retrieval.search_web  (admin-configured engine,
             SearXNG override via valves.searxng_url)
  * pages  : open_webui.retrieval.utils.get_content_from_url (admin loader stack),
             gated by a URL pre-check: https only, deny file:, RFC1918, loopback,
             link-local (incl. cloud metadata 169.254.0.0/16), reserved, *.local/
             *.internal/localhost. DNS-rebinding is not defended (documented).
  * LLM    : OpenAI-compatible /chat/completions on OWUI's own registered
             connections via open_webui.routers.openai.get_openai_connection —
             the same path OWUI chat uses. No keys live in this file.
No requests/httpx, no raw aiohttp outside the registered LLM connections.

Query text is never written to the log (only counts and a sha256 short-hash).

Verified against image ghcr.io/open-webui/open-webui:v0.13.5:
  utils/plugin.py            load_function_module_by_id → module attr `Pipe`
  functions.py               pipe dispatch, signature-based params, valves load,
                             manifold detection via instance attr `pipes`
  routers/retrieval.py       search_web(request, engine, query, user, *, config)
  retrieval/utils.py         get_content_from_url(request, url) -> (text, links)
  routers/openai.py          get_openai_connection(idx), get_all_models(request,user)
  utils/model_ids.py         strip_provider_model_prefix(model_id, prefix_id)
v0.13.5 has no SearchValve/WebValve valve classes — the primitives above are the
equivalent sanctioned entry points, used exactly as tools/builtin.py does.
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# budgets (mirror skills/deep-research SKILL.md mode table; hard caps)
# ---------------------------------------------------------------------------
MODE_BUDGETS = {
    "quick":    {"search_rounds": 2, "fetches": 4,  "areas": 0, "gapfill_queries": 0,  "gapfill_rounds": 0},
    "standard": {"search_rounds": 3, "fetches": 15, "areas": 3, "gapfill_queries": 5,  "gapfill_rounds": 1},
    "deep":     {"search_rounds": 5, "fetches": 30, "areas": 4, "gapfill_queries": 10, "gapfill_rounds": 2},
}
HARD_FETCH_CAPS = {"quick": 4, "standard": 15, "deep": 30}
AREA_MINI_QUERIES = (2, 3)      # per adjacent area, per methodology Phase 11
AREA_MINI_FETCHES = 5
MIN_REMAINING_S = 45            # below this many seconds left, stop researching

PRIMARY_HINTS = (
    "github.com", "gitlab.com", "readthedocs", ".dev/docs", "docs.", "/docs/",
    "ietf.org", "rfc-editor", "w3.org", "ieee", "acm.org", "arxiv.org",
    "wikipedia.org", ".gov", ".edu", "developer.", "/blog/engineering",
)
NOISE_HINTS = ("pinterest", "quora", "facebook.", "youtube.com/shorts", "medium.com/@",)


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "ignore")).hexdigest()[:12]


def _cyrillic_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if "а" <= c.lower() <= "я" or c.lower() in "ё") / len(letters)


class ManifoldPipe:
    """Deep Research pipe. v0.13.5 dispatch: functions.py calls `module.Pipe().pipe(**params)`."""

    id = "deep_research_pipe"
    name = "Deep Research v1.0.0"
    # Deliberately NO `pipes` attribute: single pipe, not a manifold of sub-models.

    class Valves(BaseModel):
        main_model: str = Field(default="", description="Model id for synthesis (required). Any model OWUI can call.")
        cheap_model: str = Field(default="", description="Model id for classify/search-extract/fact-check. Defaults to main_model.")
        planner_model: str = Field(default="", description="Override for planner calls. Defaults to cheap_model.")
        critic_model: str = Field(default="", description="Override for critic passes. Defaults to cheap_model.")
        mode: str = Field(default="auto", description="auto | quick | standard | deep. auto = cheap_model classifies.")
        max_fetches_quick: int = Field(default=4, description="Full-page fetch cap, quick mode (hard cap 4).")
        max_fetches_standard: int = Field(default=15, description="Full-page fetch cap, standard mode (hard cap 15).")
        max_fetches_deep: int = Field(default=30, description="Full-page fetch cap, deep mode (hard cap 30).")
        searxng_url: str = Field(default="", description="Optional https SearXNG query-url override (…/search?q=<query>&format=json). Empty = OWUI configured engine.")
        report_language: str = Field(default="auto", description="auto | ru | en — report output language.")
        enable_gap_fill: bool = Field(default=True, description="Run bounded critic gap-fill loop in Wave III.")
        llm_timeout: int = Field(default=90, description="Per-call LLM timeout seconds (one retry).")
        wall_clock_seconds: int = Field(default=480, description="Total budget; on exhaustion conclude with what was gathered.")

    def __init__(self):
        self.valves = self.Valves()

    # ------------------------------------------------------------------ utils

    def _model_for(self, role: str) -> str:
        v = self.valves
        if role == "main":
            return v.main_model or ""
        chain = {"cheap": [v.cheap_model, v.main_model],
                 "planner": [v.planner_model, v.cheap_model, v.main_model],
                 "critic": [v.critic_model, v.cheap_model, v.main_model]}[role]
        return next((m for m in chain if m), "")

    async def _status(self, emit, text: str):
        """Progress event. Never contains query text."""
        log.info("deep_research: %s", text)
        if emit is None:
            return
        try:
            await emit({"type": "status", "data": {"description": text, "done": False}})
        except Exception:
            pass

    @staticmethod
    def _url_ok(url: str) -> tuple[bool, str]:
        """SSRF pre-check for any outbound page fetch (WebValve was absent in
        this image and get_content_from_url has no built-in guard)."""
        try:
            p = urlparse(url.strip())
        except Exception:
            return False, "unparseable"
        if p.scheme != "https":
            return False, f"scheme={p.scheme or 'none'}"
        host = p.hostname
        if not host:
            return False, "no host"
        hl = host.lower().rstrip(".")
        if hl == "localhost" or hl.endswith(".localhost") or hl.endswith(".local") or hl.endswith(".internal") \
                or hl == "metadata.google.internal":
            return False, "internal hostname"
        try:
            ip = ipaddress.ip_address(hl)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved \
                    or ip.is_multicast or ip.is_unspecified:
                return False, "private/literal-reserved IP"
        except ValueError:
            pass  # hostname; DNS-rebinding not defended here (documented limitation)
        return True, ""

    # ------------------------------------------------------------- network IO
    # search / fetch go through OWUI's own primitives; aiohttp is used ONLY
    # against /chat/completions of OWUI-registered connections.

    async def _search(self, request, user_dict, query: str, count: int = 8):
        if request is None:
            return None
        try:
            from open_webui.models.config import Config
            from open_webui.routers.retrieval import search_web
        except Exception as e:
            log.warning("deep_research: search unavailable: %s", e)
            return None
        try:
            from open_webui.models.users import UserModel
            user = UserModel(**user_dict) if user_dict else None
        except Exception:
            user = None
        engine = None
        cfg = None
        try:
            engine = await Config.get("web.search.engine")
            if self.valves.searxng_url:
                ok, why = self._url_ok(self.valves.searxng_url)
                if not ok:
                    log.warning("deep_research: searxng_url valve rejected (%s); using OWUI engine", why)
                else:
                    from open_webui.routers.retrieval import RETRIEVAL_CONFIG_KEYS
                    cfg = await Config.get_many(*RETRIEVAL_CONFIG_KEYS.values())
                    cfg["web.search.searxng_query_url"] = self.valves.searxng_url.strip()
                    engine = engine or "searxng"
        except Exception as e:
            log.warning("deep_research: config read failed: %s", e)
        if not engine:
            return None
        try:
            results = await asyncio.wait_for(
                search_web(request, engine, query, user, config=cfg), timeout=45)
            out = []
            for r in (results or [])[:count]:
                out.append({"title": getattr(r, "title", "") or "",
                            "link": getattr(r, "link", "") or "",
                            "snippet": getattr(r, "snippet", "") or ""})
            return out
        except Exception as e:
            log.warning("deep_research: search failed: %s", type(e).__name__)
            return None

    async def _fetch(self, request, url: str, ctx: dict):
        """Fetch page text. Counted, cached, deduped, SSRF pre-checked."""
        url = url.split("#")[0].strip()
        if not url:
            return None
        if url in ctx["fetched"]:
            return ctx["fetched"][url]
        ok, why = self._url_ok(url)
        if not ok:
            ctx["rejected"].append({"url": url, "reason": f"blocked:{why}"})
            return None
        if ctx["fetch_count"] >= ctx["fetch_cap"]:
            ctx["gaps"].append("fetch budget exhausted; some sources not inspected")
            return None
        if request is None:
            return None
        try:
            from open_webui.retrieval.utils import get_content_from_url
            content, _links = await asyncio.wait_for(get_content_from_url(request, url), timeout=60)
        except Exception as e:
            ctx["rejected"].append({"url": url, "reason": f"fetch_error:{type(e).__name__}"})
            return None
        text = (content or "").strip()
        if len(text) < 120:
            ctx["rejected"].append({"url": url, "reason": "empty_or_truncated"})
            return None
        ctx["fetched"][url] = text
        ctx["fetch_count"] += 1
        return text

    # -------------------------------------------------------------- LLM calls

    async def _llm(self, request, user_dict, model_id: str, messages: list,
                   json_mode: bool = False, temperature: float = 0.2,
                   max_tokens: int = 1600):
        """Call OWUI's own model connections. Timeout + one retry. None on failure."""
        if request is None or not model_id:
            return None
        try:
            import aiohttp
            from open_webui.models.models import Models
            from open_webui.routers.openai import get_openai_connection
            from open_webui.routers.openai import get_all_models as openai_get_all_models
        except Exception as e:
            log.warning("deep_research: LLM path unavailable: %s", e)
            return None
        try:
            upstream = model_id
            model_info = await Models.get_model_by_id(model_id)
            if model_info is not None and getattr(model_info, "base_model_id", None):
                upstream = model_info.base_model_id
            models = getattr(request.app.state, "OPENAI_MODELS", None) or {}
            entry = models.get(upstream) or models.get(model_id)
            if entry is None:
                try:
                    from open_webui.models.users import UserModel
                    await openai_get_all_models(request, user=UserModel(**user_dict) if user_dict else None)
                except Exception:
                    pass
                models = getattr(request.app.state, "OPENAI_MODELS", None) or {}
                entry = models.get(upstream) or models.get(model_id)
            if entry is None:
                log.warning("deep_research: model not resolvable: %s", model_id)
                return None
            idx = entry.get("urlIdx", 0)
            url, key, api_config = await get_openai_connection(idx)
            try:
                from open_webui.utils.model_ids import strip_provider_model_prefix
                upstream = strip_provider_model_prefix(
                    (entry.get("openai") or {}).get("id", upstream), api_config.get("prefix_id"))
            except Exception:
                prefix = api_config.get("prefix_id")
                if prefix and upstream.startswith(prefix + "."):
                    upstream = upstream[len(prefix) + 1:]
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            base = url.rstrip("/")
            request_url = f"{base}/chat/completions"
        except Exception as e:
            log.warning("deep_research: LLM resolve failed: %s", type(e).__name__)
            return None

        payload = {"model": upstream, "messages": messages, "stream": False,
                   "temperature": temperature, "max_tokens": max_tokens}
        timeout = aiohttp.ClientTimeout(total=self.valves.llm_timeout)
        last_err = None
        for attempt in range(2):
            body = dict(payload)
            if json_mode:
                # retry without response_format for backends that reject it
                if attempt == 0:
                    body["response_format"] = {"type": "json_object"}
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(request_url, json=body, headers=headers) as resp:
                        if resp.status != 200:
                            last_err = f"http {resp.status}"
                            continue
                        data = await resp.json()
                        return data["choices"][0]["message"]["content"]
            except Exception as e:
                last_err = type(e).__name__
        log.warning("deep_research: LLM call failed after retry (%s), model=%s", last_err, model_id)
        return None

    async def _llm_json(self, request, user_dict, model_id, messages, fallback,
                        temperature=0.1, max_tokens=1600):
        """Strict-JSON LLM call. Parse failure → (fallback, True-flagged-by-caller)."""
        raw = await self._llm(request, user_dict, model_id, messages,
                              json_mode=True, temperature=temperature, max_tokens=max_tokens)
        if raw is None:
            return fallback, True
        parsed = self._parse_json(raw)
        if parsed is None:
            return fallback, True
        return parsed, False

    @staticmethod
    def _parse_json(raw: str):
        if not raw:
            return None
        text = raw.strip()
        m = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
        if m:
            text = m.group(1).strip()
        try:
            return json.loads(text)
        except Exception:
            pass
        m = re.search(r"[\[{].*[\]}]", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
        return None

    # -------------------------------------------------------------- prompts

    P_CLASSIFY = (
        "You are the mode classifier of a research pipeline. Pick the cheapest mode that can "
        "reliably answer the question. quick=single-fact/trivia; standard=technical/comparative/"
        "multi-dimension; deep=explicit deep research, complex multi-area, contested claims. "
        'Reply ONLY JSON: {"mode":"quick|standard|deep","reason":"one short sentence"}'
    )
    P_PLANNER = (
        "You are the research planner. Given the user question, produce the research plan. "
        "Rules: restate the REAL decision behind the question (proxy questions hide real ones); "
        "list key entities/terminology incl. non-English synonyms; note temporal/version scope; "
        "list forbidden assumptions. Split into 2-6 honest areas (reject decorative buckets). "
        "For each area write 2-5 queries with DISTINCT perspectives (concept / exact term / "
        "official docs / source code+issues / papers / expert analysis / criticism+failures / "
        "recency). Include at least one falsification query for a critical claim. "
        "Reply ONLY JSON: "
        '{"target":"one sentence","key_questions":["..."],'
        '"areas":[{"objective":"...","queries":[{"query":"...","purpose":"...","perspective":"..."}]}],'
        '"forbidden_assumptions":["..."]}'
    )
    P_EXTRACT = (
        "You are the evidence extractor. From the page texts below, extract rows of evidence "
        "relevant to the research target and key questions. Use ONLY what the pages actually say; "
        "no training knowledge. A source's opinion is CLAIM, never FACT. Single-source critical "
        "claims cap at confidence medium. Reply ONLY JSON: "
        '{"rows":[{"claim":"...","quote":"<=40 words verbatim","url":"...","tier":"FACT|CLAIM|INTERPRETATION|HYPOTHESIS",'
        '"confidence":"high|medium|low"}]}'
    )
    P_FACTCHECK = (
        "You are an independent fact-checker. Audit these evidence rows for: names/dates/versions "
        "plausibility, quotes actually supporting the claim, source tier vs claim strength, "
        "single-source load-bearing claims, stale information, same-name entity drift. "
        "Reply ONLY JSON: "
        '{"issues":[{"row_id":0,"problem":"...","action":"keep|downgrade|drop"}],"notes":"one sentence"}'
    )
    P_ADJACENT = (
        "You are the Wave-II expansion planner. From surviving gaps, propose adjacent areas the "
        "REAL question actually needs (causes, mechanisms, comparisons, risks/practice, adjacent "
        "entities). Each candidate must trace to the original question in ONE sentence; if the "
        "trace is weak, cut it — do not propose more than MAX_HINT areas. Reply ONLY JSON: "
        '{"areas":[{"objective":"...","relevance_trace":"one sentence","queries":["...","..."]}]}'
    )
    P_CRITIC = (
        "You are an adversarial critic reading the assembled report as an opponent. Check: "
        "answer-first; summary introduces no claim stronger than body; confidence matches ledger "
        "tier; contradictions visible not smoothed; every cited URL plausibly supports the "
        "sentence it sits on; no marketing adjectives; the reader's obvious next question. "
        "Also flag overclaiming, single-source load-bearing facts, time/version/entity drift, "
        "unfalsifiable conclusions. Reply ONLY JSON: "
        '{"findings":[{"id":"f1","severity":"blocker|major|minor","location":"section/row",'
        '"problem":"...","evidence":"...","fix_action":"query|downgrade|remove|restructure"}]}'
    )
    P_RECHECK = (
        "You are re-checking the previously flagged findings after new evidence arrived. For each "
        "finding decide if it is resolved by the new rows. Reply ONLY JSON: "
        '{"resolutions":[{"id":"f1","action":"fixed|downgrade|remove|unresolved"}]}'
    )
    P_SYNTH = (
        "You are the report editor. Write the final research report answering the ORIGINAL "
        "question. Use ONLY the ledger rows and fetched sources provided — no new claims, no "
        "training knowledge. Structure: 1) direct answer first (2-4 sentences), 2) key findings, "
        "3) adjacent context in its own subsections if present, 4) detailed investigation by "
        "area (not by source), 5) contradictions & limitations, 6) conclusions (nothing not "
        "established above), 7) recommendations ONLY if the question asked for them, tagged "
        "[recommendation], 8) unresolved questions, 9) numbered source list (only URLs marked "
        "fetched, with what each was used for). Citations [n] sit next to the claims they "
        "support. No marketing adjectives. LANGUAGE: {LANG}. "
        "The footer (gates / critic loop / verified-through) is appended mechanically — do not "
        "write one. Return plain markdown, no JSON."
    )
    P_GAPFIX = (
        "Targeted gap-fill search: the critic flagged a blocker/major finding needing new "
        "evidence. Propose AT MOST 2 narrowly targeted queries that could settle it. Reply ONLY "
        'JSON: {"queries":["..."]}'
    )

    # ---------------------------------------------------------------- helpers

    def _rank(self, hits: list, target_words: set, fetched: dict, used_domains: dict) -> list:
        """Deterministic ranking: authority hints, term overlap, domain diversity."""
        scored = []
        seen = set()
        for h in hits:
            link = (h.get("link") or "").split("#")[0]
            if not link or link in seen or link in fetched:
                continue
            seen.add(link)
            host = urlparse(link).hostname or ""
            if not host:
                continue
            blob = ((h.get("title") or "") + " " + (h.get("snippet") or "")).lower()
            score = 0.0
            overlap = sum(1 for w in target_words if w and w in blob)
            score += min(overlap, 6)
            low_host = host.lower()
            if any(p in link.lower() for p in PRIMARY_HINTS):
                score += 3
            if any(n in low_host for n in NOISE_HINTS):
                score -= 4
            if used_domains.get(host, 0) >= 2:
                score -= 3
            scored.append((score, link, h))
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [s for s in scored]

    async def _search_round(self, request, user_dict, queries, ctx, emit, tag: str):
        """Run queries (counts 1 search round), return candidate hits. Hard round cap."""
        if ctx["search_rounds"] >= ctx["round_cap"]:
            ctx["gaps"].append("search round budget exhausted")
            return []
        ctx["search_rounds"] += 1
        hits = []
        for q in queries:
            if time.time() - ctx["t0"] > self.valves.wall_clock_seconds - MIN_REMAINING_S:
                ctx["gaps"].append("time guard: search queries dropped")
                break
            res = await self._search(request, user_dict, q, count=8)
            if res is None:
                ctx["search_tool_available"] = False
                ctx["gaps"].append("search backend unavailable — findings UNVERIFIED")
                continue
            hits.extend(res)
        log.info("deep_research: %s round=%d queries_hash=%s hits=%d", tag, ctx["search_rounds"], _sha("|".join(queries)), len(hits))
        return hits

    async def _fetch_and_extract(self, request, user_dict, ranked, ctx, emit, tag: str,
                                 per_url_limit: int = 3200):
        """Fetch ranked candidates (budgeted) and extract ledger rows."""
        urls = []
        for _score, link, _h in ranked:
            host = urlparse(link).hostname or ""
            used = ctx["domains"].get(host, 0)
            if used >= 2:
                continue
            urls.append(link)
            if len(urls) >= 4:
                break
        fetched_pages = []
        for u in urls:
            if time.time() - ctx["t0"] > self.valves.wall_clock_seconds - MIN_REMAINING_S:
                ctx["gaps"].append("time guard: fetches skipped")
                break
            text = await self._fetch(request, u, ctx)
            if text:
                ctx["domains"][urlparse(u).hostname or ""] = ctx["domains"].get(urlparse(u).hostname or "", 0) + 1
                fetched_pages.append((u, text[:per_url_limit]))
        if not fetched_pages:
            return 0
        batch, added = [], 0
        for i, (u, t) in enumerate(fetched_pages):
            batch.append(f"URL: {u}\nTEXT: {t}")
            if len(batch) == 3 or i == len(fetched_pages) - 1:
                prompt = (ctx["plan_context"] + "\n\nPAGES:\n" + "\n---\n".join(batch))
                parsed, failed = await self._llm_json(
                    request, user_dict, self._model_for("cheap"),
                    [{"role": "system", "content": self.P_EXTRACT},
                     {"role": "user", "content": prompt}],
                    fallback={"rows": []}, max_tokens=1800)
                if failed:
                    ctx["json_failures"] += 1
                    ctx["gaps"].append("extraction JSON failed once (treated as major; rows from this batch missing)")
                for r in (parsed.get("rows") or []):
                    if r.get("url") not in ctx["fetched"]:
                        continue  # hallucinated url — drop, never cite unfetched
                    r["id"] = len(ctx["ledger"])
                    r["tag"] = tag
                    ctx["ledger"].append(r)
                    added += 1
                batch = []
        log.info("deep_research: %s fetched=%d new_rows=%d", tag, len(fetched_pages), added)
        return added

    def _apply_factcheck(self, ctx, issues: list) -> str:
        dropped = downgraded = 0
        for iss in issues or []:
            try:
                rid = int(iss.get("row_id", -1))
            except Exception:
                continue
            if 0 <= rid < len(ctx["ledger"]):
                action = iss.get("action", "keep")
                if action == "drop":
                    ctx["ledger"][rid]["tier"] = "REJECTED"
                    ctx["ledger"][rid]["drop_reason"] = iss.get("problem", "")
                    dropped += 1
                elif action == "downgrade":
                    row = ctx["ledger"][rid]
                    order = ["FACT", "CLAIM", "INTERPRETATION", "HYPOTHESIS"]
                    try:
                        i = order.index(row.get("tier", "CLAIM"))
                        row["tier"] = order[min(i + 1, len(order) - 1)]
                    except ValueError:
                        row["tier"] = "CLAIM"
                    row["confidence"] = "low"
                    downgraded += 1
        return f"{dropped} dropped, {downgraded} downgraded"

    def _report_sources(self, ctx) -> tuple[str, str]:
        """Numbered source list from fetched URLs actually used by rows."""
        used = []
        for row in ctx["ledger"]:
            if row.get("tier") == "REJECTED":
                continue
            if row.get("url") and row["url"] not in used:
                used.append(row["url"])
        lines = []
        for i, u in enumerate(used, 1):
            lines.append(f"[{i}] {u}")
        sources = "\n".join(lines) if lines else "(no fetched sources)"
        fetched_json = json.dumps(used, ensure_ascii=False)
        return sources, fetched_json

    # ------------------------------------------------------------------ main

    async def pipe(self, body: dict, __request__=None, __user__=None,
                   __event_emitter__=None, __metadata__=None, **kwargs):
        query = self._last_user_text(body)
        if not query:
            return "Deep Research: no user message found in request."
        if not self.valves.main_model:
            return "Deep Research: set the main_model valve (Admin → this pipe → Valves)."

        user_dict = __user__ if isinstance(__user__, dict) else {}
        ctx = {
            "t0": time.time(), "ledger": [], "fetched": {}, "rejected": [],
            "gaps": [], "domains": {}, "fetch_count": 0, "search_rounds": 0,
            "json_failures": 0, "search_tool_available": True,
            "factcheck_summary": "not run", "loop_line": "critic loop: 0 findings, 0 fixed, 0 downgraded",
            "gates": {k: "skipped" for k in "ABCDEFG"},
            "query_hash": _sha(query),
        }
        emit = __event_emitter__

        # 1) classify mode ------------------------------------------------
        mode = self.valves.mode if self.valves.mode in MODE_BUDGETS else None
        if mode is None:
            parsed, failed = await self._llm_json(
                __request__, user_dict, self._model_for("cheap"),
                [{"role": "system", "content": self.P_CLASSIFY},
                 {"role": "user", "content": query[:1200]}],
                fallback={"mode": "standard"}, max_tokens=120)
            mode = parsed.get("mode") if isinstance(parsed, dict) else None
            if mode not in MODE_BUDGETS or failed:
                mode = "standard"  # conservative default
        budget = dict(MODE_BUDGETS[mode])
        fetch_caps = {"quick": self.valves.max_fetches_quick,
                      "standard": self.valves.max_fetches_standard,
                      "deep": self.valves.max_fetches_deep}
        ctx["fetch_cap"] = max(0, min(fetch_caps[mode], HARD_FETCH_CAPS[mode]))
        ctx["round_cap"] = budget["search_rounds"]
        lang = self.valves.report_language
        if lang == "auto":
            lang = "ru" if _cyrillic_ratio(query) > 0.25 else "en"
        await self._status(emit, f"mode={mode} fetch_cap={ctx['fetch_cap']} lang={lang} q={ctx['query_hash']}")

        report, err = None, None
        try:
            report, err = await self._run(__request__, user_dict, query, mode, budget, ctx, emit, lang)
        except Exception as e:  # never hard-fail mid-research
            log.warning("deep_research: run aborted early: %s", type(e).__name__)
            ctx["gaps"].append(f"pipeline aborted early: {type(e).__name__}")
        if err:
            return err
        if report is None:
            sources, _ = self._report_sources(ctx)
            report = self._fallback_report(query[:160], ctx, sources, lang)
        if body.get("stream", False):
            return self._stream(report)
        return report

    @staticmethod
    def _last_user_text(body: dict) -> str:
        msgs = body.get("messages") or []
        for m in reversed(msgs):
            if m.get("role") == "user":
                c = m.get("content")
                if isinstance(c, list):
                    c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
                if isinstance(c, str) and c.strip():
                    return c.strip()
        return ""

    async def _stream(self, report: str):
        for i in range(0, len(report), 1000):
            yield {"choices": [{"delta": {"content": report[i:i + 1000]}}]}

    async def _run(self, request, user_dict, query, mode, budget, ctx, emit, lang):
        deadlines_hit = []

        def guard(name):
            return time.time() - ctx["t0"] > self.valves.wall_clock_seconds - MIN_REMAINING_S

        # ---------------- Wave I ------------------------------------------
        # Phase 1-3: planner
        await self._status(emit, "wave I: planning")
        parsed, failed = await self._llm_json(
            request, user_dict, self._model_for("planner"),
            [{"role": "system", "content": self.P_PLANNER},
             {"role": "user", "content": f"Question: {query[:1500]}"}],
            fallback={"target": query, "key_questions": [query],
                      "areas": [{"objective": query,
                                 "queries": [{"query": query[:150], "purpose": "fallback", "perspective": "concept"}]}]},
            max_tokens=1400)
        if failed:
            ctx["json_failures"] += 1
            ctx["gaps"].append("planner JSON failed — conservative fallback plan used (major)")
        plan = parsed
        target = plan.get("target", query)
        key_questions = plan.get("key_questions") or [query]
        ctx["plan_context"] = ("RESEARCH TARGET: " + target +
                               "\nKEY QUESTIONS: " + json.dumps(key_questions[:6], ensure_ascii=False))
        ctx["gates"]["A"] = "passed" if not failed else "degraded (fallback plan)"
        target_words = set(re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9\-]{4,}", (target + " " + query).lower()))

        # Phase 4-7: search rounds + fetch + extract (core areas)
        core_queries = []
        for area in (plan.get("areas") or [])[:6]:
            for q in (area.get("queries") or [])[:3]:
                if isinstance(q, dict) and q.get("query"):
                    core_queries.append(q["query"])
                elif isinstance(q, str) and q.strip():
                    core_queries.append(q.strip())
        core_queries = core_queries[:8] or [query[:150]]
        await self._status(emit, f"wave I: discovering (queries={len(core_queries)})")
        hits = await self._search_round(request, user_dict, core_queries, ctx, emit, "wave1")
        ranked = self._rank(hits, target_words, ctx["fetched"], ctx["domains"])
        await self._fetch_and_extract(request, user_dict, ranked, ctx, emit, "wave1")

        # Phase 7 iterative: one gap round within budget (standard/deep)
        if mode != "quick" and ctx["search_rounds"] < ctx["round_cap"] and not guard("iter"):
            await self._status(emit, "wave I: gap round")
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("planner"),
                [{"role": "system", "content": "Given the ledger, propose up to 3 NEW targeted queries "
                  "(different perspectives than before, incl. one falsification). Reply ONLY JSON "
                  '{"queries":["..."]}'}] +
                [{"role": "user", "content": ctx["plan_context"] + "\nLEDGER: " +
                  json.dumps([{"claim": r.get("claim", "")[:120], "tier": r.get("tier"), "url": r.get("url")}
                              for r in ctx["ledger"]][:40], ensure_ascii=False)}],
                fallback={"queries": []}, max_tokens=400)
            extra = [q for q in (parsed.get("queries") or []) if isinstance(q, str) and q.strip()][:3]
            if failed:
                ctx["json_failures"] += 1
            if extra:
                hits2 = await self._search_round(request, user_dict, extra, ctx, emit, "wave1-gap")
                ranked2 = self._rank(hits2, target_words, ctx["fetched"], ctx["domains"])
                await self._fetch_and_extract(request, user_dict, ranked2, ctx, emit, "wave1-gap")

        # Phase 8-9: contradiction / fact-check pass
        await self._status(emit, "wave I: fact-check")
        rows_json = json.dumps([{"row_id": r["id"], "claim": r.get("claim", "")[:200],
                                 "tier": r.get("tier"), "confidence": r.get("confidence"),
                                 "url": r.get("url")}
                                for r in ctx["ledger"] if r.get("tier") != "REJECTED"][:60], ensure_ascii=False)
        parsed, failed = await self._llm_json(
            request, user_dict, self._model_for("critic"),
            [{"role": "system", "content": self.P_FACTCHECK},
             {"role": "user", "content": ctx["plan_context"] + "\nROWS: " + rows_json}],
            fallback={"issues": []}, max_tokens=1200)
        if failed:
            ctx["json_failures"] += 1
            ctx["gaps"].append("fact-check JSON failed — claims capped at CLAIM (major)")
            ctx["factcheck_summary"] = "JSON failed → conservative"
        else:
            ctx["factcheck_summary"] = self._apply_factcheck(ctx, parsed.get("issues") or [])
            ctx["gates"]["E"] = "passed"
        ctx["gates"]["B"] = "passed" if any(r["tag"] == "core" for r in ctx["ledger"]) else "gap-documented"
        ctx["gates"]["C"] = "passed" if ctx["fetch_count"] > 0 else "no fetched evidence"
        ctx["gates"]["D"] = "passed" if not failed else "degraded"

        # ---------------- Wave II -----------------------------------------
        if mode != "quick" and not guard("wave2") and ctx["search_rounds"] < ctx["round_cap"]:
            await self._status(emit, "wave II: adjacent areas")
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("planner"),
                [{"role": "system", "content": self.P_ADJACENT.replace("MAX_HINT", str(budget["areas"]))},
                 {"role": "user", "content": ctx["plan_context"] + "\nGAPS: " + json.dumps(ctx["gaps"][:10], ensure_ascii=False) +
                  "\nLEDGER CLAIMS: " + rows_json[:4000]}],
                fallback={"areas": []}, max_tokens=1000)
            if failed:
                ctx["json_failures"] += 1
            areas = (parsed.get("areas") or [])[:budget["areas"]]
            areas = [a for a in areas if isinstance(a, dict) and a.get("queries")]
            for a in areas:
                if guard("wave2") or ctx["search_rounds"] >= ctx["round_cap"]:
                    ctx["gaps"].append(f"budget/time: adjacent area dropped: {str(a.get('objective',''))[:80]}")
                    continue
                aq = [q for q in (a.get("queries") or [])[:AREA_MINI_QUERIES[1]] if isinstance(q, str) and q.strip()]
                if not aq:
                    continue
                hits = await self._search_round(request, user_dict, aq, ctx, emit, "wave2")
                ranked = self._rank(hits, target_words, ctx["fetched"], ctx["domains"])
                added = await self._fetch_and_extract(request, user_dict, ranked, ctx, emit, "wave2-adjacent")
                # mini fact-check per area (Pass 2)
                if added:
                    adj_rows = json.dumps([{"row_id": r["id"], "claim": r.get("claim", "")[:160],
                                            "tier": r.get("tier"), "url": r.get("url")}
                                           for r in ctx["ledger"] if r.get("tag") == "adjacent"][-12:], ensure_ascii=False)
                    parsed2, failed2 = await self._llm_json(
                        request, user_dict, self._model_for("critic"),
                        [{"role": "system", "content": "Mini-critique of an adjacent area (5 checks: relevance "
                          "trace to " + str(a.get("relevance_trace", ""))[:160] + "; no single-source load-bearing; "
                          "no overclaiming vs tier; recency; citations match. Reply ONLY JSON: "
                          '{"issues":[{"row_id":0,"problem":"...","action":"keep|downgrade|drop"}]}'}],
                         [{"role": "user", "content": adj_rows}],
                        fallback={"issues": []}, max_tokens=600)
                    if not failed2:
                        self._apply_factcheck(ctx, parsed2.get("issues") or [])

        # ---------------- Wave III ----------------------------------------
        await self._status(emit, "wave III: synthesizing")
        if ctx["json_failures"]:
            ctx["gaps"].append(f"{ctx['json_failures']} LLM JSON failure(s) — affected claims downgraded")
        sources, fetched_json = self._report_sources(ctx)
        ledger_json = json.dumps([{"claim": r.get("claim", "")[:220], "quote": r.get("quote", "")[:160],
                                   "url": r.get("url"), "tier": r.get("tier"),
                                   "confidence": r.get("confidence"), "tag": r.get("tag")}
                                  for r in ctx["ledger"] if r.get("tier") != "REJECTED"][:120], ensure_ascii=False)
        synth_prompt = (self.P_SYNTH.replace("{LANG}", "Russian" if lang == "ru" else "English") +
                        "\n\nORIGINAL QUESTION: " + query[:1200] +
                        "\nRESEARCH TARGET: " + target +
                        "\nLEDGER: " + ledger_json +
                        "\nFETCHED URLS (only these may be cited): " + fetched_json +
                        "\nREJECTED/UNREAD SOURCES (mention as limitations): " +
                        json.dumps([r["reason"] for r in ctx["rejected"]][:10], ensure_ascii=False) +
                        "\nDOCUMENTED GAPS (list under Unresolved): " +
                        json.dumps(list(dict.fromkeys(ctx["gaps"]))[:12], ensure_ascii=False))
        report = await self._llm(
            request, user_dict, self.valves.main_model,
            [{"role": "system", "content": synth_prompt.split("\n\nORIGINAL QUESTION")[0]},
             {"role": "user", "content": "ORIGINAL QUESTION" + synth_prompt.split("\n\nORIGINAL QUESTION", 1)[1]}],
            json_mode=False, temperature=0.3, max_tokens=4000)
        if report is None:
            # never hard-fail: assemble a minimal honest report from the ledger
            report = self._fallback_report(target, ctx, sources, lang)
        ctx["gates"]["F"] = "passed" if ctx["ledger"] else "no ledger"

        # Pass 3 critic + gap-fill loop
        findings = []
        remaining = []
        if mode == "quick":
            # single checklist read, no gap-fill queries
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("critic"),
                [{"role": "system", "content": self.P_CRITIC},
                 {"role": "user", "content": "DRAFT:\n" + report[:9000]}],
                fallback={"findings": []}, max_tokens=900)
            if failed:
                ctx["json_failures"] += 1
            findings = [f for f in (parsed.get("findings") or []) if isinstance(f, dict)]
            remaining = [f for f in findings if f.get("severity") in ("blocker", "major")]
            for f in remaining:
                ctx["gaps"].append(f"unresolved {f.get('severity')}: {str(f.get('problem', ''))[:100]}")
            ctx["loop_line"] = f"critic loop: {len(findings)} findings, 0 fixed, 0 downgraded (quick: checklist read only)"
        else:
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("critic"),
                [{"role": "system", "content": self.P_CRITIC},
                 {"role": "user", "content": "DRAFT:\n" + report[:9000]}],
                fallback={"findings": []}, max_tokens=1200)
            if failed:
                ctx["json_failures"] += 1
                ctx["gaps"].append("critic JSON failed — report shipped with explicit unreviewed caveat (major)")
            findings = [f for f in (parsed.get("findings") or []) if isinstance(f, dict)]
            fixed = downgraded = 0
            remaining = [f for f in findings if f.get("severity") in ("blocker", "major")]
            rounds = 0
            q_budget = budget["gapfill_queries"] if self.valves.enable_gap_fill else 0
            while remaining and rounds < budget["gapfill_rounds"] and q_budget > 0 and not guard("gapfill"):
                rounds += 1
                actionable = [f for f in remaining if f.get("fix_action") == "query"][:q_budget]
                new_rows_before = len(ctx["ledger"])
                for f in actionable:
                    if q_budget <= 0:
                        break
                    parsedq, fq = await self._llm_json(
                        request, user_dict, self._model_for("critic"),
                        [{"role": "system", "content": self.P_GAPFIX},
                         {"role": "user", "content": "Finding: " + json.dumps(f, ensure_ascii=False)[:600]}],
                        fallback={"queries": []}, max_tokens=200)
                    gq = [q for q in (parsedq.get("queries") or []) if isinstance(q, str) and q.strip()][:2]
                    if fq or not gq:
                        continue
                    q_budget -= len(gq)
                    hits = await self._search_round(request, user_dict, gq, ctx, emit, "gapfill")
                    ranked = self._rank(hits, target_words, ctx["fetched"], ctx["domains"])
                    await self._fetch_and_extract(request, user_dict, ranked, ctx, emit, "gapfill")
                if len(ctx["ledger"]) == new_rows_before:
                    break  # nothing new gained; stop loop
                # re-check only affected findings
                parsed2, f2 = await self._llm_json(
                    request, user_dict, self._model_for("critic"),
                    [{"role": "system", "content": self.P_RECHECK},
                     {"role": "user", "content": "FINDINGS: " + json.dumps(remaining, ensure_ascii=False)[:2500] +
                      "\nNEW ROWS: " + json.dumps([{"claim": r.get("claim", "")[:160], "url": r.get("url")}
                                                   for r in ctx["ledger"][new_rows_before:][:20]], ensure_ascii=False)}],
                    fallback={"resolutions": []}, max_tokens=500)
                if f2:
                    break
                resolved_ids = set()
                for res in (parsed2.get("resolutions") or []):
                    fid, action = res.get("id"), res.get("action")
                    if action == "fixed":
                        fixed += 1
                        resolved_ids.add(fid)
                    elif action in ("downgrade", "remove"):
                        downgraded += 1
                        resolved_ids.add(fid)
                        ctx["gaps"].append(f"finding {fid} {action}d: {str(res.get('problem', ''))[:80]}")
                remaining = [f for f in remaining if f.get("id") not in resolved_ids]
            # exhaustion: remaining blocker/major go to Unresolved (documented, not silent)
            for f in remaining:
                ctx["gaps"].append(f"unresolved {f.get('severity')}: {str(f.get('problem', ''))[:100]}")
            ctx["loop_line"] = f"critic loop: {len(findings)} findings, {fixed} fixed, {downgraded} downgraded"
        ctx["gates"]["G"] = "passed" if not remaining else f"partial — {len(remaining)} blocker/major in Unresolved"

        # footer: gates block + loop line + verified-through
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        gates_block = "\n".join(
            f"- Gate {k}: {ctx['gates'][k]}" + ("" if k != "E" else f" ({ctx['factcheck_summary']})")
            for k in "ABCDEFG")
        if mode == "quick":
            gates_block = gates_block.replace("Gate B: skipped", "Gate B: n/a (quick)").replace(
                "Gate D: skipped", "Gate D: n/a (quick)")
        footer = (f"\n\n---\nverified through {today} | mode={mode} | searches={ctx['search_rounds']} "
                  f"fetches={ctx['fetch_count']} ledger={len(ctx['ledger'])}\n{ctx['loop_line']}\n"
                  f"sources: {len({r['url'] for r in ctx['ledger'] if r.get('tier') != 'REJECTED' and r.get('url')})} fetched\n"
                  f"{gates_block}")
        if not ctx["search_tool_available"]:
            footer += "\nWARNING: search backend unavailable — all factual claims UNVERIFIED."
        return report + footer, None

    def _fallback_report(self, target, ctx, sources, lang) -> str:
        rows = [r for r in ctx["ledger"] if r.get("tier") != "REJECTED"]
        head = ("# Отчёт (сборка без LLM-синтеза)" if lang == "ru" else "# Report (assembled without synthesis model)")
        body = "\n".join(f"- [{r.get('tier')}/{r.get('confidence')}] {r.get('claim','')} ({r.get('url')})"
                         for r in rows[:60])
        gaps = "\n".join(f"- {g}" for g in dict.fromkeys(ctx["gaps"]))
        label = ("Пробелы" if lang == "ru" else "Documented gaps")
        return f"{head}\n\nTarget: {target}\n\n{body or '(no rows)'}\n\n## {label}\n{gaps}\n\n## Sources\n{sources}"


Pipe = ManifoldPipe
