"""What a hook has to call while Hermes loads its plugins again (hook_gap.py)."""
import json
import subprocess
import sys
from typing import Any

PLUGIN = """
import json, os
def register(ctx):
    with open(os.environ["SEEN"], "a") as seen:
        seen.write(json.dumps(ctx._manager.has_hook("pre_tool_call")) + "\\n")
    ctx.register_hook("pre_tool_call", lambda **kwargs: {"action": "block", "message": "no"})
"""
PROBE = """
from hermes_cli.plugins import get_plugin_manager
manager = get_plugin_manager()
manager.discover_and_load(force=True)
assert manager.invoke_hook("pre_tool_call", tool_name="x", args={})
manager.discover_and_load(force=True)
"""


def test_hermes_asks_a_plugins_rules_while_it_loads_again(tmp_path: Any, known_failure: Any) -> None:
    home, seen = tmp_path / "home", tmp_path / "seen"
    folder = home / "plugins" / "gate"
    folder.mkdir(parents=True)
    (folder / "plugin.yaml").write_text("name: gate\nversion: 1.0.0\ndescription: gate\n")
    (folder / "__init__.py").write_text(PLUGIN)
    (home / "config.yaml").write_text("plugins:\n  enabled: [gate]\n")
    out = subprocess.run([sys.executable, "-c", PROBE], capture_output=True, text=True, timeout=300, cwd=home, env={
        "HERMES_HOME": str(home), "PATH": "/usr/bin:/bin", "NO_COLOR": "1", "SEEN": str(seen)})
    assert out.returncode == 0, out.stderr[-4000:]
    held = [json.loads(line) for line in seen.read_text().splitlines()]
    assert len(held) >= 2 and held[0] is False, held
    known_failure(held[-1], "no rule to ask during a reload", f"pre_tool_call registered as each load began: {held}")
