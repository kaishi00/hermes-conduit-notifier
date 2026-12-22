"""The guest serving loop: the lease, dispatch, per-guest dedupe, and turns that stream to the guest."""
import http.server
import importlib.util
import json
import os
import pathlib
import re
import secrets
import sqlite3
import sys
import threading
import time
import types
from urllib.parse import urlsplit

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


for _name in ("sealing", "room_identity", "room_envelope", "room_mailbox", "guest_protocol", "room_links",
              "room_setup", "sqlite_journal", "guest_lane", "guest_ledger", "guest_records", "guest_turns",
              "guest_stream", "guest_chats", "guest_handlers", "guest_loop"):
    _load(f"conduit_push.{_name}", ROOT / f"{_name}.py")
envelope = sys.modules["conduit_push.room_envelope"]
protocol = sys.modules["conduit_push.guest_protocol"]
lane_module = sys.modules["conduit_push.guest_lane"]
ledger_module = sys.modules["conduit_push.guest_ledger"]
records_module = sys.modules["conduit_push.guest_records"]
turns = sys.modules["conduit_push.guest_turns"]
handlers = sys.modules["conduit_push.guest_handlers"]
loop_module = sys.modules["conduit_push.guest_loop"]

KEY = secrets.token_hex(32)


def _frame(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def reply_frames(text="Hello there.", run_id="run_1", tools=()):
    frames = [_frame("run.started", {"run_id": run_id})]
    for name, call_id, state in tools:
        frames.append(_frame(f"tool.{state}", {"tool_name": name, **({"tool_call_id": call_id} if call_id else {})}))
    frames += [_frame("assistant.delta", {"delta": text}), _frame("assistant.completed", {"content": text}),
               _frame("run.completed", {"usage": {"input_tokens": 3, "output_tokens": 2}}), _frame("done", {})]
    return frames


WAIT = object()  # a stream waits here for the next approval or stop POST


class Waits(list):
    """A stream's frames that hold at each WAIT until the API server gets an approval or a stop."""

    def __init__(self, api, frames):
        super().__init__(frames)
        self.api = api

    def __getitem__(self, index):
        if isinstance(index, slice):
            return self._go(list.__getitem__(self, index))
        return list.__getitem__(self, index)

    def _go(self, frames):
        for frame in frames:
            if frame is WAIT:
                if not self.api.posted.acquire(timeout=10):
                    return
                continue
            yield frame


def approval_frame(request_id, pattern="recursive delete", description="Delete the build folder",
                   command="rm -rf build", choices=("once", "session", "always", "deny"), session_id=None):
    data = {"event": "approval.request", "run_id": "run_1", "request_id": request_id, "pattern_key": pattern,
            "pattern_keys": [pattern], "command": command, "description": description, "choices": list(choices)}
    if session_id is not None:
        data["session_id"] = session_id
    return _frame("approval.request", data)


class FakeApi:
    """A stand-in API server: sessions, the chat stream, the runs' stop, the
    chat list and messages. ``stream`` makes a turn's frames; a ``gate`` holds
    every stream open until it is set."""

    def __init__(self):
        self.requests = []
        self.stream = lambda session_id, body: reply_frames()
        self.gate = None
        self.sessions = []
        self.messages = {}
        self.open = 0
        self.max_open = 0
        # Answers to POST /v1/runs/{id}/approval: a status and body, and a release of ``posted``
        # (as a stop does) for a stream that waits on one.
        self.approval_status = 200
        self.posted = threading.Semaphore(0)
        self._lock = threading.Lock()
        self._made = 0
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, body, status=200):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                path = urlsplit(self.path).path
                body = json.loads(raw) if raw else None
                with api._lock:
                    api.requests.append({"method": self.command, "path": path, "body": body})
                if self.command == "POST" and path == "/api/sessions":
                    with api._lock:
                        api._made += 1
                        made = f"api_{api._made}_chat"
                    return self._json({"session": {"id": made}})
                stop = re.fullmatch(r"/v1/runs/([^/]+)/stop", path)
                if self.command == "POST" and stop:
                    api.posted.release()
                    return self._json({"run_id": stop.group(1), "status": "stopping"})
                approval = re.fullmatch(r"/v1/runs/([^/]+)/approval", path)
                if self.command == "POST" and approval:
                    api.posted.release()
                    if api.approval_status != 200:
                        return self._json({"error": {"code": "approval_not_pending"}}, api.approval_status)
                    return self._json({"run_id": approval.group(1), "choice": (body or {}).get("choice"),
                                       "resolved": 1})
                chat = re.fullmatch(r"/api/sessions/([^/]+)/chat/stream", path)
                if self.command == "POST" and chat:
                    return self._stream(chat.group(1), body)
                if self.command == "GET" and path == "/api/sessions":
                    return self._json({"data": api.sessions})
                messages = re.fullmatch(r"/api/sessions/([^/]+)/messages", path)
                if self.command == "GET" and messages:
                    rows = api.messages.get(messages.group(1), [])
                    return self._json({"data": list(reversed(rows)), "pagination": {"has_more": False}})
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _stream(self, session_id, body):
                frames = api.stream(session_id, body)
                with api._lock:
                    api.open += 1
                    api.max_open = max(api.max_open, api.open)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(frames[0])
                    self.wfile.flush()
                    if api.gate is not None:
                        api.gate.wait(10)
                    for frame in frames[1:]:
                        self.wfile.write(frame)
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    with api._lock:
                        api.open -= 1

            do_GET = do_POST = do_DELETE = _answer

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def streams(self):
        return [r for r in self.requests if r["path"].endswith("/chat/stream")]

    def close(self):
        if self.gate is not None:
            self.gate.set()
        self.server.shutdown()
        self.server.server_close()


class FakeLane:
    """The lane, without a mailbox: ``deliver`` leaves an envelope for the next read."""

    def __init__(self):
        self.inbox = []
        self.sent = []
        self.reads = 0
        self._lock = threading.Lock()

    def deliver(self, peer, kind, body, message_id=None):
        header = envelope.Header(link=peer.id, sender=peer.inbox, recipient="owner",
                                 id=message_id or secrets.token_hex(8), kind=kind, at=0)
        self.inbox.append((peer, envelope.Opened(header=header, body=body, sender_sign=b"")))

    def read_once(self, wait):
        self.reads += 1
        items, self.inbox = self.inbox, []
        return items

    def send(self, peer, kind, message_id, body):
        with self._lock:
            self.sent.append((peer.id, kind, message_id, body))

    def to(self, peer, kind=None, *, with_accepts=False):
        """What went to the device, a send's accept left out unless asked for (``accepts``)."""
        device = peer if isinstance(peer, str) else peer.id
        with self._lock:
            return [s for s in self.sent if s[0] == device and (kind is None or s[1] == kind)
                    and (with_accepts or not (s[1] == protocol.REPLY and _is_accept(s[3])))]


def peer(device_id):
    return lane_module.GuestPeer(id=device_id, inbox=f"inbox-{device_id}", sign_public=b"\0" * 32,
                                 seal_public=b"\0" * 32, mailbox_url="http://mailbox.invalid",
                                 send_token="unused-token-1234")


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: (fake.url, KEY))
    yield fake
    fake.close()


@pytest.fixture
def root(tmp_path):
    return tmp_path / "hermes"


@pytest.fixture
def records(root):
    return records_module.GuestRecords(root, profile_names=lambda: {"laifu", "kumo"})


def add_guest(records, device_id, name="Ayaka", mode="shared", bots=("laifu",), cap=None):
    invite, secret = records.invite(name, mode, bots)
    taken = records.take_invite(invite.id, secret)
    guest = records.add_device(taken, records_module.Device(id=device_id, name="phone", joined_at=0, last_seen=0))
    if cap is not None:
        guest = records.update(guest.id, cap_per_day=cap)
    return guest


@pytest.fixture
def lane():
    return FakeLane()


def make_loop(root, lane, **kwargs):
    return loop_module.GuestLoop(root, home=root, lane=lane, profile_names=lambda: {"laifu", "kumo"}, **kwargs)


@pytest.fixture
def loop(root, lane):
    made = make_loop(root, lane)
    yield made
    made.stop()


def send(turn, text="Hi!", chat="new", bot="laifu", req=None, **more):
    body = {"req": req or f"q-{turn}", "turn": turn, "chat": chat, "text": text, **more}
    if bot is not None:
        body["bot"] = bot
    return body


def settle(loop):
    assert loop.wait_idle(10), "the turns didn't finish"


def replies(lane, device):
    """The device's replies, a send's accept left out (``accepts`` has those)."""
    return [s[3] for s in lane.to(device, protocol.REPLY)]


def accepts(lane, device):
    """A send's answers once its turn is in the ledger: ``{turn, chat}``."""
    return [s[3] for s in lane.to(device, protocol.REPLY, with_accepts=True) if _is_accept(s[3])]


def _is_accept(body):
    data = body.get("data")
    return body.get("ok") is True and isinstance(data, dict) and set(data) == {"turn", "chat"}


# --- Turns ---------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["private", "shared"])
def test_classic_turn_bound_to_current_grant(loop, lane, api, records, root, mode):
    guest = add_guest(records, "dev-a", mode=mode, bots=("laifu", "kumo"))
    device = peer("dev-a")
    api.stream = lambda session_id, body: reply_frames("Hello")

    def deliver(kind, body):
        lane.deliver(device, kind, body)
        assert loop.poll_once(wait=0) == 1
        settle(loop)

    deliver(protocol.BOTS, {"req": "roster-01", "classic_bot": "laifu"})
    marker = replies(lane, device)[-1]["data"]["classic"]
    assert len(marker) == 64
    deliver(protocol.CLASSIC, send("turn-0001", classic=marker))
    deliver(protocol.CLASSIC, send("turn-0001", req="repeat-01", classic=marker))
    ledger = ledger_module.Ledger(root)
    turn = ledger.get("turn-0001")
    assert turn.state == "done" and ledger.chat(turn.chat_id).mode == mode
    assert turn.guest_id == guest.id
    deliver(protocol.CLASSIC, send("turn-0002", bot="kumo", classic=marker))
    assert not replies(lane, device)[-1]["ok"]
    removed = records.update(guest.id, bots=("kumo",))
    records.update(guest.id, bots=guest.bots, grant_revision=removed.grant_revision)
    deliver(protocol.CLASSIC, send("turn-0003", classic=marker))
    assert not replies(lane, device)[-1]["ok"]
    assert len(api.streams()) == 1 and ledger.get("turn-0003") is None
    deliver(protocol.BOTS, {"req": "roster-02", "classic_bot": "laifu"})
    assert replies(lane, device)[-1]["data"]["classic"] != marker


def _classic(loop, lane, records):
    guest = add_guest(records, "dev-a", mode="shared", bots=("laifu",))
    device = peer("dev-a")
    lane.deliver(device, protocol.BOTS, {"req": "roster-01", "classic_bot": "laifu"})
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    return guest, device, replies(lane, device)[-1]["data"]["classic"]


def test_a_mode_change_while_a_classic_turn_begins_runs_nothing(loop, lane, api, records, monkeypatch):
    guest, device, marker = _classic(loop, lane, records)
    begin = loop.ledger.begin

    def changing(*args, **kwargs):
        made = begin(*args, **kwargs)
        records.update(guest.id, mode="private")  # the same bot, still granted
        return made

    monkeypatch.setattr(loop.ledger, "begin", changing)
    lane.deliver(device, protocol.CLASSIC, send("turn-0001", classic=marker))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    answer = replies(lane, device)[-1]
    assert answer["ok"] is False and answer["code"] == "not_yours"
    assert api.streams() == [] and not accepts(lane, device)
    assert loop.ledger.get("turn-0001").state not in ("running", "waiting")


def test_a_classic_turn_cannot_run_a_slash_command(loop, lane, api, records):
    _, device, marker = _classic(loop, lane, records)
    lane.deliver(device, protocol.CLASSIC, send("turn-0001", text="/model", classic=marker))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    answer = replies(lane, device)[-1]
    assert answer["ok"] is False and answer["code"] == "slash_refused"
    assert api.streams() == [] and loop.ledger.get("turn-0001") is None


def test_a_send_streams_and_closes_with_done_parts(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    device = peer("dev-a")
    long_text = "é" * 120_000
    api.stream = lambda session_id, body: reply_frames(long_text)
    lane.deliver(device, protocol.SEND, send("turn-0001", "Book us a table"))

    assert loop.poll_once(wait=0) == 1
    settle(loop)

    stream_request, = api.streams()
    assert stream_request["body"]["message"] == "[Ayaka is writing.]\nBook us a table"
    assert stream_request["body"]["author"] == {"id": guest.id, "name": "Ayaka", "kind": "guest"}
    sent = lane.to(device)
    kinds = [s[1] for s in sent]
    assert protocol.STREAM in kinds and kinds[-1] == protocol.DONE
    numbers = [s[3]["n"] for s in sent]
    assert numbers == list(range(len(sent)))
    assert [s[2] for s in sent] == [protocol.message_id("turn-0001", n) for n in numbers]
    done = [s[3] for s in sent if s[1] == protocol.DONE]
    assert len(done) >= 2 and "".join(d["text"] for d in done) == long_text
    assert done[-1]["usage"] == {"input_tokens": 3, "output_tokens": 2}

    ledger = ledger_module.Ledger(root)
    turn = ledger.get("turn-0001")
    assert turn.state == "done" and turn.text == long_text and turn.last_n == numbers[-1]
    assert turn.run_id == "run_1" and turn.guest_id == guest.id
    chat = ledger.chat(turn.chat_id)
    assert chat.started_by == guest.id and chat.mode == "shared" and chat.profile == "laifu"


def test_a_send_is_accepted_with_its_new_chats_id_before_its_envelopes(loop, lane, api, records, root):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: reply_frames("Hello")
    lane.deliver(device, protocol.SEND, send("turn-0011"))

    loop.poll_once(wait=0)
    settle(loop)

    chat_id = ledger_module.Ledger(root).get("turn-0011").chat_id
    assert chat_id != "new"
    assert accepts(lane, device) == [protocol.reply_body("q-turn-0011", {"turn": "turn-0011", "chat": chat_id})]
    everything = lane.to(device, with_accepts=True)
    assert everything[0][1] == protocol.REPLY and everything[0][2] == protocol.accept_id("q-turn-0011")
    assert everything[-1][1] == protocol.DONE


def test_a_redelivered_send_is_accepted_again(loop, lane, api, records, root):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    api.stream = lambda session_id, body: reply_frames("Hello")
    lane.deliver(device, protocol.SEND, send("turn-0012"))
    loop.poll_once(wait=0)
    settle(loop)
    lane.deliver(device, protocol.SEND, send("turn-0012"))  # the same request again, after the turn ended
    loop.poll_once(wait=0)

    chat_id = ledger_module.Ledger(root).get("turn-0012").chat_id
    assert accepts(lane, device) == [protocol.reply_body("q-turn-0012", {"turn": "turn-0012", "chat": chat_id})] * 2
    assert len(api.streams()) == 1


def test_a_repeated_send_starts_no_second_turn(loop, lane, api, records):
    add_guest(records, "dev-a")
    device = peer("dev-a")
    body = send("turn-0002")
    lane.deliver(device, protocol.SEND, body)
    lane.deliver(device, protocol.SEND, body)  # a mailbox redelivery in the same read

    assert loop.poll_once(wait=0) == 2
    settle(loop)
    lane.deliver(device, protocol.SEND, body)  # and a double tap after the turn ended
    loop.poll_once(wait=0)
    settle(loop)

    assert len(api.streams()) == 1
    assert len([r for r in api.requests if r["path"] == "/api/sessions"]) == 1
    closes = {s[2] for s in lane.to(device, protocol.DONE)}
    assert closes == {protocol.message_id("turn-0002", lane.to(device, protocol.DONE)[0][3]["n"])}


def test_another_guests_turn_id_is_not_theirs(loop, lane, api, records):
    add_guest(records, "dev-a")
    add_guest(records, "dev-b", name="Ben")
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0003"))
    loop.poll_once(wait=0)
    settle(loop)

    lane.deliver(peer("dev-b"), protocol.SEND, send("turn-0003", req="b-q-00001"))
    loop.poll_once(wait=0)
    settle(loop)

    assert replies(lane, "dev-b") == [protocol.reply_body("b-q-00001", code="not_yours")]
    assert lane.to(peer("dev-b"), protocol.DONE) == []
    assert len(api.streams()) == 1


def test_slash_text_is_refused_without_a_turn(loop, lane, api, records, root):
    add_guest(records, "dev-a")
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0004", "/model gpt-9"))

    loop.poll_once(wait=0)
    settle(loop)

    assert replies(lane, "dev-a") == [protocol.reply_body("q-turn-0004", code="slash_refused")]
    assert api.requests == []
    assert ledger_module.Ledger(root).get("turn-0004") is None


def test_the_daily_cap_refuses_the_next_send(loop, lane, api, records):
    add_guest(records, "dev-a", cap=1)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0005"))
    loop.poll_once(wait=0)
    settle(loop)

    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0006"))
    loop.poll_once(wait=0)
    settle(loop)

    assert replies(lane, "dev-a") == [protocol.reply_body("q-turn-0006", code="cap_reached")]
    assert len(api.streams()) == 1


def test_a_bot_that_isnt_theirs_is_refused(loop, lane, api, records):
    add_guest(records, "dev-a", bots=("laifu",))
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0007", bot="kumo"))

    loop.poll_once(wait=0)

    assert replies(lane, "dev-a") == [protocol.reply_body("q-turn-0007", code="not_yours")]
    assert api.requests == []


def test_a_send_into_a_chat_with_a_turn_running_is_busy(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    ledger = ledger_module.Ledger(root)
    ledger.add_chat(ledger_module.Chat("api_9_chat", "laifu", guest.id, "shared", 1))
    ledger.begin("turn-0008", guest.id, "api_9_chat", "laifu")
    assert loop.lease()
    loop._recovered = True  # that turn is this process's own, still running
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0009", chat="api_9_chat", bot=None))

    loop.poll_once(wait=0)

    assert replies(lane, "dev-a") == [protocol.reply_body("q-turn-0009", code="busy")]
    assert api.requests == []


def test_a_private_guest_cannot_send_into_another_chat(loop, lane, api, records, root):
    add_guest(records, "dev-a", mode="private")
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0010", chat="api_owner_chat", bot=None))

    loop.poll_once(wait=0)

    assert replies(lane, "dev-a") == [protocol.reply_body("q-turn-0010", code="not_yours")]
    assert api.requests == []


def test_a_failed_tool_record_stops_the_run_and_fails_the_turn(loop, lane, api, records, root, monkeypatch):
    add_guest(records, "dev-a")
    api.stream = lambda session_id, body: reply_frames(tools=[("book_table", "call_1", "started")])

    def broken(self, *args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ledger_module.Ledger, "tool", broken)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0011"))

    loop.poll_once(wait=0)
    settle(loop)

    assert [r["path"] for r in api.requests if "/v1/runs/" in r["path"]] == ["/v1/runs/run_1/stop"]
    sent = lane.to(peer("dev-a"))
    assert sent[-1][1] == protocol.FAILED and sent[-1][3]["code"] == "ledger_unavailable"
    assert not any(s[1] == protocol.STREAM and any(i["t"] == "tool" for i in s[3]["items"]) for s in sent)
    turn = ledger_module.Ledger(root).get("turn-0011")
    assert turn.state == "failed" and turn.failure == "ledger_unavailable"


def test_turns_past_the_limit_wait_their_turn(loop, lane, api, records):
    add_guest(records, "dev-a")
    api.gate = threading.Event()
    for number in range(6):
        lane.deliver(peer("dev-a"), protocol.SEND, send(f"turn-01{number:02d}"))

    assert loop.poll_once(wait=0) == 6
    deadline = time.monotonic() + 5
    while api.open < loop_module.MAX_CONCURRENT_TURNS and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)  # long enough for a fifth stream to open, if one could
    assert api.open == loop_module.MAX_CONCURRENT_TURNS
    api.gate.set()
    settle(loop)

    assert api.max_open == loop_module.MAX_CONCURRENT_TURNS
    assert len(api.streams()) == 6
    assert len(lane.to(peer("dev-a"), protocol.DONE)) == 6


# --- The record and the dedupe ------------------------------------------------------


def test_replaying_roster_and_history_after_a_grant_change_never_restores_removed_bot(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a", mode="private", bots=("laifu", "kumo"))
    loop.ledger.add_chat(ledger_module.Chat("api_private", "laifu", guest.id, "private", 1))
    api.sessions = [{"id": "api_private", "title": "Private", "last_active": 2, "source": "conduit_guest"}]

    def read():
        lane.deliver(peer("dev-a"), protocol.BOTS, {"req": "roster01"})
        lane.deliver(peer("dev-a"), protocol.CHATS, {"req": "history1", "bot": "laifu"})
        assert loop.poll_once(wait=0) == 2
        return replies(lane, "dev-a")[-2:]

    roster, history = read()
    assert [bot["id"] for bot in roster["data"]["bots"]] == ["laifu", "kumo"]
    assert history["data"]["chats"][0]["id"] == "api_private"
    records.update(guest.id, bots=("kumo",))
    roster, history = read()
    assert [bot["id"] for bot in roster["data"]["bots"]] == ["kumo"]
    assert history == protocol.reply_body("history1", code="not_yours")


def test_a_cached_reply_is_never_sent_to_another_guest(loop, lane, api, records, root):
    a = add_guest(records, "dev-a", name="Ayaka", mode="private")
    b = add_guest(records, "dev-b", name="Ben", mode="private")
    ledger = ledger_module.Ledger(root)
    ledger.add_chat(ledger_module.Chat("api_a_chat", "laifu", a.id, "private", 1))
    ledger.add_chat(ledger_module.Chat("api_b_chat", "laifu", b.id, "private", 1))
    api.sessions = [{"id": "api_a_chat", "title": "A's", "last_active": 2, "source": "conduit_guest"},
                    {"id": "api_b_chat", "title": "B's", "last_active": 1, "source": "conduit_guest"}]
    lane.deliver(peer("dev-a"), protocol.CHATS, {"req": "same0001", "bot": "laifu"})
    lane.deliver(peer("dev-b"), protocol.CHATS, {"req": "same0001", "bot": "laifu"})

    assert loop.poll_once(wait=0) == 2

    reply_a, = replies(lane, "dev-a")
    reply_b, = replies(lane, "dev-b")
    assert [c["id"] for c in reply_a["data"]["chats"]] == ["api_a_chat"]
    assert [c["id"] for c in reply_b["data"]["chats"]] == ["api_b_chat"]
    lists = len([r for r in api.requests if r["path"] == "/api/sessions"])

    lane.deliver(peer("dev-a"), protocol.CHATS, {"req": "same0001", "bot": "laifu"})
    loop.poll_once(wait=0)
    assert replies(lane, "dev-a") == [reply_a, reply_a]
    assert lane.to(peer("dev-a"), protocol.REPLY)[1][2] == protocol.reply_id("same0001")
    assert len([r for r in api.requests if r["path"] == "/api/sessions"]) == lists


def test_a_revoked_guests_repeat_request_gets_revoked(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    api.sessions = []
    lane.deliver(peer("dev-a"), protocol.CHATS, {"req": "list0001", "bot": "laifu"})
    loop.poll_once(wait=0)
    assert len(replies(lane, "dev-a")) == 1

    records.revoke(guest.id)
    lane.deliver(peer("dev-a"), protocol.CHATS, {"req": "list0001", "bot": "laifu"})
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0012"))
    loop.poll_once(wait=0)
    settle(loop)

    assert [s[1] for s in lane.to(peer("dev-a"))] == [protocol.REPLY, protocol.REVOKED, protocol.REVOKED]
    assert lane.to(peer("dev-a"), protocol.REVOKED)[0][3] == {}
    assert api.streams() == []


def test_an_unknown_device_gets_revoked(loop, lane, api, records):
    add_guest(records, "dev-a")  # a host with no guest at all never reads its inbox
    lane.deliver(peer("dev-x"), protocol.CHATS, {"req": "list0002", "bot": "laifu"})

    loop.poll_once(wait=0)

    assert [s[1] for s in lane.to(peer("dev-x"))] == [protocol.REVOKED]
    assert api.requests == []


def test_an_unreadable_record_or_ledger_refuses_with_nothing_read(loop, lane, api, records, root, monkeypatch):
    add_guest(records, "dev-a")

    def unreadable(self, *args):
        raise records_module.GuestRecordError("unreadable", "nope")

    monkeypatch.setattr(records_module.GuestRecords, "by_device", unreadable)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0013"))
    loop.poll_once(wait=0)
    monkeypatch.undo()
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: (api.url, KEY))

    def locked(self, *args):
        raise ledger_module.LedgerReadError("OperationalError")

    monkeypatch.setattr(ledger_module.Ledger, "reply", locked)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0014"))
    loop.poll_once(wait=0)
    settle(loop)

    assert replies(lane, "dev-a") == [protocol.reply_body("q-turn-0013", code="unavailable"),
                                      protocol.reply_body("q-turn-0014", code="unavailable")]
    assert api.requests == []


def test_unknown_and_malformed_envelopes_are_dropped(loop, lane, api, records):
    add_guest(records, "dev-a")
    lane.deliver(peer("dev-a"), "guest.wave", {"req": "wave0001"})
    lane.deliver(peer("dev-a"), protocol.SEND, {"turn": "turn-0015", "chat": "new", "text": "no req"})

    assert loop.poll_once(wait=0) == 0
    assert lane.sent == [] and api.requests == []


# --- The lease and restarts ---------------------------------------------------------------


def test_a_second_process_without_the_lease_reads_nothing(loop, root, records):
    add_guest(records, "dev-a")
    loop.poll_once(wait=0)
    other_lane = FakeLane()
    other_lane.deliver(peer("dev-a"), protocol.CHATS, {"req": "list0003", "bot": "laifu"})
    other = make_loop(root, other_lane)
    try:
        assert other.poll_once(wait=0) == 0
        assert other_lane.reads == 0 and other_lane.sent == []
        loop.stop()
        assert other.lease() is True
    finally:
        other.stop()


def _crash(root, guest_id, turn_id, chat_id, tools, prompt=None, guest_chat=True):
    """What a process that died mid-turn leaves in the ledger."""
    ledger = ledger_module.Ledger(root)
    if guest_chat:
        ledger.add_chat(ledger_module.Chat(chat_id, "laifu", guest_id, "shared", 1))
    ledger.begin(turn_id, guest_id, chat_id, "laifu",
                 prompt_sha=turns.prompt_digest(prompt) if prompt is not None else None)
    for call_id, name, state in tools:
        ledger.tool(turn_id, call_id, name, state)
    return ledger


def test_restart_ends_orphans_as_lost_with_their_tools(root, lane, api, records):
    guest = add_guest(records, "dev-a")
    ledger = _crash(root, guest.id, "turn-0016", "api_16_chat", [(None, "book_table", "started")])
    _crash(root, guest.id, "turn-0017", "api_17_chat", [(None, "book_table", "started")],
           prompt="[Ayaka is writing.]\nBook it")
    started = ledger.get("turn-0017").started_at
    api.messages["api_17_chat"] = [
        {"id": 1, "role": "user", "content": "[Ayaka is writing.]\nBook it", "timestamp": started},
        {"id": 2, "role": "assistant", "content": "", "timestamp": started,
         "tool_calls": [{"id": "c1", "function": {"name": "book_table"}}]},
        {"id": 3, "role": "tool", "tool_call_id": "c1", "content": "booked", "timestamp": started}]

    restarted = make_loop(root, lane)
    try:
        restarted.poll_once(wait=0)
    finally:
        restarted.stop()

    lost = ledger.get("turn-0016")
    assert lost.state == "lost"
    assert handlers.lost_tools(lost) == [{"name": "book_table", "state": "unknown"}]
    recorded = ledger.get("turn-0017")
    assert recorded.state == "lost"
    assert handlers.lost_tools(recorded) == [{"name": "book_table", "state": "done"}]


def test_a_transcript_never_downgrades_a_recorded_tool(root, lane, api, records):
    guest = add_guest(records, "dev-a")
    ledger = _crash(root, guest.id, "turn-0018", "api_18_chat",
                    [(None, "web_search", "started"), (None, "web_search", "failed")])
    api.messages["api_18_chat"] = []

    restarted = make_loop(root, lane)
    try:
        restarted.poll_once(wait=0)
    finally:
        restarted.stop()

    assert handlers.lost_tools(ledger.get("turn-0018")) == [{"name": "web_search", "state": "failed"}]


def test_a_tool_run_twice_reports_each_call(root, lane, api, records):
    add_guest(records, "dev-a")
    api.gate = threading.Event()
    api.stream = lambda session_id, body: [
        _frame("run.started", {"run_id": "run_2"}) + _frame("tool.started", {"tool_name": "book_table"})
        + _frame("tool.completed", {"tool_name": "book_table"}) + _frame("tool.started", {"tool_name": "book_table"}),
        _frame("done", {})]
    first = make_loop(root, lane)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0019"))
    first.poll_once(wait=0)
    ledger = ledger_module.Ledger(root)
    deadline = time.monotonic() + 5
    while len(ledger.get("turn-0019").tools) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    while ledger.get("turn-0019").tools[-1][2] != "started" and time.monotonic() < deadline:
        time.sleep(0.01)
    first.stop()  # the process "dies" with the second call started

    restarted = make_loop(root, lane)
    try:
        restarted.poll_once(wait=0)
        turn = ledger.get("turn-0019")
        assert turn.state == "lost"
        assert handlers.lost_tools(turn) == [{"name": "book_table", "state": "done"},
                                             {"name": "book_table", "state": "unknown"}]
    finally:
        restarted.stop()
        api.gate.set()  # the first process's worker, still streaming, now ends
        settle(first)

    # Its end found the turn already lost: the ledger keeps lost and no second close goes.
    assert ledger.get("turn-0019").state == "lost"
    assert lane.to(peer("dev-a"), protocol.DONE) == [] and lane.to(peer("dev-a"), protocol.FAILED) == []


def test_a_repeated_send_of_an_ended_turn_resends_its_close(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    _crash(root, guest.id, "turn-0020", "api_20_chat", [(None, "book_table", "started")])
    loop.poll_once(wait=0)  # ends it lost
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0020", chat="api_20_chat", bot=None))

    loop.poll_once(wait=0)

    (kind, body), = [(s[1], s[3]) for s in lane.to(peer("dev-a"))]
    assert kind == protocol.FAILED
    assert body["code"] == "lost" and body["tools"] == [{"name": "book_table", "state": "unknown"}]
    assert api.streams() == []


def test_start_is_one_loop_per_root(root, monkeypatch):
    monkeypatch.setattr(loop_module.GuestLoop, "_run", lambda self, stop: stop.wait())
    first = loop_module.start(root, root)
    try:
        assert loop_module.start(root, root) is first
        assert first.running
    finally:
        first.stop()
        loop_module._loops.pop(str(pathlib.Path(root)), None)


def _until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


def test_a_read_that_returns_after_stop_handles_nothing(root, api, records):
    add_guest(records, "dev-a")

    class StoppingLane(FakeLane):
        def read_once(self, wait):
            items = super().read_once(wait)
            stopping.stop()  # stop() came while the read was out
            return items

    lane = StoppingLane()
    stopping = make_loop(root, lane)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0030"))
    try:
        assert stopping.poll_once(wait=0) == 0
        assert stopping.poll_once(wait=0) == 0 and lane.reads == 1  # stopped: no more reads
    finally:
        stopping.stop()
    assert lane.sent == [] and api.requests == []
    assert ledger_module.Ledger(root).get("turn-0030") is None


def test_stop_then_start_runs_a_fresh_reader(root, api, records, monkeypatch):
    monkeypatch.setattr(loop_module, "STOP_JOIN_S", 0.05)
    add_guest(records, "dev-a")

    class SlowLane(FakeLane):
        """Its first read is a long poll the test lets go; the rest come back at once."""

        def __init__(self):
            super().__init__()
            self.reading = threading.Event()
            self.release = threading.Event()
            self.in_flight = []

        def read_once(self, wait):
            if self.reads == 0:
                self.reads += 1
                self.reading.set()
                assert self.release.wait(5)
                return self.in_flight
            time.sleep(0.005)
            return super().read_once(wait)

    lane = SlowLane()
    lane.in_flight = [(peer("dev-a"), envelope.Opened(
        header=envelope.Header(link="dev-a", sender="inbox-dev-a", recipient="owner", id="m1",
                               kind=protocol.CHATS, at=0),
        body={"req": "late0001", "bot": "laifu"}, sender_sign=b""))]
    restartable = make_loop(root, lane)
    try:
        restartable.start()
        assert lane.reading.wait(5)
        old = restartable._thread
        restartable.stop()
        assert not restartable.running
        restartable.start()
        assert restartable.running and restartable._thread is not old
        lane.release.set()  # the old reader's read comes back after its stop
        old.join(5)
        assert not old.is_alive()
        lane.deliver(peer("dev-a"), protocol.CHATS, {"req": "next0001", "bot": "laifu"})
        assert _until(lambda: replies(lane, "dev-a"))
    finally:
        restartable.stop()
    assert [r["req"] for r in replies(lane, "dev-a")] == ["next0001"]


def test_an_owner_chat_overlap_stays_unknown_without_a_call_id(root, lane, api, records):
    guest = add_guest(records, "dev-a")
    prompt = "[Ayaka is writing.]\nBook it"
    ledger = _crash(root, guest.id, "turn-0031", "api_owner_chat",
                    [(None, "book_table", "started"), ("c9", "web_search", "started")],
                    prompt=prompt, guest_chat=False)
    started = ledger.get("turn-0031").started_at
    api.messages["api_owner_chat"] = [
        {"id": 1, "role": "user", "content": prompt, "timestamp": started},
        # The owner's own turn, overlapping in their chat: its book_table isn't the guest's.
        {"id": 2, "role": "assistant", "content": "", "timestamp": started,
         "tool_calls": [{"id": "c1", "function": {"name": "book_table"}},
                        {"id": "c9", "function": {"name": "web_search"}}]},
        {"id": 3, "role": "tool", "tool_call_id": "c1", "content": "booked", "timestamp": started},
        {"id": 4, "role": "tool", "tool_call_id": "c9", "content": "found", "timestamp": started}]

    restarted = make_loop(root, lane)
    try:
        restarted.poll_once(wait=0)
    finally:
        restarted.stop()

    assert handlers.lost_tools(ledger.get("turn-0031")) == [{"name": "book_table", "state": "unknown"},
                                                            {"name": "web_search", "state": "done"}]


def test_a_row_before_the_turns_own_message_is_not_counted(root, lane, api, records):
    guest = add_guest(records, "dev-a")
    prompt = "[Ayaka is writing.]\nBook it again"
    ledger = _crash(root, guest.id, "turn-0032", "api_32_chat", [(None, "book_table", "started")],
                    prompt=prompt)
    started = ledger.get("turn-0032").started_at
    api.messages["api_32_chat"] = [
        {"id": 1, "role": "user", "content": "[Ayaka is writing.]\nBook it", "timestamp": started + 0.1},
        {"id": 2, "role": "assistant", "content": "", "timestamp": started + 0.2,
         "tool_calls": [{"id": "c1", "function": {"name": "book_table"}}]},
        {"id": 3, "role": "tool", "tool_call_id": "c1", "content": "booked", "timestamp": started + 0.3},
        {"id": 4, "role": "user", "content": prompt, "timestamp": started + 0.6}]

    restarted = make_loop(root, lane)
    try:
        restarted.poll_once(wait=0)
    finally:
        restarted.stop()

    assert handlers.lost_tools(ledger.get("turn-0032")) == [{"name": "book_table", "state": "unknown"}]


def test_a_capped_send_is_answered_again_after_the_cap_resets(root, lane, api, records):
    now = [time.time()]
    capped = make_loop(root, lane, clock=lambda: now[0])
    add_guest(records, "dev-a", cap=1)
    try:
        lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0033"))
        capped.poll_once(wait=0)
        settle(capped)
        lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0034"))
        capped.poll_once(wait=0)
        assert replies(lane, "dev-a") == [protocol.reply_body("q-turn-0034", code="cap_reached")]

        now[0] += 86400  # tomorrow: the same send, asked again, runs
        lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0034"))
        capped.poll_once(wait=0)
        settle(capped)
    finally:
        capped.stop()
    assert len(api.streams()) == 2
    assert {s[3]["turn"] for s in lane.to(peer("dev-a"), protocol.DONE)} == {"turn-0033", "turn-0034"}


def test_a_failed_batch_record_stops_the_run_and_fails_the_turn(loop, lane, api, records, root, monkeypatch):
    add_guest(records, "dev-a")

    def broken(self, *args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ledger_module.Ledger, "batch", broken)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0035"))

    loop.poll_once(wait=0)
    settle(loop)

    assert [r["path"] for r in api.requests if "/v1/runs/" in r["path"]] == ["/v1/runs/run_1/stop"]
    (_, kind, message_id, body), = lane.to(peer("dev-a"))
    assert kind == protocol.FAILED and body["code"] == "ledger_unavailable" and body["n"] == 0
    assert message_id == protocol.message_id("turn-0035", 0)
    turn = ledger_module.Ledger(root).get("turn-0035")
    assert (turn.state, turn.failure, turn.last_n) == ("failed", "ledger_unavailable", 0)


def test_an_orphan_that_could_not_be_ended_is_tried_again(root, lane, api, records, monkeypatch):
    guest = add_guest(records, "dev-a")
    ledger = _crash(root, guest.id, "turn-0036", "api_36_chat", [])
    real = loop_module.GuestLoop._end_lost
    calls = []

    def flaky(self, turn):
        calls.append(turn.id)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(self, turn)

    monkeypatch.setattr(loop_module.GuestLoop, "_end_lost", flaky)
    restarted = make_loop(root, lane)
    try:
        restarted.poll_once(wait=0)
        assert ledger.get("turn-0036").state == "running"
        restarted.poll_once(wait=0)
    finally:
        restarted.stop()
    assert calls == ["turn-0036", "turn-0036"]
    assert ledger.get("turn-0036").state == "lost"


def test_an_unexpected_handler_error_answers_unavailable_and_is_not_kept(loop, lane, api, records, monkeypatch):
    add_guest(records, "dev-a")

    def broken(home, profile):
        raise OSError("config unreadable")

    monkeypatch.setattr(turns, "api_endpoint", broken)
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0037"))
    assert loop.poll_once(wait=0) == 1
    assert replies(lane, "dev-a") == [protocol.reply_body("q-turn-0037", code="unavailable")]

    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: (api.url, KEY))
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0037"))
    loop.poll_once(wait=0)
    settle(loop)
    assert len(api.streams()) == 1
    assert lane.to(peer("dev-a"), protocol.DONE)


def test_a_kind_the_protocol_doesnt_know_is_not_logged_verbatim(loop, lane, records, caplog):
    add_guest(records, "dev-a")
    lane.deliver(peer("dev-a"), "guest.wave\nforged log line", {"req": "wave0002"})

    with caplog.at_level("INFO", logger="conduit_push.guest_loop"):
        assert loop.poll_once(wait=0) == 0

    assert "forged" not in caplog.text and "wave" not in caplog.text
    assert "other" in caplog.text


# --- Final fix wave: one huge message never stops a chat's history paging ------------------


def test_a_huge_message_is_cut_so_the_history_keeps_paging():
    protocol = sys.modules["conduit_push.guest_protocol"]
    history = [{"id": 1, "role": "user", "text": "first", "at": 1},
               {"id": 2, "role": "assistant", "text": "é" * 300_000, "at": 2},
               {"id": 3, "role": "user", "text": "third", "at": 3},
               {"id": 4, "role": "assistant", "text": "fourth", "at": 4}]

    def page(before):
        older = [m for m in history if before is None or m["id"] < before]
        return {"messages": [dict(m) for m in older[-40:]], "more": len(older) > 40}

    seen, before = [], None
    for _ in range(10):
        body = handlers._fitted("req-page-0001", page(before))
        assert body["ok"] is True, body
        assert protocol.encoded_len(body) <= protocol.DONE_PART_BYTES
        messages = body["data"]["messages"]
        assert messages
        seen = messages + seen
        if not body["data"]["more"]:
            break
        before = messages[0]["id"]
    assert [m["id"] for m in seen] == [1, 2, 3, 4]
    cut = seen[1]
    assert cut["truncated"] is True and cut["role"] == "assistant" and cut["at"] == 2
    assert cut["text"] and history[1]["text"].startswith(cut["text"])
    assert all("truncated" not in m for m in seen if m["id"] != 2)
    assert [m["text"] for m in seen if m["id"] != 2] == ["first", "third", "fourth"]


# --- Final fix wave: a host with no guests gets no files and no watcher ------------------------


def test_a_host_with_no_guests_gets_no_files_or_watcher(root, lane, records, monkeypatch):
    monkeypatch.setattr(loop_module, "IDLE_S", 0.01)
    root.mkdir(parents=True)
    made = make_loop(root, lane)
    passes = threading.Semaphore(0)
    real = made._has_work

    def has_work():
        found = real()
        passes.release()
        return found

    watched = threading.Event()
    made._has_work = has_work
    made._watch = lambda stop: watched.set()
    try:
        assert made.poll_once(wait=0) == 0
        made.start()
        for _ in range(3):  # the reader's own passes
            assert passes.acquire(timeout=5)
        assert not (root / "conduit-guests").exists()
        assert not watched.is_set() and lane.reads == 0
        # A guest arrives: the reader takes the lease and the watcher starts.
        add_guest(records, "dev-a")
        assert watched.wait(5)
        assert (root / "conduit-guests" / loop_module.LEASE_NAME).exists()
    finally:
        made.stop()


def test_an_orphaned_turn_keeps_the_loop_working_with_no_guests(root, lane, api, records):
    ledger = ledger_module.Ledger(root)
    ledger.begin("turn-orphan", "g_gone", "c_gone", "laifu")
    loop = make_loop(root, lane)
    try:
        assert loop.records.all() == [] and loop._has_work()
        loop.poll_once(wait=0)
        assert ledger.get("turn-orphan").state == "lost"
    finally:
        loop.stop()


def test_an_old_recovery_does_not_mark_a_new_lease_recovered(root, lane, records):
    loop = make_loop(root, lane)
    try:
        loop._lease_gen = 2
        loop._recover(generation=1)
        assert loop._recovered is False
        loop._recover(generation=2)
        assert loop._recovered is True
    finally:
        loop.stop()


def test_loop_housekeeping_sweeps_unfinished_uploads(root, lane, api, records):
    import base64
    import hashlib
    files = sys.modules["conduit_push.guest_files"]
    clock = [1_800_000_000.0]
    loop = make_loop(root, lane, clock=lambda: clock[0])
    try:
        guest = add_guest(records, "dev-a")
        data = os.urandom(protocol.CHUNK_BYTES + 10)
        folder = "20261219-" + "e" * 32
        loop.files.take_chunk(guest.id, {"req": "req_up000001", "upload": folder, "name": "a.jpg",
                                         "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                                         "i": 0, "of": 2, "data": base64.b64encode(data[:protocol.CHUNK_BYTES]).decode()})
        incoming = root / "conduit-guests" / "incoming" / guest.id / folder
        assert incoming.exists()
        clock[0] += files.INCOMING_TTL_S + 1
        loop.poll_once(wait=0)
        assert not incoming.exists()
    finally:
        loop.stop()


def test_a_turn_pool_waits_for_every_job_sharing_a_key(root, lane, records):
    pool = loop_module._TurnPool(1)
    gate = threading.Event()
    done = []
    pool.submit("same", lambda: (gate.wait(5), done.append(1)))
    pool.submit("same", lambda: (gate.wait(5), done.append(2)))
    assert pool.alive() == {"same"}
    gate.set()
    assert pool.wait_idle(5)
    assert sorted(done) == [1, 2]
