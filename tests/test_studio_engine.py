"""Studio's engine on this host (dashboard/api/studio_engine.py): the plugin's
end of its wire (each ask run in-process against the plugin's own routes), the
supervisor that starts it while it's wanted, and bots' calls sent to it
(studio_tool._host_pick)."""

import hashlib
import importlib.util
import asyncio
import json
import os
import pathlib
import sys
import textwrap
import time
import types

import pytest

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
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_studio_engine", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)
engine_mod = api.studio_engine

HOST = store_mod.HOST_COMPUTER
PC = "asuka-computer-1"
FILM = "a1b2c3d4e5"


@pytest.fixture(autouse=True)
def names(monkeypatch):
    monkeypatch.setattr(tool.session_titles, "title", lambda key: "Opening titles")
    monkeypatch.setattr(tool.session_titles, "bot_name", lambda: "Nahida")
    monkeypatch.delattr(sys.modules["hermes_constants"], "get_default_hermes_root", raising=False)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    folder = tmp_path / "profiles" / "nahida"
    folder.mkdir(parents=True)
    monkeypatch.setattr(api.core, "_calls_home", lambda: folder)
    monkeypatch.setattr(api.studio, "_studio_limiter", api.core._MintLimiter(1000, 60))
    monkeypatch.setattr(api.workspace, "_managed_boundary", lambda: None)
    return folder


@pytest.fixture()
def exchange(tmp_path):
    folder = tmp_path / "studio" / "engine" / "exchange"
    folder.mkdir(parents=True)
    return folder


def ask(exchange, **message):
    return engine_mod.answer(message, exchange)


def test_the_engines_asks_run_against_the_plugins_own_routes(home, exchange):
    link = engine_mod.core.link_status
    link._link_app_noted.clear()
    # its poll marks it a computer of its own, by the name it gives (and never the app as seen)
    got = ask(exchange, t="http", method="GET", path=f"{BASE}/studio/next?computer={HOST}&name=Hermes%20host&platform=linux&wait=0",
              timeout=40000)
    assert got == {"ok": True, "value": {"ok": True, "requests": [], "films": []}}
    assert store_mod.StudioStore(home).online()[HOST]["name"] == "Hermes host"
    assert link._link_app_noted == {}
    # a film's record, kept under it, and the phone's list says so
    put = ask(exchange, t="http", method="PUT", path=f"{BASE}/studio/films/{FILM}?computer={HOST}",
              body={"title": "Duel", "view": {"id": FILM}}, timeout=60000)
    assert put["ok"] is True
    films = store_mod.FilmStore(home).films()
    assert [(f["id"], f["computer"], f["computer_name"]) for f in films] == [(FILM, HOST, "Hermes host")]
    # a route's refusal comes back with its status and words
    bad = ask(exchange, t="http", method="GET", path=f"{BASE}/studio/films/f6e5d4c3b2", timeout=60000)
    assert bad["ok"] is False and bad["status"] == 404
    # nothing outside the plugin's routes
    assert ask(exchange, t="http", method="GET", path="/api/status", timeout=1000)["status"] == 404
    assert "doesn't know" in ask(exchange, t="nope")["error"]


def test_files_go_through_the_exchange_folder_only(home, exchange, tmp_path):
    ask(exchange, t="http", method="PUT", path=f"{BASE}/studio/films/{FILM}?computer={HOST}",
        body={"title": "Duel", "view": {"id": FILM}}, timeout=60000)
    # a small copy for the phone, read from the file the engine wrote
    upload = exchange / "0123abcd"
    upload.write_bytes(b"\x00\x01poster")
    sent = ask(exchange, t="send", path=f"{BASE}/studio/films/{FILM}/preview?computer={HOST}&f=posters/s1.jpg&mime=image/jpeg",
               file=str(upload), timeout=60000)
    assert sent["ok"] is True, sent
    # and back out to a file the engine reads, with its type and size
    target = exchange / "4567cdef"
    got = ask(exchange, t="get", path=f"{BASE}/studio/films/{FILM}/preview?f=posters/s1.jpg", file=str(target))
    assert got["ok"] is True, got
    assert target.read_bytes() == b"\x00\x01poster" and got["size"] == 8
    # a path outside its folder is refused, never read or written
    outside = tmp_path / "secret"
    outside.write_text("x")
    assert ask(exchange, t="send", path=f"{BASE}/studio/blob?computer={HOST}&id=1", file=str(outside))["ok"] is False
    assert ask(exchange, t="get", path=f"{BASE}/studio/blob?computer={HOST}&id=1", file="../x")["ok"] is False
    # a refused get leaves no file behind
    gone = exchange / "89abcdef"
    assert ask(exchange, t="get", path=f"{BASE}/studio/films/{FILM}/preview?f=nope.jpg", file=str(gone))["ok"] is False
    assert not gone.exists()


def test_desktop_loads_a_held_films_media_and_nothing_else(home, exchange, tmp_path):
    root = engine_mod.studio_root()
    data = root / "films" / "Duel" / ".conduit-studio"
    (data / "cuts").mkdir(parents=True)
    (data / "cuts" / "working-3f.mp4").write_bytes(b"cut!")
    (data / "state.json").write_text('{"agents": {"a": {"token": "k"}}}')
    (data / "cuts" / "notes.txt").write_text("x")
    (root / "registry.json").write_text(json.dumps([{"id": FILM, "title": "Duel", "folder": str(root / "films" / "Duel"), "opened": 1}]))
    target = exchange / "0a0b0c0d"
    got = ask(exchange, t="get", path=f"{BASE}/studio/films/{FILM}/file?f=cuts/working-3f.mp4", file=str(target))
    assert got["ok"] is True and got["type"] == "video/mp4", got
    assert target.read_bytes() == b"cut!"
    _, kind = engine_mod.film_file(root, FILM, "cuts/working-3f.mp4")
    assert kind == "video/mp4"
    # every kind of clip the Shelf takes, AVI too
    (data / "shelf").mkdir()
    (data / "shelf" / "0f1e2d.avi").write_bytes(b"avi")
    assert engine_mod.film_file(root, FILM, "shelf/0f1e2d.avi")[1] == "video/x-msvideo"
    # the beats the engine writes, as JSON; JSON anywhere else is never served
    (data / "beats").mkdir()
    (data / "beats" / "song.json").write_text("{}")
    (data / "cuts" / "plan.json").write_text("{}")
    assert engine_mod.film_file(root, FILM, "beats/song.json")[1] == "application/json"
    # a link is judged where it lands: one in cuts/ that leads to the record isn't served
    (data / "cuts" / "evil.mp4").symlink_to(data / "state.json")
    (data / "cuts" / "back").symlink_to(data)
    # its record, a type that isn't media, a way out, a film not held here, a NUL: none of them
    for f in ("state.json", "cuts/notes.txt", "cuts/../state.json", "../../registry.json", "cuts/", "renders/none.mp4",
              "cuts/plan.json", "cuts/evil.mp4", "cuts/back/state.json", "cuts/\x00.mp4"):
        assert engine_mod.film_file(root, FILM, f) is None, f
    assert engine_mod.film_file(root, "f6e5d4c3b2", "cuts/working-3f.mp4") is None
    # a film whose folder isn't one of the engine's own is never read
    elsewhere = tmp_path / "elsewhere" / ".conduit-studio" / "cuts"
    elsewhere.mkdir(parents=True)
    (elsewhere / "a.mp4").write_bytes(b"x")
    (root / "registry.json").write_text(json.dumps([{"id": FILM, "folder": str(tmp_path / "elsewhere")}]))
    assert engine_mod.film_file(root, FILM, "cuts/a.mp4") is None
    gone = exchange / "1a1b1c1d"
    assert ask(exchange, t="get", path=f"{BASE}/studio/films/{FILM}/file?f=cuts/a.mp4", file=str(gone))["status"] == 404


def test_a_call_to_hermes_goes_through_the_broker_on_the_bots_profile(home, exchange, monkeypatch):
    seen = []

    class Broker:
        def __init__(self, broker_home):
            self.home = broker_home

        def _dispatch(self, method, params):
            seen.append((self.home, method, params))
            return {"status": "queued"}

    broker = types.SimpleNamespace(Broker=Broker)
    monkeypatch.setattr(api.core, "_plugin_package_module", lambda name: broker)
    got = ask(exchange, t="rpc", method="prompt.submit", params={"session_id": "s", "text": "hi", "profile": "nahida"})
    assert got == {"ok": True, "value": {"status": "queued"}}
    assert seen[0][0] == home and seen[0][1] == "prompt.submit"
    # an odd profile is the default one, never a path
    ask(exchange, t="rpc", method="session.steer", params={"profile": "../x"})
    assert seen[1][0] == home.parent.parent


FAKE_ENGINE = textwrap.dedent("""
    import json, os, sys
    print(json.dumps({"t": "hello", "v": 1, "computer": "hermes-host", "version": "test"}), flush=True)
    print(json.dumps({"id": 1, "t": "http", "method": "GET",
                      "path": "/api/plugins/conduit_push/studio/next?computer=hermes-host&name=Hermes%20host&platform=linux&wait=0",
                      "timeout": 1000}), flush=True)
    reply = json.loads(sys.stdin.readline())
    with open(os.path.join(os.environ["STUDIO_ROOT"], "heard.json"), "w") as f:
        json.dump({"reply": reply, "env": {k: os.environ.get(k) for k in ("STUDIO_FFMPEG", "STUDIO_FFPROBE", "STUDIO_AUTHORITY")}}, f)
    for line in sys.stdin:
        if json.loads(line).get("t") == "stop":
            break
""")


@pytest.mark.skipif(os.name != "posix", reason="the engine runs on POSIX hosts")
def test_the_supervisor_starts_the_engine_while_its_wanted_and_stops_it_after(home, tmp_path, monkeypatch):
    fake = tmp_path / "engine.py"
    fake.write_text(FAKE_ENGINE)
    monkeypatch.setattr(engine_mod, "_engine_file", lambda: str(fake))
    tools = {"node": sys.executable, "ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"}
    monkeypatch.setattr(engine_mod, "find_tools", lambda: dict(tools))
    sup = engine_mod.Supervisor()
    root = engine_mod.studio_root()
    queue = store_mod.StudioStore(home)
    # nothing held, nobody asked: it doesn't run, but notes that it can
    sup.check()
    assert sup.engine is None and queue.engine_state() == {"can": True, "why": ""}
    # a bot asked: it runs, says hello, and its asks are answered
    queue.want_engine()
    sup.check()
    assert sup.engine is not None and sup.engine.hello["version"] == "test"
    heard = root / "heard.json"
    for _ in range(200):
        if heard.exists():
            break
        time.sleep(0.02)
    got = json.loads(heard.read_text())
    assert got["reply"]["id"] == 1 and got["reply"]["ok"] is True
    assert got["env"] == {"STUDIO_FFMPEG": "/usr/bin/ffmpeg", "STUDIO_FFPROBE": "/usr/bin/ffprobe", "STUDIO_AUTHORITY": "0"}
    assert sup.state()["running"] is True
    # it holds a film: still wanted past the ask
    (root / "registry.json").write_text(json.dumps([{"id": FILM}]))
    os.utime(queue.root / "engine-wanted", (0, 0))
    sup.check()
    assert sup.engine is not None and sup.engine.running()
    # a list that can't be read keeps it for UNREADABLE_ROUNDS rounds, and a readable one starts the count again
    (root / "registry.json").write_text("{}")
    for _ in range(engine_mod.UNREADABLE_ROUNDS):
        sup.check()
        assert sup.engine is not None
    (root / "registry.json").write_text(json.dumps([{"id": FILM}]))
    sup.check()
    (root / "registry.json").write_text("{}")
    for _ in range(engine_mod.UNREADABLE_ROUNDS):
        sup.check()
        assert sup.engine is not None
    process = sup.engine.process
    sup.check()
    assert sup.engine is None and process.poll() is not None
    # and it never starts on one
    sup.check()
    assert sup.engine is None
    # a film again: it starts
    (root / "registry.json").write_text(json.dumps([{"id": FILM}]))
    sup._next_start = 0.0
    sup.check()
    assert sup.engine is not None
    # no film, no ask: it stops
    (root / "registry.json").write_text("[]")
    process = sup.engine.process
    sup.check()
    assert sup.engine is None and process.poll() is not None


def test_the_supervisor_notes_why_the_engine_cant_run(home, monkeypatch):
    monkeypatch.setattr(engine_mod, "find_tools", lambda: {"why": "Studio's engine needs FFmpeg on the Hermes host"})
    sup = engine_mod.Supervisor()
    queue = store_mod.StudioStore(home)
    queue.want_engine()
    sup.check()
    assert sup.engine is None
    assert queue.engine_state() == {"can": False, "why": "Studio's engine needs FFmpeg on the Hermes host"}
    assert sup.state()["can"] is False


def test_find_tools_needs_node_20_and_ffmpeg(monkeypatch, tmp_path):
    monkeypatch.setattr(engine_mod, "_hosted", lambda: False)
    engine = tmp_path / "studio-engine.mjs"
    engine.write_text("")
    monkeypatch.setattr(engine_mod, "_engine_file", lambda: str(engine))
    which = {"node": "/usr/bin/node", "ffmpeg": "/usr/bin/ffmpeg", "ffprobe": "/usr/bin/ffprobe"}
    monkeypatch.setattr(engine_mod.shutil, "which", lambda name: which.get(name))
    monkeypatch.setattr(engine_mod, "_node_version", lambda node: (18, 19))
    assert "it has 18.19" in engine_mod.find_tools()["why"]
    monkeypatch.setattr(engine_mod, "_node_version", lambda node: (22, 1))
    assert engine_mod.find_tools() == which
    del which["ffprobe"]
    assert "FFmpeg" in engine_mod.find_tools()["why"]
    monkeypatch.setattr(engine_mod, "_hosted", lambda: True)
    assert "hosted" in engine_mod.find_tools()["why"]


# --- bots' calls, sent to the engine ------------------------------------------


@pytest.fixture()
def store(home):
    return store_mod.StudioStore(home)


def test_a_bots_new_film_goes_to_the_engine_when_it_can_run_here(store, home):
    # no supervisor here lately: today's rules
    assert tool._host_pick(store, "nahida", "join", {"start": True, "title": "Duel"}) is None
    store.note_engine(True)
    picked = tool._host_pick(store, "nahida", "join", {"start": True, "title": "Duel"})
    assert picked == (HOST, {"name": "Hermes host", "platform": "linux"})
    # and it's woken for it
    assert store.engine_wanted()
    # a computer named is that computer's; the host by name or id is the engine's
    assert tool._host_pick(store, "nahida", "join", {"start": True, "computer": "Asuka"}) is None
    assert tool._host_pick(store, "nahida", "notes", {"computer": "hermes host"})[0] == HOST
    # a film it doesn't keep, named, isn't its
    assert tool._host_pick(store, "nahida", "join", {"production": "Anime"}) is None
    store.note_engine(False, "Studio's engine needs FFmpeg on the Hermes host")
    assert tool._host_pick(store, "nahida", "join", {"start": True}) is None


def test_a_film_the_engine_keeps_and_its_bot_go_to_the_engine(store, home):
    store.note_engine(True)
    films = store_mod.FilmStore(home)
    store.note_computer(HOST, "Hermes host", "linux")
    films.put_view(FILM, HOST, "Vending  machine duel", {"id": FILM})
    assert tool._host_pick(store, "nahida", "join", {"production": "vending machine duel"})[0] == HOST
    # the bot that last worked there goes on there
    store.note_member("nahida", HOST, "Vending machine duel")
    assert tool._host_pick(store, "nahida", "notes", {})[0] == HOST
    # another bot, whose film is on the PC, doesn't
    store.note_member("furina", PC, "Anime")
    assert tool._host_pick(store, "furina", "notes", {}) is None


def test_with_the_engine_and_one_computer_open_a_call_for_neither_goes_to_the_computer(store):
    store.note_computer(HOST, "Hermes host", "linux")
    store.note_computer(PC, "Asuka", "windows")
    assert tool._pick_computer(store, "nahida", None)[0] == PC
    store.note_computer("agriass-air-01", "Mac", "mac")
    assert "which_computer" in tool._pick_computer(store, "nahida", None)


def test_a_large_file_goes_to_the_route_a_chunk_at_a_time(monkeypatch):
    read: list = []

    def chunks():
        for i in range(4):
            read.append(i)
            yield bytes([i]) * 3

    seen: list = []

    async def app(scope, receive, send):
        seen.append(dict(scope["headers"])[b"content-length"])
        while True:
            message = await receive()
            # never more than one chunk read ahead of what the route has taken
            seen.append((message["body"], message["more_body"], len(read)))
            if not message["more_body"]:
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    monkeypatch.setattr(engine_mod, "_plugin_app", lambda: app)
    status, _, out = asyncio.run(engine_mod._asgi("POST", f"{BASE}/studio/blob", chunks, "application/octet-stream", size=12))
    assert status == 200 and out == b"{}"
    assert seen[0] == b"12"
    assert [s[:2] for s in seen[1:]] == [(b"\x00" * 3, True), (b"\x01" * 3, True), (b"\x02" * 3, True), (b"\x03" * 3, False)]
    assert [s[2] for s in seen[1:]] == [2, 3, 4, 4]


def test_a_film_list_that_cant_be_read_keeps_a_running_engine_for_a_while_only(home):
    root = engine_mod.studio_root()
    root.mkdir(parents=True, exist_ok=True)
    queue = engine_mod._queue()
    assert engine_mod.wanted(root, queue) is queue.engine_wanted()
    for bad in ('[{"id": "a1b2', '{}', 'null'):
        (root / "registry.json").write_text(bad)
        assert engine_mod._films_held(root) == -1 and engine_mod.wanted(root, queue, unknown_held=True) is True
        # with no engine running (or unreadable too long) it starts nothing and stops a running one
        assert engine_mod.wanted(root, queue) is queue.engine_wanted()
    (root / "registry.json").write_text("[]")
    assert engine_mod._films_held(root) == 0


def test_an_ask_is_let_go_when_the_engine_stops_waiting(monkeypatch):
    async def hangs():
        await asyncio.sleep(5)
        return 200, {}, b"{}"
    status, _, out = engine_mod._run({"timeout": 50}, hangs())
    assert status == 504 and b"didn't answer" in out
    assert engine_mod._run({"timeout": "soon"}, _quick())[0] == 200
    # with no timeout of its own, a file it fetches waits as long as the engine does
    waited = []
    monkeypatch.setattr(engine_mod.asyncio, "wait_for", lambda request, limit: (waited.append(limit), request)[1])
    engine_mod._run({"t": "get"}, _quick())
    engine_mod._run({"t": "http"}, _quick())
    assert waited == [engine_mod.FILE_ASK_S, engine_mod.ASK_S]


async def _quick():
    return 200, {}, b"{}"


def test_the_engines_asks_never_count_as_the_app_being_seen():
    link = engine_mod.core.link_status
    assert link._from_conduit({"user-agent": "Python"}) is True
    assert link._from_conduit({"x-conduit-studio-engine": "1"}) is False


def test_a_newer_load_of_the_files_takes_the_engine_over(monkeypatch):
    # Hermes 1.0.4 loads an updated plugin's dashboard files again in the running dashboard:
    # this load's supervisor stops its engine and lets go of the host's lock for the new one's.
    sup = engine_mod.Supervisor()
    stopped, unlocked = [], []

    class Engine:
        def stop(self, wait=10.0):
            stopped.append(wait)

    sup.engine = Engine()
    sup._thread = object()
    monkeypatch.setattr(sup, "_unlock", lambda: unlocked.append(True))
    monkeypatch.setattr(sup, "check", lambda: pytest.fail("a superseded load runs no round"))
    monkeypatch.setattr(engine_mod.core, "superseded", lambda: True)
    sup._run()
    assert stopped and unlocked and sup.engine is None and sup._thread is None


def test_source_json_sha256_matches_the_bundled_engine():
    bundle = ROOT / "studio_engine"
    source = json.loads((bundle / "SOURCE.json").read_text())
    assert source["desktop_commit"] and len(source["desktop_commit"]) == 40
    assert hashlib.sha256((bundle / "studio-engine.mjs").read_bytes()).hexdigest() == source["sha256"]
