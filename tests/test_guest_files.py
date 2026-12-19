"""Guest uploads: chunks a guest sends become a file under guest-files, checked against its digest."""
import base64
import hashlib
import importlib.util
import math
import os
import pathlib
import stat
import sys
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


for _name in ("sealing", "room_identity", "room_envelope", "room_mailbox", "guest_protocol", "room_links",
              "sqlite_journal", "room_copies", "room_files_link"):
    _load(f"conduit_push.{_name}", ROOT / f"{_name}.py")
_load("conduit_push.guest_lane", ROOT / "guest_lane.py")
ledger_module = _load("conduit_push.guest_ledger", ROOT / "guest_ledger.py")
files = _load("conduit_push.guest_files", ROOT / "guest_files.py")
protocol = sys.modules["conduit_push.guest_protocol"]

UPLOAD = "20261219-" + "c" * 32


class Clock:
    def __init__(self):
        self.now = 1_766_145_600.0

    def __call__(self):
        return self.now


def _chunks(data, upload=UPLOAD, name="photo.jpg"):
    of = max(1, math.ceil(len(data) / protocol.CHUNK_BYTES))
    digest = hashlib.sha256(data).hexdigest()
    return [{"req": f"req_{upload[-6:]}{i:04d}", "upload": upload, "name": name, "size": len(data),
             "sha256": digest, "i": i, "of": of,
             "data": base64.b64encode(data[i * protocol.CHUNK_BYTES:(i + 1) * protocol.CHUNK_BYTES]).decode()}
            for i in range(of)]


@pytest.fixture
def store(tmp_path):
    clock = Clock()
    ledger = ledger_module.Ledger(tmp_path, clock=clock)
    made = files.GuestFiles(tmp_path, ledger, clock=clock)
    made.clock_ref = clock
    return made


def test_a_whole_upload_is_stored_under_guest_files(store, tmp_path):
    data = os.urandom(200_000)
    for chunk in _chunks(data):
        store.take_chunk("g_mei", chunk)
    assert store.status("g_mei", UPLOAD) == {"stored": True, "size": 200_000, "name": "photo.jpg"}
    path = store.stored_path("g_mei", UPLOAD, "photo.jpg")
    assert path == tmp_path / "conduit" / "guest-files" / UPLOAD / "photo.jpg"
    assert path.read_bytes() == data
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.ledger.upload(UPLOAD)["guest"] == "g_mei"
    assert not (tmp_path / "conduit-guests" / "incoming" / "g_mei" / UPLOAD).exists()


def test_a_resumed_upload_completes_without_resending_held_chunks(store):
    chunks = _chunks(os.urandom(200_000))
    store.take_chunk("g_mei", chunks[0])
    store.take_chunk("g_mei", chunks[2])
    assert store.status("g_mei", UPLOAD) == {"missing": [1]}
    store.take_chunk("g_mei", chunks[1])
    assert store.status("g_mei", UPLOAD)["stored"] is True


def test_a_repeated_chunk_is_a_no_op(store):
    chunks = _chunks(os.urandom(200_000))
    store.take_chunk("g_mei", chunks[0])
    store.take_chunk("g_mei", chunks[0])
    assert store.status("g_mei", UPLOAD) == {"missing": [1, 2]}
    for chunk in chunks:
        store.take_chunk("g_mei", chunk)
    store.take_chunk("g_mei", chunks[0])  # after it's stored, too
    assert store.status("g_mei", UPLOAD)["stored"] is True


def test_a_digest_mismatch_discards_the_upload(store, tmp_path):
    chunks = _chunks(os.urandom(1000))
    chunks[0]["sha256"] = "0" * 64
    with pytest.raises(files.GuestFileError) as raised:
        store.take_chunk("g_mei", chunks[0])
    assert raised.value.code == "bad_upload"
    assert not (tmp_path / "conduit-guests" / "incoming" / "g_mei" / UPLOAD).exists()
    assert not (tmp_path / "conduit" / "guest-files" / UPLOAD).exists()


def test_a_chunk_that_disagrees_with_the_first_is_refused(store):
    chunks = _chunks(os.urandom(200_000))
    store.take_chunk("g_mei", chunks[0])
    other = dict(chunks[1], name="other.jpg")
    with pytest.raises(files.GuestFileError) as raised:
        store.take_chunk("g_mei", other)
    assert raised.value.code == "bad_upload"


def test_another_guests_upload_is_not_yours(store):
    for chunk in _chunks(os.urandom(1000)):
        store.take_chunk("g_mei", chunk)
    with pytest.raises(files.GuestFileError) as raised:
        store.stored_path("g_kai", UPLOAD, "photo.jpg")
    assert raised.value.code == "not_yours"
    with pytest.raises(files.GuestFileError) as raised:
        store.take_chunk("g_kai", _chunks(os.urandom(1000))[0])
    assert raised.value.code == "not_yours"
    with pytest.raises(files.GuestFileError) as raised:
        store.status("g_kai", UPLOAD)
    assert raised.value.code == "not_yours"


def test_an_unfinished_upload_is_incomplete(store):
    store.take_chunk("g_mei", _chunks(os.urandom(200_000))[0])
    with pytest.raises(files.GuestFileError) as raised:
        store.stored_path("g_mei", UPLOAD, "photo.jpg")
    assert raised.value.code == "upload_incomplete"


def test_an_unknown_upload_has_every_chunk_missing(store):
    with pytest.raises(files.GuestFileError) as raised:
        store.status("g_mei", UPLOAD)
    assert raised.value.code == "no_upload"


def test_the_day_budget_refuses_past_256_mb(store, monkeypatch):
    monkeypatch.setattr(files, "GUEST_DAY_BYTES", 300_000)
    for chunk in _chunks(os.urandom(200_000)):
        store.take_chunk("g_mei", chunk)
    with pytest.raises(files.GuestFileError) as raised:
        store.take_chunk("g_mei", _chunks(os.urandom(200_000), upload="20261219-" + "d" * 32)[0])
    assert raised.value.code == "upload_budget"
    store.clock_ref.now += 86_400  # a new day
    store.take_chunk("g_mei", _chunks(os.urandom(200_000), upload="20261219-" + "d" * 32)[0])


def test_unfinished_uploads_count_against_the_incoming_cap(store, monkeypatch):
    monkeypatch.setattr(files, "GUEST_INCOMING_BYTES", 300_000)
    store.take_chunk("g_mei", _chunks(os.urandom(200_000))[0])
    with pytest.raises(files.GuestFileError) as raised:
        store.take_chunk("g_mei", _chunks(os.urandom(200_000), upload="20261219-" + "d" * 32)[0])
    assert raised.value.code == "upload_budget"


def test_unfinished_uploads_are_swept_after_a_day(store, tmp_path):
    store.take_chunk("g_mei", _chunks(os.urandom(200_000))[0])
    store.clock_ref.now += files.INCOMING_TTL_S + 1
    store.sweep()
    assert not (tmp_path / "conduit-guests" / "incoming" / "g_mei" / UPLOAD).exists()


def test_an_unsafe_name_is_refused(store):
    for name in ("..", "a\u202eb.jpg", "a:b.jpg"):
        chunk = _chunks(os.urandom(10), name=name)[0]
        with pytest.raises(files.GuestFileError) as raised:
            store.take_chunk("g_mei", chunk)
        assert raised.value.code == "bad_name"


def test_the_handlers_answer_only_attach_and_refusals(store):
    for name in ("room_setup", "guest_records", "guest_turns", "guest_stream", "guest_chats", "guest_handlers"):
        _load(f"conduit_push.{name}", ROOT / f"{name}.py")
    handlers = sys.modules["conduit_push.guest_handlers"]
    loop = types.SimpleNamespace(files=store)
    guest = types.SimpleNamespace(id="g_mei")
    chunks = _chunks(os.urandom(200_000))
    assert handlers.on_upload(loop, guest, None, chunks[0]) is None
    assert handlers.on_attach(loop, guest, None, {"req": "req_attach1", "upload": UPLOAD}) == \
        protocol.reply_body("req_attach1", {"missing": [1, 2]})
    refused = handlers.on_upload(loop, guest, None, dict(chunks[1], name="x.jpg"))
    assert refused["code"] == "bad_upload"
