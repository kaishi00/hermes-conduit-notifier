"""No real Microsoft traffic; substitute only HTTPS and simulate the native ticket."""
import importlib.util
import json
from pathlib import Path
from urllib.parse import parse_qs
import hashlib

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

P=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("transcript_dashboard_test",P/"dashboard/plugin_api.py")
api=importlib.util.module_from_spec(spec);spec.loader.exec_module(api)
mod=api.core._plugin_package_module("teams_transcript")
ROOT="/api/plugins/conduit_push/teams-transcript"
HEAD={"x-conduit-transcript-intent":"export"}
U="11111111-1111-4111-8111-111111111111"
T="22222222-2222-4222-8222-222222222222"
A="33333333-3333-4333-8333-333333333333"
M="opaque+meeting/Id="
S="opaqueTranscript=="
PATH=f"/v1.0/users/{U}/onlineMeetings/opaque%2Bmeeting%2FId%3D/transcripts/opaqueTranscript%3D%3D"
VTT=b"WEBVTT\r\n\r\n00:00.000 --> 00:01.000\r\n<v Casey>Agreed &amp; confirmed.\r\n"
ALLOWED=[{"alias":"demo","organizer":U,"meeting":M,"transcript":S}]
def result(obj):return 200,"application/json",json.dumps(obj).encode()

class Boundary:
    def __init__(self):
        self.calls=[]
        self.responses=[result({"access_token":"fixture-token"}),result({"id":S,"meetingId":M,"meetingOrganizer":{"user":{"id":U}}}),(200,"text/vtt",VTT)]
    def __call__(self,host,method,path,body,headers):
        self.calls.append((host,method,path,body,headers))
        assert self.responses
        a=self.responses.pop(0)
        if isinstance(a,Exception):raise a
        return a

@pytest.fixture
def flow(tmp_path,monkeypatch):
    for key,value in (("ENABLED","1"),("TENANT_ID",T),("CLIENT_ID",A),("CLIENT_SECRET","fixture-secret"),("ALLOWED",json.dumps(ALLOWED))):
        monkeypatch.setenv("CONDUIT_TEAMS_TRANSCRIPT_"+key,value)
    monkeypatch.setattr(api.link_status,"_host_root",lambda:tmp_path)
    monkeypatch.setattr(api.core,"_calls_home",lambda:tmp_path)
    monkeypatch.setattr(api.teams_transcript,"_limiter",api.core._MintLimiter(100,1))
    b=Boundary();monkeypatch.setattr(mod,"exchange",b)
    app=FastAPI()
    @app.middleware("http")
    async def principal(req:Request,call_next):
        if req.headers.get("fixture-ticket"):req.state.native_http_principal={"profile_id":"default"}
        return await call_next(req)
    app.include_router(api.router,prefix="/api/plugins/conduit_push")
    return TestClient(app),b

def approved(c):
    r=c.get(ROOT)
    assert r.status_code==200,r.text
    return {**r.json()["choices"][0],"consent":True}

def post(c,body):
    return c.post(ROOT+"/export",json=body,headers=HEAD)


def test_confirmed_exact_resource_only_preserves_bytes_and_no_cache(flow,tmp_path):
    c,b=flow; body=approved(c)
    assert not b.calls and "fixture" not in str(body) and S not in str(body)
    r=post(c,body);assert r.status_code==200,r.text
    d=r.json()
    assert d["webvtt"].encode()==VTT and d["sha256"]==hashlib.sha256(VTT).hexdigest()
    assert d["filename"]=="teams-demo-"+d["sha256"][:12]+".vtt" and d["bytes"]==len(VTT)
    assert r.headers["cache-control"]=="no-store" and not list(tmp_path.iterdir())
    assert [(e[0],e[1],e[2]) for e in b.calls]==[
        ("login.microsoftonline.com","POST","/"+T+"/oauth2/v2.0/token"),("graph.microsoft.com","GET",PATH),
        ("graph.microsoft.com","GET",PATH+"/content")]
    assert parse_qs(b.calls[0][3])["scope"]==["https://graph.microsoft.com/.default"]
    assert b.calls[2][4]=={"Authorization":"Bearer fixture-token","Accept":"text/vtt"}


@pytest.mark.parametrize("extra",[{"consent":False},{"consent":1},{"alias":"other"},{"review":"fake"},{"provider":"zoom"},{"transcript":S},{"url":"https://wrong.invalid"}])
def test_no_network_without_matching_review(flow,extra):
    c,b=flow;r=post(c,approved(c)|extra)
    assert r.status_code in (400,403,409) and not b.calls

def test_ticket_named_profile_and_missing_intent_are_refused(flow,tmp_path,monkeypatch):
    c,b=flow;payload=approved(c)
    assert c.get(ROOT,headers={"fixture-ticket":"1"}).status_code==403
    assert c.post(ROOT+"/export",headers=HEAD|{"fixture-ticket":"1"},json=payload).status_code==403
    assert c.get(ROOT+"?profile=other").status_code==403
    assert c.post(ROOT+"/export",json=payload).status_code==400
    monkeypatch.setattr(api.core,"_calls_home",lambda:tmp_path/"profiles"/"wrong")
    assert post(c,payload).status_code==403 and not b.calls

def test_config_rotation_and_host_switch_invalidate_review(flow,tmp_path,monkeypatch):
    c,b=flow;p=approved(c)
    monkeypatch.setenv("CONDUIT_TEAMS_TRANSCRIPT_ALLOWED",json.dumps([ALLOWED[0]|{"transcript":"new"}]))
    assert post(c,p).status_code==409
    monkeypatch.setenv("CONDUIT_TEAMS_TRANSCRIPT_ALLOWED",json.dumps(ALLOWED))
    monkeypatch.setattr(api.core,"_calls_home",lambda:tmp_path/"other")
    monkeypatch.setattr(api.link_status,"_host_root",lambda:tmp_path/"other")
    assert post(c,p).status_code==409 and not b.calls

def test_disabled_and_calling_credentials_are_not_fallbacks(flow,monkeypatch):
    c,b=flow;p=approved(c)
    monkeypatch.setenv("CONDUIT_TEAMS_CLIENT_ID",A)
    assert post(c,p).status_code==503
    monkeypatch.delenv("CONDUIT_TEAMS_TRANSCRIPT_ENABLED")
    assert c.get(ROOT).json()=={"enabled":False}
    assert post(c,p).status_code==409 and not b.calls

@pytest.mark.parametrize("item",[{"meeting":"../wrong"},{"meeting":"https://evil.invalid"},{"alias":"a b"},{"organizer":"not-guid"},{"transcript":"%2F"}])
def test_malformed_config_never_reads_provider(flow,monkeypatch,item):
    c,b=flow;monkeypatch.setenv("CONDUIT_TEAMS_TRANSCRIPT_ALLOWED",json.dumps([ALLOWED[0]|item]))
    assert c.get(ROOT).status_code==503 and not b.calls

@pytest.mark.parametrize("meta",[{},{"id":"other","meetingId":M},{"id":S,"meetingId":"wrong"},{"id":S,"meetingId":M,"meetingOrganizer":{"user":{"id":"wrong"}}}])
def test_wrong_or_missing_provider_metadata_prevents_content_read(flow,meta):
    c,b=flow;b.responses[1]=result(meta)
    r=post(c,approved(c))
    assert r.status_code==422 and len(b.calls)==2 and "webvtt" not in r.text

@pytest.mark.parametrize("response,code",[((403,"",b""),403),((404,"",b""),404),((302,"",b""),503),
    ((200,"text/html",b"<script>alert(1)</script>"),422),((200,"text/vtt",b"not a transcript"),422),
    ((200,"text/vtt",b"WEBVTT\n"+b"x"*1000000),422),((200,"text/vtt",b"WEBVTT\n\xff"),422),
    (TimeoutError(),503)])
def test_provider_deny_no_fallback_oversize_and_unavailable(flow,response,code):
    c,b=flow;b.responses[2]=response
    r=post(c,approved(c));assert r.status_code==code and len(b.calls)==3
    assert "fixture-token" not in r.text and "webvtt" not in r.text


def test_auth_failure_never_contacts_graph(flow):
    c,b=flow;b.responses[0]=(403,"",b"")
    assert post(c,approved(c)).status_code==503 and len(b.calls)==1


def test_expired_review_cannot_start_provider_read(flow,monkeypatch):
    c,b=flow
    real=mod.time.monotonic
    now=real()
    monkeypatch.setattr(mod.time,"monotonic",lambda:now)
    p=approved(c)
    monkeypatch.setattr(mod.time,"monotonic",lambda:now+301)
    assert post(c,p).status_code==409 and not b.calls
    assert approved(c)["review"]!=p["review"] and not b.calls


@pytest.mark.parametrize("meta",[{"tenantId":"wrong"},{"meetingOrganizer":{"user":{"id":U,"tenantId":"wrong"}}}])
def test_explicit_provider_tenant_mismatch_never_reads_content(flow,meta):
    c,b=flow;b.responses[1]=result({"id":S,"meetingId":M}|meta)
    assert post(c,approved(c)).status_code==422 and len(b.calls)==2


def test_source_receipt_contains_opaque_independent_refs_no_raw_ids(flow):
    import re
    c,b=flow;r=post(c,approved(c)).json()
    receipt=r["source_receipt"]
    assert set(receipt)=={"kind","version","provider","meeting_ref","transcript_ref","sha256","bytes"}
    assert re.fullmatch("m_[0-9a-f]{32}",receipt["meeting_ref"])
    assert re.fullmatch("t_[0-9a-f]{32}",receipt["transcript_ref"])
    assert receipt["meeting_ref"][2:]!=receipt["transcript_ref"][2:]
    assert receipt["sha256"]==hashlib.sha256(VTT).hexdigest() and receipt["bytes"]==len(VTT)
    assert all(s not in str(receipt) for s in (U,S,M,T,A,"fixture-secret","Casey"))
    cfg=mod.Config(__import__("os").environ)
    assert cfg.receipt_refs("demo",Path(api.link_status._host_root()))==(receipt["meeting_ref"],receipt["transcript_ref"])


def test_revocation_while_metadata_in_flight_stops_content(flow,monkeypatch):
    c,b=flow
    def boundary(*a):
        result=b(*a)
        if len(b.calls)==2:
            monkeypatch.delenv("CONDUIT_TEAMS_TRANSCRIPT_ENABLED")
        return result
    monkeypatch.setattr(mod,"exchange",boundary)
    assert post(c,approved(c)).status_code==403 and len(b.calls)==2


def test_rotation_while_content_in_flight_discards_result(flow,monkeypatch):
    c,b=flow
    def boundary(*a):
        result=b(*a)
        if len(b.calls)==3:
            monkeypatch.setenv("CONDUIT_TEAMS_TRANSCRIPT_ALLOWED",json.dumps([ALLOWED[0]|{"transcript":"rotated"}]))
        return result
    monkeypatch.setattr(mod,"exchange",boundary)
    assert post(c,approved(c)).status_code==409 and len(b.calls)==3


def test_rotated_credentials_do_not_persist_raw_scope_or_reuse_refs(flow,monkeypatch):
    import os
    c,b=flow
    old_review=approved(c)
    cfg=mod.Config(os.environ);root=Path(api.link_status._host_root())
    old_refs=cfg.receipt_refs("demo",root)
    monkeypatch.setenv("CONDUIT_TEAMS_TRANSCRIPT_CLIENT_SECRET","rotated-fixture-secret")
    new_cfg=mod.Config(os.environ);new_refs=new_cfg.receipt_refs("demo",root)
    assert old_refs[0]!=new_refs[0] and old_refs[1]!=new_refs[1]
    assert new_cfg.receipt_refs("demo",root)==new_refs
    assert post(c,old_review).status_code==409 and not b.calls
    # Cached scope keys contain only prefix + ephemeral digest; no app secret,
    # raw meeting ID, organizer/tenant ID, or path survives as a cache key.
    assert all(isinstance(k[1],bytes) and len(k[1])==32 for k in mod._refs)
    stored=repr(mod._refs)
    assert all(raw not in stored for raw in ("fixture-secret","rotated-fixture-secret",U,T,A,M,S,str(root)))


def test_different_meetings_transcripts_and_hosts_separate_reference_scope(flow,monkeypatch,tmp_path):
    import os
    c,b=flow;root=Path(api.link_status._host_root());cfg=mod.Config(os.environ)
    prev=cfg.receipt_refs("demo",root)
    assert cfg.receipt_refs("demo",root/"other")!=prev
    monkeypatch.setenv("CONDUIT_TEAMS_TRANSCRIPT_ALLOWED",json.dumps([ALLOWED[0]|{"transcript":"different-transcript"}]))
    other=mod.Config(os.environ).receipt_refs("demo",root)
    assert other[0]==prev[0] and other[1]!=prev[1]
    monkeypatch.setenv("CONDUIT_TEAMS_TRANSCRIPT_ALLOWED",json.dumps([ALLOWED[0]|{"meeting":"different-meeting"}]))
    other=mod.Config(os.environ).receipt_refs("demo",root)
    assert other[0]!=prev[0] and other[1]!=prev[1]
