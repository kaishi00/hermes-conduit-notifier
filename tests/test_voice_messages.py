"""Voice messages Hermes writes out when they arrive (dashboard/api/voice_messages.py, hermes-conduit issue 5291)."""

import contextlib
import hashlib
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
        self.turn_ended = False
        self.redirect_waits = False
        self.status = "queued"
        self.error = None
        self.unavailable = ""

    def unavailable_reason(self):
        return self.unavailable

    @property
    def Broker(self):  # noqa: N802 — the module's own class name
        fake = self

        class Broker:
            def __init__(self, home):
                pass

            def send(self, session_id, text, compose=None, submission_id="", receipt=None):
                text, how, alone = compose("rt-1", fake.running)
                if fake.error:
                    raise fake.error
                if how == "auto" and fake.redirect_waits:
                    fake.sent.append((session_id, text, how, submission_id))
                    return "queued", session_id
                if how != "after" and fake.turn_ended:
                    text, how = alone, "after"
                fake.sent.append((session_id, text, how, submission_id))
                if how == "after":
                    receipt.update(status=fake.status, admission_id="adm-1")
                    return "queued", session_id
                return ("steered" if how == "add" else "redirected"), session_id

        return Broker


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


@pytest.mark.parametrize("busy", ["steer", "interrupt"])
def test_a_reply_that_ends_first_leaves_the_whole_message_for_the_next_turn(client, broker, body, monkeypatch, busy):
    monkeypatch.setattr(voice, "heard", lambda _path: "Stop there")
    broker.running = broker.turn_ended = True
    client.post(f"{BASE}/voice-messages", json={**body, "busy": busy})
    answer = _settled(client)
    assert answer["text"] == broker.sent[0][1] == voice.prompt_text(12.4, "Stop there", body["ref"])
    assert answer["admission_id"] == "adm-1"


def test_words_hermes_holds_behind_the_reply_go_once(client, broker, body, monkeypatch):
    """A redirect answered "queued": Hermes has the words, so the recording doesn't follow with them again."""
    monkeypatch.setattr(voice, "heard", lambda path: "stop there")
    broker.running = broker.redirect_waits = True
    client.post(f"{BASE}/voice-messages", json={**body, "busy": "interrupt"})
    said = _settled(client)
    assert (said["state"], said["status"], said["text"]) == ("sent", "redirected", "stop there")
    assert len(broker.sent) == 1


def test_a_turn_hermes_cant_vouch_for_is_unsure(client, broker, body, monkeypatch):
    monkeypatch.setattr(voice, "heard", lambda _path: "Hi")
    broker.status = "unknown"
    client.post(f"{BASE}/voice-messages", json=body)
    assert _settled(client)["state"] == "unsure"


def test_the_turn_hears_where_the_message_was_sent_from(client, broker, body, monkeypatch):
    kept, dropped = [], []
    monkeypatch.setattr(voice, "heard", lambda path: "what's this page")
    monkeypatch.setattr(api.chats, "record_turn_surface", kept.append)
    monkeypatch.setattr(api.chats, "discard_turn_surface", dropped.append)
    page = {"url": "https://example.com/a"}
    client.post(f"{BASE}/voice-messages", json={**body, "turn_surface": {"surface": "mac", "input": "typed", "browser": page}})
    text = _settled(client)["text"]
    named = {"session_id": "rt-1", "text_sha256": hashlib.sha256(text.encode()).hexdigest()}
    assert kept == [{"surface": "mac", "input": "typed", "browser": page, **named}] and dropped == []
    # One that didn't go leaves no report for the same words sent from elsewhere.
    broker.error = broker.BrokerError("no", submitted=True)
    client.post(f"{BASE}/voice-messages", json={**body, "id": "message-0002", "turn_surface": {"surface": "mac"}})
    assert _settled(client, "message-0002")["state"] == "failed"
    assert dropped == [named]
    # Words a running reply takes may start a turn alone: a redirect Hermes puts behind it does.
    kept.clear()
    broker.error, broker.running = None, True
    client.post(f"{BASE}/voice-messages", json={**body, "id": "message-0003", "busy": "interrupt", "turn_surface": {"surface": "mac"}})
    assert _settled(client, "message-0003")["text"] == "what's this page"
    assert [report["text_sha256"] for report in kept] == [hashlib.sha256(said.encode()).hexdigest() for said in (text, "what's this page")]


def test_a_surface_the_plugin_doesnt_know_never_stops_the_message(client, broker, body, monkeypatch):
    monkeypatch.setattr(voice, "heard", lambda path: "hello")
    client.post(f"{BASE}/voice-messages", json={**body, "turn_surface": {"surface": "toaster"}})
    assert _settled(client)["state"] == "sent"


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


def test_one_that_fails_early_keeps_the_next_behind_the_first(client, broker, body, monkeypatch):
    first_heard, third_heard = threading.Event(), threading.Event()

    def heard(_path):
        name = threading.current_thread().name
        if not first.is_set():
            first.set()
            assert first_heard.wait(10)
            return "one"
        if not second.is_set():
            second.set()
            raise SystemExit(name)
        third_heard.set()
        return "three"

    first, second = threading.Event(), threading.Event()
    monkeypatch.setattr(voice, "heard", heard)
    for number, reached in ((1, first), (2, second), (3, third_heard)):
        client.post(f"{BASE}/voice-messages", json={**body, "id": f"message-000{number}"})
        assert reached.wait(10)
    time.sleep(0.05)
    assert not broker.sent
    first_heard.set()
    _settled(client, "message-0003")
    assert [text.rsplit("\n", 1)[1] for _, text, _, _ in broker.sent] == ["one", "three"]


def test_a_live_id_and_its_stored_one_are_one_chat(client, broker, body, monkeypatch):
    monkeypatch.setattr(api.watch_jobs, "_tui_session_api",
                        lambda: types.SimpleNamespace(_sessions={"live-1": {"session_key": "chat-1"}}))
    go = threading.Event()
    monkeypatch.setattr(voice, "heard", lambda _path: go.wait(10) and "Hi")
    client.post(f"{BASE}/voice-messages", json={**body, "session_id": "live-1"})
    client.post(f"{BASE}/voice-messages", json={**body, "id": "message-0002"})
    assert [chat for _, chat in voice._last] == ["chat-1"]
    go.set()
    _settled(client, "message-0002")
    assert [sent[0] for sent in broker.sent] == ["chat-1", "chat-1"]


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


def _recording(folder):
    folder.mkdir(parents=True, exist_ok=True)
    audio = folder / "voice-message-20261223-101700.m4a"
    audio.write_bytes(b"audio")
    return str(audio)


@pytest.fixture()
def hosted(broker, monkeypatch, tmp_path):
    """An install whose files are kept to one folder, its Hermes home elsewhere."""
    home, files = tmp_path / "hermes", tmp_path / "files"
    files.mkdir()
    monkeypatch.setattr(api.core, "_calls_home", lambda: home)
    monkeypatch.setattr(api.workspace, "_managed_boundary", lambda: str(files))
    monkeypatch.setattr(voice, "heard", lambda path: "Hi")
    return types.SimpleNamespace(home=home, files=files)


def test_a_hosted_install_takes_its_own_folders_recordings(client, broker, body, hosted):
    # Hermes puts what a chat is sent in the profile's attachments, outside the files folder here.
    for number, folder in enumerate((hosted.home / "attachments", hosted.files / "work")):
        sent = {**body, "id": f"message-1{number:03}", "path": _recording(folder)}
        assert client.post(f"{BASE}/voice-messages", json=sent).status_code == 200, folder
        assert _settled(client, sent["id"])["state"] == "sent"


def test_a_hosted_install_reads_no_recording_outside_them(client, broker, body, hosted, monkeypatch, tmp_path):
    heard = []
    monkeypatch.setattr(voice, "heard", lambda path: heard.append(path) or "Hi")
    linked = hosted.files / "linked"
    _recording(tmp_path / "elsewhere")
    linked.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    for path in (_recording(tmp_path / "elsewhere"), _recording(tmp_path / "files-old"),
                 _recording(tmp_path / "other-profile" / "attachments"),
                 str(linked / "voice-message-20261223-101700.m4a")):
        answer = client.post(f"{BASE}/voice-messages", json={**body, "path": path})
        assert answer.status_code == 400 and "files settings" in answer.json()["detail"], path
    assert heard == [] and not voice._messages and not broker.sent


def test_an_unreadable_files_limit_leaves_the_attachments_alone(client, broker, body, hosted, monkeypatch):
    def unknown():
        raise api.workspace._BoundaryUnknown()

    monkeypatch.setattr(api.workspace, "_managed_boundary", unknown)
    assert client.post(f"{BASE}/voice-messages", json={**body, "path": _recording(hosted.files)}).status_code == 400
    sent = {**body, "path": _recording(hosted.home / "attachments")}
    assert client.post(f"{BASE}/voice-messages", json=sent).status_code == 200
    assert _settled(client)["state"] == "sent"


def test_a_personal_install_reads_a_recording_anywhere_but_with_the_keys(client, broker, body, monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "heard", lambda path: "Hi")
    sent = {**body, "path": _recording(tmp_path / "project")}
    assert client.post(f"{BASE}/voice-messages", json=sent).status_code == 200
    assert _settled(client)["state"] == "sent"
    kept = {**body, "id": "message-0002", "path": _recording(tmp_path / ".ssh")}
    assert client.post(f"{BASE}/voice-messages", json=kept).status_code == 400
    # Hermes' own list counts as well.
    files = types.ModuleType("hermes_cli.web_routers.files")
    files._is_sensitive_path = lambda path: "vault" in path.parts
    for name in ("hermes_cli", "hermes_cli.web_routers"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_routers.files", files)
    kept = {**body, "id": "message-0003", "path": _recording(tmp_path / "vault")}
    assert client.post(f"{BASE}/voice-messages", json=kept).status_code == 400


def test_a_host_that_cant_send_says_so_before_taking_it(client, broker, body):
    broker.unavailable = "no session API"
    assert client.post(f"{BASE}/voice-messages", json=body).status_code == 501
    assert not voice._messages
    assert client.get(f"{BASE}/voice-messages/message-0001").status_code == 404


def test_a_broker_from_before_the_update_isnt_handed_one(client, broker, body, monkeypatch):
    old = type("Broker", (), {"send": lambda self, session_id, text, how="auto": None})
    monkeypatch.setattr(type(broker), "Broker", old)
    answer = client.post(f"{BASE}/voice-messages", json=body)
    assert answer.status_code == 501 and "Restart" in answer.json()["detail"]
    assert not voice._messages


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
    accented = [{"heard": "cafe", "written": "Coffee"}, {"heard": "Zoe\u0308", "written": "Zoey"}]
    assert corrected("cafe\u0301 cafe Zo\u00eb", accented) == "caf\u00e9 Coffee Zoey"
    assert corrected("", pairs) == "" and corrected("as it was", []) == "as it was"


def test_lengths_read_as_both_apps_say_them():
    assert [voice.duration_label(value) for value in (0, 12.5, 723, 3723)] == ["0:00", "0:13", "12:03", "1:02:03"]
