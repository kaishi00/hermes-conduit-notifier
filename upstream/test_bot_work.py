"""Bot workstreams on a real Hermes (work_tool, work_broker;
designs/bot-mode-coordinator, acceptance tests 1, 4, 15 and 21).

Its own dashboard, because the coordinator needs a model: each profile gets a
fake OpenAI-compatible server (Hermes' own tests/fakes/fake_llm_provider.py)
whose model is named after the profile. The launch profile and a secondary
profile each have Bot workstreams on, and in each Bot Chat the coordinator
starts a workstream. The test checks Hermes' state, not the replies: the
registry row, the worker's session in that profile's own state.db, on that
profile's model, hidden, with none of its events on the app's socket, and the
work update that came back into the Bot Chat as a hidden turn. A second chat
on the profile, and a terminal call in the launch bot's Bot Chat (Only
Coordinates), are refused; the second bot (Quick Things Here) runs five steps
of a turn itself and hands the sixth on. The launch
profile's bot asks the secondary one (acceptance test 17): the ask arrives in
its Bot Chat as a hidden turn, it answers with work_reply, and the answer
comes back to the asking Bot Chat. Each workstream reports what it found with
work_progress, which lands in its bot's ledger and on the board in the work
update's turn (work_coord). Under ``plugins.isolation: host`` the tool
answers with the reason. After a restart, Hermes' own re-run of a crash-killed
workstream turn is retired (acceptance test 6), and a live sibling's marker kept.
Hermes' turn stopper, which a clean shutdown runs, is watched on both its
paths, and the gateway's stop where its listener runs the workstreams, so a
workstream either stops is recovered rather than taken for a user's stop.

A standalone dashboard now hands its chats to an on-demand gateway
(``dashboard.sessions: gateway``, Hermes' default): the socket is bound to the
launch home, so every request names the bot's profile the way Conduit does, and
a timeout prints that gateway's log and the bot's work book beside the
dashboard's own.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from conftest import (COPY_IGNORE, PLUGIN, PROFILE_CREATE_TIMEOUT_S, ROOT, TOKEN, _free_port, _hermes_bin,
                      once_the_gateway_is_up, own_host)

PROFILES = ("launch", "second")
# How many steps a turn tries in a Bot Chat: one past the quick budget
# (work_tool.QUICK_STEPS, 5).
STEPS_TRIED = 6
DONE_TIMEOUT_S = 180


def _hermes_dir() -> Path:
    return Path(_hermes_bin()).resolve().parents[2]


def _fake_llm() -> Any:
    source = _hermes_dir() / "tests" / "fakes" / "fake_llm_provider.py"
    if not source.is_file():
        pytest.skip(f"this Hermes has no {source.relative_to(_hermes_dir())}")
    spec = importlib.util.spec_from_file_location("hermes_fake_llm_provider", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _work_store() -> Any:
    if "conduit_work_store" in sys.modules:
        return sys.modules["conduit_work_store"]
    spec = importlib.util.spec_from_file_location("conduit_work_store", ROOT / "work_store.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _text_of(message: Dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def _call(fake: Any, tools: List[str], name: str, arguments: Dict[str, Any]) -> Any:
    # Hermes defers plugin tools behind its Tool Search bridge.
    if name in tools:
        return fake.ToolCall(name, arguments)
    return fake.ToolCall("tool_call", {"name": name, "arguments": arguments})


def _responder(fake: Any, profile: str):
    def respond(record: Dict[str, Any]) -> Any:
        body = record["body"]
        messages = body.get("messages") or []
        tools = [tool.get("function", {}).get("name") for tool in body.get("tools") or []]
        last = messages[-1] if messages else {}
        asked = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), -1)
        # The user's own ask only: the workstream the plugin hands the rest to,
        # and the work update after it, quote it.
        if _text_of(messages[asked] if asked >= 0 else {}).lstrip().startswith("PLEASE RUN MANY"):
            # One step after another in the same turn, past the quick budget.
            ran = sum(1 for m in messages[asked + 1:] if m.get("role") == "tool")
            if ran < STEPS_TRIED:
                return fake.ToolCall("terminal", {"command": f"echo quick-step-{ran}"})
        first = next((_text_of(m) for m in messages if m.get("role") == "user"), "")
        if "WORKER-TASK" in first:
            # A workstream: it reports what it found for its coordinator's
            # board (work_coord), then answers.
            if last.get("role") == "tool":
                return fake.Text(f"WORKER-OK from the {profile} model")
            return _call(fake, tools, "work_progress", {"found": f"FOUND-BY-{profile}"})
        if last.get("role") == "tool":
            return fake.Text(f"COORDINATOR-SAW on {profile}: {_text_of(last)[:800]}")
        user = next((_text_of(m) for m in reversed(messages) if m.get("role") == "user"), "")
        if "Work update from" in user and "answered your ask" in user:
            return fake.Text(f"ANSWER-SEEN on {profile}")
        asked = re.search(r'work_reply \{"ref": "(A\d+)"', user)
        if "Work update from" in user and "asks you" in user and asked:
            return _call(fake, tools, "work_reply", {"ref": asked.group(1), "text": f"ANSWER-FROM-{profile}"})
        if "Work update from your workstreams" in user and "A helper model that reads" in user:
            return fake.Text(f"FLAG-SEEN on {profile}")
        if "Work update from your workstreams" in user:
            return fake.Text(f"WAKE-SEEN on {profile}")
        if "PLEASE BEGIN OTHER" in user:
            return _call(fake, tools, "work_start", {"title": f"Billing export on {profile}",
                                                     "instructions": "WORKER-TASK: move the export"})
        if "PLEASE ASK" in user:
            return _call(fake, tools, "work_ask", {"bot": "second", "text": "ASK-TASK: what's two and two?"})
        if "PLEASE START" in user:
            return _call(fake, tools, "work_start", {"title": f"Probe on {profile}",
                                                     "instructions": "WORKER-TASK: answer briefly"})
        if "PLEASE RUN" in user:
            return fake.ToolCall("terminal", {"command": "echo coordinator-ran-this"})
        return fake.Text(f"plain answer on {profile}")
    return respond


def _helper(fake: Any, profile: str):
    """Hermes' helper calls (no tools): the watch's read (work_watch) flags
    the two workstreams; the rest get the fake's own stock answer."""
    def respond(record: Dict[str, Any]) -> Any:
        if "You watch one assistant's workstreams" in json.dumps(record["body"]):
            return fake.Text(json.dumps({"flag": True, "between": ["W1", "W2"], "why": f"WATCH-WHY-{profile}"}))
        return fake.Text("Fake summary of the earlier conversation.")
    return respond


def _write_profile(home: Path, base_url: str, profile: str, isolation: str, policy: str = "strict") -> None:
    path = home / "config.yaml"
    config = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
    config["model"] = {"provider": "custom", "base_url": base_url, "default": f"fake-{profile}",
                       "context_length": 128000}
    config.setdefault("agent", {})["api_max_retries"] = 1
    try:
        from hermes_cli.observability.shared_metrics_consent import OFFER_VERSION

        config["telemetry"] = {"shared_metrics": {"enabled": False, "send": False, "offer_version": OFFER_VERSION}}
    except ImportError:
        pass
    plugins = config.setdefault("plugins", {})
    plugins["enabled"] = [name for name in (plugins.get("enabled") or []) if name != PLUGIN] + [PLUGIN]
    if isolation:
        plugins["isolation"] = isolation
    path.write_text(yaml.safe_dump(config))
    env = home / ".env"
    lines = [line for line in (env.read_text().splitlines() if env.exists() else [])
             if not line.startswith("OPENAI_API_KEY=")]
    env.write_text("\n".join(lines + ["OPENAI_API_KEY=sk-fake-upstream"]) + "\n")
    (home / "plugins").mkdir(exist_ok=True)
    _work_store().Store(home).set_policy(policy)


class Run:
    def __init__(self, home: Path, servers: Dict[str, Any]) -> None:
        self.home = home
        self.servers = servers
        self.frames: List[Dict[str, Any]] = []
        self.chats: Dict[str, str] = {}
        self.stored: Dict[str, str] = {}
        self.others: Dict[str, str] = {}
        self.warm: List[str] = []

    def profile_home(self, profile: str) -> Path:
        return self.home if profile == "launch" else self.home / "profiles" / profile

    def completions(self, runtime_id: str) -> List[str]:
        return [((f.get("params") or {}).get("payload") or {}).get("text", "") for f in self.frames
                if f.get("method") == "event" and (f.get("params") or {}).get("type") == "message.complete"
                and (f.get("params") or {}).get("session_id") == runtime_id]

    def sessions(self, profile: str) -> List[Dict[str, Any]]:
        db = self.profile_home(profile) / "state.db"
        con = sqlite3.connect(db)
        try:
            columns = [row[1] for row in con.execute("PRAGMA table_info(sessions)")]
            wanted = [c for c in ("id", "title", "hidden", "model") if c in columns]
            return [dict(zip(wanted, row)) for row in con.execute(f"SELECT {', '.join(wanted)} FROM sessions")]
        finally:
            con.close()

    def messages(self, profile: str, session_id: str) -> List[Dict[str, Any]]:
        con = sqlite3.connect(self.profile_home(profile) / "state.db")
        try:
            columns = [row[1] for row in con.execute("PRAGMA table_info(messages)")]
            wanted = [c for c in ("role", "content", "display_kind") if c in columns]
            return [dict(zip(wanted, row)) for row in con.execute(
                f"SELECT {', '.join(wanted)} FROM messages WHERE session_id = ? ORDER BY id", (session_id,))]
        finally:
            con.close()


async def _drive(port: int, run: Run, script: List[tuple]) -> None:
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosedError

    async with connect(f"ws://127.0.0.1:{port}/api/ws?token={TOKEN}", open_timeout=30, max_size=None) as ws:
        pending: Dict[str, asyncio.Future] = {}
        counter = 0

        async def reader() -> None:
            try:
                async for raw in ws:
                    frame = json.loads(raw)
                    run.frames.append(frame)
                    if "id" in frame and "method" not in frame and frame["id"] in pending:
                        pending.pop(frame["id"]).set_result(frame)
            except ConnectionClosedError as error:
                # A call waiting on a closed socket fails with why it closed, not a timeout.
                for future in pending.values():
                    if not future.done():
                        future.set_exception(error)

        async def call(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal counter
            counter += 1
            key = f"test-{counter}"
            future = asyncio.get_running_loop().create_future()
            pending[key] = future
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": key, "method": method, "params": params}))
            return await asyncio.wait_for(future, 60)

        async def create_session(profile: str, params: Dict[str, Any]) -> Dict[str, Any]:
            response = await call("session.create", params)
            created = response.get("result")
            session_id = created.get("session_id") if isinstance(created, dict) else None
            if "error" in response or not isinstance(session_id, str) or not session_id:
                raise AssertionError(f"{profile} session.create failed for {params['title']!r}: {response!r}")
            return created

        def profile_params(profile: str) -> Dict[str, Any]:
            """How Conduit names the bot's profile on every request.

            A standalone dashboard now hands its chats to a gateway that serves
            the launch home's socket (`dashboard.sessions: gateway`); a chat on
            a secondary profile is found only by the profile its request names,
            so a prompt without one is answered by the launch authority, which
            doesn't hold that chat's subscription (permission_denied,
            field=subscription, detail=resume required). "launch" is this
            harness's name for the default home, not a Hermes profile name."""
            return {"profile": profile} if profile != "launch" else {}

        task = asyncio.create_task(reader())
        try:
            for profile in PROFILES[1:]:
                # The first session Hermes builds on a secondary profile after the
                # dashboard starts comes up without this plugin's work tools (seen
                # on the 2026-10-31 canary; the next one has them). A throwaway
                # session takes that first build, so the ones under test are
                # ordinary.
                warm = await create_session(profile, {"cols": 96, "source": "desktop", "title": "Warm-up",
                                                      **profile_params(profile)})
                run.warm.append(warm["session_id"])
                await asyncio.sleep(2)
            for profile in PROFILES:
                for title, into in (("Bot Chat", run.chats), (f"Another chat {profile}", run.others)):
                    params: Dict[str, Any] = {"cols": 96, "source": "desktop", "title": title,
                                              **profile_params(profile)}
                    created = await create_session(profile, params)
                    into[profile] = created["session_id"]
                    if title == "Bot Chat":
                        run.stored[profile] = created.get("stored_session_id", "")
            for profile, which, text, done in script:
                target = (run.chats if which == "chat" else run.others)[profile]
                before = len(run.completions(target))
                response = await call("prompt.submit", {"session_id": target, "text": text, **profile_params(profile)})
                if "error" in response:
                    raise AssertionError(f"{profile} {which} rejected {text!r}: {response['error']!r}")
                deadline = time.monotonic() + DONE_TIMEOUT_S
                while time.monotonic() < deadline:
                    if any(t.startswith(done) for t in run.completions(target)[before:]):
                        break
                    await asyncio.sleep(0.5)
                else:
                    replies = run.completions(target)[before:]
                    raise AssertionError(
                        f"{profile} {which} timed out after {text!r} waiting for {done!r}\n"
                        f"Prompt response: {response!r}\n"
                        f"Replies received ({len(replies)}): {repr(replies)[:800]}"
                    )
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def _focus_profile(message: str) -> str:
    """The profile a harness failure starts with (``launch chat timed out``,
    ``second session.create failed``), so its diagnostics are printed last."""
    return next((profile for profile in PROFILES if message.startswith(f"{profile} ")), "")


def _tail(path: Path, chars: int) -> str:
    try:
        return path.read_text(errors="replace")[-chars:]
    except OSError:
        return ""


def _plugin_lines(path: Path, limit: int = 20) -> List[str]:
    """The lines a failed start needs from one of Hermes' logs: the plugin's
    own words and the refusals around them, newest last."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    wanted = [line for line in lines
              if any(word in line.lower() for word in ("conduit", "work watch", "work update", "refused"))]
    return [line[-400:] for line in wanted[-limit:]]


def _where_it_went(run: Run, focus: str = "") -> str:
    """What a timed-out start needs to be read: the relayed gateway's log and
    each bot's work book.

    A standalone dashboard now runs its chats in a gateway process of its own
    (``dashboard.sessions: gateway``, Hermes' default): the turn, the plugin's
    watch and the authority's refusals are in that process's ``gateway.log``,
    which only the launch home has (secondary profiles are served by the same
    process, their own logs under their homes). The profile that timed out is
    printed last and the whole note kept under report.py's 3000-character
    window, so the reader sees the one that failed.
    """
    profiles = [profile for profile in PROFILES if profile != focus] + [focus if focus in PROFILES else ""]
    sections: List[str] = []
    gateway = _tail(run.home / "logs" / "gateway.log", 1600)
    for profile in profiles:
        if not profile:
            continue
        home = run.profile_home(profile)
        parts: List[str] = []
        for name in ("errors.log", "agent.log"):
            lines = _plugin_lines(home / "logs" / name, limit=12)
            if lines:
                parts.append(f"{profile} {name} (plugin lines):\n" + "\n".join(lines))
        try:
            store = _work_store().Store(home)
            events = store.ledger(limit=12)
            pending = store.outbox_pending()
            rows = store.list(limit=-1, include_closed=True)
            state = {"coordination": store.coordination(), "watch_at": store.get_meta("watch_at")}
        except Exception:  # noqa: BLE001 — a diagnostic never hides the failure
            events, pending, rows, state = [], [], [], {}
        if state:
            parts.append(f"{profile} work state: {state}")
        reads = sum(1 for record in run.servers[profile].requests
                    if "You watch one assistant's workstreams" in json.dumps(record.get("body") or {}))
        parts.append(f"{profile} watch helper requests: {reads}")
        if rows:
            parts.append(f"{profile} work rows:\n" + "\n".join(
                f"{row.ref} {row.kind} {row.status} coordinator={row.coordinator!r}" for row in rows))
        if events:
            parts.append(f"{profile} work ledger:\n" + "\n".join(
                f"{event['id']} {int(event['at'])} {event['ref']} {event['kind']} {event['who']}: "
                f"{str(event.get('text') or '')[:160]}" for event in events))
        if pending:
            parts.append(f"{profile} work updates never sent:\n" + "\n".join(
                f"{row.get('ref') or '-'} {row.get('kind')} {str(row.get('text') or '')[:160]}" for row in pending))
        sections.append("\n".join(parts))
    if gateway:
        # The one process log, ahead of the profiles' books (and inside the cap).
        sections.insert(0, f"gateway.log:\n{gateway}")
    return "\n".join(sections)[-2800:]


def _run_dashboard(tmp: Path, isolation: str, script: List[tuple],
                   policies: Optional[Dict[str, str]] = None) -> Run:
    fake = _fake_llm()
    hermes = _hermes_bin()
    home = tmp / "home"
    home.mkdir()
    # No default plugins: Hermes (v1.0+) installs them into a new home in the
    # background, and each install reloads the plugins, the gateway's too, over
    # a dozen times in the first minutes. A reload mid-script drops the tools of
    # the turn it lands in ("work_ask is not available") and may hold a create
    # past its wait (notifier#1587); neither is what this file tests. What a
    # reload does to a batched work update is tested in tests/test_work.py.
    env = {**os.environ, "HERMES_HOME": str(home), "HERMES_DASHBOARD_SESSION_TOKEN": TOKEN, "NO_COLOR": "1",
           "HERMES_DISABLE_LAZY_INSTALLS": "1", **own_host(home)}
    for profile in PROFILES[1:]:
        subprocess.run([hermes, "profile", "create", profile], env=env, check=True, capture_output=True,
                       timeout=PROFILE_CREATE_TIMEOUT_S)
    shutil.copytree(ROOT, home / "plugins" / PLUGIN, ignore=COPY_IGNORE)
    for profile in PROFILES[1:]:
        # A profile's turns load plugins from its own folder: the link the
        # plugin's own sweep (profile_copies) makes on a host that ran it once.
        (home / "profiles" / profile / "plugins").mkdir(exist_ok=True)
        (home / "profiles" / profile / "plugins" / PLUGIN).symlink_to(home / "plugins" / PLUGIN,
                                                                      target_is_directory=True)
    servers = {}
    for profile in PROFILES:
        server = fake.FakeLLMServer(_responder(fake, profile), default_text=f"default {profile}",
                                    aux=_helper(fake, profile))
        server.start()
        servers[profile] = server
        _write_profile(home if profile == "launch" else home / "profiles" / profile, server.base_url, profile,
                       isolation, (policies or {}).get(profile, "strict"))
    run = Run(home, servers)
    port = _free_port()
    log_path = tmp / "dashboard.log"
    with log_path.open("w") as log:
        proc = subprocess.Popen([hermes, "dashboard", "--no-open", "--skip-build", "--port", str(port)],
                                env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 150
            while True:
                if proc.poll() is not None:
                    raise RuntimeError(f"the dashboard exited ({proc.returncode}):\n{log_path.read_text()[-4000:]}")
                if time.monotonic() > deadline:
                    raise RuntimeError(f"the dashboard did not start:\n{log_path.read_text()[-4000:]}")
                try:
                    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/health",
                                                     headers={"X-Hermes-Session-Token": TOKEN})
                    with urllib.request.urlopen(request, timeout=5) as response:
                        if response.status == 200:
                            break
                except OSError:
                    pass
                time.sleep(0.5)
            asyncio.run(once_the_gateway_is_up(lambda: _drive(port, run, script)))
            time.sleep(1)
        except Exception as error:
            # report.py keeps the last 3000 characters of the pytest failure detail,
            # so the dashboard's own tail comes first and what the relayed gateway
            # and the plugin did comes last, with the profile that failed nearest it.
            error.add_note(f"Dashboard log tail:\n{_tail(log_path, 900)}")
            error.add_note(f"Where the chats and the plugin went:\n"
                           f"{_where_it_went(run, _focus_profile(str(error)))}")
            raise
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(20)
            for server in servers.values():
                server.stop()
            if os.environ.get("UPSTREAM_CONTRACT_LOG"):
                print(log_path.read_text()[-8000:])
    return run


def _requests(run: Run, profile: str) -> List[Dict[str, Any]]:
    return [record["body"] for record in run.servers[profile].requests]


@pytest.fixture(scope="module")
def coordinated(tmp_path_factory: pytest.TempPathFactory) -> Run:
    script = []
    for profile in PROFILES:
        script += [(profile, "chat", "PLEASE START a workstream", "WAKE-SEEN"),
                   (profile, "chat", "PLEASE RUN a command yourself", "COORDINATOR-SAW"),
                   (profile, "chat", "PLEASE RUN MANY commands yourself", "COORDINATOR-SAW"),
                   (profile, "other", "PLEASE START from another chat", "COORDINATOR-SAW")]
    script.append(("launch", "chat", "PLEASE ASK the second bot", "ANSWER-SEEN"))
    # Each profile keeps to its own setting: the launch bot only coordinates,
    # the second does quick things itself (Quick Things Here, the default).
    return _run_dashboard(tmp_path_factory.mktemp("bot-work"), "", script, {"second": "lookups"})


@pytest.mark.parametrize("profile", PROFILES)
def test_a_bot_chat_starts_a_workstream_on_its_own_profile(coordinated: Run, profile: str) -> None:
    rows = [row for row in _work_store().Store(coordinated.profile_home(profile)).list(include_closed=True)
            if row.kind == "workstream" and not _handed_off(row)]
    assert [(row.ref, row.kind) for row in rows] == [("W1", "workstream")], rows
    row = rows[0]
    assert row.coordinator == coordinated.stored[profile]
    assert row.status == "done" and row.last_result == f"WORKER-OK from the {profile} model", row
    sessions = {s["id"]: s for s in coordinated.sessions(profile)}
    worker = sessions.get(row.session_id)
    assert worker is not None, f"{row.session_id} isn't in {profile}'s state.db: {sorted(sessions)}"
    title = str(worker.get("title") or "")
    # A create on the session authority tags the title with its request id, so a
    # later workstream with the same title gets its own chat (issue 2521); the
    # workstream's own row keeps the untagged name.
    assert worker.get("hidden") in (1, True) and title.startswith(f"Probe on {profile}"), worker
    if "model" in worker:
        assert worker["model"] == f"fake-{profile}"
    other = "second" if profile == "launch" else "launch"
    assert row.session_id not in {s["id"] for s in coordinated.sessions(other)}


@pytest.mark.parametrize("profile", PROFILES)
def test_the_work_update_comes_back_as_a_hidden_turn(coordinated: Run, profile: str) -> None:
    assert any(t.startswith("WAKE-SEEN") for t in coordinated.completions(coordinated.chats[profile]))
    rows = coordinated.messages(profile, coordinated.stored[profile])
    wakes = [m for m in rows if m.get("role") == "user" and "Work update from your workstreams" in (m.get("content") or "")]
    assert wakes, rows
    assert all(m.get("display_kind") == "hidden" for m in wakes if "display_kind" in m)
    assert f"WORKER-OK from the {profile} model" in wakes[0]["content"]


@pytest.mark.parametrize("profile", PROFILES)
def test_what_a_workstream_reports_reaches_its_coordinators_board(coordinated: Run, profile: str) -> None:
    """Coordination (work_coord): a worker's work_progress, called in the
    workstream's own session, lands in that bot's ledger, and the work
    update's turn gets it on the board in its note, with leave to stay
    silent."""
    events = _work_store().Store(coordinated.profile_home(profile)).events("W1", kinds=("found",))
    assert [(event["who"], event["text"]) for event in events] == [("worker", f"FOUND-BY-{profile}")], events
    wakes = [body for body in _requests(coordinated, profile)
             if any(m.get("role") == "user" and "Work update from your workstreams" in _text_of(m)
                    for m in body.get("messages") or [])]
    assert wakes, "no work update reached the coordinator's model"
    seen = "\n".join(_text_of(m) for m in wakes[0]["messages"] if m.get("role") == "user")
    assert "it found" in seen and f"FOUND-BY-{profile}" in seen, seen[-3000:]
    assert "exactly [SILENT]" in seen


@pytest.fixture(scope="module")
def watched(tmp_path_factory: pytest.TempPathFactory) -> Run:
    script = []
    for profile in PROFILES:
        script += [(profile, "chat", "PLEASE START a workstream", "WAKE-SEEN"),
                   (profile, "chat", "PLEASE BEGIN OTHER work", "FLAG-SEEN")]
    return _run_dashboard(tmp_path_factory.mktemp("bot-work-watch"), "", script)


@pytest.mark.parametrize("profile", PROFILES)
def test_the_watch_reads_a_report_on_its_bots_model_and_tells_the_bot_chat(watched: Run, profile: str) -> None:
    """The watch (work_watch): a second workstream's report is read against
    the first by a helper model call, made off the turn's thread, that lands
    on that bot's own model; its flag is kept in that bot's ledger and
    reaches its Bot Chat as a work update. No workstream hears from it."""
    store = _work_store().Store(watched.profile_home(profile))
    # One read when the two reports came a moment apart, two when they didn't.
    flags = store.ledger(kinds=("flag",))
    assert flags and {(flag["who"], flag["text"]) for flag in flags} == {("watch", f"WATCH-WHY-{profile}")}, \
        store.ledger(limit=50)
    assert {flag["ref"] for flag in flags} <= {"W1", "W2"}
    reads = [body for body in _requests(watched, profile) if "You watch one assistant's workstreams" in json.dumps(body)]
    assert len(reads) == len(store.ledger(kinds=("watch",))) >= 1, len(reads)
    assert f"FOUND-BY-{profile}" in json.dumps(reads[0]) and "Billing export on" in json.dumps(reads[0])
    other = "second" if profile == "launch" else "launch"
    assert f"FOUND-BY-{other}" not in json.dumps(reads)
    assert not any("You watch one assistant's workstreams" in json.dumps(body) and f"FOUND-BY-{profile}" in json.dumps(body)
                   for body in _requests(watched, other))
    assert any(t.startswith("FLAG-SEEN") for t in watched.completions(watched.chats[profile]))
    told = [m for m in watched.messages(profile, watched.stored[profile])
            if m.get("role") == "user" and "A helper model that reads" in (m.get("content") or "")]
    assert told and f"WATCH-WHY-{profile}" in told[0]["content"], told
    assert all(m.get("display_kind") == "hidden" for m in told if "display_kind" in m)
    assert store.outbox_rows("W1", "send") == [] and store.outbox_rows("W2", "send") == []


def test_no_workstream_events_reach_the_apps_socket(coordinated: Run) -> None:
    mine = set(coordinated.chats.values()) | set(coordinated.others.values()) | set(coordinated.warm)
    foreign = {(f.get("params") or {}).get("session_id") for f in coordinated.frames
               if f.get("method") == "event" and (f.get("params") or {}).get("session_id") not in mine
               and (f.get("params") or {}).get("session_id")}
    assert foreign == set()


def _handed_off(row: Any) -> bool:
    """A workstream the plugin started for the rest of a quick turn."""
    return "PLEASE RUN MANY" in (row.goal or "")


def _tool_results(run: Run, profile: str) -> List[str]:
    return [m.get("content") or "" for m in run.messages(profile, run.stored[profile]) if m.get("role") == "tool"]


def test_a_coordinator_that_only_coordinates_keeps_to_its_policy(coordinated: Run) -> None:
    seen = [t for t in coordinated.completions(coordinated.chats["launch"]) if "PLEASE" not in t]
    refused = [t for t in seen if "don't run terminal yourself" in t]
    assert refused, seen
    assert not any("coordinator-ran-this" in t or "quick-step" in t for t in _tool_results(coordinated, "launch"))


def test_a_quick_coordinator_runs_a_few_steps_of_a_turn_itself(coordinated: Run) -> None:
    # Hermes names every tool call of a turn by the same turn id, which the
    # budget counts by: five of the turn's steps ran, and on the sixth the
    # plugin started a workstream for the rest itself, with the user's ask
    # and the steps already taken (Eric 2026-11-14).
    results = _tool_results(coordinated, "second")
    assert any("coordinator-ran-this" in t for t in results), results
    ran = [n for n in range(STEPS_TRIED) if any(f"quick-step-{n}" in t for t in results)]
    assert ran == list(range(STEPS_TRIED - 1)), results
    assert any("turning into longer work" in t and "the plugin started workstream" in t for t in results), results
    handed = [row for row in _work_store().Store(coordinated.profile_home("second")).list(include_closed=True)
              if row.kind == "workstream" and _handed_off(row)]
    assert len(handed) == 1 and "quick-step-4" in handed[0].goal, handed
    assert handed[0].coordinator == coordinated.stored["second"]


@pytest.mark.parametrize("profile", PROFILES)
def test_another_chat_on_the_profile_cant_start_work(coordinated: Run, profile: str) -> None:
    answers = coordinated.completions(coordinated.others[profile])
    assert any("only work in this bot's Bot Chat" in t for t in answers), answers
    rows = _work_store().Store(coordinated.profile_home(profile)).list(include_closed=True)
    assert len([row for row in rows if row.kind == "workstream" and not _handed_off(row)]) == 1


def test_one_bot_asks_another_and_the_answer_comes_back(coordinated: Run) -> None:
    asked = [row for row in _work_store().Store(coordinated.profile_home("launch")).list(include_closed=True)
             if row.kind == "ask_out"]
    took = [row for row in _work_store().Store(coordinated.profile_home("second")).list(include_closed=True)
            if row.kind == "ask_in"]
    assert len(asked) == 1 and len(took) == 1, (asked, took)
    assert asked[0].ask_id == took[0].ask_id
    assert took[0].status == "done" and asked[0].status == "done"
    assert asked[0].last_result == "ANSWER-FROM-second", asked[0]
    # The ask reached the second bot's Bot Chat as a hidden turn, and the
    # answer came back into the asking one, also hidden.
    theirs = coordinated.messages("second", coordinated.stored["second"])
    asks = [m for m in theirs if m.get("role") == "user" and "asks you" in (m.get("content") or "")]
    assert asks and all(m.get("display_kind") == "hidden" for m in asks if "display_kind" in m), theirs
    assert any(t.startswith("ANSWER-SEEN") for t in coordinated.completions(coordinated.chats["launch"]))
    mine = coordinated.messages("launch", coordinated.stored["launch"])
    answers = [m for m in mine if m.get("role") == "user" and "answered your ask" in (m.get("content") or "")]
    assert answers and "ANSWER-FROM-second" in answers[0]["content"]


@pytest.fixture(scope="module")
def isolated(tmp_path_factory: pytest.TempPathFactory) -> Run:
    script = [(profile, "chat", "PLEASE START a workstream", "COORDINATOR-SAW") for profile in PROFILES]
    return _run_dashboard(tmp_path_factory.mktemp("bot-work-isolated"), "host", script)


@pytest.mark.parametrize("profile", PROFILES)
def test_a_plugin_host_answers_with_the_reason(isolated: Run, profile: str) -> None:
    answers = isolated.completions(isolated.chats[profile])
    assert any("plugins.isolation: host" in t for t in answers), answers
    rows = _work_store().Store(isolated.profile_home(profile)).list(include_closed=True)
    assert rows == []


RETIRE_PROBE = r"""
import importlib.util, json, os, sys
from pathlib import Path

root, home = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules["conduit_push"] = package
spec.loader.exec_module(package)
from conduit_push import work_tool
from tui_gateway.turn_marker import read_turn_marker, record_turn_start

record_turn_start(home, "crashed", "do the work")
record_turn_start(home, "sibling", "a turn another process is running")
path = home / "desktop" / "interrupted_turns.json"
markers = json.loads(path.read_text())
markers["crashed"]["writer_pid"] = 2 ** 22 + 12345  # a process that's gone
markers["sibling"]["writer_pid"] = os.getppid()  # one that's alive
markers["sibling"].pop("writer_start_time", None)
path.write_text(json.dumps(markers))
for session_key in ("crashed", "sibling"):
    work_tool._retire_auto_continue(home, session_key)
print(json.dumps({key: read_turn_marker(home, key) is not None for key in ("crashed", "sibling")}))
"""


def test_a_restart_retires_hermes_own_rerun_of_a_workstream_turn(tmp_path: Path) -> None:
    """Recovery after a restart (C.7) decides from the journal, so Hermes'
    auto-continue marker for a crash-killed workstream turn goes; a marker
    a live sibling process wrote stays, as Hermes' own resume leaves it."""
    home = tmp_path / "home"
    home.mkdir()
    python = Path(_hermes_bin()).with_name("python")
    done = subprocess.run([str(python), "-c", RETIRE_PROBE, str(ROOT), str(home)], capture_output=True, text=True,
                          timeout=120, env={**os.environ, "HERMES_HOME": str(home)}, cwd=str(tmp_path))
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == {"crashed": False, "sibling": True}


SHUTDOWN_PROBE = r"""
import importlib.util, json, signal, sys
from pathlib import Path

root, out = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules["conduit_push"] = package
spec.loader.exec_module(package)
from conduit_push import work_tool
from tui_gateway import server, session_reaper  # the server takes over stdout, so the result goes to a file

seen = {"watched": work_tool._watch_shutdown()}
# The SIGTERM path: Hermes' handler stops the turns, then hands over to the
# handler it chained (uvicorn's); a no-op stands in for it here.
session_reaper._exit_flush_prev_handlers[signal.SIGTERM] = lambda signum, frame: None
session_reaper._handle_exit_flush_signal(signal.SIGTERM, None)
seen["sigterm"] = work_tool._shutting_down.is_set()
work_tool._shutting_down.clear()
server._shutdown_sessions()  # the exit path (atexit)
seen["exit"] = work_tool._shutting_down.is_set()
out.write_text(json.dumps(seen))
"""


def test_a_clean_shutdown_is_told_from_a_users_stop(tmp_path: Path) -> None:
    """Hermes interrupts every running turn on its way out, and those turns
    end as a user's stop does. The plugin watches the turn stopper on the
    SIGTERM path and the exit path, so a workstream a clean restart stops is
    left for the next process's recovery."""
    home = tmp_path / "home"
    home.mkdir()
    python = Path(_hermes_bin()).with_name("python")
    out = tmp_path / "seen.json"
    done = subprocess.run([str(python), "-c", SHUTDOWN_PROBE, str(ROOT), str(out)], capture_output=True, text=True,
                          timeout=120, env={**os.environ, "HERMES_HOME": str(home)}, cwd=str(tmp_path))
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    assert json.loads(out.read_text()) == {"watched": True, "sigterm": True, "exit": True}


GATEWAY_STOP_PROBE = r"""
import asyncio, importlib.util, json, sys
from pathlib import Path

root, out = Path(sys.argv[1]), Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules["conduit_push"] = package
spec.loader.exec_module(package)
from conduit_push import work_tool
from gateway import run_api
from gateway.run import GatewayRunner

# Hermes' own shutdown tests build a bare runner the same way. Its teardown
# (_stop_impl) is the gateway's real exit, so a no-op stands in for it: what's
# checked is what stop() leaves on the runner, which the plugin reads.
GatewayRunner._stop_impl = lambda self: asyncio.sleep(0)
gateway = object.__new__(GatewayRunner)
run_api._ACTIVE_RUNNER = gateway
seen = {"watched": work_tool._watch_gateway(), "before": work_tool._is_shutting_down()}
run_api._ACTIVE_RUNNER = None  # the gateway lets go of its runner before the last turn unwinds
asyncio.run(gateway.stop())
seen["stopping"] = work_tool._is_shutting_down()
out.write_text(json.dumps(seen))
"""


def test_a_gateway_shutdown_is_told_from_a_users_stop(tmp_path: Path) -> None:
    """Where the gateway's listener runs, workstreams are its session
    authority's turns, and the gateway's stop() interrupts them, not the
    dashboard's turn stopper (which a gateway process may never load: Hermes
    v0.23.3 on a separate gateway unit). The plugin reads the stop off the
    gateway's runner, kept from before the gateway lets go of it."""
    home = tmp_path / "home"
    home.mkdir()
    python = Path(_hermes_bin()).with_name("python")
    out = tmp_path / "seen.json"
    done = subprocess.run([str(python), "-c", GATEWAY_STOP_PROBE, str(ROOT), str(out)], capture_output=True,
                          text=True, timeout=120, env={**os.environ, "HERMES_HOME": str(home)}, cwd=str(tmp_path))
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    assert json.loads(out.read_text()) == {"watched": True, "before": False, "stopping": True}


YOLO_PROBE = r"""
import importlib.util, json, os, sys
from pathlib import Path

root, home, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules["conduit_push"] = package
spec.loader.exec_module(package)
from conduit_push import work_broker
from tools import approval
from tui_gateway import server  # the server takes over stdout, so the result goes to a file

server._sessions["rt-work"] = {"session_key": "s-work", "agent": None}
server._sessions["rt-chat"] = {"session_key": "s-chat", "agent": None}
broker = work_broker.Broker(home, server)
seen = {}
broker._set_yolo("rt-work", True, broker._unbound)
seen["on"] = [approval.is_session_yolo_enabled("s-work"), approval.is_session_yolo_enabled("s-chat"),
              os.environ.get("HERMES_YOLO_MODE")]
broker._set_yolo("rt-work", False, broker._unbound)
seen["off"] = approval.is_session_yolo_enabled("s-work")
try:
    broker._set_yolo("rt-gone", False, broker._unbound)
    seen["gone"] = "accepted"
except work_broker.BrokerError:
    seen["gone"] = "refused"
seen["process"] = os.environ.get("HERMES_YOLO_MODE")
out.write_text(json.dumps(seen))
"""


def test_dont_ask_turns_approvals_off_in_one_session_only(tmp_path: Path) -> None:
    """Edit Bot > Work's Don't Ask (M3): the broker's session-scoped
    config.set yolo turns Hermes' approvals off in the named workstream's
    session only, never another chat's or the process's, turns them back on,
    and is refused for a session Hermes no longer holds rather than widened
    to the whole process."""
    home = tmp_path / "home"
    home.mkdir()
    python = Path(_hermes_bin()).with_name("python")
    out = tmp_path / "seen.json"
    done = subprocess.run([str(python), "-c", YOLO_PROBE, str(ROOT), str(home), str(out)], capture_output=True,
                          text=True, timeout=120, env={**os.environ, "HERMES_HOME": str(home)}, cwd=str(tmp_path))
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    assert json.loads(out.read_text()) == {
        "on": [True, False, None], "off": False, "gone": "refused", "process": None}


WORKTREE_PROBE = r"""
import importlib.util, json, os, subprocess, sys
from pathlib import Path

root, repo, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules["conduit_push"] = package
spec.loader.exec_module(package)
from conduit_push import work_trees

seen = {"repo": work_trees.repo_root(str(repo / "src")) == str(repo.resolve())}
info = work_trees.create(str(repo / "src"), work_trees.name_for("second", "W3", "abc123"))
path = Path(info["path"])
branches = subprocess.run(["git", "branch", "--list", info["branch"]], cwd=repo, capture_output=True, text=True)
seen["made"] = [path.is_dir(), path.parent.name == ".worktrees", bool(branches.stdout.strip())]
seen["clean"] = work_trees.tidy(info).get("pruned") is True and not path.exists()
seen["back"] = work_trees.restore(info) and path.is_dir()
(path / "new.txt").write_text("work")
kept = work_trees.tidy(info)
seen["kept"] = [kept.get("pruned"), kept.get("dirty"), path.is_dir()]
try:
    work_trees.create(str(repo.parent), "nope")
    seen["outside"] = "made"
except work_trees.WorktreeError as error:
    seen["outside"] = str(error) == work_trees.NOT_A_REPO
out.write_text(json.dumps(seen))
"""


def test_a_workstreams_worktree_is_hermes_own(tmp_path: Path) -> None:
    """M4: a coding workstream's worktree is made with Hermes' own subagent
    worktree code (agent/subagents/worktree.py, tools/subagent_worktree.py before
    0.23.6) on its own branch, removed on
    resolve only when it holds nothing, made again at the same path when
    the workstream is sent words again, and refused outside a repository."""
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    git = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    (repo / "src" / "a.txt").write_text("a")
    for argv in (["git", "init", "-q"], ["git", "add", "."], ["git", "commit", "-qm", "first"]):
        subprocess.run(argv, cwd=repo, check=True, env=git, capture_output=True)
    python = Path(_hermes_bin()).with_name("python")
    out = tmp_path / "seen.json"
    done = subprocess.run([str(python), "-c", WORKTREE_PROBE, str(ROOT), str(repo), str(out)], capture_output=True,
                          text=True, timeout=120, env={**git, "HERMES_HOME": str(home)}, cwd=str(tmp_path))
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    assert json.loads(out.read_text()) == {
        "repo": True, "made": [True, True, True], "clean": True, "back": True, "kept": [False, True, True],
        "outside": True}


MODEL_PROBE = r"""
import importlib.util, json, sys
from pathlib import Path

root, home, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules["conduit_push"] = package
spec.loader.exec_module(package)
from conduit_push import work_models

import hermes_cli.model_switch as model_switch

handed, real = [], model_switch.switch_model


def spy(model, *args, **kwargs):
    handed.append([model, kwargs.get("explicit_provider")])
    return real(model, *args, **kwargs)


model_switch.switch_model = spy
seen = {}
cases = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {
    "declared": {"model": "fake-big", "reasoning_effort": "high"},
    "prefixed": {"model": "custom:fake:fake-big"},
    "unknown_provider": {"model": "fake-big", "provider": "no-such-provider"}}
for name, asked in cases.items():
    try:
        seen[name] = work_models.check(home, "default", asked)
    except work_models.Refused as error:
        seen[name] = "refused: " + str(error)
seen["handed"] = handed
out.write_text(json.dumps(seen))
"""


def test_a_model_the_bot_names_is_checked_as_hermes_model_command_checks_it(tmp_path: Path) -> None:
    """Issue 2788: work_start's model goes through Hermes' own /model resolver
    (hermes_cli.model_switch.switch_model) in the bot's profile: a model its
    provider declares comes back with that provider, a leading provider name is
    taken apart as /model's --provider, and a provider Hermes doesn't have
    refuses the start with Hermes' reason. Nothing reaches a network."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "model:\n  default: fake-default\n  provider: custom:fake\n"
        "custom_providers:\n  - name: fake\n    base_url: http://127.0.0.1:9/v1\n    api_key: x\n"
        "    models:\n      fake-default: {}\n      fake-big: {}\n")
    python = Path(_hermes_bin()).with_name("python")
    out = tmp_path / "seen.json"
    done = subprocess.run([str(python), "-c", MODEL_PROBE, str(ROOT), str(home), str(out)], capture_output=True,
                          text=True, timeout=120, env={**os.environ, "HERMES_HOME": str(home)}, cwd=str(tmp_path))
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    seen = json.loads(out.read_text())
    assert seen["declared"] == {"model": "fake-big", "provider": "custom:fake", "reasoning_effort": "high"}
    assert seen["prefixed"] == {"model": "fake-big", "provider": "custom:fake"}
    assert seen["unknown_provider"].startswith("refused: Hermes can't run fake-big here: ")
    assert "no-such-provider" in seen["unknown_provider"]


BOT_CHAT_MODEL_PROBE = r"""
import asyncio, importlib.util, json, sys
from pathlib import Path
from types import SimpleNamespace

root, home, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
spec = importlib.util.spec_from_file_location("conduit_push", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules["conduit_push"] = package
spec.loader.exec_module(package)
from conduit_push import gateway_chats, work_models

from gateway import run, run_api
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_authority import SessionAuthority
from gateway.session_controls import AuthorityConnection
from persistence_assembly import open_persistence, profile_scope

run._hermes_home = home


def profile(model):
    (home / "config.yaml").write_text(json.dumps({
        "model": {"default": model, "provider": "custom:fake"},
        "custom_providers": [{"name": "fake", "base_url": "http://127.0.0.1:9/v1", "api_key": "x",
                              "models": {"fake-default": {}, "fake-big": {}, "fake-other": {}}}]}))


async def main():
    profile("fake-default")
    store = SessionStore(home / "sessions", GatewayConfig())
    db = store.persistence
    runner = SimpleNamespace(session_store=store, _session_db=db, adapters={}, _draining=False,
                             _evict_cached_agent=lambda route: None, _cached_agent_for=lambda route: None,
                             _handle_message=None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    handle = open_persistence(profile_scope(home=db.scope.profile_dir))
    authority = SessionAuthority(runner, profile_id=str(home), instance_id="owner", persistence=handle,
                                 epoch=db.runtime.begin_epoch(instance_id="owner"))
    runner.session_authority = authority
    run_api._ACTIVE_RUNNER = runner  # as the gateway's listener has it: the plugin finds the authority by it
    owner = AuthorityConnection(authority, object(), {"user_id": "human"})
    seen = {}

    async def create(rid, **extra):
        response = await owner.dispatch({"id": rid, "method": "session.create", "params": dict(
            request_id=rid, source="gui", cwd=str(home), toolsets=[], follow_profile_config=True, **extra)})
        assert "result" in response, response
        return response["result"]["session_id"]

    def read(sid):  # off the gateway's loop, as a tool's call is
        return asyncio.to_thread(work_models.bot_chat, home, "default", sid)

    try:
        follows = await create("follows")
        picked = await create("picked", model="fake-big")
        seen["follows"] = await read(follows)
        seen["picked"] = await read(picked)
        seen["route"] = await asyncio.to_thread(gateway_chats.chat_model, picked)
        profile("fake-other")  # the profile's model moved after the pick: Hermes drops the pick
        seen["superseded"] = await read(picked)
        seen["not_open"] = await asyncio.to_thread(gateway_chats.chat_model, "no-such-chat")
    finally:
        await owner.close()
        store.close_all_db_handles()
        handle.close()
    out.write_text(json.dumps(seen))


asyncio.run(main())
"""


def test_same_as_bot_chat_reads_a_bot_chats_pick_off_its_session_authority(tmp_path: Path) -> None:
    """Eric 2026-12-09: with the Workstream Model on Same as Bot Chat, a Bot
    Chat switched to another model still started its workstreams on the bot's
    default. Where the gateway's session authority hosts the chat (the Webapp,
    and a dashboard handing its chats to a gateway), a pick is kept in the
    session's policy, held while the profile still names the model the pick
    left, and the stored row the plugin read said the chat followed its
    profile. A real authority, session.create and profile config: a chat with
    a pick names it, one following its profile names nothing, and a pick the
    profile's own change superseded names nothing, as Hermes runs them."""
    home = tmp_path / "home"
    home.mkdir()
    python = Path(_hermes_bin()).with_name("python")
    out = tmp_path / "seen.json"
    done = subprocess.run([str(python), "-c", BOT_CHAT_MODEL_PROBE, str(ROOT), str(home), str(out)],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "HERMES_HOME": str(home)},
                          cwd=str(tmp_path))
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    seen = json.loads(out.read_text())
    assert seen["picked"] == {"model": "fake-big", "provider": "custom:fake"}
    assert seen["route"]["own"] is True and seen["route"]["model"] == "fake-big"
    assert seen["follows"] == {} and seen["superseded"] == {} and seen["not_open"] is None


def test_on_an_aggregator_a_vendor_colon_name_is_hermes_slug_not_a_provider_switch(tmp_path: Path) -> None:
    """Notifier issue 1055: on an aggregator profile Hermes' /model reads
    ``vendor:model`` as the slug ``vendor/model`` on that same provider
    (_convert_vendor_colon_slug), so work_start's check hands the name over
    whole: Hermes' own is_aggregator and provider resolver say so here. Taken
    apart as a provider, the name was refused for the vendor's own key. A
    provider before a slug, and the aggregator's own name, are still taken
    apart. What Hermes answers for the whole name depends on its catalog, so
    only the handoff and the absence of the vendor-key refusal are checked."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  default: anthropic/claude-sonnet-4.6\n  provider: openrouter\n")
    python = Path(_hermes_bin()).with_name("python")
    out = tmp_path / "seen.json"
    cases = {"legacy": {"model": "anthropic:claude-sonnet-4.6"}, "variant": {"model": "deepseek:deepseek-r1:free"},
             "slash": {"model": "anthropic/claude-sonnet-4.6"},
             "own": {"model": "openrouter:anthropic/claude-sonnet-4.6"}}
    env = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
    done = subprocess.run([str(python), "-c", MODEL_PROBE, str(ROOT), str(home), str(out), json.dumps(cases)],
                          capture_output=True, text=True, timeout=120, cwd=str(tmp_path),
                          env={**env, "HERMES_HOME": str(home), "OPENROUTER_API_KEY": "sk-or-not-a-key"})
    assert done.returncode == 0 and out.is_file(), done.stderr[-2000:]
    seen = json.loads(out.read_text())
    assert seen["handed"] == [["anthropic:claude-sonnet-4.6", ""], ["deepseek:deepseek-r1:free", ""],
                              ["anthropic/claude-sonnet-4.6", ""], ["anthropic/claude-sonnet-4.6", "openrouter"]]
    for name in ("legacy", "variant"):
        assert "is not connected" not in str(seen[name]), seen[name]
        if isinstance(seen[name], dict):
            assert seen[name]["provider"] == "openrouter" and "/" in seen[name]["model"], seen[name]


@pytest.mark.parametrize("method, outcome, expected, submitted_prompts", [
    ("prompt.submit", {"result": {}}, "launch.*first turn.*FIRST-REPLY", ["first turn"]),
    ("prompt.submit", {"error": {"code": 4001, "message": "permission_denied"}},
     "launch.*rejected.*first turn.*permission_denied", ["first turn"]),
    ("session.create", {"error": {"code": 4001, "message": "permission_denied"}},
     "second session.create failed.*Warm-up.*permission_denied", []),
    ("session.create", {"result": {}}, "second session.create failed.*Warm-up", []),
])
def test_the_driver_stops_at_the_first_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               method: str, outcome: Dict[str, Any], expected: str,
                                               submitted_prompts: List[str]) -> None:
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosedError

    monkeypatch.setattr(sys.modules[__name__], "DONE_TIMEOUT_S", 0)
    submitted: List[str] = []

    async def reply(ws: Any) -> None:
        with contextlib.suppress(ConnectionClosedError):
            async for raw in ws:
                request = json.loads(raw)
                response: Dict[str, Any] = {"id": request["id"], "result": {"session_id": request["id"]}}
                if request["method"] == "prompt.submit":
                    submitted.append(request["params"]["text"])
                if request["method"] == method:
                    response = {"id": request["id"], **outcome}
                await ws.send(json.dumps(response))

    async def drive() -> None:
        async with serve(reply, "127.0.0.1", 0) as server:
            script = [("launch", "chat", "first turn", "FIRST-REPLY"),
                      ("launch", "chat", "second turn", "SECOND-REPLY")]
            await _drive(server.sockets[0].getsockname()[1], Run(tmp_path, {}), script)

    with pytest.raises(AssertionError, match=expected):
        asyncio.run(drive())
    assert submitted == submitted_prompts



def test_the_driver_waits_out_a_gateway_still_starting(tmp_path: Path) -> None:
    from websockets.asyncio.server import serve

    dials: List[int] = []

    async def reply(ws: Any) -> None:
        dials.append(1)
        async for raw in ws:
            if len(dials) == 1:
                await ws.close(4513, "gateway_unavailable: gateway_starting:deadline")
                return
            key = json.loads(raw)["id"]
            await ws.send(json.dumps({"id": key, "result": {"session_id": key}}))

    async def drive() -> Run:
        run = Run(tmp_path, {})
        async with serve(reply, "127.0.0.1", 0) as server:
            await once_the_gateway_is_up(lambda: _drive(server.sockets[0].getsockname()[1], run, []))
        return run

    run = asyncio.run(asyncio.wait_for(drive(), 30))
    assert len(dials) == 2 and set(run.chats) == set(PROFILES)
