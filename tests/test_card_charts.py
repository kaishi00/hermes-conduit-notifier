"""Charts and tables among a composed card's elements, and the chart kinds of
schema version 9 (card_schema, card_markup, cards/runtime.js)."""

import copy
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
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


card_markup = _load("conduit_push.card_markup", ROOT / "card_markup.py")
tool = _load("conduit_push.show_tool", ROOT / "show_tool.py")
card_schema = tool.card_schema

LOAN = """<Card title="Loan" live="loan">
<State rate={5} years={["1", "2", "3"]} />
<Slider label="Rate" value={rate} min={1} max={9} />
<Chart kind="area" label="Balance" labels={years} values={balance} unit="$" />
<Chart kind="stacked" labels={years}><Series name="Paid" values={paid} /><Series name="Left" values={[3, 2, 1]} /></Chart>
<Chart kind="line" labels={years} series={[{name: "Interest", values: paid}, {name: "Owed", values: balance}]} />
<Table columns={["Year", "Balance"]} rows={rows} />
<Script>
function derive(s) {
  const balance = s.years.map((year, i) => 1000 - i * s.rate);
  return { balance, paid: balance.map((left) => 1000 - left), rows: s.years.map((year, i) => [year, balance[i]]) };
}
</Script>
</Card>"""


def _chart(kind, series, labels=None, **more):
    values = [{"values": line} for line in series]
    return {"type": "chart", "chart": {"kind": kind, "labels": labels or [str(n) for n in range(len(series[0]))],
                                       "series": values}, **more}


def _norm(card):
    notes = []
    return card_schema.normalize_card(copy.deepcopy(card), notes), notes


def _elements(card):
    return [element for section in card["sections"] for element in section["items"]]


def _drawn(card, saved=None):
    if shutil.which("node") is None:
        pytest.skip("Node isn't installed")
    code = """
const fs = require("fs"), vm = require("vm"), box = {}; vm.createContext(box);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), box);
const input = JSON.parse(fs.readFileSync(0, "utf8"));
process.stdout.write(JSON.stringify(box.ConduitCardRuntime.createCard(input.card, input.saved || undefined).render()));
"""
    out = subprocess.run(["node", "-e", code, str(ROOT / "cards" / "runtime.js")], check=True, capture_output=True,
                         text=True, input=json.dumps({"card": card, "saved": saved}))
    return json.loads(out.stdout)


@pytest.mark.parametrize("kind, series, kept", [
    ("stacked", [[1, 2]] * 6, 4), ("combo", [[1, 2], [3, 4]], 2), ("heatmap", [[1, 2]] * 12, 12),
    ("scatter", [[1, 2], [3, 4], [5, 6]], 3), ("scatter", [[1, 2]], None),
    ("range", [[1, 2], [3, 4], [5, 6]], 2), ("range", [[1, 2]], None),
    ("waterfall", [[5, -2], [1, 1]], 1), ("donut", [[1, 2], [1, 1]], 1), ("donut", [[1, -2]], None),
    ("histogram", [[4, 9]], 1), ("histogram", [[4, -9]], None)])
def test_each_kind_keeps_the_series_it_draws(kind, series, kept):
    card, _ = _norm(_chart(kind, series))
    assert (len(card["chart"]["series"]) if card else None) == kept


def test_a_chart_holds_sixty_points():
    card, _ = _norm(_chart("line", [list(range(60))]))
    assert len(card["chart"]["labels"]) == 60


def test_a_card_holds_a_chart_and_a_table():
    chart = _chart("bar", [[1, 2]], ["a", "b"])["chart"]
    card, notes = _norm({"type": "composed", "sections": [{"items": [
        {"kind": "chart", "label": "Sales", "chart": chart},
        {"kind": "table", "table": {"columns": ["A", "B"], "rows": [["x", 1], ["y"], ["z", None]]}},
        {"kind": "chart", "chart": {**chart, "series": [{"values": [1]}]}},
        {"kind": "text", "text": "Done"}]}]})
    kinds = [element["kind"] for element in _elements(card)]
    assert kinds == ["chart", "table", "text"], "a chart whose values don't fit its labels goes"
    assert _elements(card)[1]["table"]["rows"] == [["x", "1"], ["z", "\u2013"]]
    assert any("2 columns" in note for note in notes) and any(".chart: no series" in note for note in notes)
    markdown = card_schema.fallback_markdown([card])
    assert "**Sales**\n\n| | Value |" in markdown and "| x | 1 |" in markdown and markdown.rstrip().endswith("Done")


def test_the_markup_binds_what_the_state_works_out():
    problems = []
    card = card_markup.compile_card(LOAN, True, problems)
    assert problems == []
    _, area, stacked, line, table = _elements(card)
    assert area["bind"] == [{"to": "labels", "expr": "years"}, {"to": "values", "expr": "balance"}]
    assert area["chart"]["labels"] == ["\u2026"] and area["label"] == "Balance", "a placeholder until the code runs"
    assert [each["name"] for each in stacked["chart"]["series"]] == ["Paid", "Left"]
    assert stacked["bind"][1]["expr"] == "[paid, [3, 2, 1]]"
    assert [each["name"] for each in line["chart"]["series"]] == ["Interest", "Owed"]
    assert table["bind"] == [{"to": "rows", "expr": "rows"}]


def test_the_runtime_draws_them_from_the_state():
    card = card_markup.compile_card(LOAN, True, [])
    answer = _drawn(card, {"rate": 9})
    assert answer["errors"] == []
    _, area, stacked, line, table = _elements(answer["card"])
    assert area["chart"]["labels"] == ["1", "2", "3"] and area["chart"]["series"][0]["values"] == [1000, 991, 982]
    assert [each["values"] for each in stacked["chart"]["series"]] == [[0, 9, 18], [3, 2, 1]]
    assert [each["values"] for each in line["chart"]["series"]] == [[0, 9, 18], [1000, 991, 982]]
    assert table["table"]["rows"] == [["1", "1000"], ["2", "991"], ["3", "982"]]
    assert _norm(answer["card"])[0] == answer["card"], "what it answers passes the host's rules whole"


def test_hermes_hears_what_a_chart_or_a_table_cant_take():
    problems = []
    card = card_markup.compile_card(
        '<Card title="A"><Script>function derive() { return { months: ["a", "b"] } }</Script>'
        '<Chart labels={months}><Series values={[1, 2]} /><Series values={[1, 2, 3]} /></Chart>'
        '<Table columns={months} rows={[["x", "y"]]} /></Card>', True, problems)
    assert [each["values"] for each in _elements(card)[0]["chart"]["series"]] == [[1, 2]] and len(_elements(card)) == 1
    assert any("one value per label" in note for note in problems) and any("columns are written out" in note for note in problems)


@pytest.mark.parametrize("kind, labels, extra, drawn", [
    ("line", '["a", "b"]', "<Series values={[1, 2, 3]} />", [[5, 6]]),
    ("line", "{names}", "<Series values={[3, 4]} /><Series values={[1, 2, 3]} />", [[5, 6], [3, 4]]),
    ("line", "{names}", "<Series values={[1, 2, 3]} /><Series values={[3, 4]} /><Series values={[7, 8]} />", [[5, 6], [3, 4], [7, 8]]),
    ("donut", '["a", "b"]', "<Series values={[3, 4]} />", [[5, 6]]),
])
def test_a_series_left_out_leaves_the_others_following_the_state(kind, labels, extra, drawn):
    labels = labels if labels.startswith("{") else f"{{{labels}}}"
    problems = []
    card = card_markup.compile_card(
        '<Card title="A"><Script>function derive() { return { names: ["a", "b"], balance: [5, 6] } }</Script>'
        f'<Chart kind="{kind}" labels={labels}><Series values={{balance}} />{extra}</Chart></Card>', True, problems)
    assert sum("1 series left out" in note for note in problems) == 1
    answer = _drawn(card)
    assert not answer.get("errors")
    assert [each["values"] for each in _elements(answer["card"])[0]["chart"]["series"]] == drawn


def test_a_donut_draws_its_first_series_whatever_the_others_hold():
    card = card_markup.compile_card(
        '<Card title="A"><Script>function derive() { return { names: ["a", "b"] } }</Script><Chart kind="donut" labels={names}>'
        '<Series values={[1, 2]} /><Series values={[3, 4, 5]} /><Series values={[6, 7, 8]} /></Chart></Card>', True)
    answer = _drawn(card)
    assert not answer.get("errors")
    chart = _elements(answer["card"])[0]["chart"]
    assert chart["labels"] == ["a", "b"] and [each["values"] for each in chart["series"]] == [[1, 2]]


def test_series_from_the_code_past_what_a_kind_draws_go():
    card = card_markup.compile_card(
        '<Card title="A"><Script>function derive() { return { balance: [5, 6] } }</Script><Chart kind="donut" labels={["a", "b"]} '
        'series={[{name: "Left", values: balance}, {name: "Paid", values: [1, 2]}]} /></Card>', True)
    answer = _drawn(card)
    assert not answer.get("errors")
    assert _elements(answer["card"])[0]["chart"]["series"] == [{"name": "Left", "values": [5, 6]}]


@pytest.mark.parametrize("bind, why", [
    ({"to": "values", "expr": "[1, 2, 3]"}, "one value for each label"),
    ({"to": "values", "expr": "['a', 'b']"}, "must be numbers"),
    ({"to": "values", "expr": "[1, , ]"}, "must be numbers"),
    ({"to": "values", "expr": "[1, 0 / 0]"}, "must be numbers"),
    ({"to": "values", "expr": "[[1, 2], [3, 4]]"}, "one list for each"),
    ({"to": "values", "expr": "[-1, 2]"}, "never negative"),
    ({"to": "labels", "expr": "n"}, "must be a list")])
def test_values_that_dont_fit_leave_the_chart_as_it_was(bind, why):
    chart = _chart("donut", [[1, 2]], ["a", "b"])["chart"]
    card, _ = _norm({"type": "composed", "state": [{"name": "n", "number": 1}],
                     "sections": [{"items": [{"kind": "chart", "chart": chart, "bind": [bind]}]}]})
    answer = _drawn(card)
    assert _elements(answer["card"])[0]["chart"] == chart
    assert len(answer["errors"]) == 1 and why in json.dumps(answer["errors"])


def test_a_filter_can_leave_a_table_with_no_rows():
    card, _ = _norm({"type": "composed", "state": [{"name": "n", "number": 1}], "sections": [{"items": [
        {"kind": "table", "table": {"columns": ["A"], "rows": [["x"]]}, "bind": [{"to": "rows", "expr": "[]"}]}]}]})
    answer = _drawn(card)
    assert answer["errors"] == [] and _elements(answer["card"])[0]["table"]["rows"] == []
    assert _norm(answer["card"])[0] == answer["card"], "it keeps its place through the host's rules"
    assert _norm({"type": "composed", "sections": [{"items": [
        {"kind": "table", "table": {"columns": ["A"], "rows": []}}, {"kind": "text", "text": "Hi"}]}]})[0]["sections"][0]["items"] \
        == [{"kind": "text", "text": "Hi"}]


@pytest.mark.parametrize("attrs, names, labels, values", [
    ('labels={["Jan","Feb"]} values={balance}', [None], ["Jan", "Feb"], [[5, 10]]),
    ('labels={months} values={[1, 2]}', [None], ["M1", "M2"], [[1, 2]]),
    ('labels={months} series={[{"name":"Paid","values":balance},{"name":"Left","values":[2, 1]}]}', ["Paid", "Left"], ["M1", "M2"],
     [[5, 10], [2, 1]])])
def test_what_is_written_out_stays_beside_what_is_worked_out(attrs, names, labels, values):
    problems = []
    card = card_markup.compile_card(f'<Card title="Loan"><Script>function derive() {{ return {{ '
                                    f'balance: [5, 10], months: ["M1", "M2"] }} }}</Script><Chart kind="line" {attrs} /></Card>', True, problems)
    answer = _drawn(card)
    assert problems == [] and answer["errors"] == []
    chart = _elements(answer["card"])[0]["chart"]
    assert [each.get("name") for each in chart["series"]] == names
    assert chart["labels"] == labels and [each["values"] for each in chart["series"]] == values


def test_an_older_conduit_gets_the_nearest_it_draws():
    card = card_schema.without_charts(_norm(_chart("waterfall", [list(range(60))]))[0])
    assert card["chart"]["kind"] == "bar" and len(card["chart"]["labels"]) == 24
    assert card["chart"]["labels"][0] == "0" and card["chart"]["labels"][-1] == "59"
    assert not card_schema.has_charts(card)
    loan = card_markup.compile_card(LOAN, True, [])
    assert card_schema.has_charts(loan)
    plain = card_schema.without_charts(loan)
    assert [element["kind"] for element in _elements(plain)] == ["field", "text", "text", "text", "text"]
    assert _norm(plain)[0] is not None and not card_schema.has_charts(plain)


def test_conduit_show_sends_them_only_where_they_draw(monkeypatch):
    has = {card_schema.BOARD_FEATURE, card_markup.FEATURE}
    monkeypatch.setattr(tool, "available", lambda: True)
    monkeypatch.setattr(tool, "_store", lambda: types.SimpleNamespace(has_feature_everywhere=has.__contains__))
    monkeypatch.setattr(tool, "proactive_boards_enabled", lambda: False)
    monkeypatch.setattr(tool, "_with_templates", lambda rule: rule)
    assert tool.CHARTS_RULE not in tool.board_rule("conduit")
    has.add(card_schema.CHARTS_FEATURE)
    assert tool.board_rule("conduit").endswith("\n" + tool.CHARTS_RULE)


def test_one_flat_list_sets_a_charts_first_series():
    chart = _chart("line", [[1, 2], [5, 5]], ["a", "b"])["chart"]
    answer = _drawn({"type": "composed", "state": [{"name": "n", "number": 3}], "sections": [{"items": [
        {"kind": "chart", "chart": chart, "bind": [{"to": "values", "expr": "[n, n + 1]"}]}]}]})
    assert [each["values"] for each in _elements(answer["card"])[0]["chart"]["series"]] == [[3, 4], [5, 5]]


def test_a_bound_cell_is_cut_as_a_written_one_and_an_empty_slot_is_a_dash():
    answer = _drawn({"type": "composed", "state": [{"name": "n", "number": 3}], "sections": [{"items": [
        {"kind": "table", "table": {"columns": ["A"], "rows": [["x"]]},
         "bind": [{"to": "rows", "expr": "[[' '.repeat(90) + 'far'], ['a'.repeat(79) + String.fromCodePoint(128512, 128512)], new Array(1)]"}]}]}]})
    assert _elements(answer["card"])[0]["table"]["rows"] == [["far"], ["a" * 79 + "\U0001F600"], ["\u2013"]]
    assert _norm(answer["card"])[0] == answer["card"]


def test_an_empty_label_slot_keeps_its_place():
    chart = _chart("line", [[1, 2, 3]], ["a", "b", "c"])["chart"]
    answer = _drawn({"type": "composed", "state": [{"name": "n", "number": 3}], "sections": [{"items": [
        {"kind": "chart", "chart": chart, "bind": [{"to": "labels", "expr": "['x', , 'z']"}]}]}]})
    assert _elements(answer["card"])[0]["chart"]["labels"] == ["x", "\u2026", "z"]
    assert _norm(answer["card"])[0] == answer["card"]


def test_bound_words_are_cut_between_characters():
    answer = _drawn({"type": "composed", "state": [{"name": "n", "number": 3}], "sections": [{"items": [
        {"kind": "text", "text": "Start", "bind": [{"to": "text", "expr": "'\U0001F600'.repeat(600)"}]}]}],
        "actions": [{"label": "Open", "action": "open", "target": "https://example.com",
                     "bind": [{"to": "label", "expr": "'\U0001F600'.repeat(60)"}]}]})
    assert _elements(answer["card"])[0]["text"] == "\U0001F600" * 500
    assert answer["card"]["actions"][0]["label"] == "\U0001F600" * 40
    assert _norm(answer["card"])[0] == answer["card"]


def test_a_conduit_with_no_card_code_gets_no_table_of_headings_alone():
    card = _norm({"type": "composed", "state": [{"name": "rows", "texts": []}], "sections": [{"items": [
        {"kind": "text", "text": "Open tasks"},
        {"kind": "table", "table": {"columns": ["Task"], "rows": []},
         "bind": [{"to": "rows", "expr": "rows.map(r => [r])"}]}]}]})[0]
    assert [element["kind"] for element in _elements(card)] == ["text", "table"]
    assert [element["kind"] for element in _elements(card_schema.without_code(card))] == ["text"]


def test_labels_never_name_values_that_couldnt_be_worked_out():
    chart = _chart("line", [[1, 2]], ["a", "b"])["chart"]
    answer = _drawn({"type": "composed", "state": [{"name": "n", "number": 3}], "sections": [{"items": [
        {"kind": "chart", "chart": chart, "bind": [{"to": "labels", "expr": "['x', 'y']"}, {"to": "values", "expr": "gone.values"}]}]}]})
    assert _elements(answer["card"])[0]["chart"] == chart and len(answer["errors"]) == 1
