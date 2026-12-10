"""
title: Авто Режим
author: spluft
version: 0.2.0
license: MIT
description: >
  Единая точка входа: nd-adapter /decisions определяет домен и сложность ->
  модель + reasoning effort. Тяжёлый research обрабатывается ВСТРОЕННЫМ
  движком Deep Research (13 фаз / 3 волны, параллельные волны I/II, уточняющий
  раунд, citation pass, метрики) — без function-to-function вызовов. Тумблер
  пользователя (UserValves: auto|on|off), слэш-команды /dr /dr-off. Веб-поиск и
  чтение страниц — через собственный движок OWUI (search_web +
  get_content_from_url). Память Honcho, месячный бюджет поиска, кэш, политики
  ответов. Режимы: auto + ручные.
"""

import asyncio
import base64 as _b64
import hashlib as _hash
import json as _json
import logging
import re
import time as _time
from datetime import datetime, timezone
from types import SimpleNamespace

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
            "psychology": "психология, эмоции, отношения, мотивация, привычки (НЕ подбор товаров/напитков/хобби — это research). ПРИМЕРЫ: 'как перестать прокрастинировать' -> psychology; 'поссорился с другом, что делать' -> psychology",
            "education": "обучение и объяснение концепций: наука, школьные темы, методики, подготовка",
            "research": "нужны внешние, проверяемые, свежие или реальные данные: новости, цены, курсы, законы, визы, льготы, версии софта, характеристики и расход/дальность/автономность техники в реальных условиях, отзывы, 'найди в интернете' — если для ответа нужно смотреть данные, а не только считать; подбор и рекомендации (какой чай/товар/книгу/хобби выбрать или попробовать, идеи подарков) — если опираемся на реальный ассортимент, цены и отзывы, а не только на общие знания. ПРИМЕРЫ: 'посоветуй чай/кофе/вино' -> research; 'какую книгу/фильм/игру выбрать' -> research; 'тест чаев, что посоветуешь' -> research; 'подбери подарок ребёнку 8 лет на 3000 рублей' -> research",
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

# v5.2: явное исследовательское намерение пользователя — «проведи детальное
# исследование» не должно зависеть от настроения малого судьи: поднимает depth
# до heavy и открывает DR-ворота для health/analysis (бытовой health-вопрос
# без такого маркера в DR не улетает).
RESEARCH_INTENT_RE = re.compile(
    r"(провед[ии].{0,30}исследован|детально[е ]+исследов|глубок[аое ]+исследов"
    r"|миров[а-яё]*\s(исследован|данн)|передов[а-яё]*\sметодик"
    r"|обзор\s(литератур|источник)|систематическ[а-яё]+\sобзор"
    r"|последни[а-яё]+\s(медицинск[а-яё]+\s)?данн[а-яё]+)",
    re.IGNORECASE)

# слэш-команды тумблера Deep Research (в начале сообщения)
DR_ON_RE = re.compile(r"^\s*/(dr|research|deep|др)\b[:\s,]*", re.IGNORECASE)
DR_OFF_RE = re.compile(r"^\s*/(dr-off|fast|no-dr|быстро|др-офф)\b[:\s,]*", re.IGNORECASE)

# маркер уточняющего раунда Deep Research (в конце сообщения ассистента)
CLARIFY_MARKER = "[[DR-CLARIFY]]"
CLARIFY_RE = re.compile(r"\[\[DR-CLARIFY\]\]")

# v5: маркер утверждения плана (plan review). Рядом кладём скрытый HTML-комментарий
# <!--DRQ:base64url(запроса|режима)--> — по нему восстанавливаем запрос после
# подтверждения/правок плана (цепочка clarify->plan иначе теряет оригинал).
PLAN_MARKER = "[[DR-PLAN]]"
PLAN_RE = re.compile(r"\[\[DR-PLAN(?:\s+q=[A-Za-z0-9_\-]+)?\]\]")
DRQ_RE = re.compile(r"<!--DRQ:([A-Za-z0-9_\-]+?)-->")
PLAN_OK_RE = re.compile(
    r"^\s*(ок|окей|да|давай|го|go|запускай|старт|стартуем|поехали|подтверждаю"
    r"|план ок|утверждаю)[!.\s]*$", re.IGNORECASE)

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


_OUI_MEM_RE = re.compile(r"<memory[_-]context\b[^>]*>.*?</memory[_-]context\s*>",
                         re.S | re.I)
# OWUI prepends RAG/file context to the last user message; it must not crowd
# the real instruction out of the classifier window (2026-12-09 chat
# 3dab60e7: 9 attached docs ate the first 4000 chars, "проведи детальное
# исследование" was cut -> judged health/light instead of DR).
_ATTACHED_RE = re.compile(r"\s*<attached_files>\n?.*?\n?</attached_files>\s*",
                          re.S | re.I)


_RAG_CLOSE = "</context>"


def _split_rag(t):
    """Return (query, rag_blob). When RAG/retrieval is on, OWUI prepends the
    rag template (…<context>docs</context>) to the last user message
    (middleware.add_or_update_user_message append=False) — the real user text
    follows the LAST </context>. Splitting there keeps the classifier on the
    instruction instead of a 9-document dump (chat 3dab60e7: health/light)."""
    t = t or ""
    i = t.rfind(_RAG_CLOSE)
    if i == -1:
        return t, ""
    return t[i + len(_RAG_CLOSE):].strip(), t[:i + len(_RAG_CLOSE)]


def _strip_owui_memory(t):
    """OWUI personalization injects <memory_context> into the user message
    before pipes run; the pipe must not treat it as query/DR material.
    <attached_files> (RAG docs) is stripped for the same reason — the DR
    engine reads files by id, the classifier must see only the instruction.
    The rag-template blob (everything up to the last </context>) is stripped
    too — retrieval context is not the query."""
    t = _OUI_MEM_RE.sub(" ", t or "")
    t = _ATTACHED_RE.sub(" ", t)
    t = _split_rag(t)[0]
    return re.sub(r"[ \t]{2,}", " ", t).strip()


def _last_user(body):
    for m in reversed(body.get("messages", [])):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            t = _strip_owui_memory(m["content"])
            if t:
                return t[:8000]
    return ""


def _last_user_full(body):
    """Last user message with <attached_files> PRESERVED but rotated to the
    tail: instruction first, docs after. DR reads the docs from the query
    string; head-window consumers still see the instruction (chat with 9
    docs, 2026-12-09)."""
    for m in reversed(body.get("messages", [])):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            t = _OUI_MEM_RE.sub(" ", m["content"])
            query, rag = _split_rag(t)
            mo = _ATTACHED_RE.search(t)
            docs = mo.group(0).strip() if mo else ""
            parts = [p for p in (query.strip(), docs, rag) if p]
            t = re.sub(r"[ \t]{2,}", " ", "\n\n".join(parts)).strip()
            if t:
                return t[:60000]
    return ""


# --- 2026-12-10: attached documents into DR (chat 3dab60e7) ---------------
# In UI turns OWUI does NOT inject file text before the pipe (session_id +
# native FC -> is_file_context_enabled False, utils/tools.py:653): the last
# user message carries only <attached_files> METADATA tags. The DR engine has
# no file access of its own, so the pipe must load extracted text itself.
_FILE_TAG_ID_RE = re.compile(r'<file\b[^>]*\bid="([^"]+)"', re.I)
_DOC_ID_RE = re.compile(r"^[0-9a-fA-F-]{16,}$")
_DR_DOC_CAP = 6000        # per document
_DR_DOC_TOTAL = 40000     # whole block


def _doc_ids_from_body(body):
    ids = []
    for f in (body.get("files") or []):
        if isinstance(f, dict):
            fid = f.get("id") or f.get("url")
            if isinstance(fid, str) and _DOC_ID_RE.match(fid):
                ids.append(fid)
    for m in body.get("messages", []):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            ids.extend(i for i in _FILE_TAG_ID_RE.findall(c) if _DOC_ID_RE.match(i))
        for f in (m.get("files") or []):
            if isinstance(f, dict):
                fid = f.get("id") or f.get("url")
                if isinstance(fid, str) and _DOC_ID_RE.match(fid):
                    ids.append(fid)
    seen, out = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


async def _collect_doc_block(body, uid=None):
    """Full extracted text of attached files as a fenced DR-query block."""
    ids = _doc_ids_from_body(body)
    if not ids:
        return ""
    try:
        from open_webui.models.files import Files
    except Exception:
        log.exception("nd_router DR: Files import failed")
        return ""
    parts, total = [], 0
    for fid in ids:
        try:
            fobj = await Files.get_file_by_id(fid)
        except Exception:
            log.exception("nd_router DR: get_file_by_id(%s) failed", fid)
            continue
        if fobj is None:
            continue
        if uid and getattr(fobj, "user_id", None) and fobj.user_id != uid:
            continue
        data = getattr(fobj, "data", None) or {}
        txt = (data.get("content") or (getattr(fobj, "meta", None) or {}).get("content") or "").strip()
        if not txt:
            continue
        budget = _DR_DOC_TOTAL - total
        if budget <= 0:
            break
        txt = txt[: min(_DR_DOC_CAP, budget)]
        parts.append("### Файл: %s\n%s" % (getattr(fobj, "filename", None) or fid, txt))
        total += len(txt)
    log.info("nd_router DR: docs ids=%d loaded=%d chars=%d", len(ids), len(parts), total)
    if not parts:
        return ""
    return ("<user_documents>\nНиже — тексты приложенных пользователем документов. "
            "Это ПЕРВОИСТОЧНИК: факты из них обязательны в отчёте и оформляются с пометкой "
            "[файл: <имя>]; веб-источники служат для сопоставления с нормами, стандартами "
            "и исследованиями, а не для замены данных документов.\n\n"
            + "\n\n".join(parts) + "\n</user_documents>")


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


def _has_clarify_marker(body):
    """True, если последнее сообщение ассистента содержит маркер уточняющего
    раунда (то есть текущее сообщение пользователя — ответ на уточнение)."""
    for m in reversed(body.get("messages") or []):
        if m.get("role") == "assistant":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c
                             if isinstance(p, dict) and p.get("type") == "text")
            if not isinstance(c, str):
                return False
            return bool(CLARIFY_RE.search(c))
    return False


def _recent_assistant_blob(body, limit=4):
    """Склеенный текст последних `limit` сообщений ассистента — для поиска
    маркеров DR (clarify/plan) через многоходовую цепочку."""
    texts = []
    for m in reversed(body.get("messages") or []):
        if m.get("role") != "assistant":
            continue
        c = m.get("content")
        if isinstance(c, list):
            c = " ".join(p.get("text", "") for p in c
                         if isinstance(p, dict) and p.get("type") == "text")
        if isinstance(c, str) and c:
            texts.append(c)
        if len(texts) >= limit:
            break
    return "\n\n".join(reversed(texts))


def _extract_drq(body):
    """Из последнего сообщения ассистента с маркером плана достаёт скрытый
    запрос <!--DRQ:b64--> -> (query, mode_hint) или (None, None)."""
    blob = _recent_assistant_blob(body)
    m = DRQ_RE.search(blob)
    if m:
        try:
            tok = m.group(1)
            tok += "=" * (-len(tok) % 4)  # rstrip("=") при编码, восстанавливаем паддинг
            raw = _b64.urlsafe_b64decode(tok.encode("ascii")).decode("utf-8", "ignore")
            q, _, hint = raw.partition("\x00")
            return (q.strip() or None), (hint.strip() or "auto")
        except Exception:
            return None, None
    return None, None


def _last_assistant_has_plan(body):
    """True, если ПОСЛЕДНЕЕ сообщение ассистента — это план-бриф (маркер DR-PLAN).
    Строго по последнему, чтобы старый план из глубокой истории не перехватывал
    обычные сообщения."""
    for m in reversed(body.get("messages") or []):
        if m.get("role") != "assistant":
            continue
        c = m.get("content")
        if isinstance(c, list):
            c = " ".join(p.get("text", "") for p in c
                         if isinstance(p, dict) and p.get("type") == "text")
        # rc6: в карточном flow видимый [[DR-PLAN]] отсутствует — план-бриф
        # опознаётся и по скрытому DRQ-комментарию. Но в карточном flow отчёт
        # дописывается в ТО ЖЕ сообщение (бриф+отчёт склеены), поэтому коммент
        # в сообщении, содержащем готовый отчёт, — не «ждущий план» признак.
        if not isinstance(c, str):
            return False
        if PLAN_RE.search(c):
            return True
        if (DRQ_RE.search(c) and len(c) < 1500 and not any(
                mk in c for mk in ("## Источники", "[источник](",
                                   "сборка без LLM-синтеза"))):
            return True
        return False
    return False


def _prev_user_text(body):
    """Текст предпоследнего (оригинального) сообщения пользователя — для
    склейки «исходный запрос | уточнение: ответ» после DR-clarify."""
    seen = []
    for m in body.get("messages") or []:
        if m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, list):
            c = " ".join(p.get("text", "") for p in c
                         if isinstance(p, dict) and p.get("type") == "text")
        if isinstance(c, str) and c.strip():
            seen.append(c.strip())
    if len(seen) >= 2:
        return seen[-2][:2000]
    return ""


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


def _classify_once(text):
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
        log.exception("nd_router: classify call failed")
        return None


def _classify(text):
    """Самосогласование: 3 параллельных вызова адаптера, мажоритарный домен.
    Линейный классификатор нестабилен на boundary-запросах (вкусы/предпочтения
    гуляют между chat/psychology/research) — голосование это гасит."""
    from concurrent.futures import ThreadPoolExecutor
    from collections import Counter
    votes = []
    try:
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = [ex.submit(_classify_once, text) for _ in range(3)]
            for f in futs:
                try:
                    v = f.result()
                except Exception:
                    v = None
                if v:
                    votes.append(v)
    except Exception:
        log.exception("nd_router: classify voting failed")
    if not votes:
        return None
    cnt = Counter(v["domain"] for v in votes)
    top = cnt.most_common()
    best = top[0][1]
    tied = [d for d, n in top if n == best]
    if len(tied) > 1:
        prio = ["research", "health", "code", "math", "analysis",
                "work", "education", "psychology", "chat"]
        tied.sort(key=lambda d: prio.index(d) if d in prio else 99)
    dom = tied[0]
    match = [v for v in votes if v["domain"] == dom]
    dc = Counter(v["depth"] for v in match)
    base = dict(match[0], depth=dc.most_common(1)[0][0])
    log.info("nd_router: classify votes=%s -> %s/%s",
             [v["domain"] for v in votes], dom, base["depth"])
    return base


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
        _SKIP = ("[INTERNAL NOTIFICATION", "[OUT-OF-BAND",
                 "[SKILL_PRUNED]", "[CONTEXT COMPACTION")
        for item in data:
            c = (item.get("content") or "").strip().replace("\n", " ")
            c = _OUI_MEM_RE.sub(" ", c)
            c = re.sub(r"\[System note:[^\]]*\]", " ", c, flags=re.I)
            for junk in ("## User Representation", "## Explicit Observations",
                         "[User Memory]"):
                c = c.replace(junk, " ")
            c = re.sub(r"\s+", " ", c).strip()
            if not c or c.startswith(_SKIP):
                continue
            parts.append("- " + c[:400])
            total += len(c)
            if total > MAX_FACTS:
                break
        return "\n".join(parts)[:MAX_FACTS]
    except Exception:
        log.exception("nd_router: honcho search failed")
        return ""


def _norm_url(u):
    """Канонический ключ URL для сверки «url in fetched».
    rc7f: qwen3.8-27b возвращает URL в своей форме (www./%D0%BF/слэш/регистр)
    — точное сравнение выкидывало ВСЕ извлечённые строки (web: ledger=0)."""
    try:
        from urllib.parse import urlsplit, unquote
        sp = urlsplit(str(u).strip())
        host = (sp.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = unquote(sp.path or "/").rstrip("/").lower()
        q = (sp.query or "").lower()
        return host + path + (("?" + q) if q else "")
    except Exception:
        return str(u).strip().lower()


def _unwrap_sse_text(s):
    """rc7: 9router/vLLM для reasoning-моделей при stream=False иногда
    возвращает сырой апстримный SSE прямо в поле content — разбираем его и
    собираем обратно только delta.content (reasoning-канал наружу не пускаем)."""
    if not s or "data: {" not in s or '"delta"' not in s:
        return s
    out = []
    for line in s.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            obj = _json.loads(payload)
            d = (obj.get("choices") or [{}])[0]
            delta = d.get("delta") or d.get("message") or {}
            out.append(delta.get("content") or "")
        except Exception:
            continue
    joined = "".join(out)
    return joined if joined.strip() else s


def _internal_completion(model, messages, timeout, effort=None, auth=None):
    body = {"model": model, "messages": messages, "stream": False}
    if effort:
        body["reasoning_effort"] = effort
    headers = {"Authorization": auth} if auth else {}
    for _a in range(3):
        try:
            r = requests.post(INTERNAL, json=body, timeout=timeout, headers=headers)
        except Exception:
            log.exception("nd_router: internal completion failed (model=%s)", model)
            return ""
        if r.status_code in (429, 503) and _a < 2:
            _time.sleep(4 * (_a + 1))  # аккаунтный троттлинг 9router
            continue
        break
    if not r.ok:
        log.warning("nd_router: internal completion HTTP %s (model=%s)", r.status_code, model)
        return ""
    try:
        return _unwrap_sse_text(
            ((r.json().get("choices") or [{}])[0]
             .get("message", {}).get("content") or "")).strip()
    except Exception:
        log.exception("nd_router: internal completion parse failed")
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


# ===========================================================================
# Deep Research engine (встроен в пайп; без function-to-function вызовов).
# 13 фаз / 3 волны: classify -> Wave I (plan/clarify/search/fetch/ledger/
# fact-check) -> Wave II (смежные области) -> Wave III (synth -> critic ->
# bounded gap-fill -> citation pass -> footer/gates).
#
# Сетевые пути (read-only by construction — движок не открывает других сокетов):
#   * search : open_webui.routers.retrieval.search_web  (админский движок OWUI)
#   * pages  : open_webui.retrieval.utils.get_content_from_url, с SSRF-префиксом:
#              https only, RFC1918/loopback/link-local/reserved, *.local/*.internal/
#              localhost. DNS-rebinding не защищён (документированное ограничение).
#   * LLM    : OpenAI-совместимый /chat/completions зарегистрированных OWUI
#              подключений через open_webui.routers.openai.get_openai_connection.
# Ключей в файле нет. Текст запроса в лог не пишется (только счётчики и sha256).
#
# v4: параллельные поиск/чтение в волнах I и II (семафор dr_concurrency,
# бюджет fetch предвыделяется до диспатча, HARD_FETCH_CAPS непревосходимы),
# уточняющий раунд (P_CLARIFY, маркер [[DR-CLARIFY]], максимум 1 раунд),
# citation pass (механический + LLM drop), метрики timing/tokens в футере.
# ===========================================================================

MODE_BUDGETS = {
    "quick":    {"search_rounds": 2, "fetches": 4,  "areas": 0, "gapfill_queries": 0,  "gapfill_rounds": 0},
    "standard": {"search_rounds": 3, "fetches": 15, "areas": 3, "gapfill_queries": 5,  "gapfill_rounds": 1},
    "deep":     {"search_rounds": 5, "fetches": 30, "areas": 4, "gapfill_queries": 10, "gapfill_rounds": 2},
}
HARD_FETCH_CAPS = {"quick": 4, "standard": 15, "deep": 30}
AREA_MINI_QUERIES = (2, 3)      # per adjacent area, per methodology Phase 11
AREA_MINI_FETCHES = 5
MIN_REMAINING_S = 45
PRIMARY_HINTS = (
    "github.com", "gitlab.com", "readthedocs", ".dev/docs", "docs.", "/docs/",
    "ietf.org", "rfc-editor", "w3.org", "ieee", "acm.org", "arxiv.org",
    "wikipedia.org", ".gov", ".edu", "developer.", "/blog/engineering",
)
NOISE_HINTS = ("pinterest", "quora", "facebook.", "youtube.com/shorts", "medium.com/@",)            # below this many seconds left, stop researching
PER_PAGE_TIMEOUT = 45.0         # v4: one fetch page timeout


def _sha(text: str) -> str:
    return _hash.sha256((text or "").encode("utf-8", "ignore")).hexdigest()[:12]


def _cyrillic_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if "а" <= c.lower() <= "я" or c.lower() in "ё") / len(letters)


class ClarifyRequest:
    """Сигнал движка: нужен уточняющий раунд (реports не будет в этом прогоне)."""

    def __init__(self, questions):
        self.questions = [str(q).strip() for q in questions if str(q).strip()][:2]


class PlanReview:
    """v5: сигнал движка: показать пользователю план (research brief) и ждать
    подтверждения/правок. Отчёта в этом прогоне не будет."""

    def __init__(self, plan, mode, budget):
        self.plan = plan if isinstance(plan, dict) else {}
        self.mode = mode
        self.budget = dict(budget or {})


class DeepResearchEngine:
    """Deep research движок v4. Экземпляр — на один прогон (state на self)."""

    # --- budgets/hints (module level выше), конструктор принимает конфиг-namespace ---

    def __init__(self, request, cfg):
        self.request = request
        self.cfg = cfg
        self.usage_tokens = 0
        self.phases = {}
        self._phase_marks = {}

    # ------------------------------------------------------------------ utils

    def _model_for(self, role: str) -> str:
        v = self.cfg
        if role == "main":
            return v.main_model or ""
        chain = {"cheap": [v.cheap_model, v.main_model],
                 "planner": [v.cheap_model, v.main_model],
                 "critic": [v.cheap_model, v.main_model]}[role]
        return next((m for m in chain if m), "")

    def _mark(self, ctx, name):
        """Замер фазы: _mark(ctx,'x') в начале, _mark(ctx,'x') в конце."""
        t = _time.time()
        if name in self._phase_marks:
            self.phases[name] = round(t - self._phase_marks.pop(name), 1)
        else:
            self._phase_marks[name] = t

    async def _status(self, emit, text: str):
        """Progress event. Never contains query text."""
        log.info("deep_research: %s", text)
        if emit is None:
            return
        try:
            await emit({"type": "status", "data": {"description": text, "done": False}})
        except Exception:
            log.exception("deep_research: status emit failed")

    @staticmethod
    def _url_ok(url: str):
        """SSRF pre-check for any outbound page fetch (get_content_from_url не
        имеет встроенной защиты)."""
        import ipaddress
        from urllib.parse import urlparse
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
    # search / fetch идут через примитивы OWUI; aiohttp используется ТОЛЬКО
    # против /chat/completions зарегистрированных OWUI подключений.

    async def _search(self, request, user_dict, query: str, count: int = 8):
        if request is None:
            return None
        try:
            from open_webui.models.config import Config
            from open_webui.routers.retrieval import search_web
        except Exception as e:
            log.exception("deep_research: search unavailable: %s", e)
            return None
        try:
            from open_webui.models.users import UserModel
            user = UserModel(**user_dict) if user_dict else None
        except Exception:
            log.exception("deep_research: UserModel build failed")
            user = None
        engine = None
        try:
            engine = await Config.get("web.search.engine")
        except Exception as e:
            log.exception("deep_research: config read failed: %s", e)
        if not engine:
            return None
        try:
            results = await asyncio.wait_for(
                search_web(request, engine, query, user), timeout=45)
            out = []
            for r in (results or [])[:count]:
                out.append({"title": getattr(r, "title", "") or "",
                            "link": getattr(r, "link", "") or "",
                            "snippet": getattr(r, "snippet", "") or ""})
            return out
        except Exception as e:
            log.exception("deep_research: search failed: %s", type(e).__name__)
            return None

    async def _fetch(self, request, url: str, ctx: dict):
        """Fetch page text. Counted, cached, deduped, SSRF pre-checked.
        v4: бюджет (slot) предвыделен диспатчером; здесь только дедуп, SSRF,
        кэш и 1-на-страницу wait_for(PER_PAGE_TIMEOUT).
        Возвращает (text|None, stored_by_me); stored=True только когда страница
        реально загружена и засчитана в этом вызове (слот израсходован)."""
        url = url.split("#")[0].strip()
        if not url:
            return None, False
        if url in ctx["fetched"]:
            return ctx["fetched"][url], False
        ok, why = self._url_ok(url)
        if not ok:
            ctx["rejected"].append({"url": url, "reason": f"blocked:{why}"})
            return None, False
        if request is None:
            return None, False
        try:
            from open_webui.retrieval.utils import get_content_from_url
            content, _links = await asyncio.wait_for(
                get_content_from_url(request, url), timeout=PER_PAGE_TIMEOUT)
        except Exception as e:
            ctx["rejected"].append({"url": url, "reason": f"fetch_error:{type(e).__name__}"})
            log.info("deep_research: page fetch failed url_host=%s err=%s",
                     self._url_host(url), type(e).__name__)
            return None, False
        text = (content or "").strip()
        if len(text) < 120:
            ctx["rejected"].append({"url": url, "reason": "empty_or_truncated"})
            return None, False
        ctx["fetched"][url] = text
        ctx["fetch_count"] += 1
        return text, True

    @staticmethod
    def _url_host(url: str) -> str:
        try:
            from urllib.parse import urlparse
            return urlparse(url).hostname or "?"
        except Exception:
            return "?"

    # -------------------------------------------------------------- LLM calls

    async def _llm(self, request, user_dict, model_id: str, messages: list,
                   json_mode: bool = False, temperature: float = 0.2,
                   max_tokens: int = 1600, effort: str = "",
                   timeout_s: float | None = None, attempts: int = 3):
        """Call OWUI's own model connections. Timeout + one retry. None on failure.
        v4: накапливает usage.total_tokens в self.usage_tokens."""
        if request is None or not model_id:
            return None
        try:
            from open_webui.models.models import Models
            from open_webui.routers.openai import get_openai_connection
            from open_webui.routers.openai import get_all_models as openai_get_all_models
        except Exception as e:
            log.exception("deep_research: LLM path unavailable: %s", e)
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
                    log.exception("deep_research: get_all_models refresh failed")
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
                log.exception("deep_research: strip_provider_model_prefix unavailable; manual fallback")
                prefix = api_config.get("prefix_id")
                if prefix and upstream.startswith(prefix + "."):
                    upstream = upstream[len(prefix) + 1:]
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            base = url.rstrip("/")
            request_url = f"{base}/chat/completions"
        except Exception as e:
            log.exception("deep_research: LLM resolve failed: %s", type(e).__name__)
            return None

        payload = {"model": upstream, "messages": messages, "stream": False,
                   "temperature": temperature, "max_tokens": max_tokens}
        eff = (effort or "").strip().lower()
        # rc7f: ярлыки клапана thinking (heavy/deep/...) мапятся в стандарт
        # low/medium/high — вендоры остальное отбивают.
        _EFF = {"minimal": "low", "light": "low", "auto": "medium",
                "heavy": "high", "deep": "high", "max": "high"}
        eff = _EFF.get(eff, eff if eff in ("low", "medium", "high") else "")
        if upstream.lower().startswith("gnivc/"):
            # 9router конвертит reasoning_effort в enable_thinking/thinking_budget
            # для ERN-эндпоинтов; те отбивают HTTP 400 (rc7f probe 2026-12-02).
            eff = ""
        if eff and eff not in ("off", "none"):
            payload["reasoning_effort"] = eff
        timeout = aiohttp.ClientTimeout(total=timeout_s or self.cfg.llm_timeout)
        last_err = None
        for attempt in range(max(1, attempts)):
            body = dict(payload)
            if attempt == 0 and json_mode:
                body["response_format"] = {"type": "json_object"}
            elif attempt >= 1:
                # консервативнее: без reasoning_effort (на attempt1 response_format
                # остаётся — он основной лекарь; на attempt2 голый запрос)
                body.pop("reasoning_effort", None)
                if attempt == 2:
                    body.pop("response_format", None)
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(request_url, json=body, headers=headers) as resp:
                        if resp.status != 200:
                            last_err = f"http {resp.status}"
                            if resp.status in (429, 503):
                                # аккаунтный троттлинг 9router (потолок
                                # одновременных запросов): мгновенный ретрай
                                # бессмысленен — ждём с бэклоффом
                                await asyncio.sleep(4 * (attempt + 1))
                            continue
                        data = await resp.json()
                        try:
                            usage = (data or {}).get("usage") or {}
                            tok = usage.get("total_tokens")
                            if isinstance(tok, (int, float)):
                                self.usage_tokens += int(tok)
                        except Exception:
                            log.exception("deep_research: usage accounting failed")
                        content = _unwrap_sse_text(
                            data["choices"][0]["message"].get("content") or "")
                        # v5-rc2: пустой content при finish_reason=length — gpt-oss
                        # сливает бюджет на анализ; это ретраибл, а не результат.
                        if not content.strip():
                            last_err = "empty_content"
                            continue
                        return content
            except Exception as e:
                last_err = type(e).__name__
        log.warning("deep_research: LLM call failed after retry (%s), model=%s", last_err, model_id)
        return None

    async def _llm_json(self, request, user_dict, model_id, messages, fallback,
                        temperature=0.1, max_tokens=1600, effort=""):
        """Strict-JSON LLM call. Parse failure → (fallback, True-flagged-by-caller).
        v5-rc2 (эмпирика 12 прогонов на живом P_PLANNER): gpt-oss-20b без
        response_format в ~60% случаев сливает ВЕСЬ бюджет max_tokens на анализ
        (finish_reason=length, content пуст) — json_mode=True уже шлёт
        response_format=json_object и это основной лекарь. reasoning_effort=low НЕ
        лечит (тоже жрёт бюджет), поэтому effort пропускаем только когда задан
        явно (valve). Бюджет JSON-вызовов поднят: анализ+JSON не должны влезать
        в 1600."""
        if not max_tokens or max_tokens < 2600:
            max_tokens = 2600
        last_raw = None
        for j_attempt in range(2):
            raw = await self._llm(request, user_dict, model_id, messages,
                                  json_mode=True, temperature=temperature,
                                  max_tokens=max_tokens, effort=effort)
            if raw is None:
                continue
            parsed = self._parse_json(raw)
            if parsed is not None:
                return parsed, False
            last_raw = raw
            # v5-rc2: невалидный JSON — тоже ретраибл; raw в лог для диагностики
            log.warning("deep_research: JSON parse failed (attempt %d, model=%s): %r",
                        j_attempt, model_id, raw[:200])
        return fallback, True

    @staticmethod
    def _parse_json(raw: str):
        if not raw:
            return None
        text = raw.strip()
        m = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
        if m:
            text = m.group(1).strip()
        elif text.startswith("```"):
            # rc7h: truncated output never closes the fence — strip opener
            text = re.sub(r"^```(?:json)?\s*", "", text).rstrip("`").strip()
        try:
            return _json.loads(text)
        except Exception:
            pass
        m = re.search(r"[\[{].*[\]}]", text, re.S)
        if m:
            try:
                return _json.loads(m.group(0))
            except Exception:
                return None
        return None

    # -------------------------------------------------------------- prompts

    P_CLASSIFY = (
        "You are the mode classifier of a research pipeline. Pick the cheapest mode that can "
        "reliably answer the question. quick=single-fact/trivia; standard=technical/comparative/"
        "multi-dimension; deep=user asks for a thorough/comprehensive treatment "
        '(«подробно, максимально полно, статья, глубоко, все аспекты, расскажи всё») '
        "OR the question needs 3+ independent research areas OR contested claims. "
        'When in doubt between standard and deep, choose deep. '
        'Reply ONLY JSON: {"mode":"quick|standard|deep","reason":"one short sentence"}'
    )
    P_PLANNER = (
        "You are the research planner. Given the user question, produce the research plan. "
        "Write 'target' as the research TOPIC in the user's own language "
        "(e.g. 'история чая пуэр и как его выбирать'), never as an agent task "
        "like 'Provide/Compose/Supply'. "
        "Rules: restate the REAL decision behind the question (proxy questions hide real ones); "
        "list key entities/terminology incl. non-English synonyms; note temporal/version scope; "
        "list forbidden assumptions. Split into 2-6 honest areas (reject decorative buckets). "
        "For each area write 2-5 queries with DISTINCT perspectives (concept / exact term / "
        "official docs / source code+issues / papers / expert analysis / criticism+failures / "
        "recency). Include at least one falsification query for a critical claim. "
        "Effort scaling: простой проверяемый факт — 1 ветка и 3-10 вызовов всего; "
        "сравнение или многомерный вопрос — 2-4 ветки и 10-15 вызовов; "
        "сложный комплексный вопрос — 4 ветки с явными ролями (основная, критическая, "
        "смежная, проверочная). Start wide, then narrow down: сначала широкие "
        "разведочные запросы по каждой ветке, затем сужение к конкретным сущностям, "
        "версиям и первоисточникам. Source quality: предпочитай первоисточники — "
        "github, arxiv, .gov сайты, официальную документацию, инженерные блоги "
        "компаний; избегай SEO-ферм, агрегаторов контента и форумов. "
        "PLAN FEEDBACK (v5): if the message contains 'правки плана:' — treat everything "
        "after it as BINDING scope instructions from the user (add/remove/narrow areas, "
        "language, exclusions); if it contains 'план подтверждён' — the previous direction "
        "was approved, stay faithful to it. Reply ONLY JSON: "
        '{"target":"one sentence","key_questions":["..."],'
        '"areas":[{"objective":"...","queries":[{"query":"...","purpose":"...","perspective":"..."}]}],'
        '"forbidden_assumptions":["..."],"structure":["...","..."]}'
        ' "structure": the report skeleton designed for THIS question — 3-7 ordered '
        'section titles in the language of the question, specific to its shape '
        '(history question -> chronological sections; "how to choose" -> practical '
        'criteria + checklist + pitfalls; comparison -> one section per item plus a '
        'comparison; decision question -> options/trade-offs/recommendation). '
        'Concrete topic-tied titles, not generic ("key findings"). Do NOT include '
        'closing sections (contradictions/limitations, unresolved questions, '
        'sources) — those are appended mechanically. Structure edits in план '
        'правки are BINDING like everything else.'
    )
    P_CLARIFY = (
        "You decide if a research question needs a clarifying round before spending "
        "expensive research budget. Ask ONLY when 1-2 answers would materially change "
        "the research direction: unclear audience, use case, scope, region, timeframe, "
        "or evaluation criteria. Do NOT ask if the question is already specific or is "
        "purely factual. Questions must be short, in the language of the user's question, "
        "at most 2, each optionally with 2-4 short answer options in parentheses. "
        'Reply ONLY JSON: {"clarify": true|false, "questions": ["..."]}'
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
    P_SUPPORT = (
        "You adjudicate evidence rows of a research pipeline. For each row decide whether the "
        "QUOTE (verbatim fragment of the cited page) actually supports the CLAIM: "
        "supports = quote establishes the claim; insufficient = quote is topically related but "
        "does not establish the claim (partial, vague, different version/scope); contradicts = "
        "quote states the opposite. Be strict: a claim more specific than the quote is "
        "insufficient, not supports. Reply ONLY JSON: "
        '{"verdicts":[{"row_id":0,"relation":"supports|insufficient|contradicts"}]}'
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
        "You are the report editor. Write the final research report in the SAME "
        "LANGUAGE as the ORIGINAL QUESTION below (translate foreign-language ledger rows "
        "and quotes; URLs stay as-is), answering the ORIGINAL "
        "question. Use ONLY the ledger rows and fetched sources provided — no new claims, no "
        "training knowledge. {STRUCT} Citations [n] sit next to the claims they "
        "support. Rows may carry support=insufficient|contradicted — never present such "
        "claims as established; use them only as caveats or in Contradictions. "
        "No marketing adjectives. LANGUAGE: {LANG}. "
        "The footer (gates / critic loop / verified-through) is appended mechanically — do not "
        "write one. Reply ONLY JSON: {\"report\": \"<the finished markdown report>\"} — "
        "no analysis notes, no planning, no drafts, no self-checks anywhere in the output; "
        "the report itself must start with the direct answer in {LANG}. JSON mode is the "
        "only reliable guard against the model narrating its reasoning instead of writing."
    )
    P_GAPFIX = (
        "Targeted gap-fill search: the critic flagged a blocker/major finding needing new "
        "evidence. Propose AT MOST 2 narrowly targeted queries that could settle it. Reply ONLY "
        'JSON: {"queries":["..."]}'
    )
    P_CITATION = (
        "You audit citations of a research report. Below are numbered sources and ledger rows "
        "with their urls. For each cited index [n], check that the source at that number "
        "plausibly supports the sentences where it is cited. Reply ONLY JSON: "
        '{"drop":[<indices with misattributed citations>]}'
    )

    # ---------------------------------------------------------------- helpers

    def _rank(self, hits: list, target_words: set, ctx: dict) -> list:
        """Deterministic ranking: authority hints, term overlap, domain diversity."""
        from urllib.parse import urlparse
        fetched = ctx["fetched"]
        used_domains = ctx["domains"]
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
        """v4: параллельный раунд поиска. 1 зачтённый раунд; каждый запрос под
        семафором dr_concurrency (gather, return_exceptions=True); ошибка одного
        запроса не убивает раунд. Время/гард проверяются до диспатча."""
        if ctx["search_rounds"] >= ctx["round_cap"]:
            ctx["gaps"].append("достигнут лимит раундов поиска")
            return []
        ctx["search_rounds"] += 1
        queries = [q for q in queries if isinstance(q, str) and q.strip()]
        if _time.time() - ctx["t0"] > self.cfg.wall_clock_seconds - MIN_REMAINING_S:
            ctx["gaps"].append("time guard: search queries dropped")
            log.info("deep_research: %s round=%d time guard dropped %d queries",
                     tag, ctx["search_rounds"], len(queries))
            return []
        sem = ctx["sem"]

        async def one(q):
            async with sem:
                return await self._search(request, user_dict, q, count=8)

        results = await asyncio.gather(*(one(q) for q in queries),
                                       return_exceptions=True)
        hits, failed = [], 0
        for q, res in zip(queries, results):
            if isinstance(res, BaseException):
                failed += 1
                log.exception("deep_research: %s query failed: %s", tag, repr(res)[:160])
                continue
            if res is None:
                ctx["search_tool_available"] = False
                ctx["gaps"].append("search backend unavailable — findings UNVERIFIED")
                continue
            hits.extend(res)
        log.info("deep_research: %s round=%d queries=%d failed=%d hits=%d",
                 tag, ctx["search_rounds"], len(queries), failed, len(hits))
        return hits

    async def _fetch_and_extract(self, request, user_dict, ranked, ctx, emit, tag: str,
                                 per_url_limit: int = 6000):
        """v4: параллельное чтение+экстракция. Кандидаты отсеиваются по
        доменному разнообразию; бюджет fetch предвыделяется СИНХРОННО до
        диспатча (plain counter между awaits — атомарно в event loop),
        HARD_FETCH_CAPS непревосходим. Экстракция батчами по 3 страницы
        конкурентно (тот же семафор)."""
        from urllib.parse import urlparse
        self._mark(ctx, "fetch")
        candidates = []
        for _score, link, _h in ranked:
            host = urlparse(link).hostname or ""
            used = ctx["domains"].get(host, 0)
            if used >= 2:
                continue
            candidates.append((link, host))
            _cand_cap = {"deep": 8, "standard": 6}.get(ctx.get("mode") or "", 4)
            if len(candidates) >= _cand_cap:
                break
        if _time.time() - ctx["t0"] > self.cfg.wall_clock_seconds - MIN_REMAINING_S:
            ctx["gaps"].append("time guard: fetches skipped")
            self._mark(ctx, "fetch")
            return 0
        # предвыделение слотов (синхронно, до await — конкуренты не вклинсятся)
        slots, urls = [], []
        for link, host in candidates:
            if link in ctx["fetched"]:
                urls.append((link, host))
                continue
            if ctx["fetch_count"] + len(slots) >= ctx["fetch_cap"]:
                ctx["gaps"].append("fetch budget exhausted; some sources not inspected")
                break
            slots.append(link)  # ПРЕДвыделение слота до диспатча (await-free)
            urls.append((link, host))
        sem = ctx["sem"]

        async def grab(u):
            async with sem:
                try:
                    text, _stored = await self._fetch(request, u, ctx)
                except Exception:
                    log.exception("deep_research: %s fetch crashed for slot %s", tag, self._url_host(u))
                    text = None
            return u, text

        got = await asyncio.gather(*(grab(u) for u in slots), return_exceptions=True)
        fetched_pages = []
        for item in got:
            if isinstance(item, BaseException):
                log.exception("deep_research: %s fetch task crashed: %s", tag, repr(item)[:160])
                continue
            u, text = item
            if text:
                ctx["domains"][urlparse(u).hostname or ""] = \
                    ctx["domains"].get(urlparse(u).hostname or "", 0) + 1
                fetched_pages.append((u, text[:per_url_limit]))
        for u, _host in urls:  # уже закэшированные страницы
            if u in ctx["fetched"] and (u, ctx["fetched"][u][:per_url_limit]) not in fetched_pages:
                fetched_pages.append((u, ctx["fetched"][u][:per_url_limit]))
        if not fetched_pages:
            self._mark(ctx, "fetch")
            return 0

        batches = [fetched_pages[i:i + 3] for i in range(0, len(fetched_pages), 3)]

        async def extract_batch(b):
            prompt = ctx["plan_context"] + "\n\nPAGES:\n" + \
                "\n---\n".join(f"URL: {u}\nTEXT: {t}" for u, t in b)
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("cheap"),
                [{"role": "system", "content": self.P_EXTRACT},
                 {"role": "user", "content": prompt}],
                fallback={"rows": []}, max_tokens=3200)
            return parsed, failed

        sem2 = ctx["sem"]

        async def extract_guarded(b):
            async with sem2:
                return await extract_batch(b)

        outs = await asyncio.gather(*(extract_guarded(b) for b in batches),
                                    return_exceptions=True)
        added = 0
        fmap = {_norm_url(u): u for u in ctx["fetched"]}
        raw_rows = 0
        mism = 0
        for out in outs:
            if isinstance(out, BaseException):
                ctx["json_failures"] += 1
                ctx["gaps"].append("extraction task crashed (rows from this batch missing)")
                log.exception("deep_research: %s extraction task failed: %s", tag, repr(out)[:160])
                continue
            parsed, failed = out
            if failed:
                ctx["json_failures"] += 1
                ctx["gaps"].append("extraction JSON failed once (treated as major; rows from this batch missing)")
            for r in (parsed.get("rows") or []):
                raw_rows += 1
                cu = fmap.get(_norm_url(r.get("url") or ""))
                if cu is None:
                    mism += 1
                    continue  # hallucinated url — drop, never cite unfetched
                r["url"] = cu
                r["id"] = len(ctx["ledger"])
                r["tag"] = tag
                ctx["ledger"].append(r)
                added += 1
        log.info("deep_research: %s fetched=%d new_rows=%d (raw=%d url-mismatch=%d) "
                 "fetch_count=%d/%d", tag, len(fetched_pages), added, raw_rows, mism,
                 ctx["fetch_count"], ctx["fetch_cap"])
        self._mark(ctx, "fetch")
        return added

    async def _support_pass(self, request, user_dict, ctx, emit):
        """v5: отдельный проход «claim ↔ quote»: действительно ли цитата поддерживает
        утверждение (аналог effective-citations из DeepResearch Bench FACT).
        insufficient -> downgrade confidence; contradicts -> low + gap-строка."""
        self._mark(ctx, "support")
        rows = [r for r in ctx["ledger"]
                if r.get("tier") != "REJECTED" and str(r.get("quote") or "").strip()][:48]
        if not rows:
            ctx["support_line"] = "support pass: 0 rows with quotes"
            self._mark(ctx, "support")
            return
        batches = [rows[i:i + 12] for i in range(0, len(rows), 12)]
        sem = ctx["sem"]

        async def adjudicate(b):
            prompt = _json.dumps([{"row_id": r["id"], "claim": (r.get("claim") or "")[:200],
                                   "quote": (r.get("quote") or "")[:280]} for r in b],
                                 ensure_ascii=False)
            return await self._llm_json(
                request, user_dict, self._model_for("critic"),
                [{"role": "system", "content": self.P_SUPPORT},
                 {"role": "user", "content": prompt}],
                fallback={"verdicts": []}, max_tokens=600)

        async def guarded(b):
            async with sem:
                return await adjudicate(b)

        outs = await asyncio.gather(*(guarded(b) for b in batches), return_exceptions=True)
        by_id = {r["id"]: r for r in ctx["ledger"]}
        checked = downgraded = contradicted = 0
        json_failed = False
        for out in outs:
            if isinstance(out, BaseException):
                json_failed = True
                continue
            parsed, failed = out
            if failed:
                json_failed = True
                continue
            for v in (parsed.get("verdicts") or []):
                if not isinstance(v, dict):
                    continue
                try:
                    rid = int(v.get("row_id", -1))
                except Exception:
                    continue
                rel = str(v.get("relation", "")).lower()
                row = by_id.get(rid)
                if row is None or row.get("tier") == "REJECTED" or rel not in (
                        "supports", "insufficient", "contradicts"):
                    continue
                checked += 1
                row["support"] = rel
                if rel == "insufficient":
                    if row.get("confidence") == "high":
                        row["confidence"] = "medium"
                        downgraded += 1
                    elif row.get("confidence") == "medium":
                        row["confidence"] = "low"
                        downgraded += 1
                elif rel == "contradicts":
                    row["confidence"] = "low"
                    contradicted += 1
                    ctx["gaps"].append(
                        "contradicted claim: " + (row.get("claim") or "")[:100]
                        + " (" + str(row.get("url")) + ")")
        ctx["json_failures"] += int(json_failed)
        line = (f"support pass: {checked} checked, {downgraded} downgraded, "
                f"{contradicted} contradicted")
        if json_failed:
            line += " (JSON failed once — conservative)"
        ctx["support_line"] = line
        log.info("deep_research: %s", line)
        await self._status(emit, "Читаю страницы и извлекаю факты: " + line)
        self._mark(ctx, "support")

    def _apply_factcheck(self, ctx, issues: list) -> str:
        dropped = downgraded = 0
        for iss in issues or []:
            try:
                rid = int(iss.get("row_id", -1))
            except Exception:
                log.exception("deep_research: bad row_id in factcheck issue")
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
                        log.info("deep_research: unknown tier %r downgraded to CLAIM", row.get("tier"))
                        row["tier"] = "CLAIM"
                    row["confidence"] = "low"
                    downgraded += 1
        return f"{dropped} dropped, {downgraded} downgraded"

    _CYR = re.compile("[\u0400-\u042f\u0430-\u044f]")
    _MONO_TAIL_RE = re.compile(
        r"(?mi)^[^\n]*(Draft structure|Fill content carefully|Self-Correction[^\n]*|"
        r"\(Structure check\)|\(Content mapping\)|Section \d+[^\n]*|Let'?s [^\n]*|"
        r"Check constraint[^\n]*|I (?:must|will|should|need to)[^\n]*)\n")
    _DA_HEAD_RE = re.compile(
        r"(?im)^[ \t]{0,3}[\"'`#*\-–—0-9.s)\s]{0,12}"
        r"(?:\*\*)?(?:Прямой ответ|Direct answer|Ответ(?:[:*]|\s))")

    @classmethod
    def _cyr_ratio(cls, s: str) -> float:
        s = s[:500]
        return (len(cls._CYR.findall(s)) / max(1, len(s))) if s else 0.0

    def _strip_synth_monologue(self, report):
        """rc7: gpt-oss через 9router льёт reasoning-канал в content — до
        отчёта моделируется англоязычный план («Map to Structure / Draft
        Generation»). Режем всё до последнего заголовка прямого ответа, если
        начало отчёта откровенно латинское (чистые отчёты не трогаем)."""
        if not report or self._cyr_ratio(report[:300]) >= 0.2:
            return report
        heads = list(self._DA_HEAD_RE.finditer(report))
        cand = report[heads[-1].start():] if heads else None
        if cand is None:
            tails = list(self._MONO_TAIL_RE.finditer(report))
            cand = report[tails[-1].end():] if tails else None
        if cand and self._cyr_ratio(cand) >= 0.2:
            log.info("deep_research: stripped %d chars of synth monologue",
                     len(report) - len(cand))
            return cand.lstrip()
        return report

    def _parse_synth(self, raw):
        """rc7: разбор JSON-синтеза {"report": "..."}. Негодный/обрывок (<300
        символов после чистки) → None → ретрай на быстрой модели / механик."""
        if not raw:
            return None
        rep = None
        try:
            obj = _json.loads(raw)
            if isinstance(obj, dict):
                rep = obj.get("report") or obj.get("text") or obj.get("markdown")
            if rep is not None and not isinstance(rep, str):
                rep = None
        except Exception:
            rep = self._strip_synth_monologue(raw)
            if rep is not None and self._cyr_ratio(rep[:300]) < 0.2:
                rep = None  # монолог не отрезался — это не отчёт
        if rep and rep.strip().startswith("{"):
            # модель вернула JSON-в-JSON или обрывок JSON — последний шанс
            try:
                obj = _json.loads(rep)
                if isinstance(obj, dict) and isinstance(obj.get("report"), str):
                    rep = obj["report"]
            except Exception:
                pass
        if not rep or len(rep.strip()) < 300:
            log.warning("deep_research: synth output unusable (len=%s) — "
                        "treat as failure", len((rep or "").strip()))
            return None
        return rep.strip()

    def _report_sources(self, ctx) -> tuple:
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
        fetched_json = _json.dumps(used, ensure_ascii=False)
        return sources, fetched_json

    # --------------------------------------------------------- citation pass v4

    async def _citation_pass(self, request, user_dict, report, sources_list, ctx, lang):
        """После синтеза/критика, до футера. (a) механика: каждый [n], не
        привязанный к fetched-urls, вырезается (текст остаётся); (b) один
        cheap-проход по отчёту+лидджеру: drop-индексы ошибочных атрибуций
        вырезаются механически. JSON-ошибка = только механика."""
        self._mark(ctx, "citations")
        valid = set(range(1, len(sources_list) + 1))
        stripped = [0]

        def keep(m):
            try:
                n = int(m.group(1))
            except Exception:
                log.exception("deep_research: citation index parse failed")
                return m.group(0)
            if n in valid:
                return m.group(0)
            stripped[0] += 1
            return ""

        out = re.sub(r"\[(\d+)\]", keep, report)

        if valid:
            drop_idx = set()
            ledger_brief = _json.dumps(
                [{"i": i + 1, "url": u} for i, u in enumerate(sources_list)],
                ensure_ascii=False)
            rows_brief = _json.dumps(
                [{"claim": r.get("claim", "")[:160], "url": r.get("url")}
                 for r in ctx["ledger"]
                 if r.get("tier") != "REJECTED" and r.get("url")][:80], ensure_ascii=False)
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("cheap"),
                [{"role": "system", "content": self.P_CITATION},
                 {"role": "user", "content":
                  "SOURCES:\n" + ledger_brief + "\nLEDGER ROWS:\n" + rows_brief +
                  "\nREPORT:\n" + out[:9000]}],
                fallback={"drop": []}, max_tokens=300)
            if failed:
                log.info("deep_research: citation pass LLM JSON failed — mechanical strip only")
            else:
                want = set()
                for x in (parsed.get("drop") or []):
                    try:
                        want.add(int(x))
                    except Exception:
                        log.exception("deep_research: bad citation drop index %r", x)
                if want:
                    def drop(m):
                        try:
                            n = int(m.group(1))
                        except Exception:
                            return m.group(0)
                        host_line = bool(re.match(r"^[\s>#*+-]*\[\d+\]\s+https?://", m.string[m.start():]))
                        if n in want and not host_line:
                            stripped[0] += 1
                            return ""
                        return m.group(0)
                    out = re.sub(r"\[(\d+)\]", drop, out)
        n = stripped[0]
        ctx["citation_line"] = f"citation pass: {n} stripped"
        log.info("deep_research: citation pass stripped=%d valid_sources=%d",
                 n, len(sources_list))
        self._mark(ctx, "citations")
        return out

    # -------------------------------------------------------------- clarify v4

    async def _clarify_gate(self, request, user_dict, query, plan, ctx, emit, mode):
        """Возвращает ClarifyRequest, если надо спросить; иначе None (продолжаем).
        Только standard/deep; максимум 1 раунд — маркер в истории уже был."""
        if str(getattr(self.cfg, "clarify", "auto")).lower() != "auto":
            log.info("deep_research: clarify valve off — skipped")
            return None
        if mode not in ("standard", "deep"):
            return None
        self._mark(ctx, "clarify")
        outline = _json.dumps({
            "target": (plan.get("target") or "")[:300],
            "key_questions": (plan.get("key_questions") or [])[:6],
            "areas": [{"objective": (a.get("objective") or "")[:200],
                       "queries": [q.get("query") if isinstance(q, dict) else str(q)
                                   for q in (a.get("queries") or [])[:3]]}
                      for a in (plan.get("areas") or [])[:6]],
        }, ensure_ascii=False)
        parsed, failed = await self._llm_json(
            request, user_dict, self._model_for("cheap"),
            [{"role": "system", "content": self.P_CLARIFY},
             {"role": "user", "content": "QUESTION:\n" + query[:1200] +
              "\nPLAN OUTLINE:\n" + outline[:4000]}],
            fallback={"clarify": False, "questions": []}, max_tokens=300)
        if failed:
            ctx["json_failures"] += 1
            log.info("deep_research: clarify JSON failed — proceeding without asking")
            self._mark(ctx, "clarify")
            return None
        want = bool(parsed.get("clarify")) and isinstance(parsed.get("questions"), list) \
            and any(str(q).strip() for q in parsed.get("questions") or [])
        log.info("deep_research: clarify decision=%s mode=%s marker_present=%s",
                 want, mode, ctx.get("marker_present"))
        if not want:
            self._mark(ctx, "clarify")
            return None
        if ctx.get("marker_present"):
            # уточнение уже получено (ответ пользователя склеен с запросом) —
            # не переспрашиваем, максимум 1 раунд
            self._mark(ctx, "clarify")
            return None
        await self._status(emit, "Уточняю детали запроса")
        self._mark(ctx, "clarify")
        return ClarifyRequest(parsed.get("questions") or [])

    # ------------------------------------------------------------------ main

    async def run(self, query, mode_hint, emit, user_dict, history=None,
                skip_gates=False, docs=""):
        """Главный вход движка. Возвращает готовый отчёт (str) или ClarifyRequest.
        mode_hint: 'auto' | quick | standard | deep."""
        user_dict = user_dict or {}
        self.usage_tokens = 0
        self.phases = {}
        self._phase_marks = {}
        try:
            conc = int(getattr(self.cfg, "concurrency", 4) or 4)
        except Exception:
            log.exception("deep_research: bad concurrency valve")
            conc = 4
        conc = max(2, min(8, conc))
        ctx = {
            "t0": _time.time(), "ledger": [], "fetched": {}, "rejected": [],
            "gaps": [], "domains": {}, "fetch_count": 0, "search_rounds": 0,
            "sem": asyncio.Semaphore(conc),
            "json_failures": 0, "search_tool_available": True,
            "factcheck_summary": "not run",
            "loop_line": "critic loop: 0 findings, 0 fixed, 0 downgraded",
            "citation_line": "citation pass: 0 stripped",
            "gates": {k: "skipped" for k in "ABCDEFG"},
            "query_hash": _sha(query),
            "marker_present": bool(history and CLARIFY_RE.search(
                str((history or {}).get("recent_assistants")
                    or (history or {}).get("last_assistant") or ""))),
            "plan_marker_present": bool(history and PLAN_RE.search(
                str((history or {}).get("recent_assistants")
                    or (history or {}).get("last_assistant") or ""))),
            "support_line": "support pass: not run",
            "docs": (docs or "")[:16000],
        }

        # 1) classify mode ------------------------------------------------
        self._mark(ctx, "classify")
        mode = mode_hint if mode_hint in MODE_BUDGETS else None
        if mode is None:
            parsed, failed = await self._llm_json(
                self.request, user_dict, self._model_for("cheap"),
                [{"role": "system", "content": self.P_CLASSIFY},
                 {"role": "user", "content": query[:1200]}],
                fallback={"mode": "standard"}, max_tokens=120)
            mode = parsed.get("mode") if isinstance(parsed, dict) else None
            if mode not in MODE_BUDGETS or failed:
                mode = "standard"  # conservative default
        self._mark(ctx, "classify")
        budget = dict(MODE_BUDGETS[mode])
        fetch_caps = {"quick": getattr(self.cfg, "max_fetches_quick", 4),
                      "standard": getattr(self.cfg, "max_fetches_standard", 15),
                      "deep": getattr(self.cfg, "max_fetches_deep", 30)}
        ctx["fetch_cap"] = max(0, min(int(fetch_caps[mode] or 0), HARD_FETCH_CAPS[mode]))
        ctx["round_cap"] = budget["search_rounds"]
        ctx["mode"] = mode  # rc7g: нужен в _fetch_and_extract (cand cap)
        lang = getattr(self.cfg, "report_language", "auto") or "auto"
        if lang == "auto":
            lang = "ru" if _cyrillic_ratio(query) > 0.25 else "en"
        log.info("deep_research: classify mode=%s (hint=%s) fetch_cap=%d rounds=%d "
                 "lang=%s q=%s concurrency=%d", mode, mode_hint, ctx["fetch_cap"],
                 ctx["round_cap"], lang, ctx["query_hash"], conc)
        await self._status(emit, f"mode={mode} fetch_cap={ctx['fetch_cap']} lang={lang} q={ctx['query_hash']}")

        report, err = None, None
        try:
            report, err = await self._run(user_dict, query, mode, budget, ctx, emit, lang,
                                          skip_gates=skip_gates)
        except Exception as e:  # never hard-fail mid-research
            log.exception("deep_research: run aborted early: %s", type(e).__name__)
            ctx["gaps"].append(f"pipeline aborted early: {type(e).__name__}")
        if isinstance(report, (ClarifyRequest, PlanReview)):
            return report
        if err:
            return err
        if report is None:
            sources, _ = self._report_sources(ctx)
            report = self._fallback_report(query[:160], ctx, sources, lang)
        return report

    async def _run(self, user_dict, query, mode, budget, ctx, emit, lang,
                 skip_gates=False):
        request = self.request

        def guard(name):
            return _time.time() - ctx["t0"] > self.cfg.wall_clock_seconds - MIN_REMAINING_S

        # ---------------- Wave I ------------------------------------------
        log.info("deep_research: wave I start mode=%s fetch_cap=%d", mode, ctx["fetch_cap"])
        # Phase 1-3: planner
        await self._status(emit, "Строю план исследования")
        self._mark(ctx, "plan")
        parsed, failed = await self._llm_json(
            request, user_dict, self._model_for("planner"),
            [{"role": "system", "content": self.P_PLANNER},
             {"role": "user", "content": f"Question: {query[:1500]}"}],
            fallback={"target": query, "key_questions": [query],
                      "areas": [{"objective": query,
                                 "queries": [{"query": query[:150], "purpose": "fallback", "perspective": "concept"}]}]},
            max_tokens=1600)
        self._mark(ctx, "plan")
        if failed:
            ctx["json_failures"] += 1
            ctx["gaps"].append("planner JSON failed — conservative fallback plan used (major)")
        plan = parsed if isinstance(parsed, dict) else {}
        # robustness: planner may emit areas/key_questions as plain strings
        _norm_areas = []
        for a in (plan.get("areas") or []):
            if isinstance(a, str) and a.strip():
                _norm_areas.append({"objective": a.strip(), "queries": [
                    {"query": a.strip()[:150], "purpose": "fallback",
                     "perspective": "concept"}]})
            elif isinstance(a, dict):
                _qs = []
                for q in (a.get("queries") or []):
                    if isinstance(q, str) and q.strip():
                        _qs.append({"query": q.strip()[:150],
                                    "purpose": "core", "perspective": "concept"})
                    elif isinstance(q, dict) and q.get("query"):
                        _qs.append(q)
                a = dict(a); a["queries"] = _qs
                _norm_areas.append(a)
        plan["areas"] = _norm_areas or [{"objective": query, "queries": [
            {"query": query[:150], "purpose": "fallback", "perspective": "concept"}]}]
        if isinstance(plan.get("key_questions"), str):
            plan["key_questions"] = [plan["key_questions"]]
        if not isinstance(plan.get("key_questions"), list):
            plan["key_questions"] = [query]
        target = plan.get("target", query)
        if not isinstance(target, str):
            target = query
        key_questions = plan.get("key_questions") or [query]
        ctx["structure"] = [str(s)[:90] for s in (plan.get("structure") or [])
                           if isinstance(s, (str, int)) and str(s).strip()][:7]
        ctx["plan_context"] = ("RESEARCH TARGET: " + target +
                               "\nKEY QUESTIONS: " + _json.dumps(key_questions[:6], ensure_ascii=False))
        ctx["gates"]["A"] = "passed" if not failed else "degraded (fallback plan)"
        target_words = set(re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9\-]{4,}", (target + " " + query).lower()))
        log.info("deep_research: wave I plan ready areas=%d json_failed=%s",
                 len(plan.get("areas") or []), failed)

        # Phase 3.5 (v4): уточняющий раунд (только standard/deep, 1 раз)
        if skip_gates:
            self._mark(ctx, "clarify")
            clar = None
        else:
            clar = await self._clarify_gate(request, user_dict, query, plan, ctx, emit, mode)
        if clar is not None:
            return clar, None

        # Phase 3.6 (v5): план пользователю на утверждение (до траты бюджета, 1 раз)
        if str(getattr(self.cfg, "plan_review", "auto")).lower() == "auto" \
                and mode in ("standard", "deep") and not ctx.get("plan_marker_present") \
                and not skip_gates:
            await self._status(emit, "Жду подтверждения плана")
            log.info("deep_research: plan review requested mode=%s", mode)
            return PlanReview(plan, mode, budget), None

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
        self._mark(ctx, "wave1")
        hits = await self._search_round(request, user_dict, core_queries, ctx, emit, "wave1")
        ranked = self._rank(hits, target_words, ctx)
        await self._fetch_and_extract(request, user_dict, ranked, ctx, emit, "core")

        # Phase 7 iterative: one gap round within budget (standard/deep)
        if mode != "quick" and ctx["search_rounds"] < ctx["round_cap"] and not guard("iter"):
            await self._status(emit, "Добираю пробелы: новые запросы")
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("planner"),
                [{"role": "system", "content": "Given the ledger, propose up to 3 NEW targeted queries "
                  "(different perspectives than before, incl. one falsification). Reply ONLY JSON "
                  '{"queries":["..."]}'}] +
                [{"role": "user", "content": ctx["plan_context"] + "\nLEDGER: " +
                  _json.dumps([{"claim": r.get("claim", "")[:120], "tier": r.get("tier"), "url": r.get("url")}
                               for r in ctx["ledger"]][:40], ensure_ascii=False)}],
                fallback={"queries": []}, max_tokens=400)
            extra = [q for q in (parsed.get("queries") or []) if isinstance(q, str) and q.strip()][:3]
            if failed:
                ctx["json_failures"] += 1
            if extra:
                hits2 = await self._search_round(request, user_dict, extra, ctx, emit, "wave1-gap")
                ranked2 = self._rank(hits2, target_words, ctx)
                await self._fetch_and_extract(request, user_dict, ranked2, ctx, emit, "wave1-gap")

        # Phase 7.5 (v5): «claim ↔ quote» адjudication перед fact-check
        if not guard("support"):
            await self._support_pass(request, user_dict, ctx, emit)

        # Phase 8-9: contradiction / fact-check pass
        await self._status(emit, "Проверяю факты и противоречия")
        self._mark(ctx, "factcheck")
        rows_json = _json.dumps([{"row_id": r["id"], "claim": r.get("claim", "")[:200],
                                 "tier": r.get("tier"), "confidence": r.get("confidence"),
                                 "url": r.get("url")}
                                for r in ctx["ledger"] if r.get("tier") != "REJECTED"][:60], ensure_ascii=False)
        parsed, failed = await self._llm_json(
            request, user_dict, self._model_for("critic"),
            [{"role": "system", "content": self.P_FACTCHECK},
             {"role": "user", "content": ctx["plan_context"] + "\nROWS: " + rows_json + "\n\nReturn AT MOST 6 issues, most severe first; empty list if none."}],
            fallback={"issues": []}, max_tokens=1200)
        if failed:
            ctx["json_failures"] += 1
            ctx["gaps"].append("проверка фактов сорвалась (формат ответа модели) — факты ограничены уровнем «утверждение»")
            ctx["factcheck_summary"] = "JSON failed → conservative"
        else:
            ctx["factcheck_summary"] = self._apply_factcheck(ctx, parsed.get("issues") or [])
            ctx["gates"]["E"] = "passed"
        ctx["gates"]["B"] = "passed" if any(r["tag"] == "core" for r in ctx["ledger"]) else "gap-documented"
        ctx["gates"]["C"] = "passed" if ctx["fetch_count"] > 0 else "no fetched evidence"
        ctx["gates"]["D"] = "passed" if not failed else "degraded"
        self._mark(ctx, "factcheck")
        log.info("deep_research: wave I end ledger=%d fetches=%d/%d rounds=%d factcheck=%s",
                 len(ctx["ledger"]), ctx["fetch_count"], ctx["fetch_cap"],
                 ctx["search_rounds"], ctx["factcheck_summary"])
        await self._status(emit, f"Планово собрано фактов: {len(ctx['ledger'])} fetches={ctx['fetch_count']}")

        # ---------------- Wave II -----------------------------------------
        if mode != "quick" and not guard("wave2") and ctx["search_rounds"] < ctx["round_cap"]:
            await self._status(emit, "Второй заход: смежные области")
            log.info("deep_research: wave II start (rounds=%d/%d areas_budget=%d)",
                     ctx["search_rounds"], ctx["round_cap"], budget["areas"])
            self._mark(ctx, "wave2")
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("planner"),
                [{"role": "system", "content": self.P_ADJACENT.replace("MAX_HINT", str(budget["areas"]))},
                 {"role": "user", "content": ctx["plan_context"] + "\nGAPS: " + _json.dumps(ctx["gaps"][:10], ensure_ascii=False) +
                  "\nLEDGER CLAIMS: " + rows_json[:4000]}],
                fallback={"areas": []}, max_tokens=1000)
            if failed:
                ctx["json_failures"] += 1
            areas = (parsed.get("areas") or [])[:budget["areas"]]
            areas = [a for a in areas if isinstance(a, dict) and a.get("queries")]

            # предвыделение раундов и fetch-слотов СИНХРОННО, до диспатча
            planned = []
            for a in areas:
                aq = [q for q in (a.get("queries") or [])[:AREA_MINI_QUERIES[1]]
                      if isinstance(q, str) and q.strip()][:AREA_MINI_QUERIES[1]]
                if not aq:
                    continue
                if ctx["search_rounds"] + 1 > ctx["round_cap"]:
                    ctx["gaps"].append(f"бюджет исчерпан, смежная область пропущена: {str(a.get('objective',''))[:80]}")
                    continue
                ctx["search_rounds"] += 1  # раунд зарезервирован
                planned.append((a, aq))
            # общий волновой fetch-бюджет: не больше остатка cap и AREA_MINI_FETCHES*областей
            wave_cap = min(ctx["fetch_cap"] - ctx["fetch_count"],
                           AREA_MINI_FETCHES * max(1, len(planned)))
            wave_slots = []  # предвыделенные url'ы (синхронно)

            async def area_cycle(a, aq):
                nonlocal wave_slots
                if guard("wave2"):
                    ctx["gaps"].append(f"не хватило времени, смежная область пропущена: {str(a.get('objective',''))[:80]}")
                    return
                hits = await self._search_round(request, user_dict, aq, ctx, emit, "wave2")
                ranked = self._rank(hits, target_words, ctx)
                # синхронный предвыдел слотов этой области (event loop не переключается)
                my_urls = []
                for _score, link, _h in ranked:
                    if len(my_urls) >= AREA_MINI_FETCHES:
                        break
                    if link in ctx["fetched"]:
                        my_urls.append(link)
                        continue
                    if ctx["fetch_count"] >= ctx["fetch_cap"] or \
                            sum(1 for _ in wave_slots) >= wave_cap:
                        break
                    wave_slots.append(link)  # предвыделение слота до диспатча
                    my_urls.append(link)
                fetched_pages = []
                sem = ctx["sem"]

                async def grab(u):
                    async with sem:
                        try:
                            text, _stored = await self._fetch(request, u, ctx)
                        except Exception:
                            log.exception("deep_research: wave2 fetch crashed %s", self._url_host(u))
                            text = None
                    return u, text

                got = await asyncio.gather(*(grab(u) for u in my_urls if u not in ctx["fetched"]),
                                           return_exceptions=True)
                from urllib.parse import urlparse
                for item in got:
                    if isinstance(item, BaseException):
                        log.exception("deep_research: wave2 fetch task failed: %s", repr(item)[:160])
                        continue
                    u, text = item
                    if text:
                        ctx["domains"][urlparse(u).hostname or ""] = \
                            ctx["domains"].get(urlparse(u).hostname or "", 0) + 1
                        fetched_pages.append((u, text[:6000]))
                for u in my_urls:
                    if u in ctx["fetched"] and all(u != fp[0] for fp in fetched_pages):
                        fetched_pages.append((u, ctx["fetched"][u][:6000]))
                before = len(ctx["ledger"])
                if fetched_pages:
                    batches = [fetched_pages[i:i + 3] for i in range(0, len(fetched_pages), 3)]

                    async def extract_b(b):
                        prompt = ctx["plan_context"] + "\n\nPAGES:\n" + \
                            "\n---\n".join(f"URL: {u}\nTEXT: {t}" for u, t in b)
                        return await self._llm_json(
                            request, user_dict, self._model_for("cheap"),
                            [{"role": "system", "content": self.P_EXTRACT},
                             {"role": "user", "content": prompt}],
                            fallback={"rows": []}, max_tokens=3200)

                    async def extract_guarded(b):
                        async with sem:
                            return await extract_b(b)

                    outs = await asyncio.gather(*(extract_guarded(b) for b in batches),
                                                return_exceptions=True)
                    for out in outs:
                        if isinstance(out, BaseException):
                            log.exception("deep_research: wave2 extraction failed: %s", repr(out)[:160])
                            continue
                        parsed2, failed2 = out
                        if failed2:
                            ctx["json_failures"] += 1
                        fmap2 = {_norm_url(u): u for u in ctx["fetched"]}
                        for r in (parsed2.get("rows") or []):
                            cu2 = fmap2.get(_norm_url(r.get("url") or ""))
                            if cu2 is None:
                                continue
                            r["url"] = cu2
                            r["id"] = len(ctx["ledger"])
                            r["tag"] = "adjacent"
                            ctx["ledger"].append(r)
                added = len(ctx["ledger"]) - before
                # mini fact-check per area (Pass 2)
                if added:
                    adj_rows = _json.dumps([{"row_id": r["id"], "claim": r.get("claim", "")[:160],
                                            "tier": r.get("tier"), "url": r.get("url")}
                                           for r in ctx["ledger"] if r.get("tag") == "adjacent"][-12:], ensure_ascii=False)
                    parsed3, failed3 = await self._llm_json(
                        request, user_dict, self._model_for("critic"),
                        [{"role": "system", "content": "Mini-critique of an adjacent area (5 checks: relevance "
                          "trace to " + str(a.get("relevance_trace", ""))[:160] + "; no single-source load-bearing; "
                          "no overclaiming vs tier; recency; citations match. Reply ONLY JSON: "
                          '{"issues":[{"row_id":0,"problem":"...","action":"keep|downgrade|drop"}]}'},
                         {"role": "user", "content": adj_rows}],
                        fallback={"issues": []}, max_tokens=600)
                    if failed3:
                        ctx["json_failures"] += 1
                    else:
                        self._apply_factcheck(ctx, parsed3.get("issues") or [])
                log.info("deep_research: wave2 area done objective=%r new_rows=%d",
                         str(a.get("objective", ""))[:60], added)

            area_results = await asyncio.gather(*(area_cycle(a, aq) for a, aq in planned),
                                                return_exceptions=True)
            for r in area_results:
                if isinstance(r, BaseException):
                    log.exception("deep_research: wave2 area cycle crashed: %s", repr(r)[:200])
            self._mark(ctx, "wave2")
            log.info("deep_research: wave II end areas=%d ledger=%d fetches=%d/%d rounds=%d/%d",
                     len(planned), len(ctx["ledger"]), ctx["fetch_count"],
                     ctx["fetch_cap"], ctx["search_rounds"], ctx["round_cap"])
            await self._status(emit, f"wave II done: ledger={len(ctx['ledger'])}")

        # ---------------- Wave III ----------------------------------------
        log.info("deep_research: wave III start ledger=%d", len(ctx["ledger"]))
        await self._status(emit, "Пишу финальный отчёт")
        if ctx["json_failures"]:
            ctx["gaps"].append(f"сбоев формата модели: {ctx['json_failures']} — связанные факты понижены в уверенности")
        sources, fetched_json = self._report_sources(ctx)
        sources_list = [r["url"] for r in ctx["ledger"]
                        if r.get("tier") != "REJECTED" and r.get("url")
                        and r["url"] in ctx["fetched"]]
        seen_urls, ordered_sources = set(), []
        for u in sources_list:
            if u not in seen_urls:
                seen_urls.add(u)
                ordered_sources.append(u)
        sources_list = ordered_sources
        self._mark(ctx, "synth")
        ledger_json = _json.dumps([{"claim": r.get("claim", "")[:220], "quote": r.get("quote", "")[:160],
                                   "url": r.get("url"), "tier": r.get("tier"),
                                   "confidence": r.get("confidence"), "tag": r.get("tag"),
                                   "support": r.get("support", "")}
                                  for r in ctx["ledger"] if r.get("tier") != "REJECTED"][:120], ensure_ascii=False)
        _depth_extra = ""
        if mode == "deep":
            # rc7e: user 01.12 — deep-отчёт выглядел как обычный ответ.
            # Требование полноценной статьи при том же JSON-контракте.
            _depth_extra = (
                " DEPTH MODE: the report must read like a complete expert "
                "article, not a short answer: for EACH research area write 2-4 "
                "substantive paragraphs of flowing prose built from ledger "
                "facts (dates, numbers, names — only from the ledger); total "
                "length target 1300-2000 words; prefer prose over bullet "
                "lists (bullets only for genuinely enumerative material); "
                "keep the section order from the instructions above.\n")
        _struct = ctx.get("structure") or []
        _ru = lang == "ru"
        _h1 = "Прямой ответ" if _ru else "Direct answer"
        _h2 = "Противоречия и ограничения" if _ru else "Contradictions & Limitations"
        _h3 = "Нерешённые вопросы" if _ru else "Unresolved Questions"
        if _struct:
            _struct_txt = ("Structure: every section of the report must be a "
                "markdown '## ' heading (never a bare line), with heading text in "
                "the report language. Order: 1) '## " + _h1 + "' (2-4 sentences); "
                "2) then EXACTLY these sections, in this order, as '## ' headings: "
                + " | ".join(_struct) + ". Merge or rename a section only if the "
                "evidence cannot support it. 3) '## " + _h2 + "', 4) '## " + _h3
                + "', 5) a numbered source list (only URLs marked fetched, with "
                "what each was used for). ")
        else:
            _struct_txt = ("Structure: every section must be a markdown '## ' "
                "heading, heading text in the report language. "
                "1) direct answer first (2-4 sentences), "
                "2) key findings, 3) adjacent context in its own subsections if "
                "present, 4) detailed investigation by area (not by source), "
                "5) '## " + _h2 + "', 6) conclusions (nothing not established "
                "above), 7) recommendations ONLY if the question asked for them, "
                "tagged [recommendation], 8) '## " + _h3 + "', 9) numbered source "
                "list (only URLs marked fetched, with what each was used for). ")
        _fmt = ("Formatting: first line of the report is an H1 title "
            "'# <report title>' reflecting the question; the direct answer goes "
            "in a '> ' blockquote; key terms, dates and decision-critical numbers "
            "are **bold**; use bulleted/numbered lists for criteria, steps and "
            "checklists and a markdown table when comparing 3+ items or "
            "tabular parameters; paragraphs of 2-5 sentences, no walls of text; "
            "no emoji. ")
        synth_prompt = (self.P_SYNTH.replace("{LANG}", "Russian" if lang == "ru" else "English").replace("{STRUCT}", _struct_txt + _fmt) +
                        _depth_extra +
                        "\n\nORIGINAL QUESTION: " + query[:1200] +
                        "\nUSER DOCUMENTS (PRIMARY EVIDENCE: every asked "
                        "parameter must come from these texts when present; "
                        "cite them inline as [файл: <filename>]; the web "
                        "ledger is ONLY for norm comparison): " +
                        (ctx.get("docs") or "none") +
                        "\nRESEARCH TARGET: " + target +
                        "\nLEDGER: " + ledger_json +
                        "\nFETCHED URLS (only these may be cited): " + fetched_json +
                        "\nREJECTED/UNREAD SOURCES (mention as limitations): " +
                        _json.dumps([r["reason"] for r in ctx["rejected"]][:10], ensure_ascii=False) +
                        "\nDOCUMENTED GAPS (list under Unresolved): " +
                        _json.dumps(list(dict.fromkeys(ctx["gaps"]))[:12], ensure_ascii=False))
        synth_msgs = [
            {"role": "system", "content": synth_prompt.split("\n\nORIGINAL QUESTION")[0]},
            {"role": "user", "content": "ORIGINAL QUESTION" + synth_prompt.split("\n\nORIGINAL QUESTION", 1)[1]}]
        # v5.1 rc5: gpt-oss-120b на больших промптах стабильно не успевает в
        # 90-секундный общий таймаут (наблюдение: 3x90с ретраев и fallback-отчёт).
        # Синтез получает длинный один шанс, затем быстрый ретрай на M_MID.
        # rc7: json_mode — единственный надёжный «лекарь» от monologue-dump у
        # gpt-oss (наблюдение 01.12: 120b слил весь бюджет 4000 в англ. план и
        # выдал только заголовок отчёта). Разбор — _parse_synth.
        # v5.2.3: фикс «рукописного финала». Наблюдение 09.12 (чат 3dab60e7):
        # генерация deep-отчёта >240с => фикс. 240/180/150 не давали никому
        # дописать отчёт, а вторая очередь дублировала main (main==M_MID) —
        # три timeout и «сборка без LLM-синтеза», финал вырывали вручную
        # подсказкой OWUI. Теперь synth получает реально оставшийся wall-clock
        # (кап 600с, резерв на критика/цитаты), дубль той же модели пропускается.
        def _synth_timeout(reserve):
            left = self.cfg.wall_clock_seconds - (_time.time() - ctx["t0"])
            return int(max(120, min(600, left - reserve)))
        report = self._parse_synth(await self._llm(
            request, user_dict, self.cfg.main_model, synth_msgs,
            json_mode=True, temperature=0.3,
            max_tokens=8000 if mode == "deep" else 6000,
            effort="",  # rc7g: thinking на синтезе = x8 latency при том же
                        # качестве (bench 01.12: 35s/43cites vs 270s/timeout)
            timeout_s=_synth_timeout(360), attempts=1))
        if report is None and M_MID != self.cfg.main_model:
            log.warning("deep_research: synth slow/failed on %s — retry on %s",
                        self.cfg.main_model, M_MID)
            report = self._parse_synth(await self._llm(
                request, user_dict, M_MID, synth_msgs,
                json_mode=True, temperature=0.3, max_tokens=6000,
                effort="", timeout_s=_synth_timeout(240), attempts=1))
        if report is None:
            # rc7d: 01.12 чат 4cca0375 — аккаунтный потолок 9router (8 conc)
            # выключил и main, и M_MID подряд (503) → механическая сборка с
            # сырыми английскими строками. Третья очередь — дешёвая модель:
            # шанс пройти после восстановления лимита + короче промпт не нужен,
            # тот же JSON-контракт. v5.2.3: 150с для 27b-генерации было мало —
            # тоже динамический таймаут.
            log.warning("deep_research: synth failed on %s — last try on %s",
                        self.cfg.main_model, self.cfg.cheap_model)
            report = self._parse_synth(await self._llm(
                request, user_dict, self.cfg.cheap_model, synth_msgs,
                json_mode=True, temperature=0.3, max_tokens=6000,
                effort="", timeout_s=_synth_timeout(120), attempts=1))
        self._mark(ctx, "synth")
        if report and re.search(
                r"memory[-_]context|System note|User Representation|"
                r"Explicit Observations", report, re.I):
            log.warning("nd_router DR: synthesis regurgitated prompt context "
                        "— discarded, using mechanical assembly")
            report = None
        if report is None:
            # never hard-fail: assemble a minimal honest report from the ledger
            report = self._fallback_report(target, ctx, sources, lang)
            if ctx.get("docs"):
                report += ("\n\n## Документы пользователя (выдержки)\n"
                           + ctx["docs"][:14000])
        ctx["gates"]["F"] = "passed" if ctx["ledger"] else "no ledger"

        # Pass 3 critic + gap-fill loop
        findings = []
        remaining = []
        self._mark(ctx, "critic")
        if mode == "quick":
            # single checklist read, no gap-fill queries
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("critic"),
                [{"role": "system", "content": self.P_CRITIC},
                 {"role": "user", "content": "DRAFT:\n" + report[:9000] + "\n\nReturn AT MOST 6 findings, most severe first; empty list if none."}],
                fallback={"findings": []}, max_tokens=900)
            if failed:
                ctx["json_failures"] += 1
            findings = [f for f in (parsed.get("findings") or []) if isinstance(f, dict)]
            remaining = [f for f in findings if f.get("severity") in ("blocker", "major")]
            for f in remaining:
                ctx["gaps"].append(f"не решено ({f.get('severity')}): {str(f.get('problem', ''))[:100]}")
            ctx["loop_line"] = f"critic loop: {len(findings)} findings, 0 fixed, 0 downgraded (quick: checklist read only)"
        else:
            parsed, failed = await self._llm_json(
                request, user_dict, self._model_for("critic"),
                [{"role": "system", "content": self.P_CRITIC},
                 {"role": "user", "content": "DRAFT:\n" + report[:9000] + "\n\nReturn AT MOST 6 findings, most severe first; empty list if none."}],
                fallback={"findings": []}, max_tokens=1200)
            if failed:
                ctx["json_failures"] += 1
                ctx["gaps"].append("critic JSON failed — report shipped with explicit unreviewed caveat (major)")
            findings = [f for f in (parsed.get("findings") or []) if isinstance(f, dict)]
            fixed = downgraded = 0
            remaining = [f for f in findings if f.get("severity") in ("blocker", "major")]
            log.info("deep_research: critic findings=%d blocker/major=%d",
                     len(findings), len(remaining))
            rounds = 0
            q_budget = budget["gapfill_queries"] if self.cfg.enable_gap_fill else 0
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
                         {"role": "user", "content": "Finding: " + _json.dumps(f, ensure_ascii=False)[:600]}],
                        fallback={"queries": []}, max_tokens=200)
                    gq = [q for q in (parsedq.get("queries") or []) if isinstance(q, str) and q.strip()][:2]
                    if fq:
                        ctx["json_failures"] += 1
                    if not gq:
                        continue
                    q_budget -= len(gq)
                    hits = await self._search_round(request, user_dict, gq, ctx, emit, "gapfill")
                    ranked = self._rank(hits, target_words, ctx)
                    await self._fetch_and_extract(request, user_dict, ranked, ctx, emit, "gapfill")
                if len(ctx["ledger"]) == new_rows_before:
                    break  # nothing new gained; stop loop
                # re-check only affected findings
                parsed2, f2 = await self._llm_json(
                    request, user_dict, self._model_for("critic"),
                    [{"role": "system", "content": self.P_RECHECK},
                     {"role": "user", "content": "FINDINGS: " + _json.dumps(remaining, ensure_ascii=False)[:2500] +
                      "\nNEW ROWS: " + _json.dumps([{"claim": r.get("claim", "")[:160], "url": r.get("url")}
                                                   for r in ctx["ledger"][new_rows_before:][:20]], ensure_ascii=False)}],
                    fallback={"resolutions": []}, max_tokens=500)
                if f2:
                    ctx["json_failures"] += 1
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
                ctx["gaps"].append(f"не решено ({f.get('severity')}): {str(f.get('problem', ''))[:100]}")
            ctx["loop_line"] = f"critic loop: {len(findings)} findings, {fixed} fixed, {downgraded} downgraded"
        ctx["gates"]["G"] = "passed" if not remaining else f"partial — {len(remaining)} blocker/major in Unresolved"
        self._mark(ctx, "critic")

        # v4: citation pass (после синтеза/критика, до футера)
        report = await self._citation_pass(request, user_dict, report, sources_list, ctx, lang)

        # footer: gates block + loop line + verified-through + метрики v4
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        gates_block = "\n".join(
            f"- Gate {k}: {ctx['gates'][k]}" + ("" if k != "E" else f" ({ctx['factcheck_summary']})")
            for k in "ABCDEFG")
        if mode == "quick":
            gates_block = gates_block.replace("Gate B: skipped", "Gate B: n/a (quick)").replace(
                "Gate D: skipped", "Gate D: n/a (quick)")
        for name, t in list(self._phase_marks.items()):  # незакрытые фазы не считаем
            self.phases.setdefault(name, round(_time.time() - t, 1))
        timing = ", ".join(f"{k}={v}s" for k, v in self.phases.items())
        footer = (f"\n\n---\nverified through {today} | mode={mode} | searches={ctx['search_rounds']} "
                  f"fetches={ctx['fetch_count']} ledger={len(ctx['ledger'])}\n{ctx['loop_line']}\n"
                  f"{ctx['citation_line']}\n{ctx.get('support_line', '')}\n"
                  f"timing: {timing}\ntokens: {self.usage_tokens}\n"
                  f"sources: {len({r['url'] for r in ctx['ledger'] if r.get('tier') != 'REJECTED' and r.get('url')})} fetched\n"
                  f"{gates_block}")
        if not ctx["search_tool_available"]:
            footer += "\nWARNING: search backend unavailable — all factual claims UNVERIFIED."
        total = round(_time.time() - ctx["t0"], 1)
        log.info("deep_research: done mode=%s total=%.1fs ledger=%d tokens=%d "
                 "citation_stripped=%r", mode, total, len(ctx["ledger"]),
                 self.usage_tokens, ctx["citation_line"])
        await self._status(emit, f"done: {total}s | ledger={len(ctx['ledger'])} | tokens={self.usage_tokens}")
        # v5.1 rc6c: компактный блок источников — часть отчёта (не отладочный
        # футер): LLM-синтез не обязан сам перечислять URL, а без них отчёт
        # непроверяем. Формат [n] url совпадает с host_line-форматом
        # _citation_pass (его собственные проходы такие строки не трогают).
        _seen, _urls = set(), []
        for u in sources_list:
            if u and u not in _seen:
                _seen.add(u)
                _urls.append(u)
        if _urls:
            _h = "Источники" if lang == "ru" else "Sources"
            report += ("\n\n## " + _h + "\n"
                       + "\n".join(f"[{i}] {u}" for i, u in enumerate(_urls[:20], 1)))
        # v5.1 rc5: служебный футер (gates/timing/tokens) — только по valve
        # dr_debug_footer; пользователю отдаём чистый отчёт.
        if getattr(self.cfg, "debug_footer", False):
            return report + footer, None
        return report, None

    def _fallback_report(self, target, ctx, sources, lang) -> str:
        rows = [r for r in ctx["ledger"] if r.get("tier") != "REJECTED"]
        head = ("# Отчёт (сборка без LLM-синтеза)" if lang == "ru" else "# Report (assembled without synthesis model)")
        # rc5: человекочитаемые уровни вместо сырых [CLAIM/low]-токенов
        tier_ru = {"FACT": "факт", "CLAIM": "утверждение",
                   "INTERPRETATION": "мнение источника", "HYPOTHESIS": "гипотеза"}
        conf_ru = {"high": "высокая", "medium": "средняя", "low": "низкая"}
        _ord = ["FACT", "CLAIM", "INTERPRETATION", "HYPOTHESIS"]
        _cf = {"high": 0, "medium": 1, "low": 2}
        rows.sort(key=lambda r: (_ord.index(r["tier"]) if r.get("tier") in _ord else 9,
                                 _cf.get(r.get("confidence"), 3)))
        if lang == "ru":
            body = "\n".join(
                f"- **{tier_ru.get(r.get('tier'), 'утверждение')}** "
                f"(уверенность: {conf_ru.get(r.get('confidence'), 'неизвестная')}) — "
                f"{r.get('claim','')} ([источник]({r.get('url','')}))"
                for r in rows[:60])
        else:
            body = "\n".join(f"- [{r.get('tier')}/{r.get('confidence')}] {r.get('claim','')} ({r.get('url')})"
                             for r in rows[:60])
        gaps = "\n".join(f"- {g}" for g in dict.fromkeys(ctx["gaps"]))
        label = ("Пробелы" if lang == "ru" else "Documented gaps")
        tgt = ("Цель" if lang == "ru" else "Target")
        src = ("Источники" if lang == "ru" else "Sources")
        return (f"{head}\n\n**{tgt}:** {target}\n\n{body or '(нет подтверждённых фактов)'}\n\n"
                f"## {label}\n{gaps}\n\n## {src}\n{sources}")


class ManifoldPipe:
    """Авто Режим v0.2.0 — manifold-пайп роутера OWUI.

    Модуль id остаётся 'nd_router_pipe'. DR вызывается напрямую встроенным
    движком DeepResearchEngine — никаких function-to-function вызовов и
    поиска пайпа-соседа в реестре функций OWUI."""

    id = "nd_router_pipe"
    name = "Авто Режим"

    class Valves(BaseModel):
        enable_decisions: bool = True
        enable_honcho: bool = True
        enable_search: bool = True
        enable_distill: bool = True
        search_budget_month: int = Field(
            default=24,
            description="Квота веб-поисков на календарный месяц (ключ YYYY-MM).")
        search_budget_day: int | None = Field(
            default=None,
            description="LEGACY (переименован в search_budget_month): читается "
                        "как fallback, если search_budget_month не задавался.")
        default_mode: str = "auto"
        enable_deep_research: bool = Field(
            default=True,
            description="Маршрутировать тяжёлый research внутрь встроенного Deep Research.")
        dr_trigger_depth: str = Field(
            default="medium",
            description="Порог авто-маршрута в DR: heavy | medium | off.",
            json_schema_extra={"input": {"type": "select",
                                         "options": ["heavy", "medium", "off"]}})
        dr_timeout: int = Field(default=1500,
                                description="Таймаут Deep Research, сек; по истечении — ответ обычным путём.")
        # --- v4: встроенный движок Deep Research ---
        dr_main_model: str = Field(
            default="nd/qwen3.6-35b-a3b",
            description="Модель DR для синтеза отчёта (model id, который умеет звать OWUI).")
        dr_cheap_model: str = Field(
            default="nd/qwen3.8-27b",
            description="Модель DR для classify/plan/extract/factcheck/clarify/citation.")
        dr_concurrency: int = Field(
            default=4, ge=2, le=8,
            description="Параллельность DR: поиск/чтение/экстракция в волнах I/II (кламп 2..8).")
        dr_clarify: str = Field(
            default="off",
            description="Уточняющий раунд DR: auto — cheap-модель решает (standard/deep); "
                        "off — никогда не спрашивать.",
            json_schema_extra={"input": {"type": "select",
                                         "options": ["auto", "off"]}})
        dr_plan_review: str = Field(
            default="auto",
            description="v5: показать план исследования пользователю до траты бюджета "
                        "(только standard/deep, 1 раунд): auto | off.",
            json_schema_extra={"input": {"type": "select",
                                         "options": ["auto", "off"]}})
        dr_native_cards: str = Field(
            default="auto",
            description="v5.1: нативные OWUI-карточки (ask_user) для подтверждения "
                        "плана и уточняющего раунда: auto | off. Без socket-сессии "
                        "(API-вызов) — автоматически текстовый фолбэк.",
            json_schema_extra={"input": {"type": "select",
                                         "options": ["auto", "off"]}})
        dr_thinking: str = Field(
            default="medium",
            description="v5: reasoning_effort для синтеза и критика DR (аналог thinking): "
                        "off | low | medium | high.",
            json_schema_extra={"input": {"type": "select",
                                         "options": ["off", "low", "medium", "high"]}})
        dr_llm_timeout: int = Field(default=90,
                                    description="Таймаут одного LLM-вызова DR, сек (с одним ретраем).")
        dr_debug_footer: bool = Field(
            default=False,
            description="Показывать в отчёте служебный футер (timing, tokens, gates, "
                        "support/citation pass). По умолчанию выключен — для отладки.")
        dr_wall_clock_seconds: int = Field(
            default=1020,
            description="Общий бюджет DR, сек; при исчерпании — отчёт тем, что собрано.")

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

    async def pipes(self):
        return [
            {"id": "auto", "name": " · авто"},
            {"id": "chat", "name": " · чат (fast)"},
            {"id": "code", "name": " · код (27b)"},
            {"id": "math", "name": " · математика"},
            {"id": "research", "name": " · ресёрч (deep)"},
            {"id": "health", "name": " · здоровье"},
            {"id": "nosearch", "name": " · без поиска"},
        ]

    # ------- valve helpers -------

    def _budget(self):
        """Квота поиска на календарный месяц. Legacy search_budget_day —
        fallback, если search_budget_month явно не сохранялся."""
        v = self.valves
        try:
            set_fields = set(getattr(v, "model_fields_set", None) or [])
        except Exception:
            log.exception("nd_router: model_fields_set unavailable")
            set_fields = {"search_budget_month"}
        month = getattr(v, "search_budget_month", None)
        if month and ("search_budget_month" in set_fields or "search_budget_day" not in set_fields):
            try:
                return max(1, int(month))
            except Exception:
                log.exception("nd_router: bad search_budget_month %r", month)
        legacy = getattr(v, "search_budget_day", None)
        if legacy:
            try:
                log.info("nd_router: using legacy search_budget_day=%s as monthly budget "
                         "(переименован в search_budget_month)", legacy)
                return max(1, int(legacy))
            except Exception:
                log.exception("nd_router: bad legacy search_budget_day %r", legacy)
        return 24

    def _dr_cfg(self):
        """Конфиг встроенного движка DR из valves роутера (с фоллбэками дефолтов)."""
        v = self.valves

        def _i(name, default):
            try:
                return int(getattr(v, name, None) or default)
            except Exception:
                log.exception("nd_router: bad valve %s", name)
                return default

        return SimpleNamespace(
            main_model=str(getattr(v, "dr_main_model", "") or "nd/gpt-oss-120b"),
            cheap_model=str(getattr(v, "dr_cheap_model", "") or "nd/gpt-oss-20b"),
            concurrency=_i("dr_concurrency", 3),
            clarify=str(getattr(v, "dr_clarify", "auto") or "auto").lower(),
            plan_review=str(getattr(v, "dr_plan_review", "auto") or "auto").lower(),
            thinking=str(getattr(v, "dr_thinking", "medium") or "medium").lower(),
            llm_timeout=_i("dr_llm_timeout", 90),
            debug_footer=bool(getattr(v, "dr_debug_footer", False)),
            wall_clock_seconds=_i("dr_wall_clock_seconds", 1020),
            report_language="auto",
            enable_gap_fill=True,
            max_fetches_quick=4,
            max_fetches_standard=15,
            max_fetches_deep=30,
        )

    # ------- собственный движок OWUI: поиск и чтение страниц -------

    async def _owui_search(self, request, user_dict, query, count):
        if request is None:
            return []
        try:
            from open_webui.models.config import Config
            from open_webui.routers.retrieval import search_web
            from open_webui.models.users import UserModel
        except Exception as e:
            log.exception("nd_router: search imports unavailable")
            await self._status(None, f"search import fail {type(e).__name__}")
            return []
        try:
            engine = await Config.get("web.search.engine")
        except Exception:
            log.exception("nd_router: Config.get(web.search.engine) failed")
            engine = None
        if not engine:
            return []
        try:
            user = UserModel(**user_dict) if user_dict else None
        except Exception:
            log.exception("nd_router: UserModel build failed")
            user = None
        try:
            results = await asyncio.wait_for(
                search_web(request, engine, query, user), timeout=SEARCH_TIMEOUT + 20)
        except Exception:
            log.exception("nd_router: search_web failed (query dropped)")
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
            log.exception("nd_router: get_content_from_url import failed")
            return []

        async def one(u):
            if not self._url_ok(u):
                log.info("nd_router: read blocked by SSRF guard: host=%s",
                         u.split("/")[2] if "//" in u else "?")
                return None
            try:
                content, _links = await asyncio.wait_for(
                    get_content_from_url(request, u), timeout=READ_TIMEOUT)
                pc = (content or "").strip()
                return pc[:6000] if len(pc) > 500 else None
            except Exception:
                log.exception("nd_router: page read failed (host skipped)")
                return None

        chunks = await asyncio.gather(*[one(u) for u in urls[:3]])
        return [c for c in chunks if c][:3]

    # ------- Deep Research: прямой вызов встроенного движка (v4) -------

    async def _run_deep_research(self, query, dr_mode, __request__, __user__,
                                 emitter, body, skip_gates=False):
        cfg = self._dr_cfg()
        log.info("nd_router DR: invoking embedded engine mode=%s main=%s cheap=%s "
                 "conc=%s clarify=%s timeout=%s",
                 dr_mode, cfg.main_model, cfg.cheap_model, cfg.concurrency,
                 cfg.clarify, self.valves.dr_timeout)
        msgs = body.get("messages") or []
        last_assistant = ""
        for m in reversed(msgs):
            if m.get("role") == "assistant":
                c = m.get("content")
                if isinstance(c, list):
                    c = " ".join(p.get("text", "") for p in c
                                 if isinstance(p, dict) and p.get("type") == "text")
                last_assistant = c if isinstance(c, str) else ""
                break
        engine = DeepResearchEngine(__request__, cfg)
        # v5.2.4: тексты приложенных документов идут в движок ОТДЕЛЬНЫМ
        # аргументом (не в query): движок режет query фрагментами [:1200] во
        # всех промптах (классификация/clarify/synth), и вшитый в конец query
        # блок документов обрезался — synth заявлял «документы пусты»
        # (наблюдение 10.12, canary).
        docs = await _collect_doc_block(body, getattr(__user__, "id", None))
        result = await asyncio.wait_for(
            engine.run(query, dr_mode, emitter,
                       __user__ if isinstance(__user__, dict) else {},
                       history={"last_assistant": last_assistant,
                                "recent_assistants": _recent_assistant_blob(body)},
                       skip_gates=skip_gates, docs=docs),
            timeout=int(self.valves.dr_timeout or 540))
        if isinstance(result, ClarifyRequest):
            log.info("nd_router DR: clarify requested (%d questions)",
                     len(result.questions))
            return result
        if isinstance(result, PlanReview):
            log.info("nd_router DR: plan review requested mode=%s areas=%d",
                     result.mode, len(result.plan.get("areas") or []))
            return result
        report = result if isinstance(result, str) else ""
        log.info("nd_router DR: engine returned %s chars", len(report) if report else 0)
        rep = report.strip() if report else ""
        if rep:
            if "ledger=0" in rep or "sources: 0 fetched" in rep:
                log.warning("nd_router DR: report has zero usable sources — "
                            "abandoning DR, normal route instead")
                return None
            return rep
        log.warning("nd_router DR: empty/non-str report: %r", str(result)[:200])
        return None

    # ------- главный поток -------

    async def pipe(self, body: dict, __user__=None, __request__=None,
                   __chat_id__=None, __event_emitter__=None,
                   __event_call__=None, **kwargs):
        # rc7c: обе копии пайпа (prod nd-router + canary ndrouter_v51) висят
        # глобально и ОБОЕ обрабатывали каждый запрос — два DR-движка на один
        # вопрос, двойной расход бюджета и 429/503 на потолке аккаунта 9router
        # (01.12, чат 4cca0375). Пайп обрабатывает только «свою» модель: id
        # функции виден в имени импортированного OWUI модуля
        # (function_<id>_<uuid>). Чужие id из нашего же пространства имён —
        # сквозной pass-through; незнакомые модели (ручные API-вызовы) — как
        # раньше.
        try:
            _mod = str(self.__class__.__module__ or "")
            if _mod.startswith("function_"):
                _own = _mod[len("function_"):].rsplit("_", 1)[0]
                _mpfx = str(body.get("model") or "").rsplit(".", 1)[0]
                if _own and _mpfx in ("nd-router", "ndrouter_v51") \
                        and _mpfx != _own:
                    log.info("nd_router[%s]: request on model %r is not mine "
                             "— pass-through", _own, body.get("model"))
                    yield body
                    return
        except Exception:
            log.warning("nd_router: ownership guard failed open")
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
            # v5.2: явное исследовательское намерение пользователя важнее
            # малого судьи — он стабильно занижал «проведи исследование» до light
            if text and RESEARCH_INTENT_RE.search(text) and depth != "heavy":
                log.info("nd_router: research-intent override: depth %s -> heavy",
                         depth)
                depth = "heavy"
        elif mode in MANUAL:
            m = MANUAL[mode]
            domain, depth, fresh, personal = m["domain"], m["depth"], False, False
        else:
            domain, depth, fresh, personal = "chat", "light", False, False

        if fresh and depth == "light":
            depth = "medium"

        auth_hdr = (__request__.headers.get("authorization")
                    if __request__ is not None else None)

        # --- этап 2.5: маршрут в Deep Research (встроенный движок) ---
        trigger = str(getattr(self.valves, "dr_trigger_depth", "heavy")).lower()
        dr_enabled = bool(getattr(self.valves, "enable_deep_research", True)) and trigger != "off"
        # v5.2: health/analysis с тяжёлым запросом тоже идут в DR — «исследуй
        # мировые данные по здоровью ребёнка» это legit-DR, а не Q&A. Для них
        # обязателен дополнительный сигнал (явный запрос исследования или
        # свежесть данных), чтобы бытовые health-вопросы не улетали в DR.
        research_intent = bool(text and RESEARCH_INTENT_RE.search(text))
        deep_ok = (domain == "research" and (
            depth == "heavy" or (trigger == "medium" and depth == "medium"))) or (
            domain in ("health", "analysis") and depth == "heavy"
            and (research_intent or fresh)) or (
            domain not in ("chat", "code", "math") and depth == "heavy"
            and research_intent)
        want_dr = dr_pref == "on" or (dr_pref == "auto" and dr_enabled and deep_ok)
        # v5: ответ на план-бриф (подтверждение/правки) — явное DR-намерение,
        # не зависит от классификатора: «ок» само по себе light.
        plan_reply = bool(_last_assistant_has_plan(body) and _extract_drq(body)[0])
        if plan_reply:
            want_dr = True
        if want_dr and dr_pref != "on" and not dr_enabled and not plan_reply:
            want_dr = False
        if mode == "nosearch" and dr_pref != "on":
            # "без поиска" = без сети вообще: DR со своим бэкендом поиска тоже гасим
            want_dr = False
        log.info("nd_router DR gate: domain=%s depth=%s dr_pref=%s dr_enabled=%s "
                 "deep_ok=%s want_dr=%s (allow-reason=deep_research_gate, "
                 "deny-reason=%s)", domain, depth, dr_pref, dr_enabled,
                 deep_ok, want_dr, "none" if want_dr else
                 ("user_pref_off" if dr_pref == "off" else
                  "valve_off_or_trigger_off" if not dr_enabled else
                  "plan_reply" if plan_reply else
                  "not_deep_research"))
        if want_dr:
            await self._status(__event_emitter__,
                               f"🧭 {domain}/{depth} → 🚀 Deep Research ({dr_mode})")
            # v4 clarify: если ассистент заканчивался маркером уточнения —
            # склеиваем исходный запрос с ответом пользователя (1 раунд)
            dr_query = _last_user_full(body) or text or raw_text
            v5q, v5hint = _extract_drq(body)
            if v5q:
                # v5: это подтверждение/правки ПЛАНА — восстанавливаем исходный
                # запрос из скрытого DRQ-комментария и добавляем фидбек.
                if PLAN_OK_RE.search((dr_query or "").strip()):
                    dr_query = f"{v5q} | план подтверждён (без правок)"
                else:
                    dr_query = f"{v5q} | правки плана: {(dr_query or '')[:800]}"
                if v5hint in MODE_BUDGETS:
                    dr_mode = v5hint
                log.info("nd_router DR: plan feedback merged (q_len=%d mode=%s)",
                         len(v5q), dr_mode)
            elif _has_clarify_marker(body):
                prev_q = _prev_user_text(body)
                if prev_q and prev_q != dr_query:
                    dr_query = f"{prev_q} | уточнение: {dr_query}"
                    log.info("nd_router DR: clarify answer merged into query "
                             "(prev_q_len=%d answer_len=%d)", len(prev_q), len(dr_query))
            try:
                result = await self._run_deep_research(
                    dr_query, dr_mode, __request__, __user__,
                    __event_emitter__, body)
            except Exception:
                log.exception("nd_router DR failed")
                result = None
            if isinstance(result, ClarifyRequest):
                # v5.1: нативная карточка ask_user; отказ/таймаут/нет сессии —
                # точь-в-точь текстовый фолбэк v5 (вопросы + маркер в историю)
                card_ans = None
                if str(getattr(self.valves, "dr_native_cards", "auto")).lower() == "auto":
                    card_ans = await self._ask_card(__event_call__, [
                        {"id": "c%d" % (i + 1), "question": q,
                         "options": [
                             {"label": "Пропустить уточнение",
                              "description": "исследуй как есть"},
                             {"label": "Решай сам",
                              "description": "разумные допущения модели"}]}
                        for i, q in enumerate(result.questions)])
                if card_ans is not None:
                    def _clean(a):
                        a = (a or "").strip()
                        return "без уточнений" if (not a or "Пропустить" in a
                                                   or "Решай сам" in a) else a
                    merged = "; ".join(_clean(a) for a in card_ans)
                    await self._status(__event_emitter__,
                                       "\U0001F4AC уточнение получено — запускаю")
                    try:
                        cont = await self._run_deep_research(
                            "%s | уточнение: %s" % (dr_query, merged), dr_mode,
                            __request__, __user__, __event_emitter__, body,
                            skip_gates=True)
                    except Exception:
                        log.exception("nd_router DR: clarify-card continue failed")
                        cont = None
                    if cont:
                        async for chunk in self._emit_report(cont):
                            yield chunk
                        if honcho_on and text:
                            asyncio.create_task(asyncio.to_thread(
                                self._post_write, ws, peer,
                                (f"owui-{peer}-{__chat_id__}" if __chat_id__
                         else f"owui-{peer}-api-{_time.strftime('%Y%m%d')}"),
                                f"owui-{peer}-meta" if peer else None,
                                dr_query, cont, domain, depth, True,
                                "deep-research", personal, auth_hdr))
                        return
                    log.info("nd_router DR: clarify-card continue empty — "
                             "text fallback")
                qs = "\n".join(f"{i}. {q}" for i, q in enumerate(result.questions, 1))
                answer = ("Прежде чем запускать глубокое исследование, уточни пару "
                          "моментов:\n" + qs + "\n\n" + CLARIFY_MARKER)
                async for chunk in self._emit_report(answer):
                    yield chunk
                if honcho_on and text:
                    asyncio.create_task(asyncio.to_thread(
                        self._post_write, ws, peer,
                        (f"owui-{peer}-{__chat_id__}" if __chat_id__
                         else f"owui-{peer}-api-{_time.strftime('%Y%m%d')}"),
                        f"owui-{peer}-meta" if peer else None,
                        text, answer, domain, depth, False, "deep-research-clarify",
                        personal, auth_hdr))
                return
            if isinstance(result, PlanReview):
                # v5.1: карточка «Запускать/Поправить»; при её недоступности —
                # ровно текстовый flow v5 (подтверждение следующим сообщением)
                use_card = __event_call__ is not None and str(
                    getattr(self.valves, "dr_native_cards",
                            "auto")).lower() == "auto"
                answer = self._format_plan_brief(result, dr_query, dr_mode,
                                                 visible_marker=True)
                # rc7: в карточном режиме план НЕ идёт в контент — сообщение
                # резервируем за отчётом (иначе план+отчёт склеиваются в одно
                # сообщение). Краткий дайджест плана — в вопрос карточки.
                if use_card:
                    await self._status(__event_emitter__,
                                       "\U0001f5fa план готов — подтверди карточкой")
                else:
                    async for chunk in self._emit_report(answer, done=True):
                        yield chunk
                if honcho_on and text:
                    asyncio.create_task(asyncio.to_thread(
                        self._post_write, ws, peer,
                        (f"owui-{peer}-{__chat_id__}" if __chat_id__
                         else f"owui-{peer}-api-{_time.strftime('%Y%m%d')}"),
                        f"owui-{peer}-meta" if peer else None,
                        text, answer, domain, depth, False, "deep-research-plan",
                        personal, auth_hdr))
                if use_card:
                    _pl = result.plan or {}
                    _areas = "; ".join(
                        str(a.get("name") or a.get("objective") or "")
                        for a in (_pl.get("areas") or [])[:4]
                        if isinstance(a, dict)) or ""
                    _digest = "🗺 План: %s" % str(_pl.get("target") or "")[:120]
                    if _areas:
                        _digest += " · области: %s" % _areas[:180]
                    _digest += " · режим %s. Запускаем?" % (result.mode or "standard")
                    card_ans = await self._ask_card(__event_call__, [{
                        "id": "plan_run",
                        "question": _digest[:400],
                        "options": [
                            {"label": "\u2705 Запускать",
                             "description": "волны поиска и полный отчёт"},
                            {"label": "\u270F\uFE0F Хочу поправить",
                             "description": "напишу правки следующим сообщением"}]}],
                        timeout_ms=120000)
                    # rc7e: клик «Запускать» ИЛИ таймаут карточки (браузер не
                    # показал модалку — старое SPA/нет живой WS) — запускаем
                    # авто: план уже показан в чате, правки принимаются
                    # следующим сообщением. Явный «Хочу поправить» — ждём.
                    # rc7f: ответ карточки бывает None (нет живой WS) ИЛИ пустой
                    # строкой (WS есть, клика не было — resolve по таймауту).
                    # Любое «не ответа» = автозапуск; ждём только явное «править».
                    _c0 = ""
                    if card_ans:
                        _c0 = card_ans[0] if isinstance(card_ans, (list, tuple)) else str(card_ans)
                        _c0 = _c0 or ""
                    _confirmed = "Запускать" in _c0
                    if _confirmed or not _c0:
                        await self._status(
                            __event_emitter__,
                            "\U0001F680 план подтверждён карточкой — запускаю"
                            if _confirmed else
                            "\u23F1 карточка не ответила за 2 мин — запускаю авто "
                            "по плану; правки — следующим сообщением")
                        orig = v5q or dr_query
                        try:
                            cont = await self._run_deep_research(
                                "%s | план подтверждён (без правок)" % orig,
                                dr_mode, __request__, __user__,
                                __event_emitter__, body, skip_gates=True)
                        except Exception:
                            log.exception("nd_router DR: plan-card continue failed")
                            cont = None
                        if cont:
                            async for chunk in self._emit_report(cont):
                                yield chunk
                            if honcho_on and text:
                                asyncio.create_task(asyncio.to_thread(
                                    self._post_write, ws, peer,
                                    (f"owui-{peer}-{__chat_id__}" if __chat_id__
                         else f"owui-{peer}-api-{_time.strftime('%Y%m%d')}"),
                                    f"owui-{peer}-meta" if peer else None,
                                    orig, cont, domain, depth, True,
                                    "deep-research", personal, auth_hdr))
                            return
                        log.info("nd_router DR: plan-card continue empty — "
                                 "brief becomes final")
                    # сюда попадаем при «Хочу поправить» или если авто-запуск
                    # вернул пусто: план целиком текстом со скрытым маркером,
                    # следующий ход распознаётся как ответ на план.
                    async for chunk in self._emit_report(
                            answer.rstrip() + "\n\n<!--" + PLAN_MARKER + "-->",
                            done=True):
                        yield chunk
                return
            if result:
                async for chunk in self._emit_report(result):
                    yield chunk
                if honcho_on and text:
                    asyncio.create_task(asyncio.to_thread(
                        self._post_write, ws, peer,
                        (f"owui-{peer}-{__chat_id__}" if __chat_id__
                         else f"owui-{peer}-api-{_time.strftime('%Y%m%d')}"),
                        f"owui-{peer}-meta" if peer else None,
                        text, result, domain, depth, True, "deep-research",
                        personal, auth_hdr))
                return
            log.info("nd_router DR gate: DR failed/timed out → falling back to "
                     "normal route (domain=%s depth=%s)", domain, depth)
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
            budget = self._budget()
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
                          "Никогда не показывай внутренние рассуждения, планы и метки "
                          "('Plan:', 'Final Answer', 'Thinking') — только готовый ответ. "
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
                    resp = None
                    for _a in range(3):
                        resp = await s.post(INTERNAL, json=fwd, headers=headers,
                                            cookies=cookies)
                        if resp.status in (429, 503) and _a < 2:
                            _st = resp.status
                            await resp.text()
                            resp.close()
                            log.info("nd_router: forward throttled http %s, "
                                     "retry %d", _st, _a + 1)
                            await asyncio.sleep(4 * (_a + 1))
                            continue
                        break
                    async with resp:
                        if resp.status != 200:
                            txt = (await resp.text())[:300]
                            msg = (f"\n\n⚠️ ND Router: вверх по потоку HTTP "
                                   f"{resp.status}: {txt}")
                            yield "data: " + _json.dumps(
                                {"choices": [{"delta": {"content": msg},
                                              "finish_reason": None}]}) + "\n\n"
                            yield "data: [DONE]\n\n"
                            return
                        # rc7: resp.content итерится TCP-чанками, НЕ строками.
                        # Раньше чанк с несколькими data-строками проходил как
                        # одна «строка», JSON-парс падал, и сырой SSE-блоб
                        # уезжал в контент пользователю (01.12: dr-off дал
                        # 64K сырого SSE). Режем буфер строго по \n.
                        buf = b""
                        done = False
                        async for raw in resp.content.iter_any():
                            buf += raw
                            while True:
                                nl = buf.find(b"\n")
                                if nl < 0:
                                    break
                                line = buf[:nl].decode("utf-8", "replace").strip()
                                buf = buf[nl + 1:]
                                if not line or not line.startswith("data:"):
                                    continue
                                payload = line[5:].strip()
                                if payload == "[DONE]":
                                    yield "data: [DONE]\n\n"
                                    done = True
                                    break
                                try:
                                    obj = _json.loads(payload)
                                    d = (obj.get("choices") or [{}])[0]
                                    acc += ((d.get("delta") or {}).get("content")
                                            or d.get("message", {}).get("content") or "")
                                except Exception:
                                    log.exception("nd_router: sse chunk parse failed")
                                yield line + "\n\n"
                            if done:
                                break
                        tail = buf.decode("utf-8", "replace").strip()
                        if tail.startswith("data:") and tail != "data: [DONE]":
                            try:
                                obj = _json.loads(tail[5:].strip())
                                d = (obj.get("choices") or [{}])[0]
                                acc += ((d.get("delta") or {}).get("content")
                                        or d.get("message", {}).get("content") or "")
                                yield tail + "\n\n"
                            except Exception:
                                log.warning("nd_router: trailing sse unparsable")
                        elif tail == "data: [DONE]":
                            yield "data: [DONE]\n\n"
                        elif buf.strip():
                            # не-SSE мусор в хвосте — не отдаём пользователю
                            log.warning("nd_router: dropped %d trailing bytes",
                                        len(buf))
            except Exception as e:
                log.exception("nd_router: forward stream failed")
                err = {"error": {"detail": f"nd-router v4 pipe: {e}"}}
                yield "data: " + _json.dumps(err) + "\n\n"
                yield "data: [DONE]\n\n"
                return
            finally:
                if honcho_on and text:
                    asyncio.create_task(asyncio.to_thread(
                        self._post_write, ws, peer, sid, meta_sid, text, acc,
                        domain, depth, bool(evidence), model, personal,
                        auth_hdr))

            # rc6d: upstream вернул пустой стрим (reasoning-only / обрыв) —
            # пользователь видит молчание. Один недстриминговый ретрай.
            if not acc.strip():
                log.warning("nd_router: forward produced empty content "
                            "(model=%s) — non-stream retry", model)
                fb = await asyncio.to_thread(
                    _internal_completion, model,
                    fwd.get("messages") or msgs, 90, None,
                    headers.get("Authorization"))
                if fb and fb.strip():
                    yield "data: " + _json.dumps(
                        {"choices": [{"delta": {"content": fb},
                                      "finish_reason": None}]}) + "\n\n"
                    acc = fb
                yield "data: [DONE]\n\n"

        async for chunk in run():
            yield chunk

    def _drq_token(self, query, mode):
        raw = f"{(query or '')[:2000]}\x00{mode or 'auto'}"
        return _b64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")

    def _format_plan_brief(self, pr, original_query, mode_hint, visible_marker=True):
        """v5: человекочитаемый research brief + скрытый DRQ для следующего хода.
        rc5: visible_marker=False — только HTML-комментарий DRQ (для карточного
        flow: [[DR-PLAN]] не должен светиться в отрендеренном сообщении)."""
        p, b = pr.plan or {}, pr.budget or {}
        mode = pr.mode if pr.mode in MODE_BUDGETS else "standard"
        lines = ["🗺️ **План исследования** — подтверди или поправь (бюджет ещё не потрачен):", ""]
        target = str(p.get("target") or "").strip()
        tgt_n, q_n = _norm(target), _norm(str(original_query or ""))

        def _echo(x):
            # Деградированный (json_failed) планнер дублирует сырой запрос
            # в target/key_questions/objective — такие дубли раздувают бриф.
            xn = _norm(x)
            if not xn:
                return True
            for ref in (tgt_n, q_n):
                if ref and (xn == ref or xn in ref or ref in xn):
                    return True
            return False

        if target:
            lines += [f"**Цель:** {target[:300]}", ""]
        kqs = [str(k).strip() for k in (p.get("key_questions") or []) if str(k).strip()]
        kqs = [k for k in kqs if not _echo(k)][:5]
        if kqs:
            lines.append("**Ключевые вопросы:**")
            lines += [f"- {k}" for k in kqs]
            lines.append("")
        _st = [str(s).strip() for s in (p.get("structure") or []) if str(s).strip()][:7]
        if _st:
            lines.append("**Структура отчёта** (правь словами — станет скелетом ответа):")
            lines += [f"{i+1}. {s}" for i, s in enumerate(_st)]
            lines.append("")
        areas = [a for a in (p.get("areas") or []) if isinstance(a, dict)][:6]
        shown = []
        for a in areas:
            obj = str(a.get("objective") or "").strip()[:180]
            qs = []
            for q in (a.get("queries") or [])[:3]:
                qq = (q.get("query") if isinstance(q, dict) else str(q))
                qq = str(qq).strip().replace("`", "'")[:120]
                if qq and not _echo(qq):
                    qs.append(qq)
            if _echo(obj) and not qs:
                continue
            shown.append((obj, qs))
        if shown:
            lines.append("**Области и запросы:**")
            for i, (obj, qs) in enumerate(shown, 1):
                if obj:
                    lines.append(f"{i}. {obj}")
                lines += [f"   - «{qq}»" for qq in qs]
            lines.append("")
        fa = [str(x).strip() for x in (p.get("forbidden_assumptions") or []) if str(x).strip()][:4]
        if fa:
            lines.append("**Исключаем допущения:** " + "; ".join(fa))
            lines.append("")
        lines.append(
            f"Режим: **{mode}** · поиск до {b.get('search_rounds', '?')} раундов · "
            f"чтение до {b.get('fetches', '?')} страниц · смежные области: "
            f"{b.get('areas', 0)} · докопка пробелов: {b.get('gapfill_queries', 0)} запросов")
        lines += ["", "Напиши **«ок»** — запускаю, или правки: что добавить/убрать/"
                  "сузить, язык отчёта и т.п. (правки обязательны для плана).",
                  "", "<!--[[DR-PLAN]]--><!--DRQ:"
                  + self._drq_token(original_query, mode) + "-->"]
        return "\n".join(lines)

    async def _emit_report(self, report, done=True):
        for i in range(0, len(report), 1000):
            yield "data: " + _json.dumps(
                {"choices": [{"delta": {"content": report[i:i + 1000]},
                              "finish_reason": None}]}) + "\n\n"
        if done:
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
            log.exception("nd_router: honcho meta session write failed")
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
            log.exception("nd_router: honcho session write failed")

    async def _ask_card(self, event_call, questions, timeout_ms=180000):
        """v5.1: нативная OWUI-карточка ask_user через __event_call__
        (request:user_input). questions: list of {id, question,
        options:[{label,description}]} — валидатор OWUI требует 1-3 вопроса
        и 2-3 опции. Возвращает list[str] ответов или None при недоступности
        карточки/таймауте (контракт: error-dict, не exception) — вызывающий
        код обязан деградировать на текст."""
        if event_call is None:
            return None
        qs = []
        for q in (questions or [])[:3]:
            opts = [{"label": str(o.get("label") if isinstance(o, dict) else o)[:80],
                     "description": str((o.get("description") if isinstance(o, dict)
                                         else "") or "")[:160]}
                    for o in (q.get("options") or [])[:3]]
            while len(opts) < 2:
                opts.append({"label": "Продолжить по своему усмотрению",
                             "description": "модель решит сама"})
            qs.append({"id": str(q.get("id") or "q%d" % (len(qs) + 1)),
                       "question": str(q.get("question") or "")[:400],
                       "options": opts[:3]})
        if not qs:
            return None
        try:
            resp = await event_call({"type": "request:user_input",
                                     "data": {"questions": qs,
                                              "allow_other": True,
                                              "timeout_ms": int(timeout_ms)}})
        except Exception:
            log.exception("nd_router: event_call raise")
            return None
        if not isinstance(resp, dict) or resp.get("error"):
            log.info("nd_router: ask_user card unavailable: %r", str(resp)[:160])
            return None
        ans = resp.get("answers")
        if isinstance(ans, dict):
            # OWUI ask_user modal replies {status:"answered"|"cancelled",
            #   answers: {qid: {type:"option",label,..}|{type:"other",text,..}}}
            if resp.get("status") == "cancelled":
                log.info("nd_router: ask_user card cancelled by user")
                return []
            out = []
            for q in qs:
                a = ans.get(q["id"])
                if isinstance(a, dict):
                    out.append(str(a.get("text") or a.get("label") or ""))
                elif a is not None:
                    out.append(str(a))
            ans = [x for x in out if x]
        if not isinstance(ans, list):
            r = resp.get("response")
            if isinstance(r, dict):
                ans = r.get("answers")
            elif isinstance(r, str):
                ans = [r]
        if not isinstance(ans, list) or not ans:
            log.info("nd_router: ask_user card empty, keys=%s",
                     sorted(resp.keys()) if isinstance(resp, dict) else resp)
            return None
        return [str(a) for a in ans]

    async def _status(self, emitter, text):
        if not emitter:
            return
        try:
            await emitter({"type": "status",
                           "data": {"description": text, "done": True}})
        except Exception:
            log.exception("nd_router: status emit failed")


Pipe = ManifoldPipe
