"""Owner-only local bridge. Never a publicly exposed Zoom webhook."""
import os
import time
from pathlib import Path
from fastapi import HTTPException, Request, Response
from . import core,link_status

router=core.router
_boot_ms=int(time.time()*1000)
_session=None
_root=None
NO_STORE={"Cache-Control":"no-store"}

def _owner(request):
    core._owner_only(request,"Zoom RTMS transcripts")
    if list(request.query_params.multi_items()) not in ([],[("profile","default")]) or Path(core._calls_home()).resolve()!=Path(link_status._host_root()).resolve():
        raise HTTPException(403,"Use the default owner dashboard.",headers=NO_STORE)

def _session_for():
    global _session,_root
    m=core._plugin_package_module("zoom_rtms")
    cfg=lambda:m.config(os.environ)
    root=Path(link_status._host_root()).resolve()
    if not cfg():
        if _session and _session.stop_event:
            _session.stop_reason="revoked";_session.stop_event.set();_session.lines.clear()
        return m,None
    if _root is not None and _root!=root:
        raise HTTPException(409,"The host changed. Restart the configured viewer before accepting a new event.",headers=NO_STORE)
    if _session is None:
        _session=m.Session(cfg,boot_ms=_boot_ms);_root=root
    return m,_session

def _error(m,e):
    if isinstance(e,m.Refusal):
        raise HTTPException(e.status,str(e),headers=NO_STORE) from None
    raise HTTPException(503,"Zoom transcript control is unavailable.",headers=NO_STORE) from None

@router.get("/zoom-rtms")
async def zoom_rtms_status(request:Request,response:Response):
    _owner(request);response.headers.update(NO_STORE)
    m=core._plugin_package_module("zoom_rtms")
    try:
        m,s=_session_for()
        return s.public() if s else {"enabled":False}
    except Exception as e:_error(m,e)

@router.post("/zoom-rtms/event")
async def zoom_rtms_event(request:Request,response:Response):
    # A separately deployed, authenticated ingress may relay exact original
    # signed bytes and headers here; we do not expose an anonymous callback.
    _owner(request);response.headers.update(NO_STORE)
    if request.headers.get("x-conduit-zoom-intent")!="relay":
        raise HTTPException(403,"Owner-authorized webhook relay required.",headers=NO_STORE)
    m=core._plugin_package_module("zoom_rtms")
    try:
        m,s=_session_for()
        if not s:raise m.Refusal("Disabled.",409)
        raw=bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw)>16384:raise m.Refusal("Webhook exceeds the size limit.",413)
        s.event(bytes(raw),request.headers.get("x-zm-request-timestamp"),request.headers.get("x-zm-signature"))
        return {"accepted":True} # never returns meeting text to the relay
    except Exception as e:_error(m,e)

@router.post("/zoom-rtms/control/{action}")
async def zoom_rtms_control(action:str,request:Request,response:Response):
    _owner(request);response.headers.update(NO_STORE)
    if action not in ("approve","pulse","stop") or request.headers.get("x-conduit-zoom-intent")!="owner" or request.headers.get("content-type","").split(";")[0]!="application/json":
        raise HTTPException(400,"Use the owner’s approved Zoom controls.",headers=NO_STORE)
    data=await core._read_json_body(request,2048)
    m=core._plugin_package_module("zoom_rtms")
    try:
        m,s=_session_for()
        if not s:raise m.Refusal("Disabled.",409)
        if not isinstance(data,dict) or set(data)!=( {"review","consent"} if action=="approve" else {"review"}):
            raise m.Refusal("Invalid stream review.")
        if action=="approve":s.approve(data["review"],data["consent"])
        elif action=="pulse":s.pulse(data["review"])
        else:s.stop(data["review"])
        return s.public()
    except Exception as e:_error(m,e)
