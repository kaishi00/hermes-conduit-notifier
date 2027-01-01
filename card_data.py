"""Values a card in a reply is filled with from a tool's answer: ``<Data
name="temp" tool="mcp__weather__now" args={{city: "Boston"}} path="current.temp"
start={72} />`` in a ``ui`` block (card_markup).

The card draws with ``start`` while the reply streams. As the reply ends, before
Hermes keeps it, each call runs as a call of that chat's turn (tool_dispatch), so
every guard and the chat's own rules see it (the coordinator's policy, a guest's,
Pulse's), and what came back is written into the tag as ``got``: the reply itself
holds what the card showed, in every Conduit, for as long as the chat does, and
Hermes reads it there at the next turn. A call that takes longer than ``WAIT_S``
leaves the card as it starts.

The card itself never reaches a tool or the network: a call is written out whole
by the model, never made from what the user typed or the card's state, and only
tools that change nothing run (``refusal``).
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
import uuid
from typing import Any, NamedTuple

from . import pulse_tools, tool_dispatch

logger = logging.getLogger(__name__)

# A Conduit that never sets a filled value back to one saved before says this.
FEATURE = "card-data"
MAX_ARGS = 4000
MAX_PATH = 200
MAX_ANSWER = 256 * 1024
# How many calls one reply's cards make, and how long its end waits for them.
MAX_CALLS = 8
WAIT_S = 8.0
# The runtime's caps on state values (cards/runtime.js).
MAX_TEXT, MAX_TEXTS, MAX_TEXTS_ITEM, MAX_NUMBERS = 500, 100, 200, 200

# What each of the plugin's and Hermes' own tools may be asked, none of which
# changes anything (pulse_tools.ALLOWED says why for the ones it lists). Where
# the user is stays out: a card drawn later would read it then.
READS: dict[str, frozenset] = {
    **{name: pulse_tools.ALLOWED[name].actions for name in ("conduit_calendar", "conduit_contacts", "conduit_maps",
                                                            "web_search")},
    "conduit_health": frozenset({"overview", "daily", "hourly", "sleep", "workouts"}),
}
_PART = re.compile(r"([^.\[\]]+)|\[(\d*)\]")


class Answer(NamedTuple):
    """What a call came back with: ``value``, or ``error`` when it failed."""
    value: Any = None
    error: str = ""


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
        actions, action = READS[tool], args.get("action")
        if actions and not (isinstance(action, str) and action in actions):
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
        server, key, name_of, hints, reads = _mcp_registry(tool)
        if not server:
            return False
        named = [name for name in list(hints.get(key(server), {})) if name_of(server, name) == tool]
        return bool(named) and all(reads(server, name) is True for name in named)
    except Exception:  # noqa: BLE001 — a Hermes that doesn't say: not a tool a card can ask
        return False


def _mcp_registry(tool: str) -> tuple:
    """``tool``'s server, and how this Hermes keeps what each server said:
    ``tools.mcp`` since 1.1, where a server the user doesn't trust isn't
    believed, and ``tools.mcp_tool`` before."""
    try:
        from tools.mcp.models import _resolve_server_key, get_runtime_store
        from tools.mcp.policy import _tool_is_read_only
        from tools.mcp.schema import mcp_prefixed_tool_name
    except ImportError:
        return _mcp_registry_before_1_1(tool)
    store = get_runtime_store()
    return (store.tool_server_names.get(tool), _resolve_server_key, mcp_prefixed_tool_name, store.tool_read_only_hints,
            _tool_is_read_only)


def _mcp_registry_before_1_1(tool: str) -> tuple:
    try:
        from tools import mcp_tool
        from tools.mcp_tool_schema import mcp_prefixed_tool_name
        from tools.mcp_tool_scope import _resolve_server_key
    except ImportError:
        return None, None, None, {}, None
    hints = mcp_tool._tool_read_only_hints
    return (mcp_tool._mcp_tool_server_names.get(tool), _resolve_server_key, mcp_prefixed_tool_name, hints,
            lambda server, name: hints[_resolve_server_key(server)].get(name))


def run(calls: list[tuple[str, dict[str, Any]]], session_id: Any = None, turn_id: Any = None,
        own_rules: bool = True) -> list[Answer]:
    """What each call answered, side by side, as calls of this chat's turn:
    one still running after ``WAIT_S`` is given up on. ``own_rules=False``
    is for a kept card asked again: it belongs to no chat (tool_dispatch)."""
    answers = [Answer(error=f"a reply's cards make at most {MAX_CALLS} calls")] * len(calls)
    threads = []
    for index, (tool, args) in enumerate(calls[:MAX_CALLS]):
        answers[index] = Answer(error="it took too long")
        thread = threading.Thread(target=contextvars.copy_context().run, name="conduit-card-data", daemon=True,
                                  args=(_run, tool, args, session_id, turn_id, own_rules, answers, index))
        try:
            thread.start()
        except RuntimeError:  # no thread to be had just now
            answers[index] = Answer(error="it failed")
            continue
        threads.append(thread)
    until = time.monotonic() + WAIT_S
    for thread in threads:
        thread.join(max(0.0, until - time.monotonic()))
    return list(answers)


def _run(tool: str, args: dict[str, Any], session_id: Any, turn_id: Any, own_rules: bool, answers: list[Answer],
         index: int) -> None:
    try:
        answers[index] = _asked(tool, args, session_id, turn_id, own_rules)
    except Exception:  # noqa: BLE001 — the card keeps the value it starts with
        logger.info("conduit_push: a card's %s call failed", tool, exc_info=True)
        answers[index] = Answer(error="it failed")


def _asked(tool: str, args: dict[str, Any], session_id: Any, turn_id: Any, own_rules: bool) -> Answer:
    result = tool_dispatch.run(tool, args, session_id=session_id, turn_id=turn_id, call_id=f"card-{uuid.uuid4().hex}",
                               own_rules=own_rules)
    if isinstance(result, str):
        if len(result) > MAX_ANSWER:
            return Answer(error="its answer is too long for a card")
        try:
            result = json.loads(result)
        except ValueError:
            return Answer(result)
    elif len(json.dumps(result, ensure_ascii=False, default=str)) > MAX_ANSWER:
        return Answer(error="its answer is too long for a card")
    if isinstance(result, dict) and (result.get("error") or result.get("success") is False or "_multimodal" in result):
        return Answer(error=str(result.get("error") or "it failed")[:300])
    return Answer(result)


def connect() -> None:
    """Has Hermes connect this profile's MCP servers, as it does before a
    chat: a kept card may be opened before any chat has been."""
    try:
        from hermes_cli.mcp_startup import ensure_mcp_discovery_before_agent_build

        ensure_mcp_discovery_before_agent_build(logger=logger, timeout=WAIT_S, thread_name="conduit-card-mcp")
    except Exception:  # noqa: BLE001 — a Hermes laid out otherwise: the card keeps what it has
        logger.debug("conduit_push: couldn't connect the MCP servers for a kept card", exc_info=True)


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
        return str(value)[:MAX_TEXT]
    if kind == "on":
        return value if isinstance(value, bool) else None
    if not isinstance(value, list):
        return None
    many, longest = (MAX_NUMBERS, None) if kind == "numbers" else (MAX_TEXTS, MAX_TEXTS_ITEM)
    found = [as_kind(kind[:-1], each) for each in value[:many]]
    if any(each is None for each in found):
        return None
    return found if longest is None else [each[:longest] for each in found]
