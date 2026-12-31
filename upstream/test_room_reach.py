"""Reaching a group chat member's saved machine, with Hermes' own modules and a machine whose /api/ws upgrade
stalls (room_reach, hermes-conduit#5675): one stall is tried again, and a machine that never opens it is
refused with the step and the time, on a seat and on a disband.

Run in a child with a Hermes home of its own, since the guards go on Hermes' modules.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import ROOT

LINK = "tui_gateway.hosted_room_machine_link"

CHILD = r"""
import importlib.util, json, sys, threading, types
from pathlib import Path
from websockets.sync.server import serve

root = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("conduit_push_room_reach", root / "room_reach.py")
room_reach = importlib.util.module_from_spec(spec)
spec.loader.exec_module(room_reach)
room_reach.FIRST_TRY_SECONDS = 0.5

from gateway import hosted_rooms, session_group_controls as controls
from hermes_cli import gateway_connections as store, gateway_connections_reach as reach
from tui_gateway import hosted_room_machine_link as link, hosted_room_saved_routes as routes
from tui_gateway.hosted_room_peer_http import PeerRunsHTTPClient

assert room_reach.install()
left_alone = [t[2] for t in room_reach._targets() if t[2] not in {i[1] for i in room_reach._installed}]

upgrades, stalls, released = [], [0], threading.Event()

def gate(conn, request):
    upgrades.append(request.path)
    if len(upgrades) <= stalls[0]:
        released.wait(30)

def answer(ws):
    for message in ws:
        ws.send(json.dumps({"id": json.loads(message)["id"], "result": {"grant": "g"}}))

server = serve(answer, "127.0.0.1", 0, process_request=gate)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.socket.getsockname()[1]}"
store.find_connection = lambda connection_id: {"id": connection_id, "kind": "remote", "authMode": "oauth"}
reach.resolve_target = lambda *a, **k: (base, {"Authorization": "Bearer x"})
reach.mint_ws_ticket = lambda *a, **k: "ticket"

def call():
    return link.rpc("m", "groups.peer.invite", {}, timeout=1.0)

stalls[0] = 1
once = call()
tries = len(upgrades)

def refused(run):
    try:
        run()
    except Exception as exc:
        return [type(exc).__name__, getattr(exc, "reason", None), getattr(exc, "field", None),
                getattr(exc, "detail", None)]

link._rpc.__kwdefaults__["timeout"] = 1.0
hosted_rooms.room_state = lambda *a, **k: {"members": [
    {"member_id": "far", "target": {"kind": "peer", "profile": "default", "installation_id": "i"}}]}
service = types.SimpleNamespace(peer_route_lock=threading.RLock(), route_authority=lambda room_id: ("home", 1),
                                store=None, placement=None)
upgrades.clear()
stalls[0] = 9
seated = refused(lambda: routes.SavedRoutes(service).seat(room_id="r", member_id="far", connection_id="m"))

# The member's address is gone by the time the group chat is deleted.
link.forget("m")
reach.resolve_target = lambda *a, **k: ("http://127.0.0.1:9", {"Authorization": "Bearer x"})

class Service:
    def revoke_room_routes(self, room_id):
        PeerRunsHTTPClient(base_url=routes.saved_machine_url("m", "default"), api_key="", receipt_store=None,
                           receipt_placement=None).revoke_grant(grant="g")

disbanded = refused(lambda: controls._revoke_routes_first(Service(), "r"))
print(json.dumps({"left_alone": left_alone, "once": once, "tries": tries, "seated": seated,
                  "disbanded": disbanded}))
released.set()
"""


def test_a_stalled_machine_is_tried_again_and_a_dead_one_named(tmp_path: Path) -> None:
    if importlib.util.find_spec(LINK) is None:
        pytest.skip("this Hermes seats no member from a saved machine (before v1.1.2)")
    out = subprocess.run([sys.executable, "-c", CHILD, str(ROOT)], env=dict(os.environ, HERMES_HOME=str(tmp_path)),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-3000:]
    said = json.loads(out.stdout.strip().splitlines()[-1])
    assert said["left_alone"] == []
    assert (said["once"], said["tries"]) == ({"grant": "g"}, 2)
    kind, reason, field, detail = said["seated"]
    assert (kind, field) == ("AuthorityRefusal", "socket")
    assert reason == detail and reason.startswith("The live connection (/api/ws) didn't open in ")
    assert reason.endswith(" (2 tries). The saved address and sign-in work.")
    kind, reason, field, detail = said["disbanded"]
    assert (kind, reason, field) == ("AuthorityRefusal", "peer_unreachable", "request")
    assert detail.startswith("The saved address didn't answer")
