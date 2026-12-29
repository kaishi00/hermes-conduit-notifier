"""Moving a Studio film between the person's computer and this host
(dashboard/api/studio_move.py): what's already here is reused by its hash,
the rest is sent and checked, and the engine is handed the whole folder; a
film the engine holds goes back to a computer file by file."""

import hashlib
import importlib.util
import json
import os
import pathlib
import sys
import shutil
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
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg

_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_studio_move", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)
move_mod = api.studio_move

FILM = "a1b2c3d4e5"
CLIP = os.urandom(70 * 1024)
STATE = b'{"id": "a1b2c3d4e5"}'


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.delattr(sys.modules["hermes_constants"], "get_default_hermes_root", raising=False)
    home = tmp_path / "hermes" / "profiles" / "nahida"
    home.mkdir(parents=True)
    monkeypatch.setattr(api.core, "_calls_home", lambda: home)
    monkeypatch.setattr(api.studio, "_studio_limiter", api.core._MintLimiter(1000, 60))
    monkeypatch.setattr(api.studio_move, "_move_file_limiter", api.core._MintLimiter(1000, 60))
    monkeypatch.setattr(api.workspace, "_managed_boundary", lambda: None)
    monkeypatch.setattr(api.studio_engine.supervisor, "tools", lambda: {"node": "node", "ffmpeg": "ffmpeg", "ffprobe": "ffprobe"})
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path / "hermes"))
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    http = TestClient(app)
    http.home = home
    http.root = api.studio_engine.studio_root()
    return http


def manifest(**extra):
    return {"film": FILM, "title": "Anime", "folder": "Anime", "files": [
        {"path": ".conduit-studio/state.json", "size": len(STATE), "sha256": sha(STATE)},
        {"path": ".conduit-studio/shelf/e1-v1.mp4", "size": len(CLIP), "sha256": sha(CLIP)},
    ], **extra}


def test_a_film_comes_to_the_host_reusing_what_a_bot_left_here(client):
    # Nahida made the clip here: it isn't sent again
    made = client.home / "workspace" / "clip.mp4"
    made.parent.mkdir(parents=True)
    made.write_bytes(CLIP)
    started = client.post(f"{BASE}/studio/moves", json=manifest()).json()
    assert started["need"] == [".conduit-studio/state.json"]
    assert started["reused_bytes"] == len(CLIP) and started["need_bytes"] == len(STATE) and started["fits"] is True
    move = started["move"]
    # not done while a file is missing, and a file that doesn't match its hash is refused
    assert client.post(f"{BASE}/studio/moves/{move}/done", json={"from": "C:\\Users\\Micro\\Videos\\Anime"}).status_code == 409
    bad = client.post(f"{BASE}/studio/moves/{move}/file", params={"path": ".conduit-studio/state.json"}, content=b'{"id": "b1b2c3d4e5"}')
    assert bad.status_code == 400
    assert client.post(f"{BASE}/studio/moves/{move}/file", params={"path": "../x"}, content=STATE).status_code == 400
    assert client.post(f"{BASE}/studio/moves/{move}/file", params={"path": "other.json"}, content=STATE).status_code == 400
    ok = client.post(f"{BASE}/studio/moves/{move}/file", params={"path": ".conduit-studio/state.json"}, content=STATE)
    assert ok.status_code == 200, ok.text
    assert client.get(f"{BASE}/studio/moves/{move}").json()["state"] == "sending"
    assert client.post(f"{BASE}/studio/moves/{move}/done", json={"from": "C:\\Users\\Micro\\Videos\\Anime"}).json() == {"ok": True}
    folder = client.root / "engine" / "moves" / move
    assert json.loads((folder / "ready.json").read_text())["from"] == "C:\\Users\\Micro\\Videos\\Anime"
    assert (folder / "staging" / ".conduit-studio" / "shelf" / "e1-v1.mp4").read_bytes() == CLIP
    assert client.get(f"{BASE}/studio/moves/{move}").json()["state"] == "ready"
    assert not (folder / "ready.json.part").exists()
    # sent again once handed over: refused, no second staging copy
    assert client.post(f"{BASE}/studio/moves/{move}/file", params={"path": ".conduit-studio/state.json"}, content=STATE).status_code == 409
    # the engine was asked for, and says how it went
    assert api.studio_engine._queue().engine_wanted()
    (folder / "adopted.json").write_text(json.dumps({"film": FILM}))
    assert client.get(f"{BASE}/studio/moves/{move}").json() == {"ok": True, "state": "adopted", "film": FILM}
    assert client.delete(f"{BASE}/studio/moves/{move}").status_code == 409


def test_a_stop_and_the_engine_taking_the_move_never_both_win(client):
    def handed():
        started = client.post(f"{BASE}/studio/moves", json=manifest()).json()
        move = started["move"]
        for path in started["need"]:
            body = STATE if path.endswith("state.json") else CLIP
            assert client.post(f"{BASE}/studio/moves/{move}/file", params={"path": path}, content=body).status_code == 200
        assert client.post(f"{BASE}/studio/moves/{move}/done", json={"from": "/pc/Anime"}).json() == {"ok": True}
        return move, client.root / "engine" / "moves" / move

    # the engine took it (renamed ready.json): a stop is refused, nothing is removed, and its answer can still come
    move, folder = handed()
    os.replace(folder / "ready.json", folder / "taken.json")
    refused = client.delete(f"{BASE}/studio/moves/{move}")
    assert refused.status_code == 409 and "taking" in refused.json()["detail"]
    assert folder.is_dir()
    assert client.get(f"{BASE}/studio/moves/{move}").json()["state"] == "ready"
    (folder / "adopted.json").write_text(json.dumps({"film": FILM}))
    assert client.get(f"{BASE}/studio/moves/{move}").json()["state"] == "adopted"
    # stopped first: ready.json is renamed before the folder goes, so an engine pass meanwhile finds nothing to take
    move, folder = handed()
    seen = []
    real = move_mod.shutil.rmtree
    move_mod.shutil.rmtree = lambda p, **kw: (seen.append(sorted(x.name for x in p.iterdir())), real(p, **kw))
    try:
        assert client.delete(f"{BASE}/studio/moves/{move}").json() == {"ok": True}
    finally:
        move_mod.shutil.rmtree = real
    assert "stopped.json" in seen[0] and "ready.json" not in seen[0]
    assert not folder.exists()
    # stopped, but its folder couldn't all go: it reads as gone, never "sending", and a file sent again says why
    move, folder = handed()
    move_mod.shutil.rmtree = lambda p, **kw: None
    try:
        assert client.delete(f"{BASE}/studio/moves/{move}").json() == {"ok": True}
    finally:
        move_mod.shutil.rmtree = real
    assert client.get(f"{BASE}/studio/moves/{move}").status_code == 404
    again = client.post(f"{BASE}/studio/moves/{move}/file", params={"path": ".conduit-studio/state.json"}, content=STATE)
    assert again.status_code == 409 and "stopped" in again.json()["detail"]
    # and one stopped while its files still came (no ready.json yet) reads the same way
    started = client.post(f"{BASE}/studio/moves", json=manifest()).json()
    move_mod.shutil.rmtree = lambda p, **kw: None
    try:
        assert client.delete(f"{BASE}/studio/moves/{started['move']}").json() == {"ok": True}
    finally:
        move_mod.shutil.rmtree = real
    assert client.get(f"{BASE}/studio/moves/{started['move']}").status_code == 404
    late = client.post(f"{BASE}/studio/moves/{started['move']}/file", params={"path": started["need"][0]}, content=CLIP)
    assert late.status_code == 409 and "stopped" in late.json()["detail"]
    # one the engine refused can be cleared
    move, folder = handed()
    os.replace(folder / "ready.json", folder / "taken.json")
    (folder / "failed.json").write_text(json.dumps({"why": "no"}))
    assert client.delete(f"{BASE}/studio/moves/{move}").json() == {"ok": True}
    # a file or a done sent again after the engine took it changes nothing
    move, folder = handed()
    os.replace(folder / "ready.json", folder / "taken.json")
    assert client.post(f"{BASE}/studio/moves/{move}/file", params={"path": ".conduit-studio/state.json"}, content=STATE).status_code == 409
    assert client.post(f"{BASE}/studio/moves/{move}/done", json={"from": "/pc/Anime"}).json() == {"ok": True}
    assert not (folder / "ready.json").exists()


def test_two_dones_at_once_never_hand_the_move_over_twice(client, monkeypatch):
    started = client.post(f"{BASE}/studio/moves", json=manifest()).json()
    move = started["move"]
    for path in started["need"]:
        body = STATE if path.endswith("state.json") else CLIP
        assert client.post(f"{BASE}/studio/moves/{move}/file", params={"path": path}, content=body).status_code == 200
    folder = client.root / "engine" / "moves" / move
    second: dict = {}

    def taken_at_once():
        # a second done arrives while the first is handing over; the engine takes the move before the first is done
        thread = threading.Thread(target=lambda: second.update(r=move_mod.finish_move(move, {"from": "/pc/Anime"})))
        second["t"] = thread
        thread.start()
        thread.join(0.2)
        assert thread.is_alive()
        os.replace(folder / "ready.json", folder / "taken.json")

    monkeypatch.setattr(api.studio_engine, "_queue", lambda: types.SimpleNamespace(want_engine=taken_at_once))
    assert move_mod.finish_move(move, {"from": "/pc/Anime"}) == {"ok": True}
    second["t"].join(5)
    assert second["r"] == {"ok": True}
    # no ready.json again for a stop to take: the stop is refused, the folder kept for the engine's answer
    assert not (folder / "ready.json").exists()
    assert client.delete(f"{BASE}/studio/moves/{move}").status_code == 409
    assert folder.is_dir()


def test_a_reused_record_is_copied_never_linked(client):
    # the engine rewrites state.json in place when it takes the move: a link would change the copy it came from
    big = b'{"id": "a1b2c3d4e5", "pad": "' + b"x" * (70 * 1024) + b'"}'
    there = client.home / "workspace" / "old" / "state.json"
    there.parent.mkdir(parents=True)
    there.write_bytes(big)
    made = client.home / "workspace" / "clip.mp4"
    made.write_bytes(CLIP)
    started = client.post(f"{BASE}/studio/moves", json=manifest(files=[
        {"path": ".conduit-studio/state.json", "size": len(big), "sha256": sha(big)},
        {"path": ".conduit-studio/shelf/e1-v1.mp4", "size": len(CLIP), "sha256": sha(CLIP)}])).json()
    assert started["need"] == []
    staging = client.root / "engine" / "moves" / started["move"] / "staging" / ".conduit-studio"
    assert (staging / "state.json").read_bytes() == big
    assert not os.path.samefile(staging / "state.json", there)
    (staging / "state.json").write_bytes(b"{}")
    assert there.read_bytes() == big
    # the clip is linked, not copied again
    assert os.path.samefile(staging / "shelf" / "e1-v1.mp4", made)


def test_a_move_is_refused_where_the_engine_cant_run_or_its_list_is_wrong(client, monkeypatch):
    for bad in ({"film": "x"}, manifest(files=[]), manifest(files=[{"path": "/etc/passwd", "size": 1, "sha256": "0" * 64}]),
                manifest(files=[{"path": "a", "size": -1, "sha256": "0" * 64}]),
                manifest(files=[{"path": "a", "size": 1, "sha256": "0" * 64}, {"path": "A", "size": 1, "sha256": "0" * 64}])):
        assert client.post(f"{BASE}/studio/moves", json=bad).status_code == 400, bad
    monkeypatch.setattr(api.studio_engine.supervisor, "tools", lambda: {"why": "Studio's engine needs FFmpeg on the Hermes host"})
    refused = client.post(f"{BASE}/studio/moves", json=manifest())
    assert refused.status_code == 409 and "FFmpeg" in refused.json()["detail"]
    assert client.get(f"{BASE}/studio/moves/0123456789abcdef0123").status_code == 404


def test_a_stopped_move_leaves_nothing_and_an_abandoned_one_is_cleared(client):
    started = client.post(f"{BASE}/studio/moves", json=manifest()).json()
    folder = client.root / "engine" / "moves" / started["move"]
    assert folder.is_dir()
    assert client.delete(f"{BASE}/studio/moves/{started['move']}").json() == {"ok": True}
    assert not folder.exists()
    # one nobody finished in a day goes when the next move starts
    old = client.post(f"{BASE}/studio/moves", json=manifest()).json()["move"]
    old_folder = client.root / "engine" / "moves" / old
    os.utime(old_folder, (1, 1))
    client.post(f"{BASE}/studio/moves", json=manifest())
    assert not old_folder.exists()
    # and one left with no move after it is cleared by the supervisor's rounds, at most hourly
    stale = client.post(f"{BASE}/studio/moves", json=manifest()).json()["move"]
    stale_folder = client.root / "engine" / "moves" / stale
    os.utime(stale_folder, (1, 1))
    move_mod._swept_at = 0.0
    move_mod.sweep_now_and_then()
    assert not stale_folder.exists()
    again = client.post(f"{BASE}/studio/moves", json=manifest()).json()["move"]
    os.utime(client.root / "engine" / "moves" / again, (1, 1))
    move_mod.sweep_now_and_then()
    assert (client.root / "engine" / "moves" / again).exists()
    client.delete(f"{BASE}/studio/moves/{again}")
    # a list cut short is no move
    broken = client.post(f"{BASE}/studio/moves", json=manifest()).json()["move"]
    (client.root / "engine" / "moves" / broken / "manifest.json").write_text('{"film": "a1b2')
    assert client.post(f"{BASE}/studio/moves/{broken}/done", json={"from": "C:\\x"}).status_code == 404
    assert client.post(f"{BASE}/studio/moves/{broken}/file", params={"path": ".conduit-studio/state.json"}, content=STATE).status_code == 404
    # while one move looks for files, a second waits its turn
    assert move_mod._starting.acquire(blocking=False)
    try:
        assert client.post(f"{BASE}/studio/moves", json=manifest()).status_code == 409
    finally:
        move_mod._starting.release()


def test_a_film_the_engine_holds_goes_back_to_a_computer(client):
    folder = client.root / "films" / "Duel"
    (folder / ".conduit-studio" / "cuts").mkdir(parents=True)
    (folder / ".conduit-studio" / "state.json").write_bytes(STATE)
    (folder / ".conduit-studio" / "mirror.json").write_text("{}")
    (folder / ".conduit-studio" / "cuts" / "working.mp4").write_bytes(CLIP)
    # Studio's small copies (one still being written), exports and shelf stills, made again where the film goes, and the host's
    # own sessions: none of them go; a folder of the film's own named proxies does
    for made in ("proxies/a1.mp4", "proxies/a1.mp4.3633971.1797332544798.mp4", "export/film.mp4", "stills/a1.jpg"):
        (folder / ".conduit-studio" / made).parent.mkdir(parents=True, exist_ok=True)
        (folder / ".conduit-studio" / made).write_bytes(CLIP)
    (folder / ".conduit-studio" / "codex.json").write_text("{}")
    # files Studio is still writing, gone before they'd be fetched; the person's own keep any name
    (folder / ".conduit-studio" / "renders").mkdir()
    (folder / ".conduit-studio" / "frames").mkdir()
    (folder / ".conduit-studio" / "frames" / "c0ffee.png").write_bytes(CLIP)
    for half in ("renders/s1-ab.mp4.part.mp4", "renders/s1-ab.mp4.frames", "cuts/w2.mp4.tmp.mp4", "cuts/w2.mp4.v.mp4",
                 "cuts/w2.mp4.txt", "state.json.tmp", "state.json.42.part", ".mirror.4242.json",
                 "poster.jpg.4242.1797346800000.jpg", "frames/tmp-ab12-over.png", "frames/tmp-look-3.png"):
        (folder / ".conduit-studio" / half).write_bytes(CLIP)
    (folder / "take.part.mp4").write_bytes(CLIP)
    (folder / "proxies").mkdir()
    (folder / "proxies" / "shot.mov").write_bytes(CLIP)
    (client.root / "registry.json").write_text(json.dumps([{"id": FILM, "title": "Duel", "folder": str(folder), "opened": 1}]))
    listed = client.get(f"{BASE}/studio/moves/out/{FILM}").json()
    assert listed["folder"] == "Duel" and listed["from"] == str(folder.resolve())
    assert sorted(f["path"] for f in listed["files"]) == [".conduit-studio/cuts/working.mp4", ".conduit-studio/frames/c0ffee.png",
                                                          ".conduit-studio/state.json",
                                                          "proxies/shot.mov", "take.part.mp4"]
    # each with its time, so a same-size save while the film comes shows
    cut = next(f for f in listed["files"] if f["path"].endswith("working.mp4"))
    assert cut["mtime"] == (folder / ".conduit-studio" / "cuts" / "working.mp4").stat().st_mtime_ns // 1_000_000
    got = client.get(f"{BASE}/studio/moves/out/{FILM}/file", params={"path": ".conduit-studio/state.json"})
    assert got.content == STATE
    assert client.get(f"{BASE}/studio/moves/out/{FILM}/file", params={"path": "../../registry.json"}).status_code == 404
    assert client.get(f"{BASE}/studio/moves/out/f6e5d4c3b2").status_code == 404
    assert client.post(f"{BASE}/studio/moves/out/{FILM}/release").json() == {"ok": True}
    assert (client.root / "engine" / "releases" / f"{FILM}.json").is_file()
    # while it's here it isn't sent here again: the second copy would be dropped for this one, its edits with it
    again = client.post(f"{BASE}/studio/moves", json=manifest())
    assert again.status_code == 409 and "already" in again.json()["detail"]
    assert not any((client.root / "engine" / "moves").glob("*/manifest.json"))


def test_find_here_reads_only_files_of_a_listed_size(tmp_path):
    keep = tmp_path / "a" / "clip.mp4"
    keep.parent.mkdir()
    keep.write_bytes(CLIP)
    other = tmp_path / "a" / "other.mp4"
    other.write_bytes(os.urandom(len(CLIP)))
    skipped = tmp_path / "moves" / "clip.mp4"
    skipped.parent.mkdir()
    skipped.write_bytes(CLIP)
    found = move_mod.find_here([{"path": "x", "size": len(CLIP), "sha256": sha(CLIP)}], [tmp_path], tmp_path / "moves")
    assert found == {sha(CLIP): keep}
    # a small file is sent, never looked for
    assert move_mod.find_here([{"path": "x", "size": len(STATE), "sha256": sha(STATE)}], [tmp_path], tmp_path / "moves") == {}


def test_find_here_counts_empty_folders_against_its_budget(tmp_path, monkeypatch):
    # a tree of empty folders ends the search as files would, so one move never holds the others for long
    monkeypatch.setattr(move_mod, "SCAN_FILES", 50)
    deep = tmp_path
    for i in range(200):
        deep = deep / f"d{i}"
    deep.mkdir(parents=True)
    (deep / "clip.mp4").write_bytes(CLIP)
    assert move_mod.find_here([{"path": "x", "size": len(CLIP), "sha256": sha(CLIP)}], [tmp_path], tmp_path / "moves") == {}


def test_a_done_sent_again_changes_nothing_and_set_aside_films_go_after_a_week(client):
    made = client.home / "workspace" / "clip.mp4"
    made.parent.mkdir(parents=True)
    made.write_bytes(CLIP)
    move = client.post(f"{BASE}/studio/moves", json=manifest()).json()["move"]
    client.post(f"{BASE}/studio/moves/{move}/file", params={"path": ".conduit-studio/state.json"}, content=STATE)
    assert client.post(f"{BASE}/studio/moves/{move}/done", json={"from": "C:\\Anime"}).json() == {"ok": True}
    folder = client.root / "engine" / "moves" / move
    first = (folder / "ready.json").read_text()
    # the engine took staging away; a retried done still answers ok and keeps the hand-over as it was
    import shutil
    shutil.rmtree(folder / "staging")
    assert client.post(f"{BASE}/studio/moves/{move}/done", json={"from": "C:\\Other"}).json() == {"ok": True}
    assert (folder / "ready.json").read_text() == first
    # films the engine set aside: by the time in their name, not the folder's own
    released = client.root / "engine" / "released"
    now = time.time()
    old = released / f"Anime-{int((now - move_mod.RELEASED_KEEP_S - 60) * 1000)}"
    fresh = released / f"Duel-{int((now - 60) * 1000)}"
    for f in (old, fresh):
        (f / ".conduit-studio").mkdir(parents=True)
        os.utime(f, (1, 1))
    move_mod.sweep_moves(now)
    assert not old.exists() and fresh.exists()


def test_a_file_waits_for_a_done_handing_the_move_over_and_never_lands_after_it(client, tmp_path):
    folder = tmp_path / "move"
    (folder / "staging").mkdir(parents=True)
    (folder / "manifest.json").write_text("{}")
    part = folder / ".x.part"
    part.write_bytes(CLIP)
    errors = []

    def keep():
        try:
            move_mod._keep_file(folder, part, "clip.mov")
        except Exception as exc:  # the 409 the route answers
            errors.append(exc)

    with move_mod._handover:
        thread = threading.Thread(target=keep)
        thread.start()
        thread.join(0.3)
        assert thread.is_alive()
        # the done hands the move over while the file waits: the engine takes staging
        (folder / "taken.json").write_text("{}")
        shutil.rmtree(folder / "staging")
    thread.join(5)
    assert errors and getattr(errors[0], "status_code", None) == 409
    assert not (folder / "staging").exists()
    # stopped and removed while a file still hashed: refused, and nothing is made again where the move was
    gone = tmp_path / "gone"
    with pytest.raises(Exception) as refused:
        move_mod._keep_file(gone, tmp_path / ".y.part", "a/clip.mov")
    assert getattr(refused.value, "status_code", None) == 404
    assert not gone.exists()


def test_a_moves_files_have_a_limit_of_their_own_so_a_big_film_never_takes_the_bots_slots(client, monkeypatch):
    # Studio's own limit nearly spent: the move's start takes the last slot, its files still go under theirs
    monkeypatch.setattr(api.studio, "_studio_limiter", api.core._MintLimiter(1, 60))
    monkeypatch.setattr(api.studio_move, "_move_file_limiter",
                        api.core._MintLimiter(2, 60, message="Too many Studio requests; try again shortly"))
    started = client.post(f"{BASE}/studio/moves", json=manifest())
    assert started.status_code == 200
    move = started.json()["move"]
    for path, data in ((".conduit-studio/state.json", STATE), (".conduit-studio/shelf/e1-v1.mp4", CLIP)):
        sent = client.post(f"{BASE}/studio/moves/{move}/file", params={"path": path}, content=data)
        assert sent.status_code == 200, sent.text
    # past the files' own limit: a 429 the computer waits out, not a refusal of the move
    again = client.post(f"{BASE}/studio/moves/{move}/file", params={"path": ".conduit-studio/state.json"}, content=STATE)
    assert again.status_code == 429 and "Too many Studio requests" in again.json()["detail"]
    # and Studio's other routes keep their own count
    assert client.get(f"{BASE}/studio/moves/{move}").status_code == 429
