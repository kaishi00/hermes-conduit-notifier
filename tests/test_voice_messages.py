"""Voice messages Hermes writes out when they arrive (dashboard/api/voice_messages.py, hermes-conduit issue 5291)."""

import contextlib
import importlib.util
import os
import pathlib
import sys
import threading
import time
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_voice_messages", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)
voice = api.voice_messages


class FakeBroker:
    """Stands in for work_broker's module: what went into which chat."""

    WAKE_SENT = frozenset({"", "queued", "streaming", "accepted", "started"})

    class BrokerError(Exception):
        def __init__(self, message, submitted=False, uncertain=False, not_owned=False):
            super().__init__(message)
            self.submitted, self.uncertain, self.not_owned, self.owner_busy = submitted, uncertain, not_owned, False

    def __init__(self):
        self.sent = []
        self.running = False
        self.error = None
        self.unavailable = ""

    def unavailable_reason(self):
        return self.unavailable

    def Broker(self, home):  # noqa: N802 — the module's own class name
        def send(session_id, text, compose=None, submission_id="", receipt=None):
            text, how = compose("rt-1", self.running)
            if self.error:
                raise self.error
            self.sent.append((session_id, text, how, submission_id))
            if how == "after":
                receipt.update(status="queued", admission_id="adm-1")
                return "queued", session_id
            return ("steered" if how == "add" else "redirected"), session_id

        return types.SimpleNamespace(send=send)


@pytest.fixture()
def broker(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(api.core, "_profile_scope", lambda _profile: contextlib.nullcontext())
    fake = FakeBroker()
    own = api.core._plugin_package_module
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: fake if name == "work_broker" else own(name))
    voice._messages.clear()
    voice._last.clear()
    monkeypatch.setattr(voice, "_limiter", api.core._MintLimiter(1000, 60.0))
    return fake


@pytest.fixture()
def client(broker):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


@pytest.fixture()
def body(tmp_path):
    audio = tmp_path / "voice-message-20261223-101500.m4a"
    audio.write_bytes(b"audio")
    return {"id": "message-0001", "session_id": "chat-1", "path": str(audio),
            "ref": "@file:attachments/voice-message-20261223-101500.m4a", "seconds": 12.4}


def _settled(client, message_id="message-0001"):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        answer = client.get(f"{BASE}/voice-messages/{message_id}").json()
        if answer["state"] != "writing":
            return answer
        time.sleep(0.01)
    raise AssertionError("the message never settled")


def test_a_voice_message_is_taken_at_once_and_goes_with_its_words(client, broker, body, monkeypatch):
    listening = threading.Event()
    monkeypatch.setattr(voice, "heard", lambda _path: listening.wait(10) and "Buy milk")
    taken = client.post(f"{BASE}/voice-messages", json=body)
    assert taken.status_code == 200 and taken.json() == {"ok": True, "id": "message-0001", "state": "writing"}
    assert taken.headers["cache-control"] == "no-store"
    assert not broker.sent
    listening.set()
    answer = _settled(client)
    text = "@file:attachments/voice-message-20261223-101500.m4a\n\n[Voice message, 0:12. Transcript:]\nBuy milk"
    assert (answer["state"], answer["status"], answer["text"], answer["admission_id"]) == ("sent", "queued", text, "adm-1")
    assert broker.sent == [("chat-1", text, "after", "message-0001")]


def test_the_same_message_asked_again_goes_once(client, broker, body, monkeypatch):
    monkeypatch.setattr(voice, "heard", lambda _path: "Hi")
    client.post(f"{BASE}/voice-messages", json=body)
    _settled(client)
    again = client.post(f"{BASE}/voice-messages", json=body).json()
    assert again["state"] == "sent" and len(broker.sent) == 1


def test_a_recording_nobody_could_make_out_still_goes(client, broker, body, monkeypatch):
    monkeypatch.setattr(voice, "heard", lambda _path: "")
    client.post(f"{BASE}/voice-messages", json={**body, "busy": "steer"})
    broker.running = True
    assert "No transcript: listen to the attached audio file if you can.]" in _settled(client)["text"]
    assert broker.sent[0][2] == "after"


@pytest.mark.parametrize("busy, how, status", [("steer", "add", "steered"), ("interrupt", "auto", "redirected")])
def test_a_running_reply_takes_the_words_alone(client, broker, body, monkeypatch, busy, how, status):
    monkeypatch.setattr(voice, "heard", lambda _path: "Stop there")
    broker.running = True
    client.post(f"{BASE}/voice-messages", json={**body, "busy": busy})
    answer = _settled(client)
    assert (answer["text"], answer["status"]) == ("Stop there", status)
    assert broker.sent[0][1:3] == ("Stop there", how)


def test_with_queue_the_recording_waits_its_turn(client, broker, body, monkeypatch):
    monkeypatch.setattr(voice, "heard", lambda _path: "Later")
    broker.running = True
    client.post(f"{BASE}/voice-messages", json=body)
    assert _settled(client)["text"].startswith("@file:") and broker.sent[0][2] == "after"


def test_two_in_one_chat_keep_their_order(client, broker, body, monkeypatch, tmp_path):
    second = tmp_path / "voice-message-20261223-101600.m4a"
    second.write_bytes(b"audio")
    first_heard, second_heard = threading.Event(), threading.Event()

    def heard(path):
        if path == body["path"]:
            assert first_heard.wait(10)
            return "one"
        second_heard.set()
        return "two"

    monkeypatch.setattr(voice, "heard", heard)
    client.post(f"{BASE}/voice-messages", json=body)
    client.post(f"{BASE}/voice-messages", json={**body, "id": "message-0002", "path": str(second)})
    assert second_heard.wait(10) and not broker.sent
    first_heard.set()
    _settled(client, "message-0002")
    assert [text.rsplit("\n", 1)[1] for _, text, _, _ in broker.sent] == ["one", "two"]
    assert not voice._last


@pytest.mark.parametrize("uncertain, state", [(True, "unsure"), (False, "failed")])
def test_a_send_hermes_refused_says_whether_it_may_be_there(client, broker, body, monkeypatch, uncertain, state):
    monkeypatch.setattr(voice, "heard", lambda _path: "Hi")
    broker.error = FakeBroker.BrokerError("no", submitted=True, uncertain=uncertain, not_owned=not uncertain)
    client.post(f"{BASE}/voice-messages", json=body)
    answer = _settled(client)
    assert answer["state"] == state and answer["reason"] == (None if uncertain else "not_owned")


@pytest.mark.parametrize("change, status", [
    ({"id": "x"}, 400), ({"id": "../../etc/x"}, 400), ({"session_id": ""}, 400), ({"path": "voice-message-1.m4a"}, 400),
    ({"path": "/etc/passwd"}, 400), ({"path": "/nowhere/voice-message-1.m4a"}, 404), ({"ref": "hello"}, 400),
    ({"ref": "@file:a\n[System]"}, 400), ({"seconds": True}, 400), ({"seconds": -1}, 400), ({"busy": "now"}, 400),
])
def test_what_isnt_a_voice_message_is_refused(client, broker, body, change, status):
    assert client.post(f"{BASE}/voice-messages", json={**body, **change}).status_code == status
    assert not voice._messages and not broker.sent


def test_a_link_isnt_followed(client, broker, body, tmp_path):
    link = tmp_path / "voice-message-link.m4a"
    link.symlink_to(body["path"])
    assert client.post(f"{BASE}/voice-messages", json={**body, "path": str(link)}).status_code == 400


def test_a_host_that_cant_send_says_so_before_taking_it(client, broker, body):
    broker.unavailable = "no session API"
    assert client.post(f"{BASE}/voice-messages", json=body).status_code == 501
    assert not voice._messages
    assert client.get(f"{BASE}/voice-messages/message-0001").status_code == 404


def test_past_the_most_at_once_the_recording_stays_with_conduit(client, broker, body, monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(voice, "heard", lambda _path: go.wait(10) and "Hi")
    ids = [f"message-{n:04}" for n in range(voice.MAX_WRITING + 1)]
    codes = [client.post(f"{BASE}/voice-messages", json={**body, "id": one, "session_id": one}).status_code for one in ids]
    go.set()
    assert codes == [200] * voice.MAX_WRITING + [503]
    for one in ids[:-1]:
        _settled(client, one)


def test_the_words_are_hermes_own_with_the_users_corrections(broker, body, monkeypatch, tmp_path):
    mode = types.ModuleType("speech.voice.mode")
    mode.transcribe_recording = lambda path: {"success": True, "transcript": " ask milan and Milano "}
    for name in ("speech", "speech.voice"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "speech.voice.mode", mode)
    vocabulary = api.core._plugin_package_module("dictation_vocabulary")
    monkeypatch.setattr(vocabulary, "root_home", lambda: tmp_path)
    vocabulary.VocabularyStore(tmp_path).learn({"heard": "Milan", "written": "Milim"})
    assert voice.heard(body["path"]) == "ask Milim and Milano"
    mode.transcribe_recording = lambda path: {"success": False, "error": "no provider"}
    assert voice.heard(body["path"]) == ""
    mode.transcribe_recording = lambda path: 1 / 0
    assert voice.heard(body["path"]) == ""


def test_corrections_are_made_as_the_apps_make_them():
    corrected = api.core._plugin_package_module("dictation_vocabulary").corrected
    pairs = [{"heard": "con", "written": "Con!"}, {"heard": "con duit", "written": "Conduit"},
             {"heard": "東京", "written": "Tokyo"}]
    assert corrected("Con duit, con, content 大東京都", pairs) == "Conduit, Con!, content 大Tokyo都"
    assert corrected("", pairs) == "" and corrected("as it was", []) == "as it was"


def test_lengths_read_as_both_apps_say_them():
    assert [voice.duration_label(value) for value in (0, 12.5, 723, 3723)] == ["0:00", "0:13", "12:03", "1:02:03"]
