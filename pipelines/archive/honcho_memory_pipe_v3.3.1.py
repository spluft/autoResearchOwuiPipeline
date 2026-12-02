"""
title: Honcho Memory
author: spluft
version: 3.3.1
license: MIT
description: >
  Персональная память Honcho в Open WebUI. Перед генерацией ищет релевантные
  факты в workspace пользователя (email -> workspace, как в hermes-профилях),
  после ответа пишет диалог обратно в Honcho для последующего осмысления deriver'ом.
"""

import asyncio
import json as _json

import aiohttp
import requests

HONCHO = "http://honcho.honcho.svc.cluster.local:8000"
INTERNAL = "http://127.0.0.1:8080/api/chat/completions"

# email OWUI -> workspace Honcho (аналог hermes-профилей)
WS_MAP = {
    "spluft@ya.ru": "hermes-spluft",
    "copoka57@ya.ru": "hermes-wifu",
    "sergvoronenko@ya.ru": "hermes-family",
    "voronenkomn@ya.ru": "hermes-family",
}
FALLBACK_WS = "hermes-family"

# peer внутри workspace: свой блок памяти на каждого пользователя.
# spluft/copoka остаются на "user" — их история непрерывна и шарится с hermes.
PEER_MAP = {
    "spluft@ya.ru": "spluft",
    "copoka57@ya.ru": "wifu",
    "sergvoronenko@ya.ru": "sergvoronenko",
    "voronenkomn@ya.ru": "voronenkomn",
}
# AI-сторона: assistant peer = имя workspace (hermes-spluft/hermes-wifu/hermes-family)

MAX_FACTS = 2500
BASE_MODELS = [{"id": "qwen3.8-27b", "name": "Honcho + Qwen 3.8 27B"}]


class Pipe:
    def pipes(self):
        return BASE_MODELS

    def _email(self, user):
        return ((user or {}).get("email") or "").lower()

    def _ws(self, user):
        return WS_MAP.get(self._email(user), FALLBACK_WS)

    def _peer(self, user):
        email = self._email(user)
        if email in PEER_MAP:
            return PEER_MAP[email]
        if email:
            return "owui-" + email.split("@")[0]
        return "owui-guest"

    def _search_sync(self, ws, peer, query):
        try:
            r = requests.post(
                f"{HONCHO}/v3/workspaces/{ws}/peers/{peer}/search",
                json={"query": query[:1500], "max_tokens": 600},
                timeout=3.0,
            )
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

    def _write_sync(self, ws, peer, sid, query, answer):
        try:
            requests.post(
                f"{HONCHO}/v3/workspaces/{ws}/sessions",
                json={"id": sid, "metadata": {"source": "open-webui-live"}},
                timeout=15,
            )
            requests.post(
                f"{HONCHO}/v3/workspaces/{ws}/sessions/{sid}/messages",
                json={"messages": [
                    {"peer_id": peer, "content": query[:25000]},
                    {"peer_id": ws, "content": answer[:25000]},
                ]},
                timeout=15,
            )
        except Exception:
            pass

    async def pipe(self, body: dict, __user__=None, __request__=None,
                   __chat_id__=None, **kwargs):
        ws = self._ws(__user__)
        peer = self._peer(__user__)

        query = ""
        for m in reversed(body.get("messages", [])):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                query = m["content"].strip()
                if query:
                    break

        facts = ""
        if query:
            facts = await asyncio.to_thread(self._search_sync, ws, peer, query)

        msgs = list(body.get("messages", []))
        if facts:
            # system-блок с памятьми — прямо перед последней репликой юзера
            for i in range(len(msgs) - 1, -1, -1):
                if msgs[i].get("role") == "user":
                    msgs.insert(i, {
                        "role": "system",
                        "content": (
                            "## Персональная память (Honcho)\n"
                            "Релевантные факты из прошлых разговоров этого "
                            "пользователя. Учитывай их, но не упоминай "
                            '«память» явно, если не спросят:\n' + facts),
                    })
                    break

        # форвард на внутреннюю модель: снимаем id пайпа, чтобы не зациклиться
        fwd = dict(body)
        fwd["messages"] = msgs
        fwd["stream"] = True
        model = fwd.get("model", "")
        if "." in model:
            fwd["model"] = model.split(".", 1)[1]

        headers = {}
        cookies = {}
        if __request__ is not None:
            auth = __request__.headers.get("authorization")
            if auth:
                headers["Authorization"] = auth
            cookies = dict(__request__.cookies)

        sid = (f"owui-{peer}-{__chat_id__}" if __chat_id__
               else f"owui-{peer}-live-{id(body)}")

        async def run():
            acc = ""
            try:
                async with aiohttp.ClientSession() as s:
                    async with s.post(INTERNAL, json=fwd, headers=headers,
                                      cookies=cookies) as resp:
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
                err = {"error": {"detail": f"honcho pipe forward: {e}"}}
                yield "data: " + _json.dumps(err) + "\n\n"
            finally:
                if query and acc:
                    asyncio.create_task(asyncio.to_thread(
                        self._write_sync, ws, peer, sid, query, acc))

        return run()

