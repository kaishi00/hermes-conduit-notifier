"""An update reaches every dashboard of this Hermes (dashboards.py, notifier issue 2137)."""
import importlib.util
import json
import os
import pathlib
import sys
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

spec = importlib.util.spec_from_file_location("conduit_plugin_api_dashboards", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)
dashboards, self_update = api.dashboards, api.self_update
NOW = api.capabilities.LOADED_VERSION
OTHER_PID = 4242
UNRECORDED = dashboards.unrecorded


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    # This module's own watch may have seen another test's gateway in this process.
    monkeypatch.setattr(dashboards, "_was_gateway", False)
    monkeypatch.setattr(self_update, "_self_restart_scheduled", False)
    monkeypatch.setattr(self_update, "_self_update_thread", None)
    monkeypatch.setattr(self_update, "_self_update_job", None)
    monkeypatch.setattr(self_update, "_self_restart_refusal", lambda update=False: None)
    monkeypatch.setattr(self_update, "_another_live_process", lambda pid: pid == OTHER_PID)
    monkeypatch.setattr(self_update, "_hermes_homes", lambda: [])
    monkeypatch.setattr(dashboards, "unrecorded", lambda root, before: [])
    monkeypatch.delitem(sys.__dict__, self_update._JOB_OWNER, raising=False)


def _record(root, *, name="other", age=0.0, **changes):
    record = {"host": dashboards._HOST, "pid": OTHER_PID, "boot_id": "old-boot", "loaded_version": "0.0.1",
              "gateway": False, "restarts": True, **changes}
    path = root / dashboards.DASHBOARDS_DIR / f"{name}.json"
    dashboards._write_record(path, record)
    os.utime(path, (time.time() - age,) * 2)
    return path


def _job(root, **changes):
    job = {"id": "j1", "step": "restarting_dashboard", "boot_id": "gone", "pid": 99, "profile": "", "version": NOW,
           "gateways": [], "started_at": time.time(), "updated_at": time.time(), **changes}
    path = root / self_update.SELF_UPDATE_FILE
    path.write_text(json.dumps(job))
    return path, job


def test_a_new_gateway_ends_the_update_once_the_dashboard_beside_it_runs_the_plugin(tmp_path, monkeypatch):
    # Issue 2137: it said "done" with the standalone dashboard still on the old version.
    _record(tmp_path)
    path, _ = _job(tmp_path)
    seen, notified = [], []

    def sleep(seconds):
        job = json.loads(path.read_text())
        seen.append((job["step"], job["restart_dashboards"]))
        _record(tmp_path, boot_id="new-boot", loaded_version=NOW)

    monkeypatch.setattr(self_update, "_others_loaded",
                        lambda job, path, homes, real=self_update._others_loaded: real(job, path, homes, sleep))
    self_update.finish_self_update_after_restart(path, notified.append, delay=0)
    self_update._self_update_thread.join(10)
    assert seen == [("restarting_dashboard", ["old-boot"])]
    job = json.loads(path.read_text())
    assert job["step"] == "done" and job["loaded_version"] == NOW and "restart_dashboards" not in job
    assert [n["step"] for n in notified] == ["done"]


def test_with_no_other_dashboard_the_update_ends_at_once(tmp_path):
    path, _ = _job(tmp_path)
    assert self_update.finish_self_update_after_restart(path, lambda job: None, delay=0)["step"] == "done"


def test_a_dashboard_that_never_restarts_is_named_and_asked_once(tmp_path):
    _record(tmp_path)
    path, job = _job(tmp_path)
    asks = []

    def sleep(seconds):
        # Back each time on the old version: asked again, it would restart forever.
        asks.append(list(json.loads(path.read_text())["restart_dashboards"]))
        _record(tmp_path, boot_id=f"boot-{len(asks)}")

    assert self_update._others_loaded(job, path, lambda: [], sleep) is False
    assert job["step"] == "failed" and job["code"] == "restart_needed" and str(OTHER_PID) in job["detail"]
    assert set(map(tuple, asks)) == {("old-boot",)}


def test_the_other_dashboards_chats_are_waited_for(tmp_path):
    # It counts its own: from another container its pid says nothing here.
    _record(tmp_path, host="another-container", running_chats=2)
    path, job = _job(tmp_path)
    steps = []

    def sleep(seconds):
        said = json.loads(path.read_text())
        steps.append((said["step"], said.get("running_chats")))
        if len(steps) == 200:
            _record(tmp_path, host="another-container", running_chats=0)
        elif len(steps) == 201:
            _record(tmp_path, boot_id="new-boot", loaded_version=NOW)

    assert self_update._others_loaded(job, path, lambda: [], sleep) is True
    assert set(steps[:200]) == {("waiting_for_chats", 2)} and steps[200:] == [("restarting_dashboard", 0)]


def test_a_dashboard_an_update_names_says_how_many_chats_it_still_runs(monkeypatch):
    monkeypatch.setattr(self_update, "_running_turns", lambda pid, homes, start: 3 if pid == os.getpid() else 0)
    assert "running_chats" not in dashboards._own_record()
    monkeypatch.setattr(self_update, "_self_restart_scheduled", True)
    assert dashboards._own_record()["running_chats"] == 3


@pytest.mark.parametrize("comes_back", [True, False])
def test_a_dashboard_that_went_down_for_its_restart_must_come_back(tmp_path, comes_back):
    # Windows ends the old process before the new one starts.
    record = _record(tmp_path)
    path, job = _job(tmp_path)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        record.unlink(missing_ok=True)
        if comes_back and len(sleeps) == 100:
            _record(tmp_path, name="new", boot_id="new-boot", loaded_version=NOW)

    assert self_update._others_loaded(job, path, lambda: [], sleep) is comes_back
    if comes_back:
        assert len(sleeps) == 100
    else:
        assert job["code"] == "restart_needed" and "didn't come back" in job["detail"]


def test_a_dashboard_that_went_down_is_named_beside_one_that_stayed_old(tmp_path):
    down = _record(tmp_path, name="down", pid=5, host="another-container")
    _record(tmp_path)
    path, job = _job(tmp_path)
    assert self_update._others_loaded(job, path, lambda: [], lambda s: down.unlink(missing_ok=True)) is False
    assert job["code"] == "restart_needed" and f"(process {OTHER_PID})" in job["detail"]
    assert "hasn't come back from its restart (it was process 5)" in job["detail"]


def test_a_gateway_that_serves_the_plugin_must_come_back_on_the_new_version(tmp_path, monkeypatch):
    # A standalone dashboard ran the update: the old gateway being gone isn't the new one being up.
    monkeypatch.setattr(self_update, "_gateways_left", lambda job, root: [])
    _record(tmp_path, gateway=True)
    path, job = _job(tmp_path, awaited=dashboards.awaited(tmp_path, NOW, [[OTHER_PID, 7]]))
    again = json.loads(json.dumps(job))
    seen = []

    def sleep(seconds):
        seen.append(seconds)
        # The dashboard beside it is up already, and is no gateway.
        _record(tmp_path, name="dashboard", boot_id="other-boot", loaded_version=NOW)
        if len(seen) == 3:
            _record(tmp_path, gateway=True, boot_id="new-boot", loaded_version=NOW)

    assert self_update._others_loaded(job, path, lambda: [], sleep) is True
    assert len(seen) == 3
    _record(tmp_path, gateway=True, boot_id="new-boot")  # back on the old version
    assert self_update._others_loaded(again, path, lambda: [], lambda s: None) is False
    assert "gateway didn't restart" in again["detail"]


def test_a_plugin_hermes_loaded_twice_in_this_process_is_one_dashboard(tmp_path):
    # Seen on Hermes 1.1: each load has its own boot id, and only one process comes back.
    _record(tmp_path, pid=os.getpid(), boot_id="another-load")
    expected = dashboards.awaited(tmp_path, "9.9.9", [])
    assert expected["back"] == [{"pid": os.getpid(), "gateway": False}]
    assert set(expected["seen"]) == {"another-load", api.capabilities.BOOT_ID}


def test_a_gateway_stopping_is_still_no_dashboard(monkeypatch):
    run_api = types.ModuleType("gateway.run_api")
    run_api._ACTIVE_RUNNER = object()
    monkeypatch.setitem(sys.modules, "gateway.run_api", run_api)
    monkeypatch.setattr(dashboards, "_was_gateway", False)
    assert dashboards.gateway_here()
    run_api._ACTIVE_RUNNER = None
    assert dashboards.gateway_here()


def test_the_gateway_the_update_restarted_must_be_gone(tmp_path, monkeypatch):
    # s6 answers a restart before the old gateway has stopped.
    alive = {"start": 7}
    status = types.ModuleType("gateway.status")
    status.get_process_start_time = lambda pid: alive["start"] if pid == OTHER_PID else None
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.status", status)
    monkeypatch.setattr(self_update, "_gateway_draining", lambda: False)
    path, job = _job(tmp_path, gateways=[[OTHER_PID, 7]])
    assert self_update._others_loaded(job, path, lambda: [], lambda s: alive.update(start=8)) is True
    alive["start"] = 7
    assert self_update._others_loaded(job, path, lambda: [], lambda s: None) is False
    assert "gateway didn't restart" in job["detail"] and "code" not in job
    # One that loaded the new plugin in place keeps its pid and its start.
    _record(tmp_path, loaded_version=NOW, gateway=True)
    assert self_update._gateways_left(job, tmp_path) == []


@pytest.mark.parametrize("earlier_plugin", [True, False])  # the first update, and one after it nobody restarted for
def test_a_dashboard_from_before_the_records_is_named(tmp_path, monkeypatch, earlier_plugin):
    monkeypatch.setattr(dashboards, "unrecorded", lambda root, before: [327])
    path, job = _job(tmp_path)
    if earlier_plugin:
        del job["gateways"]
    assert self_update._others_loaded(job, path, lambda: []) is False
    assert job["code"] == "restart_needed" and "327" in job["detail"]


def test_hermes_list_names_the_dashboards_that_keep_no_record(tmp_path, monkeypatch):
    root, bare = tmp_path / "home", tmp_path / "home" / "profiles" / "bare"
    (root / "plugins" / "conduit_push").mkdir(parents=True)
    bare.mkdir(parents=True)
    (tmp_path / "other" / "plugins" / "conduit_push").mkdir(parents=True)
    homes = {1001: root, 1002: bare, 1003: tmp_path / "other", 1004: root, 1005: root, OTHER_PID: root}
    procs, identity = types.ModuleType("hermes_cli.dashboard_procs"), types.ModuleType("hermes_cli.process_identity")
    procs._hermes_home_for_pid = homes.get
    identity.ledger_entries = lambda: [
        {"pid": pid, "purpose": "gateway" if pid == 1005 else "dashboard", "create_time": 200 if pid == 1004 else 50}
        for pid in homes]
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.dashboard_procs", procs)
    monkeypatch.setitem(sys.modules, "hermes_cli.process_identity", identity)
    _record(root)
    # Not the profile without the plugin, another Hermes, one started since, a gateway or a recorded one.
    assert UNRECORDED(root, 100) == [1001]


def test_an_update_with_nothing_new_here_still_restarts_the_other_dashboard(tmp_path):
    _record(tmp_path)
    path, job = _job(tmp_path, step="downloading", boot_id=api.capabilities.BOOT_ID)
    notified = []
    self_update._run_self_update(job, path, lambda: {"ok": True}, lambda draining: 0, lambda *a: None, lambda: [],
                                 notified.append,
                                 sleep=lambda s: _record(tmp_path, boot_id="new-boot", loaded_version=NOW),
                                 point_profiles=lambda: None, gateway_work=lambda: 0)
    assert json.loads(path.read_text())["step"] == "done" and [n["step"] for n in notified] == ["done"]


@pytest.mark.parametrize("changes, age, listed", [
    ({}, 0, True),
    ({"loaded_version": NOW}, 0, False),
    ({"gateway": True}, 0, False),  # another profile's gateway loads it when it restarts
    ({"restarts": False}, 0, False),  # Hermes Desktop's own backend
    ({"pid": 5}, 0, False),  # its process ended
    ({"pid": 5, "host": "another-container"}, 0, True),  # a pid says nothing about another container
    ({"host": "another-container"}, dashboards.RECORD_LAPSES_S + 5, False),
])
def test_which_dashboards_are_behind(tmp_path, changes, age, listed):
    _record(tmp_path, age=age, **changes)
    (tmp_path / dashboards.DASHBOARDS_DIR / "broken.json").write_text("{")
    assert bool(dashboards.behind(tmp_path, NOW)) is listed


@pytest.mark.parametrize("changes, gateway, restarts", [
    ({}, False, 1),
    ({"restart_dashboards": ["old-boot"]}, False, 0),
    ({"version": NOW}, False, 0),
    ({"step": "done"}, False, 0),
    ({}, True, 0),  # a gateway is never re-exec'd for another process's update
])
def test_a_dashboard_restarts_itself_once_when_the_update_names_it(tmp_path, monkeypatch, changes, gateway, restarts):
    done = []
    monkeypatch.setattr(self_update, "_reexec", lambda: done.append(True))
    monkeypatch.setattr(self_update, "_gateway_draining_self", lambda: False)
    monkeypatch.setattr(dashboards, "gateway_here", lambda: gateway)
    _job(tmp_path, **{"version": "9.9.9", "restart_dashboards": [api.capabilities.BOOT_ID], **changes})
    dashboards._restart_if_asked(tmp_path)
    dashboards._restart_if_asked(tmp_path)
    assert len(done) == restarts


def test_a_restart_that_failed_is_tried_again_while_the_update_waits(tmp_path, monkeypatch):
    tries = []

    def reexec():
        tries.append(True)
        if len(tries) == 1:
            raise OSError("busy")

    monkeypatch.setattr(self_update, "_reexec", reexec)
    monkeypatch.setattr(self_update, "_gateway_draining_self", lambda: False)
    monkeypatch.setattr(dashboards, "gateway_here", lambda: False)
    _job(tmp_path, version="9.9.9", restart_dashboards=[api.capabilities.BOOT_ID])
    for _ in range(3):
        dashboards._restart_if_asked(tmp_path)
    assert len(tries) == 2


def test_only_the_new_gateway_ends_an_update_the_old_one_left(tmp_path, monkeypatch):
    # The old gateway was still on its way out when the new one looked for the update.
    path, _ = _job(tmp_path, gateways=[[99, 7]])
    monkeypatch.setattr(self_update, "_notify_self_update", lambda job: None)
    monkeypatch.setattr(dashboards, "gateway_here", lambda: False)
    dashboards._finish_if_left(tmp_path)
    assert json.loads(path.read_text())["step"] == "restarting_dashboard"
    monkeypatch.setattr(dashboards, "gateway_here", lambda: True)
    dashboards._finish_if_left(tmp_path)
    assert json.loads(path.read_text())["step"] == "done"


def test_a_dashboard_on_another_version_leaves_the_update_alone(tmp_path):
    path, _ = _job(tmp_path, version="9.9.9")
    dashboards._finish_if_left(tmp_path)
    assert json.loads(path.read_text())["step"] == "restarting_dashboard"
