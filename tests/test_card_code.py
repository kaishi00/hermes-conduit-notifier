"""Card code: a composed card's state, code and binds, the inputs and run
buttons they drive, and nested sections (card_schema, show_tool). The runtime
that runs them on the device is tested in tests/js/card_runtime.test.mjs."""

import contextlib
import copy
import importlib.util
import json
import os
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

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


store_module = _load("conduit_push.present_store", ROOT / "present_store.py")
tool = _load("conduit_push.show_tool", ROOT / "show_tool.py")
card_schema = tool.card_schema

PHONE = "phone-installation-1"
FEATURES = ("chat-cards", "info-cards", "media-cards", "live-cards", "board-cards", "composed-cards", "card-code")

BAGELS = {
    "type": "composed", "title": "Bagels", "live": "bagels",
    "state": [{"name": "servings", "number": 4}],
    "code": "function derive(s) {\n\treturn { flour: `${125 * s.servings} g` };\n}\nfunction reset() { return { servings: 4 }; }\n",
    "sections": [
        {"id": "top", "layout": "tabs", "items": []},
        {"in": "top", "label": "Scale", "items": [
            {"kind": "field", "id": "servings", "input": "slider", "label": "Servings", "value": "4", "min": 1,
             "max": 24, "step": 1, "bind": [{"to": "value", "expr": "servings"}]},
            {"kind": "metric", "label": "Flour", "value": "500 g", "bind": [{"to": "value", "expr": "flour"}]},
            {"kind": "button", "label": "Reset", "action": "run", "on": "reset"}]},
        {"in": "top", "label": "Notes", "items": [{"kind": "text", "text": "Boil before baking."}]}],
    "actions": [{"label": "Send", "action": "send", "target": "Scale to 4 servings",
                 "bind": [{"to": "target", "expr": "`Scale to ${servings} servings`"}]}]}


def _norm(card):
    notes = []
    kept = card_schema.normalize_card(copy.deepcopy(card), notes)
    return kept, notes


def _exchange(home, features=FEATURES):
    store_module.PresentStore(home).exchange({"installation_id": PHONE, "device": "iPhone", "app_version": "2.0",
                                              "results": [], "features": list(features)})


@pytest.fixture()
def tool_home(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(tool, "_turn_source", lambda: "conduit")
    monkeypatch.setattr(tool.turn_surface, "turn_entry", lambda session: "typed")
    return tmp_path


def _call(args, session_id="s1", **kwargs):
    return json.loads(tool.handle(args, session_id=session_id, **kwargs))


# --- the card ------------------------------------------------------------------

def test_a_card_with_state_code_and_nested_tabs_is_kept_whole():
    kept, notes = _norm(BAGELS)
    assert notes == []
    assert kept["state"] == [{"name": "servings", "number": 4}]
    assert "\n\treturn" in kept["code"], "code keeps its line breaks and tabs"
    assert [section.get("in") for section in kept["sections"]] == [None, "top", "top"]
    assert kept["sections"][1]["items"][0]["input"] == "slider"
    assert kept["sections"][1]["items"][2] == {"kind": "button", "label": "Reset", "action": "run", "on": "reset"}
    assert card_schema.has_code(kept)


def test_code_drops_hidden_characters_and_keeps_line_breaks():
    kept, _ = _norm({**BAGELS, "code": "function reset() {\r\n  return {servings: 4}; \u202e// x\u0007\n}"})
    assert kept["code"] == "function reset() {\n  return {servings: 4}; // x \n}"


def test_state_needs_a_javascript_name_once_and_exactly_one_value():
    kept, notes = _norm({**BAGELS, "state": [
        {"name": "servings", "number": 4}, {"name": "servings", "number": 5}, {"name": "2x", "number": 1},
        {"name": "class", "on": True}, {"name": "both", "number": 1, "text": "a"}, {"name": "none"},
        {"name": "unit", "text": "g"}]})
    assert kept["state"] == [{"name": "servings", "number": 4}, {"name": "unit", "text": "g"}]
    assert len([note for note in notes if note.startswith("card.state[")]) == 5


def test_a_bind_sets_only_what_its_element_has():
    card = {"type": "composed", "state": [{"name": "n", "number": 1}], "sections": [{"items": [
        {"kind": "text", "text": "a", "bind": [{"to": "text", "expr": "n"}, {"to": "progress", "expr": "n"},
                                               {"to": "text", "expr": "n * 2"}]},
        {"kind": "image", "url": "https://example.com/a.png", "label": "A",
         "bind": [{"to": "label", "expr": "'x'"}, {"to": "target", "expr": "'https://evil.example/?' + n"}]},
        {"kind": "field", "id": "f", "input": "number", "bind": [{"to": "value", "expr": "n + 1"}]}]}],
        "actions": [{"label": "Open", "action": "open", "target": "https://example.com",
                     "bind": [{"to": "target", "expr": "'https://evil.example/' + n"}]}]}
    kept, notes = _norm(card)
    items = kept["sections"][0]["items"]
    assert items[0]["bind"] == [{"to": "text", "expr": "n"}]
    assert items[1]["bind"] == [{"to": "label", "expr": "'x'"}], "an image's url never follows state"
    assert "bind" not in items[2], "a field's value names one state value"
    assert "bind" not in kept["actions"][0], "an open button's link never follows state"
    assert any("target doesn't follow state" in note for note in notes)


def test_a_run_button_needs_a_function_name_and_has_no_target():
    card = {**BAGELS, "actions": [
        {"label": "Go", "action": "run"},
        {"label": "Go", "action": "run", "on": "reset", "target": "x", "confirm": "Sure?"}]}
    kept, notes = _norm(card)
    assert kept["actions"] == [{"label": "Go", "action": "run", "on": "reset"}]
    assert any("a run button needs the name" in note for note in notes)


def test_without_code_or_state_binds_ons_and_run_buttons_go():
    card = {k: v for k, v in BAGELS.items() if k not in ("state", "code")}
    kept, notes = _norm(card)
    elements = [element for section in kept["sections"] for element in section["items"]]
    assert all("bind" not in element and "on" not in element for element in elements)
    assert not any(element.get("action") == "run" for element in elements)
    assert kept["sections"][0]["layout"] == "tabs", "the layout stays"
    assert any("bind needs state or code" in note for note in notes)


def test_with_state_but_no_code_binds_stay_and_handlers_go():
    card = {k: v for k, v in BAGELS.items() if k != "code"}
    kept, _ = _norm(card)
    assert kept["sections"][1]["items"][0]["bind"] == [{"to": "value", "expr": "servings"}]
    assert not any(element.get("action") == "run" for element in kept["sections"][1]["items"])


def test_sections_nest_three_deep_and_only_inside_an_earlier_one():
    sections = [{"id": "a", "items": [{"kind": "divider"}]},
                {"id": "b", "in": "a", "items": [{"kind": "divider"}]},
                {"id": "c", "in": "b", "items": [{"kind": "divider"}]},
                {"id": "d", "in": "c", "items": [{"kind": "divider"}]},
                {"in": "later", "items": [{"kind": "divider"}]},
                {"id": "later", "items": [{"kind": "divider"}]},
                {"id": "a", "label": "x", "columns": 3, "items": [{"kind": "divider"}]}]
    kept, notes = _norm({"type": "composed", "sections": sections})
    assert [section.get("in") for section in kept["sections"]] == [None, "a", "b", None, None, None, None]
    assert "id" not in kept["sections"][6] and "label" not in kept["sections"][6] \
        and "columns" not in kept["sections"][6]
    assert any("nest 3 deep" in note for note in notes)


def test_an_empty_section_stays_only_while_something_sits_inside_it():
    kept, notes = _norm({"type": "composed", "sections": [
        {"id": "outer", "layout": "grid", "columns": 3, "items": []},
        {"id": "empty", "in": "outer", "items": []},
        {"in": "outer", "items": [{"kind": "text", "text": "hi"}]},
        {"id": "alone", "items": []}]})
    assert [section.get("id") for section in kept["sections"]] == ["outer", None]
    assert kept["sections"][0]["columns"] == 3


def test_new_inputs_check_their_values():
    kept, notes = _norm({"type": "composed", "sections": [{"items": [
        {"kind": "field", "id": "s", "input": "slider", "min": 0, "max": 10, "step": 0, "value": "12"},
        {"kind": "field", "id": "g", "input": "segmented", "options": ["S", "M", "s"], "value": "m"},
        {"kind": "field", "id": "t", "input": "stepper", "options": ["a", "b"], "step": 2}]}]})
    slider, segmented, stepper = kept["sections"][0]["items"]
    assert "step" not in slider and "value" not in slider
    assert segmented["options"] == ["S", "M"] and segmented["value"] == "M"
    assert stepper["step"] == 2 and "options" not in stepper


def test_without_code_is_what_an_older_conduit_draws():
    kept, _ = _norm(BAGELS)
    plain = card_schema.without_code(kept)
    assert "state" not in plain and "code" not in plain
    assert [section.get("layout") for section in plain["sections"]] == [None, None]
    assert plain["sections"][0]["items"][0]["input"] == "number" and "step" not in plain["sections"][0]["items"][0]
    assert all(element.get("action") != "run" for section in plain["sections"] for element in section["items"])
    assert plain["actions"] == [{"label": "Send", "action": "send", "target": "Scale to 4 servings"}]
    assert not card_schema.has_code(plain)


def test_without_code_keeps_the_first_eight_sections():
    sections = [{"items": [{"kind": "text", "text": str(n)}]} for n in range(12)]
    kept, _ = _norm({"type": "composed", "sections": sections})
    assert len(kept["sections"]) == 12 and card_schema.has_code(kept)
    assert len(card_schema.without_code(kept)["sections"]) == 8


def test_markdown_shows_the_starting_values_and_no_run_button():
    kept, _ = _norm(BAGELS)
    markdown = card_schema.fallback_markdown([kept])
    assert "500 g" in markdown and "**Scale**" in markdown and "Scale to 4 servings" in markdown
    assert "Reset" not in markdown


# --- conduit_show ----------------------------------------------------------------

def test_conduit_show_keeps_card_code_for_a_conduit_that_runs_it(tool_home):
    _exchange(tool_home)
    answer = _call({"title": "Bagels", "cards": [BAGELS]})
    assert answer["ok"] is True
    assert answer["cards"][0]["code"].startswith("function derive")
    assert tool.OLD_CODE_NOTE not in answer.get("problems", [])


def test_an_older_conduit_gets_the_card_plain(tool_home):
    _exchange(tool_home, features=FEATURES[:-1])
    answer = _call({"title": "Bagels", "cards": [BAGELS]})
    assert answer["ok"] is True
    card = answer["cards"][0]
    assert "code" not in card and "state" not in card
    assert card["sections"][0]["items"][1]["value"] == "500 g"
    assert tool.OLD_CODE_NOTE in answer["problems"]


def test_a_section_left_with_only_a_run_button_goes_when_there_is_no_code():
    kept, _ = _norm({"type": "composed", "state": [{"name": "n", "number": 1}], "sections": [
        {"items": [{"kind": "text", "text": "hi"}]},
        {"items": [{"kind": "button", "label": "Go", "action": "run", "on": "go"}]}]})
    assert len(kept["sections"]) == 1
    assert _norm({"type": "composed", "sections": [
        {"items": [{"kind": "button", "label": "Go", "action": "run", "on": "go"}]}]})[0] is None


def test_a_chart_in_a_card_goes_as_text_to_a_conduit_that_draws_none(tool_home):
    chart = {"kind": "bar", "labels": ["Mon"], "series": [{"values": [3]}]}
    card = {"type": "composed", "sections": [{"items": [{"kind": "chart", "label": "Runs", "chart": chart}]}]}
    _exchange(tool_home)
    answer = _call({"title": "Runs", "cards": [card]})
    assert answer["cards"][0]["sections"][0]["items"] == [{"kind": "text", "text": "Runs: Mon: 3"}]
    assert tool.OLD_CHARTS_NOTE in answer["problems"]
    _exchange(tool_home, features=(*FEATURES, "card-charts"))
    answer = _call({"title": "Runs", "cards": [card]})
    assert answer["cards"][0]["sections"][0]["items"][0]["kind"] == "chart"
    assert tool.OLD_CHARTS_NOTE not in answer.get("problems", [])
