"""Download one administrator-approved transcript to the default dashboard owner."""
from __future__ import annotations
import os
from pathlib import Path
from fastapi import HTTPException, Request, Response
from . import core, link_status

router=core.router
_limiter=core._MintLimiter(8,60.0,message="Too many transcript requests; wait a moment")
NO_STORE={"Cache-Control":"no-store"}

def _owner(request):
    core._owner_only(request,"Meeting transcript export")
    if list(request.query_params.multi_items()) not in ([], [("profile","default")]):
        raise HTTPException(403,"Use the default owner dashboard.",headers=NO_STORE)

def _operation(body=None):
    module=core._plugin_package_module("teams_transcript")
    root=Path(link_status._host_root()).resolve()
    try:
        if os.environ.get("CONDUIT_TEAMS_TRANSCRIPT_ENABLED")!="1":
            if body is None:return {"enabled":False}
            raise module.Refusal("Transcript export is not enabled on this host.",409)
        if Path(core._calls_home()).resolve()!=root:
            raise module.Refusal("Use the default owner dashboard.",403)
        cfg=module.Config(os.environ)
        if body is None:return cfg.choices(root)
        def recheck():
            if os.environ.get("CONDUIT_TEAMS_TRANSCRIPT_ENABLED")!="1":
                raise module.Refusal("This transcript authorization was removed.",403)
            return module.Config(os.environ)
        return module.retrieve(cfg,root,body,recheck=recheck)
    except module.Refusal as e:
        raise HTTPException(e.status,str(e),headers=NO_STORE) from None

@router.get("/teams-transcript")
async def get_teams_transcript(request:Request,response:Response):
    _owner(request);response.headers.update(NO_STORE)
    return await core._run_scoped(None,_operation)

@router.post("/teams-transcript/export")
async def export_teams_transcript(request:Request,response:Response):
    _owner(request);response.headers.update(NO_STORE)
    if (request.headers.get("x-conduit-transcript-intent")!="export" or
        request.headers.get("content-type","").split(";")[0].strip().lower()!="application/json"):
        raise HTTPException(400,"Review the transcript using its owner controls.",headers=NO_STORE)
    body=await core._read_json_body(request,2048)
    # JSON null must never act as the GET/configuration route.
    if not isinstance(body,dict):
        raise HTTPException(400,"Select an approved transcript.",headers=NO_STORE)
    try:
        return await core._run_scoped(None,core._limited(_limiter,None,lambda:_operation(body)))
    except core.TokenError as e:
        raise HTTPException(e.status,str(e),headers=NO_STORE) from None
