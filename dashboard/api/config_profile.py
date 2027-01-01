"""Provider Configuration Profile: defaults, enforced settings and client
version observability.
"""

from __future__ import annotations

import importlib.util
import os
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core

router = core.router

CONFIG_PROFILE_GET_LIMIT = 60
CONFIG_PROFILE_REPORT_LIMIT = 30
CONFIG_PROFILE_WINDOW_S = 60.0
CONFIG_PROFILE_REPORT_MAX_BYTES = 64 * 1024

_get_limiter = core._MintLimiter(
    CONFIG_PROFILE_GET_LIMIT,
    CONFIG_PROFILE_WINDOW_S,
    message="Too many configuration profile reads; try again shortly",
)
_report_limiter = core._MintLimiter(
    CONFIG_PROFILE_REPORT_LIMIT,
    CONFIG_PROFILE_WINDOW_S,
    message="Too many configuration profile reports; try again shortly",
)
_store_module: Any = None


def _store() -> Any:
    """config_profile_store.py in the plugin's folder, loaded once."""
    global _store_module
    with core._calls_store_lock:
        if _store_module is None:
            path = os.path.join(core._plugin_root(), "config_profile_store.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_config_profile_store", path)
            if spec is None or spec.loader is None:
                raise core.TokenError(501, "This plugin install is missing config_profile_store.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _store_module = module
        return _store_module


def _read_profile() -> Dict[str, Any]:
    module = _store()
    profile = module.load_provider_profile(core._calls_home())
    if profile is None:
        return {"ok": True, "configured": False, "profile": None}
    return {"ok": True, "configured": True, "profile": profile}


def _record_report(body: Any, header_platform: Optional[str]) -> Dict[str, Any]:
    module = _store()
    home = core._calls_home()
    active = module.load_provider_profile(home)
    try:
        recorded = module.ConfigProfileStore(home).record_report(
            body,
            active_profile=active,
            header_platform=header_platform,
        )
    except module.ConfigProfileError as exc:
        raise core.TokenError(400, str(exc))
    return {"ok": True, **recorded}


def _read_status() -> Dict[str, Any]:
    module = _store()
    home = core._calls_home()
    active = module.load_provider_profile(home)
    return {"ok": True, **module.ConfigProfileStore(home).status_snapshot(active)}


@router.get("/config-profile")
async def get_config_profile(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await core._run_scoped(
            profile,
            core._limited(_get_limiter, profile, _read_profile),
        )
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("config-profile", exc, feature="Configuration profile")


@router.post("/config-profile/report")
async def post_config_profile_report(
    request: Request,
    response: Response,
    profile: Optional[str] = None,
) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, CONFIG_PROFILE_REPORT_MAX_BYTES)
    header_platform = request.headers.get("x-conduit-platform")
    try:
        return await core._run_scoped(
            profile,
            core._limited(_report_limiter, profile, lambda: _record_report(body, header_platform)),
        )
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("config-profile-report", exc, feature="Configuration profile report")


@router.get("/config-profile/status")
async def get_config_profile_status(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await core._run_scoped(
            profile,
            core._limited(_get_limiter, profile, _read_status),
        )
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("config-profile-status", exc, feature="Configuration profile status")
