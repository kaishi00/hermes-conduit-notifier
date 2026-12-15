"""Pets: the line a bot said through its pet (Hermes' pets, petdex) with
``conduit_pet_say``, for Conduit's pet bubble (pets stage 2, Eric
2026-12-14). The tool keeps the newest line in the profile's
conduit-pet-said.json (pet_say.py in the plugin's folder); this reads it.
"""

from __future__ import annotations

import importlib.util
import os
import threading
from typing import Any, Dict, Optional

from fastapi import HTTPException, Response

from . import core

router = core.router

# Its own bucket: an app reads it every few seconds for each pet it shows.
PET_SAID_LIMIT = 240
PET_SAID_WINDOW_S = 60.0
_pet_said_limiter = core._MintLimiter(PET_SAID_LIMIT, PET_SAID_WINDOW_S,
                                      message="Too many pet reads; try again shortly")

_module: Any = None
_module_lock = threading.Lock()


def _pet_say() -> Any:
    """pet_say.py in the plugin's folder, loaded once."""
    global _module
    with _module_lock:
        if _module is None:
            path = os.path.join(core._plugin_root(), "pet_say.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_pet_say", path)
            if not os.path.isfile(path) or spec is None or spec.loader is None:
                # 501, as core's loader answers, so Conduit asks for a plugin update.
                raise core.TokenError(501, "This plugin install is missing pet_say.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _module = module
        return _module


def pet_said() -> Dict[str, Any]:
    return {"said": _pet_say().read(core._calls_home())}


@router.get("/pet-said")
async def get_pet_said(response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    """``said``: the line the profile's bot said through its pet while it shows, with its ``id``,
    ``text``, ``tone`` (info, wait, error or success, when it has one), ``at`` and ``until`` (Unix
    seconds); null when there's none."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(_pet_said_limiter, profile, pet_said)))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        raise core._unexpected("pet line", exc, feature="Pets")
