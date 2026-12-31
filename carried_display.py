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

Hermes also joins user rows that follow each other into one before a turn
(``session_rules.turns._merge_consecutive_users``), and the next compaction
stores the joined row. A workstream's result or a scheduled job's report,
posted between turns, was joined so to what came next: a hidden work update,
or the user's own message. The new row has neither's display kind, so all of
it was drawn as the user's (Eric, 2026-12-25). It names the rows it holds
(``absorbed_message_uids``), which are still stored, so what each part was is
known exactly (``joined``): only the user's words are drawn, else the note,
else nothing. The words to draw go where Hermes keeps those of a message it
withheld from the model (``display_metadata.withheld_prompt``), which every
transcript view of Hermes shows instead of the content. The content, all the
model sees, stays.

Three parts:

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
  as well is left to Hermes. A joined row gets its fields from the rows it holds.
- ``put_back_stored`` does the same for the rows a compaction is about to store
  (carried_rows asks, at both of Hermes' commits). The first part leaves an
  answer that changed nothing alone, and sees no row that joins the answer
  later: a joined row was then stored without its marks, and every later
  compaction stored it again so (notifier#2113).
- ``repair_once`` puts them back on rows already stored that way, once per
  profile: a row the chat draws, live or archived, with no display kind takes the display fields of a
  row in the same store with the same ``message_uid``, role and content. The
  display columns are outside the row version a compaction's commit checks
  (``transcript_row_snapshot``), and Hermes' own triggers redraw the row's
  place in the transcript, as for its own ``display_kind`` stamp. Joined rows
  are looked at again at every start: they are few, and nothing else would put
  one right that was stored without its marks since.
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
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

try:
    from . import artifacts_index, on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    def _beside(name: str) -> Any:
        spec = _util.spec_from_file_location("conduit_push_" + name, _pathlib.Path(__file__).with_name(name + ".py"))
        module = _util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    artifacts_index, on_duty = _beside("artifacts_index"), _beside("on_duty")

logger = logging.getLogger(__name__)

COMPRESSION = "agent.conversation_compression"
FUNCTION = "_resolve_compress_call"
FIELDS = ("display_kind", "display_metadata")
_GUARD_FLAG = "__conduit_carried_display__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_carried_display_guards"
STATE_DB = "state.db"
# Written in the profile's conduit folder once its stored rows were put right.
REPAIRED = "carried-display-repaired-5"
ROLES = ("user", "assistant")
# Words added to a running turn (Hermes' STEER_DISPLAY_KIND), the user's or Conduit's, in the wrapper Hermes puts around them.
STEER = "steer"
WRAPPED = re.compile(r"\s*\[OUT-OF-BAND USER MESSAGE[^\]\n]*\]\n(.*)\n\[/OUT-OF-BAND USER MESSAGE\]\s*\Z", re.S)
_CHUNK = 400
# On a joined row: the uids of the rows after its first, in the order of their words (session_rules.turns).
ABSORBED = "_absorbed_message_uids"
ABSORBED_COLUMN = "absorbed_message_uids"
# What a transcript view draws in place of a user row's content (session_rules.turns.WITHHELD_PROMPT).
DRAWN = "withheld_prompt"
HIDDEN = "hidden"
# Rows drawn as a note or a notice, never as the user's message (Hermes' display kinds).
NOTES = ("internal_notification", "process_complete", "async_delegation_complete", "model_switch")
# How the plugin names what it submits (work_attribution). Not whose words they are: NOTE_HEAD below.
OWN_SUBMISSION = "conduit-plugin-"
# The id a note gets. A guest's message, a hand-off and a request have their own after the prefix.
NOTE_SUBMISSION = re.compile(r"conduit-plugin-[0-9a-f]{32}")
# How the notes a workstream gets open (work_attribution._HEAD). The id alone doesn't say the plugin wrote the words: what
# the user says on a Watch call, a reply typed on the Work panel and a guest's message are sent through it too.
NOTE_HEAD = re.compile(r"\s*(?:[^\n]+, who coordinates this work, passes on:\n|[^\n]+ (?:answered|is still on) A\d+, the ask [^\n]+ for this work[.,]"
                       r"|Urgent peer fact, )")
REPORT, DELEGATION = "internal_notification", "async_delegation_complete"
# A note's proof that it was delivered: its own row's, never a joined one's.
RECEIPTS = ("completion_note", "completion_admission")
# On a joined row this marked: the uids it was joined from after the first. Without it, ``DRAWN`` is Hermes' own.
JOINED = "conduit_joined"
_JOINT = "\n\n"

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


def _uids(value: Any) -> list[str]:
    """The uids a joined row absorbed, live or as its column holds them."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [uid for uid in value if isinstance(uid, str) and uid] if isinstance(value, list) else []


def _metadata(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _unfolded(content: str) -> str:
    """A row's own words, without the summary Hermes' own compaction can fold into it (``artifacts_index._own_text``, whole)."""
    header, delimiter = artifacts_index.MERGED_PRIOR_HEADER, artifacts_index.MERGED_SUMMARY_DELIMITER
    if content.startswith(header) and delimiter in content:
        return content[len(header):content.index(delimiter)].strip()
    _, marker, words = content.partition(artifacts_index.SUMMARY_END_MARKER)
    return words.lstrip() if marker else content


def _parts(uids: list[str], content: str, rows: dict[str, list[tuple[str, Any, Any]]]) -> Optional[list[tuple[str, Any, dict]]]:
    """The (words, display kind, metadata) of each row ``uids`` names, when their texts, in that order with a blank line
    between, are ``content`` exactly. None when they aren't."""
    def after(at: int, n: int) -> Optional[list[tuple[str, Any, dict]]]:
        if n == len(uids):
            return [] if at == len(content) else None
        if n:
            if not content.startswith(_JOINT, at):
                return None
            at += len(_JOINT)
        # A copy that kept its kind speaks for the ones that lost it, as in ``restore``.
        for text, kind, metadata in sorted(rows.get(uids[n], ()), key=lambda row: row[1] is None):
            # A history is rebuilt without outer blank space: a row's own, or the joined row's at either end.
            for words in dict.fromkeys((text, text.strip(), text.lstrip(), text.rstrip())):
                rest = after(at + len(words), n + 1) if words and content.startswith(words, at) else None
                if rest is not None:
                    return [(words, kind, _metadata(metadata)), *rest]
        return None

    return after(0, 0)


def _plugin_sent(metadata: dict) -> bool:
    return str(metadata.get("submission_id") or "").startswith(OWN_SUBMISSION)


def _note_sent(metadata: dict) -> bool:
    return bool(NOTE_SUBMISSION.fullmatch(str(metadata.get("submission_id") or "")))


def joined(uids: list[str], content: Any, rows: dict[str, list[tuple[str, Any, Any]]], metadata: Any = None) -> Optional[dict]:
    """The display fields of a row Hermes joined from the rows ``uids`` names, in that order: the user's words alone when it
    has any, else its report's card, else its notice, else hidden. ``rows``: every (content, display kind, metadata) stored
    under a uid that isn't itself joined; ``metadata``: the row's own. None when it doesn't add up, or no part has a kind to
    go by and they aren't all notes the plugin wrote: it stays as it is."""
    found = _parts(uids, _unfolded(content), rows) if isinstance(content, str) and len(uids) > 1 else None
    if found is None:
        return None
    has_kind = any(kind for _, kind, _ in found)
    # Every part lost its display kind: the plugin sent them all, and each reads as a note it writes.
    all_own = not has_kind and all(_note_sent(given) and NOTE_HEAD.match(words) for words, _, given in found)
    if not has_kind and not all_own:
        return None
    if any(kind and kind != HIDDEN and kind not in NOTES for _, kind, _ in found):
        return None  # a steer's wrapper or a refused message has a drawing of its own
    own = [] if all_own else [(words, given) for words, kind, given in found if not kind]
    if any(_plugin_sent(given) for _, given in own):
        return None  # a coordinator's note: work_attribution says whose it is
    # What the row kept of a part's metadata says nothing of the whole: a client draws a note by it (``completion_note``).
    theirs = {DRAWN, JOINED, *RECEIPTS, *(key for _, kind, given in found if kind for key in given if not key.startswith("submission_id"))}
    kept = {key: value for key, value in _metadata(metadata).items() if key not in theirs}
    kept[JOINED] = uids[1:]
    if own:
        return {"display_kind": None, "display_metadata": {**kept, DRAWN: _JOINT.join(words for words, _ in own)}}
    notes = [] if all_own else [part for part in found if part[1] != HIDDEN]
    if not notes:
        return {"display_kind": HIDDEN, "display_metadata": kept}
    reports = [part for part in notes if part[1] == REPORT]
    if len(reports) > 1:  # no one card is right for them all: a notice, each report under the line that names it
        return {"display_kind": REPORT, "display_metadata": {
            **kept, DRAWN: _JOINT.join([f"{len(reports)} reports, stored together:", *(words for words, _, _ in reports)])}}
    words, kind, given = (reports or notes)[0]
    # The note's own row stays its receipt: a second one reads as a conflict (work_runtime.deliver).
    kept = {**{key: value for key, value in _metadata(metadata).items() if key in RECEIPTS}, **kept,
            **({key: value for key, value in given.items() if key not in RECEIPTS} if reports or len(notes) == 1 else {})}
    if kind in (REPORT, DELEGATION):  # the others are drawn as a title, never their text
        kept[DRAWN] = words
    return {"display_kind": kind, "display_metadata": kept}


def _refitted(kind: Any, metadata: Any, uids: list[str], content: Any, whole: dict[str, list[tuple[str, Any, Any]]]) -> Optional[tuple[Any, dict]]:
    """The (kind, metadata) a joined row should have, or None when it's right already. Hermes can join one more message to a
    row that was marked, keeping its marks, which then leave that message out: they're worked out again, or taken off."""
    given = _metadata(metadata)
    if given.get(JOINED) == uids[1:] or (DRAWN in given and JOINED not in given):  # done, or Hermes' own
        return None
    fields = joined(uids, content, whole, given)
    if fields is None and JOINED not in given:
        return None
    if fields is None:  # nor may it stay a note's card, or hidden: it holds a message those say nothing of
        return None, {} if kind else {key: value for key, value in given.items() if key not in (DRAWN, JOINED)}
    if fields["display_kind"] == HIDDEN == kind:
        return None
    return fields["display_kind"], fields["display_metadata"]


def _whole_rows(conn: sqlite3.Connection, where: str, values: Iterable[Any]) -> dict[str, list[tuple[str, Any, Any]]]:
    """``joined``'s ``rows``: the stored user rows ``where`` picks that Hermes didn't join itself."""
    rows: dict[str, list[tuple[str, Any, Any]]] = {}
    for uid, *row in conn.execute(f"SELECT message_uid, content, display_kind, display_metadata FROM messages WHERE {where} "
                                  f"AND role = 'user' AND {ABSORBED_COLUMN} IS NULL AND typeof(content) = 'text' ORDER BY id",
                                  tuple(values)):
        rows.setdefault(uid, []).append(tuple(row))
    return rows


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(messages)")}


def restore_joined(conn: sqlite3.Connection, session_id: str, kept: Any) -> int:
    """Gives each joined row of ``kept`` the display fields the rows it holds say (``joined``). How many."""
    rows = [row for row in kept if _uid(row) and row.get("role") == "user" and _uids(row.get(ABSORBED))]
    if not rows or not session_id or ABSORBED_COLUMN not in _columns(conn):
        return 0
    wanted = list(dict.fromkeys(uid for row in rows for uid in (_uid(row), *_uids(row.get(ABSORBED)))))
    whole: dict[str, list[tuple[str, Any, Any]]] = {}
    said: dict[tuple[str, str], tuple[Any, dict]] = {}
    for uids in _chunks(wanted):
        marks = ",".join("?" * len(uids))
        whole.update(_whole_rows(conn, f"session_id = ? AND message_uid IN ({marks})", (session_id, *uids)))
        # A chat that went on under a new id has the joined row, as an earlier compaction marked it, but not its parts.
        for uid, content, kind, metadata in conn.execute(
                f"SELECT message_uid, content, display_kind, display_metadata FROM messages WHERE session_id = ? "
                f"AND message_uid IN ({marks}) AND role = 'user' AND {ABSORBED_COLUMN} IS NOT NULL "
                "AND typeof(content) = 'text' ORDER BY id", (session_id, *uids)):
            if kind == HIDDEN or JOINED in _metadata(metadata):
                said[uid, content.strip()] = kind, _metadata(metadata)
    count = 0
    for row in rows:
        uids, content = [_uid(row), *_uids(row[ABSORBED])], row.get("content")
        fields = _refitted(row.get("display_kind"), row.get("display_metadata"), uids, content, whole)
        if (fields is None or JOINED not in fields[1]) and isinstance(content, str) and not row.get("display_kind"):
            before = said.get((uids[0], content.strip()))
            if before and before[1].get(JOINED, uids[1:]) == uids[1:]:
                fields = before[0], {**_metadata(row.get("display_metadata")), **before[1]}
        if fields is None or (JOINED in _metadata(row.get("display_metadata")) and fields[1] == _metadata(row.get("display_metadata"))):
            continue
        if fields[0]:
            row["display_kind"] = fields[0]
        else:
            row.pop("display_kind", None)
        row["display_metadata"] = fields[1]
        count += 1
    return count


def stored(conn: sqlite3.Connection, session_id: str, kept: Any) -> list[dict]:
    """The rows this chat's store shows some way for the user rows of ``kept`` that have no display kind, as
    ``restore`` reads them. A history is rebuilt without a row's outer blank space, so that never tells two apart."""
    texts: dict[str, dict[str, str]] = {}  # by uid, then by the text without its outer blank space
    for row in kept:
        if _uid(row) and row.get("role") == "user" and not row.get("display_kind") and isinstance(row.get("content"), str):
            texts.setdefault(_uid(row), {})[row["content"].strip()] = row["content"]
    if not texts or not session_id:
        return []
    found = []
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
    return found


def put_back(conn: sqlite3.Connection, session_id: str, kept: Any) -> int:
    """Gives the user rows of ``kept``, about to be stored as this chat's, the display fields its store has for them. How many."""
    return restore(stored(conn, session_id, kept), kept) + restore_joined(conn, session_id, kept)


def put_back_stored(conn: sqlite3.Connection, session_id: str, kept: Any) -> int:
    """``put_back`` for rows a commit is about to store. A row whose live copy isn't marked as joined isn't marked here,
    and one stored without display fields gets none: Hermes tells that copy by them too (``coverage._same_version``), and
    one that differs it stores twice, or refuses the commit over. ``repair_once`` puts both right at the next start."""
    if not isinstance(kept, list):
        return 0
    rows = [row for row in kept if _uid(row) and row.get("role") == "user" and isinstance(row.get("content"), str)]
    unmarked: dict[tuple[str, str], Any] = {}  # the live copy's display kind
    for uids in _chunks(list(dict.fromkeys(map(_uid, rows)))):
        unmarked.update(((uid, content.strip()), kind) for uid, content, kind, metadata in conn.execute(
            "SELECT message_uid, content, display_kind, display_metadata FROM messages WHERE session_id = ? AND active = 1 "
            f"AND role = 'user' AND message_uid IN ({','.join('?' * len(uids))}) AND typeof(content) = 'text'",
            (session_id, *uids)) if JOINED not in _metadata(metadata))
    kinds = [(row, unmarked.get((_uid(row), row["content"].strip()), JOINED)) for row in rows]
    shown = [row for row, kind in kinds if kind is not None]
    return restore(stored(conn, session_id, shown), shown) + restore_joined(
        conn, session_id, [row for row, kind in kinds if kind is JOINED])


def reading(db_path: Path) -> closing:
    """The store at ``db_path``, to read, closed after the ``with``."""
    return closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0))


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


def log_put_back(restored: int) -> None:
    if restored:
        logger.info("conduit_push: a compaction dropped %d kept row(s)' display kind; put back, so a "
                    "hidden row stays hidden and a joined one shows only the user's words", restored)


def _carrying(compress: Callable[..., Any], store: Optional[tuple[Path, str]] = None) -> Callable[..., Any]:
    def carried(messages: Any, *args: Any, **kwargs: Any) -> Any:
        kept = compress(messages, *args, **kwargs)
        try:
            if not isinstance(kept, list) or _unchanged(messages, kept):
                return kept
            restored = restore(messages, kept)
            if store is not None and store[0].is_file():
                with reading(store[0]) as conn:
                    restored += put_back(conn, store[1], kept)
        except Exception:  # noqa: BLE001 - the compaction goes on as the engine returned it
            logger.debug("conduit_push: couldn't put back carried rows' display fields", exc_info=True)
        else:
            log_put_back(restored)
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


def _drawn(columns: set[str]) -> str:
    """The rows a chat draws: scrolling up draws the ones a compaction archived as well."""
    return "active = 1 OR compacted = 1" if "compacted" in columns else "active = 1"


def _repair_joined(conn: sqlite3.Connection, drawn: str) -> int:
    """``restore_joined`` for the joined rows already stored."""
    rows = conn.execute(
        f"SELECT id, message_uid, {ABSORBED_COLUMN}, content, display_kind, display_metadata FROM messages "
        f"WHERE ({drawn}) AND role = 'user' AND message_uid != '' AND {ABSORBED_COLUMN} IS NOT NULL "
        "AND typeof(content) = 'text'").fetchall()
    whole: dict[str, list[tuple[str, Any, Any]]] = {}
    for uids in _chunks(list(dict.fromkeys(uid for row in rows for uid in (row[1], *_uids(row[2]))))):
        whole.update(_whole_rows(conn, f"message_uid IN ({','.join('?' * len(uids))})", uids))
    changes = []
    for row_id, uid, absorbed, content, kind, metadata in rows:
        fields = _refitted(kind, metadata, [uid, *_uids(absorbed)], content, whole) if _uids(absorbed) else None
        if fields is not None:
            changes.append((fields[0], json.dumps(fields[1]), row_id, kind, metadata))
    if not changes:
        return 0
    with conn:
        # A row a writer changed meanwhile is left as it is.
        return conn.executemany("UPDATE messages SET display_kind = ?, display_metadata = ? WHERE id = ? "
                                "AND display_kind IS ? AND display_metadata IS ?", changes).rowcount


def repair(db_path: Path) -> int:
    """Puts back the display fields of the rows a chat draws that a compaction stored
    without them, in the store at ``db_path``. How many rows it changed."""
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        if not {"id", "message_uid", "display_kind", "display_metadata", "active", "role", "content"} <= columns:
            return 0
        drawn = _drawn(columns)
        written = _repair_joined(conn, drawn) if ABSORBED_COLUMN in columns else 0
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
            return written
        candidates = [row_id for row_id, uid in conn.execute(
            f"SELECT id, message_uid FROM messages WHERE ({drawn}) AND display_kind IS NULL "
            # What a joined row draws was just worked out from its parts: a copy's older kind doesn't undo it.
            f"AND instr(COALESCE(display_metadata, ''), '\"{JOINED}\"') = 0 "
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
            return written
        with conn:
            written += conn.executemany("UPDATE messages SET display_kind = ?, display_metadata = COALESCE(display_metadata, ?) "
                             "WHERE id = ? AND display_kind IS NULL", changes).rowcount
        # What was written: a row a writer gave a display kind meanwhile is left as it is.
        return written
    finally:
        conn.close()


def repair_joined(db_path: Path) -> int:
    """The part of ``repair`` every start does: the joined rows. How many it changed."""
    with closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn:
        columns = _columns(conn)
        if not {"id", "message_uid", "display_kind", "display_metadata", "active", "role", "content", ABSORBED_COLUMN} <= columns:
            return 0
        return _repair_joined(conn, _drawn(columns))


def repair_once(home: Path) -> Optional[int]:
    """``repair`` on the profile at ``home``, the first time only; after that
    ``repair_joined``. None when there's no store, or nothing since the first time."""
    home = Path(home)
    mark = home / "conduit" / REPAIRED
    db_path = home / STATE_DB
    if not db_path.is_file():
        return None
    if mark.exists():
        changed = repair_joined(db_path) or None
    else:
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
