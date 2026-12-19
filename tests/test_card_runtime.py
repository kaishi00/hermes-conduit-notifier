"""cards/runtime.js: the card runtime both Conduits run, tested with Node.

The JavaScript tests are in tests/js/card_runtime.test.mjs; this runs them
with ``node --test`` so the plugin suite covers them. Without Node they skip.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node isn't installed")
def test_card_runtime() -> None:
    out = subprocess.run(["node", "--test", str(ROOT / "tests" / "js" / "card_runtime.test.mjs")],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stdout[-6000:] + out.stderr[-2000:]
