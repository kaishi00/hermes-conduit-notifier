"""Live card frame history: a small host-side ring of recent local images
shown under a chat's ``live`` card name (hermes-conduit-notifier#1633,
hermes-conduit#4701).

When an agent re-shows a ``live`` media or composed card with a gateway-local
screenshot, each frame is copied into ``<hermes_home>/cache/conduit-live-frames``
so earlier frames survive even when the agent overwrites the same screenshot
file in place. Because the ring lives inside ``<hermes_home>/cache``, Hermes'
existing authenticated ``GET /api/media`` endpoint serves every archived frame
with no new route or auth surface.

Bounded like ``review_store``: at most ``MAX_FRAMES`` frames per live card,
``MAX_CARDS`` live-card rings per Hermes home, and ``KEEP_S`` retention.
Imports nothing from the plugin package.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

DIRECTORY = "conduit-live-frames"
META = "frames.json"
LOCK = ".lock"
MAX_FRAMES = 12
MAX_CARDS = 200
KEEP_S = 7 * 24 * 3600
MAX_LABEL_CHARS = 120

_lock = threading.Lock()


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield


def _scope_key(session_id: str, live_name: str) -> str:
    digest = hashlib.sha256(f"{session_id}\0{live_name}".encode("utf-8")).hexdigest()
    return digest[:24]


def _store_root(hermes_home: Path) -> Path:
    return (hermes_home / "cache" / DIRECTORY).resolve()


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".frames-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _stage_file_with_hash(source: Path, scope_dir: Path, suffix: str, max_bytes: int) -> tuple[str, str, int] | None:
    """Copy ``source`` into a temporary file under ``scope_dir`` while
    computing its SHA-256 digest and byte size in a single pass."""
    scope_dir.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    copied = 0
    hasher = hashlib.sha256()
    try:
        with open(source, "rb") as reader:
            fd, tmp_name = tempfile.mkstemp(prefix=".img-", suffix=suffix, dir=str(scope_dir))
            with os.fdopen(fd, "wb") as writer:
                while True:
                    chunk = reader.read(65536)
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > max_bytes:
                        raise ValueError("over size limit")
                    hasher.update(chunk)
                    writer.write(chunk)
                writer.flush()
        if copied <= 0 or tmp_name is None:
            raise ValueError("empty file")
        return tmp_name, hasher.hexdigest(), copied
    except (OSError, ValueError):
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return None


def _load_meta(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"seq": 0, "updated_at": 0, "frames": []}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and isinstance(data.get("frames"), list):
            return data
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {"seq": 0, "updated_at": 0, "frames": []}


def _prune_old_cards(root: Path, now: float, keep_key: str) -> None:
    try:
        entries = [entry for entry in root.iterdir() if entry.is_dir()]
    except OSError:
        return
    cutoff = now - KEEP_S
    kept: list[tuple[float, Path]] = []
    for entry in entries:
        if entry.name == keep_key:
            kept.append((now, entry))
            continue
        meta_path = entry / META
        meta = _load_meta(meta_path)
        updated = meta.get("updated_at")
        if not isinstance(updated, (int, float)) or updated <= 0:
            try:
                updated = entry.stat().st_mtime
            except OSError:
                updated = 0.0
        if updated < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
        else:
            kept.append((float(updated), entry))
    if len(kept) > MAX_CARDS:
        kept.sort(key=lambda pair: pair[0])
        for _, victim in kept[:len(kept) - MAX_CARDS]:
            if victim.name != keep_key:
                shutil.rmtree(victim, ignore_errors=True)


def _clean_label(label: str | None) -> str | None:
    if not isinstance(label, str):
        return None
    cleaned = " ".join(label.split()).strip()[:MAX_LABEL_CHARS].rstrip()
    return cleaned or None


def record_frame(
    *,
    hermes_home: Path,
    session_id: str,
    live_name: str,
    source_path: Path,
    mtime_ms: int,
    max_bytes: int,
    max_url_length: int = 500,
    label: str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Append ``source_path`` to the ring for ``(session_id, live_name)`` and
    return the surviving frame list (oldest first) formatted for card ``frames``
    (``url``, ``mtime``, optional ``label`` and ``at``).

    Returns ``[]`` on I/O errors or if the archived path exceeds
    ``max_url_length``.
    """
    if not session_id or not live_name:
        return []
    ts = time.time() if now is None else float(now)
    at_s = max(0, int(ts))
    clean_label = _clean_label(label)
    try:
        source_resolved = source_path.resolve()
        stat = source_resolved.stat()
    except (OSError, RuntimeError):
        return []
    if stat.st_size <= 0 or stat.st_size > max_bytes:
        return []
    suffix = source_resolved.suffix.lower()
    if not suffix or "/" in suffix or "\\" in suffix or ".." in suffix:
        return []

    root = _store_root(hermes_home)
    scope = _scope_key(session_id, live_name)
    scope_dir = root / scope
    meta_path = scope_dir / META
    lock_path = root / LOCK

    with _lock:
        try:
            root.mkdir(parents=True, exist_ok=True)
            with open(lock_path, "a+b") as lock_handle:
                with _exclusive(lock_handle):
                    scope_dir.mkdir(parents=True, exist_ok=True)
                    meta = _load_meta(meta_path)
                    seq = int(meta.get("seq", 0)) if isinstance(meta.get("seq"), int) else 0
                    stored_frames: list[dict[str, Any]] = []
                    for entry in meta.get("frames", []):
                        if not isinstance(entry, dict):
                            continue
                        fname = entry.get("file")
                        if not isinstance(fname, str) or not (scope_dir / fname).is_file():
                            continue
                        stored_frames.append(entry)

                    staged = _stage_file_with_hash(source_resolved, scope_dir, suffix, max_bytes)
                    if staged is None:
                        return []
                    tmp_name, digest, copied_size = staged
                    source_key = source_resolved.as_posix()
                    same_as_latest = (
                        bool(stored_frames)
                        and stored_frames[-1].get("source") == source_key
                        and stored_frames[-1].get("sha256") == digest
                    )
                    if same_as_latest:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                        if clean_label is not None:
                            stored_frames[-1]["label"] = clean_label
                    else:
                        seq += 1
                        filename = f"f_{seq:04d}_{mtime_ms}{suffix}"
                        dest = scope_dir / filename
                        candidate_url = f"MEDIA:{dest.as_posix()}"
                        if len(candidate_url) > max_url_length:
                            try:
                                os.unlink(tmp_name)
                            except OSError:
                                pass
                            return []
                        try:
                            os.replace(tmp_name, dest)
                        except OSError:
                            try:
                                os.unlink(tmp_name)
                            except OSError:
                                pass
                            return []
                        try:
                            dest_mtime = int(dest.stat().st_mtime_ns // 1_000_000)
                        except OSError:
                            dest_mtime = mtime_ms
                        entry = {
                            "file": filename,
                            "mtime": dest_mtime,
                            "at": at_s,
                            "source": source_key,
                            "source_mtime": mtime_ms,
                            "size": copied_size,
                            "sha256": digest,
                        }
                        if clean_label is not None:
                            entry["label"] = clean_label
                        stored_frames.append(entry)

                    # Enforce per-card ring cap and delete evicted frame files.
                    if len(stored_frames) > MAX_FRAMES:
                        evicted = stored_frames[:-MAX_FRAMES]
                        stored_frames = stored_frames[-MAX_FRAMES:]
                        kept_names = {entry["file"] for entry in stored_frames}
                        for old in evicted:
                            old_name = old.get("file")
                            if isinstance(old_name, str) and old_name not in kept_names:
                                try:
                                    (scope_dir / old_name).unlink()
                                except OSError:
                                    pass

                    _write_json_atomic(meta_path, {
                        "seq": seq,
                        "updated_at": ts,
                        "frames": stored_frames,
                    })
                    _prune_old_cards(root, ts, scope)

                    result: list[dict[str, Any]] = []
                    for entry in stored_frames:
                        file_path = (scope_dir / entry["file"]).resolve()
                        url = f"MEDIA:{file_path.as_posix()}"
                        if len(url) > max_url_length:
                            continue
                        frame: dict[str, Any] = {
                            "url": url,
                            "mtime": int(entry.get("mtime", mtime_ms)),
                        }
                        if isinstance(entry.get("label"), str) and entry["label"]:
                            frame["label"] = entry["label"]
                        if isinstance(entry.get("at"), int) and entry["at"] >= 0:
                            frame["at"] = entry["at"]
                        result.append(frame)
                    return result
        except OSError:
            return []
