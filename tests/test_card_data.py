"""A card's values filled from a tool's answer (card_data)."""

import json
import sys
import threading
import time
import types

import pytest

from test_card_markup import BASE, _card, _items, api, card_markup, http, tool  # noqa: F401 — http is a fixture

data = card_markup.card_data
SEARCH = '<Data name="top" tool="web_search" args={{query: "bagels", limit: 3}} path="data.web[0].title" start="Looking" />'


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(data, "_running", set())
    monkeypatch.setattr(data, "_memory", {})
    return tmp_path


def _wait():
    for thread in threading.enumerate():
        if thread.name == "conduit-card-data":
            thread.join(5)


def _answers(monkeypatch, answer, module=data):
    asked = []

    def run(name, args, **rules):
        asked.append((name, args, rules))
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)

    monkeypatch.setattr(module.tool_dispatch, "run", run)
    return asked


def test_a_card_draws_at_its_start_and_is_filled_when_the_answer_is_here(home, http, monkeypatch):
    module = api.core._plugin_package_module("card_data")
    monkeypatch.setattr(module, "get_hermes_home", lambda: home)
    asked = _answers(monkeypatch, {"data": {"web": [{"title": "Best bagels"}]}}, module)
    markup = f"<Card>{SEARCH}<Metric label=\"Top\" value={{top}} /></Card>"
    ask = lambda: http.post(f"{BASE}/boards/ui", json={"blocks": [{"markup": markup, "final": True}]}).json()["cards"][0]
    first = ask()
    assert first["waiting"] is True and first["filled"] == ["top"]
    assert first["card"]["state"] == [{"name": "top", "text": "Looking"}]
    _wait()
    then = ask()
    assert "waiting" not in then and then["filled"] == ["top"]
    assert then["card"]["state"] == [{"name": "top", "text": "Best bagels"}]
    assert _items(then["card"])[0]["value"] == "Best bagels" and "Best bagels" in then["markdown"]
    assert asked == [("web_search", {"query": "bagels", "limit": 3}, {"own_rules": False})], "asked once, and kept"


def test_reading_a_card_asks_nothing(monkeypatch):
    asked = _answers(monkeypatch, {})
    card, problems = _card(SEARCH + "<Text>{top}</Text>")
    assert card["state"] == [{"name": "top", "text": "Looking"}] and problems == [] and asked == []


def test_only_what_changes_nothing_can_be_asked():
    assert data.refusal("web_search", {"query": "x"}) is None
    assert data.refusal("conduit_calendar", {"action": "events"}) is None
    assert "action" in data.refusal("conduit_calendar", {"action": "add_event"})
    assert "action" in data.refusal("conduit_health", {})
    for refused in ("terminal", "conduit_location", "cronjob", "tool_call", ""):
        assert data.refusal(refused, {"action": "now"})
    assert "longer" in data.refusal("web_search", {"query": "x" * data.MAX_ARGS})


def test_a_map_call_never_reads_where_the_user_is(monkeypatch):
    monkeypatch.setattr(data.pulse_tools, "maps_uses_where", lambda args: args.get("near") == "me")
    assert "where the user is" in data.refusal("conduit_maps", {"action": "search", "near": "me"})
    assert data.refusal("conduit_maps", {"action": "search", "near": "Boston"}) is None


def test_an_mcp_tool_its_server_marks_read_only_can_be_asked(monkeypatch):
    core = types.ModuleType("tools.mcp_tool")
    core._mcp_tool_server_names = {"mcp__weather__now": "weather", "mcp__weather__set": "weather", "mcp__weather__odd": "weather"}
    core._tool_read_only_hints = {"weather-key": {"now": True, "set": False, "odd": "yes"}}
    schema = types.ModuleType("tools.mcp_tool_schema")
    schema.mcp_prefixed_tool_name = lambda server, name: f"mcp__{server}__{name}"
    scope = types.ModuleType("tools.mcp_tool_scope")
    scope._resolve_server_key = lambda server: f"{server}-key"
    package = types.ModuleType("tools")
    package.mcp_tool = core
    for name, module in (("tools", package), ("tools.mcp_tool", core), ("tools.mcp_tool_schema", schema),
                         ("tools.mcp_tool_scope", scope)):
        monkeypatch.setitem(sys.modules, name, module)
    assert data.refusal("mcp__weather__now", {}) is None
    for refused in ("mcp__weather__set", "mcp__weather__odd", "mcp__other__now"):
        assert "read-only" in data.refusal(refused, {})


def test_args_are_written_out():
    for args, read in (('{{city: "Boston", days: [1, 2], "in": {deep: null, on: true}}}',
                        {"city": "Boston", "days": [1, 2], "in": {"deep": None, "on": True}}),
                       ("{{}}", {}), ("{{city: 'O\\'Hare',}}", {"city": "O'Hare"})):
        assert card_markup._object(args[1:-1]) == read
    for worked_out in ("{city}", "{city: q}", "{...all}", "{a: 1 + 1}", "{a: `x${q}`}", "[1]", "{a: 1", "{a 1}"):
        assert card_markup._object(worked_out) is None, worked_out
    card, problems = _card('<State q="x" /><Data name="top" tool="web_search" args={{query: q}} start="-" /><Text>{top}</Text>')
    assert card["state"][1] == {"name": "top", "text": "-"}
    assert len(problems) == 1 and "written out" in problems[0], "what the user types never goes into a call"


def test_a_value_is_found_where_the_model_saw_it():
    answer = {"current": {"temp": "72.0"}, "hours": [{"temp": 1}, {"temp": 2.5}], "open": True}
    assert data.find(answer, "current.temp", "number") == 72
    assert data.find(answer, "hours[1].temp", "text") == "2.5"
    assert data.find(answer, "hours[].temp", "numbers") == [1, 2.5]
    assert data.find(answer, "open", "on") is True
    for path, kind in (("hours[9].temp", "number"), ("nope", "text"), ("open", "number"), ("current", "text"),
                       ("current..temp]", "number"), ("hours[].nope", "numbers")):
        assert data.find(answer, path, kind) is None, path
    assert data.find({"result": json.dumps(answer)}, "current.temp", "number") == 72, "an MCP tool's text"
    assert data.find({"result": "x", "structuredContent": answer}, "open", "on") is True
    assert data.find({"result": "72"}, "", "number") == 72


def test_what_went_wrong_is_told_at_the_next_turn(monkeypatch):
    _answers(monkeypatch, {"data": {"web": []}})
    data.wanted("web_search", {"query": "bagels", "limit": 3})
    _wait()
    note = card_markup.problems_note([{"role": "assistant", "content": f"```ui\n{SEARCH}<Text>{{top}}</Text>\n```"}])
    assert "data.web[0].title" in note and "stays as it starts" in note


def test_a_call_that_failed_isnt_run_again_for_a_while(home, monkeypatch):
    asked = _answers(monkeypatch, {"error": "no key"})
    args = {"query": "bagels"}
    assert data.wanted("web_search", args).waiting
    _wait()
    assert data.wanted("web_search", args) == data.Answer(error="no key") and len(asked) == 1
    asked = _answers(monkeypatch, RuntimeError("boom"))
    monkeypatch.setattr(data, "FAILED_S", 0.0)
    assert data.wanted("web_search", args).waiting
    _wait()
    assert len(asked) == 1 and not data._running


def test_the_phones_own_data_is_never_written_down(home, monkeypatch):
    asked = _answers(monkeypatch, {"events": 3})
    args = {"action": "events"}
    data.wanted("conduit_calendar", args)
    _wait()
    assert data.kept("conduit_calendar", args) == data.Answer({"events": 3})
    assert not list(home.rglob("*.json"))
    now = time.time()
    monkeypatch.setattr(data.time, "time", lambda: now + data.PRIVATE_S + 1)
    assert data.wanted("conduit_calendar", args).waiting, "read again after a while"
    _wait()
    assert len(asked) == 2


def test_only_a_few_calls_run_at_once_and_the_oldest_answers_go(home, monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(data.tool_dispatch, "run", lambda name, args, **_: go.wait(5) and json.dumps(args))
    for number in range(data.AT_ONCE + 1):
        assert data.wanted("web_search", {"query": str(number)}).waiting
    assert len(data._running) == data.AT_ONCE
    go.set()
    _wait()
    assert data.kept("web_search", {"query": str(data.AT_ONCE)}).waiting, "left for the next ask"
    monkeypatch.setattr(data, "MAX_KEPT", 2)
    data.wanted("web_search", {"query": str(data.AT_ONCE)})
    _wait()
    assert len(list((home / data.FOLDER).iterdir())) == 2


def test_a_card_asks_only_so_much():
    many = "".join(f'<Data name="v{n}" tool="web_search" args={{{{query: "{n}"}}}} start={{0}} />' for n in range(5))
    filled = []
    problems = []
    card_markup.compile_card(many + "<Text>{v0}</Text>", True, problems, filled=filled)
    assert len(filled) == card_markup.MAX_CALLS and len(problems) == 1
    same = "".join(f'<Data name="v{n}" tool="web_search" args={{{{query: "a"}}}} start={{0}} />' for n in range(9))
    filled.clear()
    card_markup.compile_card(same + "<Text>{v0}</Text>", True, filled=filled)
    assert len(filled) == card_markup.MAX_DATA, "values of one answer are one call"


def test_hermes_hears_of_data_only_where_it_draws(monkeypatch):
    has = {tool.card_schema.BOARD_FEATURE, tool.card_markup.FEATURE}
    monkeypatch.setattr(tool, "available", lambda: True)
    monkeypatch.setattr(tool, "_store", lambda: types.SimpleNamespace(has_feature_everywhere=has.__contains__))
    monkeypatch.setattr(tool, "proactive_boards_enabled", lambda: False)
    monkeypatch.setattr(tool, "_with_templates", lambda rule: rule)
    assert tool.DATA_RULE not in tool.board_rule("conduit")
    has.add(data.FEATURE)
    assert tool.board_rule("conduit").endswith("\n" + tool.DATA_RULE)
