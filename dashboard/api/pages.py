"""Pages: the HTML documents Hermes published with conduit_page_publish (page_store),
for Conduit's Pages list, its viewer and a page's window.hermes.storage."""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
# A page's HTML runs in a sandbox of its own when opened straight from this
# route in a browser: scripts run, but never as the dashboard's origin, so
# they can't reach its routes with the user's sign-in. Conduit loads the HTML
# it read into its own viewer.
HTML_HEADERS = {
    **NO_STORE,
    "Content-Security-Policy": "sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads",
    "X-Content-Type-Options": "nosniff",
}
# A data write's body: the value, up to the page's whole data allowance, and its wrapper.
PAGE_DATA_MAX_BODY_BYTES = 256 * 1024 + 1024
# A tracker or a checklist writes on each tap.
_pages_limiter = core._MintLimiter(600, 60.0, message="Too many page requests; try again shortly")


def _store() -> Any:
    module = core._plugin_package_module("page_store")
    return module, module.PageStore(core._calls_home())


def _run(action: Callable[[Any], Any]) -> Any:
    """``action`` on the profile's page store, its refusals as HTTP statuses."""
    module, store = _store()
    try:
        return action(store)
    except module.PageError as exc:
        status = {"not_found": 404, "too_large": 413, "too_many": 413, "full": 413}.get(exc.code, 400)
        raise core.TokenError(status, str(exc), code=exc.code)
    except OSError:
        raise core.TokenError(503, "Pages can't be read or saved on this host right now")


def list_pages() -> Dict[str, Any]:
    return {"pages": _run(lambda store: store.pages())}


def read_page(page_id: str) -> Dict[str, Any]:
    return {"page": _run(lambda store: store.page(page_id))}


def page_html(page_id: str, version: Optional[str]) -> tuple:
    number = None
    if version is not None:
        try:
            number = int(version)
        except ValueError:
            raise core.TokenError(400, "v is a version number")
    return _run(lambda store: store.html(page_id, number))


def delete_page(page_id: str) -> Dict[str, Any]:
    _run(lambda store: store.delete(page_id))
    return {"deleted": page_id}


def page_data(page_id: str) -> Dict[str, Any]:
    return {"data": _run(lambda store: store.data(page_id))}


def save_page_data(page_id: str, key: str, body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict) or "value" not in body:
        raise core.TokenError(400, "Expected a JSON object with the key's value: {\"value\": …}")
    _run(lambda store: store.set_data(page_id, key, body["value"]))
    return {"key": key, "value": body["value"]}


def remove_page_data(page_id: str, key: str) -> Dict[str, Any]:
    return {"key": key, "removed": _run(lambda store: store.remove_data(page_id, key))}


async def _scoped(request: Request, profile: Optional[str], run: Callable[[], Any]) -> Any:
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return await core._run_scoped(profile, core._limited(_pages_limiter, profile, run))
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("pages", exc, feature="Pages")


async def _route(request: Request, profile: Optional[str], run: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    return {"ok": True, **(await _scoped(request, profile, run))}


@router.get("/pages")
async def get_pages(request: Request, response: Response, profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _route(request, profile, list_pages)


@router.get("/pages/{page_id}")
async def get_page(page_id: str, request: Request, response: Response,
                   profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _route(request, profile, lambda: read_page(page_id))


@router.get("/pages/{page_id}/html")
async def get_page_html(page_id: str, request: Request, v: Optional[str] = None,
                        profile: Optional[str] = None) -> Response:
    html, number = await _scoped(request, profile, lambda: page_html(page_id, v))
    return Response(content=html, media_type="text/html; charset=utf-8",
                    headers={**HTML_HEADERS, "X-Conduit-Page-Version": str(number)})


@router.delete("/pages/{page_id}")
async def delete_page_route(page_id: str, request: Request, response: Response,
                            profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _route(request, profile, lambda: delete_page(page_id))


@router.get("/pages/{page_id}/data")
async def get_page_data(page_id: str, request: Request, response: Response,
                        profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _route(request, profile, lambda: page_data(page_id))


@router.put("/pages/{page_id}/data/{key}")
async def put_page_data(page_id: str, key: str, request: Request, response: Response,
                        profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    body = await core._read_json_body(request, PAGE_DATA_MAX_BODY_BYTES)
    return await _route(request, profile, lambda: save_page_data(page_id, key, body))


@router.delete("/pages/{page_id}/data/{key}")
async def delete_page_data(page_id: str, key: str, request: Request, response: Response,
                           profile: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await _route(request, profile, lambda: remove_page_data(page_id, key))
