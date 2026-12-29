"""Watch jobs through the relay."""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import core, voice_calls, watch_tools

logger = core.logger


# --- Watch jobs through the relay ---------------------------------------------
#
# With jobs in its grant, a Watch call's start_job, list_jobs and cancel_job
# run here instead of on the iPhone, so they work with the wrist down. The
# plugin drives Hermes' own session API in this dashboard process (the
# methods the app calls over its WebSocket) through a transport of its own:
# each job is an ordinary Hermes chat on the grant's profile, filed under
# Voice Jobs like a job the phone started. Two more calls come only from the
# Watch app, never from the model as such: job_news (settled jobs and
# approval requests, held until there is some) and answer_approval (Approve
# or Deny on the Watch, or by voice when the user turned that on, after the
# Watch's own checks). Sealed with the same key, the host can't tell who
# sent a call: the Watch app holds that line, and must never pass the model
# either call as it is. Hermes'
# own approval settings decide what needs approving; the Watch can only
# approve once or deny. (hermes-conduit designs/apple-watch-voice-direct.md,
# "Wrist-down jobs through the relay")
#
# interrupt_job puts the user's words into a job Hermes is still working on
# (a correction, "hold that", "never mind"), as the phone's live calls do
# (Conduit #451/#455): Hermes' session.redirect, which keeps the work so far
# and ends the turn with one completion. One with kind "add" only adds to the
# work, so it is steered in instead (Conduit #1076). It comes with every grant that can
# start or cancel jobs, so the Watch never needs to name it (an older plugin
# would refuse a grant that did); named, it is taken rather than refused.

WATCH_JOB_TOOLS = ("start_job", "list_jobs", "cancel_job")
# The job tools that change jobs: a grant with one also takes corrections.
WATCH_JOB_WRITE_TOOLS = ("start_job", "cancel_job")
WATCH_JOB_CALLS = ("job_news", "answer_approval")
WATCH_JOB_FOLLOW_UP = "interrupt_job"
# Tries and the wait between them while Hermes isn't working on the job
# just then, as the phone (VoiceBackgroundJobSupervisor.followUpAttempts,
# followUpRetryInterval); waits for a job still starting count up to three
# times as many.
WATCH_FOLLOW_UP_ATTEMPTS = 4
WATCH_FOLLOW_UP_RETRY_S = 1.0
# Another follow-up to the same job goes first: this one waits at most this
# long for it. A follow-up is answered within WATCH_FOLLOW_UP_DEADLINE_S in
# all, inside the relay's 25 s wait.
WATCH_FOLLOW_UP_QUEUE_S = 8.0
WATCH_FOLLOW_UP_DEADLINE_S = 22.0
# An end held for words Hermes queued settles the job if the words' turn
# shows no sign of life for this long (the phone's liveness poll does it there).
WATCH_FOLLOW_UP_HOLD_S = 30.0
# Frames from the session renew that wait, but never past this in all: a
# session that only chatters doesn't keep the job open forever.
WATCH_FOLLOW_UP_HOLD_MAX_S = 180.0
# Hermes' marker for a reply a correction cut off, never a result
# (Conduit's MessageNormalizer.isUserCorrectionInterruptionNotice).
WATCH_CORRECTION_NOTICE = "[this response was interrupted by a user correction.]"
# Events that show a turn carrying on (Conduit's StreamEventParser names).
WATCH_TURN_PROGRESS = ("message.start", "message.delta", "reasoning.delta", "message.reasoning",
                       "message.reasoning.delta", "tool.start", "tool_call", "tool.complete", "tool_result")
# Events that end a turn: with WATCH_TURN_PROGRESS, whether the bot's Bot
# Chat runs a turn of someone else's when the call sends into it.
WATCH_TURN_ENDS = ("message.complete", "error", "message.interrupted", "session.interrupted")
# A Watch call to a bot goes into that bot's Bot Chat (Eric, 2026-12-10,
# hermes-conduit issue 4309), found as Conduit finds it (HermesClient's
# findBotChatSession; notifier/session_titles.py's BOT_CHAT_TITLE).
WATCH_BOT_CHAT_TITLE = "Bot Chat"
# A request waits this long for a turn someone else runs in the Bot Chat to
# end, as the phone's call waits for a busy chat (hangUpSendLimit).
WATCH_BOT_CHAT_BUSY_WAIT_S = 600.0
# Jobs one call may start: the user's setting, capped here.
WATCH_JOBS_DEFAULT = 5
WATCH_JOBS_MAX = 20
# Running at once, as on the phone (VoiceBackgroundJobSupervisor.maximumActiveJobs).
WATCH_JOBS_RUNNING_MAX = 3
# A grant with jobs polls job_news while they run: the relay's own cap.
WATCH_JOB_GRANT_MAX_CALLS = 120
# A job_news call waits this long for news; the relay holds the Watch's
# request 25 s.
WATCH_JOB_NEWS_WAIT_S = 15.0
WATCH_JOB_RPC_TIMEOUT_S = 20.0
# A start_job is answered within this, inside the relay's 25 s wait; a
# start Hermes is still taking is answered "accepted" and goes on, its
# outcome then told as news (as the iPhone's broker answers within 8 s).
WATCH_JOB_START_ANSWER_S = 18.0
# Bytes as JSON, so a task that fits here also fits the sealed call
# (WATCH_MAX_CALL_BYTES); the Watch sends a longer one through the iPhone.
WATCH_JOB_MAX_INSTRUCTION_BYTES = 3_000
# As Conduit's VoiceBackgroundJobSupervisor: maximumResultCharacters and
# maximumTitleCharacters.
WATCH_JOB_RESULT_CHARS = 6_000
WATCH_JOB_TITLE_CHARS = 60
WATCH_JOB_MAX_OPTION_CHARS = 120
# The user's other profiles a call's jobs may run on, as the phone lists
# them ("for Fam, …"): at most this many, each a Hermes profile name.
WATCH_JOB_MAX_PROFILES = 32
_WATCH_PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# Bytes as JSON. A whole job_news answer, sealed, stays inside the relay's
# bound on an answer (WATCH_MAX_RESULT_CT_CHARS, about 17,980 bytes before
# sealing); more news than fits waits for the next call. A job's texts are
# cut so any one item fits next to every open approval.
WATCH_JOB_ANSWER_BYTES = 17_000
WATCH_JOB_RESULT_BYTES = 11_000
WATCH_JOB_COMMAND_BYTES = 6_000
WATCH_JOB_DETAIL_BYTES = 1_200
# What the Watch may answer an approval with: never "session" or "always".
WATCH_APPROVAL_CHOICES = ("once", "deny")
# Mirrors Conduit's VoiceBackgroundJobSupervisor.jobPrompt.
WATCH_JOB_PROMPT = ("[Background job started from a Conduit voice conversation. Nobody is watching this chat live, "
                    "so work on it on your own. When you are done, end your final message with a plain-language "
                    "summary that can be read aloud: what you found or did, with the key details.]\n\n{instructions}")
# The user's words for a running job, marked as the call's like the
# phone's (Conduit's threadTurnText): a job's chat that only voice used
# leaves Desktop's list once answered (voice_archive).
WATCH_JOB_FOLLOW_UP_PROMPT = "(voice) {words}"
# A later ordinary request of the call, sent into the chat its first one
# made (#1250).
WATCH_JOB_NEXT_PROMPT = ("[The next request from the same Conduit voice conversation. As before, end your final message "
                         "with a plain-language summary that can be read aloud.]\n\n{instructions}")
# Where a GPT-Live request's recent conversation starts (Conduit's
# WatchBridgeDelegation.contextMarker): the request's own words come before
# it, the lines after it, each beginning with one of the speakers.
_WATCH_CONTEXT_MARKER = re.compile(r"\n\n\[Recent voice conversation, for context only\.[^\]\n]*\]\n")
_WATCH_CONTEXT_HANDLED = "User (handled separately): "
_WATCH_CONTEXT_SPEAKERS = ("User: ", _WATCH_CONTEXT_HANDLED, "Assistant: ")
# Shorter lines stay whatever was sent: "Yes." said again answers something else.
WATCH_CONTEXT_DEDUP_MIN_CHARS = 24


def bot_chat_session(rpc: Callable[[str, Dict[str, Any]], Dict[str, Any]], profile: Optional[str]) -> str:
    """The bot's Bot Chat to resume (its compression tip), found by its title as
    Conduit finds it (an exact-title ``session.list`` with hidden chats); ''
    when it has none or the lookup fails. Never made here: only Conduit makes
    a bot's one forever chat, after checks the plugin can't make."""
    params: Dict[str, Any] = {"title": WATCH_BOT_CHAT_TITLE, "include_hidden": True, "limit": 5}
    if profile:
        params["profile"] = profile
    try:
        rows = rpc("session.list", params).get("sessions")
    except Exception as exc:  # noqa: BLE001 — the call keeps a chat of its own instead
        logger.info("Looking up a Watch call's Bot Chat failed: %s",
                    exc if isinstance(exc, WatchJobError) else type(exc).__name__)
        return ""
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        # The lineage root's title wins (BotChatLookupRow.isCanonicalTitle).
        root = row.get("root_title") if isinstance(row.get("root_title"), str) else ""
        title = root.strip() or (row.get("title") if isinstance(row.get("title"), str) else "").strip()
        if title != WATCH_BOT_CHAT_TITLE:
            continue
        for key in ("resolved_id", "session_id", "id"):
            target = row.get(key)
            if isinstance(target, str) and target.strip():
                return target.strip()
    return ""


def turn_runs(kind: str) -> Optional[bool]:
    """Whether an event shows a turn running in its chat (True), ended (False),
    or says neither (None)."""
    if kind in WATCH_TURN_PROGRESS or kind == "approval.request":
        return True
    if kind in WATCH_TURN_ENDS:
        return False
    return None


def queued_turns(info: Any) -> Optional[int]:
    """The turns waiting in a chat's line, from a session authority's snapshot
    or ``session.info`` (its ``pending`` admissions); None when it doesn't list
    them (the TUI gateway). Another device's queued turn starts the moment the
    running one ends, so a Bot Chat isn't free while one waits (issue 4309)."""
    pending = info.get("pending") if isinstance(info, dict) else None
    if not isinstance(pending, list):
        return None
    return sum(1 for row in pending if isinstance(row, dict) and row.get("status") == "queued"
               and row.get("steering") is not True)


def watch_request_without_context_sent(instructions: str, sent: Set[str]) -> Tuple[str, Set[str]]:
    """``instructions`` for the call's chat with the lines of its recent
    conversation that ``sent`` holds left out, and the block itself when none
    is left; and what this request adds to ``sent``. Mirrors Conduit's
    VoiceBackgroundJobSupervisor.requestWithoutContextSent (issue 3236): a
    line is one speaker's words, words after the block's blank line stay, and
    a request with no block comes back as it is."""
    def key(line: str) -> str:
        # A line's key ends at its words, so a line counts as sent whether or
        # not a blank line followed it then.
        line = line.strip()
        return "User: " + line[len(_WATCH_CONTEXT_HANDLED):] if line.startswith(_WATCH_CONTEXT_HANDLED) else line

    cut = _WATCH_CONTEXT_MARKER.search(instructions)
    if cut is None:
        return instructions, {"User: " + instructions.strip()}
    own, marker, rest = instructions[:cut.start()], cut.group(0), instructions[cut.end():]
    # A follow-up said while the request waited comes after a blank line. A
    # speaker's words can hold blank lines too (hermes-conduit-notifier#1075),
    # so the block runs to the first blank line no speaker's line follows.
    end = rest.find("\n\n")
    while end >= 0 and any(line.startswith(_WATCH_CONTEXT_SPEAKERS) for line in rest[end + 2:].split("\n")):
        end = rest.find("\n\n", end + 2)
    block, tail = (rest, "") if end < 0 else (rest[:end], rest[end:])
    # The block ends with a newline (WatchBridgeDelegation.request): only the
    # blank lines inside it are kept.
    block_lines = block.split("\n")
    while block_lines and not block_lines[-1]:
        block_lines.pop()
    lines: List[str] = []
    for line in block_lines:
        if not lines or line.startswith(_WATCH_CONTEXT_SPEAKERS):
            lines.append(line)
        else:
            lines[-1] += "\n" + line
    kept = [line for line in lines if len(line) < WATCH_CONTEXT_DEDUP_MIN_CHARS or key(line) not in sent]
    added = {key(line) for line in lines} | {"User: " + own.strip()}
    if not kept:
        return own + tail, added
    return own + marker + "\n".join(kept) + tail, added


# How often a request waiting for the call's chat checks it again, besides
# being woken when a job settles.
WATCH_JOB_CHAT_WAIT_S = 2.0
# How long a request still waiting when its call ended is kept for a chat
# that stays busy, as on the phone (hangUpSendLimit).
WATCH_JOB_AFTER_END_WAIT_S = 600.0
# How long the call's chat waits for a cancelled request's turn to end
# before the next request goes in.
WATCH_JOB_INTERRUPT_END_S = 5.0
# How long after that a cancelled request's end may still come, and is
# told apart from the next request's own. Past it, an end is the next one's.
WATCH_JOB_LATE_END_S = 10.0
# Job ids are unique in this process, not per grant: a renewed grant's jobs
# never share an id with the last grant's, so a cancel can't hit the wrong
# job.
_watch_job_numbers = itertools.count(1)


class WatchJobError(Exception):
    """A Hermes session call for a Watch job that failed; the message is Hermes' own."""

    def __init__(self, message: str, code: Any = None) -> None:
        super().__init__(message)
        self.code = code

    @property
    def unsupported_redirect(self) -> bool:
        """Hermes has no session.redirect (Conduit's AppState.isUnsupportedRedirect)."""
        message = str(self).lower()
        return (self.code in (4010, -32601) or "does not support active-turn redirect" in message
                or "method not found" in message or "unknown method" in message)

    @property
    def unsupported_steer(self) -> bool:
        """Hermes has no session.steer (Conduit's AppState.isUnsupportedSteer)."""
        message = str(self).lower()
        return (self.code == -32601 or "method not found" in message
                or ("unknown method" in message and "session.steer" in message))


def _hermes_session_api() -> Any:
    """Hermes' session API when it serves this process's chats, else None: the
    gateway's session authority on its own listener (core._AuthorityChats, in
    the TUI gateway's shapes), else the dashboard's TUI gateway."""
    authority = core._authority_session_api()
    return authority if authority is not None else _tui_session_api()


def _tui_session_api() -> Any:
    """The dashboard's TUI gateway module when it serves this process's chats,
    else None (a gateway's listener runs them on its authority).

    Only a module the dashboard itself loaded counts: importing it here (a
    plugin host process, an older Hermes) would make a second, private
    registry whose chats the app never sees.
    """
    if core._gateway_runner() is not None:
        return None
    server = sys.modules.get("tui_gateway.server")
    if server is None or not callable(getattr(server, "dispatch", None)):
        return None
    sessions = getattr(server, "_sessions", None)
    return server if sessions is not None and callable(getattr(sessions, "get", None)) else None


def watch_job_title(instructions: str) -> str:
    """Mirrors Conduit's VoiceBackgroundJobSupervisor.title(for:)."""
    collapsed = " ".join(instructions.split())
    if len(collapsed) <= WATCH_JOB_TITLE_CHARS:
        return collapsed
    cut = collapsed[:WATCH_JOB_TITLE_CHARS]
    space = cut.rfind(" ")
    if space > WATCH_JOB_TITLE_CHARS // 2:
        return cut[:space] + "…"
    return cut + "…"


def _clip_job_result(text: str) -> str:
    """At most WATCH_JOB_RESULT_CHARS characters and WATCH_JOB_RESULT_BYTES
    bytes as JSON, marked once when cut."""
    return _json_clip(text[:WATCH_JOB_RESULT_CHARS], WATCH_JOB_RESULT_BYTES,
                      cut=len(text) > WATCH_JOB_RESULT_CHARS)


def _rpc_id(value: Any) -> str:
    """A JSON-RPC id as a string: ids can be numbers, 0 among them."""
    return "" if value is None else str(value)


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _json_clip(text: str, limit: int, cut: bool = False) -> str:
    """``text`` cut so it takes at most ``limit`` bytes as a JSON string
    (quotes and escapes included), marked when cut here or already (``cut``)."""
    if not cut and _json_bytes(text) <= limit:
        return text
    marker = "\n[…]"
    room = limit - (_json_bytes(marker) - 2)
    if room < 2:
        # Too small for the marker: as much of the text as fits.
        marker, room = "", limit
    if _json_bytes(text) <= room:
        return text + marker
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_bytes(text[:middle]) <= room:
            low = middle
        else:
            high = middle - 1
    return text[:low] + marker


def _clean_job_options(value: Any) -> Dict[str, str]:
    """The phone's voice-job model settings for this profile, as it would send them."""
    if not isinstance(value, dict):
        return {}
    options = {key: value[key].strip() for key in ("model", "provider", "reasoning_effort")
               if isinstance(value.get(key), str) and 0 < len(value[key].strip()) <= WATCH_JOB_MAX_OPTION_CHARS}
    # A provider only goes with its model (HermesClient.createSession).
    if "model" not in options:
        options.pop("provider", None)
    return options


def _check_ticket_home(ticket_home: str, profile: Optional[str], what: str) -> None:
    """Refuses (403) a native ticket's request for a profile other than its home."""
    if not ticket_home:
        logger.warning("Watch tool %s refused: the native ticket's home is unknown", what)
        raise core.TokenError(403, "This ticket's profile isn't known here")
    name = (profile or "").strip()
    if name.lower() in ("", "current"):
        # The launch profile, the home this request runs in.
        try:
            from hermes_constants import get_hermes_home
            on_home = Path(get_hermes_home()).resolve() == Path(ticket_home).resolve()
        except Exception:  # noqa: BLE001 — an unresolvable home is on no home
            on_home = False
    else:
        on_home = core._job_profile_on_home(name, ticket_home)
    if not on_home:
        logger.warning("Watch tool %s refused: the request's profile isn't the native ticket's", what)
        raise core.TokenError(403, "This ticket can't reach another profile")


def _clean_job_profiles(value: Any, *, own: Optional[str],
                        ticket_home: Optional[str] = None) -> Tuple[str, ...]:
    """The user's other profiles a Watch call's jobs may run on, as the
    phone names them; the grant's own profile needs no naming. With a native
    ticket's ``ticket_home``, only the profiles on that very home stay."""
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > WATCH_JOB_MAX_PROFILES:
        raise core.TokenError(400, f"job_profiles must be a list of at most {WATCH_JOB_MAX_PROFILES} profile names")
    if not all(isinstance(name, str) and _WATCH_PROFILE_NAME.fullmatch(name) for name in value):
        raise core.TokenError(400, "Each job profile starts with a letter or digit, then up to 63 letters, digits, '.', '_' or '-'")
    names: List[str] = []
    seen = {core._limiter_key(own)}
    for name in value:
        # As Hermes' scope folds them: "current" is the grant's own profile.
        key = core._limiter_key(name)
        if key and key not in seen:
            seen.add(key)
            names.append(name)
    if ticket_home is None:
        return tuple(names)
    if not ticket_home:
        # A ticket whose home this Hermes didn't say: nothing may be named.
        return ()
    return tuple(name for name in names if core._job_profile_on_home(name, ticket_home))


def _keep_in_registry(profile: Optional[str], session_id: str, title: str, instructions: str) -> None:
    """The job kept in its bot's work registry (Bot workstreams M5): the
    Work panel lists it as a Watch call's, and a restart leaves it for the
    user. Best effort: the job runs as before whatever happens here."""
    try:
        home = core._profile_dir(profile) if profile else core._calls_home()
        tool = core._plugin_package_module("work_tool")
        tool = tool.copy_for(home) or tool
        tool.adopt(home, session_id, title, via="watch", goal=instructions[:2000])
    except Exception:  # noqa: BLE001
        logger.warning("Keeping a Watch job in its bot's work registry failed", exc_info=True)


def _registry_start_failed(profile: Optional[str], session_id: str, error: str) -> None:
    """A kept job whose prompt didn't go in: its registry row says it failed,
    as the model was told, rather than staying a start. Best effort."""
    if not session_id:
        return
    try:
        home = core._profile_dir(profile) if profile else core._calls_home()
        tool = core._plugin_package_module("work_tool")
        tool = tool.copy_for(home) or tool
        tool.call_start_failed(home, session_id, error)
    except Exception:  # noqa: BLE001
        logger.warning("Settling a Watch job's failed start in its bot's work registry failed", exc_info=True)


class _WatchJob:
    def __init__(self, job_id: str, title: str, profile: Optional[str] = None) -> None:
        self.job_id = job_id
        self.title = title
        # Another of the user's profiles it runs on; None: the grant's.
        self.profile = profile
        self.session_id = ""
        self.stored_session_id = ""
        self.status = "starting"
        self.result = ""
        self.error = ""
        # The pending approval: Hermes' request id, its server request's id
        # (for request.cancel), the redacted command and its description.
        self.approval: Optional[Dict[str, Any]] = None
        # Told to the Watch: the outcome, and the approval request last told
        # (None before any request has been told).
        self.outcome_told = False
        self.approval_told: Optional[str] = None
        # An answer to the pending approval is on its way to Hermes: a
        # second one would go to Hermes' next request when it has no id.
        self.approval_answering = False
        self.closed = False
        # The start's own answer: pending until the start settles or is
        # answered "accepted"; its outcome isn't news meanwhile.
        self.answer_pending = True
        self.answered_late = False
        self.start_answer: Optional[Dict[str, Any]] = None
        # While a cancel's interrupt is on its way: the end of the turn,
        # kept in case Hermes refuses the interrupt (cancel).
        self.cancelling = False
        self.held_end: Optional[Tuple[str, Dict[str, Any]]] = None
        # Its prompt went in and Hermes hasn't ended that turn yet; after a
        # cancel, the call's chat waits for that end until quiet_by (#1250).
        self.turn_open = False
        self.quiet_by = 0.0
        # A frame of its turn came while its prompt was on its way: Hermes
        # took the prompt, whatever its answer to the submit (issue 1079).
        self.turn_heard = False
        # A follow-up going into the running turn (interrupt_job): None,
        # "sending", "accepted" (possibly taken into the turn) or "queued"
        # (Hermes runs it as the next turn). Until the turn carries on, an
        # end of turn may not be the last: it is held here.
        self.follow_up: Optional[str] = None
        self.held_completion: Optional[Tuple[str, Dict[str, Any]]] = None
        self.held_at = 0.0
        self.held_since = 0.0
        # Follow-ups to one job go one at a time, in the order they came.
        self.follow_up_lock = threading.Lock()
        # An ordinary request (not background, quick or another profile's):
        # the call's first one makes the chat its later ones go to (#1250).
        self.joins_call = False

    @property
    def active(self) -> bool:
        return self.status in ("starting", "running", "needs_approval")

    def news(self) -> Dict[str, Any]:
        item: Dict[str, Any] = {"job_id": self.job_id, "title": self.title, "status": self.status,
                                "session_id": (self.stored_session_id or self.session_id)[:128],
                                **({"profile": self.profile} if self.profile else {})}
        if self.status == "finished":
            item["result"] = _clip_job_result(self.result)
        if self.error:
            item["error"] = _json_clip(self.error, WATCH_JOB_DETAIL_BYTES)
        if self.approval and self.status == "needs_approval":
            item["approval"] = {
                "request_id": self.approval["request_id"],
                "command": self.approval["command"],
                "cut": self.approval["cut"],
                "description": _json_clip(self.approval["description"], WATCH_JOB_DETAIL_BYTES),
                "fingerprint": self.approval["fingerprint"],
            }
        return item

    @property
    def approval_key(self) -> str:
        """Which approval request is pending, for telling each one once: its
        fingerprint, which holds its ids, so a request changed under the
        same id is news again too."""
        if not self.approval:
            return ""
        return self.approval["fingerprint"]


def _watch_approval_fingerprint(approval: Dict[str, Any], command: str) -> str:
    """Names the request as the Watch shows it: its command and description,
    and Hermes' ids for it. hermes-conduit-notifier#232 (N7-3). The whole
    ``command`` counts too, so two long ones cut alike still differ."""
    shown = [command, approval["command"], approval["cut"], approval["description"],
             approval["request_id"], approval["server_request_id"]]
    return hashlib.sha256(json.dumps(shown, ensure_ascii=False).encode()).hexdigest()[:24]


class _WatchJobTransport:
    """This plugin's end of its jobs' sessions: Hermes writes their responses
    and events here, as it would to the app's WebSocket. ``_closed`` is what
    Hermes' session reaper reads."""

    # A Watch job's reply is a Conduit one (reply_sources.py, #115).
    conduit_client = "conduit"
    # And came from the Watch, spoken (turn_surface.py, hermes-conduit#888).
    conduit_surface = "watch"
    conduit_input = "spoken"

    def __init__(self, jobs: "_WatchJobs") -> None:
        self._jobs = jobs
        self._closed = False

    def write(self, obj: dict) -> bool:
        if self._closed:
            return False
        try:
            self._jobs.frame(obj)
        except Exception as exc:  # noqa: BLE001 — Hermes' writer must never see our failure
            watch_tools._log_watch_failure("A Watch job event couldn't be read", exc)
        return True

    def close(self) -> None:
        self._closed = True
        core._release_authority_link(self)


class _RpcWaiter:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.response: Optional[Dict[str, Any]] = None


class _WatchJobs:
    """One grant's jobs: started, followed and ended through Hermes' session API."""

    def __init__(self, grant: "watch_tools._WatchGrant", *, max_jobs: int, options: Dict[str, str], server: Any,
                 profiles: Tuple[str, ...] = ()) -> None:
        self.grant = grant
        self.max_jobs = max_jobs
        self.options = options
        self.profiles = profiles
        self.server = server
        self.jobs: Dict[str, _WatchJob] = {}
        self.started = 0
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.transport = _WatchJobTransport(self)
        self._waiters: Dict[str, _RpcWaiter] = {}
        self._rpc_ids = 0
        self.ended = False
        # Follow-ups between their 410 check and their answer: the hold
        # reaper keeps watching while any is in flight.
        self.follow_ups_in_flight = 0
        self.reaping = False
        # The job whose chat the call's later ordinary requests run in: its
        # first ordinary one that started (#1250).
        self.call_chat: Optional[_WatchJob] = None
        # The first ordinary request while its chat is still being made: one
        # that starts meanwhile waits for that chat rather than making its own.
        self.call_chat_claim: Optional[_WatchJob] = None
        # The recent-conversation lines the call's chat got with its
        # requests: a later one leaves them out (issue 3236).
        self.call_chat_context: Set[str] = set()
        # Whether the call's chat is the bot's Bot Chat, where turns of other
        # devices run too (issue 4309), and whether each chat runs a turn now,
        # from its snapshot and its events.
        self.call_chat_shared = False
        self.chat_running: Dict[str, bool] = {}
        # And the turns waiting in its line, from its snapshot and session.info.
        self.chat_queued: Dict[str, int] = {}
        # Chats whose view the call closed with no answer (a timeout while a
        # turn streams there): Hermes may have closed it anyway, after events
        # set state again that nothing will clear, so the next resume's
        # snapshot wins over what the call kept, though not over an event
        # heard while that resume was out (`chat_heard`, by `chat_events`).
        self.chat_unclosed: Set[str] = set()
        self.chat_events = 0
        self.chat_heard: Dict[str, int] = {}
        # Positive start_job answers, keyed by (grant id, the sealed call's
        # envelope rid): a Watch retry looks one up with list_jobs {start_rid}
        # on the same grant after a lost acknowledgement. Minimal, in memory
        # and bounded by the grant's calls.
        self.start_receipts: Dict[Tuple[str, str], Dict[str, str]] = {}

    # Hermes' session API

    def rpc(self, method: str, params: Dict[str, Any], timeout: float = WATCH_JOB_RPC_TIMEOUT_S) -> Dict[str, Any]:
        with self.lock:
            self._rpc_ids += 1
            rid = f"conduit-watch-{self.grant.grant_id[:8]}-{self._rpc_ids}"
            waiter = self._waiters[rid] = _RpcWaiter()
        try:
            frame = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
            if getattr(self.server, "takes_timeout", False):
                # The gateway's own listener answers in the call: hold it to this budget.
                response = self.server.dispatch(frame, self.transport, timeout=timeout)
            else:
                response = self.server.dispatch(frame, self.transport)
            if response is None:
                # A slow method answers from Hermes' worker pool.
                if not waiter.done.wait(timeout):
                    raise WatchJobError(f"{method} timed out")
                response = waiter.response
        finally:
            with self.lock:
                self._waiters.pop(rid, None)
        if not isinstance(response, dict):
            raise WatchJobError(f"{method} gave no answer")
        error = response.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else str(error)
            code = error.get("code") if isinstance(error, dict) else None
            raise WatchJobError(str(message or f"{method} failed")[:300], code=code)
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    def frame(self, obj: Any) -> None:
        """A frame Hermes wrote to this transport."""
        if not isinstance(obj, dict):
            return
        method = obj.get("method")
        if method is None:
            # A response to one of our calls.
            with self.lock:
                waiter = self._waiters.get(obj.get("id")) if isinstance(obj.get("id"), str) else None
            if waiter is not None:
                waiter.response = obj
                waiter.done.set()
            return
        params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
        sid = params.get("session_id") if isinstance(params.get("session_id"), str) else ""
        if method == "event":
            payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
            kind = str(params.get("type") or "")
            runs = turn_runs(kind)
            if runs:
                # A turn runs: no waiting request takes the chat from here on.
                self._note_running(sid, True)
            queued = queued_turns(payload) if kind == "session.info" else None
            if sid and queued is not None:
                with self.changed:
                    self._heard(sid)
                    if self.chat_queued.get(sid, 0) != queued:
                        self.chat_queued[sid] = queued
                        self.changed.notify_all()
            if kind == "approval.request":
                # The event form: the same fields, in the payload, with no
                # server request for a request.cancel to name.
                self._approval_requested(sid, "", payload)
            else:
                self._event(kind, sid, payload)
            if runs is False:
                # Only once its end was heard: a request that takes the chat
                # now never owns the end of another device's turn.
                self._note_running(sid, False)
        elif method == "approval":
            # A server request: its fields sit beside session_id.
            self._approval_requested(sid, _rpc_id(obj.get("id")), params)

    def _note_running(self, sid: str, runs: bool) -> None:
        """Whether a turn runs in ``sid`` now, from its events: a Bot Chat's
        own turns and other devices' alike (issue 4309)."""
        if not sid:
            return
        with self.changed:
            self._heard(sid)
            if self.chat_running.get(sid) != runs:
                self.chat_running[sid] = runs
                self.changed.notify_all()

    def _heard(self, sid: str) -> None:
        """Notes when an event last told ``sid``'s state. Called with the lock
        held."""
        self.chat_events += 1
        self.chat_heard[sid] = self.chat_events

    def _bot_chat_taken(self, sid: str) -> bool:
        """Whether another device's turn runs or waits in the Bot Chat. Called
        with the lock held."""
        return bool(self.chat_running.get(sid)) or self.chat_queued.get(sid, 0) > 0

    def _job_for(self, sid: str) -> Optional[_WatchJob]:
        if not sid:
            return None
        # The call's chat carries one request at a time (#1250): its frames
        # are the running one's, never a settled earlier one's. Late frames
        # with no running owner go to the earliest, whose handlers drop them.
        owners = [job for job in self.jobs.values() if sid in (job.session_id, job.stored_session_id)]
        return next((job for job in owners if job.active or job.cancelling),
                    next((job for job in owners if job.turn_open), owners[0] if owners else None))

    def _superseded_turn(self, job: _WatchJob, sid: str) -> Optional[_WatchJob]:
        """The call's chat (#1250): a cancelled turn on the running job's
        session whose end may still come. Once that end is overdue, the
        turn is taken as over and the frames are the running job's."""
        if not job.active:
            return None
        now = time.monotonic()
        for other in self.jobs.values():
            if (other is job or not other.turn_open or other.status != "cancelled"
                    or sid not in (other.session_id, other.stored_session_id)):
                continue
            if now < other.quiet_by + WATCH_JOB_LATE_END_S:
                return other
            other.turn_open = False
        return None

    def _event(self, kind: str, sid: str, payload: Dict[str, Any]) -> None:
        settled = False
        with self.changed:
            job = self._job_for(sid)
            if job is None:
                return
            superseded = self._superseded_turn(job, sid)
            if superseded is not None:
                # The call's chat (#1250): a session's turns run in order. An
                # end before the next request's turn shows any sign of life is
                # the cancelled turn's: however it ended while the next one
                # waits, and only as an interrupted completion once the next
                # went in after the hold, when its own end can come first (an
                # early error).
                # Anything else means that turn is over and its end isn't coming.
                if kind in ("message.complete", "error") and (
                        not job.turn_open or self._reads_as_interrupt(kind, payload)):
                    job = superseded
                else:
                    superseded.turn_open = False
            if job.status == "starting" and (kind in WATCH_TURN_PROGRESS or kind in ("message.complete", "error")):
                job.turn_heard = True
            if kind in ("message.complete", "error") and job.turn_open:
                # Its turn is over: the call's chat can take the next one.
                job.turn_open = False
                self.changed.notify_all()
            if job.held_completion is not None and kind not in ("message.complete", "error"):
                # Hermes is still at work on the session: the end it held
                # waits on, so a quiet stretch isn't read as no turn coming.
                job.held_at = time.monotonic()
            if kind == "request.cancel":
                # Answered elsewhere (the app, the phone), timed out, or the
                # turn ended. The id is compared as a string, as it was
                # stored: JSON-RPC ids can be numbers.
                server_id = job.approval["server_request_id"] if job.approval else ""
                if server_id and _rpc_id(payload.get("id")) == server_id:
                    self._approval_gone(job)
            elif kind == "approval.cancelled":
                ids = payload.get("request_ids")
                if job.approval and (not isinstance(ids, list) or not ids or job.approval["request_id"] in ids):
                    self._approval_gone(job)
            elif kind in WATCH_TURN_PROGRESS:
                # Hermes carries on with the follow-up it took: the end it
                # held was the step it was finishing.
                if job.active and job.follow_up == "accepted":
                    job.follow_up, job.held_completion = None, None
                return
            elif kind in ("message.complete", "error") and (job.active or job.cancelling):
                if not job.active:
                    # Cancelled meanwhile: this end reads as the cancel,
                    # unless Hermes refuses the interrupt.
                    job.held_end = (kind, payload)
                    return
                if kind == "message.complete" and self._cut_by_correction(job, payload):
                    return
                if kind == "message.complete" and job.follow_up is not None and job.follow_up != "accepted":
                    # Maybe not the last: held until Hermes takes the words.
                    job.held_completion, job.held_at = (kind, payload), time.monotonic()
                    job.held_since = job.held_at
                    if job.follow_up == "queued":
                        job.follow_up = "accepted"
                    if self.ended:
                        # No news poll reaps it once the call is gone.
                        self._reap_holds_later()
                    return
                self._settle(job, kind, payload)
                settled = True
            else:
                return
            self.changed.notify_all()
            ended = self.ended
        if settled and ended:
            self._close_session_later(job)

    @staticmethod
    def _cut_by_correction(job: _WatchJob, payload: Dict[str, Any]) -> bool:
        """The end of a reply a follow-up cut off: never the job's result."""
        text = payload.get("text")
        if job.follow_up is None:
            # No correction went in: whatever this says is the job's own.
            return False
        if isinstance(text, str) and text.strip().lower() == WATCH_CORRECTION_NOTICE:
            return True
        return payload.get("status") == "interrupted"

    @staticmethod
    def _reads_as_interrupt(kind: str, payload: Dict[str, Any]) -> bool:
        """An end that says its turn was interrupted: Hermes ends an
        interrupted turn with a completion marked so (as _settle reads it),
        while an error is a turn failing, so it is the running one's."""
        return kind == "message.complete" and payload.get("status") == "interrupted"

    @staticmethod
    def _settle(job: _WatchJob, kind: str, payload: Dict[str, Any]) -> None:
        """The job's turn ended: ``message.complete`` or ``error``."""
        job.approval = None
        job.follow_up, job.held_completion = None, None
        if kind == "error":
            message = payload.get("message")
            job.status = "failed"
            job.error = (message if isinstance(message, str) else "").strip()[:300] or "the turn ended with an error"
            return
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            text = payload.get("rendered") if isinstance(payload.get("rendered"), str) else ""
        status = payload.get("status")
        if status == "interrupted":
            job.status = "cancelled"
        elif status == "error":
            detail = payload.get("error") if isinstance(payload.get("error"), str) else text
            job.status, job.error = "failed", (detail or "").strip()[:300] or "the turn ended with an error"
        else:
            # News clips it; one more character marks the cut.
            job.status, job.result = "finished", text.strip()[:WATCH_JOB_RESULT_CHARS + 1]

    @staticmethod
    def _approval_gone(job: _WatchJob) -> None:
        job.approval = None
        # A later request, even under the same id, is news again.
        job.approval_told = None
        if job.status == "needs_approval":
            job.status = "running"

    def _approval_requested(self, sid: str, server_request_id: str, params: Dict[str, Any]) -> None:
        def text(key: str, limit: int) -> str:
            value = params.get(key)
            return value.strip()[:limit] if isinstance(value, str) else ""

        with self.changed:
            job = self._job_for(sid)
            if job is None or not job.active:
                return
            if not job.turn_open and self._superseded_turn(job, sid) is not None:
                # The call's chat (#1250): the cancelled turn is still going
                # and the next request hasn't gone in, so the ask is the
                # cancelled one's, which its interrupt ends.
                return
            if job.held_completion is not None:
                # Still at work, as any frame for the session says.
                job.held_at = time.monotonic()
            command = params.get("command")
            command = command.strip() if isinstance(command, str) else ""
            shown_command = _json_clip(command[:2_000], WATCH_JOB_COMMAND_BYTES)
            job.approval = {
                "request_id": text("request_id", 128),
                "server_request_id": server_request_id,
                "command": shown_command,
                # No command to show is never shown whole: it can only be denied.
                "cut": not command or shown_command != command,
                "description": text("description", 500) or "Approval required",
            }
            job.approval["fingerprint"] = _watch_approval_fingerprint(job.approval, command)
            job.status = "needs_approval"
            self.changed.notify_all()

    # The Watch's calls

    def start(self, args: Dict[str, Any], grant: Optional["watch_tools._WatchGrant"] = None) -> Dict[str, Any]:
        call_grant = grant if grant is not None else self.grant
        instructions = str(args.get("instructions") or "").strip()
        # "Quick:" only routes work on the phone; it isn't part of the task.
        if instructions[:6].lower() == "quick:":
            instructions = instructions[6:].strip()
        if not instructions:
            return {"ok": False, "status": 400, "detail": "instructions is required"}
        named = str(args.get("profile") or "").strip()
        if _json_bytes(instructions) > WATCH_JOB_MAX_INSTRUCTION_BYTES:
            return {"ok": False, "status": 413, "detail": "The task is too long for a Watch job"}
        with self.lock:
            if self.ended:
                return {"ok": False, "status": 410, "detail": "This call's Watch jobs have ended"}
            profile: Optional[str] = None
            if named and core._limiter_key(named) not in ("", core._limiter_key(self.grant.profile)):
                # Only a profile the phone listed: a name is never guessed at.
                profile = next((name for name in self.profiles if core._limiter_key(name) == core._limiter_key(named)), None)
                if profile is None:
                    return {"ok": True, "status": "not_started",
                            "message": f"I don't know a profile or bot called {named[:64]}, so I didn't start the job."}
            if self.started >= self.max_jobs:
                return {"ok": True, "status": "not_started",
                        "message": f"This call has started {self.max_jobs} jobs, the most the user allows per call. "
                                   "Tell them; they can raise it in Conduit's Watch settings or start more from "
                                   "their iPhone."}
            running = sum(1 for job in self.jobs.values() if job.active)
            if running >= WATCH_JOBS_RUNNING_MAX:
                return {"ok": True, "status": "not_started",
                        "message": f"You already have {running} background jobs running. Cancel them before "
                                   "starting another."}
            self.started += 1
            job = _WatchJob(f"watch-{next(_watch_job_numbers)}", watch_job_title(instructions), profile)
            # The Watch says whether the user asked to keep it apart; a job on
            # another profile always is.
            job.joins_call = args.get("joins_call") is True and profile is None
            chat: Optional[_WatchJob] = None
            if job.joins_call:
                claim = self.call_chat_claim if self.call_chat_claim is not None and self.call_chat_claim.active else None
                chat = self.call_chat or claim
                if chat is None:
                    self.call_chat_claim = job
            self.jobs[job.job_id] = job
        done = threading.Event()

        def run() -> None:
            try:
                if chat is not None:
                    answer = self._continue_session(job, instructions, chat)
                else:
                    answer = self._start_session(job, instructions)
            except Exception as exc:  # noqa: BLE001 — _start_session catches its own
                watch_tools._log_watch_failure("Starting a Watch job failed", exc)
                answer = {"ok": True, "status": "not_started", "title": job.title,
                          "message": f"The job couldn't start: {type(exc).__name__}"}
                with self.changed:
                    if job.active:
                        job.status, job.error = "failed", type(exc).__name__
            with self.changed:
                job.answer_pending = False
                if self.call_chat_claim is job:
                    # Made the call's chat, or never will.
                    self.call_chat_claim = None
                if answer.get("status") == "not_started":
                    # Nothing ran: it doesn't spend one of the call's jobs.
                    self.started -= 1
                if not job.answered_late:
                    job.start_answer = answer
                    if answer.get("status") == "not_started":
                        job.outcome_told = True  # this answer tells it
                # Answered late: a job that didn't start is news.
                self.changed.notify_all()
            done.set()

        try:
            threading.Thread(target=run, name="conduit-watch-job-start", daemon=True).start()
        except RuntimeError as exc:
            # No thread to spare: nothing reached Hermes, so the job never was.
            logger.warning("Couldn't start a Watch job (%s)", type(exc).__name__)
            with self.changed:
                self.jobs.pop(job.job_id, None)
                self.started -= 1
                if self.call_chat_claim is job:
                    self.call_chat_claim = None
                self.changed.notify_all()
            return {"ok": True, "status": "not_started", "title": job.title,
                    "message": "The job couldn't start: the host is too busy right now."}
        done.wait(WATCH_JOB_START_ANSWER_S)
        with self.changed:
            answer = job.start_answer
            if answer is None:
                job.answered_late = True
                job.answer_pending = False
                self.changed.notify_all()
        if answer is None:
            self._remember_start(job, "accepted", call_grant.grant_id)
            return {"ok": True, "status": "accepted", "job_id": job.job_id, "title": job.title,
                    "message": "The job is starting. Its result will arrive later as a message; don't wait for it."}
        undelivered = watch_tools._watch_undelivered.get()
        if undelivered is not None and answer.get("status") == "not_started":
            # Lost on the way, the failure or cancel goes out as news instead.
            undelivered.append(lambda: self._untake([(job, "outcome_told", False)]))
        if answer.get("status") == "started":
            self._remember_start(job, "started", call_grant.grant_id)
        return answer

    def _remember_start(self, job: "_WatchJob", status: str, grant_id: Optional[str] = None) -> None:
        """Caches a positive start_job answer under the sealed call's rid for
        a later list_jobs {start_rid} lookup. In memory, on this grant's jobs,
        up to its max_calls entries; never for a failed or refused start. A
        renewal takes the jobs, not this: the lookup stays on the grant that
        carried the start, which answers until it closes."""
        rid = watch_tools._watch_call_rid.get()
        if not isinstance(rid, str) or not rid:
            return
        with self.lock:
            key = (grant_id if grant_id is not None else self.grant.grant_id, rid)
            self.start_receipts.pop(key, None)
            self.start_receipts[key] = {"status": status, "job_id": job.job_id, "title": job.title}
            limit = max(0, int(self.grant.max_calls))
            while len(self.start_receipts) > limit:
                self.start_receipts.pop(next(iter(self.start_receipts)))

    def _start_session(self, job: "_WatchJob", instructions: str) -> Dict[str, Any]:
        """Creates the job's Hermes chat and submits its task; the start's answer."""
        kept = False  # in its bot's work registry, whose row a failure then settles
        profile: Optional[str] = None
        try:
            # A job on another profile runs on that profile's own model, as
            # the phone's does: the voice-job model is this profile's.
            params: Dict[str, Any] = {"cols": 96, "source": "desktop", "title": job.title,
                                      **(self.options if job.profile is None else {})}
            profile = job.profile or self.grant.profile
            if profile:
                params["profile"] = profile
            # The call's first ordinary request runs in the bot's Bot Chat, as its
            # later ones then do; a bot with none (or a lookup that fails) gets a
            # chat of the call's own, as before, and so does a call the user
            # started on a fresh chat.
            bot_chat = (self._open_bot_chat(job, profile)
                        if job.joins_call and job.profile is None and not self.grant.fresh_chat else None)
            if bot_chat is not None:
                sid, stored = bot_chat
            else:
                created = self.rpc("session.create", params)
                sid = created.get("session_id")
                if not isinstance(sid, str) or not sid:
                    raise WatchJobError("session.create gave no session")
                landed = created.get("profile")
                if job.profile is not None and isinstance(landed, str) and core._limiter_key(landed) != core._limiter_key(job.profile):
                    # As the phone refuses it (AppState's createSession): only a
                    # profile Hermes names, as a Hermes that names none is trusted
                    # with the one asked for.
                    with self.lock:
                        job.session_id = sid
                    raise WatchJobError(f"it landed on {landed[:64]} instead of {job.profile}")
                stored = created.get("stored_session_id")
            with self.lock:
                job.session_id = sid
                job.stored_session_id = stored if isinstance(stored, str) else ""
                cancelled = job.status == "cancelled"
            if not cancelled:
                if bot_chat is None:
                    # Before its turn, so the turn's hooks find its row. The Bot
                    # Chat is the bot's own chat, never a job's row.
                    _keep_in_registry(profile, job.stored_session_id or sid, job.title, instructions)
                    kept = True
                self.rpc("prompt.submit", {"session_id": sid, "text": WATCH_JOB_PROMPT.format(instructions=instructions)})
                with self.lock:
                    job.turn_open = True
                    cancelled = job.status == "cancelled"
                if cancelled:
                    # Cancelled while its prompt went in: stop that turn.
                    try:
                        self.rpc("session.interrupt", {"session_id": sid})
                    except WatchJobError as exc:
                        logger.info("Cancelling a starting Watch job failed: %s", exc)
        except Exception as exc:  # noqa: BLE001 — the job didn't start; the model is told
            with self.changed:
                if job.active:
                    job.status = "failed"
                    job.error = str(exc)[:300] if isinstance(exc, WatchJobError) else type(exc).__name__
                self.changed.notify_all()
            if not isinstance(exc, WatchJobError):
                watch_tools._log_watch_failure("Starting a Watch job failed", exc)
            if kept:
                _registry_start_failed(profile, job.stored_session_id or job.session_id,
                                       job.error or type(exc).__name__)
            self._close_session(job)
            if job.status == "cancelled":
                return {"ok": True, "status": "not_started", "title": job.title,
                        "message": f"{job.title} was cancelled before it started."}
            return {"ok": True, "status": "not_started", "title": job.title,
                    "message": f"The job couldn't start: {job.error}"}
        if cancelled:
            # cancel_job got there while it started, and said so.
            if kept:
                _registry_start_failed(profile, job.stored_session_id or job.session_id, "cancelled before it started")
            self._close_session(job)
            return {"ok": True, "status": "not_started", "title": job.title,
                    "message": f"{job.title} was cancelled before it started."}
        with self.changed:
            if job.status == "starting":
                job.status = "running"
            # A cancel between the prompt and here interrupted the turn
            # itself and told the Watch.
            cancelled = job.status == "cancelled"
            if not cancelled and job.joins_call and job.profile is None and self.call_chat is None:
                self.call_chat = job
                self.call_chat_shared = bot_chat is not None
                self.call_chat_context = watch_request_without_context_sent(instructions, set())[1]
            if self.call_chat_claim is job:
                self.call_chat_claim = None
            self.changed.notify_all()
        if cancelled:
            self._close_session(job)
            return {"ok": True, "status": "not_started", "title": job.title,
                    "message": f"{job.title} was cancelled before it started."}
        with self.lock:
            # The chat the call took is the call's, not a job, as on the phone.
            call_chat = self.call_chat is job
        if not call_chat:
            self._tag(job)
        where = f" on {job.profile}" if job.profile else ""
        return {"ok": True, "status": "started", "job_id": job.job_id, "title": job.title,
                "session_id": job.stored_session_id or sid,
                **({"profile": job.profile} if job.profile else {}),
                "message": f"The job is running{where}. Its result will arrive later as a message; "
                           "don't wait for it."}

    def _open_bot_chat(self, job: _WatchJob, profile: Optional[str]) -> Optional[Tuple[str, str]]:
        """Resumes the bot's Bot Chat for the call (issue 4309) and waits out a
        turn someone else runs there, so its end is never read as this job's:
        (session id, stored id), or None when the bot has none or it can't be
        resumed, and the call makes a chat of its own."""
        found = bot_chat_session(self.rpc, profile)
        if not found:
            return None
        with self.changed:
            asked = self.chat_events
        try:
            resumed = self.rpc("session.resume", {"session_id": found, "omit_messages": True,
                                                  **({"profile": profile} if profile else {})})
        except WatchJobError as exc:
            logger.info("Resuming a Watch call's Bot Chat failed: %s", exc)
            return None
        sid = resumed.get("session_id")
        if not isinstance(sid, str) or not sid:
            return None
        stored = resumed.get("stored_session_id")
        stored = stored if isinstance(stored, str) and stored else found
        deadline = time.monotonic() + WATCH_BOT_CHAT_BUSY_WAIT_S
        runs, queued = resumed.get("running") is True, queued_turns(resumed) or 0
        with self.changed:
            if sid in self.chat_unclosed:
                # What the call kept may outlive a view Hermes closed after all;
                # an event heard while the resume was out may be newer.
                self.chat_unclosed.discard(sid)
                if self.chat_heard.get(sid, 0) <= asked:
                    self.chat_running.pop(sid, None)
                    self.chat_queued.pop(sid, None)
            # Otherwise its events since the resume know better than the snapshot.
            self.chat_running.setdefault(sid, runs)
            self.chat_queued.setdefault(sid, queued)
            while self._bot_chat_taken(sid) and job.status == "starting":
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.changed.wait(min(left, WATCH_JOB_CHAT_WAIT_S))
            busy = self._bot_chat_taken(sid) and job.status == "starting"
        if busy:
            self._close_resumed(sid)
            raise WatchJobError("the bot's chat stayed busy with another turn")
        return sid, stored

    def _close_resumed(self, sid: str) -> None:
        try:
            self.rpc("session.close", {"session_id": sid})
        except Exception as exc:  # noqa: BLE001 — Hermes' reaper closes it once our transport closes
            watch_tools._log_watch_failure("Closing a Watch call's Bot Chat failed", exc)
            with self.changed:
                self.chat_unclosed.add(sid)
        self._forget_chat_state(sid)

    def _forget_chat_state(self, sid: str) -> None:
        """Drops what the call knew of a chat whose view it closed, so a later
        resume reads it afresh. Only once the close is answered: an event sent
        before it is read first and never sets it again."""
        with self.changed:
            self.chat_running.pop(sid, None)
            self.chat_queued.pop(sid, None)

    def _chat_waits(self, chat: _WatchJob, job: _WatchJob) -> bool:
        """Whether a request waits on in the call's chat: for the chat to be
        made, or for the request running there. Called with the lock held."""
        if self.call_chat is not chat:
            return chat.active and self.call_chat_claim is chat
        return self._chat_busy(chat, job)

    def _chat_busy(self, chat: _WatchJob, job: _WatchJob) -> bool:
        """Whether another request still runs in the call's chat. Called with
        the lock held."""
        if self.call_chat_shared and chat is self.call_chat and self._bot_chat_taken(chat.session_id):
            # The Bot Chat runs (or has waiting) a turn of another device's: its
            # end isn't this request's.
            return True
        now = time.monotonic()
        return any(other is not job and other.session_id == chat.session_id
                   and (other.active or other.cancelling or (other.turn_open and now < other.quiet_by))
                   for other in self.jobs.values())

    def _continue_session(self, job: "_WatchJob", instructions: str, chat: "_WatchJob") -> Dict[str, Any]:
        """Sends the task as the next turn of the call's chat (#1250), once
        nothing else runs there, as the phone sends a call's requests to its
        chat; the start's answer. A request still waiting when the call ends
        is sent once the chat is free, as the phone's is (hermes-conduit
        issue 3185): only a chat that was never made, or one still busy
        WATCH_JOB_AFTER_END_WAIT_S later, drops it."""
        with self.changed:
            own = False
            ended_at: Optional[float] = None
            while True:
                while job.status == "starting" and self._chat_waits(chat, job):
                    if self.ended:
                        ended_at = time.monotonic() if ended_at is None else ended_at
                        # A chat another request is still making counts as on
                        # its way: _chat_waits lets go of one that never comes.
                        if time.monotonic() - ended_at > WATCH_JOB_AFTER_END_WAIT_S:
                            break
                    self.changed.wait(WATCH_JOB_CHAT_WAIT_S)
                cancelled = job.status == "cancelled"
                ended = self.ended and not cancelled and (self.call_chat is not chat or self._chat_busy(chat, job))
                if ended or cancelled or self.call_chat is chat:
                    break
                # The chat waited for never got made: wait for the one made
                # since, or for another request making one, or make it.
                claim = self.call_chat_claim if self.call_chat_claim is not None and self.call_chat_claim.active else None
                if self.call_chat is not None or (claim is not None and claim is not job):
                    chat = self.call_chat or claim
                    continue
                self.call_chat_claim, own = job, True
                break
            if not ended and not cancelled and not own:
                job.session_id, job.stored_session_id = chat.session_id, chat.stored_session_id
        if own:
            return self._start_session(job, instructions)
        if cancelled:
            return {"ok": True, "status": "not_started", "title": job.title,
                    "message": f"{job.title} was cancelled before it started."}
        if ended:
            with self.changed:
                if job.active:
                    job.status, job.error = "failed", "The call ended before it was taken"
                self.changed.notify_all()
            # With nothing else running in the chat, it and the transport close
            # (their own checks decide).
            with self.lock:
                idle = not chat.active
            if idle:
                self._close_session(chat)
            self._close_transport_if_idle()
            return {"ok": True, "status": "not_started", "title": job.title,
                    "message": "The call ended before this request could be taken."}
        lines: Set[str] = set()
        try:
            with self.lock:
                cancelled = job.status == "cancelled"
            if not cancelled:
                with self.lock:
                    trimmed, lines = watch_request_without_context_sent(instructions, self.call_chat_context)
                self.rpc("prompt.submit", {"session_id": job.session_id,
                                           "text": WATCH_JOB_NEXT_PROMPT.format(instructions=trimmed)})
                with self.lock:
                    # Only once Hermes took it.
                    self.call_chat_context |= lines
                    job.turn_open = True
                    cancelled = job.status == "cancelled"
                if cancelled:
                    # Cancelled while its prompt went in: stop that turn, as
                    # _start_session does. Nothing else ran in the chat.
                    try:
                        self.rpc("session.interrupt", {"session_id": job.session_id})
                    except WatchJobError as exc:
                        logger.info("Cancelling a starting Watch job failed: %s", exc)
        except Exception as exc:  # noqa: BLE001 — the request didn't go; the model is told
            with self.changed:
                if lines and (job.turn_heard or job.status not in ("starting", "cancelled")):
                    # Its answer was lost, but Hermes took it (its turn moved, or ended): its
                    # context lines went with it, so later requests leave them out, as the
                    # phone's do (issue 1079).
                    self.call_chat_context |= lines
                if job.active:
                    job.status = "failed"
                    job.error = str(exc)[:300] if isinstance(exc, WatchJobError) else type(exc).__name__
                self.changed.notify_all()
            if not isinstance(exc, WatchJobError):
                watch_tools._log_watch_failure("Continuing a Watch call's chat failed", exc)
            # The chat stays open while the call runs: it is the call's, and
            # its earlier jobs'.
            if self.ended:
                self._close_session(job)
            return {"ok": True, "status": "not_started", "title": job.title,
                    "message": f"The request couldn't be taken: {job.error}"}
        with self.changed:
            if job.status == "starting":
                job.status = "running"
            cancelled = job.status == "cancelled"
            self.changed.notify_all()
        if cancelled:
            return {"ok": True, "status": "not_started", "title": job.title,
                    "message": f"{job.title} was cancelled before it started."}
        return {"ok": True, "status": "started", "job_id": job.job_id, "title": job.title,
                "session_id": job.stored_session_id or job.session_id,
                # Not "Hermes is working on this": the voice repeats it, and on a call the
                # voice and Hermes are one assistant (notifier#1248).
                "message": "Sent to the call's chat, to run after the earlier requests there. "
                           "Its result will arrive later as a message; don't wait for it."}

    def start_receipt(self, grant_id: str, rid: Any) -> Dict[str, Any]:
        """The positive answer a sealed start_job call gave under ``rid`` on
        the grant ``grant_id``, for a Watch retry after a lost
        acknowledgement; otherwise unknown. Read only: it changes no jobs and
        starts nothing."""
        with self.lock:
            stored = self.start_receipts.get((grant_id, rid)) if isinstance(rid, str) else None
            receipt = dict(stored) if stored is not None else None
        if receipt is None:
            return {"ok": True, "status": "unknown"}
        return {"ok": True, "start_rid": rid, "status": receipt["status"],
                "job_id": receipt["job_id"], "title": receipt["title"]}

    def list(self) -> Dict[str, Any]:
        """Mirrors the phone's list_jobs answer (GeminiLiveToolBridge.listResult)."""
        with self.lock:
            visible = [job for job in self.jobs.values() if job.active or not job.outcome_told]
            lines = {
                "starting": "{} is still running.", "running": "{} is still running.",
                "needs_approval": "{} is waiting for your approval.", "finished": "{} has finished.",
                "failed": "{} failed.", "cancelled": "{} was cancelled.",
            }
            result: Dict[str, Any] = {
                "ok": True,
                "summary": " ".join(lines[job.status].format(job.title) for job in visible)
                or "No background jobs are running.",
            }
            for index, job in enumerate(visible, 1):
                result[f"job_{index}"] = f"id={job.job_id}; title={job.title}; status={job.status}" + (
                    f"; profile={job.profile}" if job.profile else "")
        return result

    def cancel(self, args: Dict[str, Any]) -> Dict[str, Any]:
        wanted = str(args.get("job_id") or "").strip()
        with self.changed:
            targets = [job for job in self.jobs.values() if job.active and (not wanted or job.job_id == wanted)]
            if not targets:
                return {"ok": True, "message": "There are no background jobs to cancel."}
            # Marked first, as on the phone: the interrupt's own end of turn
            # reads as this cancel, which the user hears in this answer.
            before = {job.job_id: (job.status, job.approval) for job in targets}
            for job in targets:
                job.status = "cancelled"
                job.approval = None
                job.outcome_told = True
                job.cancelling = bool(job.session_id)
            self.changed.notify_all()
        failed = []
        for job in targets:
            if not job.session_id:
                continue  # still starting: its start sees the cancel
            try:
                self.rpc("session.interrupt", {"session_id": job.session_id})
            except Exception as exc:  # noqa: BLE001 — it stays followed
                logger.info("Cancelling a Watch job failed: %s", type(exc).__name__)
                with self.changed:
                    if job.status == "cancelled":
                        job.status, job.approval = before[job.job_id]
                        job.outcome_told = False
                        if job.held_end is not None:
                            # Its turn ended meanwhile: that end stands.
                            self._settle(job, *job.held_end)
                    job.cancelling, job.held_end = False, None
                    self.changed.notify_all()
                failed.append(job)
                if self.ended and not job.active:
                    self._close_session_later(job)
            else:
                with self.changed:
                    job.cancelling, job.held_end = False, None
                    # Hermes ends the interrupted turn on its own time: the
                    # call's chat waits a little for that end.
                    job.quiet_by = time.monotonic() + WATCH_JOB_INTERRUPT_END_S
                    self.changed.notify_all()
        cancelled = [job for job in targets if job not in failed]
        undelivered = watch_tools._watch_undelivered.get()
        if undelivered is not None and cancelled:
            # Lost on the way, the cancel goes out as news instead.
            undelivered.append(lambda: self._untake([(job, "outcome_told", False) for job in cancelled]))
        if self.ended:
            for job in cancelled:
                self._close_session_later(job)
        if wanted:
            title = targets[0].title
            return {"ok": True, "message": f"Couldn't cancel {title}. It may still be running." if failed
                    else f"{title} was cancelled."}
        count = len(targets) - len(failed)
        parts = [f"Cancelled {count} background jobs."] if count else []
        parts += [f"Couldn't cancel {job.title}. It may still be running." for job in failed]
        return {"ok": True, "message": " ".join(parts)}

    def interrupt(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Puts the user's words into a job Hermes is still working on.

        The answer is the outcome, as the phone's VoiceFollowUpOutcome:
        "interrupted" (taken into the running turn), "queued" (Hermes takes
        it right after the step it is finishing), "finished" (too late),
        "unconfirmed" (possibly delivered), "failed" or "unknown_job". The
        Watch words it for its model.
        """
        wanted = str(args.get("job_id") or "").strip()
        words = str(args.get("message") or "").strip()
        # kind "add" only adds to the work: steered, not redirected (Conduit #1076).
        adds = str(args.get("kind") or "").strip().lower() == "add"
        if not wanted:
            return {"ok": False, "status": 400, "detail": "job_id is required"}
        if not words:
            return {"ok": False, "status": 400, "detail": "message is required"}
        if _json_bytes(words) > WATCH_JOB_MAX_INSTRUCTION_BYTES:
            return {"ok": False, "status": 413, "detail": "The words are too long for a Watch job"}
        deadline = time.monotonic() + WATCH_FOLLOW_UP_DEADLINE_S
        with self.lock:
            if self.ended:
                return {"ok": False, "status": 410, "detail": "This call's Watch jobs have ended"}
            job = self.jobs.get(wanted)
            if job is None:
                return {"ok": True, "outcome": "unknown_job"}
            self.follow_ups_in_flight += 1
        try:
            if not job.follow_up_lock.acquire(timeout=WATCH_FOLLOW_UP_QUEUE_S):
                return {"ok": True, "outcome": "failed", "title": job.title,
                        "error": "The user's last words for this job are still being taken in."}
            try:
                outcome = self._follow_up(job, words, deadline, adds=adds)
            finally:
                job.follow_up_lock.release()
        finally:
            with self.lock:
                self.follow_ups_in_flight -= 1
        return {"ok": True, "title": job.title, **outcome}

    def _follow_up(self, job: _WatchJob, words: str, deadline: float, adds: bool = False) -> Dict[str, Any]:
        attempts = waits = 0
        while True:
            with self.lock:
                # Ended: the call is gone, so no more words go in.
                if not job.active or self.ended:
                    return {"outcome": "finished"}
                sid = job.session_id
                # Words Hermes already runs as its next turn keep this
                # turn's end from ending the job, whatever comes now.
                was_queued = job.follow_up == "queued"
                if sid and not was_queued:
                    job.follow_up = "sending"
            if sid:
                attempts += 1
                try:
                    result = self._redirect(sid, WATCH_JOB_FOLLOW_UP_PROMPT.format(words=words),
                                            timeout=max(1.0, deadline - time.monotonic()), adds=adds)
                except WatchJobError as exc:
                    if not was_queued:
                        self._end_follow_up(job)
                    return {"outcome": "failed", "error": str(exc)[:300]}
                except Exception as exc:  # noqa: BLE001 — named; the words stay out of the log
                    watch_tools._log_watch_failure("A Watch job follow-up failed", exc)
                    if not was_queued:
                        self._end_follow_up(job)
                    return {"outcome": "failed", "error": type(exc).__name__}
                if result == "unconfirmed":
                    # Keep watching for a corrected reply even if the turn ended
                    # during the RPC. Never report "finished" and invite a resend.
                    with self.changed:
                        if job.follow_up == "sending":
                            job.follow_up = "accepted"
                    return {"outcome": "unconfirmed", "error": (
                        "The change may already have reached Hermes. Do not resend unless the user asks.")}
                if result in ("redirected", "queued"):
                    with self.changed:
                        # Settled meanwhile (an error ended the turn): the
                        # words came too late. A call that ended meanwhile
                        # still hears they went in: they were sent during it.
                        if not job.active:
                            return {"outcome": "finished"}
                        if job.follow_up == "sending":
                            # A queued turn's end held meanwhile was the step
                            # Hermes was finishing; the words' own turn ends the job.
                            job.follow_up = ("accepted" if result == "redirected" or job.held_completion is not None
                                             else "queued")
                    return {"outcome": "interrupted" if result == "redirected" else "queued"}
                if not was_queued:
                    self._end_follow_up(job)
            # Not running: the turn just ended (its end settles the job), or
            # Hermes hasn't started it yet. Asked again shortly while open.
            with self.lock:
                if not job.active or self.ended:
                    return {"outcome": "finished"}
            waits += 1
            if (attempts >= WATCH_FOLLOW_UP_ATTEMPTS or waits >= WATCH_FOLLOW_UP_ATTEMPTS * 3
                    or time.monotonic() + WATCH_FOLLOW_UP_RETRY_S >= deadline):
                return {"outcome": "failed", "error": f"\"{job.title}\" wasn't being worked on just then."}
            time.sleep(WATCH_FOLLOW_UP_RETRY_S)

    def _redirect(self, sid: str, words: str, timeout: float = WATCH_JOB_RPC_TIMEOUT_S, adds: bool = False) -> str:
        """Try an addition as a steer first. Only a definite refusal or a
        missing method allows another attempt with the same words."""
        def control(method: str) -> str:
            reply = self.rpc(method, {"session_id": sid, "text": words}, timeout=timeout)
            status = str(reply.get("status") or "").lower()
            if status == "rejected":
                # Authority busy controls can reject *after* delivery. Only
                # delivered:false rules that out, or a refusal by Hermes' own
                # loop (issue 2112). The TUI and gateway_chats'
                # stale_generation translation return an unfenced refusal.
                proof = getattr(reply, "_conduit_loop_refusal", None)
                if reply.get("delivered") is not False and (
                        proof is not None or "execution_generation" in reply or "authority_epoch" in reply
                        or reply.get("delivered") is True):
                    if reply.get("delivered") is True or proof is not True:
                        return "unconfirmed"
                return "not_running"
            if method == "session.steer":
                return "redirected"
            return status if status in ("redirected", "queued") else "not_running"

        if adds:
            started = time.monotonic()
            try:
                result = control("session.steer")
            except WatchJobError as exc:
                if not exc.unsupported_steer:
                    raise
            else:
                if result != "not_running":
                    return result
            # The redirect gets what is left of the follow-up's time, not a second budget.
            timeout = max(1.0, timeout - (time.monotonic() - started))
        try:
            return control("session.redirect")
        except WatchJobError as exc:
            if not exc.unsupported_redirect:
                raise
            return control("session.steer")

    def _end_follow_up(self, job: _WatchJob) -> None:
        """The follow-up didn't take: an end held meanwhile was the turn's last after all."""
        with self.changed:
            held = job.held_completion
            job.follow_up, job.held_completion = None, None
            if held is None or not job.active:
                return
            self._settle(job, *held)
            self.changed.notify_all()
            ended = self.ended
        if ended:
            self._close_session_later(job)

    def news(self, args: Dict[str, Any], caller: Optional["watch_tools._WatchGrant"] = None) -> Dict[str, Any]:
        """Settled jobs and approval requests not yet told, waiting up to
        ``wait_s`` (at most WATCH_JOB_NEWS_WAIT_S) for some while jobs run.
        The wait also ends with ``caller``, the grant asking: after a carry,
        the call's previous grant still answers until it closes."""
        wait = args.get("wait_s")
        if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait >= 0:
            wait = float(min(wait, WATCH_JOB_NEWS_WAIT_S))
        else:
            wait = WATCH_JOB_NEWS_WAIT_S
        deadline = time.monotonic() + wait
        marks: list = []
        reaped: list = []
        with self.changed:
            while True:
                reaped += self._settle_stale_holds()
                running = sum(1 for job in self.jobs.values() if job.active)
                # Every request still open, so the Watch drops a card
                # answered elsewhere or timed out.
                approvals = [{"job_id": job.job_id, "request_id": job.approval["request_id"],
                              "fingerprint": job.approval["fingerprint"]}
                             for job in self.jobs.values() if job.approval and job.status == "needs_approval"]
                answer = {"ok": True, "news": [], "running": running, "more": True, "approvals": approvals}
                news = self._take_news(max(0, WATCH_JOB_ANSWER_BYTES - _json_bytes(answer)), marks)
                remaining = deadline - time.monotonic()
                closed = self.grant.closed.is_set() or (caller is not None and caller.closed.is_set())
                if news or not running or self.ended or closed or remaining <= 0:
                    break
                self.changed.wait(min(remaining, 1.0))
            answer["news"] = news
            answer["more"] = any(self._untold(job) is not False for job in self.jobs.values())
            ended = self.ended
        if ended:
            for job in reaped:
                self._close_session_later(job)
        undelivered = watch_tools._watch_undelivered.get()
        if undelivered is not None and marks:
            undelivered.append(lambda: self._untake(marks))
        return answer

    def _settle_stale_holds(self) -> list:
        """An end held for queued words whose turn never showed: it was the
        job's last after all. Called with the lock held; the jobs settled."""
        now = time.monotonic()
        settled = []
        for job in self.jobs.values():
            if (job.active and job.held_completion is not None and job.follow_up == "accepted"
                    and (now - job.held_at >= WATCH_FOLLOW_UP_HOLD_S
                         or now - job.held_since >= WATCH_FOLLOW_UP_HOLD_MAX_S)):
                self._settle(job, *job.held_completion)
                settled.append(job)
        return settled

    def _untake(self, marks: list) -> None:
        """Marks news as not told again: its answer never reached the Watch."""
        with self.changed:
            for job, field, previous in marks:
                setattr(job, field, previous)
            self.changed.notify_all()

    @staticmethod
    def _untold(job: "_WatchJob") -> Any:
        """False when the Watch has heard all of ``job``'s news; else None
        for its outcome or the approval request's key."""
        if job.answer_pending:
            return False
        if not job.active and not job.outcome_told:
            return None
        if job.approval and job.status == "needs_approval" and job.approval_told != job.approval_key:
            return job.approval_key
        return False

    def _take_news(self, budget: int, marks: list) -> list:
        """Untold news within ``budget`` bytes, each mark it moves added to
        ``marks``; called with the lock held."""
        news: list = []
        used = 0
        for job in self.jobs.values():
            told = self._untold(job)
            if told is False:
                continue
            item = job.news()
            size = _json_bytes(item) + 1
            if used + size > budget:
                if news:
                    break  # the rest goes with the next call
                # The clips above make any one item fit; should one not,
                # its status still goes rather than holding up all news.
                item = {key: item[key] for key in ("job_id", "title", "status")}
                size = _json_bytes(item) + 1
            used += size
            news.append(item)
            if told is None:
                marks.append((job, "outcome_told", job.outcome_told))
                job.outcome_told = True
            else:
                marks.append((job, "approval_told", job.approval_told))
                job.approval_told = told
        return news

    def answer_approval(self, args: Dict[str, Any]) -> Dict[str, Any]:
        choice = str(args.get("choice") or "")
        if choice not in WATCH_APPROVAL_CHOICES:
            return {"ok": False, "status": 400, "detail": "choice must be once or deny"}
        with self.lock:
            job = self.jobs.get(str(args.get("job_id") or ""))
            approval = dict(job.approval) if job and job.approval and job.status == "needs_approval" else None
        if job is None or approval is None:
            return {"ok": True, "status": "not_pending", "message": "That job isn't waiting for an approval any more."}
        wanted = str(args.get("request_id") or "")
        if wanted != approval["request_id"]:
            # Only the request the Watch showed: a newer one needs its own answer.
            return {"ok": True, "status": "not_pending", "message": "That approval request has been replaced."}
        shown = str(args.get("fingerprint") or "")
        if not approval["request_id"] and not shown:
            # Without an id Hermes answers its oldest pending request, so
            # only the card's fingerprint says which one the user read.
            return {"ok": False, "status": 400,
                    "detail": "Update Conduit to answer this request on the Watch, or answer it in Conduit on your iPhone"}
        if shown and shown != approval["fingerprint"]:
            # The request changed under the same (or no) id since the Watch
            # showed it: the new one is news again, for its own answer.
            with self.changed:
                if job.approval and job.approval["fingerprint"] == approval["fingerprint"]:
                    job.approval_told = None
                self.changed.notify_all()
            return {"ok": True, "status": "changed",
                    "message": "The request changed before the answer arrived. Show the user the new one and ask again."}
        if choice == "once" and approval.get("cut"):
            # The Watch showed only part of the command: approving it would
            # approve what the user never saw.
            return {"ok": False, "status": 400,
                    "detail": "The command could not be shown whole, so it can only be denied"}
        params: Dict[str, Any] = {"session_id": job.session_id, "choice": choice}
        if approval["request_id"]:
            params["request_id"] = approval["request_id"]
        with self.lock:
            if job.approval_answering:
                return {"ok": True, "status": "not_pending", "message": "That request is already being answered."}
            if not job.approval or job.approval["fingerprint"] != approval["fingerprint"]:
                return {"ok": True, "status": "changed",
                        "message": "The request changed before the answer arrived. Show the user the new one and ask again."}
            job.approval_answering = True
        try:
            resolved = self.rpc("approval.respond", params).get("resolved")
        except WatchJobError as exc:
            return {"ok": True, "status": "failed", "message": f"The answer wasn't taken: {exc}"}
        finally:
            with self.lock:
                job.approval_answering = False
        with self.changed:
            if job.approval and job.approval["fingerprint"] == approval["fingerprint"]:
                self._approval_gone(job)
            self.changed.notify_all()
        # Hermes answers how many approvals the decision unblocked.
        if not isinstance(resolved, int) or resolved <= 0:
            return {"ok": True, "status": "not_pending", "message": "That job isn't waiting for an approval any more."}
        return {"ok": True, "status": "approved" if choice == "once" else "denied", "job_id": job.job_id}

    # Ending

    def end(self) -> None:
        """The grant ended: settled jobs' sessions close now, running ones'
        once they settle. A job still running keeps running in Hermes."""
        with self.changed:
            if self.ended:
                return
            self.ended = True
            settled = [job for job in self.jobs.values() if not job.active]
            if self._holding():
                # No news poll reaps a held end once the call is gone.
                self._reap_holds_later()
            self.changed.notify_all()
        for job in settled:
            self._close_session_later(job)
        self._close_transport_if_idle()

    def _reap_holds_later(self) -> None:
        """Starts the hold reaper unless it runs. Called with the lock held."""
        if self.reaping:
            return
        try:
            threading.Thread(target=self._reap_holds_after_end, name="conduit-watch-job-holds", daemon=True).start()
        except RuntimeError as exc:
            logger.warning("Couldn't start the Watch job hold reaper (%s)", type(exc).__name__)
            return
        self.reaping = True

    def _holding(self) -> bool:
        """A follow-up in flight or an end held for one. Called with the lock
        held. Words Hermes queued with no end held yet need nothing: their
        job runs on, and its next end starts the reaper again."""
        return self.follow_ups_in_flight > 0 or any(
            job.active and job.held_completion is not None for job in self.jobs.values())

    def _reap_holds_after_end(self) -> None:
        """Settles ends held for follow-up words that never ran, after the
        call ended, so their sessions and the transport close. Runs while
        anything holds; a hold taken later starts it again."""
        holding = True
        try:
            while holding:
                with self.changed:
                    reaped = self._settle_stale_holds()
                    if reaped:
                        self.changed.notify_all()
                    holding = self._holding()
                    if not holding:
                        self.reaping = False
                for job in reaped:
                    self._close_session_later(job)
                self._close_transport_if_idle()
                if holding:
                    time.sleep(1.0)
        except Exception as exc:  # noqa: BLE001 — a later hold starts a new reaper
            watch_tools._log_watch_failure("The Watch job hold reaper failed", exc)
        finally:
            if holding:
                # Left early: a later hold starts a new reaper.
                with self.changed:
                    self.reaping = False

    def _close_session_later(self, job: _WatchJob) -> None:
        try:
            threading.Thread(target=self._close_session, args=(job,), name="conduit-watch-job-close",
                             daemon=True).start()
        except RuntimeError:
            self._close_session(job)

    def _close_session(self, job: _WatchJob) -> None:
        """Closes the job's live session, unless the app has joined it; its
        chat stays in history either way."""
        with self.lock:
            if job.closed or not job.session_id:
                return
            # The call's chat closes once the last request in it is done.
            sharing = [other for other in self.jobs.values() if other.session_id == job.session_id]
            if any(other.active or other.cancelling for other in sharing if other is not job):
                return
            # A request still waiting its turn there has no session yet.
            if (self.call_chat is not None and self.call_chat.session_id == job.session_id
                    and any(other.joins_call and other.status == "starting" and not other.session_id
                            for other in self.jobs.values() if other is not job)):
                return
            for other in sharing:
                other.closed = True
            job.closed = True
        record = self.server._sessions.get(job.session_id)
        if isinstance(record, dict) and record.get("transport") is self.transport:
            try:
                self.rpc("session.close", {"session_id": job.session_id})
            except Exception as exc:  # noqa: BLE001 — Hermes' reaper closes it once our transport closes
                watch_tools._log_watch_failure("Closing a Watch job's session failed", exc)
                with self.changed:
                    self.chat_unclosed.add(job.session_id)
        self._forget_chat_state(job.session_id)
        self._close_transport_if_idle()

    def _close_transport_if_idle(self) -> None:
        # Once the call has ended and nothing runs: a session the app joined
        # then lives or ends with the app alone.
        with self.lock:
            if self.ended and not any(job.active for job in self.jobs.values()):
                self.transport.close()

    def _tag(self, job: _WatchJob) -> None:
        """Files the job under Voice Jobs in Conduit, as a phone job is."""
        session_id = job.stored_session_id or job.session_id
        try:
            with core._profile_scope(job.profile or self.grant.profile):
                with voice_calls._voice_lock():
                    db = voice_calls._open_voice_db(voice_calls._VOICE_WRITE)
                    try:
                        if voice_calls._voice_tags(db).get(session_id, {}).get("kind") != "call":
                            voice_calls._set_voice_tag(db, session_id, {"kind": "job"})
                            # Its turn may have ended before the tag landed.
                            voice_calls._archive_settled_job(db, session_id)
                    finally:
                        db.close()
        except Exception as exc:  # noqa: BLE001 — the job runs untagged
            watch_tools._log_watch_failure("Tagging a Watch job failed", exc)


def run_watch_job_call(grant: "watch_tools._WatchGrant", tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
    jobs = grant.jobs
    if jobs is None:
        return {"ok": False, "status": 403, "detail": "This tool isn't available to the Watch"}
    try:
        if tool == "start_job":
            return jobs.start(args, grant)
        if tool == "list_jobs":
            if "start_rid" in args:
                return jobs.start_receipt(grant.grant_id, args.get("start_rid"))
            return jobs.list()
        if tool == "cancel_job":
            return jobs.cancel(args)
        if tool == WATCH_JOB_FOLLOW_UP:
            return jobs.interrupt(args)
        if tool == "job_news":
            return jobs.news(args, caller=grant)
        return jobs.answer_approval(args)
    except Exception as exc:  # noqa: BLE001 — named; the message can carry the task
        watch_tools._log_watch_failure(f"A Watch {tool} call failed", exc)
        return {"ok": False, "status": 500, "detail": f"The job call failed on the host ({type(exc).__name__})"}
