"""The dashboards of this Hermes: which plugin version each one runs, so an
update started in one of them ends once every one runs the new plugin."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import capabilities, core, self_update

logger = core.logger


# A host can serve the plugin from two processes: the gateway (webapp.enabled) and
# a `hermes dashboard` beside it, as Hermes' Docker image runs them. An update
# restarts the gateway and the dashboard it runs in, and nothing else reaches the
# other one: Hermes has no call for it, and only that process knows its command
# line and its running chats. So each dashboard keeps a record of itself in the
# Hermes root (<root>/conduit-dashboards/), and restarts itself once an update's
# job names it (self_update._others_loaded, notifier issue 2137).

DASHBOARDS_DIR = "conduit-dashboards"
# A process that only looks at the plugin's routes is gone before this.
RECORD_AFTER_S = 2.0
WATCH_EVERY_S = 5.0
RECORD_EVERY_S = 30.0
# A record not renewed for this long is of a dashboard that's gone. One on this
# host whose process ended is known at once; one in another container isn't.
RECORD_LAPSES_S = 100.0

_HOST = socket.gethostname()
# A gateway forgets its runner as it stops, and is still no dashboard.
_was_gateway = False


def gateway_here() -> bool:
    """Whether this process is a gateway: it is restarted as one, never as a dashboard."""
    global _was_gateway
    _was_gateway = _was_gateway or getattr(sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None) is not None
    return _was_gateway


def _record_path(root: Path) -> Path:
    # The host too: containers that share a Hermes home can hand out the same pid.
    host = hashlib.sha256(_HOST.encode("utf-8", "replace")).hexdigest()[:8]
    return root / DASHBOARDS_DIR / f"{host}-{os.getpid()}.json"


def _own_record() -> Dict[str, Any]:
    record = {"host": _HOST, "pid": os.getpid(), "boot_id": capabilities.BOOT_ID,
              "loaded_version": capabilities.LOADED_VERSION, "gateway": gateway_here(),
              # Hermes Desktop's own backend and a dashboard with no command line to repeat can't.
              "restarts": self_update._self_restart_refusal() is None}
    if self_update._self_restart_scheduled:
        # What its restart waits for: only this process can count its own, from another container.
        with contextlib.suppress(OSError):
            record["running_chats"] = self_update._running_turns(
                os.getpid(), self_update._hermes_homes(), self_update._own_start_time())
    return record


def _write_record(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=".record.", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(record, out)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _gone(record: Dict[str, Any]) -> bool:
    return (record.get("host") == _HOST and record.get("pid") != os.getpid()
            and not self_update._another_live_process(record.get("pid")))


def running(root: Path, now: Optional[float] = None) -> List[Dict[str, Any]]:
    """The records of the dashboards up now."""
    now = time.time() if now is None else now
    records = []
    with contextlib.suppress(OSError):
        for path in sorted((root / DASHBOARDS_DIR).glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                fresh = now - path.stat().st_mtime <= RECORD_LAPSES_S
            except (OSError, ValueError):
                continue
            if fresh and isinstance(record, dict) and isinstance(record.get("pid"), int) and not _gone(record):
                records.append(record)
    return records


def behind(root: Path, version: Any) -> List[Dict[str, Any]]:
    """The other dashboards that run another plugin version than `version` and can restart
    themselves. A gateway isn't one of them: the update restarts its own, and another
    profile's loads the new plugin when that gateway restarts."""
    return [record for record in running(root)
            # By process: Hermes can load the plugin twice in one, each load with its own boot id.
            if (record.get("host"), record["pid"]) != (_HOST, os.getpid()) and record.get("loaded_version") != version
            and record.get("restarts") is True and not record.get("gateway")]


def awaited(root: Path, version: Any, gateways: List[Any]) -> Dict[str, Any]:
    """What an update has to see come back, taken before its restarts: this dashboard, the
    others that are behind, and each gateway it restarts that serves the plugin. `seen` is
    every load up by then, so none of them passes for one that came back."""
    own = _own_record()
    records = [record for record in running(root) if (record.get("host"), record["pid"]) != (_HOST, os.getpid())]
    restarted = {gateway[0] for gateway in gateways}
    back = behind(root, version) + [record for record in records if record.get("gateway")
                                    and record.get("host") == _HOST and record["pid"] in restarted]
    if own["loaded_version"] != version:
        back.append(own)
    return {"seen": [record.get("boot_id") for record in [*running(root), own]],
            "back": [{"pid": record["pid"], "gateway": bool(record.get("gateway"))} for record in back]}


def not_back(root: Path, version: Any, expected: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Those of `awaited` with no new process running `version` in their place. A record that's
    gone isn't one that came back: its process may be between the two, or have failed to start."""
    own = _own_record()
    up = {record.get("boot_id"): record for record in [*running(root), own]}
    new = [bool(record.get("gateway")) for boot_id, record in up.items()
           if boot_id not in expected["seen"] and record.get("loaded_version") == version]
    missing = []
    for one in expected["back"]:
        if one["gateway"] in new:
            new.remove(one["gateway"])
        else:
            missing.append(one)
    return missing


def unrecorded(root: Path, before: float) -> List[int]:
    """The pids of this Hermes' dashboards started before `before` that keep no record: they
    run a plugin from before the records, so nothing here can restart them. From Hermes' own
    list of its processes; [] on a Hermes without one."""
    try:
        from hermes_cli.dashboard_procs import _hermes_home_for_pid
        from hermes_cli.process_identity import ledger_entries
        known = {record["pid"] for record in running(root)} | {os.getpid()}
        found = []
        for entry in ledger_entries():
            pid, started = entry.get("pid"), entry.get("create_time")
            if entry.get("purpose") != "dashboard" or pid in known or not started or float(started) >= before:
                continue
            home = _hermes_home_for_pid(pid)
            # A profile without the plugin has nothing old to run.
            if (home and Path(root).resolve() in (Path(home).resolve(), Path(home).resolve().parent.parent)
                    and (Path(home) / "plugins" / "conduit_push").exists()):
                found.append(int(pid))
        return found
    except Exception:  # noqa: BLE001 — not knowing is no reason to fail the update
        logger.debug("Conduit plugin: couldn't list Hermes' dashboards", exc_info=True)
        return []


def _restart_if_asked(root: Path) -> None:
    """Restarts this dashboard, once its chats are done, when an update another process runs
    names it."""
    job = self_update._read_self_update(root / self_update.SELF_UPDATE_FILE)
    if (job is None or job.get("step") not in self_update.SELF_UPDATE_RUNNING
            or capabilities.BOOT_ID not in (job.get("restart_dashboards") or ())
            or job.get("version") == capabilities.LOADED_VERSION
            or gateway_here() or self_update._self_restart_refusal() is not None):
        return
    # Once: it goes on until this process is replaced. One that failed is tried again while the update waits.
    self_update.restart_for_update()


def _finish_if_left(root: Path) -> None:
    """Takes on an update whose process ended with nobody there to finish it: the new process
    looked for one as it started, and the old one was still on its way out."""
    path = root / self_update.SELF_UPDATE_FILE
    job = self_update._read_self_update(path)
    if (job is None or job.get("step") not in self_update.SELF_UPDATE_RUNNING
            or job.get("version") is None or job["version"] != capabilities.LOADED_VERSION):
        return
    # The gateway's own update ends with the new gateway up, not beside it.
    if any(gateway[0] == job.get("pid") for gateway in job.get("gateways") or []) and not gateway_here():
        return
    self_update.finish_self_update_after_restart(path)


def _forget_the_gone(folder: Path) -> None:
    for path in folder.glob("*.json"):
        with contextlib.suppress(OSError, ValueError):
            record = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - path.stat().st_mtime > RECORD_LAPSES_S or _gone(record):
                path.unlink()


def _watch(root: Path) -> None:
    path = _record_path(root)
    written: Optional[Dict[str, Any]] = None
    renewed = 0.0
    failed = False
    time.sleep(RECORD_AFTER_S)
    while not core.superseded():
        try:
            _restart_if_asked(root)
            record = _own_record()
            if record != written or time.monotonic() - renewed >= RECORD_EVERY_S:
                if written is None and path.parent.is_dir():
                    _forget_the_gone(path.parent)
                _write_record(path, record)
                written, renewed = record, time.monotonic()
            _finish_if_left(root)
            failed = False
        except Exception:  # noqa: BLE001 — a full disk now isn't one for good
            if not failed:
                logger.warning("Conduit plugin: this dashboard couldn't record its plugin version", exc_info=True)
            failed = True
        time.sleep(WATCH_EVERY_S)


def _start() -> None:
    # A profile's plugin host isn't a dashboard, and restarts with the process it belongs to.
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return
    try:
        root = self_update._hermes_homes()[0]
    except Exception:  # noqa: BLE001 — no Hermes home to keep a record in
        logger.debug("Conduit plugin: no Hermes home to record this dashboard in", exc_info=True)
        return
    threading.Thread(target=_watch, args=(root,), name="conduit-dashboards", daemon=True).start()


_start()
