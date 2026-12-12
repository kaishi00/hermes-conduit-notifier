"""This host's default for bot workstreams (notifier#1251): every bot that never picked a setting runs
it, new profiles included, and `hermes conduit-push work on|off --default` / `--all` set it."""
import argparse
import importlib.util
import os
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


work_store = _load("conduit_push.work_store", ROOT / "work_store.py")
cli = _load("conduit_push.cli", ROOT / "cli.py")


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A root home with two profiles; the CLI runs as the ``nahida`` profile."""
    monkeypatch.delattr(sys.modules["hermes_constants"], "get_default_hermes_root", raising=False)
    monkeypatch.setattr(work_store, "_host_default_cache", {})
    for name in ("nahida", "zhongli"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: tmp_path / "profiles" / "nahida")
    return tmp_path


def _work(*argv):
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    return cli.dispatch(parser.parse_args(["work", *argv]))


def test_without_a_host_default_bots_run_workstreams(host):
    assert work_store.host_default_policy(host) is None
    assert work_store.default_policy(host / "profiles" / "zhongli") == work_store.DEFAULT_POLICY == "lookups"


def test_off_by_default_reaches_every_bot_that_never_picked_new_ones_too(host, capsys):
    zhongli = host / "profiles" / "zhongli"
    work_store.Store(zhongli).set_policy("open")  # zhongli's own pick
    assert _work("off", "--default") == 0
    assert "default for bot workstreams: off" in capsys.readouterr().out
    assert (host / work_store.HOST_DEFAULTS_FILE).is_file(), "kept in the root home, beside every profile"
    assert work_store.default_policy(host / "profiles" / "nahida") == "off"
    (host / "profiles" / "furina").mkdir()
    assert work_store.default_policy(host / "profiles" / "furina") == "off", "a profile made later"
    assert work_store.Store(host / "profiles" / "furina").policy() == "off", "a registry that never picked"
    assert work_store.Store(zhongli).policy() == "open", "a bot's own pick still wins"
    assert not work_store.exists(host / "profiles" / "nahida"), "nothing written into a profile"
    assert _work("status") == 0 and "off (this host's default)" in capsys.readouterr().out


def test_all_sets_every_bots_own_setting_too(host, capsys):
    zhongli = host / "profiles" / "zhongli"
    work_store.Store(zhongli).set_policy("open")
    assert _work("off", "--all") == 0
    assert "zhongli" in capsys.readouterr().out
    assert work_store.Store(zhongli).policy() == "off" and work_store.host_default_policy(host) == "off"
    assert _work("on", "--all", "--policy", "strict") == 0
    assert work_store.Store(zhongli).policy() == "strict" and work_store.default_policy(host) == "strict"


def test_on_keeps_a_host_default_thats_already_on(host):
    assert _work("on", "--default", "--policy", "strict") == 0
    assert _work("on", "--default") == 0
    assert work_store.host_default_policy(host) == "strict", "on doesn't loosen strict to lookups"
    assert _work("off", "--default") == 0 and _work("on", "--default") == 0
    assert work_store.host_default_policy(host) == work_store.DEFAULT_POLICY


def test_per_bot_options_are_refused_with_the_host_default(host, capsys):
    assert _work("on", "--default", "--max-running", "2") == 2
    assert "Nothing changed" in capsys.readouterr().out
    assert work_store.host_default_policy(host) is None


def test_a_value_this_version_doesnt_know_holds_bots_to_strict(host):
    (host / work_store.HOST_DEFAULTS_FILE).write_text('{"workstreams": "someday"}')
    assert work_store.default_policy(host / "profiles" / "nahida") == "strict"
    (host / work_store.HOST_DEFAULTS_FILE).write_text("not json")
    work_store._host_default_cache.clear()
    assert work_store.default_policy(host) == work_store.DEFAULT_POLICY


def test_the_host_default_is_read_once_in_a_while_not_on_every_tool_call(host, monkeypatch):
    """A bot with no registry asks for it on each tool call (#1437's review)."""
    reads = []
    real = pathlib.Path.read_text
    monkeypatch.setattr(pathlib.Path, "read_text", lambda self, *a, **k: (
        reads.append(self.name) if self.name == work_store.HOST_DEFAULTS_FILE else None) or real(self, *a, **k))
    for _ in range(5):
        assert work_store.default_policy(host / "profiles" / "nahida") == work_store.DEFAULT_POLICY
    assert reads == [work_store.HOST_DEFAULTS_FILE], "a missing file is remembered too"
    work_store.set_host_default_policy(host, "off")
    assert work_store.default_policy(host / "profiles" / "zhongli") == "off", "this process's change shows at once"


def test_another_processs_change_shows_once_the_read_is_two_seconds_old(host, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(work_store.time, "monotonic", lambda: clock[0])
    nahida = host / "profiles" / "nahida"
    assert work_store.default_policy(nahida) == work_store.DEFAULT_POLICY  # no file yet, remembered
    (host / work_store.HOST_DEFAULTS_FILE).write_text('{"workstreams": "off"}')  # another process
    clock[0] += 1.9
    assert work_store.default_policy(nahida) == work_store.DEFAULT_POLICY, "still the read it kept"
    clock[0] += 0.2
    assert work_store.default_policy(nahida) == "off", "a file made later shows once that read expires"
    (host / work_store.HOST_DEFAULTS_FILE).write_text('{"workstreams": "open"}')
    clock[0] += 1.0
    assert work_store.default_policy(nahida) == "off"
    clock[0] += 1.5
    assert work_store.default_policy(nahida) == "open"


def test_a_read_that_fails_is_tried_again_next_time(host, monkeypatch):
    (host / work_store.HOST_DEFAULTS_FILE).write_text('{"workstreams": "off"}')
    real = pathlib.Path.read_text
    fail = [True]

    def read_text(self, *a, **k):
        if self.name == work_store.HOST_DEFAULTS_FILE and fail[0]:
            raise PermissionError("busy")
        return real(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    assert work_store.default_policy(host) == work_store.DEFAULT_POLICY
    fail[0] = False
    assert work_store.default_policy(host) == "off", "the failed read wasn't kept"


def test_set_host_default_preserves_other_keys_mode_and_reraises_read_errors(host, monkeypatch):
    import json
    import stat
    import threading

    defaults_file = host / work_store.HOST_DEFAULTS_FILE
    defaults_file.write_text(json.dumps({"other_setting": "keep_me", "workstreams": "lookups"}))
    real_read_text = pathlib.Path.read_text

    def fail_read(self, *a, **k):
        if self.name == work_store.HOST_DEFAULTS_FILE:
            raise PermissionError("transient lock")
        return real_read_text(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_text", fail_read)
    with pytest.raises(PermissionError):
        work_store.set_host_default_policy(host, "off")
    monkeypatch.setattr(pathlib.Path, "read_text", real_read_text)
    assert json.loads(defaults_file.read_text()) == {"other_setting": "keep_me", "workstreams": "lookups"}

    # Successful write preserves sibling keys and sets 0o600 permissions.
    work_store.set_host_default_policy(host, "off")
    assert json.loads(defaults_file.read_text()) == {"other_setting": "keep_me", "workstreams": "off"}
    assert stat.S_IMODE(defaults_file.stat().st_mode) == 0o600

    # Concurrent writers serialize cleanly without corrupting the file.
    errors = []

    def writer(policy):
        try:
            for _ in range(10):
                work_store.set_host_default_policy(host, policy)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(p,)) for p in ("off", "strict", "open", "lookups")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    saved = json.loads(defaults_file.read_text())
    assert saved["other_setting"] == "keep_me" and saved["workstreams"] in work_store.POLICIES


def test_work_store_schema_cache_indexes_and_permissions(tmp_path, monkeypatch):
    import sqlite3
    import stat

    monkeypatch.setattr(work_store, "_schema_ready", {})
    store = work_store.Store(tmp_path)
    ddl_calls = []
    real_add_columns = work_store._add_columns

    def spy_add_columns(con):
        ddl_calls.append(True)
        return real_add_columns(con)

    monkeypatch.setattr(work_store, "_add_columns", spy_add_columns)
    store.set_meta("k1", "v1")
    store.set_meta("k2", "v2")
    store.set_meta("k3", "v3")
    assert len(ddl_calls) == 1, "schema init should run once per (realpath, st_ino)"
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    with sqlite3.connect(store.path) as con:
        indexes = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    for expected in ("work_open_status", "outbox_pending", "outbox_ref_kind", "events_at", "proposals_status"):
        assert expected in indexes, f"missing secondary index {expected}"
