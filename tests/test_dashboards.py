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


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    monkeypatch.setattr(self_update, "_self_restart_scheduled", False)
    monkeypatch.setattr(self_update, "_self_update_thread", None)
    monkeypatch.setattr(self_update, "_self_update_job", None)
    monkeypatch.setattr(self_update, "_self_restart_refusal", lambda update=False: None)
    monkeypatch.setattr(self_update, "_another_live_process", lambda pid: pid == OTHER_PID)
    monkeypatch.setattr(self_update, "_hermes_homes", lambda: [])
    monkeypatch.setattr(dashboards, "_answered", None)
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
    assert len(asks) == self_update.SELF_UPDATE_GATEWAY_LIMIT_S / self_update.SELF_UPDATE_CHATS_RECHECK_S


def test_the_other_dashboards_chats_are_waited_for(tmp_path, monkeypatch):
    _record(tmp_path)
    path, job = _job(tmp_path)
    turns, steps = [2] * 200 + [0], []
    monkeypatch.setattr(self_update, "_running_turns", lambda pid, homes: turns.pop(0) if pid == OTHER_PID else 0)

    def sleep(seconds):
        said = json.loads(path.read_text())
        steps.append((said["step"], said.get("running_chats")))
        if len(turns) == 0:
            _record(tmp_path, boot_id="new-boot", loaded_version=NOW)

    assert self_update._others_loaded(job, path, lambda: [], sleep) is True
    assert set(steps[:200]) == {("waiting_for_chats", 2)} and steps[200] == ("restarting_dashboard", 0)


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


def test_an_update_from_before_the_records_names_the_dashboard_it_cant_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboards, "unrecorded", lambda root, before: [327])
    path, job = _job(tmp_path)
    assert self_update._others_loaded(job, path, lambda: []) is True
    del job["gateways"]
    assert self_update._others_loaded(job, path, lambda: []) is False
    assert job["code"] == "restart_needed" and "327" in job["detail"]


def test_an_update_with_nothing_new_here_still_restarts_the_other_dashboard(tmp_path):
    _record(tmp_path)
    path, job = _job(tmp_path, step="downloading", boot_id=api.capabilities.BOOT_ID)
    notified = []
    self_update._run_self_update(job, path, lambda: {"ok": True}, lambda draining: 0, lambda *a: None, lambda: [],
                                 notified.append, sleep=lambda s: _record(tmp_path, loaded_version=NOW),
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
    monkeypatch.setattr(dashboards, "gateway_here", lambda: gateway)
    _job(tmp_path, **{"version": "9.9.9", "restart_dashboards": [api.capabilities.BOOT_ID], **changes})
    dashboards._restart_if_asked(tmp_path)
    monkeypatch.setattr(self_update, "_self_restart_scheduled", False)
    dashboards._restart_if_asked(tmp_path)
    assert len(done) == restarts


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
