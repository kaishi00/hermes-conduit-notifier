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
        session_id = "s-live"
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

    r_svg = client.get(f"{BASE}/canvas/{cid}/svg")
    assert r_svg.status_code == 200
    assert "<svg " in r_svg.text and "Router" in r_svg.text

    b64 = base64.b64encode(TINY_PNG).decode("ascii")
    r_png = client.post(f"{BASE}/canvas/{cid}/raster", json={"png": f"data:image/png;base64,{b64}"})
    assert r_png.status_code == 200
    assert r_png.json()["bytes"] == len(TINY_PNG)


def test_canvas_runtime_js_suite_passes():
    res = subprocess.run(
        ["node", "--test", str(ROOT / "tests" / "js" / "canvas_runtime.test.mjs")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
