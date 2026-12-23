"""A card taken out of Conduit: its words as Markdown, and its tables and
charts as CSV.

The card is the one on the user's screen, with what they set on it and what
its code worked out, so Conduit sends it here (``POST /boards/export``,
dashboard/api/boards.py) and both apps give out the same text. The picture is
the app's own: only it knows how the card looks.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any, Iterable

if __package__:
    from . import card_schema
else:
    import card_schema

# Lets Excel read a CSV's accents as UTF-8.
_BOM = "\ufeff"
_NUMBER = re.compile(r"[-+]?[\d.,]*\d%?")
# A cell that starts with one of these is a formula to a spreadsheet.
_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def export(raw: Any) -> dict[str, Any] | None:
    """The card's ``title``, ``markdown`` and ``tables`` (each its title, if
    it has one, and its ``csv``); None when it isn't a card."""
    card = card_schema.normalize_card(raw)
    if card is None:
        return None
    return {"title": card.get("title"), "markdown": card_schema.fallback_markdown([card]), "tables": list(_tables(card))}


def _tables(card: dict[str, Any]) -> Iterable[dict[str, Any]]:
    elements = [element for section in card.get("sections", []) for element in section["items"]]
    for name, holder in [(card.get("title"), card), *((element.get("label"), element) for element in elements)]:
        if "table" in holder:
            rows = [holder["table"]["columns"], *holder["table"]["rows"]]
        elif "chart" in holder:
            rows = _chart_rows(holder["chart"])
        else:
            continue
        yield {"title": name, "csv": _csv(rows)}


def _chart_rows(chart: dict[str, Any]) -> list[list[Any]]:
    unit = f" ({chart['unit']})" if chart.get("unit") else ""
    names = [line.get("name", "Value") + unit for line in chart["series"]]
    return [["", *names], *([label, *(line["values"][index] for line in chart["series"])]
                            for index, label in enumerate(chart["labels"]))]


def _csv(rows: Iterable[Iterable[Any]]) -> str:
    out = io.StringIO()
    csv.writer(out).writerows([_cell(value) for value in row] for row in rows)
    return _BOM + out.getvalue()


def _cell(value: Any) -> Any:
    """Text a spreadsheet would run stays text: a card can hold what a web
    page or a tool said. A blank cell, which a card shows as \u2013, is blank."""
    if value == "\u2013":
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA) and not _NUMBER.fullmatch(value):
        return "'" + value
    return value
