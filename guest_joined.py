"""What a guest is shown of a stored row Hermes joined from several messages, in a chat and in a past-chat search.

Hermes joins user rows with no reply between them (a hidden note, a reminder, the owner's message, a guest's) before
a turn, and a compaction stores them as one. A guest is shown each of them under its own writer, by the same rules as
a message that stands alone; the API server gives the row as one text, without its marks, so the store is asked.

A compaction archives the messages it joined, and the profile's own store still has each of them. The joined row names
them (``absorbed_message_uids``); when one had no id yet as Hermes joined it (a guest's message after a reminder), it
names none: the row then has the id of its first message, whose own copy is shorter, and the rest are the messages
stored right after that copy. A compaction can also fold its summary into a message's row, or take its marks off: the
stored copy says what it is. Here the row is taken apart by those, exactly (``carried_display``), and each message is
shown as one that stands alone is: its writer, its time, its files. Of a row that can't be taken apart whole, the
messages it names that the store has are shown, by their own copies: a compaction in the middle of a turn folds that
turn's message into its summary. The rest isn't: whose words it is, and whether they were hidden, isn't known.

A client orders, replaces and pages messages by whole-number ids, and the rows around a joined one leave no number
free. So every message of a chat with such a row, in any session it goes on from, goes out under a wide id: the row's,
then the message's place in it. A client drops a page's ids that aren't below the one it asked before, so one asked for
with a row's own id, from before the chat had such a row, is answered in those: of a joined row, its last message.
"""

from __future__ import annotations

import json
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
_PARTS = "\x00json:"  # Hermes' mark of a message kept as JSON
_CONTINUES = "Continue from the compressed conversation context above."  # Hermes' own line, by nobody in the chat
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
    pictures: tuple = ()  # the picture parts of one sent with some


def row_before(before: Optional[int]) -> Optional[int]:
    """The row id to read a page before, for the id a client asked with: a page can start inside a joined row."""
    if before is None or before < _WIDE:
        return before
    row, place = divmod(before - _WIDE, _PLACES)
    return row + bool(place)


def split(page: dict, profile_home: Path, sent: Callable[[str], bool], before: Optional[int] = None) -> list[dict]:
    """The messages of ``guest_turns.read_messages``' page (with ``hidden``), each joined user row replaced by the messages
    it holds that a chat shows, for a client that asked with ``before``. ``sent`` says whether a text is, whole, what one
    guest's turn sent. Raises Unreadable."""
    messages = page["messages"]
    if not messages:
        return messages
    try:
        with closing(_open(profile_home)) as conn:
            held, missing, wide = _held(conn, messages, page.get("session"), sent)
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise Unreadable(type(exc).__name__) from None
    own_ids = not wide or (before is not None and before < _WIDE)
    out: list[dict] = []
    left_out = 0
    for message in messages:
        row, hidden = message["id"], message.get("hidden")
        if message["role"] == "user" and (row in held or row in missing):
            left_out += held.get(row) is None
            parts = _shown(held.get(row) or ())
        else:
            parts = [] if hidden else [message]
        if own_ids:
            out += parts[-1:] and [{**parts[-1], "id": row}]
        else:
            out += [{**part, "id": _WIDE + row * _PLACES + place} for place, part in enumerate(parts)]
    if left_out:
        logger.info("%d joined message(s) left out of a guest's page: what they hold couldn't be told", left_out)
    return out


def _shown(parts: Any) -> list[dict]:
    """The messages of a joined row a chat shows, each as ``guest_turns.read_messages`` gives one that stands alone."""
    from . import guest_chats  # it reads pages with this module

    out = []
    for part in parts:
        message = guest_turns._message({"id": 0, "role": "user", "content": [{"type": "text", "text": part.text}, *part.pictures], "timestamp": part.at,
                                        "display_kind": part.kind, "display_metadata": part.metadata})
        if message is None:
            continue
        ours = (part.kind in carried_display.NOTES and part.metadata.get("presentation") != "user") or str(
            part.metadata.get("submission_id") or "").startswith(carried_display.OWN_SUBMISSION)
        if ours and not guest_chats.names_its_writer(part.text, bool(message.get("note"))):
            continue  # a note to the bot, by nobody in the chat: not the owner's words
        out.append(message)
    return out


def _held(conn: sqlite3.Connection, messages: list[dict], session: Optional[str], sent: Callable[[str], bool]) \
        -> tuple[dict[int, Optional[list[Part]]], set[int], bool]:
    """For each joined row of the chat that goes on in ``session``, on this page or not: the messages it holds, None when
    unknown. The ids asked for that the store doesn't have. And whether a row the chat keeps shows as several messages:
    the same for each page of it, whichever of its sessions the page's rows are in."""
    if not _names_kept(conn):
        return {}, set(), False
    ids = [message["id"] for message in messages]
    known = _sessions(conn, ids)
    sessions = list(dict.fromkeys([*(_lineage(conn, session) if session else ()),
                                   *(one for start in dict.fromkeys(known.values()) for one in _lineage(conn, start))]))
    chat = _Chat(conn, sessions, sent)
    held: dict[int, Optional[list[Part]]] = {}
    wide = False
    for row, active, *stored in conn.execute(
            f"SELECT id, active, message_uid, {carried_display.ABSORBED_COLUMN}, content FROM messages "
            f"WHERE session_id IN ({_marks(sessions)}) AND (active = 1 OR id IN ({_marks(ids)})) AND role = 'user' "
            "AND typeof(content) = 'text'", (*sessions, *ids)).fetchall():
        found = chat.parts(row, *stored)
        if found is not False:
            held[row] = found
            wide = wide or bool(active) and len(_shown(found or ())) > 1
    return held, set(ids) - set(known), wide


class Seen(NamedTuple):
    """What a chat shows a guest of one stored row: its words, one text for each message it holds."""

    role: str
    texts: list[str]
    as_stored: bool  # they are the row's whole text


def seen(profile_home: Path, ids: Any, sent: Callable[[str], bool]) -> dict[int, Seen]:
    """By the rules of ``split`` and of a page's words (``guest_files.shown_text``), for rows a past-chat search returned, archived ones too. One with nothing to show (hidden,
    a tool's answer, a compaction's summary, not known) isn't in it. Raises Unreadable."""
    from . import guest_files  # it checks chats with guest_chats, which reads pages with this module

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
                    content = content if isinstance(content, str) else ""
                    stored = Part(_words_of(content), kind, carried_display._metadata(metadata), at)
                    words = _own_words(stored.text)
                    found: Any = False
                    if role == "user" and uid:
                        if session not in chats:
                            chats[session] = _Chat(conn, _lineage(conn, session), sent)
                        found = chats[session].parts(row, uid, absorbed, content)
                    if found is None or (stored.text and not words) or words.strip().startswith(_CONTINUES):
                        continue
                    parts = [stored._replace(text=words)] if found is False else found
                    if role == "user":
                        texts = [part.text for part in parts if _shown([part])]
                    else:
                        texts = [words] if kind != "hidden" else []
                    texts = [text for text in map(guest_files.shown_text, texts) if text or not content]
                    if texts or (role == "assistant" and kind != "hidden"):
                        out[row] = Seen(role, texts, texts == [content])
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


def _decoded(content: str) -> Any:
    """A stored message's text or parts: Hermes keeps one of several parts, a picture's, as marked JSON."""
    if not content.startswith(_PARTS):
        return content
    try:
        return json.loads(content[len(_PARTS):])
    except ValueError:
        return ""


def _words_of(content: str) -> str:
    return guest_turns._content_text(_decoded(content))


def _pictures_of(content: str) -> tuple:
    parts = _decoded(content)
    return tuple(part for part in parts if isinstance(part, dict) and part.get("type") in ("image_url", "input_image")) \
        if isinstance(parts, list) else ()


def _own_words(content: str) -> str:
    """A row's own words, without the summary a compaction folded into it; "" for a summary alone. Only a row that starts
    as such a summary does has one: any other can quote its markers."""
    head = content[:400].lstrip()
    if artifacts_index.LCM_SUMMARY_HEADER.match(head):
        return ""
    if content.startswith(artifacts_index.MERGED_PRIOR_HEADER):
        return carried_display._unfolded(content)
    if head.startswith(artifacts_index.HERMES_SUMMARY_HEADS):
        return carried_display._unfolded(content) if artifacts_index.SUMMARY_END_MARKER in content else ""
    return content


class _Chat:
    """One chat's stored messages, each id's copies looked up once: the store has no index by it for archived ones, so
    where they are is read in one pass."""

    def __init__(self, conn: sqlite3.Connection, sessions: list[str], sent: Callable[[str], bool]) -> None:
        self.conn, self.sent, self.sessions = conn, sent, sessions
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
        words = _own_words(content)
        found: Any = None
        if absorbed is not None and uid:
            found = self._named([uid, *carried_display._uids(absorbed)], words)
        if found is None:
            found = self._unnamed(row, uid, words)
            if not found and absorbed is not None:
                found = self._stored([uid, *carried_display._uids(absorbed)]) or found
            if found is False and (absorbed is not None or self._looks_joined(words)):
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
        return None if parts is None else [self._part(uid, *part) for uid, part in zip(uids, parts)]

    def _stored(self, uids: list[str]) -> list[Part]:
        """Those of the messages ``uids`` names that the store has, as it first had each. Not one with any row kept as
        hidden, the joined one too: what that hid isn't known here."""
        first = ((uid, next((copy for copy in self.copies(uid) if copy[5] is None and copy[2].strip()), None)) for uid in uids
                 if not any(copy[3] == "hidden" for copy in self.copies(uid)))
        return [self._part(uid, copy[2], copy[3], carried_display._metadata(copy[4])) for uid, copy in first if copy]

    def _part(self, uid: str, text: str, kind: Any, metadata: dict) -> Part:
        copies = self.copies(uid)
        hidden = any(copy[3] == "hidden" and copy[2].strip() == text.strip() for copy in copies)  # a copy can have lost its mark
        return Part(_asked(_words_of(text), metadata), "hidden" if hidden else kind, metadata,
                    min((copy[6] for copy in copies if copy[6] is not None), default=None),
                    next((found for copy in copies if (found := _pictures_of(copy[2]))), ()))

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

    def _looks_joined(self, content: str) -> bool:
        """Whether a row with no list starts as a guest's message or a reminder does and has another's first line inside.

        A guest's own such lines are labelled as they send them and a reminder has none, so there it was joined, unless the
        ledger has that same text. A second copy proves nothing: a later compaction copies a joined row too. An owner's own
        words that both start and go on like that can't be told from one, and are left out."""
        from . import guest_chats  # it reads pages with this module

        return guest_chats.names_its_writer(content, True) and guest_chats.starts_inside(content) and not self.sent(content)


def _asked(text: str, metadata: dict) -> str:
    """A message without the context Hermes adds after the words of one sent with a picture, which its marks keep."""
    asked = metadata.get("typed_ask")
    at = text.find(asked) if isinstance(asked, str) and asked else -1
    return text[:at + len(asked)] if at >= 0 else text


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
