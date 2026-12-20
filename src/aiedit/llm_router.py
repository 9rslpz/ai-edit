"""LLMRouter: опциональное усиление поиска и метаданных поверх существующего service.py.

Если LLM выключена, недоступна или вернула невалидный JSON — все функции мгновенно
возвращают детерминированный fallback без ошибок для пользователя.
"""

from __future__ import annotations

from typing import Any

from . import settings as settings_mod
from .llm_client import llm_client


def expand_frame_query(query: str) -> dict[str, Any]:
    """Расширить/перевести RU запрос в короткий EN запрос для SigLIP 2."""
    q = query.strip()
    s = settings_mod.get_settings()
    if not q or not s.llm.enabled or not s.llm.features.query_expand:
        return {"original": q, "expanded": q, "used_llm": False}

    res = llm_client.chat_json(
        [
            {
                "role": "system",
                "content": (
                    "You convert short Russian/English video search queries into a crisp, literal English "
                    "visual description for SigLIP 2 image search. Return ONLY JSON: {\"en_query\": \"...\"}."
                ),
            },
            {"role": "user", "content": q},
        ],
        temperature=0.1,
        max_tokens=96,
    )
    en = str((res or {}).get("en_query") or "").strip()
    if not en:
        return {"original": q, "expanded": q, "used_llm": False}
    return {"original": q, "expanded": en, "used_llm": True}


def route_search(query: str) -> dict[str, Any]:
    """Разобрать естественный запрос в план поиска: frame / speech / sound / object."""
    q = query.strip()
    s = settings_mod.get_settings()
    fallback = {"used_llm": False, "original": q, "calls": [{"kind": "frame", "query": q}]}
    if not q or not s.llm.enabled or not s.llm.features.search_router:
        return fallback

    res = llm_client.chat_json(
        [
            {
                "role": "system",
                "content": (
                    "You route a video search query to VOLUMED tools. Allowed kinds: "
                    "\"frame\" (visual scene, best in short English), "
                    "\"speech\" (exact spoken words in original language), "
                    "\"sound\" (audio event like смех, аплодисменты, музыка, крик, собака, выстрел), "
                    "\"object\" (COCO object like человек, машина, собака, кошка, телефон, бутылка). "
                    "Return ONLY JSON: {\"calls\": [{\"kind\": \"...\", \"query\": \"...\"}]} (1 to 3 calls)."
                ),
            },
            {"role": "user", "content": q},
        ],
        temperature=0.1,
        max_tokens=200,
    )
    raw_calls = (res or {}).get("calls")
    if not isinstance(raw_calls, list) or not raw_calls:
        return fallback
    allowed = {"frame", "speech", "sound", "object"}
    calls = []
    for c in raw_calls[:3]:
        if not isinstance(c, dict):
            continue
        k = str(c.get("kind") or "").strip()
        cq = str(c.get("query") or "").strip()
        if k in allowed and cq:
            calls.append({"kind": k, "query": cq})
    if not calls:
        return fallback
    return {"used_llm": True, "original": q, "calls": calls}
