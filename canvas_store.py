"""Authoritative host-backed vector Canvas store for Conduit Canvas.

Stores Conduit Vector Graph (CVG) documents under
``<hermes_home>/conduit-canvases/<canvas_id>/`` with:

- Monotonic revision log (``rev 1..N``) with undo/redo & named snapshots.
- Element-level optimistic concurrency control & automatic rebase: concurrent
  edits from Live Voice (``actor="live"``) and Hermes (``actor="hermes"``) on
  disjoint elements or disjoint field domains (e.g. topology vs. ``info``)
  merge cleanly without rejecting either model's tool call.
- File-backed events shared across gateway and dashboard processes for
  SSE clients and Local Live voice calls, plus in-process subscribers.
- Pure-Python deterministic SVG fallback renderer so locked-phone / headless
  exports always produce crisp vector output even without a live WebView.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import html as _html
import io
import json
import os
import re
import threading
import time
import uuid
from urllib.parse import urlsplit
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

CANVAS_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
SAFE_ELEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
VALID_LAYOUTS = frozenset({"LR", "TB", "RL", "BT", "RADIAL", "MINDMAP", "FREE"})
VALID_THEMES = frozenset({"technical", "sketch"})
_SCHEMA = json.loads((Path(__file__).parent / "canvas" / "canvas-schema.json").read_text(encoding="utf-8"))
VALID_SHAPES = frozenset(_SCHEMA["shapes"])
ICON_PATHS = _SCHEMA["iconPaths"]
ASSET_ID = re.compile(r"img_[0-9a-f]{32}")
MAX_IMAGE_BYTES = 4 * 1024 * 1024
VALID_TONES = frozenset({"neutral", "accent", "good", "warning", "bad", "purple", "amber", "cyan", "emerald"})
VALID_EDGE_STYLES = frozenset({"solid", "dashed", "dotted", "animated"})
VALID_ACTORS = frozenset({"live", "hermes", "user"})
VALID_CAMERA_MODES = frozenset({"fit", "focus", "pan", "zoom", "resize"})

MAX_CANVASES = 200
MAX_NODES = 200
MAX_EDGES = 400
MAX_GROUPS = 40
MAX_SNAPSHOTS = 50
MAX_REVS = 500
MAX_LABEL = 120
MAX_NOTE = 600
MAX_INFO_KV = 16
MAX_BADGES = 6
MAX_RASTER_BYTES = 12 * 1024 * 1024

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}

# Pub/sub listeners: callback(event_dict)
_SUBS_LOCK = threading.Lock()
_SUBSCRIBERS: List[Callable[[Dict[str, Any]], None]] = []


def subscribe(listener: Callable[[Dict[str, Any]], None]) -> Callable[[], None]:
    """Subscribe to canvas commit/viewport/snapshot events. Returns unsubscribe fn."""
    with _SUBS_LOCK:
        _SUBSCRIBERS.append(listener)

    def _unsub() -> None:
        with _SUBS_LOCK:
            try:
                _SUBSCRIBERS.remove(listener)
            except ValueError:
                pass

    return _unsub


def _events_log_path(home: Path | str) -> Path:
    return Path(home) / "conduit-canvases" / "_events.jsonl"


def events_offset(home: Path | str) -> int:
    """End of the current event log, without reading its contents."""
    try:
        return _events_log_path(home).stat().st_size
    except FileNotFoundError:
        return 0


def read_events_since(home: Path | str, offset: int) -> Tuple[List[Dict[str, Any]], int]:
    """Read cross-process/cross-module canvas events appended after byte ``offset``."""
    path = _events_log_path(home)
    if not path.is_file():
        return [], 0
    try:
        size = path.stat().st_size
        start = 0 if offset > size or offset < 0 else offset
        with path.open("rb") as fh:
            fh.seek(start)
            raw = fh.read()
            # A writer can still be appending its last JSON line. Retry that
            # line from the same byte next time, even mid-UTF-8 character.
            raw = raw[:raw.rfind(b"\n") + 1]
            new_offset = start + len(raw)
    except OSError:
        return [], offset
    events: List[Dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="ignore").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                events.append(obj)
        except ValueError:
            continue
    return events, new_offset


def _emit(event: Dict[str, Any]) -> None:
    home = event.get("home")
    if home:
        try:
            log_path = _events_log_path(home)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with _lock_for(log_path):
                if log_path.is_file() and log_path.stat().st_size > 512 * 1024:
                    log_path.write_text("", encoding="utf-8")
                slim = {k: v for k, v in event.items() if k != "canvas"}
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(slim, ensure_ascii=False) + "\n")
        except OSError:
            pass
    with _SUBS_LOCK:
        listeners = list(_SUBSCRIBERS)
    for fn in listeners:
        try:
            fn(event)
        except Exception:
            pass


@contextmanager
def _lock_for(path: Path):
    # Dashboard (voice) and gateway (agent) are often different processes.
    from .client import state_file_lock
    key = str(path.resolve())
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
    with lock, state_file_lock(path):
        yield


class CanvasError(Exception):
    def __init__(self, code: str, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def directive(canvas_id: str) -> str:
    return f'::canvas{{id="{canvas_id}"}}'


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.replace("\r", " ").replace("\n", " ").split())
    return cleaned[:limit]


def _slug_id(title: str) -> str:
    base = _SLUG_RE.sub("-", (title or "").lower()).strip("-")[:28] or "canvas"
    return f"{base}-{uuid.uuid4().hex[:8]}"


def _validate_elem_id(raw: Any, label: str = "id") -> str:
    if not isinstance(raw, str) or not SAFE_ELEM_ID_RE.fullmatch(raw.strip()):
        raise CanvasError("invalid_id", f"{label} must be 1-64 letters, digits, _, ., : or -")
    return raw.strip()


def _sanitize_style(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in ("fill", "stroke", "color"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()[:40]
    if isinstance(raw.get("tone"), str) and raw["tone"] in VALID_TONES:
        out["tone"] = raw["tone"]
    if isinstance(raw.get("strokeWidth"), (int, float)) and not isinstance(raw["strokeWidth"], bool):
        out["strokeWidth"] = max(0.5, min(8.0, float(raw["strokeWidth"])))
    if isinstance(raw.get("opacity"), (int, float)) and not isinstance(raw["opacity"], bool):
        out["opacity"] = max(0.1, min(1.0, float(raw["opacity"])))
    if isinstance(raw.get("dash"), str):
        out["dash"] = raw["dash"].strip()[:24]
    if isinstance(raw.get("edgeStyle"), str) and raw["edgeStyle"] in VALID_EDGE_STYLES:
        out["edgeStyle"] = raw["edgeStyle"]
    return out


def _svg_colors(node, fill, stroke, fg):
    style = node.get("style") or {}
    def color(key, default):
        value = style.get(key)
        return value if isinstance(value, str) and re.fullmatch(r"#[a-fA-F0-9]{6}", value) else default
    custom = color("fill", None)
    if custom:
        channels = [int(custom[i:i+2], 16) / 255 for i in (1, 3, 5)]
        lum = sum(w * (c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4)
                  for c, w in zip(channels, (.2126, .7152, .0722)))
        fg = "#000000" if lum > .179 else "#FFFFFF"
    return custom or fill, color("stroke", stroke), color("color", fg)


def _canvas_link(value: Any) -> str:
    if isinstance(value, str) and len(value) <= 2048:
        if value == "" or (re.fullmatch(r"#[1-9][0-9]{0,15}", value) and int(value[1:]) <= 9007199254740991):
            return value
        if not re.search(r"[\s\\\x00-\x1f\x7f]", value):
            try:
                url = urlsplit(value)
                if (url.scheme == "https" and url.hostname and url.username is None
                        and url.password is None and url.port != 0):
                    return value
            except ValueError:
                pass
    raise CanvasError("invalid_link", "Use an HTTPS page or # followed by a message number")


def _sanitize_info(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    if "link" in raw:
        out["link"] = _canvas_link(raw["link"])
    if isinstance(raw.get("badges"), list):
        badges = []
        for item in raw["badges"][:MAX_BADGES]:
            if isinstance(item, dict):
                text = _clean_text(item.get("text"), 40)
                if text:
                    tone = item.get("tone") if item.get("tone") in VALID_TONES else "neutral"
                    badges.append({"text": text, "tone": tone})
        out["badges"] = badges
    if isinstance(raw.get("kv"), list):
        kv = []
        for item in raw["kv"][:MAX_INFO_KV]:
            if isinstance(item, dict):
                k = _clean_text(item.get("k"), 48)
                v = _clean_text(item.get("v"), 96)
                if k or v:
                    row: Dict[str, Any] = {"k": k, "v": v}
                    if item.get("tone") in VALID_TONES:
                        row["tone"] = item["tone"]
                    kv.append(row)
        out["kv"] = kv
    if isinstance(raw.get("note"), str):
        out["note"] = _clean_text(raw["note"], MAX_NOTE)
    return out


def _sanitize_pin(raw: Any) -> Optional[Dict[str, float]]:
    if not isinstance(raw, dict):
        return None
    x, y = raw.get("x"), raw.get("y")
    if (isinstance(x, (int, float)) and not isinstance(x, bool)
            and isinstance(y, (int, float)) and not isinstance(y, bool)):
        return {"x": round(float(x), 1), "y": round(float(y), 1)}
    return None


def _sanitize_camera(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    mode = raw.get("mode")
    if mode not in VALID_CAMERA_MODES:
        raise CanvasError("invalid_camera", f"camera.mode must be one of {sorted(VALID_CAMERA_MODES)}")
    cam: Dict[str, Any] = {"mode": mode}
    if mode == "focus" and isinstance(raw.get("targets"), list):
        cam["targets"] = [str(t).strip() for t in raw["targets"][:24] if isinstance(t, str) and t.strip()]
    if mode == "pan":
        try:
            cam["dx"] = float(raw.get("dx") or 0)
            cam["dy"] = float(raw.get("dy") or 0)
        except (TypeError, ValueError) as exc:
            raise CanvasError("invalid_camera", "camera.dx and camera.dy must be numbers") from exc
    if mode == "zoom" and isinstance(raw.get("zoom"), (int, float)):
        cam["zoom"] = max(0.01, min(3.0, float(raw["zoom"])))
    if mode == "resize":
        if isinstance(raw.get("width"), (int, float)):
            cam["width"] = max(320, min(16000, int(raw["width"])))
        if isinstance(raw.get("height"), (int, float)):
            cam["height"] = max(320, min(16000, int(raw["height"])))
    return cam


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def model_view(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Keep editable stroke IDs and dimensions in chat. Samples stay in native storage."""
    nodes = []
    for node in doc["nodes"]:
        if node.get("shape") == "path" and node.get("created_by") == "user" and node.get("points"):
            node = dict(node)
            points = node.pop("points")
            node.update(width=max(p[0] for p in points), height=max(p[1] for p in points), samples=len(points))
        nodes.append(node)
    return {**doc, "nodes": nodes}


def _op_touches(op: Dict[str, Any]) -> Set[Tuple[str, str, str]]:
    """Return set of (kind, elem_id, domain) tuples touched by one operation."""
    kind = op.get("op")
    if kind == "upsert_node":
        nid = str(op.get("id") or "")
        domains = {("node", nid, "topology")}
        if "style" in op or "tone" in op:
            domains.add(("node", nid, "style"))
        if "info" in op:
            domains.add(("node", nid, "info"))
        if "pin" in op:
            domains.add(("node", nid, "pin"))
        return domains
    if kind == "patch_info":
        return {("node", str(op.get("id") or ""), "info")}
    if kind == "style":
        tid = str(op.get("id") or "")
        domains = {("node", tid, "style"), ("edge", tid, "style"), ("group", tid, "all")}
        if "shape" in op:
            domains.add(("node", tid, "topology"))
        return domains
    if kind == "pin":
        return {("node", str(op.get("id") or ""), "pin")}
    if kind == "upsert_group":
        return {("group", str(op.get("id") or ""), "all")}
    if kind == "connect":
        eid = str(op.get("id") or f"{op.get('from', '')}--{op.get('to', '')}")
        return {("edge", eid, "all")}
    if kind == "remove":
        tid = str(op.get("id") or "")
        return {("node", tid, "all"), ("edge", tid, "all"), ("group", tid, "all")}
    return set()


def _touches_conflict(a: Set[Tuple[str, str, str]], b: Set[Tuple[str, str, str]]) -> Optional[Tuple[str, str, str]]:
    for ka, ida, da in a:
        for kb, idb, db in b:
            if ka == kb and ida == idb and (da == db or da == "all" or db == "all"):
                return (ka, ida, da)
    return None


def summarize_ops(ops: List[Dict[str, Any]], actor: str, rev: int, summary: str = "") -> str:
    """Compact one-line commit digest for cross-model steering."""
    if summary:
        return f"[CANVAS SYNC rev={rev} by {actor}: {summary}]"
    added_nodes, patched_info, edges, groups, removed = [], [], [], [], []
    for op in ops:
        k = op.get("op")
        if k == "upsert_node":
            added_nodes.append(str(op.get("id") or ""))
        elif k == "patch_info":
            patched_info.append(str(op.get("id") or ""))
        elif k == "connect":
            edges.append(f"{op.get('from')}->{op.get('to')}")
        elif k == "upsert_group":
            groups.append(str(op.get("id") or ""))
        elif k == "remove":
            removed.append(str(op.get("id") or ""))
    chunks = []
    if groups:
        chunks.append("groups=" + ",".join(groups[:6]))
    if added_nodes:
        chunks.append("nodes=" + ",".join(added_nodes[:8]))
    if patched_info:
        chunks.append("info=" + ",".join(patched_info[:8]))
    if edges:
        chunks.append("edges=" + ",".join(edges[:6]))
    if removed:
        chunks.append("removed=" + ",".join(removed[:6]))
    body = "; ".join(chunks) or "updated canvas"
    return f"[CANVAS SYNC rev={rev} by {actor}: {body}]"


class CanvasStore:
    """Manages all Conduit Canvas documents for one Hermes profile home."""

    def __init__(self, home: Path | str, clock: Callable[[], float] = time.time) -> None:
        self.home = Path(home)
        self.root = self.home / "conduit-canvases"
        self.clock = clock

    def _dir(self, canvas_id: str) -> Path:
        if not isinstance(canvas_id, str) or not CANVAS_ID_RE.fullmatch(canvas_id):
            raise CanvasError("invalid_id", "canvas_id is not a valid canvas id")
        return self.root / canvas_id

    def _asset_path(self, image_id: str) -> Path:
        if not isinstance(image_id, str) or not ASSET_ID.fullmatch(image_id):
            raise CanvasError("invalid_image", "Use a Canvas image_id from assets")
        folder = self.root / "_assets"
        path = folder / (image_id + ".png")
        if folder.is_symlink() or path.is_symlink():
            raise CanvasError("invalid_image", "Invalid Canvas asset")
        return path

    def add_image(self, data: bytes, name: str) -> Dict[str, Any]:
        # Decode only raster formats, bound decompression, and strip metadata.
        if len(data) > MAX_IMAGE_BYTES:
            raise CanvasError("too_large", "Choose an image under 4 MiB")
        try:
            from PIL import Image, ImageOps
        except ImportError as exc:
            raise CanvasError("invalid_image", "Canvas image import requires Pillow on the host") from exc
        try:
            with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as src:
                if src.width * src.height > 16_000_000 or max(src.size) > 8192:
                    raise CanvasError("too_large", "Choose an image under 16 megapixels")
                image = ImageOps.exif_transpose(src).convert("RGBA")
                image.thumbnail((1600, 1600))
                image.info.clear()
                buf = io.BytesIO()
                image.save(buf, format="PNG")
                png = buf.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise CanvasError("invalid_image", "Expected a valid PNG, JPEG or WebP image") from exc
        if len(png) > MAX_IMAGE_BYTES:
            raise CanvasError("too_large", "Reduce image dimensions and try again")
        image_id = "img_" + hashlib.sha256(png).hexdigest()[:32]
        path = self._asset_path(image_id)
        meta = {"image_id": image_id, "name": _clean_text(name, 96), "width": image.width, "height": image.height}
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock_for(path.parent):
            if not path.exists() and sum(1 for _ in path.parent.glob("img_*.png")) >= 256:
                raise CanvasError("too_many", "Canvas image library is full")
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(png)
            os.replace(tmp, path)
            _atomic_write_json(path.with_suffix(".json"), meta)
        return meta

    def import_image(self, filename: str) -> Dict[str, Any]:
        folder = self.home / "images"
        if (not filename or Path(filename).name != filename or folder.is_symlink()
                or Path(filename).suffix.lower() not in (".jpg", ".jpeg", ".webp", ".png")):
            raise CanvasError("invalid_image", "Expected an image basename in this profile's images folder")
        source = folder / filename
        if source.is_symlink() or not source.is_file():
            raise CanvasError("not_found", "Image not found")
        with source.open("rb") as stream:
            return self.add_image(stream.read(MAX_IMAGE_BYTES + 1), filename)

    def assets(self) -> List[Dict[str, Any]]:
        folder = self.root / "_assets"
        if folder.is_symlink():
            return []
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("img_*.json"))
                if ASSET_ID.fullmatch(p.stem) and not p.is_symlink() and self._asset_path(p.stem).is_file()]

    def image_url(self, image_id: str) -> str:
        path = self._asset_path(image_id)
        if not path.is_file():
            raise CanvasError("not_found", "Unknown Canvas image_id")
        return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")

    def _load(self, canvas_id: str) -> Dict[str, Any]:
        folder = self._dir(canvas_id)
        doc_path = folder / "canvas.json"
        if not doc_path.is_file():
            raise CanvasError("not_found", f"Canvas '{canvas_id}' was not found")
        return json.loads(doc_path.read_text(encoding="utf-8"))

    def _save(self, canvas_id: str, record: Dict[str, Any]) -> None:
        _atomic_write_json(self._dir(canvas_id) / "canvas.json", record)

    def _public_view(self, record: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": record["id"],
            "title": record["title"],
            "rev": record["rev"],
            "layout": record["layout"],
            "theme": record["theme"],
            "world": record["world"],
            "camera": record.get("camera"),
            "session_id": record.get("session_id") or "",
            "auto_enrich": bool(record.get("auto_enrich", False)),
            "nodes": record["nodes"],
            "edges": record["edges"],
            "groups": record["groups"],
            "recent_actors": record.get("recent_actors") or {},
            "snapshots": sorted(
                [{"name": k, "rev": v} for k, v in (record.get("snapshots") or {}).items()],
                key=lambda x: x["rev"],
            ),
            "can_undo": bool(self._undo_revisions(record)),
            "can_redo": bool(record.get("redo_stack")),
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
        }

    def list_canvases(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if not self.root.is_dir():
            return []
        items = []
        for entry in self.root.iterdir():
            if not entry.is_dir() or not CANVAS_ID_RE.fullmatch(entry.name):
                continue
            path = entry / "canvas.json"
            if not path.is_file():
                continue
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if session_id and rec.get("session_id") != session_id:
                continue
            items.append({
                "id": rec["id"],
                "title": rec["title"],
                "rev": rec["rev"],
                "layout": rec["layout"],
                "node_count": len(rec.get("nodes") or []),
                "edge_count": len(rec.get("edges") or []),
                "session_id": rec.get("session_id") or "",
                "auto_enrich": bool(rec.get("auto_enrich", False)),
                "updated_at": rec["updated_at"],
            })
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        return items

    def active_for_session(self, session_id: str) -> Optional[str]:
        if not session_id:
            return None
        matches = self.list_canvases(session_id=session_id)
        return matches[0]["id"] if matches else None

    def open_canvas(
        self,
        title: str = "Untitled Canvas",
        *,
        layout: str = "LR",
        theme: str = "technical",
        session_id: str = "",
        auto_enrich: bool = False,
        actor: str = "live",
        canvas_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if layout not in VALID_LAYOUTS:
            raise CanvasError("invalid_layout", f"layout must be one of {sorted(VALID_LAYOUTS)}")
        if theme not in VALID_THEMES:
            raise CanvasError("invalid_theme", f"theme must be one of {sorted(VALID_THEMES)}")
        if actor not in VALID_ACTORS:
            actor = "live"

        cid = canvas_id.strip() if isinstance(canvas_id, str) and canvas_id.strip() else _slug_id(title)
        if not CANVAS_ID_RE.fullmatch(cid):
            raise CanvasError("invalid_id", "canvas_id is not valid")

        # Idempotent open-or-get: never wipe an existing canvas if re-opened by id
        with _lock_for(self._dir(cid)):
            if (self._dir(cid) / "canvas.json").is_file():
                return self._public_view(self._load(cid))

        if len(self.list_canvases()) >= MAX_CANVASES:
            raise CanvasError("too_many", f"Profile already has {MAX_CANVASES} canvases")

        now = float(self.clock())
        clean_title = _clean_text(title, MAX_LABEL) or "Untitled Canvas"
        record = {
            "id": cid,
            "raster_key": uuid.uuid4().hex,
            "title": clean_title,
            "rev": 1,
            "layout": layout,
            "theme": theme,
            "world": {"width": 1600, "height": 1000},
            "camera": {"mode": "fit"},
            "session_id": session_id or "",
            "auto_enrich": bool(auto_enrich),
            "nodes": [],
            "edges": [],
            "groups": [],
            "recent_actors": {},
            "snapshots": {},
            "history": [],
            "redo_stack": [],
            "created_at": now,
            "updated_at": now,
        }
        record["history"].append({
            "rev": 1,
            "actor": actor,
            "at": now,
            "summary": f"Opened '{clean_title}'",
            "touched": [],
            "state": self._snapshot_state(record),
        })
        with _lock_for(self._dir(cid)):
            if (self._dir(cid) / "canvas.json").is_file():
                return self._public_view(self._load(cid))
            self._save(cid, record)
        view = self._public_view(record)
        _emit({"type": "canvas.open", "home": str(self.home), "canvas_id": cid, "rev": 1,
               "actor": actor, "session_id": record["session_id"], "canvas": view})
        return view

    def get_canvas(self, canvas_id: str) -> Dict[str, Any]:
        with _lock_for(self._dir(canvas_id)):
            return self._public_view(self._load(canvas_id))

    def delete_canvas(self, canvas_id: str) -> None:
        folder = self._dir(canvas_id)
        with _lock_for(folder):
            if not (folder / "canvas.json").is_file():
                raise CanvasError("not_found", f"Canvas '{canvas_id}' was not found")
            views = folder / "views"
            if views.is_dir() and not views.is_symlink():
                for item in views.iterdir():
                    item.unlink(missing_ok=True)
                views.rmdir()
            # Keep exported files in images for old MEDIA references. A new
            # canvas created with this ID gets a different raster namespace.
            for child in folder.iterdir():
                if child.name != "canvas.json":
                    child.unlink(missing_ok=True)
            (folder / "canvas.json").unlink()
            folder.rmdir()

    def _snapshot_state(self, record: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "layout": record["layout"],
            "theme": record["theme"],
            "world": copy.deepcopy(record["world"]),
            "nodes": copy.deepcopy(record["nodes"]),
            "edges": copy.deepcopy(record["edges"]),
            "groups": copy.deepcopy(record["groups"]),
        }

    def _geometry(self, node: Dict[str, Any], op: Dict[str, Any]) -> None:
        if "icon" in op and "image_id" in op:
            raise CanvasError("invalid_shape", "Choose icon or image_id")
        shape = "icon" if "icon" in op else "image" if "image_id" in op else op.get("shape", node["shape"])
        if not isinstance(shape, str) or shape not in VALID_SHAPES:
            raise CanvasError("invalid_shape", "Unknown Canvas shape")
        node["shape"] = shape
        for field in ("width", "height"):
            if field in op:
                v = op[field]
                if type(v) not in (int, float) or not 1 <= v <= 2048:
                    raise CanvasError("invalid_shape", f"{field} must be between 1 and 2048")
                node[field] = round(v, 1)
        if shape == "icon":
            icon = op.get("icon", node.get("icon"))
            if not isinstance(icon, str) or icon not in ICON_PATHS:
                raise CanvasError("invalid_shape", "Use a supported vector icon name")
            node["icon"] = icon
        else:
            node.pop("icon", None)
        if shape == "image":
            image_id = op.get("image_id", node.get("image_id"))
            if not self._asset_path(image_id).is_file():
                raise CanvasError("not_found", "Unknown image_id. Call assets first.")
            node["image_id"] = image_id
        else:
            node.pop("image_id", None)
        if shape in ("line", "polygon", "path"):
            points = op.get("points", node.get("points"))
            if points is None and shape == "line":
                points = [[0, 0], [node.get("width", 120), 0]]
            minimum = 3 if shape == "polygon" else 2
            if not isinstance(points, list) or not minimum <= len(points) <= 512 or any(
                not isinstance(pair, list) or len(pair) != 2 or any(
                    type(n) not in (int, float) or not 0 <= n <= 2048 for n in pair) for pair in points
            ):
                raise CanvasError("invalid_shape", f"Expected {minimum}–512 local [x,y] points between 0 and 2048")
            node["points"] = [[round(x, 1), round(y, 1)] for x, y in points]
        else:
            node.pop("points", None)

    def _apply_ops(self, record: Dict[str, Any], ops: List[Dict[str, Any]], actor: str) -> Set[Tuple[str, str, str]]:
        nodes_by_id = {n["id"]: n for n in record["nodes"]}
        edges_by_id = {e["id"]: e for e in record["edges"]}
        groups_by_id = {g["id"]: g for g in record["groups"]}
        recent = dict(record.get("recent_actors") or {})
        touched: Set[Tuple[str, str, str]] = set()

        for raw_op in ops:
            if not isinstance(raw_op, dict):
                raise CanvasError("invalid_op", "Each op must be an object")
            kind = raw_op.get("op")
            if kind == "upsert_group":
                gid = _validate_elem_id(raw_op.get("id"), "group id")
                existing = groups_by_id.get(gid)
                if existing is None:
                    if len(groups_by_id) >= MAX_GROUPS:
                        raise CanvasError("too_many", f"At most {MAX_GROUPS} groups per canvas")
                    existing = {"id": gid, "label": _clean_text(raw_op.get("label") or gid, MAX_LABEL), "tone": "neutral", "style": {}}
                    existing["created_by"] = actor
                    record["groups"].append(existing)
                    groups_by_id[gid] = existing
                if "label" in raw_op:
                    existing["label"] = _clean_text(raw_op["label"], MAX_LABEL) or gid
                if raw_op.get("tone") in VALID_TONES:
                    existing["tone"] = raw_op["tone"]
                if isinstance(raw_op.get("style"), dict):
                    existing["style"] = {**(existing.get("style") or {}), **_sanitize_style(raw_op["style"])}
                touched.add(("group", gid, "all"))

            elif kind == "upsert_node":
                nid = _validate_elem_id(raw_op.get("id"), "node id")
                existing = nodes_by_id.get(nid)
                if existing is None:
                    if len(nodes_by_id) >= MAX_NODES:
                        raise CanvasError("too_many", f"At most {MAX_NODES} nodes per canvas")
                    existing = {
                        "id": nid,
                        "label": _clean_text(raw_op.get("label") or nid, MAX_LABEL),
                        "shape": "card" if "info" in raw_op else "rect",
                        "tone": "neutral",
                        "style": {},
                        "info": {},
                    }
                    existing["created_by"] = actor
                    record["nodes"].append(existing)
                    nodes_by_id[nid] = existing
                if "label" in raw_op:
                    existing["label"] = _clean_text(raw_op["label"], MAX_LABEL)
                if "subtitle" in raw_op:
                    existing["subtitle"] = _clean_text(raw_op["subtitle"], MAX_LABEL)
                self._geometry(existing, raw_op)
                if existing["shape"] in ("line", "polygon", "path", "image") and "label" not in raw_op and existing["label"] == nid:
                    existing["label"] = ""
                if raw_op.get("tone") in VALID_TONES:
                    existing["tone"] = raw_op["tone"]
                if "group" in raw_op:
                    grp = raw_op.get("group")
                    existing["group"] = _validate_elem_id(grp, "group") if isinstance(grp, str) and grp.strip() else ""
                if isinstance(raw_op.get("style"), dict):
                    existing["style"] = {**(existing.get("style") or {}), **_sanitize_style(raw_op["style"])}
                if isinstance(raw_op.get("info"), dict):
                    existing["info"] = {**(existing.get("info") or {}), **_sanitize_info(raw_op["info"])}
                pin = _sanitize_pin(raw_op.get("pin"))
                if pin is not None:
                    existing["pin"] = pin
                recent[nid] = actor
                touched |= _op_touches({**raw_op, "id": nid})

            elif kind == "patch_info":
                nid = _validate_elem_id(raw_op.get("id"), "node id")
                existing = nodes_by_id.get(nid)
                if existing is None:
                    raise CanvasError("not_found", f"Node '{nid}' does not exist for patch_info")
                patch = _sanitize_info(raw_op.get("info"))
                existing["info"] = {**(existing.get("info") or {}), **patch}
                if existing.get("shape") == "rect" and (existing["info"].get("kv") or existing["info"].get("badges")):
                    existing["shape"] = "card"
                recent[nid] = actor
                touched.add(("node", nid, "info"))

            elif kind == "style":
                tid = _validate_elem_id(raw_op.get("id"), "element id")
                st = _sanitize_style(raw_op.get("style"))
                if raw_op.get("tone") in VALID_TONES:
                    st["tone"] = raw_op["tone"]
                if tid in nodes_by_id:
                    if "tone" in st:
                        nodes_by_id[tid]["tone"] = st["tone"]
                    style = {**(nodes_by_id[tid].get("style") or {}), **st}
                    if isinstance(raw_op.get("style"), dict):
                        for key in ("fill", "stroke", "color"):
                            if key in raw_op["style"] and raw_op["style"][key] is None:
                                style.pop(key, None)
                    nodes_by_id[tid]["style"] = style
                    if "shape" in raw_op:
                        self._geometry(nodes_by_id[tid], raw_op)
                        touched.add(("node", tid, "topology"))
                    recent[tid] = actor
                    touched.add(("node", tid, "style"))
                elif tid in edges_by_id:
                    if "tone" in st:
                        edges_by_id[tid]["tone"] = st["tone"]
                    if "edgeStyle" in st:
                        edges_by_id[tid]["edgeStyle"] = st["edgeStyle"]
                    style = {**(edges_by_id[tid].get("style") or {}), **st}
                    if isinstance(raw_op.get("style"), dict) and raw_op["style"].get("stroke", "") is None:
                        style.pop("stroke", None)
                    edges_by_id[tid]["style"] = style
                    touched.add(("edge", tid, "style"))
                elif tid in groups_by_id:
                    if "tone" in st:
                        groups_by_id[tid]["tone"] = st["tone"]
                    groups_by_id[tid]["style"] = {**(groups_by_id[tid].get("style") or {}), **st}
                    touched.add(("group", tid, "all"))
                else:
                    raise CanvasError("not_found", f"Element '{tid}' not found for style")

            elif kind == "pin":
                nid = _validate_elem_id(raw_op.get("id"), "node id")
                existing = nodes_by_id.get(nid)
                if existing is None:
                    raise CanvasError("not_found", f"Node '{nid}' not found for pin")
                pin = _sanitize_pin(raw_op.get("pin"))
                if pin is None:
                    existing.pop("pin", None)
                else:
                    existing["pin"] = pin
                recent[nid] = actor
                touched.add(("node", nid, "pin"))

            elif kind == "connect":
                src = _validate_elem_id(raw_op.get("from"), "from")
                dst = _validate_elem_id(raw_op.get("to"), "to")
                eid = _validate_elem_id(raw_op.get("id") or f"{src}--{dst}", "edge id")
                existing = edges_by_id.get(eid)
                if existing is None:
                    if len(edges_by_id) >= MAX_EDGES:
                        raise CanvasError("too_many", f"At most {MAX_EDGES} edges per canvas")
                    existing = {"id": eid, "from": src, "to": dst, "label": "", "tone": "neutral", "edgeStyle": "solid", "style": {}}
                    existing["created_by"] = actor
                    record["edges"].append(existing)
                    edges_by_id[eid] = existing
                existing["from"] = src
                existing["to"] = dst
                if "label" in raw_op:
                    existing["label"] = _clean_text(raw_op["label"], MAX_LABEL)
                if raw_op.get("tone") in VALID_TONES:
                    existing["tone"] = raw_op["tone"]
                st = _sanitize_style(raw_op.get("style"))
                if st:
                    existing["style"] = {**(existing.get("style") or {}), **st}
                    if "edgeStyle" in st:
                        existing["edgeStyle"] = st["edgeStyle"]
                if raw_op.get("edgeStyle") in VALID_EDGE_STYLES:
                    existing["edgeStyle"] = raw_op["edgeStyle"]
                touched.add(("edge", eid, "all"))

            elif kind == "remove":
                tid = _validate_elem_id(raw_op.get("id"), "remove id")
                matches = sum(tid in table for table in (nodes_by_id, edges_by_id, groups_by_id))
                if not matches:
                    raise CanvasError("not_found", f"Cannot remove missing element '{tid}'")
                if matches > 1:
                    raise CanvasError("invalid_id", f"Ambiguous element id '{tid}'")
                if tid in groups_by_id:
                    for member in nodes_by_id.values():
                        if member.get("group") == tid:
                            member.pop("group")
                            touched.add(("node", member["id"], "topology"))
                for edge in record["edges"]:
                    if tid in (edge["from"], edge["to"]):
                        edges_by_id.pop(edge["id"], None)
                        touched.add(("edge", edge["id"], "all"))
                record["nodes"] = [n for n in record["nodes"] if n["id"] != tid]
                record["edges"] = [e for e in record["edges"] if e["id"] != tid and e["from"] != tid and e["to"] != tid]
                record["groups"] = [g for g in record["groups"] if g["id"] != tid]
                nodes_by_id.pop(tid, None)
                edges_by_id.pop(tid, None)
                groups_by_id.pop(tid, None)
                recent.pop(tid, None)
                touched |= {("node", tid, "all"), ("edge", tid, "all"), ("group", tid, "all")}
            else:
                raise CanvasError("invalid_op", f"Unknown op '{kind}'")

        tables = {"node": nodes_by_id, "edge": edges_by_id, "group": groups_by_id}
        if len(set(nodes_by_id) | set(edges_by_id) | set(groups_by_id)) != sum(map(len, tables.values())):
            raise CanvasError("invalid_id", "Use distinct IDs for nodes, edges and groups")
        for edge in edges_by_id.values():
            if edge["from"] not in nodes_by_id or edge["to"] not in nodes_by_id:
                raise CanvasError("not_found", "Both ends of each connection must exist")
        for node in nodes_by_id.values():
            if node.get("group") and node["group"] not in groups_by_id:
                raise CanvasError("not_found", "Unknown node group")
        if sum(self._asset_path(n["image_id"]).stat().st_size for n in nodes_by_id.values()
               if n.get("image_id")) > 12 * 1024 * 1024:
            raise CanvasError("too_large", "Reduce the combined image size to 12 MiB")
        for kind, eid, _ in touched:
            item = tables[kind].get(eid)
            if item is not None:
                item.update(updated_by=actor, updated_rev=record["rev"] + 1)
        record["recent_actors"] = recent
        return touched

    def commit(
        self,
        canvas_id: str,
        ops: List[Dict[str, Any]],
        *,
        actor: str = "live",
        session_id: str = "",
        base_rev: Optional[int] = None,
        summary: str = "",
        camera: Optional[Dict[str, Any]] = None,
        layout: Optional[str] = None,
        theme: Optional[str] = None,
        auto_enrich: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if actor not in VALID_ACTORS:
            actor = "live"
        if not isinstance(ops, list):
            raise CanvasError("invalid_ops", "ops must be a list")
        cam = _sanitize_camera(camera) if camera is not None else None
        if layout is not None and layout not in VALID_LAYOUTS:
            raise CanvasError("invalid_layout", f"layout must be one of {sorted(VALID_LAYOUTS)}")
        if theme is not None and theme not in VALID_THEMES:
            raise CanvasError("invalid_theme", f"theme must be one of {sorted(VALID_THEMES)}")

        with _lock_for(self._dir(canvas_id)):
            record = self._load(canvas_id)
            cur_rev = int(record["rev"])
            rebased_from: Optional[int] = None

            if base_rev is not None and (type(base_rev) is not int or not 1 <= base_rev <= cur_rev):
                raise CanvasError("conflict", f"Invalid base revision. Read current revision {cur_rev}")
            if base_rev is not None and base_rev < cur_rev:
                changes = [h for h in record["history"] if h["rev"] > base_rev]
                if len(changes) != cur_rev - base_rev or any(h.get("reset") for h in changes):
                    raise CanvasError("conflict", "History changed. Read the current canvas before editing")
                incoming_touches: Set[Tuple[str, str, str]] = set()
                for op in ops:
                    if isinstance(op, dict):
                        normalized = {k: v.strip() if isinstance(v, str) else v for k, v in op.items()}
                        incoming_touches |= _op_touches(normalized)
                        # A cascade must never discard a concurrent connection or new group member.
                        if op.get("op") == "remove":
                            tid = normalized.get("id")
                            incoming_touches.update(("edge", e["id"], "all") for e in record["edges"]
                                                    if tid in (e["from"], e["to"]))
                            incoming_touches.update(("node", n["id"], "topology") for n in record["nodes"]
                                                    if n.get("group") == tid)
                for hist in record.get("history") or []:
                    if int(hist.get("rev", 0)) > base_rev:
                        prior_touches = {tuple(t) for t in (hist.get("touched") or [])}
                        hit = _touches_conflict(incoming_touches, prior_touches)
                        if hit is not None:
                            raise CanvasError(
                                "conflict",
                                f"Concurrent edit conflict on {hit[0]} '{hit[1]}' ({hit[2]}) since rev {base_rev}; current rev is {cur_rev}",
                                details={"current_rev": cur_rev, "element_kind": hit[0], "element_id": hit[1], "domain": hit[2]},
                            )
                rebased_from = base_rev

            touched = self._apply_ops(record, ops, actor)
            if layout is not None:
                record["layout"] = layout
            if theme is not None:
                record["theme"] = theme
            if auto_enrich is not None:
                record["auto_enrich"] = bool(auto_enrich)
            if cam is not None:
                record["camera"] = cam
                if cam["mode"] == "resize":
                    if "width" in cam:
                        record["world"]["width"] = cam["width"]
                    if "height" in cam:
                        record["world"]["height"] = cam["height"]

            new_rev = cur_rev + 1
            now = float(self.clock())
            # Navigation still advances the shared revision for rebase, but
            # only resize changes the world stored in undo snapshots.
            camera_only = (cam is not None and cam["mode"] != "resize" and not ops
                           and layout is None and theme is None and auto_enrich is None)
            record["undo_revs"] = self._undo_revisions(record)
            if not camera_only:
                record["undo_revs"].append(cur_rev)
                record["redo_stack"] = []
            record["rev"] = new_rev
            record["updated_at"] = now
            digest = summarize_ops(ops, actor, new_rev, _clean_text(summary, 160))
            record["history"].append({
                "rev": new_rev,
                "actor": actor,
                "at": now,
                "summary": digest,
                "touched": [list(t) for t in sorted(touched)],
                "state": self._snapshot_state(record),
            })
            self._trim_history(record)
            self._save(canvas_id, record)
            view = self._public_view(record)

        _emit({
            "type": "canvas.commit",
            "home": str(self.home),
            "canvas_id": canvas_id,
            "rev": new_rev,
            "rebased_from": rebased_from,
            "actor": actor,
            "digest": digest,
            # The document keeps its original chat for listing. Live notes
            # belong only to the chat that actually submitted this edit.
            "session_id": session_id,
            "auto_enrich": bool(record.get("auto_enrich", False)),
            "canvas": view,
        })
        return {"canvas": view, "rev": new_rev, "rebased_from": rebased_from, "digest": digest}

    def set_viewport(self, canvas_id: str, camera: Dict[str, Any], *, actor: str = "live",
                     session_id: str = "") -> Dict[str, Any]:
        return self.commit(canvas_id, [], actor=actor, session_id=session_id, camera=camera,
                           summary=f"viewport {camera.get('mode', 'fit')}")

    @staticmethod
    def _trim_history(record):
        # Named saves outlive the rolling undo window, without reintroducing
        # old revisions into the contiguous history used by undo and rebase.
        pinned = set(record.get("snapshots", {}).values())
        archive = record.get("saved_states", {})
        for item in record["history"][:-MAX_REVS]:
            if item["rev"] in pinned:
                archive[str(item["rev"])] = item["state"]
        record["history"] = record["history"][-MAX_REVS:]
        record["saved_states"] = {k: v for k, v in archive.items() if int(k) in pinned}

    def save_snapshot(self, canvas_id: str, name: str, *, actor: str = "live", title: Optional[str] = None) -> Dict[str, Any]:
        clean = _clean_text(name, 64)
        if not clean:
            raise CanvasError("invalid_snapshot", "snapshot_name must not be empty")
        with _lock_for(self._dir(canvas_id)):
            record = self._load(canvas_id)
            snaps = dict(record.get("snapshots") or {})
            if clean not in snaps and len(snaps) >= MAX_SNAPSHOTS:
                raise CanvasError("too_many", f"At most {MAX_SNAPSHOTS} snapshots per canvas")
            snaps[clean] = int(record["rev"])
            if _clean_text(title, MAX_LABEL):
                record["title"] = _clean_text(title, MAX_LABEL)
            record["snapshots"] = snaps
            self._trim_history(record)
            record["updated_at"] = float(self.clock())
            self._save(canvas_id, record)
            view = self._public_view(record)
        _emit({"type": "canvas.snapshot", "home": str(self.home), "canvas_id": canvas_id,
               "snapshot": clean, "rev": view["rev"], "actor": actor, "canvas": view})
        return {"canvas": view, "snapshot": clean, "rev": view["rev"]}

    def _restore_state_locked(self, record: Dict[str, Any], target_state: Dict[str, Any],
                              actor: str, summary: str, *, push_redo: bool = False) -> Tuple[Dict[str, Any], str]:
        if not push_redo:
            record["undo_revs"] = self._undo_revisions(record) + [record["rev"]]
        if push_redo:
            redo = list(record.get("redo_stack") or [])
            redo.append(self._snapshot_state(record))
            record["redo_stack"] = redo[-50:]
        record["layout"] = target_state["layout"]
        record["theme"] = target_state["theme"]
        record["world"] = copy.deepcopy(target_state["world"])
        record["nodes"] = copy.deepcopy(target_state["nodes"])
        record["edges"] = copy.deepcopy(target_state["edges"])
        record["groups"] = copy.deepcopy(target_state["groups"])
        record["recent_actors"] = {n["id"]: n["updated_by"] for n in record["nodes"] if "updated_by" in n}
        record["rev"] = int(record["rev"]) + 1
        record["updated_at"] = float(self.clock())
        digest = f"[CANVAS SYNC rev={record['rev']} by {actor}: {summary}]"
        record["history"].append({
            "rev": record["rev"],
            "actor": actor,
            "at": record["updated_at"],
            "summary": digest,
            "touched": [],
            "reset": True,
            "state": self._snapshot_state(record),
        })
        self._trim_history(record)
        return record, digest

    def restore_snapshot(self, canvas_id: str, snapshot_name: Optional[str] = None,
                         *, rev: Optional[int] = None, actor: str = "live", session_id: str = "") -> Dict[str, Any]:
        with _lock_for(self._dir(canvas_id)):
            record = self._load(canvas_id)
            target_rev = rev
            if snapshot_name:
                snaps = record.get("snapshots") or {}
                if snapshot_name not in snaps:
                    raise CanvasError("not_found", f"Snapshot '{snapshot_name}' not found")
                target_rev = int(snaps[snapshot_name])
            if target_rev is None:
                raise CanvasError("invalid_restore", "Provide snapshot_name or rev")
            match = next((h for h in record.get("history") or [] if int(h.get("rev", 0)) == target_rev), None)
            if match is None and snapshot_name:
                saved = record.get("saved_states", {}).get(str(target_rev))
                if saved is not None:
                    match = {"state": saved}
            if match is None:
                raise CanvasError("not_found", f"Revision {target_rev} is no longer in history")
            label = f"restored snapshot '{snapshot_name}' (rev {target_rev})" if snapshot_name else f"restored rev {target_rev}"
            record, digest = self._restore_state_locked(record, match["state"], actor, label)
            record["redo_stack"] = []
            self._save(canvas_id, record)
            view = self._public_view(record)
        _emit({"type": "canvas.commit", "home": str(self.home), "canvas_id": canvas_id,
               "rev": view["rev"], "actor": actor, "digest": digest,
               "session_id": session_id, "canvas": view})
        return {"canvas": view, "rev": view["rev"], "restored_rev": target_rev, "digest": digest}

    @staticmethod
    def _undo_revisions(record):
        revisions = [h["rev"] for h in record["history"]]
        available = set(revisions)
        return [r for r in record.get("undo_revs", revisions[:-1]) if r in available]

    def undo(self, canvas_id: str, steps: int = 1, *, actor: str = "live", session_id: str = "") -> Dict[str, Any]:
        n = max(1, min(20, int(steps or 1)))
        with _lock_for(self._dir(canvas_id)):
            record = self._load(canvas_id)
            hist = record.get("history") or []
            stack = self._undo_revisions(record)
            if not stack:
                raise CanvasError("nothing_to_undo", "Canvas is already at its initial revision")
            target = next(entry for entry in hist if entry["rev"] == stack[-min(n, len(stack))])
            record["undo_revs"] = stack[:-n]
            record, digest = self._restore_state_locked(
                record, target["state"], actor, f"undo {n} step(s) to rev {target['rev']}", push_redo=True
            )
            self._save(canvas_id, record)
            view = self._public_view(record)
        _emit({"type": "canvas.commit", "home": str(self.home), "canvas_id": canvas_id,
               "rev": view["rev"], "actor": actor, "digest": digest,
               "session_id": session_id, "canvas": view})
        return {"canvas": view, "rev": view["rev"], "digest": digest}

    def redo(self, canvas_id: str, *, actor: str = "live", session_id: str = "") -> Dict[str, Any]:
        with _lock_for(self._dir(canvas_id)):
            record = self._load(canvas_id)
            redo = list(record.get("redo_stack") or [])
            if not redo:
                raise CanvasError("nothing_to_redo", "Nothing to redo on this canvas")
            target_state = redo.pop()
            record["redo_stack"] = redo
            record, digest = self._restore_state_locked(record, target_state, actor, "redo")
            self._save(canvas_id, record)
            view = self._public_view(record)
        _emit({"type": "canvas.commit", "home": str(self.home), "canvas_id": canvas_id,
               "rev": view["rev"], "actor": actor, "digest": digest,
               "session_id": session_id, "canvas": view})
        return {"canvas": view, "rev": view["rev"], "digest": digest}

    def save_raster(self, canvas_id: str, png_bytes: bytes, *, expected_rev: Optional[int] = None) -> Path:
        if not png_bytes or len(png_bytes) > MAX_RASTER_BYTES:
            raise CanvasError("too_large", "PNG raster is empty or exceeds 12 MB limit")
        if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise CanvasError("invalid_png", "Payload is not a valid PNG image")
        with _lock_for(self._dir(canvas_id)):
            rec = self._load(canvas_id)
            rev = int(rec["rev"])
            if expected_rev is not None and expected_rev != rev:
                raise CanvasError("conflict", "Canvas changed during export")
        out_dir = self.home / "images"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"canvas-{self._raster_key(canvas_id, rec)}-rev{rev}.png"
        tmp = out_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(png_bytes)
        os.replace(tmp, out_path)
        return out_path

    def _raster_key(self, canvas_id, record=None):
        key = (record or self._load(canvas_id)).get("raster_key")
        return f"{canvas_id}-{key}" if key and re.fullmatch("[0-9a-f]{32}", key) else canvas_id

    def raster_at(self, canvas_id: str, rev: int) -> Optional[Path]:
        self._dir(canvas_id)  # validate before constructing a host path
        path = self.home / "images" / f"canvas-{self._raster_key(canvas_id)}-rev{int(rev)}.png"
        return path if path.is_file() and not path.is_symlink() else None

    def latest_raster(self, canvas_id: str) -> Optional[Path]:
        out_dir = self.home / "images"
        if not out_dir.is_dir():
            return None
        matches = sorted(out_dir.glob(f"canvas-{self._raster_key(canvas_id)}-rev*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0] if matches else None

    def export_svg(self, canvas_id: str, *, light: bool = False) -> str:
        """Pure-Python deterministic SVG renderer (headless / locked-phone fallback)."""
        view = self.get_canvas(canvas_id)
        nodes = view["nodes"]
        edges = view["edges"]
        groups = view["groups"]
        bg = "#F8FAFC" if light else "#0B0F17"
        fg = "#0F172A" if light else "#F1F5F9"
        stroke = "#64748B" if light else "#475569"
        fill = "#FFFFFF" if light else "#181C24"

        pos: Dict[str, Tuple[int, int, int, int]] = {}
        cols = max(1, min(4, len(nodes)))
        for idx, n in enumerate(nodes):
            pin = n.get("pin")
            info = n.get("info") or {}
            h = 56 + len(info.get("kv") or []) * 18 + (22 if info.get("badges") else 0)
            w = n.get("width", 210)
            h = n.get("height", 140 if n.get("image_id") else 84 if n.get("icon") else h)
            if n["shape"] == "circle":
                w = h = n.get("width", n.get("height", 88))
            if n.get("points"):
                w = max(1, max(p[0] for p in n["points"]))
                h = max(1, max(p[1] for p in n["points"]))
            if isinstance(pin, dict) and isinstance(pin.get("x"), (int, float)):
                x, y = int(pin["x"]), int(pin["y"])
            else:
                x = 60 + (idx % cols) * 270
                y = 60 + (idx // cols) * 160
            pos[n["id"]] = (x, y, w, h)

        min_x = min(0, min((p[0] for p in pos.values()), default=60) - 60)
        min_y = min(0, min((p[1] for p in pos.values()), default=60) - 60)
        max_x = max((p[0] + p[2] for p in pos.values()), default=720) + 60 - min_x
        max_y = max((p[1] + p[3] for p in pos.values()), default=420) + 60 - min_y
        out = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{min_x} {min_y} {max_x} {max_y}" width="{max_x}" height="{max_y}">',
            f'<rect x="{min_x}" y="{min_y}" width="{max_x}" height="{max_y}" fill="{bg}"/>',
        ]
        for g in groups:
            members = [pos[n["id"]] for n in nodes if n.get("group") == g["id"] and n["id"] in pos]
            if not members:
                continue
            gx = min(m[0] for m in members) - 18
            gy = min(m[1] for m in members) - 34
            gw = max(m[0] + m[2] for m in members) - gx + 18
            gh = max(m[1] + m[3] for m in members) - gy + 18
            out.append(f'<rect x="{gx}" y="{gy}" width="{gw}" height="{gh}" rx="12" fill="{fill}" fill-opacity="0.4" stroke="{stroke}" stroke-dasharray="6 4"/>')
            out.append(f'<text x="{gx + 12}" y="{gy + 20}" fill="{fg}" font-size="12" font-family="system-ui">{_html.escape(g.get("label") or g["id"])}</text>')
        for e in edges:
            if e["from"] not in pos or e["to"] not in pos:
                continue
            sx, sy, sw, sh = pos[e["from"]]
            tx, ty, tw, th = pos[e["to"]]
            out.append(f'<line x1="{sx + sw}" y1="{sy + sh // 2}" x2="{tx}" y2="{ty + th // 2}" stroke="{stroke}" stroke-width="1.8"/>')
        for n in nodes:
            x, y, w, h = pos[n["id"]]
            shape = n.get("shape")
            node_fill, border, text = _svg_colors(n, fill, stroke, fg)
            if shape in ("icon", "image") and any((n.get("style") or {}).get(k) for k in ("fill", "stroke")):
                out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{node_fill}" stroke="{border}" stroke-width="1.6"/>')
            if shape in ("image", "text", "circle", "icon", "line", "polygon", "path"):
                cx, cy = x + w / 2, y + h / 2 + 5
                space = max(1, h - (24 if n.get("label") else 0))
                if shape == "icon":
                    scale = min(space, w) / 24
                    cy = y + h - 6
                    out.append(f'<path transform="translate({cx - 12 * scale} {y}) scale({scale})" d="{ICON_PATHS[n["icon"]]}" fill="none" stroke="{text}" stroke-width="1.6" stroke-linejoin="round"/>')
                elif shape == "image":
                    cy = y + h - 6
                    out.append(f'<image x="{x}" y="{y}" width="{w}" height="{space}" href="{self.image_url(n["image_id"])}"/>')
                elif shape == "circle":
                    out.append(f'<circle cx="{cx}" cy="{y+h/2}" r="{w/2}" fill="{node_fill}" stroke="{border}"/>')
                elif n.get("points"):
                    tag = "polygon" if shape == "polygon" else "polyline"
                    points = " ".join(f"{x+px},{y+py}" for px, py in n["points"])
                    interior = node_fill if shape == "polygon" else "none"
                    out.append(f'<{tag} points="{points}" fill="{interior}" stroke="{border}" stroke-width="2"/>')
                if n.get("label"):
                    out.append(f'<text x="{cx}" y="{cy}" text-anchor="middle" fill="{text}" font-family="system-ui" font-size="14">{_html.escape(n["label"])}</text>')
                continue
            out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{node_fill}" stroke="{border}" stroke-width="1.6"/>')
            out.append(f'<text x="{x + 12}" y="{y + 26}" fill="{text}" font-size="13" font-weight="600" font-family="system-ui">{_html.escape(n.get("label", n["id"]))}</text>')
            ky = y + 46
            for row in (n.get("info") or {}).get("kv") or []:
                out.append(f'<text x="{x + 12}" y="{ky}" fill="{text}" font-size="11" font-family="system-ui">{_html.escape(row.get("k", ""))}: {_html.escape(row.get("v", ""))}</text>')
                ky += 18
        out.append("</svg>")
        return "".join(out)

    def export_live_page_html(self, canvas_id: str) -> str:
        """Self-contained interactive HTML page embedding canvas/runtime.js for Conduit Live Pages."""
        view = self.get_canvas(canvas_id)
        runtime_path = Path(__file__).resolve().parent / "canvas" / "runtime.js"
        runtime_js = runtime_path.read_text(encoding="utf-8") if runtime_path.is_file() else ""
        view["_assets"] = {n["image_id"]: self.image_url(n["image_id"]) for n in view["nodes"] if n.get("image_id")}
        doc_json = json.dumps(view, ensure_ascii=False).replace("</", "<\\/")
        title = _html.escape(view["title"])
        return (
            "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>{title}</title>"
            "<style>html,body,#stage{margin:0;width:100%;height:100%;background:#0B0F17;overflow:hidden;font-family:system-ui,sans-serif;}"
            "#bar{position:fixed;bottom:14px;left:50%;transform:translateX(-50%);display:flex;gap:8px;padding:6px 12px;"
            "background:rgba(15,23,42,.85);border:1px solid rgba(148,163,184,.25);border-radius:999px;backdrop-filter:blur(10px);z-index:5;}"
            "#bar button{background:none;border:none;color:#E2E8F0;font-size:12px;font-weight:600;padding:4px 8px;cursor:pointer;}"
            "</style></head><body><div id=\"stage\"></div>"
            "<div id=\"bar\"><button id=\"fit\">Fit</button><button id=\"zin\">+</button><button id=\"zout\">-</button></div>"
            f"<script>{runtime_js}</script>"
            f"<script>const DOC={doc_json};const ctrl=ConduitCanvasRuntime.mount(document.getElementById('stage'));ctrl.update(DOC);"
            "document.getElementById('fit').onclick=()=>ctrl.applyCamera({mode:'fit'});"
            "document.getElementById('zin').onclick=()=>ctrl.applyCamera({mode:'step',factor:1.2});"
            "document.getElementById('zout').onclick=()=>ctrl.applyCamera({mode:'step',factor:1/1.2});</script>"
            "</body></html>"
        )


def decode_png_data_url(data_url: str) -> bytes:
    if not isinstance(data_url, str):
        raise CanvasError("invalid_png", "Expected a PNG data URL")
    prefix = "data:image/png;base64,"
    raw = data_url[len(prefix):] if data_url.startswith(prefix) else data_url
    try:
        return base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise CanvasError("invalid_png", f"Invalid base64 PNG: {exc}") from exc
