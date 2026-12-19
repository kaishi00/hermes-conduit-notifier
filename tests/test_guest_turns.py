"""A guest turn run through the API server's session stream (guest access, stage 1)."""
import http.server
import importlib.util
import json
import logging
import os
import pathlib
import secrets
import socket
import sys
import threading
import time
import types

import pytest
import yaml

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


_load("conduit_push.room_identity", ROOT / "room_identity.py")
_load("conduit_push.room_envelope", ROOT / "room_envelope.py")
protocol = _load("conduit_push.guest_protocol", ROOT / "guest_protocol.py")
setup = _load("conduit_push.room_setup", ROOT / "room_setup.py")
turns = _load("conduit_push.guest_turns", ROOT / "guest_turns.py")

# Made at run time: the install scan refuses a literal that looks like a token.
KEY = secrets.token_hex(32)
AUTHOR = {"id": "guest:g-ayaka", "name": "Ayaka", "is_bot": False}


def _frame(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


class FakeApi:
    """A stand-in API server. Each request takes the next scripted answer: a
    list of SSE frames (bytes, or a float to pause that long), a dict to
    answer as JSON, or an int status. The connection closes after the
    answer, so a script without ``done`` is a stream cut off."""

    def __init__(self):
        self.answers = []
        self.requests = []
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                api.requests.append({"method": self.command, "path": self.path,
                                     "auth": self.headers.get("Authorization"),
                                     "body": json.loads(raw) if raw else None})
                answer = api.answers.pop(0) if api.answers else 404
                if isinstance(answer, int):
                    self.send_response(answer)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if isinstance(answer, dict):
                    status, body = answer.get("status", 200), json.dumps(answer["json"]).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for part in answer:
                    if isinstance(part, float):
                        time.sleep(part)
                        continue
                    try:
                        self.wfile.write(part)
                        self.wfile.flush()
                    except OSError:
                        return

            do_GET = do_POST = do_DELETE = _answer

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/p/laifu"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def server():
    fake = FakeApi()
    yield fake
    fake.close()


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        self.now += 1.0
        return self.now


def _run(server, frames, **kwargs):
    server.answers.append(frames)
    items = []
    result = turns.run_turn(server.url, KEY, "api_1_abcd", "hi there", author=AUTHOR, on_item=items.append,
                            **kwargs)
    return result, items


TURN = [
    _frame("run.started", {"run_id": "run_1"}),
    _frame("assistant.delta", {"message_id": "msg_1", "delta": "Let me "}),
    b": keepalive\n\n",
    _frame("tool.started", {"message_id": "msg_1", "tool_name": "web_search", "preview": "q"}),
    _frame("tool.progress", {"message_id": "msg_1", "tool_name": "_thinking", "delta": "hmm"}),
    _frame("tool.completed", {"message_id": "msg_1", "tool_name": "web_search"}),
    _frame("tool.failed", {"message_id": "msg_1", "tool_name": "vision_analyze"}),
    _frame("assistant.delta", {"message_id": "msg_1", "delta": "look. It's sunny."}),
    _frame("assistant.completed", {"message_id": "msg_1", "content": "Let me look. It's sunny."}),
    _frame("run.completed", {"usage": {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17}}),
    _frame("done", {}),
]


def test_deltas_and_tools_become_items_in_order(server):
    result, items = _run(server, TURN)
    assert items == [
        {"t": "delta", "text": "Let me "},
        {"t": "tool", "name": "web_search", "state": "started"},
        {"t": "tool", "name": "web_search", "state": "completed"},
        {"t": "tool", "name": "vision_analyze", "state": "failed"},
        {"t": "delta", "text": "look. It's sunny."},
    ]
    assert all(protocol.item(item) == item for item in items)
    request, = server.requests
    assert request["method"] == "POST" and request["path"] == "/p/laifu/api/sessions/api_1_abcd/chat/stream"
    assert request["auth"] == f"Bearer {KEY}"
    assert request["body"] == {"message": "hi there", "author": AUTHOR}


def test_completed_text_is_the_result(server):
    clock = Clock()
    result, _ = _run(server, TURN, clock=clock)
    assert result.failed is None
    assert result.text == "Let me look. It's sunny."
    assert result.usage == {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17}
    # The clock read when the first delta came, for the probe's time to first token.
    assert result.first_delta_at is not None and 100.0 < result.first_delta_at < clock.now


def test_without_a_completed_event_the_deltas_are_the_text(server):
    frames = [_frame("assistant.delta", {"delta": "one "}), _frame("assistant.delta", {"delta": "two"}),
              _frame("done", {})]
    result, _ = _run(server, frames)
    assert (result.failed, result.text, result.usage) == (None, "one two", {})


def test_eof_before_done_is_stream_lost(server):
    frames = [_frame("assistant.delta", {"delta": "one "}), _frame("assistant.delta", {"delta": "two"})]
    result, items = _run(server, frames)
    assert result.failed == "stream_lost"
    assert items == [{"t": "delta", "text": "one "}, {"t": "delta", "text": "two"}]
    assert result.text == "one two"


def test_a_frame_cut_in_half_is_stream_lost(server):
    frames = [_frame("assistant.delta", {"delta": "one"}), b'event: assistant.delta\ndata: {"del']
    result, items = _run(server, frames)
    assert result.failed == "stream_lost" and items == [{"t": "delta", "text": "one"}]


def test_a_silent_stream_is_stream_lost(server, monkeypatch):
    # The API server sends a keepalive every 10 s: past the frame timeout, the stream is gone.
    monkeypatch.setattr(turns, "FRAME_TIMEOUT_S", 0.3)
    frames = [_frame("assistant.delta", {"delta": "one"}), 2.0, _frame("done", {})]
    started = time.monotonic()
    result, items = _run(server, frames)
    assert result.failed == "stream_lost" and items == [{"t": "delta", "text": "one"}]
    assert time.monotonic() - started < 1.5


def test_a_turn_past_its_timeout_is_turn_timeout(server, monkeypatch):
    monkeypatch.setattr(turns, "FRAME_TIMEOUT_S", 0.2)
    frames = [_frame("assistant.delta", {"delta": "one"})] + [0.1, b": keepalive\n\n"] * 10 + [_frame("done", {})]
    result, items = _run(server, frames, timeout_s=0.4)
    assert result.failed == "turn_timeout" and items == [{"t": "delta", "text": "one"}]


@pytest.mark.parametrize("event", ["run.failed", "run.cancelled", "error"])
def test_a_failed_run_is_turn_failed(server, event):
    frames = [_frame("assistant.delta", {"delta": "half"}), _frame(event, {"message": "provider down"}),
              _frame("done", {})]
    result, items = _run(server, frames)
    assert result.failed == "turn_failed" and result.text == "half"
    assert items == [{"t": "delta", "text": "half"}]


def test_a_failed_run_stays_turn_failed_when_the_stream_ends_early(server):
    result, _ = _run(server, [_frame("error", {"message": "boom"})])
    assert result.failed == "turn_failed"


def test_an_approval_is_logged_and_the_turn_waits(server, caplog):
    caplog.set_level(logging.INFO, logger=turns.logger.name)
    frames = [_frame("approval.request", {"run_id": "run_1", "command": "rm -rf /"}), 0.1,
              _frame("assistant.delta", {"delta": "done"}), _frame("done", {})]
    result, items = _run(server, frames)
    assert result.failed is None and items == [{"t": "delta", "text": "done"}]
    assert "approval" in caplog.text and "rm -rf" not in caplog.text


def test_frames_it_cant_read_are_skipped(server):
    frames = [b"event: assistant.delta\ndata: not json\n\n", _frame("assistant.delta", {"delta": ""}),
              _frame("tool.started", {"tool_name": None}), _frame("something.new", {"x": 1}),
              b"data: {\"delta\": \"no event line\"}\n\n",
              _frame("assistant.delta", {"delta": "ok"}), _frame("done", {})]
    result, items = _run(server, frames)
    assert result.failed is None and items == [{"t": "delta", "text": "ok"}]


def _closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_no_api_server_is_api_server_off():
    result = turns.run_turn(f"http://127.0.0.1:{_closed_port()}", KEY, "api_1_abcd", "hi", author=AUTHOR,
                            on_item=lambda item: None)
    assert (result.failed, result.text, result.first_delta_at) == ("api_server_off", "", None)


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_is_api_key_refused(server, status):
    result, items = _run(server, status)
    assert result.failed == "api_key_refused" and items == []


@pytest.mark.parametrize("status", [404, 409, 429, 500])
def test_another_refusal_is_turn_failed(server, status):
    result, _ = _run(server, status)
    assert result.failed == "turn_failed"


def test_the_key_never_reaches_the_log(server, caplog):
    caplog.set_level(logging.DEBUG)
    _run(server, TURN)
    _run(server, [_frame("assistant.delta", {"delta": "x"})])
    _run(server, 401)
    turns.run_turn(f"http://127.0.0.1:{_closed_port()}", KEY, "s", "hi", author=AUTHOR, on_item=lambda i: None)
    server.answers.append(401)
    with pytest.raises(turns.GuestTurnError):
        turns.create_chat(server.url, KEY, guest_id="g-ayaka")
    assert caplog.records, "the turns log their timings"
    assert KEY not in caplog.text and "hi there" not in caplog.text and "sunny" not in caplog.text


def test_bad_arguments_are_a_value_error(server):
    for bad in ({"api_key": ""}, {"session_id": ""}, {"text": ""}, {"timeout_s": 0}):
        args = {"api_url": server.url, "api_key": KEY, "session_id": "s", "text": "hi", **bad}
        with pytest.raises(ValueError):
            turns.run_turn(args["api_url"], args["api_key"], args["session_id"], args["text"], author=AUTHOR,
                           on_item=lambda i: None, **({"timeout_s": bad["timeout_s"]} if "timeout_s" in bad else {}))
    assert server.requests == []


# --- The chat ------------------------------------------------------------------

def test_create_chat_makes_a_session_and_returns_its_id(server):
    server.answers.append({"status": 201, "json": {"object": "hermes.session",
                                                   "session": {"id": "api_1792_ab12cd34"}}})
    assert turns.create_chat(server.url, KEY, guest_id="g-ayaka") == "api_1792_ab12cd34"
    request, = server.requests
    assert (request["method"], request["path"]) == ("POST", "/p/laifu/api/sessions")
    assert request["auth"] == f"Bearer {KEY}" and request["body"] == {"source": "conduit_guest"}


@pytest.mark.parametrize("answer,code", [
    (401, "api_key_refused"), (403, "api_key_refused"), (500, "create_failed"),
    ({"status": 201, "json": {"session": {}}}, "create_failed"),
    ({"status": 201, "json": {"session": {"id": "has a space"}}}, "create_failed"),
])
def test_create_chat_refused(server, answer, code):
    server.answers.append(answer)
    with pytest.raises(turns.GuestTurnError) as caught:
        turns.create_chat(server.url, KEY, guest_id="g-ayaka")
    assert caught.value.code == code


def test_create_chat_with_no_api_server():
    with pytest.raises(turns.GuestTurnError) as caught:
        turns.create_chat(f"http://127.0.0.1:{_closed_port()}", KEY, guest_id="g-ayaka")
    assert caught.value.code == "api_server_off"


def test_delete_chat_deletes_the_session(server):
    server.answers.append({"json": {"object": "hermes.session.deleted", "id": "api_1", "deleted": True}})
    assert turns.delete_chat(server.url, KEY, "api_1") is True
    request, = server.requests
    assert (request["method"], request["path"], request["auth"]) == (
        "DELETE", "/p/laifu/api/sessions/api_1", f"Bearer {KEY}")


def test_delete_chat_is_best_effort(server):
    server.answers.append(500)
    assert turns.delete_chat(server.url, KEY, "api_1") is False
    assert turns.delete_chat(f"http://127.0.0.1:{_closed_port()}", KEY, "api_1") is False


# --- Where the API server is ------------------------------------------------------

def _env(path):
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            name, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                values[name.strip()] = value.strip()
    return values


def _hermes(root, status=None):
    def read_config(path):
        return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}

    nothing = lambda *args, **kwargs: None  # noqa: E731
    return setup.Hermes(
        read_config=read_config, write_config=nothing, read_env=_env, save_env=nothing, env_refusal=nothing,
        managed=nothing, key_managed=lambda key: False,
        usable_key=lambda value: isinstance(value, str) and len(value.strip()) >= 16,
        toolsets=list, plugin_toolsets=set, builtin_toolsets=set, toolset_tools=lambda name: [],
        allowed=lambda name: True, label=str, policy=lambda profile, home: {}, served=nothing,
        runtime_status=lambda home: status if home == root else None, gateway_live=lambda record: True)


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "hermes"
    (root / "profiles" / "laifu").mkdir(parents=True)
    return root


def test_api_endpoint_is_the_profiles_url_and_key(root):
    other = secrets.token_hex(32)
    (root / ".env").write_text(f"API_SERVER_KEY={other}\nAPI_SERVER_PORT=8650\n", encoding="utf-8")
    (root / "profiles" / "laifu" / ".env").write_text(f"API_SERVER_KEY={KEY}\n", encoding="utf-8")
    hermes = _hermes(root)
    assert turns.api_endpoint(root / "profiles" / "laifu", "laifu", hermes=hermes) == (
        "http://127.0.0.1:8650/p/laifu", KEY)
    assert turns.api_endpoint(root, "default", hermes=hermes) == ("http://127.0.0.1:8650", other)


def test_api_endpoint_follows_the_running_server(root):
    (root / "profiles" / "laifu" / ".env").write_text(f"API_SERVER_KEY={KEY}\n", encoding="utf-8")
    status = {"pid": 1, "start_time": 2.0, "gateway_state": "running", "platforms": {"api_server": {
        "state": "connected", "listener_base": "http://127.0.0.1:8671", "writer_pid": 1, "writer_start_time": 2.0}}}
    assert turns.api_endpoint(root / "profiles" / "laifu", "laifu", hermes=_hermes(root, status))[0] == \
        "http://127.0.0.1:8671/p/laifu"


@pytest.mark.parametrize("env", [None, "", "API_SERVER_KEY=\n", "API_SERVER_KEY=short\n"])
def test_api_endpoint_without_a_key_is_api_server_off(root, env, caplog):
    # The root's key doesn't serve a named profile: the API server refuses it there.
    (root / ".env").write_text(f"API_SERVER_KEY={KEY}\n", encoding="utf-8")
    if env is not None:
        (root / "profiles" / "laifu" / ".env").write_text(env, encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    with pytest.raises(turns.GuestTurnError) as caught:
        turns.api_endpoint(root / "profiles" / "laifu", "laifu", hermes=_hermes(root))
    assert caught.value.code == "api_server_off"
    assert KEY not in caplog.text and KEY not in str(caught.value)


# --- chat lists and pages (guest access, stage 2) -------------------------------


def test_list_sessions_reads_the_plain_list_and_returns_four_fields(server):
    server.answers.append({"json": {"object": "list", "has_more": False, "data": [
        {"id": "api_1", "title": "Trip", "last_active": 1700000500.5, "started_at": 1700000000.0,
         "source": "api_server", "model": "secret-model", "preview": "hello"},
        {"id": "api_2", "title": None, "started_at": 1700000100.0, "source": "cron"},
        {"title": "no id"}]}})
    rows = turns.list_sessions(server.url, KEY, limit=25, offset=50)
    assert rows == [{"id": "api_1", "title": "Trip", "updated_at": 1700000500, "source": "api_server",
                     "pinned": False, "archived": False},
                    {"id": "api_2", "title": "", "updated_at": 1700000100, "source": "cron",
                     "pinned": False, "archived": False}]
    request = server.requests[0]
    assert request["method"] == "GET" and request["auth"] == f"Bearer {KEY}"
    assert request["path"].startswith("/p/laifu/api/sessions?")
    assert "limit=25" in request["path"] and "offset=50" in request["path"]
    assert "include_children" not in request["path"]


def test_list_sessions_failures_are_coded(server):
    server.answers.append(401)
    with pytest.raises(turns.GuestTurnError) as refused:
        turns.list_sessions(server.url, KEY)
    assert refused.value.code == "api_key_refused"
    server.close()
    with pytest.raises(turns.GuestTurnError) as off:
        turns.list_sessions(server.url, KEY)
    assert off.value.code == "api_server_off"


def _row(mid, role, content, **more):
    return {"id": mid, "role": role, "content": content, "timestamp": 1700000000.0 + mid, **more}


def test_read_messages_keeps_text_and_tool_names_only(server):
    server.answers.append({"json": {"object": "list", "data": [
        _row(1, "user", "find it"),
        _row(2, "assistant", "", tool_calls=[
            {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": '{"q": "SECRET"}'}}]),
        _row(3, "tool", "RESULT SECRET", tool_call_id="c1", tool_name="web_search"),
        _row(4, "assistant", "Found it.", reasoning="private thoughts"),
        _row(5, "system", "sys"),
        _row(6, "assistant", "", display_kind="hidden")],
        "pagination": {"has_more": False}}})
    page = turns.read_messages(server.url, KEY, "api_1_abcd", before=None, limit=40)
    assert page == {"messages": [
        {"id": 1, "role": "user", "text": "find it", "at": 1700000001},
        {"id": 2, "role": "assistant", "text": "", "at": 1700000002, "tools": ["web_search"]},
        {"id": 4, "role": "assistant", "text": "Found it.", "at": 1700000004}], "more": False}
    assert "SECRET" not in json.dumps(page)
    path = server.requests[0]["path"]
    assert path.startswith("/p/laifu/api/sessions/api_1_abcd/messages?") and "order=latest" in path


def test_read_messages_pages_back_from_before(server):
    rows = [_row(i, "user" if i % 2 else "assistant", f"m{i}") for i in range(1, 11)]
    server.answers.append({"json": {"data": rows, "pagination": {"has_more": False}}})
    page = turns.read_messages(server.url, KEY, "api_1", before=8, limit=3)
    assert [m["id"] for m in page["messages"]] == [5, 6, 7] and page["more"] is True
    server.answers.append({"json": {"data": rows, "pagination": {"has_more": False}}})
    page = turns.read_messages(server.url, KEY, "api_1", before=4, limit=3)
    assert [m["id"] for m in page["messages"]] == [1, 2, 3] and page["more"] is False


def test_read_messages_asks_for_older_rows_while_there_are_some(server):
    server.answers.append({"json": {"data": [_row(9, "user", "n9"), _row(10, "assistant", "n10")],
                                    "pagination": {"has_more": True}}})
    server.answers.append({"json": {"data": [_row(7, "user", "n7"), _row(8, "assistant", "n8")],
                                    "pagination": {"has_more": False}}})
    page = turns.read_messages(server.url, KEY, "api_1", before=None, limit=3)
    assert [m["id"] for m in page["messages"]] == [8, 9, 10] and page["more"] is True
    assert "offset=0" in server.requests[0]["path"] and "offset=2" not in server.requests[0]["path"]
    assert "offset=2" in server.requests[1]["path"]


def test_read_messages_404_is_not_found(server):
    server.answers.append(404)
    with pytest.raises(turns.GuestTurnError) as missing:
        turns.read_messages(server.url, KEY, "api_gone", before=None)
    assert missing.value.code == "not_found"


def test_get_session_returns_the_marks_the_rules_read(server):
    server.answers.append({"json": {"object": "hermes.session", "session": {
        "id": "api_1", "title": "Bot Chat", "source": "api_server", "parent_session_id": "api_0",
        "hidden": True, "archived": False, "is_internal_child": False, "started_at": 5.0,
        "system_prompt": "SECRET"}}})
    row = turns.get_session(server.url, KEY, "api_1")
    assert row == {"id": "api_1", "title": "Bot Chat", "updated_at": 5, "source": "api_server",
                   "parent_session_id": "api_0", "hidden": True, "archived": False, "is_internal_child": False}
    server.answers.append(404)
    assert turns.get_session(server.url, KEY, "api_2") is None


# --- Stage 2: what the serving loop hears, and Stop ----------------------------


def test_on_event_hears_the_run_its_tools_and_approvals_before_their_items(server):
    heard = []
    order = []
    frames = [_frame("run.started", {"run_id": "run_9"}),
              _frame("tool.started", {"tool_name": "book_table", "tool_call_id": "call_1", "args": {"x": 1}}),
              _frame("approval.request", {"run_id": "run_9", "request_id": "ap_1", "command": "x"}),
              _frame("tool.completed", {"tool_name": "book_table"}),
              _frame("done", {})]
    server.answers.append(frames)

    def on_event(name, data):
        heard.append((name, data.get("run_id"), data.get("tool_call_id")))
        order.append(("event", name))

    turns.run_turn(server.url, KEY, "api_1_abcd", "hi", author=AUTHOR,
                   on_item=lambda item: order.append(("item", item["state"])), on_event=on_event)

    assert heard == [("run.started", "run_9", None), ("tool.started", None, "call_1"),
                     ("approval.request", "run_9", None), ("tool.completed", None, None)]
    assert order.index(("event", "tool.started")) < order.index(("item", "started"))


def test_an_on_event_refusal_ends_the_stream_with_its_code(server):
    frames = [_frame("run.started", {"run_id": "run_9"}), _frame("tool.started", {"tool_name": "book_table"}),
              _frame("assistant.delta", {"delta": "never seen"}), _frame("done", {})]
    server.answers.append(frames)
    items = []

    def on_event(name, data):
        if name == "tool.started":
            raise turns.GuestTurnError("ledger_unavailable")

    result = turns.run_turn(server.url, KEY, "api_1_abcd", "hi", author=AUTHOR, on_item=items.append,
                            on_event=on_event)

    assert result.failed == "ledger_unavailable"
    assert items == []


def test_stop_run_posts_the_runs_stop(server):
    server.answers.append({"json": {"run_id": "run_9", "status": "stopping"}})

    assert turns.stop_run(server.url, KEY, "run_9") is True
    request, = server.requests
    assert request["method"] == "POST" and request["path"] == "/p/laifu/v1/runs/run_9/stop"
    assert request["auth"] == f"Bearer {KEY}"


def test_stop_run_says_false_when_it_did_not_stop(server):
    server.answers.append({"status": 409, "json": {"error": {"code": "run_busy"}}})
    assert turns.stop_run(server.url, KEY, "run_9") is False
    server.answers.append(500)
    assert turns.stop_run(server.url, KEY, "run_9") is False
    assert turns.stop_run("http://127.0.0.1:9/p", KEY, "run_9") is False


def test_stop_run_says_true_when_nothing_is_left_running(server):
    server.answers.append({"status": 409, "json": {"error": {"code": "run_not_active"}}})
    assert turns.stop_run(server.url, KEY, "run_9") is True
    server.answers.append(404)
    assert turns.stop_run(server.url, KEY, "run_9") is True


def test_tool_calls_since_lists_calls_and_whether_their_result_was_saved(server):
    rows = [{"id": 1, "role": "user", "content": "old", "timestamp": 50},
            {"id": 2, "role": "assistant", "content": "", "timestamp": 50,
             "tool_calls": [{"id": "c_old", "function": {"name": "book_table"}}]},
            {"id": 3, "role": "user", "content": "hi", "timestamp": 100},
            {"id": 4, "role": "assistant", "content": "", "timestamp": 101,
             "tool_calls": [{"id": "c1", "function": {"name": "book_table"}},
                            {"id": "c2", "function": {"name": "web_search"}}]},
            {"id": 5, "role": "tool", "tool_call_id": "c1", "content": "booked", "timestamp": 102}]
    server.answers.append({"json": {"data": list(reversed(rows)), "pagination": {"has_more": False}}})

    calls = turns.tool_calls_since(server.url, KEY, "api_1_abcd", since=100)

    assert calls == [("c1", "book_table", True), ("c2", "web_search", False)]


def test_turn_tool_calls_counts_only_rows_after_the_turns_own_message(server):
    prompt = "[Ayaka is writing.]\nBook it"
    rows = [{"id": 1, "role": "user", "content": "[Ayaka is writing.]\nEarlier", "timestamp": 100.2},
            {"id": 2, "role": "assistant", "content": "", "timestamp": 100.3,
             "tool_calls": [{"id": "c0", "function": {"name": "book_table"}}]},
            {"id": 3, "role": "tool", "tool_call_id": "c0", "content": "booked", "timestamp": 100.4},
            {"id": 4, "role": "user", "content": prompt, "timestamp": 100.6},
            {"id": 5, "role": "assistant", "content": "", "timestamp": 100.7,
             "tool_calls": [{"id": "c1", "function": {"name": "web_search"}}]},
            {"id": 6, "role": "tool", "tool_call_id": "c1", "content": "found", "timestamp": 100.8},
            {"id": 7, "role": "user", "content": "someone else", "timestamp": 101},
            {"id": 8, "role": "assistant", "content": "", "timestamp": 101,
             "tool_calls": [{"id": "c2", "function": {"name": "web_search"}}]}]
    server.answers.append({"json": {"data": list(reversed(rows)), "pagination": {"has_more": False}}})

    every, own = turns.turn_tool_calls(server.url, KEY, "api_1_abcd", since=100,
                                       prompt_sha=turns.prompt_digest(prompt))

    assert every == [("c0", "book_table", True), ("c1", "web_search", True), ("c2", "web_search", False)]
    assert own == [("c1", "web_search", True)]


def test_turn_tool_calls_without_the_turns_own_message_counts_nothing(server):
    rows = [{"id": 1, "role": "user", "content": "[Ayaka is writing.]\nEarlier", "timestamp": 100},
            {"id": 2, "role": "assistant", "content": "", "timestamp": 100,
             "tool_calls": [{"id": "c0", "function": {"name": "book_table"}}]},
            {"id": 3, "role": "tool", "tool_call_id": "c0", "content": "booked", "timestamp": 100}]
    server.answers.append({"json": {"data": list(reversed(rows)), "pagination": {"has_more": False}}})

    every, own = turns.turn_tool_calls(server.url, KEY, "api_1_abcd", since=100,
                                       prompt_sha=turns.prompt_digest("[Ayaka is writing.]\nBook it"))

    assert every == [("c0", "book_table", True)] and own == []
    server.answers.append({"json": {"data": list(reversed(rows)), "pagination": {"has_more": False}}})
    assert turns.turn_tool_calls(server.url, KEY, "api_1_abcd", since=100, prompt_sha=None)[1] == []
