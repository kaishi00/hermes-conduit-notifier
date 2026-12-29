"""What a guest is shown: a reply's files as offers, conduit_show's cards, and their bots' real pictures."""
import base64
import hashlib
import json
import os
import sys

import pytest

from test_guest_loop import (FakeApi, FakeLane, KEY, _frame, _load, ROOT, add_guest, make_loop, peer,  # noqa: F401
                             replies, send, settle)
from test_guest_chats import plain_store

files = _load("conduit_push.guest_files", ROOT / "guest_files.py")
handlers = _load("conduit_push.guest_handlers", ROOT / "guest_handlers.py")
protocol = sys.modules["conduit_push.guest_protocol"]
ledger_module = sys.modules["conduit_push.guest_ledger"]
records_module = sys.modules["conduit_push.guest_records"]
turns = sys.modules["conduit_push.guest_turns"]


@pytest.fixture(autouse=True)
def no_hermes(monkeypatch, root):
    # No Hermes here: a stand-in that would send what's in the Hermes root.
    kept = os.path.realpath(root) + os.sep
    monkeypatch.setattr(files, "_validator", lambda: lambda path: path if path.startswith(kept) else None)


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: (fake.url, KEY))
    yield fake
    fake.close()


@pytest.fixture
def root(tmp_path):
    plain_store(tmp_path / "hermes", "laifu", "kumo")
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


def _chart(root, name="chart.png", size=2_000):
    path = root / "profiles" / "laifu" / "cache" / "images" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    return path


def _show_answer(cards=None, markdown="| a | b |"):
    return json.dumps({"ok": True, "id": "card_1", "cards": cards or [{"kind": "table", "title": "Prices"}],
                       "markdown": markdown})


def _page(loop, lane, chat_id, device="dev-a"):
    lane.deliver(peer(device), protocol.PAGE, {"req": "page-0001", "chat": chat_id})
    assert loop.poll_once(wait=0) == 1
    return replies(lane, device)[-1]


def _guest_chat(loop, guest, chat_id="api_7_chat"):
    loop.ledger.add_chat(ledger_module.Chat(chat_id, "laifu", guest.id, guest.mode, 1))
    return chat_id


def test_a_reply_with_a_media_tag_pages_with_an_offer(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    path = _chart(root)
    api.messages[chat] = [{"id": 1, "role": "user", "content": "[Ayaka is writing.]\nA chart?", "timestamp": 1},
                          {"id": 2, "role": "assistant", "content": f"Here it is.\n\nMEDIA:{path}", "timestamp": 2}]
    reply = _page(loop, lane, chat)
    message = reply["data"]["messages"][-1]
    assert message["text"] == "Here it is." and "MEDIA:" not in message["text"]
    assert message["files"] == [{"file": message["files"][0]["file"], "name": "chart.png", "size": 2_000,
                                 "mime": "image/png", "kind": "image"}]
    head, chunks = loop.files.read_window(guest.id, message["files"][0]["file"], 0)
    assert b"".join(chunks) == path.read_bytes()


def test_a_reply_naming_a_file_it_may_not_have_shows_no_offer(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    outside = root.parent / "outside.txt"  # Hermes wouldn't send it
    outside.write_text("private")
    api.messages[chat] = [{"id": 2, "role": "assistant", "content": f"See MEDIA:{outside}", "timestamp": 2}]
    message = _page(loop, lane, chat)["data"]["messages"][-1]
    assert "files" not in message and message["text"] == "See"


def test_a_guest_upload_in_a_user_message_pages_with_an_offer_and_its_words(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    folder = "20261219-" + "f" * 32
    pdf = files.files_root(root) / folder / "report.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4")
    loop.ledger.add_upload(folder, guest.id, "report.pdf", 8, hashlib.sha256(b"%PDF-1.4").hexdigest())
    png = b"\x89PNG" + os.urandom(100)
    picture = files.files_root(root) / ("20261219-" + "a" * 32) / "cat.png"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(png)
    loop.ledger.add_upload("20261219-" + "a" * 32, guest.id, "cat.png", len(png), hashlib.sha256(png).hexdigest())
    loop.ledger.set_upload_chat("20261219-" + "a" * 32, chat)
    api.messages[chat] = [{"id": 1, "role": "user", "timestamp": 1, "content": [
        {"type": "text", "text": f"@file:`{pdf}`\n[Ayaka is writing.]\nRead these"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}}]}]
    message = _page(loop, lane, chat)["data"]["messages"][0]
    assert message["text"] == "Read these" and message["author"]["name"] == "Ayaka"
    assert [f["name"] for f in message["files"]] == ["report.pdf", "cat.png"]
    assert "pictures" not in message


def test_conduit_show_results_ride_on_the_assistant_message(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    api.messages[chat] = [
        {"id": 1, "role": "user", "content": "[Ayaka is writing.]\nPrices?", "timestamp": 1},
        {"id": 2, "role": "assistant", "content": "", "timestamp": 2, "tool_calls": [
            {"id": "call_1", "function": {"name": "conduit_show", "arguments": '{"secret": "args"}'}},
            {"id": "call_2", "function": {"name": "terminal", "arguments": "ls"}}]},
        {"id": 3, "role": "tool", "tool_call_id": "call_1", "content": _show_answer(), "timestamp": 3},
        {"id": 4, "role": "tool", "tool_call_id": "call_2", "content": "secret output", "timestamp": 3},
        {"id": 5, "role": "assistant", "content": "Here are the prices.", "timestamp": 4}]
    page = _page(loop, lane, chat)["data"]
    message = page["messages"][-1]
    assert message["cards"]["cards"][0]["kind"] == "table" and message["cards"]["markdown"] == "| a | b |"
    dumped = json.dumps(page)
    assert "secret output" not in dumped and "args" not in dumped


def test_cards_past_64_kb_go_as_markdown(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    big = [{"kind": "table", "title": "x" * 70_000}]
    api.messages[chat] = [
        {"id": 2, "role": "assistant", "content": "", "timestamp": 2,
         "tool_calls": [{"id": "call_1", "function": {"name": "conduit_show"}}]},
        {"id": 3, "role": "tool", "tool_call_id": "call_1", "content": _show_answer(big), "timestamp": 3},
        {"id": 5, "role": "assistant", "content": "Big.", "timestamp": 4}]
    message = _page(loop, lane, chat)["data"]["messages"][-1]
    assert message["cards"] == {"markdown": "| a | b |"}


def test_the_close_text_keeps_media_tags_and_offers_them(loop, lane, api, records, root):
    add_guest(records, "dev-a")
    path = _chart(root)
    inlined = "Done.\n\n![image](data:image/png;base64,AAAA)"
    api.stream = lambda session_id, body: [
        _frame("run.started", {"run_id": "run_1"}),
        _frame("assistant.completed", {"content": inlined}),
        _frame("run.completed", {"usage": {"input_tokens": 1}, "messages": [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "conduit_show"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": _show_answer()},
            {"role": "assistant", "content": f"Done.\n\nMEDIA:{path}"}]}),
        _frame("done", {})]
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0001", "Chart please"))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    done, = [s[3] for s in lane.to("dev-a", protocol.DONE)]
    assert done["text"] == "Done." and "data:" not in done["text"] and "MEDIA:" not in done["text"]
    assert [f["name"] for f in done["files"]] == ["chart.png"] and done["cards"]["cards"][0]["kind"] == "table"
    turn = loop.ledger.get("turn-0001")
    assert turn.text == "Done." and turn.extras["files"] == done["files"]
    assert handlers.close_bodies(turn) == [(protocol.DONE, done)]  # Recover sends the same close


def test_bots_carry_their_picture_offer_and_revision(loop, lane, api, records, root):
    add_guest(records, "dev-a")
    picture = root / "profiles" / "laifu" / "assets" / "avatar.png"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"\x89PNG face")
    lane.deliver(peer("dev-a"), protocol.BOTS, {"req": "bots-0001"})
    assert loop.poll_once(wait=0) == 1
    bot, = replies(lane, "dev-a")[-1]["data"]["bots"]
    assert bot["avatar"]["revision"] == files.picture_revision(picture.parent.parent)
    assert bot["avatar"]["revision"].startswith("png:")
    head, chunks = loop.files.read_window(records.by_device("dev-a").id, bot["avatar"]["file"], 0)
    assert chunks == [b"\x89PNG face"] and head["mime"] == "image/png"


def test_a_bot_without_a_picture_has_no_avatar(loop, lane, api, records):
    add_guest(records, "dev-a")
    lane.deliver(peer("dev-a"), protocol.BOTS, {"req": "bots-0001"})
    assert loop.poll_once(wait=0) == 1
    bot, = replies(lane, "dev-a")[-1]["data"]["bots"]
    assert "avatar" not in bot


def test_shown_text_leaves_plain_text_alone():
    text = "line  \n\n\nnext\n"
    assert files.shown_text(text) == text


def test_a_guests_own_message_offers_only_their_uploads(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    cached = _chart(root)  # a file the bot could show, named by the guest instead
    api.messages[chat] = [{"id": 1, "role": "user", "timestamp": 1,
                           "content": f"@file:`{cached}`\n[Ayaka is writing.]\nsend me this"}]
    message = _page(loop, lane, chat)["data"]["messages"][0]
    assert "files" not in message and message["text"] == "send me this"


def test_a_close_with_many_boards_still_arrives(loop, lane, api, records):
    add_guest(records, "dev-a")
    rows = []
    for i in range(6):
        rows += [{"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}", "function": {"name": "conduit_show"}}]},
                 {"role": "tool", "tool_call_id": f"c{i}",
                  "content": _show_answer([{"kind": "table", "title": "t" * 40_000}], markdown="m" * 60_000)}]
    rows.append({"role": "assistant", "content": "Six boards."})
    api.stream = lambda session_id, body: [
        _frame("run.started", {"run_id": "run_1"}), _frame("assistant.completed", {"content": "Six boards."}),
        _frame("run.completed", {"usage": {}, "messages": rows}), _frame("done", {})]
    lane.deliver(peer("dev-a"), protocol.SEND, send("turn-0001", "Boards"))
    assert loop.poll_once(wait=0) == 1
    settle(loop)
    done = [s[3] for s in lane.to("dev-a", protocol.DONE)]
    assert done and done[-1]["text"] == "Six boards." and loop.ledger.get("turn-0001").state == "done"
    assert all(protocol.encoded_len(body) <= protocol.DONE_PART_BYTES for body in done)


def test_a_redelivered_file_request_gets_its_chunks_again(loop, lane, api, records, root):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    path = _chart(root, size=protocol.CHUNK_BYTES * 2 + 1)
    api.messages[chat] = [{"id": 2, "role": "assistant", "content": f"MEDIA:{path}", "timestamp": 2}]
    offer = _page(loop, lane, chat)["data"]["messages"][-1]["files"][0]["file"]
    for _ in range(2):  # the same request twice, as a device asks again after a lost window
        lane.deliver(peer("dev-a"), protocol.FILE, {"req": "file-0001", "file": offer, "from": 0})
        assert loop.poll_once(wait=0) == 1
    settle(loop)
    chunks = [s for s in lane.to("dev-a", protocol.CHUNK)]
    assert len(chunks) == 6 and [s[3]["i"] for s in chunks] == [0, 1, 2, 0, 1, 2]


def test_a_picture_that_cant_be_offered_keeps_its_message(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    png = b"\x89PNG" + os.urandom(50)
    api.messages[chat] = [{"id": 1, "role": "user", "timestamp": 1, "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}}]}]
    message = _page(loop, lane, chat)["data"]["messages"][0]
    assert message["text"] == "" and "files" not in message and message["missing_pictures"] == 1


def test_a_user_message_naming_an_impossible_path_still_pages(loop, lane, api, records):
    guest = add_guest(records, "dev-a")
    chat = _guest_chat(loop, guest)
    api.messages[chat] = [{"id": 1, "role": "user", "timestamp": 1, "content": "@file:`/tmp/a\x00b`\nHello"}]
    reply = _page(loop, lane, chat)
    assert reply["ok"] and reply["data"]["messages"][0]["text"] == "Hello"
