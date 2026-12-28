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

A ``/compress`` typed in a desktop or phone chat, and Compress Now, is
published another way (``session.mutate``): ``compress_in_transaction`` calls
``archive_on_connection`` on its own transaction and names nothing, so all it
kept went to the archive again (1,282 rows of Herta's chat at once, the same
evening). ``install`` wraps that one too, and asks the archive on the same
transaction.

Both guards also put back how the kept rows are shown, just before they are
stored (``carried_display.put_back_stored``).

Copies already stored stay; this only stops new ones. The old copy of a kept
row stays in the table as well, set aside, but costs the page a tenth of an
archived one: 48,000 of them took it to 0.36 s, 50,000 archived ones to 3.5 s.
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
    from . import carried_display, on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_carried_display", _pathlib.Path(__file__).with_name("carried_display.py"))
    carried_display = _util.module_from_spec(_spec)
    _spec.loader.exec_module(carried_display)
    on_duty = carried_display.on_duty

logger = logging.getLogger(__name__)

ARCHIVE = "agent.conversation_compression_archive"
FUNCTION = "commit_compaction"
# Where /compress from a chat commits, by name too (persistence.sqlite.authority._mutation_publish).
PUBLISH = "persistence.sqlite.workers._compression"
PUBLISH_FUNCTION = "archive_on_connection"
_GUARD_FLAG = "__conduit_carried_rows__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_carried_rows_guards"
PUBLISH_ON_DUTY = "conduit_push_carried_rows_publish_guards"
STATE_DB = "state.db"
# The chat's live messages with a copy in the archive that Hermes gives the same place (display_identity). The unary
# plus has SQLite start from the few live rows instead of the uid index, which holds every copy (0.3 s to 0.01 s).
_ARCHIVED = """
SELECT live.message_uid FROM messages AS live
WHERE live.session_id = ? AND live.active = 1 AND +live.message_uid IS NOT NULL AND EXISTS (
    SELECT 1 FROM messages AS old WHERE old.session_id = live.session_id AND old.message_uid = live.message_uid
    AND old.display_identity = live.display_identity AND old.active = 0 AND old.compacted = 1)"""

_lock = threading.Lock()
# This load's guards: the list each is on duty in, Hermes' module, the function's name, Hermes' own, the guard.
_installed: list[tuple[str, Any, str, Callable[..., Any], Callable[..., Any]]] = []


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


def _name_kept(compacted: Any, options: dict[str, Any], in_archive: Callable[[], set[str]]) -> None:
    """Adds the kept rows to the commit's *options*, or leaves them as they are when that can't be worked out."""
    try:
        rows = carried(compacted, options, in_archive)
    except Exception:  # noqa: BLE001 - the compaction goes on as Hermes has it
        logger.warning("conduit_push: couldn't name the rows a compaction kept, so they are archived again", exc_info=True)
        return
    if rows is not None:
        options["carried_messages"] = rows


def _put_back(compacted: Any, session_id: str, read: Callable[[Callable[[sqlite3.Connection], int]], int]) -> None:
    """Gives the rows this commit stores the display fields the chat's store has for them."""
    try:
        carried_display.log_put_back(read(lambda conn: carried_display.put_back_stored(conn, session_id, compacted)))
    except Exception:  # noqa: BLE001 - the compaction goes on as Hermes has it
        logger.warning("conduit_push: couldn't put back how the rows a compaction kept are shown", exc_info=True)


def _read(db_path: Path, look: Callable[[sqlite3.Connection], int]) -> int:
    if not db_path.is_file():
        return 0
    with carried_display.reading(db_path) as conn:
        return look(conn)


def _guard_commit(own: Callable[..., Any]) -> Callable[..., Any]:
    def commit(session_db: Any, persistence: Any, session_id: Any, compacted_messages: Any, *args: Any, **options: Any) -> Any:
        _put_back(compacted_messages, str(session_id), lambda look: _read(Path(persistence.scope.profile_dir) / STATE_DB, look))
        _name_kept(compacted_messages, options, lambda: archived(
            Path(persistence.scope.profile_dir) / STATE_DB, str(session_id)))
        return own(session_db, persistence, session_id, compacted_messages, *args, **options)

    return commit


def _guard_publish(own: Callable[..., Any]) -> Callable[..., Any]:
    def publish(holder: Any, conn: Any, session_id: Any, compacted_messages: Any, *args: Any, **options: Any) -> Any:
        # A worker's own compaction comes through here too, with its rows named already (commit_compaction).
        if not args and "carried_messages" not in options:
            _put_back(compacted_messages, str(session_id), lambda look: look(conn))
            _name_kept(compacted_messages, options, lambda: {
                row[0] for row in conn.execute(_ARCHIVED, (str(session_id),))})
        return own(holder, conn, session_id, compacted_messages, *args, **options)

    return publish


_TARGETS = ((ON_DUTY, ARCHIVE, FUNCTION, _guard_commit), (PUBLISH_ON_DUTY, PUBLISH, PUBLISH_FUNCTION, _guard_publish))


def install() -> bool:
    """Puts the guards on Hermes' two commits, once per process. False when this
    Hermes has neither, whose compactions then archive what they keep too."""
    with _lock:
        if _installed:
            return True
        for on_duty_list, module, name, wrap in _TARGETS:
            try:
                owner = importlib.import_module(module)
            except Exception:  # noqa: BLE001 - not in Hermes' process (tests, the relay), or an older Hermes
                logger.debug("conduit_push: no Hermes %s to guard", module, exc_info=True)
                continue
            own = getattr(owner, name, None)
            # A guard an earlier load of the plugin left behind wraps Hermes' own.
            while callable(own) and getattr(own, _GUARD_FLAG, False):
                own = getattr(own, "__wrapped__", None)
            if not callable(own):
                logger.info("conduit_push: this Hermes has no %s, so what its compactions keep is archived too", name)
                continue
            guard = functools.update_wrapper(wrap(own), own)
            setattr(guard, _GUARD_FLAG, True)
            on_duty.put_on(on_duty_list, owner, name, guard)
            _installed.append((on_duty_list, owner, name, own, guard))
        return bool(_installed)


def uninstall() -> None:
    """Takes this load's guards off duty (the plugin unloads): another load's
    take over, else Hermes' own commits go back (on_duty)."""
    with _lock:
        installed = _installed[:]
        _installed.clear()
        for on_duty_list, owner, name, own, guard in installed:
            on_duty.hand_back(on_duty_list, owner, name, own, guard)
