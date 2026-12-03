"""A bot's Tools switches show the toolsets its runtime gives it
(dashboard/api/bot_toolsets.py, desktop issue 1110).

Hermes' ``profiles.describe`` marks a toolset on only when the profile's
saved ``platform_toolsets.cli`` names it, so ``[hermes-cli, connections]``
reads as Connections alone, while the runtime expands ``hermes-cli``.

``test_hermes_describes_a_bundle_as_its_toolsets`` asks Hermes alone: a known
failure until ``_describe_toolsets`` reads the runtime's set, when the wrapper
gets another look. The other test puts the plugin's wrapper on the real server
and asks ``profiles.describe`` the way the bot editors do. Each runs in a
child with a scratch HERMES_HOME, like test_session_route.py.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

from conftest import ROOT

PROBE = r"""
import importlib.util, json, sys
from tui_gateway import server
try:  # v0.23.6 moved it into tools/toolsets.py
    from tools.toolsets import _get_platform_tools
except ImportError:
    from hermes_cli.tools_config import _get_platform_tools
from hermes_cli.config import load_config
from hermes_cli import tools_config
from hermes_cli.tools_config import _get_effective_configurable_toolsets, _toolset_allowed_for_platform

if sys.argv[1] == "plugin":
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_toolsets", sys.argv[3])
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    installed = api.bot_toolsets.ensure_installed()
else:
    installed = False
answer = server._methods["profiles.describe"]("1", {"name": "default"})
rows = answer["result"]["toolsets"]
runtime = sorted(_get_platform_tools(load_config(), "cli", include_default_mcp_servers=False))
configurable = sorted(name for name, _, _ in _get_effective_configurable_toolsets()
                      if _toolset_allowed_for_platform(name, "cli"))
open(sys.argv[2], "w").write(json.dumps({
    "installed": installed, "pinned": answer["result"].get("toolsets_pinned"),
    "on": sorted(r["name"] for r in rows if r.get("enabled")), "names": [r["name"] for r in rows], "runtime": runtime,
    "configurable": configurable, "config_only": sorted(getattr(tools_config, "_CONFIG_ONLY_TOOLSETS", ()) or ())}))
"""


def _probe(tmp_path: Any, mode: str) -> dict:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("platform_toolsets:\n  cli: [hermes-cli, connections]\n")
    env = {"HERMES_HOME": str(home), "PATH": "/usr/bin:/bin", "NO_COLOR": "1"}
    answer = tmp_path / "answer.json"
    out = subprocess.run([sys.executable, "-c", PROBE, mode, str(answer), str(ROOT / "dashboard" / "plugin_api.py")],
                         env=env, capture_output=True, text=True, timeout=300, cwd=home)
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(answer.read_text())


def _shown_runtime(found: dict) -> list:
    """The runtime's toolsets the editor lists (it lists no MCP servers or platform-native extras)."""
    return sorted(set(found["runtime"]) & set(found["names"]))


def test_hermes_describes_a_bundle_as_its_toolsets(tmp_path: Any, known_failure: Any) -> None:
    found = _probe(tmp_path, "hermes")
    assert found["pinned"] is True
    known_failure(found["on"] == _shown_runtime(found), "only the named toolsets on",
                  f"describe shows {found['on']} on, the runtime gives {_shown_runtime(found)}")


def test_the_plugin_describes_what_the_runtime_gives(tmp_path: Any) -> None:
    found = _probe(tmp_path, "plugin")
    assert found["installed"] is True
    assert "connections" in found["on"] and len(found["on"]) > 1
    assert found["on"] == _shown_runtime(found)
    # Every configurable toolset the runtime gives is listed and on, one Hermes hid included.
    expected = sorted(set(found["runtime"]) & set(found["configurable"]) - set(found["config_only"]))
    assert set(expected) <= set(found["on"]), sorted(set(expected) - set(found["on"]))
    # Each toolset once.
    assert len(found["names"]) == len(set(found["names"]))
