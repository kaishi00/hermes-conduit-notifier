"""Bounded, explicit current-turn notification opt-outs; no history inference.

The handler validates intent only. Native pre/post identity is the authority:
bounded hooks run in worker threads and the dispatcher omits handler turn IDs.
Unknown lifecycle/rotation metadata fails open, accepting an extra alert.
"""
from __future__ import annotations

import json
import threading
from collections import OrderedDict
from typing import Any, NamedTuple


class _Intent(NamedTuple):
    turn: str
    call: tuple[str, str, str] | None = None
    marked: bool = False


def _identified(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


class ProgressIntent:
    def __init__(self, limit: int = 512) -> None:
        self._lock = threading.Lock()
        self._limit = limit
        self._sessions: OrderedDict[tuple[str, str], _Intent] = OrderedDict()

    def _put(self, key: tuple[str, str], value: _Intent) -> None:
        # Caller holds the lock. One turn and last call per home/session.
        self._sessions.pop(key, None)
        self._sessions[key] = value
        while len(self._sessions) > self._limit:
            self._sessions.popitem(last=False)

    def started(self, home: Any, session: Any, turn: Any) -> None:
        if not _identified(session):
            self.clear()  # unknown owner: never retain a possibly stale opt-out
            return
        key = (str(home), session)
        with self._lock:
            self._sessions.pop(key, None)
            if _identified(turn):
                self._put(key, _Intent(turn))

    def tool_attempt(self, home: Any, session: Any, turn: Any, task: Any,
                     call: Any, tool: Any, owner: Any = None) -> None:
        if not _identified(session):
            # A call with no session id (a tool an execute_code script runs)
            # takes back only the chat it's known to be from; other chats keep
            # their marks. An owner nobody knows clears them all.
            if _identified(owner):
                with self._lock:
                    self._sessions.pop((str(home), owner), None)
            else:
                self.clear()
            return
        key = (str(home), session)
        with self._lock:
            self._sessions.pop(key, None)  # any later attempt retracts intent
            if _identified(turn):
                native = (task, call, tool) if all(map(_identified, (task, call, tool))) else None
                self._put(key, _Intent(turn, native))

    def progress_result(self, home: Any, session: Any, turn: Any, task: Any,
                        call: Any, tool: Any, args: Any, result: Any, status: Any) -> bool:
        if not all(map(_identified, (session, turn, task, call, tool))):
            return False
        asked = tool == "conduit_notify" and isinstance(args, dict) and args.get("progress_only") is True
        # Only a progress-only conduit_notify's result is read: any other tool's output is never parsed here.
        if asked and isinstance(result, str):
            try:
                result = json.loads(result) if len(result) <= 1_000_000 else None
            except (ValueError, TypeError):
                result = None
        key = (str(home), session)
        with self._lock:
            current = self._sessions.get(key)
            if current is None or current.turn != turn or current.call != (task, call, tool):
                return False
            marked = (asked and status == "ok"
                      and isinstance(result, dict) and result.get("ok") is True
                      and result.get("progress_requested") is True)
            self._put(key, _Intent(turn, marked=marked))  # consume once, even failure
            return marked

    def quiet(self, home: Any, session: Any, turn: Any) -> bool:
        if not _identified(session) or not _identified(turn):
            return False
        with self._lock:
            current = self._sessions.get((str(home), session))
            return bool(current and current.turn == turn and current.marked)

    def ended(self, home: Any, session: Any, turn: Any) -> None:
        if not _identified(session):
            self.clear()
            return
        key = (str(home), session)
        with self._lock:
            current = self._sessions.get(key)
            if current and (not _identified(turn) or current.turn == turn):
                del self._sessions[key]

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()


readiness = ProgressIntent()
