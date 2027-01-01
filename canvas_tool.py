"""Hermes ``conduit_canvas`` tool, dual-model steering bridge, and vision inspect middleware.

Exposes one compact tool (``conduit_canvas``) to Hermes (and identically to Mode 2
Live Voice models via ``canvas/canvas-schema.json``) so both models can concurrently
sketch, enrich, navigate, snapshot, undo/redo, and export a shared live vector canvas.

Dual-model steering:
- When ``actor="live"`` commits while Hermes has an active turn on the canvas's
  session, ``steer_hermes_on_live_commit`` delivers a coalesced ``session.steer``
  note via ``work_broker.Broker.send(..., how="add")`` (never interrupting tools).
- When ``auto_enrich=True`` and Hermes is idle, a debounced hidden turn
  (``display_kind="hidden"``) invites Hermes to enrich newly sketched nodes in
  the background.
- When ``actor="hermes"`` commits, registered live voice sessions receive the
  digest through ``_LocalLiveOwnModel.queue_steer`` (flushed cleanly on tool
  output or ``response.done``).
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from hermes_constants import get_hermes_home

from . import browser_look, canvas_context, canvas_store, conduit_here, page_store, turn_surface

logger = logging.getLogger("hermes.plugins.conduit_push")

TOOLSET = "conduit"
TOOL_NAME = "conduit_canvas"
SCHEMA_PATH = Path(__file__).resolve().parent / "canvas" / "canvas-schema.json"
INSPECT_QUESTION = (
    "Inspect this rendered Conduit Canvas diagram for visual clarity, layout balance, "
    "label legibility, overlapping edges, and color contrast. Suggest concise improvements."
)

# Live-session steering hooks keyed by (profile_home_str, session_id) -> callable(digest: str)
_LIVE_HOOKS_LOCK = threading.Lock()
_LIVE_STEER_HOOKS: Dict[tuple[str, str], Callable[[str], None]] = {}

# Debounce timers for optional background auto-enrich when Hermes is idle
_ENRICH_LOCK = threading.Lock()
_ENRICH_TIMERS: Dict[str, threading.Timer] = {}
AUTO_ENRICH_DEBOUNCE_S = 2.5


def load_tool_schema() -> Dict[str, Any]:
    data = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return data["tool"]


def register_live_steer_hook(home: Path | str, session_id: str, callback: Callable[[str], None]) -> Callable[[], None]:
    """Register a callback invoked whenever Hermes commits to a canvas bound to ``session_id``."""
    if not isinstance(session_id, str) or not session_id.strip():
        return lambda: None
    key = (str(Path(home)), session_id)
    with _LIVE_HOOKS_LOCK:
        _LIVE_STEER_HOOKS[key] = callback

    def _unregister() -> None:
        with _LIVE_HOOKS_LOCK:
            if _LIVE_STEER_HOOKS.get(key) is callback:
                _LIVE_STEER_HOOKS.pop(key, None)

    return _unregister


def notify_live_of_hermes_commit(home: Path | str, session_id: str, digest: str) -> bool:
    """Deliver a coalesced Hermes canvas commit digest to an active live voice session."""
    if not digest or not isinstance(session_id, str) or not session_id.strip():
        return False
    with _LIVE_HOOKS_LOCK:
        cb = _LIVE_STEER_HOOKS.get((str(Path(home)), session_id))
    if cb is None:
        return False
    try:
        cb(digest)
        return True
    except Exception:
        logger.debug("conduit_push: live canvas steer callback failed", exc_info=True)
        return False


def steer_hermes_on_live_commit(
    home: Path | str,
    session_id: str,
    canvas_id: str,
    digest: str,
    *,
    auto_enrich: bool = False,
    enqueue=None,
) -> Optional[str]:
    """Steer an active Hermes turn with a live-model canvas commit, or schedule optional
    background auto-enrich when Hermes is idle and ``auto_enrich`` is enabled."""
    if not session_id or not digest:
        return None
    try:
        from . import work_broker
        broker = work_broker.Broker(home)
        live = broker.live(session_id)
        running = bool(live and live[1].get("running"))
        if running:
            outcome, _ = broker.send(session_id, digest, how="add")
            return outcome
    except Exception:
        logger.debug("conduit_push: canvas steer into Hermes skipped", exc_info=True)
        return None

    if auto_enrich and enqueue:
        _schedule_auto_enrich(Path(home), session_id, canvas_id, digest, enqueue)
        return "auto_enrich_scheduled"
    return None


def _schedule_auto_enrich(home: Path, session_id: str, canvas_id: str, digest: str, enqueue) -> None:
    key = f"{home}|{session_id}|{canvas_id}"

    def _fire() -> None:
        with _ENRICH_LOCK:
            if _ENRICH_TIMERS.get(key) is not timer:
                return
            _ENRICH_TIMERS.pop(key)
        try:
            store = canvas_store.CanvasStore(home)
            doc = canvas_context.selected(store, session_id) or {}
            if doc.get("id") != canvas_id or not doc.get("auto_enrich"):
                return
            prompt = (
                f"{digest}\n"
                f"Auto-enrich is enabled on canvas '{canvas_id}'. In the background, inspect any newly "
                "sketched nodes that lack structured `info` details, gather relevant facts from the workspace "
                "or tools if available, and commit a `patch_info` update with `conduit_canvas`."
            )
            enqueue(prompt)
        except Exception:
            logger.debug("conduit_push: canvas auto-enrich dispatch skipped", exc_info=True)

    with _ENRICH_LOCK:
        old = _ENRICH_TIMERS.pop(key, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(AUTO_ENRICH_DEBOUNCE_S, _fire)
        timer.daemon = True
        _ENRICH_TIMERS[key] = timer
        timer.start()


def available() -> bool:
    """Only expose conduit_canvas while a Conduit client uses this profile."""
    return conduit_here.available()


def is_inspect(tool_name: Any, args: Any) -> bool:
    return (
        tool_name == TOOL_NAME
        and isinstance(args, dict)
        and str(args.get("action") or "").strip().lower() == "export"
        and bool(args.get("inspect"))
    )


def _export_canvas(store: canvas_store.CanvasStore, canvas_id: str, export_as: str,
                   inspect: bool, session_id: str) -> Dict[str, Any]:
    view = store.get_canvas(canvas_id)
    if export_as == "svg":
        svg = store.export_svg(canvas_id)
        out_dir = store.home / "images"
        out_dir.mkdir(parents=True, exist_ok=True)
        svg_path = out_dir / f"canvas-{canvas_id}-rev{view['rev']}.svg"
        svg_path.write_text(svg, encoding="utf-8")
        return {"ok": True, "canvas_id": canvas_id, "rev": view["rev"], "format": "svg", "path": str(svg_path)}

    if export_as == "live_page":
        html = store.export_live_page_html(canvas_id)
        ps = page_store.PageStore(store.home)
        meta = ps.publish(
            view["title"],
            html,
            description=f"Interactive Conduit Canvas ({len(view['nodes'])} nodes, rev {view['rev']})",
            note=f"Canvas rev {view['rev']}",
            session_id=session_id,
        )
        return {
            "ok": True,
            "canvas_id": canvas_id,
            "rev": view["rev"],
            "format": "live_page",
            "page_id": meta["id"],
            "directive": page_store.directive(meta["id"]),
        }

    # png or live_card
    raster = store.raster_at(canvas_id, view["rev"])
    if raster is None:
        # Headless fallback: write SVG so the agent always gets an artifact path
        svg = store.export_svg(canvas_id)
        out_dir = store.home / "images"
        out_dir.mkdir(parents=True, exist_ok=True)
        svg_path = out_dir / f"canvas-{canvas_id}-rev{view['rev']}.svg"
        svg_path.write_text(svg, encoding="utf-8")
        return {
            "ok": True,
            "canvas_id": canvas_id,
            "rev": view["rev"],
            "format": export_as,
            "svg_path": str(svg_path),
            "note": "No client PNG raster uploaded yet; saved standalone SVG fallback. Ask Conduit client to upload /canvas/{id}/raster for PNG vision inspect.",
        }

    result: Dict[str, Any] = {
        "ok": True,
        "canvas_id": canvas_id,
        "rev": view["rev"],
        "format": export_as,
        "path": str(raster),
        "media": f"MEDIA:{raster}",
    }
    if export_as == "live_card":
        result["live_name"] = f"canvas-{canvas_id}"
        result["hint"] = (
            f"Show this raster on a scrubbable Conduit Live Card with conduit_show using "
            f"live='canvas-{canvas_id}' and media path '{raster}'."
        )
    if inspect:
        b64 = base64.b64encode(raster.read_bytes()).decode("ascii")
        result["screenshot"] = f"data:image/png;base64,{b64}"
        result["title"] = view["title"]
        result["url"] = f"canvas://{canvas_id}?rev={view['rev']}"
    return result


def handle_tool(args: Dict[str, Any], *, session_id: str = "", actor: str = "hermes",
                home: Optional[Path | str] = None) -> str:
    result = _execute(args, session_id=session_id, actor=actor, home=home)
    if actor == "hermes" and session_id and str(args.get("action")).strip().lower() in (
            "open", "commit", "viewport", "restore", "undo", "redo", "snapshot"):
        value = json.loads(result)
        if value.get("ok") and value.get("canvas_id"):
            try:
                canvas_context.select(canvas_store.CanvasStore(home or get_hermes_home()),
                                      session_id, value["canvas_id"], present=True,
                                      handoff=str(args.get("action")).strip().lower() == "snapshot")
            except (OSError, canvas_store.CanvasError):
                logger.warning("Could not present canvas in chat", exc_info=True)
    return result


def _execute(args: Dict[str, Any], *, session_id: str = "", actor: str = "hermes",
                home: Optional[Path | str] = None) -> str:
    store = canvas_store.CanvasStore(home or get_hermes_home())
    action = str(args.get("action") or "").strip().lower()
    cid = str(args.get("canvas_id") or "").strip()

    try:
        if action == "assets":
            return json.dumps({"ok": True, "assets": store.assets()})
        if action == "import_image":
            return json.dumps({"ok": True, **store.import_image(str(args.get("filename") or ""))})
        if action == "list":
            return json.dumps({"ok": True, "canvases": store.list_canvases()}, ensure_ascii=False)

        if action == "open":
            view = store.open_canvas(
                title=str(args.get("title") or "Untitled Canvas"),
                layout=str(args.get("layout") or "LR"),
                theme=str(args.get("theme") or "technical"),
                session_id=session_id,
                auto_enrich=bool(args.get("auto_enrich", False)),
                actor=actor,
                canvas_id=cid or None,
            )
            return json.dumps({
                "ok": True,
                "canvas_id": view["id"],
                "rev": view["rev"],
                "directive": canvas_store.directive(view["id"]),
                "canvas": canvas_store.model_view(view),
            }, ensure_ascii=False)

        if not cid:
            cid = (canvas_context.selected(store, session_id) or {}).get("id") or store.active_for_session(session_id) or ""
        if not cid:
            return json.dumps({"ok": False, "error": "No canvas_id given and no active canvas in this chat. Call action='open' first."}, ensure_ascii=False)

        if action == "read":
            doc = store.get_canvas(cid)
            view = canvas_context.viewport(store, session_id, cid, doc)
            return json.dumps({"ok": True, "canvas": canvas_store.model_view(doc),
                               **({"viewport": view} if view else {})}, ensure_ascii=False)

        if action == "commit":
            res = store.commit(
                cid,
                args.get("ops") or [],
                actor=actor, session_id=session_id,
                base_rev=args.get("base_rev"),
                summary=str(args.get("summary") or ""),
                camera=args.get("camera"),
                layout=args.get("layout"),
                theme=args.get("theme"),
                auto_enrich=args.get("auto_enrich"),
            )
            if actor == "hermes":
                notify_live_of_hermes_commit(store.home, session_id, res["digest"])
            elif actor == "live":
                steer_hermes_on_live_commit(
                    store.home,
                    session_id,
                    cid,
                    res["digest"],
                    auto_enrich=bool(res["canvas"].get("auto_enrich")),
                )
            return json.dumps({
                "ok": True,
                "canvas_id": cid,
                "rev": res["rev"],
                "rebased_from": res["rebased_from"],
                "digest": res["digest"],
                "node_count": len(res["canvas"]["nodes"]),
                "edge_count": len(res["canvas"]["edges"]),
            }, ensure_ascii=False)

        if action == "viewport":
            cam = args.get("camera")
            if not isinstance(cam, dict):
                return json.dumps({"ok": False, "error": "camera object is required for viewport"}, ensure_ascii=False)
            res = store.set_viewport(cid, cam, actor=actor, session_id=session_id)
            return json.dumps({"ok": True, "canvas_id": cid, "rev": res["rev"], "camera": res["canvas"]["camera"]}, ensure_ascii=False)

        if action == "snapshot":
            res = store.save_snapshot(cid, str(args.get("snapshot_name") or ""), actor=actor)
            return json.dumps({"ok": True, "canvas_id": cid, "snapshot": res["snapshot"], "rev": res["rev"]}, ensure_ascii=False)

        if action == "restore":
            res = store.restore_snapshot(
                cid,
                snapshot_name=args.get("snapshot_name"),
                rev=args.get("base_rev"),
                actor=actor, session_id=session_id,
            )
            if actor == "hermes":
                notify_live_of_hermes_commit(store.home, session_id, res["digest"])
            return json.dumps({"ok": True, "canvas_id": cid, "rev": res["rev"], "restored_rev": res["restored_rev"]}, ensure_ascii=False)

        if action == "undo":
            res = store.undo(cid, steps=int(args.get("steps") or 1), actor=actor, session_id=session_id)
            if actor == "hermes":
                notify_live_of_hermes_commit(store.home, session_id, res["digest"])
            return json.dumps({"ok": True, "canvas_id": cid, "rev": res["rev"], "digest": res["digest"]}, ensure_ascii=False)

        if action == "redo":
            res = store.redo(cid, actor=actor, session_id=session_id)
            if actor == "hermes":
                notify_live_of_hermes_commit(store.home, session_id, res["digest"])
            return json.dumps({"ok": True, "canvas_id": cid, "rev": res["rev"], "digest": res["digest"]}, ensure_ascii=False)

        if action == "export":
            fmt = str(args.get("export_as") or "png").strip().lower()
            res = _export_canvas(store, cid, fmt, bool(args.get("inspect")), session_id)
            return json.dumps(res, ensure_ascii=False)

        return json.dumps({"ok": False, "error": f"Unknown action '{action}'"}, ensure_ascii=False)
    except canvas_store.CanvasError as exc:
        payload: Dict[str, Any] = {"ok": False, "code": exc.code, "error": str(exc)}
        if exc.details:
            payload.update(exc.details)
        return json.dumps(payload, ensure_ascii=False)


def middleware(**kwargs: Any) -> Any:
    """``tool_execution`` middleware: when ``conduit_canvas(action='export', inspect=True)``
    returns a PNG data URL, hand it to Hermes' multimodal vision path (reusing ``browser_look.looked``)."""
    args = kwargs.get("args") or {}
    if not is_inspect(kwargs.get("tool_name"), args):
        return kwargs["next_call"](args)
    result = kwargs["next_call"](args)
    try:
        return browser_look.looked(
            result,
            args.get("summary") or INSPECT_QUESTION,
            kwargs.get("task_id") or "",
            session_id=kwargs.get("session_id") or "",
        )
    except Exception:
        logger.debug("conduit_push: canvas vision inspect handoff failed", exc_info=True)
        return result


def register(ctx: Any) -> None:
    """Register ``conduit_canvas`` on Hermes if plugin tools are supported."""
    if not hasattr(ctx, "register_tool"):
        return
    schema = load_tool_schema()
    schema["description"] += (
        " Use this for diagrams in ordinary chat too. Open or commit displays the diagram in the user's "
        "Conduit Canvas pane. Call list to find saved work, open with canvas_id to resume, read before "
        "editing, and snapshot to save a named version. Set info.link with patch_info to an HTTPS source "
        "or #123 for a known message in this chat. Use export for a MEDIA: file when requested."
    )
    def handler(args, session_id=None, **_):
        if not turn_surface.from_conduit(session_id):
            return json.dumps({"ok": False, "error": "Open this chat in Conduit to use Canvas."})
        return handle_tool(args if isinstance(args, dict) else {}, session_id=session_id)

    tool = {
        "name": TOOL_NAME,
        "toolset": TOOLSET,
        "schema": schema,
        "handler": handler,
        "check_fn": available,
    }
    try:
        try:
            ctx.register_tool(**tool, description=schema["description"], emoji="🎨")
        except TypeError:
            ctx.register_tool(**tool)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: could not register %s", TOOL_NAME, exc_info=True)
