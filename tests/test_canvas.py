"""Tests for Conduit Canvas: store, auto-rebase, snapshots, undo/redo, REST API, and dual steering."""

import asyncio
import base64
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hc = types.ModuleType("hermes_constants")
    _hc.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hc
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


cs = _load("conduit_push.canvas_store", ROOT / "canvas_store.py")
ct = _load("conduit_push.canvas_tool", ROOT / "canvas_tool.py")
_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_canvas", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class Clock:
    def __init__(self):
        self.now = 2_000_000.0

    def __call__(self):
        self.now += 1.0
        return self.now


@pytest.fixture()
def store(tmp_path):
    return cs.CanvasStore(tmp_path, clock=Clock())


@pytest.mark.parametrize("edit_before_read", [False, True])
def test_canvas_stream_covers_edit_during_init_and_replay(store, monkeypatch, edit_before_read):
    cid = store.open_canvas("Race")["id"]
    monkeypatch.setattr(api.core, "_calls_home", lambda: store.home)
    monkeypatch.setattr(api.core, "_plugin_package_module", {"canvas_store": cs, "canvas_tool": ct}.__getitem__)

    async def scoped(request, profile, run):
        return run()

    monkeypatch.setattr(api.canvas, "_scoped", scoped)
    get = cs.CanvasStore.get_canvas

    def race(self, canvas_id):
        monkeypatch.setattr(cs.CanvasStore, "get_canvas", get)
        old = get(self, canvas_id)
        store.commit(cid, [{"op": "upsert_node", "id": "api", "label": "API"}], actor="hermes", base_rev=1)
        return get(self, canvas_id) if edit_before_read else old

    monkeypatch.setattr(cs.CanvasStore, "get_canvas", race)

    async def collect():
        polls = iter([False, False, True])

        async def disconnected():
            return next(polls)

        response = await api.canvas.stream_canvas(cid, types.SimpleNamespace(is_disconnected=disconnected))
        frames = []
        async for chunk in response.body_iterator:
            frame = json.loads(chunk.removeprefix("data: "))
            frames.append((frame["type"], frame["canvas"]["rev"]))
            if len(frames) == 1 and edit_before_read:
                store.save_snapshot(cid, "Keep")
            elif len(frames) == 2:
                # Simulate a replay of the last commit, then another real edit.
                cs._emit({"home": str(store.home), "type": "canvas.commit", "canvas_id": cid, "rev": 2})
                store.commit(cid, [{"op": "upsert_node", "id": "db", "label": "DB"}], actor="live", base_rev=2)
        return frames

    assert asyncio.run(collect()) == [
        ("canvas.init", 2 if edit_before_read else 1),
        ("canvas.snapshot" if edit_before_read else "canvas.commit", 2),
        ("canvas.commit", 3),
    ]


def test_open_commit_and_disjoint_auto_rebase(store):
    view = store.open_canvas("Farm Network", layout="LR", session_id="s1", actor="live")
    cid = view["id"]
    assert view["rev"] == 1

    # MiniCPM sketches two nodes at rev 2
    r2 = store.commit(
        cid,
        [
            {"op": "upsert_node", "id": "zumab0", "label": "zumab0", "shape": "diamond", "tone": "amber"},
            {"op": "upsert_node", "id": "r720", "label": "pve-720-01", "shape": "card"},
            {"op": "connect", "from": "zumab0", "to": "r720", "label": "BGP"},
        ],
        actor="live",
        base_rev=1,
    )
    assert r2["rev"] == 2 and r2["rebased_from"] is None

    # MiniCPM keeps sketching lab-aibeast at rev 3 while Hermes was reading rev 2
    r3 = store.commit(
        cid,
        [{"op": "upsert_node", "id": "aibeast", "label": "lab-aibeast", "tone": "emerald"}],
        actor="live",
        base_rev=2,
    )
    assert r3["rev"] == 3

    # Hermes enriches r720.info against base_rev=2 -> disjoint domain, auto-rebases cleanly to rev 4!
    r4 = store.commit(
        cid,
        [{"op": "patch_info", "id": "r720", "info": {"kv": [{"k": "OSD", "v": "12 SSD"}]}}],
        actor="hermes",
        base_rev=2,
    )
    assert r4["rev"] == 4
    assert r4["rebased_from"] == 2
    nodes = {n["id"]: n for n in r4["canvas"]["nodes"]}
    assert "aibeast" in nodes
    assert nodes["r720"]["info"]["kv"] == [{"k": "OSD", "v": "12 SSD"}]
    assert r4["canvas"]["recent_actors"]["r720"] == "hermes"


def test_same_element_same_domain_conflict_is_rejected(store):
    cid = store.open_canvas("Conflict Check", actor="live")["id"]
    store.commit(cid, [{"op": "upsert_node", "id": "n1", "label": "v1"}], actor="live", base_rev=1)
    store.commit(cid, [{"op": "patch_info", "id": "n1", "info": {"note": "from live"}}], actor="live", base_rev=2)
    with pytest.raises(cs.CanvasError) as exc:
        store.commit(cid, [{"op": "patch_info", "id": "n1", "info": {"note": "from hermes"}}], actor="hermes", base_rev=2)
    assert exc.value.code == "conflict"
    assert exc.value.details["current_rev"] == 3


def test_snapshots_undo_and_redo(store):
    cid = store.open_canvas("Failover Sim", actor="live")["id"]
    store.commit(cid, [{"op": "upsert_node", "id": "primary", "label": "AIBeast"}], actor="live")
    snap = store.save_snapshot(cid, "healthy-baseline", actor="live")
    assert snap["rev"] == 2

    store.commit(cid, [{"op": "upsert_node", "id": "backup", "label": "V100"}], actor="live")
    assert len(store.get_canvas(cid)["nodes"]) == 2

    undone = store.undo(cid, steps=1, actor="user")
    assert len(undone["canvas"]["nodes"]) == 1
    assert undone["canvas"]["can_redo"] is True

    redone = store.redo(cid, actor="user")
    assert len(redone["canvas"]["nodes"]) == 2

    restored = store.restore_snapshot(cid, snapshot_name="healthy-baseline", actor="live")
    assert restored["restored_rev"] == 2
    assert len(restored["canvas"]["nodes"]) == 1


def test_camera_only_revisions_rebase_without_consuming_undo_or_redo(store):
    cid = store.open_canvas("Navigation")["id"]
    zoomed = store.set_viewport(cid, {"mode": "zoom", "zoom": 1.5})["canvas"]
    assert zoomed["rev"] == 2 and not zoomed["can_undo"]
    added = store.commit(cid, [{"op": "upsert_node", "id": "db"}], base_rev=1)
    assert added["rebased_from"] == 1
    store.commit(cid, [], camera={"mode": "focus", "targets": ["db"]})
    store.set_viewport(cid, {"mode": "pan", "dx": 25})
    undone = store.undo(cid)["canvas"]
    assert not undone["nodes"] and not undone["can_undo"]
    fit = store.set_viewport(cid, {"mode": "fit"})["canvas"]
    assert fit["can_redo"] and not fit["can_undo"]
    assert store.redo(cid)["canvas"]["nodes"][0]["id"] == "db"


def test_resize_and_graph_edits_with_camera_still_take_undo_steps(store):
    initial = store.open_canvas("Resize")
    cid = initial["id"]
    store.set_viewport(cid, {"mode": "resize", "width": 2000})
    store.commit(cid, [{"op": "upsert_node", "id": "db"}], camera={"mode": "fit"})
    undone = store.undo(cid)["canvas"]
    assert not undone["nodes"] and undone["world"]["width"] == 2000
    assert store.undo(cid)["canvas"]["world"] == initial["world"]
    store.commit(cid, [], layout="TB", camera={"mode": "fit"})
    assert not store.get_canvas(cid)["can_redo"]
    assert store.undo(cid)["canvas"]["layout"] == initial["layout"]


def test_open_canvas_by_existing_id_is_idempotent(store):
    first = store.open_canvas("Farm Network", canvas_id="farm-fixed", actor="live")
    store.commit("farm-fixed", [{"op": "upsert_node", "id": "gw", "label": "Edge"}], actor="live")
    again = store.open_canvas("Overwrite Attempt", canvas_id="farm-fixed", actor="live")
    assert again["rev"] == 2
    assert len(again["nodes"]) == 1
    assert again["nodes"][0]["id"] == "gw"


def test_tool_export_live_page_and_raster_inspect(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    opened = json.loads(ct.handle_tool({"action": "open", "title": "Export Test"}, session_id="s9", home=tmp_path))
    cid = opened["canvas_id"]
    ct.handle_tool(
        {"action": "commit", "canvas_id": cid, "ops": [{"op": "upsert_node", "id": "gw", "label": "Edge"}]},
        session_id="s9",
        home=tmp_path,
    )
    page_res = json.loads(ct.handle_tool({"action": "export", "canvas_id": cid, "export_as": "live_page"}, session_id="s9", home=tmp_path))
    assert page_res["ok"] is True
    assert page_res["directive"].startswith('::page{id="')

    store = cs.CanvasStore(tmp_path)
    store.save_raster(cid, TINY_PNG)
    png_res = json.loads(ct.handle_tool(
        {"action": "export", "canvas_id": cid, "export_as": "png", "inspect": True},
        session_id="s9",
        home=tmp_path,
    ))
    assert png_res["ok"] is True
    assert png_res["screenshot"].startswith("data:image/png;base64,")


def test_own_model_yield_queued_steering_piggybacks_on_tool_output(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)

    class _DummyCall:
        profile = "default"
        own_model = None
        agent = None

    class _DummyReadBack:
        def attach(self, *a, **kw):
            pass

        def close(self):
            pass

    sent_frames = []

    async def _run():
        call = _DummyCall()
        om = api.local_live_own_model._LocalLiveOwnModel(call, lambda _: asyncio.sleep(0), _DummyReadBack(), None)
        om.mine = True

        async def _to_server(raw):
            sent_frames.append(json.loads(raw))

        om.to_server = _to_server
        # Simulate in-flight tool call (pending=1): Hermes commit queues instead of interrupting!
        om.pending = 1
        om.queue_steer("[CANVAS SYNC rev=5 by hermes: enriched pve-720]")
        assert len(sent_frames) == 0
        assert len(om.pending_notes) == 1

        # Simulate active speech (pending=0, active=True): queues until response.done!
        om.pending = 0
        om.active = True
        om.queue_steer("[CANVAS SYNC rev=6 by hermes: enriched lab-aibeast]")
        assert len(sent_frames) == 0
        assert len(om.pending_notes) == 2

        # response.done yields -> flushes both coalesced notes silently (no response.create)
        await om.from_server(json.dumps({"type": "response.done", "response": {"output": []}}))
        assert len(sent_frames) == 1
        assert sent_frames[0]["type"] == "conversation.item.create"
        text = sent_frames[0]["item"]["content"][0]["text"]
        assert "rev=5" in text and "rev=6" in text
        om.close()

    asyncio.run(_run())


def test_canvas_http_routes_and_raster_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)

    async def _fake_profile(request, profile=None):
        return profile or "default"

    async def _fake_scoped(profile, fn):
        return fn()

    monkeypatch.setattr(api.core, "_conduit_route_profile_no_store", _fake_profile)
    monkeypatch.setattr(api.core, "_run_scoped", _fake_scoped)

    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)

    library = f"{BASE}/canvas/assets/library"
    assert client.post(library, json={"base64": "QmFk"}).status_code == 400
    asset = client.post(library, json={"base64": base64.b64encode(TINY_PNG).decode(), "filename": "logo.png"})
    assert asset.status_code == 200, asset.text
    image_id = asset.json()["image_id"]
    assert client.get(library).json()["assets"][0]["image_id"] == image_id
    image = client.get(f"{BASE}/canvas/assets/image/{image_id}")
    assert image.json()["data_url"].startswith("data:image/png;base64,")
    assert image.headers["cache-control"] == "no-store"

    r_open = client.post(f"{BASE}/canvas", json={"title": "API Canvas", "layout": "TB", "session_id": "s1"})
    assert r_open.status_code == 200
    cid = r_open.json()["canvas_id"]

    r_commit = client.post(f"{BASE}/canvas/{cid}/commit", json={
        "actor": "live",
        "base_rev": 1,
        "ops": [{"op": "upsert_node", "id": "n1", "label": "Router"}],
    })
    assert r_commit.status_code == 200
    assert r_commit.json()["rev"] == 2

    for action in ("handoff", "commit"):
        reject = client.post(f"{BASE}/canvas/{cid}/{action}", json={
            "require_selected": True, "session_id": "other", "actor": "user",
            "ops": [{"op": "remove", "id": "n1"}],
        })
        assert reject.status_code == 409
    assert client.post(f"{BASE}/canvas/{cid}/handoff", json={
        "require_selected": True, "session_id": "s1"}).status_code == 200
    r_svg = client.get(f"{BASE}/canvas/{cid}/svg")
    assert r_svg.status_code == 200
    assert "<svg " in r_svg.text and "Router" in r_svg.text

    b64 = base64.b64encode(TINY_PNG).decode("ascii")
    r_png = client.post(f"{BASE}/canvas/{cid}/raster", json={"png": f"data:image/png;base64,{b64}"})
    assert r_png.status_code == 200
    assert r_png.json()["bytes"] == len(TINY_PNG)
    stale = client.post(f"{BASE}/canvas/{cid}/raster", json={"png": f"data:image/png;base64,{b64}", "rev": 1})
    assert stale.status_code == 409
    handoff = client.post(f"{BASE}/canvas/{cid}/handoff", json={"session_id": "new-chat"}).json()
    assert handoff["canvas"]["nodes"][0]["label"] == "Router" and handoff["raster"]
    assert client.get(f"{BASE}/canvas?session=new-chat").json()["active"]["id"] == cid
    assert client.get(f"{BASE}/canvas?session=elsewhere").json()["active"] is None
    assert client.get(f"{BASE}/canvas?session=new-chat&present=true").json()["presentation"] is None


def test_canvas_runtime_js_suite_passes():
    res = subprocess.run(
        ["node", "--test", str(ROOT / "tests" / "js" / "canvas_runtime.test.mjs")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_named_save_outlives_undo_window_and_reopens_in_another_chat(tmp_path, store, monkeypatch):
    monkeypatch.setattr(cs, "MAX_REVS", 2)
    cid = store.open_canvas("Draft", session_id="first")["id"]
    store.commit(cid, [{"op": "upsert_node", "id": "db", "label": "Database"}], actor="live")
    store.save_snapshot(cid, "before", title="Request path", actor="user")
    for n in range(3):
        store.commit(cid, [{"op": "upsert_node", "id": "db", "label": str(n)}], actor="live")

    def tool(action, **args):
        return json.loads(ct.handle_tool(dict(action=action, **args), session_id="later", home=tmp_path))

    assert tool("list")["canvases"][0]["title"] == "Request path"
    assert tool("open", canvas_id=cid)["canvas"]["nodes"][0]["label"] == "2"
    shown = ct.canvas_context.presentation(store, "later")
    assert shown["id"] == cid and shown["presentation"]
    assert ct.canvas_context.presentation(store, "unrelated") == {}
    assert tool("restore", snapshot_name="before")["restored_rev"] == 2
    assert ct.canvas_context.presentation(store, "later")["presentation"] != shown["presentation"]
    assert tool("read")["canvas"]["nodes"][0]["label"] == "Database"
    assert tool("commit", ops=[{"op": "upsert_node", "id": "api", "label": "API"}])["node_count"] == 2


def test_canvas_context_is_scoped_native_and_revision_matched(tmp_path, store, monkeypatch):
    context = ct.canvas_context
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(context.turn_surface, "from_conduit", lambda sid: sid == "chat")
    cid = store.open_canvas("Diagram", session_id="chat")["id"]
    store.commit(cid, [{"op": "upsert_node", "id": "web", "label": "Browser"}], actor="live")
    context.select(store, "chat", cid)
    path = store.save_raster(cid, TINY_PNG, expected_rev=2)
    monkeypatch.setattr(context, "_retain_image", lambda image: "")
    ordinary = context.for_turn(tmp_path, "chat", [])
    monkeypatch.setattr(context, "_sees_images", lambda *_: True)
    assert context.for_request(request={"messages": [{"role": "user", "content": ordinary}]}, session_id="chat") is None
    context.select(store, "chat", cid, handoff=True)
    note = context.for_turn(tmp_path, "chat", [{"api_content": ordinary}])
    assert '"label":"Browser"' in note and f"MEDIA:{path}" in note
    assert not context.for_turn(tmp_path, "other", [])
    assert '"nodes"' not in context.for_turn(tmp_path, "chat", [{"api_content": note}])
    request = {"messages": [{"role": "user", "content": note}]}
    monkeypatch.setattr(context, "_sees_images", lambda *_: False)
    assert context.for_request(request=request, session_id="chat") is None
    monkeypatch.setattr(context, "_sees_images", lambda *_: True)
    for key, mode, kind in (("messages", "chat_completions", "image_url"),
                            ("messages", "anthropic_messages", "image"), ("input", "responses", "input_image")):
        req = {key: request["messages"]}
        changed = context.for_request(request=req, session_id="chat", api_mode=mode)["request"]
        image = changed[key][0]["content"][-1]
        assert image["type"] == kind and base64.b64encode(TINY_PNG).decode() in str(image)
        assert req[key][0]["content"] == note
    assert context.for_request(request=request, session_id="other") is None
    store.commit(cid, [], actor="hermes")
    assert context.for_request(request=request, session_id="chat") is None
    assert "MEDIA:" not in context.for_turn(tmp_path, "chat", [])
    assert "path" not in json.loads(ct.handle_tool({"action": "export"}, session_id="chat", home=tmp_path))


def test_outside_conduit_filters_direct_tools_and_refuses_deferred_call(monkeypatch):
    monkeypatch.setattr(ct.turn_surface, "from_conduit", lambda _: False)
    request = {"tools": [{"type": "function", "function": {"name": "conduit_canvas"}},
                         {"name": "conduit_canvas"}, {"name": "other"}]}
    assert ct.canvas_context.for_request(request=request)["request"]["tools"] == [{"name": "other"}]
    assert len(request["tools"]) == 3
    tools = {}
    ct.register(types.SimpleNamespace(register_tool=lambda **kw: tools.update(kw)))
    assert not json.loads(tools["handler"]({"action": "list"}, session_id="terminal"))["ok"]


@pytest.mark.parametrize("choice, stale", [
    ({"type": "function", "function": {"name": "conduit_canvas"}}, True),
    ({"type": "function", "name": "conduit_canvas"}, True),
    ({"type": "tool", "name": "conduit_canvas"}, True),
    ("conduit_canvas", True),
    ({"type": "function", "function": {"name": "other"}}, False),
    ({"type": "tool", "name": "other"}, False),
    ("auto", False), ("required", False), ("none", False),
])
def test_outside_conduit_only_clears_a_removed_canvas_choice(monkeypatch, choice, stale):
    monkeypatch.setattr(ct.turn_surface, "from_conduit", lambda _: False)
    request = {"tools": [{"name": "conduit_canvas"}, {"name": "other"}],
               "parallel_tool_calls": True, "tool_choice": choice}
    filtered = ct.canvas_context.for_request(request=request)["request"]
    assert filtered == {"tools": [{"name": "other"}], "parallel_tool_calls": True,
                        **({} if stale else {"tool_choice": choice})}
    assert request["tool_choice"] == choice and len(request["tools"]) == 2


def test_handoff_uses_hermes_replay_without_duplicating_the_png(tmp_path, store, monkeypatch):
    context = ct.canvas_context
    monkeypatch.setattr(context.turn_surface, "from_conduit", lambda _: True)
    cid = store.open_canvas("Diagram", session_id="chat")["id"]
    store.save_raster(cid, TINY_PNG)
    context.select(store, "chat", cid, handoff=True)
    # Viewing the graph again before asking a question keeps the handoff.
    context.select(store, "chat", cid)
    hint = "[Image attached at: /test/native-inputs/immutable.png]"
    captures = []

    def retain(url):
        captures.append(url)
        return url, hint

    monkeypatch.setitem(sys.modules, "agent.image_replay", types.SimpleNamespace(retain_tool_image=retain))
    note = context.for_turn(tmp_path, "chat", [])
    assert note.endswith(hint + "\n[screenshot]")
    assert "base64" not in note
    image = {"type": "image_url", "image_url": {"url": captures[0]}}
    parts = [{"type": "text", "text": note.removesuffix("\n[screenshot]")}, image]
    original = {"role": "user", "content": parts}
    assert context.for_request(request={"messages": [original]}, session_id="chat") is None
    history = [{"api_content": note}]
    assert "[screenshot]" not in context.for_turn(tmp_path, "chat", history)
    store.commit(cid, [{"op": "upsert_node", "id": "db", "label": "Database"}], actor="hermes")
    assert "[screenshot]" not in context.for_turn(tmp_path, "chat", history)
    assert len(captures) == 1


def test_atomic_replace_and_delete_respect_concurrent_ownership(store):
    cid = store.open_canvas("Composition")["id"]
    store.commit(cid, [
        {"op": "upsert_group", "id": "group"},
        {"op": "upsert_node", "id": "ink", "shape": "path", "points": [[0, 0], [7, 6]], "group": "group"},
        {"op": "upsert_node", "id": "web"},
    ], actor="user")
    store.commit(cid, [{"op": "connect", "from": "ink", "to": "web"}], actor="live")
    replace = [{"op": "remove", "id": "ink"}, {"op": "upsert_node", "id": "person", "icon": "user"},
               {"op": "connect", "id": "ink--web", "from": "person", "to": "web"}]
    with pytest.raises(cs.CanvasError, match="conflict"):
        store.commit(cid, replace[:2], actor="hermes", base_rev=2)
    with pytest.raises(cs.CanvasError, match="conflict"):
        store.commit(cid, [{"op": "connect", "from": "ink", "to": "web"}], actor="hermes", base_rev=2)
    store.commit(cid, [{"op": "patch_info", "id": "web", "info": {"note": "Chrome"}}], actor="live")
    result = store.commit(cid, replace, actor="hermes", base_rev=3)
    assert result["rebased_from"] == 3
    web, person = result["canvas"]["nodes"]
    assert web["created_by"] == "user" and web["updated_by"] == "live"
    assert person["created_by"] == "hermes" and person["shape"] == "icon"
    assert result["canvas"]["edges"][0]["from"] == "person"
    restored = store.undo(cid, actor="user")["canvas"]
    assert restored["nodes"][0]["created_by"] == "user"
    assert restored["recent_actors"]["ink"] == "user"
    with pytest.raises(cs.CanvasError, match="History changed"):
        store.commit(cid, replace, base_rev=5)
    cleaned = store.commit(cid, [{"op": "remove", "id": "group"}, {"op": "remove", "id": "ink--web"}])["canvas"]
    assert not cleaned["groups"] and not cleaned["edges"] and not cleaned["nodes"][0].get("group")
    with pytest.raises(cs.CanvasError, match="missing element"):
        store.commit(cid, [{"op": "remove", "id": "web"}, {"op": "remove", "id": "absent"}])
    assert len(store.get_canvas(cid)["nodes"]) == 2


def test_assets_are_scoped_and_not_sent_to_models(store, tmp_path):
    schema = ct.load_tool_schema()
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "file.png").write_bytes(TINY_PNG)
    def tool(action, **kwargs):
        return json.loads(ct.handle_tool({"action": action, **kwargs}, home=tmp_path))
    assert not tool("import_image", filename="../file.png")["ok"]
    assert not tool("import_image", filename="/tmp/file.png")["ok"]
    asset = tool("import_image", filename="file.png")
    image_id = asset["image_id"]
    assert tool("assets")["assets"][0]["image_id"] == image_id
    assert store.add_image(TINY_PNG, "copy")["image_id"] == image_id
    assert ct.load_tool_schema() == schema and image_id not in json.dumps(schema)
    cid = store.open_canvas("Images")["id"]
    assert tool("commit", canvas_id=cid, ops=[
        {"op": "upsert_node", "id": "image", "image_id": image_id},
        {"op": "upsert_node", "id": "user", "icon": "user"},
        {"op": "upsert_node", "id": "tri", "shape": "polygon", "points": [[0, 0], [9, 0], [4, 9]]},
    ])["ok"]
    assert "base64" not in json.dumps(tool("read", canvas_id=cid))
    svg = store.export_svg(cid)
    assert "<polygon" in svg and "<path" in svg and "data:image/png;base64," in svg
    assert store.image_url(image_id) in store.export_live_page_html(cid)
    for bad in ({"icon": "<svg>"}, {"shape": "polygon", "points": [[0, 1]]},
                {"image_id": "https://example.org"}, {"shape": "image"}, {"width": -20}):
        assert not tool("commit", canvas_id=cid, ops=[{"op": "upsert_node", "id": "bad", **bad}])["ok"]
    assert store.get_canvas(cid)["rev"] == 2


def test_viewport_follows_chat_not_graph_history(store, monkeypatch):
    ctx = ct.canvas_context
    cid = store.open_canvas("Tall", session_id="chat")["id"]
    ctx.select(store, "chat", cid)
    version = store.get_canvas(cid)
    args = dict(width=350, height=700, zoom=.5, x=-43, y=19, instance="one", placement="right")
    ctx.report_view(store, "chat", cid, args)
    view = ctx.viewport(store, "chat", cid)
    assert view["visible_xywh"] == [-43, 19, 700, 1400]
    assert view["suggest_layout"] == "TB"
    assert ctx.viewport(store, "other", cid) is None
    note = ctx.note(store.home, "chat", [])
    assert "Desktop viewport" in note
    ctx.report_view(store, "chat", cid, dict(args, width=910, height=310, placement="above", instance="two"))
    ctx.report_view(store, "chat", cid, dict(instance="one", closed=True))
    again = ctx.note(store.home, "chat", [{"api_content": note}])
    assert '"suggest_layout":"LR"' in again and '"nodes"' not in again
    read = json.loads(ct.handle_tool({"action": "read"}, session_id="chat", home=store.home))
    assert read["viewport"]["placement"] == "above"
    assert store.get_canvas(cid) == version
    with pytest.raises(cs.CanvasError):
        ctx.report_view(store, "chat", cid, dict(args, zoom=0))
    now = ctx.time.time()
    monkeypatch.setattr(ctx.time, "time", lambda: now + 130)
    assert ctx.viewport(store, "chat", cid) is None


def test_sketch_proposal_is_bounded_to_new_user_ink(store, monkeypatch):
    from conduit_push import canvas_ink
    cid = store.open_canvas("Sketch")["id"]
    store.commit(cid, [{"id": "web", "op": "upsert_node"}], actor="live")
    store.commit(cid, [{"id": "ink", "op": "upsert_node", "pin": {"x": -10, "y": 3},
                        "shape": "path", "points": [[0, 0], [70, 20]]}], actor="user")
    def recognize(png):
        assert png.startswith(b"\x89PNG")
        return {"id": "web", "op": "remove", "shape": "rect", "label": "API"}
    monkeypatch.setattr(canvas_ink, "_recognize", recognize)
    proposal = canvas_ink.propose(store, cid, ["ink"], 3)
    assert "id" not in proposal and "op" not in proposal and proposal["label"] == "API"
    assert "points" not in cs.model_view(store.get_canvas(cid))["nodes"][1]
    assert "points" in store.get_canvas(cid)["nodes"][1]
    with pytest.raises(cs.CanvasError):
        canvas_ink.propose(store, cid, ["web"], 3)
    monkeypatch.setattr(canvas_ink, "_recognize", lambda _: {})
    assert canvas_ink.propose(store, cid, ["ink"], 3) is None
    store.commit(cid, [{"op": "pin", "id": "ink", "pin": {"x": 9, "y": 8}}], actor="user")
    with pytest.raises(cs.CanvasError, match="conflict"):
        store.commit(cid, [{"op": "remove", "id": "ink"}, {**proposal, "id": "tidy", "op": "upsert_node"}],
                     base_rev=3, actor="hermes")
    assert store.get_canvas(cid)["nodes"][1]["pin"]["x"] == 9


def test_laser_is_private_and_ephemeral_and_styling_resets(store):
    ctx = ct.canvas_context
    cid = store.open_canvas("Target", session_id="chat")["id"]
    ctx.select(store, "chat", cid)
    store.commit(cid, [{"op": "upsert_node", "id": "a", "label": "Browser"},
                       {"op": "upsert_node", "id": "b", "label": "API"},
                       {"op": "connect", "id": "ab", "from": "a", "to": "b"}], actor="live")
    version = store.get_canvas(cid)
    args = dict(width=700, height=300, zoom=1, x=0, y=0, instance="win")
    for kind, key, labels in (("node", "a", {"label": "Browser"}), ("edge", "ab", {"from": "a", "to": "b"})):
        laser = {"kind": kind, "id": key}
        ctx.report_view(store, "chat", cid, dict(args, laser={**laser, "label": "wrong"}))
        assert ctx.viewport(store, "chat", cid)["laser"] == {**laser, **labels}
        assert "pointing" in ctx.note(store.home, "chat", [])
    ctx.report_view(store, "chat", cid, dict(args, laser=None))
    assert "laser" not in ctx.viewport(store, "chat", cid)
    assert store.get_canvas(cid) == version
    for color in ("#334455", None):
        store.commit(cid, [{"op": "style", "id": "a", "style": {"fill": "#ffccaa", "stroke": color}},
                           {"op": "style", "id": "ab", "style": {"stroke": color}}], actor="user")
        doc = store.get_canvas(cid)
        assert doc["nodes"][0]["style"]["fill"] == "#ffccaa"
        for item in [doc["nodes"][0], doc["edges"][0]]:
            assert item["style"].get("stroke") == color


def test_tidy_connected_sketch_and_suffix_across_saved_batches(store, monkeypatch):
    from conduit_push import canvas_ink
    cid = store.open_canvas("Team")["id"]
    store.commit(cid, [{"op": "upsert_node", "id": "a", "label": "User", "shape": "icon", "icon": "user"},
                       {"op": "upsert_node", "id": "b", "label": "Browser"}], actor="live")
    for key, x, y, width in (("suffix", 6, 5, 8), ("actor", 0, 100, 40), ("arrow", 41, 105, 64)):
        store.commit(cid, [{"op": "upsert_node", "shape": "path", "id": key, "pin": {"x": x, "y": y},
                            "points": [[0, 0], [width, 15]]}], actor="user")
    boxes = {"a": [0, 0, 60, 60], "b": [105, 100, 90, 50]}
    ids = ["suffix", "actor", "arrow"]
    answer = {"objects": [{"shape": "rect", "strokes": [1], "label": "User B", "arrow": [2], "to": "b"}],
              "suffixes": [{"target": "a", "text": "A", "strokes": [0]}]}
    monkeypatch.setattr(canvas_ink, "_recognize", lambda png, packet, scene: answer)
    plan = canvas_ink.propose(store, cid, ids, 5, boxes)
    assert plan["review"] and plan["summary"] == ["User A", "User B → Browser"]
    for bad in ([1], [-1], [3], [True], [2, 2]):
        answer["objects"][0]["arrow"] = bad
        assert canvas_ink.propose(store, cid, ids, 5, boxes) is None
    answer["objects"][0]["arrow"] = [2]
    answer["objects"][0]["to"] = "a"
    assert canvas_ink.propose(store, cid, ids, 5, boxes) is None
    store.commit(cid, plan["ops"], base_rev=5, actor="hermes")
    doc = store.get_canvas(cid)
    assert len(doc["nodes"]) == 3 and doc["nodes"][2]["icon"] == "user"
    assert doc["nodes"][0]["created_by"] == "live" and doc["nodes"][0]["updated_by"] == "hermes"
    assert doc["edges"][0]["to"] == "b"
    with pytest.raises(cs.CanvasError, match="Canvas changed"):
        canvas_ink.propose(store, cid, ids, 5, boxes)


def test_canvas_delegate_does_not_speak_empty_handoff_or_send_twice(monkeypatch):
    module = api.local_live_agent
    streams = []

    async def front(target, messages, tools):
        streams.append(messages)
        if len(streams) == 1:
            yield "text", "I am sending that "
            yield "text", "to Hermes."
        else:
            yield "tool_call", {"index": 0, "name": "conduit_canvas", "arguments": '{"action":"delegate","goal":"roles"}'}

    monkeypatch.setattr(module, "_local_live_front_stream", front)
    messages = [{"role":"user", "content":[{"type":"input_audio","input_audio":{"data":"test"}}]}]

    async def collect():
        return [v async for v in module._canvas_first_response(None, messages, [])]
    assert [v[0] for v in asyncio.run(collect())] == ["tool_call"]
    assert len(streams) == 2 and len(messages[0]["content"]) == 1
    assert [v[0] for v in asyncio.run(collect())] == ["tool_call"]
    assert len(streams) == 3

    async def no_action(*args):
        yield "text", "I am queuing a check on the tree."

    monkeypatch.setattr(module, "_local_live_front_stream", no_action)
    assert "Nothing was sent" in asyncio.run(collect())[0][1]

    async def checking(*args):
        yield "text", "I am checking the badges for Canadian prime ministers now."

    monkeypatch.setattr(module, "_local_live_front_stream", checking)
    assert "Nothing was sent" in asyncio.run(collect())[0][1]

    async def network(*args):
        yield "text", "I see the queue box between two services."

    monkeypatch.setattr(module, "_local_live_front_stream", network)
    assert "queue box" in asyncio.run(collect())[0][1]


def test_canvas_delegate_guards_selected_chat_through_admission(store, monkeypatch):
    ctx = ct.canvas_context
    cid = store.open_canvas("Shared", session_id="original")["id"]
    other = store.open_canvas("Other")["id"]
    ctx.select(store, "chat", cid)
    lock = cs._PATH_LOCKS[str(ctx._link(store, "chat").resolve())]
    reports, calls = [], []
    broker = types.SimpleNamespace(WAKE_SENT={"queued"}, BrokerError=type("BrokerError", (Exception,), {}))
    switch_on_open = False

    def send(sid, text, **kwargs):
        # Reopening the chat can take an RPC. Desktop may switch during it.
        assert not lock.locked()
        if switch_on_open:
            ctx.select(store, "chat", other)
        composed = kwargs["compose"]("runtime", True)
        assert lock.locked()  # Held until prompt.submit acknowledges admission.
        calls.append((sid, composed))
        kwargs["receipt"]["status"] = "queued"
        return "queued", sid

    broker.Broker = lambda home: types.SimpleNamespace(send=send)
    monkeypatch.setattr(api.core, "_calls_home", lambda: store.home)
    monkeypatch.setattr(api.core, "_plugin_package_module", {
        "canvas_store": cs, "canvas_tool": ct, "work_broker": broker}.__getitem__)
    monkeypatch.setattr(api.chats, "record_turn_surface", reports.append)
    body = {"session_id": "other", "goal": "add roles", "request_id": "c568ed41-b5fb-467e-a72d-7456f535b179"}

    def delegate():
        return api.canvas._run(lambda store, tool: api.canvas._delegate_canvas(store, tool, cid, body))

    with pytest.raises(api.core.TokenError) as error:
        delegate()
    assert error.value.status == 409 and not calls
    body["session_id"] = "chat"
    switch_on_open = True
    with pytest.raises(api.core.TokenError) as error:
        delegate()
    assert error.value.status == 409 and not reports and not calls and not lock.locked()

    # A saved diagram can still be resumed in a different conversation.
    ctx.select(store, "chat", cid)
    switch_on_open = False
    result = delegate()
    assert result["status"] == "queued" and len(calls) == 1 and calls[0][1][1] == "after"
    assert reports[0]["surface"] == "iphone" and reports[0]["input"] == "spoken"
    assert not lock.locked()


def test_canvas_read_retains_spoken_question_for_one_answer_only(monkeypatch):
    module = api.local_live_agent
    agent = module._LocalLiveAgent("Answer", [])
    rounds = []

    async def stream(target, messages, tools):
        rounds.append([part["type"] for part in messages[1]["content"] if isinstance(part, dict)])
        if len(rounds) == 1:
            yield "tool_call", {"index":0,"id":"c","name":"conduit_canvas","arguments":'{"action":"read"}'}
        else:
            yield "text","Three."

    async def read(*_):
        return '{"rev":2}'

    monkeypatch.setattr(module, "_local_live_front_stream", stream)
    monkeypatch.setattr(agent, "run_tool", read)

    async def reply():
        return [v async for v in agent.reply(None, "", None, wav_bytes=b"question")]
    assert asyncio.run(reply()) == ["Three."]
    assert len(rounds) == 2 and all(parts.count("input_audio") == 1 for parts in rounds)
    assert isinstance(agent.history[0]["content"], str)


def test_confirmed_canvas_handoff_releases_microphone_without_second_inference(monkeypatch):
    module = api.local_live_agent
    agent = module._LocalLiveAgent("Answer", [])
    count = []

    async def stream(*args):
        count.append(1)
        yield "tool_call", {"index":0,"id":"c","name":"conduit_canvas","arguments":'{"action":"delegate","goal":"add roles"}'}

    async def queued(*_):
        return '{"status":"queued for Hermes, not yet saved"}'

    monkeypatch.setattr(module, "_local_live_front_stream", stream)
    monkeypatch.setattr(agent, "run_tool", queued)

    async def reply():
        return [v async for v in agent.reply(None, "Add roles", None)]
    assert asyncio.run(reply()) == ["Queued."]
    assert len(count) == 1

def test_canvas_sources_and_anchors_preserve_details_and_reveal(store):
    cid = store.open_canvas("Links", session_id="original")["id"]
    ct.canvas_context.select(store, "current", cid, present=True)
    token = ct.canvas_context.presentation(store, "current")["presentation"]
    url = "https://en.wikipedia.org/wiki/Justin_Trudeau"
    store.commit(cid, [{"op": "upsert_node", "id": "box", "info": {"note": "keep", "link": url}}])
    assert store.get_canvas(cid)["nodes"][0]["info"]["link"] == url
    for link in ("#131", ""):
        doc = store.commit(cid, [{"op": "patch_info", "id": "box", "info": {"link": link}}])["canvas"]
        assert doc["nodes"][0]["info"] == {"note": "keep", "link": link}
    for invalid in ["#0", "#-5", "#9007199254740992", "file:///x", "javascript:void(0)", "https://a:b@test.invalid", "https://a b", None]:
        with pytest.raises(cs.CanvasError, match="HTTPS"):
            store.commit(cid, [{"op": "patch_info", "id": "box", "info": {"link": invalid}}])
    ct.canvas_context.select(store, "current", cid, handoff=True, require_selected=True)
    assert ct.canvas_context.presentation(store, "current")["presentation"] == token
    other = store.open_canvas("Second")["id"]
    ct.canvas_context.select(store, "current", other, present=True)
    with pytest.raises(cs.CanvasError, match="selection changed"):
        ct.canvas_context.select(store, "current", cid, handoff=True, require_selected=True)
    assert ct.canvas_context.selected(store, "current")["id"] == other


def test_delete_after_view_and_recreate_does_not_reuse_pixels(store):
    cid = store.open_canvas("Views")["id"]
    view = dict(instance="w", x=0, y=0, width=100, height=100, zoom=1)
    ct.canvas_context.report_view(store, "chat", cid, view)
    ct.canvas_context.report_view(store, "chat", cid, dict(view, closed=True))
    old = store.save_raster(cid, TINY_PNG)
    store.delete_canvas(cid)
    store.open_canvas("Replacement", canvas_id=cid)
    assert old.is_file() and not store.raster_at(cid, 1)


def test_normalized_ownership_and_consecutive_undo(store):
    cid = store.open_canvas("Ownership")["id"]
    def change(key, label, rev):
        return store.commit(cid, [{"op": "upsert_node", "id": key, "label": label}], base_rev=rev)["canvas"]
    change("box", "A", 1)
    assert change(" box ", "B", 2)["nodes"][0]["updated_rev"] == 3
    with pytest.raises(cs.CanvasError, match="conflict"):
        change("box", "stale", 2)
    change("box", "C", 3)
    assert [store.undo(cid)["canvas"]["nodes"][0]["label"] for _ in range(2)] == ["B", "A"]
    assert not store.undo(cid)["canvas"]["can_undo"]
    assert store.redo(cid)["canvas"]["nodes"][0]["label"] == "A"
    assert store.redo(cid)["canvas"]["nodes"][0]["label"] == "B"


def test_auto_enrich_only_while_still_selected_and_enabled(store, monkeypatch):
    callbacks, sent = [], []
    monkeypatch.setattr(ct.threading, "Timer", lambda _, callback: types.SimpleNamespace(
        start=lambda: callbacks.append(callback), cancel=lambda: None))
    cid = store.open_canvas("Focus", auto_enrich=True)["id"]
    ct.canvas_context.select(store, "s", cid)
    def schedule():
        ct._schedule_auto_enrich(store.home, "s", cid, "update", sent.append)
    schedule()
    callbacks.pop()()
    assert len(sent) == 1
    schedule()
    ct.canvas_context.select(store, "s", store.open_canvas("Other")["id"])
    callbacks.pop()()
    ct.canvas_context.select(store, "s", cid)
    schedule()
    store.commit(cid, [{"op": "upsert_node", "id": "x"}], auto_enrich=False)
    callbacks.pop()()
    assert len(sent) == 1


def test_canvas_retry_keeps_the_original_video_grant(monkeypatch):
    module = api.local_live_agent
    grant = (object(), 42)
    grants = []

    async def stream(target, messages, tools, **options):
        grants.append(options.get("video_grant"))
        yield "text", "I am sending that to Hermes."

    monkeypatch.setattr(module, "_local_live_front_stream", stream)

    async def run():
        questions = [{"role": "user", "content": "Verify this diagram"}]
        return [item async for item in module._canvas_first_response(None, questions, [], video_grant=grant)]

    asyncio.run(run())
    assert grants == [grant, grant]


def test_large_diagram_zoom_and_live_page_controls(store):
    cid = store.open_canvas("Wide", session_id="wide")["id"]
    assert cs._sanitize_camera({"mode": "zoom", "zoom": 0.055})["zoom"] == 0.055
    assert cs._sanitize_camera({"mode": "zoom", "zoom": 0})["zoom"] == 0.01
    page = store.export_live_page_html(cid)
    assert "mode:'step',factor:1.2" in page
    assert "mode:'step',factor:1/1.2" in page


def test_canvas_events_resume_at_incomplete_utf8_line(store):
    assert cs.events_offset(store.home) == 0
    path = cs._events_log_path(store.home)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = '{"label":"café"}\n'.encode()
    path.write_bytes(line + line[:-4])
    assert cs.read_events_since(store.home, 0) == ([{"label": "café"}], len(line))
    with path.open("ab") as writer:
        writer.write(line[-4:])
    assert cs.read_events_since(store.home, len(line)) == ([{"label": "café"}], 2 * len(line))


def test_canvas_binding_requires_an_agent_and_an_explicit_chat():
    async def run():
        for speaks in (True, False):
            call = api.local_live._LocalLiveCall(None, "", speaks=speaks)
            try:
                async def bind(sid):
                    assert await call.intercept(json.dumps({"type": "conduit.canvas.bind", "session_id": sid}))

                await bind("before-agent")
                call.agent = api.local_live_agent._LocalLiveAgent("", [])
                for invalid in (None, [], 42, " ", "x" * 513):
                    await bind(invalid)
                if speaks:
                    await bind("speak-only")
                # Unbound clients can still supply their own explicit notes.
                await call.intercept(json.dumps({"type": "conduit.agent.note", "text": "Client revision"}))
                assert call.agent.history[-1]["content"] == "Client revision"
                assert call._canvas_task is None
            finally:
                call.close()

    asyncio.run(run())


def test_canvas_steering_stays_with_the_editing_chat_across_loaded_copies(store, monkeypatch):
    cid = store.open_canvas("Shared", session_id="original")["id"]
    store.save_snapshot(cid, "start")
    monkeypatch.setattr(api.core, "_calls_home", lambda: store.home)
    # Read through the dashboard package, write through the gateway's copy.
    assert api.core._plugin_package_module("canvas_store") is not cs

    async def run():
        call = api.local_live._LocalLiveCall(None, "")
        call.agent = api.local_live_agent._LocalLiveAgent("", [])
        notes = []
        arrived = asyncio.Event()

        def note(text):
            notes.append(text)
            if "rev=7 " in text:
                arrived.set()

        call.agent.note = note
        try:
            await call.intercept(json.dumps({"type": "conduit.canvas.bind", "session_id": "later"}))
            # No event loop yield between the bind and these edits.
            store.commit(cid, [], actor="hermes", summary="No known sender")
            store.commit(cid, [], actor="hermes", session_id="original", summary="Other chat")
            for action in ("commit", "undo", "redo", "restore"):
                args = {"action": action, "canvas_id": cid, "snapshot_name": "start",
                        "ops": [{"op": "upsert_node", "id": "box"}]}
                assert json.loads(ct.handle_tool(args, session_id="later", home=store.home))["ok"]
            await asyncio.wait_for(arrived.wait(), timeout=3)
            assert [note.split()[2] for note in notes] == ["rev=4", "rev=5", "rev=6", "rev=7"]
            assert store.get_canvas(cid)["session_id"] == "original"
        finally:
            call.close()
        await asyncio.sleep(0)
        assert call._canvas_task.cancelled()

    asyncio.run(run())
