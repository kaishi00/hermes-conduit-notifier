"""What a guest is shown of a stored row Hermes joined from several messages, in a chat and in a past-chat search.

Hermes joins user rows with no reply between them (a hidden note, a reminder, the owner's message, a guest's) before
a turn, and a compaction stores them as one. A guest is shown each of them under its own writer, by the same rules as
a message that stands alone; the API server gives the row as one text, without its marks, so the store is asked.

A compaction archives the messages it joined, and the profile's own store still has each of them. The joined row names
them (``absorbed_message_uids``); when one had no id yet as Hermes joined it (a guest's message after a reminder), it
names none: the row then has the id of its first message, whose own copy is shorter, and the rest are the messages
stored right after that copy. A compaction can also fold its summary into a message's row, or take its marks off: the
stored copy says what it is. Here the row is taken apart by those, exactly (``carried_display``), and each message is
shown as one that stands alone is: its writer, its time, its files. A row known to be joined that can't be taken apart
whole isn't shown: whose words it holds, and which were hidden, isn't known.

A client orders, replaces and pages messages by whole-number ids, and the rows around a joined one leave no number
free. So every message of a chat with such a row goes out under a wide id: the row's, then the message's place in it.
A compaction is what makes such a row, and gives the chat's rows new ids anyway.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional

from . import artifacts_index, carried_display, guest_turns

logger = logging.getLogger(__name__)

# How far back a chat that went on under new ids is followed to the messages it began with.
_MAX_LINEAGE = 50
_JOINT = "\n\n"
# How many messages stored after a row's first are read to find the rest of it.
_MAX_NEXT = 50

# A wide id is _WIDE + row * _PLACES + place. No row id reaches _WIDE, and none of these passes 2**53, up to which
# a desktop's numbers are exact.
_WIDE, _PLACES = 2 ** 45, 1024
_MAX_ROW = (2 ** 53 - _WIDE) // _PLACES - 1


class Unreadable(Exception):
    """The store couldn't say which rows are joined."""


class Part(NamedTuple):
    text: str
    kind: Any
    metadata: dict
    at: Any


def row_before(before: Optional[int]) -> Optional[int]:
    """The row id to read a page before, for the id a client asked with: a page can start inside a joined row."""
    if before is None or before < _WIDE:
        return before
    row, place = divmod(before - _WIDE, _PLACES)
    return row + bool(place)


def split(messages: list[dict], profile_home: Path, sent: Callable[[str], bool]) -> list[dict]:
    """``guest_turns.read_messages``' messages with each joined user row replaced by the messages it holds that a chat
    shows. ``sent`` says whether a text is, whole, what one guest's turn sent. Raises Unreadable."""
    if not messages:
        return messages
    try:
        with closing(_open(profile_home)) as conn:
            held, missing = _held(conn, messages, sent)
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise Unreadable(type(exc).__name__) from None
    shown = {row: _shown(parts or ()) for row, parts in held.items()}
    wide = any(len(parts) > 1 for parts in shown.values())
    out: list[dict] = []
    left_out = 0
    for message in messages:
        row = message["id"]
        if message["role"] == "user" and (row in held or row in missing):
            left_out += held.get(row) is None
            parts = shown.get(row, [])
        else:
            parts = [message]
        out += [{**part, "id": _WIDE + row * _PLACES + place if wide else row} for place, part in enumerate(parts)]
    if left_out:
        logger.info("%d joined message(s) left out of a guest's page: what they hold couldn't be told", left_out)
    return out


def _shown(parts: Any) -> list[dict]:
    """The messages of a joined row a chat shows, each as ``guest_turns.read_messages`` gives one that stands alone."""
    from . import guest_chats  # it reads pages with this module

    out = []
    for part in parts:
        message = guest_turns._message({"id": 0, "role": "user", "content": part.text, "timestamp": part.at,
                                        "display_kind": part.kind, "display_metadata": part.metadata})
        if message is None:
            continue
        ours = (part.kind in carried_display.NOTES and part.metadata.get("presentation") != "user") or str(
            part.metadata.get("submission_id") or "").startswith(carried_display.OWN_SUBMISSION)
        if ours and not guest_chats.names_its_writer(part.text, bool(message.get("note"))):
            continue  # a note to the bot, by nobody in the chat: not the owner's words
        out.append(message)
    return out


def _held(conn: sqlite3.Connection, messages: list[dict], sent: Callable[[str], bool]) \
        -> tuple[dict[int, Optional[list[Part]]], set[int]]:
    """For each joined row of the messages' chat, on this page or not: the messages it holds, None when unknown. And the
    ids asked for that the store doesn't have."""
    if not _names_kept(conn):
        return {}, set()
    ids = [message["id"] for message in messages]
    chats = _sessions(conn, ids)
    held: dict[int, Optional[list[Part]]] = {}
    for session in dict.fromkeys(chats.values()):
        chat = _Chat(conn, session, sent)
        page = [row for row, of in chats.items() if of == session]
        for row, *stored in conn.execute(
                f"SELECT id, message_uid, {carried_display.ABSORBED_COLUMN}, content FROM messages WHERE session_id = ? "
                # The chat's own rows, not archived ones between them: every page of it has the same kind of ids.
                f"AND (active = 1 OR id IN ({_marks(page)})) AND role = 'user' AND typeof(content) = 'text'",
                (session, *page)).fetchall():
            found = chat.parts(row, *stored)
            if found is not False:
                held[row] = found
    return held, set(ids) - set(chats)


class Seen(NamedTuple):
    """What a chat shows a guest of one stored row: its words as stored, one for each message it holds."""

    role: str
    texts: list[str]
    as_stored: bool  # they are the row's whole text


def seen(profile_home: Path, ids: Any, sent: Callable[[str], bool]) -> dict[int, Seen]:
    """By the rules of ``split``, for rows a past-chat search returned, archived ones too. One with nothing to show (hidden,
    a tool's answer, a compaction's summary, not known) isn't in it. Raises Unreadable."""
    ids = sorted(set(ids))
    out: dict[int, Seen] = {}
    if not ids:
        return out
    try:
        with closing(_open(profile_home)) as conn:
            chats: dict[str, _Chat] = {}
            for some in carried_display._chunks(ids):
                for row, session, role, uid, content, kind, metadata, at, absorbed in conn.execute(
                        "SELECT id, session_id, role, message_uid, content, display_kind, display_metadata, timestamp, "
                        f"{carried_display.ABSORBED_COLUMN if _names_kept(conn) else 'NULL'} FROM messages "
                        f"WHERE id IN ({_marks(some)}) AND role IN ('user', 'assistant')", tuple(some)).fetchall():
                    stored = Part(content if isinstance(content, str) else "", kind, carried_display._metadata(metadata), at)
                    words = _own_words(stored.text)
                    found: Any = False
                    if role == "user" and uid:
                        chat = chats.setdefault(session, _Chat(conn, session, sent))
                        found = chat.parts(row, uid, absorbed, stored.text)
                    if found is None or (stored.text and not words):
                        continue
                    parts = [stored._replace(text=words)] if found is False else found
                    if role == "user":
                        texts = [part.text for part in parts if _shown([part])]
                    else:
                        texts = [words] if kind != "hidden" else []
                    if texts or (role == "assistant" and kind != "hidden"):
                        out[row] = Seen(role, texts, texts == [stored.text])
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise Unreadable(type(exc).__name__) from None
    return out


def first_words(profile_home: Path, session: str, sent: Callable[[str], bool]) -> list[str]:
    """What a chat shows of its first few user rows. Raises Unreadable."""
    try:
        with closing(_open(profile_home)) as conn:
            ids = [row for row, in conn.execute("SELECT id FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id LIMIT 5",
                                                (session,))]
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise Unreadable(type(exc).__name__) from None
    return [text for row in seen(profile_home, ids, sent).values() for text in row.texts]


def _open(profile_home: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{(Path(profile_home) / carried_display.STATE_DB).resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)


def _names_kept(conn: sqlite3.Connection) -> bool:
    """Whether this Hermes keeps the list of what a row was joined from."""
    return carried_display.ABSORBED_COLUMN in carried_display._columns(conn)


def _own_words(content: str) -> str:
    """A row's own words, without the summary a compaction folded into it; "" for a summary alone."""
    head = content[:400].lstrip()
    if artifacts_index.LCM_SUMMARY_HEADER.match(head) or (
            head.startswith(artifacts_index.HERMES_SUMMARY_HEADS) and artifacts_index.SUMMARY_END_MARKER not in content):
        return ""
    return carried_display._unfolded(content)


class _Chat:
    """One chat's stored messages, each id's copies looked up once: the store has no index by it for archived ones, so
    where they are is read in one pass."""

    def __init__(self, conn: sqlite3.Connection, session: str, sent: Callable[[str], bool]) -> None:
        self.conn, self.sent, self.sessions = conn, sent, _lineage(conn, session)
        self.rows: dict[str, list[int]] = {}
        for row, uid in conn.execute(f"SELECT id, message_uid FROM messages WHERE session_id IN ({_marks(self.sessions)}) "
                                     "AND role = 'user' AND message_uid IS NOT NULL ORDER BY id", tuple(self.sessions)):
            self.rows.setdefault(uid, []).append(row)
        self._copies: dict[str, list[tuple]] = {}

    def copies(self, uid: Any) -> list[tuple]:
        """Every (id, session, text, kind, metadata, list, time) stored under the id."""
        if uid not in self._copies:
            ids = self.rows.get(uid, [])
            self._copies[uid] = [row for some in carried_display._chunks(ids) for row in self.conn.execute(
                "SELECT id, session_id, content, display_kind, display_metadata, "
                f"{carried_display.ABSORBED_COLUMN if _names_kept(self.conn) else 'NULL'}, timestamp "
                f"FROM messages WHERE id IN ({_marks(some)}) AND typeof(content) = 'text' ORDER BY id", tuple(some))] if ids else []
        return self._copies[uid]

    def parts(self, row: int, uid: Any, absorbed: Any, content: str) -> Any:
        """The messages a user row holds, None when it holds several and what isn't known, False when it's one message as
        its row says it is."""
        words = carried_display._unfolded(content)
        found: Any = None
        if absorbed is not None and uid:
            found = self._named([uid, *carried_display._uids(absorbed)], words)
        if found is None:
            found = self._unnamed(row, uid, words)
            if found is False and (absorbed is not None or self._looks_joined(row, uid, words)):
                return None
        if found is False:
            # A message a chat hides, or shows as the bot's, whose row lost that: its copy says it.
            for _, _, text, kind, metadata, _, at in sorted(self.copies(uid), key=lambda copy: copy[3] != "hidden"):
                given = carried_display._metadata(metadata)
                if (kind == "hidden" or given.get(guest_turns.REMINDER_MARK) is True) and text.strip() == words.strip():
                    return [Part(text, kind, given, at)]
            return False
        return found if found is None or (len(found) < _PLACES and row < _MAX_ROW) else None

    def _named(self, uids: list[str], content: str) -> Optional[list[Part]]:
        """The messages ``uids`` names, when they are ``content`` exactly."""
        if len(uids) < 2:
            return None
        whole = {uid: [tuple(copy[2:5]) for copy in self.copies(uid) if copy[5] is None] for uid in uids}
        parts = carried_display._parts(uids, content, whole)
        if parts is None:
            return None
        # A copy can have lost its mark: hidden in one is hidden.
        return [Part(text, "hidden" if any(copy[1] == "hidden" and copy[0].strip() == text.strip() for copy in whole[uid]) else kind,
                     metadata, min((copy[6] for copy in self.copies(uid) if copy[6] is not None), default=None))
                for uid, (text, kind, metadata) in zip(uids, parts)]

    def _unnamed(self, row: int, uid: Any, content: str) -> Any:
        """The messages a row that names none (or not all) of them holds, None when it holds more than its first and what
        isn't known, False when no other copy of it is a shorter start of it."""
        starts = [(at, session) for at, session, text, *_ in self.copies(uid)
                  if at != row and text.strip() and content.lstrip().startswith(text.strip() + _JOINT)]
        if not starts:
            return False
        for at, session in starts:
            uids = [uid]
            for role, name in self.conn.execute("SELECT role, message_uid FROM messages WHERE session_id = ? AND id > ? ORDER BY id LIMIT ?",
                                                (session, at, _MAX_NEXT)).fetchall():
                if role != "user" or not name or name in uids:
                    break
                uids.append(name)
                parts = self._named(uids, content)
                if parts is not None:
                    return parts
        return None

    def _looks_joined(self, row: int, uid: Any, content: str) -> bool:
        """Whether a row with no list has another message's first line inside, and nothing says it's one message.

        A guest's own such lines are labelled as they send them and a reminder has none, so there it was joined, unless the
        ledger or another copy has that same text. The owner can type one, so theirs is a message like any other."""
        from . import guest_chats  # it reads pages with this module

        if not guest_chats.names_its_writer(content, True) or not guest_chats.starts_inside(content) or self.sent(content):
            return False
        return not any(copy[0] != row and copy[2].strip() == content.strip() for copy in self.copies(uid))


def _sessions(conn: sqlite3.Connection, ids: list[int]) -> dict[int, str]:
    out: dict[int, str] = {}
    for some in carried_display._chunks(ids):
        out.update(conn.execute(f"SELECT id, session_id FROM messages WHERE id IN ({_marks(some)})", tuple(some)))
    return out


def _marks(values: Any) -> str:
    return ",".join("?" * len(values))


def _lineage(conn: sqlite3.Connection, session: str) -> list[str]:
    """The chat's session and those it goes on from, newest first."""
    chain = [session]
    while len(chain) < _MAX_LINEAGE:
        row = conn.execute("SELECT parent_session_id FROM sessions WHERE id = ?", (chain[-1],)).fetchone()
        if row is None or not row[0] or row[0] in chain:
            break
        chain.append(row[0])
    return chain
