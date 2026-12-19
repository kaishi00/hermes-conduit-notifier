"""cards/runtime.js: the card runtime both Conduits run, tested with Node.

The JavaScript tests are in tests/js/card_runtime.test.mjs; this runs them
with ``node --test`` so the plugin suite covers them. Without Node they skip.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import card_schema

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node isn't installed")
def test_card_runtime() -> None:
    out = subprocess.run(["node", "--test", str(ROOT / "tests" / "js" / "card_runtime.test.mjs")],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stdout[-6000:] + out.stderr[-2000:]



_DRAW = """
const fs = require("fs"), vm = require("vm");
const box = {}; vm.createContext(box);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), box);
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const card = box.ConduitCardRuntime.createCard(input.card);
const answers = [card.render()].concat(input.events.map((event) => card.dispatch(event)));
process.stdout.write(JSON.stringify(answers));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node isn't installed")
def test_a_drawn_card_passes_the_host_check_whole() -> None:
    """What the runtime answers goes through the same rules as any card, so
    nothing it keeps (a run button, a field's on, a tab's parent) may fall
    out there and shift the paths the next event names."""
    [card] = card_schema.normalize_cards([{
        "type": "composed",
        "state": [{"name": "n", "number": 1}],
        "code": "function add(s) { return { n: s.n + 1 }; }\nfunction moved(s, v) { return {}; }",
        "sections": [
            {"id": "tabs", "layout": "tabs", "items": []},
            {"in": "tabs", "label": "One", "items": [
                {"kind": "metric", "label": "N", "value": "1", "bind": [{"to": "value", "expr": "n"}]},
                {"kind": "button", "label": "Add", "action": "run", "on": "add"},
                {"kind": "field", "id": "f", "input": "slider", "min": 0, "max": 9, "on": "moved"},
            ]},
        ],
        "actions": [{"label": "Add", "action": "run", "on": "add"}],
    }])
    events = [{"path": "sections.1.items.1"}, {"path": "sections.1.items.2", "value": "7"}, {"path": "actions.0"}]
    out = subprocess.run(["node", "-e", _DRAW, str(ROOT / "cards" / "runtime.js")],
                         input=json.dumps({"card": card, "events": events}),
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    answers = json.loads(out.stdout)
    assert [answer["state"]["n"] for answer in answers] == [1, 2, 2, 3]
    assert all(answer["errors"] == [] for answer in answers)
    drawn = answers[-1]["card"]
    assert drawn["sections"][1]["items"][0]["value"] == "3"
    assert drawn["sections"][1]["items"][2]["value"] == "7"
    assert card_schema.normalize_cards([drawn]) == [drawn]
