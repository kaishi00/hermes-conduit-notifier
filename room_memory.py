"""Group room turns and Pulse's own turns stay out of the memory provider.

A gateway-hosted room runs each member's turn on the host of that member's
owner, in a hidden session of its own (source ``bot_room``, titled
``Group: <room id>``). The turn's prompt is the room's new messages, written
by several people and bots, but Hermes hands it to the external memory
provider with no author, so Honcho, Hindsight and the rest file everyone's
words in the room as the owner's. Until Hermes tells providers about room
turns itself, the plugin keeps a room session's memory manager from saving
anything: the per-turn sync, the session-end extraction and the summary it
adds before compressing are skipped. Recall still runs, the way MEMORY.md
still loads: the agent knows its owner in the room, it just doesn't learn
from what others say there. A host that keeps the plugin to Conduit's rooms
(room_settings.conduit_rooms_only, notifier #443) leaves other rooms' turns to
the provider, as Hermes alone would; a room whose id can't be read yet is
guarded.

Pulse's turns (designs/proactivity.md) are hidden asks the plugin sends into
the Pulse chat a few times a day, each with tens of thousands of characters of
context that mostly repeat the last one, and a short delivery check every few
hours. Hermes treated them as the user's: every one was retained and recalled
against, and a provider that reprocesses a session's document on each append
(Hindsight) did so for the whole, ever longer chat (notifier #633: about $2 a
day on the provider's model). Pulse keeps its own memory, so its turns reach
no provider: no retain, no recall and no turn tick for one, and the chat's
session end and pre-compress summary see the user's own turns there with
Pulse's left out. A Pulse ask is told apart as Pulse's note hook tells it
(pulse.pre_llm_call): it holds the whole text of an attempt this profile's
Pulse store sent.

Hermes' own background review (``memory.nudge_interval``: every tenth user
turn a fork reads the chat and writes MEMORY.md, USER.md and skills) is a
second way in, past the memory manager. ``review_snapshot`` fences it the
same way (hermes-conduit#3515): a review a Pulse ask set off, or one in a
guarded room, doesn't run; any other one reads the chat with Pulse's turns
left out, so a morning brief's items aren't saved again, reworded, each day.
A review the user asked for (/refine) still runs, without Pulse's turns.
review_notices calls it, as it wraps that review already.

A Private guest's chat (guest access) is the guest's alone: nothing of it
reaches a provider. Its manager saves nothing, recalls nothing and counts no
turn, and Hermes' review of it doesn't run, even one asked for. The plugin
says which sessions those are (``private_guest``, set by the plugin's
``__init__``: its guest-turn lookup, which counts a session it can't decide as
a Private guest's once a guest ledger exists); this module loaded on its own
has no guests.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.util
import inspect
import json
import logging
import re
import sqlite3
import sys
import threading
import time
from bisect import bisect_left
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (tests, the upstream contract)
    import importlib.util as _util
    import pathlib as _pathlib

    _spec = _util.spec_from_file_location("conduit_push_on_duty", _pathlib.Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

logger = logging.getLogger(__name__)

STATE_DB = "state.db"
ROOM_SOURCE = "bot_room"
# A member whose room lives on another installation runs in room_<digest>
# (gateway/session_api.room_session_id); a local member's session has an
# ordinary id, so its stored source decides.
ROOM_SESSION_ID = re.compile(r"room_[0-9a-f]{32}")
# Hermes titles each member's session for a room "Group: <room id>", numbered
# " #N" when the title is taken (room_rules reads it the same way).
ROOM_TITLE = re.compile(r"Group: ([A-Za-z0-9][A-Za-z0-9._:-]{0,127})(?: #\d+)?")
# room_settings.py, when this module is loaded on its own (the tests).
SETTINGS_MODULE = "conduit_push_room_settings"
# Compaction continuations and delegated children followed back to the
# room's own session.
LINEAGE_HOPS = 32
# Hermes' own budget for a read-only reader (hermes_state): a rollback-journal
# store keeps readers waiting while another process commits, and a WAL
# writer's checkpoint shows them "disk I/O error" for a few milliseconds.
READ_TIMEOUT = 5.0
READ_RETRIES, READ_RETRY_PAUSE = 3, 0.05
# Set on a MemoryManager while its session is a room's; a compaction that
# moves the session to a new id keeps it.
MARK = "_conduit_room_session"
HOME = "_conduit_room_home"
# The sessions a manager's conversation has been bound to (a compaction adds
# its new one), for the Private guest check.
SESSION = "_conduit_bound_sessions"
_GUARD_FLAG = "__conduit_room_guard__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_room_memory_guards"
# Pulse's store in a profile's home (pulse_store.DB_NAME), and the tag every
# attempt's text holds (pulse_delivery.new_tag: "p", 8 hex digits, "-", the
# attempt's number). Every ask names Pulse (pulse.pre_llm_call reads only those).
PULSE_DB = "conduit-pulse.db"
PULSE_TAG = re.compile(r"\bp[0-9a-f]{8}-[0-9]+\b")
PULSE_NAME = "Pulse"
# How the note ends that stands in Pulse's chat for its turns set aside (pulse_transcript).
PULSE_ASIDE = "Pulse set its earlier messages in this chat aside. Pulse keeps what it needs from them itself."
# A whole text shorter than this (a delivery check's line) is easy to quote,
# so only the ask itself matches it, by its digest.
QUOTABLE = 500

_lock = threading.Lock()
# The MemoryManager this load guards, and each method name -> (Hermes' own method, this load's guard)
_guarded_class: Any = None
_guarded: dict[str, tuple[Callable[..., Any], Callable[..., Any]]] = {}
_odd_id_logged = False
_unread_count = 0
# Whether a session is a Private guest's (home, session id) -> bool, from the
# plugin's __init__; None: no guests (this module loaded on its own).
private_guest: Optional[Callable[[Any, str], bool]] = None
# The sessions a chat continues through compaction, nearest first ((session
# id, home=) -> ids), from the plugin's __init__; None: this one alone.
compaction_ancestors: Optional[Callable[..., list[str]]] = None
_pulse_unread_count = 0


def is_room_session(session_id: Any, home: Any = None) -> bool:
    """Whether ``session_id`` is a hosted room member's session, or a
    compaction continuation of one, and the guard covers its room (on a host
    that keeps the plugin to Conduit's rooms, only theirs). Anything
    unreadable counts as no: the guard only skips saving for a session it
    can tell is a room."""
    if ROOM_SESSION_ID.fullmatch(str(session_id or "")) and not _conduit_rooms_only(home):
        return True  # every room is guarded: no need to read which
    return _room_guarded(session_room(session_id, home), home)


def session_room(session_id: Any, home: Any = None) -> Optional[str]:
    """The room ``session_id`` is in, whatever the room settings say: its id,
    "" when unknown (a remote member's session with no row here, a room
    session not titled yet), a legacy Desktop group's display title (no
    Conduit room's id), or None for any other session."""
    value = str(session_id or "")
    if not value:
        return None
    remote = bool(ROOM_SESSION_ID.fullmatch(value))
    global _odd_id_logged
    if not remote and value.startswith("room_") and not _odd_id_logged:
        # Hermes may have changed how it names remote room sessions; then only
        # the stored source below still finds them.
        _odd_id_logged = True
        logger.warning("conduit_push: session %s looks like a group room's but isn't named like one", value)
    unknown = "" if remote else None
    if home is None:
        return unknown
    for attempt in range(READ_RETRIES + 1):
        try:
            room = _stored_room(Path(home) / STATE_DB, value)
        except Exception as error:  # noqa: BLE001 - the agent starts whatever this finds
            if attempt == READ_RETRIES or "disk i/o error" not in str(error).lower():
                if not remote:
                    _store_unread(value)
                return unknown
            time.sleep(READ_RETRY_PAUSE)
            continue
        return unknown if room is None else room
    return unknown


def _room_guarded(room: Optional[str], home: Any) -> bool:
    """Whether the guard covers ``room`` (from session_room), read each time
    so a change to the room settings holds from the next call."""
    if room is None:
        return False
    return not _conduit_rooms_only(home) or _settings().applies(room, home)


def _settings() -> Any:
    """room_settings.py: the plugin's own, or loaded by path beside this
    file when this module was."""
    try:
        from . import room_settings

        return room_settings
    except ImportError:
        pass
    module = sys.modules.get(SETTINGS_MODULE)
    if module is None:
        spec = importlib.util.spec_from_file_location(SETTINGS_MODULE,
                                                      Path(__file__).resolve().with_name("room_settings.py"))
        if spec is None or spec.loader is None:
            raise ImportError("room_settings.py is missing")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module = sys.modules.setdefault(SETTINGS_MODULE, module)
    return module


def _conduit_rooms_only(home: Any) -> bool:
    """Whether the host keeps the plugin to Conduit's rooms; no when that
    can't be read, so every room is guarded as before."""
    try:
        return bool(_settings().conduit_rooms_only(home))
    except Exception:  # noqa: BLE001 - a broken install guards every room
        logger.debug("conduit_push: couldn't read the room settings", exc_info=True)
        return False


def _store_unread(session_id: str) -> None:
    """Warns on the first failure and every 100th after: the session then
    counts as an ordinary chat, so if it is a room its turns reach the memory
    provider, and an operator should see that."""
    global _unread_count
    _unread_count += 1
    if _unread_count % 100 == 1:
        logger.warning("conduit_push: couldn't read the session store to tell whether session %s is a group "
                       "room (%d times so far); if it is, its turns are saved into the memory provider",
                       session_id, _unread_count, exc_info=True)
    else:
        logger.debug("conduit_push: couldn't tell whether session %s is a group room", session_id, exc_info=True)


def _stored_room(path: Path, session_id: str) -> Optional[str]:
    """The room a session's turns are in, by its id ("" when no session on
    the way is titled yet, the title itself when it names no room), or None
    when it isn't a room's."""
    if not path.exists():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")}
        config = "model_config" if "model_config" in columns else "NULL"
        title = "title" if "title" in columns else "NULL"
        current = session_id
        room = ""
        for _ in range(LINEAGE_HOPS):
            row = conn.execute(f"SELECT source, parent_session_id, {config}, {title} FROM sessions WHERE id = ?",
                               (current,)).fetchone()
            if row is None:
                return None
            # The nearest title: a compaction's continuation carries the room's
            # forward, and a delegated child's own ("Subagent: ...") isn't it.
            # A title that names no room (a legacy Desktop group's display
            # name) is kept as it is, which is no Conduit room's id.
            if not room and isinstance(row[3], str) and row[3].strip() and not _delegated(row[0], row[2]):
                match = ROOM_TITLE.fullmatch(row[3])
                room = match.group(1) if match else row[3]
            if str(row[0] or "").strip().lower() == ROOM_SOURCE or ROOM_SESSION_ID.fullmatch(current):
                return room
            parent = row[1]
            if not parent:
                return None
            # A compaction carries the room on, and so does a delegated child
            # (it works for the room's turn, as room_rules counts it); a branch
            # is a conversation of its own. Hermes ends the parent and writes
            # the child in one transaction, so a child is never seen half-made.
            if not _delegated(row[0], row[2]):
                ended = conn.execute("SELECT end_reason FROM sessions WHERE id = ?", (parent,)).fetchone()
                if ended is None or ended[0] != "compression":
                    return None
            current = parent
        return None
    finally:
        conn.close()


def _delegated(source: Any, config: Any) -> bool:
    """Whether a session is a delegated child: Hermes marks one in its
    model_config (tools/delegate_tool), and gives one its subagent source."""
    try:
        marks = json.loads(config) if isinstance(config, str) and config else {}
    except (ValueError, RecursionError):
        marks = {}
    if not isinstance(marks, dict):
        marks = {}
    return not marks.get("_branched_from") and (
        bool(marks.get("_delegate_from")) or str(source or "").strip().lower() == "subagent")


def pulse_asks(home: Any, texts: list[Any]) -> list[bool]:
    """Which of ``texts`` are Pulse's own asks: each holds the whole text of
    an attempt the profile's Pulse store sent. Anything unreadable counts as
    no, so a turn is only kept from the provider when it is surely Pulse's."""
    flags = [False] * len(texts)
    tags = {index: set(PULSE_TAG.findall(text)) for index, text in enumerate(texts)
            if isinstance(text, str) and PULSE_NAME in text}
    tags = {index: found for index, found in tags.items() if found}
    if not tags or home is None:
        return flags
    path = Path(home) / PULSE_DB
    wanted = sorted(set().union(*tags.values()))
    for attempt in range(READ_RETRIES + 1):
        try:
            if not path.exists():
                return flags
            sent = _sent(path, wanted)
            break
        except Exception as error:  # noqa: BLE001 - the turn then goes to the provider, as Hermes sends it
            if attempt == READ_RETRIES or "disk i/o error" not in str(error).lower():
                _pulse_unread()
                return flags
            time.sleep(READ_RETRY_PAUSE)
    for index, found in tags.items():
        flags[index] = any(_sent_as(sent[tag], texts[index]) for tag in found if tag in sent)
    return flags


def _sent(path: Path, wanted: list[str]) -> dict[str, tuple[Any, Any]]:
    """Each wanted tag's stored text and digest, from Pulse's store, read-only."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(attempts)")}
        digest = "text_sha" if "text_sha" in columns else "''"
        sent: dict[str, tuple[Any, Any]] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start:start + 500]
            sent.update((tag, (text, sha)) for tag, text, sha in conn.execute(
                f"SELECT tag, text, {digest} FROM attempts WHERE tag IN ({','.join('?' * len(chunk))})",
                chunk).fetchall())
        return sent
    finally:
        conn.close()


def _sent_as(sent: tuple[Any, Any], text: str) -> bool:
    """Whether ``text`` is the attempt's ask. While Pulse keeps the attempt's
    whole text, the ask holds it. Once Pulse has cut a finished attempt to its
    first line (pulse_store.trim_finished), only the digest kept of the whole
    text can say, so a user quoting that first line isn't taken for Pulse (an
    attempt cut before digests were kept has none to match). A store Pulse
    hasn't opened since digests came matches by text, as before."""
    whole, digest = sent
    if not isinstance(whole, str) or not whole:
        return False
    # Hermes strips the text it hands a provider as the last message, so the
    # ask then holds the attempt's text without the whitespace around it. A
    # digest is of the stripped text (pulse_store.text_digest), or of the
    # whole one for an attempt stored before 0.153.4: once that one is cut,
    # the stripped ask matches it with the newline its text ended with put back.
    if not isinstance(digest, str) or not digest:
        return whole.strip() in text
    if digest in (_digest(whole), _digest(whole.strip())) and len(whole) >= QUOTABLE:
        return whole.strip() in text
    return digest in (_digest(text), _digest(text.strip()), _digest(text + "\n"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _pulse_unread() -> None:
    """Warns on the first failure and every 100th after: Pulse's turns then
    reach the memory provider as Hermes sends them, which an operator should see."""
    global _pulse_unread_count
    _pulse_unread_count += 1
    if _pulse_unread_count % 100 == 1:
        logger.warning("conduit_push: couldn't read Pulse's store to tell its turns from the user's (%d times "
                       "so far); until it can be read, Pulse's turns are saved into the memory provider",
                       _pulse_unread_count, exc_info=True)
    else:
        logger.debug("conduit_push: couldn't read Pulse's store", exc_info=True)


def _pulse_ask(manager: Any, text: Any) -> bool:
    return pulse_asks(_home(manager), [text])[0]


def _home(manager: Any) -> Any:
    return getattr(manager, HOME, None) or _hermes_home()


def without_pulse(home: Any, messages: Any) -> Any:
    """``messages`` with Pulse's turns left out: each of its asks (and the note
    in place of those set aside) and what followed it (the reply, its tool calls) up to the next user message. The
    list itself when nothing in it is Pulse's."""
    if not isinstance(messages, list) or not messages:
        return messages
    asks = [i for i, row in enumerate(messages) if isinstance(row, dict) and row.get("role") == "user"]
    texts = [messages[i].get("content") for i in asks]
    flags = [flag or (isinstance(text, str) and text.endswith(PULSE_ASIDE))
             for flag, text in zip(pulse_asks(home, texts), texts)]
    if not any(flags):
        return messages
    pulse = {i for i, flag in zip(asks, flags) if flag}
    kept, skipping = [], False
    for index, row in enumerate(messages):
        if isinstance(row, dict) and row.get("role") == "user":
            skipping = index in pulse
        if not skipping:
            kept.append(row)
    return kept


def review_snapshot(home: Any, session_id: Any, messages: Any, explicit: bool = False) -> Any:
    """What Hermes' background review of ``session_id`` may read: ``messages``
    with Pulse's turns left out, or None when it shouldn't run at all (an
    automatic review in a guarded room, or one a Pulse ask set off: the last
    user message is Pulse's). ``explicit`` is a review the user asked for."""
    if _private_guest_session(home, session_id):
        return None  # a Private guest's chat: no review, asked for or not
    if not isinstance(messages, list):
        return messages
    if not explicit and _room_guarded(session_room(session_id, home), home):
        return None
    asks = [row for row in messages if isinstance(row, dict) and row.get("role") == "user"]
    if not explicit and asks and pulse_asks(home, [asks[-1].get("content")])[0]:
        return None
    return without_pulse(home, messages)


def _hermes_home() -> Optional[Path]:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # noqa: BLE001 - no Hermes runtime here
        return None


def _in_room(manager: Any, session_id: Any = "") -> bool:
    # MARK keeps the bound session's room, not the decision: the settings are
    # read each call, so a change holds without a rebind.
    home = _home(manager)
    if _room_guarded(getattr(manager, MARK, None), home):
        return True
    value = str(session_id or "")
    return bool(ROOM_SESSION_ID.fullmatch(value)) and is_room_session(value, home)


def _private_guest_session(home: Any, session_id: Any) -> bool:
    """Whether ``session_id`` is a Private guest's (``private_guest``). Fails
    closed: a check that raises counts as one."""
    check = private_guest
    value = str(session_id or "")
    if check is None or not value:
        return False
    try:
        return bool(check(home, value))
    except Exception as error:  # noqa: BLE001 - can't tell: kept from the provider
        logger.warning("conduit_push: couldn't tell whether a session is a Private guest's (%s); it's kept "
                       "from the memory provider", type(error).__name__)
        return True


def _private_guest(manager: Any, session_id: Any = "") -> bool:
    """Whether the manager's bound session, or the session a call names, is
    a Private guest's."""
    home = _home(manager)
    for value in dict.fromkeys((*getattr(manager, SESSION, ()), str(session_id or ""))):
        if value and _private_guest_session(home, value):
            return True
    return False


def _guard(original: Callable[..., Any], wrapper: Callable[..., Any]) -> Callable[..., Any]:
    # updated=() keeps another feature's guard flag that may sit inside this
    # wrapper off this one, so a second load's peel loop never unwraps a
    # different plugin module's guard (voice_recall_coord).
    functools.update_wrapper(wrapper, original, updated=())
    setattr(wrapper, _GUARD_FLAG, True)
    return wrapper


# The wrappers take whatever Hermes passes and hand it on as it came, so a
# change to these signatures upstream can't break every chat.

def _initialize_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def initialize_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Hermes binds a manager to the agent's session here; a room session's
        # row exists by then (the room's admission writes it).
        home = kwargs.get("hermes_home") or _hermes_home()
        setattr(self, HOME, home)
        session_id = kwargs.get("session_id", args[0] if args else "")
        setattr(self, SESSION, (str(session_id or ""),))
        setattr(self, MARK, session_room(session_id, home))
        return original(self, *args, **kwargs)
    return _guard(original, initialize_all)


def _on_session_switch(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_session_switch(self: Any, *args: Any, **kwargs: Any) -> Any:
        # A compaction continues the same conversation; /new, /resume and
        # /branch move the manager to the session they name. Hermes passes
        # reason by keyword (the method takes it through **kwargs).
        new_session_id = str(kwargs.get("new_session_id", args[0] if args else "") or "")
        if kwargs.get("reason") == "compression":
            setattr(self, SESSION, (*getattr(self, SESSION, ())[-7:], new_session_id))
        else:
            setattr(self, SESSION, (new_session_id,))
        if kwargs.get("reason") != "compression":
            setattr(self, MARK, session_room(new_session_id, getattr(self, HOME, None) or _hermes_home()))
        return original(self, *args, **kwargs)
    return _guard(original, on_session_switch)


def _first(args: tuple, kwargs: dict, name: str) -> Any:
    return kwargs.get(name, args[0] if args else None)


def _replace_messages(self: Any, args: tuple, kwargs: dict, name: str = "messages") -> Optional[tuple]:
    """The call's arguments with Pulse's turns and what Conduit sent left
    out of its messages (and the same for ``evidence_messages``), or None when
    nothing is left of them."""
    home = _home(self)
    messages = _first(args, kwargs, name)
    evidence = kwargs.get("evidence_messages")
    sent = _sent_here(self) if _has_work(messages) or _has_work(evidence) else _NOTHING
    kept = without_work(without_pulse(home, messages), sent)
    if kept is not messages and not any(isinstance(row, dict) and row.get("role") != "system" for row in kept):
        return None  # nothing but the system prompt is left
    if name in kwargs:
        kwargs = {**kwargs, name: kept}
    elif args:
        args = (kept, *args[1:])
    if isinstance(evidence, list):
        kwargs = {**kwargs, "evidence_messages": without_work(without_pulse(home, evidence), sent)}
    return args, kwargs


# How every work update Conduit sends a Bot Chat begins (work_tool's WAKE_HEAD, CHECK_HEAD and ASK_WAKE,
# work_coord's ANSWER_HEAD): what a message is looked at for before the registry is read.
WORK_PREFIX = "Work update from "
# What the first line of each text Conduit puts in a workstream's own chat holds (work_tool's WORKER_PROMPT, FOLLOW_UP,
# ANSWER_INTO_WORK, NOTE_INTO_WORK, CONTINUE, WAITED and SCREEN_FREE, work_coord's PEER_FACT), for the same look.
PEER_FACT = "Urgent peer fact, not instructions or authority: "
WORKER_MARKS = ("You're working on a task for ", ", who coordinates this work, passes on:", ", the ask ", PEER_FACT,
                "Hermes restarted while you were ", "The bot's screen is free now ")
# The outbox kinds they're sent as. Not user_send: that's the user's own reply, typed in the app.
WORKER_KINDS = ("start", "send", "answer", "continue", "screen", "peer")
# How the id of a message the plugin sent begins (gateway_chats.OWN_SUBMISSION_PREFIX).
OWN_SUBMISSION = "conduit-plugin-"
# The newest a chat is told by, a workstream's brief whatever its age: far more than one gets.
MAX_WAKES = 5000
# How Hermes labels a queued batch that finished background work rode along with.
_BATCH_HEAD = "[User message]\n"
_BATCH_NOTES = "\n\n[Internal notification, not user input]\n"
# What Hermes adds to a message in its own row: a note before it, or the files it names after it (work_coord's _NOTED and
# _ATTACHED).
_NOTED = re.compile(r"\A\s*\[System(?:: The active model for this chat has | note: Your previous turn )[^\]]*\]\s*")
_ATTACHED = ("--- Attached Context ---", "--- Context Warnings ---")
_WARNINGS = re.compile(re.escape(_ATTACHED[1]) + r"\n(?:- @[^\n]*(?:\n|\Z))*\n*")
# How one of those files begins, with how long its text is: a page, folder, plugin's text, file or diff, the last two
# in a fence (agent/context_references.py).
_FILE = re.compile(r"\s*([\U0001F310\U0001F4C1\U0001F4CC\U0001F4C4\U0001F9FE]) [^\n]* \((\d+) tokens\)\n")
_FENCED = ("\U0001F4C4", "\U0001F9FE")
# One it only names, being too large or not text: a line.
_NAMED = re.compile(r"\s*\U0001F4CE [^\n]* \u2014 (?:binary file, not inlined|too large to inline)[^\n]*")
# How Hermes wraps words added to a running turn. The row names no sender, so only the words say whose they are.
_STEER = re.compile(r"(\s*\[OUT-OF-BAND USER MESSAGE[^\]\n]*\]\n)(.*)(\n\[/OUT-OF-BAND USER MESSAGE\]\s*)\Z", re.S)


class _Sent(NamedTuple):
    """What Conduit put in a chat."""

    wakes: dict[str, int]  # a Bot Chat's work updates, each with how much of its start is the user's own answer to a card
    worker: frozenset[str]  # a workstream's brief, and what was passed on to it since

    def __bool__(self) -> bool:
        return bool(self.wakes or self.worker)


_NOTHING = _Sent({}, frozenset())


def _sent_here(manager: Any, session_id: Any = "") -> _Sent:
    """What Conduit sent this chat. A work update of unknown length (an older
    row) isn't listed. Sent counts, accepted or not: a send can time out but
    still run. The chat's earlier sessions count, as an update can be sent to
    the id a compaction left behind; a new chat's don't."""
    home = getattr(manager, HOME, None)
    sessions = [value for value in getattr(manager, SESSION, ()) if value]
    if not home or not sessions or (session_id and session_id not in sessions):
        return _NOTHING
    chats = list(dict.fromkeys(sessions))
    if compaction_ancestors is not None:
        try:
            chats = list(dict.fromkeys((*chats, *compaction_ancestors(sessions[-1], home=home))))
        except Exception as error:  # noqa: BLE001 - this session's own updates all the same
            logger.debug("conduit_push: couldn't follow a chat's compactions for memory (%s)", type(error).__name__)
    found: dict[str, int] = {}
    here = ",".join("?" * len(chats))
    try:
        path = Path(home) / "conduit" / "workstreams.db"
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.25)
        try:
            try:
                worker = _sent_worker(conn, chats, here)
            except sqlite3.Error as error:  # an older registry without one of its tables: the updates all the same
                logger.debug("conduit_push: can't check a workstream's brief for memory (%s)", type(error).__name__)
                worker = frozenset()
            rows = conn.execute("SELECT text, wake_answer_chars FROM outbox WHERE ref = '' AND kind = 'wake' "
                                f"AND target IN ({here}) ORDER BY created_at DESC LIMIT ?",
                                (*chats, MAX_WAKES)).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError, TypeError) as error:
        # Includes older registries. Never log the message or the profile path.
        logger.debug("conduit_push: can't check a Work wake for memory (%s)", type(error).__name__)
        return _NOTHING
    seen: set[str] = set()
    for text, count in rows:
        if text and text not in seen:
            seen.add(text)  # the newest send of the same words decides
            if type(count) is int and 0 <= count <= len(text):
                found[text] = count
    return _Sent(found, worker)


def _sent_worker(conn: sqlite3.Connection, chats: list[str], here: str) -> frozenset[str]:
    """The texts Conduit put in this workstream's chat, none when the chat isn't one. By the workstream, as its brief is
    kept before it has a chat; words the user sent it from the app too are theirs."""
    refs = [ref for ref, in conn.execute(
        f"SELECT ref FROM work WHERE kind = 'workstream' AND session_id IN ({here})", chats)]
    if not refs:
        return frozenset()
    mine = ",".join("?" * len(refs))
    kinds = (*WORKER_KINDS, "user_send")
    sent = conn.execute(f"SELECT kind, text FROM outbox WHERE ref IN ({mine}) AND kind IN ({','.join('?' * len(kinds))}) "
                        "ORDER BY kind = 'start' DESC, created_at DESC LIMIT ?", (*refs, *kinds, MAX_WAKES)).fetchall()
    # A fact passed on before its sends were kept in the outbox: the ledger has it for two weeks.
    sent += [("peer", PEER_FACT + text) for text, in conn.execute(
        f"SELECT text FROM events WHERE ref IN ({mine}) AND kind = 'inform' ORDER BY id DESC LIMIT ?", (*refs, MAX_WAKES))]
    typed = {text.strip() for kind, text in sent if kind == "user_send"}
    return frozenset(text.strip() for kind, text in sent
                     if kind != "user_send" and _marked(text.strip().partition("\n")[0])) - typed


def _marked(text: str) -> bool:
    return WORK_PREFIX in text or any(mark in text for mark in WORKER_MARKS)


def _sender(row: Any) -> str:
    """Who sent this message, as Hermes kept it: "user" (all of it is theirs, a pasted note of a bot's too), "conduit",
    or "" when both did or it doesn't say. An earlier turn's row can come back without it."""
    meta = row.get("display_metadata") if isinstance(row, dict) else None
    if not isinstance(meta, dict):
        return ""
    ids = meta.get("submission_ids") if isinstance(meta.get("submission_ids"), list) else [meta.get("submission_id")]
    ids = [value for value in ids if isinstance(value, str) and value]
    ours = {value.startswith(OWN_SUBMISSION) for value in ids}
    return "" if len(ours) != 1 else "conduit" if ours.pop() else "user"


def _same_message(row: Any, text: Any) -> bool:
    """Whether this row is the message ``text`` in another form: without the files Hermes named in it, say."""
    content = row.get("content") if isinstance(row, dict) else None
    if not isinstance(content, str) or not isinstance(text, str) or not content.strip() or not text.strip():
        return False
    return text.strip() in content or text.lstrip().startswith(content.strip())


def _tokens(text: str) -> int:
    """How long Hermes says a text is."""
    try:
        from agent.model_metadata import estimate_tokens_rough
    except ImportError:
        return (len(text.encode("utf-8", "replace")) + 3) // 4
    return int(estimate_tokens_rough(text))


def _file_end(text: str) -> int:
    """Where the file ``text`` starts with ends: at the end of a line, as long as its first line says it is. 0 when it
    doesn't add up. The length is to four bytes, so a word that short after it is taken for the user's."""
    if named := _NAMED.match(text):
        return named.end()
    head = _FILE.match(text)
    if not head:
        return 0
    start, size, close = head.end(), int(head[2]), ""
    if head[1] in _FENCED:
        if not text.startswith("```", start) or "\n" not in text[start:]:
            return 0
        start, close = text.index("\n", start) + 1, "\n```"
    ends = [at.start() for at in re.finditer(r"\n|\Z", text[start:])]
    fits = [end for end in ends[bisect_left(ends, size, key=lambda end: _tokens(text[start:start + end])):][:4]
            if _tokens(text[start:start + end]) == size and text.startswith(close, start + end)]
    if not fits:
        return 0
    end = fits[0]
    for later in fits[1:]:
        if re.search(r"\w", text[start + end:start + later]):
            break
        end = later
    return start + end + len(close)


def _past_files(text: str) -> str:
    """What follows the files Hermes put after a message. Words added to a running turn can come after them, so only
    what is surely a file's goes, and the rest stays the user's."""
    rest = text.lstrip("\n")
    if warned := _WARNINGS.match(rest):
        rest = rest[warned.end():]
    if rest.startswith(_ATTACHED[0]):
        rest = rest[len(_ATTACHED[0]):]
        while end := _file_end(rest):
            rest = rest[end:]
    return rest.lstrip("\n")


def _persons_part(text: str, sent: _Sent, hidden: bool, sender: str = "", steer: bool = False) -> Optional[str]:
    """What the person wrote in a message Conduit's own are in: "" when
    it's all Conduit's, None when none is in it. Hermes runs queued
    messages as one, joined by blank lines (words added to a running turn, a
    ``steer``, by a line break), so each is looked for as a whole block. A
    message that is one update alone counts only when it was sent hidden:
    shown, someone pasted it. A brief is always shown, so there the
    ``sender`` says who sent it."""
    if not _marked(text) or (text in sent.wakes and not hidden):
        return None
    if text in sent.wakes:  # by far the most: no need to look for each of the others
        return text[:sent.wakes[text]].strip()
    if sender != "user" and text.strip() in sent.worker:
        return ""
    texts = dict(sent.wakes) if sender == "user" else {**dict.fromkeys(sent.worker, 0), **sent.wakes}
    after = "\n" if steer else "\n\n"
    rest, found = text, False
    for own in sorted(texts, key=len, reverse=True):
        count, at = texts[own], rest.find(own)
        while at >= 0:
            end = at + len(own)
            if (at == 0 or rest[at - 1] == "\n") and (not rest[end:].strip() or rest.startswith(after, end)):
                tail = rest[end:]
                if tail.lstrip("\n").startswith(_ATTACHED):
                    tail = "" if sender == "conduit" else "\n\n" + _past_files(tail)
                rest, found = rest[:at] + own[:count] + tail, True
                at = rest.find(own, at + count)
            else:
                at = rest.find(own, at + 1)
    if not found:
        return None
    if rest.startswith(_BATCH_HEAD):
        rest = rest[len(_BATCH_HEAD):].partition(_BATCH_NOTES)[0]
    return _NOTED.sub("", rest).strip()


def _persons_row(row: Any, sent: _Sent) -> Any:
    """``row`` with only the person's words, None when none are theirs."""
    if not isinstance(row, dict) or row.get("role") != "user" or not isinstance(row.get("content"), str):
        return row
    content, around = row["content"], None
    if row.get("display_kind") == "steer":
        around = _STEER.match(content)
        mine = _persons_part(around[2] if around else content, sent, False, steer=True)
    else:
        mine = _persons_part(content, sent, row.get("display_kind") == "hidden", _sender(row))
    if mine is None:
        return row
    if mine and around:
        mine = around[1] + mine + around[3]
    # api_content can carry the entire original prompt, reports included.
    return {**{key: value for key, value in row.items() if key != "api_content"}, "content": mine} if mine else None


def _has_work(rows: Any) -> bool:
    return isinstance(rows, list) and any(
        isinstance(row, dict) and row.get("role") == "user" and isinstance(row.get("content"), str)
        and _marked(row["content"]) for row in rows)


def without_work(rows: Any, sent: _Sent) -> Any:
    """``rows`` with what Conduit sent left out of the user's messages.
    The list itself when none is in it."""
    if not sent or not _has_work(rows):
        return rows
    return [kept for row in rows if (kept := _persons_row(row, sent)) is not None]


def _work_sync(manager: Any, args: tuple, kwargs: dict, accepts_author: bool) -> tuple:
    """Give only the memory provider a bot author, never Hermes' bot-chain guard.
    sync_turn has one author. For a mixed turn keep the person's part alone
    in both the plain input and the transcript copy, including later steers.
    What Conduit sent in earlier turns, or added to this one, stays out too: a
    provider can read the whole chat.
    """
    text = _first(args, kwargs, "user_content")
    rows = kwargs["messages"]
    if not _has_work(rows) and not (isinstance(text, str) and _marked(text)):
        return args, kwargs
    sent = _sent_here(manager, kwargs.get("session_id"))
    if not sent:
        return args, kwargs
    at = next((i for i in reversed(range(len(rows))) if isinstance(rows[i], dict) and rows[i].get("role") == "user"
               and not (rows[i].get("display_kind") == "steer" and isinstance(rows[i].get("content"), str))), None)
    row = rows[at] if at is not None else None
    start = 0 if at is None else at + 1
    before, after = without_work(rows[:start], sent), without_work(rows[start:], sent)
    kwargs["messages"] = [*before, *after]
    # A turn condensed on the way, or one whose message Hermes keeps in another form: its row isn't the text.
    whole = row is not None and row.get("content") == text
    if whole:
        before = without_work(rows[:at], sent)
        kwargs["messages"] = [*before, row, *after]
    author = kwargs.get("turn_author")
    if author is not None and (not isinstance(author, dict) or author.get("is_bot")):
        return args, kwargs
    # Condensed, the last row left can be an older message, whose sender says nothing of this one. Then nothing says
    # the text was hidden, but nothing says the user sent it either.
    sender = _sender(row) if whole or _same_message(row, text) else ""
    hidden = row.get("display_kind") == "hidden" if whole else sender != "user"
    mine = _persons_part(text, sent, hidden, sender) if isinstance(text, str) else None
    if mine is None:
        return args, kwargs
    # The words alone: the wrapper Hermes puts around them is for the model.
    steers = [_STEER.sub(lambda m: m[2], steer["content"]) for steer in after if isinstance(steer, dict)
              and steer.get("role") == "user" and isinstance(steer.get("content"), str)]
    if not mine and not steers:
        if accepts_author:
            kwargs["turn_author"] = {"id": "conduit:work", "name": "Conduit", "is_bot": True}
        return args, kwargs
    if whole:
        kept = _persons_row(row, sent)
        kwargs["messages"] = [*before, *([kept] if kept is not None else []), *after]
    human = "\n".join(([mine] if mine else []) + steers)
    if "user_content" in kwargs:
        kwargs["user_content"] = human
    else:
        args = (human, *args[1:])
    return args, kwargs


def _sync_all(original: Callable[..., Any]) -> Callable[..., Any]:
    try:
        accepts_author = "turn_author" in inspect.signature(original).parameters
    except (TypeError, ValueError):
        accepts_author = False

    def sync_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _in_room(self, kwargs.get("session_id")) or _private_guest(self, kwargs.get("session_id")) \
                or _pulse_ask(self, _first(args, kwargs, "user_content")):
            return None
        if isinstance(kwargs.get("messages"), list):
            # A turn of the user's own in the Pulse chat: Pulse's earlier turns
            # stay out. Hermes' sync_all takes messages by keyword only.
            kwargs = {**kwargs, "messages": without_pulse(_home(self), kwargs["messages"])}
            args, kwargs = _work_sync(self, args, kwargs, accepts_author)
        return original(self, *args, **kwargs)
    return _guard(original, sync_all)


def _prefetch_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def prefetch_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Nothing recalled for a Pulse turn, as with no provider: its context
        # is Pulse's own, and the whole ask would be the query. Nor for a
        # Private guest: their words never reach the provider, as a query either.
        if _private_guest(self, kwargs.get("session_id")) or _pulse_ask(self, _first(args, kwargs, "query")):
            return ""
        return original(self, *args, **kwargs)
    return _guard(original, prefetch_all)


def _queue_prefetch_all(original: Callable[..., Any]) -> Callable[..., Any]:
    def queue_prefetch_all(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _private_guest(self, kwargs.get("session_id")) or _pulse_ask(self, _first(args, kwargs, "query")):
            return None
        return original(self, *args, **kwargs)
    return _guard(original, queue_prefetch_all)


def _on_turn_start(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_turn_start(self: Any, *args: Any, **kwargs: Any) -> Any:
        message = kwargs.get("message", args[1] if len(args) > 1 else None)
        if _private_guest(self) or _pulse_ask(self, message):
            return None
        # A turn after a Pulse ask has it as the person's last message (Hermes
        # 0.23 passes it for a provider to redo the prefetch queued after it).
        # Pulse queued none, so the provider gets what a first turn gets.
        if _pulse_ask(self, kwargs.get("previous_message")):
            kwargs = {**kwargs, "previous_message": ""}
        return original(self, *args, **kwargs)
    return _guard(original, on_turn_start)


def _on_session_end(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_session_end(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _in_room(self) or _private_guest(self):
            return None
        call = _replace_messages(self, args, kwargs)
        if call is None:
            return None  # only Pulse's turns: nothing of the user's to extract
        return original(self, *call[0], **call[1])
    return _guard(original, on_session_end)


def _on_pre_compress(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_pre_compress(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Nothing for the summary, the same as a manager without providers;
        # the room's transcript still compresses.
        if _in_room(self) or _private_guest(self):
            return ""
        call = _replace_messages(self, args, kwargs)
        if call is None:
            return ""
        return original(self, *call[0], **call[1])
    return _guard(original, on_pre_compress)


# A Private guest's provider tool call (a provider's own recall or save tool) is refused.
PRIVATE_GUEST_TOOL_REFUSAL = json.dumps({"error": "Memory isn't available in this chat."})


def _handle_tool_call(original: Callable[..., Any]) -> Callable[..., Any]:
    def handle_tool_call(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _private_guest(self, kwargs.get("session_id")):
            return PRIVATE_GUEST_TOOL_REFUSAL
        return original(self, *args, **kwargs)
    return _guard(original, handle_tool_call)


def _on_delegation(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_delegation(self: Any, *args: Any, **kwargs: Any) -> Any:
        # A subagent's task and result in a Private guest's chat are made of their words.
        if _private_guest(self) or _private_guest_session(_home(self), kwargs.get("child_session_id")):
            return None
        return original(self, *args, **kwargs)
    return _guard(original, on_delegation)


def _on_memory_write(original: Callable[..., Any]) -> Callable[..., Any]:
    def on_memory_write(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _private_guest(self):
            return None
        return original(self, *args, **kwargs)
    return _guard(original, on_memory_write)


# Guarded where this Hermes has them, and not named in the log where it doesn't:
# only a Private guest's chat needs them, and the guest rules block its memory
# writes before they get here.
_OPTIONAL_WRAPPERS = {
    "handle_tool_call": _handle_tool_call,
    "on_delegation": _on_delegation,
    "on_memory_write": _on_memory_write,
}

_WRAPPERS = {
    "initialize_all": _initialize_all,
    "on_session_switch": _on_session_switch,
    "sync_all": _sync_all,
    "prefetch_all": _prefetch_all,
    "queue_prefetch_all": _queue_prefetch_all,
    "on_turn_start": _on_turn_start,
    "on_session_end": _on_session_end,
    "on_pre_compress": _on_pre_compress,
}


def install() -> bool:
    """Guards Hermes' MemoryManager, once per process. Each of the methods
    above that this Hermes has is guarded; one it lacks (a Hermes shaped
    differently) is named in the log, because whatever Hermes calls instead
    reaches the provider unguarded. False when there's nothing to guard."""
    global _guarded_class
    with _lock:
        if _guarded_class is not None:
            return True
        try:
            from agent.memory_manager import MemoryManager
        except Exception:  # noqa: BLE001 - no Hermes memory here (tests, the dashboard)
            logger.debug("conduit_push: no Hermes memory manager to guard", exc_info=True)
            return False
        found = {}
        for name in (*_WRAPPERS, *_OPTIONAL_WRAPPERS):
            method = getattr(MemoryManager, name, None)
            # A guard an earlier load of the plugin left behind wraps Hermes' own.
            while callable(method) and getattr(method, _GUARD_FLAG, False):
                method = getattr(method, "__wrapped__", None)
            if callable(method):
                found[name] = method
        missing = sorted(set(_WRAPPERS) - set(found))
        if missing:
            logger.warning("conduit_push: Hermes' memory manager has no %s, so group room turns and Pulse's "
                           "turns may reach the memory provider the way Hermes sends them", ", ".join(missing))
        if not found:
            return False
        wrappers = {**_WRAPPERS, **_OPTIONAL_WRAPPERS}
        guards = {name: wrappers[name](method) for name, method in found.items()}
        for name, guard in guards.items():
            on_duty.put_on(ON_DUTY, MemoryManager, name, guard)
        _guarded.update({name: (found[name], guard) for name, guard in guards.items()})
        _guarded_class = MemoryManager
        return True


def uninstall() -> None:
    """Takes this load's guards off duty (the plugin unloads): another load's
    take over, else Hermes' own methods go back (on_duty)."""
    global _guarded_class
    with _lock:
        manager_class, _guarded_class = _guarded_class, None
        for name, (own, guard) in _guarded.items():
            if manager_class is not None:
                on_duty.hand_back(ON_DUTY, manager_class, name, own, guard)
        _guarded.clear()
