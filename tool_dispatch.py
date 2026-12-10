"""Hermes tools the plugin runs for itself go through Hermes' own dispatch.

A host can install plugins whose ``pre_tool_call`` hook guards a tool (a cron
policy, a web filter, an approval rule). Hermes asks those hooks, then its
request and execution middleware, only when a call goes through
``handle_function_call``: a handler called straight from the plugin skips
every one of them (notifier#1388-#1390). So each Hermes tool the plugin runs
on the model's or the user's behalf is run here, as a normal tool call:

- a ``conduit_show`` the model wrote out in its reply instead of calling it
  (``__init__._rescued_shows``);
- the cron changes behind call watches and place rules (``cronjob_manage``);
- the voice modes' web search (``web_search``, the dashboard's /web-search);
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

import contextlib
import contextvars
import importlib
import json
import logging
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger(__name__)

# Set while a call the plugin made inside one of its own checked tool calls
# runs: the plugin's own pre/post_tool_call hooks let it through.
_inner: contextvars.ContextVar[bool] = contextvars.ContextVar("conduit_push_inner_dispatch", default=False)


def dispatcher() -> Optional[Callable[..., Any]]:
    """Hermes' ``handle_function_call``, or None on a Hermes without it:
    ``tools.calls`` since v0.23.6, ``model_tools`` before (kept there as an
    alias until v0.27.0)."""
    for module in ("tools.calls", "model_tools"):
        try:
            return getattr(importlib.import_module(module), "handle_function_call")
        except Exception:  # noqa: BLE001 — a Hermes laid out otherwise runs none of these tools
            continue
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


def run(name: str, args: dict[str, Any], *, session_id: Any = None, task_id: Any = None, turn_id: Any = None,
        own_rules: bool = True) -> Any:
    """``name`` with ``args`` through Hermes' dispatch: its result as Hermes
    returns it (a JSON string, or a ``_multimodal`` dict), a guard's refusal
    included. Raises ``LookupError`` on a Hermes without the dispatcher."""
    call = dispatcher()
    if call is None:
        raise LookupError("this Hermes has no tool dispatcher")
    ids = {key: str(value) for key, value in (("session_id", session_id), ("task_id", task_id),
                                              ("turn_id", turn_id)) if value}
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
