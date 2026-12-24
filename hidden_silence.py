"""A hidden turn answered with only a silence marker stays silent.

Conduit's own turns into a chat are hidden (``prompt.submit`` with
``display_kind: "hidden"``): a bot's work update from its workstreams, Pulse's
turns, and the predictive nudge the phone and the desktop send. The work
update and the nudge tell the model to answer exactly ``[SILENT]`` when the
user has nothing to hear, and no user bubble shows a hidden turn's ask, so a
silent answer leaves nothing in the chat.

Hermes' gateway lets a bare silence marker through only on its own internal
turns (``gateway/response_filters.py``, ``silence_allowed``: a machinery
display kind, or ``reply_expected=False``). ``hidden`` is the only kind a
client may set, and it isn't one of those, so once a chat runs on the
gateway's session authority the turn ends on Hermes' warning instead: "The
model returned only a silence marker for a message that needed a reply."
(hermes-conduit#3697: 5 in 6 minutes across two Bot Chats, on a gateway
whose work updates had gone through quietly for a week.)

Until Hermes counts it, a hidden turn's silence is allowed as its internal
turns' is: nothing visible asked for a reply. Any other turn is left to
Hermes, a human's included.

A workstream's chat also shows messages Conduit put there itself: its
coordinator's, another bot's answer, a note. Nobody waits for a reply to
those either, and a worker that then only waits says [SILENT] (12 warnings in
six chats on 2026-12-21 and 22). Such a turn is told by its records, never its
words alone: this process sent it, Hermes' record of the running turn
carries Conduit's submission id, and the chat's newest user row is those
words, in one of its forms. The user's words after it,
steered or queued, are a newer row, and Hermes' rule stands.
"""

from __future__ import annotations

import functools
import importlib
import json
import logging
import pathlib
import re
import sqlite3
import threading
from contextlib import closing
from typing import Any, Callable, Optional

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

FILTERS = "gateway.response_filters"
FUNCTION = "silence_allowed"
HIDDEN = "hidden"
_GUARD_FLAG = "__conduit_hidden_silence__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_hidden_silence_guards"

# Chats this process sent a coordination message into, and whose home each is in: one list for every load.
SENT = "conduit_push_coordination_sent"
SENT_KEEP = 512

_lock = threading.Lock()
# Hermes' filters module, its own rule, and this load's guard.
_installed: Optional[tuple[Any, Callable[..., Any], Callable[..., Any]]] = None


def sent(session_id: str, home: Any) -> None:
    """Conduit is about to put a coordination message into this chat."""
    lock, rows = on_duty.holder(SENT)
    with lock:
        rows[:] = [row for row in rows if row[0] != session_id][-SENT_KEEP + 1:] + [(session_id, str(home))]


def _coordination_turn(agent_result: Any) -> bool:
    """Whether the newest user row of the chat this turn ran in is one Conduit sent there. False when it can't be read."""
    try:
        sid = agent_result.get("session_id") if isinstance(agent_result, dict) else None
        if not sid or agent_result.get("failed"):
            return False
        lock, rows = on_duty.holder(SENT)
        with lock:
            home = next((row[1] for row in rows if row[0] == sid), None)
        if home is None:
            return False
        uri = (pathlib.Path(home) / "state.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.3)) as db:
            row = db.execute("SELECT content, display_kind FROM messages WHERE session_id = ? "
                             "AND role = 'user' AND active = 1 ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
            # Who submitted the turn that is running: Hermes' own record (the row's copy of it is dropped later).
            ran = db.execute("SELECT request_id, payload_json FROM session_admissions WHERE target_session_id = ? "
                             "AND status IN ('started', 'running') ORDER BY seq DESC LIMIT 2", (sid,)).fetchall()
        if row is None or row[1] or len(ran) != 1 or not re.fullmatch(r"conduit-plugin-[a-f0-9]{32}", ran[0][0] or ""):
            return False
        if json.loads(ran[0][1]).get("text") != row[0]:
            return False
        from . import work_attribution, work_coord
        # A peer's fact as well: work that was waiting may just go on waiting.
        return row[0].startswith(work_coord.PEER_FACT) or any(work_attribution._shape(kind, row[0]) for kind in ("start", "send", "answer"))
    except Exception:  # noqa: BLE001 - Hermes' own rule then
        logger.debug("conduit_push: couldn't tell whose turn this was", exc_info=True)
        return False


def _guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def allowed(display_kind: Any, reply_expected: Optional[bool] = None, *args: Any, **kwargs: Any) -> Any:
        # A sender that says it wants a reply keeps Hermes' rule.
        if display_kind == HIDDEN and reply_expected is not True:
            return True
        if (not display_kind and reply_expected is None and kwargs.get("allow_silence") is not False
                and _coordination_turn(kwargs.get("agent_result"))):
            return True
        return own(display_kind, reply_expected, *args, **kwargs)

    functools.update_wrapper(allowed, own)
    setattr(allowed, _GUARD_FLAG, True)
    return allowed


def install() -> bool:
    """Puts the guard on Hermes' rule, once per process. False when this
    Hermes has no such rule, whose hidden turns then go as Hermes has them."""
    global _installed
    with _lock:
        if _installed is not None:
            return True
        try:
            filters = importlib.import_module(FILTERS)
        except Exception:  # noqa: BLE001 - not in Hermes' process (tests, the relay)
            logger.debug("conduit_push: no Hermes response filters to guard", exc_info=True)
            return False
        own = getattr(filters, FUNCTION, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.info("conduit_push: this Hermes has no %s, so a hidden turn's silence is left as Hermes "
                        "judges it", FUNCTION)
            return False
        guard = _guard(own)
        on_duty.put_on(ON_DUTY, filters, FUNCTION, guard)
        _installed = (filters, own, guard)
        return True


def uninstall() -> None:
    """Takes this load's guard off duty (the plugin unloads): another load's
    takes over, else Hermes' own rule goes back (on_duty)."""
    global _installed
    with _lock:
        installed, _installed = _installed, None
        if installed is not None:
            filters, own, guard = installed
            on_duty.hand_back(ON_DUTY, filters, FUNCTION, own, guard)
