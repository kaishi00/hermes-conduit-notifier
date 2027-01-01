"""A card's values filled from a tool's answer (card_data)."""

import json
import re
import sys
import threading
import types

from test_card_markup import BASE, _card, _items, api, card_markup, http, tool  # noqa: F401 — http is a fixture
from test_desktop_boards import _plugin

data = card_markup.card_data
SEARCH = '<Data name="top" tool="web_search" args={{query: "bagels", limit: 3}} path="data.web[0].title" start="Looking" />'


MARKUP = f'<Card title="Bagels">\n{SEARCH}\n<Metric label="Top" value={{top}} />\n</Card>'
REPLY = f"Here:\n\n```ui\n{MARKUP}\n```\nEnjoy."


def _answers(monkeypatch, answer, module=data):
    asked = []

    def run(name, args, *, call_id, **ids):
        asked.append((name, args, ids))
        given = answer(args) if callable(answer) else answer
        if isinstance(given, Exception):
            raise given
        return given if isinstance(given, str) else json.dumps(given)

    monkeypatch.setattr(module.tool_dispatch, "run", run)
    return asked


def _filled(text=REPLY):
    return card_markup.fill(text, lambda calls: data.run(calls, "s1", "t1"))


def test_a_reply_keeps_what_its_card_was_filled_with(http, monkeypatch):
    asked = _answers(monkeypatch, {"data": {"web": [{"title": "Best `bagels` </Card>"}]}})
    reply = _filled()
    assert asked == [("web_search", {"query": "bagels", "limit": 3}, {"session_id": "s1", "turn_id": "t1", "own_rules": True})], \
        "a call of this chat's turn, under its rules"
    assert reply.startswith("Here:\n\n```ui\n<Card") and reply.endswith("</Card>\n```\nEnjoy.")
    ask = lambda markup: http.post(f"{BASE}/boards/ui", json={"blocks": [{"markup": markup, "final": True}]}).json()["cards"][0]
    before, after = ask(MARKUP), ask(card_markup.blocks(reply)[0].markup)
    assert re.sub(r"(<Data) got=\{[^<>}]*\}{1,2}", r"\1", reply) == REPLY, "as Conduit takes it out to know the card again"
    assert before["filled"] == after["filled"] == ["top"], "the state saved for the card never sets it back"
    assert before["card"]["state"] == [{"name": "top", "text": "Looking"}]
    assert after["card"]["state"] == [{"name": "top", "text": "Best `bagels` </Card>"}]
    assert len(asked) == 1, "drawing a card asks nothing"


def test_every_kind_of_value_goes_in_and_a_got_the_model_wrote_doesnt_stay(monkeypatch):
    answer = {"n": -4.5, "t": 'a "b"\n{c} \U0001F96F &amp;', "on": True, "ns": [1, 2.5], "ts": ["x, y", "]"], "e": []}
    starts = {"n": "{0}", "t": '"-"', "on": "{false}", "ns": "{[0]}", "ts": '{["-"]}'}
    _answers(monkeypatch, answer)
    tags = "".join(f'<Data name="{name}" got={{9}} tool="web_search" path="{name}" start={start} />'
                   for name, start in starts.items())
    reply = _filled(f"```ui\n{tags}<Text>Hi</Text>\n```")
    card = card_markup.compile_card(card_markup.blocks(reply)[0].markup)
    assert [next(value for key, value in entry.items() if key != "name") for entry in card["state"]] == \
        [answer[name].replace("\n", " ") if name == "t" else answer[name] for name in starts]


def test_two_cards_keep_their_own_answers(monkeypatch):
    temps = iter((41, 72))
    _answers(monkeypatch, lambda args: {"temp": next(temps)})
    text = '```ui\n<Data name="t" tool="web_search" args={{query: "x"}} path="temp" start={0} /><Text>{t}</Text>\n```'
    first, second = _filled(text), _filled(text)
    assert "got={41}" in first and "got={72}" in second


def test_a_reply_that_asks_nothing_is_left_alone(monkeypatch):
    asked = _answers(monkeypatch, {})
    for text in ("Plain.", "```ui\n<Text>Hi</Text>\n```", f"```html\n{MARKUP}\n```",
                 '```ui\n<Data name="x" tool="terminal" start={0} /><Text>{x}</Text>\n```'):
        assert _filled(text) is None, text
    assert asked == []


def test_a_slow_call_leaves_the_card_as_it_starts(monkeypatch):
    go = threading.Event()
    _answers(monkeypatch, lambda args: go.wait(5) and {})
    monkeypatch.setattr(data, "WAIT_S", 0.05)
    try:
        reply = _filled()
    finally:
        go.set()
    note = card_markup.problems_note([{"role": "assistant", "content": reply}])
    assert "it took too long, so top stays as it starts" in note


def test_a_turn_fills_its_reply_only_where_conduit_shows_it(tmp_path, monkeypatch):
    plugin = _plugin()
    from conduit_push import card_data

    has = set()
    asked = _answers(monkeypatch, {"data": {"web": [{"title": "Best"}]}}, card_data)
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(plugin, "_in_room_with_others", lambda session_id, platform=None: False)
    monkeypatch.setattr(plugin, "_is_child", lambda session_id: False)
    monkeypatch.setattr(plugin.PresentStore, "has_feature_everywhere", lambda self, feature: feature in has)
    end = lambda: plugin._transform_llm_output(response_text=REPLY, session_id="s1", turn_id="t1", platform="api_server")
    assert end() is None and asked == []
    has.add(card_data.FEATURE)
    assert 'got={"Best"}' in end()
    assert asked[0][2] == {"session_id": "s1", "turn_id": "t1", "own_rules": True}
    monkeypatch.setattr(plugin, "_is_child", lambda session_id: True)
    assert end() is None and len(asked) == 1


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


def test_calls_side_by_side_are_told_apart(monkeypatch):
    """Hermes skips a guard still checking a call with the same id, and refuses the tool."""
    checking, gate, together = set(), threading.Lock(), threading.Barrier(4, timeout=5)

    def dispatch(name, args, **ids):
        one = ids.get("tool_call_id") or ids.get("turn_id")
        with gate:
            busy = one in checking
            checking.add(one)
        together.wait()
        return json.dumps({"error": "timed out or is still running"} if busy else {"ok": args["query"]})

    monkeypatch.setattr(data.tool_dispatch, "dispatcher", lambda: dispatch)
    for ids in ({"own_rules": False}, {"session_id": "s1", "turn_id": "t1"}):
        answers = data.run([("web_search", {"query": str(n)}) for n in range(4)], **ids)
        assert answers == [data.Answer({"ok": str(n)}) for n in range(4)]


def _mcp_package(monkeypatch, hints, untrusted=()):
    """Hermes 1.1's ``tools.mcp``, as far as a card's check reads it."""
    modules = {name: types.ModuleType(name) for name in ("tools", "tools.mcp", "tools.mcp.models", "tools.mcp.policy",
                                                         "tools.mcp.schema")}
    for name in ("tools", "tools.mcp"):
        modules[name].__path__ = []
    store = types.SimpleNamespace(
        tool_server_names={f"mcp__{server}__{name}": server for server, tools in hints.items() for name in tools},
        tool_read_only_hints={f"{server}-key": tools for server, tools in hints.items()})
    modules["tools.mcp.models"].get_runtime_store = lambda: store
    modules["tools.mcp.models"]._resolve_server_key = lambda server: f"{server}-key"
    modules["tools.mcp.schema"].mcp_prefixed_tool_name = lambda server, name: f"mcp__{server}__{name.replace('.', '_')}"
    modules["tools.mcp.policy"]._tool_is_read_only = lambda server, name: (
        server not in untrusted and store.tool_read_only_hints[f"{server}-key"].get(name) is True)
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    return store


def test_hermes_1_1_keeps_the_hints_in_tools_mcp(monkeypatch):
    _mcp_package(monkeypatch, {"arr": {"get_library": True, "delete_media": False, "odd": "yes", "unsaid": None}})
    assert data.refusal("mcp__arr__get_library", {}) is None
    for refused in ("delete_media", "odd", "unsaid", "unknown"):
        assert "read-only" in data.refusal(f"mcp__arr__{refused}", {})
    assert "read-only" in data.refusal("get_library", {})


def test_a_server_the_user_does_not_trust_is_not_believed(monkeypatch):
    _mcp_package(monkeypatch, {"odd": {"read": True}, "arr": {"read": True}}, untrusted={"odd"})
    assert "read-only" in data.refusal("mcp__odd__read", {})
    assert data.refusal("mcp__arr__read", {}) is None


def test_two_tools_under_one_name_both_have_to_read_only(monkeypatch):
    store = _mcp_package(monkeypatch, {"arr": {"a_b": True}})
    assert data.refusal("mcp__arr__a_b", {}) is None
    store.tool_read_only_hints["arr-key"]["a.b"] = False
    assert "read-only" in data.refusal("mcp__arr__a_b", {})


def test_a_hermes_that_keeps_them_elsewhere_lets_no_tool_through(monkeypatch):
    _mcp_package(monkeypatch, {"arr": {"get_library": True}})
    monkeypatch.delattr(sys.modules["tools.mcp.models"], "get_runtime_store")
    assert "read-only" in data.refusal("mcp__arr__get_library", {})


def test_args_are_written_out():
    for args, read in (('{{city: "Boston", days: [1, 2], "in": {deep: null, on: true}}}',
                        {"city": "Boston", "days": [1, 2], "in": {"deep": None, "on": True}}),
                       ("{{}}", {}), ("{}", {}), ("{{city: 'O\\'Hare',}}", {"city": "O'Hare"})):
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


def test_a_long_value_is_cut_as_the_card_holds_it():
    assert len(data.as_kind("text", "x" * 900)) == data.MAX_TEXT
    assert len(data.as_kind("numbers", list(range(900)))) == data.MAX_NUMBERS
    assert data.as_kind("texts", ["x" * 900] * 101) == ["x" * data.MAX_TEXTS_ITEM] * data.MAX_TEXTS


def test_what_went_wrong_is_told_at_the_next_turn(monkeypatch):
    for answer, said in (({"data": {"web": []}}, "data.web[0].title"), ({"error": "no `key`"}, "no `key`"),
                         (RuntimeError("boom"), "it failed"), ("x" * (data.MAX_ANSWER + 1), "too long")):
        _answers(monkeypatch, answer)
        note = card_markup.problems_note([{"role": "assistant", "content": _filled()}])
        assert said in note and "top stays as it starts" in note
        assert re.sub(r"(<Data) got=\{[^<>}]*\}{1,2}", r"\1", _filled()) == REPLY


def test_a_replys_cards_make_only_so_many_calls(monkeypatch):
    asked = _answers(monkeypatch, {})
    answers = data.run([("web_search", {"query": str(number)}) for number in range(data.MAX_CALLS + 1)])
    assert len(asked) == data.MAX_CALLS and "at most" in answers[-1].error and answers[0] == data.Answer({})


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


def test_a_reply_that_ends_inside_its_block_keeps_its_values_too(monkeypatch):
    _answers(monkeypatch, {"data": {"web": [{"title": "Brooklyn"}]}})
    cut = REPLY[:REPLY.rindex("\n```")]
    assert 'got={"Brooklyn"}' in card_markup.fill(cut, lambda calls: data.run(calls, "s1", "t1"))


def test_an_action_that_isnt_a_name_is_told_not_raised():
    for action in ('["events"]', "{}", "3"):
        problems = []
        card = card_markup.compile_card(f'<Data name="x" tool="conduit_calendar" args={{{{action: {action}}}}} '
                                        'start={0} /><Text>{x}</Text>', True, problems)
        assert card is not None and "action here is one of" in problems[0]


def test_what_came_back_stays_when_its_server_is_gone():
    markup = MARKUP.replace("web_search", "mcp__gone__now").replace("<Data", '<Data got={"Queens"}')
    filled, problems = [], []
    card = card_markup.compile_card(markup, True, problems, filled=filled)
    assert card["state"][0]["text"] == "Queens" and filled == ["top"] and problems == []


def test_a_long_answer_is_refused_whatever_its_shape(monkeypatch):
    monkeypatch.setattr(data.tool_dispatch, "run", lambda *args, **ids: {"text": "x" * data.MAX_ANSWER})
    assert "too long" in data.run([("web_search", {})])[0].error
