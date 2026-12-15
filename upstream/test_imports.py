"""Every Hermes name the plugin imports still exists (contract.yml ``imports``).

Run in a child process with a scratch HERMES_HOME, so importing Hermes
touches no real profile. An optional import is one the plugin guards with a
try; it still fails here, because a missing one quietly turns a feature off.
A name tried from several modules of one package (where Hermes moved it), or
from both homes of a module contract.yml's ``moved_modules`` lists, or from a
module of the package such a module moved to, needs only one.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

CONTRACT = Path(__file__).resolve().parent / "contract.yml"

PROBE = r"""
import importlib, json, sys

def has(module, name):
    try:
        mod = importlib.import_module(module)
    except Exception:
        return False
    if name == "*" or hasattr(mod, name):
        return True
    try:
        importlib.import_module(f"{module}.{name}")
        return True
    except Exception:
        return False

moved = json.loads(sys.argv[2])

# Where a name lives now: a moved module's old home names its new one.
def home(module, name):
    full = module if name == "*" else f"{module}.{name}"
    for old, new in moved.items():
        if full == old or full.startswith(old + "."):
            return new + full[len(old):]
    for new in moved.values():
        if full == new or full.startswith(new + "."):
            return full
    return None

missing, alternatives, links = [], {}, {}
for module, kinds in json.loads(sys.argv[1]).items():
    for name in kinds.get("required", []):
        if not has(module, name):
            missing.append(f"{module}.{name}" if name != "*" else module)
    for name in kinds.get("optional", []):
        # Alternatives share a name and a top-level package (tools.approval and
        # tools.approval_context), so unrelated same-named imports stay apart.
        # A moved module's two homes (moved_modules) are alternatives too.
        moved_to = home(module, name)
        key = (f"moved {moved_to}" if moved_to else f"{name} {module.split('.')[0]}" if name != "*"
               else f"* {module}")
        alternatives.setdefault(key, []).append((module, name))
        # A name that later moved again inside its module's new package
        # (speech.voice.live to speech.voice.live_policy) joins that package's tries.
        if moved_to and name != "*":
            links.setdefault(key, set()).add(f"{name} {moved_to.split('.')[0]}")
for key, others in links.items():
    for other in others:
        if other != key and key in alternatives:
            alternatives[key] += alternatives.pop(other, [])
# An optional name the plugin tries from several modules (an old and a new
# home) is there when any of them has it.
for key, pairs in alternatives.items():
    if not any(has(m, n) for m, n in pairs):
        missing.append(" or ".join(f"{m}.{n}" if n != "*" else m for m, n in pairs) + " (optional)")
print(json.dumps(sorted(missing)))
"""


def _missing(tmp_path: Path) -> list:
    contract = yaml.safe_load(CONTRACT.read_text()) or {}
    imports, moved = contract.get("imports") or {}, contract.get("moved_modules") or {}
    env = {"HERMES_HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "NO_COLOR": "1"}
    out = subprocess.run([sys.executable, "-c", PROBE, json.dumps(imports), json.dumps(moved)], env=env,
                         capture_output=True,
                         text=True, timeout=300, cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_hermes_names_the_plugin_imports_exist(tmp_path, known_failure):
    missing = _missing(tmp_path)
    known_failure(not missing, "missing " + ", ".join(missing) if missing else "", "\n".join(missing))
