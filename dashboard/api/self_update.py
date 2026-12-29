"""Self restart and self update."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.util
import inspect
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import types
import contextlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException, Request, Response

from . import capabilities, chats, core, dashboards, desktop_views, plugin_channel

logger = core.logger
router = core.router


# --- Every profile on the main install (profile_copies.py, #1538) -------------
#
# A profile's chat turns load only its own plugins/ folder, so the dashboard
# points each profile that turns the plugin on at this install: when it starts,
# and after an update pulls a new version, before the gateway restarts.


def profile_copies_module() -> Optional[Any]:
    """profile_copies.py from this install's folder, freshly loaded (an update
    may have replaced it); None when the install has none."""
    path = os.path.join(core._plugin_root(), "profile_copies.py")
    spec = importlib.util.spec_from_file_location("conduit_push_dashboard_profile_copies", path)
    if spec is None or spec.loader is None or not os.path.isfile(path):
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pending_disk_restart() -> bool:
    """Whether a readable copy on disk has a different version than the loaded
    dashboard process and is waiting for a restart."""
    return capabilities._plugin_version() not in (capabilities.LOADED_VERSION, None)


def _managed_restart_allowed() -> bool:
    """On a managed host, restarts are allowed only when a host-baked copy on
    disk awaits restart or a self-update job is already finishing one."""
    if _pending_disk_restart():
        return True
    with _self_update_lock:
        return _self_update_thread is not None and _self_update_thread.is_alive()


def _point_profiles() -> List[str]:
    """profile_copies.sweep over this host's profiles; [] when it can't run."""
    if capabilities.is_managed():
        return []
    try:
        from hermes_constants import get_default_hermes_root
    except (ImportError, AttributeError):  # an older Hermes: one home, no profiles to point
        return []
    try:
        module = profile_copies_module()
        if module is None:
            return []
        return module.sweep_quietly(Path(get_default_hermes_root()), Path(core._plugin_root()))
    except Exception:  # noqa: BLE001 — a fault here mustn't stop the dashboard
        logger.warning("Conduit plugin: couldn't point profiles at the main install", exc_info=True)
        return []


if not capabilities.is_managed():
    threading.Thread(target=_point_profiles, name="conduit-profile-copies", daemon=True).start()


# --- Self restart -------------------------------------------------------------
#
# After an update, Hermes' gateway restart reloads the plugin's hooks and tools
# for the gateway, but this dashboard keeps serving the routes (and the hooks of
# the chats it runs) it imported at start. Conduit calls this last: the process
# re-executes itself with the command line it started with, keeping its pid, so
# systemd, launchd and a terminal launch all carry on. On Windows, where exec
# spawns a new process instead of replacing this one, a detached helper
# (windows_relaunch.py) starts the same command line once this process has
# exited, in the background (issue notifier 774). Refused while a chat turn
# this process runs is still going, for the Desktop app's own backend (it
# supervises and re-ports its child), and inside a plugin host.

SELF_RESTART_DELAY_S = 1.0
SELF_RESTART_RECHECK_S = 2.0
_self_restart_lock = threading.Lock()
_self_restart_scheduled = False


def _hermes_homes() -> List[Path]:
    """Every profile home this host has: the root and each profiles/<name>."""
    try:
        from hermes_constants import get_default_hermes_root
    except (ImportError, AttributeError):  # an older Hermes: one home
        from hermes_constants import get_hermes_home
        root = Path(get_hermes_home())
    else:
        # A root that fails to resolve raises: guessing could miss a turn.
        root = Path(get_default_hermes_root())
    homes = [root]
    with contextlib.suppress(OSError):
        homes.extend(sorted(p for p in (root / "profiles").iterdir() if p.is_dir()))
    return homes


def _turn_marker_file(home: Path) -> Path:
    try:
        from tui_gateway import turn_marker
    except ImportError:  # a Hermes without turn markers: the path they used
        return home / "desktop" / "interrupted_turns.json"
    # A Hermes that moved its markers raises here: guessing could miss a turn.
    return Path(turn_marker._marker_path(home))


def _own_start_time() -> Optional[float]:
    try:
        from hermes_cli.active_sessions import _own_start_time as own
        start = own()
        return None if start is None else float(start)
    except Exception:  # noqa: BLE001
        return None


def _descends_from(pid: int, ancestor: int) -> bool:
    """Whether `pid` is a child (at any depth) of `ancestor`: an isolated turn's compute host."""
    if pid <= 0:
        return False
    try:
        import psutil  # a Hermes dependency
        return any(parent.pid == ancestor for parent in psutil.Process(pid).parents())
    except Exception:  # noqa: BLE001 — gone, or no psutil: not a child we can see
        return False


def _running_turns(pid: int, homes: List[Path], start_time: Optional[float] = None) -> int:
    """Turns this process has started and not finished, from Hermes' turn markers.

    Every Desktop/TUI/dashboard chat turn writes a marker with its writer's pid
    (and start time, tui_gateway.turn_marker) at start and clears it at the
    end. A marker naming this pid, or a child of it (an isolated turn's
    compute host), is a turn still running here, unless its start time shows
    an earlier process that had this pid. A missing file is none; one that
    can't be read raises, and Hermes rewrites an unparseable one from scratch.
    """
    running = 0
    for home in homes:
        try:
            entries = json.loads(_turn_marker_file(home).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            continue
        if not isinstance(entries, dict):
            continue
        for entry in entries.values():
            if not isinstance(entry, dict):
                continue
            writer = chats._owner_pid({"pid": entry.get("writer_pid")})
            if writer != pid:
                running += 1 if _descends_from(writer, pid) else 0
                continue
            written = entry.get("writer_start_time")
            if start_time is not None and isinstance(written, (int, float)) and not isinstance(written, bool) \
                    and abs(float(written) - start_time) > 1.0:
                continue
            running += 1
    return running


def _self_restart_refusal(update: bool = False) -> Optional[Tuple[int, str]]:
    """Why this dashboard can't restart itself, or None. update: the words for an update,
    which skips the gateway's restart too where the dashboard can't re-exec (issue 1397)."""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return 501, "This plugin runs in a Hermes plugin host; restart Hermes to finish the update"
    try:
        from hermes_cli.anon_auth import on_local_desktop_backend
        desktop = on_local_desktop_backend()
    except Exception:
        desktop = bool(os.environ.get("HERMES_DESKTOP_CHILD_PID"))
    if desktop:
        return 501, "This dashboard belongs to Hermes Desktop; restart Hermes Desktop to finish the update"
    if not getattr(sys, "orig_argv", None):
        if update:
            return 501, "Restart the Hermes gateway and dashboard on this host to finish the update"
        return 501, "Restart the Hermes dashboard on this host to finish the update"
    return None


def _reexec() -> None:
    logger.warning("Conduit plugin: restarting this dashboard to load plugin %s", capabilities._plugin_version())
    # exec skips atexit: save what this module would have saved on the way out.
    with contextlib.suppress(Exception):
        desktop_views._desktop_view_store.flush()
    for handler in logging.getLogger().handlers:
        with contextlib.suppress(Exception):
            handler.flush()
    with contextlib.suppress(Exception):
        sys.stdout.flush()
        sys.stderr.flush()
    command = [sys.executable, *sys.orig_argv[1:]]
    if sys.platform == "win32":
        _relaunch_on_windows(command)
        os._exit(0)  # exec skips atexit too; the relauncher starts the new process once this one is gone
    else:
        os.execv(sys.executable, command)


WINDOWS_RELAUNCH_LOG = "dashboard-restart.log"


def _relaunch_on_windows(command: List[str]) -> None:
    """Hands `command` to windows_relaunch.py, which starts it once this process has exited.

    The helper is detached (its own process group and hidden console, out of the job object
    when that's allowed), so it outlives this process and whatever started it. The restarted
    dashboard runs in the background: its output goes to logs/dashboard-restart.log. Raises
    when the helper can't start, so this process keeps serving and the restart can be asked
    again."""
    from hermes_constants import get_hermes_home
    helper = os.path.join(core._plugin_root(), "windows_relaunch.py")
    if not os.path.isfile(helper):  # a copy on disk without it: nothing would start the dashboard again
        raise FileNotFoundError(helper)
    logs = Path(get_hermes_home()) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / WINDOWS_RELAUNCH_LOG
    argv = [sys.executable, "-I", helper, str(os.getpid()), json.dumps(command), str(log_path)]
    detached = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    # The helper's own errors go to the restart log too, so a restart that never came back says why.
    try:
        errors = open(log_path, "ab", buffering=0)
    except OSError:
        errors = subprocess.DEVNULL
    try:
        kwargs = dict(cwd=os.getcwd(), stdin=subprocess.DEVNULL, stdout=errors, stderr=errors, close_fds=True)
        try:
            subprocess.Popen(argv, creationflags=detached | 0x01000000, **kwargs)  # | CREATE_BREAKAWAY_FROM_JOB
        except OSError:
            # A job that forbids breakaway refuses the flag; the hidden console alone still detaches.
            subprocess.Popen(argv, creationflags=detached, **kwargs)
    finally:
        if errors is not subprocess.DEVNULL:
            errors.close()


def _restart_when_idle(schedule: Callable[[float, Callable[[], None]], Any],
                       homes: Callable[[], List[Path]],
                       gateway_wait_from: Optional[float] = None) -> None:
    """Re-execs once no chat turn runs here: one may have started since the request.

    Never while this process is a gateway that is draining: its state says so until its shutdown
    is done, and a drain can legitimately last long. gateway_wait_from: since when this process
    should be stopping by itself, as the gateway a self-update restarted, whose replacement loads
    the new plugin. It re-execs only if it is still up SELF_UPDATE_GATEWAY_LIMIT_S after that, or
    after its drain was last seen."""
    global _self_restart_scheduled
    try:
        draining = _gateway_draining_self()
        if draining:
            gateway_wait_from = time.monotonic()
        stopping = draining or (gateway_wait_from is not None
                                and time.monotonic() - gateway_wait_from < SELF_UPDATE_GATEWAY_LIMIT_S)
        if stopping or _running_turns(os.getpid(), homes(), _own_start_time()):
            schedule(SELF_RESTART_RECHECK_S, lambda: _restart_when_idle(schedule, homes, gateway_wait_from))
            return
        _reexec()
    except Exception:
        logger.exception("Conduit plugin: the dashboard restart failed; it can be asked again")
        with _self_restart_lock:
            _self_restart_scheduled = False


def self_restart(schedule: Callable[[float, Callable[[], None]], Any],
                 homes: Optional[Callable[[], List[Path]]] = None) -> Dict[str, Any]:
    global _self_restart_scheduled
    if capabilities.is_managed() and not _pending_disk_restart():
        raise core.TokenError(409, "The host manages the Conduit plugin, so restarting the dashboard is handled by the host")
    refusal = _self_restart_refusal()
    if refusal is not None:
        raise core.TokenError(*refusal)
    running = _running_turns(os.getpid(), (homes or _hermes_homes)(), _own_start_time())
    if running:
        raise core.TokenError(409, f"{running} chat turn{'s' if running != 1 else ''} still running on this dashboard")
    with _self_restart_lock:
        if not _self_restart_scheduled:
            _self_restart_scheduled = True
            try:
                schedule(SELF_RESTART_DELAY_S, lambda: _restart_when_idle(schedule, homes or _hermes_homes))
            except BaseException:
                _self_restart_scheduled = False
                raise
    return {"restarting": True, "boot_id": capabilities.BOOT_ID, "loaded_version": capabilities.LOADED_VERSION,
            "version": capabilities._plugin_version()}


def _timer(delay: float, fn: Callable[[], None]) -> None:
    """`schedule` for work no request started."""
    timer = threading.Timer(delay, fn)
    timer.daemon = True
    timer.start()


def restart_for_update() -> None:
    """Restarts this dashboard once its chats are done, for an update another process runs."""
    global _self_restart_scheduled
    with _self_restart_lock:
        if _self_restart_scheduled:
            return
        _self_restart_scheduled = True
    _restart_when_idle(_timer, _hermes_homes)


@router.post("/self/restart")
async def post_self_restart(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "Restarting the dashboard")
    loop = asyncio.get_running_loop()
    try:
        # The answer goes out first; the exec follows a moment later.
        return {"ok": True, **self_restart(loop.call_later)}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except Exception as exc:
        raise core._unexpected("restart", exc, feature="Restart")


# --- Self update --------------------------------------------------------------
#
# The whole update on the host, so Conduit can hand it over and be closed:
# Hermes pulls the plugin (the call behind its agent-plugins update route), the
# gateway restarts (the spawn behind /api/gateway/restart) and this dashboard
# re-execs once no chat turn runs here, as /self/restart does. The job lives in
# a file in the Hermes root, so the restarted dashboard can finish it: it
# records how the update ended and notifies the profile that asked, through
# that profile's relay pairing. A Hermes without those calls answers 501 and
# Conduit runs the steps itself. A host that cannot restart itself (a plugin
# host, Hermes Desktop, or no sys.orig_argv) still opens the job to pull and
# link profiles, skips both restarts, and ends with code "restart_needed".
# The job is done once every process it restarts runs the new plugin: this one,
# the gateway, and any other dashboard of this Hermes, which it asks to restart
# itself (_others_loaded, dashboards.py).

SELF_UPDATE_FILE = "conduit-self-update.json"
SELF_UPDATE_GATEWAY_LIMIT_S = 180.0
# A gateway still letting running work finish after the limit is waited on in
# steps of the limit, up to this (its own cap, agent.restart_after_turn_timeout,
# is 30 minutes by default).
SELF_UPDATE_DRAIN_LIMIT_S = 7200.0
# How long the update waits for the gateway's running work before it restarts
# anyway (a wedged turn is left out, as the gateway leaves it out). Short: past
# it the gateway's restart waits for the same work again, up to its own cap
# (agent.restart_after_turn_timeout), so a long one here only adds to that.
# Conduit names the work and can stop it (Restart now, /self/gateway-work).
SELF_UPDATE_GATEWAY_WAIT_S = 600.0
SELF_UPDATE_CHATS_RECHECK_S = 2.0
# A turn marker left behind can't hold the update forever.
SELF_UPDATE_CHATS_LIMIT_S = 7200.0
# While the update waits on another process, its job says so at least this often:
# a quiet one reads as over (SELF_UPDATE_STALE_S).
SELF_UPDATE_STILL_WAITING_S = 600.0
# A process that stopped for its restart has this long to come up: Hermes may set up its
# install first, which took two and a half minutes on a slow host.
SELF_UPDATE_COMES_BACK_S = 600.0
# The restarted dashboard notifies once it has had a moment to come up.
SELF_UPDATE_NOTIFY_DELAY_S = 5.0
# A job that hasn't moved for this long is over, however it was left.
SELF_UPDATE_STALE_S = 3600.0
# A gateway restart that fails this shortly before a new dashboard starts
# took the dashboard down with it (a service manager restarting both).
SELF_UPDATE_TAKEN_DOWN_S = 300.0
# The pull in a fresh Hermes process (below): git, the install scan and any dependencies.
SELF_UPDATE_FRESH_PULL_LIMIT_S = 900.0
# A pull still on its first step this long after the job began is stuck (an in-process pull has no
# timeout of its own): the job reads as failed, so Conduit stops showing "Downloading" for good.
SELF_UPDATE_PULL_STALL_S = SELF_UPDATE_FRESH_PULL_LIMIT_S + 60.0
SELF_UPDATE_PULL_STALLED = (f"Hermes' download of the plugin hasn't finished after "
                            f"{int(SELF_UPDATE_PULL_STALL_S // 60)} minutes. Run hermes plugins update "
                            f"{core.PLUGIN_NAME} on the host to see why.")
_FRESH_PULL_MARK = "conduit-self-update-result:"
# Pointing the profiles at the new copy after the pull. It only reads and links files, so past
# this the update goes on without it: a profile also points itself when its plugin loads, and a
# hold here kept the update slot until the dashboard restarted (issue 1103).
SELF_UPDATE_POINT_PROFILES_S = 120.0
# A scan refusal's findings a job keeps for Conduit to show: the worst few, not hundreds.
SCAN_FINDINGS_KEPT = 5
SCAN_FORCE_UNSUPPORTED = ("This Hermes can't accept its install scan's verdict from Conduit. Run "
                          f"hermes plugins update {core.PLUGIN_NAME} --force on the host, or update Hermes.")
# A process's start time is only roughly the wall clock (Linux counts it from boot), so a
# file written as the dashboard started could read as newer than it.
_HERMES_CHANGED_MARGIN_S = 5.0
SELF_UPDATE_RUNNING = ("downloading", "restarting_gateway", "waiting_for_chats", "restarting_dashboard")
# Reentrant: a start reads the status under it too.
_self_update_lock = threading.RLock()
_self_update_thread: Optional[threading.Thread] = None
# The job this process started, for when its file can't be read back.
_self_update_job: Optional[Dict[str, Any]] = None
# The id of the job whose pull last came back: a stall marked on it no longer frees the slot.
_pull_returned: Optional[str] = None
# Hermes 1.0.4 loads these files again in the running dashboard once its pull lands, and an
# update's pull is Hermes': the job runs on in the load that started it, which holds its thread
# and its restart, so this load would read it as one a restart cut short (and push that it
# failed). The load that starts a job is named here, for the process, and its job is its own.
_JOB_OWNER = "_conduit_push_self_update_owner"


# Process-wide, so every load of these files shares it: a load starting a job names itself the
# owner under it, and a stalled pull coming back claims its job under it ("pulled"), so neither
# can slip in between the other's check and its claim.
_CLAIM = sys.__dict__.setdefault("_conduit_push_self_update_claim", {"lock": threading.Lock(), "pulled": None})
_CLAIM.setdefault("thread", None)


def _own_job(job: Optional[Dict[str, Any]] = None) -> None:
    # Restart now goes there too: the job waits on that load's own Restart now and force.
    sys.__dict__[_JOB_OWNER] = {"boot_id": capabilities.BOOT_ID, "status": self_update_status,
                                "restart_now": post_gateway_restart_now,
                                "job_id": str((job or _self_update_job or {}).get("id") or "")}


def _taken_over(job: Dict[str, Any]) -> bool:
    """A later load of these files in this process started another update since this one: the
    job file is its job now, and this load's thread, should its stalled pull ever come back,
    stops there rather than restart beside it."""
    owner = sys.__dict__.get(_JOB_OWNER)
    return (isinstance(owner, dict) and owner.get("boot_id") != capabilities.BOOT_ID
            and bool(owner.get("job_id")) and owner.get("job_id") != job.get("id"))


def _registered_earlier_load() -> Optional[Dict[str, Any]]:
    """The earlier load of these files named for the process, whatever its job file says."""
    owner = sys.__dict__.get(_JOB_OWNER)
    return owner if isinstance(owner, dict) and owner.get("boot_id") != capabilities.BOOT_ID else None


def _earlier_load(job: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The calls of an earlier load of these files in this process that started `job`; None
    for a job of this load or of another process (a re-exec starts with none named)."""
    owner = sys.__dict__.get(_JOB_OWNER)
    if not isinstance(owner, dict) or not isinstance(job, dict) or owner.get("boot_id") == capabilities.BOOT_ID:
        return None
    return owner if job.get("boot_id") == owner.get("boot_id") else None


def _earlier_load_runs(job: Optional[Dict[str, Any]]) -> Optional[Callable[..., Optional[Dict[str, Any]]]]:
    """The status call of the earlier load that started `job` (_earlier_load)."""
    owner = _earlier_load(job)
    return owner.get("status") if owner is not None else None
# Each start pulls and restarts the gateway: a few per hour is plenty.
_self_update_limiter = core._MintLimiter(3, 600.0, message="Too many plugin updates; try again in a few minutes")
# Each forced restart cuts the gateway's work: a few in five minutes, not a loop of them.
_forced_restart_limiter = core._MintLimiter(3, 300.0, message="Too many forced restarts; try again in a few minutes")


def _self_update_path() -> Path:
    return _hermes_homes()[0] / SELF_UPDATE_FILE


def _read_self_update(path: Path) -> Optional[Dict[str, Any]]:
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return job if isinstance(job, dict) and isinstance(job.get("id"), str) else None


def _write_self_update(path: Path, job: Dict[str, Any]) -> None:
    job["updated_at"] = time.time()
    handle, temp = tempfile.mkstemp(prefix=".conduit-self-update.", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(job, out)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


# --- The gateway's running work (issue 546) ------------------------------------
#
# A restart sent while the gateway runs a turn makes it refuse new work at once
# and wait for that turn (up to agent.restart_after_turn_timeout, 30 minutes by
# default) before it stops; --interrupt only skips the CLI's question. Conduit
# can't reach a gateway that refuses new work, so the update waits for the work
# first, while the gateway still serves, and a restart that still meets some
# (a turn started meanwhile) is waited on rather than reported as failed.


def _gateway_homes() -> List[Path]:
    """The homes whose gateway `hermes gateway restart` from here takes down, as Hermes' own
    guard picks them (a host multiplexer's included), or the root on a Hermes that can't say;
    none when even the root can't be found (the callers then read "no gateway")."""
    try:
        from hermes_cli.gateway_lifecycle_guards import _candidate_homes
        homes = [Path(home) for home in _candidate_homes()]
    except Exception:  # noqa: BLE001 — the root's gateway is the one to ask then
        logger.debug("Conduit plugin: couldn't list the gateway's homes", exc_info=True)
        homes = []
    if homes:
        return homes
    try:
        return _hermes_homes()[:1]
    except Exception:  # noqa: BLE001
        logger.debug("Conduit plugin: couldn't find the Hermes home", exc_info=True)
        return []


def _gateway_live_work() -> Tuple[List[Dict[str, Any]], int]:
    """The work units the gateway's restart would wait on (wedged turns and restart-safe cron
    runs left out, as the gateway leaves them out), and how many: an older gateway gives only
    the count. ([], 0) when no gateway answers or this Hermes can't say."""
    try:
        from hermes_cli.gateway_lifecycle_guards import live_work
    except Exception:  # noqa: BLE001 — a broken import reads as one that's missing
        return [], 0
    # Every home whose gateway the restart takes down: one that errors or is idle doesn't hide
    # another's work. Not knowing is no reason to hold the update.
    awaited: List[Dict[str, Any]] = []
    unnamed = 0
    for home in _gateway_homes():
        try:
            work = live_work(home)
        except Exception:  # noqa: BLE001
            logger.debug("Conduit plugin: couldn't read the gateway's running work", exc_info=True)
            continue
        if not isinstance(work, dict):
            continue
        units = [unit for unit in work.get("active_work") or [] if isinstance(unit, dict)]
        if units:
            # Each unit keeps the home it came from, to name it from there (a cron job's title).
            awaited += [dict(unit, _home=home) for unit in units
                        if not unit.get("wedged") and not unit.get("restart_safe")]
            continue
        count = work.get("active_agents")
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            unnamed += count  # an older gateway gives only the count
    return awaited, len(awaited) + unnamed


def _gateway_work() -> int:
    """How many work units the gateway's restart would wait on (_gateway_live_work)."""
    return _gateway_live_work()[1]


def _profile_home(profile: str) -> Optional[Path]:
    """A profile's Hermes home: the root for the default one, else profiles/<name>."""
    try:
        root = _hermes_homes()[0]
    except Exception:  # noqa: BLE001 — no home: nothing to read the chat from
        return None
    return root if profile == "default" else root / "profiles" / profile


def _chat_of(key: str) -> Tuple[str, Optional[str], Optional[str]]:
    """``(profile, platform, chat id)`` from a gateway session key (``agent:<ns>:<platform>:
    <chat type>[:<chat id>...]``, gateway/session.py build_session_key): ``agent:main`` is the
    default profile and ``agent:main~`` one named main."""
    parts = key.split(":")
    if len(parts) < 4 or parts[0] != "agent":
        return "default", None, None
    profile = {"main": "default", "main~": "main"}.get(parts[1], parts[1])
    return profile, parts[2], ":".join(parts[4:]) or None


def _session_row(home: Optional[Path], key: str) -> Dict[str, Any]:
    """The chat's latest session row for a gateway session key ({} when it can't be read)."""
    if home is None:
        return {}
    try:
        store = core._hermes_store()
        db = store.open_store(home)
    except Exception:  # noqa: BLE001 — a name is never worth failing the answer
        logger.debug("Conduit plugin: couldn't open a profile's sessions", exc_info=True)
        return {}
    try:
        # A Bot Chat's row is hidden (notifier#881).
        return store.latest_row_of_key(db, key)
    except Exception:  # noqa: BLE001
        logger.debug("Conduit plugin: couldn't read a chat's session", exc_info=True)
        return {}
    finally:
        with contextlib.suppress(Exception):
            db.close()


def _named_work_unit(unit: Dict[str, Any]) -> Dict[str, Any]:
    """One unit the restart waits on, as Conduit names it: whose chat, its title and session
    (to stop it), or the cron job; a kind Hermes names no further keeps only its kind."""
    named: Dict[str, Any] = {"kind": str(unit.get("kind") or "work")}
    elapsed = unit.get("elapsed_s")
    if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
        named["elapsed_s"] = round(float(elapsed))
    if named["kind"] == "chat" and isinstance(unit.get("session"), str):
        key = unit["session"]
        profile, platform, chat_id = _chat_of(key)
        home = _profile_home(profile)
        row = _session_row(home, key)
        session_id = row.get("id") or (chat_id if platform == "local" else None)
        title = row.get("title") or row.get("preview") or ""
        named.update(profile=profile, platform=platform or "", session_id=session_id or None,
                     title=" ".join(str(title).split())[:120])
        if home is not None:
            with contextlib.suppress(Exception):
                titles = importlib.import_module(f"{_plugin_client().__package__}.session_titles")
                named["bot"] = titles._bot_name(home)
    elif named["kind"] == "cron":
        job_id = str(unit.get("job_id") or "")
        named["job_id"] = job_id
        try:
            from hermes_cli.update_cmd_drain_report import _cron_job_name
        except Exception:  # noqa: BLE001 — a broken module names only the kind
            _cron_job_name = None
        if _cron_job_name is not None:
            with contextlib.suppress(Exception):
                home = unit.get("_home") or next(iter(_gateway_homes()), None)
                if home is not None:
                    named["title"] = _cron_job_name(job_id, home) or ""
    return named


def _restart_timeout_s() -> Optional[float]:
    """The gateway's own cap on a restart's wait (agent.restart_after_turn_timeout), or None."""
    try:
        from gateway.restart import DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT, parse_restart_after_turn_timeout
        from hermes_cli.config import load_config
        raw = (load_config().get("agent") or {}).get("restart_after_turn_timeout")
        return float(parse_restart_after_turn_timeout(raw) if raw is not None
                     else DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT)
    except Exception:  # noqa: BLE001 — Conduit then says no time
        logger.debug("Conduit plugin: couldn't read the gateway's restart cap", exc_info=True)
        return None


# When this dashboard first saw the gateway draining, for a restart it didn't spawn itself.
_draining_seen_at: Optional[float] = None


def _restart_spawned_at() -> Optional[float]:
    """When this dashboard spawned the gateway restart still running (Hermes' own
    /api/gateway/restart and the host-run update alike), as wall-clock time, or None."""
    try:
        web_server = sys.modules.get("hermes_cli.web_server")
        spawned_at, proc, _command = getattr(web_server, "_LAST_GATEWAY_RESTART")
        if proc.poll() is not None:
            return None
        return time.time() - (time.monotonic() - float(spawned_at))
    except Exception:  # noqa: BLE001 — none, or a Hermes that keeps it otherwise
        return None


def _draining_since(draining: bool) -> Optional[float]:
    global _draining_seen_at
    if not draining:
        _draining_seen_at = None
        return None
    # A sighting older than the gateway's own cap is from a drain this dashboard stopped watching
    # before it ended: no drain outlasts its cap, so it's no start of this one.
    if _draining_seen_at is None or time.time() - _draining_seen_at > (_restart_timeout_s() or 1800.0):
        _draining_seen_at = time.time()
    # The restart this dashboard spawned, still running, is the current drain's start (a second
    # restart joins it rather than spawning anew); a sighting is the fallback.
    spawned = _restart_spawned_at()
    return spawned if spawned is not None else _draining_seen_at


def gateway_work_report() -> Dict[str, Any]:
    """What a gateway restart waits on now (GET /self/gateway-work): each unit named, how many
    (an older gateway names none), whether the gateway is already draining, its cap, and when
    it restarts anyway (the drain's start, as near as this dashboard knows it, plus the cap)."""
    units, count = _gateway_live_work()
    draining = _gateway_draining()
    timeout = _restart_timeout_s()
    since = _draining_since(draining)
    return {"units": [_named_work_unit(unit) for unit in units], "count": count, "draining": draining,
            "restart_timeout_s": timeout,
            "restarts_by": since + timeout if since is not None and timeout is not None else None}


# Restart now: the update's wait for the gateway's work ends here; Conduit stops the chats
# themselves (session.interrupt), which a draining gateway still takes.
_restart_now = threading.Event()
# When Restart now last forced a restart: the update's own restart child, cut short by it, may
# exit non-zero although the gateway came back under systemd.
_forced_restart_at: Optional[float] = None
# The update the force was sent during (its job id), or None when none ran: only that update's
# restart counts it.
_forced_for_job: Optional[str] = None
# A forced restart under way: the update's own restart, cut short by it, may return before the
# force is stamped, so the update waits for it before it decides whether its restart failed.
_forcing = threading.Event()


def _note_restart_asked() -> None:
    """Before the app stops the running chats: so each bot's workstreams are
    continued after the restart instead of counting as stopped by the user."""
    try:
        store = core._plugin_package_module("work_store")
        # By the root home its bots read the note in: a gateway can serve more than one.
        running: Dict[Path, set] = {store.host_root(_hermes_homes()[0]): set()}
        for unit in _gateway_live_work()[0]:
            if unit.get("kind") == "chat" and isinstance(unit.get("session"), str):
                profile, _, chat_id = _chat_of(unit["session"])
                root = store.host_root(unit["_home"])
                row = _session_row(root if profile == "default" else root / "profiles" / profile, unit["session"])
                # The chat it began as, and the one it goes on in once condensed.
                running.setdefault(root, set()).update({chat_id, row.get("id")})
        for root, chats in running.items():
            store.note_restart_asked(root, sorted(filter(None, chats)))
    except Exception:  # noqa: BLE001 — the restart goes on; stopped work then waits for the user
        logger.warning("Conduit plugin: couldn't note the restart for running workstreams", exc_info=True)


def _forget_restart_asked() -> None:
    """The restart was refused: what's stopped from now on, the user stopped."""
    for home in {_hermes_homes()[0], *_gateway_homes()}:
        with contextlib.suppress(Exception):
            core._plugin_package_module("work_store").forget_restart_asked(home)


def _forget_restart_now() -> None:
    """A new update starts with no Restart now and no forced restart of its own."""
    global _forced_restart_at, _forced_for_job
    _restart_now.clear()
    _forced_restart_at = None
    _forced_for_job = None


def _wait_for_force(limit_s: float = 35.0) -> None:
    """Waits, up to the force's own 30 s timeout and a little, for a forced restart to finish."""
    deadline = time.monotonic() + limit_s
    while _forcing.is_set() and time.monotonic() < deadline:
        time.sleep(0.25)


def force_gateway_restart() -> None:
    """Restarts the gateway through its service manager, which doesn't wait for running work:
    the gateway's stop gives it agent.restart_drain_timeout (60 s by default), then ends it. A
    drain already under way can't be cut any other way (a second `hermes gateway restart` joins
    it). systemd only: queued with --no-block, so it lands even when the restart takes this
    dashboard down with the gateway (a unit that Requires= it)."""
    if capabilities.is_managed() and not _managed_restart_allowed():
        raise core.TokenError(409, "The host manages the Conduit plugin, so restarting the gateway is handled by the host")
    try:
        from hermes_cli.gateway import (_installed_service_kind_for, _select_systemd_scope, _systemctl_cmd,
                                        get_service_name, supports_systemd_services)
        systemd = supports_systemd_services() and _installed_service_kind_for(lambda: False) == "systemd"
    except Exception:  # noqa: BLE001 — a Hermes that can't say: no force
        logger.debug("Conduit plugin: couldn't tell how the gateway is run", exc_info=True)
        systemd = False
    if not systemd:
        raise core.TokenError(501, "Conduit can force a restart only for a gateway systemd runs. "
                                   "Run hermes gateway stop, then hermes gateway start, on the host.")
    global _forced_restart_at, _forced_for_job
    with _self_update_lock:  # the thread and its job read together, as a job start sets them
        running = _self_update_thread is not None and _self_update_thread.is_alive()
        owner = str((_self_update_job or {}).get("id") or "") if running else None
    command = _systemctl_cmd(_select_systemd_scope(False)) + ["restart", "--no-block", get_service_name()]
    logger.warning("Conduit plugin: forcing a gateway restart (%s)", " ".join(command))
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              timeout=30, start_new_session=True)
    except subprocess.TimeoutExpired:
        raise core.TokenError(502, "systemd didn't answer the restart in 30 seconds")
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()[-300:]
        raise core.TokenError(502, f"systemd didn't take the restart: {detail}" if detail
                              else "systemd didn't take the restart")
    _forced_restart_at, _forced_for_job = time.time(), owner


# Hermes' `hermes gateway restart` checks the installed unit against the one it would write
# first, and writing a system unit for root without a User= line raises (its "pass
# --run-as-user root" refusal, meant for `gateway install`). On a gateway systemd runs as
# root that way (an LXC host), every restart Hermes runs dies there, before stopping anything.
_ROOT_UNIT_REFUSAL = "Refusing to install the gateway system service as root"
_RESTART_LOG_TAIL_BYTES = 16384


def _restart_log_says_root_refusal() -> bool:
    """Whether the last `hermes gateway restart` the dashboard spawned died on Hermes' root
    refusal: the end of its log, from its last header on."""
    try:
        gateway = importlib.import_module("hermes_cli.web_server_gateway")
        path = Path(gateway._ACTION_LOG_DIR) / gateway._ACTION_LOG_FILES["gateway-restart"]
        with open(path, "rb") as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - _RESTART_LOG_TAIL_BYTES))
            tail = log.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — no log to read: not this failure
        logger.debug("Conduit plugin: couldn't read the gateway restart's log", exc_info=True)
        return False
    section = tail.rsplit("=== gateway-restart started", 1)[-1]
    return _ROOT_UNIT_REFUSAL in section


def restart_after_root_refusal() -> bool:
    """When Hermes' own gateway restart died on its root refusal (above) and systemd runs the
    gateway as a system unit and this dashboard is root, restarts it with `systemctl restart
    --no-block`, as Hermes would have once its check passed. Nothing was stopped, so the
    gateway's stop still lets running work finish (TimeoutStopSec). Whether it was sent."""
    if not _restart_log_says_root_refusal():
        return False
    try:
        from hermes_cli.gateway import (_installed_service_kind_for, _select_systemd_scope, _systemctl_cmd,
                                        get_service_name, supports_systemd_services)
        system = (os.geteuid() == 0 and supports_systemd_services()
                  and _installed_service_kind_for(lambda: False) == "systemd" and _select_systemd_scope(False))
        command = _systemctl_cmd(True) + ["restart", "--no-block", get_service_name()] if system else None
    except Exception:  # noqa: BLE001 — a Hermes that can't say: leave the failure as it is
        logger.debug("Conduit plugin: couldn't tell how the gateway is run", exc_info=True)
        return False
    if command is None:
        return False
    logger.warning("Conduit plugin: Hermes' gateway restart refused a root system unit; restarting "
                   "through systemd (%s)", " ".join(command))
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              timeout=30, start_new_session=True)
    except (OSError, subprocess.TimeoutExpired):
        logger.warning("Conduit plugin: systemd didn't take the gateway restart", exc_info=True)
        return False
    if done.returncode != 0:
        logger.warning("Conduit plugin: systemd didn't take the gateway restart: %s",
                       (done.stderr or done.stdout or "").strip()[-300:])
        return False
    return True


def watch_restart_for_root_refusal(proc: Any) -> None:
    """For a restart spawned and left to run (a settings save's): when it ends failed on the
    root refusal, restarts through systemd in its place."""
    def watch() -> None:
        with contextlib.suppress(Exception):
            if proc.wait() != 0:
                restart_after_root_refusal()

    threading.Thread(target=watch, name="conduit-gateway-restart-watch", daemon=True).start()


def _gateway_draining() -> bool:
    """Whether the gateway is letting running work finish before its restart stops it."""
    try:
        from gateway.status import read_runtime_status, runtime_status_is_stale
    except Exception:  # noqa: BLE001 — a broken import reads as one that's missing
        return False
    for home in _gateway_homes():
        try:
            record = read_runtime_status(home / "gateway_state.json")
            if record and not runtime_status_is_stale(record):
                return record.get("gateway_state") == "draining"
        except Exception:  # noqa: BLE001 — unknown reads as not draining: the old limit applies
            logger.debug("Conduit plugin: couldn't read the gateway's state", exc_info=True)
            return False
    return False


def _gateways_running() -> Set[Tuple[int, Any]]:
    """The gateways up now, each as (pid, start time): what a restart must replace."""
    try:
        from gateway.status import read_runtime_status, runtime_status_is_stale
    except Exception:  # noqa: BLE001 — a Hermes that can't say has none to compare
        return set()
    running: Set[Tuple[int, Any]] = set()
    for home in _gateway_homes():
        try:
            record = read_runtime_status(home / "gateway_state.json")
            if (record and not runtime_status_is_stale(record)
                    and record.get("gateway_state") in ("running", "degraded")):
                running.add((int(record["pid"]), record.get("start_time")))
        except Exception:  # noqa: BLE001 — unreadable reads as not running
            logger.debug("Conduit plugin: couldn't read the gateway's state", exc_info=True)
    return running


def _gateway_start_time_is_self(start_time: Any) -> bool:
    """Whether a gateway state record's start_time is this process's, so a recycled pid never
    counts as this process. False when it can't be read: detection impossible keeps today's behaviour."""
    if start_time is None or isinstance(start_time, bool):
        return False
    try:
        from gateway.status import get_process_start_time
        current = get_process_start_time(os.getpid())
    except Exception:  # noqa: BLE001 — no fingerprint to compare
        current = None
    for candidate in (current, _own_start_time()):
        if candidate is None or isinstance(candidate, bool):
            continue
        try:
            if float(start_time) == float(candidate):
                return True
        except (TypeError, ValueError, OverflowError):
            continue
    return False


def _gateway_listed_self(before: Set[Tuple[int, Any]]) -> bool:
    """Whether the gateways a restart was sent to included this process, as the gateway hosting
    this dashboard (same pid and start time; a recycled pid never counts). Unreadable or unknown
    reads as not this process."""
    try:
        pid = os.getpid()
        return any(int(entry_pid) == pid and _gateway_start_time_is_self(start_time)
                   for entry_pid, start_time in before)
    except Exception:  # noqa: BLE001 — detection impossible: keep today's behaviour (re-exec)
        return False


def _gateway_record_is_self(record: Dict[str, Any]) -> bool:
    try:
        if int(record["pid"]) != os.getpid():
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return _gateway_start_time_is_self(record.get("start_time"))


def _gateway_draining_self() -> bool:
    """Whether this process is a gateway that is draining on its way out (its state names this
    process, pid and start time)."""
    try:
        from gateway.status import read_runtime_status, runtime_status_is_stale
    except Exception:  # noqa: BLE001 — a broken import reads as one that's missing
        return False
    for home in _gateway_homes():
        try:
            record = read_runtime_status(home / "gateway_state.json")
            if (record and not runtime_status_is_stale(record)
                    and record.get("gateway_state") == "draining"
                    and _gateway_record_is_self(record)):
                return True
        except Exception:  # noqa: BLE001 — unreadable reads as not draining
            logger.debug("Conduit plugin: couldn't read the gateway's state", exc_info=True)
    return False


def _detached_restart(spawn_restart: Callable[..., Any], restart_kwargs: Dict[str, Any]) -> Callable[[], Any]:
    """The restart to spawn: Hermes' own with ``--detach`` where it has the flag. A gateway no
    service manager runs (the Hermes desktop app's) is restarted by starting its replacement,
    and without the flag the restart command becomes that gateway and never exits: the wait
    below timed out and killed it (notifier issue 1062). Under a service the flag changes
    nothing. A restart already on its way is Hermes' to reuse or refuse, as before."""
    def plain() -> Any:
        return spawn_restart(None, **restart_kwargs)[0]

    if not restart_kwargs.get("interrupt"):
        return plain  # --detach came after --interrupt
    try:
        getattr(importlib.import_module("hermes_cli.gateway_runtime_start"), "start_detached_replacement")  # what --detach runs
        gateway = importlib.import_module("hermes_cli.web_server_gateway")
        subcommand, spawn_action, procs = gateway._gateway_subcommand, gateway._spawn_hermes_action, gateway._ACTION_PROCS
    except (ImportError, AttributeError):
        return plain

    def detached() -> Any:
        existing = procs.get("gateway-restart")
        if existing is not None and existing.poll() is None:
            return plain()
        return spawn_action([*subcommand(None, "restart"), "--interrupt", "--detach"], "gateway-restart")

    return detached


def _hermes_update_steps(force: bool = False, *,
                         pull_only: bool = False) -> Tuple[Callable[[], Dict[str, Any]], Callable[..., int]]:
    """Hermes' own plugin pull and gateway restart, or 501 when this Hermes lacks them.
    force: the user accepted a caution verdict of Hermes' install scan (a dangerous one
    Hermes refuses even so). pull_only: skip loading the gateway restart (for a host that
    cannot restart itself or the gateway)."""
    try:
        plugins_cmd = importlib.import_module("hermes_cli.plugins_cmd")
        web_server = None if pull_only else importlib.import_module("hermes_cli.web_server")
    except ImportError as exc:
        # Only a Hermes without these modules; a broken import inside Hermes is a real failure.
        if exc.name not in ("hermes_cli", "hermes_cli.plugins_cmd", "hermes_cli.web_server"):
            raise
        raise core.TokenError(501, "This Hermes can't run the plugin update on its own")
    dashboard_update_user_plugin = getattr(plugins_cmd, "dashboard_update_user_plugin", None)
    _spawn_gateway_restart = None if pull_only else getattr(web_server, "_spawn_gateway_restart", None)
    if not callable(dashboard_update_user_plugin) or (not pull_only and not callable(_spawn_gateway_restart)):
        raise core.TokenError(501, "This Hermes can't run the plugin update on its own")

    def pull() -> Dict[str, Any]:
        # A dashboard still running the Hermes it started with, after Hermes was updated
        # under it, mixes the two in one process: what it loaded is old, what the pull
        # imports now is new, and the new code calls into the old ("'PythonDeclaration'
        # object has no attribute 'installs_packages'", a dashboard started on Hermes 0.22.3
        # updated to 0.22.4). A fresh process runs the Hermes on disk, whole; the dashboard
        # restart at the end of the update then loads it here too.
        # A profile's copy is a link to the main install (profile_copies.py), which Hermes'
        # updater refuses as outside that profile's plugins/: the pull runs in the main
        # install's home, which every profile's copy follows (notifier issue 1514).
        home = _install_home()
        if home is not None or _hermes_changed_on_disk(sys.modules.get("hermes_cli")):
            return _pull_in_fresh_process(force, home)
        if not force:
            return dashboard_update_user_plugin(core.PLUGIN_NAME)
        if not _takes_force(dashboard_update_user_plugin):
            return {"ok": False, "error": SCAN_FORCE_UNSUPPORTED}
        return dashboard_update_user_plugin(core.PLUGIN_NAME, force=True)

    if pull_only:
        def no_restart(draining: Callable[[], None] = lambda: None) -> int:
            return 0
        return pull, no_restart

    # interrupt arrived with the drain refusal (Hermes 2026-10-20); before it
    # nothing refused a restart, so an older Hermes restarts without it.
    try:
        inspect.signature(_spawn_gateway_restart).bind(None, interrupt=True)
    except (TypeError, ValueError):
        restart_kwargs: Dict[str, Any] = {}
    else:
        restart_kwargs = {"interrupt": True}

    spawn_restart = _detached_restart(_spawn_gateway_restart, restart_kwargs)

    def restart_gateway(draining: Callable[[], None] = lambda: None) -> int:
        before = _gateways_running()
        proc = spawn_restart()
        waited = 0.0
        while True:
            try:
                code = proc.wait(timeout=SELF_UPDATE_GATEWAY_LIMIT_S)
            except subprocess.TimeoutExpired:
                waited += SELF_UPDATE_GATEWAY_LIMIT_S
                # Hermes' restart waits out the drain, then forces it: still going, not failed.
                if waited < SELF_UPDATE_DRAIN_LIMIT_S and _gateway_draining():
                    draining()
                    continue
                # On a Hermes without --detach the command itself is the new gateway, still
                # running: the restart happened, and killing it would take the gateway down.
                if _gateways_running() - before:
                    return 0
                # Failed is failed: a restart finishing later mustn't contradict the job.
                with contextlib.suppress(OSError):
                    proc.kill()
                # Reaped, so it doesn't linger as a zombie of this dashboard.
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
                raise
            # Hermes' restart dies on a root system unit without User= (its install check):
            # systemd restarts it instead.
            return 0 if code != 0 and restart_after_root_refusal() else code

    return pull, restart_gateway


# When this module loaded: after a re-exec (_reexec keeps the pid, so its creation time) it
# loads again, with the Hermes on disk then.
_MODULE_LOADED_AT = time.time()


def _process_start_time() -> Optional[float]:
    """When this process loaded the Hermes it runs: its start, or its last re-exec."""
    try:
        import psutil  # a Hermes dependency
        return max(float(psutil.Process(os.getpid()).create_time()), _MODULE_LOADED_AT)
    except Exception:  # noqa: BLE001 — not knowing reads as unchanged: the pull runs here, as before
        return None


def _hermes_root(hermes_cli: Any) -> Optional[str]:
    """The Hermes checkout this process runs: the folder holding hermes_cli."""
    file = getattr(hermes_cli, "__file__", None)
    return os.path.dirname(os.path.dirname(os.path.realpath(file))) if file else None


def _hermes_changed_on_disk(hermes_cli: Any, started: Optional[float] = None) -> bool:
    """Whether Hermes' code this process loaded changed on disk after it started (a
    `hermes update` without a dashboard restart)."""
    root = _hermes_root(hermes_cli)
    started = _process_start_time() if started is None else started
    if root is None or started is None:
        return False
    prefix = root + os.sep
    plugin = os.path.realpath(core._plugin_root()) + os.sep
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if not isinstance(file, str):
            continue
        file = os.path.realpath(file)
        if not file.startswith(prefix) or file.startswith(plugin):
            continue
        try:
            if os.stat(file).st_mtime > started + _HERMES_CHANGED_MARGIN_S:
                return True
        except OSError:  # gone from disk: changed too
            return True
    return False


def _takes_force(update: Callable[..., Any]) -> bool:
    try:
        inspect.signature(update).bind("name", force=True)
    except (TypeError, ValueError):
        return False
    return True


def _scan_held(result: Dict[str, Any]) -> Dict[str, Any]:
    """What a job keeps of Hermes' scan refusal: the verdict, and the first findings, worst
    first, so Conduit can show why the scan held it before the user accepts it."""
    verdict = result.get("scan_verdict")
    held: Dict[str, Any] = {"scan_verdict": verdict.strip().lower() if isinstance(verdict, str) and verdict.strip() else "dangerous"}
    findings = [f for f in result.get("scan_findings") or [] if isinstance(f, dict)]
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    findings.sort(key=lambda f: rank.get(str(f.get("severity", "")).lower(), 4))
    held["scan_findings"] = [
        {key: f[key] for key in ("severity", "category", "file", "line", "description")
         if isinstance(f.get(key), (str, int)) and not isinstance(f.get(key), bool)}
        for f in findings[:SCAN_FINDINGS_KEPT]]
    held["scan_finding_count"] = len(findings)
    return held


def _install_home() -> Optional[Path]:
    """The Hermes home whose plugins/ holds this plugin's folder itself, when that isn't this
    process's home (a profile's dashboard or plugin host running the profile's link to the
    main install). None when the folder is this home's own, or no home holds it."""
    try:
        from hermes_constants import get_hermes_home
        here = os.path.realpath(get_hermes_home())
        # By the folder that holds it, not by its name: a profile's link is named after the
        # install's folder (profile_copies._point_profile), which can be called anything.
        plugins = os.path.dirname(os.path.realpath(core._plugin_root()))
        for home in _hermes_homes():
            if os.path.join(os.path.realpath(home), "plugins") == plugins:
                return None if os.path.realpath(home) == here else home
    except Exception:  # noqa: BLE001 — not knowing pulls here, as before
        logger.debug("Conduit plugin: couldn't tell which home holds the plugin", exc_info=True)
    return None


def _pull_in_fresh_process(force: bool = False, home: Optional[Path] = None) -> Dict[str, Any]:
    """Hermes' plugin pull in a new process of the Hermes on disk, for this dashboard's home,
    or for ``home``, the one holding the plugin's folder (_install_home)."""
    env = dict(os.environ)
    if home is not None:
        env["HERMES_HOME"] = str(home)
    else:
        with contextlib.suppress(Exception):
            from hermes_constants import get_hermes_home
            env["HERMES_HOME"] = str(get_hermes_home())
    script = ("import inspect, json, sys\n"
              "from hermes_cli.plugins_cmd import dashboard_update_user_plugin as update\n"
              "if sys.argv[2] != '1':\n"
              "    result = update(sys.argv[1])\n"
              "else:\n"
              "    try:\n"
              "        inspect.signature(update).bind(sys.argv[1], force=True)\n"
              "    except (TypeError, ValueError):\n"
              f"        result = {{'ok': False, 'error': {SCAN_FORCE_UNSUPPORTED!r}}}\n"
              "    else:\n"
              "        result = update(sys.argv[1], force=True)\n"
              f"print({_FRESH_PULL_MARK!r} + json.dumps(result, default=str), flush=True)\n")
    restart = ("Hermes was updated on this host after the dashboard started. Restart the Hermes "
               "dashboard, then update the plugin again.")
    if home is not None and not _hermes_changed_on_disk(sys.modules.get("hermes_cli")):
        restart = f"Hermes' plugin update didn't run for {home}. The Hermes dashboard's log on the host says why."
    try:
        done = subprocess.run([sys.executable, "-c", script, core.PLUGIN_NAME, "1" if force else "0"], env=env,
                              cwd=_hermes_root(sys.modules.get("hermes_cli")) or None,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              timeout=SELF_UPDATE_FRESH_PULL_LIMIT_S,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        logger.warning("Conduit plugin: the update's pull in a fresh Hermes process timed out")
        return {"ok": False, "error": f"The update didn't finish on the host within "
                                      f"{int(SELF_UPDATE_FRESH_PULL_LIMIT_S // 60)} minutes. {restart}"}
    except OSError:
        logger.warning("Conduit plugin: couldn't start a fresh Hermes process for the update's pull", exc_info=True)
        return {"ok": False, "error": restart}
    for line in reversed(done.stdout.splitlines()):
        if line.startswith(_FRESH_PULL_MARK):
            with contextlib.suppress(ValueError):
                result = json.loads(line[len(_FRESH_PULL_MARK):])
                if isinstance(result, dict):
                    return result
    logger.warning("Conduit plugin: the update's pull in a fresh Hermes process failed (exit %s): %s",
                   done.returncode, (done.stderr or "")[-2000:])
    return {"ok": False, "error": restart}


# Hermes' words for a pull whose local edits conflicted with the update: it keeps them in a git
# stash and reports success (hermes_cli/plugins_cmd_git.py, in the update's `output`). The stash
# must be named: "not re-applied" alone could be some other step's words.
_STASHED_EDITS_MARK = "git stash"


def _stashed_local_edits(result: Dict[str, Any]) -> bool:
    """Whether Hermes kept the plugin's local edits in a git stash, as they conflicted with the update."""
    return _STASHED_EDITS_MARK in str(result.get("output") or "").casefold()


STASHED_EDITS_NOTE = ("Your own edits to the plugin conflicted with the update, so Hermes kept them in a "
                      "git stash on the host.")


def _self_update_failed(job: Dict[str, Any], detail: str, code: Optional[str] = None) -> None:
    # failed_step says how far it got: Conduit runs the steps itself only
    # when the pull itself failed.
    # The gateway's stage belonged to the step that ended.
    for key in ("gateway_stage", "running_chats", "gateway_restart_at"):
        job.pop(key, None)
    job.update(failed_step=job.get("step"), step="failed", detail=detail, finished_at=time.time())
    if code:
        job["code"] = code


def _bounded(step: Callable[[], Any], limit_s: float, what: str) -> None:
    """Runs a step that should be quick on a thread of its own and waits at most limit_s for it.
    Its error is raised here; past the limit the update goes on and the step is left to finish."""
    failure: List[BaseException] = []

    def run() -> None:
        try:
            step()
        except BaseException as error:  # noqa: BLE001
            failure.append(error)

    worker = threading.Thread(target=run, name="conduit-self-update-step", daemon=True)
    worker.start()
    worker.join(limit_s)
    if worker.is_alive():
        logger.warning("Conduit plugin: %s didn't finish in %d s; the update goes on without it", what, int(limit_s))
        return
    if failure:
        raise failure[0]


def _run_self_update(job: Dict[str, Any], path: Path, pull: Callable[[], Dict[str, Any]],
                     restart_gateway: Callable[..., int], schedule: Callable[[float, Callable[[], None]], Any],
                     homes: Callable[[], List[Path]], notify: Callable[[Dict[str, Any]], None],
                     sleep: Callable[[float], None] = time.sleep,
                     point_profiles: Callable[[], Any] = lambda: _point_profiles(),
                     gateway_work: Callable[[], int] = lambda: _gateway_work(),
                     restart_refusal: Optional[str] = None) -> None:
    global _self_restart_scheduled
    claimed_restart = False
    try:
        result = pull()
        if not _pull_came_back(job):
            # Its pull stalled and a newer update took over: that one carries on alone.
            logger.info("Conduit plugin: a stalled update's pull came back after a newer update started")
            return
        if not result.get("ok"):
            # Not found, no owned checkout, a re-pin needing consent, a blocked
            # scan: Hermes' own words, which Conduit acts on.
            code = next((flag for flag in ("consent_required", "scan_blocked") if result.get(flag)), None)
            if code == "scan_blocked":
                job.update(_scan_held(result))
            _self_update_failed(job, str(result.get("error") or "Hermes didn't apply the update"), code)
            return
        if _stashed_local_edits(result):
            # Kept through the reload with the job, for its notification: never Hermes' raw words,
            # which can name paths and files (notifier issue 1628).
            job["local_edits_stashed"] = True
        version = capabilities._plugin_version()
        if version is None:
            _self_update_failed(job, "The update left a plugin.yaml without a readable version on the host")
            return
        if restart_refusal is not None:
            # Out of "downloading" on disk first (issue 1103) and without version yet (#1110)
            # while profiles are pointed. A plugin host or Desktop backend skips both restarts
            # and ends restart_needed so Conduit can follow the pull and show the restart ask.
            # restarts_skipped: neither restart ran, so the apps don't say the gateway did
            # (notifier issue 774's words are for a re-exec refused after the gateway restart).
            job.update(step="restarting_dashboard", restarts_skipped=True)
            _write_self_update(path, job)
            _bounded(point_profiles, SELF_UPDATE_POINT_PROFILES_S, "pointing profiles at the update")
            job["version"] = version
            if capabilities.LOADED_VERSION is not None and version == capabilities.LOADED_VERSION:
                # Nothing new to load: no restart is owed, skipped or not.
                job.pop("restarts_skipped", None)
                job.update(step="done", loaded_version=capabilities.LOADED_VERSION, finished_at=time.time())
                return
            _self_update_failed(job, restart_refusal, "restart_needed")
            return
        # Out of "downloading" on disk first: a stall marked on that step can't free the slot of
        # a pull that came back, so a later step holding the thread must not read as one (issue 1103).
        # Without the version yet: a dashboard restarted while profiles are pointed would read a
        # version it loaded as the update done, though the gateway restart was never sent.
        job["step"] = "restarting_gateway"
        _write_self_update(path, job)
        # Before the restart, so the profiles it restarts load the new version with it. A profile
        # running its own gateway loads it when that gateway restarts.
        _bounded(point_profiles, SELF_UPDATE_POINT_PROFILES_S, "pointing profiles at the update")
        # Until the restart is sent: a dashboard restarted before then (during the wait below)
        # loads the new plugin, but the gateway still runs the old one.
        job.update(version=version, gateway_pending=True)
        _write_self_update(path, job)
        # The gateway's running work first, while it still serves (issue 546). Past the limit
        # the restart goes ahead: the gateway then waits for the work itself, up to its own cap.
        waited = 0.0
        while waited < SELF_UPDATE_GATEWAY_WAIT_S and not _restart_now.is_set() and (running := gateway_work()):
            if job.get("gateway_stage") != "waiting" or job.get("running_chats") != running:
                job.update(gateway_stage="waiting", running_chats=running)
                _write_self_update(path, job)
            sleep(SELF_UPDATE_CHATS_RECHECK_S)
            waited += SELF_UPDATE_CHATS_RECHECK_S
        # Restarting now, no longer waiting.
        for key in ("gateway_pending", "gateway_stage", "running_chats"):
            job.pop(key, None)
        try:
            _write_self_update(path, job)
        except BaseException:
            # The restart wasn't sent: a failure here must not read as taken down with it.
            job["gateway_pending"] = True
            raise

        def draining() -> None:
            if job.get("gateway_stage") != "draining":
                job.update(gateway_stage="draining")
                job.pop("running_chats", None)
                # A status read misses the stage at worst; the restart goes on.
                with contextlib.suppress(OSError):
                    _write_self_update(path, job)

        # Before the restart: whether it includes the gateway hosting this dashboard.
        try:
            gateways_before = _gateways_running()
        except Exception:  # noqa: BLE001 — unreadable: not known to be this process
            logger.debug("Conduit plugin: couldn't read the gateways before the restart", exc_info=True)
            gateways_before = set()
        # What must be gone before the update is done, whichever process ends it. On disk before
        # the restart, which can take this process with it.
        job["gateways"] = [list(gateway) for gateway in gateways_before]
        job["awaited"] = dashboards.awaited(path.parent, version, job["gateways"])
        # When the gateway's own wait began, for Conduit's "restarts by".
        job["gateway_restart_at"] = time.time()
        with contextlib.suppress(OSError):
            _write_self_update(path, job)
        try:
            exit_code = restart_gateway(draining)
        except subprocess.TimeoutExpired:
            exit_code = None
        if exit_code != 0 and _forcing.is_set():
            _wait_for_force()
        # A force sent during this job, whether while it waited for the gateway's work or while
        # this restart drained (a force from before it started is no restart of its own).
        if exit_code != 0 and _forced_restart_at is not None and _forced_for_job == job.get("id"):
            # Restart now forced it through systemd: that restart is the one that happened, and
            # the dashboard goes on as if this one had.
            logger.info("Conduit plugin: the update's gateway restart was forced through systemd")
            exit_code = 0
        for key in ("gateway_stage", "running_chats", "gateway_restart_at"):
            job.pop(key, None)
        if exit_code != 0:
            _self_update_failed(job, "The plugin is updated, but the gateway didn't restart. "
                                     "Run hermes gateway status on the host.")
            return
        if capabilities.LOADED_VERSION is not None and job["version"] == capabilities.LOADED_VERSION:
            # Nothing new on disk for this dashboard to load; the others may still have to.
            if _others_loaded(job, path, homes, sleep):
                job.update(step="done", loaded_version=capabilities.LOADED_VERSION, finished_at=time.time())
            return
        gateway_restarted_self = _gateway_listed_self(gateways_before)
        if gateway_restarted_self:
            logger.warning("Conduit plugin: the gateway hosts this dashboard; its restart loads plugin %s, "
                           "so this process is not re-execing while it stops", job["version"])
        waited = 0.0
        while running := _running_turns(os.getpid(), homes(), _own_start_time()):
            if waited >= SELF_UPDATE_CHATS_LIMIT_S:
                _self_update_failed(job, "Chats were still running after two hours. Restart the Hermes "
                                         "dashboard on this host to finish the update", "restart_needed")
                return
            if job.get("running_chats") != running:
                job.update(step="waiting_for_chats", running_chats=running)
                _write_self_update(path, job)
            sleep(SELF_UPDATE_CHATS_RECHECK_S)
            waited += SELF_UPDATE_CHATS_RECHECK_S
        with _self_restart_lock:
            # Taken before the step is written, so a status read never sees
            # the restart step without a restart on its way.
            already = _self_restart_scheduled
            _self_restart_scheduled = True
        claimed_restart = not already
        job.update(step="restarting_dashboard", running_chats=0)
        _write_self_update(path, job)
        if already:
            return
        # It checks again for a turn started meanwhile.
        gateway_wait_from = time.monotonic() if gateway_restarted_self else None
        schedule(SELF_RESTART_DELAY_S, lambda: _restart_when_idle(schedule, homes, gateway_wait_from))
        claimed_restart = False
        return
    except Exception as exc:  # noqa: BLE001 — the job says how it ended, whatever ended it
        if claimed_restart:
            # Nothing was scheduled: a later restart must not read as already on its way.
            with _self_restart_lock:
                _self_restart_scheduled = False
        logger.exception("Conduit plugin: the update on the host failed")
        _self_update_failed(job, f"The update failed on the host ({type(exc).__name__})")
    finally:
        if job["step"] in ("done", "failed") and not _superseded(job):
            with contextlib.suppress(OSError):
                _write_self_update(path, job)
            notify(job)


def _gateways_left(job: Dict[str, Any], root: Path) -> List[int]:
    """The pids of the gateways the update restarted that still run the plugin they had: the
    same process, unless it loaded the new version in place (_reexec keeps the pid)."""
    try:
        from gateway.status import get_process_start_time
    except Exception:  # noqa: BLE001 — a Hermes that can't say has none to compare
        return []
    reloaded = {record["pid"] for record in dashboards.running(root)
                if record.get("loaded_version") == job.get("version")} | {os.getpid()}
    left = []
    for entry in job.get("gateways") or []:
        try:
            pid, start = int(entry[0]), entry[1]
            if pid not in reloaded and start is not None and get_process_start_time(pid) == start:
                left.append(pid)
        except Exception:  # noqa: BLE001 — unreadable reads as gone
            logger.debug("Conduit plugin: couldn't check a gateway the update restarted", exc_info=True)
    return left


def _others_behind(job: Dict[str, Any], root: Path) -> bool:
    """Whether another process still runs the old plugin, or hasn't come back with the new one."""
    return bool(dashboards.behind(root, job.get("version")) or _gateways_left(job, root)
                or ("awaited" in job and dashboards.not_back(root, job.get("version"), job["awaited"]))
                or dashboards.unrecorded(root, _job_time(job.get("started_at"))))


def _others_loaded(job: Dict[str, Any], path: Path, homes: Callable[[], List[Path]],
                   sleep: Callable[[float], None] = time.sleep) -> bool:
    """Waits until every other process of this Hermes runs the updated plugin, asking its
    dashboards to restart themselves. False once the job says which one didn't."""
    root = path.parent
    if "awaited" not in job:
        job["awaited"] = dashboards.awaited(root, job["version"], [])
    # Restarts a dashboard once: one that comes back on the old version isn't asked again.
    asked: Set[Tuple[Any, Any]] = set()
    said: Optional[Dict[str, Any]] = None
    waited = idle = quiet = 0.0
    while True:
        late = dashboards.behind(root, job["version"])
        gateways = _gateways_left(job, root)
        missing = dashboards.not_back(root, job["version"], job["awaited"])
        if not late and not gateways and not missing:
            break
        for record in late:
            if (record.get("host"), record["pid"]) not in asked:
                asked.add((record.get("host"), record["pid"]))
                job["restart_dashboards"] = [*job.get("restart_dashboards", []), record.get("boot_id")]
        chats_running = sum(record.get("running_chats") or 0 for record in late)
        draining = bool(gateways) and _gateway_draining()
        for key in ("gateway_stage", "running_chats"):
            job.pop(key, None)
        if chats_running:
            job.update(step="waiting_for_chats", running_chats=chats_running)
        elif draining:
            job.update(step="restarting_gateway", gateway_stage="draining")
        else:
            job.update(step="restarting_dashboard", running_chats=0)
        # Work it lets finish is no sign that a restart isn't coming.
        idle = 0.0 if chats_running or draining else idle + SELF_UPDATE_CHATS_RECHECK_S
        limit = SELF_UPDATE_GATEWAY_LIMIT_S if late or gateways else SELF_UPDATE_COMES_BACK_S
        if idle > limit or waited >= SELF_UPDATE_CHATS_LIMIT_S:
            if gateways or (not late and any(one["gateway"] for one in missing)):
                also = ", ".join(str(record["pid"]) for record in late)
                _self_update_failed(job, "The plugin is updated, but the gateway didn't restart. "
                                         "Run hermes gateway status on the host."
                                    + (f" The Hermes dashboard beside it (process {also}) needs a restart too"
                                       if also else ""))
            elif late:
                old = [record["pid"] for record in late]
                _dashboard_left(job, old)
                down = ", ".join(str(one["pid"]) for one in missing if not one["gateway"] and one["pid"] not in old)
                if down:
                    job["detail"] += f". Another hasn't come back from its restart (it was process {down})"
            else:
                named = ", ".join(str(one["pid"]) for one in missing)
                _self_update_failed(job, "The plugin is updated, but another dashboard of this Hermes didn't come "
                                         f"back from its restart (it was process {named}). Start it again",
                                    "restart_needed")
            return False
        now_says = {key: job.get(key) for key in ("step", "running_chats", "restart_dashboards")}
        if now_says != said or quiet >= SELF_UPDATE_STILL_WAITING_S:
            _write_self_update(path, job)
            said, quiet = now_says, 0.0
        sleep(SELF_UPDATE_CHATS_RECHECK_S)
        waited += SELF_UPDATE_CHATS_RECHECK_S
        quiet += SELF_UPDATE_CHATS_RECHECK_S
    for key in ("gateway_stage", "running_chats", "restart_dashboards", "awaited"):
        job.pop(key, None)
    # One still on a plugin from before the records can't be asked, only named, until it's restarted.
    old = dashboards.unrecorded(root, _job_time(job.get("started_at")))
    if old:
        _dashboard_left(job, old)
        return False
    return True


def _dashboard_left(job: Dict[str, Any], pids: List[int]) -> None:
    named = ", ".join(str(pid) for pid in pids)
    _self_update_failed(job, f"Another dashboard of this Hermes still runs the old plugin (process {named}). "
                             "Restart it to finish the update", "restart_needed")


def start_self_update(profile: Optional[str], schedule: Callable[[float, Callable[[], None]], Any], *,
                      force: bool = False, version: Optional[str] = None,
                      path: Optional[Path] = None,
                      steps: Optional[Tuple[Callable[[], Dict[str, Any]], Callable[..., int]]] = None,
                      homes: Optional[Callable[[], List[Path]]] = None,
                      notify: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """Starts the update on the host, or returns the one still under way. ``version``: the
    plugin version to go up to; without one, the newest."""
    global _self_update_thread, _self_update_job
    # A host that manages the plugin pulls nothing from here. When the copy it put on disk
    # waits for its restarts, the job runs only those (the gateway's, with its drain and its
    # root-unit fallback, then the dashboard's); otherwise there is nothing to do.
    managed = capabilities.is_managed()
    # An unreadable copy on disk reads as nothing waiting: no job, no failure push.
    if managed and not _pending_disk_restart():
        raise core.TokenError(409, "The host manages the Conduit plugin, so it updates with the host, not from Conduit")
    refusal = _self_restart_refusal(update=True)
    restart_refusal = refusal[1] if refusal is not None else None
    # force only ever reaches Hermes' pull, which refuses a dangerous verdict even so.
    if steps is not None:
        pull, restart_gateway = steps
    elif restart_refusal is not None:
        pull, restart_gateway = _hermes_update_steps(force=force, pull_only=True)
    else:
        pull, restart_gateway = _hermes_update_steps(force=True) if force else _hermes_update_steps()
    if managed:
        def pull() -> Dict[str, Any]:
            return {"ok": True}
    else:
        hermes_pull = pull

        def pull() -> Dict[str, Any]:
            with plugin_channel.updating_to(version) as refused:
                return {"ok": False, "error": refused} if refused else hermes_pull()
    path = path or _self_update_path()
    with _self_update_lock:
        if _self_update_thread is not None and _self_update_thread.is_alive():
            current = _self_update_status(path, None, notify or _notify_self_update)
            if not _stalled_pull(current):
                return current or dict(_self_update_job or {"id": "", "step": "downloading"})
            # Its pull never came back, and the job says so: a new update starts, and the
            # stalled thread, should Hermes ever answer it, stops there (issue 1080).
        # A job whose thread ended can still be under way: the dashboard
        # restart it handed over hasn't happened yet.
        current = self_update_status(path, notify=notify)
        if current is not None and current.get("step") in SELF_UPDATE_RUNNING:
            return current
        mint = _self_update_limiter.acquire("")
        job: Dict[str, Any] = {
            "id": uuid.uuid4().hex, "step": "downloading", "from_version": capabilities.LOADED_VERSION,
            "boot_id": capabilities.BOOT_ID, "pid": os.getpid(), "profile": profile or "", "started_at": time.time(),
        }
        job["pull_started_at"] = job["started_at"]
        with _CLAIM["lock"]:
            # Read again under the lock: the stalled pull may have come back, and moved on,
            # since the status above.
            fresh = _read_self_update(path) or current
            if _claimed(fresh):
                # An earlier load's stalled pull came back: that job runs on.
                _self_update_limiter.release("", mint)
                return fresh
            # Named before it starts, so a stalled pull of an earlier load that comes back from
            # here on stops (_taken_over).
            previous_owner = sys.__dict__.get(_JOB_OWNER)
            _own_job(job)
        if restart_refusal is not None:
            # A host that restarts nothing (a plugin host, Hermes Desktop): Conduit can't follow
            # Hermes' own synchronous update there, so it shows a failed pull rather than
            # running that one (notifier issues 1379, 1514).
            job["pull_only"] = True
        try:
            _write_self_update(path, job)
            # A Restart now from an earlier update isn't this one's.
            _forget_restart_now()
            thread = threading.Thread(
                target=_run_self_update, name="conduit-self-update", daemon=True,
                args=(job, path, pull, restart_gateway, schedule, homes or _hermes_homes, notify or _notify_self_update),
                kwargs={"restart_refusal": restart_refusal})
            thread.start()
        except BaseException:
            # Nothing started: the attempt doesn't count against the limit, and the owner is
            # who it was.
            _self_update_limiter.release("", mint)
            with _CLAIM["lock"]:
                if previous_owner is None:
                    sys.__dict__.pop(_JOB_OWNER, None)
                else:
                    sys.__dict__[_JOB_OWNER] = previous_owner
            raise
        _self_update_job, _self_update_thread = job, thread
        return dict(job)


def _stalled_pull(job: Optional[Dict[str, Any]]) -> bool:
    """The running thread's job, marked failed because its pull never came back, and still in
    it: once the pull returns, the thread carries the job on and the slot stays its own."""
    return (job is not None and job.get("step") == "failed" and job.get("code") == "pull_stalled"
            and _self_update_job is not None and job.get("id") == _self_update_job.get("id")
            and _pull_returned != job.get("id"))


def _pull_came_back(job: Dict[str, Any]) -> bool:
    """Called as the job's pull returns: whether it still owns the job file, and if so, the
    slot stays its own from here, in the same step, so no newer update can start beside it."""
    global _pull_returned
    with _self_update_lock, _CLAIM["lock"]:
        if _self_update_job is not None and _self_update_job.get("id") != job.get("id"):
            return False
        if _taken_over(job):
            return False
        _pull_returned = _CLAIM["pulled"] = job.get("id")
        _CLAIM["thread"] = (job.get("id"), threading.current_thread())
        return True


def _claimed(job: Optional[Dict[str, Any]]) -> bool:
    """Under _CLAIM's lock: whether this job's stalled pull came back and its thread is still
    on it. A thread that ended (a write that failed) holds nothing, so an update can start. A
    claim made by an earlier version, which names no thread, holds as it did there."""
    if job is None or _CLAIM.get("pulled") != job.get("id"):
        return False
    claimant = _CLAIM.get("thread")
    if isinstance(claimant, tuple) and claimant[0] == job.get("id") and not claimant[1].is_alive():
        return False
    return job.get("code") == "pull_stalled" or job.get("step") in SELF_UPDATE_RUNNING


def _superseded(job: Dict[str, Any]) -> bool:
    """A newer update started while this job's pull stalled: it owns the job file now."""
    with _self_update_lock:
        return (_self_update_job is not None and _self_update_job.get("id") != job.get("id")) or _taken_over(job)


def self_update_status(path: Optional[Path] = None, now: Optional[float] = None,
                       notify: Optional[Callable[[Dict[str, Any]], None]] = None) -> Optional[Dict[str, Any]]:
    """The latest job, with one this dashboard can no longer finish marked failed."""
    path = path or _self_update_path()
    with _self_update_lock:
        return _self_update_status(path, now, notify or _notify_self_update)


def _job_time(value: Any) -> float:
    """A job file's timestamp; an unreadable one counts as long ago."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _stale_after(job: Dict[str, Any]) -> float:
    """How long a running job may stay quiet. One an earlier load of these files in this
    process runs (from a version that names no owner) can wait out the chats or the drain,
    which write nothing while the count holds, so it gets the longer of their limits on top."""
    if (core.LOADED_BESIDE_AN_EARLIER_LOAD and job.get("pid") == os.getpid()
            and job.get("boot_id") != capabilities.BOOT_ID):
        return (max(SELF_UPDATE_CHATS_LIMIT_S, SELF_UPDATE_DRAIN_LIMIT_S) + SELF_UPDATE_GATEWAY_WAIT_S
                + SELF_UPDATE_STALE_S)
    return SELF_UPDATE_STALE_S


def _self_update_status(path: Path, now: Optional[float],
                        notify: Callable[[Dict[str, Any]], None]) -> Optional[Dict[str, Any]]:
    job = _read_self_update(path)
    if job is None or job.get("step") not in SELF_UPDATE_RUNNING:
        return job
    earlier = _earlier_load_runs(job)
    if earlier is not None:
        return earlier(path, now, notify)
    alive = _self_update_thread is not None and _self_update_thread.is_alive()
    stuck_pull = (job["step"] == "downloading" and job.get("pull_started_at") is not None
                  and (now or time.time()) - _job_time(job.get("pull_started_at")) > SELF_UPDATE_PULL_STALL_S)
    if alive and job.get("boot_id") == capabilities.BOOT_ID and not stuck_pull:
        # Its thread is still on it, however long the chats take.
        return job
    if job.get("boot_id") == capabilities.BOOT_ID and job["step"] == "restarting_dashboard" and _self_restart_scheduled:
        # The restart waits for the chats; it finishes the job when it lands.
        return job
    if alive and job.get("boot_id") == capabilities.BOOT_ID:
        # Hermes' pull never came back: say so rather than "downloading" for good. The thread
        # carries on if it ever does, and its next write replaces this one.
        _self_update_failed(job, SELF_UPDATE_PULL_STALLED, "pull_stalled")
    elif job.get("boot_id") == capabilities.BOOT_ID and job["step"] != "restarting_dashboard" and not alive:
        _self_update_failed(job, "The update stopped on the host before it finished")
    elif job.get("boot_id") == capabilities.BOOT_ID and job["step"] == "restarting_dashboard" and not _self_restart_scheduled:
        # The re-exec failed (and was logged): the new plugin waits for a restart.
        _self_update_failed(job, "Restart the Hermes dashboard on this host to finish the update",
                            "restart_needed")
    elif (now or time.time()) - _job_time(job.get("updated_at")) > _stale_after(job):
        _self_update_failed(job, "The update didn't finish on the host")
    else:
        return job
    with contextlib.suppress(OSError):
        _write_self_update(path, job)
    # Conduit may be closed: the asking profile hears it ended.
    timer = threading.Timer(0, notify, args=(dict(job),))
    timer.daemon = True
    timer.start()
    return job


def _windows_pid_running(pid: int) -> bool:
    """Windows has no signal 0: os.kill(pid, 0) there terminates the process.
    Open it for a query instead; one this process may not open counts as
    running."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such process
    try:
        code = wintypes.DWORD()
        return not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _another_live_process(pid: Any) -> bool:
    """Whether `pid` is a running process other than this one. The dashboard's
    re-exec keeps its pid; a dashboard restarted any other way has a new one."""
    if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= 2**31 - 1 or pid == os.getpid():
        return False
    if os.name == "nt":
        return _windows_pid_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _taken_down_by_gateway_restart(job: Dict[str, Any], now: Optional[float] = None) -> bool:
    """A job its dashboard marked failed as it went down with the gateway restart.

    A service manager can restart the dashboard together with the gateway, so
    the restart command it was waiting on dies with it and reads as failed.
    The new plugin is what this process loaded: that update finished.
    """
    return (job.get("step") == "failed" and job.get("failed_step") == "restarting_gateway"
            and not job.get("code") and not job.get("gateway_pending")
            and (now or time.time()) - _job_time(job.get("finished_at")) <= SELF_UPDATE_TAKEN_DOWN_S)


def finish_self_update_after_restart(path: Optional[Path] = None,
                                     notify: Optional[Callable[[Dict[str, Any]], None]] = None,
                                     delay: float = SELF_UPDATE_NOTIFY_DELAY_S) -> Optional[Dict[str, Any]]:
    """In a new dashboard process: ends a job the previous process left running,
    or one it marked failed as the gateway restart took it down."""
    path = path or _self_update_path()
    job = _read_self_update(path)
    if job is None or job.get("boot_id") == capabilities.BOOT_ID or _earlier_load_runs(job) is not None:
        return None
    if (core.LOADED_BESIDE_AN_EARLIER_LOAD and job.get("pid") == os.getpid()
            and job.get("step") in SELF_UPDATE_RUNNING):
        # Loaded in place beside an earlier load of these files whose own job this is, from a
        # version that names no owner (the update that brings this one): its thread carries it
        # on, and the status's staleness rule ends it only if it goes quiet.
        return None
    taken_down = _taken_down_by_gateway_restart(job)
    if job.get("step") not in SELF_UPDATE_RUNNING and not (taken_down and capabilities.LOADED_VERSION == job.get("version")):
        return None
    if _another_live_process(job.get("pid")):
        # Another process loading this file (a probe), while the dashboard runs the job.
        return None
    # Pulled (it has a version) and this process loaded it: done, whatever
    # restarted the dashboard (an update's own re-exec or a /self/restart).
    if job.get("gateway_pending"):
        if _self_restart_refusal() is not None:
            # A plugin host (or another process that mustn't restart Hermes) leaves it to the
            # dashboard: a gateway restarted from here would come back with this process's env.
            return None
        # It went down before it restarted the gateway, which still runs the old plugin.
        return _resume_gateway_restart(path, job, notify or _notify_self_update)
    if job.get("version") is not None and capabilities.LOADED_VERSION == job["version"]:
        for key in ("failed_step", "detail", "code", "gateway_stage", "running_chats", "gateway_restart_at"):
            job.pop(key, None)
        if _others_behind(job, path.parent):
            return _wait_for_the_others(path, job, notify or _notify_self_update)
        job.update(step="done", loaded_version=capabilities.LOADED_VERSION, finished_at=time.time())
    else:
        _self_update_failed(job, "The dashboard restarted before the update finished")
    _write_self_update(path, job)
    timer = threading.Timer(delay, notify or _notify_self_update, args=(dict(job),))
    timer.daemon = True
    timer.start()
    return job


def _wait_for_the_others(path: Path, job: Dict[str, Any], notify: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
    """Carries on a job whose own dashboard runs the new plugin while another process of this
    Hermes doesn't: it ends once they all do."""
    global _self_update_thread, _self_update_job

    def run() -> None:
        try:
            if _others_loaded(job, path, _hermes_homes):
                job.update(step="done", loaded_version=capabilities.LOADED_VERSION, finished_at=time.time())
        except Exception as exc:  # noqa: BLE001 — the job says how it ended, whatever ended it
            logger.exception("Conduit plugin: couldn't follow the update on this host's other dashboards")
            _self_update_failed(job, f"The update failed on the host ({type(exc).__name__})")
        if not _superseded(job):
            with contextlib.suppress(OSError):
                _write_self_update(path, job)
            notify(job)

    job.pop("finished_at", None)
    job.update(boot_id=capabilities.BOOT_ID, pid=os.getpid(), step="restarting_dashboard")
    with _self_update_lock:
        _write_self_update(path, job)
        thread = threading.Thread(target=run, name="conduit-self-update", daemon=True)
        _self_update_job, _self_update_thread = job, thread
        _own_job()
        thread.start()
    return job


def _resume_gateway_restart(path: Path, job: Dict[str, Any],
                            notify: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
    """Carries on a job whose dashboard restarted before the gateway did (during the wait for
    its running work): this process waits and restarts it. It already runs the new plugin, so
    the job ends there."""
    global _self_update_thread, _self_update_job

    def give_up() -> Dict[str, Any]:
        # At import nobody hears a raise: the job says it at once, and the asking profile hears it.
        logger.warning("Conduit plugin: couldn't carry on the update's gateway restart", exc_info=True)
        _self_update_failed(job, "The dashboard restarted before the gateway did. Restart the gateway "
                                 "on this host (hermes gateway restart) to finish the update")
        with contextlib.suppress(OSError):
            _write_self_update(path, job)
        timer = threading.Timer(0, notify, args=(dict(job),))
        timer.daemon = True
        timer.start()
        return job

    try:
        pull, restart_gateway = _hermes_update_steps()
    except Exception:  # noqa: BLE001
        return give_up()
    if capabilities.is_managed():
        # A host that manages the plugin pulls nothing from here, not even a resumed
        # job's no-op pull, which would take a newer version than the one it pinned.
        def pull() -> Dict[str, Any]:
            return {"ok": True}
    # From the pull again (a no-op once pulled), so a failure there reads as the pull's.
    job.update(boot_id=capabilities.BOOT_ID, pid=os.getpid(), step="downloading", pull_started_at=time.time())

    with _self_update_lock:
        try:
            _write_self_update(path, job)
            # A Restart now from an earlier update isn't this one's.
            _forget_restart_now()
            thread = threading.Thread(target=_run_self_update, name="conduit-self-update", daemon=True,
                                      args=(job, path, pull, restart_gateway, _timer, _hermes_homes, notify))
            thread.start()
        except Exception:  # noqa: BLE001 — a resume that can't begin ends the job, not an hour later
            return give_up()
        _self_update_job, _self_update_thread = job, thread
        _own_job()
    return job


_plugin_package_lock = threading.Lock()


def _plugin_client() -> Any:
    """client.py, imported as part of a package of this plugin's own files.

    This module is loaded by path, outside the plugin's package, and client.py
    imports its siblings relatively; the package here holds only what it
    imports, and never runs the plugin's __init__ (which registers hooks).
    """
    name = "conduit_push_dashboard_package"
    with _plugin_package_lock:
        if name not in sys.modules:
            package = types.ModuleType(name)
            package.__path__ = [core._plugin_root()]
            sys.modules[name] = package
        return importlib.import_module(f"{name}.client")


def _notify_self_update(job: Dict[str, Any]) -> None:
    """Tells the profile that asked how the update ended, when it is paired."""
    profile = job.get("profile") or None
    if job.get("step") == "done":
        title = "Conduit plugin updated"
        body = f"Version {job.get('loaded_version') or job.get('version')} is running."
    elif job.get("code") == "scan_blocked" and job.get("scan_verdict") == "caution":
        # Conduit offers Update Anyway for this one: Hermes' words would read as a dead end.
        title = "Conduit plugin update needs your OK"
        body = "Hermes' install scan held it for confirmation. Open Conduit to see what it found and update anyway."
    else:
        title = "Conduit plugin update didn't finish"
        body = str(job.get("detail") or "Open Conduit to see what happened.")
    if job.get("local_edits_stashed"):
        # The pull went through either way: the edits aren't lost, but they're no longer in use.
        body = f"{body} {STASHED_EDITS_NOTE}"
    try:
        with core._profile_scope(profile):
            client = _plugin_client()
            if not client.load_state():
                return
            events = sys.modules[f"{client.__package__}.events"]
            # Per outcome: a failure the restarted dashboard corrects isn't a
            # duplicate of the push the dying one sent, even when neither has
            # a code (the detail differs), and a pull that comes back after
            # the stall push sends its own, a plain error included: that push
            # carries what went wrong, which the stall push couldn't say.
            # The same outcome sent twice keeps one id.
            parts = (job["id"], job.get("step")) + ((job["code"],) if job.get("code") else ())
            if job.get("step") != "done":
                parts += (hashlib.sha256(str(job.get("detail") or "").encode("utf-8")).hexdigest()[:8],)
            event = events.push_event("background_task.finished", identifier=events.event_id("plugin-update", *parts),
                                      profile=profile or "default", profile_name=_bot_name(client), title=title, body=body)
            client.send_now(event)
    except Exception as exc:  # noqa: BLE001 — a notification is a courtesy; the job file has the outcome
        logger.warning("Conduit plugin: couldn't send the update notification (%s)", type(exc).__name__)


def _bot_name(client: Any) -> str:
    """The profile's bot name for a push (session_titles.bot_name); "" when it
    can't be read, so the push still goes out with the profile id."""
    try:
        return importlib.import_module(f"{client.__package__}.session_titles").bot_name()
    except Exception:  # noqa: BLE001 — a name is never worth the notification
        logger.debug("Conduit plugin: no bot name for the update notification", exc_info=True)
        return ""


@router.post("/self/update")
async def post_self_update(request: Request, response: Response, profile: Optional[str] = None,
                           force: bool = False, version: Optional[str] = None) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "Plugin updates")
    loop = asyncio.get_running_loop()

    def schedule(delay: float, fn: Callable[[], None]) -> None:
        # From the job's thread: the restart runs on the dashboard's own loop.
        loop.call_soon_threadsafe(loop.call_later, delay, fn)

    try:
        # Another profile's ?profile= would run the update in that profile's plugin host, which
        # restarts neither the gateway nor this dashboard (and Hermes keeps the profile from it,
        # so nobody hears how it ended). Conduit names the profile as ?conduit_profile= and the
        # update runs here, whole, telling that profile (core.CONDUIT_PROFILE_PARAM).
        profile = await core._conduit_route_profile(request, profile)
        if version is not None:
            version = plugin_channel.checked(version)
        return {"ok": True, "job": await asyncio.to_thread(
            start_self_update, profile, schedule, force=force, **({"version": version} if version else {}))}
    except core.TokenError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except Exception as exc:
        raise core._unexpected("update", exc, feature="Update")


@router.get("/self/gateway-work")
async def get_gateway_work(request: Request, response: Response) -> Dict[str, Any]:
    """What a gateway restart waits on now, named, for the update's "Letting running tasks
    finish" (the host's update and one Conduit runs itself alike)."""
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "Gateway work")
    try:
        return {"ok": True, **await asyncio.to_thread(gateway_work_report)}
    except Exception as exc:
        raise core._unexpected("running work", exc, feature="Update")


@router.post("/self/gateway-work/restart-now")
async def post_gateway_restart_now(request: Request, response: Response, force: bool = False) -> Dict[str, Any]:
    """Restart now: the update stops waiting for the gateway's work and restarts it. Conduit
    stops the chats it names itself; ``force`` restarts the gateway through its service manager
    for work it can't stop (force_gateway_restart)."""
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "Gateway restarts")
    job = _read_self_update(_self_update_path())
    if job is None:
        # An unreadable file: the load named for the process may still be waiting on its own.
        earlier = _registered_earlier_load()
    else:
        earlier = _earlier_load(job) if job.get("step") in SELF_UPDATE_RUNNING else None
    if earlier is not None and callable(earlier.get("restart_now")):
        # The update runs in an earlier load of these files, which waits on its own Restart now.
        if not force:
            await asyncio.to_thread(_note_restart_asked)  # that load may be of a version that doesn't
        try:
            return await earlier["restart_now"](request, response, force=force)
        except HTTPException:
            await asyncio.to_thread(_forget_restart_asked)
            raise
    if capabilities.is_managed() and not _managed_restart_allowed():
        raise HTTPException(
            status_code=409,
            detail="The host manages the Conduit plugin, so restarting the gateway is handled by the host",
            headers={"Cache-Control": "no-store"},
        )
    if not force:
        await asyncio.to_thread(_note_restart_asked)
        _restart_now.set()
        return {"ok": True, "forced": False}
    # Marked before the update stops waiting, so the restart it sends then, if the force cuts it
    # short, waits for the force before it reports a failure.
    _forcing.set()
    _restart_now.set()
    try:
        mint = _forced_restart_limiter.acquire("")
        try:
            await asyncio.to_thread(force_gateway_restart)
        except core.TokenError as refused:
            # Off systemd (or refused on a managed host) nothing ran: no slot spent. A systemctl that ran and
            # failed or hung keeps its slot, so a retry loop is capped too.
            if refused.status in (409, 501):
                _forced_restart_limiter.release("", mint)
            raise
    except core.TokenError as exc:
        await asyncio.to_thread(_forget_restart_asked)
        raise HTTPException(status_code=exc.status, detail=str(exc), headers={"Cache-Control": "no-store"})
    except Exception as exc:
        raise core._unexpected("forced restart", exc, feature="Update")
    finally:
        _forcing.clear()
    return {"ok": True, "forced": True}


@router.get("/self/update")
async def get_self_update(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    core._owner_only(request, "Update status")
    try:
        return {"ok": True, "job": await asyncio.to_thread(self_update_status), "boot_id": capabilities.BOOT_ID,
                "loaded_version": capabilities.LOADED_VERSION}
    except Exception as exc:
        raise core._unexpected("update status", exc, feature="Update")


with contextlib.suppress(Exception):
    # A job the previous dashboard process handed over at its restart.
    finish_self_update_after_restart()
