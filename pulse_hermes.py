"""Read-only lookups in Hermes's own state.db for Pulse.

What happened to a Pulse turn is only ever read here, never assumed
(designs/proactivity.md 6.4.1): the hidden user row the turn wrote, and the
rows after it. Each lookup opens its own short read-only connection, names
its columns, and raises ``HermesUnreadable`` when the database or a column
it needs isn't there, so the caller can tell "Hermes has no row" from
"can't tell".
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

STATE_DB = "state.db"
# Hermes writes this display kind on the assistant row of a turn that failed
# (agent/turn_failure_copy.py): it ends the turn but delivers nothing.
FAILED_TURN_KIND = "failed_turn"


class HermesUnreadable(Exception):
    """state.db is missing, locked past the timeout, or shaped differently."""


@dataclass(frozen=True)
class HomeChat:
    chat_id: str  # the stored session id Conduit opens the chat by
    title: str
    pinned: bool


@dataclass(frozen=True)
class TurnRows:
    """The tagged user row and what the turn wrote after it."""
    session_id: str
    reply: str  # the last non-empty assistant text after the user row
    failed: bool  # Hermes marked the turn failed
    closed: bool  # a later user row exists, so the turn is over
    prompt: str = ""  # the tagged user row's own text
    reply_id: Optional[int] = None  # the reply's messages.id
    # What Hermes' status line in place of a reply said happened, when
    # compaction ended the turn before the model ran (compaction_skip).
    skipped: str = ""


def _drawn(content: Any, metadata: Any) -> Any:
    try:
        from . import joined_words  # this module is also read on its own
    except ImportError:
        return content
    return joined_words.drawn(content, metadata)


def _connect(home: Path) -> sqlite3.Connection:
    path = Path(home) / STATE_DB
    if not path.exists():
        raise HermesUnreadable(f"no {STATE_DB} in the Hermes home")
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as error:
        raise HermesUnreadable(str(error)) from error
    conn.row_factory = _row
    conn.create_function("conduit_drawn", 2, _drawn, deterministic=True)  # _shown calls it
    return conn


# Hermes gives the model a turn's recalled memory (fenced in
# <memory-context>) and plugins' pre_llm_call notes, ours included, with the
# user's message. On a text turn they ride in api_content and content stays
# what was typed. On a turn with a picture they go in as one more text part
# after the pictures, and the stored row keeps it (Hermes #71998): flattened,
# the text after the pictures' [screenshot] lines. Conduit's bubble drops it
# the same way (MessageNormalizer.removingTurnContext), and so does Pulse.
_MEMORY_CONTEXT = re.compile(r"<\s*memory-context\s*>[\s\S]*?(?:<\s*/\s*memory-context\s*>|\Z)", re.IGNORECASE)
# One line per picture the prompt held (agent/session_persistence.py _image_marker).
_PICTURE_LINE = re.compile(r"[ \t]*\[screenshot(?: detail=(?:low|high|auto))?\][ \t]*")


def typed(content: Any) -> Any:
    """A stored prompt as the user typed it, without the turn's context;
    anything but text as it is."""
    if not isinstance(content, str) or ("[screenshot" not in content and "memory-context" not in content.lower()):
        return content
    lines = content.split("\n")
    last = max((index for index, line in enumerate(lines) if _PICTURE_LINE.fullmatch(line)), default=None)
    text = "\n".join(lines[:last + 1]) if last is not None else content
    text = _MEMORY_CONTEXT.sub("", text)
    return content if text == content else text.strip()


# A chat's summary is nobody's message: Hermes' own handoff, standing alone
# (a row it merged into keeps the user's words after its end marker), and a
# context engine's in its place, LCM-X's frontier stored as a user row of
# parts headed "[Session Arc Summary (d1, node 22)]" (work_coord's
# LCM_SUMMARY_HEADER, the same shape), which a compaction carries forward as
# a fresh row; a row it merged with keeps its own copy. Read as the user
# writing, an 88,000-character summary of old arcs passed for today's chat.
_SUMMARY_HEADS = tuple(f"[[]{label} Summary (d[0-9]*, node [0-9]*)]*"
                       for label in ("Recent", "Session Arc", "Durable", "Depth-[0-9]*"))
_HERMES_SUMMARY_HEADS = ("[[]CONTEXT COMPACTION*", "[[]CONTEXT SUMMARY]:*")
_SUMMARY_END = "END OF CONTEXT SUMMARY"


def _not_summary(alias: str = "") -> str:
    """SQL: the row (``alias``-qualified) is not a summary: a context engine's
    (``_SUMMARY_HEADS``), or Hermes' own standing alone
    (``_HERMES_SUMMARY_HEADS`` with no end marker)."""
    content, role = f"COALESCE({alias}content, '')", f"{alias}role"
    head = f"ltrim(substr({content}, 1, 80), ' ' || char(9, 10, 13))"
    lcm = " OR ".join(f"{head} GLOB '{glob}'" for glob in _SUMMARY_HEADS)
    hermes = " OR ".join(f"{head} GLOB '{glob}'" for glob in _HERMES_SUMMARY_HEADS)
    return (f"NOT ({role} IN ('user', 'assistant') AND ({lcm} OR (({hermes}) AND instr({content}, '{_SUMMARY_END}') = 0)))")


# Hermes' compaction folds its summary into the first row it keeps when no
# role alternates (agent/context_compressor.py, _merge_summary_into_tail_row),
# a user row or a reply: the row's words between a header and a delimiter
# with the summary after, or the summary, an end marker and the row's words (artifacts_index reads
# the same shapes, held equal by upstream/test_cron_bot_chat.py).
_MERGED_PRIOR_HEADER = "[PRIOR CONTEXT \u2014 for reference only; not a new message]"
_MERGED_SUMMARY_DELIMITER = "[END OF PRIOR CONTEXT \u2014 COMPACTION SUMMARY BELOW]"
_SUMMARY_END_MARKER = "--- END OF CONTEXT SUMMARY \u2014 respond to the message below, not the summary above ---"


def _shown(alias: str = "") -> str:
    """SQL: the row's ``content`` (``alias``-qualified), a user row's or a
    reply's without the summary a compaction folded into it, so a cut from
    its head reads the row's own words. A row Hermes joined from several
    reads as the chat draws it (``joined_words``), so a bot's note joined to
    the user's message never passes for theirs."""
    content, role, blank = f"{alias}content", f"{alias}role", "' ' || char(9, 10, 13)"
    header, delimiter, end = len(_MERGED_PRIOR_HEADER), _MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER
    metadata = f"{alias}display_metadata"
    return (f"(CASE WHEN {role} = 'user' AND instr(COALESCE({metadata}, ''), '\"withheld_prompt\"') > 0 "
            f"AND conduit_drawn({content}, {metadata}) != {content} THEN conduit_drawn({content}, {metadata}) "
            f"WHEN {role} IN ('user', 'assistant') AND substr({content}, 1, {header}) = '{_MERGED_PRIOR_HEADER}' "
            f"AND instr({content}, '{delimiter}') > 0 "
            f"THEN trim(substr({content}, {header + 1}, instr({content}, '{delimiter}') - {header + 1}), {blank}) "
            f"WHEN {role} IN ('user', 'assistant') AND instr({content}, '{end}') > 0 "
            f"THEN ltrim(substr({content}, instr({content}, '{end}') + {len(end)}), {blank}) "
            f"ELSE {content} END)")


def _row(cursor: sqlite3.Cursor, values: tuple) -> sqlite3.Row:
    """A row, a user row's ``content`` as the user typed it (``typed``)."""
    row = sqlite3.Row(cursor, values)
    keys = row.keys()
    if "content" in keys and "role" in keys and row["role"] == "user":
        index = keys.index("content")
        content = typed(values[index])
        if content is not values[index]:
            row = sqlite3.Row(cursor, values[:index] + (content,) + values[index + 1:])
    return row


def _run(home: Path, sql: str, params: tuple) -> list[sqlite3.Row]:
    conn = _connect(home)
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error as error:
        raise HermesUnreadable(str(error)) from error
    finally:
        conn.close()


def find_home_chat(home: Path, title: str) -> list[HomeChat]:
    """Chats titled exactly ``title`` (the user names the chat, the way Bot
    Mode finds "Bot Chat"), pinned and most recently active first. Only
    chats a person started count: a compression or branch child shares its
    parent's title, and reopening the parent follows it there. More than one
    means the user has to pick (``pulse home``). A bot's workstream never
    counts, though a resolved one is shown in Hermes (notifier #540)."""
    rows = _run(home, (
        "SELECT id, title, pinned FROM sessions s WHERE title = ? AND archived = 0 AND hidden = 0 "
        "AND parent_session_id IS NULL AND " + _NOT_WORK + " "
        "ORDER BY pinned DESC, COALESCE(last_activity_at, started_at) DESC"
    ), (title, _workstreams(home)))
    return [HomeChat(row["id"], row["title"], bool(row["pinned"])) for row in rows]


def chat_by_id(home: Path, chat_id: str) -> Optional[HomeChat]:
    rows = _run(home, "SELECT id, title, pinned FROM sessions WHERE id = ? AND archived = 0 AND hidden = 0",
                (chat_id,))
    return HomeChat(rows[0]["id"], rows[0]["title"] or "", bool(rows[0]["pinned"])) if rows else None


# What Hermes reads a chat's model back from when it reopens it.
MODEL_COLUMNS = ("id", "title", "hidden", "model", "model_config", "billing_provider", "billing_base_url",
                 "billing_mode")
# A chat and the sessions it continued into, as Hermes reopens it along them:
# children that aren't a branch, a subagent's run, a reset or a tool's
# session. Continuations inherit model_config, so a marker only makes a fork
# when it names the child's own parent (hermes_state_common.py).
_CONTINUED = (
    "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT s.id FROM sessions s JOIN chain c "
    "ON s.parent_session_id = c.id WHERE COALESCE(s.source, '') != 'tool'"
    + "".join(f" AND COALESCE(json_extract(CASE WHEN json_valid(s.model_config) THEN s.model_config ELSE '{{}}' END, "
              f"'$.{marker}'), '') != c.id" for marker in ("_branched_from", "_delegate_from", "_reset_from"))
    + ") ")


def chat_model_row(home: Path, chat_id: str) -> Optional[dict]:
    """The ``MODEL_COLUMNS`` of the session the chat continues in now, the
    one Hermes reads its model back from, or None when that names no model:
    the chat runs on Hermes's main model."""
    rows = _run(home, _CONTINUED + (
        f"SELECT {', '.join(MODEL_COLUMNS)} FROM sessions WHERE id IN (SELECT id FROM chain) "
        "ORDER BY started_at DESC, id DESC LIMIT 1"), (chat_id,))
    if not rows or not (rows[0]["model"] or rows[0]["model_config"]):
        return None
    return dict(rows[0])


def find_turn(home: Path, *, chat_id: str, tag: str, since: float) -> Optional[TurnRows]:
    """The user row carrying ``tag`` in the chat or the sessions it continued
    into (compression, branches), written at or after ``since``, and the rows
    after it. Archived rows count too: compaction keeps them as inactive.
    The latest copy wins: compressing mid-turn carries the user row into the
    new session, and the reply follows it there. Hermes' status line for a
    turn its compaction ended before the model ran is never the reply: it
    goes in ``skipped``."""
    users = _run(home, (
        "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT s.id FROM sessions s JOIN chain c "
        "ON s.parent_session_id = c.id) "
        "SELECT m.id, m.session_id, m.content FROM messages m WHERE m.session_id IN (SELECT id FROM chain) "
        "AND m.role = 'user' AND m.timestamp >= ? AND instr(m.content, ?) > 0 ORDER BY m.id DESC LIMIT 1"
    ), (chat_id, since, tag))
    if not users:
        return None
    user_id, session_id = users[0]["id"], users[0]["session_id"]
    prompt = users[0]["content"] if isinstance(users[0]["content"], str) else ""
    rows = _run(home, (
        "SELECT id, role, " + _shown() + " AS content, display_kind, " + _not_summary() + " AS own "
        "FROM messages WHERE session_id = ? AND id > ? ORDER BY id"
    ), (session_id, user_id))
    reply, reply_id, failed, closed, skipped = "", None, False, False, ""
    for row in rows:
        if row["role"] == "user":
            closed = True
            break
        # A compaction's summary kept as a reply is nobody's reply (_not_summary);
        # one folded into the reply leaves the reply's own words (_shown).
        if row["role"] != "assistant" or not row["own"]:
            continue
        if row["display_kind"] == FAILED_TURN_KIND:
            failed = True
            continue
        text = row["content"].strip() if isinstance(row["content"], str) else ""
        # Hermes' status line for a turn its compaction ended is no reply.
        notice = _skip_notice(text)
        if notice:
            skipped = notice
        elif text:
            reply, reply_id = text, row["id"]
    return TurnRows(session_id, reply, failed, closed, prompt, reply_id, skipped)


def _skip_notice(text: str) -> str:
    try:
        from . import compaction_skip  # this module is also read on its own
    except ImportError:
        return ""
    return compaction_skip.notice(text)


# A bot's workstreams, a json list for ``_NOT_WORK``: Hermes hides an open
# one, but a resolved one is shown so Desktop's link opens it (notifier
# #540), and its brief and replies are the bot's, not chats the person had.
def _workstreams(home: Path) -> str:
    try:
        from . import work_store  # this module is also read on its own

        return json.dumps(work_store.Store(Path(home)).session_ids())
    except Exception:  # an unreadable registry leaves nothing out
        return "[]"


# Not a workstream's chat, nor any chat that continues it. Takes the json list.
_NOT_WORK = ("s.id NOT IN (WITH RECURSIVE work(id) AS (SELECT value FROM json_each(?) "
             "UNION SELECT c.id FROM sessions c JOIN work ON c.parent_session_id = work.id) SELECT id FROM work)")

# A subagent's run (tools/delegate_tool): its "user" turn is the brief the
# parent agent or a job wrote, never the person. As room_memory._delegated
# reads it: Hermes' subagent source or a _delegate_from mark, but never a
# branch (_branched_from), which copies its parent's marks and is a chat of
# its own. A state.db with no model_config column goes by the source alone.
def _subagent(home: Path) -> str:
    """SQL true for a session ``s`` that is a subagent's run."""
    conn = _connect(home)
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")}
    except sqlite3.Error as error:
        raise HermesUnreadable(str(error)) from error
    finally:
        conn.close()
    marks = ("(CASE WHEN json_valid(s.model_config) THEN s.model_config ELSE '{}' END)"
             if "model_config" in columns else "'{}'")
    return (f"(COALESCE(json_extract({marks}, '$._branched_from'), '') = '' AND "
            f"(lower(COALESCE(s.source, '')) = 'subagent' OR "
            f"COALESCE(json_extract({marks}, '$._delegate_from'), '') != ''))")


# A chat Pulse reads although it's hidden: a bot's Bot Chat, which the apps
# store hidden under the title "Bot Chat" (session_titles.BOT_CHAT_TITLE; this
# module is also read on its own, so the title is spelled here), and the
# chats that continue it.
# By Conduit's design most of what a person says to their bots is there
# (issue 4630). Other hidden chats (Pulse's own, rooms) stay out; the work
# updates and bot-to-bot asks a Bot Chat gets are hidden rows, out as ever.
def _shown_chat(home: Path, subagent: Optional[str] = None) -> str:
    """SQL true for a session ``s`` Pulse reads as a chat: one not hidden,
    or a Bot Chat or a chat continuing it that isn't a subagent's run (a
    Bot Chat's delegate_task children are hidden and its children too).
    ``subagent`` is ``_subagent(home)`` when the caller has it already."""
    return ("(s.hidden = 0 OR (s.id IN (WITH RECURSIVE bot(id) AS (SELECT id FROM sessions "
            "WHERE hidden = 1 AND TRIM(COALESCE(title, ''), char(32, 9, 10, 13)) = 'Bot Chat' "
            "UNION SELECT c.id FROM sessions c JOIN bot ON c.parent_session_id = bot.id) SELECT id FROM bot) "
            "AND NOT " + (subagent or _subagent(home)) + "))")

# The chats a person had: every session but ``excluded`` (the home chat's
# whole compression chain), cron runs, subagent runs, hidden chats but Bot
# Chats, and a bot's workstreams; only their visible user and assistant rows.
# Takes the home chat's id twice, then the workstreams.
_EXCLUDED = (
    "WITH RECURSIVE up(id, parent) AS (SELECT id, parent_session_id FROM sessions WHERE id = ? "
    "UNION SELECT s.id, s.parent_session_id FROM sessions s JOIN up ON s.id = up.parent), "
    "excluded(id) AS (SELECT ? UNION SELECT id FROM up "
    "UNION SELECT s.id FROM sessions s JOIN excluded e ON s.parent_session_id = e.id) ")


def _person_rows(home: Path) -> str:
    subagent = _subagent(home)
    return ("m.role IN ('user', 'assistant') AND m.active = 1 AND m.display_kind IS NULL AND " + _not_summary("m.") + " "
            "AND (s.source IS NULL OR s.source != 'cron') AND " + _shown_chat(home, subagent) + " "
            "AND s.id NOT IN (SELECT id FROM excluded) AND NOT " + subagent + " AND " + _NOT_WORK)


def subagent_chats(home: Path, chat_ids: Iterable[str]) -> set[str]:
    """Which of ``chat_ids`` are a subagent's runs (``_subagent``)."""
    ids = json.dumps(sorted({chat for chat in chat_ids if chat}))
    rows = _run(home, "SELECT s.id FROM sessions s WHERE s.id IN (SELECT value FROM json_each(?)) AND "
                + _subagent(home), (ids,))
    return {row["id"] for row in rows}


def recent_messages(home: Path, *, exclude_chat: str, since: float, max_chars: int = 2000,
                    limit: int = 3000) -> list[sqlite3.Row]:
    """User and assistant rows since ``since`` in the chats a person had:
    not any part of ``exclude_chat``'s compression chain, not cron or subagent runs, hidden
    chats other than Bot Chats, a bot's workstreams or hidden rows. The newest ``limit``, each cut to ``max_chars``,
    oldest first, with the chat's id and title."""
    return _run(home, (
        _EXCLUDED + "SELECT * FROM (SELECT s.id AS chat_id, s.title, m.role, substr(" + _shown("m.") + ", 1, ?) AS content, "
        "m.timestamp, m.id FROM messages m JOIN sessions s ON s.id = m.session_id "
        "WHERE m.timestamp >= ? AND " + _person_rows(home) + " "
        "ORDER BY m.timestamp DESC, m.id DESC LIMIT ?) ORDER BY timestamp, id"
    ), (exclude_chat, exclude_chat, max_chars, since, _workstreams(home), limit))


def chat_activity(home: Path, *, exclude_chat: str, since: float,
                  until: Optional[float] = None, max_chars: int = 2000) -> list[sqlite3.Row]:
    """Per chat a person wrote in after ``since`` (and up to ``until``, as
    in ``recent_messages``): its id, the chat it continued from, its newest
    such row's id and time, and how many characters its rows hold, each
    counted up to ``max_chars``."""
    return _run(home, (
        _EXCLUDED + "SELECT s.id AS chat_id, s.parent_session_id AS parent, MAX(m.id) AS last_id, "
        "MAX(m.timestamp) AS last_at, SUM(MIN(LENGTH(" + _shown("m.") + "), ?)) AS chars FROM messages m "
        "JOIN sessions s ON s.id = m.session_id WHERE m.timestamp > ? AND m.timestamp <= ? AND "
        + _person_rows(home) + " GROUP BY s.id ORDER BY last_at"
    ), (exclude_chat, exclude_chat, max_chars, since, float("inf") if until is None else until,
        _workstreams(home)))


def chat_messages(home: Path, *, chat_id: str, after_id: int, since: float, max_chars: int,
                  limit: int, until: Optional[float] = None, newest: bool = False) -> list[sqlite3.Row]:
    """One chat's visible user and assistant rows after row ``after_id`` and
    time ``since`` (up to ``until``), oldest first, each cut to ``max_chars``:
    the first ``limit`` of them, or with ``newest`` the last."""
    rows = _run(home, (
        "SELECT id, role, substr(" + _shown() + ", 1, ?) AS content, timestamp FROM messages "
        "WHERE session_id = ? AND id > ? AND timestamp > ? AND timestamp <= ? AND role IN ('user', 'assistant') "
        f"AND active = 1 AND display_kind IS NULL AND {_not_summary()} ORDER BY id {'DESC' if newest else ''} LIMIT ?"
    ), (max_chars, chat_id, after_id, since, float("inf") if until is None else until, limit))
    return rows[::-1] if newest else rows


def row_time(home: Path, *, chat_id: str, row_id: int) -> Optional[float]:
    """When row ``row_id`` of the chat was written, whether or not
    compaction has since made it inactive; None when it isn't there."""
    rows = _run(home, "SELECT timestamp FROM messages WHERE id = ? AND session_id = ?", (row_id, chat_id))
    return float(rows[0]["timestamp"]) if rows else None


def user_row_before(home: Path, *, chat_id: str, before_id: int, max_chars: int) -> Optional[sqlite3.Row]:
    """One chat's last visible user row before row ``before_id``, cut to
    ``max_chars``: the one Hermes's rows from there on answer."""
    rows = _run(home, (
        "SELECT id, role, substr(" + _shown() + ", 1, ?) AS content, timestamp FROM messages "
        "WHERE session_id = ? AND id < ? AND role = 'user' AND active = 1 AND display_kind IS NULL "
        "AND " + _not_summary() + " ORDER BY id DESC LIMIT 1"
    ), (max_chars, chat_id, before_id))
    return rows[0] if rows else None


def user_text_after(home: Path, *, session_id: str, tag: str) -> list[str]:
    """What the user wrote after the user row carrying ``tag``, up to the
    next hidden (Pulse) row."""
    rows = _run(home, (
        "SELECT role, " + _shown() + " AS content, display_kind FROM messages WHERE session_id = ? AND role = 'user' AND id > ("
        "SELECT MAX(id) FROM messages WHERE session_id = ? AND role = 'user' AND instr(content, ?) > 0) "
        "AND " + _not_summary() + " ORDER BY id"
    ), (session_id, session_id, tag))
    text = []
    for row in rows:
        if row["display_kind"] is not None:
            break
        text.append(row["content"] if isinstance(row["content"], str) else "")
    return text


# Every session but the ones in the json list (each id's whole compression
# chain, up and down), and no hidden chats but Bot Chats, workstreams or hidden rows. Cron runs count:
# a job's output is often where the work got done.
_LATER = (
    "WITH RECURSIVE seed(id) AS (SELECT value FROM json_each(?)), "
    "up(id, parent) AS (SELECT s.id, s.parent_session_id FROM sessions s JOIN seed ON s.id = seed.id "
    "UNION SELECT s.id, s.parent_session_id FROM sessions s JOIN up ON s.id = up.parent), "
    "excluded(id) AS (SELECT id FROM seed UNION SELECT id FROM up "
    "UNION SELECT s.id FROM sessions s JOIN excluded e ON s.parent_session_id = e.id) "
    "SELECT s.id AS chat_id, s.title, s.source, m.role, substr(" + _shown("m.") + ", 1, ?) AS content, m.timestamp, m.id "
    "FROM messages m JOIN sessions s ON s.id = m.session_id "
    "WHERE m.timestamp > ? AND m.role IN ('user', 'assistant') AND m.active = 1 AND m.display_kind IS NULL "
    "AND " + _not_summary("m.") + " AND {shown} AND s.id NOT IN (SELECT id FROM excluded) AND " + _NOT_WORK + " "
    "ORDER BY m.timestamp DESC, m.id DESC LIMIT ?")


def later_messages(home: Path, *, after: float, exclude: Iterable[str], max_chars: int,
                   limit: int) -> list[sqlite3.Row]:
    """Visible user and assistant rows written after ``after`` in any chat
    or cron run but the ones in ``exclude`` and their compression chains,
    newest first, each cut to ``max_chars``, with the chat's id, title and
    source."""
    ids = json.dumps([chat for chat in exclude if chat])
    return _run(home, _LATER.replace("{shown}", _shown_chat(home)), (ids, max_chars, after, _workstreams(home), limit))


def live_rows(home: Path, chat_id: str) -> list[sqlite3.Row]:
    """The chat's rows that Hermes still sends the model, oldest first: id, role, content,
    display kind and about how many bytes each takes (what Hermes sends in the
    content's place, api_content, when that is longer)."""
    conn = _connect(home)
    try:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
        sent = "LENGTH(CAST(COALESCE({}, '') AS BLOB))"
        size = sent.format("m.content")
        if "api_content" in columns:
            size = f"MAX({size}, {sent.format('m.api_content')})"
        if "tool_calls" in columns:
            size += " + " + sent.format("m.tool_calls")
        return conn.execute(
            f"SELECT m.id, m.role, m.content, m.display_kind, {size} AS bytes FROM messages m "
            "WHERE m.session_id = ? AND m.active = 1 ORDER BY m.id", (chat_id,)).fetchall()
    except sqlite3.Error as error:
        raise HermesUnreadable(str(error)) from error
    finally:
        conn.close()


def chain_ids(home: Path, chat_id: str) -> set[str]:
    """``chat_id`` and the chats in its compression chain, up and down."""
    rows = _run(home, (
        "WITH RECURSIVE up(id, parent) AS (SELECT id, parent_session_id FROM sessions WHERE id = ? "
        "UNION SELECT s.id, s.parent_session_id FROM sessions s JOIN up ON s.id = up.parent), "
        "chain(id) AS (SELECT id FROM up UNION SELECT s.id FROM sessions s JOIN chain c ON s.parent_session_id = c.id) "
        "SELECT id FROM chain"), (chat_id,))
    return {row["id"] for row in rows} | {chat_id}


def chat_places(home: Path, ids: Iterable[str]) -> dict[str, tuple[str, float]]:
    """Where each chat in ``ids`` runs and when it last moved: its source
    (Hermes' platform name, "" for the app's own) and the latest activity
    through its compression chain, for Do it to tell a messaging chat or a
    stale one from a good place to act (issue 3827)."""
    wanted = sorted({chat for chat in ids if chat})
    if not wanted:
        return {}
    rows = _run(home, (
        "WITH RECURSIVE chain(start, id) AS (SELECT id, id FROM sessions WHERE id IN (SELECT value FROM json_each(?)) "
        "UNION SELECT c.start, s.id FROM sessions s JOIN chain c ON s.parent_session_id = c.id "
        "WHERE COALESCE(s.source, '') != 'tool') "
        "SELECT c.start, (SELECT COALESCE(source, '') FROM sessions WHERE id = c.start) AS source, "
        "MAX(MAX(COALESCE(s.last_activity_at, 0), COALESCE(s.started_at, 0), "
        "COALESCE((SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id), 0))) AS moved "
        "FROM chain c JOIN sessions s ON s.id = c.id GROUP BY c.start"), (json.dumps(wanted),))
    return {row["start"]: ((row["source"] or "").lower(), float(row["moved"] or 0)) for row in rows}


def chat_titles(home: Path, ids: Iterable[str]) -> dict[str, str]:
    """Titles of the chats in ``ids``."""
    wanted = sorted({chat for chat in ids if chat})
    if not wanted:
        return {}
    rows = _run(home, "SELECT id, title FROM sessions WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(wanted),))
    return {row["id"]: row["title"] or "" for row in rows}


# A Kanban task's worker runs in a session of its own, which Hermes won't
# reopen as a chat (session.resume 4132): source `kanban`, or a `cli` or
# `local` one from before Hermes tagged them, whose whole first message is
# the dispatcher's prompt (watch_tools.is_legacy_kanban_worker). The tagged
# one's first message ends in that prompt, after the task's context.
WORKER_SOURCE = "kanban"
LEGACY_WORKER_SOURCES = frozenset({"cli", "local"})
_WORKER_PROMPT = re.compile(r"(?:\A|\n)\s*work kanban task (\S+)\s*\Z", re.IGNORECASE)
# How much of a first message's end to read for the prompt, and how far up a
# compression chain to look for the session that has it.
_PROMPT_TAIL, _WORKER_DEPTH = 300, 20
_WORKERS = (
    "WITH RECURSIVE up(start, id, parent, source, depth) AS ("
    "SELECT id, id, parent_session_id, source, 0 FROM sessions WHERE id IN (SELECT value FROM json_each(?)) "
    "UNION ALL SELECT up.start, s.id, s.parent_session_id, s.source, up.depth + 1 FROM sessions s "
    "JOIN up ON s.id = up.parent WHERE lower(COALESCE(up.source, '')) = 'kanban' AND up.depth < ?) "
    "SELECT up.start, up.depth, up.source, "
    "(SELECT substr(m.content, -?) FROM messages m WHERE m.session_id = up.id AND m.role = 'user' "
    "ORDER BY m.id LIMIT 1) AS tail, "
    "(SELECT length(m.content) FROM messages m WHERE m.session_id = up.id AND m.role = 'user' "
    "ORDER BY m.id LIMIT 1) AS size "
    "FROM up ORDER BY up.start, up.depth")


def worker_tasks(home: Path, ids: Iterable[str]) -> dict[str, str]:
    """The ones of ``ids`` that are a Kanban task's worker, each with its
    task's id ("" when no message names it): a tagged worker's from its
    first message, or that of the session it was compressed from."""
    wanted = sorted({chat for chat in ids if chat})
    if not wanted:
        return {}
    rows = _run(home, _WORKERS, (json.dumps(wanted), _WORKER_DEPTH, _PROMPT_TAIL))
    found: dict[str, str] = {}
    for row in rows:
        source = (row["source"] or "").lower()
        tail = row["tail"] if isinstance(row["tail"], str) else ""
        prompt = _WORKER_PROMPT.search(tail) if (row["size"] or 0) <= len(tail) or source == WORKER_SOURCE else None
        if row["depth"] == 0:
            if source == WORKER_SOURCE:
                found[row["start"]] = ""
            elif source in LEGACY_WORKER_SOURCES and prompt and tail.strip().lower().startswith("work kanban task"):
                found[row["start"]] = prompt.group(1)
                continue
        if row["start"] in found and not found[row["start"]] and source == WORKER_SOURCE and prompt:
            found[row["start"]] = prompt.group(1)
    return found


# A row with text: not a reply that only called tools.
SAID = "AND trim(coalesce(content, '')) != '' "


def chain_messages(home: Path, *, chat_id: str, after_id: int, max_chars: int, limit: int,
                   said: bool = False) -> list[sqlite3.Row]:
    """``chat_messages`` with ``newest``, through the chat and the sessions
    it continued into (compression, branches): the last ``limit`` visible
    user and assistant rows after row ``after_id``, oldest first. With
    ``said``, only rows with text (not a reply that only called tools)."""
    rows = _run(home, (
        "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT s.id FROM sessions s JOIN chain c "
        "ON s.parent_session_id = c.id) "
        "SELECT id, role, substr(" + _shown() + ", 1, ?) AS content, timestamp FROM messages "
        "WHERE session_id IN (SELECT id FROM chain) AND id > ? AND role IN ('user', 'assistant') "
        "AND active = 1 AND display_kind IS NULL AND " + _not_summary() + " " + (SAID if said else "") + "ORDER BY id DESC LIMIT ?"
    ), (chat_id, max_chars, after_id, limit))
    return rows[::-1]

