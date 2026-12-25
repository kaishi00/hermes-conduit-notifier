"""A row a compaction carries into the chat's next part keeps what it was shown as.

Conduit's own turns into a chat are hidden (``prompt.submit`` with
``display_kind: "hidden"``): a bot's work update from its workstreams, Pulse's
turns, the predictive nudge. No client draws a hidden row as a message.

A context engine plugin returns the rows it keeps from ``compress()``, and
Hermes writes them as the chat's next part (or in place), each dict as it
came back (``NewMessage.from_live``). LCM-X (hermes-lcm-x 0.30.4) keeps a
row's ``message_uid``, timestamp and content but drops its ``display_kind``
and ``display_metadata``, so every work update that went through one of its
summary compactions came back as a plain user row: Raiden's Bot Chat showed
67 of them as the user's own messages after three compactions in 72 seconds
(Eric, 2026-12-06). Hermes' built-in compressor keeps them.

A turn on Hermes' gateway loses them earlier: the history it starts from is
rebuilt from the store without them (``gateway.run._build_replay_entry``),
keeping only the ``message_uid``. The engine was never given them, so
comparing its answer with what it got found nothing to put back, and 60 of
Raiden's work updates and cross-bot asks showed as the user's own (Eric,
2026-12-24). The stored row still has them.

Two parts:

- ``install`` wraps Hermes' ``_resolve_compress_call``, reached by name in
  ``agent.conversation_compression``, so the engine's ``compress`` it hands
  back puts each kept row's display fields back from the row it was: the same
  ``message_uid``, role and content, as the engine was given it or, for a
  user row given without them, as this chat's store has it. A row the engine
  changed keeps what it returned, and so does an answer that changed nothing
  (Hermes tells one by comparing). Any engine, any display kind; the model
  sees no difference, since Hermes strips display fields from every request.
  Words added to a running turn (``steer``) count only when the row is all
  Hermes' wrapper: without its kind the wrapper itself is drawn, and no client
  can read whose words it holds. A steer row that carries the turn's prompt
  as well is left to Hermes.
- ``repair_once`` puts them back on rows already stored that way, once per
  profile (again since the store is asked): a row the chat draws, live or archived, with no display kind takes the display fields of a
  row in the same store with the same ``message_uid``, role and content. The
  display columns are outside the row version a compaction's commit checks
  (``transcript_row_snapshot``), and Hermes' own triggers redraw the row's
  place in the transcript, as for its own ``display_kind`` stamp.
"""

from __future__ import annotations

import functools
import hashlib
import importlib
import json
import logging
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

COMPRESSION = "agent.conversation_compression"
FUNCTION = "_resolve_compress_call"
FIELDS = ("display_kind", "display_metadata")
_GUARD_FLAG = "__conduit_carried_display__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_carried_display_guards"
STATE_DB = "state.db"
# Written in the profile's conduit folder once its stored rows were put right.
REPAIRED = "carried-display-repaired-3"
ROLES = ("user", "assistant")
# Words added to a running turn (Hermes' STEER_DISPLAY_KIND), the user's or Conduit's, in the wrapper Hermes puts around them.
STEER = "steer"
WRAPPED = re.compile(r"\s*\[OUT-OF-BAND USER MESSAGE[^\]\n]*\]\n(.*)\n\[/OUT-OF-BAND USER MESSAGE\]\s*\Z", re.S)
_CHUNK = 400

_lock = threading.Lock()
# Hermes' compression module, its own resolver, and this load's guard.
_installed: Optional[tuple[Any, Callable[..., Any], Callable[..., Any]]] = None


def _uid(message: Any) -> str:
    uid = message.get("message_uid") if isinstance(message, dict) else None
    return uid if isinstance(uid, str) and uid else ""


def _tells(kind: Any, content: Any) -> bool:
    """Whether a row with this kind says how a copy of it is shown."""
    return bool(kind) and (kind != STEER or (isinstance(content, str) and WRAPPED.match(content) is not None))


def restore(before: Any, after: Any) -> int:
    """Puts each row of ``after`` that came back without a display kind
    back to how its row in ``before`` (same ``message_uid``, role and
    content) was shown. How many it put back."""
    if not isinstance(before, list) or not isinstance(after, list):
        return 0
    shown: dict[str, list[dict]] = {}
    for message in before:
        if _uid(message) and _tells(message.get("display_kind"), message.get("content")):
            shown.setdefault(_uid(message), []).append(message)
    if not shown:
        return 0
    # Every change is worked out before any is made, so a row that can't be read leaves the result untouched.
    changes: list[tuple[dict, dict]] = []
    for message in after:
        if not isinstance(message, dict):
            continue
        if message.get("display_kind"):
            continue
        # The first shown row with the same uid, role and content speaks for it, as in ``repair``.
        was = next((row for row in shown.get(_uid(message), ())
                    if row.get("role") == message.get("role") and row.get("content") == message.get("content")), None)
        if was is None:
            continue
        change = {"display_kind": was["display_kind"]}
        if message.get("display_metadata") is None and was.get("display_metadata") is not None:
            metadata = was["display_metadata"]
            change["display_metadata"] = dict(metadata) if isinstance(metadata, dict) else metadata
        changes.append((message, change))
    for message, change in changes:
        message.update(change)
    return len(changes)


def stored(db_path: Path, session_id: str, kept: Any) -> list[dict]:
    """The rows this chat's store shows some way for the user rows of ``kept`` that have no display kind, as
    ``restore`` reads them. A history is rebuilt without a row's outer blank space, so that never tells two apart."""
    texts: dict[str, dict[str, str]] = {}  # by uid, then by the text without its outer blank space
    for row in kept:
        if _uid(row) and row.get("role") == "user" and not row.get("display_kind") and isinstance(row.get("content"), str):
            texts.setdefault(_uid(row), {})[row["content"].strip()] = row["content"]
    if not texts or not session_id or not db_path.is_file():
        return []
    found = []
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    try:
        for uids in _chunks(list(texts)):
            for uid, content, kind, metadata in conn.execute(
                    "SELECT message_uid, content, display_kind, display_metadata FROM messages WHERE session_id = ? "
                    f"AND message_uid IN ({','.join('?' * len(uids))}) AND role = 'user' AND display_kind IS NOT NULL "
                    "ORDER BY id", (session_id, *uids)):
                text = texts[uid].get(content.strip()) if isinstance(content, str) and _tells(kind, content) else None
                if text is None:
                    continue
                try:
                    shown = json.loads(metadata) if metadata else None
                except ValueError:
                    shown = None
                found.append({"message_uid": uid, "role": "user", "content": text, "display_kind": kind,
                              "display_metadata": shown if isinstance(shown, dict) else None})
    finally:
        conn.close()
    return found


def _store_of(agent: Any) -> Optional[tuple[Path, str]]:
    """The store and the chat ``agent`` compacts, or None outside Hermes."""
    session_id = getattr(agent, "session_id", None)
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        return Path(importlib.import_module("hermes_constants").get_hermes_home()) / STATE_DB, session_id
    except Exception:  # noqa: BLE001 - the rows the engine was given are still compared
        return None


def _unchanged(messages: Any, kept: list) -> bool:
    """Whether the engine answered with the rows it was given, Hermes' own bookkeeping aside (its ``_`` keys)."""
    def plain(rows: list) -> list:
        return [{key: value for key, value in row.items() if not str(key).startswith("_")} if isinstance(row, dict) else row
                for row in rows]

    return kept is messages or (isinstance(messages, list) and len(kept) == len(messages) and plain(kept) == plain(messages))


def _carrying(compress: Callable[..., Any], store: Optional[tuple[Path, str]] = None) -> Callable[..., Any]:
    def carried(messages: Any, *args: Any, **kwargs: Any) -> Any:
        kept = compress(messages, *args, **kwargs)
        try:
            if not isinstance(kept, list) or _unchanged(messages, kept):
                return kept
            restored = restore(messages, kept)
            if store is not None:
                restored += restore(stored(*store, kept), kept)
        except Exception:  # noqa: BLE001 - the compaction goes on as the engine returned it
            logger.debug("conduit_push: couldn't put back carried rows' display fields", exc_info=True)
        else:
            if restored:
                logger.info("conduit_push: a compaction dropped %d kept row(s)' display kind; put back, so a "
                            "hidden row stays hidden", restored)
        return kept

    functools.update_wrapper(carried, compress)
    return carried


def _guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def resolve(*args: Any, **kwargs: Any) -> Any:
        resolved = own(*args, **kwargs)
        if isinstance(resolved, tuple) and len(resolved) == 2 and callable(resolved[0]):
            return (_carrying(resolved[0], _store_of(args[0] if args else None)), resolved[1])
        return resolved

    functools.update_wrapper(resolve, own)
    setattr(resolve, _GUARD_FLAG, True)
    return resolve


def install() -> bool:
    """Puts the guard on Hermes' resolver, once per process. False when this
    Hermes has none, whose compactions then keep what the engine returns."""
    global _installed
    with _lock:
        if _installed is not None:
            return True
        try:
            compression = importlib.import_module(COMPRESSION)
        except Exception:  # noqa: BLE001 - not in Hermes' process (tests, the relay)
            logger.debug("conduit_push: no Hermes compression to guard", exc_info=True)
            return False
        own = getattr(compression, FUNCTION, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.info("conduit_push: this Hermes has no %s, so a compaction's kept rows show as the context "
                        "engine returns them", FUNCTION)
            return False
        guard = _guard(own)
        on_duty.put_on(ON_DUTY, compression, FUNCTION, guard)
        _installed = (compression, own, guard)
        return True


def uninstall() -> None:
    """Takes this load's guard off duty (the plugin unloads): another load's
    takes over, else Hermes' own resolver goes back (on_duty)."""
    global _installed
    with _lock:
        installed, _installed = _installed, None
        if installed is not None:
            compression, own, guard = installed
            on_duty.hand_back(ON_DUTY, compression, FUNCTION, own, guard)


def _chunks(items: list, size: int = _CHUNK) -> Iterable[list]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _digest(content: Any) -> str:
    # A history is rebuilt without a row's outer blank space, so that never tells two apart (``stored``).
    content = content.strip() if isinstance(content, str) else content
    data = content if isinstance(content, bytes) else repr(content).encode("utf-8", "surrogatepass")
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def repair(db_path: Path) -> int:
    """Puts back the display fields of the rows a chat draws that a compaction stored
    without them, in the store at ``db_path``. How many rows it changed."""
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        if not {"id", "message_uid", "display_kind", "display_metadata", "active", "role", "content"} <= columns:
            return 0
        # Scrolling up draws the rows a compaction archived as well.
        drawn = "active = 1 OR compacted = 1" if "compacted" in columns else "active = 1"
        # The rows that were shown some way: by uid, each role and content (as a digest) it was shown with.
        shown: dict[str, dict[tuple[str, str], tuple[str, Any]]] = {}
        for uid, role, content, kind, metadata in conn.execute(
                "SELECT message_uid, role, content, display_kind, display_metadata FROM messages "
                "WHERE display_kind IS NOT NULL AND message_uid != '' AND role IN (?, ?) "
                # A reply is hidden while Hermes holds it and shown once it's settled, so a hidden copy proves nothing.
                "AND NOT (role = 'assistant' AND display_kind = 'hidden') "
                "ORDER BY id", ROLES):
            if not _tells(kind, content):
                continue
            shown.setdefault(uid, {}).setdefault((role, _digest(content)), (kind, metadata))
        if not shown:
            return 0
        candidates = [row_id for row_id, uid in conn.execute(
            f"SELECT id, message_uid FROM messages WHERE ({drawn}) AND display_kind IS NULL "
            "AND message_uid IS NOT NULL AND role IN (?, ?)", ROLES) if uid in shown]
        changes: list[tuple[str, Any, int]] = []
        for ids in _chunks(candidates):
            marks = ",".join("?" * len(ids))
            for row_id, uid, role, content in conn.execute(
                    f"SELECT id, message_uid, role, content FROM messages WHERE id IN ({marks})", ids):
                # The same row: shown with this uid, role and content.
                was = shown.get(uid, {}).get((role, _digest(content)))
                if was is not None:
                    changes.append((was[0], was[1], row_id))
        if not changes:
            return 0
        with conn:
            written = conn.executemany("UPDATE messages SET display_kind = ?, display_metadata = COALESCE(display_metadata, ?) "
                             "WHERE id = ? AND display_kind IS NULL", changes).rowcount
        # What was written: a row a writer gave a display kind meanwhile is left as it is.
        return written
    finally:
        conn.close()


def repair_once(home: Path) -> Optional[int]:
    """``repair`` on the profile at ``home``, the first time only. None when
    it was done before or there's no store."""
    home = Path(home)
    mark = home / "conduit" / REPAIRED
    db_path = home / STATE_DB
    if mark.exists() or not db_path.is_file():
        return None
    changed = repair(db_path)
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(json.dumps({"rows": changed}) + "\n", encoding="utf-8")
    if changed:
        logger.info("conduit_push: %s: put back the display kind of %d row(s) a compaction had stored without "
                    "it, so hidden rows stay hidden", home.name, changed)
    return changed


def repair_homes(homes: Iterable[Path]) -> None:
    for home in homes:
        try:
            repair_once(home)
        except Exception:  # noqa: BLE001 - one profile never stops the others; it tries again next start
            logger.warning("conduit_push: couldn't put back carried rows' display kind for %s", Path(home).name,
                           exc_info=True)


def start_repair(homes: Iterable[Path]) -> threading.Thread:
    """``repair_homes`` off the plugin's load."""
    thread = threading.Thread(target=repair_homes, args=(list(homes),), name="conduit-carried-display",
                              daemon=True)
    thread.start()
    return thread
