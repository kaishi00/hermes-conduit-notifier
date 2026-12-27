"""Hermes' own plugin update keeps to the version Conduit named (dashboard/api/plugin_channel.py).

Hermes updates a plugin installed from git with a pull of whatever its branch
follows, in a copy it then publishes, both when asked and on its nightly tick.
Stable versions only rests on that: the branch follows a version's tag. This
installs a plugin from a repository as Hermes does and runs both updates. A
host newer than its stable version is current, not a failed update (notifier
#2029).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

from conftest import ROOT

PROBE = r"""
import importlib.util, json, subprocess, sys
from pathlib import Path
from hermes_cli.plugins_cmd import dashboard_install_plugin, dashboard_update_user_plugin
root, origin, home, answer = (Path(arg) for arg in sys.argv[1:5])

def release(version):
    (origin / "plugin.yaml").write_text(f"name: conduit_push\nversion: {version}\ndescription: probe\n")
    (origin / "__init__.py").write_text("def register(ctx):\n    pass\n")
    for args in (["add", "-A"], ["commit", "-qm", f"Plugin {version}"], ["tag", f"v{version}"]):
        subprocess.run(["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True)

release("0.340.0")
found = {"installed": dashboard_install_plugin(f"file://{origin}", force=False, enable=False).get("ok")}
spec = importlib.util.spec_from_file_location("conduit_channel_probe_api", root / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)
plugin = home / "plugins" / "conduit_push"
api.core._plugin_root = lambda: str(plugin)
channel = api.plugin_channel
version = lambda: (plugin / "plugin.yaml").read_text().split("version: ")[1].split()[0]
update = lambda: dashboard_update_user_plugin("conduit_push")

for number in ("0.341.0", "0.342.0"):
    release(number)
found["offered"] = channel.view()
found["chosen"] = channel.choose({"channel": "stable", "version": "0.341.0"})
found["asked"] = [update().get("ok"), version()]
found["again"] = [update().get("unchanged"), version()]
try:
    from hermes_cli.plugins_auto_update import update_all_unattended
except ImportError:
    found["nightly"] = None
else:
    found["nightly"] = [[row["status"] for row in update_all_unattended()["results"]], version()]
with channel.updating_to("0.342.0") as refused:
    found["named"] = [refused, update().get("ok"), version()]
release("0.343.0")
found["held"] = [update().get("unchanged"), version()]
channel.choose({"channel": "latest"})
found["latest"] = [update().get("ok"), version()]


def nightly():
    try:
        from hermes_cli.plugins_auto_update import update_all_unattended
    except ImportError:
        return None
    return [[row["status"] for row in update_all_unattended()["results"]], version()]


# A fresh install of main's newest, then Conduit names ``stable``.
def fresh(stable):
    dashboard_install_plugin(f"file://{origin}", force=True, enable=False)
    channel.choose({"channel": "latest"})  # or the later stable version chosen before stands
    channel.choose({"channel": "stable", "version": stable})
    asked = update()
    return [asked.get("ok"), asked.get("unchanged"), asked.get("error"), version()]


for number, stable in (("0.344.0", "0.343.0"), ("0.345.0", "0.345.0")):
    release(number)
    subprocess.run(["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "-q", "--allow-empty", "-m", "docs"], check=True)
    found[f"newer than {stable}"] = fresh(stable)
    release(number + "1")
    found[f"nightly past {stable}"] = nightly()
    found[f"asked past {stable}"] = [update().get("unchanged"), version()]
channel.choose({"channel": "stable", "version": "0.345.01"})
found["next stable"] = [update().get("ok"), version()]


# As /self/update does it: a refusal, or what Hermes' update answered; and the commit's version after it.
def asked_for(target):
    with channel.updating_to(target) as refused:
        said = {"ok": False} if refused else update()
    commit = subprocess.run(["git", "-C", str(plugin), "show", "HEAD:plugin.yaml"], capture_output=True, text=True).stdout
    return [said.get("ok"), said.get("unchanged"), commit.split("version: ")[1].split()[0]]


release("0.346.0")
lock = plugin / ".git" / "config.lock"  # what a git that was killed leaves
lock.touch()
found["locked"] = asked_for("0.346.0")
lock.unlink()
found["unlocked"] = asked_for("0.346.0")
manifest = plugin / "plugin.yaml"
manifest.write_text(manifest.read_text().replace("version: 0.346.0", "version: 0.346.0  # note"))
channel.choose({"channel": "stable", "version": "0.346.0"})
found["note"] = asked_for("0.346.0")
subprocess.run(["git", "-C", str(plugin), "checkout", "-q", "plugin.yaml"], check=True)
release("0.347.0")
manifest.write_text(manifest.read_text().replace("version: 0.346.0", "version: 0.999.0"))
found["raised"] = asked_for("0.347.0")
answer.write_text(json.dumps(found))
"""


def test_hermes_update_keeps_to_the_version_conduit_named(tmp_path):
    origin, home, answer = tmp_path / "origin", tmp_path / "home", tmp_path / "answer.json"
    (home / "plugins").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    env = {**os.environ, "HERMES_HOME": str(home), "NO_COLOR": "1"}
    out = subprocess.run([sys.executable, "-c", PROBE, str(ROOT), str(origin), str(home), str(answer)],
                         env=env, capture_output=True, text=True, timeout=300, cwd=home)
    assert out.returncode == 0, out.stderr[-4000:]
    found = json.loads(answer.read_text())
    assert found["installed"] and found["offered"] == {"channel": None, "version": None}, found
    assert found["chosen"] == {"channel": "stable", "version": "0.341.0"}
    assert found["asked"] == [True, "0.341.0"], found
    assert found["again"] == [True, "0.341.0"], found
    assert found["nightly"] in (None, [["current"], "0.341.0"]), found
    assert found["named"] == [None, True, "0.342.0"], found
    assert found["held"] == [True, "0.342.0"], found
    assert found["latest"] == [True, "0.343.0"], found
    for stable, installed in (("0.343.0", "0.344.0"), ("0.345.0", "0.345.0")):
        assert found[f"newer than {stable}"] == [True, True, None, installed], found
        assert found[f"nightly past {stable}"] in (None, [["current"], installed]), found
        assert found[f"asked past {stable}"] == [True, installed], found
    assert found["next stable"] == [True, "0.345.01"], found
    # hermes-conduit#5482: never done at the old version, and the next try works.
    assert found["locked"] == [False, None, "0.345.01"], found
    assert found["unlocked"][::2] == [True, "0.346.0"], found
    assert found["note"] == [True, True, "0.346.0"], found
    assert found["raised"][::2] == [True, "0.347.0"], found
