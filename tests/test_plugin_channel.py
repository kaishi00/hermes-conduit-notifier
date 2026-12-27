"""Which plugin versions this Hermes installs (dashboard/api/plugin_channel.py, hermes-conduit issue 5289),
against real git checkouts made the way Hermes clones a plugin."""

import contextlib
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants

_api_spec = importlib.util.spec_from_file_location("conduit_plugin_api_channel", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)
channel = api.plugin_channel


def git(where, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          env=env, check=True, capture_output=True, text=True).stdout.strip()


class Host:
    def __init__(self, tmp_path):
        self.origin = tmp_path / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        self.release("0.340.0")
        self.plugin = tmp_path / "home" / "plugins" / "conduit_push"
        self.plugin.parent.mkdir(parents=True)
        self.install()

    def install(self):
        """A fresh copy of main's newest, as Hermes clones it: with none of its history."""
        shutil.rmtree(self.plugin, ignore_errors=True)
        git(self.origin.parent, "clone", "-q", "--depth", "1", f"file://{self.origin}", str(self.plugin))

    def merge(self, text):
        """A change on main that makes no version of its own."""
        (self.origin / "README.md").write_text(text)
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", text)

    def release(self, version, tag=True):
        (self.origin / "plugin.yaml").write_text(f"version: {version}\n")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", f"Plugin {version}")
        if tag:
            git(self.origin, "tag", f"v{version}")

    def nightly(self):
        """Hermes' own update of a plugin: a fast-forward pull of whatever the branch follows."""
        git(self.plugin, "pull", "-q", "--ff-only")
        return self.version

    @property
    def version(self):
        return (self.plugin / "plugin.yaml").read_text().split()[1]

    @property
    def follows(self):
        """What a pull goes to: a ref of the origin's, or "itself"."""
        remote = git(self.plugin, "config", "branch.main.remote")
        return "itself" if remote == "." else git(self.plugin, "config", "branch.main.merge")


@pytest.fixture()
def host(tmp_path, monkeypatch):
    made = Host(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(channel, "_path", lambda: tmp_path / "home" / "plugin-data" / "update-channel.json")
    monkeypatch.setattr(api.core, "_plugin_root", lambda: str(made.plugin))
    monkeypatch.setattr(api.core, "_profile_scope", lambda _profile: contextlib.nullcontext())
    monkeypatch.setattr(api.capabilities, "is_managed", lambda: False)
    monkeypatch.setattr(channel, "_limiter", api.core._MintLimiter(1000, 60.0))
    loaded = set(sys.modules)
    yield made
    # What /capabilities imports by the plugin's folder is this made-up one's.
    for name in set(sys.modules) - loaded:
        if name.startswith("conduit_push_dashboard_package"):
            del sys.modules[name]


@pytest.fixture()
def client(host):
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def pick(client, **body):
    return client.post(f"{BASE}/self/channel", json=body)


def test_on_stable_the_nightly_update_stops_at_that_version(client, host):
    host.release("0.341.0")
    host.release("0.342.0")
    answer = pick(client, channel="stable", version="0.341.0")
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    assert answer.json() == {"ok": True, "update_channel": {"channel": "stable", "version": "0.341.0"}}
    assert host.nightly() == "0.341.0"
    host.release("0.343.0")
    assert host.nightly() == "0.341.0"
    # The next Conduit names its own version, and the nightly update brings that one.
    assert pick(client, channel="stable", version="0.343.0").status_code == 200
    assert host.nightly() == "0.343.0"


def test_a_host_already_past_it_stays_where_it_is(client, host):
    host.release("0.341.0")
    assert host.nightly() == "0.341.0"
    assert pick(client, channel="stable", version="0.340.0").status_code == 200
    host.release("0.342.0")
    assert host.nightly() == "0.341.0"


@pytest.mark.parametrize("past_its_tag", [False, True])
@pytest.mark.parametrize("stable", ["0.341.0", "0.342.0"])
def test_a_fresh_install_past_the_stable_version_is_current_until_a_later_one(client, host, stable, past_its_tag):
    """notifier#2029: the clone has no history, so git can't tell an older tag is behind it."""
    host.release("0.341.0")
    host.release("0.342.0")
    if past_its_tag:
        host.merge("docs")
    host.install()
    assert pick(client, channel="stable", version=stable).json()["update_channel"]["version"] == stable
    assert host.nightly() == "0.342.0"
    host.release("0.343.0")
    assert host.nightly() == "0.342.0"  # held: 0.343.0 isn't a stable one
    channel._apply_at_start()
    assert host.nightly() == "0.342.0"
    with channel.updating_to(stable) as refused:
        assert refused is None and host.nightly() == "0.342.0"
    # The person's edits to it don't change that.
    (host.plugin / "plugin.yaml").write_text("version: 0.342.0\n# mine\n")
    assert host.nightly() == "0.342.0"
    git(host.plugin, "checkout", "-q", "plugin.yaml")
    assert pick(client, channel="stable", version="0.343.0").status_code == 200
    host.release("0.344.0")
    assert host.nightly() == "0.343.0"


def test_a_held_host_goes_to_the_newest_when_asked_and_when_chosen(client, host):
    host.release("0.341.0")
    host.install()
    pick(client, channel="stable", version="0.340.0")
    assert host.follows == "itself"
    host.release("0.342.0")
    with channel.updating_to(None) as refused:
        assert refused is None and host.follows == channel.MAIN and host.nightly() == "0.342.0"
    host.release("0.343.0")
    assert host.nightly() == "0.342.0"
    assert pick(client, channel="latest").status_code == 200
    assert host.follows == channel.MAIN and host.nightly() == "0.343.0"


def test_a_checkout_half_way_to_held_is_put_right(client, host, monkeypatch):
    host.release("0.341.0")
    host.install()
    real = channel._git

    def broken(*args, **kwargs):
        if args[:3] == ("config", "--local", "branch.main.merge") and args[3] == channel.MAIN:
            return subprocess.CompletedProcess(args, 1, "", "no space left")
        return real(*args, **kwargs)

    git(host.plugin, "config", "branch.main.merge", "refs/tags/v0.340.0")
    with monkeypatch.context() as patched:
        patched.setattr(channel, "_git", broken)
        answer = pick(client, channel="stable", version="0.340.0")
        assert answer.status_code == 503 and "no space left" in answer.json()["detail"]
    assert host.follows == "refs/tags/v0.340.0" and channel.chosen()["channel"] is None
    git(host.plugin, "config", "branch.main.remote", ".")  # a host that stopped in between
    assert pick(client, channel="latest").status_code == 200
    assert host.follows == channel.MAIN


def held_past_stable(client, host):
    """A host at 0.341.0 that stays there, with 0.342.0 out."""
    host.release("0.341.0")
    host.install()
    host.release("0.342.0")
    assert pick(client, channel="stable", version="0.340.0").status_code == 200
    assert host.follows == "itself"


@pytest.mark.parametrize("version", ["0.342.0", None])
def test_an_update_whose_settings_cant_be_written_is_refused_and_works_later(client, host, version):
    """hermes-conduit#5482: the held checkout went on following itself, so the pull said it was done."""
    held_past_stable(client, host)
    lock = host.plugin / ".git" / "config.lock"  # what a git that was killed leaves
    lock.touch()
    with channel.updating_to(version) as refused:
        assert refused and "config" in refused
    assert host.follows == "itself" and channel.chosen()["version"] == "0.340.0"
    lock.unlink()
    with channel.updating_to(version) as refused:
        assert refused is None and host.nightly() == "0.342.0"
    assert host.follows == "itself"


@pytest.mark.parametrize("wrote", [False, True])
@pytest.mark.parametrize("fault", [subprocess.TimeoutExpired("git", 10), PermissionError("git")])
@pytest.mark.parametrize("step", ["remote", "merge"])
def test_a_setting_that_never_answers_is_undone(client, host, monkeypatch, step, fault, wrote):
    held_past_stable(client, host)
    real, failed = channel._git, []

    def broken(*args, **kwargs):
        if args[:3] == ("config", "--local", f"branch.main.{step}") and not failed:
            failed.append(args)
            if wrote:  # the setting landed, only its answer didn't
                real(*args, **kwargs)
            raise fault
        return real(*args, **kwargs)

    monkeypatch.setattr(channel, "_git", broken)
    with channel.updating_to("0.342.0") as refused:
        assert refused and failed
        assert host.follows == "itself"
        assert git(host.plugin, "config", "branch.main.merge") == channel.MAIN
    with channel.updating_to("0.342.0") as refused:
        assert refused is None and host.nightly() == "0.342.0"


def test_a_git_that_wont_say_what_the_checkout_follows_refuses_too(client, host, monkeypatch):
    held_past_stable(client, host)

    def silent(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 10)

    with monkeypatch.context() as patched:
        patched.setattr(channel, "_git", silent)
        with channel.updating_to(None) as refused:
            assert refused
    with channel.updating_to(None) as refused:
        assert refused is None and host.nightly() == "0.342.0"


def test_a_choice_that_cant_be_put_back_doesnt_undo_the_update(client, host, monkeypatch):
    pick(client, channel="stable", version="0.340.0")
    host.release("0.341.0")
    lock = host.plugin / ".git" / "config.lock"
    with channel.updating_to("0.341.0") as refused:
        assert refused is None and host.nightly() == "0.341.0"
        lock.touch()
    lock.unlink()
    host.release("0.342.0")
    channel._apply_at_start()  # the restart after the update
    assert host.follows == "itself" and host.nightly() == "0.341.0"


def test_no_other_choice_is_written_while_an_update_sets_its_own(client, host, monkeypatch):
    held_past_stable(client, host)
    real, seen = channel._git, []

    def watched(*args, **kwargs):
        if args[:2] == ("config", "--local") and args[2] != "--get-regexp":
            def other():
                free = channel._lock.acquire(blocking=False)
                if free:
                    channel._lock.release()
                seen.append(free)

            thread = threading.Thread(target=other)
            thread.start()
            thread.join()
        return real(*args, **kwargs)

    monkeypatch.setattr(channel, "_git", watched)
    with channel.updating_to("0.342.0"):
        pass
    assert seen and not any(seen)


@pytest.mark.parametrize("written", ["version: 0.342.0  # note", "version: 0.1.0", "name: conduit_push"])
def test_an_edited_manifest_doesnt_change_what_is_installed(client, host, written):
    """hermes-conduit#5482: the version is the commit's, not what someone typed in the file."""
    host.release("0.341.0")
    host.release("0.342.0")
    host.install()
    (host.plugin / "plugin.yaml").write_text(written + "\n")
    pick(client, channel="stable", version="0.341.0")
    assert host.follows == "itself"
    git(host.plugin, "pull", "-q", "--ff-only")
    assert (host.plugin / "plugin.yaml").read_text() == written + "\n"


def test_a_version_raised_by_hand_doesnt_pass_for_the_stable_one(client, host):
    host.release("0.341.0")
    (host.plugin / "plugin.yaml").write_text("version: 0.999.0\n")
    pick(client, channel="stable", version="0.341.0")
    assert host.follows == "refs/tags/v0.341.0"
    git(host.plugin, "checkout", "-q", "plugin.yaml")
    assert host.nightly() == "0.341.0"


def test_the_checkout_never_follows_main_on_the_way(client, host, monkeypatch):
    """Hermes' nightly pull can come between the two settings."""
    host.release("0.341.0")
    host.install()
    host.release("0.342.0")
    pick(client, channel="stable", version="0.340.0")
    real, seen = channel._git, []

    def watched(*args, **kwargs):
        done = real(*args, **kwargs)
        if args[:2] == ("config", "--local") and args[2] != "--get-regexp":
            seen.append(host.follows)
        return done

    monkeypatch.setattr(channel, "_git", watched)
    pick(client, channel="stable", version="0.342.0")
    assert host.nightly() == "0.342.0"
    channel._apply_at_start()  # reached: it follows itself again
    assert host.follows == "itself" and len(seen) == 4 and channel.MAIN not in seen


def test_a_checkout_of_another_remotes_keeps_it(client, host):
    git(host.plugin, "remote", "rename", "origin", "fork")
    git(host.plugin, "remote", "add", "origin", f"file://{host.origin}")
    assert pick(client, channel="stable", version="0.340.0").status_code == 200
    assert git(host.plugin, "config", "branch.main.remote") == "fork"
    assert host.follows == "refs/tags/v0.340.0"


def test_every_new_version_follows_main_again(client, host):
    pick(client, channel="stable", version="0.340.0")
    host.release("0.341.0")
    assert pick(client, channel="latest").json()["update_channel"] == {"channel": "latest", "version": None}
    assert host.nightly() == "0.341.0" and host.follows == channel.MAIN


def test_an_older_conduit_never_takes_the_stable_version_back(client, host):
    host.release("0.341.0")
    pick(client, channel="stable", version="0.341.0")
    assert pick(client, channel="stable", version="0.340.0").json()["update_channel"]["version"] == "0.341.0"
    assert host.follows == "refs/tags/v0.341.0"


@pytest.mark.parametrize("body, status", [
    ({}, 400), ([], 400), ({"channel": "never"}, 400), ({"channel": "stable"}, 400),
    ({"channel": "stable", "version": "main"}, 400), ({"channel": "stable", "version": "0.340.0 --upload-pack=x"}, 400),
    ({"channel": "stable", "version": "0.999.0"}, 404),
])
def test_a_version_that_isnt_one_changes_nothing(client, host, body, status):
    assert client.post(f"{BASE}/self/channel", json=body).status_code == status
    assert host.follows == channel.MAIN and channel.chosen()["channel"] is None


def test_an_origin_that_cant_be_asked_changes_nothing(client, host):
    host.origin.rename(host.origin.with_name("gone"))
    assert pick(client, channel="stable", version="0.340.0").status_code == 503
    assert host.follows == channel.MAIN and channel.chosen()["channel"] is None


def test_capabilities_say_what_was_chosen(client, host):
    assert client.get(f"{BASE}/capabilities").json()["update_channel"] == {"channel": None, "version": None}
    pick(client, channel="stable", version="0.340.0")
    assert client.get(f"{BASE}/capabilities").json()["update_channel"] == {"channel": "stable", "version": "0.340.0"}


@pytest.mark.parametrize("record", [{"pinned": True}, {"catalog": {"name": "conduit_push"}}])
def test_an_install_hermes_moves_another_way_is_left_alone(client, host, record):
    (host.plugin.parent / ".install-metadata.json").write_text(json.dumps({"conduit_push": record}))
    assert "update_channel" not in client.get(f"{BASE}/capabilities").json()
    assert pick(client, channel="stable", version="0.340.0").status_code == 409
    assert host.follows == channel.MAIN


def test_a_managed_host_and_a_detached_or_copied_plugin_offer_no_choice(client, host, monkeypatch):
    monkeypatch.setattr(api.capabilities, "is_managed", lambda: True)
    assert channel.view() is None
    monkeypatch.setattr(api.capabilities, "is_managed", lambda: False)
    git(host.plugin, "checkout", "-q", "--detach")
    assert channel.view() is None
    (host.plugin / ".git").rename(host.plugin / "git-gone")
    assert channel.view() is None


def test_a_branch_of_the_persons_own_is_left_alone(client, host):
    git(host.plugin, "config", "branch.main.merge", "refs/heads/dev")
    assert pick(client, channel="stable", version="0.340.0").status_code == 409
    assert host.follows == "refs/heads/dev" and channel.chosen()["channel"] is None
    with channel.updating_to(None) as refused:
        assert refused is None and host.follows == "refs/heads/dev"


def test_a_branch_made_from_main_is_the_persons_own_too(client, host):
    git(host.plugin, "checkout", "-q", "-b", "mine", "--track", "origin/main")
    assert "update_channel" not in client.get(f"{BASE}/capabilities").json()
    assert pick(client, channel="stable", version="0.340.0").status_code == 409
    assert git(host.plugin, "config", "branch.mine.merge") == channel.MAIN


def test_a_checkout_that_cant_be_worked_on_changes_nothing(client, host, monkeypatch):
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 1)

    with monkeypatch.context() as patched:
        patched.setattr(channel, "_git", slow)
        assert pick(client, channel="stable", version="0.340.0").status_code == 503
        assert pick(client, channel="latest").status_code == 503
    assert host.follows == channel.MAIN and channel.chosen()["channel"] is None


def test_an_update_goes_to_the_version_it_names_and_the_choice_stands_after(client, host):
    pick(client, channel="stable", version="0.340.0")
    host.release("0.341.0")
    host.release("0.342.0")
    with channel.updating_to("0.341.0") as refused:
        assert refused is None and host.nightly() == "0.341.0"
    assert host.nightly() == "0.341.0"
    # A Conduit that names no version asks for the newest, once.
    with channel.updating_to(None) as refused:
        assert refused is None and host.nightly() == "0.342.0"
    host.release("0.343.0")
    assert host.nightly() == "0.342.0"


def test_an_update_to_a_version_that_isnt_there_says_so(client, host):
    with channel.updating_to("0.999.0") as refused:
        assert "0.999.0" in refused
    assert host.follows == channel.MAIN


def test_a_failed_update_leaves_the_choice_standing(client, host):
    pick(client, channel="stable", version="0.340.0")
    with pytest.raises(RuntimeError), channel.updating_to(None):
        raise RuntimeError("the pull died")
    host.release("0.341.0")
    assert host.nightly() == "0.340.0"


def test_a_reinstall_goes_back_to_what_was_chosen(client, host):
    host.release("0.341.0")
    host.release("0.342.0")
    pick(client, channel="stable", version="0.341.0")
    git(host.plugin, "config", "branch.main.merge", channel.MAIN)  # as a fresh clone has it
    channel._apply_at_start()
    assert host.follows == "refs/tags/v0.341.0" and host.nightly() == "0.341.0"
    # Usually it's a copy of main's newest, past the stable one.
    host.install()
    channel._apply_at_start()
    host.release("0.343.0")
    assert host.nightly() == "0.342.0"


def test_the_update_route_hands_the_version_to_hermes_pull(client, host, monkeypatch):
    host.release("0.341.0")
    host.release("0.342.0")
    asked = {}
    monkeypatch.setattr(api.self_update, "start_self_update",
                        lambda profile, schedule, **kwargs: asked.update(kwargs) or {"id": "1", "step": "downloading"})
    assert client.post(f"{BASE}/self/update?version=0.341.0").status_code == 200
    assert asked == {"force": False, "version": "0.341.0"}
    assert client.post(f"{BASE}/self/update?version=../x").status_code == 400
    asked.clear()
    assert client.post(f"{BASE}/self/update").status_code == 200 and asked == {"force": False}


def test_an_update_started_with_a_version_pulls_that_one(host, monkeypatch, tmp_path):
    host.release("0.341.0")
    host.release("0.342.0")
    pulled = []
    monkeypatch.setattr(api.self_update, "_run_self_update",
                        lambda job, path, pull, *rest, **kwargs: pulled.append(pull()))
    monkeypatch.setattr(api.self_update, "_self_restart_refusal", lambda update=False: None)
    monkeypatch.setattr(api.self_update, "_self_update_limiter", api.core._MintLimiter(10, 60.0))

    def hermes():
        return {"ok": True, "version": host.nightly()}

    for version, expected in (("0.341.0", {"ok": True, "version": "0.341.0"}), (None, {"ok": True, "version": "0.342.0"})):
        api.self_update._self_update_thread = None
        path = tmp_path / f"job-{version}.json"
        api.self_update.start_self_update(None, lambda *_: None, version=version, path=path, steps=(hermes, lambda: 0))
        api.self_update._self_update_thread.join(20)
        assert pulled.pop() == expected
