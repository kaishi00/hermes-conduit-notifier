"""What a self-improvement review changed: the memory, user profile and skill
writes each review of a chat applied, with the file each one landed in
(review_changes.py, hermes-conduit-desktop#1757), for the list under the
review's card in Conduit."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Query, Request, Response

from . import core

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
MAX_SESSION_IDS = 8
# A card opened reads it once; a chat's cards opened one after another stay well under this.
_review_changes_limiter = core._MintLimiter(120, 60.0, message="Too many review reads; try again shortly")


def read_review_changes(session_ids: List[str]) -> Dict[str, Any]:
    module = core._plugin_package_module("review_changes")
    ids = [s.strip()[:module.MAX_ID_CHARS] for s in session_ids if isinstance(s, str) and s.strip()][:MAX_SESSION_IDS]
    return {"reviews": module.ReviewChanges(core._calls_home()).for_sessions(ids)}


@router.get("/review-changes")
async def get_review_changes(request: Request, response: Response, profile: Optional[str] = None,
                             session_id: List[str] = Query(default=[])) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        run = core._limited(_review_changes_limiter, profile, lambda: read_review_changes(session_id))
        return {"ok": True, **(await core._run_scoped(profile, run))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("review-changes", exc, feature="Self-improvement updates")
