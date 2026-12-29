"""Bot workstreams' broker: starts, steers and stops a bot's work sessions
through Hermes' session API, in the process that hosts Conduit's chats
(designs/bot-mode-coordinator, C.1 and B).

Two rules come from how that API binds its client:

- ``server.dispatch(request, transport)`` binds the transport it's given for
  the call, and Hermes streams a session's events to whichever transport last
  bound it. A session the broker starts or reopens is bound to the broker's own
  transport, so none of its events reach the app's socket.
- A tool runs on a thread that already has the app's socket bound, and a
  session someone has open (the user in Conduit) is bound to theirs. Calling
  the method table from either would move the session's stream. So every call
  runs on a thread of its own: through ``dispatch`` with the broker's
  transport, or, for a session another client holds, straight through the
  method table with nothing bound, as Pulse sends its turns (pulse_host.py).

Only a process that already runs the session host has ``tui_gateway.server``
loaded. A plugin host process (``plugins.isolation: host``) doesn't, and the
broker says so instead of starting a second, private host.

A process whose gateway serves its own listener (the Webapp, and the
dashboard mounted on it, gateway_chats.py) runs the chats clients see on the
gateway's session authority. Its TUI gateway module may be loaded too (a
socket's handler imports it), but a session there is private to it: it holds
the chat, and the phone's resume through the authority is refused
(``runtime_coordination_required``). So there the broker runs workstreams
on the authority, through gateway_chats' session API: every request names
the bot's profile, since a gateway serving several profiles finds a sibling
profile's chat only by it, and each transport has a connection of its own,
so a session someone has open keeps their stream whatever the broker sends.
"""

from __future__ import annotations

import contextvars
import logging
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import hidden_silence

logger = logging.getLogger(__name__)

RPC_TIMEOUT_S = 30.0
# A redirect Hermes' agent refused between two requests goes again after this
# long: a tool or the next request takes it, or the turn has ended by then.
REDIRECT_RETRY_S = 0.3
REDIRECT_ATTEMPTS = 3
CALL_TIMEOUT_S = 45.0
# Hermes answers a submit another surface refused with this code, and says
# why in data.reason: SESSION_NOT_OWNED (another window holds the chat),
# SESSION_OWNER_BUSY (the window that holds it is mid-turn and sent nothing;
# send it again when the turn ends) or SESSION_OWNER_UNCONFIRMED (it may
# already be queued there, so it's never sent again). Issue 2522.
NOT_OWNED = 4090
OWNER_BUSY = "SESSION_OWNER_BUSY"
OWNER_UNCONFIRMED = "SESSION_OWNER_UNCONFIRMED"
# prompt.submit statuses that mean the wake went out (work_tool._send_wake counts the rest refused).
# "started" is the session authority's word for a turn that runs now.
WAKE_SENT = frozenset({"", "queued", "streaming", "accepted", "started"})
# prompt.submit statuses for a turn that runs now (the TUI gateway's, the authority's).
RUNNING_NOW = frozenset({"streaming", "started"})

UNAVAILABLE_HOST = ("Bot workstreams need the Hermes dashboard to run this bot's plugins in its own process. This "
                    "Hermes runs plugins in a separate plugin host (plugins.isolation: host), where there is no "
                    "session API to start work from, so they're off here.")
UNAVAILABLE_NO_API = ("Bot workstreams run next to the chats Conduit opens. This Hermes process has no session "
                      "API, so they're off here.")


class BrokerError(Exception):
    def __init__(self, message: str, code: Any = None, timed_out: bool = False, reason: str = "") -> None:
        super().__init__(message)
        self.code = code
        # The call gave up waiting while its thread ran on: what it asked
        # Hermes for may still happen.
        self.timed_out = timed_out
        # Hermes' data.reason, the refusal's machine-readable word.
        self.reason = reason
        # Raised while sending the words themselves (Broker.send), not while
        # reopening the session before them.
        self.submitted = False

    @property
    def not_owned(self) -> bool:
        """Another window holds the session. A 4090 with another reason
        isn't: Hermes words several refusals with that code."""
        if self.reason:
            return self.reason == "SESSION_NOT_OWNED"
        return self.code == NOT_OWNED or "SESSION_NOT_OWNED" in str(self)

    @property
    def owner_busy(self) -> bool:
        """The window that holds the session is mid-turn: nothing was sent."""
        return self.reason == OWNER_BUSY

    @property
    def uncertain(self) -> bool:
        """What was asked may still happen (a call that gave up waiting, or
        a send Hermes couldn't confirm), so it's never sent again."""
        return self.timed_out or self.reason == OWNER_UNCONFIRMED

    @property
    def unsupported(self) -> bool:
        message = str(self).lower()
        return self.code == -32601 or "method not found" in message or "unknown method" in message


@dataclass(frozen=True)
class Started:
    runtime_id: str
    session_id: str  # the stored id the registry keeps
    profile: str


def _authority_api() -> Any:
    """The session API over this process's gateway authority (gateway_chats.py), or None."""
    try:
        from . import gateway_chats
    except ImportError:  # loaded on its own (tests): no gateway here
        return None
    return gateway_chats.session_api()


def _gateway_runs_here() -> bool:
    return getattr(sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None) is not None


def takes_messages() -> bool:
    """Whether the gateway in this process has finished starting. Its session
    authority is there well before: until its loop runs it refuses every
    message, and then it first takes back the last process's jobs and turns.
    True where no gateway runs here, or an older one doesn't say."""
    gateway = getattr(sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None)
    if gateway is None or not hasattr(gateway, "_gateway_loop"):
        return True
    loop = gateway._gateway_loop
    closed = getattr(loop, "is_closed", None)
    return loop is not None and not (callable(closed) and closed()) and getattr(gateway, "_running", True) is not False


def _session_model(opened: Any) -> dict:
    """The model a reopened session is on, from the authority's snapshot or
    a resume's ``info``, or a live TUI session's agent: {"model",
    "provider", "reasoning_effort"}, each "" when unknown."""
    opened = opened if isinstance(opened, dict) else {}
    info = opened.get("info") if isinstance(opened.get("info"), dict) else {}
    agent = opened.get("agent")
    model = info.get("model") or getattr(agent, "model", "")
    provider = info.get("provider") or getattr(agent, "provider", "")
    effort = info.get("reasoning_effort")
    if effort is None:
        reasoning = getattr(agent, "reasoning_config", None)
        effort = ("none" if reasoning.get("enabled") is False else reasoning.get("effort", "")) \
            if isinstance(reasoning, dict) else ""
    return {"model": str(model or ""), "provider": str(provider or ""), "reasoning_effort": str(effort or "")}


def on_authority(api: Any) -> bool:
    return getattr(api, "serves_authority", False) is True


def server() -> Any:
    """Hermes' session API when this process hosts the chats, else None: the
    gateway's session authority where its listener runs here, else the
    dashboard's TUI gateway module."""
    authority = _authority_api()
    if authority is not None:
        return authority
    if _gateway_runs_here():
        # Never the listener's TUI registry, even when the authority can't be
        # reached: nobody else sees its chats, and it would hold them.
        return None
    module = sys.modules.get("tui_gateway.server")
    if module is None or not callable(getattr(module, "dispatch", None)):
        return None
    sessions = getattr(module, "_sessions", None)
    methods = getattr(module, "_methods", None)
    if sessions is None or not callable(getattr(sessions, "get", None)) or not isinstance(methods, dict):
        return None
    return module


def unavailable_reason() -> str:
    """Why the broker can't run here, or "" when it can."""
    if server() is not None:
        return ""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return UNAVAILABLE_HOST
    return UNAVAILABLE_NO_API


def profile_of(home: Path) -> str:
    """The profile a Hermes home is: profiles/<name>, else "default"."""
    home = Path(home)
    return home.name if home.parent.name == "profiles" and home.name else "default"


class _Transport:
    """The broker's end of the sessions it runs. Hermes writes their events
    here as it would to a socket; responses to the broker's own calls are
    picked out, the rest is dropped (the registry follows a session through
    the plugin's hooks, which see it whoever holds it). ``_closed`` is what
    Hermes' session reaper reads."""

    # Turns the broker sends are Conduit's (reply_sources.py), from no screen.
    conduit_client = "conduit"
    conduit_surface = "work"

    def __init__(self) -> None:
        self._closed = False
        self._lock = threading.Lock()
        self._waiters: dict[str, tuple[threading.Event, list]] = {}

    def write(self, obj: dict) -> bool:
        if self._closed:
            return False
        if isinstance(obj, dict) and "method" not in obj and isinstance(obj.get("id"), str):
            with self._lock:
                waiter = self._waiters.get(obj["id"])
            if waiter is not None:
                waiter[1].append(obj)
                waiter[0].set()
        return True

    def close(self) -> None:
        self._closed = True

    def expect(self, rid: str) -> tuple[threading.Event, list]:
        waiter = (threading.Event(), [])
        with self._lock:
            self._waiters[rid] = waiter
        return waiter

    def forget(self, rid: str) -> None:
        with self._lock:
            self._waiters.pop(rid, None)


_transport = _Transport()


def _on_own_thread(work: Callable[[], Any], timeout: float = CALL_TIMEOUT_S) -> Any:
    """Runs ``work`` on a new thread with no transport bound, and returns
    what it returned (or raises what it raised)."""
    out: list = []
    failed: list = []

    def run() -> None:
        try:
            transport_module = sys.modules.get("tui_gateway.transport")
            if transport_module is not None and hasattr(transport_module, "bind_transport"):
                transport_module.bind_transport(None)
            out.append(work())
        except BaseException as error:  # noqa: BLE001 — handed back to the caller
            failed.append(error)

    thread = threading.Thread(target=contextvars.Context().run, args=(run,), name="conduit-work-broker",
                              daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise BrokerError("Hermes didn't answer in time", timed_out=True)
    if failed:
        raise failed[0]
    return out[0] if out else None


def _answer(response: Any, method: str) -> dict:
    if not isinstance(response, dict):
        raise BrokerError(f"{method} gave no answer")
    error = response.get("error")
    if error:
        message = error.get("message") if isinstance(error, dict) else str(error)
        code = error.get("code") if isinstance(error, dict) else None
        data = error.get("data") if isinstance(error, dict) else None
        reason = data.get("reason") if isinstance(data, dict) else ""
        reason = reason if isinstance(reason, str) else ""
        # gateway_chats answers a call that ran out of time this way: it may
        # still have reached Hermes, as a timed-out TUI call may.
        timed_out = isinstance(message, str) and message.endswith("timed out; it may still have started")
        raise BrokerError(f"{message or method + ' failed'}{f' ({reason})' if reason else ''}"[:300], code=code,
                          timed_out=timed_out, reason=reason)
    result = response.get("result")
    return result if isinstance(result, dict) else {}


class Broker:
    """One bot's broker: its profile home decides which profile every
    session is made and reopened on, never the model."""

    def __init__(self, home: Path, api: Any = None) -> None:
        self.home = Path(home)
        self.profile = profile_of(self.home)
        self._api = api

    @property
    def api(self) -> Any:
        api = self._api if self._api is not None else server()
        if api is None:
            raise BrokerError(unavailable_reason() or UNAVAILABLE_NO_API)
        return api

    # Calls

    def _dispatch(self, method: str, params: dict, timeout: float = RPC_TIMEOUT_S) -> dict:
        api = self.api
        if on_authority(api):
            # Its sibling profile's chat is found only by the profile the request names.
            params = {**params, "profile": self.profile}

            def ask() -> Any:
                return api.dispatch({"jsonrpc": "2.0", "id": f"conduit-work-{uuid.uuid4().hex[:12]}",
                                     "method": method, "params": params}, _transport, timeout)

            return _answer(_on_own_thread(ask, timeout + 5), method)

        def call() -> Any:
            rid = f"conduit-work-{uuid.uuid4().hex[:12]}"
            done, box = _transport.expect(rid)
            try:
                response = api.dispatch({"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
                                        _transport)
                if response is None:
                    # A slow method answers from Hermes' worker pool.
                    if not done.wait(timeout):
                        raise BrokerError(f"{method} timed out", timed_out=True)
                    response = box[0]
                return response
            finally:
                _transport.forget(rid)

        return _answer(_on_own_thread(call, timeout + 5), method)

    def _unbound(self, method: str, params: dict) -> dict:
        if on_authority(self.api):
            # Each transport has its own connection there: nothing to keep unbound.
            return self._dispatch(method, params)
        methods = self.api._methods
        if method not in methods:
            raise BrokerError(f"unknown method {method}", code=-32601)
        return _answer(_on_own_thread(lambda: methods[method](f"conduit-work-{uuid.uuid4().hex[:12]}", params)),
                       method)

    def _profile_params(self) -> dict:
        return {"profile": self.profile} if self.profile != "default" else {}

    # Sessions

    def live(self, session_id: str) -> Optional[tuple[str, dict]]:
        """The live session (runtime id, record) for a stored id on this
        bot's profile, else None. On the authority the record is what its
        snapshot says (``running``), read through the broker's connection."""
        if not session_id:
            return None
        if on_authority(self.api):
            if session_id not in self._authority_session_ids():
                return None
            snapshot = self._snapshot(session_id)
            runtime_id = str(snapshot.get("session_id") or session_id)
            return runtime_id, {"session_key": str(snapshot.get("stored_session_id") or runtime_id),
                                "running": snapshot.get("running") is True, "transport": _transport}
        sessions = getattr(self.api, "_sessions", {})
        home = str(self.home)
        for runtime_id, record in list(sessions.items()):
            if not isinstance(record, dict) or record.get("_finalized"):
                continue
            if str(record.get("session_key") or "") != session_id:
                continue
            record_home = record.get("profile_home")
            if record_home and Path(str(record_home)).resolve() != self.home.resolve():
                continue
            if not record_home and self.profile != "default" and home:
                continue
            return runtime_id, record
        return None

    def _authority_session_ids(self) -> set[str]:
        from . import gateway_chats

        found = gateway_chats.authority_session_ids(self.home)
        if found is None:
            raise BrokerError(f"No session authority here serves {self.profile}")
        return found

    def _snapshot(self, session_id: str) -> dict:
        """The authority's snapshot of a chat (no transcript), opened on the
        broker's connection; it notes the chat's turn and open approvals."""
        return self._dispatch("session.resume", {"session_id": session_id, "omit_messages": True})

    def live_session_ids(self) -> set[str]:
        if on_authority(self.api):
            return self._authority_session_ids()
        sessions = getattr(self.api, "_sessions", {})
        return {str(record.get("session_key") or "") for record in list(sessions.values())
                if isinstance(record, dict) and not record.get("_finalized")}

    def start(self, *, title: str, prompt: str, idempotency_key: str, cwd: str = "",
              created: Optional[Callable[[str], None]] = None, yolo: Optional[bool] = None,
              model: Optional[dict] = None, separate_from: tuple[str, ...] = ()) -> Started:
        """A new hidden session on this bot's profile, with ``prompt`` as its
        first turn. ``created`` hears its stored id before the prompt goes in (or
        right after, when Hermes names it only then). ``yolo``: the session's
        own approval bypass, set before its first turn (None leaves it).
        ``model``: the session's own model (``model``, ``provider``,
        ``reasoning_effort``, as Hermes' per-session override keeps them, so
        a resume keeps it too; ``reasoning_effort`` alone for the profile's
        model at that level); None or {} for the profile's.
        Anything that fails once the session exists ends it again (its turn
        interrupted, the session closed), so no session runs outside the
        registry."""
        # On the authority, _dispatch names the profile and gateway_chats puts the
        # TUI gateway's shape (cols, source desktop, idempotency_key) in its own.
        params: dict[str, Any] = {"cols": 96, "source": "desktop", "title": title, "hidden": True,
                                  "idempotency_key": idempotency_key, **self._profile_params()}
        if cwd:
            params["cwd"] = cwd
        # A level alone keeps the profile's model at that level (Hermes' create_overrides).
        if model and (model.get("model") or model.get("reasoning_effort")):
            params.update({key: value for key, value in model.items()
                           if key in ("model", "provider", "reasoning_effort") and value})
        made = self._dispatch("session.create", params)
        runtime_id = made.get("session_id")
        if not isinstance(runtime_id, str) or not runtime_id:
            raise BrokerError("session.create gave no session")
        if separate_from:
            # A Pulse task must know its own chat before submission. Don't even
            # clean up an ambiguous id: it might name the busy chat itself.
            sid = made.get("stored_session_id") or self._stored_id(runtime_id)
            if (not isinstance(sid, str) or not sid or sid in separate_from or runtime_id in separate_from
                    or made.get("profile", self.profile) != self.profile):
                raise BrokerError("No separate session confirmed")
        try:
            landed = made.get("profile")
            if isinstance(landed, str) and landed and landed.lower() != self.profile.lower():
                raise BrokerError(f"Hermes put the session on {landed[:64]} instead of {self.profile}")
            stored = sid if separate_from else made.get("stored_session_id")
            stored = stored if isinstance(stored, str) and stored else self._stored_id(runtime_id)
            told = False
            if stored and created is not None:
                created(stored)
                told = True
            if yolo is not None:
                self._set_yolo(runtime_id, yolo, self._dispatch)
            hidden_silence.sent(stored or runtime_id, self.home)
            answer = self._dispatch("prompt.submit", {"session_id": runtime_id, "text": prompt})
            if separate_from and answer.get("status") not in (WAKE_SENT - {""}):
                raise BrokerError("Task submission unconfirmed")
            stored = stored or self._stored_id(runtime_id)
            if not stored:
                raise BrokerError("Hermes gave the session no stored id")
            if not told and created is not None:
                created(stored)  # known only now: a failure still ends the session
        except BaseException:
            self._end(runtime_id)
            raise
        return Started(runtime_id, stored, self.profile)

    def _stored_id(self, runtime_id: str) -> str:
        if on_authority(self.api):
            return runtime_id  # the authority names a chat by its stored id
        record = getattr(self.api, "_sessions", {}).get(runtime_id)
        return str(record.get("session_key") or "") if isinstance(record, dict) else ""

    def _end(self, runtime_id: str) -> None:
        """Best effort: a session the broker made but couldn't keep."""
        for method in ("session.interrupt", "session.close"):
            try:
                self._dispatch(method, {"session_id": runtime_id}, timeout=10)
            except Exception:  # noqa: BLE001 — the start's own failure is what gets reported
                pass

    def _open(self, session_id: str) -> tuple[str, str, bool, Optional[bool], dict]:
        """(runtime id, stored id at the lineage tip, whether another client
        holds it, whether its turn runs, what the reopen answered: the
        authority's snapshot, the resume's answer, or the live session's own
        record) for a session on this profile, reopening it if needed.
        Whether it runs is None when the reopen didn't say; send reads it
        then."""
        if on_authority(self.api):
            # Opened on the broker's own connection: nobody else's stream moves.
            # Its snapshot says whether it runs, so send takes no second one
            # (each opens a view and detaches the last, notifier #756).
            snapshot = self._snapshot(session_id)
            runtime_id = snapshot.get("session_id")
            if not isinstance(runtime_id, str) or not runtime_id:
                raise BrokerError("couldn't reopen the session")
            tip = snapshot.get("stored_session_id")
            return (runtime_id, tip if isinstance(tip, str) and tip else runtime_id, False,
                    snapshot.get("running") is True, snapshot)
        found = self.live(session_id)
        if found is not None:
            runtime_id, record = found
            return runtime_id, session_id, record.get("transport") not in (None, _transport), None, record
        resumed = self._dispatch("session.resume", {"session_id": session_id, "source": "desktop",
                                                    **self._profile_params()})
        runtime_id = resumed.get("session_id")
        if not isinstance(runtime_id, str) or not runtime_id:
            raise BrokerError("couldn't reopen the session")
        landed = (resumed.get("info") or {}).get("profile_name") if isinstance(resumed.get("info"), dict) else None
        if isinstance(landed, str) and landed and landed.lower() != self.profile.lower():
            self._end(runtime_id)
            raise BrokerError(f"the session reopened on {landed[:64]}, not {self.profile}")
        tip = resumed.get("stored_session_id")
        return runtime_id, tip if isinstance(tip, str) and tip else session_id, False, None, resumed

    def _follow_model(self, call: Callable[..., dict], runtime_id: str, opened: dict,
                      model_for: Callable[[dict], Optional[dict]],
                      model_set: Optional[Callable[[dict], None]]) -> None:
        """``send``'s model switch: what the session is on, read off its
        reopen, goes to ``model_for``; the model it names is put on the
        session as its own pick, as a user's switch in the chat would
        (``session.mutate`` on the authority, ``config.set model … --session``
        on the TUI gateway), with its level after it."""
        from . import pulse_host

        on = _session_model(opened)
        try:
            wanted = model_for(on)
        except Exception:  # noqa: BLE001 — the words still go, on the session's own model
            logger.warning("conduit_push: couldn't tell which model a workstream should run on", exc_info=True)
            return
        if not wanted or not wanted.get("model"):
            return
        name, provider = str(wanted["model"]), str(wanted.get("provider") or "")
        effort = str(wanted.get("reasoning_effort") or "")
        if not pulse_host.plain_flag_value(name) or (provider and not pulse_host.plain_flag_value(provider)):
            return
        switch = name != on["model"] or bool(provider and on["provider"] and provider != on["provider"])
        try:
            if switch:
                if on_authority(self.api):
                    self._pick_on_authority(call, runtime_id, opened, name, provider)
                else:
                    value = f"{name} --provider {provider} --session" if provider else f"{name} --session"
                    # The user picked it in Edit Bot > Work, so a price guard doesn't hold it back.
                    call("config.set", {"session_id": runtime_id, "key": "model", "value": value,
                                        "confirm_expensive_model": True, **self._profile_params()})
        except Exception:  # noqa: BLE001 — the words still go, on the session's own model
            logger.warning("conduit_push: couldn't put a workstream on %s; it stays on its own model", name,
                           exc_info=True)
            return
        # Kept once the model is on, before the level: a level that fails is tried again by a later send,
        # and the model it now runs is never taken for the user's own switch.
        # With no switch, only what the session itself is on: never a provider no switch put there.
        put = ({key: value for key, value in wanted.items() if key != "reasoning_effort"} if switch
               else {key: on[key] for key in ("model", "provider") if on.get(key)})
        if effort and effort != on["reasoning_effort"]:
            try:
                call("config.set", {"session_id": runtime_id, "key": "reasoning", "value": effort,
                                    **self._profile_params()})
            except Exception:  # noqa: BLE001 — the words still go, at the session's own level
                logger.warning("conduit_push: couldn't set a workstream's reasoning to %s", effort, exc_info=True)
            else:
                put["reasoning_effort"] = effort
        elif effort:
            put["reasoning_effort"] = effort
        if model_set is not None:
            model_set(put)

    def _pick_on_authority(self, call: Callable[..., dict], runtime_id: str, snapshot: dict, name: str,
                           provider: str) -> None:
        """A model pick on the authority: its ``model`` mutation, fenced by the
        chat's revision and generation, answered with the confirm token when
        Hermes asks first. Raises when it isn't taken."""
        payload: dict[str, Any] = {"model": name, **({"provider": provider} if provider else {})}
        for _ in range(2):
            answer = call("session.mutate", {"session_id": runtime_id, "request_id": uuid.uuid4().hex,
                                             "operation": "model", "payload": payload,
                                             "expected_revision": snapshot.get("revision"),
                                             "expected_generation": snapshot.get("execution_generation")})
            if answer.get("status") != "confirmation_required" or not answer.get("confirm"):
                if answer.get("status") not in (None, "applied", "noop", "ok"):
                    raise BrokerError(f"Hermes didn't take the model: {str(answer.get('status'))[:80]}")
                return
            payload = {**payload, "confirm": answer["confirm"]}
            # The confirmation moved the chat on: fenced by its revision now.
            snapshot = {**snapshot, **{key: answer[key] for key in ("revision", "execution_generation")
                                        if key in answer}}
        raise BrokerError(f"{name} wasn't confirmed")

    def send(self, session_id: str, text: str, how: str = "auto",
             yolo: Optional[bool] = None,
             model_for: Optional[Callable[[dict], Optional[dict]]] = None,
             model_set: Optional[Callable[[dict], None]] = None,
             compose: Optional[Callable[[str, bool], tuple[str, str, str]]] = None,
             submission_id: str = "", receipt: Optional[dict] = None) -> tuple[str, str]:
        """Words into a session: ``auto`` (running: redirect, idle: a new
        turn), ``add`` (steered into the running turn) or ``after`` (queued
        behind it). Returns (what Hermes did, the stored id at the tip):
        "started", "redirected", "steered" or "queued". ``yolo``: the
        session's own approval bypass, set before the words go in.
        ``model_for``: when the words start a turn (none is running), hears
        the model the session is on ({"model", "provider",
        "reasoning_effort"}, each "" when Hermes didn't say) and names the
        one to put it on first, or None to leave it; ``model_set``
        hears that model once Hermes took it. A switch Hermes refuses leaves
        the session's own model: the words still go. ``compose``: hears the
        runtime id and whether a turn runs just before the words go, and
        answers the (text, how) to send in place of the ones given, and the
        text for a turn of its own, when the running one doesn't take them.
        ``submission_id``: as ``wake_admission``'s. ``receipt``: filled with
        what Hermes answered the words' own turn (its ``admission_id``)."""
        runtime_id, tip, held, running, opened = self._open(session_id)
        call = self._unbound if held else self._dispatch
        if yolo is not None:
            self._set_yolo(runtime_id, yolo, call)
        if running is None:
            found = self.live(tip) or self.live(session_id)
            running = bool(found and found[1].get("running"))
        if model_for is not None and not running:
            # Only for words that start a turn: a running one keeps the model it runs on.
            self._follow_model(call, runtime_id, opened, model_for, model_set)
        hidden_silence.sent(tip, self.home)
        alone = text
        if compose is not None:
            text, how, alone = compose(runtime_id, bool(running))
        try:
            return self._send_words(call, runtime_id, tip, text, how, running, alone, submission_id, receipt)
        except BrokerError as error:
            # Only now did the words go out: a timeout from here on may
            # still have them queued, unlike one while reopening (issue 2522).
            error.submitted = True
            raise

    def _send_words(self, call: Callable[..., dict], runtime_id: str, tip: str, text: str, how: str,
                    running: bool, alone: str, submission_id: str = "",
                    receipt: Optional[dict] = None) -> tuple[str, str]:
        def own_turn() -> tuple[str, str]:
            submit = {"session_id": runtime_id, "text": alone, "queued": True}
            if submission_id and on_authority(self.api):
                submit["submission_id"] = submission_id  # an authority-only key (wake_admission)
            answer = call("prompt.submit", submit)
            if receipt is not None:
                receipt.update(answer)
            return ("started" if answer.get("status") in RUNNING_NOW else "queued"), tip

        if how == "after" or (running and how not in ("auto", "add")):
            return own_turn()
        if running and how == "add":
            try:
                answer = call("session.steer", {"session_id": runtime_id, "text": text})
                if str(answer.get("status") or "").lower() != "rejected":
                    return "steered", tip
                self._check_undelivered(answer)
            except BrokerError as error:
                if not error.unsupported:
                    raise
            # Couldn't add it to the turn: it goes after it, never redirecting it.
            return own_turn()
        if running:
            try:
                for attempt in range(REDIRECT_ATTEMPTS):
                    if attempt:
                        time.sleep(REDIRECT_RETRY_S)
                    answer = call("session.redirect", {"session_id": runtime_id, "text": text})
                    status = str(answer.get("status") or "")
                    # Only a live agent's refusal is worth another try.
                    if status != "rejected" or not self._check_undelivered(answer):
                        break
            except BrokerError as error:
                if not error.unsupported:
                    raise
                status = ""
            if status in ("redirected", "queued"):
                return status, tip
        return own_turn()

    def _check_undelivered(self, answer: dict) -> bool:
        """Raises unless a rejected steer or redirect is known not to have
        reached the turn. The authority can refuse one after delivering it:
        its ``delivered: false`` rules that out, and so does the agent that
        refused when it's Hermes' own loop (gateway_chats._AuthorityRefusal,
        notifier issue 2112). The TUI gateway's refusal, which carries none of
        the authority's fields, never did (as watch_jobs reads them). Answers
        whether a live agent refused it, so the turn may take it in a moment."""
        proof = getattr(answer, "_conduit_loop_refusal", None)
        if answer.get("delivered") is False or not (
                proof is not None or "execution_generation" in answer or "authority_epoch" in answer
                or answer.get("delivered") is True):
            return False
        if proof is True and answer.get("delivered") is not True and on_authority(self.api):
            return True
        raise BrokerError("Hermes couldn't say whether the running turn took the words", reason=OWNER_UNCONFIRMED)

    def end_bypass(self, session_id: str) -> None:
        """Turns a session's own approval bypass off between turns (the
        user turned approvals back on for workstreams), reopening it if it
        isn't live, so a turn started in it later asks again. Raises when
        Hermes didn't take it."""
        runtime_id, _, held, _, _ = self._open(session_id)
        self._set_yolo(runtime_id, False, self._unbound if held else self._dispatch)

    def _set_yolo(self, runtime_id: str, on: bool, call: Callable[[str, dict], dict]) -> None:
        """The session's own approval bypass (Hermes' per-session /yolo, kept
        on its row so a resume keeps it), never the process-wide one: the
        call always names the live session, and Hermes refuses a stale one
        instead of widening it. Turning it on can fail quietly (Hermes keeps
        asking, the safe side); turning it off can't."""
        if not runtime_id:
            raise BrokerError("no session to set approvals on")
        params = {"session_id": runtime_id, "key": "yolo", "value": "on" if on else "off", **self._profile_params()}
        if not on_authority(self.api):
            # The authority's session bypass is the one with no scope: there a
            # scope names the profile-wide switch (``global``) and refuses any other.
            params["scope"] = "session"
        try:
            call("config.set", params)
        except Exception as error:  # noqa: BLE001 — on: whatever went wrong, Hermes keeps asking
            # A Hermes without config.set never turned it on, so there's nothing to turn off.
            if not on and not (isinstance(error, BrokerError) and error.unsupported):
                raise
            logger.warning("conduit_push: couldn't turn %s approvals in a workstream%s", "off" if on else "on",
                           "; Hermes still asks" if on else "; Hermes never turned them off", exc_info=True)

    def stop(self, session_id: str) -> bool:
        """Interrupts the session's turn; False when it isn't running."""
        found = self.live(session_id)
        if found is None or not found[1].get("running"):
            return False
        runtime_id, record = found
        held = record.get("transport") not in (None, _transport)
        (self._unbound if held else self._dispatch)("session.interrupt", {"session_id": runtime_id})
        return True

    def approvals(self, session_id: str, fresh: bool = False) -> list[dict]:
        """The approvals a live session waits on (``approval.pending``), by
        its stored id; none when it isn't live. Read through the method
        table, so the client showing the chat keeps its stream. On the
        authority, what the broker's own view of the chat heard asked and not
        settled answers, unless ``fresh`` (an Approve tap reads the chat)."""
        if on_authority(self.api):
            if session_id not in self._authority_session_ids():
                return []
            seen = getattr(self.api, "seen_approvals", None)
            if not fresh and callable(seen):
                # The Work panel asks every poll for each row that waits: the
                # view answers without a snapshot on the gateway's loop (notifier #764).
                rows = seen(_transport, self.home, session_id)
                if rows is not None:
                    return rows
            # The snapshot lists the prompts still waiting (and notes them, so
            # answer_approval can name one, and the view answers next time).
            prompts = self._snapshot(session_id).get("prompts")
            return [{"request_id": prompt["prompt_id"], "command": prompt.get("command") or "",
                     "description": prompt.get("description") or ""}
                    for prompt in (prompts if isinstance(prompts, list) else [])
                    if isinstance(prompt, dict) and prompt.get("kind") == "approval"
                    and isinstance(prompt.get("prompt_id"), str)]
        found = self.live(session_id)
        if found is None:
            return []
        rows = self._unbound("approval.pending", {"session_id": found[0]}).get("approvals")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def answer_approval(self, session_id: str, request_id: str, choice: str) -> bool:
        """Answers one approval by its request id (``approval.respond``):
        never another one queued in the same session. False when it's no
        longer waiting."""
        found = self.live(session_id)
        if found is None or not request_id:
            return False
        answer = self._unbound("approval.respond", {"session_id": found[0], "choice": choice,
                                                    "request_id": request_id})
        return bool(answer.get("resolved"))

    def wake(self, chat_id: str, text: str) -> str:
        """A hidden, queued turn into this bot's Bot Chat, the way Pulse
        sends its turns: reopened through the method table with nothing
        bound, so the app keeps its stream. Hermes' status back."""
        return self.wake_admission(chat_id, text)[0]

    def wake_admission(self, chat_id: str, text: str, submission_id: str = "", *,
                       still_current: Optional[Callable[[], bool]] = None) -> tuple[str, str]:
        """``wake``, also answering the gateway admission id Hermes gave the
        queued turn ('' when it names none). ``submission_id``: the id the
        gateway's queue keeps this turn to across retries, as a request a
        call's chat passed on names it (notifier issue 1785); left out, the
        gateway mints a fresh one for each send. ``still_current`` is asked
        once the chat is open, right before the send: a no sends nothing,
        and neither does a chat that reopened as another."""
        from . import work_runtime, work_store
        if work_runtime.enabled(self.home):
            work_runtime.log_route(work_store.Store(self.home),'wake-admission',
                                   origin=sys._getframe(1).f_code.co_name,identity=work_runtime.token(text))
        authority = on_authority(self.api)
        methods = {"prompt.submit": None} if authority else self.api._methods
        found = None if authority else self.live(chat_id)
        if authority:
            # Viewed on the broker's own connection, so the app keeps its stream.
            resumed = self._snapshot(chat_id)
            runtime_id = str(resumed.get("session_id") or "")
            if not runtime_id:
                raise BrokerError("couldn't reopen the Bot Chat")
        elif found is not None:
            runtime_id = found[0]
        else:
            # Bounded, as the authority's snapshot is: Hermes checks only the
            # chat's tip against sessions.max_resume_messages, so a long Bot
            # Chat a restart closed still takes its wake (issue 2395).
            resumed = self._unbound("session.resume", {"session_id": chat_id, "source": "desktop",
                                                       "omit_messages": True, **self._profile_params()})
            runtime_id = str(resumed.get("session_id") or "")
            if not runtime_id:
                raise BrokerError("couldn't reopen the Bot Chat")
        if still_current is not None:
            if found is None:
                info = resumed.get("info") if isinstance(resumed.get("info"), dict) else {}
                landed = info.get("profile_name") or resumed.get("profile")
                if ((isinstance(landed, str) and landed and landed.lower() != self.profile.lower())
                        or (resumed.get("stored_session_id") or runtime_id) != chat_id):
                    raise BrokerError("the Bot Chat reopened as another chat")
            if not still_current():
                raise BrokerError("the work changed while its Bot Chat opened")
        if "prompt.submit" not in methods:
            raise BrokerError("unknown method prompt.submit", code=-32601)
        from . import turn_surface

        submit = {"session_id": runtime_id, "text": text, "display_kind": "hidden", "queued": True}
        if authority and submission_id:
            # Authority-only shape: its admission queue keeps the turn to one admission per submission id. The TUI
            # gateway's prompt.submit knows no submission_id, so it is sent only there (a retry of a turn it never
            # took goes out as a new one, which is what it is).
            submit["submission_id"] = submission_id
        # Its turn is the plugin's own, whichever client has the chat open.
        mark = turn_surface.expect_wake(text)
        try:
            answer = self._unbound("prompt.submit", submit)
            status = str(answer.get("status") or "")
        except BrokerError as error:
            # The submit itself was tried (not a reopen before it), so a timeout here leaves its outcome unknown.
            error.submitted = True
            # A submit that timed out may still queue the turn (its thread
            # runs on): the mark stays so that turn counts as the plugin's,
            # as gateway_chats keeps its surface line (notifier#659). It
            # goes only when the send is known not to have gone out.
            if not error.uncertain:
                turn_surface.discard_wake(text, mark)
            raise
        except BaseException:
            turn_surface.discard_wake(text, mark)
            raise
        if status not in WAKE_SENT:
            # Refused (as work_tool._send_wake counts it): no turn answers it.
            turn_surface.discard_wake(text, mark)
        return status, str(answer.get("admission_id") or "")
