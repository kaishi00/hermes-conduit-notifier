"""A guest's send naming their uploads: pictures go as image parts, other files and voice as @file: lines."""
import base64
import hashlib
import os
import sys

import pytest

from test_guest_loop import (FakeApi, FakeLane, KEY, add_guest, make_loop, peer, replies, send,  # noqa: F401
                             settle, _load, ROOT)

_load("conduit_push.guest_files", ROOT / "guest_files.py")
voice = _load("conduit_push.guest_voice", ROOT / "guest_voice.py")
handlers = _load("conduit_push.guest_handlers", ROOT / "guest_handlers.py")
files = sys.modules["conduit_push.guest_files"]
protocol = sys.modules["conduit_push.guest_protocol"]
ledger_module = sys.modules["conduit_push.guest_ledger"]
records_module = sys.modules["conduit_push.guest_records"]
turns = sys.modules["conduit_push.guest_turns"]

PNG = b"\x89PNG\r\n\x1a\n" + os.urandom(10_000)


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


@pytest.fixture
def lane():
    return FakeLane()


@pytest.fixture
def loop(root, lane):
    made = make_loop(root, lane)
    yield made
    made.stop()


def _store(loop, guest_id, name, data, n):
    folder = f"20261219-{n:032x}"
    path = files.files_root(loop.root) / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    loop.ledger.add_upload(folder, guest_id, name, len(data), hashlib.sha256(data).hexdigest())
    return folder, path


def _message(api):
    request, = api.streams()
    return request["body"]["message"]


def _run(loop, lane, body):
    lane.deliver(peer("dev-a"), protocol.SEND, body)
    assert loop.poll_once(wait=0) == 1
    settle(loop)


def test_a_picture_goes_as_an_image_part(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    folder, _ = _store(loop, guest.id, "cat.png", PNG, 1)
    _run(loop, lane, send("turn-0001", "Look", files=[{"upload": folder, "name": "cat.png"}]))
    message = _message(api)
    assert message[0] == {"type": "text", "text": "[Ayaka is writing.]\nLook"}
    assert message[1] == {"type": "image_url",
                          "image_url": {"url": "data:image/png;base64," + base64.b64encode(PNG).decode()}}
    assert loop.ledger.upload(folder)["chats"] == [loop.ledger.get("turn-0001").chat_id]


def test_a_pdf_goes_as_a_file_reference_line(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    folder, path = _store(loop, guest.id, "report.pdf", b"%PDF-1.4 hi", 2)
    _run(loop, lane, send("turn-0001", "Summarize", files=[{"upload": folder, "name": "report.pdf"}]))
    assert _message(api) == f"@file:`{path}`\n[Ayaka is writing.]\nSummarize"


def test_a_big_picture_goes_as_a_file_reference(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    folder, path = _store(loop, guest.id, "huge.jpg", os.urandom(6 * 1024 * 1024), 3)
    _run(loop, lane, send("turn-0001", "", files=[{"upload": folder, "name": "huge.jpg"}]))
    assert _message(api) == f"@file:`{path}`\n[Ayaka is writing.]\n"


def test_a_voice_message_sends_its_words(loop, lane, api, records, monkeypatch):
    monkeypatch.setattr(voice, "words_for", lambda path: pytest.fail("the device's words are used"))
    guest = add_guest(records, "dev-a")
    folder, path = _store(loop, guest.id, "note.m4a", b"audio", 4)
    _run(loop, lane, send("turn-0001", "", voice={"upload": folder, "name": "note.m4a", "words": "Call mum"}))
    assert _message(api) == f"@file:`{path}`\n[Ayaka is writing.]\n(Voice message) Call mum"


def test_a_voice_message_without_words_is_transcribed(loop, lane, api, records, monkeypatch):
    monkeypatch.setattr(voice, "words_for", lambda path: "hello")
    guest = add_guest(records, "dev-a")
    folder, path = _store(loop, guest.id, "note.m4a", b"audio", 5)
    _run(loop, lane, send("turn-0001", "", voice={"upload": folder, "name": "note.m4a"}))
    assert _message(api) == f"@file:`{path}`\n[Ayaka is writing.]\n(Voice message) hello"


def test_a_voice_message_that_cant_be_transcribed_still_goes(loop, lane, api, records, monkeypatch):
    monkeypatch.setattr(voice, "words_for", lambda path: None)
    guest = add_guest(records, "dev-a")
    folder, path = _store(loop, guest.id, "note.m4a", b"audio", 6)
    _run(loop, lane, send("turn-0001", "and this", voice={"upload": folder, "name": "note.m4a"}))
    assert _message(api) == (f"@file:`{path}`\n[Ayaka is writing.]\n"
                             "(Voice message, no words could be made out)\nand this")


def test_a_send_naming_an_unfinished_upload_runs_nothing(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    data = os.urandom(200_000)
    folder = "20261219-" + "e" * 32
    loop.files.take_chunk(guest.id, {"req": "req_up000001", "upload": folder, "name": "a.jpg", "size": len(data),
                                     "sha256": hashlib.sha256(data).hexdigest(), "i": 0, "of": 3,
                                     "data": base64.b64encode(data[:protocol.CHUNK_BYTES]).decode()})
    _run(loop, lane, send("turn-0001", "x", files=[{"upload": folder, "name": "a.jpg"}]))
    assert [r["code"] for r in replies(lane, "dev-a")] == ["upload_incomplete"]
    assert loop.ledger.get("turn-0001") is None and api.streams() == []


def test_a_send_naming_another_guests_upload_is_not_yours(loop, lane, api, records):
    add_guest(records, "dev-a")
    folder, _ = _store(loop, "g_someone_else", "cat.png", PNG, 7)
    _run(loop, lane, send("turn-0001", "x", files=[{"upload": folder, "name": "cat.png"}]))
    assert [r["code"] for r in replies(lane, "dev-a")] == ["not_yours"]
    assert loop.ledger.get("turn-0001") is None and api.streams() == []


def test_a_resend_of_the_same_turn_reads_no_files_again(loop, lane, api, records, monkeypatch):
    guest = add_guest(records, "dev-a")
    folder, path = _store(loop, guest.id, "report.pdf", b"%PDF", 8)
    body = send("turn-0001", "x", files=[{"upload": folder, "name": "report.pdf"}])
    _run(loop, lane, body)
    path.unlink()  # a file read again would now refuse the send
    monkeypatch.setattr(loop.files, "stored_path", lambda *a: pytest.fail("a resend reads no file"))
    lane.deliver(peer("dev-a"), protocol.SEND, dict(body, req="q-again-01"))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert len(api.streams()) == 1 and not [r for r in replies(lane, "dev-a") if r.get("ok") is False]


def test_words_for_never_raises(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "speech.transcription.transcriber", None)
    monkeypatch.setitem(sys.modules, "tools.transcription_tools", None)
    assert voice.words_for(tmp_path / "x.m4a") is None


def test_a_voice_message_is_transcribed_off_the_reading_thread(loop, lane, api, records, monkeypatch):
    import threading
    seen = []
    monkeypatch.setattr(voice, "words_for", lambda path: seen.append(threading.current_thread()) or "hello")
    guest = add_guest(records, "dev-a")
    folder, path = _store(loop, guest.id, "note.m4a", b"audio", 9)
    _run(loop, lane, send("turn-0001", "", voice={"upload": folder, "name": "note.m4a"}))
    assert seen and seen[0] is not threading.current_thread()
    message = _message(api)
    assert message == f"@file:`{path}`\n[Ayaka is writing.]\n(Voice message) hello"
    assert loop.ledger.get("turn-0001").prompt_sha == turns.prompt_digest(message)


def test_revoking_with_chats_deletes_the_guests_uploads(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    folder, path = _store(loop, guest.id, "cat.png", PNG, 10)
    lane.forget = lambda device_id: None
    lane.peer = lambda device_id: None
    handlers.revoke(root, guest.id, delete_chats=True, loop=loop)
    assert not path.parent.exists() and loop.ledger.upload(folder) is None


def test_an_unfinished_upload_refusal_is_not_kept_for_the_same_send(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    data = os.urandom(protocol.CHUNK_BYTES + 10)
    folder = "20261219-" + "f" * 32
    chunks = [{"req": f"req_up{i:06d}", "upload": folder, "name": "a.jpg", "size": len(data),
               "sha256": hashlib.sha256(data).hexdigest(), "i": i, "of": 2,
               "data": base64.b64encode(data[i * protocol.CHUNK_BYTES:(i + 1) * protocol.CHUNK_BYTES]).decode()}
              for i in range(2)]
    loop.files.take_chunk(guest.id, chunks[0])
    body = send("turn-0002", "x", files=[{"upload": folder, "name": "a.jpg"}])
    _run(loop, lane, body)
    assert [r["code"] for r in replies(lane, "dev-a")] == ["upload_incomplete"]
    assert loop.ledger.get("turn-0002") is None
    loop.files.take_chunk(guest.id, chunks[1])
    lane.deliver(peer("dev-a"), protocol.SEND, body)  # same req, after the upload completed
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    assert loop.ledger.get("turn-0002") is not None and api.streams()
    assert len([r for r in replies(lane, "dev-a") if r.get("code") == "upload_incomplete"]) == 1


def test_revoking_with_chats_deletes_uploads_in_gone_chats_and_keeps_the_others(loop, lane, api, records, root,
                                                                                monkeypatch):
    guest = add_guest(records, "dev-a")
    gone_folder, gone_path = _store(loop, guest.id, "private.png", PNG, 11)
    kept_folder, kept_path = _store(loop, guest.id, "shared.png", PNG, 12)
    loop.ledger.set_upload_chat(gone_folder, "c_private")
    loop.ledger.set_upload_chat(kept_folder, "s_owner")
    loop.ledger.add_chat(ledger_module.Chat("c_private", "laifu", guest.id, "private", 1))
    monkeypatch.setattr(turns, "delete_chat", lambda url, key, chat_id: True)
    lane.forget = lambda device_id: None
    lane.peer = lambda device_id: None
    handlers.revoke(root, guest.id, delete_chats=True, loop=loop)
    assert not gone_path.parent.exists() and loop.ledger.upload(gone_folder) is None
    assert kept_path.exists() and loop.ledger.upload(kept_folder) is not None


def test_a_file_window_is_sent_off_the_reading_thread(loop, lane, api, records, monkeypatch):
    import threading
    import time
    guest = add_guest(records, "dev-a")
    loop.ledger.add_chat(ledger_module.Chat("c_file", "laifu", guest.id, "private", 1))
    monkeypatch.setattr(files, "_validator", lambda: lambda path: path)  # no Hermes here: one that would send it
    path = loop.root / "profiles" / "laifu" / "cache" / "documents" / "report.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"%PDF" + os.urandom(protocol.CHUNK_BYTES * 2))
    entry = loop.files.offer(guest, str(path), chat=loop.ledger.chat("c_file"), chat_id="c_file", bot="laifu")
    assert entry is not None
    seen = []
    started, release = threading.Event(), threading.Event()
    real_send = lane.send

    def recording(peer, kind, message_id, body):
        started.set()
        assert release.wait(5)
        seen.append((threading.current_thread(), kind, message_id, body))
        real_send(peer, kind, message_id, body)

    monkeypatch.setattr(lane, "send", recording)
    lane.deliver(peer("dev-a"), protocol.FILE, {"req": "req_file0001", "file": entry["file"], "from": 0})
    before = time.monotonic()
    assert loop.poll_once(wait=0) == 1
    assert time.monotonic() - before < 1.0  # the handler returned while the mailbox call was still blocked
    assert started.wait(5)
    release.set()
    settle(loop)
    assert [s[1] for s in seen] == [protocol.REPLY] + [protocol.CHUNK] * 3
    assert all(thread is not threading.current_thread() for thread, *_ in seen)
