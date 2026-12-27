"""Cards written in a reply's ``ui`` block (card_markup, POST /boards/ui)."""

import contextlib
import gc
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import time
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
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


card_markup = _load("conduit_push.card_markup", ROOT / "card_markup.py")
tool = _load("conduit_push.show_tool", ROOT / "show_tool.py")

BAGELS = """<Card title="Bagels" live="bagels">
  <State servings={4} unit="g" />
  <Script>
function derive(s) { return { flour: 125 * s.servings }; }
function reset() { return { servings: 4 }; }
  </Script>
  <Text role="heading">For {servings} people</Text>
  <Slider bind="servings" min={1} max={24} label="Servings" />
  <Row>
    <Metric label="Flour" value={`${flour} ${unit}`} start="500 g" />
    <Metric label="Bagels" value={servings} />
  </Row>
  <Button on="reset">Reset</Button>
  <Button action="send" primary target={`Scale to ${servings}`}>Send</Button>
</Card>
"""


def _card(markup, final=True):
    problems = []
    return card_markup.compile_card(markup, final, problems), problems


def _items(card):
    return [item for section in card["sections"] for item in section["items"]]


def test_a_block_compiles_to_the_card_conduit_show_would_draw():
    card, problems = _card(BAGELS)
    assert problems == []
    assert card["type"] == "composed" and card["title"] == "Bagels" and card["live"] == "bagels"
    assert card["state"] == [{"name": "servings", "number": 4}, {"name": "unit", "text": "g"}]
    assert "function reset()" in card["code"]
    heading, slider, flour, bagels, reset, send = _items(card)
    assert heading == {"kind": "text", "role": "heading", "text": "For 4 people",
                       "bind": [{"to": "text", "expr": "`For ${servings} people`"}]}
    assert slider == {"kind": "field", "input": "slider", "id": "servings", "label": "Servings", "value": "4",
                      "min": 1, "max": 24, "bind": [{"to": "value", "expr": "servings"}]}
    assert flour["value"] == "500 g" and flour["bind"] == [{"to": "value", "expr": "`${flour} ${unit}`"}]
    assert bagels["value"] == "4"
    assert reset == {"kind": "button", "label": "Reset", "action": "run", "on": "reset"}
    assert send["target"] == "Scale to 4" and send["style"] == "primary"
    assert [section["layout"] for section in card["sections"]] == ["column", "row", "column"]
    # It is already normalized: checking it again changes nothing.
    assert tool.card_schema.normalize_cards([card]) == [card]
    assert "Flour: **500 g**" in card_markup.markdown(card)


def test_the_runtime_runs_the_compiled_card():
    card, _ = _card(BAGELS)
    script = ("require(process.argv[1]); const c = ConduitCardRuntime.createCard(JSON.parse(process.argv[2]));"
              "const a = c.render(); const b = c.dispatch({path: 'sections.0.items.1', value: '10'});"
              "console.log(JSON.stringify([a, b]))")
    done = subprocess.run(["node", "-e", script, str(ROOT / "cards" / "runtime.js"), json.dumps(card)],
                          capture_output=True, text=True, check=True, timeout=30)
    first, moved = json.loads(done.stdout)
    assert first["errors"] == [] and moved["errors"] == []
    assert _items(first["card"])[2]["value"] == "500 g"
    assert _items(moved["card"])[2]["value"] == "1250 g" and _items(moved["card"])[0]["text"] == "For 10 people"


def test_a_card_grows_as_its_tags_close():
    """Every prefix of the markup draws, never less than the one before, and
    keeps each element where it was."""
    seen = []
    for end in range(len(BAGELS) + 1):
        card, problems = _card(BAGELS[:end], final=False)
        assert problems == []
        places = [(s, i, item["kind"]) for s, section in enumerate(card["sections"] if card else [])
                  for i, item in enumerate(section["items"])]
        assert places[:len(seen)] == seen
        seen = places
    assert len(seen) == 6


@pytest.mark.parametrize("markup", [
    '<Column><Input label="Name" /><Row><Text>More</Text></Row><Text>a</Text></Column>',
    '<Row><Input label="Name" /><Column><Text>a</Text><Text>b</Text></Column><Text>c</Text></Row>',
    '<Tabs><Tab label="A"><Input label="Name" /><Grid><Badge>x</Badge></Grid><Text>a</Text></Tab><Tab label="B">'
    '<Text>b</Text></Tab></Tabs>',
    '<Column more>' + "<Text>x</Text>" * 8 + '<Row><Text>y</Text></Row></Column>',
    '<Grid columns={2}>' + '<Badge>x</Badge>' * 8 + '<Column><Text>y</Text></Column><Badge>z</Badge></Grid>',
])
def test_an_element_never_moves_as_its_box_grows(markup):
    seen = {}
    for end in range(len(markup) + 1):
        card, _ = _card(markup[:end], final=False)
        now = {(s, i): item for s, section in enumerate(card["sections"] if card else [])
               for i, item in enumerate(section["items"])}
        assert {place: now.get(place) for place in seen} == seen
        seen = now
    assert _card(markup)[1] == []


def test_a_whole_card_is_the_same_as_it_was_while_written():
    assert _card(BAGELS, final=False)[0] == _card(BAGELS)[0]
    # A row still being written shows what it has; half an element waits.
    row = BAGELS[:BAGELS.index("<Metric label=\"Bagels\"") + 20]
    assert [item["kind"] for item in _items(_card(row, final=False)[0])] == ["text", "field", "metric"]


def test_boxes_nest_and_long_ones_go_on_in_the_next_section():
    card, problems = _card("".join(f"<Text>{n}</Text>" for n in range(8)))
    assert problems == [] and [len(section["items"]) for section in card["sections"]] == [6, 2]
    card, _ = _card("<Grid columns={4}>" + "".join(f'<Metric label="m" value="{n}" />' for n in range(8)) + "</Grid>")
    assert [len(section["items"]) for section in card["sections"]] == [4, 4]
    assert all(section["layout"] == "grid" and section["columns"] == 4 for section in card["sections"])
    card, problems = _card('<Tabs><Tab label="One"><Text>a</Text><Row><Badge>b</Badge></Row></Tab>'
                           '<Tab label="Two"><Text>c</Text></Tab></Tabs>')
    assert problems == []
    tabs, one, row, two = card["sections"]
    assert tabs["layout"] == "tabs" and one["label"] == "One" and two["label"] == "Two"
    assert one["in"] == two["in"] == tabs["id"] and row["in"] == one["id"]
    assert [item["text"] for item in one["items"]] == ["a"]


def test_what_a_card_may_not_do_is_left_out_and_said():
    card, problems = _card('<State q="x" />\n<Text>Hi</Text>\n<Image src="http://a.example/b.png" />\n'
                           '<Image src={`https://a.example/${q}`} />\n<Input label="Password" />\n'
                           '<Button action="open" target={`https://a.example/${q}`}>Go</Button>\n'
                           '<Button action="open" target="javascript:alert(1)">Run</Button>\n'
                           '<Button action="send" target="/reset">Send</Button>\n<Video src="x" />')
    assert _items(card) == [{"kind": "text", "text": "Hi"}]
    for line, said in ((3, "https link"), (4, "https link"), (5, "password"), (6, "follow"), (7, "not a link"),
                       (8, "plain message"), (9, "no such tag")):
        assert any(problem.startswith(f"line {line},") and said in problem for problem in problems), (line, problems)


def test_a_send_never_starts_as_a_placeholder():
    card, problems = _card('<State n={2} /><Script>function derive(s) { return { d: s.n * 2 } }</Script><Text>Hi</Text>'
                           '<Button action="send" target={`Make ${d}`}>Send</Button>')
    assert [item["kind"] for item in _items(card)] == ["text"] and any("needs start" in problem for problem in problems)
    card, problems = _card('<State n={2} /><Script>function derive(s) { return { d: s.n * 2 } }</Script><Text>{d}</Text>'
                           '<Button action="send" target={`Make ${d}`} start="Make 4">Send</Button>')
    assert problems == [] and _items(card)[1]["target"] == "Make 4" and _items(card)[0]["text"] == "\u2026"


def test_loose_ways_models_write_it_still_draw():
    card, problems = _card('<Card title=\'Trip\'>\n<!-- note --> {/* note */}\n<state days={[1, 2]} on={true} />\n'
                           '<Script>function reset() { return { on: false } }</Script>\n'
                           '<Column><h2>Trip &amp; plan</h2><Toggle bind={on} label="On" onChange={reset}></Toggle>\n'
                           '<Select options={["g", \'oz\']} label="Unit" value="oz" />\n<Divider>\n'
                           '<Button onClick={() => reset()}>Reset</Button></Column></Card>')
    assert problems == []
    heading, toggle, unit, divider, button = _items(card)
    assert heading["text"] == "Trip & plan" and toggle["value"] == "on" and toggle["on"] == "reset"
    assert unit["options"] == ["g", "oz"] and unit["value"] == "oz" and unit["id"] == "unit"
    assert divider == {"kind": "divider"} and button["on"] == "reset"


def test_braces_in_strings_and_templates_are_read_whole():
    card, problems = _card('<State n={1} /><Metric label="A" value={n > 0 ? "}" : `${"{"}`} start="}" />')
    assert problems == [] and _items(card)[0]["bind"][0]["expr"] == 'n > 0 ? "}" : `${"{"}`'


@pytest.mark.parametrize("markup", ["", "   ", "just words <", "<Card>", "<", "<Card title=", None, 4, "{", "</Row>",
                                    "x" * (card_markup.MAX_MARKUP + 1)])
def test_nothing_to_draw_is_none_or_words(markup):
    card, _ = _card(markup)
    assert card is None or _items(card)[0]["kind"] == "text"


@pytest.mark.parametrize("piece", ["{", "<Row>", "a={", '<Text a="', "{/**//**/", "`${", "<Text>{a}", "</Row>", "<!--", "{(/[", "{/ "])
def test_hostile_markup_reads_in_a_moment(piece):
    markup = "<Text>a</Text>" + piece * ((card_markup.MAX_MARKUP - 20) // len(piece)) + "x}"
    # The reader's own work alone: not a busy machine's, not other threads', and not a garbage collection of what
    # earlier tests left, which its first objects can set off. Its own garbage counts.
    gc.freeze()
    try:
        began = time.thread_time()
        _card(markup)
        took = time.thread_time() - began
    finally:
        gc.unfreeze()
    assert took < 2


def test_a_brace_in_a_regular_expression_is_read_whole():
    card, problems = _card('<State t="a}" /><Text>{t.replace(/[/}]/g, "")}</Text><Metric value={(4 / 2) + "}" } start="2}" />')
    assert problems == []
    assert [item["bind"][0]["expr"] for item in _items(card)] == ['t.replace(/[/}]/g, "")', '(4 / 2) + "}"']


def test_a_slash_after_an_increment_divides():
    card, problems = _card("<State n={4} /><Text>{n++ / 2}</Text><Text>after</Text>")
    assert len(_items(card)) == 2 and not any("ends inside" in line for line in problems)


def test_the_blocks_of_a_reply():
    reply = "Here:\n\n```ui\n<Text>a</Text>\n```\n\n````md\n```ui\nexample\n```\n````\n\n~~~UI\n<Text>b</Text>"
    first, second = card_markup.blocks(reply)
    assert first.markup == "<Text>a</Text>\n" and first.closed and reply[first.start:first.end].startswith("```ui")
    assert second.markup == "<Text>b</Text>" and not second.closed
    assert card_markup.blocks("```python\nui\n```") == [] and card_markup.blocks(None) == []


def test_hermes_hears_once_what_was_left_out():
    bad = {"role": "assistant", "content": "Here:\n```ui\n<Text>Hi</Text>\n<Video />\n```"}
    note = card_markup.problems_note([{"role": "user", "content": "hi"}, bad, {"role": "user", "content": "ok"}])
    assert note.startswith("[Conduit: part of the ui block") and "line 2, <Video>" in note
    assert card_markup.problems_note([bad, {"role": "assistant", "content": "Fine."}]) is None
    assert card_markup.problems_note([{"role": "assistant", "content": f"```ui\n{BAGELS}```"}]) is None
    assert card_markup.problems_note(None) is None


def test_the_rule_s_own_example_draws_whole():
    [block] = card_markup.blocks(tool.UI_RULE)
    card, problems = _card(block.markup)
    assert problems == [] and len(_items(card)) == 5


# --- The route ------------------------------------------------------------------

_spec = importlib.util.spec_from_file_location("conduit_plugin_api_card_markup", ROOT / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)


@pytest.fixture()
def http(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_profile_scope", lambda profile: contextlib.nullcontext())
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_the_route_compiles_each_block(http):
    answer = http.post(f"{BASE}/boards/ui", json={"blocks": [{"markup": BAGELS, "final": True},
                                                            {"markup": "<Text>Hi</Text><Te"}, {"markup": "<Te"}]})
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    whole, part, none = answer.json()["cards"]
    assert whole["card"] == _card(BAGELS)[0] and whole["markdown"].startswith("### Bagels")
    assert _items(part["card"]) == [{"kind": "text", "text": "Hi"}] and none is None


def test_the_route_refuses_what_isnt_blocks(http):
    for body in ({}, [1], {"blocks": []}, {"blocks": [{"markup": 1}]}, {"blocks": [{"markup": ""}] * 13}):
        assert http.post(f"{BASE}/boards/ui", json=body).status_code == 400


def test_a_template_written_as_words_starts_with_its_values():
    card, problems = _card('<State n={4} /><Text>{`For ${n} people`}</Text>')
    assert problems == [] and _items(card)[0]["text"] == "For 4 people"


def test_a_target_never_drops_a_tap_button():
    card, problems = _card('<State n={4} /><Text>a</Text><Button action="tap" target={`Do ${n + 1}`}>Do it</Button>')
    button = _items(card)[-1]
    assert button["action"] == "tap" and button["label"] == "Do it" and "target" not in button
    assert len(problems) == 1 and "no target" in problems[0]
