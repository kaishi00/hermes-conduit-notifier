"""Every tool the plugin registers reads whole in Tool Search's catalog.

Hermes defers plugin tools behind its Tool Search bridge. The model then sees
one catalog line per tool, its description's first sentence cut at a fixed
length (tools/tool_search_catalog.py), and decides from that line alone
whether the tool can do what it's asked. A line cut short, or a first
sentence that doesn't name what the tool does, and the model says it can't
(hermes-conduit#177: "I can't place a phone call from here", with
conduit_call_user in the catalog). So each tool's first sentence leads with
what it does and fits Hermes' cap. This checks the cap with Hermes' own code;
what the sentence says is for review.

Some descriptions change with the new way of working (Edit Bot > Work), so it's
checked both off and on. The bot's own choice is written each time, and HOME is
a scratch folder: what the host running this chose never decides.

Run in a child process with a scratch HERMES_HOME holding a copy of the
plugin, so loading it touches no real profile.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from conftest import COPY_IGNORE, PLUGIN, ROOT

# The toolsets the plugin registers its tools in.
TOOLSETS = ["conduit", "conduit_rooms"]

PROBE = r"""
import json, sys
from hermes_cli.plugins import discover_plugins
discover_plugins(force=True)
from tools.registry import registry
from tools.tool_search_catalog import _short_desc
try:  # Hermes 1.0.6+: the uncut first sentence has its own helper, and _short_desc takes no cap.
    from tools.tool_search_catalog import _first_sentence
except ImportError:
    def _first_sentence(description):
        return _short_desc(description, max_chars=1_000_000)

ours = []
for entry in registry.get_all_entries():
    if entry.toolset not in json.loads(sys.argv[1]):
        continue
    description = entry.schema.get("description") or ""
    # The whole first sentence, uncut, to tell a cut line by, whatever marks it.
    ours.append({"name": entry.name, "line": _short_desc(description),
                 "sentence": " ".join(_first_sentence(description).split()), "description": description})
print(json.dumps(sorted(ours, key=lambda tool: tool["name"])))
"""


def _catalog(tmp_path: Path, managed: str) -> list:
    home = tmp_path / "home"
    shutil.copytree(ROOT, home / "plugins" / PLUGIN, ignore=COPY_IGNORE)
    (home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": [PLUGIN]}}))
    (home / "conduit").mkdir()
    (home / "conduit" / "passive-v1").write_text(managed + "\n")
    env = {"HERMES_HOME": str(home), "HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "NO_COLOR": "1"}
    out = subprocess.run([sys.executable, "-c", PROBE, json.dumps(TOOLSETS)], env=env, capture_output=True, text=True,
                         timeout=180, cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("managed", ["off", "on"])
def test_every_tool_reads_whole_in_the_tool_search_catalog(tmp_path: Path, managed: str) -> None:
    tools = _catalog(tmp_path, managed)
    # The switch took: only with it on may a workstream ask and tell by itself, which both say.
    told = {tool["name"]: tool["description"] for tool in tools}
    assert ("owner workstreams may use work_ask" in told["work_ask"]) == (managed == "on")
    assert ("Owner workers:" in told["work_tell"]) == (managed == "on")
    # Every tool plugin.yaml says the plugin provides registered (a broken
    # load, or one tool that fails to register, lists fewer).
    provided = set(yaml.safe_load((ROOT / "plugin.yaml").read_text())["provides_tools"])
    assert {tool["name"] for tool in tools} == provided
    empty = [tool["name"] for tool in tools if not tool["line"].strip()]
    assert not empty, f"These tools have no description for the catalog: {empty}"
    cut = [f"{tool['name']}: {tool['line']}" for tool in tools if tool["line"] != tool["sentence"]]
    assert not cut, ("These tools' first sentences are cut in Tool Search's catalog; lead each with what the tool "
                     "does, within Hermes' cap:\n" + "\n".join(cut))
