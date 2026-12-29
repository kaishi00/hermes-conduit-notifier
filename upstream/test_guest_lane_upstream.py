"""The whole guest lane against a real Hermes: the plugin in a gateway of its own, the mailbox this
repo ships on loopback, a fake model, and a guest that joins and talks the way the apps do.

What it holds together is Hermes' side of a guest's turn: the approval answer's shape, whose message
the session authority says is running, and what a restart leaves in a chat's queue. Each of these
changed under the lane once without a unit test noticing. Everything here is made up: a scratch
Hermes home, keys made for the run, no real invite, device or push.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

import pytest
import yaml

from conftest import PROFILE_CREATE_TIMEOUT_S, READY_TIMEOUT_S, ROOT, _free_port, _hermes_bin, own_host
from test_gateway_listener import ConduitSocket, _resume, _submit

PARTS = "conduit_guest_parts"
ECHO = 'CALL terminal {"command": "echo owner-ran-it"} END'


def _parts() -> types.SimpleNamespace:
    """The guest's half of the wire, from the plugin's own modules, under a name of its own."""
    package = types.ModuleType(PARTS)
    package.__path__ = [str(ROOT)]
    sys.modules[PARTS] = package
    found = {}
    for name in ("sealing", "room_identity", "room_choices", "room_envelope", "room_mailbox", "guest_protocol"):
        spec = importlib.util.spec_from_file_location(f"{PARTS}.{name}", ROOT / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        found[name] = module
    return types.SimpleNamespace(**found)


class _Model(BaseHTTPRequestHandler):
    """Makes the tool call a ``CALL <tool> <JSON> END`` in the newest message names, says what a
    tool answered, and with ``HOLD <name>`` waits mid-reply until the test lets it go."""

    holds: dict = {}
    heard: list = []  # each request's newest message
    prompt_tokens = 7  # what it says a request's prompt took

    def log_message(self, *args: Any) -> None:
        pass

    def _json(self, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._json({"data": [{"id": "fake-model", "object": "model"}]})

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        last = (request.get("messages") or [{}])[-1]
        content = last.get("content")
        text = content if isinstance(content, str) else " ".join(
            part.get("text", "") for part in content or [] if isinstance(part, dict))
        self.heard.append(text)
        usage = {"prompt_tokens": self.prompt_tokens, "completion_tokens": 3, "total_tokens": self.prompt_tokens + 3}
        if not request.get("stream"):
            return self._json({"id": "x", "object": "chat.completion", "created": 0, "model": "fake-model",
                               "choices": [{"index": 0, "finish_reason": "stop",
                                            "message": {"role": "assistant", "content": "ok"}}], "usage": usage})

        def chunk(delta: dict, finish: Any = None, **extra: Any) -> bytes:
            return ("data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 0,
                                           "model": "fake-model", "choices": [
                                               {"index": 0, "delta": delta, "finish_reason": finish}], **extra})
                    + "\n\n").encode()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        asked = last.get("role") == "user"
        hold = re.search(r"HOLD (\w+)", text) if asked else None
        call = re.search(r"CALL (\w+) (\{.*?\}) END", text) if asked else None
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            if hold:
                gate = self.holds.setdefault(hold[1], threading.Event())
                self.wfile.write(chunk({"content": "one moment "}))
                self.wfile.flush()
                gate.wait(60)
            if call:
                self.wfile.write(chunk({"tool_calls": [{
                    "index": 0, "id": "call_" + secrets.token_hex(3), "type": "function",
                    "function": {"name": call[1], "arguments": call[2]}}]}) + chunk({}, "tool_calls", usage=usage) + b"data: [DONE]\n\n")
                return
            said = "tool said: " + text[:600] if last.get("role") == "tool" else "Sunny and warm."
            self.wfile.write(chunk({"content": said}) + chunk({}, "stop", usage=usage) + b"data: [DONE]\n\n")


class Host:
    bot = "default"  # the bot guests are invited to, and whose chats the owner writes in

    def add_bot(self, name: str) -> None:
        """A named bot the same gateway serves, set up as the default one is; before ``start``."""
        subprocess.run([_hermes_bin(), "profile", "create", name], env=self.env, check=True, capture_output=True,
                       timeout=PROFILE_CREATE_TIMEOUT_S)
        kept = yaml.safe_load((self.home / "config.yaml").read_text())
        home = self.home / "profiles" / name
        (home / "config.yaml").write_text(yaml.safe_dump({key: kept[key] for key in ("plugins", "approvals", "model")}))
        (home / "plugins").mkdir(exist_ok=True)
        (home / "plugins" / "conduit_push").symlink_to(self.home / "plugins" / "conduit_push", target_is_directory=True)
        self.bot = name

    @property
    def bot_home(self) -> Any:
        return self.home if self.bot == "default" else self.home / "profiles" / self.bot

    def __init__(self, tmp: Any, node: str) -> None:
        self.tmp, self.home, self.parts, self.procs = tmp, tmp / "home", _parts(), []
        self.home.mkdir()
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.port, self.api, mail, self.dash = _free_port(), _free_port(), _free_port(), _free_port()
        self.mailbox = f"http://127.0.0.1:{mail}"
        self._spawn([node, "src/server.mjs"], {
            "PATH": os.environ["PATH"], "HOME": str(tmp), "DATA_PATH": str(tmp / "mail.db"),
            "PUBLIC_URL": self.mailbox, "PORT": str(mail)}, cwd=ROOT / "mailbox")
        shutil.copytree(ROOT, self.home / "plugins" / "conduit_push", ignore=shutil.ignore_patterns(
            ".git", ".venv", "node_modules", "relay", "mailbox", "tests", "upstream", "__pycache__", ".pytest_cache"))
        (self.home / "config.yaml").write_text(yaml.safe_dump({
            "plugins": {"enabled": ["conduit_push"]}, "webapp": {"enabled": True, "port": self.port},
            "approvals": {"mode": "manual"},
            "model": {"default": "fake-model", "provider": "custom", "api_key": "fake",
                      "base_url": f"http://127.0.0.1:{self.model.server_address[1]}/v1"}}))
        (self.home / ".env").write_text(f"API_SERVER_KEY={secrets.token_hex(32)}\nAPI_SERVER_PORT={self.api}\n")
        self.env = {**os.environ, "HOME": str(tmp), "HERMES_HOME": str(self.home), "NO_COLOR": "1",
                    "CONDUIT_ROOMS_MAILBOX_URL": self.mailbox, **own_host(self.home)}
        done = subprocess.run([_hermes_bin(), "conduit-push", "rooms", "setup", "--yes", "--no-restart",
                               "--ceiling", "terminal,web"], env=self.env, capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]

    def _spawn(self, command: list, env: dict, cwd: Any = None) -> subprocess.Popen:
        with (self.tmp / "gateway.log").open("a") as log:
            proc = subprocess.Popen(command, env=env, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        self.procs.append(proc)
        return proc

    def log(self) -> str:
        """The gateway's last lines (not the mailbox's request log, which shares the file)."""
        lines = [line for line in (self.tmp / "gateway.log").read_text().splitlines() if '"route"' not in line]
        return "\n".join(lines)[-4000:]

    def start(self) -> None:
        self.gateway = self._spawn([_hermes_bin(), "gateway", "run"], self.env)
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            assert self.gateway.poll() is None, f"the gateway exited:\n{self.log()}"
            assert time.monotonic() < deadline, f"the gateway did not start:\n{self.log()}"
            with contextlib.suppress(OSError):
                if (self.home / "webapp" / "session-token").exists() and all(
                        urllib.request.urlopen(url, timeout=5).status == 200 for url in (
                            f"http://127.0.0.1:{self.port}/api/status", f"http://127.0.0.1:{self.api}/health")):
                    return
            time.sleep(0.5)

    def start_dashboard(self) -> None:
        """A standalone ``hermes dashboard`` beside the gateway, as many hosts run."""
        proc = self._spawn([_hermes_bin(), "dashboard", "--no-open", "--skip-build", "--port", str(self.dash)], self.env)
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            assert proc.poll() is None and time.monotonic() < deadline, f"no dashboard:\n{self.log()}"
            with contextlib.suppress(OSError):
                if urllib.request.urlopen(f"http://127.0.0.1:{self.dash}/api/status", timeout=5).status == 200:
                    return
            time.sleep(0.5)

    def lane_pid(self) -> Optional[int]:
        """The process holding the guest lane's lease (Linux)."""
        inode = (self.home / "conduit-guests" / "loop.lock").stat().st_ino
        for line in open("/proc/locks", encoding="utf-8"):
            row = line.split()
            if row[1] != "->" and row[5].endswith(f":{inode}"):
                return int(row[4])
        return None

    def give_lane_to_dashboard(self) -> None:
        """The gateway's end leaves the lane to a standalone dashboard, which has no chats of its own."""
        self.start_dashboard()
        dashboard = self.procs[-1]
        self.kill()
        deadline = time.monotonic() + 60
        while self.lane_pid() != dashboard.pid:
            assert time.monotonic() < deadline, f"the dashboard never took the lane\n{self.log()}"
            time.sleep(0.5)
        self.start()
        assert self.lane_pid() == dashboard.pid

    def kill(self) -> None:
        os.killpg(self.gateway.pid, signal.SIGKILL)
        self.gateway.wait(30)

    def stop(self) -> None:
        for gate in _Model.holds.values():
            gate.set()
        for proc in reversed(self.procs):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
        self.model.shutdown()
        self.model.server_close()

    @property
    def token(self) -> str:
        return (self.home / "webapp" / "session-token").read_text().strip()

    def owner(self, method: str, path: str, body: Any = None) -> Any:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/plugins/conduit_push/{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"X-Hermes-Session-Token": self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as answer:
                return json.loads(answer.read() or b"null")
        except urllib.error.HTTPError as exc:
            raise AssertionError(f"{method} {path}: {exc.code} {exc.read()[:800]!r}") from None

    def socket(self, script: Callable) -> Any:
        """Runs ``await script(socket)`` on the owner's socket."""
        async def go() -> Any:
            from websockets.asyncio.client import connect

            async with connect(f"ws://127.0.0.1:{self.port}/api/ws?token={self.token}", open_timeout=15,
                               max_size=None, proxy=None) as ws:
                sock = ConduitSocket(ws)
                if self.bot != "default":  # another bot's chat is found only by its profile
                    call = sock.call
                    sock.call = lambda method, params: call(method, {**params, "profile": self.bot})
                reader = asyncio.create_task(sock.read())
                try:
                    await asyncio.wait_for(sock.ready.wait(), 20)
                    return await script(sock)
                finally:
                    reader.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await reader
        return asyncio.run(go())

    def queue(self) -> list:
        with contextlib.closing(sqlite3.connect(f"{(self.bot_home / 'state.db').as_uri()}?mode=ro", uri=True)) as db:
            return db.execute("SELECT principal_id, status, outcome FROM session_admissions ORDER BY seq").fetchall()

    def join(self, name: str, mode: str) -> "Guest":
        invite = self.owner("POST", "guests/invites", {"name": name, "mode": mode, "bots": [self.bot], "owner": "Host"})
        guest = Guest(self, name)
        guest.join(invite["url"])
        return guest


class Guest:
    """The guest app's side of the lane: its own keys, its own inbox."""

    def __init__(self, host: Host, name: str) -> None:
        parts = host.parts
        self.host, self.parts, self.device, self.got = host, parts, "dev-" + secrets.token_hex(6), []
        self.identity = parts.room_identity.load_or_create(host.tmp / f"guest-{name}")
        self.inbox = parts.room_mailbox.Mailbox(host.mailbox, self.identity)
        self.inbox.register()
        self.lane = parts.room_mailbox.new_token()
        self.inbox.put_sender("lane", self.lane)

    def _key(self, name: str) -> bytes:
        return self.parts.sealing.unb64u(self.invite[name], ValueError)

    def post(self, kind: str, body: dict, token: Optional[str] = None) -> None:
        data = self.parts.room_envelope.seal(
            self.identity, link=self.device, recipient_sign=self._key("sign"), recipient_seal=self._key("seal"),
            message_id=secrets.token_hex(8), kind=kind, body=body)
        self.parts.room_mailbox.send(self.invite["mailbox"], self.invite["inbox"], token or self.token, data)

    def until(self, check: Callable[[str, dict], bool], timeout: float = 60) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            for kind, body in self.got:
                if check(kind, body):
                    return {"kind": kind, **body}
            assert time.monotonic() < deadline, f"the guest heard only {[k for k, _ in self.got]}\n{self.host.log()}"
            items, _ = self.inbox.fetch(after=0, wait=1)
            for item in items:
                opened = self.parts.room_envelope.open_envelope(self.identity, item.body, self._key("sign"))
                self.got.append((opened.header.kind, opened.body))
            if items:
                self.inbox.ack(through=items[-1].seq)

    def join(self, url: str) -> None:
        text = self.parts.sealing.b64u
        self.invite = json.loads(self.parts.sealing.unb64u(url.split("#", 1)[1], ValueError))
        self.post("guest.join", {
            "req": "join-" + secrets.token_hex(4), "invite": self.invite["invite"], "secret": self.invite["secret"],
            "device": {"name": "Pixel"}, "inbox": self.identity.inbox, "sign": text(self.identity.signing_public),
            "seal": text(self.identity.sealing_public), "mailbox": self.host.mailbox, "token": self.lane},
            self.invite["token"])
        welcome = self.until(lambda kind, body: kind == "guest.welcome")
        self.token, self.id = welcome["token"], welcome["guest"]

    def ask(self, kind: str, **body: Any) -> dict:
        req = "q-" + secrets.token_hex(5)
        self.post(kind, {"req": req, **body})
        return self.until(lambda k, b: k == "guest.reply" and b.get("req") == req)

    def send(self, text: str, chat: Optional[str] = None) -> str:
        turn = "turn-" + secrets.token_hex(6)
        self.post("guest.send", {"req": "s-" + turn, "turn": turn, "chat": chat or "new", "text": text,
                                 **({} if chat else {"bot": self.host.bot})})
        return turn

    def chat_of(self, turn: str) -> str:
        return self.until(lambda k, b: k == "guest.reply" and b.get("req") == "s-" + turn)["data"]["chat"]

    def heard(self, turn: str, *kinds: str) -> dict:
        return self.until(lambda k, b: k in kinds and b.get("turn") == turn)

    def end(self, turn: str) -> dict:
        return self.heard(turn, "guest.done", "guest.failed")


@pytest.fixture(scope="module")
def host(tmp_path_factory: pytest.TempPathFactory):
    node = shutil.which("node")
    if node is None or subprocess.run([node, "-e", "require('node:sqlite')"], capture_output=True).returncode:
        if os.environ.get("CI"):
            pytest.fail("the mailbox needs a Node with node:sqlite (setup-node in upstream-contract.yml)")
        pytest.skip("the mailbox needs a Node with node:sqlite")
    made = Host.__new__(Host)
    try:
        made.__init__(tmp_path_factory.mktemp("guest-lane"), node)
        made.start()
        yield made
    finally:
        # A setup that failed partway still ends what it had started.
        if hasattr(made, "model"):
            made.stop()


@pytest.fixture(scope="module")
def mei(host: Host) -> Guest:
    guest = host.join("Mei", "shared")
    first = guest.send("Hello")
    assert guest.end(first)["text"] == "Sunny and warm."
    guest.chat = guest.chat_of(first)
    return guest


def _held(name: str) -> threading.Event:
    deadline = time.monotonic() + 60
    while name not in _Model.holds:
        assert time.monotonic() < deadline, f"the model never got {name}"
        time.sleep(0.1)
    return _Model.holds[name]


def test_a_private_guests_chat_is_theirs_alone(host: Host, mei: Guest) -> None:
    ben = host.join("Ben", "private")
    turn = ben.send("Just for me")
    assert ben.end(turn)["kind"] == "guest.done"
    chat = ben.chat_of(turn)
    assert mei.ask("guest.page", chat=chat)["code"] == "not_yours"
    assert ben.ask("guest.page", chat=mei.chat)["code"] == "not_yours"
    assert chat in host.owner("GET", "guests")["private_sessions"]


def test_the_owners_tools_run_while_a_guests_message_waits_behind_them(host: Host, mei: Guest) -> None:
    async def script(sock: ConduitSocket) -> tuple:
        await sock.result("session.resume", _resume(mei.chat, omit_messages=True))
        sock.events.clear()
        await sock.result("prompt.submit", _submit(mei.chat, "HOLD overlap " + ECHO))
        gate = await asyncio.to_thread(_held, "overlap")
        turn = await asyncio.to_thread(mei.send, "And the weather?", mei.chat)
        await asyncio.to_thread(mei.chat_of, turn)
        gate.set()
        done = await sock.event(mei.chat, "message.complete")
        return done["payload"]["text"], turn

    said, turn = host.socket(script)
    assert "owner-ran-it" in said, said
    # The guest's own turn then answers the guest's message, never the owner's again.
    assert mei.end(turn)["text"] == "Sunny and warm."
    held = mei.end(mei.send(ECHO, mei.chat))["text"]
    assert "isn't available in this chat" in held, held


def test_a_guests_answer_reaches_hermes_and_the_turn_goes_on(host: Host, mei: Guest) -> None:
    host.owner("PATCH", f"guests/{mei.id}", {"commands": True})
    try:
        for choice, outcome in (("deny", "BLOCKED"), ("once", "approved by the user")):
            # Asked about for its shape; it names nothing outside the test's own folder.
            turn = mei.send(f'CALL terminal {{"command": "rm -rf {host.tmp}/nothing-here"}} END', mei.chat)
            prompt = mei.heard(turn, "guest.prompt")
            answered = mei.ask("guest.answer", turn=turn, prompt=prompt["prompt"], choice=choice)
            assert answered["ok"] is True, (answered, host.log())
            assert outcome in mei.end(turn)["text"]
            assert mei.ask("guest.answer", turn=turn, prompt=prompt["prompt"], choice="once")["code"] == "prompt_closed"
    finally:
        host.owner("PATCH", f"guests/{mei.id}", {"commands": False})


@pytest.mark.parametrize("lane", ["gateway", "dashboard"])
def test_a_chat_goes_on_after_a_restart_cut_a_guests_turn_off(host: Host, mei: Guest, lane: str) -> None:
    if lane == "dashboard":
        if not os.path.exists("/proc/locks"):
            pytest.skip("reads the lease's holder from /proc/locks")
        host.give_lane_to_dashboard()
    turn = mei.send(f"HOLD cut_{lane} hello", mei.chat)
    mei.heard(turn, "guest.stream")
    host.kill()
    _held(f"cut_{lane}").set()
    host.start()
    # "busy" while the gateway is still starting, never for good.
    deadline = time.monotonic() + 60
    while True:
        after = mei.send("Are you back?", mei.chat)
        took = mei.until(lambda k, b: k == "guest.reply" and b.get("req") == "s-" + after)
        if took["ok"]:
            break
        assert took["code"] == "busy" and time.monotonic() < deadline, (took, host.log())
        time.sleep(1)
    assert mei.end(after)["text"] == "Sunny and warm."
    assert not [row for row in host.queue() if row[1] == "unknown"]
    # The app asks after the turn it never heard end.
    mei.post("guest.sync", {"req": "sync-" + turn, "turn": turn, "after": -1})
    assert mei.end(turn)["code"] in ("lost", "stream_lost")  # a lane that lived on heard its stream end


def test_a_removed_guest_is_told_and_their_running_turn_stops(host: Host) -> None:
    # Tools Hermes' own default plugins added since the setup are kept out of rooms by setting up again.
    host.owner("POST", "rooms/setup", {"ceiling": ["terminal", "web"]})
    cal = host.join("Cal", "shared")
    turn = cal.send("HOLD removed " + ECHO)
    cal.heard(turn, "guest.stream")
    host.owner("DELETE", f"guests/{cal.id}")
    _held("removed").set()
    cal.until(lambda kind, body: kind == "guest.revoked")
    deadline = time.monotonic() + 30  # told first; Hermes ends the run a moment after its Stop
    while host.queue()[-1][1] == "started" and time.monotonic() < deadline:
        time.sleep(0.1)
    assert host.queue()[-1] == ("api", "terminal", "interrupted")
    with contextlib.closing(sqlite3.connect(f"{(host.home / 'state.db').as_uri()}?mode=ro", uri=True)) as db:
        said = db.execute("SELECT role, content FROM messages ORDER BY id DESC LIMIT 4").fetchall()
    assert said and not any(role == "tool" for role, _ in said[:1]) and "owner-ran-it" not in str(
        [content for role, content in said if role == "tool"]), said
    with pytest.raises(cal.parts.room_mailbox.MailboxError):
        cal.send("Still here?")
