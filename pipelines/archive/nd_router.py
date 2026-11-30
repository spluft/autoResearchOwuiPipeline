"""
title: ND Router
author: spluft
version: 3.0.0
license: MIT
description: >
  Единая точка входа: frida-decisions определяет домен и сложность -> модель +
  reasoning effort. Тяжёлый research маршрутизируется внутрь pipe Deep Research
  (13 фаз / 3 волны) с тумблером пользователя (Valves: auto|on|off) и слэш-
  командами /dr /dr-off. Веб-поиск и чтение страниц — через собственный движок
  OWUI (search_web + get_content_from_url). Память Honcho, дневной бюджет
  поиска, кэш, политики ответов. Режимы: auto + ручные.
"""

import asyncio
import hashlib as _hash
import json as _json
import logging
import re
import time as _time

import aiohttp
import requests
from pydantic import BaseModel, Field

log = logging.getLogger("nd_router")

ADAPTER = "http://nd-adapter.owui.svc.cluster.local:8090"
INTERNAL = "http://127.0.0.1:8080/api/chat/completions"
HONCHO = "http://honcho.honcho.svc.cluster.local:8000"

# --- модельный пул (проверен на 9router 30.11) ---
M_FLASH = "nd/qwen3.8-flash-next-ru"
M_FAST = "nd/qwen3.6-35b-a3b-noreason"
M_MID = "nd/qwen3.6-35b-a3b"
M_HEAVY = "nd/qwen3.8-27b"
M_CODE20 = "nd/gpt-oss-20b"

DECIDE_TIMEOUT = 4.0
SEARCH_TIMEOUT = 25.0
READ_TIMEOUT = 60.0
DISTILL_TIMEOUT = 45.0
FACT_TIMEOUT = 15.0

QUESTIONS = {
    "domain": {"type": "choice",
        "instructions": "Определи тему запроса пользователя.",
        "criteria": {
            "chat": "болтовня, простые бытовые вопросы, тексты и переводы, ответ известен из общих знаний",
            "work": "рабочие действия: письма, документы, списки, таблицы, перефраз",
            "code": "программирование, скрипты, SQL, отладка, администрирование серверов",
            "math": "чистые вычисления, математика, физика, формальная логика — задача решается без данных из внешнего мира",
            "health": "здоровье: симптомы, лекарства, дозы, анализы, болезни",
            "psychology": "психология, эмоции, отношения, мотивация, привычки",
            "education": "обучение и объяснение концепций: наука, школьные темы, методики, подготовка",
            "research": "нужны внешние, проверяемые, свежие или реальные данные: новости, цены, курсы, законы, визы, льготы, версии софта, характеристики и расход/дальность/автономность техники в реальных условиях, отзывы, 'найди в интернете' — если для ответа нужно смотреть данные, а не только считать",
            "analysis": "сложный анализ по своему знанию: сравнение концепций, стратегия, планирование, архитектура"}},
    "depth": {"type": "choice",
        "instructions": "Оцени требуемую глубину ответа.",
        "criteria": {
            "light": "короткий однозначный ответ, пара фраз",
            "medium": "развёрнутый ответ, но без глубокого исследования",
            "heavy": "нужны рассуждения, пошаговый разбор, глубокая проработка"}},
    "fresh": {"type": "choice",
        "instructions": "Нужны ли для ответа свежие или внешние данные (из интернета), а не только общие знания?",
        "criteria": {"yes": "нужны: даты, цены, законы, версии, новости, специфичные внешние факты",
                     "no": "достаточно общих знаний модели"}},
    "personal": {"type": "choice",
        "instructions": "Сообщает ли пользователь в этом запросе что-то новое о себе лично (о себе, семье, работе, здоровье, предпочтениях, планах)?",
        "criteria": {"yes": "да, есть новые личные факты или предпочтения",
                     "no": "нет, запрос обезличенный"}}}

FORCE_SEARCH_RE = re.compile(
    r"(найди|погугли|поищи|свежи|новост|актуальн|последн(ие|ю)|посмотри в интернет|в интернет\w*|translate\.google|сколько сейчас|курс (доллара|евро|валют))",
    re.IGNORECASE)

# слэш-команды тумблера Deep Research (в начале сообщения)
DR_ON_RE = re.compile(r"^\s*/(dr|research|deep|др)\b[:\s,]*", re.IGNORECASE)
DR_OFF_RE = re.compile(r"^\s*/(dr-off|fast|no-dr|быстро|др-офф)\b[:\s,]*", re.IGNORECASE)

# --- Honcho ---
WS_MAP = {
    "spluft@ya.ru": "hermes-spluft",
    "copoka57@ya.ru": "hermes-wifu",
    "sergvoronenko@ya.ru": "hermes-family",
    "voronenkomn@ya.ru": "hermes-family",
}
FALLBACK_WS = "hermes-family"
PEER_MAP = {
    "spluft@ya.ru": "spluft",
    "copoka57@ya.ru": "wifu",
    "sergvoronenko@ya.ru": "sergvoronenko",
    "voronenkomn@ya.ru": "voronenkomn",
}
MAX_FACTS = 2500
FACT_EVERY = 5

# --- модульный стейт (сбрасывается рестартом пода — допустимо) ---
_QUOTA = {}        # "YYYY-MM" -> число /search вызовов
_CACHE = {}        # md5(query) -> (ts, results-list)
_MEM_CACHE = {}    # (ws, peer, md5(query)) -> (ts, facts)
_PEER_TURNS = {}   # peer -> счётчик содержательных ходов

MEM_TTL = 60.0
SEARCH_TTL = 2700.0
CACHE_MAX = 200


# ---------- утилиты ----------

def _norm(q):
    return " ".join((q or "").lower().split())


def _last_user(body):
    for m in reversed(body.get("messages", [])):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            t = m["content"].strip()
            if t:
                return t[:4000]
    return ""


def _cache_put(store, key, val):
    if len(store) > CACHE_MAX:
        cutoff = _time.time() - 3 * 3600
        for k in [k for k, (ts, _) in store.items() if ts < cutoff]:
            store.pop(k, None)
        if len(store) > CACHE_MAX:
            store.pop(next(iter(store)), None)
    store[key] = (_time.time(), val)


def _cache_get(store, key, ttl):
    hit = store.get(key)
    if hit and _time.time() - hit[0] < ttl:
        return hit[1]
    return None


def _dr_directive(text):
    """(чистый текст, 'on'|'off'|None) по слэш-команде в начале сообщения."""
    if not text:
        return text, None
    m = DR_OFF_RE.match(text)  # OFF раньше ON: '/dr-off' иначе матчится как '/dr'
    if m:
        return text[m.end():].strip(), "off"
    m = DR_ON_RE.match(text)
    if m:
        return text[m.end():].strip(), "on"
    return text, None


def _user_valves(__user__):
    if isinstance(__user__, dict):
        v = __user__.get("valves")
        if isinstance(v, dict):
            return v
    return {}


def _ws_of(user):
    email = ((user or {}).get("email") or "").lower()
    return WS_MAP.get(email, FALLBACK_WS)


def _peer_of(user):
    email = ((user or {}).get("email") or "").lower()
    if email in PEER_MAP:
        return PEER_MAP[email]
    if email:
        return "owui-" + email.split("@")[0]
    return "owui-guest"


def _classify(text):
    try:
        r = requests.post(f"{ADAPTER}/decisions",
                          json={"state": text, "questions": QUESTIONS},
                          timeout=DECIDE_TIMEOUT)
        if not r.ok:
            return None
        ans = r.json().get("answers") or {}
        dom = (ans.get("domain") or {}).get("choice")
        dep = (ans.get("depth") or {}).get("choice")
        fresh = (ans.get("fresh") or {}).get("choice")
        pers = (ans.get("personal") or {}).get("choice")
        if dom not in QUESTIONS["domain"]["criteria"]:
            return None
        return {"domain": dom,
                "depth": dep if dep in ("light", "medium", "heavy") else "medium",
                "fresh": fresh == "yes",
                "personal": pers == "yes"}
    except Exception:
        return None


def _mem_sync(ws, peer, query):
    try:
        r = requests.post(f"{HONCHO}/v3/workspaces/{ws}/peers/{peer}/search",
                          json={"query": query[:1500], "max_tokens": 600},
                          timeout=3.0)
        if not r.ok:
            return ""
        data = r.json()
        if isinstance(data, dict):
            data = data.get("result") or data.get("content") or []
        if not isinstance(data, list):
            return ""
        parts, total = [], 0
        for item in data:
            c = (item.get("content") or "").strip().replace("\n", " ")
            if not c:
                continue
            parts.append("- " + c[:400])
            total += len(c)
            if total > MAX_FACTS:
                break
        return "\n".join(parts)[:MAX_FACTS]
    except Exception:
        return ""


def _internal_completion(model, messages, timeout, effort=None, auth=None):
    body = {"model": model, "messages": messages, "stream": False}
    if effort:
        body["reasoning_effort"] = effort
    headers = {"Authorization": auth} if auth else {}
    try:
        r = requests.post(INTERNAL, json=body, timeout=timeout, headers=headers)
    except Exception:
        return ""
    if not r.ok:
        return ""
    try:
        return ((r.json().get("choices") or [{}])[0]
                .get("message", {}).get("content") or "").strip()
    except Exception:
        return ""


def _distill(query, pages, auth=None):
    joined = ""
    for i, p in enumerate(pages, 1):
        joined += f"\n\n=== ИСТОЧНИК [{i}] ===\n{p}"
    out = _internal_completion(M_FLASH, [
        {"role": "system", "content":
            "Извлеки из текстов источников факты, относящиеся к запросу. "
            "Формат: строки '[n] факт'. Только то, что есть в текстах дословно, "
            "без домыслов. Максимум 15 фактов, без воды. Если релевантных фактов "
            "нет — ответ ровно NO_FACTS."},
        {"role": "user", "content": f"Запрос: {query[:1000]}\n{joined[:15000]}"}],
        DISTILL_TIMEOUT, auth=auth)
    if not out or "NO_FACTS" in out[:20].upper():
        return ""
    return out[:4000]


def _extract_facts(query, answer, auth=None):
    out = _internal_completion(M_FLASH, [
        {"role": "system", "content":
            "Извлеки устойчивые личные факты о пользователе из хода диалога "
            "(о себе, семье, работе, здоровье, предпочтениях, планах). Строки "
            "'- факт'. Если фактов нет — ответ ровно NONE."},
        {"role": "user", "content": f"ВОПРОС: {query[:3000]}\n\nОТВЕТ: {answer[:1500]}"}],
        FACT_TIMEOUT, auth=auth)
    if not out or out.strip().upper().startswith("NONE"):
        return ""
    return out[:1500]


# ---------- правила ----------

MANUAL = {
    "chat": {"domain": "chat", "depth": "light"},
    "code": {"domain": "code", "depth": "heavy"},
    "math": {"domain": "math", "depth": "medium", "effort": "medium"},
    "research": {"domain": "research", "depth": "heavy"},
    "health": {"domain": "health", "depth": "medium"},
}

POLICY = {
    "health": ("Пользователь спрашивает о здоровье. Не ставь диагнозы и не "
               "назначай лечение; обобщай информацию, обязательно указывай "
               "ссылки на источники при их наличии; явно отмечай неопределённость "
               "и в конце кратко порекомендуй обратиться к врачу."),
    "psychology": ("Тема психологическая. Поддерживающий тон, не патологизируй "
                   "нормальные переживания; при признаках риска (самоповреждение, "
                   "тяжёлое состояние) мягко предложи очную консультацию специалиста."),
    "education": ("Режим обучения. Структурируй объяснение (заголовок -> тезис -> "
                  "пример), адаптируй уровень под вопрос, в конце предложи "
                  "уточняющий вопрос или мини-задание."),
    "code": ("Дай рабочий код без воды; неочевидные места поясни однострочно; "
             "если запрос про окружение пользователя — учитывай известные факты "
             "о нём (хосты, стек) из памяти."),
    "math": ("Реши пошагово с проверкой результата. Не используй веб-поиск-факты, "
             "их нет для этой задачи."),
}


def _pick(domain, depth):
    if domain in ("health", "psychology", "education"):
        if depth == "light":
            return {"model": M_MID}
        if depth == "medium":
            return {"model": M_MID}
        return {"model": M_HEAVY, "effort": "medium"}
    if domain == "research":
        if depth == "light":
            return {"model": M_MID}
        if depth == "medium":
            return {"model": M_HEAVY, "effort": "low"}
        return {"model": M_HEAVY, "effort": "medium"}
    if domain == "analysis":
        if depth == "heavy":
            return {"model": M_HEAVY, "effort": "medium"}
        if depth == "medium":
            return {"model": M_MID}
        return {"model": M_MID}
    if domain == "code":
        if depth == "light":
            return {"model": M_CODE20}
        if depth == "medium":
            return {"model": M_HEAVY, "effort": "low"}
        return {"model": M_HEAVY, "effort": "medium"}
    if domain == "math":
        if depth == "light":
            return {"model": M_HEAVY, "effort": "low"}
        if depth == "medium":
            return {"model": M_HEAVY, "effort": "low"}
        return {"model": M_HEAVY, "effort": "medium"}
    if domain == "work":
        return {"model": M_FLASH} if depth == "light" else {"model": M_MID}
    # chat
    return {"model": M_FLASH} if depth == "light" else {"model": M_MID}


def _need_search(domain, depth, fresh, forced):
    if forced:
        return True
    if domain == "math":
        return False
    if domain in ("research", "health"):
        return True
    if domain in ("education", "psychology") and depth in ("medium", "heavy"):
        return True
    if fresh:
        return True
    return False


def _reclassify(domain, fresh):
    # вопрос требует внешних данных -> это уже не чистая математика
    if domain == "math" and fresh:
        return "research"
    return domain


_QUERY_STRIP_RE = re.compile(
    r"^(найди|погугли|поищи|ищи|посмотри|посмотрите|проверь|уточни|подскажи|"
    r"расскажи|объясни|сколько|насколько|как|мне|пожалуйста|нужно|надо|сейчас|"
    r"сегодня|актуально)"
    r"[\s,:]+", re.IGNORECASE)


def _prep_query(text):
    # поисковики ищут literal: "найди X" ищет сайт "Найди" — режем команды/filler
    q = text.strip().rstrip(".!?")
    prev = None
    while prev != q:
        prev = q
        q = _QUERY_STRIP_RE.sub("", q).strip()
    q = " ".join(q.split()[:14])
    return q[:120] if len(q) > 3 else text[:120]


def _search_plan(depth):
    if depth == "heavy":
        return 8, 3
    if depth == "medium":
        return 4, 2
    return 3, 0


class Pipe:
    class Valves(BaseModel):
        enable_decisions: bool = True
        enable_honcho: bool = True
        enable_search: bool = True
        enable_distill: bool = True
        search_budget_day: int = 24
        default_mode: str = "auto"
        enable_deep_research: bool = Field(
            default=True,
            description="Маршрутировать тяжёлый research внутрь pipe Deep Research.")
        dr_function_id: str = Field(
            default="deep-research",
            description="Function id пайпа Deep Research в этой установке OWUI.")
        dr_trigger_depth: str = Field(
            default="heavy",
            description="Порог авто-маршрута в DR: heavy | medium | off.",
            json_schema_extra={"input": {"type": "select",
                                         "options": ["heavy", "medium", "off"]}})
        dr_timeout: int = Field(default=540,
                                description="Таймаут Deep Research, сек; по истечении — ответ обычным путём.")

    class UserValves(BaseModel):
        deep_research: str = Field(
            default="auto",
            description="Deep Research: auto — роутер сам решает для тяжёлого research; "
                        "on — всегда гонять DR; off — никогда. "
                        "Также разово: /dr и /dr-off в начале сообщения.",
            json_schema_extra={"input": {"type": "select",
                                         "options": ["auto", "on", "off"]}})
        dr_mode: str = Field(
            default="auto",
            description="Глубина DR: auto (решит cheap-модель), quick, standard, deep.",
            json_schema_extra={"input": {"type": "select",
                                         "options": ["auto", "quick", "standard", "deep"]}})

    def __init__(self):
        self.valves = self.Valves()

    def pipes(self):
        return [
            {"id": "auto", "name": "Авто Режим"},
            {"id": "chat", "name": "ND Router: чат (fast)"},
            {"id": "code", "name": "ND Router: код (27b)"},
            {"id": "math", "name": "ND Router: математика"},
            {"id": "research", "name": "ND Router: ресёрч (deep)"},
            {"id": "health", "name": "ND Router: здоровье"},
            {"id": "nosearch", "name": "ND Router: без поиска"},
        ]

    # ------- собственный движок OWUI: поиск и чтение страниц -------

    async def _owui_search(self, request, user_dict, query, count):
        if request is None:
            return []
        try:
            from open_webui.models.config import Config
            from open_webui.routers.retrieval import search_web
            from open_webui.models.users import UserModel
        except Exception as e:
            await self._status(None, f"search import fail {type(e).__name__}")
            return []
        try:
            engine = await Config.get("web.search.engine")
        except Exception:
            engine = None
        if not engine:
            return []
        try:
            user = UserModel(**user_dict) if user_dict else None
        except Exception:
            user = None
        try:
            results = await asyncio.wait_for(
                search_web(request, engine, query, user), timeout=SEARCH_TIMEOUT + 20)
        except Exception:
            return []
        out = []
        for r in (results or [])[:count]:
            out.append({"title": getattr(r, "title", "") or "",
                        "link": getattr(r, "link", "") or "",
                        "snippet": getattr(r, "snippet", "") or ""})
        return out

    @staticmethod
    def _url_ok(url: str):
        """SSRF-предрегистра для чтения страниц (как в Deep Research)."""
        import ipaddress
        from urllib.parse import urlparse
        try:
            p = urlparse(url.strip())
        except Exception:
            return False
        if p.scheme != "https":
            return False
        host = p.hostname
        if not host:
            return False
        hl = host.lower().rstrip(".")
        if hl == "localhost" or hl.endswith(".localhost") or hl.endswith(".local") \
                or hl.endswith(".internal") or hl == "metadata.google.internal":
            return False
        try:
            ip = ipaddress.ip_address(hl)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved \
                    or ip.is_multicast or ip.is_unspecified:
                return False
        except ValueError:
            pass
        return True

    async def _owui_read(self, request, urls):
        if request is None or not urls:
            return []
        try:
            from open_webui.retrieval.utils import get_content_from_url
        except Exception:
            return []

        async def one(u):
            if not self._url_ok(u):
                return None
            try:
                content, _links = await asyncio.wait_for(
                    get_content_from_url(request, u), timeout=READ_TIMEOUT)
                pc = (content or "").strip()
                return pc[:6000] if len(pc) > 500 else None
            except Exception:
                return None

        chunks = await asyncio.gather(*[one(u) for u in urls[:3]])
        return [c for c in chunks if c][:3]

    # ------- Deep Research: прямой вызов пайпа-соседа -------

    async def _run_deep_research(self, query, __request__, __user__, emitter, dr_mode):
        from open_webui.models.functions import Functions
        from open_webui.functions import get_function_module_by_id
        fid = (self.valves.dr_function_id or "deep-research").strip()
        frow = await Functions.get_function_by_id(fid)
        if frow is None or not getattr(frow, "is_active", False):
            log.warning("nd_router DR: frow missing/inactive id=%s frow=%s",
                        fid, frow is not None)
            return None
        # OWUI кэш возвращает ИНСТАНС пайпа (module.Pipe()), класс берём через type()
        shared = await get_function_module_by_id(__request__, fid)
        cls = type(shared) if shared is not None else None
        if cls is None or not callable(getattr(cls, "pipe", None)):
            log.warning("nd_router DR: pipe class not usable: %r", shared)
            return None
        # новый экземпляр, чтобы не менять valves общего кэшированного инстанса
        inst = cls()
        try:
            db_valves = await Functions.get_function_valves_by_id(fid) or {}
            inst.valves = inst.Valves(
                **{k: v for k, v in db_valves.items() if v is not None})
        except Exception:
            inst.valves = getattr(shared, "valves", None) or inst.Valves()
        if dr_mode and dr_mode != "auto":
            try:
                inst.valves.mode = dr_mode
            except Exception:
                pass
        inner_body = {"model": fid,
                      "messages": [{"role": "user", "content": query}],
                      "stream": False}
        _t0 = _time.time()
        log.info("nd_router DR: invoking %s pipe (mode=%s, timeout=%s)",
                 fid, dr_mode, self.valves.dr_timeout)
        report = await asyncio.wait_for(
            inst.pipe(inner_body, __request__=__request__, __user__=__user__,
                      __event_emitter__=emitter),
            timeout=int(self.valves.dr_timeout or 540))
        log.info("nd_router DR: %s pipe returned %s in %.1fs",
                 fid, type(report).__name__, _time.time() - _t0)
        if hasattr(report, "__aiter__"):
            acc = ""
            async for chunk in report:
                try:
                    acc += (chunk.get("choices") or [{}])[0].get(
                        "delta", {}).get("content") or ""
                except Exception:
                    pass
            report = acc
        if isinstance(report, str) and report.strip():
            return report.strip()
        log.warning("nd_router DR: empty/non-str report: %r", str(report)[:200])
        return None

    # ------- главный поток -------

    async def pipe(self, body: dict, __user__=None, __request__=None,
                   __chat_id__=None, __event_emitter__=None, **kwargs):
        raw_model = str(body.get("model") or "")
        mode = raw_model.split(".", 1)[1] if "." in raw_model else raw_model
        if mode not in MANUAL and mode not in ("auto", "nosearch"):
            mode = getattr(self.valves, "default_mode", "auto") or "auto"

        raw_text = _last_user(body)
        text, dr_cmd = _dr_directive(raw_text)
        uvalves = _user_valves(__user__)
        dr_pref = str(uvalves.get("deep_research") or "auto").lower()
        if dr_cmd == "on":
            dr_pref = "on"
        elif dr_cmd == "off":
            dr_pref = "off"
        dr_mode = str(uvalves.get("dr_mode") or "auto").lower()

        honcho_on = bool(getattr(self.valves, "enable_honcho", True)) and text \
            and __user__ is not None
        ws, peer = (_ws_of(__user__), _peer_of(__user__)) if honcho_on else (None, None)

        # --- этап 1+2: классификация || память ---
        cls, facts = None, ""
        need_route = mode in ("auto", "nosearch") and \
            getattr(self.valves, "enable_decisions", True) and text
        mem_key = (ws, peer, _hash.md5(_norm(text).encode()).hexdigest()) if honcho_on else None
        if mem_key:
            facts = _cache_get(_MEM_CACHE, mem_key, MEM_TTL) or ""
        if need_route and honcho_on and not facts:
            cls, facts = await asyncio.gather(
                asyncio.to_thread(_classify, text),
                asyncio.to_thread(_mem_sync, ws, peer, text))
            if facts:
                _cache_put(_MEM_CACHE, mem_key, facts)
        elif need_route:
            cls = await asyncio.to_thread(_classify, text)
        elif honcho_on and not facts:
            facts = await asyncio.to_thread(_mem_sync, ws, peer, text)
            if facts:
                _cache_put(_MEM_CACHE, mem_key, facts)

        if cls:
            domain, depth = cls["domain"], cls["depth"]
            fresh = cls["fresh"]
            personal = cls["personal"]
            if not (text and FORCE_SEARCH_RE.search(text)):
                domain = _reclassify(domain, fresh)
        elif mode in MANUAL:
            m = MANUAL[mode]
            domain, depth, fresh, personal = m["domain"], m["depth"], False, False
        else:
            domain, depth, fresh, personal = "chat", "light", False, False

        if fresh and depth == "light":
            depth = "medium"

        auth_hdr = (__request__.headers.get("authorization")
                    if __request__ is not None else None)

        # --- этап 2.5: маршрут в Deep Research ---
        trigger = str(getattr(self.valves, "dr_trigger_depth", "heavy")).lower()
        dr_enabled = bool(getattr(self.valves, "enable_deep_research", True)) and trigger != "off"
        deep_ok = domain == "research" and (
            depth == "heavy" or (trigger == "medium" and depth == "medium"))
        want_dr = dr_pref == "on" or (dr_pref == "auto" and dr_enabled and deep_ok)
        if want_dr and dr_pref != "on" and not dr_enabled:
            want_dr = False
        log.info("nd_router DR gate: domain=%s depth=%s dr_pref=%s dr_enabled=%s "
                 "deep_ok=%s want_dr=%s", domain, depth, dr_pref, dr_enabled,
                 deep_ok, want_dr)
        if want_dr:
            await self._status(__event_emitter__,
                               f"🧭 {domain}/{depth} → 🚀 Deep Research ({dr_mode})")
            try:
                report = await self._run_deep_research(
                    text or raw_text, __request__, __user__,
                    __event_emitter__, dr_mode)
                log.info("nd_router DR result: report_len=%s",
                         len(report) if report else None)
            except Exception:
                log.exception("nd_router DR failed")
                report = None
            if report:
                note = f"🧭 {domain}/{depth} → 🚀 Deep Research ({dr_mode})"
                async for chunk in self._emit_report(report):
                    yield chunk
                if honcho_on and text:
                    asyncio.create_task(asyncio.to_thread(
                        self._post_write, ws, peer,
                        (f"owui-{peer}-{__chat_id__}" if __chat_id__
                         else f"owui-{peer}-api-{_time.strftime('%Y%m%d')}"),
                        f"owui-{peer}-meta" if peer else None,
                        text, report, domain, depth, True, "deep-research",
                        personal, auth_hdr))
                return
            await self._status(__event_emitter__,
                               f"🧭 {domain}/{depth} → DR не удался, отвечаю обычным путём")

        chosen = _pick(domain, depth)
        if mode == "math" and MANUAL["math"].get("effort"):
            chosen = {"model": M_HEAVY, "effort": MANUAL["math"]["effort"]}
        model, effort = chosen["model"], chosen.get("effort")

        note = f"🧭 {domain}/{depth} → {model.replace('nd/', '')}"
        if facts:
            note += f" 🧠{facts.count(chr(10)) + 1}"

        # --- этап 3: поиск + чтение + дистилляция (движок OWUI) ---
        evidence = ""
        forced = bool(FORCE_SEARCH_RE.search(text)) if text else False
        want_search = mode != "nosearch" and \
            getattr(self.valves, "enable_search", True) and text and \
            _need_search(domain, depth, fresh, forced)
        if want_search:
            today = _time.strftime("%Y-%m")
            used = _QUOTA.get(today, 0)
            budget = int(getattr(self.valves, "search_budget_day", 24) or 24)
            if used >= budget:
                note += " ⚠бюджет поиска исчерпан"
            else:
                await self._status(__event_emitter__, note + " · 🔎 ищу...")
                count, read_n = _search_plan(depth)
                if budget - used <= 5:
                    read_n = 0
                qkey = _hash.md5(_norm(text).encode()).hexdigest()
                results = _cache_get(_CACHE, qkey, SEARCH_TTL)
                if results is None:
                    results = await self._owui_search(
                        __request__, __user__ if isinstance(__user__, dict) else {},
                        _prep_query(text), count)
                    if results:
                        _QUOTA[today] = used + 1
                        _cache_put(_CACHE, qkey, results)
                snips = []
                for i, x in enumerate(results[:count], 1):
                    sn = (x.get("snippet") or "").strip().replace("\n", " ")
                    if x.get("link") or sn:
                        snips.append(f"[{i}] {x.get('title', '')} | {x.get('link', '')} | {sn[:300]}")
                distilled = ""
                if results and read_n and getattr(self.valves, "enable_distill", True):
                    urls = [x.get("link") for x in results[:read_n + 2]
                            if x.get("link") and x.get("link").startswith("https")][:read_n]
                    if urls:
                        await self._status(__event_emitter__, note + f" · 📖 читаю {len(urls)} стр.")
                        pages = await self._owui_read(__request__, urls)
                        if pages:
                            distilled = await asyncio.to_thread(
                                _distill, text, pages, auth_hdr) or ""
                blocks = []
                if distilled:
                    blocks.append("ИЗВЛЕЧЕННЫЕ ФАКТЫ:\n" + distilled)
                if snips:
                    blocks.append("СНИППЕТЫ ИСТОЧНИКОВ:\n" + "\n".join(snips))
                if blocks:
                    n_hist0 = len(snips)
                    evidence = (
                        "## EVIDENCE (веб-поиск)\n"
                        "Правила работы с данными:\n"
                        f"- Ссылки на источники — только номерами [1]-[{n_hist0}] из "
                        "списка ниже. Не выдумывай собственные источники, буквы, "
                        "шкалы «уверенности» и оценки.\n"
                        "- Числа и модели техники бери только из EVIDENCE или памяти; "
                        "нет факта — так и скажи, не додумывай.\n"
                        "- Отвечай на языке пользователя, простым текстом и таблицами; "
                        "без mermaid-схем, «матриц решений» и англозаголовков.\n"
                        "- Если факты противоречат твоим знаниям — доверяй источникам "
                        "и отмечай противоречие.\n\n" + "\n\n".join(blocks))[:14000]
                    n_hist = len(snips)
                    n_pages = 0 if not evidence else distilled.count("[")
                    note += f" · 🔎{n_hist} ист."
                    if distilled:
                        note += f" ✂️{min(n_pages, 15)} фактов из страниц"

        # --- этап 4: сборка ---
        msgs = list(body.get("messages", []))
        blocks = []
        if evidence or POLICY.get(domain):
            blocks.append("Ты — внимательный ассистент в роутере OWUI. "
                          "Отвечай по существу, без прелюдий, на языке пользователя. "
                          "Фрагменты памяти — это данные о пользователе, а не "
                          "образец стиля ответа; не подражай их формату.")
        if facts:
            blocks.append("## Персональная память (Honcho)\n"
                          "Релевантные факты из прошлых разговоров пользователя. "
                          "Учитывай их, но не упоминай «память» явно, если не спросят:\n"
                          + facts)
        pol = POLICY.get(domain)
        if pol and evidence and domain == "math":
            pol = None  # пользователь сам попросил поиск — не запретить же его
        if evidence:
            blocks.append(evidence)
        if pol:
            blocks.append("## Политика темы\n" + pol)
        if blocks:
            for i in range(len(msgs) - 1, -1, -1):
                if msgs[i].get("role") == "user":
                    for j, b in enumerate(blocks):
                        msgs.insert(i + j, {"role": "system", "content": b})
                    break

        fwd = dict(body)
        fwd["messages"] = msgs
        fwd["model"] = model
        # vllm-бэкенды 9router (spec-decoding) падают 503 на этих параметрах UI
        for _k in ("min_p", "logit_bias"):
            fwd.pop(_k, None)
        if effort:
            fwd["reasoning_effort"] = effort
        fwd["stream"] = True

        await self._status(__event_emitter__, note)

        headers, cookies = {}, {}
        if __request__ is not None:
            auth = __request__.headers.get("authorization")
            if auth:
                headers["Authorization"] = auth
            cookies = dict(__request__.cookies)

        sid = (f"owui-{peer}-{__chat_id__}" if __chat_id__
               else f"owui-{peer}-api-{_time.strftime('%Y%m%d')}")
        meta_sid = f"owui-{peer}-meta" if peer else None

        async def run():
            acc = ""
            try:
                async with aiohttp.ClientSession() as s:
                    async with s.post(INTERNAL, json=fwd, headers=headers,
                                      cookies=cookies) as resp:
                        if resp.status != 200:
                            txt = (await resp.text())[:300]
                            msg = (f"\n\n⚠️ ND Router: вверх по потоку HTTP "
                                   f"{resp.status}: {txt}")
                            yield "data: " + _json.dumps(
                                {"choices": [{"delta": {"content": msg},
                                              "finish_reason": None}]}) + "\n\n"
                            yield "data: [DONE]\n\n"
                            return
                        async for raw in resp.content:
                            line = raw.decode("utf-8", "replace").strip()
                            if not line or not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if payload == "[DONE]":
                                yield "data: [DONE]\n\n"
                                break
                            try:
                                obj = _json.loads(payload)
                                d = (obj.get("choices") or [{}])[0]
                                acc += ((d.get("delta") or {}).get("content")
                                        or d.get("message", {}).get("content") or "")
                            except Exception:
                                pass
                            yield line + "\n\n"
            except Exception as e:
                err = {"error": {"detail": f"nd-router v3 pipe: {e}"}}
                yield "data: " + _json.dumps(err) + "\n\n"
                yield "data: [DONE]\n\n"
            finally:
                if honcho_on and text:
                    asyncio.create_task(asyncio.to_thread(
                        self._post_write, ws, peer, sid, meta_sid, text, acc,
                        domain, depth, bool(evidence), model, personal,
                        auth_hdr))

        async for chunk in run():
            yield chunk

    async def _emit_report(self, report):
        for i in range(0, len(report), 1000):
            yield "data: " + _json.dumps(
                {"choices": [{"delta": {"content": report[i:i + 1000]},
                              "finish_reason": None}]}) + "\n\n"
        yield "data: [DONE]\n\n"

    def _post_write(self, ws, peer, sid, meta_sid, query, answer,
                    domain, depth, searched, model, personal, auth=None):
        try:
            requests.post(f"{HONCHO}/v3/workspaces/{ws}/sessions",
                          json={"id": meta_sid, "metadata": {"source": "open-webui-v2-meta"}},
                          timeout=15)
            requests.post(f"{HONCHO}/v3/workspaces/{ws}/sessions/{meta_sid}/messages",
                          json={"messages": [{
                              "peer_id": ws,
                              "content": _json.dumps(
                                  {"domain": domain, "depth": depth,
                                   "searched": searched, "model": model,
                                   "ts": int(_time.time())},
                                  ensure_ascii=False)}]},
                          timeout=15)
        except Exception:
            pass
        if len(answer) < 300 and not personal:
            return
        if len(answer) < 50:
            return
        _PEER_TURNS[peer] = _PEER_TURNS.get(peer, 0) + 1
        turn = _PEER_TURNS[peer]
        try:
            msgs = [{"peer_id": peer, "content": query[:25000]},
                    {"peer_id": ws, "content": answer[:25000]}]
            if personal or turn % FACT_EVERY == 0:
                facts = _extract_facts(query, answer, auth=auth)
                if facts:
                    msgs.insert(0, {"peer_id": ws,
                                    "content": "[FACTS] " + facts.replace("\n", " | ")})
            requests.post(f"{HONCHO}/v3/workspaces/{ws}/sessions",
                          json={"id": sid, "metadata": {"source": "open-webui-v2"}},
                          timeout=15)
            requests.post(f"{HONCHO}/v3/workspaces/{ws}/sessions/{sid}/messages",
                          json={"messages": msgs}, timeout=15)
        except Exception:
            pass

    async def _status(self, emitter, text):
        if not emitter:
            return
        try:
            await emitter({"type": "status",
                           "data": {"description": text, "done": True}})
        except Exception:
            pass
