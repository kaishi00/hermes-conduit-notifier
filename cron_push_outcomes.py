"""What became of each scheduled run's push (notifier issue 1490).

A scheduled job can finish while its notification never arrives. This keeps,
for each run, what its push came to, so Conduit's Run history can say it and
an integration on the host can read it (the dashboard's
``/cron/push-outcomes`` route):

- ``delivered``: the relay handed it to Apple for at least one paired
  device. That doesn't mean it was shown or read.
- ``muted``: held back on purpose: the job's notifications are off, the run
  had nothing to report (Hermes' silence marker), the chat is muted or on
  screen, the user turned that source's replies off, or every device's
  delivery preferences declined it.
- ``failed``: a technical failure on every device that was meant to get it,
  with why (``relay_refused:429``, ``unreachable``, ``unpaired``...).
- ``uncertain``: it may have arrived: an attempt timed out after the request
  went out, the host stopped before the retries ended, a call rang in its
  place, or the job's Bot Chat turn sends the run's notification itself.
- ``pending``: no device has come to an outcome yet.

``final`` is true once no paired device's retries are left: a run can be
``delivered`` to one device while another still retries.

Across devices, any delivered wins, then pending, uncertain, muted, and
failed last, so a failure means no device got it or may have.

A run is named by its execution id (Hermes' task id ``cron:<job>:<execution>``,
the run record's ``cron_execution_id``) and by its chat's session id, which
older run records carry instead. The newest push for a run replaces the last
(a reply dropped for the turn's failure notice, a call's fallback push). No
message text, device names or credentials are kept: a device is a short
digest of its pairing.

The hooks (agent process) write and the dashboard (another process) reads, so
this module imports nothing from the plugin package and the dashboard loads it
by path, as it does cron_store.py. State is the profile's
``conduit-cron-push.json``, the newest MAX_RUNS runs for KEEP_S.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-cron-push.json"
VERSION = 1
MAX_RUNS = 500
KEEP_S = 30 * 86400.0
# A device still pending this long after its push was queued never finished
# (the process died): its push may or may not have gone.
STALE_S = 600.0

OUTCOMES = ("delivered", "muted", "failed", "uncertain", "pending")
_FINAL = ("delivered", "muted", "failed", "uncertain")
# Across devices, the first of these that any device has is the run's.
_PRECEDENCE = ("delivered", "pending", "uncertain", "muted", "failed")
_MAX_TEXT = 128

_thread_lock = threading.Lock()


def _clean(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return text if text and len(text) <= _MAX_TEXT and text.isprintable() else ""


def run_key(execution: Any = None, session_id: Any = None) -> str:
    """How a run is filed: its execution id, else its chat's session id."""
    execution, session = _clean(execution), _clean(session_id)
    return f"x:{execution}" if execution else f"s:{session}" if session else ""


def _digest(value: Any) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


# --- In-process: which queued events are runs' pushes ------------------------
#
# The hooks that build a run's push name its run here; the delivery queue,
# which knows events by id only, reports each device's end through the same
# id. Kept only as long as the process: a push is queued and sent by the
# process that built it.

_watched: dict[str, tuple[Path, str]] = {}
_WATCHED_KEPT = 512
_watch_lock = threading.Lock()


def watch(home: Path, event: Any, *, job: Any, execution: Any = None, session_id: Any = None) -> None:
    """``event`` is a scheduled run's push: its devices' ends are the run's
    outcome from here on, replacing an earlier push's."""
    event_id = event.get("event_id") if isinstance(event, dict) else None
    key = run_key(execution, session_id)
    if not isinstance(event_id, str) or not event_id or not key or not _clean(job):
        return
    with _watch_lock:
        _watched.pop(event_id, None)
        _watched[event_id] = (Path(home), key)
        while len(_watched) > _WATCHED_KEPT:
            _watched.pop(next(iter(_watched)))
    OutcomeStore(home).start(key, job=job, execution=execution, session_id=session_id, event=_digest(event_id))


def watched(event: Any) -> bool:
    event_id = event.get("event_id") if isinstance(event, dict) else None
    with _watch_lock:
        return isinstance(event_id, str) and event_id in _watched


def queued(event: Any, device: Any) -> None:
    """One device's copy of a watched push went into the delivery queue."""
    _device(event, device, "pending", "")


def settled(event: Any, device: Any, outcome: str, reason: str = "") -> None:
    """One device's copy of a watched push came to ``outcome``."""
    _device(event, device, outcome, reason)


def unsent(event: Any, reason: str) -> None:
    """A watched push reached no device's queue at all (no pairing)."""
    held(event, "failed", reason)


def held(event: Any, outcome: str, reason: str) -> None:
    """A watched push came to ``outcome`` before any device's queue: a call
    rang in its place (uncertain), say. Once it has reached a device's queue
    (the call's fallback, even one sent before this lands), its devices decide."""
    found = _found(event)
    if found:
        OutcomeStore(found[0]).set_run(found[1], outcome, reason, event=_digest(event["event_id"]))


def _found(event: Any) -> tuple[Path, str] | None:
    event_id = event.get("event_id") if isinstance(event, dict) else None
    if not isinstance(event_id, str):
        return None
    with _watch_lock:
        return _watched.get(event_id)


def _device(event: Any, device: Any, outcome: str, reason: str) -> None:
    found = _found(event)
    if found:
        OutcomeStore(found[0]).set_device(found[1], _digest(device), outcome, reason,
                                          event=_digest(event["event_id"]))


def unfinished_at_exit() -> None:
    """At exit, after the queue's drain: every device of this process still
    pending won't finish, so its push may or may not have gone."""
    with _watch_lock:
        found = list(_watched.items())
    for event_id, (home, key) in found:
        try:
            OutcomeStore(home).end_pending(key, _digest(event_id), "uncertain", "host_stopped")
        except Exception:  # noqa: BLE001 — exit must go on
            pass


def note(home: Path, outcome: str, reason: str, *, job: Any, execution: Any = None,
         session_id: Any = None) -> None:
    """The run's push came to ``outcome`` without a send of its own (held back
    on purpose, or handed on), replacing an earlier push's."""
    key = run_key(execution, session_id)
    if not key or not _clean(job):
        return
    store = OutcomeStore(home)
    store.start(key, job=job, execution=execution, session_id=session_id, event="")
    store.set_run(key, outcome, reason, event="")


# --- The store ---------------------------------------------------------------


class OutcomeStore:
    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def runs(self, job: Any = None, limit: int = 100) -> list[dict[str, Any]]:
        """The job's runs (every job's without one), newest first, as served."""
        wanted = _clean(job)
        now = self.clock()
        rows = [_served(record, now) for record in self._load()["runs"].values()
                if not wanted or record.get("job") == wanted]
        rows.sort(key=lambda row: row["updated_at"], reverse=True)
        return rows[:max(1, min(int(limit), MAX_RUNS))]

    def start(self, key: str, *, job: Any, execution: Any, session_id: Any, event: str) -> None:
        with self._locked() as state:
            runs = state["runs"]
            record = runs.pop(key, None) or {}
            runs[key] = {
                "job": _clean(job),
                "execution": _clean(execution) or record.get("execution", ""),
                "session": _clean(session_id) or record.get("session", ""),
                "event": event, "outcome": "", "reason": "", "devices": {},
                "updated_at": self.clock(),
            }

    def set_run(self, key: str, outcome: str, reason: str, *, event: str) -> None:
        if outcome not in _FINAL:
            return
        with self._locked() as state:
            record = state["runs"].get(key)
            if record is None or record.get("event") != event:
                return  # a newer push for the run took over
            if record["devices"]:
                return  # it reached a device's queue (a call's fallback): its devices decide
            record.update(outcome=outcome, reason=_clean(reason), updated_at=self.clock())

    def set_device(self, key: str, device: str, outcome: str, reason: str, *, event: str) -> None:
        if outcome not in OUTCOMES:
            return
        with self._locked() as state:
            record = state["runs"].get(key)
            if record is None or record.get("event") != event:
                return
            now = self.clock()
            record["devices"][device] = {"outcome": outcome, "reason": _clean(reason), "at": now}
            record["updated_at"] = now
            # It reached a device after all (a call's fallback, even one refused
            # before its queue): its devices decide, not what held it.
            record.update(outcome="", reason="")

    def end_pending(self, key: str, event: str, outcome: str, reason: str) -> None:
        with self._locked() as state:
            record = state["runs"].get(key)
            if record is None or record.get("event") != event:
                return
            now = self.clock()
            for device in record["devices"].values():
                if device.get("outcome") == "pending":
                    device.update(outcome=outcome, reason=reason, at=now)
                    record["updated_at"] = now

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            if for_write:
                raise
            raw = None
        return _normalized(raw, self.clock())

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            yield state
            self._save(json.dumps(state, separators=(",", ":")) + "\n")

    def _save(self, encoded: str) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        temporary.chmod(0o600)
        temporary.replace(self.path)
        self.path.chmod(0o600)


def _devices(record: dict[str, Any], now: float) -> list[tuple[str, str]]:
    """Each device's outcome and why; one left pending past STALE_S never finished."""
    devices = []
    for device in record.get("devices", {}).values():
        outcome, reason = device.get("outcome"), device.get("reason", "")
        if outcome == "pending" and now - float(device.get("at") or 0) > STALE_S:
            outcome, reason = "uncertain", "host_stopped"
        devices.append((outcome, reason))
    return devices


def combined(record: dict[str, Any], now: float) -> tuple[str, str]:
    """The run's outcome and why: its own, else its devices' by precedence."""
    if record.get("outcome") in _FINAL:
        return record["outcome"], record.get("reason", "")
    devices = _devices(record, now)
    for wanted in _PRECEDENCE:
        reasons = [reason for outcome, reason in devices if outcome == wanted]
        if reasons:
            return wanted, "" if wanted in ("delivered", "pending") else next((r for r in reasons if r), "")
    if now - float(record.get("updated_at") or 0) > STALE_S:
        return "uncertain", "unfinished"  # built, never queued: its turn ended another way
    return "pending", ""  # built, not queued yet


def _served(record: dict[str, Any], now: float) -> dict[str, Any]:
    outcome, reason = combined(record, now)
    counts: dict[str, int] = {}
    devices = [] if record.get("outcome") in _FINAL else _devices(record, now)
    for device_outcome, _ in devices:
        counts[device_outcome] = counts.get(device_outcome, 0) + 1
    return {
        "job_id": record.get("job", ""),
        "execution_id": record.get("execution") or None,
        "session_id": record.get("session") or None,
        "outcome": outcome,
        "reason": reason or None,
        # Final once no device's retries are left: a device can be notified
        # while another still retries.
        "final": outcome != "pending" and "pending" not in counts,
        "devices": counts,
        "updated_at": float(record.get("updated_at") or 0),
    }


def _normalized(raw: Any, now: float) -> dict[str, Any]:
    runs: dict[str, dict[str, Any]] = {}
    entries = raw.get("runs") if isinstance(raw, dict) and raw.get("version") == VERSION else None
    if isinstance(entries, dict):
        for key, record in entries.items():
            if not isinstance(key, str) or not isinstance(record, dict) or not _clean(record.get("job")):
                continue
            at = record.get("updated_at")
            if not isinstance(at, (int, float)) or isinstance(at, bool) or now - at > KEEP_S:
                continue
            devices = record.get("devices") if isinstance(record.get("devices"), dict) else {}
            runs[key] = {
                "job": _clean(record.get("job")), "execution": _clean(record.get("execution")),
                "session": _clean(record.get("session")), "event": str(record.get("event") or ""),
                "outcome": record.get("outcome") if record.get("outcome") in _FINAL else "",
                "reason": _clean(record.get("reason")),
                "devices": {str(name): {"outcome": d.get("outcome"), "reason": _clean(d.get("reason")),
                                        "at": _seconds(d.get("at"))}
                            for name, d in devices.items()
                            if isinstance(d, dict) and d.get("outcome") in OUTCOMES},
                "updated_at": float(at),
            }
    # Oldest change first, so trimming drops the oldest.
    ordered = sorted(runs.items(), key=lambda item: item[1]["updated_at"])[-MAX_RUNS:]
    return {"version": VERSION, "runs": dict(ordered)}


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # cron_store's locking: flock where there is one, a first-byte lock on Windows.
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                if attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield


def _seconds(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0
