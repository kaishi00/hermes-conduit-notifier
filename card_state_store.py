"""Interactive cards' state: the values an interactive card (a composed card
with state and code) holds as the user left them, kept on the host so every
one of their Conduits draws the card the same, and Hermes hears what changed.

A card runs on the device and keeps its state there while the user drags or
types; Conduit saves it here once they stop (a debounce, never a save per
frame), with the chat's ids (a chat is known by more than one), the card's
key (its live name, else its title, else "card", as checklists), its title
and its whole state, in the card's own shape: a list of
``{name, number|text|on|numbers|texts}``. The newest save wins. Hermes hears
a changed card once, at the chat's next turn (``note``, from the plugin's
pre_llm_call hook).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from . import card_schema
from .checklist_store import LOCK_WAIT_S, _exclusive, _held, _left, _sync_directory

FILE_NAME = "conduit-card-state.json"
MAX_CARDS = 200
# What the whole file may hold: the oldest cards go first past it.
MAX_FILE_CHARS = 8 * 1024 * 1024
MAX_SESSIONS_PER_WRITE = 4
MAX_SESSION_CHARS = 200
MAX_KEY_CHARS = 80
DEFAULT_KEY = "card"
# The runtime's own limits (cards/runtime.js), so a save holds what a card can.
MAX_STATE = card_schema.MAX_STATE
MAX_TEXT = 500
MAX_TEXTS = 100
MAX_TEXTS_ITEM = 200
MAX_NUMBERS = 200
# What Hermes reads of one value, and of one card.
MAX_NOTE_VALUE = 200
MAX_NOTE_CHARS = 2000
# A card nobody touched in this long is forgotten.
KEEP_S = 90 * 24 * 3600
_NAME = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_TYPES = ("number", "text", "on", "numbers", "texts")

_lock = threading.Lock()


class CardStateError(ValueError):
    pass


def card_key(card: dict[str, Any]) -> str:
    """The key a card's state is kept under: its live name, else its title,
    else "card" (Conduit works it out the same way)."""
    for field in ("live", "title"):
        value = card.get(field)
        if isinstance(value, str) and value.strip():
            return _clean(value, MAX_KEY_CHARS).lower()
    return DEFAULT_KEY


def _clean(text: Any, limit: int) -> str:
    if not isinstance(text, str):
        return ""
    return card_schema.clean_text(text)[:limit].rstrip()


def _sessions(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise CardStateError("sessions is a list of the chat's ids")
    sessions = [_clean(item, MAX_SESSION_CHARS) for item in value[:MAX_SESSIONS_PER_WRITE]]
    sessions = list(dict.fromkeys(item for item in sessions if item))
    if not sessions:
        raise CardStateError("sessions needs the chat's id")
    return sessions


def _value(kind: str, raw: Any) -> Any:
    """A state value of its type, as the runtime keeps it; None if it isn't one."""
    if kind == "number":
        return raw if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw == raw \
            and abs(raw) != float("inf") else None
    if kind == "text":
        return card_schema.clean_typed(raw)[:MAX_TEXT] if isinstance(raw, str) else None
    if kind == "on":
        return raw if isinstance(raw, bool) else None
    if not isinstance(raw, list):
        return None
    if kind == "numbers":
        numbers = raw[:MAX_NUMBERS]
        return numbers if all(_value("number", item) is not None for item in numbers) else None
    texts = raw[:MAX_TEXTS]
    if not all(isinstance(item, str) for item in texts):
        return None
    return [card_schema.clean_typed(item)[:MAX_TEXTS_ITEM] for item in texts]


def _state(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise CardStateError("state is the card's list of {name, and its value}")
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in value[:MAX_STATE]:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not _NAME.match(raw["name"]):
            raise CardStateError("each state value has a name the card's code can use")
        kinds = [kind for kind in _TYPES if kind in raw]
        if len(kinds) != 1:
            raise CardStateError(f"{raw['name']} needs one of {', '.join(_TYPES)}")
        held = _value(kinds[0], raw[kinds[0]])
        if held is None:
            raise CardStateError(f"{raw['name']} isn't a {kinds[0]} value")
        if raw["name"] not in seen:
            seen.add(raw["name"])
            entries.append({"name": raw["name"], kinds[0]: held})
    return entries


def _shown(entry: dict[str, Any]) -> str:
    """One state value as Hermes reads it."""
    kind = next(kind for kind in _TYPES if kind in entry)
    value = entry[kind]
    if kind == "on":
        text = "on" if value else "off"
    elif kind == "number":
        text = card_schema._cell(value)
    else:
        text = json.dumps(value, ensure_ascii=False)
    if len(text) > MAX_NOTE_VALUE:
        text = text[:MAX_NOTE_VALUE].rstrip() + " …"
    return f"{entry['name']} {text}"


class CardStateStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time):
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def _load(self) -> dict[str, Any]:
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {"cards": []}
        if not isinstance(state, dict) or not isinstance(state.get("cards"), list):
            return {"cards": []}
        now = self.clock()
        kept = [entry for entry in state["cards"] if _well_formed(entry) and now - entry["updated_at"] < KEEP_S]
        # Whether the file still holds what reading it left out, so the next
        # locked change writes it without them.
        return {"cards": kept, "stale": len(kept) != len(state["cards"])}

    @contextmanager
    def _locked(self, wait: float | None = None) -> Iterator[dict[str, Any]]:
        """Load, let the caller change, then save, under a lock file: the
        dashboard saves while the agent marks a change heard, in another
        process."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        started = time.monotonic()
        with _held(_lock, wait), open(lock_path, "a+b") as handle, _exclusive(handle, _left(wait, started)):
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            state = self._load()
            stale = state.pop("stale", False)
            before = json.dumps(state, sort_keys=True)
            yield state
            if stale or json.dumps(state, sort_keys=True) != before:
                self._save(state)

    def _save(self, state: dict[str, Any]) -> None:
        handle, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".conduit-card-state-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(state, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            _sync_directory(self.path.parent)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    # --- what Conduit calls --------------------------------------------------

    def states(self, sessions: Any) -> dict[str, list[dict[str, Any]]]:
        """Each interactive card of the chat (by key) and its saved state,
        the newest save when two of the chat's ids hold one."""
        wanted = set(_sessions(sessions))
        found: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        for entry in self._load()["cards"]:
            if entry["session"] in wanted:
                held = found.get(entry["key"])
                if held is None or held[0] < entry["updated_at"]:
                    found[entry["key"]] = (entry["updated_at"], entry["state"])
        return {key: state for key, (_, state) in found.items()}

    def save(self, body: Any) -> dict[str, list[dict[str, Any]]]:
        """A card's state as the user left it; answers the chat's states."""
        if not isinstance(body, dict):
            raise CardStateError("Expected a JSON object")
        sessions = _sessions(body.get("sessions"))
        key = _clean(body.get("key"), MAX_KEY_CHARS).lower()
        if not key:
            raise CardStateError("key names the card")
        title = _clean(body.get("title"), MAX_KEY_CHARS)
        state_now = _state(body.get("state"))
        with self._locked() as state:
            now = self.clock()
            same = [entry for entry in state["cards"] if entry["session"] in sessions and entry["key"] == key]
            newest = max(same, key=lambda entry: entry["updated_at"], default=None)
            # A retried or repeated save is news only if Hermes hadn't heard it.
            heard = bool(newest and newest["heard"] and (newest["state"], newest["title"]) == (state_now, title))
            kept = [entry for entry in state["cards"] if entry not in same]
            write = uuid.uuid4().hex
            for session in sessions:
                kept.append({"session": session, "key": key, "title": title, "state": state_now,
                             "updated_at": now, "heard": heard, "write": write})
            kept.sort(key=lambda entry: entry["updated_at"])
            kept = kept[-MAX_CARDS:]
            while len(kept) > 1 and len(json.dumps(kept, ensure_ascii=False)) > MAX_FILE_CHARS:
                kept.pop(0)
            state["cards"] = kept
        return self.states(sessions)

    # --- what Hermes hears ---------------------------------------------------

    def note(self, session_id: Any) -> str | None:
        """The chat's interactive cards the user changed since Hermes last
        heard, once, for this turn's context."""
        session = _clean(session_id, MAX_SESSION_CHARS)
        if not session or not self.path.exists():
            return None
        with self._locked(wait=LOCK_WAIT_S) as state:
            changed = [entry for entry in state["cards"] if entry["session"] == session and not entry["heard"]]
            written = {entry["write"] for entry in changed}
            for entry in state["cards"]:
                if entry["write"] in written:
                    entry["heard"] = True
        lines = []
        for entry in changed:
            values = "; ".join(_shown(item) for item in entry["state"]) or "nothing"
            line = f'[Conduit: the user changed the card "{entry["title"] or entry["key"]}" in this chat. Now: {values}.]'
            if len(line) > MAX_NOTE_CHARS:
                line = line[:MAX_NOTE_CHARS - 3].rstrip() + " …]"
            lines.append(line)
        return "\n".join(lines) or None


def _well_formed(entry: Any) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("session"), str) and isinstance(entry.get("key"), str)
            and isinstance(entry.get("title"), str) and isinstance(entry.get("state"), list)
            and isinstance(entry.get("write"), str) and isinstance(entry.get("heard"), bool)
            and isinstance(entry.get("updated_at"), (int, float)) and not isinstance(entry.get("updated_at"), bool))
