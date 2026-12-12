"""Inbox feeds: the streams the user's scripts post reports to (feed_store),
for Conduit's Inbox (its feed list, a feed's reports, read state and each
feed's settings), and the feed listener they post through (feed_listener).

A feed lives only in its profile's feed store, so creating, renaming,
rotating or deleting one writes nothing of Hermes' own and restarts nothing.
The listener runs in this process when this process may (never in a
profile's plugin host) and once a feed exists on the host; a report filed
there sends its push (``feed.report``) by the feed's setting."""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core, self_update

router = core.router
logger = core.logger

NO_STORE = {"Cache-Control": "no-store"}
FEEDS_MAX_BODY_BYTES = 64 * 1024
# The Inbox reads on each open and marks as the user reads.
_feeds_limiter = core._MintLimiter(600, 60.0, message="Too many feed requests; try again shortly")
# How often a home's feeds drop what they keep no longer, when they're read.
PRUNE_EVERY_S = 3600.0
_pruned: Dict[str, float] = {}
_pruned_lock = threading.Lock()


def _modules() -> tuple:
    return core._plugin_package_module("feed_store"), core._plugin_package_module("feed_listener")


def _run(action: Callable[[Any], Any]) -> Any:
    """``action`` on this profile's feed store, its refusals as HTTP statuses."""
    store_module, _ = _modules()
    try:
        return action(store_module.FeedStore(core._calls_home()))
    except store_module.FeedError as exc:
        raise core.TokenError(exc.status, str(exc), code=exc.code)
    except OSError:
        raise core.TokenError(503, "Feeds can't be read or saved on this host right now")
    except sqlite3.DatabaseError:
        logger.warning("conduit_push: feed store unreadable", exc_info=True)
        raise core.TokenError(503, "The feeds on this host can't be read")


# --- Where the listener runs, and for whom ------------------------------------------


def _hermes_root() -> Path:
    """The Hermes root every profile is under (the listener's settings are
    there, one for the host); the home itself on a Hermes without profiles."""
    try:
        from hermes_constants import get_default_hermes_root
    except (ImportError, AttributeError):
        return Path(core._calls_home())
    return Path(get_default_hermes_root())


def _profile_name() -> Optional[str]:
    """The name the listener's URLs give this request's profile: "default"
    for the root, a profile's own name under profiles/. None for a home
    outside both (a HERMES_HOME of its own), which the listener can't reach."""
    try:
        home = Path(core._calls_home()).resolve()
        root = _hermes_root().resolve()
    except OSError:
        return None
    if home == root:
        return "default"
    if home.parent == (root / "profiles") and _listener_module().PROFILE.match(home.name):
        return home.name
    return None


def _listener_module() -> Any:
    return _modules()[1]


def home_for(profile: str) -> Path:
    """Profile ``profile``'s home for the listener: LookupError when Hermes
    has no such profile."""
    try:
        home = Path(_hermes_root()) if profile == "default" else Path(core._profile_dir(profile))
    except Exception as exc:  # noqa: BLE001 — a name Hermes can't place is no profile
        raise LookupError(profile) from exc
    if not home.is_dir():
        raise LookupError(profile)
    return home


def _may_listen() -> bool:
    # A profile's plugin host serves one profile's requests for the
    # dashboard and comes and goes with them: the dashboard's process listens.
    return os.environ.get("HERMES_PLUGIN_HOST_PROCESS") != "1"


def _start_listener() -> Optional[Any]:
    """The host's listener in this process, watching its settings; None
    where this process mustn't run it. Again hands the running one this
    module's callbacks (a reload of the dashboard's files)."""
    if not _may_listen():
        return None
    module = _listener_module()
    listener = module.start(_hermes_root(), home_for, on_report)
    listener.nudge()
    return listener


def _start_watching() -> None:
    """At load, in the dashboard's process: the listener's watch, which
    reads its settings file every RETRY_S and serves while it's on. A feed
    made through a profile's plugin host, which mustn't listen, turns it on
    there, and this process starts serving within RETRY_S."""
    try:
        if _may_listen():
            _start_listener()
    except Exception:  # noqa: BLE001 — the dashboard loads whatever happens here
        logger.warning("conduit_push: the feed listener didn't start", exc_info=True)


# --- The push a report sends ---------------------------------------------------------


def push_level(feed: Dict[str, Any], severity: str) -> Optional[str]:
    """How a feed's new report reaches the phone: None for no push (a muted
    or Off feed, and Badge only, where the Inbox's count says it), else the
    interruption level. A critical report notifies on a Badge only feed too."""
    if feed.get("muted") or feed.get("push") == "off":
        return None
    if feed.get("push") == "time-sensitive":
        return "time-sensitive"
    if feed.get("push") == "notify" or severity == "critical":
        return "active"
    return None


def on_report(profile: str, result: Dict[str, Any]) -> None:
    """A report the listener filed for ``profile``: its push, through that
    profile's pairings, when the feed's setting sends one. Never raises
    into the listener."""
    feed, report = result["feed"], result["report"]
    level = push_level(feed, report["severity"])
    if level is None:
        return
    try:
        with core._profile_scope(profile):
            client = self_update._plugin_client()
            if not client.load_state():
                return
            events = sys.modules[f"{client.__package__}.events"]
            event = events.push_event(
                "feed.report", identifier=events.event_id("feed-report", feed["id"], result["id"]),
                profile=profile, profile_name=self_update._bot_name(client), title=feed["name"],
                body=report["title"], title_label="feed.report", level=level,
                feed={"id": feed["id"], "report": result["id"], "name": feed["name"],
                      "severity": report["severity"]})
            client.enqueue(event)
    except Exception as exc:  # noqa: BLE001 — the report is filed; the Inbox shows it either way
        logger.warning("conduit_push: couldn't send a feed report's push (%s)", type(exc).__name__)


# --- What the routes do ----------------------------------------------------------------


def _shown_feed(feed: Dict[str, Any], profile: Optional[str]) -> Dict[str, Any]:
    """A feed as the Inbox reads it: the path its senders post to (None when
    the listener can't reach this profile)."""
    path = _listener_module().feed_path(profile, feed["id"]) if profile else None
    return {**feed, "path": path}


def _maybe_prune() -> None:
    key = str(core._calls_home())
    now = time.monotonic()
    with _pruned_lock:
        if now - _pruned.get(key, -PRUNE_EVERY_S) < PRUNE_EVERY_S:
            return
        _pruned[key] = now
    try:
        _run(lambda store: store.prune())
    except core.TokenError:
        pass  # read anyway; the next read tries again


def listener_status() -> Dict[str, Any]:
    """The host's listener: its settings, where it binds and whether it
    answers there (``state``: listening, taken by another program, or off)."""
    module = _listener_module()
    settings = module.read_settings(_hermes_root())
    host = module.bind_host(settings["bind"])
    state = module.probe(settings["port"], host) if settings["enabled"] else "off"
    return {**settings, "host": host, "state": state}


def list_feeds() -> Dict[str, Any]:
    _maybe_prune()
    profile = _profile_name()
    feeds = _run(lambda store: store.feeds())
    return {"feeds": [_shown_feed(feed, profile) for feed in feeds], "profile": profile,
            "listener": listener_status()}


def create_feed(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object")
    feed = _run(lambda store: store.create_feed(body.get("name"), group=body.get("group") or "",
                                                 push=body.get("push", "badge")))
    module = _listener_module()
    # The first feed turns the listener on; one the owner turned off stays off
    # (only the owner turns it back on, PUT /feeds/listener).
    try:
        if not module.enabled_chosen(_hermes_root()):
            module.write_settings(_hermes_root(), enabled=True)
    except OSError:
        # The feed is made either way; the answer's listener says it's off.
        logger.warning("conduit_push: couldn't turn the feed listener on", exc_info=True)
    _start_listener()
    return {"feed": _shown_feed(feed, _profile_name()), "listener": listener_status()}


def update_feed(feed_id: str, body: Any) -> Dict[str, Any]:
    feed = _run(lambda store: store.update_feed(feed_id, body))
    return {"feed": _shown_feed(feed, _profile_name())}


def rotate_feed(feed_id: str, body: Any) -> Dict[str, Any]:
    keep_old = isinstance(body, dict) and body.get("keep_old") is True
    feed = _run(lambda store: store.rotate(feed_id, keep_old=keep_old))
    return {"feed": _shown_feed(feed, _profile_name())}


def delete_feed(feed_id: str) -> Dict[str, Any]:
    _run(lambda store: store.delete_feed(feed_id))
    return {"deleted": feed_id}


def _flag(value: Optional[str], name: str) -> bool:
    if value in (None, "", "false", "0"):
        return False
    if value in ("true", "1"):
        return True
    raise core.TokenError(400, f"{name} is true or false")


def list_reports(feed: Optional[str], unread: Optional[str], severity: Optional[str], q: Optional[str],
                 before: Optional[str], limit: Optional[str], unmuted: Optional[str] = None) -> Dict[str, Any]:
    try:
        count = int(limit) if limit not in (None, "") else 50
    except ValueError:
        raise core.TokenError(400, "limit is a number")
    return _run(lambda store: store.reports(feed=feed or None, unread=_flag(unread, "unread"),
                                            severity=severity or None, query=q or None, before=before or None,
                                            limit=count, unmuted=_flag(unmuted, "unmuted")))


def read_report(report_id: str) -> Dict[str, Any]:
    return {"report": _run(lambda store: store.report(report_id))}


def mark_reports(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object")
    return {"changed": _run(lambda store: store.mark(body.get("ids"), body.get("read")))}


def read_all(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object")
    unmuted = body.get("unmuted", False)
    if not isinstance(unmuted, bool):
        raise core.TokenError(400, "unmuted is true or false")
    return {"changed": _run(lambda store: store.mark_all_read(feed=body.get("feed"), up_to=body.get("up_to"),
                                                              unmuted=unmuted))}


def save_listener(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise core.TokenError(400, "Expected a JSON object")
    module, store_module = _listener_module(), _modules()[0]
    changes = {key: body[key] for key in ("port", "bind", "enabled") if key in body}
    if "enabled" in changes and not isinstance(changes["enabled"], bool):
        raise core.TokenError(400, "enabled is true or false")
    try:
        module.write_settings(_hermes_root(), **changes)
    except store_module.FeedError as exc:
        raise core.TokenError(exc.status, str(exc), code=exc.code)
    if module.read_settings(_hermes_root())["enabled"]:
        _start_listener()
    else:
        running = module.running(_hermes_root())
        if running is not None:
            running.nudge()
    return {"listener": listener_status()}


# --- Routes ------------------------------------------------------------------------------


def _refusal(exc: core.TokenError) -> Any:
    if not exc.code:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": str(exc), "code": exc.code}, status_code=exc.status, headers=NO_STORE)


async def _route(request: Request, response: Response, profile: Optional[str],
                 run: Callable[[], Dict[str, Any]]) -> Any:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(_feeds_limiter, profile, run)))}
    except core.TokenError as exc:
        return _refusal(exc)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("feeds", exc, feature="Inbox feeds")


@router.get("/feeds")
async def get_feeds(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    return await _route(request, response, profile, list_feeds)


@router.post("/feeds")
async def post_feed(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    body = await core._read_json_body(request, FEEDS_MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: create_feed(body))


@router.get("/feeds/listener")
async def get_feed_listener(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    return await _route(request, response, profile, listener_status)


@router.put("/feeds/listener")
async def put_feed_listener(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    # One listener for the host, every profile's feeds: the dashboard's owner sets it.
    self_update._owner_only(request, "The feed listener's settings")
    body = await core._read_json_body(request, FEEDS_MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: save_listener(body))


@router.get("/feeds/reports")
async def get_feed_reports(request: Request, response: Response, profile: Optional[str] = None,
                           feed: Optional[str] = None, unread: Optional[str] = None, severity: Optional[str] = None,
                           q: Optional[str] = None, before: Optional[str] = None,
                           limit: Optional[str] = None, unmuted: Optional[str] = None) -> Any:
    return await _route(request, response, profile,
                        lambda: list_reports(feed, unread, severity, q, before, limit, unmuted))


@router.post("/feeds/reports/mark")
async def post_feed_reports_mark(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    body = await core._read_json_body(request, FEEDS_MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: mark_reports(body))


@router.post("/feeds/reports/read-all")
async def post_feed_reports_read_all(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    body = await core._read_json_body(request, FEEDS_MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: read_all(body))


@router.get("/feeds/reports/{report_id}")
async def get_feed_report(report_id: str, request: Request, response: Response,
                          profile: Optional[str] = None) -> Any:
    return await _route(request, response, profile, lambda: read_report(report_id))


@router.patch("/feeds/{feed_id}")
async def patch_feed(feed_id: str, request: Request, response: Response, profile: Optional[str] = None) -> Any:
    body = await core._read_json_body(request, FEEDS_MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: update_feed(feed_id, body))


@router.post("/feeds/{feed_id}/rotate")
async def post_feed_rotate(feed_id: str, request: Request, response: Response, profile: Optional[str] = None) -> Any:
    body = await core._read_json_body(request, FEEDS_MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: rotate_feed(feed_id, body))


@router.delete("/feeds/{feed_id}")
async def delete_feed_route(feed_id: str, request: Request, response: Response,
                            profile: Optional[str] = None) -> Any:
    return await _route(request, response, profile, lambda: delete_feed(feed_id))


_start_watching()
