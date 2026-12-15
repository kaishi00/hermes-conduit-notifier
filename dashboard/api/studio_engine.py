"""Conduit Studio's engine on this host (Conduit Studio on iPhone, stage 3).

A film lives where its footage is made, on the person's computer or their own
Hermes host, never a service outside their machines (Eric, 2026-12-14). A film
a bot makes here lives here: the engine, Conduit for desktop's own Studio
engine built for plain Node (hermes-conduit-desktop's src/host,
``studio_engine/studio-engine.mjs``), renders its cuts with this host's FFmpeg
and keeps its copy for the phone, so the phone directs it with the person's
computer off. To every route it is one more computer, ``hermes-host`` ("Hermes
host"): it asks ``/studio/next`` for bots' calls and keeps its films'
records with ``/studio/films`` like any computer.

This module starts it and is its only link, over its stdin and stdout, one
JSON object a line (the desktop's stdioLink.ts has the wire): each ask runs
here, in this process, on a thread of its own:

- ``http``: one of the plugin's own routes, run in-process (no key, no port);
- ``rpc``: Hermes' session API (work_broker's dispatch), for its film chats;
- ``get`` / ``send``: a route's file, written to or read from the path given,
  in the engine's own exchange folder.

It runs on a POSIX host with Node 20+ and FFmpeg, never on a hosted Hermes,
in the dashboard's process only (one per host: a lock in Studio's folder), and
only while it's wanted: it holds a film (``studio/registry.json``) or a bot
just asked to start one here (StudioStore.want_engine, from studio_tool.py).
The supervisor notes each round in the queue's ``engine.json`` (whether it
can run here, and why not), which the tool reads to send a bot's new film
here. ``GET /studio/engine`` says whether it can run here and whether it runs.
``GET /studio/films/{film}/file`` serves Conduit for desktop a film the engine
holds here: its renders, Cuts, frames, Shelf files and beats at full quality.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request, Response
from fastapi.responses import FileResponse

from . import core, studio, studio_move, workspace

logger = core.logger
router = core.router

BASE = "/api/plugins/conduit_push"
HOST_COMPUTER = "hermes-host"
WIRE_VERSION = 1
MIN_NODE = (20, 0)
# Studio's folder in the root Hermes home: films/, registry.json, engine/.
STUDIO_DIR = "studio"
CHECK_S = 15.0
TOOLS_S = 300.0
# A restart after a crash waits this long, doubling up to RESTART_MAX_S.
RESTART_S = 5.0
RESTART_MAX_S = 300.0
# The engine's first line must come within this.
HELLO_S = 30.0
ASKS_AT_ONCE = 16
# rounds a film list that can't be read keeps a running engine before it counts as none (a minute at CHECK_S)
UNREADABLE_ROUNDS = 4
# what an ask may take when the engine names no timeout of its own: a file it fetches
# waits as long as the engine waits for one (FILE_MS), any other ask a minute
ASK_S = 60.0
FILE_ASK_S = 600.0
CHUNK_BYTES = 1024 * 1024


def _engine_file() -> str:
    return os.path.join(core._plugin_root(), "studio_engine", "studio-engine.mjs")


def _host_root() -> Path:
    return studio._studio_store_class().host_root(core._calls_home())


def studio_root() -> Path:
    """Studio's folder in the root Hermes home, where the engine's films live."""
    return _host_root() / STUDIO_DIR


def _queue() -> Any:
    return studio._studio_store_class().StudioStore(core._calls_home())


def _node_version(node: str) -> Optional[Tuple[int, int]]:
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.match(r"v?(\d+)\.(\d+)", out)
    return (int(found.group(1)), int(found.group(2))) if found else None


def _hosted() -> bool:
    try:
        return workspace._managed_boundary() is not None
    except workspace._BoundaryUnknown:
        return True


def find_tools() -> Dict[str, Any]:
    """What the engine needs here: {node, ffmpeg, ffprobe} found, else {why}."""
    if os.name != "posix":
        return {"why": "Studio's engine runs on a Linux or Mac Hermes host"}
    if _hosted():
        return {"why": "This Hermes is hosted, so Studio keeps films on your computer only"}
    if not os.path.isfile(_engine_file()):
        return {"why": "This plugin install is missing Studio's engine; update the plugin"}
    node = shutil.which("node")
    version = _node_version(node) if node else None
    if not node or version is None:
        return {"why": "Studio's engine needs Node 20 or newer on the Hermes host"}
    if version < MIN_NODE:
        return {"why": f"Studio's engine needs Node 20 or newer on the Hermes host (it has {version[0]}.{version[1]})"}
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return {"why": "Studio's engine needs FFmpeg on the Hermes host"}
    return {"node": node, "ffmpeg": ffmpeg, "ffprobe": ffprobe}


def _films_held(root: Path) -> int:
    """How many films the engine holds; -1 when its list is corrupt or unreadable (not a list, say)."""
    try:
        listed = json.loads((root / "registry.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except (OSError, ValueError):
        return -1
    return len(listed) if isinstance(listed, list) else -1


# What a desktop may load of a film held here: the folders of its .conduit-studio
# holding pictures, clips and sounds, never its record, logs or agents' keys.
FILE_DIRS = {"cuts", "renders", "shelf", "frames", "beats"}
FILE_TYPES = {
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm", ".m4v": "video/mp4",
    ".mkv": "video/x-matroska", ".avi": "video/x-msvideo", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif", ".heic": "image/heic",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".ogg": "audio/ogg", ".flac": "audio/flac", ".json": "application/json",
}


def film_file(root: Path, film: str, f: str) -> Optional[Tuple[Path, str]]:
    """A file of a film the engine holds, by its path in the film's
    ``.conduit-studio`` (``cuts/working-3f.mp4``), with its type; None for a
    film not held here, a path outside those folders or a file that's gone."""
    try:
        listed = json.loads((root / "registry.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = next((e for e in listed if isinstance(e, dict) and e.get("id") == film
                  and isinstance(e.get("folder"), str)), None) if isinstance(listed, list) else None
    parts = f.replace("\\", "/").split("/")
    if entry is None or len(parts) < 2 or "\0" in f or any(p in ("", ".", "..") for p in parts):
        return None
    try:
        films = (root / "films").resolve()
        data = (Path(entry["folder"]) / ".conduit-studio").resolve()
        path = (data / "/".join(parts)).resolve()
    except (OSError, ValueError):
        return None
    # the film's folder is one of the engine's own, and what a name leads to (a link inside it too) is judged where it
    # lands: in one of those folders, of a media type (JSON only for the beats the engine writes), never the record
    if films not in data.parents or data not in path.parents or not path.is_file():
        return None
    landed = path.relative_to(data).parts
    suffix = path.suffix.lower()
    kind = FILE_TYPES.get(suffix)
    if len(landed) < 2 or landed[0] not in FILE_DIRS or kind is None or (suffix == ".json" and landed[0] != "beats"):
        return None
    return path, kind


def wanted(root: Path, queue: Any, unknown_held: bool = False) -> bool:
    """Whether the engine should run: it holds a film, or a bot just asked to start one here. A list that can't
    be read counts as held while ``unknown_held`` (the supervisor's engine is running and the list hasn't been
    unreadable for long), so a bad read never stops a running engine, and never starts one."""
    held = _films_held(root)
    return held > 0 or (held < 0 and unknown_held) or queue.engine_wanted()


# --- The bridge: each of the engine's asks, run in this process -------------

_app: Any = None
_app_lock = threading.Lock()


def _plugin_app() -> Any:
    """The plugin's routes as one app, mounted where Hermes mounts them."""
    global _app
    with _app_lock:
        if _app is None:
            from fastapi import FastAPI

            app = FastAPI()
            app.include_router(core.router, prefix=BASE)
            _app = app
        return _app


async def _asgi(method: str, path: str, body: Optional[Callable[[], Any]], content_type: str,
                sink: Optional[Any] = None, size: Optional[int] = None) -> Tuple[int, Dict[str, str], bytes]:
    """One request to the plugin's routes; ``body`` yields the request's bytes in chunks, read only as the route
    takes them when ``size`` gives their length (a file of up to a GB never sits in memory), ``sink`` takes the
    response's (else they come back)."""
    if not path.startswith(BASE + "/"):
        return 404, {}, b'{"detail":"Not Found"}'
    route, _, query = path.partition("?")
    if size is None:
        chunks = list(body()) if body else []
        size = sum(len(c) for c in chunks)
        stream: Any = iter(chunks)
    else:
        stream = iter(body()) if body else iter(())
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": route, "raw_path": route.encode(), "query_string": query.encode(), "root_path": "",
             "headers": [(b"host", b"studio-engine"), (b"content-type", content_type.encode()),
                         (b"content-length", str(size).encode()), (b"x-conduit-studio-engine", b"1")],
             "client": ("127.0.0.1", 0), "server": ("127.0.0.1", 0)}
    done = asyncio.Event()
    # one chunk read ahead, so each says whether more follow
    ahead: List[Any] = [next(stream, b"")]

    async def receive() -> Dict[str, Any]:
        if ahead:
            chunk = ahead.pop()
            following = next(stream, None)
            if following is not None:
                ahead.append(following)
            return {"type": "http.request", "body": chunk, "more_body": bool(ahead)}
        # nobody leaves early: the client "disconnects" only once the answer is whole
        await done.wait()
        return {"type": "http.disconnect"}

    status, headers, out = 500, {}, []

    async def send(message: Dict[str, Any]) -> None:
        nonlocal status, headers
        if message["type"] == "http.response.start":
            status = int(message["status"])
            headers = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            data = message.get("body", b"")
            if data:
                if sink is not None and status < 400:
                    sink.write(data)
                else:
                    out.append(data)
            if not message.get("more_body"):
                done.set()

    try:
        await _plugin_app()(scope, receive, send)
    finally:
        done.set()
    return status, headers, b"".join(out)


def _detail(status: int, raw: bytes) -> str:
    try:
        detail = json.loads(raw).get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str) and detail:
        return detail[:500]
    return f"Hermes answered {status}"


def _file_chunks(path: str) -> Callable[[], Any]:
    def read() -> Any:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(CHUNK_BYTES)
                if not chunk:
                    return
                yield chunk
    return read


def _inside(exchange: Path, file: Any) -> Optional[Path]:
    """A file the engine names, only in its own exchange folder."""
    if not isinstance(file, str) or not file:
        return None
    path = Path(file).resolve()
    return path if path.parent == exchange.resolve() else None


def _broker_home(profile: Any) -> Path:
    root = _host_root()
    name = profile if isinstance(profile, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", profile or "") else "default"
    return root if name == "default" else root / "profiles" / name


def _run(ask: Dict[str, Any], request: Any) -> Tuple[int, Dict[str, str], bytes]:
    """Runs one ask's request no longer than the engine waits for it (its ``timeout``, in ms): past that the
    engine has given up on it, so its thread is let go rather than held by a route that never answers."""
    fallback = FILE_ASK_S if ask.get("t") == "get" else ASK_S
    try:
        limit = float(ask.get("timeout")) / 1000.0
    except (TypeError, ValueError):
        limit = fallback
    if not 0 < limit <= 24 * 3600:
        limit = fallback
    try:
        return asyncio.run(asyncio.wait_for(request, limit))
    except asyncio.TimeoutError:
        return 504, {}, json.dumps({"detail": f"Conduit's plugin didn't answer within {round(limit)} s"}).encode()


def answer(ask: Dict[str, Any], exchange: Path) -> Dict[str, Any]:
    """The plugin's answer to one of the engine's asks (without its id)."""
    kind = ask.get("t")
    try:
        if kind == "http":
            method = str(ask.get("method") or "GET").upper()
            has_body = "body" in ask
            raw = json.dumps(ask.get("body")).encode() if has_body else b""
            status, _, out = _run(ask, _asgi(method, str(ask.get("path") or ""), (lambda: [raw]) if has_body else None,
                                             "application/json"))
            if status >= 400:
                return {"ok": False, "status": status, "error": _detail(status, out)}
            try:
                value = json.loads(out) if out else None
            except ValueError:
                value = out.decode("utf-8", "replace")
            return {"ok": True, "value": value}
        if kind in ("get", "send"):
            file = _inside(exchange, ask.get("file"))
            if file is None:
                return {"ok": False, "error": "The engine named a file outside its folder"}
            path = str(ask.get("path") or "")
            if kind == "send":
                method = "PUT" if re.search(r"/studio/films/[^/]+/preview", path) else "POST"
                status, _, out = _run(ask, _asgi(method, path, _file_chunks(str(file)), "application/octet-stream",
                                                 size=file.stat().st_size))
                if status >= 400:
                    return {"ok": False, "status": status, "error": _detail(status, out)}
                try:
                    return {"ok": True, "value": json.loads(out) if out else None}
                except ValueError:
                    return {"ok": True, "value": None}
            with open(file, "wb") as handle:
                status, headers, out = _run(ask, _asgi("GET", path, None, "application/json", sink=handle))
            if status >= 400:
                file.unlink(missing_ok=True)
                return {"ok": False, "status": status, "error": _detail(status, out)}
            return {"ok": True, "type": headers.get("content-type") or "application/octet-stream",
                    "size": file.stat().st_size}
        if kind == "rpc":
            params = ask.get("params") if isinstance(ask.get("params"), dict) else {}
            broker = core._plugin_package_module("work_broker")
            value = broker.Broker(_broker_home(params.get("profile")))._dispatch(str(ask.get("method") or ""), params)
            return {"ok": True, "value": value}
    except Exception as exc:  # noqa: BLE001 — the engine hears it, as from a refusing route
        code = getattr(exc, "code", None)
        return {"ok": False, "error": str(exc)[:500] or type(exc).__name__,
                **({"status": code} if isinstance(code, int) and 400 <= code < 600 else {})}
    return {"ok": False, "error": f"Studio's engine asked for {kind!r}, which this plugin doesn't know"}


# --- The supervisor ----------------------------------------------------------


class _Engine:
    """One run of the engine: its process and the threads that read it."""

    def __init__(self, process: subprocess.Popen, exchange: Path) -> None:
        self.process = process
        self.exchange = exchange
        self.hello: Optional[Dict[str, Any]] = None
        self.heard = threading.Event()
        self._write = threading.Lock()
        self._pool = ThreadPoolExecutor(ASKS_AT_ONCE, thread_name_prefix="conduit-studio-engine-ask")
        threading.Thread(target=self._read, name="conduit-studio-engine", daemon=True).start()
        threading.Thread(target=self._log, name="conduit-studio-engine-log", daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            try:
                ask = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ask, dict):
                continue
            if ask.get("t") == "hello":
                if ask.get("v") != WIRE_VERSION:
                    logger.warning("Conduit Studio: the engine speaks wire %r, this plugin %d; stopping it",
                                   ask.get("v"), WIRE_VERSION)
                    self.stop()
                    return
                self.hello = ask
                self.heard.set()
                continue
            if isinstance(ask.get("id"), int):
                self._pool.submit(self._answer, ask)
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _answer(self, ask: Dict[str, Any]) -> None:
        reply = {"id": ask["id"], **answer(ask, self.exchange)}
        self.send(reply)

    def _log(self) -> None:
        for line in self.process.stderr:
            text = line.rstrip()
            if text:
                logger.info("Conduit Studio engine: %s", text[:2000])

    def send(self, message: Dict[str, Any]) -> None:
        data = json.dumps(message) + "\n"
        with self._write:
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (OSError, ValueError):
                pass

    def running(self) -> bool:
        return self.process.poll() is None

    def stop(self, wait: float = 10.0) -> None:
        if not self.running():
            return
        self.send({"t": "stop"})
        try:
            self.process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self.process.wait(wait)
        except subprocess.TimeoutExpired:
            self.process.kill()


class Supervisor:
    """Keeps one engine running on this host while it's wanted."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.engine: Optional[_Engine] = None
        self.why: str = ""
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._held: Any = None
        self._backoff = RESTART_S
        self._next_start = 0.0
        self._unreadable = 0
        self._tools: Optional[Dict[str, Any]] = None
        self._tools_at = 0.0

    def ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            thread = threading.Thread(target=self._run, name="conduit-studio-supervisor", daemon=True)
            thread.start()
            self._thread = thread

    def _run(self) -> None:
        while not core.superseded():
            try:
                self.check()
            except Exception:  # noqa: BLE001 — tried again next round
                logger.warning("Conduit Studio: the engine's supervisor failed a round", exc_info=True)
            time.sleep(CHECK_S)
        # A newer load of these files (an update Hermes loaded in place) runs the engine from its
        # own code: this load's stops and lets go of the host's lock for it.
        self.retire()

    def retire(self) -> None:
        with self._lock:
            engine, self.engine = self.engine, None
            self._thread = None
        if engine is not None:
            with contextlib.suppress(Exception):
                engine.stop()
        self._unlock()

    def _lock_file(self, root: Path) -> bool:
        """One engine per host: held by this process while its engine runs."""
        if self._held is not None:
            return True
        import fcntl

        (root / "engine").mkdir(parents=True, exist_ok=True)
        handle = open(root / "engine" / "supervisor.lock", "a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._held = handle
        return True

    def _unlock(self) -> None:
        if self._held is not None:
            self._held.close()
            self._held = None

    def tools(self) -> Dict[str, Any]:
        """find_tools, looked at again every TOOLS_S (a Node or FFmpeg installed since)."""
        now = self.clock()
        if self._tools is None or now - self._tools_at >= TOOLS_S:
            self._tools, self._tools_at = find_tools(), now
        return self._tools

    def check(self) -> None:
        """One round: start the engine when it's wanted and can run, stop it when it isn't wanted."""
        root = studio_root()
        queue = _queue()
        engine = self.engine
        self._unreadable = self._unreadable + 1 if _films_held(root) < 0 else 0
        want = wanted(root, queue, unknown_held=engine is not None and self._unreadable <= UNREADABLE_ROUNDS)
        tools = self.tools()
        self.why = tools.get("why", "")
        queue.note_engine("why" not in tools, self.why)
        try:
            studio_move.sweep_now_and_then()
        except OSError:
            pass
        if engine is not None and not engine.running():
            logger.warning("Conduit Studio: the engine stopped (exit %s); starting it again in %.0f s",
                           engine.process.returncode, self._backoff)
            self.engine = engine = None
            # another dashboard may start one meanwhile; this one takes the lock again before its next start
            self._unlock()
            self._next_start = self.clock() + self._backoff
            self._backoff = min(RESTART_MAX_S, self._backoff * 2)
        if engine is not None:
            if not want:
                engine.stop()
                self.engine = None
                self._unlock()
            return
        if not want or "why" in tools or self.clock() < self._next_start:
            return
        if not self._lock_file(root):
            return
        self.engine = self.start(root, tools)

    def start(self, root: Path, tools: Dict[str, Any]) -> Optional[_Engine]:
        exchange = root / "engine" / "exchange"
        exchange.mkdir(parents=True, exist_ok=True)
        env = {key: value for key, value in os.environ.items()
               if key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ")}
        authority = core._gateway_runner() is not None and \
            getattr(core._gateway_runner(), "session_authority", None) is not None
        env.update({"STUDIO_ROOT": str(root), "STUDIO_FFMPEG": tools["ffmpeg"], "STUDIO_FFPROBE": tools["ffprobe"],
                    "STUDIO_AUTHORITY": "1" if authority else "0"})
        process = subprocess.Popen([tools["node"], _engine_file()], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, bufsize=1, env=env, cwd=str(root),
                                   start_new_session=True)
        engine = _Engine(process, exchange)
        if not engine.heard.wait(HELLO_S):
            logger.warning("Conduit Studio: the engine didn't start (no hello in %.0f s)", HELLO_S)
            engine.stop(2.0)
            self._next_start = self.clock() + self._backoff
            self._backoff = min(RESTART_MAX_S, self._backoff * 2)
            return None
        self._backoff = RESTART_S
        logger.info("Conduit Studio: the engine runs (%s)", (engine.hello or {}).get("version"))
        return engine

    def state(self) -> Dict[str, Any]:
        root = studio_root()
        tools = self.tools()
        engine = self.engine
        return {"can": "why" not in tools, **({"why": tools["why"]} if "why" in tools else {}),
                "running": bool(engine and engine.running() and engine.hello), "computer": HOST_COMPUTER,
                "films": max(0, _films_held(root))}


supervisor = Supervisor()

if "hermes_cli.web_server" in sys.modules and os.environ.get("HERMES_PLUGIN_HOST_PROCESS") != "1":
    # Loaded by the dashboard (not a test, the CLI or a profile's plugin host): the engine's films get their
    # cuts whoever is connected.
    supervisor.ensure_started()


@router.get("/studio/engine")
async def get_studio_engine(request: Request, response: Response) -> Dict[str, Any]:
    """Whether Studio's engine can run on this host (and why not), and whether it runs now."""
    studio._owner_only(request)
    response.headers["Cache-Control"] = "no-store"
    supervisor.ensure_started()
    return {"ok": True, **(await asyncio.to_thread(supervisor.state))}


@router.get("/studio/films/{film}/file")
async def get_studio_film_file(request: Request, film: str, f: str) -> Any:
    """A file of a film the engine holds here, at full quality, for Conduit for
    desktop's Studio window; ranges for its players."""
    studio._owner_only(request)
    studio._films_here()
    await core._scoped_acquire(studio._studio_limiter, None)
    found = await asyncio.to_thread(film_file, studio_root(), film, f)
    if found is None:
        raise HTTPException(status_code=404, detail="No such Studio file", headers=studio.NO_CACHE)
    path, kind = found
    return FileResponse(path, media_type=kind, headers=studio.NO_CACHE)
