"""Voice messages Hermes writes out when they arrive (hermes-conduit issue
5291): Conduit uploads the recording once, as the file the chat keeps, and
hands it over here. The words come from Hermes' own speech to text and the
message goes into its chat from this side, so nothing waits on the device:
it may be locked, or in another chat, by the time the words are there.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import os
import re
import stat
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request, Response

from . import chats, core, watch_jobs, workspace

logger = logging.getLogger(__name__)
router = core.router

NO_STORE = {"Cache-Control": "no-store"}
# Room for the page a message goes with (``turn_surface``), besides its own few fields.
VOICE_MESSAGE_MAX_BODY_BYTES = 16 * 1024 + chats.TURN_SURFACE_MAX_BODY_BYTES
# What Conduit names a recording, on the phone and on the desktop, before or after Hermes' own prefix.
VOICE_FILE_NAME = re.compile(r"(?:^|[^A-Za-z0-9])voice-message-[^/\\]*\.(?:m4a|mp4|webm|ogg|wav|mp3|aac|caf)$", re.IGNORECASE)
_ID = re.compile(r"[A-Za-z0-9_-]{8,80}")
MAX_SECONDS = 6 * 3600
BUSY_MODES = ("queue", "steer", "interrupt")
# Messages being written out at once: past it Conduit keeps the recording and says why.
MAX_WRITING = 8
# How long an outcome is kept for the device to read, and how many.
KEPT_S = 6 * 3600.0
MAX_KEPT = 256
# How long a message waits for the one before it in its chat, so two keep their order.
ORDER_WAIT_S = 15 * 60.0

_limiter = core._MintLimiter(60, 60.0, message="Too many voice messages; try again shortly")
_lock = threading.Lock()
_messages: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
# The last message of each chat, for the next one to wait on.
_last: Dict[tuple, threading.Event] = {}


def _bad(detail: str) -> core.TokenError:
    return core.TokenError(400, detail)


def parse(body: Any) -> Dict[str, Any]:
    """The route's body, checked. Raises a 400 naming what's wrong."""
    if not isinstance(body, dict):
        raise _bad("body must be an object")
    message_id, session_id, path, ref = (body.get(key) for key in ("id", "session_id", "path", "ref"))
    if not isinstance(message_id, str) or not _ID.fullmatch(message_id):
        raise _bad("id must be 8 to 80 letters, digits, dashes or underscores")
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 256:
        raise _bad("session_id must be the chat's session id")
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path or len(path) > 4096 \
            or not VOICE_FILE_NAME.search(path):
        raise _bad("path must be the voice message's file on this host")
    if not isinstance(ref, str) or not ref.startswith("@file:") or len(ref) > 4200 or "\n" in ref or "\r" in ref:
        raise _bad("ref must be the file's @file: reference")
    seconds = body.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds <= MAX_SECONDS:
        raise _bad("seconds must be the recording's length")
    busy = body.get("busy", "queue")
    if busy not in BUSY_MODES:
        raise _bad(f"busy must be one of {', '.join(BUSY_MODES)}")
    surface = body.get("turn_surface")
    return {"id": message_id, "session_id": session_id.strip(), "path": path, "ref": ref,
            "seconds": float(seconds), "busy": busy, "turn_surface": surface if isinstance(surface, dict) else None}


def _report_surface(message: Dict[str, Any], runtime_id: str, text: str) -> Optional[Dict[str, Any]]:
    """Where the message was sent from, kept for the turn ``text`` starts, as
    ``POST /turn-surface`` keeps it for a message the device sends itself.
    Conduit can't report it: the words aren't there until now. Returns what
    takes the report back, None when there is none. Never raises."""
    if message["turn_surface"] is None:
        return None
    named = {"session_id": runtime_id, "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    try:
        chats.record_turn_surface({**message["turn_surface"], **named})
    except Exception as exc:  # noqa: BLE001 — the turn gets no line, the message still goes
        logger.debug("Conduit: a voice message's surface wasn't kept (%s)", type(exc).__name__)
        return None
    return named


def may_read(path: str) -> bool:
    """Whether the recording is one Conduit may read on this host: not in a
    folder of keys, and on an install whose files are kept to one folder, in
    that folder or among this profile's attachments, where Hermes puts what a
    chat is sent. Asks nothing of a profile's SSH machine: the recording is
    read here."""
    real = os.path.realpath(path)
    checks = [workspace._workspace_files().default_sensitive]
    try:
        from hermes_cli.web_routers.files import _is_sensitive_path
        checks.append(lambda name: _is_sensitive_path(Path(name)))
    except ImportError:
        pass  # an older Hermes: the plugin's own list
    if any(check(name) for check in checks for name in (path, real)):
        return False
    try:
        kept_to = workspace._managed_boundary()
        if kept_to is None:
            return True
        folders = [kept_to]
    except workspace._BoundaryUnknown:
        folders = []  # the limit can't be read: the profile's attachments alone
    folders.append(os.path.realpath(os.path.join(str(core._calls_home()), "attachments")))
    return any(real.startswith(folder.rstrip(os.sep) + os.sep) for folder in folders)


def duration_label(seconds: float) -> str:
    """"0:14", "12:03", "1:02:03", as both apps say it."""
    total = max(0, int(seconds + 0.5))
    hours, minutes, rest = total // 3600, total % 3600 // 60, total % 60
    return f"{hours}:{minutes:02}:{rest:02}" if hours else f"{minutes}:{rest:02}"


def prompt_text(seconds: float, words: str, ref: str) -> str:
    """The message as both apps word it (VoiceMessage.promptText on the
    phone, voicePromptText on the desktop), so the chat shows it as one."""
    length = duration_label(seconds)
    said = (f"[Voice message, {length}. Transcript:]\n{words}" if words else
            f"[Voice message, {length}. No transcript: listen to the attached audio file if you can.]")
    return f"{ref}\n\n{said}"


def heard(path: str) -> str:
    """What Hermes' speech to text made of the recording, with the user's
    corrections; '' when it made nothing of it, or can't. Never raises."""
    try:
        from speech.voice.mode import transcribe_recording  # what Hermes' own upload route uses

        result = transcribe_recording(path)
        words = result.get("transcript") if isinstance(result, dict) and result.get("success") else None
        words = words.strip() if isinstance(words, str) else ""
    except ImportError:
        words = core._plugin_package_module("guest_voice").words_for(path) or ""
    except Exception as exc:  # noqa: BLE001 — the recording still goes
        logger.warning("Conduit: a voice message wasn't transcribed (%s)", type(exc).__name__)
        return ""
    if not words:
        return ""
    try:
        vocabulary = core._plugin_package_module("dictation_vocabulary")
        kept = vocabulary.VocabularyStore(vocabulary.root_home()).view()
        return vocabulary.corrected(words, kept.get("corrections") or [])
    except Exception:  # noqa: BLE001 — the words as heard, then
        logger.debug("Conduit: dictation corrections unavailable for a voice message", exc_info=True)
        return words


def _stored_id(session_id: str) -> str:
    """The chat's stored id: Conduit names a chat it just made by its live one."""
    server = watch_jobs._tui_session_api()
    record = server._sessions.get(session_id) if server is not None else None
    stored = record.get("session_key") if isinstance(record, dict) else None
    return stored if isinstance(stored, str) and stored else session_id


def _send(message: Dict[str, Any], words: str) -> Dict[str, Any]:
    """The message into its chat. A reply running takes the words alone where
    the chat's During a response adds or redirects, as both apps send a voice
    message (hermes-conduit issue 5246); otherwise the recording waits its turn."""
    broker = core._plugin_package_module("work_broker")
    receipt: Dict[str, Any] = {}
    whole = prompt_text(message["seconds"], words, message["ref"])

    reported: List[Dict[str, Any]] = []

    def compose(runtime_id: str, running: bool) -> tuple:
        alone = running and words and message["busy"] != "queue"
        # Words a redirect leaves waiting start a turn of their own, so they are kept for as well.
        for text in (whole, words) if alone else (whole,):
            if (report := _report_surface(message, runtime_id, text)) is not None:
                reported.append(report)
        if alone:
            # A turn that ends first doesn't take them: the whole message starts the next.
            return words, "add" if message["busy"] == "steer" else "auto", whole
        return whole, "after", whole

    try:
        outcome, tip = broker.Broker(core._calls_home()).send(
            message["session_id"], "", compose=compose, submission_id=message["id"], receipt=receipt)
        status = str(receipt.get("status") or "").lower()
        if status == "unknown":  # the authority can't say whether it took the turn
            return {"state": "unsure", "error": "Hermes couldn't say whether it took the message", "reason": None}
        if receipt and status not in broker.WAKE_SENT:
            raise broker.BrokerError(f"Hermes didn't take the message ({status})")
    except broker.BrokerError as error:
        uncertain = bool(error.submitted and error.uncertain)
        logger.warning("Conduit: a voice message didn't go to chat %s: %s", message["session_id"], error)
        for report in reported if not uncertain else ():
            try:
                chats.discard_turn_surface(report)  # no turn of it is coming to take the report
            except Exception:  # noqa: BLE001 — it goes stale by itself
                logger.debug("Conduit: a voice message's surface wasn't taken back", exc_info=True)
        return {"state": "unsure" if uncertain else "failed", "error": str(error)[:300],
                "reason": "not_owned" if error.not_owned else "owner_busy" if error.owner_busy else None}
    # Only a turn of the message's own leaves a receipt. A redirect Hermes answers "queued" has the words waiting
    # behind the reply: it is a redirect still, as both apps read it (sendIntoRunningTurn on the desktop), and
    # sending the recording after them would say them twice.
    if outcome == "queued" and not receipt:
        outcome = "redirected"
    return {"state": "sent", "status": outcome, "text": whole if receipt else words, "stored_id": tip,
            "admission_id": str(receipt.get("admission_id") or "") or None}


def _write_out(message: Dict[str, Any], profile: Optional[str], before: Optional[threading.Event],
               done: threading.Event) -> None:
    try:
        with core._profile_scope(profile):
            words = heard(message["path"])
            if before is not None:
                before.wait(ORDER_WAIT_S)
            outcome = _send(message, words)
    except BaseException as exc:  # noqa: BLE001 — said to the device, which keeps the recording
        logger.warning("Conduit: a voice message didn't go", exc_info=True)
        outcome = {"state": "failed", "error": type(exc).__name__}
    finally:
        if before is not None:
            before.wait(ORDER_WAIT_S)  # one that failed early still keeps the next behind the one before it
        done.set()
    with _lock:
        message["outcome"] = outcome
        message["at"] = time.monotonic()
        for chat in [chat for chat, event in _last.items() if event is done]:
            del _last[chat]


def answer(message: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": message["id"], **(message["outcome"] or {"state": "writing"})}


def accept(body: Any, profile: Optional[str]) -> Dict[str, Any]:
    """Takes a voice message and answers at once; asked again with the same id,
    answers where that message stands."""
    message = parse(body)
    broker = core._plugin_package_module("work_broker")
    # Said before it is taken, so Conduit sends the message itself.
    if broker.unavailable_reason():
        raise core.TokenError(501, "This Hermes process has no session API to send a voice message from")
    if "compose" not in inspect.signature(broker.Broker.send).parameters:
        # Hermes loaded these routes after an update; the broker stays the old one until a restart.
        raise core.TokenError(501, "Restart the Hermes dashboard to finish the plugin's update")
    message["session_id"] = _stored_id(message["session_id"])  # one chat, one order, whichever id named it
    key = f"{core._limiter_key(profile)}:{message['id']}"
    done = threading.Event()
    with _lock:
        now = time.monotonic()
        for old in [old for old, kept in _messages.items() if kept["outcome"] and now - kept["at"] > KEPT_S]:
            del _messages[old]
        if key in _messages:
            return answer(_messages[key])
        try:
            if not stat.S_ISREG(os.lstat(message["path"]).st_mode):
                raise _bad("path must be the voice message's file on this host")
        except OSError:
            raise core.TokenError(404, "The voice message's file isn't on this host")
        if not may_read(message["path"]):
            raise _bad("path must be a voice message this host's files settings let Conduit read")
        if sum(1 for kept in _messages.values() if not kept["outcome"]) >= MAX_WRITING:
            raise core.TokenError(503, "Hermes is still writing out other voice messages; try again shortly")
        _limiter.acquire(core._limiter_key(profile))
        while len(_messages) >= MAX_KEPT:
            del _messages[next(old for old, kept in _messages.items() if kept["outcome"])]
        message.update(outcome=None, at=now)
        chat = (core._limiter_key(profile), message["session_id"])
        before = _last.get(chat)
        thread = threading.Thread(target=_write_out, args=(message, profile, before, done),
                                  name="conduit-voice-message", daemon=True)
        thread.start()  # one that can't start keeps nothing: Conduit still has the recording
        _messages[key], _last[chat] = message, done
        return answer(message)


def standing(message_id: str, profile: Optional[str]) -> Dict[str, Any]:
    with _lock:
        message = _messages.get(f"{core._limiter_key(profile)}:{message_id}")
        if message is None:
            raise core.TokenError(404, "No such voice message here")
        return answer(message)


async def _answered(request: Request, response: Response, profile: Optional[str], run: Any) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return {"ok": True, **(await core._run_scoped(profile, lambda: run(profile)))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("voice message", exc, feature="Voice messages")


@router.post("/voice-messages")
@core.follows_chats
async def post_voice_message(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    body = await core._read_json_body(request, VOICE_MESSAGE_MAX_BODY_BYTES)
    return await _answered(request, response, profile, lambda scoped: accept(body, scoped))


@router.get("/voice-messages/{message_id}")
@core.follows_chats
async def get_voice_message(message_id: str, request: Request, response: Response,
                            profile: Optional[str] = None) -> Dict[str, Any]:
    return await _answered(request, response, profile, lambda scoped: standing(message_id, scoped))
