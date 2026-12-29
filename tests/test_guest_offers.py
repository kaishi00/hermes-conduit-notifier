"""Guest offers: a file a guest is shown is fetched by an id the ledger keeps for that guest alone."""
import hashlib
import importlib.util
import os
import pathlib
import sqlite3
import sys
import types

import pytest

from test_guest_chats import plain_store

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
              "sqlite_journal", "room_copies", "room_files_link"):
    _load(f"conduit_push.{_name}", ROOT / f"{_name}.py")
_load("conduit_push.guest_lane", ROOT / "guest_lane.py")
ledger_module = _load("conduit_push.guest_ledger", ROOT / "guest_ledger.py")
for _name in ("room_setup", "guest_records", "guest_turns", "guest_stream", "guest_chats"):
    _load(f"conduit_push.{_name}", ROOT / f"{_name}.py")
files = _load("conduit_push.guest_files", ROOT / "guest_files.py")
handlers = _load("conduit_push.guest_handlers", ROOT / "guest_handlers.py")
protocol = sys.modules["conduit_push.guest_protocol"]
records = sys.modules["conduit_push.guest_records"]
lane = sys.modules["conduit_push.guest_lane"]

FOLDER = "20261219-" + "d" * 32


class Clock:
    def __init__(self):
        self.now = 1_766_145_600.0

    def __call__(self):
        return self.now


def _guest(guest_id, mode="private", bots=("rei",)):
    return records.Guest(id=guest_id, name=guest_id[2:].title(), mode=mode, bots=tuple(bots), cap_per_day=None,
                         created_at=1, revoked_at=None, devices=())


def _chat(chat_id, started_by, mode):
    return ledger_module.Chat(id=chat_id, profile="rei", started_by=started_by, mode=mode, created_at=1)


@pytest.fixture
def root(tmp_path):
    return tmp_path / "hermes"


@pytest.fixture
def store(root, monkeypatch):
    monkeypatch.setattr(files, "_validator", lambda: (lambda path: path))  # no Hermes here: one that would send it
    clock = Clock()
    return files.GuestFiles(root, ledger_module.Ledger(root, clock=clock), clock=clock)


def _reply_file(root, size=300_000, name="chart.png"):
    path = root / "profiles" / "rei" / "cache" / "images" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    return path


def _upload(root, store, guest_id, name="cat.jpg", chat=None):
    path = files.files_root(root) / FOLDER / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"meow" * 100)
    store.ledger.add_upload(FOLDER, guest_id, name, 400, hashlib.sha256(b"meow" * 100).hexdigest())
    if chat is not None:
        store.ledger.set_upload_chat(FOLDER, chat)
    return path


def test_kind_of_names_what_a_file_is():
    assert files.kind_of("a.HEIC") == "image"
    assert files.kind_of("song.opus") == "audio"
    assert files.kind_of("clip.m4v") == "video"
    assert files.kind_of("report.pdf") == "file"
    assert files.kind_of("noext") == "file"


def test_a_safe_reply_file_gets_an_offer_and_reads_back(root, store):
    path = _reply_file(root)
    mei = _guest("g_mei")
    entry = store.offer(mei, str(path), chat=_chat("c1", "g_mei", "private"))
    assert entry == {"file": entry["file"], "name": "chart.png", "size": 300_000, "mime": "image/png",
                     "kind": "image"}
    assert protocol.offer_id(entry["file"]) == entry["file"]
    head, chunks = store.read_window("g_mei", entry["file"], 0)
    data = path.read_bytes()
    assert len(chunks) == 4 and b"".join(chunks) == data
    assert head == {"file": entry["file"], "name": "chart.png", "size": 300_000, "mime": "image/png",
                    "sha256": hashlib.sha256(data).hexdigest(), "of": 4, "from": 0}
    assert store.ledger.offer("g_mei", entry["file"])["sha256"] == head["sha256"]  # kept for the next window
    assert store.offer(mei, str(path), chat=_chat("c1", "g_mei", "private"))["file"] == entry["file"]  # same file, same id
    assert store.offer(mei, str(path), chat=_chat("c2", "g_mei", "private"))["file"] != entry["file"]  # one per chat


def test_a_changed_offer_answers_gone(root, store):
    path = _reply_file(root)
    entry = store.offer(_guest("g_mei"), str(path), chat=None)
    path.write_bytes(os.urandom(300_001))
    with pytest.raises(files.GuestFileError) as raised:
        store.read_window("g_mei", entry["file"], 0)
    assert raised.value.code == "gone"
    assert store.offer(_guest("g_mei"), str(path), chat=None)["file"] != entry["file"]  # a new offer for the new file
    path.unlink()
    with pytest.raises(files.GuestFileError) as raised:
        store.read_window("g_mei", entry["file"], 0)
    assert raised.value.code == "gone"


def test_unsafe_references_get_no_offer(root, store, monkeypatch):
    mei = _guest("g_mei")
    monkeypatch.setattr(files, "_validator", lambda: (lambda path: path))  # Hermes would send anything
    inside = root / lane.DIRECTORY / "ledger-copy.png"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(b"x")
    assert store.offer(mei, str(inside), chat=None) is None
    linked = root / "profiles" / "rei" / "cache" / "link.png"
    linked.parent.mkdir(parents=True, exist_ok=True)
    linked.symlink_to(inside)
    assert store.offer(mei, str(linked), chat=None) is None  # judged where it really is
    monkeypatch.setattr(files, "_validator", lambda: (lambda path: None))  # Hermes refuses it
    host_file = root.parent / "host-secret.txt"
    host_file.write_text("x")
    assert store.offer(mei, str(host_file), chat=None) is None
    big = root / "profiles" / "rei" / "cache" / "big.bin"
    with open(big, "wb") as handle:
        handle.truncate(protocol.MAX_FILE_BYTES + 1)
    monkeypatch.setattr(files, "_validator", lambda: (lambda path: path))
    assert store.offer(mei, str(big), chat=None) is None
    assert store.offer(mei, str(root / "profiles"), chat=None) is None  # not a regular file


def test_without_hermes_only_guest_files(root, store, tmp_path, monkeypatch):
    chat = _chat("c1", "g_mei", "private")
    assert store.offer(_guest("g_mei"), str(_reply_file(root)), chat=chat) is not None
    monkeypatch.setattr(files, "_validator", lambda: None)
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(b"x")
    assert store.offer(_guest("g_mei"), str(outside), chat=chat) is None
    assert store.offer(_guest("g_mei"), str(_reply_file(root)), chat=chat) is None
    assert store.offer(_guest("g_mei"), str(_upload(root, store, "g_mei", chat="c1")), chat=chat) is not None


def test_offers_are_per_guest(root, store):
    path = _reply_file(root)
    entry = store.offer(_guest("g_mei"), str(path), chat=None)
    with pytest.raises(files.GuestFileError) as raised:
        store.read_window("g_kai", entry["file"], 0)
    assert raised.value.code == "not_yours"
    assert store.offer(_guest("g_kai"), str(path), chat=None)["file"] != entry["file"]


def test_another_private_guests_upload_gets_no_offer(root, store):
    path = _upload(root, store, "g_mei", chat="c1")
    chat = _chat("c1", "g_mei", "private")
    assert store.offer(_guest("g_kai"), str(path), chat=chat) is None
    assert store.offer(_guest("g_kai"), str(path), chat=None) is None
    assert store.offer(_guest("g_mei"), str(path), chat=chat)["name"] == "cat.jpg"  # their own
    assert store.offer(_guest("g_mei"), str(path.parent / "other.jpg"), chat=chat) is None  # no such upload


def test_a_shared_chats_upload_is_offered_to_its_shared_guests(root, store):
    path = _upload(root, store, "g_mei", chat="c1")
    kai = _guest("g_kai", mode="shared")
    assert store.offer(kai, str(path), chat=_chat("c1", "g_mei", "shared"))["kind"] == "image"
    assert store.offer(kai, str(path), chat=_chat("c2", "owner", "shared")) is None  # not the chat it was sent in
    assert store.offer(_guest("g_kai", mode="shared", bots=("ami",)), str(path),
                       chat=_chat("c1", "g_mei", "shared")) is None  # a chat they can't see


def test_a_window_past_the_end_is_empty(root, store):
    path = _reply_file(root, size=10)
    entry = store.offer(_guest("g_mei"), str(path), chat=None)
    head, chunks = store.read_window("g_mei", entry["file"], 5)
    assert chunks == [] and head["of"] == 1 and head["from"] == 5


def test_an_empty_file_is_one_empty_chunk(root, store):
    path = _reply_file(root, size=0)
    entry = store.offer(_guest("g_mei"), str(path), chat=None)
    head, chunks = store.read_window("g_mei", entry["file"], 0)
    assert chunks == [b""] and head["of"] == 1


PEER = types.SimpleNamespace(id="peer")


def _current(guest, device_id="peer"):
    return types.SimpleNamespace(id=guest.id, name=guest.name, active=True, mode=guest.mode, bots=guest.bots,
                                 devices=(types.SimpleNamespace(id=device_id),))


def test_on_file_sends_the_reply_then_the_window(root, store):
    path = _reply_file(root, size=protocol.CHUNK_BYTES * 17 + 5)
    store.ledger.add_chat(_chat("c1", "g_mei", "private"))
    guest = _guest("g_mei")
    entry = store.offer(guest, str(path), chat=store.ledger.chat("c1"))
    sent = []
    loop = types.SimpleNamespace(files=store, lane=types.SimpleNamespace(
        send=lambda peer, kind, message_id, body: sent.append((kind, message_id, body))),
        run_io=lambda key, job: job(), records=types.SimpleNamespace(get=lambda guest_id: _current(guest)),
        file_window_slot=lambda: True, file_window_done=lambda: None)
    request = {"req": "req_file0001", "file": entry["file"], "from": 0}
    assert handlers.on_file(loop, guest, PEER, request) is None
    assert [s[0] for s in sent] == [protocol.REPLY] + [protocol.CHUNK] * protocol.FILE_WINDOW
    assert sent[0][1] == protocol.reply_id("req_file0001") and sent[0][2]["ok"] and sent[0][2]["data"]["of"] == 18
    assert [s[1] for s in sent[1:]] == [protocol.chunk_id("req_file0001", i) for i in range(16)]
    sent.clear()
    assert handlers.on_file(loop, guest, PEER, dict(request, req="req_file0002", **{"from": 16})) is None
    assert [s[2]["i"] for s in sent[1:]] == [16, 17]
    refused = handlers.on_file(loop, _guest("g_kai"), PEER, dict(request, req="req_file0003"))
    assert refused["code"] == "not_yours"


def test_hermes_root_files_get_no_offer_even_when_hermes_would_send_them(root, store, monkeypatch):
    monkeypatch.setattr(files, "_validator", lambda: (lambda path: path))  # Hermes' default: anything not denylisted
    mei = _guest("g_mei", bots=("rei", "default"))
    for relative in ("conduit-push.json", "memories/MEMORY.md", "conduit/room-files/x/notes.txt",
                     "profiles/rei/.env", "CONDUIT-GUESTS/guests.json", "profiles/ami/cache/c.png"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("secret")
        assert store.offer(mei, str(path), chat=None) is None, relative
    for relative in ("cache/images/a.png", "profiles/rei/cache/images/b.png"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"png")
        assert store.offer(mei, str(path), chat=None) is not None, relative


def _fetch(store, guest, offer_id):
    sent = []
    loop = types.SimpleNamespace(files=store, lane=types.SimpleNamespace(
        send=lambda peer, kind, message_id, body: sent.append((kind, body))),
        run_io=lambda key, job: job(), records=types.SimpleNamespace(get=lambda guest_id: _current(guest)),
        file_window_slot=lambda: True, file_window_done=lambda: None)
    refused = handlers.on_file(loop, guest, PEER, {"req": "req_fetch001", "file": offer_id, "from": 0})
    if refused:
        return refused["code"]
    if not sent:
        return "nothing"
    return "ok" if sent[0][1]["ok"] else sent[0][1].get("code", "nothing")


def test_an_old_offer_stops_once_its_chat_or_bot_is_no_longer_the_guests(root, store, monkeypatch):
    chats = sys.modules["conduit_push.guest_chats"]
    turns = sys.modules["conduit_push.guest_turns"]
    monkeypatch.setattr(chats.room_rules, "in_a_room", lambda session_id, home=None: False)
    monkeypatch.setattr(chats, "_workstream_ids", lambda home: frozenset())
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: ("http://unused", "key"))
    session = {"id": "s_owner", "source": "api_server", "title": "Owner chat", "updated_at": 1,
               "parent_session_id": None, "hidden": False, "archived": False, "is_internal_child": False}
    monkeypatch.setattr(turns, "get_session", lambda url, key, chat_id: session if chat_id == "s_owner" else None)
    path = _reply_file(root, size=10)
    kai = _guest("g_kai", mode="shared", bots=("rei", "ami"))
    store.ledger.add_chat(_chat("c1", "g_mei", "shared"))
    in_shared = store.offer(kai, str(path), chat=store.ledger.chat("c1"), chat_id="c1", bot="rei")
    in_owners = store.offer(kai, str(path), chat=None, chat_id="s_owner", bot="rei")
    assert _fetch(store, kai, in_shared["file"]) == "ok"
    assert _fetch(store, kai, in_owners["file"]) == "ok"
    # Switched to Private: neither another guest's Shared chat nor the owner's chat is theirs any more.
    private = _guest("g_kai", mode="private", bots=("rei", "ami"))
    assert _fetch(store, private, in_shared["file"]) == "not_yours"
    assert _fetch(store, private, in_owners["file"]) == "not_yours"
    # The bot taken away: nothing shown in its chats is theirs.
    assert _fetch(store, _guest("g_kai", mode="shared", bots=("ami",)), in_owners["file"]) == "not_yours"
    # The owner's chat made a Private guest chat of someone else's: hidden too.
    store.ledger.add_chat(_chat("s_owner", "g_mei", "private"))
    assert _fetch(store, kai, in_owners["file"]) == "not_yours"


@pytest.mark.parametrize("unavailable", [False, True])
def test_picture_offer_denied_for_stale_or_temporarily_unavailable_grant(root, store, unavailable):
    from dataclasses import replace

    home = root / "profiles" / "rei"
    (home / "assets").mkdir(parents=True)
    (home / "assets" / "avatar.png").write_bytes(b"png")
    guest = _guest("g_mei")
    offer = store.offer_picture(guest, "rei", home)
    assert _fetch(store, guest, offer["file"]) == "ok"
    blocked = replace(guest, unavailable_bots=("rei",)) if unavailable else replace(guest, identities=(("rei", None),))
    assert blocked.bots == ("rei",) and not blocked.live_bots
    assert store.offer_picture(blocked, "rei", home) is None
    assert _fetch(store, blocked, offer["file"]) == "not_yours"


def test_a_bots_picture_offer_stops_once_the_bot_is_taken_away(root, store):
    avatar = root / "profiles" / "rei" / "assets" / "avatar.png"
    avatar.parent.mkdir(parents=True)
    avatar.write_bytes(b"png")
    mei = _guest("g_mei")
    entry = store.offer_picture(mei, "rei", root / "profiles" / "rei")
    assert _fetch(store, mei, entry["file"]) == "ok"
    assert _fetch(store, _guest("g_mei", bots=("ami",)), entry["file"]) == "not_yours"


def test_an_upload_sent_in_two_chats_belongs_to_both(root, store):
    path = _upload(root, store, "g_mei", chat="c1")
    store.ledger.set_upload_chat(FOLDER, "c2")  # the same upload named again in another chat
    kai = _guest("g_kai", mode="shared")
    assert store.offer(kai, str(path), chat=_chat("c2", "g_mei", "shared")) is not None
    assert store.ledger.upload_in_chat("c2", hashlib.sha256(b"meow" * 100).hexdigest())["folder"] == FOLDER
    store.drop_uploads("g_mei", gone_chats=frozenset({"c1"}))  # c1 deleted, c2 stays
    assert path.exists() and store.ledger.upload(FOLDER) is not None
    store.drop_uploads("g_mei", gone_chats=frozenset({"c1", "c2"}))
    assert not path.exists() and store.ledger.upload(FOLDER) is None


def test_another_guests_upload_in_the_owners_chat_is_offered_to_shared_guests(root, store):
    path = _upload(root, store, "g_mei", chat="s_owner")
    kai = _guest("g_kai", mode="shared")
    assert store.offer(kai, str(path), chat=None, chat_id="s_owner", bot="rei") is not None
    assert store.offer(kai, str(path), chat=None, chat_id="s_other", bot="rei") is None  # not where it was sent
    assert store.offer(_guest("g_kai"), str(path), chat=None, chat_id="s_owner", bot="rei") is None  # Private


def test_revoking_keeps_uploads_sent_in_chats_that_stay(root, store):
    path = _upload(root, store, "g_mei", chat="s_owner")
    store.drop_uploads("g_mei", gone_chats=frozenset({"c_private"}))
    assert path.exists() and store.ledger.upload(FOLDER) is not None
    store.ledger.forget_upload(FOLDER)
    path = _upload(root, store, "g_mei", chat="c_private")
    store.drop_uploads("g_mei", gone_chats=frozenset({"c_private"}))
    assert not path.exists() and store.ledger.upload(FOLDER) is None


def test_an_offer_notices_a_swap_with_the_same_size_and_mtime(root, store):
    path = _reply_file(root, size=300_000)
    mei = _guest("g_mei")
    entry = store.offer(mei, str(path), chat=_chat("c1", "g_mei", "private"))
    info = path.stat()
    replacement = path.with_name("replacement.png")
    replacement.write_bytes(os.urandom(300_000))
    os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.replace(replacement, path)
    assert path.stat().st_size == info.st_size and path.stat().st_mtime_ns == info.st_mtime_ns
    with pytest.raises(files.GuestFileError) as gone:
        store.read_window("g_mei", entry["file"], 0)
    assert gone.value.code == "gone"
    assert store.offer(mei, str(path), chat=_chat("c1", "g_mei", "private"))["file"] != entry["file"]


def test_a_fifo_at_an_offered_path_answers_gone_without_blocking(root, store):
    path = _reply_file(root, size=10)
    mei = _guest("g_mei")
    entry = store.offer(mei, str(path), chat=_chat("c1", "g_mei", "private"))
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(files.GuestFileError) as gone:
        store.read_window("g_mei", entry["file"], 0)
    assert gone.value.code == "gone"


def test_an_owner_chat_offer_stops_when_the_chat_is_archived_or_deleted(root, store, monkeypatch):
    chats = sys.modules["conduit_push.guest_chats"]
    turns = sys.modules["conduit_push.guest_turns"]
    monkeypatch.setattr(chats.room_rules, "in_a_room", lambda session_id, home=None: False)
    monkeypatch.setattr(chats, "_workstream_ids", lambda home: frozenset())
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: ("http://unused", "key"))
    session = {"id": "s_owner", "source": "api_server", "title": "Owner chat", "updated_at": 1,
               "parent_session_id": None, "hidden": False, "archived": False, "is_internal_child": False}
    monkeypatch.setattr(turns, "get_session", lambda url, key, chat_id: session if chat_id == "s_owner" else None)
    path = _reply_file(root, size=10)
    kai = _guest("g_kai", mode="shared", bots=("rei", "ami"))
    entry = store.offer(kai, str(path), chat=None, chat_id="s_owner", bot="rei")
    assert _fetch(store, kai, entry["file"]) == "ok"
    session["archived"] = True
    assert _fetch(store, kai, entry["file"]) == "not_yours"
    session["archived"] = False
    monkeypatch.setattr(turns, "get_session", lambda url, key, chat_id: None)  # deleted in Hermes
    assert _fetch(store, kai, entry["file"]) == "not_yours"


def test_a_page_shows_a_second_shared_guest_another_guests_upload_in_the_owner_chat(root, store, monkeypatch):
    chats = sys.modules["conduit_push.guest_chats"]
    turns = sys.modules["conduit_push.guest_turns"]
    monkeypatch.setattr(chats.room_rules, "in_a_room", lambda session_id, home=None: False)
    monkeypatch.setattr(chats, "_workstream_ids", lambda home: frozenset())
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: ("http://unused", "key"))
    session = {"id": "s_owner", "source": "api_server", "title": "Owner chat", "updated_at": 1,
               "parent_session_id": None, "hidden": False, "archived": False, "is_internal_child": False}
    monkeypatch.setattr(turns, "get_session", lambda url, key, chat_id: session if chat_id == "s_owner" else None)
    path = _upload(root, store, "g_mei", chat="s_owner")
    plain_store(root, "rei")
    with sqlite3.connect(root / "profiles" / "rei" / "state.db") as db:
        db.execute("INSERT INTO messages VALUES (1, 's_owner', '')")
    monkeypatch.setattr(turns, "read_messages", lambda url, key, chat_id, before=None, limit=40, hidden=False: {
        "messages": [{"id": 1, "role": "user", "text": f"@file:`{path}`", "at": 1}], "more": False})
    kai = _guest("g_kai", mode="shared", bots=("rei",))
    page = chats.page_for(kai, "s_owner", None, store.ledger, root, files=store)
    files = page["messages"][0].get("files")
    assert files and files[0]["name"] == "cat.jpg" and files[0]["file"].startswith("f.")
    private = _guest("g_mei", mode="private", bots=("rei",))
    with pytest.raises(chats.GuestRefused):
        chats.page_for(private, "s_owner", None, store.ledger, root, files=store)


def test_a_queued_file_window_rechecks_access_before_sending(root, store):
    path = _reply_file(root, size=10)
    guest = _guest("g_mei")
    store.ledger.add_chat(_chat("c1", "g_mei", "private"))
    entry = store.offer(guest, str(path), chat=store.ledger.chat("c1"))
    sent, jobs = [], []
    loop = types.SimpleNamespace(files=store, lane=types.SimpleNamespace(
        send=lambda peer, kind, message_id, body: sent.append((kind, body))),
        run_io=lambda key, job: jobs.append(job),
        records=types.SimpleNamespace(get=lambda guest_id: None),  # revoked/removed while queued
        file_window_slot=lambda: True, file_window_done=lambda: None)
    assert handlers.on_file(loop, guest, PEER, {"req": "req_file0001", "file": entry["file"], "from": 0}) is None
    assert len(jobs) == 1
    jobs[0]()
    assert sent == []


def test_a_queued_file_window_refuses_unavailable_when_records_are_unreadable(root, store):
    path = _reply_file(root, size=10)
    guest = _guest("g_mei")
    store.ledger.add_chat(_chat("c1", "g_mei", "private"))
    entry = store.offer(guest, str(path), chat=store.ledger.chat("c1"))
    sent, jobs, slots = [], [], []

    def unreadable(guest_id):
        raise records.GuestRecordError("unreadable", "guest records unreadable")

    loop = types.SimpleNamespace(
        files=store, lane=types.SimpleNamespace(
            send=lambda peer, kind, message_id, body: sent.append((kind, message_id, body))),
        run_io=lambda key, job: jobs.append(job), records=types.SimpleNamespace(get=unreadable),
        file_window_slot=lambda: slots.append("take") or True,
        file_window_done=lambda: slots.append("done"))
    assert handlers.on_file(loop, guest, PEER, {"req": "req_file0001", "file": entry["file"], "from": 0}) is None
    assert slots == ["take"] and len(jobs) == 1
    jobs[0]()
    assert slots == ["take", "done"]
    assert [(kind, body["code"]) for kind, _id, body in sent] == [(protocol.REPLY, "unavailable")]
    assert sent[0][1] == protocol.reply_id("req_file0001")


def test_too_many_queued_file_windows_are_refused_busy(root, store):
    path = _reply_file(root, size=10)
    guest = _guest("g_mei")
    store.ledger.add_chat(_chat("c1", "g_mei", "private"))
    entry = store.offer(guest, str(path), chat=store.ledger.chat("c1"))
    loop = types.SimpleNamespace(files=store, lane=types.SimpleNamespace(send=lambda *a: None),
                                 run_io=lambda key, job: job(), records=types.SimpleNamespace(get=lambda _: None),
                                 file_window_slot=lambda: False, file_window_done=lambda: None)
    refused = handlers.on_file(loop, guest, PEER, {"req": "req_file0001", "file": entry["file"], "from": 0})
    assert refused["code"] == "busy"


def test_on_file_releases_its_slot_when_reading_fails(root, store):
    path = _reply_file(root, size=10)
    guest = _guest("g_mei")
    store.ledger.add_chat(_chat("c1", "g_mei", "private"))
    entry = store.offer(guest, str(path), chat=store.ledger.chat("c1"))
    calls = []

    def broken_window(*args):
        raise OSError("disk")

    loop = types.SimpleNamespace(
        files=types.SimpleNamespace(still_shown=lambda *a, **k: True, read_window=broken_window),
        lane=types.SimpleNamespace(send=lambda *a: None),
        file_window_slot=lambda: calls.append("take") or True,
        file_window_done=lambda: calls.append("done"), run_io=lambda key, job: job(),
        records=types.SimpleNamespace(get=lambda _: _current(guest)))
    with pytest.raises(OSError):
        handlers.on_file(loop, guest, PEER, {"req": "req_file0001", "file": entry["file"], "from": 0})
    assert calls == ["take", "done"]


def test_the_owner_chat_session_check_is_not_on_the_reading_thread(root, store, monkeypatch):
    chats = sys.modules["conduit_push.guest_chats"]
    turns = sys.modules["conduit_push.guest_turns"]
    monkeypatch.setattr(chats.room_rules, "in_a_room", lambda session_id, home=None: False)
    monkeypatch.setattr(chats, "_workstream_ids", lambda home: frozenset())
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: ("http://unused", "key"))
    checked = []
    session = {"id": "s_owner", "source": "api_server", "title": "Owner chat", "updated_at": 1,
               "parent_session_id": None, "hidden": False, "archived": False, "is_internal_child": False}
    monkeypatch.setattr(turns, "get_session", lambda url, key, chat_id: checked.append(chat_id) or session)
    path = _reply_file(root, size=10)
    kai = _guest("g_kai", mode="shared", bots=("rei", "ami"))
    entry = store.offer(kai, str(path), chat=None, chat_id="s_owner", bot="rei")
    sent, jobs = [], []
    loop = types.SimpleNamespace(
        files=store, lane=types.SimpleNamespace(
            send=lambda peer, kind, message_id, body: sent.append((kind, message_id, body))),
        run_io=lambda key, job: jobs.append(job), records=types.SimpleNamespace(get=lambda guest_id: _current(kai)),
        file_window_slot=lambda: True, file_window_done=lambda: None)
    assert handlers.on_file(loop, kai, PEER, {"req": "req_file0001", "file": entry["file"], "from": 0}) is None
    assert checked == []  # the cheap reading-thread check didn't read the owner's session
    assert len(jobs) == 1
    jobs[0]()  # the worker does the owner-chat session check
    assert checked == ["s_owner"]
    assert sent and sent[0][0] == protocol.REPLY and sent[0][1] == protocol.reply_id("req_file0001")
    assert sent[0][2]["ok"]


def test_a_queued_file_window_refuses_unavailable_when_the_chat_check_fails(root, store):
    turns = sys.modules["conduit_push.guest_turns"]
    path = _reply_file(root, size=10)
    guest = _guest("g_mei")
    store.ledger.add_chat(_chat("c1", "g_mei", "private"))
    entry = store.offer(guest, str(path), chat=store.ledger.chat("c1"))
    sent, jobs, slots, calls = [], [], [], []

    def shown(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return True
        raise turns.GuestTurnError("api_server_off", "the API server didn't answer")

    loop = types.SimpleNamespace(
        files=types.SimpleNamespace(still_shown=shown, read_window=store.read_window),
        lane=types.SimpleNamespace(
            send=lambda peer, kind, message_id, body: sent.append((kind, message_id, body))),
        run_io=lambda key, job: jobs.append(job), records=types.SimpleNamespace(get=lambda guest_id: _current(guest)),
        file_window_slot=lambda: slots.append("take") or True,
        file_window_done=lambda: slots.append("done"))
    assert handlers.on_file(loop, guest, PEER, {"req": "req_file0001", "file": entry["file"], "from": 0}) is None
    assert slots == ["take"] and len(jobs) == 1
    jobs[0]()
    assert slots == ["take", "done"]
    assert [(kind, body["code"]) for kind, _id, body in sent] == [(protocol.REPLY, "unavailable")]
    assert sent[0][1] == protocol.reply_id("req_file0001")
