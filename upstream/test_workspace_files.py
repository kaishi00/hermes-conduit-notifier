"""The Folder tab's routes on a real dashboard (hermes-conduit#1389): Hermes'
own file rules reach them (its secret files stay out), and a change lands in
the folder the request named, on the profile it named."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

from conftest import ROOT, _hermes_bin

# Hermes' own SshWorkspaceFs under the plugin's SshWorkspace, with only the SSH
# hop replaced: commands run in this machine's sh, as the remote shell would.
SSH_PROBE = r"""
import importlib.util, json, subprocess, sys
from hermes_cli.ssh_workspace_fs import SshWorkspaceFs

class LocalTransport:
    def __init__(self, cwd):
        self.cwd = cwd
        self._remote_home = cwd
        self.timeout = 30

    def execute(self, command, *, cwd=None, stdin_data=None, timeout=None):
        done = subprocess.run(["sh", "-c", command], input=stdin_data, capture_output=True, text=True,
                              cwd=cwd or self.cwd, timeout=timeout or 30)
        return {"output": done.stdout + done.stderr, "returncode": done.returncode}

plugin, root = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("conduit_workspace_files", plugin + "/workspace_files.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
remote = module.SshWorkspace(SshWorkspaceFs(LocalTransport(root)))
# A relative path, so the adapter's own normalize joins it to the cwd.
listing = remote.list_dir(root, "docs/..")
print(json.dumps([entry["name"] for entry in listing["entries"]]))
"""


def _tree(tmp_path):
    root = tmp_path / "workspace"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "guide.md").write_text("# Guide\nGrouping videos by topic\n")
    (root / ".env").write_text("SECRET=1\n")
    (root / "auth.json").write_text("{}\n")
    return root


def test_listing_leaves_out_hermes_secret_files(dashboard, tmp_path):
    root = _tree(tmp_path)
    status, body = dashboard.get("workspace/list", root=str(root))
    assert status == 200, body
    assert [entry["name"] for entry in body["entries"]] == ["docs"], body


def test_search_finds_a_line_and_no_secret(dashboard, tmp_path):
    root = _tree(tmp_path)
    status, body = dashboard.get("workspace/search", root=str(root), q="grouping")
    assert status == 200, body
    assert [m["path"] for m in body["matches"]] == [str((root / "docs" / "guide.md").resolve())], body
    status, body = dashboard.get("workspace/search", root=str(root), q="SECRET")
    assert status == 200 and body["matches"] == [], body


def test_changes_land_in_the_named_folder_on_a_secondary_profile(dashboard, tmp_path):
    root = _tree(tmp_path)
    data = base64.b64encode(b"hello").decode()
    status, body = dashboard.request("POST", "workspace/upload", profile="second",
                                     body={"root": str(root), "path": str(root / "docs"), "name": "hi.txt",
                                           "data": data})
    assert status == 200, body
    assert (root / "docs" / "hi.txt").read_bytes() == b"hello"
    status, body = dashboard.request("POST", "workspace/delete", profile="second",
                                     body={"root": str(root), "path": str(tmp_path)})
    assert status == 403, body
    assert tmp_path.exists()


def test_an_ssh_profile_lists_its_folder_through_hermes_own_adapter(tmp_path):
    # The plugin's tests use fake adapters; this one is Hermes' (hermes_cli.ssh_workspace_fs),
    # so a change to the methods SshWorkspace calls fails here, not on a user's Folder tab.
    root = _tree(tmp_path)
    python = Path(_hermes_bin()).resolve().parent / "python"
    env = {**os.environ, "HERMES_HOME": str(tmp_path / "home"), "NO_COLOR": "1"}
    out = subprocess.run([str(python), "-c", SSH_PROBE, str(ROOT), str(root)], env=env, capture_output=True,
                         text=True, timeout=180, cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-4000:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) == ["docs"], out.stdout
