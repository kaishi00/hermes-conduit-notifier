"""The project pinboard: notes, files and links pinned to a project's folder."""

from __future__ import annotations

import asyncio
import base64
import binascii
import importlib.util
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core, workspace

logger = core.logger
router = core.router


# /project-pins (project_pins.py in the plugin's folder): what a project's
# chats draw on, kept in <folder>/.conduit/pinned/ and shared by every
# profile and app working in that folder. GET ?folder= lists the items, the
# one pinned last first, a note with its text; POST /project-pins/add pins a
# note ({"kind": "note", "title", "text"}), a link ({"kind": "link", "url",
# "title", "line"}) or a file ({"kind": "file", "name", "data": base64,
# "title", "line"}); /edit changes one by id (title, line, a note's text, a
# link's url; expected_updated_at refuses a change made meanwhile with 409);
# /remove takes one off and deletes its note or file. The folder is checked as
# the Folder tab checks a root (workspace.LocalWorkspace.root: a hosted or
# locked install's one folder, no folder of keys). A profile whose files are
# on its SSH machine has no pinboard yet; Home (the host's home folder) has
# none.

PROJECT_PINS_LIMIT = 60
PROJECT_PINS_WINDOW_S = 60.0
PROJECT_PINS_TIMEOUT_S = 30.0
# A pinned file's base64 (25 MB) and the rest of the body.
PROJECT_PINS_MAX_BODY_BYTES = 36 * 1024 * 1024
_limiter = core._MintLimiter(PROJECT_PINS_LIMIT, PROJECT_PINS_WINDOW_S,
                             message="Too many pinboard requests; try again shortly")
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="conduit-project-pins")
_module: Any = None
_module_lock = threading.Lock()
_NO_STORE = {"Cache-Control": "no-store"}


def _pins() -> Any:
    """project_pins.py in the plugin's folder, loaded once."""
    global _module
    with _module_lock:
        if _module is None:
            path = os.path.join(core._plugin_root(), "project_pins.py")
            spec = importlib.util.spec_from_file_location("conduit_push_dashboard_project_pins", path)
            if spec is None or spec.loader is None or not os.path.isfile(path):
                raise core.TokenError(501, "This plugin install is missing project_pins.py; update the plugin")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _module = module
        return _module


def _board(profile: Optional[str], folder: Any) -> Any:
    """The pinboard of ``folder`` as this host keeps it, once the folder is
    one the Folder tab would open."""
    module = _pins()
    files = workspace._workspace_files()
    backend = workspace._workspace(profile)
    if not isinstance(backend, files.LocalWorkspace):
        raise core.TokenError(501, "Pinned items need the project's files on the Hermes host; "
                                   "this profile's are on its SSH machine")
    real = backend.root(folder)
    home = os.path.realpath(os.path.expanduser("~"))
    if real == home or os.path.dirname(real) == real:
        raise core.TokenError(400, "Pin to a project with a folder of its own")
    # A hosted or locked install keeps repositories' own folders out of reach.
    locked = workspace._managed_boundary() is not None
    return module.Pinboard(real, git_exclude=not locked)


async def _call(profile: Optional[str], op: Callable[[Any], Dict[str, Any]], folder: Any, name: str,
                limited: bool = False) -> Dict[str, Any]:
    if not limited:
        await core._scoped_acquire(_limiter, profile)

    def job() -> Dict[str, Any]:
        return op(_board(profile, folder))

    try:
        result = await asyncio.wait_for(core._run_scoped(profile, job, _executor), timeout=PROJECT_PINS_TIMEOUT_S)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **_NO_STORE}
        raise
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=_NO_STORE)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="That took too long; reload the pinboard before trying again",
                            headers=_NO_STORE)
    except Exception as exc:
        for error in (getattr(_module, "PinError", None), getattr(workspace._workspace_module, "WorkspaceError", None)):
            if error is not None and isinstance(exc, error):
                raise HTTPException(status_code=exc.status, detail=str(exc), headers=_NO_STORE)
        raise core._unexpected(name, exc, feature="Project pinboard")
    return {"ok": True, **result}


@router.get("/project-pins")
async def get_project_pins(response: Response, folder: str, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _call(profile, lambda board: board.view(), folder, "list")


@router.post("/project-pins/{action}")
async def post_project_pins(action: str, request: Request, response: Response,
                            profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if action not in {"add", "edit", "remove"}:
        raise HTTPException(status_code=404, detail="Not found", headers=_NO_STORE)
    # Counted before the body is read, so a flood of large bodies is turned
    # away before any of it is buffered.
    await core._scoped_acquire(_limiter, profile)
    body = await core._read_json_body(request, PROJECT_PINS_MAX_BODY_BYTES)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be an object", headers=_NO_STORE)
    folder = body.get("folder")
    if not isinstance(folder, str) or not folder.strip():
        raise HTTPException(status_code=400, detail="folder is required", headers=_NO_STORE)
    if action == "add":
        data = None
        if body.get("kind") == "file":
            encoded = body.get("data")
            if not isinstance(encoded, str):
                raise HTTPException(status_code=400, detail="data is required", headers=_NO_STORE)
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise HTTPException(status_code=400, detail="data must be base64", headers=_NO_STORE)
            name = body.get("name")
            if isinstance(name, str) and workspace._secret_path(name.strip()):
                raise HTTPException(status_code=403, detail="Conduit doesn't pin files that hold keys or passwords",
                                    headers=_NO_STORE)
        fields = {key: value for key, value in body.items() if key != "data"}
        op = lambda board: board.add(fields, data)
    elif action == "edit":
        op = lambda board: board.edit(body)
    else:
        op = lambda board: board.remove(body)
    return await _call(profile, op, folder, action, limited=True)
