"""The messages a compaction keeps are archived once, not at every compaction.

A compaction in place archives the rows of the context it was given and
stores what the engine returned as the chat's new context. A row the engine
kept word for word is then in both, so Hermes sets its old copy aside (out of
the transcript and of search) when it knows the row was kept: its own
compressor marks those rows (``_compaction_tail``). A context engine plugin
doesn't. LCM-X keeps most of a chat at a time, and each of its compactions
left another copy of all of it in the archive. Herta's Bot Chat grew to
213,000 stored rows for about 8,100 messages in three days, and Hermes, which
passes over every copy to find the newest messages, took 17 seconds for the
page the chat opens on (Eric, 2026-12-26).

``install`` wraps Hermes' ``commit_compaction``, reached by name in
``agent.conversation_compression_archive`` as the commit does. The rows of the
answer before the tail Hermes counted itself (``tail_count``: its compressor's,
or what ``/compress here N`` protects) whose message already has a copy in the
archive are named as carried (``carried_messages``, Hermes' own way
for kept rows that aren't the chat's end). Hermes checks each one inside the
commit against the stored row with that uid: its text, tools and every field
the model reads have to be the same, else the old row goes to the archive as
history. So a row the engine changed, or one that was never stored, is left
as it was.

A message's first archived copy has to stay: Hermes places a message by the
first of its copies that the chat shows. With none left, a message kept from
before one that was summarized would show after it.

Copies already stored stay; this only stops new ones. A ``/compress`` typed in
a desktop or phone chat is published another way (``session.mutate``), which
still archives what it kept: one copy for each time someone asks, no pile.
"""

from __future__ import annotations

import functools
import importlib
import logging
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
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

ARCHIVE = "agent.conversation_compression_archive"
FUNCTION = "commit_compaction"
_GUARD_FLAG = "__conduit_carried_rows__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_carried_rows_guards"
STATE_DB = "state.db"
# The chat's live messages with a copy in the archive that Hermes gives the same place (display_identity). The unary
# plus has SQLite start from the few live rows instead of the uid index, which holds every copy (0.3 s to 0.01 s).
_ARCHIVED = """
SELECT live.message_uid FROM messages AS live
WHERE live.session_id = ? AND live.active = 1 AND +live.message_uid IS NOT NULL AND EXISTS (
    SELECT 1 FROM messages AS old WHERE old.session_id = live.session_id AND old.message_uid = live.message_uid
    AND old.display_identity = live.display_identity AND old.active = 0 AND old.compacted = 1)"""

_lock = threading.Lock()
# Hermes' archive module, its own commit, and this load's guard.
_installed: Optional[tuple[Any, Callable[..., Any], Callable[..., Any]]] = None


def archived(db_path: Path, session_id: str) -> set[str]:
    """The uids of the chat's live messages that the archive already has a copy of."""
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)) as conn:
        return {row[0] for row in conn.execute(_ARCHIVED, (session_id,))}


def carried(compacted: Any, options: dict[str, Any], in_archive: Callable[[], set[str]]) -> Optional[list]:
    """The rows to name as carried for this commit, or None to leave it as Hermes has it: no row before the
    tail Hermes counted (``tail_count``) has a copy in the archive."""
    if not isinstance(compacted, list):
        return None
    rows = [row for row in compacted[:max(0, len(compacted) - int(options.get("tail_count") or 0))]
            if isinstance(row, dict) and isinstance(row.get("message_uid"), str) and row["message_uid"]]
    if not rows:
        return None
    named = list(options.get("carried_messages") or ())
    # A row named twice would be the same claim twice; the first one stands.
    held = {row.get("message_uid") for row in named if isinstance(row, dict)}
    copied = in_archive()
    kept = [row for row in rows if row["message_uid"] in copied and row["message_uid"] not in held]
    return named + kept if kept else None


def _guard(own: Callable[..., Any]) -> Callable[..., Any]:
    def commit(session_db: Any, persistence: Any, session_id: Any, compacted_messages: Any, *args: Any, **options: Any) -> Any:
        try:
            rows = carried(compacted_messages, options, lambda: archived(
                Path(persistence.scope.profile_dir) / STATE_DB, str(session_id)))
        except Exception:  # noqa: BLE001 - the compaction goes on as Hermes has it
            logger.warning("conduit_push: couldn't name the rows a compaction kept, so they are archived again", exc_info=True)
            rows = None
        if rows is not None:
            options["carried_messages"] = rows
        return own(session_db, persistence, session_id, compacted_messages, *args, **options)

    functools.update_wrapper(commit, own)
    setattr(commit, _GUARD_FLAG, True)
    return commit


def install() -> bool:
    """Puts the guard on Hermes' commit, once per process. False when this
    Hermes has none, whose compactions then archive what they keep too."""
    global _installed
    with _lock:
        if _installed is not None:
            return True
        try:
            archive = importlib.import_module(ARCHIVE)
        except Exception:  # noqa: BLE001 - not in Hermes' process (tests, the relay), or an older Hermes
            logger.debug("conduit_push: no Hermes compaction commit to guard", exc_info=True)
            return False
        own = getattr(archive, FUNCTION, None)
        # A guard an earlier load of the plugin left behind wraps Hermes' own.
        while callable(own) and getattr(own, _GUARD_FLAG, False):
            own = getattr(own, "__wrapped__", None)
        if not callable(own):
            logger.info("conduit_push: this Hermes has no %s, so a context engine's kept rows are archived too", FUNCTION)
            return False
        guard = _guard(own)
        on_duty.put_on(ON_DUTY, archive, FUNCTION, guard)
        _installed = (archive, own, guard)
        return True


def uninstall() -> None:
    """Takes this load's guard off duty (the plugin unloads): another load's
    takes over, else Hermes' own commit goes back (on_duty)."""
    global _installed
    with _lock:
        installed, _installed = _installed, None
        if installed is not None:
            archive, own, guard = installed
            on_duty.hand_back(ON_DUTY, archive, FUNCTION, own, guard)
