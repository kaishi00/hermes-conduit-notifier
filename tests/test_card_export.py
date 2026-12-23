"""A card taken out of Conduit (card_export, POST /boards/export)."""

import csv
import io

from test_card_markup import BASE, api, http  # noqa: F401 — http is a fixture


def _export(http, card):
    return http.post(f"{BASE}/boards/export", json={"card": card})


def _rows(table):
    assert table["csv"].startswith("\ufeff")
    return list(csv.reader(io.StringIO(table["csv"][1:])))


def test_a_cards_tables_and_charts_come_out_as_csv_beside_its_words(http):
    answer = _export(http, {"type": "composed", "title": "Loan", "sections": [{"items": [
        {"kind": "text", "text": "Paid off in 2031"},
        {"kind": "chart", "label": "Balance", "chart": {"kind": "line", "unit": "$", "labels": ["2029", "2030"], "series": [
            {"name": "Left", "values": [1200.5, 0]}, {"name": "Interest", "values": [40, -3]}]}},
        {"kind": "table", "table": {"columns": ["Year", "Note"], "rows": [["2029", 'Say "hi", then\u00e9'], ["2030", ""]]}},
    ]}]}).json()
    assert answer["title"] == "Loan" and "Paid off in 2031" in answer["markdown"] and "| 2029 |" in answer["markdown"]
    chart, table = answer["tables"]
    assert chart["title"] == "Balance" and table["title"] is None
    assert _rows(chart) == [["", "Left ($)", "Interest ($)"], ["2029", "1200.5", "40"], ["2030", "0", "-3"]]
    assert _rows(table) == [["Year", "Note"], ["2029", 'Say "hi", then\u00e9'], ["2030", ""]]


def test_a_table_card_is_one_table_by_its_title(http):
    table, = _export(http, {"type": "table", "title": "Prices", "table": {
        "columns": ["Item", "Change"], "rows": [["Tea", "-4%"], ["Rice", "+1,200.50"]]}}).json()["tables"]
    assert table["title"] == "Prices" and _rows(table)[1:] == [["Tea", "-4%"], ["Rice", "+1,200.50"]]


def test_text_a_spreadsheet_would_run_stays_text(http):
    table, = _export(http, {"type": "table", "title": "Web", "table": {"columns": ["A", "B"], "rows": [
        ['=HYPERLINK("https://example.com")', "@SUM(A1)"], ["-2+3", "- a note"]]}}).json()["tables"]
    assert _rows(table)[1:] == [['\'=HYPERLINK("https://example.com")', "'@SUM(A1)"], ["'-2+3", "'- a note"]]


def test_what_isnt_a_card_is_refused(http):
    assert _export(http, {"type": "table"}).status_code == 400
    assert http.post(f"{BASE}/boards/export", json=[]).status_code == 400
