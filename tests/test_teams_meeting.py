"""Exercise the owner dashboard API; substitute ONLY the outbound HTTPS boundary."""
import importlib.util
import json
import os
import sqlite3
import threading
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("teams_dashboard_test", ROOT / "dashboard/plugin_api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)
BASE = "/api/plugins/conduit_push"
PATH = BASE + "/meeting-participant"
HEAD = {"x-conduit-meeting-intent": "owner"}
APP = "11111111-1111-4111-8111-111111111111"
TENANT = "22222222-2222-4222-8222-222222222222"
CID = "33333333-3333-4333-8333-333333333333"
ROOM = "12345678901"
MOD = api.core._plugin_package_module("teams_meeting")


class Boundary:
    def __init__(self):
        self.history, self.actions = [], []
        self.token_status = 200
        self.block = self.release = None

    def __call__(self, host, method, path, body, headers):
        self.history.append((host, method, path, body, headers))
        if host == "login.microsoftonline.com":
            assert path == "/"+TENANT+"/oauth2/v2.0/token" and method == "POST"
            assert parse_qs(body)["grant_type"] == ["client_credentials"]
            return self.token_status, {"access_token": "FIXTURE-ONLY"}
        assert host == "graph.microsoft.com" and headers["Authorization"] == "Bearer FIXTURE-ONLY"
        assert self.actions, "unexpected provider action"
        expected_method, obj = self.actions.pop(0)
        assert expected_method == method
        if self.block is not None and method == "GET":
            self.block.set()
            assert self.release.wait(10)
        if isinstance(obj, Exception):
            raise obj
        return obj


def setup_app(root, monkeypatch):
    for k, v in (("MEETING_ENABLED", "1"), ("TENANT_ID", TENANT), ("CLIENT_ID", APP),
                 ("CLIENT_SECRET", "secret-fixture-not-real"), ("CALLBACK_URL", "https://bot.example.invalid/calls")):
        monkeypatch.setenv("CONDUIT_TEAMS_"+k, v)
    monkeypatch.setattr(api.link_status, "_host_root", lambda: root)
    monkeypatch.setattr(api.core, "_calls_home", lambda: root)
    # Replace only rate bucket to isolate tests from each other.
    monkeypatch.setattr(api.meeting_participant, "_limiter", api.core._MintLimiter(100, 1))
    boundary = Boundary()
    monkeypatch.setattr(MOD, "exchange", boundary)
    app = FastAPI()
    @app.middleware("http")
    async def fixture_principal(request: Request, call_next):
        if request.headers.get("fixture-principal") == "ticket":
            request.state.native_http_principal = {"profile_id": str(root)}
        return await call_next(request)
    app.include_router(api.router, prefix=BASE)
    return TestClient(app), boundary


@pytest.fixture
def flow(tmp_path, monkeypatch):
    return setup_app(tmp_path, monkeypatch)


def command(client, action, expected, **kw):
    return client.post(PATH+"/"+action, json={"expected": expected, **kw}, headers=HEAD)


def body():
    return {"provider": "teams", "meeting_id": ROOM, "passcode": "roomPASS",
            "mode": "presence_only", "consent": True}


def join(c, b, reply=None):
    b.actions.append(("POST", reply or (201, {"id": CID, "state": "establishing"})))
    return command(c, "join", c.get(PATH).json()["expected"], **body())


def test_full_owner_flow(flow, tmp_path):
    c,b = flow
    state = c.get(PATH).json()
    assert state["state"] == "idle" and state["can_join"] and not b.history
    r = join(c,b); assert r.status_code == 200, r.text
    state = r.json()
    assert state["state"] == "requested" and not state["can_join"]
    host, verb, path, wire, headers = b.history[-1]
    assert verb == "POST" and path == "/v1.0/communications/calls"
    wire = json.loads(wire)
    assert wire == {"@odata.type":"#microsoft.graph.call","callbackUri":"https://bot.example.invalid/calls",
                    "requestedModalities":["audio"],"mediaConfig":{"@odata.type":"#microsoft.graph.serviceHostedMediaConfig"},
                    "meetingInfo":{"@odata.type":"#microsoft.graph.joinMeetingIdMeetingInfo","joinMeetingId":ROOM,"passcode":"roomPASS"},
                    "tenantId":TENANT}
    assert c.get(PATH).json() == state and len(b.history)==2
    b.actions.append(("GET",(200,{"id":CID,"state":"established","tenantId":TENANT,"meetingInfo":{"joinMeetingId":ROOM}})))
    state = command(c,"refresh",state["expected"]).json()
    assert state["state"] == "active" and b.history[-1][2].endswith("/"+CID)
    b.actions.append(("DELETE",(204,{})))
    state = command(c,"leave",state["expected"]).json()
    assert state["state"] == "left" and state["can_join"] and not state["can_manage"]
    assert c.get(PATH).json() == state and c.get(PATH).headers["cache-control"]=="no-store"
    assert b.history[-1][1:3] == ("DELETE", "/v1.0/communications/calls/"+CID)
    receipt = (tmp_path/"conduit-teams-participant.sqlite").read_bytes()
    assert all(s not in receipt for s in (b"roomPASS",b"secret-fixture",b"FIXTURE-ONLY"))
    assert os.stat(tmp_path/"conduit-teams-participant.sqlite").st_mode & 0o077 == 0


@pytest.mark.parametrize("override",[{"consent": False},{"consent":1},{"mode":"record_audio"},{"provider":"zoom"},
    {"meeting_id":"https://teams.microsoft.com/l/meetup-join/maybe"},{"meeting_id":"１２３４５６７８"},
    {"meeting_id":" "},{"passcode":"line\n"},{"passcode":{}},{"recording":True}])
def test_no_provider_call_without_explicit_exact_scope(flow, override):
    c,b=flow
    resp=command(c,"join",c.get(PATH).json()["expected"],**(body()|override))
    assert resp.status_code==400 and not b.history and c.get(PATH).json()["can_join"]


def test_cannot_act_without_owner_or_from_another_profile(flow, tmp_path, monkeypatch):
    c,b=flow
    exp=c.get(PATH).json()["expected"]
    for method,path in [("get",PATH),("post",PATH+"/join")]:
        result=getattr(c,method)(path,headers=HEAD|{"fixture-principal":"ticket"})
        assert result.status_code==403
    assert c.post(PATH+"/join",json={"expected":exp,**body()}).status_code==400
    assert c.post(PATH+"/join?profile=other",json={"expected":exp,**body()},headers=HEAD).status_code==400
    monkeypatch.setattr(api.core,"_calls_home",lambda:tmp_path/"profiles"/"other")
    assert c.get(PATH).status_code==403 and not b.history


def test_wrong_host_or_config_preview_after_switch(flow, monkeypatch, tmp_path):
    c,b=flow
    exp=c.get(PATH).json()["expected"]
    monkeypatch.setenv("CONDUIT_TEAMS_CLIENT_ID", CID)
    assert command(c,"join",exp,**body()).status_code==409 and not b.history
    monkeypatch.setenv("CONDUIT_TEAMS_CLIENT_ID", APP)
    other=tmp_path/"other";other.mkdir()
    monkeypatch.setattr(api.core,"_calls_home",lambda:other)
    monkeypatch.setattr(api.link_status,"_host_root",lambda:other)
    assert command(c,"join",exp,**body()).status_code==409 and not b.history


@pytest.mark.parametrize("result",[(403,{}),(500,{}),(201,{"state":"established"}),(302,{}),
    TimeoutError(),(201,{"id":CID,"state":"established","meetingInfo":{"joinMeetingId":"9999999"}})])
def test_failures_are_not_joined_or_retried(flow,result):
    c,b=flow
    old=c.get(PATH).json()["expected"]; state=join(c,b,result).json()
    assert state["state"] == ("rejected" if isinstance(result,tuple) and result[0]==403 else "unknown")
    assert not state["can_manage"]
    assert command(c,"join",old,**body()).status_code==409
    if state["state"]=="unknown":
        assert command(c,"join",state["expected"],**body()).status_code==409
    assert len(b.history)==2


def test_malformed_or_disabled_config_has_no_side_effects(flow,monkeypatch):
    c,b=flow
    exp=c.get(PATH).json()["expected"]
    monkeypatch.setenv("CONDUIT_TEAMS_CALLBACK_URL","http://wrong.invalid")
    assert c.get(PATH).status_code==503 and not b.history
    monkeypatch.delenv("CONDUIT_TEAMS_MEETING_ENABLED")
    assert c.get(PATH).json()=={"enabled":False}
    assert command(c,"join",exp,**body()).status_code==409 and not b.history


def test_provider_auth_failure_is_safe_to_retry(flow):
    c,b=flow
    exp=c.get(PATH).json()["expected"];b.token_status=403
    assert command(c,"join",exp,**body()).status_code==503 and c.get(PATH).json()["state"]=="idle"
    assert len(b.history)==1


def test_leave_timeout_remains_unknown_then_reconcile(flow):
    c,b=flow
    state=join(c,b).json()
    b.actions.append(("DELETE",TimeoutError()))
    state=command(c,"leave",state["expected"]).json()
    assert state["state"]=="unknown" and not state["can_join"]
    b.actions.append(("GET",(200,{"id":CID,"state":"terminated"})))
    assert command(c,"refresh",state["expected"]).json()["state"]=="ended"


def test_stale_refresh_cannot_undo_confirmed_leave(flow):
    c,b=flow
    state=join(c,b).json(); b.block=threading.Event();b.release=threading.Event()
    b.actions.extend([("GET",(200,{"id":CID,"state":"established"})),("DELETE",(204,{}))])
    results=[]
    t=threading.Thread(target=lambda:results.append(command(c,"refresh",state["expected"]).status_code));t.start()
    assert b.block.wait(10)
    try:
        assert command(c,"leave",state["expected"]).json()["state"]=="left"
    finally:
        b.release.set();t.join(10)
    assert results==[409] and c.get(PATH).json()["state"]=="left"


def test_old_receipt_cannot_leave_next_call(flow):
    c,b=flow
    first=join(c,b).json()
    b.actions.append(("DELETE",(204,{})))
    assert command(c,"leave",first["expected"]).json()["state"]=="left"
    second=join(c,b).json()
    assert command(c,"leave",first["expected"]).status_code==409
    assert c.get(PATH).json()==second


def test_wrong_provider_record_not_a_successful_refresh(flow):
    c,b=flow;state=join(c,b).json()
    b.actions.append(("GET",(200,{"id":CID,"state":"established","tenantId":APP})))
    bad=command(c,"refresh",state["expected"]).json()
    assert bad["state"]=="unknown" and not bad["can_manage"] and not bad["can_join"]


def test_owner_default_profile_query_supported_and_other_read_refused(flow):
    c,b = flow
    r = c.get(PATH+"?profile=default")
    assert r.status_code==200
    b.actions.append(("POST",(201,{"id":CID,"state":"establishing"})))
    j=c.post(PATH+"/join?profile=default",json={"expected":r.json()["expected"],**body()},headers=HEAD)
    assert j.status_code==200 and j.json()["state"]=="requested"
    assert c.get(PATH+"?profile=other").status_code==403
    assert c.get(PATH+"?profile=default&profile=other").status_code==403


def test_two_windows_only_one_invitation(flow):
    c,b=flow
    expected=c.get(PATH).json()["expected"]
    b.actions.append(("POST",(201,{"id":CID,"state":"establishing"})))
    barrier=threading.Barrier(3)
    results=[]
    def send():
        barrier.wait(10)
        results.append(command(c,"join",expected,**body()).status_code)
    threads=[threading.Thread(target=send) for _ in range(2)]
    for t in threads: t.start()
    barrier.wait(10)
    for t in threads: t.join(10)
    assert sorted(results)==[200,409]
    assert [entry[1] for entry in b.history if entry[0]=="graph.microsoft.com"]==["POST"]


def test_failed_leave_does_not_discard_handle_or_claim_left(flow):
    c,b=flow
    s=join(c,b).json()
    b.actions.append(("DELETE",(403,{})))
    s=command(c,"leave",s["expected"]).json()
    assert s["state"]=="unknown" and s["can_manage"] and not s["can_join"]


def test_receipt_ends_without_exposing_room_identifiers(flow):
    c,b=flow
    s=join(c,b).json()
    b.actions.append(("DELETE",(204,{})))
    s=command(c,"leave",s["expected"]).json()
    assert s["state"]=="left" and s["target"]==""
    assert ROOM not in c.get(PATH).text and CID not in c.get(PATH).text


def test_registered_identity_changed_does_not_reuse_active_call(flow,monkeypatch):
    c,b=flow;s=join(c,b).json()
    monkeypatch.setenv("CONDUIT_TEAMS_CLIENT_ID","44444444-4444-4444-8444-444444444444")
    now=c.get(PATH).json()
    assert now["state"]=="config_changed" and now["target"]=="" and not now["can_join"] and not now["can_manage"]
    assert command(c,"leave",s["expected"]).status_code==409
    assert command(c,"leave",now["expected"]).status_code==409 and len(b.history)==2


@pytest.mark.parametrize("reply",[(200,{"id":APP,"state":"established"}),
    (200,{"state":"established"}),(404,{}),(200,{"id":CID,"state":"established","meetingInfo":"bad"})])
def test_uncertain_or_different_call_is_not_manageable(flow, reply):
    c,b=flow
    s=join(c,b).json();b.actions.append(("GET",reply))
    s=command(c,"refresh",s["expected"]).json()
    assert s["state"]=="unknown" and s["can_reconcile"] and not s["can_manage"]
    assert command(c,"leave",s["expected"]).status_code==409
    assert len(b.history)==4


def test_same_read_without_state_is_not_confirmed(flow):
    c,b=flow;s=join(c,b).json();b.actions.append(("GET",(200,{"id":CID})))
    s=command(c,"refresh",s["expected"]).json()
    assert s["state"]=="unknown" and s["can_manage"] and not s["can_reconcile"]


def test_operator_attested_absence_is_local_only_exact_room_and_not_replaying(flow):
    c,b=flow;s=join(c,b,TimeoutError()).json(); n=len(b.history)
    assert s["can_reconcile"] and not s["can_join"]
    for extra in [{"meeting_id":ROOM,"verified_absent":False},{"meeting_id":"987654321","verified_absent":True}]:
        assert command(c,"reconcile",s["expected"],**extra).status_code==400
    args={"meeting_id":ROOM,"verified_absent":True}
    assert c.post(PATH+"/reconcile",json={"expected":s["expected"],**args},headers=HEAD|{"fixture-principal":"ticket"}).status_code==403
    accepted=command(c,"reconcile",s["expected"],**args)
    assert accepted.json()["state"]=="absence_attested" and accepted.json()["can_join"] and accepted.json()["target"]==""
    assert command(c,"reconcile",s["expected"],**args).status_code==409 and len(b.history)==n
