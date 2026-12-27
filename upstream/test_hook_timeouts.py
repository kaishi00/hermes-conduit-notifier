"""A rule Hermes gave up on isn't asked again, and one a reload took away still is (hook_gap.py, notifier#2005)."""
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT_S, SLOW_S = 1.0, 3.0
PLUGIN = """
import json, os, threading, time
from . import hook_gap
seen, active, lock = os.environ["SEEN"], [0], threading.Lock()
def rule(name, answer):
    def asked(**kwargs):
        with lock:
            active[0] += 1
            with open(seen, "a") as out:
                out.write(json.dumps([name, kwargs.get("tool_call_id"), active[0]]) + "\\n")
        time.sleep(float(os.environ.get("SLOW", "0")))
        with lock:
            active[0] -= 1
        return answer
    return hook_gap.held(asked)
def register(ctx):
    time.sleep(float(os.environ.get("LOADING", "0")))
    assert hook_gap.install(ctx, lambda **kwargs: {"action": "block", "message": "gone"}, lambda **kwargs: "unchecked", {})
    ctx.register_hook("pre_tool_call", rule("pre_tool_call", {"action": "block", "message": "no"}))
    ctx.register_hook("pre_llm_call", rule("pre_llm_call", {"context": "note"}))
    ctx.register_hook("transform_tool_result", rule("transform_tool_result", "filtered"))
"""
PROBE = """
import json, os, threading, time
from hermes_cli.plugins import get_plugin_manager
manager = get_plugin_manager()
manager.discover_and_load(force=True)
def call(name, number):
    began = time.monotonic()
    results = manager.invoke_hook(name, tool_name="x", args={}, result="raw", session_id="s", turn_id=f"t-{number}",
                                  tool_call_id=f"{name}-{number}")
    return [name, number, results, time.monotonic() - began]
names = ("pre_tool_call", "pre_llm_call", "transform_tool_result")
if os.environ.get("RELOADS"):
    os.environ["LOADING"] = "1"
    out = []
    for name in names:
        reload = threading.Thread(target=manager.discover_and_load, kwargs={"force": True})
        reload.start()
        while manager._hooks.get(name):
            time.sleep(0.001)
        out.append(call(name, 0))
        reload.join()
else:
    out = [call(name, number) for name in names for number in range(3)]
print("ANSWERS" + json.dumps(out))
"""


def _run(tmp_path: Path, **env: str) -> tuple[list, list]:
    home, seen = tmp_path / "home", tmp_path / "seen"
    folder = home / "plugins" / "gate"
    folder.mkdir(parents=True)
    (folder / "plugin.yaml").write_text("name: gate\nversion: 1.0.0\ndescription: gate\n")
    (folder / "__init__.py").write_text(PLUGIN)
    for name in ("hook_gap.py", "on_duty.py"):
        shutil.copy(ROOT / name, folder / name)
    (home / "config.yaml").write_text(f"plugins:\n  enabled: [gate]\n  hook_callback_timeout: {TIMEOUT_S}\n")
    seen.touch()
    out = subprocess.run([sys.executable, "-c", PROBE], capture_output=True, text=True, timeout=300, cwd=home, env={
        "HERMES_HOME": str(home), "HOME": str(home), "PATH": "/usr/bin:/bin", "NO_COLOR": "1", "SEEN": str(seen), **env})
    assert out.returncode == 0, out.stderr[-4000:]
    answers = next(line for line in out.stdout.splitlines() if line.startswith("ANSWERS"))
    return json.loads(answers.removeprefix("ANSWERS")), [json.loads(line) for line in seen.read_text().splitlines()]


def test_a_rule_that_took_too_long_isnt_run_again_for_every_call(tmp_path: Any) -> None:
    answers, asked = _run(tmp_path, SLOW=str(SLOW_S))
    for name, number, results, took in answers:
        if name == "pre_llm_call" and number:
            # Another turn's start: asked, once.
            assert results == [{"context": "note"}], answers
            continue
        # The first is given up on after the timeout; the ones after it aren't asked, and wait for nothing.
        assert took < SLOW_S - 0.5, answers
        if name == "pre_tool_call":
            assert [result["action"] for result in results] == ["block"] and results[0]["message"] != "no", answers
        else:
            assert results == ([] if name == "pre_llm_call" else ["unchecked"]), answers
    # The one Hermes gave up on had been asked: it isn't asked a second time.
    assert [entry[1] for entry in asked] == ["pre_tool_call-0", "pre_llm_call-0", "pre_llm_call-1", "pre_llm_call-2",
                                          "transform_tool_result-0"], asked


def test_a_rule_a_reload_took_away_is_still_asked(tmp_path: Any) -> None:
    answers, asked = _run(tmp_path, RELOADS="1")
    assert [results for _name, _number, results, _took in answers] == [
        [{"action": "block", "message": "no"}], [{"context": "note"}], ["filtered"]], answers
    assert [entry[1] for entry in asked] == ["pre_tool_call-0", "pre_llm_call-0", "transform_tool_result-0"], asked
