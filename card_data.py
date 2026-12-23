"""Values a card in a reply is filled with from a tool's answer: ``<Data
name="temp" tool="mcp__weather__now" args={{city: "Boston"}} path="current.temp"
start={72} />`` in a ``ui`` block (card_markup).

The card draws at once with ``start``; the host runs the tool meanwhile and
Conduit, told the card is ``waiting``, asks for it again until it's filled. The
card itself never reaches a tool or the network: a call is written out whole by
the model, never made from what the user typed or the card's state, and only
tools that change nothing run (``refusal``), as tool calls every guard sees
(tool_dispatch).

An answer is kept, so a chat opened again shows what it showed. One of the
phone's own data (the calendar, contacts, health) stays in memory for a while
and is read again after that, so no second copy of it outlives what the user
shares. The least lately kept go past ``MAX_KEPT``.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple

from hermes_constants import get_hermes_home

from . import pulse_tools, tool_dispatch

logger = logging.getLogger(__name__)

# A Conduit that asks again for a card still being filled says this.
FEATURE = "card-data"
FOLDER = "conduit-card-data"
MAX_ARGS = 4000
MAX_PATH = 200
MAX_ANSWER = 256 * 1024
MAX_KEPT = 300
AT_ONCE = 4
# A call that failed isn't run again for this long.
FAILED_S = 600.0
# How long an answer with the phone's own data is good for.
PRIVATE_S = 600.0

# What each of the plugin's and Hermes' own tools may be asked, none of which
# changes anything (pulse_tools.ALLOWED says why for the ones it lists). Where
# the user is stays out: a card drawn later would read it then.
READS: dict[str, frozenset] = {
    **{name: pulse_tools.ALLOWED[name].actions for name in ("conduit_calendar", "conduit_contacts", "conduit_maps",
                                                            "web_search")},
    "conduit_health": frozenset({"overview", "daily", "hourly", "sleep", "workouts"}),
}
_PRIVATE = frozenset({"conduit_calendar", "conduit_contacts", "conduit_health"})
_PART = re.compile(r"([^.\[\]]+)|\[(\d*)\]")

_lock = threading.Lock()
_running: set[str] = set()
_memory: dict[str, dict[str, Any]] = {}


class Answer(NamedTuple):
    """What there is of a call's answer: ``value`` when it's here, else
    ``error`` when it failed, else ``waiting`` while it's on its way."""
    value: Any = None
    error: str = ""
    waiting: bool = False



def refusal(tool: Any, args: Any) -> str | None:
    """Why a card can't ask this, or None when it changes nothing."""
    if not isinstance(tool, str) or not tool.strip():
        return "tool names the tool to ask"
    if not isinstance(args, dict):
        return "args is an object written out, not worked out from the card's state"
    try:
        if len(json.dumps(args, ensure_ascii=False)) > MAX_ARGS:
            return f"args is longer than {MAX_ARGS} characters"
    except (TypeError, ValueError):
        return "args is an object written out"
    if tool in READS:
        actions = READS[tool]
        if actions and args.get("action") not in actions:
            return f"{tool}'s action here is one of {', '.join(sorted(actions))}"
        if tool == "conduit_maps" and pulse_tools.maps_uses_where(args):
            return "a card can't read where the user is: name the places"
        return None
    if _reads_only(tool):
        return None
    return f"{tool} isn't a tool a card can ask: {', '.join(READS)}, or an MCP tool its server marks read-only"


def _reads_only(tool: str) -> bool:
    """Whether an MCP tool's own server says it changes nothing, as Hermes
    heard it when it found the tool (its trust gate reads the same)."""
    try:
        from tools import mcp_tool
        from tools.mcp_tool_schema import mcp_prefixed_tool_name
        from tools.mcp_tool_scope import _resolve_server_key

        server = mcp_tool._mcp_tool_server_names.get(tool)
        if not server:
            return False
        hints = mcp_tool._tool_read_only_hints.get(_resolve_server_key(server), {})
        named = [hint for name, hint in list(hints.items()) if mcp_prefixed_tool_name(server, name) == tool]
        return bool(named) and all(hint is True for hint in named)
    except Exception:  # noqa: BLE001 — a Hermes that doesn't say: not a tool a card can ask
        return False


def _key(tool: str, args: dict[str, Any]) -> str:
    asked = json.dumps([tool, args], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(asked.encode("utf-8", "replace")).hexdigest()[:32]


def _path(key: str) -> Path:
    return Path(get_hermes_home()) / FOLDER / f"{key}.json"


def kept(tool: str, args: dict[str, Any]) -> Answer:
    """What's known of a call's answer, without running anything."""
    path = _path(_key(tool, args))
    now = time.time()
    with _lock:
        entry = _memory.get(str(path))
    if entry is None:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            entry = None
    if not isinstance(entry, dict) or not isinstance(entry.get("at"), (int, float)):
        return Answer(waiting=True)
    age = now - entry["at"]
    if "value" not in entry:
        return Answer(error=str(entry.get("error") or "it failed")) if 0 <= age < FAILED_S else Answer(waiting=True)
    if tool in _PRIVATE and not 0 <= age < PRIVATE_S:
        return Answer(waiting=True)
    return Answer(entry["value"])


def wanted(tool: str, args: dict[str, Any]) -> Answer:
    """``kept``, and starts the call when there's nothing yet. Past
    ``AT_ONCE`` running, one waits for the next time its card is asked for."""
    answer = kept(tool, args)
    if not answer.waiting:
        return answer
    path = _path(_key(tool, args))
    with _lock:
        if str(path) in _running or len(_running) >= AT_ONCE:
            return answer
        _running.add(str(path))
        # Run in the profile this request is for.
        context = contextvars.copy_context()
        try:
            threading.Thread(target=context.run, args=(_run, tool, dict(args), path), name="conduit-card-data",
                             daemon=True).start()
        except RuntimeError:  # no thread to be had just now: the next ask tries again
            _running.discard(str(path))
    return answer


def _run(tool: str, args: dict[str, Any], path: Path) -> None:
    entry: dict[str, Any] = {"error": "it failed"}
    try:
        entry = _asked(tool, args)
    except Exception:  # noqa: BLE001 — the card keeps the value it starts with
        logger.info("conduit_push: a card's %s call failed", tool, exc_info=True)
    finally:
        try:
            _keep(tool, path, {**entry, "at": time.time()})
        finally:
            with _lock:
                _running.discard(str(path))


def _asked(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = tool_dispatch.run(tool, args, own_rules=False)
    if isinstance(result, str):
        if len(result) > MAX_ANSWER:
            return {"error": "its answer is too long for a card"}
        try:
            result = json.loads(result)
        except ValueError:
            return {"value": result}
    if isinstance(result, dict) and (result.get("error") or result.get("success") is False or "_multimodal" in result):
        return {"error": str(result.get("error") or "it failed")[:300]}
    return {"value": result}


def _keep(tool: str, path: Path, entry: dict[str, Any]) -> None:
    if tool in _PRIVATE:
        with _lock:
            _memory[str(path)] = entry
            for old in [key for key, each in _memory.items() if entry["at"] - each["at"] >= PRIVATE_S]:
                del _memory[old]
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".part")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(entry, file, ensure_ascii=False)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    files = []
    for file in path.parent.glob("*.json"):
        try:
            files.append((file.stat().st_mtime, file))
        except OSError:
            continue
    for _, old in sorted(files, key=lambda each: each[0], reverse=True)[MAX_KEPT:]:
        old.unlink(missing_ok=True)


# --- What of an answer goes in the card -----------------------------------------

class _Missing(Exception):
    pass


# Where an MCP tool's answer sits in what Hermes hands back.
_AROUND = ("structuredContent", "result", "data")


def find(answer: Any, path: str, kind: str) -> Any:
    """The value at a path in an answer (``current.temp``, ``days[0].high``,
    ``hours[].temp`` for each one's) as a state value of ``kind`` holds it, or
    None when there is none. The path is as the model saw the answer, so it
    may start inside what Hermes puts around an MCP tool's."""
    text = path.strip()
    if len(text) > MAX_PATH or re.sub(r"[.\s]", "", _PART.sub("", text)):
        return None
    parts = [(match.group(1), match.group(2)) for match in _PART.finditer(text)]
    whole = _read(answer)
    inside = [whole[name] for name in _AROUND if name in whole] if isinstance(whole, dict) else []
    for start in (whole, *inside):
        try:
            value = as_kind(kind, _at(start, parts))
        except _Missing:
            continue
        if value is not None:
            return value
    return None


def _read(value: Any) -> Any:
    """A text that is JSON, as what it says."""
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def _at(value: Any, parts: list[tuple[str | None, str | None]]) -> Any:
    for index, (name, place) in enumerate(parts):
        value = _read(value)
        if name is not None:
            if not isinstance(value, dict) or name.strip() not in value:
                raise _Missing
            value = value[name.strip()]
        elif not isinstance(value, list):
            raise _Missing
        elif place == "":
            return [_at(each, parts[index + 1:]) for each in value]
        elif int(place) < len(value):
            value = value[int(place)]
        else:
            raise _Missing
    return value


def as_kind(kind: str, value: Any) -> Any:
    """An answer's value as the state value it fills holds it (``number``,
    ``text``, ``on``, ``numbers`` or ``texts``), or None when it can't be."""
    if kind == "number":
        if isinstance(value, str):
            try:
                value = float(value.strip().replace(",", ""))
            except ValueError:
                return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value \
                or value in (float("inf"), float("-inf")):
            return None
        return int(value) if isinstance(value, float) and value.is_integer() and abs(value) < 2 ** 53 else value
    if kind == "text":
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None
        return str(value)
    if kind == "on":
        return value if isinstance(value, bool) else None
    if not isinstance(value, list):
        return None
    found = [as_kind(kind[:-1], each) for each in value]
    return None if any(each is None for each in found) else found
