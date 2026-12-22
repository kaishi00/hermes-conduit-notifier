"""Conduit Studio's MCP server on this host (``hermes conduit-push studio-mcp``): the
``conduit_studio`` tool over stdio, one JSON message a line, with no MCP package needed."""

import base64
import importlib.util
import io
import json
import os
import pathlib
import sys
import threading
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


store_mod = _load("conduit_push.studio_store", ROOT / "studio_store.py")
tool = _load("conduit_push.studio_tool", ROOT / "studio_tool.py")
studio_mcp = _load("conduit_push.studio_mcp", ROOT / "studio_mcp.py")

PC = "asuka-computer-1"
PNG = base64.b64encode(b"a picture").decode()


@pytest.fixture()
def store(tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "nahida"
    home.mkdir(parents=True)
    monkeypatch.setattr(tool.session_titles, "bot_name", lambda: "Nahida")
    monkeypatch.setattr(tool, "get_hermes_home", lambda: home)
    monkeypatch.delattr(sys.modules["hermes_constants"], "get_default_hermes_root", raising=False)
    return store_mod.StudioStore(home)


class Client:
    """An MCP client on the other end of the server's stdin and stdout."""

    def __init__(self, profile="nahida"):
        read, write = os.pipe()
        self.to_server = os.fdopen(write, "wb", buffering=0)
        back_read, back_write = os.pipe()
        self.from_server = os.fdopen(back_read, "rb")
        self.thread = threading.Thread(target=self._serve, daemon=True,
                                       args=(profile, os.fdopen(read, "rb"), os.fdopen(back_write, "wb")))
        self.thread.start()

    @staticmethod
    def _serve(profile, reader, writer):
        with reader, writer:
            studio_mcp.serve(profile, reader, writer)

    def send(self, method, params=None, id=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if id is not None:
            message["id"] = id
        self.raw(json.dumps(message).encode())

    def raw(self, line):
        self.to_server.write(line + b"\n")

    def read(self):
        return json.loads(self.from_server.readline())

    def ask(self, method, params=None, id=1):
        self.send(method, params, id)
        return self.read()

    def close(self):
        if not self.to_server.closed:
            self.to_server.close()
        self.thread.join(5)
        assert not self.thread.is_alive()


@pytest.fixture()
def client():
    client = Client()
    yield client
    client.close()


def answer_next(store, result):
    """Conduit on the computer: answers the next call, and returns it."""
    until = time.monotonic() + 5
    while time.monotonic() < until:
        for request in store.claim(PC):
            store.answer(request["id"], result, computer=PC)
            return request
        time.sleep(0.01)
    raise AssertionError("no call arrived")


def waiting(store):
    return list((store.root / "requests").glob("*.json"))


def until(check):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def call(client, args, id=1):
    client.send("tools/call", {"name": "conduit_studio", "arguments": args}, id)


def test_a_client_starts_and_finds_the_tool(client):
    hello = client.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "claude-code", "version": "3"}}, id="a")
    assert hello["id"] == "a" and hello["result"]["protocolVersion"] == "2025-06-18"
    assert hello["result"]["capabilities"] == {"tools": {}}
    client.send("notifications/initialized")
    listed = client.ask("tools/list", id=2)
    assert listed == {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{
        "name": "conduit_studio", "description": tool.SCHEMA["description"],
        "inputSchema": tool.SCHEMA["parameters"]}]}}


def test_a_protocol_it_does_not_know_is_answered_with_one_it_does(client):
    hello = client.ask("initialize", {"protocolVersion": "1999-01-01"})
    assert hello["result"]["protocolVersion"] in studio_mcp.PROTOCOLS


def test_a_call_reaches_studio_as_this_profile(store, client):
    store.note_computer(PC, "Asuka", "windows")
    call(client, {"action": "status", "text": "Cutting the opening"})
    seen = answer_next(store, {"ok": True, "production": "Afterglow", "data": {}})
    assert (seen["tool"], seen["args"], seen["profile"], seen["bot"], seen["session"]) == (
        "status", {"text": "Cutting the opening"}, "nahida", "Nahida", "")
    content = client.read()["result"]["content"]
    assert [part["type"] for part in content] == ["text"]
    assert json.loads(content[0]["text"])["production"] == "Afterglow"


def test_the_frames_come_back_as_pictures(store, client):
    store.note_computer(PC, "Asuka", "windows")
    call(client, {"action": "frames", "at_s": 2})
    answer_next(store, {"ok": True, "production": "Afterglow", "data": {},
                        "images": [{"caption": "Scene 1, 2 s in", "b64": PNG, "mime": "image/png"}]})
    content = client.read()["result"]["content"]
    assert [part["type"] for part in content] == ["text", "text", "image"]
    assert "Scene 1, 2 s in" in content[1]["text"]
    assert content[2] == {"type": "image", "data": PNG, "mimeType": "image/png"}


def test_a_slow_call_holds_up_nothing_else(store, client):
    store.note_computer(PC, "Asuka", "windows")
    call(client, {"action": "notes"}, id=1)
    assert until(lambda: waiting(store))
    assert client.ask("ping", id=2) == {"jsonrpc": "2.0", "id": 2, "result": {}}
    answer_next(store, {"ok": True, "production": "Afterglow", "data": {"notes": []}})
    assert client.read()["id"] == 1


def test_a_cancelled_call_is_taken_back_and_not_answered(store, client):
    store.note_computer(PC, "Asuka", "windows")
    call(client, {"action": "notes"}, id=7)
    assert until(lambda: waiting(store))
    client.send("notifications/cancelled", {"requestId": 7})
    assert until(lambda: not waiting(store))
    assert client.ask("ping", id=8)["id"] == 8


def test_a_client_that_leaves_takes_its_call_back(store, client):
    store.note_computer(PC, "Asuka", "windows")
    call(client, {"action": "notes"})
    assert until(lambda: waiting(store))
    client.close()
    assert not waiting(store)


def test_a_client_that_stops_reading_can_still_take_its_calls_back(store, monkeypatch):
    store.note_computer(PC, "Asuka", "windows")
    client = Client()
    handle, sending = tool.handle, threading.Event()

    def frames(args, **kwargs):
        if args["action"] != "frames":
            return handle(args, **kwargs)
        sending.set()
        return "x" * 1_000_000  # more than a pipe holds

    monkeypatch.setattr(tool, "handle", frames)
    call(client, {"action": "notes"}, id=1)
    assert until(lambda: waiting(store))
    call(client, {"action": "frames"}, id=2)
    assert sending.wait(5)
    time.sleep(0.1)  # its answer is stuck in the pipe by now
    client.send("notifications/cancelled", {"requestId": 1})
    try:
        assert until(lambda: not waiting(store))
    finally:
        client.read()
        client.close()


def test_a_call_that_breaks_is_still_answered(client, monkeypatch):
    monkeypatch.setattr(tool, "handle", lambda args, **_: {"content": [{}]})
    call(client, {"action": "notes"}, id=5)
    broke = client.read()
    assert broke["id"] == 5 and broke["error"]["code"] == -32603


@pytest.mark.parametrize("line, code", [
    (b"not json", -32700),
    (b"[]", -32600),
    (b'{"jsonrpc": "2.0", "id": 3, "method": "resources/list"}', -32601),
    (b'{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "other"}}', -32602),
    (b'{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": []}', -32602),
])
def test_what_it_cannot_do_is_refused_and_it_goes_on(client, line, code):
    client.raw(line)
    assert client.read()["error"]["code"] == code
    assert client.ask("ping", id=4)["id"] == 4


def test_what_a_call_prints_stays_out_of_the_answers(monkeypatch):
    def handle(args, **_):
        print("chatter")
        return "done"

    line = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "conduit_studio"}}
    sent = io.BytesIO()
    monkeypatch.setattr(tool, "handle", handle)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(line).encode() + b"\n")))
    monkeypatch.setattr(sys, "stdout", out := io.TextIOWrapper(sent))
    studio_mcp.run("nahida")
    assert json.loads(sent.getvalue())["result"]["content"] == [{"type": "text", "text": "done"}]
    assert sys.stdout is out
