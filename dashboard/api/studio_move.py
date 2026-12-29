"""Moving a Conduit Studio film between the person's computer and this host
(Conduit Studio on iPhone, stage 4).

A film lives where its footage is made (Eric, 2026-12-14), and moving it is
a copy of its folder that the person asks for in Studio's film menu, never
automatic. Studio's engine on this host (studio_engine.py) takes a film that
arrives and gives up one that leaves; Conduit for desktop does the rest.

To the host: desktop lists the folder's files with their sizes and SHA-256
(``POST /studio/moves``). Files this host already has with the same size and
hash (a bot's own clips, another film's) are linked or copied into the move
here, so only the rest is sent (``POST /studio/moves/{move}/file``); the
answer says how much that is and how much room the host has, which desktop
shows before anything is sent. ``POST /studio/moves/{move}/done`` hands the
whole folder to the engine, which opens it as one of its films (the paths in
its record moved to their new place) and says so in the move
(``GET /studio/moves/{move}``).

To the computer: desktop reads the film's files from the engine's folder
(``/studio/moves/out/{film}``), then ``.../release`` has the engine let it
go, so the film has one home again.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from fastapi import HTTPException, Request, Response
from fastapi.responses import FileResponse

from . import core, studio, studio_engine

router = core.router

ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_FILES = 20000
MAX_FILE_BYTES = 8 * 1024 ** 3
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
# a file this small is sent, not looked for
REUSE_MIN_BYTES = 64 * 1024
# a move's own files, one request each, under a limit of their own: a film of thousands of files goes as fast as the
# link carries it, and never takes the slots the bots' Studio calls need (the computer waits out a 429 and tries again)
MOVE_FILE_LIMIT = 3000
MOVE_FILE_WINDOW_S = 60.0
_move_file_limiter = core._MintLimiter(MOVE_FILE_LIMIT, MOVE_FILE_WINDOW_S,
                                       message="Too many Studio requests; try again shortly")
# what a look for files the host already has reads at most
SCAN_FILES = 400_000
SCAN_S = 90.0
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", ".cache", "backups", "proc", "sys"}
# Studio's own folders that stay where the film was, made again where it goes (the small copies it plays, its exports
# and its shelf clips' stills, files the engine is still writing among them), and its own files that belong to the
# host (where its copy for the phone went, Codex's and Claude Code's sessions here): as the desktop's move leaves
# them (move.ts)
STAYS_IN_DATA = {"proxies", "export", "stills"}
LOCAL_FILES = {"mirror.json", "codex.json", "claude.json", "claude-mcp.json"}
# files Studio is still writing in its own folder, gone before they'd be fetched, so a bring-back listing one would
# stop (a render or cut before its rename, the picture before its sound, the frames it spills while composing, a
# cut's list, a still before its rename, a frame it looks at for a moment); and a record a crash left before its
# rename (the mirror's among them), which isn't the film's: as move.ts leaves them
BEING_WRITTEN = re.compile(r"\.(part|tmp|v)\.mp4$|\.mp4\.txt$|\.frames$|\.(part|tmp)$|^\.mirror\.\d+\.json$|\.\d+\.\d+\.jpg$|^tmp-.*\.png$")
# room the host keeps free after a move
KEEP_FREE = 2 * 1024 ** 3
# a move nobody wrote to in a day (stopped without a DELETE, a computer that went away) is cleared
MOVE_KEEP_S = 24 * 3600
# a move with any of these was handed to the engine (taken.json: the engine took it; stopped.json: the person stopped it)
HANDED = ("ready.json", "taken.json", "stopped.json", "adopted.json", "failed.json")
# a film the computer took is set aside by the engine (engine/released), kept a week in case its copy there is lost
RELEASED_KEEP_S = 7 * 24 * 3600
# one move looks for files at a time: a second waits for it rather than walking the disk alongside
_starting = threading.Lock()
# A done and a stop decide a move's handover one at a time: two dones at once could both pass the check, and the
# second write ready.json again after the engine had taken the first, for a stop to then remove
_handover = threading.Lock()


def _moves() -> Path:
    return studio_engine.studio_root() / "engine" / "moves"


def _releases() -> Path:
    return studio_engine.studio_root() / "engine" / "releases"


def _no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _bad(status: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status, detail=detail, headers=studio.NO_CACHE)


def clean_rel(path: Any) -> str:
    """A file's path in the film's folder, relative and plain, else ValueError."""
    if not isinstance(path, str) or not path or len(path) > 1024 or "\x00" in path:
        raise ValueError("bad path")
    parts = path.replace("\\", "/").split("/")
    if parts[0] == "" or re.match(r"^[A-Za-z]:$", parts[0]) or any(p in ("", ".", "..") for p in parts):
        raise ValueError("bad path")
    return "/".join(parts)


def clean_name(name: Any) -> str:
    """The folder name a film keeps here."""
    text = os.path.basename(str(name or "").replace("\\", "/")).strip()
    text = re.sub(r"[^\w .()-]+", "-", text).strip(". ")[:80]
    return text or "Film"


def _manifest(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict) or not ID_RE.match(str(body.get("film") or "")):
        raise _bad(400, "Send {film, title, folder, files}")
    files = body.get("files")
    if not isinstance(files, list) or not files or len(files) > MAX_FILES:
        raise _bad(400, f"A film moves with 1 to {MAX_FILES} files")
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in files:
        try:
            rel = clean_rel(item.get("path") if isinstance(item, dict) else None)
        except ValueError:
            raise _bad(400, "A file's path must be inside the film's folder")
        size, sha = item.get("size"), str(item.get("sha256") or "").lower()
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > MAX_FILE_BYTES or not SHA_RE.match(sha):
            raise _bad(400, "Each file needs its size and SHA-256")
        if rel.lower() in seen:
            raise _bad(400, "A file is listed twice")
        seen.add(rel.lower())
        out.append({"path": rel, "size": size, "sha256": sha})
    return {"film": body["film"], "title": str(body.get("title") or "Film")[:200],
            "folder": clean_name(body.get("folder") or body.get("title")), "files": out}


def _sha256(path: Path, deadline: float) -> Optional[str]:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
                if time.monotonic() > deadline:
                    return None
    except OSError:
        return None
    return digest.hexdigest()


def _roots() -> List[Path]:
    roots = []
    for root in (studio._studio_store_class().host_root(core._calls_home()), Path.home()):
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved.is_dir() and not any(resolved == r or r in resolved.parents for r in roots):
            roots = [r for r in roots if resolved not in r.parents] + [resolved]
    return roots


def find_here(wanted: Iterable[Dict[str, Any]], roots: Iterable[Path], skip: Path,
              budget_s: float = SCAN_S) -> Dict[str, Path]:
    """Files this host already has, by the SHA-256 the move lists: only a
    file of a size the move lists is read. ``skip`` (the moves themselves) is
    never looked in."""
    by_size: Dict[int, set] = {}
    for item in wanted:
        if item["size"] >= REUSE_MIN_BYTES:
            by_size.setdefault(item["size"], set()).add(item["sha256"])
    found: Dict[str, Path] = {}
    if not by_size:
        return found
    deadline = time.monotonic() + budget_s
    seen = 0
    skip = skip.resolve()
    for root in roots:
        for folder, dirs, names in os.walk(root, followlinks=False):
            # a tree of empty folders still counts against the budget
            seen += 1
            if seen > SCAN_FILES or time.monotonic() > deadline:
                return found
            here = Path(folder)
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and (here / d).resolve() != skip]
            for name in names:
                seen += 1
                if seen > SCAN_FILES or time.monotonic() > deadline:
                    return found
                path = here / name
                try:
                    if path.is_symlink():
                        continue
                    size = path.stat().st_size
                except OSError:
                    continue
                hashes = by_size.get(size)
                if not hashes or hashes <= set(found):
                    continue
                sha = _sha256(path, deadline)
                if sha in hashes and sha not in found:
                    found[sha] = path
    return found


def _place(source: Path, target: Path) -> None:
    """A file the host has already, put in the move: media linked, the records copied, since the engine rewrites
    them in place (a link would change the copy it came from too)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.suffix.lower() != ".json":
        try:
            os.link(source, target)
            return
        except OSError:
            pass
    shutil.copyfile(source, target)


_swept_at = 0.0


def sweep_now_and_then() -> None:
    """sweep_moves at most hourly, from the supervisor's rounds, so a stopped move is cleared without a new one."""
    global _swept_at
    now = time.time()
    if now - _swept_at >= 3600:
        _swept_at = now
        sweep_moves(now)


def sweep_moves(now: Optional[float] = None) -> None:
    """Moves left over a day and films set aside over a week: neither holds the host's disk for good."""
    now = time.time() if now is None else now
    for root, keep in ((_moves(), MOVE_KEEP_S), (_moves().parent / "released", RELEASED_KEEP_S)):
        try:
            folders = list(root.iterdir())
        except OSError:
            continue
        for folder in folders:
            try:
                if folder.is_dir() and not folder.is_symlink() and now - _set_at(folder) > keep:
                    shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                continue


def _set_at(folder: Path) -> float:
    """When a folder was put where it is: a set-aside film by the time in its name (``Anime-1797286907347``,
    since a rename keeps the folder's own time), anything else by its time."""
    stamp = re.search(r"-(\d{13})$", folder.name)
    return int(stamp.group(1)) / 1000 if stamp else folder.stat().st_mtime


def start_move(body: Any) -> Dict[str, Any]:
    tools = studio_engine.supervisor.tools()
    if "why" in tools:
        raise _bad(409, tools["why"])
    manifest = _manifest(body)
    if not _starting.acquire(blocking=False):
        raise _bad(409, "Another move is getting ready on this host; try again in a minute")
    try:
        return _start(manifest)
    finally:
        _starting.release()


def _holds(film: str) -> bool:
    try:
        _held(film)
        return True
    except HTTPException:
        return False


def _start(manifest: Dict[str, Any]) -> Dict[str, Any]:
    # a film the engine holds already isn't sent again: a second copy would be dropped for the one here, its edits
    # with it
    if _holds(manifest["film"]):
        raise _bad(409, "Studio on this host has that film already. Bring it to the computer first, then send it again")
    sweep_moves()
    move = hashlib.sha256(os.urandom(16)).hexdigest()[:20]
    folder = _moves() / move
    staging = folder / "staging"
    staging.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    found = find_here(manifest["files"], _roots(), _moves())
    reused = 0
    need: List[str] = []
    need_bytes = 0
    for item in manifest["files"]:
        source = found.get(item["sha256"])
        if source is not None:
            try:
                _place(source, staging / item["path"])
                reused += item["size"]
                continue
            except OSError:
                pass
        need.append(item["path"])
        need_bytes += item["size"]
    free = shutil.disk_usage(studio_engine.studio_root()).free
    return {"move": move, "need": need, "need_bytes": need_bytes, "reused_bytes": reused,
            "free_bytes": free, "fits": need_bytes + KEEP_FREE <= free}


def _move_folder(move: str) -> Path:
    if not re.match(r"^[0-9a-f]{20}$", move or ""):
        raise _bad(404, "No such move")
    folder = _moves() / move
    if not (folder / "manifest.json").is_file():
        raise _bad(404, "No such move")
    return folder


def _manifest_of(folder: Path) -> Dict[str, Any]:
    """The move's list, as start_move wrote it; one cut short (a full disk) is no move."""
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _bad(404, "No such move")
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        raise _bad(404, "No such move")
    return manifest


def _listed(folder: Path, path: str) -> Dict[str, Any]:
    try:
        rel = clean_rel(path)
    except ValueError:
        raise _bad(400, "That path isn't in the move")
    manifest = _manifest_of(folder)
    item = next((f for f in manifest["files"] if f["path"] == rel), None)
    if item is None:
        raise _bad(400, "That path isn't in the move")
    return item


def finish_move(move: str, body: Any) -> Dict[str, Any]:
    with _handover:
        return _finish_move(move, body)


def _finish_move(move: str, body: Any) -> Dict[str, Any]:
    folder = _move_folder(move)
    # a done sent again (a retry after a slow answer) changes nothing once the move was handed over
    if any((folder / name).exists() for name in HANDED):
        return {"ok": True}
    manifest = _manifest_of(folder)
    staging = folder / "staging"
    missing = [f["path"] for f in manifest["files"] if not (staging / f["path"]).is_file()]
    if missing:
        raise _bad(409, f"{len(missing)} files haven't arrived yet")
    origin = body.get("from") if isinstance(body, dict) else None
    if not isinstance(origin, str) or not origin or len(origin) > 4096:
        raise _bad(400, "Send {from}: where the folder was")
    # whole or not there: the engine reads ready.json as soon as it appears
    part = folder / "ready.json.part"
    part.write_text(json.dumps({"from": origin, "at": time.time()}), encoding="utf-8")
    os.replace(part, folder / "ready.json")
    studio_engine._queue().want_engine()
    return {"ok": True}


def move_state(move: str) -> Dict[str, Any]:
    folder = _move_folder(move)
    for name, state in (("adopted.json", "adopted"), ("failed.json", "failed")):
        try:
            return {"state": state, **json.loads((folder / name).read_text(encoding="utf-8"))}
        except (OSError, ValueError):
            pass
    # stopped, but its folder couldn't all go: it's as gone as a stop that removed it
    if (folder / "stopped.json").exists():
        raise _bad(404, "No such move")
    return {"state": "ready" if any((folder / name).is_file() for name in ("ready.json", "taken.json")) else "sending"}


def _handed_why(folder: Path) -> Optional[str]:
    if (folder / "stopped.json").exists():
        return "That move was stopped"
    if any((folder / name).exists() for name in HANDED):
        return "That move was handed to the engine already"
    return None


def _keep_file(folder: Path, part: Path, path: str) -> None:
    # under the handover lock, so a done can't hand staging over between the check and the file going in
    with _handover:
        # stopped and removed while the file came: refused, with nothing made again where the move was
        if not (folder / "manifest.json").is_file():
            raise _bad(404, "No such move")
        why = _handed_why(folder)
        if why:
            raise _bad(409, why)
        target = folder / "staging" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, target)


def _held(film: str) -> Path:
    if not ID_RE.match(film or ""):
        raise _bad(404, "No such film")
    root = studio_engine.studio_root()
    try:
        listed = json.loads((root / "registry.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        listed = []
    entry = next((e for e in listed if isinstance(e, dict) and e.get("id") == film and isinstance(e.get("folder"), str)),
                 None) if isinstance(listed, list) else None
    if entry is None:
        raise _bad(404, "This host's Studio doesn't hold that film")
    folder = Path(entry["folder"]).resolve()
    if (root / "films").resolve() not in folder.parents or not folder.is_dir():
        raise _bad(404, "This host's Studio doesn't hold that film")
    return folder


def film_files(film: str) -> Dict[str, Any]:
    folder = _held(film)
    files = []
    data = folder / ".conduit-studio"
    for here, dirs, names in os.walk(folder, followlinks=False):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (Path(here) == data and d in STAYS_IN_DATA)]
        for name in names:
            path = Path(here) / name
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(folder).as_posix()
            # the host's own, and files on their way
            if ((Path(here) == data and name in LOCAL_FILES) or name.endswith(".conduit-part")
                    or (rel.startswith(".conduit-studio/") and BEING_WRITTEN.search(name))):
                continue
            try:
                st = path.stat()
            except OSError:
                # gone while the folder was read (a render the person deleted): not part of the film now
                continue
            # its time too, so the computer can tell a same-size save made while the film came
            files.append({"path": rel, "size": st.st_size, "mtime": int(st.st_mtime_ns // 1_000_000)})
            if len(files) > MAX_FILES:
                raise _bad(413, "That film has too many files to move")
    return {"folder": folder.name, "from": str(folder), "files": files, "bytes": sum(f["size"] for f in files)}


def film_file_path(film: str, path: str) -> Path:
    folder = _held(film)
    try:
        rel = clean_rel(path)
    except ValueError:
        raise _bad(404, "No such file")
    found = (folder / rel).resolve()
    if folder not in found.parents or not found.is_file():
        raise _bad(404, "No such file")
    return found


def release(film: str) -> Dict[str, Any]:
    _held(film)
    _releases().mkdir(parents=True, exist_ok=True)
    (_releases() / f"{film}.json").write_text(json.dumps({"at": time.time()}), encoding="utf-8")
    studio_engine._queue().want_engine()
    return {"ok": True}


async def _run(fn: Any) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(fn)
    except HTTPException:
        raise
    except OSError as exc:
        raise _bad(500, f"Studio couldn't do that here: {exc.strerror or exc}")


async def _guard(request: Request, file: bool = False) -> None:
    studio._owner_only(request)
    studio._films_here()
    # a move reads and writes a whole folder: Studio's own limit, as its other routes have, and its files their own
    await core._scoped_acquire(_move_file_limiter if file else studio._studio_limiter, None)


@router.post("/studio/moves")
async def post_studio_move(request: Request, response: Response) -> Dict[str, Any]:
    """A film's folder coming to this host: ``{film, title, folder, files:
    [{path, size, sha256}]}``. Answers what to send and the room there is."""
    await _guard(request)
    _no_cache(response)
    body = await core._read_json_body(request, MAX_MANIFEST_BYTES)
    return {"ok": True, **(await _run(lambda: start_move(body)))}


@router.post("/studio/moves/{move}/file")
async def post_studio_move_file(request: Request, response: Response, move: str, path: str) -> Dict[str, Any]:
    """One of the move's files, checked against its size and SHA-256."""
    await _guard(request, file=True)
    _no_cache(response)
    folder = await asyncio.to_thread(_move_folder, move)
    # a file sent again after the move was handed over never makes a second staging folder
    why = await asyncio.to_thread(_handed_why, folder)
    if why:
        raise _bad(409, why)
    item = await asyncio.to_thread(_listed, folder, path)
    part = folder / f".{os.urandom(6).hex()}.part"
    try:
        # A short file is the size-and-hash check's to refuse, in its own words; a length declared
        # past the listed size is still refused at once, as before (a sender's length is never a guess).
        written = await studio._stream_into(request, part, item["size"], whole=False)
        # an 8 GB file hashes in its own time; only a different one is refused
        if written != item["size"] or await asyncio.to_thread(_sha256, part, time.monotonic() + 3600) != item["sha256"]:
            raise _bad(400, "That file didn't arrive whole")
        # handed over while this one came: the engine may have taken staging already
        await asyncio.to_thread(_keep_file, folder, part, item["path"])
    except OSError as exc:
        raise _bad(500, f"Studio couldn't keep that file here: {exc.strerror or exc}")
    finally:
        studio._unlink_quietly(part)
    return {"ok": True}


@router.post("/studio/moves/{move}/done")
async def post_studio_move_done(request: Request, response: Response, move: str) -> Dict[str, Any]:
    """Every file is here: the engine takes the film (``{from}``: where its folder was)."""
    await _guard(request)
    _no_cache(response)
    body = await core._read_json_body(request, 16 * 1024)
    return await _run(lambda: finish_move(move, body))


@router.get("/studio/moves/{move}")
async def get_studio_move(request: Request, response: Response, move: str) -> Dict[str, Any]:
    """Where the move stands: sending, ready, adopted (``{film}``) or failed (``{why}``)."""
    await _guard(request)
    _no_cache(response)
    return {"ok": True, **(await _run(lambda: move_state(move)))}


@router.delete("/studio/moves/{move}")
async def delete_studio_move(request: Request, response: Response, move: str) -> Dict[str, Any]:
    """The person stopped a move; refused (409) once the engine took it, or is taking it."""
    await _guard(request)
    _no_cache(response)

    def drop() -> Dict[str, Any]:
        with _handover:
            return _drop_move(move)

    return await _run(drop)


def _drop_move(move: str) -> Dict[str, Any]:
    folder = _move_folder(move)
    if (folder / "adopted.json").exists():
        raise _bad(409, "The host already took that film")
    # A handed-over move is stopped by renaming its ready.json, as the engine takes one by renaming it to
    # taken.json: one of the two wins, so a stop never removes a film the engine is putting among its films.
    try:
        os.replace(folder / "ready.json", folder / "stopped.json")
    except FileNotFoundError:
        if (folder / "taken.json").exists() and not (folder / "failed.json").exists():
            raise _bad(409, "The host is taking that film already")
        # stopped while its files still came: marked the same way, so a folder that can't all go still reads as
        # stopped (the lock keeps a done from handing it over meanwhile)
        try:
            (folder / "stopped.json").write_text("{}", encoding="utf-8")
        except OSError:
            pass
    except OSError as exc:
        raise _bad(500, f"Studio couldn't stop that move: {exc.strerror or exc}")
    shutil.rmtree(folder, ignore_errors=True)
    return {"ok": True}


@router.get("/studio/moves/out/{film}")
async def get_studio_move_out(request: Request, response: Response, film: str) -> Dict[str, Any]:
    """A film the engine holds, for a move to the computer: its folder's files and their sizes."""
    await _guard(request)
    _no_cache(response)
    return {"ok": True, **(await _run(lambda: film_files(film)))}


@router.get("/studio/moves/out/{film}/file")
async def get_studio_move_out_file(request: Request, film: str, path: str) -> Any:
    """One file of a film the engine holds, for a move to the computer."""
    await _guard(request, file=True)
    try:
        found = await asyncio.to_thread(film_file_path, film, path)
    except OSError:
        raise _bad(404, "No such file")
    return FileResponse(found, media_type="application/octet-stream", headers=studio.NO_CACHE)


@router.post("/studio/moves/out/{film}/release")
async def post_studio_move_release(request: Request, response: Response, film: str) -> Dict[str, Any]:
    """The computer has the film now: the engine lets it go."""
    await _guard(request)
    _no_cache(response)
    return await _run(lambda: release(film))
