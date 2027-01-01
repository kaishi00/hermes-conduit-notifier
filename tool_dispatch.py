"""Hermes tools the plugin runs for itself go through Hermes' own dispatch.

A host can install plugins whose ``pre_tool_call`` hook guards a tool (a cron
policy, a web filter, an approval rule). Hermes asks those hooks, then its
request and execution middleware, only when a call goes through
``handle_function_call``: a handler called straight from the plugin skips
every one of them (notifier#1388-#1390). So each Hermes tool the plugin runs
on the model's or the user's behalf is run here, as a normal tool call:

- a ``conduit_show`` the model wrote out in its reply instead of calling it
  (``__init__._rescued_shows``);
- what a card in a reply is filled with (``card_data``), as calls of that turn;
- the cron changes behind call watches and place rules (``cronjob_manage``);
- the voice modes' web search (``web_search``, the dashboard's /web-search,
  run with ``own_rules=False``: it belongs to no chat, so the plugin's
  per-chat rules have nothing to judge);
- the vision step of a look at the shared browser (``vision_analyze``).

A guard's refusal comes back as the tool's error, and the caller treats it as
the tool failing, never as a reason to run the handler another way.

``own_rules=False`` is for a call the plugin makes inside one of its own tool
calls that its hook already checked (a watch's cron change inside
``conduit_call_watch``, a look's vision inside ``drive_preview``): every
other plugin's hook sees it, and the plugin's own (Pulse, the Bot Chat's
policy, the step journal) lets it through, so it isn't counted or held twice.
A written-out ``conduit_show`` keeps them: no call of the model's was checked.

A Hermes without ``handle_function_call`` (older than the plugin supports)
runs none of these: the caller says the tool isn't available.
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import json
import logging
import sys
import threading
import types
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger(__name__)

# Set while a call the plugin made inside one of its own checked tool calls
# runs: the plugin's own pre/post_tool_call hooks let it through. One flag for
# the whole process: the dashboard loads this file as its own copy (and a
# by-path load makes another), so every copy takes the flag from one holder
# module rather than making its own.
_STATE = "conduit_push_tool_dispatch_state"


def _shared_flag() -> "contextvars.ContextVar[bool]":
    holder = sys.modules.get(_STATE)
    if holder is None:
        fresh = types.ModuleType(_STATE)
        fresh.inner = contextvars.ContextVar("conduit_push_inner_dispatch", default=False)
        holder = sys.modules.setdefault(_STATE, fresh)
    return holder.inner


_inner: contextvars.ContextVar[bool] = _shared_flag()


def dispatcher() -> Optional[Callable[..., Any]]:
    """Hermes' ``handle_function_call``, or None on a Hermes without it:
    ``tools.calls`` since v0.23.6, ``model_tools`` before (kept there as an
    alias until v0.27.0)."""
    try:
        from tools.calls import handle_function_call

        return handle_function_call
    except Exception:  # noqa: BLE001 — an older Hermes keeps it in model_tools
        pass
    try:
        from model_tools import handle_function_call

        return handle_function_call
    except Exception:  # noqa: BLE001 — a Hermes laid out otherwise runs none of these tools
        return None


def inner() -> bool:
    """Whether the call being checked is one the plugin made inside one of
    its own tool calls (``own_rules=False``)."""
    return _inner.get()


@contextlib.contextmanager
def _as_inner(on: bool) -> Iterator[None]:
    token = _inner.set(on)
    try:
        yield
    finally:
        _inner.reset(token)


# The turn each chat's latest tool call was in, by session (or task) id: a
# tool's handler isn't told its turn, only the pre_tool_call hook is.
_MAX_TURNS = 256
_turns: "collections.OrderedDict[str, str]" = collections.OrderedDict()
_turns_lock = threading.Lock()


def note_turn(session_id: Any, task_id: Any, turn_id: Any) -> None:
    """Remembers the turn of a tool call about to run (the plugin's
    pre_tool_call hook), for the calls its handler makes. A call in no turn
    forgets the last one."""
    key = str(session_id or task_id or "")
    if not key:
        return
    with _turns_lock:
        _turns.pop(key, None)
        if turn_id:
            _turns[key] = str(turn_id)
            while len(_turns) > _MAX_TURNS:
                _turns.popitem(last=False)


def _turn_of(session_id: Any, task_id: Any) -> Optional[str]:
    with _turns_lock:
        return _turns.get(str(session_id or task_id or ""))


def run(name: str, args: dict[str, Any], *, session_id: Any = None, task_id: Any = None, turn_id: Any = None,
        call_id: Any = None, own_rules: bool = True) -> Any:
    """``name`` with ``args`` through Hermes' dispatch: its result as Hermes
    returns it (a JSON string, or a ``_multimodal`` dict), a guard's refusal
    included. Calls made side by side each need a ``call_id``: without one
    Hermes takes a guard checking the first as stuck, and refuses the second.
    Raises ``LookupError`` on a Hermes without the dispatcher.

    A call made inside one of the plugin's own tool calls (``own_rules``
    False) belongs to that call's turn: a guard may refuse one in no turn
    (notifier#2083)."""
    call = dispatcher()
    if call is None:
        raise LookupError("this Hermes has no tool dispatcher")
    if turn_id is None and not own_rules:
        turn_id = _turn_of(session_id, task_id)
    ids = {key: str(value) for key, value in (("session_id", session_id), ("task_id", task_id),
                                              ("turn_id", turn_id), ("tool_call_id", call_id)) if value}
    with _as_inner(not own_rules):
        return call(name, dict(args), **ids)


def run_json(name: str, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """``run``, its answer read as a JSON object ({} when it isn't one)."""
    result = run(name, args, **kwargs)
    try:
        answer = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}
