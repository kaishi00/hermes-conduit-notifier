"""Voice transcripts and call end: a live call's turns saved into its chat."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import math
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import chats, core, gemini_qwen_live, memory, session_usage

logger = core.logger
router = core.router


# --- Voice transcripts -------------------------------------------------------
#
# Conduit's live voice calls (Gemini Live, GPT-Live) never run a Hermes turn,
# so nothing records them. These routes write a call's settled turns straight
# into this profile's session store as an ordinary session row: no gateway,
# no agent, no model call. A resumed call appends to the same row.
#
# Rows keep source "desktop" and no model on purpose: Hermes treats a
# session's source as the agent platform (it picks the toolsets) and restores
# the stored model on resume, so typing into a saved call must look exactly
# like a Conduit chat. Conduit's own labels (voice call / classic voice chat /
# voice job) live in state_meta, which the agent never reads.
#
# A call attached to a chat (started in it, or a Hermes call from it) is part
# of that chat, not a session of its own (hermes-conduit#556): its turns are
# kept in state_meta under the call, listed for the chat, and the chat's own
# messages stay as Hermes wrote them. Its end writes the call to memory under
# the chat's session; the chat itself isn't ended.
VOICE_MAX_BODY_BYTES = 1024 * 1024
VOICE_MAX_TURNS = 500
VOICE_MAX_INDEX = 100_000
VOICE_MAX_TURN_CHARS = 16000
VOICE_MAX_TITLE_CHARS = 120
VOICE_MAX_SUMMARY_CHARS = 8000
VOICE_MAX_TAGS = 2000
VOICE_PRUNE_BATCH = 50
VOICE_TIMEOUT_S = 20.0
VOICE_WRITE_LIMIT = 120
VOICE_WRITE_WINDOW_S = 60.0
VOICE_READ_LIMIT = 600
VOICE_MAX_TIMESTAMP = 32_503_680_000  # year 3000
VOICE_SESSION_SOURCE = "desktop"
VOICE_END_REASON = "conduit_voice"
VOICE_TAG_KINDS = frozenset({"call", "classic", "job"})
# Local Live calls (the user's own speech server) save like the others.
VOICE_ENGINES = frozenset({"gemini-live", "gpt-live", "grok-live", "qwen-live", "local-live", "classic"})
VOICE_TAGS_KEY = "conduit.voice.tags"
VOICE_CALLS_KEY = "conduit.voice.calls:{session_id}"
VOICE_CREATED_KEY = "conduit.voice.created"
VOICE_MAX_CALLS = 500
VOICE_SUMMARY_KEY = "conduit.voice.summary:{session_id}"
VOICE_CHAT_CALL_KEY = "conduit.voice.chat_call:{call_id}"
VOICE_CHAT_CALLS_KEY = "conduit.voice.chat_calls:{chat_id}"
# The ids of a compressed chat that the tags answer names, newest kept: far
# more than a chat compresses, it only bounds the answer.
VOICE_MAX_CHAT_CHAIN = 200
# A resumed call appends to its row, but when it runs its requests in a side
# chat (hermes-conduit issue 3916) its saves name the home chat and the side
# chat, and the host recaps those turns to the home. One record per resumed
# call: a row can take more than one call over its life. The list bounds the
# records a row leaves behind.
VOICE_ROW_RECAP_KEY = "conduit.voice.row_recap:{call_id}"
VOICE_ROW_RECAPS_KEY = "conduit.voice.row_recaps:{session_id}"
VOICE_MAX_ROW_RECAPS = 20
# A call's record is one meta value rewritten on each save: this bounds a
# chat call's and a resumed row call's.
VOICE_MAX_CHAT_CALL_TURNS = 2000
# Calls kept per chat; past it the oldest goes.
VOICE_MAX_CHAT_CALLS = 50
# Every chat's kept calls in one list, oldest first, so each device can file
# the chats under Voice and draw their call cards: call_id, chat_id, engine,
# started_at, ended_at. Written with each save; a host that predates it is
# read once from the calls themselves.
VOICE_CHAT_CALL_INDEX_KEY = "conduit.voice.chat_call_index"
VOICE_MAX_CHAT_CALL_INDEX = 300
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_VOICE_UNSUPPORTED = "This Hermes version can't store voice transcripts; update Hermes"

_voice_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="conduit-voice")
# One writer at a time: the tag map is a read-modify-write JSON value, and a
# call's written-turn counter must not race a retried flush of the same call.
_voice_locks: Dict[str, threading.Lock] = {}
_voice_locks_guard = threading.Lock()


def _voice_lock() -> threading.Lock:
    """One writer at a time per profile, so a slow store in one profile never
    holds up another's (called inside the profile scope)."""
    from hermes_constants import get_hermes_home
    with _voice_locks_guard:
        return _voice_locks.setdefault(str(get_hermes_home()), threading.Lock())


# Conduit saves a call once, when it ends (retried from its outbox if that
# fails), plus a tag or summary; this only stops a runaway client from growing
# state.db without bound.
_voice_write_limiter = core._MintLimiter(VOICE_WRITE_LIMIT, VOICE_WRITE_WINDOW_S,
                                    message="Too many voice history writes; try again shortly")
_voice_read_limiter = core._MintLimiter(VOICE_READ_LIMIT, VOICE_WRITE_WINDOW_S,
                                   message="Too many voice history reads; try again shortly")
_VOICE_READ = ("get_meta",)
_VOICE_WRITE = ("get_meta", "set_meta", "get_session")
_VOICE_SAVE = _VOICE_WRITE + ("ensure_session",)


def _voice_id(value: Any, what: str) -> str:
    text = str(value or "").strip()
    if not _VOICE_ID_RE.match(text):
        raise core.TokenError(400, f"{what} is missing or invalid")
    return text


def _open_voice_db(needs=_VOICE_READ, appends: bool = False):
    """This profile's session store (profile-scoped by _run_scoped); 501 without the methods *needs*,
    or, with *appends*, without either message writer."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError as exc:
        if exc.name != "hermes_constants":
            raise
        raise core.TokenError(501, _VOICE_UNSUPPORTED)
    # Pinned to the profile: this runs on a worker thread, where Hermes'
    # ambient home lookup could fall back to the launch profile.
    try:
        db = core._hermes_store().open_store(get_hermes_home())
    except ImportError as exc:
        if exc.name != "hermes_state":
            raise
        raise core.TokenError(501, _VOICE_UNSUPPORTED)
    can_append = hasattr(db, "append_messages_batch") or hasattr(db, "append_message")
    if (appends and not can_append) or not all(hasattr(db, name) for name in needs):
        db.close()
        raise core.TokenError(501, _VOICE_UNSUPPORTED)
    return db


def _voice_tags(db) -> Dict[str, Dict[str, Any]]:
    try:
        tags = json.loads(db.get_meta(VOICE_TAGS_KEY) or "{}")
    except ValueError:
        logger.warning("Conduit voice tags were unreadable; starting over")
        return {}
    return {k: v for k, v in tags.items() if isinstance(v, dict)} if isinstance(tags, dict) else {}


def _set_voice_tag(db, session_id: str, tag: Dict[str, Any]) -> None:
    # The session isn't required to exist yet: Conduit may tag a chat it just
    # created before Hermes has persisted it. Dangling tags go at the cap.
    tags = _voice_tags(db)
    tags.pop(session_id, None)
    tags[session_id] = tag  # re-inserted last, so it's the newest
    if len(tags) > VOICE_MAX_TAGS:
        # Drop tags whose sessions were deleted, then the oldest if still over;
        # the tag being written always stays.
        # Checks only the oldest few, so a request's work stays bounded.
        oldest = [sid for sid in tags if sid != session_id][:VOICE_PRUNE_BATCH]
        gone = [sid for sid in oldest if not db.get_session(sid)]
        for sid in gone:
            del tags[sid]
            _drop_voice_meta(db, sid)  # a row deleted elsewhere leaves no meta behind
        while len(tags) > VOICE_MAX_TAGS:
            tags.pop(next(iter(tags)))
    db.set_meta(VOICE_TAGS_KEY, json.dumps(tags, separators=(",", ":")))


def _voice_turns(raw: Any) -> list:
    if not isinstance(raw, list):
        raise core.TokenError(400, "turns must be a list")
    if len(raw) > VOICE_MAX_TURNS:
        raise core.TokenError(413, f"At most {VOICE_MAX_TURNS} turns per request")
    turns = []
    for item in raw:
        if not isinstance(item, dict):
            raise core.TokenError(400, "Each turn must be an object")
        role = item.get("role")
        text = item.get("text")
        index = item.get("index")
        if role not in ("user", "assistant") or not isinstance(index, int) or isinstance(index, bool) \
                or not 0 <= index <= VOICE_MAX_INDEX:
            raise core.TokenError(400, "Each turn needs a role (user or assistant) and an index from 0 to "
                                  f"{VOICE_MAX_INDEX}")
        if text is not None and not isinstance(text, str):
            raise core.TokenError(400, "A turn's text must be a string")
        # A turn is final once sent: an empty one could only be a turn that
        # isn't done yet, and its index must never change content later.
        text = (text or "").strip()
        if not text:
            raise core.TokenError(400, "Each turn needs text; send a turn only once it's final")
        at = item.get("at")
        turn = {
            "index": index,
            "role": role,
            "content": text[:VOICE_MAX_TURN_CHARS],
            "timestamp": at if isinstance(at, (int, float)) and not isinstance(at, bool)
            and math.isfinite(at) and 0 < at < VOICE_MAX_TIMESTAMP else None,
        }
        # Cards the live model showed (show_on_screen): kept with the turn so
        # the call's transcript draws them again. Only valid ones.
        if role == "assistant" and item.get("cards") is not None:
            schema = _card_schema()
            cards = schema.normalize_cards(item.get("cards")) if schema else []
            if cards:
                turn["cards"] = cards
        turns.append(turn)
    turns.sort(key=lambda turn: turn["index"])
    return turns


_card_schema_module: Any = None
_card_schema_lock = threading.Lock()
_CARD_SCHEMA_MISSING = object()


def _card_schema() -> Any:
    """card_schema.py in the plugin's folder, loaded once. None in an install
    that lost it or its schema: calls are then saved without their cards."""
    global _card_schema_module
    with _card_schema_lock:
        if _card_schema_module is None:
            path = os.path.join(core._plugin_root(), "card_schema.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_card_schema", path)
            try:
                if spec is None or spec.loader is None or not os.path.exists(path):
                    raise ImportError("card_schema.py is missing")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception:  # noqa: BLE001 — a broken install draws no cards
                module = _CARD_SCHEMA_MISSING
            _card_schema_module = module
        return None if _card_schema_module is _CARD_SCHEMA_MISSING else _card_schema_module


def _voice_turn_receipt(call_id: str, index: int) -> str:
    """The receipt a stored turn carries as its platform_message_id: the call
    and the turn's index, so a retried save recognizes exactly the turns an
    earlier attempt already stored (the same dedupe Hermes' gateway runs on a
    retried user turn, via SessionDB.has_platform_message_id)."""
    return f"conduit-voice:{call_id}:{index}"


def _row_message(turn: Dict[str, Any], call_id: str) -> Dict[str, Any]:
    """A turn as a row's message: a session row holds text only, so a turn's
    cards become their Markdown after its text. The receipt rides along so a
    retried save that lands after its append but before the watermark write
    drops the turns the row already holds instead of writing them twice."""
    message = {k: v for k, v in turn.items() if k not in ("index", "cards") and v is not None}
    message["platform_message_id"] = _voice_turn_receipt(call_id, turn["index"])
    schema = _card_schema() if turn.get("cards") else None
    if schema:
        markdown = schema.fallback_markdown(turn["cards"])
        message["content"] = f"{message['content']}\n\n{markdown}"[:VOICE_MAX_TURN_CHARS]
    return message


def _new_voice_session_id() -> str:
    import uuid

    made = core._hermes_store().new_session_id()
    return made or f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:12]}"


def _set_voice_title(db, session_id: str, title: str) -> None:
    # Titles are unique per profile; a clash gets the id's tail, and a second
    # failure leaves the row untitled rather than failing the save.
    for candidate in (title, f"{title} ({session_id[-6:]})"):
        try:
            db.set_session_title(session_id, candidate)
            return
        except ValueError:  # the title is taken
            continue
        except Exception:
            # A title is never worth the transcript: keep the row untitled.
            logger.warning("Couldn't title Conduit voice session %s", session_id, exc_info=True)
            return
    logger.info("Conduit voice session %s kept no title", session_id)


def _voice_text(value: Any, limit: int) -> str:
    # Only strings: an object or list must not be stored as its repr.
    return gemini_qwen_live._clip(value, limit) if isinstance(value, str) else ""


def _append_voice_messages(db, session_id: str, messages: list) -> None:
    if hasattr(db, "append_messages_batch"):
        db.append_messages_batch(session_id, messages)
    else:  # older Hermes: one row at a time
        for message in messages:
            db.append_message(session_id, message["role"], content=message["content"],
                              timestamp=message.get("timestamp"))


def _voice_calls(db, session_id: str) -> Dict[str, int]:
    """The highest turn index written per call_id for this session."""
    try:
        calls = json.loads(db.get_meta(VOICE_CALLS_KEY.format(session_id=session_id)) or "{}")
    except ValueError:
        return {}
    if not isinstance(calls, dict):
        return {}
    return {k: v for k, v in calls.items() if isinstance(v, int) and not isinstance(v, bool)}


def _record_voice_call(db, session_id: str, calls: Dict[str, int], call_id: str, last: int) -> None:
    # One small int per call, in one row per session. Past VOICE_MAX_CALLS
    # calls the oldest are dropped; a call that old is never retried.
    calls.pop(call_id, None)
    calls[call_id] = last
    while len(calls) > VOICE_MAX_CALLS:
        calls.pop(next(iter(calls)))
    db.set_meta(VOICE_CALLS_KEY.format(session_id=session_id), json.dumps(calls, separators=(",", ":")))


def _created_voice_rows(db) -> Dict[str, str]:
    try:
        created = json.loads(db.get_meta(VOICE_CREATED_KEY) or "{}")
    except ValueError:
        return {}
    return {k: v for k, v in created.items() if isinstance(v, str)} if isinstance(created, dict) else {}


def _forget_created_voice_row(db, session_id: str) -> None:
    created = _created_voice_rows(db)
    kept = {call: sid for call, sid in created.items() if sid != session_id}
    if len(kept) != len(created):
        db.set_meta(VOICE_CREATED_KEY, json.dumps(kept, separators=(",", ":")))


def _remember_created_voice_row(db, call_id: str, session_id: str) -> None:
    # Which row each call created, so a create whose response was lost and is
    # retried lands in that row instead of a second one. Only recent calls
    # can be retried, so the map keeps the last VOICE_MAX_CALLS.
    created = _created_voice_rows(db)
    created.pop(call_id, None)
    created[call_id] = session_id
    while len(created) > VOICE_MAX_CALLS:
        created.pop(next(iter(created)))
    db.set_meta(VOICE_CREATED_KEY, json.dumps(created, separators=(",", ":")))


def _is_voice_row(db, session_id: str, row: Any) -> bool:
    """Appends go only to a row this plugin saved, never to an ordinary chat."""
    if isinstance(row, dict) and row.get("end_reason") == VOICE_END_REASON:
        return True
    return _voice_tags(db).get(session_id, {}).get("kind") == "call"


def _drop_voice_meta(db, session_id: str) -> None:
    """Clears a gone row's call record, summary and create record (Hermes has no meta delete)."""
    for key in (VOICE_CALLS_KEY, VOICE_SUMMARY_KEY):
        key = key.format(session_id=session_id)
        if db.get_meta(key):
            db.set_meta(key, "")
    _drop_row_recaps(db, session_id)
    _forget_created_voice_row(db, session_id)


def _discard_new_voice_session(db, session_id: str) -> None:
    """Best effort: don't leave an empty or half-written row behind a failed create."""
    try:
        if hasattr(db, "delete_session"):
            db.delete_session(session_id)
        _drop_voice_meta(db, session_id)
        tags = _voice_tags(db)
        if tags.pop(session_id, None) is not None:
            db.set_meta(VOICE_TAGS_KEY, json.dumps(tags, separators=(",", ":")))
    except Exception:
        logger.warning("Couldn't discard the failed Conduit voice session %s", session_id, exc_info=True)


def save_voice_turns(body: Dict[str, Any],
                     on_end: Optional[Callable[..., None]] = None) -> Dict[str, Any]:
    """Create a voice-call session or append to one; turns already written for the call are skipped.

    ``on_end(session_id, engine, messages, chat_call=False)`` runs once new turns are stored:
    Conduit saves a call only after it has ended, so those turns end it. It runs
    with the store closed but the save lock held, so a session's ends keep the
    order its turns were stored in; it must be quick and must not raise (the
    turns are already stored). A retry that finds its turns already stored by
    receipt (an earlier attempt died before its watermark, so before its end)
    still ends the call, with those turns.

    ``skipped`` counts every turn this save didn't append: replays below the
    watermark and turns the row already held by receipt.
    """
    call_id = _voice_id(body.get("call_id"), "call_id")
    engine = str(body.get("engine") or "").strip()
    if engine not in VOICE_ENGINES:
        raise core.TokenError(400, "engine is missing or invalid")
    turns = _voice_turns(body.get("turns"))
    title = _voice_text(body.get("title"), VOICE_MAX_TITLE_CHARS)
    requested = body.get("session_id")
    session_id = _voice_id(requested, "session_id") if requested else None
    # A call that already has a row keeps appending to it; chat_id only
    # decides where a call without one goes. A chat call has no title (one is
    # only set when a row is created).
    if body.get("chat_id") is not None and not session_id:
        return _save_chat_call_turns(_voice_id(body.get("chat_id"), "chat_id"), call_id, engine, turns, on_end,
                                     placed=_placed_call(body.get("ring_id")),
                                     side_chat=_side_chat_id(body.get("side_chat_id")))
    # A resumed call appends to its row; these name the home chat and the side
    # chat its new requests ran in, so the home hears them (issue 3916). A bad
    # id never fails the save: the turns are the call's, and the recap is extra.
    recap_chat = None
    if session_id and body.get("chat_id") is not None:
        try:
            recap_chat = _voice_id(body.get("chat_id"), "chat_id")
        except core.TokenError:
            logger.warning("Conduit voice: a save named a home chat that isn't an id; not recapping its call")
    recap_side = _side_chat_id(body.get("side_chat_id")) if recap_chat else None
    with _voice_lock():
        db = _open_voice_db(_VOICE_SAVE, appends=True)
        try:
            created = adopted = False
            row_hand_off = None
            if session_id:
                row = db.get_session(session_id)
                if not row:
                    _drop_voice_meta(db, session_id)
                    raise core.TokenError(422, "That voice session no longer exists; start a new one")
                if not _is_voice_row(db, session_id, row):
                    raise core.TokenError(422, "That session isn't a saved voice call; start a new one")
            else:
                earlier = _created_voice_rows(db).get(call_id)
                if earlier and db.get_session(earlier):
                    session_id = earlier  # a retried create: continue that row
                    adopted = True
                elif earlier:
                    _drop_voice_meta(db, earlier)
            if not session_id:
                if not turns:
                    return {"session_id": None, "written": 0, "appended": 0, "skipped": 0, "created": False}
                if sorted({turn["index"] for turn in turns}) != list(range(len({turn["index"] for turn in turns}))):
                    raise core.TokenError(400, "Turns must continue from index 0 for this call")
                session_id = _new_voice_session_id()
                db.ensure_session(session_id, source=VOICE_SESSION_SOURCE)
                created = True
            try:
                if created:
                    _remember_created_voice_row(db, call_id, session_id)
                calls = _voice_calls(db, session_id)
                last = calls.get(call_id, -1)
                # A call's indices are contiguous from 0 and a row is
                # append-only, so every index up to `last` is already stored:
                # those are replays of a retried save and are skipped. New
                # turns must continue at last + 1; a gap is refused rather
                # than stored out of order or silently lost.
                fresh = []
                for turn in turns:  # sorted by index
                    if turn["index"] <= last:
                        continue
                    if turn["index"] != last + 1:
                        raise core.TokenError(400, f"Turns must continue from index {last + 1} for this call")
                    fresh.append(turn)
                    last = turn["index"]
                # The append and the watermark are two separate commits, so a
                # save can store its turns and die before the watermark write;
                # the outbox then retries the same turns. A turn the row
                # already holds is recognized by its receipt and dropped here
                # instead of written twice, while the watermark below still
                # advances past it. Hosts without the receipt lookup (older
                # Hermes) keep the old best-effort behavior, and so do hosts
                # whose only writer is append_message: it doesn't store the
                # receipt, so the lookup never finds one.
                to_end = fresh
                receipts_dropped = 0
                if fresh and hasattr(db, "has_platform_message_id"):
                    kept = []
                    for turn in fresh:
                        if db.has_platform_message_id(session_id, _voice_turn_receipt(call_id, turn["index"])):
                            receipts_dropped += 1
                            continue
                        kept.append(turn)
                    if receipts_dropped:
                        fresh = kept
                skipped = len(turns) - len(fresh)
                if skipped:
                    logger.debug("Conduit voice save for %s skipped %d already-written turn(s)", session_id, skipped)
                messages = [_row_message(turn, call_id) for turn in fresh]
                if messages:
                    _append_voice_messages(db, session_id, messages)
                # The watermark is written before the end runs, so turns
                # dropped by receipt were stored by an attempt that died before
                # its end: this save ends the call, with all of them.
                end_messages = [_row_message(turn, call_id) for turn in to_end]
                if fresh or receipts_dropped:
                    _record_voice_call(db, session_id, calls, call_id, last)
                if hasattr(db, "end_session") and (created or adopted or fresh or receipts_dropped):
                    # A saved call is never a live chat; the first end wins, so
                    # later flushes are no-ops. Hermes refuses appends only to rows
                    # that compression closed, so this end doesn't block them.
                    db.end_session(session_id, VOICE_END_REASON)
                if created and title and hasattr(db, "set_session_title"):
                    _set_voice_title(db, session_id, title)
                # The tag records a successful archive, so a retried create
                # finishes a first attempt that died before tagging or whose
                # archive failed, and leaves alone a row the user un-archived.
                tag = {} if created else _voice_tags(db).get(session_id, {}) if adopted else None
                if tag is not None and (tag.get("kind") != "call" or not tag.get("archived")):
                    archived = _archive_ended_voice_row(db, session_id)
                    _set_voice_tag(db, session_id, {"kind": "call", "engine": engine,
                                                    **({"archived": True} if archived else {})})
                # A save that names no home (a reconnect, or a save whose turns
                # came through the outbox first) still belongs to a call whose
                # recap record names one: keep the record in step with the row,
                # using the home and side chat it already has. The next save
                # that names a home then continues the recap instead of finding
                # a gap (notifier issue 1373).
                if not created and body.get("chat_id") is None:
                    record = _row_recap(db, call_id)
                    raw_side = body.get("side_chat_id")
                    # A save that names a side chat must name a usable one: a
                    # malformed id still stores its turns but recaps nothing,
                    # as a save that names its home does. An empty one names
                    # none, like the record's own side chat already does. Read
                    # only for a call with a recap: without one there was
                    # nothing to stop, so nothing to warn about (issue 1385).
                    supplied_side = _side_chat_id(raw_side) if record is not None else None
                    if record is not None and (raw_side in (None, "") or supplied_side):
                        recap_chat = record["chat_id"]
                        recap_side = supplied_side or _call_side_chat(record)
                if recap_chat and recap_side and not created:
                    row_hand_off = _recap_resumed_row(db, session_id, call_id, engine, turns,
                                                      recap_chat, recap_side)
            except Exception:
                if created:
                    _discard_new_voice_session(db, session_id)
                raise
            # `written` is one past the highest index the host has for this
            # call: where the next save starts.
            result = {"session_id": session_id, "written": last + 1, "appended": len(messages),
                      "skipped": skipped, "created": created}
            if row_hand_off:
                result["_hand_off"] = row_hand_off
        finally:
            db.close()
        if end_messages and on_end is not None:
            on_end(session_id, engine, end_messages)
    return result


def _archive_ended_voice_row(db, session_id: str) -> bool:
    """Keeps a standalone call out of Desktop's chat list (hermes-conduit#1124).

    Archived with Hermes' idle-sweep stamp (``auto_archived``), not as a user
    archive: the first turn anyone types into the row reopens it, and Hermes
    then un-archives it by itself, so a call continued as a chat comes back.
    Conduit still lists these rows with its calls. Only a call's first save
    (or a retry finishing it) archives its row; a resumed call leaves the
    flag as the user left it.
    Hosts without the stamp keep the row visible. Never fails the save.
    True when the row was archived."""
    archive = getattr(db, "_auto_archive_lineage", None)
    if archive is None:
        return False
    try:
        archive(session_id)
    except Exception:  # noqa: BLE001 — the turns are stored; the row just stays listed
        logger.warning("Couldn't archive Conduit voice call %s", session_id, exc_info=True)
        return False
    return True


def _chat_call(db, call_id: str) -> Optional[Dict[str, Any]]:
    try:
        stored = json.loads(db.get_meta(VOICE_CHAT_CALL_KEY.format(call_id=call_id)) or "null")
    except ValueError:
        logger.warning("Conduit voice: chat call %s is unreadable", call_id)
        return None
    if not isinstance(stored, dict) or not isinstance(stored.get("chat_id"), str) \
            or not isinstance(stored.get("turns"), list):
        return None
    return stored


def _row_recap(db, call_id: str) -> Optional[Dict[str, Any]]:
    """A resumed call's recap record, or None: the home chat its new requests
    went to the side chat for, and the turns handed so far."""
    try:
        stored = json.loads(db.get_meta(VOICE_ROW_RECAP_KEY.format(call_id=call_id)) or "null")
    except ValueError:
        logger.warning("Conduit voice: resumed call %s's recap is unreadable", call_id)
        return None
    if not isinstance(stored, dict) or not isinstance(stored.get("chat_id"), str) \
            or not isinstance(stored.get("session_id"), str) or not isinstance(stored.get("turns"), list):
        return None
    return stored


def _write_row_recap(db, call_id: str, recap: Dict[str, Any]) -> None:
    db.set_meta(VOICE_ROW_RECAP_KEY.format(call_id=call_id), json.dumps(recap, separators=(",", ":")))


def _remember_row_recap(db, session_id: str, call_id: str) -> None:
    """Notes the call's recap under its row, so a deleted row leaves none behind."""
    try:
        ids = json.loads(db.get_meta(VOICE_ROW_RECAPS_KEY.format(session_id=session_id)) or "[]")
    except ValueError:
        ids = []
    if not isinstance(ids, list):
        ids = []
    ids = [i for i in ids if isinstance(i, str)]
    ids = [i for i in ids if i != call_id] + [call_id]
    dropped = ids[:-VOICE_MAX_ROW_RECAPS] if len(ids) > VOICE_MAX_ROW_RECAPS else []
    ids = ids[len(dropped):]
    for old in dropped:
        db.set_meta(VOICE_ROW_RECAP_KEY.format(call_id=old), "")
    db.set_meta(VOICE_ROW_RECAPS_KEY.format(session_id=session_id), json.dumps(ids, separators=(",", ":")))


def _drop_row_recaps(db, session_id: str) -> None:
    """Clears a gone row's resumed-call recaps (Hermes has no meta delete)."""
    try:
        ids = json.loads(db.get_meta(VOICE_ROW_RECAPS_KEY.format(session_id=session_id)) or "[]")
    except ValueError:
        ids = []
    if isinstance(ids, list):
        for call_id in ids:
            if isinstance(call_id, str):
                db.set_meta(VOICE_ROW_RECAP_KEY.format(call_id=call_id), "")
    key = VOICE_ROW_RECAPS_KEY.format(session_id=session_id)
    if db.get_meta(key):
        db.set_meta(key, "")


def _recap_record(db, call_id: str) -> tuple:
    """The stored record a call's hand-off reads, and the key it lives under:
    a call kept with its chat, or a resumed call's row."""
    call = _chat_call(db, call_id)
    if call is not None:
        return call, VOICE_CHAT_CALL_KEY
    recap = _row_recap(db, call_id)
    if recap is not None:
        return recap, VOICE_ROW_RECAP_KEY
    return None, None


def _write_recap_record(db, key: str, call_id: str, record: Dict[str, Any]) -> None:
    db.set_meta(key.format(call_id=call_id), json.dumps(record, separators=(",", ":")))


def _chat_call_ids(db, chat_id: str) -> list:
    try:
        ids = json.loads(db.get_meta(VOICE_CHAT_CALLS_KEY.format(chat_id=chat_id)) or "[]")
    except ValueError:
        logger.warning("Conduit voice: chat %s's call list is unreadable", chat_id)
        return []
    return [i for i in ids if isinstance(i, str) and _VOICE_ID_RE.match(i)] if isinstance(ids, list) else []


def _chat_call_index_entry(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    call_id, chat_id = raw.get("call_id"), raw.get("chat_id")
    if not isinstance(call_id, str) or not isinstance(chat_id, str) \
            or not _VOICE_ID_RE.match(call_id) or not _VOICE_ID_RE.match(chat_id):
        return None
    entry: Dict[str, Any] = {"call_id": call_id, "chat_id": chat_id}
    if isinstance(raw.get("engine"), str):
        entry["engine"] = raw["engine"]
    for key in ("started_at", "ended_at"):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < VOICE_MAX_TIMESTAMP:
            entry[key] = value
    return entry


def _stored_chat_call_index(db) -> Optional[list]:
    """The list as stored; None when this host has never written it, or
    when it's unreadable (it's read from the calls again then)."""
    raw = db.get_meta(VOICE_CHAT_CALL_INDEX_KEY)
    if raw is None:
        return None
    try:
        stored = json.loads(raw or "[]")
    except ValueError:
        logger.warning("Conduit voice: the chat call list is unreadable; reading it from the calls")
        return None
    entries = [_chat_call_index_entry(e) for e in stored] if isinstance(stored, list) else []
    return [e for e in entries if e is not None]


def _write_chat_call_index(db, entries: list) -> None:
    db.set_meta(VOICE_CHAT_CALL_INDEX_KEY, json.dumps(entries[-VOICE_MAX_CHAT_CALL_INDEX:], separators=(",", ":")))


def _turn_time(turn: Any) -> Optional[float]:
    value = turn.get("timestamp") if isinstance(turn, dict) else None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _index_chat_call(db, call_id: str, chat_id: str, engine: Optional[str], turns: list) -> None:
    """Lists the call with its first and last turn's times: a new one as the
    newest, a listed one where it was, so a later save doesn't reorder it."""
    entries = _stored_chat_call_index(db)
    if entries is None:
        entries = _chat_calls_on_disk()
        if entries is None:
            return  # unread, so left unwritten: the next read lists this call with the rest
    times = [t for t in (_turn_time(turn) for turn in turns) if t is not None]
    entry = _chat_call_index_entry({"call_id": call_id, "chat_id": chat_id, "engine": engine,
                                    "started_at": times[0] if times else None,
                                    "ended_at": times[-1] if times else None})
    at = next((i for i, e in enumerate(entries) if e["call_id"] == call_id), None)
    if at is not None:
        del entries[at]
    if entry is not None:
        entries.insert(len(entries) if at is None else at, entry)
    _write_chat_call_index(db, entries)


def _unindex_chat_calls(db, gone: Callable[[Dict[str, Any]], bool]) -> None:
    entries = _stored_chat_call_index(db)
    if entries and any(gone(e) for e in entries):
        _write_chat_call_index(db, [e for e in entries if not gone(e)])


def _chat_calls_on_disk() -> Optional[list]:
    """The calls a host kept before the list existed, read once from the
    calls themselves (oldest first), without loading their turns. None when
    they couldn't be read."""
    from hermes_constants import get_hermes_home
    path = get_hermes_home() / "state.db"
    if not path.exists():
        return []
    prefix = VOICE_CHAT_CALL_KEY.format(call_id="")
    pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT substr(key, ?), json_extract(value, '$.chat_id'), json_extract(value, '$.engine'), "
                "json_extract(value, '$.turns[0].timestamp'), "
                # Not '#-1': that needs SQLite 3.31.
                "json_extract(value, '$.turns[' || (json_array_length(value, '$.turns') - 1) || '].timestamp') "
                "FROM state_meta WHERE key LIKE ? ESCAPE '\\' AND json_valid(value)",
                (len(prefix) + 1, pattern)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        logger.warning("Conduit voice: couldn't read the calls kept with chats", exc_info=True)
        return None
    entries = [_chat_call_index_entry({"call_id": r[0], "chat_id": r[1], "engine": r[2],
                                       "started_at": r[3], "ended_at": r[4]}) for r in rows]
    entries = [e for e in entries if e is not None]
    entries.sort(key=lambda e: e.get("started_at") or 0)
    return entries[-VOICE_MAX_CHAT_CALL_INDEX:]


def _chat_call_index(db) -> list:
    """Every chat's kept calls, oldest first; read from the calls once on a
    host whose saves predate the list, and kept from then on."""
    entries = _stored_chat_call_index(db)
    if entries is not None:
        return entries
    entries = _chat_calls_on_disk()
    if entries is None:
        return []  # nothing written, so the next read tries again
    if hasattr(db, "set_meta"):
        try:
            with _voice_lock():
                if _stored_chat_call_index(db) is None:
                    _write_chat_call_index(db, entries)
        except Exception:  # noqa: BLE001 — the list is still answered; the next read writes it
            logger.warning("Conduit voice: couldn't keep the chat call list", exc_info=True)
    return entries


def _chat_chains(chat_ids, strict: bool = False) -> Dict[str, list]:
    """Each chat's rows through its compressions, first to newest. A
    compression continues a chat under a new session id (Hermes'
    ``compression.in_place: false``), and a call stays filed under the row it
    was saved to, so the chat is every row of its chain (hermes-conduit issue
    4015). A chat never compressed, one the store doesn't hold and a store
    that can't be read are left out: the id stands for itself."""
    from hermes_constants import get_hermes_home
    path = get_hermes_home() / "state.db"
    wanted = [c for c in dict.fromkeys(chat_ids) if isinstance(c, str) and c]
    if not wanted or not path.exists():
        return {}
    chains: Dict[str, list] = {}
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.row_factory = sqlite3.Row
            for chat_id in wanted:
                if chat_id in chains:
                    continue
                start = session_usage._row(conn, chat_id)
                if start is None:
                    continue
                chain = [row["id"] for row in session_usage._chain(conn, start)]
                if len(chain) > 1:
                    for row_id in chain:
                        chains[row_id] = chain
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # An older Hermes' columns, or a busy store: the ids not read yet
        # stand for themselves.
        logger.debug("Conduit voice: couldn't read the chats' compressions", exc_info=True)
        # Only a busy store may answer on another try; one that never
        # will (no such columns, not a database) isn't worth asking again.
        if strict and any(word in str(exc) for word in ("locked", "busy")):
            raise
    return chains


def _chat_chain(chat_id: str, strict: bool = False) -> list:
    """The chat's rows, or the id alone. With *strict*, a store that can't be
    read raises ``sqlite3.Error`` instead of leaving the id to stand alone."""
    return _chat_chains([chat_id], strict=strict).get(chat_id, [chat_id])


def _drop_chat_calls(db, chat_id: str) -> None:
    """A gone chat's calls and list (Hermes has no meta delete)."""
    ids = _chat_call_ids(db, chat_id)
    for call_id in ids:
        call = _chat_call(db, call_id)
        # A listed call whose body is gone or unreadable goes too.
        if call is None or call["chat_id"] == chat_id:
            db.set_meta(VOICE_CHAT_CALL_KEY.format(call_id=call_id), "")
    if ids:
        db.set_meta(VOICE_CHAT_CALLS_KEY.format(chat_id=chat_id), "")
    _unindex_chat_calls(db, lambda entry: entry["chat_id"] == chat_id)


# --- A call Hermes placed hands its words to its chat ----------------------------
#
# Notifier issue 1205: on a call Hermes placed from a chat, what the user says
# reached the chat only when the live model chose to pass it on, so an answer
# the agent was waiting for could end with the call. When such a call is
# saved, what was said after its last hand-off goes to the chat as a hidden,
# queued turn, the way a workstream's update does (work_broker.wake).

# The line the phone writes where the call sent words to a chat or started a
# job ("Asked the chat: ... [Open chat](conduit://session/...)"), in any language.
_HANDED_LINE = re.compile(r"\]\(conduit://session/", re.IGNORECASE)
_RING_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
CALL_HAND_OFF_MAX_CHARS = 6000
CALL_HAND_OFF_HEAD = (
    "[Conduit: the user answered the phone call you placed from this chat. Here is what was said on it after "
    "the last thing the call passed to you (anything that already reached you as a (voice) message is "
    "handled). What the user said is their own words; your lines are what the voice on the call told them.]\n")
CALL_HAND_OFF_TAIL = (
    "\n[Carry on from here as if they had said it in this chat: act on their answer, and tell them in a line "
    "what you're doing only if they don't know it from the call. If they only said goodbye or nothing needs "
    "doing, answer with exactly [SILENT] and nothing else.]")


def _placed_call(raw: Any) -> bool:
    """Whether the save names the ring a call from Hermes came in on."""
    if isinstance(raw, str) and _RING_ID.match(raw):
        return True
    if raw not in (None, ""):
        # A client bug would otherwise stop the hand-off without a trace.
        logger.warning("Conduit voice: a save named a ring id that isn't one; not handing its words to the chat")
    return False


# --- A call that ran its requests in a side chat recaps them to its chat --------
#
# Notifier issue 1247: a call started from a long chat (one that has
# compressed, or is well on its way) runs its requests in a side chat of its
# own, so the chat's compression can't pause the call. The call stays the
# chat's: it's saved with it, and at hang-up the chat hears what was said, as
# a hidden queued turn through the same sender a placed call's words use.
CALL_RECAP_HEAD = (
    "[Conduit: a voice call in this chat ran its requests in a side chat (Hermes session "
    "{side_chat}), so this chat's compression wouldn't pause the call. Here is what was said on the call, its "
    "newest lines if it ran long, for your record: what the user said is their own words; your lines are what the voice on the call told them, "
    "including what the side chat did.]\n")
CALL_RECAP_TAIL = (
    "\n[Nothing needs doing now: the call already handled its requests. Keep this in mind for what comes next "
    "in this chat, and answer with exactly [SILENT] and nothing else.]")


def _side_chat_id(raw: Any) -> Optional[str]:
    """The side chat a save names, None when it names none."""
    if isinstance(raw, str) and _RING_ID.match(raw):
        return raw
    if raw not in (None, ""):
        # A client bug would otherwise stop the recap without a trace.
        logger.warning("Conduit voice: a save named a side chat id that isn't one; not recapping its call")
    return None


def _said_lines(messages: list, spoke: bool = False) -> list:
    """A side chat call's turns for its chat's recap: every line with words,
    once the user said anything on the call (``spoke``: an earlier recap had
    their words), or in these turns; none otherwise. None of them reached the
    chat (its requests went to the side chat), so none is cut off, and a
    reply that comes in a later save than its request is recapped too."""
    rest = [m for m in messages if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()]
    if spoke:
        return rest
    return rest if any(m["role"] == "user" and re.search(r"\w", str(m["content"])) for m in rest) else []


def _lines_to_hand(messages: list, side_chat: Optional[str], handed: int = 0) -> list:
    return _said_lines(messages, spoke=handed > 0) if side_chat else _unhanded_lines(messages)


def _unhanded_lines(messages: list) -> list:
    """The turns after the last one that passed words to a chat, when the
    user said anything in them; none otherwise."""
    rest = [m for m in messages[_past_last_hand_off(messages):] if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()]
    return rest if any(m["role"] == "user" and re.search(r"\w", str(m["content"])) for m in rest) else []


def _past_last_hand_off(messages: list) -> int:
    """How many of the turns end with the last one that passed words to a
    chat: the voice on the call handed everything up to it."""
    upto = 0
    for index, message in enumerate(messages):
        if message.get("role") == "assistant" and _HANDED_LINE.search(str(message.get("content") or "")):
            upto = index + 1
    return upto


def _handed_count(call: Optional[Dict[str, Any]]) -> int:
    """The stored count of a call's turns its chat took; 0 when it's not a
    count (an older record, or one edited by hand)."""
    handed = (call or {}).get("handed")
    return handed if isinstance(handed, int) and not isinstance(handed, bool) and handed > 0 else 0


def _call_side_chat(call: Optional[Dict[str, Any]]) -> Optional[str]:
    """The side chat a stored call ran its requests in; None for a call that
    ran them in its chat, or one Hermes placed (which hands its words)."""
    side_chat = (call or {}).get("side_chat")
    return side_chat if isinstance(side_chat, str) and _RING_ID.match(side_chat) and not (call or {}).get("placed") else None


def _live_hand_off(call: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The call's hand-off still on its way, None when there's none. Its
    sender renews it on every try, so one left by a sender that died with
    the dashboard lapses after CALL_HAND_OFF_IN_FLIGHT_S."""
    handing = (call or {}).get("handing")
    if not isinstance(handing, dict):
        return None
    upto, at, by = handing.get("upto"), handing.get("at"), handing.get("by")
    if not isinstance(upto, int) or isinstance(upto, bool) or not isinstance(at, (int, float)) \
            or isinstance(at, bool) or not isinstance(by, str) or not 0 <= time.time() - at < CALL_HAND_OFF_IN_FLIGHT_S:
        return None
    return handing


def call_hand_off_text(lines: list, side_chat: Optional[str] = None) -> str:
    """The hidden turn: the call's lines, the newest kept when they're long.
    ``side_chat``: the call ran its requests there, so the turn is a recap."""
    said = []
    for message in lines:
        who = "User" if message["role"] == "user" else "You (on the call)"
        said.append(f"{who}: {' '.join(str(message['content']).split())}")
    body, room = [], CALL_HAND_OFF_MAX_CHARS
    for line in reversed(said):
        if len(line) + 1 > room:
            if not body:
                body.append("…" + line[-(room - 1):])
            break
        body.append(line)
        room -= len(line) + 1
    if side_chat:
        return CALL_RECAP_HEAD.format(side_chat=side_chat) + "\n".join(reversed(body)) + CALL_RECAP_TAIL
    return CALL_HAND_OFF_HEAD + "\n".join(reversed(body)) + CALL_HAND_OFF_TAIL


# A hand-off the chat didn't take (its owner busy, a resume that failed) is
# tried again after these waits; one still not taken is tried again by the
# call's next save, or Conduit's retry of this one (notifier#1209).
CALL_HAND_OFF_RETRY_S = (10.0, 30.0)
# How long a hand-off counts as on its way after its sender's last try. Each
# call has one sender at a time: a save meanwhile adds its turns to the one
# on its way, so the chat hears every line once and none is skipped. Well
# past the longest wait between tries.
CALL_HAND_OFF_IN_FLIGHT_S = 120.0
_sleep = time.sleep


def _hand_off_call(chat_id: str, lines: list, side_chat: Optional[str] = None) -> bool:
    broker = core._plugin_package_module("work_broker")
    status = broker.Broker(core._calls_home()).wake(chat_id, call_hand_off_text(lines, side_chat))
    if status not in broker.WAKE_SENT:
        logger.warning("Conduit voice: chat %s refused the words of %s (%s)", chat_id,
                       "its side chat call's recap" if side_chat else "the call it placed", status)
        return False
    return True


def _write_chat_call(db: Any, call_id: str, call: Dict[str, Any]) -> None:
    db.set_meta(VOICE_CHAT_CALL_KEY.format(call_id=call_id), json.dumps(call, separators=(",", ":")))


def _next_call_hand_off(call_id: str, by: str) -> Optional[tuple]:
    """What sender ``by`` hands next: the turns up to the hand-off's end the
    chat hasn't taken, as (upto, lines, side_chat). None once nothing is
    left, which ends the hand-off, or when another sender took it over."""
    with _voice_lock():
        db = _open_voice_db(_VOICE_WRITE)
        try:
            call, key = _recap_record(db, call_id)
            handing = (call or {}).get("handing")
            if call is None or key is None or not isinstance(handing, dict) or handing.get("by") != by:
                return None
            turns = call["turns"]
            # A row-call recap may keep only its newest turns, so its first
            # turn is numbered `first`: counts are absolute, the list's are
            # not. A chat call starts at 0.
            first = call.get("first")
            first = first if isinstance(first, int) and not isinstance(first, bool) and first >= 0 else 0
            last = first + len(turns) - 1
            upto = handing.get("upto")
            upto = min(upto, last + 1) if isinstance(upto, int) and not isinstance(upto, bool) else last + 1
            handed = min(_handed_count(call), upto)
            side_chat = _call_side_chat(call)
            start, end = max(handed - first, 0), max(upto - first, 0)
            lines = _lines_to_hand(turns[start:end], side_chat, handed)
            if not lines:
                # Only what the voice passed on itself counts as heard: the
                # call's own lines wait for the user's next words. A side
                # chat call passed nothing to its chat, so all of it waits.
                rest = {k: v for k, v in call.items() if k != "handing"}
                if not side_chat:
                    rest["handed"] = handed + _past_last_hand_off(turns[start:end])
                _write_recap_record(db, key, call_id, rest)
                return None
            _write_recap_record(db, key, call_id, {**call, "handing": {**handing, "at": time.time()}})
            return upto, lines, side_chat
        finally:
            db.close()


def _mark_call_handed(call_id: str, upto: int) -> None:
    """The call's first ``upto`` turns reached its chat: later hand-offs
    carry only what comes after them."""
    with _voice_lock():
        db = _open_voice_db(_VOICE_WRITE)
        try:
            call, key = _recap_record(db, call_id)
            if call is not None and key is not None and _handed_count(call) < upto:
                _write_recap_record(db, key, call_id, {**call, "handed": upto})
        finally:
            db.close()


def _release_call_hand_off(call_id: str, by: str) -> None:
    """Sender ``by`` gave up: the call's next save hands what the chat
    didn't take."""
    with _voice_lock():
        db = _open_voice_db(_VOICE_WRITE)
        try:
            call, key = _recap_record(db, call_id)
            handing = (call or {}).get("handing")
            if call is not None and key is not None and isinstance(handing, dict) and handing.get("by") == by:
                _write_recap_record(db, key, call_id, {k: v for k, v in call.items() if k != "handing"})
        finally:
            db.close()


def _queue_call_hand_off(profile: Optional[str], hand_off: Dict[str, Any]) -> None:
    """Sends the call's words to its chat off the request, as its one sender
    until nothing is left. Never raises: the turns are stored, and a failed
    save would make Conduit send them again."""
    chat_id, call_id, by = hand_off["chat_id"], hand_off["call_id"], hand_off["by"]

    def mark(upto: int) -> bool:
        """Keeps that the chat took the call's first ``upto`` turns, tried
        again in the retry waits: a sender that gives up on the mark lets
        the next save hand them again rather than leave saves joining a
        hand-off nobody sends."""
        for wait in (0.0, *CALL_HAND_OFF_RETRY_S):
            if wait:
                _sleep(wait)
            try:
                with core._profile_scope(profile):
                    _mark_call_handed(call_id, upto)
                return True
            except Exception:  # noqa: BLE001 — the chat took them; tried again, then a later save may hand them again
                logger.warning("Conduit voice: chat %s took its call's words but the call didn't keep that",
                               chat_id, exc_info=True)
        return False

    def release() -> None:
        try:
            with core._profile_scope(profile):
                _release_call_hand_off(call_id, by)
        except Exception:  # noqa: BLE001 — it lapses after CALL_HAND_OFF_IN_FLIGHT_S anyway
            logger.warning("Conduit voice: couldn't release chat %s's hand-off", chat_id, exc_info=True)

    def run() -> None:
        waits = list(CALL_HAND_OFF_RETRY_S)
        side_chat = None
        while True:
            try:
                with core._profile_scope(profile):
                    step = _next_call_hand_off(call_id, by)
                    if step is None:
                        return
                    upto, lines, side_chat = step
                    took = _hand_off_call(chat_id, lines, side_chat) if side_chat else _hand_off_call(chat_id, lines)
            except Exception:  # noqa: BLE001 — the call is saved; the chat hears it on a later try
                logger.warning("Conduit voice: couldn't hand chat %s %s", chat_id,
                               "its side chat call's recap" if side_chat else "the words of the call it placed", exc_info=True)
                took = False
            if took:
                if not mark(upto):
                    break
                # Turns a save added meanwhile go next.
                waits = list(CALL_HAND_OFF_RETRY_S)
                continue
            if not waits:
                break
            _sleep(waits.pop(0))
        release()

    try:
        threading.Thread(target=run, name="conduit-voice-hand-off", daemon=True).start()
    except RuntimeError:
        # Nothing went: the call's next save starts a sender of its own.
        logger.warning("Conduit voice: no thread to hand chat %s its call's words", chat_id)
        release()


def _recap_resumed_row(db: Any, session_id: str, call_id: str, engine: str, turns: list,
                       chat_id: Optional[str], side_chat: Optional[str]) -> Optional[Dict[str, Any]]:
    """Recaps a resumed call's own turns to its home chat, once, naming the
    side chat its new requests ran in (hermes-conduit issue 3916).

    A resumed call appends to its row; when its home chat is long its requests
    run in a side chat instead, and its saves name both, so the home hears what
    was said and done after the resume. A save that names no home continues the
    record the call already has. None when the save names no usable home chat
    or side chat, when the home is gone, or when the record belongs to another
    row or chat. A turn that doesn't continue the record restarts it at that
    turn; the skipped turns stay in the row.
    """
    if not chat_id or not side_chat or chat_id == session_id:
        return None
    home = db.get_session(chat_id)
    if not home or _is_voice_row(db, chat_id, home):
        logger.warning("Conduit voice: resumed call %s names a chat that isn't one; "
                       "not recapping its call", call_id)
        return None
    # A scheduled job's run takes no messages: no recap is handed to it
    # (hermes-conduit issue 4376), as for a chat call's save.
    if isinstance(home, dict) and home.get("source") == "cron":
        return None
    record = _row_recap(db, call_id)
    if record is None:
        # Nothing to recap from a save with no turns, and a base seeded at 0
        # would refuse a later save that starts mid-call: let the first save
        # that carries a turn seed it.
        if not turns:
            return None
        # A save may first name the home mid-call: the record starts at the
        # first turn it is given, not at an index that will never come.
        record = {"session_id": session_id, "chat_id": chat_id, "engine": engine,
                  "first": turns[0]["index"], "turns": [], "handed": 0}
        _remember_row_recap(db, session_id, call_id)
    elif record["session_id"] != session_id or record["chat_id"] != chat_id:
        logger.warning("Conduit voice: resumed call %s's recap belongs to another row or chat; "
                       "not recapping its call", call_id)
        return None
    # The call keeps the side chat its latest save names: a resume starts one
    # of its own, and its new lines ran there.
    record["side_chat"] = side_chat
    record["engine"] = record.get("engine") or engine
    # A record left empty (a save with no turns, or one from before this rule)
    # takes its base from the first turn that arrives.
    if turns and not record["turns"]:
        record["first"] = turns[0]["index"]
    first = record.get("first")
    first = first if isinstance(first, int) and not isinstance(first, bool) and first >= 0 else 0
    stored = record["turns"]
    last = first + len(stored) - 1
    for turn in turns:  # sorted by index
        if turn["index"] <= last:
            continue
        if turn["index"] != last + 1:
            # The row already holds the turns between the record and this save
            # (a save that named no home before this rule, or one this record
            # never saw). The call goes on: restart the recap at this save,
            # leave the skipped run in the row, and say so in the log.
            logger.warning("Conduit voice: resumed call %s's turns don't continue its recap; "
                           "restarting it at turn %d (turns %d-%d stay in the row)",
                           call_id, turn["index"], last + 1, turn["index"] - 1)
            record["first"] = turn["index"]
            stored.clear()
            record["handed"] = max(_handed_count(record), turn["index"])
            last = turn["index"] - 1
            first = turn["index"]
        message = {"role": turn["role"], "content": turn["content"]}
        if turn.get("timestamp") is not None:
            message["timestamp"] = turn["timestamp"]
        stored.append(message)
        last = turn["index"]
    # One meta value rewritten on each save, so it is bounded like a chat
    # call's: the newest turns are kept and the rest are numbered past them.
    if len(stored) > VOICE_MAX_CHAT_CALL_TURNS:
        dropped = len(stored) - VOICE_MAX_CHAT_CALL_TURNS
        del stored[:dropped]
        record["first"] = first + dropped
    total = last + 1
    handed = min(_handed_count(record), total)
    live = _live_hand_off(record)
    hand_off = None
    if live:
        record["handing"] = {**live, "upto": max(live["upto"], total)}
    elif _lines_to_hand(stored[max(handed - record["first"], 0):], side_chat, handed):
        hand_off = {"chat_id": chat_id, "call_id": call_id, "by": uuid.uuid4().hex}
        record["handing"] = {"upto": total, "at": time.time(), "by": hand_off["by"]}
    else:
        record.pop("handing", None)
    record["handed"] = handed
    _write_row_recap(db, call_id, record)
    return hand_off


def _save_chat_call_turns(chat_id: str, call_id: str, engine: str, turns: list,
                          on_end: Optional[Callable[..., None]], placed: bool = False,
                          side_chat: Optional[str] = None) -> Dict[str, Any]:
    """Store an attached call's turns with its chat; same index rules as a row.

    No session is made and nothing is added to the chat's messages. The call
    keeps the chat it was first saved to. A call Hermes placed (the app sent
    the ring's id, on any of its saves) also hands its new lines to the chat:
    ``_hand_off`` in the result holds them, for the route to send. So does a
    call that ran its requests in a side chat (the app sent its id, on any of
    its saves), as a recap of the call (notifier issue 1247)."""
    with _voice_lock():
        db = _open_voice_db(_VOICE_WRITE)
        try:
            row = db.get_session(chat_id)
            if not row:
                try:
                    _drop_chat_calls(db, chat_id)
                except Exception:  # noqa: BLE001 — the 422 must win; the next save retries
                    logger.warning("Couldn't clear gone chat %s's calls", chat_id, exc_info=True)
                raise core.TokenError(422, "That chat no longer exists; save the call on its own")
            if _is_voice_row(db, chat_id, row):
                raise core.TokenError(422, "That is a saved call, not a chat; save the call on its own")
            call = _chat_call(db, call_id)
            # The row the call is filed under: the one it was first saved to,
            # which a compression since may have continued as the chat named
            # here (a resumed call; issue 4015). Its words still go to the
            # chat named.
            kept = chat_id
            if call is not None and call["chat_id"] != chat_id:
                try:
                    chain = _chat_chain(chat_id, strict=True)
                except sqlite3.Error:
                    # Busy, perhaps with the compression itself: Conduit keeps
                    # the turns and saves again, where a 400 would drop them.
                    raise core.TokenError(409, "The chat's history is busy; save the call again shortly")
                if call["chat_id"] not in chain:
                    raise core.TokenError(400, "That call belongs to another chat")
                kept = call["chat_id"]
            stored = call["turns"] if call else []
            placed = placed or bool((call or {}).get("placed"))
            # A placed call hands its words; it never ran in a side chat. A
            # resumed call starts a new side chat: the save names it, and the
            # recap names that one (hermes-conduit issue 3916).
            side_chat = None if placed else (side_chat or _call_side_chat(call))
            # A scheduled job's run takes no messages (Hermes refuses them,
            # cron_session_read_only): nothing is handed to it, the call's
            # words or a recap (hermes-conduit issue 4376).
            if isinstance(row, dict) and row.get("source") == "cron":
                placed, side_chat = False, None
            recaps = placed or bool(side_chat)
            # How many of its turns already reached the chat (notifier#1209).
            handed = min(_handed_count(call), len(stored))
            # A call that ran its requests in the chat itself was heard there:
            # a resume that first names a side chat recaps only its new turns,
            # not the history the chat already has (hermes-conduit#3916).
            if call is not None and side_chat and _call_side_chat(call) is None:
                handed = len(stored)
            # The call keeps the engine it was first saved with, as a row does.
            engine = (call or {}).get("engine") or engine
            last = len(stored) - 1
            fresh = []
            for turn in turns:  # sorted by index
                if turn["index"] <= last:
                    continue
                if turn["index"] != last + 1:
                    raise core.TokenError(400, f"Turns must continue from index {last + 1} for this call")
                fresh.append(turn)
                last = turn["index"]
            messages = [{k: v for k, v in turn.items() if k != "index" and v is not None} for turn in fresh]
            # What the chat hasn't heard: the turns after those it took, so a
            # save or hand-off that failed is made good by the next save or
            # Conduit's retry. A hand-off on its way takes this save's turns
            # too, so the call has one sender and the chat hears each line
            # once. With nothing to hand yet, only what the voice passed on
            # itself counts as heard: the call's own lines and a user turn
            # without words wait for the user's next words.
            total = len(stored) + len(messages)
            live = _live_hand_off(call) if recaps else None
            hand_off = None
            if live:
                handing = {**live, "upto": max(live["upto"], total)}
            elif recaps and _lines_to_hand((stored + messages)[handed:], side_chat, handed):
                hand_off = {"chat_id": chat_id, "call_id": call_id, "by": uuid.uuid4().hex}
                handing = {"upto": total, "at": time.time(), "by": hand_off["by"]}
            else:
                handing = None
                if placed:
                    handed += _past_last_hand_off((stored + messages)[handed:])
            if len(stored) + len(messages) > VOICE_MAX_CHAT_CALL_TURNS:
                raise core.TokenError(413, f"A call kept with a chat holds at most {VOICE_MAX_CHAT_CALL_TURNS} turns")
            if messages or call is not None:
                # The chat's list first, and on every save of a stored call: a
                # failure between the two writes never hides the call from it.
                ids = _chat_call_ids(db, kept)
                if call_id not in ids:
                    ids.append(call_id)
                    evicted = ids[:-VOICE_MAX_CHAT_CALLS] if len(ids) > VOICE_MAX_CHAT_CALLS else []
                    ids = ids[len(evicted):]
                    db.set_meta(VOICE_CHAT_CALLS_KEY.format(chat_id=kept), json.dumps(ids, separators=(",", ":")))
                    # Only once the list no longer names them.
                    for old in evicted:
                        db.set_meta(VOICE_CHAT_CALL_KEY.format(call_id=old), "")
                    if evicted:
                        _unindex_chat_calls(db, lambda entry: entry["call_id"] in evicted)
            if messages or (call is not None and hand_off) or (side_chat and call is not None and not call.get("side_chat")):
                db.set_meta(VOICE_CHAT_CALL_KEY.format(call_id=call_id), json.dumps(
                    {"chat_id": kept, "engine": engine, "turns": stored + messages,
                     **({"placed": True, "handed": handed} if placed else {}),
                     **({"side_chat": side_chat, "handed": handed} if side_chat else {}),
                     **({"handing": handing} if recaps and handing else {})},
                    separators=(",", ":")))
            if messages:
                _index_chat_call(db, call_id, kept, engine, stored + messages)
            elif call is not None:
                # A retry after a failed list write: the turns are stored, so
                # the call is listed now.
                listed = _stored_chat_call_index(db)
                if listed is None or all(e["call_id"] != call_id for e in listed):
                    _index_chat_call(db, call_id, kept, engine, stored)
            result = {"session_id": None, "chat_id": chat_id, "written": last + 1, "appended": len(messages),
                      "skipped": len(turns) - len(fresh), "created": False}
            if hand_off:
                result["_hand_off"] = hand_off
        finally:
            db.close()
        if messages and on_end is not None:
            # Keep the chat's stored turns unchanged. Only the call's memory
            # handoff needs the same receipts a standalone row already has.
            end_messages = [
                {**message, "platform_message_id": _voice_turn_receipt(call_id, turn["index"])}
                for message, turn in zip(messages, fresh)
            ]
            on_end(chat_id, engine, end_messages, chat_call=True)
    return result


def voice_chat_calls(chat_id: Any, only: Any = None) -> Dict[str, Any]:
    """An attached chat's saved calls, oldest first; none once the chat is gone
    (its calls are cleared on the next save to it). Turns come only with
    *only*, one call, so a response holds at most one call's turns."""
    chat_id = _voice_id(chat_id, "chat_id")
    only = _voice_id(only, "call_id") if only is not None else None
    db = _open_voice_db(("get_meta", "get_session"))
    try:
        calls = []
        # A compressed chat's calls are filed under the rows it was before,
        # oldest first (issue 4015).
        rows = _chat_chain(chat_id) if db.get_session(chat_id) else []
        for row_id in rows:
            for call_id in _chat_call_ids(db, row_id) if row_id == chat_id or db.get_session(row_id) else []:
                if only is not None and call_id != only:
                    continue
                call = _chat_call(db, call_id)
                if call is None or call["chat_id"] != row_id:
                    continue
                entry = {"call_id": call_id, "engine": call.get("engine")}
                if only is not None:
                    entry["turns"] = [_chat_call_turn(t) for t in call["turns"] if isinstance(t, dict)]
                calls.append(entry)
    finally:
        db.close()
    return {"chat_id": chat_id, "calls": calls}


def _chat_call_turn(turn: Dict[str, Any]) -> Dict[str, Any]:
    entry = {"role": turn.get("role"), "text": turn.get("content"), "at": turn.get("timestamp")}
    schema = _card_schema() if turn.get("cards") else None
    if schema:
        # Checked again: the stored list is only as good as the file.
        cards = schema.normalize_cards(turn["cards"])
        if cards:
            entry["cards"] = cards
    return entry


def set_voice_tag(body: Dict[str, Any]) -> Dict[str, Any]:
    session_id = _voice_id(body.get("session_id"), "session_id")
    kind = body.get("kind")
    if kind not in VOICE_TAG_KINDS - {"call"}:
        raise core.TokenError(400, "kind must be classic or job")
    tag: Dict[str, Any] = {"kind": kind}
    if body.get("parent_id"):
        tag["parent_id"] = _voice_id(body.get("parent_id"), "parent_id")
    parent_title = _voice_text(body.get("parent_title"), VOICE_MAX_TITLE_CHARS)
    if parent_title:
        tag["parent_title"] = parent_title
    with _voice_lock():
        db = _open_voice_db(_VOICE_WRITE)
        try:
            if _voice_tags(db).get(session_id, {}).get("kind") == "call":
                raise core.TokenError(422, "That session is a saved voice call; its tag can't change")
            _set_voice_tag(db, session_id, tag)
            # A live call's jobs are tagged when the call ends, often after
            # Hermes answered them: one that's done leaves Desktop's list
            # now, as it would have at its turn's end.
            if kind == "job":
                _archive_settled_job(db, session_id)
        finally:
            db.close()
    return {"session_id": session_id, **tag}


def _archive_settled_job(db, session_id: str) -> bool:
    try:
        return chats._voice_archive().archive_settled_job(db, session_id)
    except Exception:  # noqa: BLE001 — the tag is stored; the chat just stays listed
        logger.warning("Couldn't archive Conduit voice job %s", session_id, exc_info=True)
        return False


def archive_classic_voice_chat(body: Dict[str, Any]) -> Dict[str, Any]:
    """A Classic voice chat a call started, archived when that call ends,
    like a live call's own row (hermes-conduit#1124). The chat may still be
    open in Conduit; the next turn anyone runs in it un-archives it (the
    pre_llm_call hook), as Hermes does for a reopened row."""
    session_id = _voice_id(body.get("session_id"), "session_id")
    with _voice_lock():
        db = _open_voice_db(_VOICE_WRITE)
        try:
            row = db.get_session(session_id)
            if not row:
                raise core.TokenError(422, "That chat no longer exists")
            if _voice_tags(db).get(session_id, {}).get("kind") != "classic":
                raise core.TokenError(422, "That chat isn't one a Classic voice call started")
            # A pin is an explicit keep; an archived row stays as it is.
            archived = not row.get("pinned") and not row.get("archived") \
                and _archive_ended_voice_row(db, session_id)
        finally:
            db.close()
    return {"session_id": session_id, "archived": bool(archived)}


def voice_tags() -> Dict[str, Any]:
    db = _open_voice_db()
    try:
        tags, calls = _voice_tags(db), _chat_call_index(db)
        # A chat deleted in Desktop leaves no save to clear its calls: they
        # go here, the first time a device asks.
        gone = {chat_id for chat_id in {e["chat_id"] for e in calls} if not db.get_session(chat_id)} \
            if hasattr(db, "get_session") else set()
    finally:
        db.close()
    if gone:
        _drop_gone_chats_calls(gone)
    calls = [e for e in calls if e["chat_id"] not in gone]
    # A call is listed with its chat as it is now: a compression since the
    # call gave the chat a new id, and that is the one a device opens it by
    # (issue 4015). The call stays filed under the row it was saved to.
    # ``chat_chains`` names every id each such chat has had, under its newest:
    # a device may hold the chat by an earlier one (a Bot Chat's registry row,
    # or the row a gateway's resume answers as).
    chains = _chat_chains(e["chat_id"] for e in calls)
    listed = [{**e, "chat_id": chains[e["chat_id"]][-1]} if e["chat_id"] in chains else e for e in calls]
    return {"tags": tags, "chat_calls": listed,
            "chat_chains": {chain[-1]: chain[-VOICE_MAX_CHAT_CHAIN:] for chain in chains.values()}}


def _drop_gone_chats_calls(chat_ids: set) -> None:
    try:
        with _voice_lock():
            db = _open_voice_db(_VOICE_WRITE)
            try:
                for chat_id in chat_ids:
                    if not db.get_session(chat_id):
                        _drop_chat_calls(db, chat_id)
            finally:
                db.close()
    except Exception:  # noqa: BLE001 — they're left out of the answer anyway; the next read retries
        logger.warning("Conduit voice: couldn't clear gone chats' calls", exc_info=True)


def voice_summary(session_id: Any) -> Dict[str, Any]:
    session_id = _voice_id(session_id, "session_id")
    db = _open_voice_db()
    try:
        raw = db.get_meta(VOICE_SUMMARY_KEY.format(session_id=session_id))
    finally:
        db.close()
    try:
        stored = json.loads(raw) if raw else {}
    except ValueError:
        stored = {}
    text = str(stored.get("text") or "") if isinstance(stored, dict) else ""
    covers = stored.get("covers") if isinstance(stored, dict) else None
    return {"available": bool(text), "text": text, "covers": covers if isinstance(covers, int) else 0}


def set_voice_summary(body: Dict[str, Any]) -> Dict[str, Any]:
    session_id = _voice_id(body.get("session_id"), "session_id")
    text = memory._clip_block(body.get("text"), VOICE_MAX_SUMMARY_CHARS) if isinstance(body.get("text"), str) else ""
    covers = body.get("covers")
    if not text or not isinstance(covers, int) or isinstance(covers, bool) or covers < 0:
        raise core.TokenError(400, "A summary needs text and a non-negative covers count")
    with _voice_lock():
        db = _open_voice_db(_VOICE_WRITE)
        try:
            row = db.get_session(session_id)
            if not row:
                raise core.TokenError(422, "That voice session no longer exists; start a new one")
            if not _is_voice_row(db, session_id, row):
                raise core.TokenError(422, "That session isn't a saved voice call")
            db.set_meta(VOICE_SUMMARY_KEY.format(session_id=session_id),
                        json.dumps({"text": text, "covers": covers}, separators=(",", ":")))
        finally:
            db.close()
    return {"session_id": session_id, "covers": covers}


def _voice_limit(write: bool) -> None:
    """Checked first, before a body is read or a worker is taken. One budget
    for the whole dashboard: the profile isn't resolved yet, and keying on the
    raw query value would let made-up names mint fresh windows."""
    try:
        (_voice_write_limiter if write else _voice_read_limiter).acquire("")
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})


async def _run_voice(profile: Optional[str], fn: Callable[[], Dict[str, Any]], what: str) -> Dict[str, Any]:
    no_store = {"Cache-Control": "no-store"}
    try:
        return await asyncio.wait_for(core._run_scoped(profile, fn, _voice_executor), timeout=VOICE_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("Voice %s for Conduit timed out after %ss", what, VOICE_TIMEOUT_S)
        raise HTTPException(status_code=504, detail=f"Voice {what} timed out", headers=no_store)
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=no_store)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **no_store}
        raise
    except Exception as exc:
        # Hermes' write guards: a compression in flight is transient (Conduit
        # keeps the turns and retries); a row that compression already closed
        # never takes appends again, so Conduit starts a new row instead.
        names = {cls.__name__ for cls in type(exc).__mro__}
        if "CompressionSessionClosedError" in names:
            raise HTTPException(status_code=422, detail="That session was compacted; start a new one", headers=no_store)
        if "CompressionSessionBusyError" in names:  # includes SessionCompressionInProgressError
            raise HTTPException(status_code=409, detail="The session is busy; try again shortly", headers=no_store)
        raise core._unexpected(what, exc, feature="Voice")


async def _voice_body(request: Request) -> Dict[str, Any]:
    body = await core._read_json_body(request, VOICE_MAX_BODY_BYTES)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object",
                            headers={"Cache-Control": "no-store"})
    return body


def _call_left_chat(chat_id: str) -> None:
    """A call kept with a chat was saved, so it's over: a Bot Chat's
    workstreams the call started send their updates now (bot workstreams)."""
    try:
        tool = core._plugin_package_module("work_tool")
        (tool.copy_for(core._calls_home()) or tool).call_ended(core._calls_home(), chat_id)
    except Exception:  # noqa: BLE001 — the turns are stored; the hold ends on its own
        logger.warning("Couldn't tell the bot's work a call ended; its held updates go when the hold runs "
                       "out", exc_info=True)


@router.post("/voice/sessions")
@core.follows_chats
async def post_voice_session(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _voice_limit(write=True)
    body = await _voice_body(request)

    def ended(session_id: str, engine: str, messages: list, chat_call: bool = False) -> None:
        _queue_voice_call_end(profile, session_id, engine, messages, chat_call=chat_call)

    def save() -> Dict[str, Any]:
        saved = save_voice_turns(body, on_end=ended)
        hand_off = saved.pop("_hand_off", None)
        if hand_off:
            _queue_call_hand_off(profile, hand_off)
        if saved.get("chat_id"):
            # Saved with its chat, so the call is over, a retry with nothing new included:
            # an unnamed hold ends here; a named one (the app sent `call`) ends with its call-ended.
            _call_left_chat(saved["chat_id"])
        return saved

    return {"ok": True, **(await _run_voice(profile, save, "save"))}


@router.get("/voice/chat-calls")
@core.follows_chats
async def get_voice_chat_calls(response: Response, chat_id: Optional[str] = None,
                               call_id: Optional[str] = None,
                               profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _voice_limit(write=False)
    return {"ok": True, **(await _run_voice(profile, lambda: voice_chat_calls(chat_id, call_id), "chat calls"))}


@router.get("/voice/tags")
@core.follows_chats
async def get_voice_tags(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _voice_limit(write=False)
    return {"ok": True, **(await _run_voice(profile, voice_tags, "tags"))}


@router.post("/voice/tags")
@core.follows_chats
async def post_voice_tag(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _voice_limit(write=True)
    body = await _voice_body(request)
    return {"ok": True, **(await _run_voice(profile, lambda: set_voice_tag(body), "tag"))}


@router.post("/voice/archive")
@core.follows_chats
async def post_voice_archive(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _voice_limit(write=True)
    body = await _voice_body(request)
    return {"ok": True, **(await _run_voice(profile, lambda: archive_classic_voice_chat(body), "archive"))}


@router.get("/voice/summary")
@core.follows_chats
async def get_voice_summary(response: Response, session_id: Optional[str] = None,
                            profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _voice_limit(write=False)
    return {"ok": True, **(await _run_voice(profile, lambda: voice_summary(session_id), "summary"))}


@router.post("/voice/summary")
@core.follows_chats
async def post_voice_summary(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    _voice_limit(write=True)
    body = await _voice_body(request)
    return {"ok": True, **(await _run_voice(profile, lambda: set_voice_summary(body), "summary"))}


# --- Call end ------------------------------------------------------------------
#
# A live call never runs a Hermes turn, so Hermes never learns it is over: no
# session-end hook fires and the memory provider (Honcho, Mem0, …) never sees
# the conversation (hermes-conduit#416). Conduit saves a call only once it has
# ended (hung up, dropped or timed out), so a save that stores new turns is
# that call's end. The plugin then ends the session the way Hermes ends a
# Desktop chat (tui_gateway's _finalize_session): the on_session_end hook, the
# memory provider's sync_turn per exchange and its on_session_end, then
# on_session_finalize. A retried save that stores nothing new ends nothing.
#
# It runs off the request, one call at a time, so a slow provider never holds
# up a save. Memory gets only the call's new turns: a resumed call's earlier
# turns went there when their own call ended.
# Hermes runs a "desktop" row as the desktop platform.
VOICE_END_PLATFORM = VOICE_SESSION_SOURCE
VOICE_END_HOOK_REASON = "voice_call_ended"
VOICE_ARCHIVE_PROTOCOL = "conduit.voice-archive.v1"
# Past this a wedged hook or provider is left running, so the next call still ends.
VOICE_END_TIMEOUT_S = 120.0
# The wait for queued sync_turn writes before the provider's on_session_end.
VOICE_END_FLUSH_TIMEOUT_S = 30.0
# Calls waiting behind a slow one; past this a call's end is skipped (and logged).
VOICE_END_MAX_PENDING = 20
# Ends left running past VOICE_END_TIMEOUT_S in one profile; past this that
# profile's calls end without these steps (and logged) until one finishes.
VOICE_END_MAX_ABANDONED = 3

_VOICE_END_MODULES = memory._MISSING_MEMORY_MODULES | {"hermes_cli.lifecycle", "hermes_cli.plugins", "agent.memory_manager"}

# A daemon worker, not an executor: an executor's worker is joined at exit,
# so a wedged provider could hold up a gateway restart. An end still running
# when the dashboard exits is dropped, as Hermes drops its own memory writes.
_voice_end_jobs: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
_voice_end_worker: Optional[threading.Thread] = None
_voice_end_guard = threading.Lock()
_voice_end_pending = 0
_voice_end_abandoned: Dict[str, int] = {}


def _voice_exchanges(messages: list) -> list:
    """Pair what the user said with everything said back, keeping the rows
    behind each exchange. Hermes skips a turn missing either side, so a
    greeting and an unanswered last question stay out."""
    exchanges = []
    user: list = []
    assistant: list = []

    def finish() -> None:
        if user and assistant:
            exchanges.append(("\n".join(m["content"] for m in user),
                              "\n".join(m["content"] for m in assistant), user + assistant))

    for message in messages:
        if message["role"] == "user":
            if assistant:
                finish()
                user, assistant = [], []
            user.append(message)
        else:
            assistant.append(message)
    finish()
    return exchanges


def _voice_archive_supported(provider: Any, manager: Any, messages: list) -> bool:
    """Only opt in for a complete set of saved turns and an explicit provider
    and Hermes contract. Never retry a write to discover support."""
    if inspect.getattr_static(provider, "voice_archive_protocol", None) != VOICE_ARCHIVE_PROTOCOL:
        return False
    if not messages or not all(isinstance(m.get("platform_message_id"), str)
                               and m["platform_message_id"].startswith("conduit-voice:") for m in messages):
        return False
    try:
        inspect.signature(manager.initialize_all).bind_partial(voice_archive_protocol=VOICE_ARCHIVE_PROTOCOL)
        parameter = inspect.signature(manager.sync_all).parameters.get("messages")
    except (TypeError, ValueError):
        return False
    return parameter is not None and parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def _fire_voice_hook(name: str, **kwargs: Any) -> None:
    """Fire a lifecycle hook as Hermes does: its own observers, then plugins.
    on_session_finalize goes through finalize_session, which also closes the
    session's Relay conversation. A Hermes without hermes_cli.lifecycle calls
    the plugin hooks directly."""
    try:
        from hermes_cli import lifecycle
    except ImportError as exc:
        if exc.name not in ("hermes_cli", "hermes_cli.lifecycle"):
            raise
        from hermes_cli.plugins import invoke_hook

        invoke_hook(name, **kwargs)
        return
    if name == "on_session_finalize" and hasattr(lifecycle, "finalize_session"):
        lifecycle.finalize_session(**kwargs)
    else:
        lifecycle.invoke_hook(name, **kwargs)


def _voice_session_title(session_id: str) -> Dict[str, str]:
    """The row's title and its provenance, which Hermes hands a provider too
    (Honcho can name its session after the title). Empty when unreadable."""
    try:
        db = _open_voice_db()
    except Exception:  # noqa: BLE001 — the title is optional
        return {}
    try:
        title = db.get_session_title(session_id) if hasattr(db, "get_session_title") else None
        if not title:
            return {}
        found = {"session_title": title}
        source = db.get_session_title_source(session_id) if hasattr(db, "get_session_title_source") else None
        if source:
            found["session_title_source"] = source
        return found
    except Exception:  # noqa: BLE001
        logger.debug("Couldn't read the title of Conduit voice session %s", session_id, exc_info=True)
        return {}
    finally:
        db.close()


def _commit_voice_call_memory(session_id: str, messages: list, end_session: bool = True) -> None:
    """Write a finished call to the profile's memory provider the way Hermes
    writes a chat: initialize it for the session, sync_turn each exchange, then
    on_session_end and shutdown. A provider instance of its own: the cached
    recall one is bound to the conduit-voice session. A call kept with a chat
    passes end_session=False: the chat goes on, and a remote provider keyed by
    session id would take on_session_end as the chat's own end."""
    name = memory._configured_memory_provider(memory._hermes_memory_config())
    if name is None:
        return
    from agent.memory_manager import MemoryManager

    provider = memory._hermes_load_memory_provider(name)
    if provider is None or not provider.is_available():
        logger.info("Memory provider %r is not available; a Conduit voice call isn't written to it", name)
        return
    manager = MemoryManager()
    manager.add_provider(provider)
    kwargs = {**memory._memory_provider_init_kwargs(), "platform": VOICE_END_PLATFORM, **_voice_session_title(session_id)}
    try:
        receipts = _voice_archive_supported(provider, manager, messages)
        if receipts:
            kwargs["voice_archive_protocol"] = VOICE_ARCHIVE_PROTOCOL
        manager.initialize_all(session_id=session_id, **kwargs)
        for user, assistant, rows in _voice_exchanges(messages):
            if receipts:
                # The text follows Hermes' usual sync path. Never duplicate
                # unsanitized content in the metadata handed to the manager.
                turn = [{"role": m["role"], "platform_message_id": m["platform_message_id"]} for m in rows]
                manager.sync_all(user, assistant, session_id=session_id, messages=turn)
            else:
                manager.sync_all(user, assistant, session_id=session_id)
        # sync_all writes on the manager's worker: let those land before the end.
        flush = getattr(manager, "flush_pending", None)
        if callable(flush):
            flush(timeout=VOICE_END_FLUSH_TIMEOUT_S)
        if end_session:
            fields = ("role", "content", "platform_message_id") if receipts else ("role", "content")
            manager.on_session_end([{k: m[k] for k in fields} for m in messages])
    finally:
        manager.shutdown_all()


def _end_voice_call(session_id: str, engine: str, messages: list, chat_call: bool = False) -> None:
    """End a saved call's session in Hermes (inside the profile's scope). Each
    step runs even if an earlier one failed. A call attached to a chat only
    syncs its turns into memory under the chat's session: the chat goes on, so
    neither its session nor its memory session is ended."""
    hook = {"session_id": session_id, "platform": VOICE_END_PLATFORM, "reason": VOICE_END_HOOK_REASON}
    memory = ("memory write", lambda: _commit_voice_call_memory(session_id, messages, end_session=not chat_call))
    steps = (memory,) if chat_call else (
        ("on_session_end hook", lambda: _fire_voice_hook(
            "on_session_end", completed=True, interrupted=False, model=engine, **hook)),
        memory,
        ("on_session_finalize hook", lambda: _fire_voice_hook("on_session_finalize", **hook)),
    )
    for what, step in steps:
        try:
            step()
        except ImportError as exc:
            if exc.name not in _VOICE_END_MODULES:
                logger.warning("Conduit voice call end: %s failed for %s", what, session_id, exc_info=True)
            else:
                logger.debug("Conduit voice call end: this Hermes has no %s (%s)", what, exc.name)
        except Exception:  # noqa: BLE001 — a hook or provider must never stop the rest
            logger.warning("Conduit voice call end: %s failed for %s", what, session_id, exc_info=True)


def _run_voice_call_end(profile: Optional[str], session_id: str, engine: str, messages: list,
                        chat_call: bool = False) -> None:
    """Runs the end on its own thread and waits up to VOICE_END_TIMEOUT_S, so a
    wedged provider costs one abandoned thread, not every later call's end.

    The next call's end can then overlap the abandoned one, each with its own
    provider instance. Hermes' gateway does the same (one provider per agent,
    abandoned on a cleanup timeout), so providers already allow it. A profile
    keeps at most VOICE_END_MAX_ABANDONED of them, so a provider that never
    returns can't pile up threads, and other profiles' calls still end."""
    key = profile or ""
    with _voice_end_guard:
        if _voice_end_abandoned.get(key, 0) >= VOICE_END_MAX_ABANDONED:
            logger.warning("Conduit voice session %s ends without hooks: earlier call ends in this profile "
                           "are still stuck", session_id)
            return
    done = threading.Event()
    abandoned = False

    def run() -> None:
        try:
            with core._profile_scope(profile):
                _end_voice_call(session_id, engine, messages, chat_call=chat_call)
        except Exception:  # noqa: BLE001 — the scope itself failed; nothing ran
            logger.warning("Conduit voice call end failed for %s", session_id, exc_info=True)
        finally:
            with _voice_end_guard:
                done.set()
                if abandoned:
                    _voice_end_abandoned[key] -= 1
                    if not _voice_end_abandoned[key]:
                        del _voice_end_abandoned[key]

    try:
        threading.Thread(target=run, name="conduit-voice-end-call", daemon=True).start()
    except RuntimeError:  # no thread to spare
        logger.warning("Conduit voice session %s ends without hooks: no thread to run them", session_id)
        return
    if not done.wait(VOICE_END_TIMEOUT_S):
        with _voice_end_guard:
            if not done.is_set():
                abandoned = True
                _voice_end_abandoned[key] = _voice_end_abandoned.get(key, 0) + 1
                logger.warning("Ending Conduit voice session %s took over %ss; moving on (it may still finish)",
                               session_id, VOICE_END_TIMEOUT_S)


def _voice_end_loop() -> None:
    while True:
        job = _voice_end_jobs.get()
        try:
            job()
        except Exception:  # noqa: BLE001 — one call's end never stops the next
            logger.warning("A Conduit voice call end failed", exc_info=True)


def _queue_voice_call_end(profile: Optional[str], session_id: str, engine: str, messages: list,
                          chat_call: bool = False) -> None:
    """Ends the call's session off the request. Never raises: the turns are
    already stored, and a failed save would make Conduit send them again."""
    try:
        _enqueue_voice_call_end(profile, session_id, engine, messages, chat_call)
    except Exception:  # noqa: BLE001
        logger.warning("Conduit voice session %s ends without hooks: queueing failed", session_id, exc_info=True)


def _enqueue_voice_call_end(profile: Optional[str], session_id: str, engine: str, messages: list,
                            chat_call: bool = False) -> None:
    global _voice_end_pending, _voice_end_worker

    def run() -> None:
        global _voice_end_pending
        try:
            _run_voice_call_end(profile, session_id, engine, messages, chat_call)
        finally:
            with _voice_end_guard:
                _voice_end_pending -= 1

    with _voice_end_guard:
        if _voice_end_pending >= VOICE_END_MAX_PENDING:
            logger.warning("Too many Conduit voice calls waiting to end; session %s ends without hooks", session_id)
            return
        try:
            if _voice_end_worker is None or not _voice_end_worker.is_alive():
                _voice_end_worker = threading.Thread(target=_voice_end_loop, name="conduit-voice-end", daemon=True)
                _voice_end_worker.start()
        except RuntimeError:  # no thread to spare, or the dashboard is exiting
            logger.warning("Conduit voice session %s ends without hooks: no thread to run them", session_id)
            return
        # Counted once queued, so a failed put holds no slot (the worker's
        # count down waits for this guard).
        _voice_end_jobs.put(run)
        _voice_end_pending += 1
