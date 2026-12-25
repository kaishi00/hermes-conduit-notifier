"""Dictation words: the names and terms, and the corrections, Hermes' speech to
text and Conduit's dictation and calls expect (dictation_vocabulary), one list
per Hermes for every Conduit (hermes-conduit issue 4858)."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import capabilities, core, self_update

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
DICTATION_MAX_BODY_BYTES = 256 * 1024
_dictation_limiter = core._MintLimiter(120, 60.0, message="Too many dictation word changes; try again shortly")
_dictation_read_limiter = core._MintLimiter(120, 60.0, message="Too many dictation word reads; try again shortly")


def _store() -> Any:
    module = core._plugin_package_module("dictation_vocabulary")
    return module, module.VocabularyStore(module.root_home(core._calls_home()))


def _identity_fields() -> Dict[str, Any]:
    hermes = capabilities.hermes_id()
    return {"hermes_id": hermes, "edits": True} if hermes else {}


def read_vocabulary() -> Dict[str, Any]:
    _, store = _store()
    try:
        return {"vocabulary": store.view(strict=True)}
    except OSError:
        raise core.TokenError(503, "The dictation words can't be read right now")


def save_vocabulary(body: Any) -> Dict[str, Any]:
    module, store = _store()
    try:
        return {"vocabulary": store.replace(body)}
    except module.VocabularyError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "The dictation words can't be saved right now")


def learn_correction(body: Any) -> Dict[str, Any]:
    module, store = _store()
    try:
        return {"vocabulary": store.learn(body)}
    except module.VocabularyError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "The correction can't be saved right now")


def edit_vocabulary(body: Any) -> Dict[str, Any]:
    module, store = _store()
    try:
        return {"vocabulary": store.edit(body, capabilities.hermes_id())}
    except module.VocabularyIdentityError as exc:
        raise core.TokenError(409, str(exc))
    except module.VocabularyError as exc:
        raise core.TokenError(400, str(exc))
    except OSError:
        raise core.TokenError(503, "The dictation words can't be saved right now")


async def _route(request: Request, profile: Optional[str], run: Any, limiter: Any = None) -> Dict[str, Any]:
    self_update._owner_only(request, "The dictation list")
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(limiter or _dictation_limiter, profile, run)))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("dictation-vocabulary", exc, feature="Dictation words")


@router.get("/dictation/vocabulary")
async def get_dictation_vocabulary(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    result = await _route(request, profile, read_vocabulary, _dictation_read_limiter)
    result.update(_identity_fields())
    return result


@router.put("/dictation/vocabulary")
async def put_dictation_vocabulary(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, DICTATION_MAX_BODY_BYTES)
    return await _route(request, profile, lambda: save_vocabulary(body))


@router.post("/dictation/vocabulary/edits")
async def post_dictation_vocabulary_edits(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, DICTATION_MAX_BODY_BYTES)
    result = await _route(request, profile, lambda: edit_vocabulary(body))
    result.update(_identity_fields())
    return result


@router.post("/dictation/corrections")
async def post_dictation_correction(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, DICTATION_MAX_BODY_BYTES)
    return await _route(request, profile, lambda: learn_correction(body))
