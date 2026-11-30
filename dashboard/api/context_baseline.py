"""Context baseline: what a new chat's context holds before its first message
(the system prompt, rules, skills, memory and tool definitions) against the
model's window, for the composer's context ring (hermes-conduit's map entry
"Context ring before the first message").

Hermes counts this only for a session whose agent is built
(``session.context_breakdown``). On the Hermes gateway (the Webapp) a new
chat's session holds no agent until its first message, and making one ahead
would store an empty chat, so this measures it the way Hermes' own ``hermes
prompt-size`` does: an offline inspection agent for the profile, in a process
of its own, that makes no model call. The window is Hermes' own resolution
for the model (``agent.model_metadata.get_model_context_length``).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import HTTPException, Request, Response

from . import core

logger = core.logger
router = core.router

NO_STORE = {"Cache-Control": "no-store"}
# `hermes prompt-size` builds a whole agent (tools, skills, memory); a slow host takes seconds.
MEASURE_TIMEOUT_S = 45.0
ROUTE_TIMEOUT_S = 60.0
# Skills, memory and tools change rarely; a new chat's ring is a baseline, not a live count.
CACHE_TTL_S = 600.0
CHARS_PER_TOKEN = 4

# Hermes' category ids and its English labels (gateway.context.category.*), in its order.
LABELS = {
    "system_prompt": "System prompt",
    "tool_definitions": "Tool definitions",
    "rules": "Rules",
    "skills": "Skills",
    "memory": "Memory",
}

_limiter = core._MintLimiter(60, 60.0, message="Too many context baseline reads; try again shortly")
_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()
# One measurement per profile home at a time: a second read waits and takes its answer.
_measure_locks: Dict[str, threading.Lock] = {}


def _tokens(chars: Any) -> int:
    return max(0, int(chars or 0) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN if isinstance(chars, (int, float)) else 0


def _chars(sizes: Any, key: str) -> int:
    value = sizes.get(key) if isinstance(sizes, dict) else None
    return int(value.get("chars") or 0) if isinstance(value, dict) else 0


def categories_from_prompt_size(data: Dict[str, Any]) -> list:
    """``hermes prompt-size --json`` as Hermes' breakdown categories: the
    rules (the context tier), skills index and memory taken out of the system
    prompt, as ``session.context_breakdown`` counts them."""
    total = _chars(data, "system_prompt")
    skills = _chars(data, "skills_index")
    memory = _chars(data, "memory") + _chars(data, "user_profile")
    rules = 0
    for section in data.get("sections") or []:
        if isinstance(section, (list, tuple)) and len(section) >= 2 and str(section[0]).startswith("context"):
            rules = int(section[1] or 0)
    tools = data.get("tools") if isinstance(data.get("tools"), dict) else {}
    tokens = {
        "system_prompt": _tokens(max(0, total - skills - memory - rules)),
        "tool_definitions": _tokens(tools.get("json_bytes") or 0),
        "rules": _tokens(rules),
        "skills": _tokens(skills),
        "memory": _tokens(memory),
    }
    return [{"id": key, "label": LABELS[key], "tokens": tokens[key]} for key in LABELS if tokens[key] > 0 or key == "system_prompt"]


def _home() -> str:
    from hermes_constants import get_hermes_home
    return str(get_hermes_home())


def _measure_prompt(home: str) -> Dict[str, Any]:
    """``hermes prompt-size --json`` for the profile at ``home``, in its own process."""
    env = {**os.environ, "HERMES_HOME": home}
    try:
        done = subprocess.run(
            [sys.executable, "-m", "hermes_cli.main", "prompt-size", "--json"], env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=MEASURE_TIMEOUT_S, start_new_session=True)
    except subprocess.TimeoutExpired:
        raise core.TokenError(504, "Measuring the prompt took too long")
    except OSError as exc:
        raise core.TokenError(500, f"Couldn't run Hermes to measure the prompt ({type(exc).__name__})")
    if done.returncode != 0:
        tail = [line.strip() for line in (done.stderr or done.stdout or "").splitlines() if line.strip()]
        logger.warning("Conduit plugin: `hermes prompt-size --json` failed (%s): %s", done.returncode, "\n".join(tail[-10:]))
        raise core.TokenError(502, "Hermes couldn't measure the prompt")
    # Hermes may log lines around the JSON: read the first object.
    text = done.stdout or ""
    start = text.find("{")
    try:
        data = json.JSONDecoder().raw_decode(text[start:])[0] if start >= 0 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise core.TokenError(502, "Hermes' prompt measurement wasn't readable")
    return data


def _prompt(home: str) -> Dict[str, Any]:
    key = (home, "prompt")
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        lock = _measure_locks.setdefault(home, threading.Lock())
    with lock:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
        data = _measure_prompt(home)
        with _cache_lock:
            _cache[key] = (time.monotonic() + CACHE_TTL_S, data)
        return data


def _window(model: str, provider: str) -> Tuple[str, int]:
    """The model (the profile's own when none is named) and Hermes' window for it, in the profile's scope."""
    from agent.model_metadata import get_model_context_length
    from hermes_cli.config import load_config

    cfg = load_config() or {}
    section = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    configured = str(section.get("default") or section.get("model") or "")
    name = model or configured
    own_provider = str(section.get("provider") or "")
    # The profile's route and window only for the profile's own model on its own provider.
    same = (not model or model == configured) and (not provider or provider == own_provider)
    provider = provider or (own_provider if same else "")
    length = section.get("context_length") if same else None
    custom = cfg.get("custom_providers") if isinstance(cfg.get("custom_providers"), list) else None
    window = get_model_context_length(
        name, base_url=str(section.get("base_url") or "") if same else "", provider=provider,
        config_context_length=length if isinstance(length, int) and length > 0 else None, custom_providers=custom)
    return name, int(window or 0)


def read_baseline(model: str, provider: str) -> Dict[str, Any]:
    home = _home()
    categories = categories_from_prompt_size(_prompt(home))
    name, window = _window(model, provider)
    used = sum(c["tokens"] for c in categories)
    if window:
        used = min(used, window)
    return {
        "categories": categories,
        "estimated_total": sum(c["tokens"] for c in categories),
        "context_used": used,
        "context_max": window,
        "context_percent": max(0, min(100, round(used / window * 100))) if window else 0,
        "context_estimated": True,
        "context_source": "baseline",
        "model": name,
    }


@router.get("/context/baseline")
async def get_context_baseline(request: Request, response: Response, profile: Optional[str] = None,
                               model: Optional[str] = None, provider: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    picked, route = (model or "").strip(), (provider or "").strip()
    try:
        return await asyncio.wait_for(
            core._run_scoped(profile, core._limited(_limiter, profile, lambda: read_baseline(picked, route))),
            ROUTE_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Measuring the context took too long", headers=NO_STORE)
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("context-baseline", exc, feature="Context baseline")
