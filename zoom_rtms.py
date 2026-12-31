"""Zoom RTMS transcript-only adapter. Explicit owner review; ephemeral state."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import time
from urllib.parse import urlsplit

QUIET=logging.getLogger(__name__+".wire")
QUIET.disabled=True;QUIET.propagate=False
KEY=secrets.token_bytes(32)
ID=re.compile(r"[A-Za-z0-9_+/=:@*-]{1,200}")
HOST=re.compile(r"[a-z0-9.-]{1,253}")
ENDING={"stopped","ended","unknown","expired","disconnected","rejected"}
ACTIVE={"connecting","waiting","live","stopping"}


class Refusal(Exception):
    def __init__(self,detail,status=400):
        super().__init__(detail);self.status=status


def config(env):
    if env.get("CONDUIT_ZOOM_RTMS_ENABLED")!="1":return None
    values=[env.get("CONDUIT_ZOOM_RTMS_"+k,"") for k in ("CLIENT_ID","CLIENT_SECRET","WEBHOOK_SECRET","ACCOUNT","MEETING_UUID","OPERATOR","HOSTS")]
    app,secret,webhook,account,meeting,operator,hosts=values
    hostset=frozenset(h.strip().lower() for h in hosts.split(","))
    if (not all(ID.fullmatch(s) for s in (app,account,meeting,operator)) or not secret or not webhook or
        not 1<=len(hostset)<=16 or not all(HOST.fullmatch(h) for h in hostset)):
        raise Refusal("The transcript-only Zoom host configuration is incomplete.",503)
    return {"app":app,"secret":secret,"webhook":webhook,"account":account,"meeting":meeting,"operator":operator,
            "hosts":hostset,"scope":hmac.new(KEY,json.dumps(values).encode(),hashlib.sha256).hexdigest()}


def wss_url(raw,hosts):
    if not isinstance(raw,str) or len(raw)>4096:raise Refusal("Invalid Zoom endpoint.")
    matches=[]
    for item in raw.split(","):
        p=urlsplit(item.strip())
        if p.scheme!="wss":continue
        try:
            host=p.hostname
            valid=host in hosts and p.port in (None,443) and not(p.username or p.password or p.fragment)
            if host:
                try:valid=valid and ipaddress.ip_address(host).is_global
                except ValueError:pass
        except ValueError:valid=False
        if valid:matches.append(item.strip())
    if len(matches)!=1:raise Refusal("No single approved public TLS Zoom endpoint.")
    return matches[0]


def no_redirect_connect():
    from websockets.asyncio.client import connect
    class NoRedirect(connect):
        def process_redirect(self, exc):
            return exc  # even same-host redirects are not part of this handshake
    return NoRedirect


@asynccontextmanager
async def connect_tls(url):
    """Resolve once, reject non-public DNS answers, connect pinned socket.

    Supplying an already-connected socket also prevents websockets from
    following an HTTP redirect onto another origin. No ambient proxy.
    """
    connect=no_redirect_connect()
    p=urlsplit(url);host=p.hostname
    loop=asyncio.get_running_loop()
    results=await loop.getaddrinfo(host,443,type=socket.SOCK_STREAM)
    if not results or any(not ipaddress.ip_address(x[4][0]).is_global for x in results):
        raise Refusal("Zoom endpoint did not resolve to public TLS addresses.")
    family,kind,proto,_,address=results[0]
    sock=socket.socket(family,kind,proto);sock.setblocking(False)
    try:
        await asyncio.wait_for(loop.sock_connect(sock,address),5)
        ctx=ssl.create_default_context();ctx.minimum_version=ssl.TLSVersion.TLSv1_2
        async with connect(url,sock=sock,ssl=ctx,server_hostname=host,proxy=None,
                           max_size=32768,max_queue=8,open_timeout=5,close_timeout=2,
                           compression=None,ping_interval=15,ping_timeout=15,logger=QUIET) as ws:
            yield ws
    finally:sock.close()


def verify(raw,ts,signature,cfg,now=None, not_before=0):
    now=time.time() if now is None else now
    if not isinstance(raw,bytes) or len(raw)>16384 or not isinstance(ts,str) or not re.fullmatch(r"\d{10}",ts) or abs(now-int(ts))>60:
        raise Refusal("Stale or invalid Zoom webhook.",403)
    wanted="v0="+hmac.new(cfg["webhook"].encode(),b"v0:"+ts.encode()+b":"+raw,hashlib.sha256).hexdigest()
    if not isinstance(signature,str) or not re.fullmatch(r"v0=[0-9a-f]{64}",signature) or not hmac.compare_digest(signature,wanted):
        raise Refusal("Zoom signature was not verified.",403)
    try:
        obj=json.loads(raw);ev=obj["event"];p=obj["payload"];event_ts=obj["event_ts"]
        stream=p["rtms_stream_id"]
        if (type(event_ts) is not int or event_ts<not_before or abs(now-event_ts/1000)>60 or ev not in ("meeting.rtms_started","meeting.rtms_stopped") or
            p["meeting_uuid"]!=cfg["meeting"] or not isinstance(stream,str) or not ID.fullmatch(stream)):
            raise ValueError
        if ev=="meeting.rtms_started":
            if p["account_id"]!=cfg["account"] or p["operator_id"]!=cfg["operator"] or p["is_original_host"] is not True:
                raise ValueError
            endpoint=wss_url(p["server_urls"],cfg["hosts"])
        else:endpoint=None
    except (ValueError,KeyError,TypeError,Refusal):
        raise Refusal("This event is outside the approved Zoom meeting or operator.",403) from None
    return ev,stream,endpoint


def packet(raw):
    if not isinstance(raw,str) or len(raw.encode())>32768:raise Refusal("Unsupported Zoom packet.")
    obj=json.loads(raw)
    if not isinstance(obj,dict) or type(obj.get("msg_type")) is not int:raise Refusal("Invalid Zoom packet.")
    return obj


async def send(ws,obj):await ws.send(json.dumps(obj,separators=(",",":")))


async def read(ws,typ):
    async with asyncio.timeout(8):
        while True:
            msg=packet(await ws.recv())
            if msg["msg_type"]==typ:return msg
            if msg["msg_type"]==12:
                await send(ws,{"msg_type":13,"timestamp":msg["timestamp"]})
            else:raise Refusal("Unexpected Zoom handshake message.")


class Session:
    def __init__(self, get_config, transport=connect_tls, clock=time.monotonic, boot_ms=0):
        self.get_config=get_config;self.transport=transport;self.clock=clock;self.boot_ms=boot_ms or int(time.time()*1000)
        self.scope="";self.state="idle";self.nonce="";self.stream="";self.endpoint=""
        self.pending_until=0;self.expiry=0;self.lease=0;self.approved_at=0
        self.seen=set();self.stop_event=None;self.stop_reason="";self.task=None
        self.lines=deque(maxlen=60);self.total=0;self.packet_digests=set();self.preconsent_keys=set()

    def checked(self):
        cfg=self.get_config()
        if not cfg:raise Refusal("Zoom transcript adapter is disabled.",409)
        return cfg

    def scope_ok(self):
        try:return self.checked()["scope"]==self.scope
        except Refusal:return False

    def finish(self,state):
        self.state=state;self.lines.clear();self.stream="";self.endpoint="";self.total=0;self.packet_digests.clear();self.preconsent_keys.clear()

    def public(self):
        if self.state=="pending" and self.clock()>=self.pending_until:self.finish("expired")
        if not self.checked():raise Refusal("Zoom transcript adapter is disabled.",409)
        if self.scope and not self.scope_ok():
            if self.stop_event:self.stop_reason="revoked";self.stop_event.set()
            self.lines.clear()
            return {"enabled":True,"state":"unknown","review":None,"lines":[]}
        if self.state in ACTIVE and self.clock()>=min(self.lease,self.expiry):
            self.lines.clear();self.state="stopping"
            if self.stop_event and not self.stop_event.is_set():
                self.stop_reason="expired";self.stop_event.set()
        return {"enabled":True,"state":self.state,"review":self.nonce,"lines":[
                    {k:v for k,v in row.items() if k!="_key"} for row in
                    sorted(self.lines,key=lambda row:row.get("start_time",0))],
                "meeting":self.checked()["meeting"] if self.state in ACTIVE or self.state=="pending" else "",
                "remaining":max(0,int((self.pending_until if self.state=="pending" else self.expiry)-self.clock())) if self.state in ACTIVE or self.state=="pending" else 0}

    def event(self,raw,ts,sig):
        cfg=self.checked();self.public()
        ev,stream,endpoint=verify(raw,ts,sig,cfg,not_before=self.boot_ms)
        # A single process/one exact allowed meeting. Never evict replay IDs
        # during its lifetime. If full, require a new authorized host session.
        ref=hmac.new(KEY,(cfg["scope"]+":"+stream).encode(),hashlib.sha256).digest()
        if ev=="meeting.rtms_stopped":
            if self.scope==cfg["scope"] and self.stream==stream:
                if self.stop_event:self.stop_reason="provider";self.stop_event.set()
                else:self.finish("ended")
            if len(self.seen)<512:self.seen.add(ref)
            return
        if ref in self.seen:return
        if len(self.seen)>=512 or self.state in ACTIVE or self.state=="pending":
            raise Refusal("One approved Zoom stream only; current session or replay budget is occupied.",409)
        self.seen.add(ref);self.scope=cfg["scope"];self.state="pending";self.stream=stream;self.endpoint=endpoint
        self.nonce=secrets.token_hex(16);self.pending_until=self.clock()+30

    def approve(self,nonce,consent):
        self.public()
        if self.state!="pending" or nonce!=self.nonce or not self.scope_ok() or consent is not True:
            raise Refusal("Review the exact pending Zoom meeting again.",409)
        self.state="connecting";self.stop_event=asyncio.Event();self.stop_reason=""
        self.expiry=self.clock()+900;self.lease=self.clock()+20;self.approved_at=int(time.time()*1000)
        self.task=asyncio.create_task(self.run())

    def pulse(self,nonce):
        if nonce!=self.nonce or self.state not in ACTIVE:raise Refusal("This stream is no longer active.",409)
        if not self.scope_ok() or self.clock()>=min(self.lease,self.expiry):raise Refusal("Authorization or viewing lease expired.",409)
        self.lease=self.clock()+20

    def stop(self,nonce):
        if not nonce or nonce!=self.nonce:raise Refusal("Stream changed. Reopen controls.",409)
        if self.state=="pending":self.finish("stopped");return
        if self.state in ACTIVE:
            self.lines.clear();self.state="stopping";self.stop_reason="owner";self.stop_event.set()

    def allowed(self):
        return self.scope_ok() and not self.stop_event.is_set() and self.clock()<min(self.lease,self.expiry)

    async def guard(self):
        while self.allowed():await asyncio.sleep(.25)
        if not self.stop_event.is_set():
            self.lines.clear();self.state="stopping"
            self.stop_reason="expired" if self.scope_ok() else "revoked";self.stop_event.set()

    async def loop_signal(self,ws):
        while self.allowed():
            m=packet(await asyncio.wait_for(ws.recv(),65))
            if m["msg_type"]==12:await send(ws,{"msg_type":13,"timestamp":m["timestamp"]})
            elif m["msg_type"]==8 and m.get("state")!=1:
                self.stop_reason="provider" if m.get("state")==4 else "interrupted"
                self.stop_event.set();return
            elif m["msg_type"]==9 and m.get("state") not in (1,2,4):
                self.stop_reason="provider" if m.get("state")==5 else "interrupted"
                self.stop_event.set();return
        return

    async def loop_media(self,ws):
        while self.allowed():
            m=packet(await asyncio.wait_for(ws.recv(),65))
            if not self.allowed():return
            if m["msg_type"]==12:await send(ws,{"msg_type":13,"timestamp":m["timestamp"]});continue
            if m["msg_type"]!=17:
                raise Refusal("Non-transcript or unexpected media was rejected.")
            c=m.get("content")
            if not isinstance(c,dict):raise Refusal("Invalid transcript packet.")
            self.transcript(c)

    def transcript(self,c):
        text=c.get("data");speaker=c.get("user_name");stamp=c.get("timestamp")
        start=c.get("start_time");end=c.get("end_time");language=c.get("language")
        # Provider timestamps must be actual Unix milliseconds, ordered audio
        # ranges; generated timestamp may legitimately precede the audio end.
        def ms(v):return type(v) is int and 946684800000<=v<=4102444800000
        if (not isinstance(text,str) or not 0<len(text.encode())<=4096 or
            (speaker is not None and (not isinstance(speaker,str) or len(speaker.encode())>512)) or
            not all(ms(v) for v in (stamp,start,end)) or end<start or
            (language is not None and (type(language) is not int or language<0))):
            raise Refusal("Malformed transcript text or audio time range.")
        attr=c.get("attribute");sentence=c.get("sentence_id");speaker_id=c.get("user_id")
        key=None
        if attr is not None or sentence is not None:
            if (type(attr) is not int or attr not in (1,2) or
                type(speaker_id) is not int or not 0<=speaker_id<2**32 or
                type(language) is not int or
                (sentence is not None and (type(sentence) is not int or not 0<=sentence<2**64)) or
                (attr==2 and sentence is None)):
                raise Refusal("Malformed transcript revision.")
            if sentence is not None:
                key=hmac.new(KEY,b"sentence:"+self.nonce.encode()+f":{speaker_id}:{sentence}".encode(),hashlib.sha256).digest()
        # A revision must not reveal a previously rejected pre-consent
        # sentence even if a subsequent provider correction shifts its range.
        if min(stamp,start)<self.approved_at or (key is not None and key in self.preconsent_keys):
            if key is not None:
                if len(self.preconsent_keys)>=4096:raise Refusal("Pre-consent sentence tracking limit reached.")
                self.preconsent_keys.add(key)
                self.lines=deque([r for r in self.lines if r.get("_key")!=key],maxlen=60)
            return
        fingerprint=hmac.new(KEY,b"transcript-packet:"+json.dumps(c,sort_keys=True,separators=(",",":")).encode(),hashlib.sha256).digest()
        if fingerprint in self.packet_digests:return
        if len(self.packet_digests)>=4096:raise Refusal("Transcript revision tracking limit reached.")
        self.packet_digests.add(fingerprint)
        row={"speaker":speaker or "Unattributed","text":text,"timestamp":stamp,"start_time":start,"end_time":end,
             "language":language,"_key":key}
        # Last received full revision replaces the same (speaker,sentence)
        # even if its generation time is earlier. Exact packet replay is
        # deduplicated; no matching by display name or timestamp.
        if key is not None:
            for i,old in enumerate(self.lines):
                if old.get("_key")==key:
                    self.lines[i]=row;break
            else:self.lines.append(row)
        else:self.lines.append(row)
        self.state="live";self.total+=1

    async def run(self):
        final="disconnected";guard=asyncio.create_task(self.guard())
        def still():
            if not self.allowed():raise Refusal("Owner authorization ended.")
        try:
            cfg=self.checked();still()
            sig=hmac.new(cfg["secret"].encode(),f'{cfg["app"]},{cfg["meeting"]},{self.stream}'.encode(),hashlib.sha256).hexdigest()
            common={"protocol_version":1,"meeting_uuid":cfg["meeting"],"rtms_stream_id":self.stream,"signature":sig}
            async with self.transport(self.endpoint) as signaling:
                still()
                await send(signaling,common|{"msg_type":1,"sequence":1,"buffer_data":False})
                s=await read(signaling,2);still()
                if (s.get("status_code")!=0 or s.get("protocol_version")!=1 or
                    s.get("operator_id")!=cfg["operator"] or s.get("is_original_host") is not True):
                    raise Refusal("Zoom signaling did not confirm the approved host.")
                urls=s.get("media_server",{}).get("server_urls",{})
                if set(urls)!={"transcript"}:raise Refusal("Use an app with transcript-only media scope.")
                endpoint=wss_url(urls["transcript"],cfg["hosts"])
                async with self.transport(endpoint) as media:
                    still()
                    await send(media,common|{"msg_type":3,"sequence":0,"media_type":8,"media_params":{"transcript":{"content_type":5,"src_language":9,"enable_lid":True}}})
                    r=await read(media,4);still()
                    if (r.get("status_code")!=0 or r.get("protocol_version")!=1 or r.get("payload_encrypted") is True or
                        set(r.get("media_params",{}))!={"transcript"} or r["media_params"]["transcript"].get("content_type")!=5):
                        raise Refusal("Zoom did not confirm the supported transcript-only format.")
                    await send(signaling,{"msg_type":7,"rtms_stream_id":self.stream})
                    still();self.state="waiting"
                    running=[asyncio.create_task(self.loop_signal(signaling)),asyncio.create_task(self.loop_media(media)),asyncio.create_task(self.stop_event.wait())]
                    done,_=await asyncio.wait(running,return_when=asyncio.FIRST_COMPLETED)
                    for t in running:t.cancel()
                    outcomes=await asyncio.gather(*running,return_exceptions=True)
                    if any(isinstance(v,Exception) for v in outcomes):raise Refusal("A Zoom stream disconnected.")
                    if self.stop_reason=="provider":final="ended"
                    elif self.stop_event.is_set():
                        self.lines.clear()
                        if self.scope_ok():
                            try:
                                await send(signaling,{"msg_type":21,"rtms_stream_id":self.stream})
                                response=await asyncio.wait_for(read(signaling,22),3)
                                final="stopped" if response.get("rtms_stream_id")==self.stream and response.get("status_code")==0 else "unknown"
                            except Exception:final="unknown"
                        else:final="unknown"
        except (Exception, asyncio.CancelledError):
            final="unknown" if self.stop_reason else "disconnected"
        finally:
            guard.cancel();await asyncio.gather(guard,return_exceptions=True)
            self.finish(final)
