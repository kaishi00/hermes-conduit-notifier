import os
import asyncio
import importlib.util
import json
import pathlib
import sys
import threading
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

spec = importlib.util.spec_from_file_location("conduit_plugin_api_self_update", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


@pytest.fixture(autouse=True)
def _unix_backend(monkeypatch):
    monkeypatch.setattr(api.self_update.sys, "platform", "linux")
    monkeypatch.delenv("HERMES_PLUGIN_HOST_PROCESS", raising=False)
    monkeypatch.delenv("HERMES_DESKTOP_CHILD_PID", raising=False)
    monkeypatch.setattr(api.self_update, "_self_restart_scheduled", False)
    monkeypatch.setattr(api.self_update, "_self_update_thread", None)
    monkeypatch.setattr(api.self_update, "_self_update_job", None)
    monkeypatch.setattr(api.self_update, "_pull_returned", None)
    monkeypatch.setattr(api.self_update, "_self_update_limiter", api.core._MintLimiter(3, 600.0))
    monkeypatch.setitem(api.self_update._CLAIM, "pulled", None)
    monkeypatch.setitem(api.self_update._CLAIM, "thread", None)
    monkeypatch.delitem(sys.__dict__, api.self_update._JOB_OWNER, raising=False)


def _restarted(*_):
    return 0


def _run(tmp_path, *, pull=None, gateway=0, version="9.9.9", markers=None, monkeypatch=None, gateway_work=lambda: 0):
    """Runs one job in this thread; returns (job file, scheduled restarts, notifications)."""
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    scheduled, notified = [], []
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: version)
    job = {"id": "j1", "step": "downloading", "from_version": api.capabilities.LOADED_VERSION, "boot_id": api.capabilities.BOOT_ID,
           "profile": "coder"}
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        (tmp_path / "desktop" / "interrupted_turns.json").write_text("{}")

    if markers is not None:
        (tmp_path / "desktop").mkdir(parents=True, exist_ok=True)
        (tmp_path / "desktop" / "interrupted_turns.json").write_text(json.dumps(markers))

    def restart_gateway(draining):
        if callable(gateway):
            return gateway(draining)
        if isinstance(gateway, Exception):
            raise gateway
        return gateway

    api.self_update._run_self_update(job, path, pull or (lambda: {"ok": True}), restart_gateway,
                         lambda delay, fn: scheduled.append((delay, fn)), lambda: [tmp_path],
                         notified.append, sleep=sleep, gateway_work=gateway_work)
    return json.loads(path.read_text()), scheduled, notified, sleeps


def test_an_update_restarts_the_gateway_then_the_dashboard(monkeypatch, tmp_path):
    job, scheduled, notified, _ = _run(tmp_path, monkeypatch=monkeypatch)
    assert job["step"] == "restarting_dashboard" and job["version"] == "9.9.9"
    assert [delay for delay, _ in scheduled] == [api.self_update.SELF_RESTART_DELAY_S]
    # The restarted dashboard notifies, not this one.
    assert notified == []


def test_running_chats_are_waited_for_on_the_host(monkeypatch, tmp_path):
    job, scheduled, _, sleeps = _run(tmp_path, monkeypatch=monkeypatch,
                                     markers={"s1": {"writer_pid": api.self_update.os.getpid()}})
    assert sleeps == [api.self_update.SELF_UPDATE_CHATS_RECHECK_S]
    assert job["step"] == "restarting_dashboard" and len(scheduled) == 1


def test_a_turn_that_never_ends_doesnt_hold_the_update_forever(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update, "SELF_UPDATE_CHATS_LIMIT_S", 3 * api.self_update.SELF_UPDATE_CHATS_RECHECK_S)
    monkeypatch.setattr(api.self_update, "_running_turns", lambda *a: 1)
    job, scheduled, notified, sleeps = _run(tmp_path, monkeypatch=monkeypatch, markers={"s1": {}})
    assert job["step"] == "failed" and job["code"] == "restart_needed" and scheduled == []
    assert len(sleeps) == 3 and [n["step"] for n in notified] == ["failed"]


def test_an_unreadable_timestamp_reads_as_stale(tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_dashboard", "boot_id": "old", "updated_at": "x"}))
    assert api.self_update.self_update_status(path)["step"] == "failed"


def test_nothing_new_on_disk_finishes_without_a_restart(monkeypatch, tmp_path):
    job, scheduled, notified, _ = _run(tmp_path, monkeypatch=monkeypatch, version=api.capabilities.LOADED_VERSION)
    assert job["step"] == "done" and scheduled == []
    assert [n["step"] for n in notified] == ["done"]


def test_a_refused_pull_fails_with_hermes_words(monkeypatch, tmp_path):
    job, scheduled, notified, _ = _run(tmp_path, monkeypatch=monkeypatch, pull=lambda: {
        "ok": False, "consent_required": True, "error": "Plugin 'conduit_push' wants new capabilities"})
    assert job["step"] == "failed" and job["code"] == "consent_required" and job["failed_step"] == "downloading"
    assert "new capabilities" in job["detail"] and scheduled == []
    assert [n["step"] for n in notified] == ["failed"]


def test_a_gateway_that_doesnt_come_back_fails(monkeypatch, tmp_path):
    job, scheduled, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=api.self_update.subprocess.TimeoutExpired("hermes", 1))
    assert job["step"] == "failed" and "gateway" in job["detail"] and scheduled == []
    assert job["failed_step"] == "restarting_gateway"
    job, _, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=1)
    assert job["step"] == "failed"


def test_the_gateways_running_work_is_waited_for_before_its_restart(monkeypatch, tmp_path):
    # Issue 546: a restart sent during a turn makes the gateway refuse new work until it ends.
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    work, seen = [2, 1, 0], []

    def gateway_work():
        return work.pop(0)

    def restart_gateway(draining):
        seen.append(("restart", json.loads(path.read_text())))
        return 0

    def sleep(seconds):
        job = json.loads(path.read_text())
        seen.append((job.get("gateway_stage"), job.get("running_chats")))

    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
    api.self_update._run_self_update(job, path, lambda: {"ok": True}, restart_gateway, lambda *a: None,
                                     lambda: [tmp_path], lambda job: None, sleep=sleep, point_profiles=lambda: None,
                                     gateway_work=gateway_work)
    assert seen[:2] == [("waiting", 2), ("waiting", 1)]
    # Restarting, no longer waiting.
    assert seen[2][0] == "restart" and seen[2][1]["step"] == "restarting_gateway" and "gateway_stage" not in seen[2][1]
    final = json.loads(path.read_text())
    assert final["step"] == "restarting_dashboard" and "gateway_stage" not in final and final["running_chats"] == 0


def test_work_that_never_ends_doesnt_hold_the_gateway_restart_forever(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update, "SELF_UPDATE_GATEWAY_WAIT_S", 3 * api.self_update.SELF_UPDATE_CHATS_RECHECK_S)
    job, scheduled, _, sleeps = _run(tmp_path, monkeypatch=monkeypatch, gateway_work=lambda: 1, markers={})
    assert len(sleeps) == 3 and job["step"] == "restarting_dashboard" and len(scheduled) == 1


def test_a_job_that_fails_while_waiting_drops_the_gateway_stage(monkeypatch, tmp_path):
    work = [1]

    def gateway_work():
        if not work:
            raise RuntimeError("socket")
        return work.pop()

    job, _, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway_work=gateway_work, markers={})
    assert job["step"] == "failed" and job["failed_step"] == "restarting_gateway"
    assert "gateway_stage" not in job and "running_chats" not in job


def test_a_draining_gateway_shows_as_draining_and_isnt_a_failure(monkeypatch, tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    stages = []

    def gateway(draining):
        draining()
        stages.append(json.loads(path.read_text()).get("gateway_stage"))
        return 0

    job, scheduled, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=gateway)
    assert stages == ["draining"] and job["step"] == "restarting_dashboard" and "gateway_stage" not in job


class _SlowRestart:
    def __init__(self, timeouts):
        self.timeouts, self.killed, self.waits = timeouts, False, []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.killed:
            return -9
        if self.timeouts:
            self.timeouts -= 1
            raise api.self_update.subprocess.TimeoutExpired("hermes", timeout)
        return 0

    def kill(self):
        self.killed = True


def test_a_restart_past_the_limit_is_waited_on_while_the_gateway_drains(monkeypatch):
    proc, drained = _SlowRestart(2), []
    _fake_hermes(monkeypatch, lambda profile=None, *, interrupt=False: (proc, False))
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: True)
    _, restart_gateway = api.self_update._hermes_update_steps()
    assert restart_gateway(lambda: drained.append(1)) == 0
    assert drained == [1, 1] and not proc.killed


def test_a_restart_past_the_limit_that_isnt_draining_fails_and_is_reaped(monkeypatch):
    proc = _SlowRestart(1)
    _fake_hermes(monkeypatch, lambda profile=None, *, interrupt=False: (proc, False))
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: False)
    _, restart_gateway = api.self_update._hermes_update_steps()
    with pytest.raises(api.self_update.subprocess.TimeoutExpired):
        restart_gateway()
    # Killed, then waited on so it doesn't stay a zombie of the dashboard.
    assert proc.killed and len(proc.waits) == 2


def test_a_restart_that_became_the_new_gateway_is_left_running(monkeypatch):
    # Notifier issue 1062: with no service manager (the Hermes desktop app's gateway), a Hermes
    # without --detach runs the replacement in the restart command itself, which never exits.
    proc = _SlowRestart(1)
    _fake_hermes(monkeypatch, lambda profile=None, *, interrupt=False: (proc, False))
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: False)
    running = iter([{(100, 1.0)}, {(200, 2.0)}])
    monkeypatch.setattr(api.self_update, "_gateways_running", lambda: next(running))
    _, restart_gateway = api.self_update._hermes_update_steps()
    assert restart_gateway() == 0 and not proc.killed


def test_a_restart_past_the_limit_with_the_old_gateway_still_up_fails(monkeypatch):
    proc = _SlowRestart(1)
    _fake_hermes(monkeypatch, lambda profile=None, *, interrupt=False: (proc, False))
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: False)
    monkeypatch.setattr(api.self_update, "_gateways_running", lambda: {(100, 1.0)})
    _, restart_gateway = api.self_update._hermes_update_steps()
    with pytest.raises(api.self_update.subprocess.TimeoutExpired):
        restart_gateway()
    assert proc.killed


def test_the_gateways_running_are_read_from_their_state_files(monkeypatch, tmp_path):
    status = types.ModuleType("gateway.status")
    record = {"gateway_state": "running", "pid": 41, "start_time": 7}
    status.read_runtime_status = lambda path: record if path == tmp_path / "gateway_state.json" else None
    status.runtime_status_is_stale = lambda record: False
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.status", status)
    monkeypatch.setattr(api.self_update, "_gateway_homes", lambda: [tmp_path])
    assert api.self_update._gateways_running() == {(41, 7)}
    record["gateway_state"] = "draining"
    assert api.self_update._gateways_running() == set()
    record["gateway_state"] = "running"
    status.runtime_status_is_stale = lambda record: True
    assert api.self_update._gateways_running() == set()
    monkeypatch.setitem(sys.modules, "gateway.status", None)
    assert api.self_update._gateways_running() == set()


_MISSING = object()


def _fake_gateway_state(monkeypatch, tmp_path, state="running", pid=None, start_time=7, own_start=_MISSING):
    """A gateway_state.json for this process (pid and start time), and its Hermes helpers."""
    if own_start is _MISSING:
        own_start = start_time
    record = {"gateway_state": state, "pid": os.getpid() if pid is None else pid, "start_time": start_time}
    status = types.ModuleType("gateway.status")
    status.read_runtime_status = lambda path: record if path == tmp_path / "gateway_state.json" else None
    status.runtime_status_is_stale = lambda record: False
    status.get_process_start_time = lambda target: own_start if target == os.getpid() else None
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.status", status)
    monkeypatch.setattr(api.self_update, "_gateway_homes", lambda: [tmp_path])
    monkeypatch.setattr(api.self_update, "_own_start_time", lambda: None)
    return record


def _run_hosted_update(monkeypatch, tmp_path, *, before_state="running", after_state=None, limit=None):
    """Runs an update whose restart target is this process's gateway, returning (job, scheduled, execs)."""
    record = _fake_gateway_state(monkeypatch, tmp_path, before_state)
    if limit is not None:
        monkeypatch.setattr(api.self_update, "SELF_UPDATE_GATEWAY_LIMIT_S", limit)
    execs = []

    def restart(draining):
        if after_state is not None:
            record["gateway_state"] = after_state
        return 0

    monkeypatch.setattr(api.self_update, "_reexec", lambda: execs.append(True))
    monkeypatch.setattr(api.self_update, "_gateways_running", lambda: {(os.getpid(), 7)})
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    scheduled, notified = [], []
    job = {"id": "j1", "step": "downloading", "from_version": api.capabilities.LOADED_VERSION,
           "boot_id": api.capabilities.BOOT_ID, "profile": "coder"}
    api.self_update._run_self_update(job, path, lambda: {"ok": True}, restart,
                                     lambda delay, fn: scheduled.append((delay, fn)), lambda: [tmp_path],
                                     notified.append, sleep=lambda s: None, gateway_work=lambda: 0,
                                     point_profiles=lambda: None)
    return json.loads(path.read_text()), scheduled, execs


def test_the_dashboard_hosted_in_the_restarted_gateway_does_not_re_exec(monkeypatch, tmp_path):
    job, scheduled, execs = _run_hosted_update(monkeypatch, tmp_path)
    assert job["step"] == "restarting_dashboard" and len(scheduled) == 1
    scheduled.pop(0)[1]()
    assert execs == [] and len(scheduled) == 1
    assert scheduled[0][0] == api.self_update.SELF_RESTART_RECHECK_S
    assert api.self_update._self_restart_scheduled is True


def test_a_dashboard_in_its_own_process_still_re_execs_while_the_gateway_drains(monkeypatch, tmp_path):
    source = {"record": _fake_gateway_state(monkeypatch, tmp_path, "running", pid=os.getpid() + 1)}

    def restart(draining):
        source["record"]["gateway_state"] = "draining"
        return 0

    monkeypatch.setattr(api.self_update, "SELF_UPDATE_GATEWAY_LIMIT_S", 0.0)
    monkeypatch.setattr(api.self_update, "_gateways_running", lambda: {(os.getpid() + 1, 7)})
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    execs = []
    monkeypatch.setattr(api.self_update, "_reexec", lambda: execs.append(True))
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    scheduled = []
    job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
    api.self_update._run_self_update(job, path, lambda: {"ok": True}, restart,
                                     lambda delay, fn: scheduled.append((delay, fn)), lambda: [tmp_path],
                                     lambda job: None, sleep=lambda s: None, gateway_work=lambda: 0,
                                     point_profiles=lambda: None)
    scheduled.pop(0)[1]()
    assert execs == [True]


def test_a_hosted_gateway_that_never_stops_is_re_exec_ed_after_the_wait(monkeypatch, tmp_path):
    job, scheduled, execs = _run_hosted_update(monkeypatch, tmp_path, after_state="running", limit=0.0)
    assert job["step"] == "restarting_dashboard"
    scheduled.pop(0)[1]()
    assert execs == [True]


def test_a_hosted_gateway_is_never_re_exec_ed_while_it_drains(monkeypatch, tmp_path):
    job, scheduled, execs = _run_hosted_update(monkeypatch, tmp_path, after_state="draining", limit=0.0)
    assert job["step"] == "restarting_dashboard"
    scheduled.pop(0)[1]()
    assert execs == [] and len(scheduled) == 1
    assert scheduled[0][0] == api.self_update.SELF_RESTART_RECHECK_S
    # Once the drain ends and it still hasn't been replaced, the fallback re-execs.
    record = sys.modules["gateway.status"].read_runtime_status(tmp_path / "gateway_state.json")
    record["gateway_state"] = "running"
    scheduled.pop(0)[1]()
    assert execs == [True]


def _two_gateways(monkeypatch, tmp_path, other_state, own_state):
    """Another home's gateway listed before the one hosting this dashboard."""
    own = _fake_gateway_state(monkeypatch, tmp_path, own_state)
    other = {"gateway_state": other_state, "pid": os.getpid() + 1, "start_time": 3}
    records = {tmp_path / "other" / "gateway_state.json": other, tmp_path / "gateway_state.json": own}
    monkeypatch.setattr(sys.modules["gateway.status"], "read_runtime_status", records.get)
    monkeypatch.setattr(api.self_update, "_gateway_homes", lambda: [tmp_path / "other", tmp_path])


@pytest.mark.parametrize("other_state, own_state, re_execs", [
    ("running", "draining", False),  # its own drain holds it, whatever the other gateway does
    ("draining", "running", True),  # another gateway's drain doesn't
])
def test_only_its_own_gateways_drain_holds_a_hosted_dashboard(monkeypatch, tmp_path, other_state, own_state, re_execs):
    _, scheduled, execs = _run_hosted_update(monkeypatch, tmp_path, limit=0.0)
    _two_gateways(monkeypatch, tmp_path, other_state, own_state)
    scheduled.pop(0)[1]()
    assert (execs == [True]) is re_execs and len(scheduled) == (0 if re_execs else 1)


def test_a_drain_longer_than_the_wait_still_leaves_time_to_exit(monkeypatch, tmp_path):
    clock = types.SimpleNamespace(now=1000.0)
    monkeypatch.setattr(api.self_update, "time", types.SimpleNamespace(
        monotonic=lambda: clock.now, time=time.time, sleep=time.sleep))
    _, scheduled, execs = _run_hosted_update(monkeypatch, tmp_path, after_state="draining")
    limit = api.self_update.SELF_UPDATE_GATEWAY_LIMIT_S
    clock.now += limit * 3
    scheduled.pop(0)[1]()
    # Its shutdown is done, and the process is about to exit.
    sys.modules["gateway.status"].read_runtime_status(tmp_path / "gateway_state.json")["gateway_state"] = "stopped"
    clock.now += 2
    scheduled.pop(0)[1]()
    assert execs == [] and len(scheduled) == 1
    # It never exited: the fallback.
    clock.now += limit
    scheduled.pop(0)[1]()
    assert execs == [True]


def test_a_hosted_restart_whose_detection_fails_re_execs_as_before(monkeypatch, tmp_path):
    for start_time, own_start in ((7, 8), (None, 7), (7, None)):
        root = tmp_path / f"case-{start_time}-{own_start}"
        root.mkdir()
        _fake_gateway_state(monkeypatch, root, "running", start_time=start_time, own_start=own_start)
        monkeypatch.setattr(api.self_update, "_gateways_running", lambda: {(os.getpid(), start_time)})
        monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
        execs = []
        monkeypatch.setattr(api.self_update, "_reexec", lambda: execs.append(True))
        path = root / api.self_update.SELF_UPDATE_FILE
        scheduled = []
        job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
        api.self_update._run_self_update(job, path, lambda: {"ok": True}, lambda draining: 0,
                                         lambda delay, fn: scheduled.append((delay, fn)), lambda: [root],
                                         lambda job: None, sleep=lambda s: None, gateway_work=lambda: 0,
                                         point_profiles=lambda: None)
        scheduled.pop(0)[1]()
        assert execs == [True], (start_time, own_start)
        monkeypatch.setattr(api.self_update, "_self_restart_scheduled", False)


def test_a_gateways_running_check_that_fails_keeps_todays_re_exec(monkeypatch, tmp_path):
    _fake_gateway_state(monkeypatch, tmp_path, "running")

    def fail():
        raise RuntimeError("unreadable")

    monkeypatch.setattr(api.self_update, "_gateways_running", fail)
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    execs = []
    monkeypatch.setattr(api.self_update, "_reexec", lambda: execs.append(True))
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    scheduled = []
    job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
    api.self_update._run_self_update(job, path, lambda: {"ok": True}, lambda draining: 0,
                                     lambda delay, fn: scheduled.append((delay, fn)), lambda: [tmp_path],
                                     lambda job: None, sleep=lambda s: None, gateway_work=lambda: 0,
                                     point_profiles=lambda: None)
    scheduled.pop(0)[1]()
    assert execs == [True]


def test_a_hosted_gateway_update_stays_pending_while_it_drains_and_the_new_boot_finishes_it(monkeypatch, tmp_path):
    job, scheduled, execs = _run_hosted_update(monkeypatch, tmp_path, after_state="draining", limit=0.0)
    scheduled.pop(0)[1]()
    assert execs == []
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    # The old process still draining reads the job as under way, not failed.
    assert api.self_update.self_update_status(path, notify=lambda job: None)["step"] == "restarting_dashboard"
    # The new boot (new boot_id, new pid) loads the updated plugin and finishes the job.
    job.update(boot_id="old-boot", pid=2**31, version=api.capabilities.LOADED_VERSION)
    path.write_text(json.dumps(job))
    notified = []
    done = api.self_update.finish_self_update_after_restart(path, notified.append, delay=0)
    assert done["step"] == "done" and done["loaded_version"] == api.capabilities.LOADED_VERSION


def _fake_detach(monkeypatch, alive=None):
    """A Hermes whose `gateway restart` takes --detach, and its action spawner."""
    spawned = []
    start = types.ModuleType("hermes_cli.gateway_runtime_start")
    start.start_detached_replacement = lambda home, force=False: 0
    gateway = types.ModuleType("hermes_cli.web_server_gateway")
    gateway._ACTION_PROCS = {"gateway-restart": alive} if alive is not None else {}
    gateway._gateway_subcommand = lambda profile, verb: ["-p", "default", "gateway", verb]

    def spawn_action(subcommand, name):
        spawned.append((subcommand, name))
        return types.SimpleNamespace(wait=lambda timeout: 0)

    gateway._spawn_hermes_action = spawn_action
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway_runtime_start", start)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_gateway", gateway)
    return spawned


def test_the_gateway_restart_is_detached_on_a_hermes_that_can(monkeypatch):
    plain = []

    def spawn(profile=None, *, interrupt=False):
        plain.append((profile, interrupt))
        return types.SimpleNamespace(wait=lambda timeout: 0), False

    _fake_hermes(monkeypatch, spawn)
    spawned = _fake_detach(monkeypatch)
    _, restart_gateway = api.self_update._hermes_update_steps()
    assert restart_gateway() == 0 and plain == []
    assert spawned == [(["-p", "default", "gateway", "restart", "--interrupt", "--detach"], "gateway-restart")]


def test_a_restart_already_on_its_way_is_hermes_to_reuse(monkeypatch):
    plain = []

    def spawn(profile=None, *, interrupt=False):
        plain.append((profile, interrupt))
        return types.SimpleNamespace(wait=lambda timeout: 0), True

    _fake_hermes(monkeypatch, spawn)
    spawned = _fake_detach(monkeypatch, alive=types.SimpleNamespace(poll=lambda: None))
    _, restart_gateway = api.self_update._hermes_update_steps()
    assert restart_gateway() == 0 and plain == [(None, True)] and spawned == []


def test_a_hermes_before_interrupt_restarts_without_detach(monkeypatch):
    plain = []

    def spawn(profile=None):
        plain.append(profile)
        return types.SimpleNamespace(wait=lambda timeout: 0), False

    _fake_hermes(monkeypatch, spawn)
    spawned = _fake_detach(monkeypatch)
    _, restart_gateway = api.self_update._hermes_update_steps()
    assert restart_gateway() == 0 and plain == [None] and spawned == []


def test_a_drain_past_its_own_limit_fails(monkeypatch):
    monkeypatch.setattr(api.self_update, "SELF_UPDATE_DRAIN_LIMIT_S", 2 * api.self_update.SELF_UPDATE_GATEWAY_LIMIT_S)
    proc = _SlowRestart(5)
    _fake_hermes(monkeypatch, lambda profile=None, *, interrupt=False: (proc, False))
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: True)
    _, restart_gateway = api.self_update._hermes_update_steps()
    with pytest.raises(api.self_update.subprocess.TimeoutExpired):
        restart_gateway()
    assert proc.killed


def _fake_guards(monkeypatch, tmp_path, answer):
    guards = types.ModuleType("hermes_cli.gateway_lifecycle_guards")
    guards._candidate_homes = lambda: [tmp_path]
    guards.live_work = lambda home: answer
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway_lifecycle_guards", guards)


def test_the_gateways_work_leaves_out_what_its_restart_doesnt_wait_for(monkeypatch, tmp_path):
    _fake_guards(monkeypatch, tmp_path, {"active_agents": 3, "active_work": [
        {"kind": "chat"}, {"kind": "cron", "wedged": True}, {"kind": "cron", "restart_safe": True}]})
    assert api.self_update._gateway_work() == 1


def test_an_older_gateway_counts_its_agents(monkeypatch, tmp_path):
    _fake_guards(monkeypatch, tmp_path, {"active_agents": 2, "active_work": []})
    assert api.self_update._gateway_work() == 2


def test_no_gateway_or_no_guard_holds_nothing(monkeypatch, tmp_path):
    _fake_guards(monkeypatch, tmp_path, None)
    assert api.self_update._gateway_work() == 0
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway_lifecycle_guards", None)
    assert api.self_update._gateway_work() == 0


def test_a_draining_gateway_reads_from_its_state_file(monkeypatch, tmp_path):
    status = types.ModuleType("gateway.status")
    records = {"gateway_state": "draining"}
    status.read_runtime_status = lambda path: records if path == tmp_path / "gateway_state.json" else None
    status.runtime_status_is_stale = lambda record: False
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.status", status)
    monkeypatch.setattr(api.self_update, "_gateway_homes", lambda: [tmp_path])
    assert api.self_update._gateway_draining()
    records["gateway_state"] = "running"
    assert not api.self_update._gateway_draining()
    status.runtime_status_is_stale = lambda record: True
    records["gateway_state"] = "draining"
    assert not api.self_update._gateway_draining()


def test_a_gateway_check_that_cant_find_hermes_reads_as_no_gateway(monkeypatch):
    # Review on #554: a raise here escaped restart_gateway before the kill and reap.
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway_lifecycle_guards", None)

    def no_root():
        raise RuntimeError("no Hermes home")

    monkeypatch.setattr(api.self_update, "_hermes_homes", no_root)
    assert api.self_update._gateway_homes() == []
    assert api.self_update._gateway_draining() is False and api.self_update._gateway_work() == 0
    proc = _SlowRestart(1)
    _fake_hermes(monkeypatch, lambda profile=None, *, interrupt=False: (proc, False))
    _, restart_gateway = api.self_update._hermes_update_steps()
    with pytest.raises(api.self_update.subprocess.TimeoutExpired):
        restart_gateway()
    assert proc.killed and len(proc.waits) == 2


def test_a_crash_fails_the_job(monkeypatch, tmp_path):
    def boom():
        raise RuntimeError("disk")

    job, _, notified, _ = _run(tmp_path, monkeypatch=monkeypatch, pull=boom)
    assert job["step"] == "failed" and "RuntimeError" in job["detail"] and len(notified) == 1


def test_the_restarted_dashboard_finishes_and_notifies(monkeypatch, tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_dashboard", "boot_id": "old",
                                "version": api.capabilities.LOADED_VERSION, "profile": "coder"}))
    notified = []
    job = api.self_update.finish_self_update_after_restart(path, notified.append, delay=0)
    assert job["step"] == "done" and job["loaded_version"] == api.capabilities.LOADED_VERSION
    api.self_update.time.sleep(0.2)
    assert [n["step"] for n in notified] == ["done"]
    assert json.loads(path.read_text())["step"] == "done"
    # Once only.
    assert api.self_update.finish_self_update_after_restart(path, notified.append, delay=0) is None


def test_a_restart_mid_download_reads_as_failed(monkeypatch, tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "downloading", "boot_id": "old"}))
    job = api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)
    assert job["step"] == "failed"


def test_another_restart_after_the_pull_still_finishes_the_job(tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_gateway", "boot_id": "old",
                                "version": api.capabilities.LOADED_VERSION}))
    job = api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)
    assert job["step"] == "done"


def test_a_dashboard_restarted_before_the_gateway_restarts_it(monkeypatch, tmp_path):
    # Review on #554: during the wait for the gateway's work, a dashboard restart loads the new
    # plugin while the gateway still runs the old one. The new dashboard restarts the gateway.
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_gateway", "boot_id": "old", "gateway_pending": True,
                                "gateway_stage": "waiting", "running_chats": 1, "version": api.capabilities.LOADED_VERSION}))
    restarts, notified = [], []
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)
    monkeypatch.setattr(api.self_update, "_hermes_update_steps",
                        lambda: (lambda: {"ok": True}, lambda draining: restarts.append(1) or 0))
    monkeypatch.setattr(api.self_update, "_gateway_work", lambda: 0)
    monkeypatch.setattr(api.self_update, "_point_profiles", lambda: [])
    api.self_update.finish_self_update_after_restart(path, notified.append, delay=0)
    api.self_update._self_update_thread.join(5)
    job = json.loads(path.read_text())
    assert restarts == [1] and job["step"] == "done" and job["boot_id"] == api.capabilities.BOOT_ID
    assert "gateway_pending" not in job and "gateway_stage" not in job
    assert [n["step"] for n in notified] == ["done"]


def test_a_plugin_host_leaves_a_pending_gateway_restart_to_the_dashboard(monkeypatch, tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    pending = {"id": "j1", "step": "restarting_gateway", "boot_id": "old", "gateway_pending": True,
               "version": api.capabilities.LOADED_VERSION}
    path.write_text(json.dumps(pending))
    monkeypatch.setenv("HERMES_PLUGIN_HOST_PROCESS", "1")
    monkeypatch.setattr(api.self_update, "_hermes_update_steps", lambda: pytest.fail("a plugin host restarted Hermes"))
    assert api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0) is None
    assert json.loads(path.read_text()) == pending


def test_a_managed_host_resumes_a_pending_gateway_restart_without_pulling(monkeypatch, tmp_path):
    # Review on #632: a job left waiting on the gateway when the host turned on
    # CONDUIT_PUSH_MANAGED restarts the gateway, but pulls nothing.
    monkeypatch.setenv("CONDUIT_PUSH_MANAGED", "The Farm")
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_gateway", "boot_id": "old", "gateway_pending": True,
                                "version": api.capabilities.LOADED_VERSION}))
    restarts = []
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)
    monkeypatch.setattr(api.self_update, "_hermes_update_steps",
                        lambda: (lambda: pytest.fail("a managed host pulled"), lambda draining: restarts.append(1) or 0))
    monkeypatch.setattr(api.self_update, "_gateway_work", lambda: 0)
    monkeypatch.setattr(api.self_update, "_point_profiles", lambda: [])
    api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)
    api.self_update._self_update_thread.join(5)
    job = json.loads(path.read_text())
    assert restarts == [1] and job["step"] == "done"


def test_a_resumed_job_whose_pull_fails_reads_as_a_pull_failure(monkeypatch, tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_gateway", "boot_id": "old", "gateway_pending": True,
                                "version": api.capabilities.LOADED_VERSION}))
    monkeypatch.setattr(api.self_update, "_hermes_update_steps",
                        lambda: (lambda: {"ok": False, "error": "offline"}, lambda draining: 0))
    api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)
    api.self_update._self_update_thread.join(5)
    job = json.loads(path.read_text())
    assert job["step"] == "failed" and job["failed_step"] == "downloading"
    # The resumed pull is timed from the resume, not the job's first start.
    assert abs(job["pull_started_at"] - time.time()) < 60


def test_a_dashboard_restarted_before_the_gateway_says_so_where_it_cant_restart_it(monkeypatch, tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_gateway", "boot_id": "old", "gateway_pending": True,
                                "version": api.capabilities.LOADED_VERSION}))

    for error in (api.core.TokenError(501, "no"), ImportError("broken inside Hermes")):
        path.write_text(json.dumps({"id": "j1", "step": "restarting_gateway", "boot_id": "old", "gateway_pending": True,
                                    "version": api.capabilities.LOADED_VERSION}))

        def unsupported():
            raise error

        monkeypatch.setattr(api.self_update, "_hermes_update_steps", unsupported)
        job = api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)
        assert job["step"] == "failed" and "hermes gateway restart" in job["detail"]


def test_a_resume_that_cant_write_its_start_ends_the_job_at_once(monkeypatch, tmp_path):
    # Review on #554: the resume's first write failing used to vanish at import, leaving the job
    # "waiting" for the stale hour. It ends at once with the manual-restart instruction.
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_gateway", "boot_id": "old", "gateway_pending": True,
                                "gateway_stage": "waiting", "version": api.capabilities.LOADED_VERSION}))
    monkeypatch.setattr(api.self_update, "_hermes_update_steps",
                        lambda: (lambda: pytest.fail("the job ran"), lambda draining: 0))
    write, writes = api.self_update._write_self_update, []

    def first_write_fails(target, job):
        writes.append(job["step"])
        if len(writes) == 1:
            raise OSError("read-only")
        write(target, job)

    monkeypatch.setattr(api.self_update, "_write_self_update", first_write_fails)
    notified = []
    job = api.self_update.finish_self_update_after_restart(path, notified.append, delay=0)
    on_disk = json.loads(path.read_text())
    assert job["step"] == on_disk["step"] == "failed" and "hermes gateway restart" in on_disk["detail"]
    assert "gateway_stage" not in on_disk


def test_a_failed_write_before_the_restart_isnt_read_as_taken_down(monkeypatch, tmp_path):
    # Review on #554: the write that drops gateway_pending failing left a failed job the next
    # dashboard read as taken down by a restart that was never sent, and called done.
    write, failed, pending = api.self_update._write_self_update, [], []

    def drop_fails_once(target, job):
        pending.extend([1] if job.get("gateway_pending") else [])
        # The write after gateway_pending was set, not the step's first one (issue 1103).
        if job["step"] == "restarting_gateway" and "gateway_pending" not in job and pending and not failed:
            failed.append(1)
            raise OSError("disk full")
        write(target, job)

    monkeypatch.setattr(api.self_update, "_write_self_update", drop_fails_once)
    job, _, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=lambda draining: pytest.fail("restart sent"))
    assert failed and job["step"] == "failed" and job["gateway_pending"]
    assert not api.self_update._taken_down_by_gateway_restart(job)


def test_a_failure_before_the_gateway_restart_isnt_read_as_taken_down(tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "failed", "failed_step": "restarting_gateway", "boot_id": "old",
                                "gateway_pending": True, "version": api.capabilities.LOADED_VERSION,
                                "finished_at": api.self_update.time.time() - 5}))
    assert api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0) is None


def test_a_gateway_restart_that_took_the_dashboard_down_finishes_the_job(tmp_path):
    # A service manager restarted the dashboard with the gateway: the restart
    # command died with it and the job read as failed (Eric, 2026-10-24).
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    failed = {"id": "j1", "step": "failed", "failed_step": "restarting_gateway", "boot_id": "old",
              "version": api.capabilities.LOADED_VERSION, "finished_at": api.self_update.time.time() - 5,
              "detail": "The plugin is updated, but the gateway didn't restart. Run hermes gateway status on the host."}
    path.write_text(json.dumps(failed))
    notified = []
    job = api.self_update.finish_self_update_after_restart(path, notified.append, delay=0)
    assert job["step"] == "done" and job["loaded_version"] == api.capabilities.LOADED_VERSION
    assert "detail" not in job and "failed_step" not in job
    api.self_update.time.sleep(0.2)
    assert [n["step"] for n in notified] == ["done"]


def test_an_old_or_other_failure_stays_failed(tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    base = {"id": "j1", "step": "failed", "failed_step": "restarting_gateway", "boot_id": "old",
            "version": api.capabilities.LOADED_VERSION, "finished_at": api.self_update.time.time() - 5}
    for changed in ({"finished_at": api.self_update.time.time() - api.self_update.SELF_UPDATE_TAKEN_DOWN_S - 60},
                    {"failed_step": "downloading"},
                    {"code": "restart_needed"},
                    {"version": "0.0.1"},
                    {"boot_id": api.capabilities.BOOT_ID}):
        path.write_text(json.dumps({**base, **changed}))
        assert api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0) is None
        assert json.loads(path.read_text())["step"] == "failed"


def test_status_fails_a_job_nobody_runs_and_says_so(tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    notified = []
    path.write_text(json.dumps({"id": "j1", "step": "restarting_gateway", "boot_id": api.capabilities.BOOT_ID,
                                "updated_at": api.self_update.time.time()}))
    assert api.self_update.self_update_status(path, notify=notified.append)["step"] == "failed"
    path.write_text(json.dumps({"id": "j2", "step": "restarting_dashboard", "boot_id": "old", "updated_at": 0}))
    assert api.self_update.self_update_status(path, notify=notified.append)["step"] == "failed"
    path.write_text(json.dumps({"id": "j3", "step": "restarting_dashboard", "boot_id": "old",
                                "updated_at": api.self_update.time.time()}))
    assert api.self_update.self_update_status(path, notify=notified.append)["step"] == "restarting_dashboard"
    api.self_update.time.sleep(0.2)
    assert [n["id"] for n in notified] == ["j1", "j2"]


def test_a_pull_that_never_comes_back_reads_as_failed(monkeypatch, tmp_path):
    import threading
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    hold = threading.Event()
    thread = threading.Thread(target=hold.wait, daemon=True)
    thread.start()
    monkeypatch.setattr(api.self_update, "_self_update_thread", thread)
    now = api.self_update.time.time()
    notified = []
    try:
        base = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID, "updated_at": now,
                "started_at": now - 7000}
        # Still within the pull's limit (a resumed job keeps its first started_at): left alone.
        path.write_text(json.dumps({**base, "pull_started_at": now - 60}))
        assert api.self_update.self_update_status(path, notify=notified.append)["step"] == "downloading"
        # A job from before the pull was timed: left alone too.
        path.write_text(json.dumps(base))
        assert api.self_update.self_update_status(path, notify=notified.append)["step"] == "downloading"
        # Past it, with the thread still waiting on Hermes: failed, and written so.
        path.write_text(json.dumps({**base, "pull_started_at": now - api.self_update.SELF_UPDATE_PULL_STALL_S - 1}))
        job = api.self_update.self_update_status(path, notify=notified.append)
        assert (job["step"], job["code"], job["failed_step"]) == ("failed", "pull_stalled", "downloading")
        assert "hermes plugins update conduit_push" in job["detail"] and "16 minutes" in job["detail"]
        assert json.loads(path.read_text())["step"] == "failed"
        api.self_update.time.sleep(0.2)
        assert [n["id"] for n in notified] == ["j1"]
    finally:
        hold.set()


def test_a_pending_restart_isnt_stale(monkeypatch, tmp_path):
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({"id": "j1", "step": "restarting_dashboard", "boot_id": api.capabilities.BOOT_ID, "updated_at": 0}))
    monkeypatch.setattr(api.self_update, "_self_restart_scheduled", True)
    assert api.self_update.self_update_status(path, notify=lambda job: None)["step"] == "restarting_dashboard"


def test_another_process_loading_the_file_leaves_a_live_job_alone(tmp_path):
    import subprocess as sp
    other = sp.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        path = tmp_path / api.self_update.SELF_UPDATE_FILE
        path.write_text(json.dumps({"id": "j1", "step": "downloading", "boot_id": "old", "pid": other.pid}))
        assert api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0) is None
        assert json.loads(path.read_text())["step"] == "downloading"
    finally:
        other.kill()
        other.wait()
    # Once that process is gone, the job is over.
    assert api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)["step"] == "failed"


def test_a_plugin_host_runs_a_pull_only_update_and_ends_restart_needed(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_PLUGIN_HOST_PROCESS", "1")
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    pointed, pulled, notified = [], [], []
    monkeypatch.setattr(api.self_update, "_point_profiles", lambda: pointed.append(1))
    path = tmp_path / "job.json"

    def pull():
        pulled.append(1)
        return {"ok": True}

    started = api.self_update.start_self_update(
        "gamer", lambda *a: pytest.fail("a plugin host scheduled a dashboard restart"), path=path,
        steps=(pull, lambda draining=None: pytest.fail("a plugin host restarted the gateway")),
        homes=lambda: [tmp_path], notify=notified.append)
    api.self_update._self_update_thread.join(5)
    final = json.loads(path.read_text())
    assert started["step"] == "downloading" and pulled == [1] and pointed == [1]
    assert final["step"] == "failed" and final["code"] == "restart_needed"
    assert final["failed_step"] == "restarting_dashboard" and final["version"] == "9.9.9"
    assert "restart Hermes to finish the update" in final["detail"]
    assert final["restarts_skipped"] is True
    assert len(notified) == 1 and notified[0]["code"] == "restart_needed"


def test_hermes_desktop_runs_a_pull_only_update_and_ends_restart_needed(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "hermes_cli.anon_auth", None)
    monkeypatch.setenv("HERMES_DESKTOP_CHILD_PID", "123")
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    monkeypatch.setattr(api.self_update, "_point_profiles", lambda: [])
    path = tmp_path / "job.json"
    api.self_update.start_self_update(
        None, lambda *a: pytest.fail("Desktop scheduled a dashboard restart"), path=path,
        steps=(lambda: {"ok": True}, lambda draining=None: pytest.fail("Desktop restarted the gateway")),
        homes=lambda: [tmp_path], notify=lambda job: None)
    api.self_update._self_update_thread.join(5)
    final = json.loads(path.read_text())
    assert final["step"] == "failed" and final["code"] == "restart_needed"
    assert "restart Hermes Desktop to finish the update" in final["detail"]


def test_a_dashboard_without_orig_argv_asks_for_both_restarts(monkeypatch, tmp_path):
    # Issue 1397: such a host skips the gateway's restart as well as its own re-exec, so the
    # restart it asks for names both.
    monkeypatch.delenv("HERMES_PLUGIN_HOST_PROCESS", raising=False)
    monkeypatch.delenv("HERMES_DESKTOP_CHILD_PID", raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.anon_auth", None)
    monkeypatch.setattr(api.self_update.sys, "orig_argv", [], raising=False)
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    monkeypatch.setattr(api.self_update, "_point_profiles", lambda: [])
    path = tmp_path / "job.json"
    api.self_update.start_self_update(
        None, lambda *a: pytest.fail("a dashboard without orig_argv scheduled its restart"), path=path,
        steps=(lambda: {"ok": True}, lambda draining=None: pytest.fail("it restarted the gateway")),
        homes=lambda: [tmp_path], notify=lambda job: None)
    api.self_update._self_update_thread.join(5)
    final = json.loads(path.read_text())
    assert final["step"] == "failed" and final["code"] == "restart_needed"
    assert final["detail"] == "Restart the Hermes gateway and dashboard on this host to finish the update"
    # /self/restart restarts only the dashboard, and says only that.
    assert api.self_update._self_restart_refusal()[1] == "Restart the Hermes dashboard on this host to finish the update"


def test_a_plugin_host_pull_with_nothing_new_finishes_done(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_PLUGIN_HOST_PROCESS", "1")
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)
    monkeypatch.setattr(api.self_update, "_point_profiles", lambda: [])
    path = tmp_path / "job.json"
    api.self_update.start_self_update(
        None, lambda *a: pytest.fail("no restart needed"), path=path,
        steps=(lambda: {"ok": True}, lambda draining=None: pytest.fail("no gateway restart")),
        homes=lambda: [tmp_path], notify=lambda job: None)
    api.self_update._self_update_thread.join(5)
    final = json.loads(path.read_text())
    assert final["step"] == "done" and final["loaded_version"] == api.capabilities.LOADED_VERSION
    assert "code" not in final and "restarts_skipped" not in final


def test_pull_only_steps_need_only_plugins_cmd(monkeypatch):
    plugins_cmd = types.ModuleType("hermes_cli.plugins_cmd")
    plugins_cmd.dashboard_update_user_plugin = lambda name: {"ok": True, "name": name}
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins_cmd", plugins_cmd)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", None)
    pull, _ = api.self_update._hermes_update_steps(pull_only=True)
    assert pull() == {"ok": True, "name": "conduit_push"}
    with pytest.raises(api.core.TokenError) as raised:
        api.self_update._hermes_update_steps()
    assert raised.value.status == 501


def test_a_hermes_without_the_steps_refuses(monkeypatch):
    # Also inside a real Hermes install, which has them (notifier #322).
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins_cmd", None)
    with pytest.raises(api.core.TokenError) as raised:
        api.self_update._hermes_update_steps()
    assert raised.value.status == 501


def test_a_hermes_with_the_modules_but_not_the_calls_refuses(monkeypatch):
    # "cannot import name ..." names the module it looked in, so it reads as missing too.
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins_cmd", types.ModuleType("hermes_cli.plugins_cmd"))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", types.ModuleType("hermes_cli.web_server"))
    with pytest.raises(api.core.TokenError) as raised:
        api.self_update._hermes_update_steps()
    assert raised.value.status == 501


def test_start_runs_one_job_at_a_time(monkeypatch, tmp_path):
    import threading
    release = threading.Event()

    def pull():
        release.wait(5)
        return {"ok": False, "error": "stop"}

    path = tmp_path / "job.json"
    first = api.self_update.start_self_update("coder", lambda *a: None, path=path, steps=(pull, _restarted),
                                  homes=lambda: [tmp_path], notify=lambda job: None)
    second = api.self_update.start_self_update("coder", lambda *a: None, path=path, steps=(pull, _restarted),
                                   homes=lambda: [tmp_path], notify=lambda job: None)
    assert first["id"] == second["id"] and first["step"] == "downloading" and first["profile"] == "coder"
    # Its pull is timed, so one that never comes back reads as stalled.
    assert first["pull_started_at"] == first["started_at"]
    release.set()
    api.self_update._self_update_thread.join(5)
    assert json.loads(path.read_text())["step"] == "failed"


def test_a_stalled_pull_lets_a_new_update_start(monkeypatch, tmp_path):
    """Issue 1080: a pull that never came back held the one update slot
    until the dashboard restarted; every later update answered with the old
    failed job. Once the job reads as stalled, a new one starts, and the old
    thread, should Hermes ever answer it, leaves the new job alone."""
    import threading
    release, pulling, pulls, notified = threading.Event(), threading.Event(), [], []

    def stuck():
        pulls.append("stuck")
        pulling.set()
        release.wait(5)
        return {"ok": True}

    def fresh():
        pulls.append("fresh")
        return {"ok": False, "error": "stop"}

    path = tmp_path / "job.json"
    first = api.self_update.start_self_update("coder", lambda *a: None, path=path, steps=(stuck, _restarted),
                                              homes=lambda: [tmp_path], notify=notified.append)
    stalled = api.self_update._self_update_thread
    assert pulling.wait(5), "a pull can only stall once it began"  # a busy machine can start its thread late
    # Not yet stalled: the same job.
    again = api.self_update.start_self_update("coder", lambda *a: None, path=path, steps=(fresh, _restarted),
                                              homes=lambda: [tmp_path], notify=notified.append)
    assert again["id"] == first["id"]
    job = json.loads(path.read_text())
    job["pull_started_at"] -= api.self_update.SELF_UPDATE_PULL_STALL_S + 1
    path.write_text(json.dumps(job))
    second = api.self_update.start_self_update("coder", lambda *a: None, path=path, steps=(fresh, _restarted),
                                               homes=lambda: [tmp_path], notify=notified.append)
    assert second["id"] != first["id"] and second["step"] == "downloading"
    api.self_update._self_update_thread.join(5)
    assert json.loads(path.read_text())["detail"] == "stop"
    release.set()
    stalled.join(5)
    assert pulls == ["stuck", "fresh"]
    final = json.loads(path.read_text())
    assert (final["id"], final["detail"]) == (second["id"], "stop"), "the stalled thread wrote nothing more"
    api.self_update.time.sleep(0.2)
    assert sorted((n["id"], n.get("code")) for n in notified) == sorted([(first["id"], "pull_stalled"),
                                                                         (second["id"], None)])


def test_a_stall_marked_on_a_pull_that_came_back_holds_the_slot(monkeypatch):
    # #1100 review: between a stalled pull coming back and the thread's next write, the job file
    # still reads pull_stalled. The slot is the thread's again from the moment its pull returns,
    # so no newer update starts beside it.
    job = {"id": "j1", "step": "downloading"}
    monkeypatch.setattr(api.self_update, "_self_update_job", job)
    stalled = {"id": "j1", "step": "failed", "code": "pull_stalled"}
    assert api.self_update._stalled_pull(stalled) is True
    assert api.self_update._pull_came_back(job) is True
    assert api.self_update._stalled_pull(stalled) is False
    # A pull that comes back after a newer update took over owns nothing.
    monkeypatch.setattr(api.self_update, "_self_update_job", {"id": "j2", "step": "downloading"})
    assert api.self_update._pull_came_back(job) is False


def test_the_notification_goes_to_the_profile_that_asked(monkeypatch):
    sent = []
    client = types.SimpleNamespace(__package__="conduit_push_dashboard_package",
                                   load_state=lambda: {"credential": "c"}, send_now=sent.append)
    monkeypatch.setattr(api.self_update, "_plugin_client", lambda: client)
    monkeypatch.setitem(sys.modules, "conduit_push_dashboard_package.events", _events())
    api.self_update._notify_self_update({"id": "j1", "step": "done", "loaded_version": "0.63.0", "profile": ""})
    assert sent and sent[0]["type"] == "background_task.finished"
    assert sent[0]["title"] == "Conduit plugin updated" and "0.63.0" in sent[0]["body"]
    assert sent[0]["profile"] == "default"


def test_the_plugin_client_imports_with_its_siblings():
    client = api.self_update._plugin_client()
    assert client.__name__ == "conduit_push_dashboard_package.client"
    assert callable(client.send_now)


def _events():
    spec = importlib.util.spec_from_file_location("conduit_self_update_events", ROOT / "events.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_job_waiting_for_its_dashboard_restart_is_returned_not_replaced(monkeypatch, tmp_path):
    path = tmp_path / "job.json"
    path.write_text(json.dumps({"id": "j1", "step": "restarting_dashboard", "boot_id": api.capabilities.BOOT_ID,
                                "updated_at": api.self_update.time.time()}))
    monkeypatch.setattr(api.self_update, "_self_restart_scheduled", True)
    job = api.self_update.start_self_update(None, lambda *a: None, path=path, steps=(dict, _restarted), homes=lambda: [tmp_path],
                                notify=lambda job: None)
    assert job["id"] == "j1" and api.self_update._self_update_thread is None


def test_a_failed_handover_lets_a_later_restart_through(monkeypatch, tmp_path):
    def unwritable(path, job):
        if job.get("step") == "restarting_dashboard":
            raise OSError("disk full")
        path.write_text(json.dumps(job))

    monkeypatch.setattr(api.self_update, "_write_self_update", unwritable)
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
    notified = []
    api.self_update._run_self_update(job, tmp_path / "job.json", lambda: {"ok": True}, _restarted, lambda *a: None,
                         lambda: [tmp_path], notified.append, sleep=lambda s: None, gateway_work=lambda: 0)
    assert job["step"] == "failed" and api.self_update._self_restart_scheduled is False and len(notified) == 1
    # Failed at the handover itself, not earlier.
    assert job["failed_step"] == "restarting_dashboard" and "OSError" in job["detail"]


def test_starts_are_rate_limited(monkeypatch, tmp_path):
    def run(i):
        path = tmp_path / f"job{i}.json"
        api.self_update.start_self_update(None, lambda *a: None, path=path, steps=(lambda: {"ok": False, "error": "x"}, _restarted),
                              homes=lambda: [tmp_path], notify=lambda job: None)
        api.self_update._self_update_thread.join(5)

    for i in range(3):
        run(i)
    with pytest.raises(api.core.TokenError) as raised:
        run(3)
    assert raised.value.status == 429


def _fake_hermes(monkeypatch, spawn):
    plugins_cmd = types.ModuleType("hermes_cli.plugins_cmd")
    plugins_cmd.dashboard_update_user_plugin = lambda name: {"ok": True, "name": name}
    web_server = types.ModuleType("hermes_cli.web_server")
    web_server._spawn_gateway_restart = spawn
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins_cmd", plugins_cmd)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", web_server)


def test_the_gateway_restart_interrupts_on_a_hermes_that_drains(monkeypatch):
    calls = []

    def spawn(profile=None, *, interrupt=False):
        calls.append((profile, interrupt))
        return types.SimpleNamespace(wait=lambda timeout: 0), False

    _fake_hermes(monkeypatch, spawn)
    pull, restart_gateway = api.self_update._hermes_update_steps()
    assert pull() == {"ok": True, "name": "conduit_push"}
    assert restart_gateway() == 0 and calls == [(None, True)]


def test_the_gateway_restart_works_on_a_hermes_before_interrupt(monkeypatch):
    # Hermes before 2026-10-20 took no interrupt: passing it was a TypeError.
    calls = []

    def spawn(profile=None):
        calls.append(profile)
        return types.SimpleNamespace(wait=lambda timeout: 0), False

    _fake_hermes(monkeypatch, spawn)
    _, restart_gateway = api.self_update._hermes_update_steps()
    assert restart_gateway() == 0 and calls == [None]


def test_the_gateway_restart_skips_interrupt_when_it_cannot_be_passed_by_name(monkeypatch):
    calls = []

    def spawn(profile=None, interrupt=False, /):
        calls.append((profile, interrupt))
        return types.SimpleNamespace(wait=lambda timeout: 0), False

    _fake_hermes(monkeypatch, spawn)
    _, restart_gateway = api.self_update._hermes_update_steps()
    assert restart_gateway() == 0 and calls == [(None, False)]


def test_the_corrected_push_isnt_a_duplicate_of_the_failed_one(monkeypatch):
    # The relay drops a repeated event id, so the done push for a job the
    # dying dashboard reported as failed needs an id of its own.
    sent = []
    events = types.ModuleType("fake_conduit_pkg.events")
    events.event_id = lambda prefix, *parts: f"{prefix}:{'|'.join(str(p) for p in parts)}"
    events.push_event = lambda kind, identifier, **fields: {"identifier": identifier, **fields}
    monkeypatch.setitem(sys.modules, "fake_conduit_pkg.events", events)
    client = types.SimpleNamespace(__package__="fake_conduit_pkg", load_state=lambda: True, send_now=sent.append)
    monkeypatch.setattr(api.self_update, "_plugin_client", lambda: client)
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: __import__("contextlib").nullcontext())
    api.self_update._notify_self_update({"id": "j1", "step": "failed", "detail": "gateway"})
    api.self_update._notify_self_update({"id": "j1", "step": "done", "loaded_version": "0.69.1"})
    assert len(sent) == 2 and sent[0]["identifier"] != sent[1]["identifier"]
    assert sent[1]["title"] == "Conduit plugin updated"
    # A held scan Conduit can accept asks for the OK; a dangerous one keeps Hermes' words.
    api.self_update._notify_self_update({"id": "j2", "step": "failed", "code": "scan_blocked", "scan_verdict": "caution",
                                         "detail": "BLOCKED"})
    api.self_update._notify_self_update({"id": "j3", "step": "failed", "code": "scan_blocked", "scan_verdict": "dangerous",
                                         "detail": "BLOCKED"})
    assert sent[2]["title"] == "Conduit plugin update needs your OK" and "update anyway" in sent[2]["body"]
    assert sent[3]["body"] == "BLOCKED"
    # A pull that comes back after the stall push isn't a duplicate of it.
    api.self_update._notify_self_update({"id": "j4", "step": "failed", "code": "pull_stalled", "detail": "stalled"})
    api.self_update._notify_self_update({"id": "j4", "step": "failed", "code": "scan_blocked", "scan_verdict": "caution",
                                         "detail": "BLOCKED"})
    assert sent[4]["identifier"] != sent[5]["identifier"]
    # So does one that fails with a plain error, and two failures without a
    # code (the dying dashboard's, then the new one's correction) (#988).
    api.self_update._notify_self_update({"id": "j4", "step": "failed", "detail": "git: could not resolve host"})
    api.self_update._notify_self_update({"id": "j5", "step": "failed", "detail": "the gateway didn't restart"})
    api.self_update._notify_self_update({"id": "j5", "step": "failed", "detail": "restarted before the update finished"})
    api.self_update._notify_self_update({"id": "j5", "step": "failed", "detail": "restarted before the update finished"})
    ids = [push["identifier"] for push in sent]
    assert len(set(ids[4:7])) == 3 and ids[7] != ids[8] and ids[8] == ids[9], ids


def test_an_update_points_every_profile_at_it_before_the_gateway_restarts(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
    api.self_update._run_self_update(job, tmp_path / "job.json", lambda: {"ok": True},
                                     lambda draining: order.append("restart") or 0, lambda *a: None, lambda: [tmp_path],
                                     lambda job: None, sleep=lambda s: None,
                                     point_profiles=lambda: order.append("profiles"))
    assert order == ["profiles", "restart"]


def test_pointing_profiles_that_never_returns_doesnt_hold_the_update(monkeypatch, tmp_path):
    # Issue 1103: a pull that came back keeps the slot, so a later step that blocked for good
    # kept every Update answering with this job until the dashboard restarted.
    import threading
    release, seen = threading.Event(), []
    path = tmp_path / "job.json"
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    monkeypatch.setattr(api.self_update, "SELF_UPDATE_POINT_PROFILES_S", 0.05)

    def point_profiles():
        seen.append(json.loads(path.read_text())["step"])
        release.wait(5)

    job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
    try:
        api.self_update._run_self_update(job, path, lambda: {"ok": True}, lambda draining: 0, lambda *a: None,
                                         lambda: [tmp_path], lambda job: None, sleep=lambda s: None,
                                         point_profiles=point_profiles, gateway_work=lambda: 0)
    finally:
        release.set()
    assert seen == ["restarting_gateway"], "the job left downloading before the step could hold it"
    assert json.loads(path.read_text())["step"] == "restarting_dashboard"


def test_a_dashboard_restarted_while_profiles_are_pointed_doesnt_read_the_update_done(monkeypatch, tmp_path):
    # Review on #1110: the file written before pointing profiles carries no version yet, so a
    # dashboard restarted in that window (loading the new plugin) fails the job rather than
    # telling Conduit it's updated while the gateway still runs the old plugin.
    import threading
    release, left = threading.Event(), []
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)

    def point_profiles():
        left.append(json.loads(path.read_text()))
        release.set()

    job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
    api.self_update._run_self_update(job, path, lambda: {"ok": True}, lambda draining: 0, lambda *a: None,
                                     lambda: [tmp_path], lambda job: None, sleep=lambda s: None,
                                     point_profiles=point_profiles, gateway_work=lambda: 0)
    assert release.is_set() and left[0]["step"] == "restarting_gateway" and "version" not in left[0]
    path.write_text(json.dumps({**left[0], "boot_id": "old", "pid": None}))
    api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)
    assert json.loads(path.read_text())["step"] == "failed"


def test_a_failure_pointing_profiles_still_fails_the_update(monkeypatch, tmp_path):
    path = tmp_path / "job.json"
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")

    def point_profiles():
        raise RuntimeError("disk gone")

    job = {"id": "j1", "step": "downloading", "boot_id": api.capabilities.BOOT_ID}
    api.self_update._run_self_update(job, path, lambda: {"ok": True}, lambda draining: 0, lambda *a: None,
                                     lambda: [tmp_path], lambda job: None, sleep=lambda s: None,
                                     point_profiles=point_profiles, gateway_work=lambda: 0)
    assert json.loads(path.read_text())["step"] == "failed"


def test_profiles_are_pointed_from_the_main_home(monkeypatch, tmp_path):
    root = tmp_path / ".hermes"
    shared = root / "plugins" / "conduit_push"
    shared.mkdir(parents=True)
    (shared / "plugin.yaml").write_text("name: conduit_push\nversion: 9.9.9\n")
    home = root / "profiles" / "coder"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("plugins:\n  enabled: [conduit_push]\n")
    monkeypatch.setattr(api.core, "_plugin_root", lambda: str(shared))
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_default_hermes_root", lambda: root, raising=False)
    # The sweep reads profile_copies.py from the plugin's folder.
    (shared / "profile_copies.py").write_text((ROOT / "profile_copies.py").read_text())
    assert api.self_update._point_profiles() == ["profile coder: linked to the main install (9.9.9)"]
    assert (home / "plugins" / "conduit_push").resolve() == shared.resolve()


def _module_at(path):
    module = types.ModuleType(f"fake_{path.stem}")
    module.__file__ = str(path)
    return module


def test_hermes_changed_on_disk_reads_the_loaded_files_against_the_start(monkeypatch, tmp_path):
    # issue 1889: a dashboard started on Hermes 0.22.3 kept running after Hermes moved to 0.22.4+.
    package = tmp_path / "hermes" / "hermes_cli"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    declarations = tmp_path / "hermes" / "pm" / "plugin_declarations.py"
    declarations.parent.mkdir()
    declarations.write_text("")
    hermes_cli = _module_at(package / "__init__.py")
    monkeypatch.setitem(sys.modules, "fake_hermes_declarations", _module_at(declarations))
    started = declarations.stat().st_mtime
    assert not api.self_update._hermes_changed_on_disk(hermes_cli, started)
    os_utime = __import__("os").utime
    os_utime(declarations, (started + 60, started + 60))
    assert api.self_update._hermes_changed_on_disk(hermes_cli, started)
    # A file written as the process started isn't a change: the start time is rough.
    os_utime(declarations, (started + 2, started + 2))
    assert not api.self_update._hermes_changed_on_disk(hermes_cli, started)


def test_hermes_without_a_file_or_a_start_time_reads_as_unchanged():
    assert not api.self_update._hermes_changed_on_disk(types.ModuleType("hermes_cli"), 0.0)


def test_a_changed_hermes_pulls_in_a_fresh_process(monkeypatch):
    _fake_hermes(monkeypatch, lambda profile=None: (None, False))
    sys.modules["hermes_cli.plugins_cmd"].dashboard_update_user_plugin = lambda name: pytest.fail("pulled in the mixed process")
    monkeypatch.setattr(api.self_update, "_hermes_changed_on_disk", lambda hermes_cli: True)
    runs = []

    def run(argv, **kwargs):
        runs.append((argv, kwargs))
        return types.SimpleNamespace(returncode=0, stderr="", stdout="Updating abc..def\n"
                                     + api.self_update._FRESH_PULL_MARK + json.dumps({"ok": True, "name": argv[-2]}) + "\n")

    monkeypatch.setattr(api.self_update.subprocess, "run", run)
    pull, _ = api.self_update._hermes_update_steps()
    assert pull() == {"ok": True, "name": "conduit_push"}
    (argv, kwargs), = runs
    assert argv[0] == sys.executable and argv[-2:] == ["conduit_push", "0"] and kwargs["stdin"] is api.self_update.subprocess.DEVNULL


def test_a_fresh_pull_runs_the_hermes_on_disk_for_this_home(monkeypatch, tmp_path):
    package = tmp_path / "hermes" / "hermes_cli"
    package.mkdir(parents=True)
    hermes_cli = types.ModuleType("hermes_cli")
    hermes_cli.__file__ = str(package / "__init__.py")
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: tmp_path / "home"
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    runs = []

    def run(argv, **kwargs):
        runs.append(kwargs)
        return types.SimpleNamespace(returncode=0, stderr="", stdout=api.self_update._FRESH_PULL_MARK + '{"ok": true}')

    monkeypatch.setattr(api.self_update.subprocess, "run", run)
    assert api.self_update._pull_in_fresh_process() == {"ok": True}
    kwargs, = runs
    # The checkout's folder first on the path, so `-c` imports the Hermes on disk.
    assert kwargs["cwd"] == str((tmp_path / "hermes").resolve())
    assert kwargs["env"]["HERMES_HOME"] == str(tmp_path / "home")


def test_a_re_exec_counts_from_when_it_loaded_hermes_again(monkeypatch):
    # _reexec keeps the pid, so the process's creation time stays the first start's.
    monkeypatch.setattr(api.self_update, "_MODULE_LOADED_AT", 2_000.0)
    psutil = types.ModuleType("psutil")
    psutil.Process = lambda pid: types.SimpleNamespace(create_time=lambda: 1_000.0)
    monkeypatch.setitem(sys.modules, "psutil", psutil)
    assert api.self_update._process_start_time() == 2_000.0


def test_a_fresh_pull_that_gives_no_answer_says_to_restart_the_dashboard(monkeypatch):
    monkeypatch.setattr(api.self_update.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="Traceback"))
    result = api.self_update._pull_in_fresh_process()
    assert result["ok"] is False and "Restart the Hermes dashboard" in result["error"]

    def timeout(*a, **k):
        raise api.self_update.subprocess.TimeoutExpired("python", 1)

    monkeypatch.setattr(api.self_update.subprocess, "run", timeout)
    error = api.self_update._pull_in_fresh_process()["error"]
    assert error.startswith("The update didn't finish on the host within 15 minutes.") and "Restart the Hermes dashboard" in error


def test_a_fresh_pull_passes_hermes_refusals_through(monkeypatch):
    refusal = {"ok": False, "scan_blocked": True, "error": "blocked"}
    monkeypatch.setattr(api.self_update.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=0, stderr="", stdout=api.self_update._FRESH_PULL_MARK + json.dumps(refusal)))
    assert api.self_update._pull_in_fresh_process() == refusal


def test_restart_now_ends_the_wait_for_the_gateways_work(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update, "_restart_now", api.self_update.threading.Event())
    waits = []

    def gateway_work():
        waits.append(1)
        if len(waits) == 2:
            api.self_update._restart_now.set()
        return 1

    job, scheduled, _, sleeps = _run(tmp_path, monkeypatch=monkeypatch, gateway_work=gateway_work, markers={})
    assert len(sleeps) == 2 and job["step"] == "restarting_dashboard" and len(scheduled) == 1
    assert "gateway_restart_at" not in job


def test_the_pre_restart_wait_is_short_so_it_doesnt_stack_on_the_gateways_own(monkeypatch):
    # Past it the gateway's restart waits again, up to agent.restart_after_turn_timeout (30 min).
    assert api.self_update.SELF_UPDATE_GATEWAY_WAIT_S <= 600


def test_the_gateways_work_is_named_for_conduit(monkeypatch, tmp_path):
    (tmp_path / "profiles" / "rei").mkdir(parents=True)
    _fake_guards(monkeypatch, tmp_path, {"active_agents": 4, "active_work": [
        {"kind": "chat", "session": "agent:rei:local:dm:20260815_115050_45f123", "elapsed_s": 1449.1},
        {"kind": "chat", "session": "agent:main:telegram:dm:42", "elapsed_s": 3},
        {"kind": "managed", "pid": 7},
        {"kind": "cron", "job_id": "dc18", "wedged": True}]})
    monkeypatch.setattr(api.self_update, "_hermes_homes", lambda: [tmp_path, tmp_path / "profiles" / "rei"])
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: True)
    monkeypatch.setattr(api.self_update, "_restart_timeout_s", lambda: 1800.0)
    rows = {"agent:main:telegram:dm:42": {"id": "tg-session", "title": "Groceries  list"}}
    homes = []

    def session_row(home, key):
        homes.append(home)
        return rows.get(key, {})

    monkeypatch.setattr(api.self_update, "_session_row", session_row)
    report = api.self_update.gateway_work_report()
    assert report["count"] == 3 and report["draining"] and report["restart_timeout_s"] == 1800.0
    rei, telegram, managed = report["units"]
    # A local chat's id is its key's chat id when no row names it.
    assert rei["profile"] == "rei" and rei["session_id"] == "20260815_115050_45f123" and rei["elapsed_s"] == 1449
    assert telegram["profile"] == "default" and telegram["session_id"] == "tg-session" and telegram["title"] == "Groceries list"
    assert managed == {"kind": "managed"}
    assert homes == [tmp_path / "profiles" / "rei", tmp_path]


def test_a_chat_on_another_platform_without_a_row_has_no_session_to_stop(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update, "_hermes_homes", lambda: [tmp_path])
    monkeypatch.setattr(api.self_update, "_session_row", lambda home, key: {})
    unit = api.self_update._named_work_unit({"kind": "chat", "session": "agent:main~:discord:group:9"})
    assert unit["profile"] == "main" and unit["session_id"] is None and unit["platform"] == "discord"


def test_the_restart_names_a_hidden_bot_chat_by_its_row(monkeypatch, tmp_path):
    """notifier#881: a Bot Chat's row is hidden, and a key listing leaves hidden rows out unless asked."""
    real = api.core._hermes_store()

    class DB:
        def list_sessions_rich(self, session_key=None, limit=20, order_by_last_active=False, include_hidden=False):
            row = {"id": "20261118_090000_aaaaaa", "title": "Bot Chat", "hidden": 1}
            return [row] if session_key == "agent:main:api_server:dm:bot" and include_hidden else []

        def close(self):
            pass

    monkeypatch.setattr(api.core, "_hermes_store",
                        lambda: types.SimpleNamespace(open_store=lambda home: DB(), latest_row_of_key=real.latest_row_of_key))
    row = api.self_update._session_row(tmp_path, "agent:main:api_server:dm:bot")
    assert (row["id"], row["title"]) == ("20261118_090000_aaaaaa", "Bot Chat")


def test_a_cron_run_is_named_by_its_job(monkeypatch, tmp_path):
    drain_report = types.ModuleType("hermes_cli.update_cmd_drain_report")
    seen = []
    drain_report._cron_job_name = lambda job_id, home: seen.append((job_id, home)) or "Morning mail"
    monkeypatch.setitem(sys.modules, "hermes_cli.update_cmd_drain_report", drain_report)
    monkeypatch.setattr(api.self_update, "_gateway_homes", lambda: [tmp_path])
    unit = api.self_update._named_work_unit({"kind": "cron", "job_id": "j7", "elapsed_s": 40})
    assert unit["job_id"] == "j7" and unit["title"] == "Morning mail" and seen == [("j7", tmp_path)]


def test_the_gateway_work_route_answers_and_restart_now_sets_the_flag(monkeypatch):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    monkeypatch.setattr(api.self_update, "_restart_now", api.self_update.threading.Event())
    monkeypatch.setattr(api.self_update, "gateway_work_report",
                        lambda: {"units": [], "count": 0, "draining": False, "restart_timeout_s": None})
    monkeypatch.setattr(api.self_update, "self_restart", lambda schedule: {"restarting": True})
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    answer = client.get("/self/gateway-work")
    assert answer.status_code == 200 and answer.json()["count"] == 0
    noted = []
    monkeypatch.setattr(api.self_update, "_note_restart_asked", lambda: noted.append(api.self_update._restart_now.is_set()))
    assert client.post("/self/gateway-work/restart-now").json() == {"ok": True, "forced": False}
    assert api.self_update._restart_now.is_set()
    assert noted == [False]  # before anything is stopped
    assert client.post("/self/restart").json() == {"ok": True, "restarting": True}
    assert "gateway-work" in api.capabilities.ROUTE_CAPABILITIES


def test_self_update_and_gateway_work_routes_refuse_a_native_ticket(monkeypatch):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "/home/x/.hermes/profiles/work")
    monkeypatch.setattr(api.self_update, "_restart_now", api.self_update.threading.Event())
    monkeypatch.setattr(api.self_update, "gateway_work_report", lambda: pytest.fail("should not read gateway work"))
    monkeypatch.setattr(api.self_update, "start_self_update", lambda *a, **k: pytest.fail("should not start update"))
    monkeypatch.setattr(api.self_update, "self_update_status", lambda *a, **k: pytest.fail("should not read update status"))
    monkeypatch.setattr(api.self_update, "force_gateway_restart", lambda: pytest.fail("should not restart gateway"))
    monkeypatch.setattr(api.self_update, "self_restart", lambda *a, **k: pytest.fail("should not restart dashboard"))
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    for method, path in (
        ("get", "/self/gateway-work"),
        ("post", "/self/gateway-work/restart-now"),
        ("post", "/self/gateway-work/restart-now?force=true"),
        ("post", "/self/restart"),
        ("post", "/self/update"),
        ("get", "/self/update"),
    ):
        answer = getattr(client, method)(path)
        assert answer.status_code == 403, f"{method} {path} returned {answer.status_code}"
        assert answer.headers["cache-control"] == "no-store"
    assert "Restarting the dashboard answers the dashboard's owner only" in client.post("/self/restart").json()["detail"]
    assert not api.self_update._restart_now.is_set()


def test_a_draining_gateway_says_when_it_restarts_anyway(monkeypatch):
    monkeypatch.setattr(api.self_update, "_gateway_live_work", lambda: ([], 0))
    monkeypatch.setattr(api.self_update, "_restart_timeout_s", lambda: 1800.0)
    monkeypatch.setattr(api.self_update, "_draining_seen_at", None)
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: True)

    class Proc:
        def poll(self):
            return None

    web_server = types.ModuleType("hermes_cli.web_server")
    web_server._LAST_GATEWAY_RESTART = (api.self_update.time.monotonic() - 600, Proc(), ("restart",))
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", web_server)
    report = api.self_update.gateway_work_report()
    assert abs(report["restarts_by"] - (api.self_update.time.time() + 1200)) < 5
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: False)
    assert api.self_update.gateway_work_report()["restarts_by"] is None


def _fake_gateway_cli(monkeypatch, kind="systemd", scope=True):
    gw = types.ModuleType("hermes_cli.gateway")
    gw.supports_systemd_services = lambda: kind == "systemd"
    gw._installed_service_kind_for = lambda windows: kind
    gw._systemctl_cmd = lambda system: ["systemctl"] if system else ["systemctl", "--user"]
    gw._select_systemd_scope = lambda system: scope
    gw.get_service_name = lambda: "hermes-gateway"
    package = types.ModuleType("hermes_cli")
    package.gateway = gw
    monkeypatch.setitem(sys.modules, "hermes_cli", package)
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway", gw)


def test_a_forced_restart_goes_through_systemd_without_waiting(monkeypatch):
    _fake_gateway_cli(monkeypatch)
    ran = []

    def run(command, **kwargs):
        ran.append(command)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(api.self_update.subprocess, "run", run)
    api.self_update.force_gateway_restart()
    assert ran == [["systemctl", "restart", "--no-block", "hermes-gateway"]]


def test_a_forced_restart_says_why_it_cant_off_systemd(monkeypatch):
    _fake_gateway_cli(monkeypatch, kind="launchd")
    with pytest.raises(api.core.TokenError) as raised:
        api.self_update.force_gateway_restart()
    assert raised.value.status == 501


def test_a_forced_restart_systemd_refuses_is_reported(monkeypatch):
    _fake_gateway_cli(monkeypatch, scope=False)
    monkeypatch.setattr(api.self_update.subprocess, "run",
                        lambda command, **kwargs: types.SimpleNamespace(returncode=1, stdout="", stderr="Access denied"))
    with pytest.raises(api.core.TokenError) as raised:
        api.self_update.force_gateway_restart()
    assert raised.value.status == 502 and "Access denied" in str(raised.value)


def test_a_restart_forced_while_the_update_waited_counts_as_the_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update, "_forced_restart_at", None)

    def gateway(draining):
        draining()
        api.self_update._forced_restart_at = api.self_update.time.time()
        api.self_update._forced_for_job = "j1"
        return 1

    job, scheduled, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=gateway)
    assert job["step"] == "restarting_dashboard" and len(scheduled) == 1


def test_a_restart_forced_while_the_update_waited_for_work_counts_too(monkeypatch, tmp_path):
    # Restart now during the wait for the gateway's work: the force lands before the update's own
    # restart is sent.
    monkeypatch.setattr(api.self_update, "_forced_restart_at", api.self_update.time.time() - 5)
    monkeypatch.setattr(api.self_update, "_forced_for_job", "j1")
    job, scheduled, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=1)
    assert job["step"] == "restarting_dashboard" and len(scheduled) == 1


def test_a_new_update_forgets_an_earlier_forced_restart(monkeypatch):
    monkeypatch.setattr(api.self_update, "_forced_restart_at", 1.0)
    monkeypatch.setattr(api.self_update, "_restart_now", api.self_update.threading.Event())
    api.self_update._restart_now.set()
    api.self_update._forget_restart_now()
    assert api.self_update._forced_restart_at is None and not api.self_update._restart_now.is_set()


def test_a_drain_sighting_older_than_the_cap_is_a_new_drains_start(monkeypatch):
    monkeypatch.setattr(api.self_update, "_gateway_live_work", lambda: ([], 0))
    monkeypatch.setattr(api.self_update, "_restart_timeout_s", lambda: 1800.0)
    monkeypatch.setattr(api.self_update, "_restart_spawned_at", lambda: None)
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: True)
    monkeypatch.setattr(api.self_update, "_draining_seen_at", api.self_update.time.time() - 3600)
    report = api.self_update.gateway_work_report()
    assert abs(report["restarts_by"] - (api.self_update.time.time() + 1800)) < 5


def test_a_failed_restart_without_a_forced_one_still_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update, "_forced_restart_at", None)
    job, _, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=1)
    assert job["step"] == "failed" and job["failed_step"] == "restarting_gateway"


def test_a_chat_id_with_colons_survives():
    assert api.self_update._chat_of("agent:rei:slack:group:T1:C2") == ("rei", "slack", "T1:C2")
    assert api.self_update._chat_of("agent:main:local:dm") == ("default", "local", None)


def test_forced_restarts_are_capped(monkeypatch):
    calls = []
    monkeypatch.setattr(api.self_update, "_restart_now", api.self_update.threading.Event())
    monkeypatch.setattr(api.self_update, "force_gateway_restart", lambda: calls.append(1))
    monkeypatch.setattr(api.self_update, "_forced_restart_limiter", api.core._MintLimiter(2, 300.0, message="slow down"))
    request = types.SimpleNamespace(state=types.SimpleNamespace())
    response = types.SimpleNamespace(headers={})
    for _ in range(2):
        assert asyncio.run(api.self_update.post_gateway_restart_now(request, response, force=True))["forced"]
    with pytest.raises(api.self_update.HTTPException) as refused:
        asyncio.run(api.self_update.post_gateway_restart_now(request, response, force=True))
    assert refused.value.status_code == 429 and len(calls) == 2


def test_a_force_still_under_way_when_the_restart_returns_is_waited_for(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update, "_forced_restart_at", None)
    forcing = api.self_update.threading.Event()
    monkeypatch.setattr(api.self_update, "_forcing", forcing)

    def gateway(draining):
        forcing.set()

        def lands():
            api.self_update.time.sleep(0.3)
            api.self_update._forced_restart_at = api.self_update.time.time()
            api.self_update._forced_for_job = "j1"
            forcing.clear()

        api.self_update.threading.Thread(target=lands, daemon=True).start()
        return 1

    job, scheduled, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=gateway)
    assert job["step"] == "restarting_dashboard" and len(scheduled) == 1


def test_a_forced_restart_systemd_doesnt_answer_is_reported(monkeypatch):
    _fake_gateway_cli(monkeypatch)

    def hangs(command, **kwargs):
        raise api.self_update.subprocess.TimeoutExpired(command, 30)

    monkeypatch.setattr(api.self_update.subprocess, "run", hangs)
    with pytest.raises(api.core.TokenError) as raised:
        api.self_update.force_gateway_restart()
    assert raised.value.status == 502


def test_a_cron_run_is_named_from_the_home_it_came_from(monkeypatch, tmp_path):
    drain_report = types.ModuleType("hermes_cli.update_cmd_drain_report")
    seen = []
    drain_report._cron_job_name = lambda job_id, home: seen.append(home) or "Profile job"
    monkeypatch.setitem(sys.modules, "hermes_cli.update_cmd_drain_report", drain_report)
    monkeypatch.setattr(api.self_update, "_gateway_homes", lambda: [tmp_path / "root", tmp_path / "rei"])
    unit = api.self_update._named_work_unit({"kind": "cron", "job_id": "j1", "_home": tmp_path / "rei"})
    assert unit["title"] == "Profile job" and seen == [tmp_path / "rei"]


def test_a_force_sent_before_the_update_started_isnt_its_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update, "_forced_restart_at", api.self_update.time.time())
    monkeypatch.setattr(api.self_update, "_forced_for_job", None)
    job, _, _, _ = _run(tmp_path, monkeypatch=monkeypatch, gateway=1)
    assert job["step"] == "failed" and job["failed_step"] == "restarting_gateway"


def test_a_force_names_the_update_it_was_sent_during(monkeypatch):
    _fake_gateway_cli(monkeypatch)
    monkeypatch.setattr(api.self_update.subprocess, "run",
                        lambda command, **kwargs: types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    alive = api.self_update.threading.Event()
    thread = api.self_update.threading.Thread(target=alive.wait, daemon=True)
    thread.start()
    monkeypatch.setattr(api.self_update, "_self_update_thread", thread)
    monkeypatch.setattr(api.self_update, "_self_update_job", {"id": "j9"})
    monkeypatch.setattr(api.self_update, "_forced_for_job", None)
    monkeypatch.setattr(api.self_update, "_forced_restart_at", None)
    api.self_update.force_gateway_restart()
    alive.set()
    assert api.self_update._forced_for_job == "j9"


def test_work_in_a_later_home_is_seen_when_the_first_errs_or_idles(monkeypatch, tmp_path):
    guards = types.ModuleType("hermes_cli.gateway_lifecycle_guards")
    answers = {"a": RuntimeError("down"), "b": {"active_agents": 0, "active_work": []},
               "c": {"active_work": [{"kind": "chat", "session": "agent:main:local:dm:s1"}]}}

    def live_work(home):
        answer = answers[home.name]
        if isinstance(answer, Exception):
            raise answer
        return answer

    guards.live_work = live_work
    monkeypatch.setitem(sys.modules, "hermes_cli.gateway_lifecycle_guards", guards)
    monkeypatch.setattr(api.self_update, "_gateway_homes", lambda: [tmp_path / "a", tmp_path / "b", tmp_path / "c"])
    units, count = api.self_update._gateway_live_work()
    assert count == 1 and units[0]["_home"] == tmp_path / "c"


def test_the_spawned_restart_beats_an_older_sighting(monkeypatch):
    monkeypatch.setattr(api.self_update, "_gateway_live_work", lambda: ([], 0))
    monkeypatch.setattr(api.self_update, "_restart_timeout_s", lambda: 1800.0)
    monkeypatch.setattr(api.self_update, "_gateway_draining", lambda: True)
    now = api.self_update.time.time()
    monkeypatch.setattr(api.self_update, "_draining_seen_at", now - 1000)
    monkeypatch.setattr(api.self_update, "_restart_spawned_at", lambda: now - 100)
    report = api.self_update.gateway_work_report()
    assert abs(report["restarts_by"] - (now + 1700)) < 5


def test_a_forced_restart_systemd_ran_keeps_its_slot(monkeypatch):
    monkeypatch.setattr(api.self_update, "_restart_now", api.self_update.threading.Event())
    limiter = api.core._MintLimiter(1, 300.0, message="slow down")
    monkeypatch.setattr(api.self_update, "_forced_restart_limiter", limiter)

    def fails():
        raise api.core.TokenError(502, "systemd didn't answer the restart in 30 seconds")

    monkeypatch.setattr(api.self_update, "force_gateway_restart", fails)
    request = types.SimpleNamespace(state=types.SimpleNamespace())
    response = types.SimpleNamespace(headers={})
    with pytest.raises(api.self_update.HTTPException) as first:
        asyncio.run(api.self_update.post_gateway_restart_now(request, response, force=True))
    assert first.value.status_code == 502
    with pytest.raises(api.self_update.HTTPException) as second:
        asyncio.run(api.self_update.post_gateway_restart_now(request, response, force=True))
    assert second.value.status_code == 429


_ROOT_REFUSAL_LOG = ("\n=== gateway-restart started 2026-11-07 19:49:46 ===\nTraceback (most recent call last):\n"
                     "ValueError: Refusing to install the gateway system service as root; pass --run-as-user root "
                     "to override (e.g. in LXC containers)\n")


def _fake_root_unit_host(monkeypatch, tmp_path, log_text, scope=True, euid=0):
    """A host whose gateway systemd runs as a root system unit, with Hermes' restart log."""
    _fake_gateway_cli(monkeypatch, scope=scope)
    gateway = types.ModuleType("hermes_cli.web_server_gateway")
    gateway._ACTION_LOG_DIR = tmp_path
    gateway._ACTION_LOG_FILES = {"gateway-restart": "gateway-restart.log"}
    (tmp_path / "gateway-restart.log").write_text(log_text)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_gateway", gateway)
    monkeypatch.setattr(api.self_update.os, "geteuid", lambda: euid, raising=False)
    ran = []

    def run(command, **kwargs):
        ran.append(command)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(api.self_update.subprocess, "run", run)
    return ran


def _failing_restart_steps(monkeypatch):
    plugins_cmd = types.ModuleType("hermes_cli.plugins_cmd")
    plugins_cmd.dashboard_update_user_plugin = lambda name: {"ok": True}
    web_server = types.ModuleType("hermes_cli.web_server")
    web_server._spawn_gateway_restart = lambda profile=None, *, interrupt=False: (
        types.SimpleNamespace(wait=lambda timeout: 1), False)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugins_cmd", plugins_cmd)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", web_server)
    return api.self_update._hermes_update_steps()[1]


def test_a_restart_hermes_refuses_on_a_root_system_unit_goes_through_systemd(monkeypatch, tmp_path):
    # Eric's App Review host (2026-11-07): Hermes' restart died on its install check, so the
    # update pulled the plugin and never restarted the gateway.
    ran = _fake_root_unit_host(monkeypatch, tmp_path, "=== gateway-restart started earlier ===\nok\n" + _ROOT_REFUSAL_LOG)
    restart_gateway = _failing_restart_steps(monkeypatch)
    assert restart_gateway() == 0
    assert ran == [["systemctl", "restart", "--no-block", "hermes-gateway"]]


def test_a_restart_that_failed_otherwise_still_fails(monkeypatch, tmp_path):
    ran = _fake_root_unit_host(monkeypatch, tmp_path, _ROOT_REFUSAL_LOG + "\n=== gateway-restart started later ===\n"
                                                      "✗ Gateway service restart failed.\n")
    restart_gateway = _failing_restart_steps(monkeypatch)
    assert restart_gateway() == 1 and ran == []


def test_the_root_refusal_falls_back_only_for_a_root_system_unit(monkeypatch, tmp_path):
    for scope, euid in ((False, 0), (True, 1000)):
        ran = _fake_root_unit_host(monkeypatch, tmp_path, _ROOT_REFUSAL_LOG, scope=scope, euid=euid)
        restart_gateway = _failing_restart_steps(monkeypatch)
        assert restart_gateway() == 1 and ran == []


def test_a_systemd_that_refuses_the_fallback_leaves_the_restart_failed(monkeypatch, tmp_path):
    _fake_root_unit_host(monkeypatch, tmp_path, _ROOT_REFUSAL_LOG)
    monkeypatch.setattr(api.self_update.subprocess, "run",
                        lambda command, **kwargs: types.SimpleNamespace(returncode=1, stdout="", stderr="denied"))
    restart_gateway = _failing_restart_steps(monkeypatch)
    assert restart_gateway() == 1


def test_a_restart_left_to_run_falls_back_when_it_ends_on_the_root_refusal(monkeypatch, tmp_path):
    ran = _fake_root_unit_host(monkeypatch, tmp_path, _ROOT_REFUSAL_LOG)
    done = threading.Event()
    original = api.self_update.restart_after_root_refusal

    def fallback():
        try:
            return original()
        finally:
            done.set()

    monkeypatch.setattr(api.self_update, "restart_after_root_refusal", fallback)
    api.self_update.watch_restart_for_root_refusal(types.SimpleNamespace(wait=lambda: 1))
    assert done.wait(5)
    assert ran == [["systemctl", "restart", "--no-block", "hermes-gateway"]]


def test_a_managed_host_refuses_the_update(monkeypatch, tmp_path):
    # A plain "managed" ("1") refuses too: the check is "is not None", not truth.
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)
    for value in ("The Farm", "1"):
        monkeypatch.setenv("CONDUIT_PUSH_MANAGED", value)
        started = []
        with pytest.raises(api.core.TokenError) as refused:
            api.self_update.start_self_update(
                "coder", lambda *_: None, path=tmp_path / api.self_update.SELF_UPDATE_FILE,
                steps=(lambda: started.append("pull") or {"ok": True}, _restarted),
                homes=lambda: [tmp_path], notify=lambda _job: None)
        assert refused.value.status == 409
        assert "manages the Conduit plugin" in str(refused.value)
        assert started == [] and not (tmp_path / api.self_update.SELF_UPDATE_FILE).exists()
    # An unreadable plugin.yaml starts nothing either.
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: None)
    with pytest.raises(api.core.TokenError) as refused:
        api.self_update.start_self_update(
            "coder", lambda *_: None, path=tmp_path / api.self_update.SELF_UPDATE_FILE,
            steps=(lambda: pytest.fail("a managed host pulled"), _restarted),
            homes=lambda: [tmp_path], notify=lambda _job: None)
    assert refused.value.status == 409


def test_a_managed_host_runs_only_the_restarts_its_new_copy_waits_on(monkeypatch, tmp_path):
    # The host put a newer copy on disk than the one running: the job restarts the gateway
    # through Hermes' restart (its drain and root-unit fallback) and pulls nothing.
    monkeypatch.setenv("CONDUIT_PUSH_MANAGED", "The Farm")
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    monkeypatch.setattr(api.self_update, "_gateway_work", lambda: 0)
    monkeypatch.setattr(api.self_update, "_point_profiles", lambda: [])
    restarts = []
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    api.self_update.start_self_update(
        "coder", lambda *_: None, path=path,
        steps=(lambda: pytest.fail("a managed host pulled"), lambda *_a, **_k: restarts.append(1) or 0),
        homes=lambda: [tmp_path], notify=lambda _job: None)
    api.self_update._self_update_thread.join(5)
    assert restarts == [1]
    assert json.loads(path.read_text())["version"] == "9.9.9"


def test_a_held_scan_keeps_its_verdict_and_worst_findings_for_conduit(monkeypatch, tmp_path):
    findings = [{"severity": "medium", "category": "network", "file": f"m{i}.py", "line": i, "description": "d",
                 "pattern_id": "p"} for i in range(8)]
    findings.insert(3, {"severity": "high", "category": "exec", "file": "x.py", "line": 7, "description": "subprocess"})
    refusal = {"ok": False, "scan_blocked": True, "scan_verdict": "Caution", "scan_findings": findings,
               "error": "BLOCKED: community source + caution verdict"}
    job, scheduled, notified, _ = _run(tmp_path, monkeypatch=monkeypatch, pull=lambda: refusal)
    assert job["step"] == "failed" and job["code"] == "scan_blocked" and job["failed_step"] == "downloading"
    assert job["scan_verdict"] == "caution" and job["scan_finding_count"] == 9
    assert len(job["scan_findings"]) == api.self_update.SCAN_FINDINGS_KEPT
    # Worst first, and only the fields Conduit shows.
    assert job["scan_findings"][0] == {"severity": "high", "category": "exec", "file": "x.py", "line": 7,
                                       "description": "subprocess"}
    assert job["detail"].startswith("BLOCKED") and scheduled == [] and len(notified) == 1


def test_a_held_scan_without_a_verdict_reads_as_dangerous(monkeypatch, tmp_path):
    job, *_ = _run(tmp_path, monkeypatch=monkeypatch, pull=lambda: {"ok": False, "scan_blocked": True, "error": "x"})
    assert job["scan_verdict"] == "dangerous" and job["scan_findings"] == [] and job["scan_finding_count"] == 0


def test_an_accepted_scan_reaches_hermes_pull_as_force(monkeypatch):
    calls = []

    def update(name, *, accept_capabilities=False, force=False, unattended=False):
        calls.append(force)
        return {"ok": True, "name": name}

    _fake_hermes(monkeypatch, lambda profile=None: (types.SimpleNamespace(wait=lambda timeout: 0), False))
    sys.modules["hermes_cli.plugins_cmd"].dashboard_update_user_plugin = update
    monkeypatch.setattr(api.self_update, "_hermes_changed_on_disk", lambda *a, **k: False)
    api.self_update._hermes_update_steps()[0]()
    api.self_update._hermes_update_steps(force=True)[0]()
    assert calls == [False, True]


def test_a_hermes_whose_pull_takes_no_force_says_so(monkeypatch):
    _fake_hermes(monkeypatch, lambda profile=None: (types.SimpleNamespace(wait=lambda timeout: 0), False))
    monkeypatch.setattr(api.self_update, "_hermes_changed_on_disk", lambda *a, **k: False)
    result = api.self_update._hermes_update_steps(force=True)[0]()
    assert result == {"ok": False, "error": api.self_update.SCAN_FORCE_UNSUPPORTED}


def test_the_update_route_passes_force_on(monkeypatch):
    seen = []

    def start(profile, schedule, *, force=False):
        seen.append((profile, force))
        return {"id": "j", "step": "downloading"}

    monkeypatch.setattr(api.self_update, "start_self_update", start)
    request = types.SimpleNamespace(state=types.SimpleNamespace(), query_params={})
    asyncio.run(api.self_update.post_self_update(request, types.SimpleNamespace(headers={}),
                                                 profile="coder", force=True))
    asyncio.run(api.self_update.post_self_update(request, types.SimpleNamespace(headers={})))
    assert seen == [("coder", True), (None, False)]


def test_another_profiles_update_named_as_conduit_profile_runs_here_for_it(monkeypatch):
    # Hermes sends a ?profile= naming another profile to that profile's plugin host, which
    # restarts nothing: Conduit names it as ?conduit_profile=, the update runs in this
    # dashboard, and the job (so its push) is that profile's.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    seen = []

    def start(profile, schedule, *, force=False):
        seen.append(profile)
        return {"id": "j", "step": "downloading", "profile": profile or ""}

    async def refused(name):
        return name == "off"

    monkeypatch.setattr(api.self_update, "start_self_update", start)
    monkeypatch.setattr(api.core, "_plugin_refused_on", refused)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    answer = client.post("/self/update?conduit_profile=second")
    assert answer.status_code == 200 and answer.json()["job"]["profile"] == "second"
    assert client.post("/self/update?conduit_profile=second&profile=other").status_code == 400
    # A profile that turned the plugin off is refused as its own requests are.
    assert client.post("/self/update?conduit_profile=off").status_code == 404
    assert seen == ["second"]
    assert "update-dashboard-profiles" in api.capabilities.ROUTE_CAPABILITIES


@pytest.mark.parametrize("takes_force", [True, False])
def test_a_fresh_pull_passes_force_to_the_hermes_on_disk(tmp_path, takes_force):
    # The script itself, run against a stand-in Hermes on disk.
    package = tmp_path / "hermes_cli"
    package.mkdir()
    (package / "__init__.py").write_text("")
    signature = "name, *, force=False" if takes_force else "name"
    body = "{'ok': True, 'force': force}" if takes_force else "{'ok': True}"
    (package / "plugins_cmd.py").write_text(f"def dashboard_update_user_plugin({signature}):\n    return {body}\n")
    script_runs = []
    real_run = api.self_update.subprocess.run

    def run(argv, **kwargs):
        kwargs["cwd"] = str(tmp_path)
        script_runs.append(argv)
        return real_run(argv, **kwargs)

    import unittest.mock
    with unittest.mock.patch.object(api.self_update.subprocess, "run", run):
        forced = api.self_update._pull_in_fresh_process(True)
        plain = api.self_update._pull_in_fresh_process()
    if takes_force:
        assert forced == {"ok": True, "force": True} and plain == {"ok": True, "force": False}
    else:
        assert forced == {"ok": False, "error": api.self_update.SCAN_FORCE_UNSUPPORTED} and plain == {"ok": True}
    assert [argv[-1] for argv in script_runs] == ["1", "0"]


def _fake_hermes_managed(monkeypatch, managed=True):
    cfg = types.ModuleType("hermes_cli.config")
    cfg.is_managed = lambda: managed
    pkg = sys.modules.get("hermes_cli") or types.ModuleType("hermes_cli")
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)
    monkeypatch.setattr(pkg, "config", cfg, raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", cfg)


def test_a_managed_host_refuses_arbitrary_self_restart_but_allows_pending_disk_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(api.self_update.sys, "orig_argv", ["python", "-m", "hermes"], raising=False)
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)
    for setup in (
        lambda: monkeypatch.setenv("CONDUIT_PUSH_MANAGED", "The Farm"),
        lambda: (monkeypatch.delenv("CONDUIT_PUSH_MANAGED", raising=False), _fake_hermes_managed(monkeypatch, True)),
    ):
        setup()
        scheduled = []
        with pytest.raises(api.core.TokenError) as refused:
            api.self_update.self_restart(lambda delay, fn: scheduled.append((delay, fn)), homes=lambda: [tmp_path])
        assert refused.value.status == 409 and scheduled == []
    # When a host-baked copy on disk is newer than the loaded process, restart is allowed.
    monkeypatch.setenv("CONDUIT_PUSH_MANAGED", "The Farm")
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    scheduled = []
    result = api.self_update.self_restart(lambda delay, fn: scheduled.append((delay, fn)), homes=lambda: [tmp_path])
    assert result["restarting"] is True and len(scheduled) == 1


def test_a_managed_host_refuses_restart_now_without_a_pending_restart(monkeypatch):
    _fake_gateway_cli(monkeypatch)
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)
    monkeypatch.setattr(api.self_update, "_restart_now", api.self_update.threading.Event())
    monkeypatch.setattr(api.self_update, "_forced_restart_limiter", api.core._MintLimiter(3, 300.0, message="slow down"))
    monkeypatch.setattr(api.self_update, "_forced_restart_at", None)
    ran = []
    monkeypatch.setattr(api.self_update.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    request = types.SimpleNamespace(state=types.SimpleNamespace())
    response = types.SimpleNamespace(headers={})

    for setup in (
        lambda: monkeypatch.setenv("CONDUIT_PUSH_MANAGED", "1"),
        lambda: (monkeypatch.delenv("CONDUIT_PUSH_MANAGED", raising=False), _fake_hermes_managed(monkeypatch, True)),
    ):
        setup()
        for force in (False, True):
            with pytest.raises(api.self_update.HTTPException) as refused:
                asyncio.run(api.self_update.post_gateway_restart_now(request, response, force=force))
            assert refused.value.status_code == 409
            assert refused.value.headers.get("Cache-Control") == "no-store"
        with pytest.raises(api.core.TokenError) as direct:
            api.self_update.force_gateway_restart()
        assert direct.value.status == 409
    assert ran == [] and not api.self_update._restart_now.is_set()

    # Allowed when a host-baked copy on disk awaits restart.
    monkeypatch.setenv("CONDUIT_PUSH_MANAGED", "1")
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "9.9.9")
    monkeypatch.setattr(api.self_update.subprocess, "run",
                        lambda cmd, **kw: ran.append(cmd) or types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert asyncio.run(api.self_update.post_gateway_restart_now(request, response, force=True)) == {"ok": True, "forced": True}
    assert len(ran) == 1

    # Also allowed while a resumed managed self-update thread is still running even after disk matches loaded.
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)
    hold = threading.Event()
    worker = threading.Thread(target=hold.wait, daemon=True)
    worker.start()
    try:
        monkeypatch.setattr(api.self_update, "_self_update_thread", worker)
        assert asyncio.run(api.self_update.post_gateway_restart_now(request, response, force=False)) == {"ok": True, "forced": False}
    finally:
        hold.set()
        worker.join(5)


def test_a_managed_host_skips_point_profiles(monkeypatch, tmp_path):
    root = tmp_path / ".hermes"
    shared = root / "plugins" / "conduit_push"
    shared.mkdir(parents=True)
    (shared / "plugin.yaml").write_text("name: conduit_push\nversion: 9.9.9\n")
    (shared / "profile_copies.py").write_text((ROOT / "profile_copies.py").read_text())
    home = root / "profiles" / "coder"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("plugins:\n  enabled: [conduit_push]\n")
    monkeypatch.setattr(api.core, "_plugin_root", lambda: str(shared))
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_default_hermes_root", lambda: root, raising=False)

    monkeypatch.setenv("CONDUIT_PUSH_MANAGED", "The Farm")
    assert api.self_update._point_profiles() == []
    assert not (home / "plugins" / "conduit_push").exists()

    monkeypatch.delenv("CONDUIT_PUSH_MANAGED", raising=False)
    _fake_hermes_managed(monkeypatch, True)
    assert api.self_update._point_profiles() == []
    assert not (home / "plugins" / "conduit_push").exists()


def test_hermes_managed_config_refuses_self_update_without_pending_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: api.capabilities.LOADED_VERSION)
    _fake_hermes_managed(monkeypatch, True)
    with pytest.raises(api.core.TokenError) as refused:
        api.self_update.start_self_update(
            "coder", lambda *_: None, path=tmp_path / api.self_update.SELF_UPDATE_FILE,
            steps=(lambda: pytest.fail("a managed host pulled"), _restarted),
            homes=lambda: [tmp_path], notify=lambda _job: None)
    assert refused.value.status == 409


def _linked_profile(monkeypatch, tmp_path, folder="conduit_push"):
    """A host whose main install holds the plugin and whose profile "gamer" links to it
    (profile_copies.py), with this process running the profile's copy (notifier issue 1514)."""
    root = tmp_path / "hermes"
    install = root / "plugins" / folder
    install.mkdir(parents=True)
    profile = root / "profiles" / "gamer"
    (profile / "plugins").mkdir(parents=True)
    os.symlink(install, profile / "plugins" / folder, target_is_directory=True)
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: profile
    constants.get_default_hermes_root = lambda: root
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.setattr(api.core, "_plugin_root", lambda: str(profile / "plugins" / folder))
    return root, profile


def test_a_profiles_linked_copy_pulls_in_the_main_install(monkeypatch, tmp_path):
    root, _ = _linked_profile(monkeypatch, tmp_path)
    assert api.self_update._install_home() == root
    _fake_hermes(monkeypatch, lambda profile=None: (None, False))
    sys.modules["hermes_cli.plugins_cmd"].dashboard_update_user_plugin = lambda name: pytest.fail(
        "pulled under the profile's plugins/, which Hermes refuses for a link")
    monkeypatch.setattr(api.self_update, "_hermes_changed_on_disk", lambda hermes_cli: False)
    runs = []

    def run(argv, **kwargs):
        runs.append(kwargs)
        return types.SimpleNamespace(returncode=0, stderr="", stdout=api.self_update._FRESH_PULL_MARK + '{"ok": true}')

    monkeypatch.setattr(api.self_update.subprocess, "run", run)
    pull, _ = api.self_update._hermes_update_steps(pull_only=True)
    assert pull() == {"ok": True}
    kwargs, = runs
    assert kwargs["env"]["HERMES_HOME"] == str(root)


def test_a_main_install_under_another_folder_name_is_found(monkeypatch, tmp_path):
    root, _ = _linked_profile(monkeypatch, tmp_path, folder="hermes-conduit-notifier")
    assert api.self_update._install_home() == root


def test_a_failed_pull_for_the_main_install_names_it(monkeypatch, tmp_path):
    root, _ = _linked_profile(monkeypatch, tmp_path)
    monkeypatch.setattr(api.self_update, "_hermes_changed_on_disk", lambda hermes_cli: False)
    monkeypatch.setattr(api.self_update.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="Traceback"))
    error = api.self_update._pull_in_fresh_process(home=root)["error"]
    assert str(root) in error and "Restart the Hermes dashboard" not in error


def test_the_main_install_and_its_own_profile_copy_pull_here(monkeypatch, tmp_path):
    root, profile = _linked_profile(monkeypatch, tmp_path)
    sys.modules["hermes_constants"].get_hermes_home = lambda: root
    monkeypatch.setattr(api.core, "_plugin_root", lambda: str(root / "plugins" / "conduit_push"))
    assert api.self_update._install_home() is None
    # A profile with a real copy of its own pulls that copy, as before.
    (profile / "plugins" / "conduit_push").unlink()
    (profile / "plugins" / "conduit_push").mkdir()
    sys.modules["hermes_constants"].get_hermes_home = lambda: profile
    monkeypatch.setattr(api.core, "_plugin_root", lambda: str(profile / "plugins" / "conduit_push"))
    assert api.self_update._install_home() is None


def test_a_plugin_hosts_job_says_it_pulls_only(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_PLUGIN_HOST_PROCESS", "1")
    monkeypatch.setattr(api.self_update, "_hermes_update_steps",
                        lambda force=False, pull_only=False: (lambda: {"ok": False, "error": "nope"},
                                                              lambda draining=None: 0))
    path = tmp_path / "job.json"
    job = api.self_update.start_self_update("gamer", lambda *a: None, path=path,
                                            homes=lambda: [tmp_path], notify=lambda job: None)
    api.self_update._self_update_thread.join(5)
    assert job["pull_only"] is True
    final = json.loads(path.read_text())
    assert final["pull_only"] is True and final["failed_step"] == "downloading"


def test_a_job_runs_on_in_the_load_that_started_it_when_hermes_loads_the_files_again(monkeypatch, tmp_path):
    # Hermes 1.0.4 pulls an update (Conduit's own included) and loads the plugin's dashboard files
    # again in the same dashboard. The new load must not read the earlier load's job as one a
    # restart cut short: it would mark it failed and push that it failed while the job runs on.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    name = "conduit_plugin_api_reloaded"
    first_spec = importlib.util.spec_from_file_location(name, ROOT / "dashboard" / "plugin_api.py")
    first = importlib.util.module_from_spec(first_spec)
    first_spec.loader.exec_module(first)
    path = first.self_update._self_update_path()
    job = {"id": "j-reload", "step": "downloading", "from_version": first.capabilities.LOADED_VERSION,
           "boot_id": first.capabilities.BOOT_ID, "pid": os.getpid(), "profile": "coder",
           "started_at": time.time(), "pull_started_at": time.time(), "updated_at": time.time()}
    first.self_update._write_self_update(path, job)
    release = threading.Event()
    thread = threading.Thread(target=release.wait, daemon=True)
    thread.start()
    monkeypatch.setattr(first.self_update, "_self_update_thread", thread)
    monkeypatch.setattr(first.self_update, "_self_update_job", job)
    monkeypatch.delitem(sys.__dict__, first.self_update._JOB_OWNER, raising=False)
    first.self_update._own_job()
    try:
        assert first.core.superseded() is False
        second_spec = importlib.util.spec_from_file_location(name, ROOT / "dashboard" / "plugin_api.py")
        second = importlib.util.module_from_spec(second_spec)
        second_spec.loader.exec_module(second)  # its import finishes a job a restart left: not this one
        assert second.capabilities.BOOT_ID != first.capabilities.BOOT_ID
        assert first.core.superseded() is True and second.core.superseded() is False
        notified = []
        status = second.self_update.self_update_status(path, notify=notified.append)
        assert status["id"] == "j-reload" and status["step"] == "downloading"
        assert json.loads(path.read_text())["step"] == "downloading" and notified == []
        # A second start answers the same job rather than starting another beside it.
        again = second.self_update.start_self_update("coder", lambda *_: None, path=path,
                                                     steps=(lambda: pytest.fail("no second pull"), _restarted))
        assert again["id"] == "j-reload"
        # Restart now reaches the load whose job waits on it.
        monkeypatch.setattr(first.self_update, "_restart_now", threading.Event())
        monkeypatch.setattr(second.self_update, "_restart_now", threading.Event())
        monkeypatch.setattr(first.core, "_owner_only", lambda *_: None)
        monkeypatch.setattr(second.core, "_owner_only", lambda *_: None)
        answer = asyncio.run(second.self_update.post_gateway_restart_now(
            types.SimpleNamespace(query_params={}, headers={}), types.SimpleNamespace(headers={})))
        assert answer == {"ok": True, "forced": False}
        assert first.self_update._restart_now.is_set() and not second.self_update._restart_now.is_set()
        # Once its thread is gone without a word, the load that ran it says so, once.
        release.set()
        thread.join(5)
        status = second.self_update.self_update_status(path, notify=notified.append)
        assert status["step"] == "failed"
    finally:
        release.set()
        sys.__dict__.pop(first.self_update._JOB_OWNER, None)
        for key in [key for key in sys.modules if key == f"{name}.api" or key.startswith(f"{name}.api.")]:
            del sys.modules[key]


def test_a_job_of_an_earlier_load_that_names_no_owner_runs_on(monkeypatch, tmp_path):
    # The update that brings the owner registration: the earlier load (an older version) runs the
    # job and named no owner. Loaded in place beside it, this load leaves the job alone.
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    job = {"id": "j-old", "step": "downloading", "boot_id": "an-older-load", "pid": os.getpid(),
           "profile": "coder", "started_at": time.time(), "updated_at": time.time()}
    api.self_update._write_self_update(path, job)
    monkeypatch.delitem(sys.__dict__, api.self_update._JOB_OWNER, raising=False)
    monkeypatch.setattr(api.core, "LOADED_BESIDE_AN_EARLIER_LOAD", True)
    notified = []
    assert api.self_update.finish_self_update_after_restart(path, notified.append, delay=0) is None
    assert json.loads(path.read_text())["step"] == "downloading" and notified == []
    # A re-exec (no earlier load in the process) still ends it as before.
    monkeypatch.setattr(api.core, "LOADED_BESIDE_AN_EARLIER_LOAD", False)
    assert api.self_update.finish_self_update_after_restart(path, notified.append, delay=0)["step"] == "failed"


def test_a_stalled_pull_that_comes_back_after_a_later_load_started_an_update_stops(monkeypatch):
    job = {"id": "j-stalled"}
    monkeypatch.setattr(api.self_update, "_self_update_job", job)
    monkeypatch.setitem(sys.__dict__, api.self_update._JOB_OWNER,
                        {"boot_id": "a-later-load", "job_id": "j-new"})
    assert api.self_update._pull_came_back(job) is False
    assert api.self_update._superseded(job) is True
    # Its own registration, or a later load's for this same job, keeps it going.
    monkeypatch.setitem(sys.__dict__, api.self_update._JOB_OWNER,
                        {"boot_id": "a-later-load", "job_id": "j-stalled"})
    assert api.self_update._pull_came_back(job) is True


def test_an_update_asked_for_as_an_earlier_loads_stalled_pull_comes_back_starts_nothing(monkeypatch, tmp_path):
    # #1610 review: the stalled pull claims its job under the process-wide lock, so a newer
    # load's start that comes after it returns that job rather than a second update.
    path = tmp_path / "job.json"
    stalled = {"id": "j-old", "step": "failed", "code": "pull_stalled", "failed_step": "downloading",
               "boot_id": "an-earlier-load", "pid": os.getpid(), "started_at": time.time()}
    path.write_text(json.dumps(stalled))
    monkeypatch.setitem(api.self_update._CLAIM, "pulled", "j-old")
    claimant_done = threading.Event()
    claimant = threading.Thread(target=claimant_done.wait, daemon=True)
    claimant.start()
    monkeypatch.setitem(api.self_update._CLAIM, "thread", ("j-old", claimant))
    answer = api.self_update.start_self_update(
        None, lambda *a: pytest.fail("scheduled a restart"), path=path,
        steps=(lambda: pytest.fail("pulled a second time"), _restarted),
        homes=lambda: [tmp_path], notify=lambda job: None)
    assert answer["id"] == "j-old" and api.self_update._self_update_thread is None
    assert api.self_update._JOB_OWNER not in sys.__dict__
    # A claim made by an earlier version names no thread: it holds as it did there.
    monkeypatch.setitem(api.self_update._CLAIM, "thread", None)
    assert api.self_update.start_self_update(
        None, lambda *a: pytest.fail("scheduled a restart"), path=path,
        steps=(lambda: pytest.fail("pulled a second time"), _restarted),
        homes=lambda: [tmp_path], notify=lambda job: None)["id"] == "j-old"
    monkeypatch.setitem(api.self_update._CLAIM, "thread", ("j-old", claimant))
    # A claimant whose thread ended (a write that failed) holds nothing: the start names
    # itself the owner before its thread runs.
    claimant_done.set()
    claimant.join(5)
    started = api.self_update.start_self_update(
        None, lambda *a: None, path=path, steps=(lambda: {"ok": True}, _restarted),
        homes=lambda: [tmp_path], notify=lambda job: None)
    api.self_update._self_update_thread.join(5)
    assert started["id"] != "j-old"
    assert sys.__dict__[api.self_update._JOB_OWNER]["job_id"] == started["id"]


def test_a_claimed_job_that_moved_on_holds_while_its_thread_runs(monkeypatch):
    # #1612 review: past the download the claim still holds, and lets go once its thread ends.
    done = threading.Event()
    claimant = threading.Thread(target=done.wait, daemon=True)
    claimant.start()
    monkeypatch.setitem(api.self_update._CLAIM, "pulled", "j-old")
    monkeypatch.setitem(api.self_update._CLAIM, "thread", ("j-old", claimant))
    job = {"id": "j-old", "step": "restarting_gateway"}
    with api.self_update._CLAIM["lock"]:
        assert api.self_update._claimed(job) is True
        assert api.self_update._claimed({"id": "j-new", "step": "restarting_gateway"}) is False
        assert api.self_update._claimed({"id": "j-old", "step": "done"}) is False
    done.set()
    claimant.join(5)
    with api.self_update._CLAIM["lock"]:
        assert api.self_update._claimed(job) is False


def test_a_job_of_an_earlier_load_in_this_process_may_wait_out_the_chats_before_it_counts_as_stale(monkeypatch, tmp_path):
    # #1610 review: the chats wait and the drain write nothing while the count holds, longer
    # than the hour a job may otherwise stay quiet.
    path = tmp_path / "job.json"
    now = time.time()
    job = {"id": "j-older", "step": "waiting_for_chats", "boot_id": "an-earlier-load", "pid": os.getpid(),
           "started_at": now - 2 * 3600, "updated_at": now - 2 * 3600}
    path.write_text(json.dumps(job))
    monkeypatch.setattr(api.core, "LOADED_BESIDE_AN_EARLIER_LOAD", True)
    read = api.self_update._self_update_status(path, now, lambda job: pytest.fail("notified"))
    assert read["step"] == "waiting_for_chats"
    assert json.loads(path.read_text())["step"] == "waiting_for_chats"
    # A drain allowed longer than the chats counts too.
    monkeypatch.setattr(api.self_update, "SELF_UPDATE_DRAIN_LIMIT_S", 4 * 3600.0)
    assert api.self_update._self_update_status(path, now + 3 * 3600, lambda job: pytest.fail("notified"))["step"] == "waiting_for_chats"
    monkeypatch.setattr(api.self_update, "SELF_UPDATE_DRAIN_LIMIT_S", 7200.0)
    # Past the chats' own limit as well, it is over.
    notified = []
    read = api.self_update._self_update_status(path, now + 3 * 3600, notified.append)
    assert read["step"] == "failed" and json.loads(path.read_text())["step"] == "failed"


def test_restart_now_with_an_unreadable_job_file_reaches_the_load_named_for_the_process(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(api.core, "_owner_only", lambda *_: None)
    monkeypatch.setattr(api.self_update, "_read_self_update", lambda path: None)
    heard = []

    async def earlier(request, response, force=False):
        heard.append(force)
        return {"ok": True, "forced": force}

    monkeypatch.setitem(sys.__dict__, api.self_update._JOB_OWNER,
                        {"boot_id": "a-later-load", "restart_now": earlier})
    monkeypatch.setattr(api.self_update, "_restart_now", threading.Event())
    answer = asyncio.run(api.self_update.post_gateway_restart_now(
        types.SimpleNamespace(query_params={}, headers={}), types.SimpleNamespace(headers={})))
    assert answer == {"ok": True, "forced": False} and heard == [False]
    assert not api.self_update._restart_now.is_set()


STASH_OUTPUT = ("Local changes in this plugin conflicted with the update and were NOT re-applied. "
                "They are preserved in git stash.")


def test_edits_hermes_kept_in_a_stash_are_noted_through_the_reload(monkeypatch, tmp_path):
    # Hermes reports success and keeps the conflicting edits in a stash (notifier issue 1628): the job
    # remembers it for its notification, never Hermes' own words, which can name paths.
    job, scheduled, _, _ = _run(tmp_path, monkeypatch=monkeypatch,
                                pull=lambda: {"ok": True, "name": "conduit_push", "output": STASH_OUTPUT})
    assert job["step"] == "restarting_dashboard" and scheduled
    assert job["local_edits_stashed"] is True
    assert STASH_OUTPUT not in json.dumps(job)
    # The restarted dashboard (a new boot, the new version loaded) finishes the saved job and keeps it.
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps({**job, "boot_id": "old", "version": api.capabilities.LOADED_VERSION}))
    notified = []
    finished = api.self_update.finish_self_update_after_restart(path, notified.append, delay=0)
    assert finished["step"] == "done" and finished["local_edits_stashed"] is True
    api.self_update.time.sleep(0.2)
    assert [n["step"] for n in notified] == ["done"] and notified[0]["local_edits_stashed"] is True
    assert json.loads(path.read_text())["local_edits_stashed"] is True


def test_a_clean_update_says_nothing_about_a_stash(monkeypatch, tmp_path):
    job, _, _, _ = _run(tmp_path, monkeypatch=monkeypatch,
                        pull=lambda: {"ok": True, "output": "Updated conduit_push to 9.9.9"})
    assert "local_edits_stashed" not in job


def test_only_a_named_stash_counts_as_stashed_edits():
    assert api.self_update._stashed_local_edits({"output": STASH_OUTPUT})
    assert not api.self_update._stashed_local_edits({"output": "Some hooks were not re-applied."})
    assert not api.self_update._stashed_local_edits({})


def test_a_done_update_with_stashed_edits_says_so_in_its_notification(monkeypatch, tmp_path):
    job, _, notified, _ = _run(tmp_path, monkeypatch=monkeypatch, version=api.capabilities.LOADED_VERSION,
                               pull=lambda: {"ok": True, "output": STASH_OUTPUT})
    assert job["step"] == "done" and notified and notified[-1]["local_edits_stashed"] is True
    sent = []
    events = types.ModuleType("fake_conduit_pkg.events")
    events.event_id = lambda prefix, *parts: f"{prefix}:{'|'.join(str(p) for p in parts)}"
    events.push_event = lambda kind, identifier, **fields: {"identifier": identifier, **fields}
    monkeypatch.setitem(sys.modules, "fake_conduit_pkg.events", events)
    client = types.SimpleNamespace(__package__="fake_conduit_pkg", load_state=lambda: True, send_now=sent.append)
    monkeypatch.setattr(api.self_update, "_plugin_client", lambda: client)
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: __import__("contextlib").nullcontext())
    api.self_update._notify_self_update(notified[-1])
    api.self_update._notify_self_update({"id": "j2", "step": "done", "loaded_version": "0.69.1"})
    assert sent[0]["title"] == "Conduit plugin updated"
    assert sent[0]["body"].endswith(api.self_update.STASHED_EDITS_NOTE)
    assert "stash" not in sent[1]["body"]


def _restart_now_app(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    unit = api.self_update
    store = unit.core._plugin_package_module("work_store")
    monkeypatch.setattr(unit, "_restart_now", unit.threading.Event())
    other = tmp_path.parent / "other"  # a second Hermes home the same gateway serves
    other.mkdir(exist_ok=True)
    monkeypatch.setattr(unit, "_hermes_homes", lambda: [tmp_path])
    monkeypatch.setattr(unit, "_gateway_homes", lambda: [tmp_path, other])
    monkeypatch.setattr(store, "host_root", lambda home: other if other in (home, *pathlib.Path(home).parents) else tmp_path)
    monkeypatch.setattr(unit, "_session_row", lambda home, key: {"id": f"condensed-{home.name}"} if home.parent.name == "profiles" else {})
    monkeypatch.setattr(unit, "_gateway_live_work", lambda: (
        [{"kind": "chat", "session": "agent:herta:local:dm:local-1", "_home": tmp_path}, {"kind": "cron", "job_id": "x"},
         {"kind": "chat"}, {"kind": "chat", "session": "agent:main:local:dm:local-9", "_home": other}], 4))
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app), store


def test_restart_now_notes_the_chats_that_run(monkeypatch, tmp_path):
    client, store = _restart_now_app(monkeypatch, tmp_path)
    assert client.post("/self/gateway-work/restart-now").status_code == 200
    other = tmp_path.parent / "other"
    assert store.restart_asked(tmp_path, "local-1", 1.0) and store.restart_asked(tmp_path, "condensed-herta", 1.0)
    assert not store.restart_asked(tmp_path, "local-2", 1.0)
    # Each home's bots read their own: the same chat id in the other is another chat.
    assert store.restart_asked(other, "local-9", 1.0)
    assert not store.restart_asked(tmp_path, "local-9", 1.0) and not store.restart_asked(other, "local-1", 1.0)


def test_a_refused_forced_restart_takes_the_note_back(monkeypatch, tmp_path):
    client, store = _restart_now_app(monkeypatch, tmp_path)
    client.post("/self/gateway-work/restart-now")

    def refuse():
        raise api.core.TokenError(501, "not a service")

    monkeypatch.setattr(api.self_update, "force_gateway_restart", refuse)
    assert client.post("/self/gateway-work/restart-now?force=true").status_code == 501
    assert not store.restart_asked(tmp_path, "local-1", 1.0)
    assert not store.restart_asked(tmp_path.parent / "other", "local-9", 1.0)


def test_restart_now_goes_on_when_the_chats_cant_be_noted(monkeypatch, tmp_path):
    client, _ = _restart_now_app(monkeypatch, tmp_path)
    monkeypatch.setattr(api.self_update, "_gateway_live_work", lambda: 1 / 0)
    assert client.post("/self/gateway-work/restart-now").json() == {"ok": True, "forced": False}


def test_a_restart_an_earlier_load_refuses_takes_the_note_back(monkeypatch, tmp_path):
    client, store = _restart_now_app(monkeypatch, tmp_path)
    answers = []

    async def restart_now(request, response, force=False):
        answers.append(bool(store.restart_asked(tmp_path, "local-1", 1.0)))
        if len(answers) == 2:
            raise api.self_update.HTTPException(status_code=409, detail="managed")
        return {"ok": True, "forced": False}

    monkeypatch.setattr(api.self_update, "_read_self_update", lambda path: None)
    monkeypatch.setattr(api.self_update, "_registered_earlier_load", lambda: {"restart_now": restart_now})
    assert client.post("/self/gateway-work/restart-now").status_code == 200
    assert store.restart_asked(tmp_path, "local-1", 1.0)
    assert client.post("/self/gateway-work/restart-now").status_code == 409
    assert answers == [True, True] and not store.restart_asked(tmp_path, "local-1", 1.0)


def test_the_dashboard_still_serving_the_previous_version_needs_its_own_restart(monkeypatch, tmp_path):
    # Two dashboards share a home. The gateway's new process finished the job
    # while the separate dashboard was following that same update (issue 2137).
    job, _, _ = _run_hosted_update(monkeypatch, tmp_path)
    path = tmp_path / api.self_update.SELF_UPDATE_FILE
    monkeypatch.setattr(api.self_update, "_self_update_path", lambda: path)
    monkeypatch.setattr(api.capabilities, "BOOT_ID", "new-gateway")
    monkeypatch.setattr(api.capabilities, "LOADED_VERSION", job["version"])
    done = api.self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)
    assert done["step"] == "done"
    saved = path.read_bytes()

    def status():
        return asyncio.run(api.self_update.get_self_update(None, types.SimpleNamespace(headers={})))

    assert status()["job"] == done
    monkeypatch.setattr(api.capabilities, "BOOT_ID", "standalone")
    monkeypatch.setattr(api.capabilities, "LOADED_VERSION", job["from_version"])
    answer = status()
    assert answer["job"]["id"] == done["id"]
    assert answer["job"]["step"] == "failed"
    assert answer["job"]["code"] == "restart_needed"
    assert answer["job"]["failed_step"] == "restarting_dashboard"
    assert answer["loaded_version"] == job["from_version"]
    assert path.read_bytes() == saved
    monkeypatch.setattr(api.capabilities, "LOADED_VERSION", job["version"])
    assert status()["job"] == done


def test_dashboard_restart_isnt_inferred_from_an_unrelated_or_unverified_update(monkeypatch):
    done = dict(id="j1", step="done", boot_id="origin", from_version="1.0.0", version="2.0.0", loaded_version="2.0.0")
    monkeypatch.setattr(api.capabilities, "LOADED_VERSION", "1.0.0")
    monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: "2.0.0")
    for change in (dict(boot_id=None), dict(from_version="0.9.0"), dict(loaded_version=None),
                   dict(step="failed"), dict(step="restarting_dashboard"), dict(pull_only=True)):
        job = {**done, **change}
        monkeypatch.setattr(api.self_update, "self_update_status", lambda: dict(job))
        assert asyncio.run(api.self_update.get_self_update(None, types.SimpleNamespace(headers={})))["job"] == job
    for loaded, installed in ((None, "2.0.0"), ("1.0.0", None), ("1.0.0", "3.0.0")):
        monkeypatch.setattr(api.capabilities, "LOADED_VERSION", loaded)
        monkeypatch.setattr(api.capabilities, "_plugin_version", lambda: installed)
        monkeypatch.setattr(api.self_update, "self_update_status", lambda: dict(done))
        assert asyncio.run(api.self_update.get_self_update(None, types.SimpleNamespace(headers={})))["job"] == done
