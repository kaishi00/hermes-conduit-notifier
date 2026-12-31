"""Synthetic signed events and actual local TLS WebSocket protocol, no Zoom traffic."""
import asyncio
from contextlib import asynccontextmanager
import hashlib,hmac,importlib.util,json,ssl,subprocess,time
from pathlib import Path
import pytest,httpx
from fastapi import FastAPI,Request
from websockets.asyncio.server import serve
from websockets.asyncio.client import connect

P=Path(__file__).resolve().parents[1]
sp=importlib.util.spec_from_file_location("zoom_dashboard_fixture",P/"dashboard/plugin_api.py")
api=importlib.util.module_from_spec(sp);sp.loader.exec_module(api)
m=api.core._plugin_package_module("zoom_rtms")
ROOT="/api/plugins/conduit_push/zoom-rtms"
HEAD={"x-conduit-zoom-intent":"owner"}
APP="demo-app";SECRET="synthetic-app-secret";WEBHOOK="fixture-webhook-secret"
MEETING="ExactMeetingOccurrence==";ACCOUNT="allowed-account";OPERATOR="approved-host";STREAM="demo-stream"
SIGNAL="wss://rtms-fixture.example/signal";MEDIA="wss://rtms-fixture.example/transcript"

def env(mp):
    for k,v in {"ENABLED":"1","CLIENT_ID":APP,"CLIENT_SECRET":SECRET,"WEBHOOK_SECRET":WEBHOOK,"ACCOUNT":ACCOUNT,
                "MEETING_UUID":MEETING,"OPERATOR":OPERATOR,"HOSTS":"rtms-fixture.example"}.items():
        mp.setenv("CONDUIT_ZOOM_RTMS_"+k,v)

def event(kind="meeting.rtms_started",**over):
    now=time.time();payload={"meeting_uuid":MEETING,"rtms_stream_id":STREAM,"account_id":ACCOUNT,
        "operator_id":OPERATOR,"is_original_host":True,"server_urls":SIGNAL}|over
    raw=json.dumps({"event":kind,"event_ts":int(now*1000),"payload":payload},separators=(",",":")).encode()
    ts=str(int(now));sig="v0="+hmac.new(WEBHOOK.encode(),b"v0:"+ts.encode()+b":"+raw,hashlib.sha256).hexdigest()
    return raw,ts,sig

def session(mp):
    env(mp); return m.Session(lambda:m.config(__import__("os").environ))

@pytest.mark.parametrize("over",[{"meeting_uuid":"other"},{"account_id":"other"},{"operator_id":"other"},
    {"is_original_host":False},{"server_urls":"wss://internal.invalid/a"},{"server_urls":"ws://rtms-fixture.example/a"},
    {"server_urls":"wss://rtms-fixture.example:81/a"},{"server_urls":"wss://user@rtms-fixture.example/a"},
    {"rtms_stream_id":"bad path"}])
def test_mismatched_or_unapproved_events_never_create_review(monkeypatch,over):
    s=session(monkeypatch)
    with pytest.raises(m.Refusal):s.event(*event(**over))
    assert s.public()["state"]=="idle"

def test_exact_signature_staleness_replay_and_manual_review(monkeypatch):
    s=session(monkeypatch);raw,ts,sig=event()
    for values in [(raw+b" ",ts,sig),(raw,str(int(ts)-61),sig),(raw,ts,"v0="+"0"*64)]:
        with pytest.raises(m.Refusal):s.event(*values)
    s.event(raw,ts,sig);p=s.public();assert p["state"]=="pending"
    s.event(raw,ts,sig);assert p["review"]==s.public()["review"]
    with pytest.raises(m.Refusal):s.approve(p["review"],False)
    with pytest.raises(m.Refusal):s.approve("bad",True)
    s.stop(p["review"]);assert s.public()["state"]=="stopped"
    s.event(raw,ts,sig);assert s.public()["state"]=="stopped" and s.task is None

def test_pending_expires_and_cannot_restart(monkeypatch):
    s=session(monkeypatch);now=[5.0];s.clock=lambda:now[0]
    s.event(*event());p=s.public();now[0]=36.0
    assert s.public()["state"]=="expired"
    with pytest.raises(m.Refusal):s.approve(p["review"],True)

def test_public_dns_gate_and_tls_scheme(monkeypatch):
    with pytest.raises(m.Refusal):m.wss_url("wss://127.0.0.1",{"127.0.0.1"})
    async def go():
        with pytest.raises(m.Refusal):
            async with m.connect_tls("wss://127.0.0.1/"):pytest.fail("private socket opened")
    asyncio.run(go())

def test_config_rotates_pending_consent(monkeypatch):
    s=session(monkeypatch);s.event(*event());p=s.public()
    monkeypatch.setenv("CONDUIT_ZOOM_RTMS_CLIENT_SECRET","new")
    assert s.public()["state"]=="unknown" and not s.public()["lines"]
    with pytest.raises(m.Refusal):s.approve(p["review"],True)

def make_app(monkeypatch,tmp):
    monkeypatch.setattr(api.link_status,"_host_root",lambda:tmp)
    monkeypatch.setattr(api.core,"_calls_home",lambda:tmp)
    monkeypatch.setattr(api.zoom_rtms,"_session",None);monkeypatch.setattr(api.zoom_rtms,"_root",None)
    app=FastAPI()
    @app.middleware("http")
    async def owner(req:Request,next):
        if req.headers.get("fixture-ticket"):req.state.native_http_principal={"profile_id":"default"}
        return await next(req)
    app.include_router(api.router,prefix="/api/plugins/conduit_push")
    return app

def test_real_tls_websocket_dashboard_path(monkeypatch,tmp_path):
    env(monkeypatch)
    # Local fixture TLS CA, never a deployed credential.
    cert=tmp_path/"ca.pem";key=tmp_path/"fixture-key.pem"
    subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-keyout",str(key),"-out",str(cert),
        "-days","1","-subj","/CN=rtms-fixture.example","-addext","subjectAltName=DNS:rtms-fixture.example"],
        check=True,capture_output=True)
    server_ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);server_ctx.load_cert_chain(cert,key)
    client_ctx=ssl.create_default_context(cafile=str(cert));wire=[];sent=asyncio.Event();ready=asyncio.Event()
    async def handler(ws):
        path=ws.request.path
        first=json.loads(await ws.recv());wire.append((path,first))
        expected=hmac.new(SECRET.encode(),f"{APP},{MEETING},{STREAM}".encode(),hashlib.sha256).hexdigest()
        assert first["signature"]==expected and first["meeting_uuid"]==MEETING and first["rtms_stream_id"]==STREAM
        if path=="/signal":
            assert first["msg_type"]==1 and first["buffer_data"] is False and first["sequence"]==1
            await ws.send(json.dumps({"msg_type":12,"timestamp":99}))
            wire.append((path,json.loads(await ws.recv())))
            await ws.send(json.dumps({"msg_type":2,"protocol_version":1,"status_code":0,"operator_id":OPERATOR,
                       "is_original_host":True,"media_server":{"server_urls":{"transcript":MEDIA}}}))
            ack=json.loads(await ws.recv());wire.append((path,ack));assert ack=={"msg_type":7,"rtms_stream_id":STREAM};ready.set()
            message=json.loads(await ws.recv());wire.append((path,message))
            assert message=={"msg_type":21,"rtms_stream_id":STREAM}
            await ws.send(json.dumps({"msg_type":22,"rtms_stream_id":STREAM,"status_code":0}))
        else:
            assert first["msg_type"]==3 and first["media_type"]==8 and first["media_params"]=={"transcript":{"content_type":5,"src_language":9,"enable_lid":True}}
            await ws.send(json.dumps({"msg_type":4,"protocol_version":1,"status_code":0,"media_params":{"transcript":{"content_type":5}}}))
            await ws.send(json.dumps({"msg_type":12,"timestamp":123}))
            wire.append((path,json.loads(await ws.recv())))
            await asyncio.wait_for(ready.wait(),5)
            stamp=int(time.time()*1000)
            await ws.send(json.dumps({"msg_type":17,"content":{"user_id":12,"user_name":"Fixture speaker","timestamp":stamp,"start_time":stamp,"end_time":stamp+1,"data":"Synthetic call text"}}))
            sent.set()
            await ws.wait_closed()
    async def go():
        async with serve(handler,"127.0.0.1",0,ssl=server_ctx) as server:
            port=server.sockets[0].getsockname()[1]
            @asynccontextmanager
            async def local(url):
                assert url in (SIGNAL,MEDIA)
                async with connect(f"wss://127.0.0.1:{port}"+url.split(".example")[1],ssl=client_ctx,
                                   server_hostname="rtms-fixture.example",proxy=None) as ws:yield ws
            app=make_app(monkeypatch,tmp_path)
            # API uses the real Session; only the actual provider network address
            # is replaced with a local TLS socket of the same protocol.
            original=m.Session
            monkeypatch.setattr(m,"Session",lambda f,**kw:original(f,transport=local,**kw))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://local-fixture") as c:
                assert (await c.get(ROOT)).json()["state"]=="idle"
                raw,t,sig=event();headers={"x-conduit-zoom-intent":"relay","x-zm-request-timestamp":t,"x-zm-signature":sig}
                assert (await c.post(ROOT+"/event",content=raw,headers=headers|{"fixture-ticket":"1"})).status_code==403
                assert (await c.post(ROOT+"/event",content=raw,headers=headers)).json()=={"accepted":True}
                p=(await c.get(ROOT)).json();assert p["state"]=="pending" and wire==[]
                assert (await c.post(ROOT+"/control/approve",json={"review":p["review"],"consent":False},headers=HEAD)).status_code==409
                assert (await c.post(ROOT+"/control/approve",json={"review":p["review"],"consent":True},headers=HEAD)).status_code==200
                await asyncio.wait_for(sent.wait(),5)
                for _ in range(80):
                    v=(await c.get(ROOT)).json()
                    if v["state"]=="live":break
                    await asyncio.sleep(.01)
                assert len(v["lines"])==1 and v["lines"][0]["speaker"]=="Fixture speaker" and v["lines"][0]["text"]=="Synthetic call text" and v["lines"][0]["timestamp"]>=api.zoom_rtms._session.approved_at
                assert (await c.get(ROOT,headers={"fixture-ticket":"1"})).status_code==403
                assert (await c.get(ROOT+"?profile=other")).status_code==403
                assert (await c.post(ROOT+"/control/pulse",json={"review":v["review"]},headers=HEAD)).status_code==200
                assert (await c.post(ROOT+"/control/stop",json={"review":v["review"]},headers=HEAD)).json()["lines"]==[]
                await asyncio.wait_for(api.zoom_rtms._session.task,5)
                final=(await c.get(ROOT))
                assert final.json()["state"]=="stopped" and final.json()["lines"]==[] and final.headers["cache-control"]=="no-store"
                assert {(p,m["msg_type"]) for p,m in wire}=={("/signal",1),("/signal",13),("/signal",7),("/signal",21),("/transcript",3),("/transcript",13)}
    asyncio.run(go())

def test_view_lease_expires_and_no_content_survives(monkeypatch):
    s=session(monkeypatch);s.event(*event());s.stop_event=asyncio.Event();s.lease=s.clock()-1;s.expiry=s.clock()+30
    s.state="live";s.lines.append({"text":"private"})
    assert not s.public()["lines"] and s.stop_event.is_set()
    with pytest.raises(m.Refusal):s.pulse(s.nonce)


@pytest.mark.parametrize("case",["wrong-original-host","more-media","bad-media-format","audio-packet","paused","wrong-close-ack","expired-view","revoked"])
def test_wire_adverse_events_fail_closed_without_retry(monkeypatch,case):
    env(monkeypatch)
    history=[]
    first={"msg_type":2,"protocol_version":1,"status_code":0,"operator_id":OPERATOR,"is_original_host":True,
           "media_server":{"server_urls":{"transcript":MEDIA}}}
    second={"msg_type":4,"protocol_version":1,"status_code":0,"media_params":{"transcript":{"content_type":5}}}
    if case=="wrong-original-host":first["operator_id"]="wrong"
    if case=="more-media":first["media_server"]["server_urls"]["audio"]=MEDIA
    if case=="bad-media-format":second["media_params"]={"audio":{"content_type":2}}
    now=[0.]
    async def go():
        class Socket:
            def __init__(self,path,initial):
                self.path=path;self.q=asyncio.Queue();self.q.put_nowait(initial)
            async def send(self,obj):
                x=json.loads(obj);history.append((self.path,x["msg_type"]))
                if x["msg_type"]==21:
                    self.q.put_nowait({"msg_type":22,"rtms_stream_id":"wrong" if case=="wrong-close-ack" else STREAM,"status_code":0})
            async def recv(self):return json.dumps(await self.q.get())
        sockets={SIGNAL:Socket(SIGNAL,first),MEDIA:Socket(MEDIA,second)}
        @asynccontextmanager
        async def transport(url):
            history.append((url,"open"))
            yield sockets[url]
        s=m.Session(lambda:m.config(__import__("os").environ),transport=transport,clock=lambda:now[0])
        s.event(*event());s.approve(s.nonce,True)
        if case in ("audio-packet","paused","wrong-close-ack","expired-view","revoked"):
            for _ in range(100):
                if s.state=="waiting":break
                await asyncio.sleep(.01)
            assert s.state=="waiting"
            if case=="audio-packet":sockets[MEDIA].q.put_nowait({"msg_type":14,"content":{"data":"never read"}})
            if case=="paused":sockets[SIGNAL].q.put_nowait({"msg_type":8,"state":5})
            if case=="wrong-close-ack":s.stop(s.nonce)
            if case=="expired-view":now[0]=22.
            if case=="revoked":monkeypatch.setenv("CONDUIT_ZOOM_RTMS_CLIENT_SECRET","changed")
        await asyncio.wait_for(s.task,5)
        assert not s.lines and s.state not in ("live","waiting")
        if case in ("wrong-close-ack","revoked"):assert s.state=="unknown"
        if case in ("paused","expired-view"):assert s.state=="stopped"
        assert history.count((SIGNAL,"open"))==1
        if case in ("wrong-original-host","more-media"):assert (MEDIA,"open") not in history
        if case=="bad-media-format":assert (SIGNAL,7) not in history
        assert all(k[1] in ("open",1,3,7,21) for k in history)
    asyncio.run(go())


def test_restart_replay_cutoff(monkeypatch):
    env(monkeypatch);old=event()
    s=m.Session(lambda:m.config(__import__("os").environ),boot_ms=int(time.time()*1000)+1)
    with pytest.raises(m.Refusal):s.event(*old)
    assert s.state=="idle"


def test_revocation_at_media_frame_discards_all_content(monkeypatch):
    s=session(monkeypatch);s.event(*event());s.stop_event=asyncio.Event();s.state="waiting";s.lease=s.expiry=s.clock()+60
    class Socket:
        async def recv(self):
            monkeypatch.setenv("CONDUIT_ZOOM_RTMS_ENABLED","0")
            return json.dumps({"msg_type":17,"content":{"user_name":"not an identity","data":"Never display this","timestamp":1730000000001,"start_time":1730000000000,"end_time":1730000000002}})
    asyncio.run(s.loop_media(Socket()))
    assert not s.lines and s.total==0


def test_bounded_memory_provider_display_labels_only(monkeypatch):
    s=session(monkeypatch);s.event(*event());s.stop_event=asyncio.Event();s.state="waiting";s.lease=s.expiry=s.clock()+60
    class Socket:
        i=0
        async def recv(self):
            self.i+=1
            if self.i>120:s.stop_event.set()
            return json.dumps({"msg_type":17,"content":{"user_id":999,"user_name":"same provider label",
                               "data":"message "+str(self.i),"timestamp":1730000000000+self.i,"start_time":1730000000000+self.i,"end_time":1730000000001+self.i}})
    asyncio.run(s.loop_media(Socket()))
    assert len(s.lines)==60 and s.total==120 and s.lines[0]["text"]=="message 61"
    assert all(set(l)=={"speaker","text","timestamp","start_time","end_time","language"} for l in s.public()["lines"])
    s.finish("stopped");assert not s.lines


def test_redirects_never_followed_and_mixed_dns_denied(monkeypatch):
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response
    from websockets.datastructures import Headers
    redirect=InvalidStatus(Response(302,"Found",Headers([("Location","wss://different.example/")])))
    ctor=m.no_redirect_connect()
    obj=ctor("wss://rtms-fixture.example")
    assert obj.process_redirect(redirect) is redirect
    async def go():
        loop=asyncio.get_running_loop()
        async def mixed(*a,**kw):
            import socket
            return [(socket.AF_INET,socket.SOCK_STREAM,6,"",("8.8.8.8",443)),
                    (socket.AF_INET,socket.SOCK_STREAM,6,"",("127.0.0.1",443))]
        monkeypatch.setattr(loop,"getaddrinfo",mixed)
        with pytest.raises(m.Refusal):
            async with m.connect_tls("wss://rtms-fixture.example"):pytest.fail("mixed private DNS connected")
    asyncio.run(go())


def test_buffered_transcript_before_explicit_approval_is_dropped(monkeypatch):
    s=session(monkeypatch);s.event(*event());s.stop_event=asyncio.Event();s.state="waiting";s.lease=s.expiry=s.clock()+60;s.approved_at=1730000002000
    class Socket:
        i=0
        async def recv(self):
            self.i+=1
            if self.i==1:c={"timestamp":1730000002001,"start_time":1730000001999,"end_time":1730000002001,"user_name":"x","data":"buffered"}
            elif self.i==2:c={"timestamp":1730000001998,"start_time":1730000001998,"end_time":1730000001999,"user_name":"x","data":"buffered second"}
            elif self.i==3:c={"timestamp":1730000002001,"start_time":1730000002000,"end_time":1730000002001,"user_name":"x","data":"after opt-in"}
            else:s.stop_event.set();c={"timestamp":1730000002002,"start_time":1730000002001,"end_time":1730000002002,"user_name":"x","data":"stop"}
            return json.dumps({"msg_type":17,"content":c})
    asyncio.run(s.loop_media(Socket()))
    assert [l["text"] for l in s.lines]==["after opt-in"]


def revision(speaker_id=42,sentence_id=0,**over):
    return {"user_id":speaker_id,"user_name":"Display label","attribute":1,"language":9,
            "data":"original","timestamp":1730000001500,"start_time":1730000001000,"end_time":1730000002000,
            "sentence_id":sentence_id}|over


def test_transcript_revisions_replace_by_opaque_speaker_and_sentence_key(monkeypatch):
    s=session(monkeypatch);s.event(*event());s.approved_at=1730000000000;s.lease=s.expiry=s.clock()+60
    original=revision();other=revision(77,data="separate speaker")
    s.transcript(original);s.transcript(other)
    # Official update may arrive with generation timestamp earlier than its
    # previous version; arrival and exact packet idempotence determine revision.
    changed=revision(attribute=2,data="corrected entire sentence",timestamp=1730000001400,user_name=None)
    s.transcript(changed);s.transcript(original);s.transcript(changed)
    public=s.public()["lines"]
    assert len(public)==2 and [r["text"] for r in public]==["corrected entire sentence","separate speaker"]
    assert public[0]["speaker"]=="Unattributed" and "user_id" not in str(public) and "sentence_id" not in str(public)
    assert all(type(r["_key"]) is bytes and len(r["_key"])==32 for r in s.lines)
    assert s.lines[0]["_key"]!=s.lines[1]["_key"]
    assert all(type(d) is bytes and len(d)==32 for d in s.packet_digests)
    s.finish("stopped");assert not s.lines and not s.packet_digests and not s.preconsent_keys


def test_preconsent_revision_stays_blocked_and_late_correction_removes_old_sentence(monkeypatch):
    s=session(monkeypatch);s.event(*event());s.approved_at=1730000001000
    s.transcript(revision(start_time=1730000000000))
    s.transcript(revision(attribute=2,start_time=1730000001001,data="moved start cannot resurrect"))
    assert not s.lines and len(s.preconsent_keys)==1
    s.transcript(revision(77,data="distinct speaker"))
    s.transcript(revision(77,attribute=2,start_time=1730000000001))
    assert not s.lines and len(s.preconsent_keys)==2


@pytest.mark.parametrize("bad",[{"start_time":None},{"end_time":None},{"start_time":-1},
    {"end_time":1730000000999},{"start_time":1730000000},{"timestamp":0},
    {"attribute":2,"sentence_id":None},{"attribute":9},{"user_id":-1},{"language":None}])
def test_malformed_dates_or_revisions_never_display(monkeypatch,bad):
    s=session(monkeypatch);s.event(*event())
    with pytest.raises(m.Refusal):s.transcript(revision(**bad))
    assert not s.lines


def test_legacy_without_identity_stays_unattributed_only_valid_audio_range(monkeypatch):
    s=session(monkeypatch);s.event(*event())
    data={"data":"legacy","timestamp":1730000001500,"start_time":1730000001000,"end_time":1730000002000}
    s.transcript(data);s.transcript(data)
    assert len(s.lines)==1 and s.lines[0]["speaker"]=="Unattributed"
    with pytest.raises(m.Refusal):s.transcript(data|{"start_time":None})
