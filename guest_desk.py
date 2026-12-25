"""Guests' turns where Hermes runs them: the gateway's half of the guest lane.

Two things only the gateway's own process can do:

* **A guest's message in a chat the owner started.** Hermes' API server, the
  lane's door into the chats guests start, refuses a chat it didn't make, so
  the message goes in through the session authority, as Conduit's own does
  (``run_host``). That door is the owner's: the message carries the guest's
  mark (``guest_admissions.GUEST_REQUEST``) and the plugin's hooks hold the
  turn to the guest's rules by it (``guest_rules``, ``host_block``). Hermes
  isn't asked to: a chat whose turns run where the hooks don't is refused, and
  a turn that shows anything before they took it for the guest's is stopped.
* **Asking the guest, and only the guest.** An approval raised in a guest's
  turn is put to them before Hermes shows it to anyone (``Desk.ask``, from
  ``pre_approval_request``) and is answered by the time it does, so the owner,
  who may have the chat open, never decides for them.

A ``Desk`` is one turn's place for both. They're kept on the gateway's runner,
not in a module: the hooks and the dashboard's routes load this plugin under
different names. A lane in a standalone dashboard reaches all of it through
the gateway's routes (dashboard/api/guests.py).
"""

from __future__ import annotations

import base64
import contextlib
import functools
import importlib
import logging
import os
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import gateway_chats, guest_admissions, guest_rules, guest_turns, hook_gap

logger = logging.getLogger(__name__)

RUN_PREFIX = "host_"
# In the owner's chats Hermes puts what an ``@file:`` / ``@folder:`` / ``@url:`` / ``@diff`` reference names into the
# message before the bot sees it, with the owner's access and past every tool rule. In what a guest sends, a word
# joiner (invisible) after its ``@`` keeps it words; the saved message stays as written (``api_text``).
_REFERENCE = re.compile(r"@(?=[A-Za-z][\w-]*:|(?:diff|staged)\b)")
# What ``guest_files.turn_message`` starts a file's line with.
_FILE_LINE = "@file:"
# How long an approval may wait for its own turn's run to be known (its first event is on its way).
BIND_WAIT_S = 10.0
_ASK_POLL_S = 0.25
_FRAME_POLL_S = 1.0
# Approvals their guest has answered (_hide_answered), for every load of the plugin in this process.
_answered: dict[str, None] = hook_gap.kept("guest_answered", dict)
_HIDES = "__conduit_guest_answered__"
# What shows a turn is under way: by then the hooks have taken it for the guest's, or it's stopped.
_WORKING = frozenset({"tool.generating", "tool.start", "tool.complete", "message.delta", "approval.request",
                      "clarify.request"})
_IMAGE_SUFFIX = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}


class Desk:
    """One guest's turn, while something reads it."""

    def __init__(self, turn_id: str, sink: Callable[[str, dict], Any]) -> None:
        self.turn_id = turn_id
        self.sink = sink
        self.held = threading.Event()  # the hooks took the running turn for this guest's
        self.asked: set[str] = set()
        self._bound = threading.Event()
        self._cond = threading.Condition()
        self._answers: dict[str, str] = {}
        self._open: set[str] = set()
        self._over = False
        self.run_id: Optional[str] = None

    def bind(self, run_id: Any) -> None:
        if isinstance(run_id, str) and run_id and self.run_id is None:
            self.run_id = run_id
            self._bound.set()

    def close(self) -> None:
        with self._cond:
            self._over = True
            self._cond.notify_all()
        self._bound.set()

    def answer(self, request_id: str, choice: str) -> bool:
        """The guest's answer. False when nothing here waits on it."""
        with self._cond:
            if self._over or request_id not in self._open:
                return False
            self._open.discard(request_id)
            self._answers[request_id] = "once" if choice == "once" else "deny"
            self._cond.notify_all()
            return True

    def ask(self, data: dict, timeout: float, stopped: Callable[[], bool], beat: Callable[[], None]) -> str:
        """Puts an approval to the guest and waits: ``once`` only for their
        yes. A no, no answer in time, a stopped turn, a lane that went away
        and any failure are all ``deny``."""
        request_id = data["request_id"]
        with self._cond:
            if self._over:
                return "deny"
            self.asked.add(request_id)
            self._open.add(request_id)
        deadline = time.monotonic() + timeout
        try:
            if not self._bound.wait(BIND_WAIT_S) or self.run_id is None:
                return "deny"
            self.sink("approval.request", {**data, "run_id": self.run_id})
            with self._cond:
                while True:
                    if stopped() or self._over or time.monotonic() >= deadline:
                        return "deny"  # an answer that came with the turn's end or after the time is up isn't one
                    if request_id in self._answers:
                        return self._answers[request_id]
                    self._cond.wait(_ASK_POLL_S)
                    beat()
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, nobody said yes
            logger.info("A guest wasn't asked for an approval (%s): denied", getattr(exc, "code", type(exc).__name__))
            return "deny"
        finally:
            with self._cond:
                self._open.discard(request_id)
                self._answers.pop(request_id, None)


def _desks() -> Optional[dict]:
    """The gateway's desks by turn id; None in a process with no gateway."""
    gateway = gateway_chats.runner()
    if gateway is None:
        return None
    try:
        return gateway.__dict__.setdefault("_conduit_guest_desks", {})
    except AttributeError:
        return None


def find(turn_id: str) -> Any:
    desks = _desks()
    return desks.get(turn_id) if desks else None


@contextlib.contextmanager
def opened(turn_id: str, sink: Callable[[str, dict], Any]) -> Iterator[Desk]:
    desk = Desk(turn_id, sink)
    desks = _desks()
    if desks is not None:
        desks[turn_id] = desk
    try:
        yield desk
    finally:
        desk.close()
        if desks is not None and desks.get(turn_id) is desk:
            del desks[turn_id]


def answer(turn_id: str, request_id: str, choice: str) -> bool:
    desk = find(turn_id)
    return desk is not None and desk.answer(request_id, choice)


# --- The approval hook's half -----------------------------------------------------------


def _hide_answered() -> None:
    """An approval its guest has answered isn't announced to the chat's
    viewers: Hermes would show it to the owner after the answer, dead, until
    the turn ends. A Hermes this doesn't fit still shows that card."""
    try:
        owner = importlib.import_module("gateway.session_authority").SessionAuthority
        own = owner.register_approval
    except Exception as exc:  # noqa: BLE001 - the card is harmless: its answer finds nothing
        logger.info("Answered guest approvals still show in the chat on this Hermes (%s)", type(exc).__name__)
        return
    if getattr(own, _HIDES, False):
        return

    @functools.wraps(own)
    def register_approval(self: Any, session_id: Any, generation: Any, route: Any, data: Any, **kwargs: Any) -> Any:
        if isinstance(data, dict) and data.get("request_id") in _answered:
            return None
        return own(self, session_id, generation, route, data, **kwargs)

    setattr(register_approval, _HIDES, True)
    owner.register_approval = register_approval


def _note_answered(request_id: str) -> None:
    _answered[request_id] = None
    while len(_answered) > 256:
        _answered.pop(next(iter(_answered)), None)


def settle_with_guest(kwargs: dict, turn_id: Optional[str]) -> bool:
    """Has the guest whose turn ``turn_id`` is answer the approval a
    ``pre_approval_request`` names, and settles it with that before Hermes
    shows it. With no turn, or nobody listening for it, it's denied. False when
    Hermes holds no such request here to settle."""
    try:
        from approval import gate
        from approval.context import _get_approval_timeout
    except ImportError:
        logger.warning("A guest's approval can't be settled on this Hermes")
        return False

    key = str(kwargs.get("session_key") or "")
    same = ("command", "description", "pattern_key")
    entry = next((row for row in reversed(gate.list_gateway_approvals(key))
                  if all(row.get(field, "") == kwargs.get(field, "") for field in same)), None)
    if entry is None or not entry.get("request_id"):
        logger.warning("A guest's approval isn't in Hermes' queue to settle")
        return False
    _hide_answered()
    desk = find(turn_id) if turn_id else None
    choice = "deny"
    if desk is not None:
        limit = entry.get("timeout_s")
        limit = limit if isinstance(limit, (int, float)) and limit > 0 else _get_approval_timeout()
        with _human_wait(key) as (stopped, beat):
            choice = desk.ask(_prompt(entry), float(limit), stopped, beat)
    _note_answered(entry["request_id"])
    if not gate.resolve_gateway_approval(key, choice, request_id=entry["request_id"]):
        gate.withdraw_gateway_approval(key, entry["request_id"], "the guest who asked is no longer there")
    logger.info("An approval in a guest's turn was settled by the guest's answer (%s)", choice)
    return True


def _prompt(entry: dict) -> dict:
    """The approval as Hermes would show it (gateway/session_pending_controls.py), choices included."""
    from gateway.run import _redact_approval_command

    lasting = entry.get("allow_permanent", True) and not entry.get("smart_denied", False) and "edit" not in entry \
        and not entry.get("jobs") and guest_rules.ASK_RULE not in str(entry.get("pattern_key") or "")
    return {"request_id": entry["request_id"], "choices": ["once", "deny", *(["always"] if lasting else [])],
            "command": _redact_approval_command(entry.get("command", "")),
            "description": _redact_approval_command(entry.get("description", "")),
            "pattern_key": entry.get("pattern_key", ""), "pattern_keys": list(entry.get("pattern_keys") or [])}


@contextlib.contextmanager
def _human_wait(key: str) -> Iterator[tuple]:
    """Tells Hermes the wait is a person's, as its own approval wait does, so its watchdog and the tool's time limit
    leave it alone; what this Hermes doesn't have is left out."""
    try:
        from tools.context import is_interrupted as stopped
    except ImportError:
        def stopped() -> bool:
            return False
    try:
        from approval.human_wait import activity_heartbeat, human_wait_window
    except ImportError:
        yield stopped, lambda: None
        return
    with human_wait_window(key):
        yield stopped, activity_heartbeat("waiting for a guest's approval")


# --- A turn in a chat a guest started: the API server's run, with a desk -------------------


class _Relay:
    """Feeds the API server's events to a desk's sink (``guest_turns._stream``'s turn)."""

    def __init__(self, desk: Desk, clock: Callable[[], float]) -> None:
        self.desk, self.clock, self.failed = desk, clock, None

    def event(self, name: str, data: dict) -> bool:
        if name == "approval.request" and data.get("request_id") in self.desk.asked:
            return False  # the guest has answered it already
        over = self.desk.sink(name, data)
        if name in guest_turns._FAILED_EVENTS:
            self.failed = "turn_failed"
        if name == "run.started":
            self.desk.bind(data.get("run_id"))
        return over is True or name == "done"

    def keepalive(self) -> None:
        """The run is quiet: whoever reads it may still have gone."""
        self.desk.sink("keepalive", {})


def run_api(turn_id: str, endpoint: tuple[str, str], chat_id: str, message: Any, author: dict,
            sink: Callable[[str, dict], Any], deadline: float, clock: Callable[[], float] = time.monotonic
            ) -> Optional[str]:
    """Runs a turn through the API server. Returns the failure code, or None."""
    with opened(turn_id, sink) as desk:
        return guest_turns._stream(_Relay(desk, clock), *endpoint, guest_turns._session_path(chat_id) + "/chat/stream",
                                   {"message": message, "author": author}, deadline)


# --- A turn in a chat the owner started: the session authority -----------------------------


class _View:
    """The turn's view of the chat."""

    def __init__(self) -> None:
        self.frames: queue.Queue = queue.Queue()

    def write(self, frame: Any) -> bool:
        params = frame.get("params") if isinstance(frame, dict) and frame.get("method") == "event" else None
        if isinstance(params, dict):
            self.frames.put(params)
        return True


def _call(chats: Any, view: Any, method: str, params: dict) -> dict:
    answer_ = chats.dispatch({"id": f"conduit-guest-{uuid.uuid4().hex}", "method": method, "params": params}, view)
    return answer_ if isinstance(answer_, dict) else {"error": {}}


def _hooks_hold(chat_id: str) -> bool:
    """Whether the chat's turns run in this process, where the plugin's hooks
    are, and stay asked through a plugin reload (hook_gap). A safe-mode chat,
    one that ignores the profile's config and a managed worker's run elsewhere
    without them, and a chat on a messaging app has other people in it: a guest
    can't write in those, or in any while the plugin is turned off."""
    found = gateway_chats.authority_session(chat_id)
    if found is None:
        return False
    try:
        from gateway.config import Platform
        from gateway.session_contract import SessionRef
        from gateway.session_managed_worker import managed_policy

        _, authority, live = found
        with gateway_chats.authority_scope(authority):
            if not hook_gap.watching():
                return False
        return (live.source is not None and live.source.platform == Platform.LOCAL
                and managed_policy(authority, SessionRef(authority.profile_id, chat_id)) is None)
    except Exception as exc:  # noqa: BLE001 - can't tell: not held
        logger.warning("A chat's turns couldn't be checked for a guest (%s)", type(exc).__name__)
        return False


def _model_text(message: str) -> str:
    """The message as the bot reads it: the lane's own file lines, which come
    before the guest's words (guest_files.turn_message), as plain paths, and
    every reference in those words kept words."""
    lines = message.split("\n")
    own = 0
    while own < len(lines) and lines[own].startswith(_FILE_LINE):
        own += 1
    return "\n".join([*("Attached file: " + line[len(_FILE_LINE):] for line in lines[:own]),
                      _REFERENCE.sub("@\u2060", "\n".join(lines[own:]))])


def _staged(chat_id: str, parts: list, files: list[Path]) -> tuple[str, list[dict]]:
    """A message's text, and its pictures as files in Hermes' own staging
    folder, each added to ``files`` before it's written."""
    text = "\n".join(part["text"] for part in parts if part.get("type") == "text")
    found = gateway_chats.authority_session(chat_id)
    attached = []
    with gateway_chats.authority_scope(found[1]) if found else contextlib.nullcontext():
        from gateway.platforms.base import get_image_cache_dir

        folder = Path(get_image_cache_dir())
    folder.mkdir(parents=True, exist_ok=True)
    for index, part in enumerate(part for part in parts if part.get("type") == "image_url"):
        head, _, data = part["image_url"]["url"].partition(",")
        mime = head.removeprefix("data:").removesuffix(";base64")
        path = folder / f"guest-{uuid.uuid4().hex}-{index}{_IMAGE_SUFFIX[mime]}"
        picture = base64.b64decode(data)
        files.append(path)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(picture)
        attached.append({"path": str(path), "mime": mime})
    return text, attached


def run_host(turn_id: str, home: Any, profile: str, chat_id: str, message: Any, author: dict,
             sink: Callable[[str, dict], Any], deadline: float, clock: Callable[[], float] = time.monotonic
             ) -> Optional[str]:
    """Runs a guest's message in a chat the owner started, its events to
    ``sink`` as the API server names them. Returns the failure code, or None."""
    chats = gateway_chats.session_api()
    if chats is None:
        return "api_server_off"
    view = _View()
    staged: list[Path] = []
    request = guest_admissions.GUEST_REQUEST + turn_id
    run: Optional[tuple[str, str]] = None
    sent = settled = False
    with opened(turn_id, sink) as desk:
        if find(turn_id) is not desk:
            return "turn_failed"
        try:
            result = _call(chats, view, "session.resume",
                           {"session_id": chat_id, "profile": profile, "omit_messages": True}).get("result")
            chat = result.get("session_id") if isinstance(result, dict) else None
            if not isinstance(chat, str) or not chat or not _hooks_hold(chat):
                logger.info("A guest's message wasn't sent: this chat can't be held to a guest's limits")
                settled = True
                return "turn_failed"
            attached: list[dict] = []
            if isinstance(message, list):
                message, attached = _staged(chat, message, staged)
            sent = True
            answered = _call(chats, view, "prompt.submit", {
                "session_id": chat, "profile": profile, "text": message, "submission_id": request,
                "api_text": _model_text(message),
                "turn_author": {"id": author["id"], "name": author["name"]},
                **({"attachments": attached} if attached else {})})
            row = guest_admissions.admission(home, request)  # what Hermes kept, whatever the answer said
            if row is None:
                logger.info("A guest's message wasn't taken: %s", gateway_chats._reason(answered))
                settled = True
                return "turn_failed"
            run = (row["id"], row["chat"])
            sink("run.started", {"run_id": RUN_PREFIX + row["id"], "session_id": chat})
            desk.bind(RUN_PREFIX + row["id"])
            failure, settled = _follow(desk, view, home, request, row["id"], chat, sink, deadline, clock)
            if failure is None:
                # The turn's own count: the one its last event names is the whole chat's.
                receipt = _call(chats, view, "prompt.receipt", {"session_id": chat, "profile": profile,
                                                                "admission_id": row["id"], "include_result": True})
                used = (receipt.get("result") or {}).get("usage")
                sink("run.completed", {"session_id": chat, "usage": used if isinstance(used, dict) else {}})
            return failure
        except guest_turns.GuestTurnError as exc:  # the lane let the turn go
            return exc.code
        finally:
            if sent and not settled:
                if run is None:  # Hermes may have kept it all the same
                    with contextlib.suppress(Exception):
                        row = guest_admissions.admission(home, request)
                        run = (row["id"], row["chat"]) if row else None
                if run is not None:
                    cancel(home, profile, *run)
            gateway_chats.release(view)
            for path in staged:
                with contextlib.suppress(OSError):
                    path.unlink()


def _follow(desk: Desk, view: _View, home: Any, request: str, admission: str, chat: str,
            sink: Callable[[str, dict], Any], deadline: float, clock: Callable[[], float]
            ) -> tuple[Optional[str], bool]:
    """The turn's events to its end: ``(failure code or None, whether Hermes is done with it)``."""
    session = chat
    while True:
        if clock() >= deadline:
            return "turn_timeout", False
        try:
            params = view.frames.get(timeout=_FRAME_POLL_S)
        except queue.Empty:
            # One cancelled before it ran, or lost with its gateway, says nothing here.
            row = guest_admissions.admission(home, request)
            if row is None or row["status"] not in ("queued", "started"):
                if view.frames.empty():
                    return "turn_failed" if row and row["status"] == "terminal" else "stream_lost", row is not None
            sink("keepalive", {})
            continue
        if params.get("admission_id") != admission:
            continue
        kind = params.get("type")
        data = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        if isinstance(data.get("stored_session_id"), str) and data["stored_session_id"]:
            session = data["stored_session_id"]
        if kind in _WORKING and not desk.held.is_set():
            logger.warning("A guest's turn started working before the plugin's rules held it: stopped")
            return "turn_failed", False
        at = {"session_id": session}
        if kind == "message.delta":
            sink("assistant.delta", {**at, "delta": data.get("text")})
        elif kind == "tool.start":
            sink("tool.started", {**at, "tool_name": data.get("tool_name"), "tool_call_id": data.get("tool_call_id")})
        elif kind == "tool.complete":
            sink("tool.failed" if data.get("is_error") else "tool.completed",
                 {**at, "tool_name": data.get("tool_name"), "tool_call_id": data.get("tool_call_id")})
        elif kind == "approval.request" and data.get("prompt_id") not in desk.asked:
            logger.warning("An approval in a guest's turn was shown before the guest was asked: the turn is stopped")
            return "turn_failed", False
        elif kind == "message.complete":
            if data.get("outcome") != "completed" or not desk.held.is_set():
                return "turn_failed", True
            text = data.get("content") if isinstance(data.get("content"), str) else data.get("text")
            sink("assistant.completed", {**at, "content": text if isinstance(text, str) else ""})
            return None, True
        elif kind == "error":
            return "turn_failed", False


def cancel(home: Any, profile: str, admission: str, chat_id: str) -> bool:
    """Ends a guest's message, queued or running, by its own admission: never
    another turn of the chat. True once Hermes is done with it or ending it."""
    chats = gateway_chats.session_api()
    if chats is None:
        return False
    view = _View()
    try:
        opened_ = _call(chats, view, "session.resume", {"session_id": chat_id, "profile": profile, "omit_messages": True})
        result = opened_.get("result")
        if not isinstance(result, dict) or not result.get("session_id"):
            return False
        answered = _call(chats, view, "prompt.cancel",
                         {"session_id": result["session_id"], "profile": profile, "admission_id": admission})
        if not answered.get("error"):
            return True
        logger.info("A guest's turn wasn't cancelled: %s", gateway_chats._reason(answered))
        return gateway_chats._reason(answered) in ("stale_generation", "already_terminal")
    except Exception as exc:  # noqa: BLE001 - not stopped: asked again
        logger.info("A guest's turn wasn't cancelled (%s)", type(exc).__name__)
        return False
    finally:
        gateway_chats.release(view)


def stop(home: Any, profile: str, turn_id: str, run_id: str) -> bool:
    """Stops a ``run_host`` turn. True when nothing of it runs or will."""
    if not run_id.startswith(RUN_PREFIX):
        return False
    row = guest_admissions.admission(home, guest_admissions.GUEST_REQUEST + turn_id)
    if row is None or row["id"] != run_id[len(RUN_PREFIX):] or row["status"] not in ("queued", "started"):
        return True  # gone, ended, or cut off by a restart (``lost_runs`` settles that)
    return cancel(home, profile, row["id"], row["chat"])


# --- What the lane calls, in whichever process it runs --------------------------------------


class NotReached(Exception):
    """The gateway couldn't be asked; nothing was sent."""


# Set by a standalone dashboard (dashboard/api/guests.py), whose lane has no gateway of its own:
# run(spec, sink) -> code, answer(turn_id, request_id, choice) -> bool, stop(profile, turn_id, run_id) -> bool.
remote: Any = None


def run_turn(turn: Any, home: Any, endpoint: tuple[str, str], message: Any, *, author: dict,
             on_item: Callable[[dict], None], on_event: Callable[[str, dict], None], timeout_s: float = 600,
             clock: Callable[[], float] = time.monotonic) -> guest_turns.TurnResult:
    """Runs a guest's turn the way its chat needs. A Hermes that keeps no
    message queue (before v1.0) takes every chat through its API server, as
    before."""
    def plain() -> guest_turns.TurnResult:
        return guest_turns.run_turn(*endpoint, turn.chat_id, message, author=author, on_item=on_item,
                                    on_event=on_event, timeout_s=timeout_s, clock=clock)

    if not guest_admissions.keeps_queue(home):
        return plain()
    host = not guest_admissions.made_by_api(home, turn.chat_id)
    said = guest_turns._Turn(on_item, clock, on_event)
    sessions = [turn.chat_id]  # where its rows are: a compaction moves the turn to a new one

    def heard(name: str, data: dict) -> bool:
        session = data.get("session_id")
        if isinstance(session, str) and session and session not in sessions:
            sessions.append(session)
        return said.event(name, data)

    if _desks() is not None:
        deadline = clock() + timeout_s
        code = (run_host(turn.id, home, turn.profile, turn.chat_id, message, author, heard, deadline, clock) if host
                else run_api(turn.id, endpoint, turn.chat_id, message, author, heard, deadline, clock))
    elif remote is not None:
        try:
            code = remote.run({"turn": turn.id, "bot": turn.profile, "chat": turn.chat_id, "message": message,
                               "author": author, "host": host, "timeout": timeout_s}, heard)
        except NotReached:
            if not host:
                return plain()  # talks as before; what needs an approval is denied (settle_with_guest)
            code = "api_server_off"
    elif host:
        code = "api_server_off"
    else:
        return plain()
    said.failed = code or said.failed
    result = said.result()
    if host and not result.failed:
        try:
            prompt = guest_turns.prompt_digest(message)
            for session in reversed(sessions):
                result.messages = guest_turns.own_rows(*endpoint, session, since=turn.started_at, prompt_sha=prompt)
                if result.messages:
                    break
        except (guest_turns.GuestTurnError, ValueError, OSError) as exc:
            logger.info("A guest turn's rows unread for its files and cards (%s)", getattr(exc, "code", type(exc).__name__))
    logger.info("Guest turn %s, %d items, %d chars", result.failed or "done", said.items, len(result.text))
    return result


def send_answer(turn_id: str, home: Any, endpoint: tuple[str, str], run_id: str, choice: str, request_id: str,
                generation: Optional[int] = None) -> None:
    """A guest's answer to an approval, to whatever waits on it. Raises
    GuestTurnError as ``guest_turns.answer_approval``."""
    if find(turn_id) is not None:
        taken = answer(turn_id, request_id, choice)
    elif _desks() is None and remote is not None and guest_admissions.keeps_queue(home):
        taken = remote.answer(turn_id, request_id, choice)
    else:
        guest_turns.answer_approval(*endpoint, run_id, choice, request_id, generation)
        return
    if not taken:
        raise guest_turns.GuestTurnError("prompt_closed", "no such approval is pending")


def stop_run(turn_id: str, home: Any, profile: str, endpoint: Callable[[], tuple[str, str]], run_id: str) -> bool:
    """Stops a turn's run: True when nothing of it runs or will."""
    if not run_id.startswith(RUN_PREFIX):
        return guest_turns.stop_run(*endpoint(), run_id)
    if _desks() is not None:
        return stop(home, profile, turn_id, run_id)
    return remote is not None and remote.stop(profile, turn_id, run_id)
