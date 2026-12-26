"""Test-only routes that drive the Conduit plugin's own chats on the gateway's
listener, as its features do (upstream/test_gateway_listener.py). The plugin
runs them from its Watch calls and Pulse's loop, which a test can't reach
without the relay and a Watch, so these call the same code: the session API
Watch jobs and a Watch call's Local Live chat use, the Local Live chat itself,
and Pulse's send. Each runs off the gateway's loop, as the plugin's do.

Never install this outside the upstream harness: its routes send turns into
any chat with no sign-in check. It isn't shipped (upstream/ stays out of the
plugin's copy)."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from typing import Any, Dict, List

from fastapi import APIRouter

router = APIRouter()
WAIT_S = 60.0


def _conduit(suffix: str, marker: str) -> Any:
    """The Conduit plugin's module whose name ends with ``suffix``, as Hermes loaded it."""
    for name, module in list(sys.modules.items()):
        if name.endswith(suffix) and hasattr(module, marker):
            return module
    raise LookupError(f"no Conduit module {suffix} loaded")


class _Transport:
    """A Watch transport as the plugin's are: it names the Watch, spoken."""

    conduit_client = "conduit"
    conduit_surface = "watch"
    conduit_input = "spoken"

    def __init__(self) -> None:
        self.frames: List[Dict[str, Any]] = []
        self.seen = threading.Condition()
        self._closed = False

    def write(self, obj: Dict[str, Any]) -> bool:
        with self.seen:
            self.frames.append(obj)
            self.seen.notify_all()
        return True

    def event(self, kind: str) -> Dict[str, Any]:
        deadline = time.monotonic() + WAIT_S
        with self.seen:
            while True:
                for frame in self.frames:
                    params = frame.get("params") or {}
                    if frame.get("method") == "event" and params.get("type") == kind:
                        return params
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"no {kind}; saw {[(f.get('params') or {}).get('type') for f in self.frames]}")
                self.seen.wait(left)


def _session_api_turn() -> Dict[str, Any]:
    watch_jobs = _conduit(".watch_jobs", "WATCH_JOB_TOOLS")
    server = watch_jobs._hermes_session_api()
    transport = _Transport()
    out: Dict[str, Any] = {"api": type(server).__name__}

    def rpc(rid: str, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        return server.dispatch({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, transport)

    # Watch jobs' own shapes (watch_jobs._start_session and its approval answer).
    created = rpc("a", "session.create", {"cols": 96, "source": "desktop", "title": "Watch job"})
    out["create"] = created
    sid = (created.get("result") or {}).get("session_id")
    out["submit"] = rpc("b", "prompt.submit", {"session_id": sid, "text": "RUN the job"})
    asked = transport.event("approval.request")
    out["approval"] = asked.get("payload")
    out["viewer"] = server._sessions.get(sid) is not None
    out["respond"] = rpc("c", "approval.respond", {"session_id": sid, "choice": "deny",
                                                   "request_id": asked["payload"].get("request_id")})
    out["settled"] = transport.event("approval.cancelled").get("payload")
    out["complete"] = transport.event("message.complete").get("payload", {}).get("text")
    # The turn has ended: a stale control reads as nothing running, as on the dashboard.
    out["steer_after"] = rpc("d", "session.steer", {"session_id": sid, "text": "late"})
    out["again"] = rpc("e", "approval.respond", {"session_id": sid, "choice": "deny"})
    out["close"] = rpc("f", "session.close", {"session_id": sid})
    out["viewer_after_close"] = server._sessions.get(sid) is not None
    watch_jobs.core._release_authority_link(transport)
    out["session_id"] = sid
    return out


def _session_api_start() -> Dict[str, Any]:
    """A Watch job's chat with its turn running, left running (a restart cuts it off)."""
    watch_jobs = _conduit(".watch_jobs", "WATCH_JOB_TOOLS")
    server = watch_jobs._hermes_session_api()
    transport = _Transport()

    def rpc(rid: str, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        return server.dispatch({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, transport)

    created = rpc("a", "session.create", {"cols": 96, "source": "desktop", "title": "Watch job"})
    sid = (created.get("result") or {}).get("session_id")
    submitted = rpc("b", "prompt.submit", {"session_id": sid, "text": "a long job"})
    transport.event("message.start")
    return {"session_id": sid, "submit": submitted}


def _watch_call_turn() -> Dict[str, Any]:
    watch_local_live = _conduit(".watch_local_live", "_WatchCallChat")
    watch_jobs = _conduit(".watch_jobs", "WATCH_JOB_TOOLS")
    chat = watch_local_live._WatchCallChat(watch_jobs._hermes_session_api(), None)
    kinds: List[str] = []
    ended = threading.Event()

    def heard(kind: str, payload: Dict[str, Any]) -> None:
        kinds.append(kind)
        if kind in ("message.complete", "error"):
            ended.set()

    chat.listener = heard
    chat.open()
    status = chat.submit("hello from the watch")
    finished = ended.wait(WAIT_S)
    sid = chat.session_id
    chat.close()
    return {"status": status, "finished": finished, "kinds": sorted(set(kinds)), "session_id": sid}


def _stored_users(home: Any, sid: str) -> List[str]:
    """The user messages Hermes has written for ``sid`` so far."""
    import sqlite3

    db = sqlite3.connect(home / "state.db")
    try:
        rows = db.execute("SELECT content FROM messages WHERE session_id = ? AND role = 'user'", (sid,)).fetchall()
    finally:
        db.close()
    return [str(row[0] or "") for row in rows]


def _work_run(profile: str) -> Dict[str, Any]:
    """A bot's workstream as work_tool drives one (work_broker.Broker), on
    ``profile`` ("" for the launch profile): started with a turn that waits on
    an approval, the approval read and denied, a message sent after the turn,
    the next turn stopped, a hidden wake sent in. Its chat is left open."""
    work_broker = _conduit(".work_broker", "Broker")
    from hermes_constants import get_hermes_home

    home = get_hermes_home() / "profiles" / profile if profile else get_hermes_home()
    broker = work_broker.Broker(home)
    out: Dict[str, Any] = {"api": type(broker.api).__name__}
    # The settings work_tool passes: a worktree's folder, the bot's workstream
    # model, and Don't Ask's session-only approval bypass (turned off below).
    folder = home / "work-contract"
    folder.mkdir(parents=True, exist_ok=True)
    started = broker.start(title="W1 contract", prompt="Brief: RUN the job",
                           idempotency_key=f"contract-{time.time_ns()}", cwd=str(folder), yolo=False,
                           model={"model": "fake-model", "provider": "custom"})
    sid = out["session_id"] = started.session_id
    out["folder"] = str(folder)

    def until(what: str, check: Any) -> Any:
        deadline = time.monotonic() + WAIT_S
        while True:
            found = check()
            if found:
                return found
            if time.monotonic() > deadline:
                raise TimeoutError(f"{what} never happened")
            time.sleep(0.5)

    out["live_ids"] = sid in broker.live_session_ids()
    asked = until("the approval", lambda: broker.approvals(sid))
    out["approvals"] = asked
    out["answered"] = broker.answer_approval(sid, asked[0]["request_id"], "deny")
    until("the turn's end", lambda: not broker.live(sid)[1]["running"])
    out["idle_stop"] = broker.stop(sid)
    out["sent"] = broker.send(sid, "a long follow up", "after")
    until("the next turn", lambda: broker.live(sid)[1]["running"])
    # Stopped once its prompt is in the conversation: a stop that lands
    # before Hermes wrote it may leave the turn without it (notifier #1458).
    until("the follow-up's prompt stored", lambda: any("a long follow up" in text for text in _stored_users(home, sid)))
    out["stopped"] = broker.stop(sid)
    until("the stop", lambda: not broker.live(sid)[1]["running"])
    out["woke"] = broker.wake(sid, "WAKE a work update")
    # Don't Ask on and off again between turns: Hermes takes both.
    answers: List[Dict[str, Any]] = []

    def kept(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        answers.append(broker._dispatch(method, params))
        return answers[-1]

    broker._set_yolo(sid, True, kept)  # a refusal here is only logged, so its answer is checked
    out["bypass_on"] = answers[-1] if answers else None
    broker.end_bypass(sid)
    out["bypass_off"] = True
    import sqlite3

    db = sqlite3.connect(home / "state.db")
    try:
        row = db.execute("SELECT cwd, model FROM sessions WHERE id = ?", (sid,)).fetchone()
    finally:
        db.close()
    out["stored"] = {"cwd": row[0], "model": row[1]} if row else None
    return out


def _work_send(profile: str, session_id: str, text: str) -> Dict[str, Any]:
    """A message the broker sends a workstream someone else has open (the
    phone, the Webapp): sent after its turn, on the broker's own connection.
    It may wait behind a turn still running, so the caller watches the chat
    for it rather than this route for a turn's end."""
    work_broker = _conduit(".work_broker", "Broker")
    from hermes_constants import get_hermes_home

    home = get_hermes_home() / "profiles" / profile if profile else get_hermes_home()
    return {"sent": list(work_broker.Broker(home).send(session_id, text, "after"))}


def _quiet_turn(session_id: str, opening: str, joins: str, typed: str) -> Dict[str, Any]:
    """A workstream's turn that waits on an approval, with words steered into it meanwhile: ``opening`` and ``joins``
    are Conduit's, on record as what it sent there; ``typed`` is on no record, as a user's is."""
    import uuid

    work_broker, work_store = _conduit(".work_broker", "Broker"), _conduit(".work_store", "Store")
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    broker, store = work_broker.Broker(home), work_store.Store(home)
    work = store.by_session(session_id) or store.add("workstream", title="Quiet", goal="Wait", coordinator="bot", session_id=session_id)
    for text in filter(None, (opening, joins)):
        store.outbox_add(work.ref, "send", session_id, text)
    broker.send(session_id, opening, "after", submission_id="conduit-plugin-" + uuid.uuid4().hex)
    deadline = time.monotonic() + WAIT_S
    while not (asked := broker.approvals(session_id)):
        if time.monotonic() > deadline:
            raise TimeoutError("the approval never came")
        time.sleep(0.2)
    steered = [broker.send(session_id, text, "add")[0] for text in (typed, joins) if text]
    return {"steered": steered, "answered": broker.answer_approval(session_id, asked[0]["request_id"], "deny")}


def _work_shutdown_watch() -> Dict[str, Any]:
    """What work_tool asks once the session host is up: which host runs the
    workstreams here, and whether its stop can be told from a user's."""
    work_tool = _conduit(".work_tool", "_watch_shutdown")
    return {"on_gateway": work_tool._on_gateway(), "watched": work_tool._watch_shutdown(),
            "stopping": work_tool._is_shutting_down()}


def _pulse_send(chat_id: str) -> Dict[str, Any]:
    pulse_host = _conduit("pulse_host", "_send_on_authority")
    sent = pulse_host.send(chat_id, "PULSE check in", model={"provider": "custom", "model": "fake-model-2"})
    return {"available": pulse_host.available(), "ok": sent.ok, "status": sent.status, "detail": sent.detail}


# Hermes' own Bot Chat follow, held while a test runs the gateway without the plugin's wrapper on it.
_UNWRAPPED: List[Any] = []


def _bot_chat_desktop(on: bool) -> Dict[str, Any]:
    """Takes the plugin's wrapper off Hermes' Bot Chat follow (bot_chat_desktop), or puts it back: a test
    carries a Bot Chat over the way a gateway without the wrapper did."""
    from gateway import session_local_migration as migration

    flag = "__conduit_bot_chat_desktop__"
    current = migration.follow_bot_chat
    wrapped = bool(getattr(current, flag, False))
    if on and _UNWRAPPED and not wrapped:
        held = _UNWRAPPED.pop()
        # Only one its load still has on duty (notifier#1175): an unloaded load's would outlive it.
        holder = sys.modules.get("conduit_push_bot_chat_desktop")
        on_duty = [entry[1] for entry in getattr(holder, "wrappers", []) if isinstance(entry, tuple)]
        if held in on_duty:
            migration.follow_bot_chat = held
        elif on_duty:
            migration.follow_bot_chat = on_duty[-1]
    elif not on and wrapped:
        _UNWRAPPED.append(current)
        migration.follow_bot_chat = current.__wrapped__
    return {"wrapped": bool(getattr(migration.follow_bot_chat, flag, False))}


@router.get("/bot-chat-desktop")
async def bot_chat_desktop(on: int) -> Dict[str, Any]:
    return _bot_chat_desktop(bool(on))


@router.get("/session-api-turn")
async def session_api_turn() -> Dict[str, Any]:
    return await asyncio.to_thread(_session_api_turn)


@router.get("/session-api-start")
async def session_api_start() -> Dict[str, Any]:
    return await asyncio.to_thread(_session_api_start)


@router.get("/watch-call-turn")
async def watch_call_turn() -> Dict[str, Any]:
    return await asyncio.to_thread(_watch_call_turn)


@router.get("/work-run")
async def work_run(bot: str = "") -> Dict[str, Any]:
    return await asyncio.to_thread(_work_run, bot)


@router.get("/work-send")
async def work_send(session: str, text: str, bot: str = "") -> Dict[str, Any]:
    return await asyncio.to_thread(_work_send, bot, session, text)


@router.get("/quiet-turn")
async def quiet_turn(session: str, opening: str, joins: str = "", typed: str = "") -> Dict[str, Any]:
    return await asyncio.to_thread(_quiet_turn, session, opening, joins, typed)


@router.get("/work-shutdown-watch")
async def work_shutdown_watch() -> Dict[str, Any]:
    return await asyncio.to_thread(_work_shutdown_watch)


@router.get("/pulse-send")
async def pulse_send(chat_id: str) -> Dict[str, Any]:
    return await asyncio.to_thread(_pulse_send, chat_id)
