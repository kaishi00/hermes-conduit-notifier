"""Conduit's rich cards: maps, places, stats, charts, forecasts, comparisons,
steps, media, contacts and statuses, and the board kinds (tables, timelines,
checklists, lists, progress and callouts) Conduit draws natively, checked
against the one schema both sides read (``cards/card-schema.json``). A set of
cards from one conduit_show call is a board: it can be laid out as tabs and
carry follow-ups (``normalize_layout``, ``normalize_next``).

Hermes fills in a card's facts (a place's name, where it is, a rating it
found and where from; numbers, a forecast, the steps of a recipe); Conduit
owns the look, and the phone adds what Apple Maps knows itself at draw time
(address, category, phone, website, travel time, Look Around). So the schema
has no fields for those, and a rating, hours, price or photo without a named
source is left out rather than shown as fact. The other cards say where
their information is from when Hermes names a source (a forecast and media
must), and otherwise read as Hermes' own; a contact says when the person is
in the user's own contacts. A card with a ``live`` name replaces the earlier
card of that name in the conversation, so a status can be kept up to date.

Normalizing follows the schema and is the same in Conduit's Swift
(``RichCardSchema``); ``cards/card-vectors.json`` holds the examples both
test suites run, so the two can't drift:
- a table's cells and column names are made text first, so each keeps its
  place (``_prepared``);
- unknown keys are dropped;
- text has control characters turned into spaces, is trimmed, and is cut to
  ``maxLength`` code points (a URL that's too long, or holds a space, quote,
  bracket or parenthesis, is invalid instead);
- an invalid optional value is dropped, an invalid list item is dropped
  (then the list is cut to ``maxItems``), and an invalid required value
  makes its object invalid;
- enums match without regard to case and come out as written in the schema;
- then the schema's ``rules``: a card keeps only its type's fields and
  needs its type's own; a route only on a map whose places all survived,
  naming places in the list, from one to another; a place card keeps its
  first place; a place's or person's photo needs an https url; a chart keeps the series that fit its labels (one, never
  negative, for a pie); a forecast needs a source and something to show,
  and drops a day whose low is above its high; a comparison recommends one
  option at most; media needs a source, and an image has no duration or
  artwork; a contact keeps only a phone and an email that look like one,
  and a person's message only with their phone or email;
  a table keeps the rows with one cell per column; a checklist keeps one
  item per text; a list item's photo needs an https url; a progress goal is
  above 0;
  a live name is kept on the first card of a set that has it.

With a ``notes`` list, normalizing also says what it dropped or cut and why,
so conduit_show can hand the model exact errors to fix.

The tool (agent process) and the dashboard (dashboard process, voice call
turns) both use this module: the dashboard loads it by path, so it imports
nothing from the plugin package.
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote

SCHEMA_PATH = Path(__file__).resolve().parent / "cards" / "card-schema.json"

_INVALID = object()
# No spaces, quotes, brackets or parentheses: a URL also lands inside a
# Markdown link, where any of them could end it early.
_URI = re.compile(r"^https?://[^\s()<>\[\]{}\"'`\\]+$", re.IGNORECASE)


def _load() -> dict[str, Any]:
    with open(SCHEMA_PATH, encoding="utf-8") as handle:
        return json.load(handle)


DEFINITION: dict[str, Any] = _load()
CARD_SCHEMA: dict[str, Any] = DEFINITION["card"]
MAX_CARDS: int = DEFINITION["max_cards"]
VERSION: int = DEFINITION["version"]


def tool_parameter(description: str, extra: dict[str, Any] | None = None, *,
                   fields_on_request: bool = False) -> dict[str, Any]:
    """The ``cards`` parameter of a tool: a short list of cards. A diff card
    takes its changes as ``inputs.diff`` (a patch, a patch file or two
    texts), which normalizing reads into the card's diff, and a review card
    its options as ``inputs.review`` (pages and pictures), which the tool
    keeps on the host before normalizing (show_tool). ``extra`` adds
    card types the tool fills in itself before normalizing (conduit_show's
    saved templates), each named by its field.

    With ``fields_on_request``, each card field says only what it is (its
    kind and description, not what's inside it): the full shape is the
    tool's to answer when asked (``field_shapes``), so a model pays for the
    fields it fills, not for all of them on every request (notifier#1476)."""
    properties = _card_properties(extra)
    if fields_on_request:
        properties = {name: (spec if name in WHOLE_FIELDS else _outline(spec)) for name, spec in properties.items()}
    return {"type": "array", "maxItems": MAX_CARDS, "description": description,
            "items": {**CARD_SCHEMA, "properties": properties}}


# Card fields whose whole schema stays in the outline: small, and needed on every card.
WHOLE_FIELDS = frozenset({"type", "title", "live", "ranked"})
# What an outline keeps of a field's schema: what it is and its limits, never what's inside it.
_OUTLINE_KEYS = ("type", "description", "enum", "maxItems", "minItems", "maxLength", "minimum", "maximum")


def _card_properties(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    properties = {**CARD_SCHEMA["properties"], "diff": DEFINITION["inputs"]["diff"],
                  "review": DEFINITION["inputs"]["review"], **(extra or {})}
    if extra:
        kind = properties["type"]
        properties["type"] = {**kind, "enum": [*kind["enum"], *extra]}
    return properties


def _outline(spec: Any) -> Any:
    """A field's schema without what's inside it. An array still says what
    its items are (providers refuse an array without ``items``)."""
    if not isinstance(spec, dict):
        return spec
    outline = {key: spec[key] for key in _OUTLINE_KEYS if key in spec}
    if spec.get("type") == "array":
        items = spec.get("items") if isinstance(spec.get("items"), dict) else {}
        outline["items"] = {key: items[key] for key in ("type", "enum") if key in items} or {"type": "object"}
    return outline


def outlined_fields(extra: dict[str, Any] | None = None) -> list[str]:
    """The card fields an outline leaves the inside of out, in schema order."""
    return [name for name, spec in _card_properties(extra).items()
            if name not in WHOLE_FIELDS and _outline(spec) != spec]


def field_shapes(names: Any, extra: dict[str, Any] | None = None,
                 notes: list[str] | None = None) -> dict[str, Any]:
    """The whole schema of each card field in ``names``, by name. A name that
    isn't a card field is left out, with a note."""
    properties = _card_properties(extra)
    shapes: dict[str, Any] = {}
    for name in names if isinstance(names, list) else [names]:
        if isinstance(name, str) and name in properties:
            shapes[name] = properties[name]
        elif notes is not None:
            notes.append(f"card_fields: {name!r} isn't a card field, left out")
    return shapes


def normalize_cards(value: Any, notes: list[str] | None = None,
                    indices: list[int] | None = None) -> list[dict[str, Any]]:
    """The valid cards in ``value``, normalized; invalid ones are dropped.

    With ``notes``, each thing dropped or cut is added to it as a line the
    model can act on, like ``cards[1].table.rows[3]: 4 cells for 3 columns,
    dropped``. Normalizing is the same with or without it."""
    if not isinstance(value, list):
        if notes is not None and value is not None:
            notes.append("cards: not a list, nothing shown")
        return []
    cards = []
    live = set()
    for index, raw in enumerate(value):
        if len(cards) == MAX_CARDS:
            if notes is not None:
                notes.append(f"cards: only {MAX_CARDS} can be shown at once, the rest were left out")
            break
        card = normalize_card(raw, notes, f"cards[{index}]")
        if card is None:
            continue
        if "live" in card:
            if card["live"] in live:
                del card["live"]
                card.pop("frames", None)
                if notes is not None:
                    notes.append(f"cards[{index}].live: another card has that name, left out")
            else:
                live.add(card["live"])
        cards.append(card)
        if indices is not None:
            indices.append(index)
    return cards


def normalize_card(raw: Any, notes: list[str] | None = None, path: str = "card") -> dict[str, Any] | None:
    raw = _prepared(raw, notes, path)
    card = _normalize(CARD_SCHEMA, raw, path, notes)
    if card is _INVALID:
        _note(notes, f"{path}: dropped")
        return None
    result = _apply_rules(card, raw, notes, path)
    if result is None:
        _note(notes, f"{path}: dropped")
    return result


def _note(notes: list[str] | None, text: str) -> None:
    if notes is not None:
        notes.append(text)


def _prepared(raw: Any, notes: list[str] | None = None, path: str = "card") -> Any:
    """A table's cells and column names as text, so a number, a blank or a
    null keeps its place in the row: a string stays as it is (an empty one
    is \u2013), a number becomes its digits, anything else is \u2013. A diff
    card's changes (inputs.diff) read into its files and hunks
    (``read_diff``). A media card's shorthand string or item ``media`` path
    expanded into an image item."""
    if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
        return raw
    # The kind as _normalize will match it, cleaned, so a hidden character
    # or a space can't make the two disagree.
    kind = clean_text(raw["type"]).lower()
    if kind == "diff":
        return _prepared_diff(raw, notes, path)
    if kind == "media":
        return _prepared_media(raw)
    if kind == "composed" and isinstance(raw.get("sections"), list):
        # A table among its elements, as a table card's.
        return {**raw, "sections": [
            {**section, "items": [_with_cells(item) if isinstance(item, dict) else item for item in section["items"]]}
            if isinstance(section, dict) and isinstance(section.get("items"), list) else section
            for section in raw["sections"]]}
    return _with_cells(raw) if kind == "table" else raw


def _with_cells(raw: dict[str, Any]) -> dict[str, Any]:
    """A table's cells as texts, numbers as they'd be written."""
    table = raw.get("table")
    if not isinstance(table, dict):
        return raw
    table = dict(table)
    if isinstance(table.get("columns"), list):
        table["columns"] = [_cell(cell) for cell in table["columns"]]
    if isinstance(table.get("rows"), list):
        table["rows"] = [[_cell(cell) for cell in row] if isinstance(row, list) else row for row in table["rows"]]
    return {**raw, "table": table}


def _prepared_media(raw: dict[str, Any]) -> dict[str, Any]:
    """Expand shorthand local-image forms on a media card: a string ``media``
    field (``"media": "/path/shot.png"``), a string entry in the ``media``
    list, or an item naming ``media`` instead of ``url``."""
    media = raw.get("media")
    if isinstance(media, str):
        return {**raw, "media": [{"kind": "image", "url": media}]}
    if not isinstance(media, list):
        return raw
    expanded = []
    changed = False
    for item in media:
        if isinstance(item, str):
            expanded.append({"kind": "image", "url": item})
            changed = True
        elif isinstance(item, dict) and "url" not in item and isinstance(item.get("media"), str):
            expanded.append({**item, "url": item["media"], "kind": item.get("kind") or "image"})
            changed = True
        else:
            expanded.append(item)
    return {**raw, "media": expanded} if changed else raw


_BLANK = "\u2013"


def _cell(value: Any) -> str:
    if isinstance(value, str):
        return value if clean_text(value) else _BLANK
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _BLANK
    if isinstance(value, float) and not math.isfinite(value):
        return _BLANK
    if abs(value) >= 1e15:
        return _BLANK
    if isinstance(value, int) or value.is_integer():
        return str(int(value))
    return repr(value)


def _normalize(schema: dict[str, Any], value: Any, path: str = "", notes: list[str] | None = None) -> Any:
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            _note(notes, f"{path}: not an object")
            return _INVALID
        required = set(schema.get("required", []))
        result: dict[str, Any] = {}
        for key, inner in schema.get("properties", {}).items():
            if key not in value or value[key] is None:
                if key in required:
                    _note(notes, f"{path}.{key}: missing")
                    return _INVALID
                continue
            clean = _normalize(inner, value[key], f"{path}.{key}", notes)
            if clean is _INVALID:
                if key in required:
                    return _INVALID
                _note(notes, f"{path}.{key}: left out")
                continue
            result[key] = clean
        return result
    if kind == "array":
        if not isinstance(value, list):
            _note(notes, f"{path}: not a list")
            return _INVALID
        limit = schema.get("maxItems")
        items = []
        for index, raw in enumerate(value):
            if limit is not None and len(items) == limit:
                _note(notes, f"{path}: at most {limit} items, the rest were left out")
                break
            item = _normalize(schema["items"], raw, f"{path}[{index}]", notes)
            if item is not _INVALID:
                items.append(item)
            else:
                _note(notes, f"{path}[{index}]: left out")
        if len(items) < schema.get("minItems", 0):
            _note(notes, f"{path}: needs at least {schema['minItems']} valid items")
            return _INVALID
        return items
    if kind == "string":
        if not isinstance(value, str):
            _note(notes, f"{path}: not text")
            return _INVALID
        if schema.get("format") == "code":
            # A card's code keeps its line breaks and tabs: never trimmed.
            text = _clean_code(value)
            limit = schema.get("maxLength")
            if not text.strip():
                _note(notes, f"{path}: empty")
                return _INVALID
            if limit is not None and len(text) > limit:
                _note(notes, f"{path}: over {limit} characters")
                return _INVALID
            return text
        if schema.get("format") == "line":
            # A line of code or text keeps its spaces: never trimmed.
            text = _clean_line(value)
            limit = schema.get("maxLength")
            if not text:
                _note(notes, f"{path}: empty")
                return _INVALID
            if limit is not None and len(text) > limit:
                _note(notes, f"{path}: cut to {limit} characters")
                text = text[:limit]
            return text
        text = clean_text(value)
        if not text:
            _note(notes, f"{path}: empty")
            return _INVALID
        limit = schema.get("maxLength")
        if schema.get("format") == "uri":
            if not _URI.match(text) or (limit is not None and len(text) > limit):
                _note(notes, f"{path}: not a link (http or https, no spaces, quotes or brackets)")
                return _INVALID
            return text
        if schema.get("format") == "media-uri":
            if _URI.match(text):
                if limit is not None and len(text) > limit:
                    _note(notes, f"{path}: over {limit} characters")
                    return _INVALID
                return text
            local = normalize_local_media(text, limit=None)
            if local is not None:
                if limit is not None and len(local) > limit:
                    _note(notes, f"{path}: over {limit} characters")
                    return _INVALID
                return local
            _note(notes, f"{path}: not an https link or local image path (png, jpg, jpeg, gif, webp, bmp or ico)")
            return _INVALID
        if limit is not None and len(text) > limit:
            _note(notes, f"{path}: cut to {limit} characters")
            text = text[:limit].rstrip()
        if "enum" in schema:
            for option in schema["enum"]:
                if option.lower() == text.lower():
                    return option
            _note(notes, f"{path}: not one of {', '.join(schema['enum'])}")
            return _INVALID
        return text
    if kind in ("number", "integer"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _note(notes, f"{path}: not a number")
            return _INVALID
        if isinstance(value, float) and not math.isfinite(value):
            _note(notes, f"{path}: not a number")
            return _INVALID
        if kind == "integer":
            if isinstance(value, float):
                if not value.is_integer():
                    _note(notes, f"{path}: not a whole number")
                    return _INVALID
                value = int(value)
        if "minimum" in schema and value < schema["minimum"]:
            _note(notes, f"{path}: below {schema['minimum']:g}")
            return _INVALID
        if "maximum" in schema and value > schema["maximum"]:
            _note(notes, f"{path}: above {schema['maximum']:g}")
            return _INVALID
        return value
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        _note(notes, f"{path}: not true or false")
        return _INVALID
    return _INVALID


# Invisible characters that can make text read differently from what it
# holds (Trojan Source): the bidi embeddings, overrides and isolates, and the
# zero-width space, word joiner and BOM. ZWJ and ZWNJ stay (emoji, Persian
# and Indic spelling need them), and so do the plain marks LRM, RLM and ALM.
_HIDDEN = frozenset(chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200B, 0x2060, 0xFEFF))


def clean_text(text: str) -> str:
    """Control characters become spaces and hidden ones are dropped; trimmed."""
    return _cleaned(text, "").strip()


def clean_typed(text: str) -> str:
    """What a user typed into a card's text field, as the card runtime's
    cleanTyped keeps it: line breaks and the spaces at its ends stay, other
    control characters become spaces and hidden ones are dropped."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(_cleaned(line, "") for line in lines)


def _clean_line(text: str) -> str:
    """Control characters become spaces; a hidden one becomes \ufffd, so a
    line of code shows where one was and a copied patch doesn't hide it."""
    return _cleaned(text, "\ufffd")


def _clean_code(text: str) -> str:
    """Line breaks and tabs stay, other control characters become spaces and
    hidden ones are dropped, so code reads as what runs."""
    return "".join(char if char in "\n\t" else " " if unicodedata.category(char) == "Cc" else "" if char in _HIDDEN
                   else char for char in text.replace("\r\n", "\n"))


def _cleaned(text: str, hidden: str) -> str:
    return "".join(" " if unicodedata.category(char) == "Cc" else hidden if char in _HIDDEN else char
                   for char in text)


# Each type's own field; a card keeps it and the shared fields, and nothing else.
_TYPE_FIELDS = {"map": ("places", "route"), "place": ("places",), "places": ("places",), "stats": ("stats",),
                "chart": ("chart",), "weather": ("weather",), "comparison": ("options",), "steps": ("steps", "needs"),
                "media": ("media", "frames"), "contact": ("people",), "status": ("status",), "table": ("table",),
                "timeline": ("timeline",), "checklist": ("checklist",), "list": ("list", "ranked"),
                "progress": ("progress",), "callout": ("callout",), "diff": ("diff",), "review": ("review",),
                "composed": ("sections", "frames", "state", "code")}
PLACE_TYPES = ("map", "place", "places")
# The information cards (plugin 0.46+), media and contacts, and statuses
# (0.47+): a Conduit draws each group only when its exchange names it.
INFO_TYPES = ("stats", "chart", "weather", "comparison", "steps")
MEDIA_TYPES = ("media", "contact")
LIVE_TYPES = ("status",)
# Boards (plugin 0.128+): these kinds, more than LEGACY_MAX_CARDS cards in a
# set, a layout and follow-ups.
BOARD_TYPES = ("table", "timeline", "checklist", "list", "progress", "callout")
BOARD_FEATURE = "board-cards"
# Diffs (plugin 0.133+).
DIFF_TYPES = ("diff",)
DIFF_FEATURE = "diff-cards"
# Composed cards, and buttons on any card (plugin 0.140+, issue 1946).
COMPOSED_TYPES = ("composed",)
COMPOSED_FEATURE = "composed-cards"
# A composed card's state, code and bindings, the inputs and run buttons
# they drive, and nested sections: drawn by a Conduit saying this.
CARD_CODE_FEATURE = "card-code"
# Options to look at and mark: a quick pick or a design review (plugin 0.147+).
REVIEW_TYPES = ("review",)
REVIEW_FEATURE = "review-cards"
# Gateway-local images inside media and composed cards (notifier#1633, hermes-conduit#4701).
# Charts and tables among a composed card's elements, the chart kinds past
# the first four, and a chart's labels past 24 (schema version 9).
CHARTS_FEATURE = "card-charts"
_OLD_CHARTS = {"line": "line", "bar": "bar", "area": "area", "pie": "pie", "donut": "pie"}
_OLD_LABELS = 24
LOCAL_MEDIA_FEATURE = "local-card-media"
LIVE_FRAMES_FEATURE = "live-card-frames"
MEDIA_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico")
_LOCAL_MEDIA_BANNED = re.compile(r"[\"'`\\<>{}]")
_WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:[/\\]")
FEATURE_TYPES = {"info-cards": INFO_TYPES, "media-cards": MEDIA_TYPES, "live-cards": LIVE_TYPES,
                 BOARD_FEATURE: BOARD_TYPES, DIFF_FEATURE: DIFF_TYPES, COMPOSED_FEATURE: COMPOSED_TYPES,
                 REVIEW_FEATURE: REVIEW_TYPES}
# How many cards a Conduit without boards draws from a set.
LEGACY_MAX_CARDS = 4
# A phone number's characters, and an address with nothing that could end a
# link or a header early, or add a header or recipient to its mailto: link.
_PHONE = re.compile(r"^[0-9+\-(). ]+$")
_EMAIL = re.compile(r"^[^@\s<>()\[\]\"'`,;:\\?#%&=]+@[^@\s<>()\[\]\"'`,;:\\?#%&=]+\.[^@\s<>()\[\]\"'`,;:\\?#%&=.]+$")


def _apply_rules(card: dict[str, Any], raw: dict[str, Any], notes: list[str] | None = None,
                 path: str = "card") -> dict[str, Any] | None:
    kind = card["type"]
    if kind not in _TYPE_FIELDS:
        return None
    keep = {"type", "title", "live", "actions", *_TYPE_FIELDS[kind]}
    if kind not in PLACE_TYPES:
        keep.add("source")
    for key in card:
        if key not in keep:
            _note(notes, f"{path}.{key}: not used on a {kind} card, left out")
    card = {key: value for key, value in card.items() if key in keep}
    field = _TYPE_FIELDS[kind][0]
    if field not in card:
        _note(notes, f"{path}.{field}: a {kind} card needs it")
        return None
    # Buttons and fields are checked over the whole card (ids, the one
    # primary), sections first, then the foot's actions.
    controls = _Controls()
    # State first, so a field's value bind can name only a value the card has.
    if "state" in card:
        card["state"] = _state_rules(card["state"], f"{path}.state", notes)
        if not card["state"]:
            del card["state"]
    controls.states = {entry["name"] for entry in card.get("state", [])}
    controls.has_code = "code" in card
    if kind == "composed":
        sections = _composed_rules(card["sections"], controls, f"{path}.sections", notes)
        if not sections:
            _note(notes, f"{path}.sections: no element is left")
            return None
        card["sections"] = sections
    if "actions" in card:
        actions = [button for index, button in enumerate(card["actions"])
                   if _button_rules(button, controls, f"{path}.actions[{index}]", notes)]
        if actions:
            card["actions"] = actions
        else:
            del card["actions"]
    if controls.code and "code" not in card:
        # With no code, no function runs: an on and a run button go, and a
        # bind stays only when there is state for it to read.
        card = _without_handlers(card, notes, path)
        if "state" not in card:
            card = _without_binds(card, notes, path)
        if kind == "composed" and not card["sections"]:
            _note(notes, f"{path}.sections: no element is left")
            return None
    if "frames" in card:
        if not card.get("live"):
            del card["frames"]
            _note(notes, f"{path}.frames: only kept on a live card, left out")
        else:
            frames = [frame for frame in card["frames"] if is_local_media(frame["url"])]
            if len(frames) < len(card["frames"]):
                _note(notes, f"{path}.frames: non-local frame urls were left out")
            if frames:
                card["frames"] = frames
            else:
                del card["frames"]
    if kind in PLACE_TYPES:
        return _place_rules(card, raw, path, notes)
    if kind == "chart":
        chart = _chart_rules(card["chart"], f"{path}.chart", notes)
        if chart is None:
            _note(notes, f"{path}.chart: {_NO_SERIES}")
            return None
        card["chart"] = chart
    elif kind == "weather":
        weather = card["weather"]
        if "days" in weather:
            days = [day for day in weather["days"] if day["low"] <= day["high"]]
            if len(days) < len(weather["days"]):
                _note(notes, f"{path}.weather.days: a day's low is above its high, those were left out")
            weather["days"] = days
        for key in ("hours", "days"):
            if key in weather and not weather[key]:
                del weather[key]
        if "source" not in card:
            _note(notes, f"{path}.source: a weather card needs it")
            return None
        if not any(key in weather for key in ("now", "hours", "days")):
            _note(notes, f"{path}.weather: needs now, hours or days")
            return None
    elif kind == "comparison":
        seen = False
        for option in card["options"]:
            if option.get("recommended"):
                if seen:
                    del option["recommended"]
                    _note(notes, f'{path}.options "{option["name"]}".recommended: one option at most, left out')
                seen = True
    elif kind == "media":
        if "source" not in card:
            _note(notes, f"{path}.source: a media card needs it")
            return None
        # The phone loads media over https, or gateway-local images through the gateway.
        media = []
        dropped_non_https = False
        dropped_local_non_image = False
        for item in card["media"]:
            if _is_https(item["url"]):
                media.append(item)
            elif is_local_media(item["url"]):
                if item["kind"] == "image":
                    media.append(item)
                else:
                    dropped_local_non_image = True
            else:
                dropped_non_https = True
        if dropped_local_non_image:
            _note(notes, f"{path}.media: local paths are for images only, those were left out")
        if dropped_non_https:
            _note(notes, f"{path}.media: an item's url isn't https, those were left out")
        card["media"] = media
        if not card["media"]:
            return None
        for item in card["media"]:
            if item["kind"] == "image" or not _is_https(item.get("artwork", "https://")):
                if item.pop("artwork", None) is not None:
                    _note(notes, f"{path}.media: artwork goes with video or audio over https, left out")
            if item["kind"] == "image" and item.pop("duration", None) is not None:
                _note(notes, f"{path}.media: an image has no duration, left out")
            if not is_local_media(item["url"]) and item.pop("mtime", None) is not None:
                _note(notes, f"{path}.media: mtime goes with a local image, left out")
    elif kind == "contact":
        for person in card["people"]:
            # Named by name: people the schema left out are gone by now.
            who = f'{path}.people "{person["name"]}"'
            if "phone" in person and not _phone_ok(person["phone"]):
                del person["phone"]
                _note(notes, f"{who}.phone: not a phone number, left out")
            if "email" in person and not _EMAIL.match(person["email"]):
                del person["email"]
                _note(notes, f"{who}.email: not an email address, left out")
            # A text goes to their number, or to their email over iMessage,
            # so there's none without either.
            if "phone" not in person and "email" not in person and person.pop("message", None) is not None:
                _note(notes, f"{who}.message: a text needs their phone number or email, left out")
            # The phone loads photos over https only.
            if "photo" in person and not _is_https(person["photo"]["url"]):
                del person["photo"]
                _note(notes, f"{who}.photo: not https, left out")
    elif kind == "table":
        if not _table_rules(card["table"], f"{path}.table", notes):
            return None
    elif kind == "checklist":
        seen: set[str] = set()
        items = []
        for item in card["checklist"]:
            key = item["text"].lower()
            if key in seen:
                _note(notes, f"{path}.checklist: \"{item['text']}\" is there twice, kept once")
                continue
            seen.add(key)
            items.append(item)
        card["checklist"] = items
    elif kind == "list":
        for item in card["list"]:
            # The phone loads photos over https only. Named by title: items
            # the schema left out are gone by now.
            if "photo" in item and not _is_https(item["photo"]["url"]):
                del item["photo"]
                _note(notes, f'{path}.list "{item["title"]}".photo: not https, left out')
    elif kind == "progress":
        items = [item for item in card["progress"] if item["goal"] > 0]
        if len(items) < len(card["progress"]):
            _note(notes, f"{path}.progress: a goal must be above 0, those without were left out")
        if not items:
            return None
        card["progress"] = items
    elif kind == "diff":
        _diff_rules(card["diff"], f"{path}.diff", notes)
    elif kind == "review":
        review = _review_rules(card["review"], f"{path}.review", notes)
        if review is None:
            return None
        card["review"] = review
    return card


# --- Composed cards: sections of elements, and buttons on any card ------------

# Each element kind's own fields, and those it needs.
_ELEMENT_FIELDS = {"text": ("text", "role", "tone", "bind"), "metric": ("value", "label", "change", "tone", "bind"),
                   "badge": ("text", "tone", "bind"), "icon": ("symbol", "tone", "bind"),
                   "image": ("url", "label", "mtime", "bind"), "progress": ("progress", "label", "tone", "bind"),
                   "divider": (), "chart": ("chart", "label", "bind"), "table": ("table", "label", "bind"),
                   "field": ("id", "input", "label", "value", "lines", "options", "min", "max", "step", "placeholder",
                             "on", "bind"),
                   "button": ("label", "action", "id", "target", "symbol", "style", "confirm", "on", "bind")}
# What each element kind's bind may set. An image's url and an open
# button's target never follow state, so nothing typed can leave in a link.
_BIND_TARGETS = {"text": ("text", "tone"), "metric": ("value", "label", "change", "tone"), "badge": ("text", "tone"),
                 "icon": ("tone",), "image": ("label",), "progress": ("progress", "label", "tone"),
                 "field": ("value",), "button": ("label", "target"), "chart": ("labels", "values", "label"),
                 "table": ("rows", "label")}
_ELEMENT_NEEDS = {"text": ("text",), "metric": ("value",), "badge": ("text",), "icon": ("symbol",), "image": ("url",),
                  "progress": ("progress",), "divider": (), "field": ("id", "input"), "button": ("label", "action"),
                  "chart": ("chart",), "table": ("table",)}
# Which field fits which input.
_FIELD_EXTRAS = {"lines": ("text",), "placeholder": ("text",), "options": ("choice", "segmented"),
                 "min": ("number", "slider", "stepper"), "max": ("number", "slider", "stepper"),
                 "step": ("slider", "stepper")}
# Inputs only a Conduit that runs card code draws, and what an older one draws instead.
CODE_INPUTS = {"slider": "number", "stepper": "number", "segmented": "choice"}
MAX_STATE = 24
MAX_CHART_SERIES = 4
# A heatmap's rows are its series (cards/card-schema.json).
MAX_HEATMAP_ROWS = 12
MAX_SECTIONS_FLAT = 8
MAX_DEPTH = 3
_JS_NAME = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
# Words a state value or handler can't be called: JavaScript's reserved
# words, and the names the card runtime gives the code.
_JS_RESERVED = frozenset((
    "break", "case", "catch", "class", "const", "continue", "debugger", "default", "delete", "do", "else", "enum",
    "export", "extends", "false", "finally", "for", "function", "if", "import", "in", "instanceof", "new", "null",
    "return", "super", "switch", "this", "throw", "true", "try", "typeof", "var", "void", "while", "with", "yield",
    "let", "static", "implements", "interface", "package", "private", "protected", "public", "await", "async",
    "arguments", "eval", "undefined", "NaN", "Infinity", "globalThis", "self", "state", "derive", "value",
    "__proto__"))
_STATE_VALUES = ("number", "text", "on", "numbers", "texts")
MAX_FIELDS = 6
# What a field may never ask for: the user's secrets go through their own
# apps, never a card in a chat the model reads.
_SECRET_PARTS = ("password", "passcode", "secret", "token", "apikey", "onetime", "privatekey", "recoverykey",
                 "licensekey", "seedphrase", "verificationcode", "securitycode", "authcode", "backupcode",
                 "passphrase", "totp", "masterkey", "credential", "2fa", "twofactor", "logincode",
                 "accesscode", "unlockcode", "securitykey", "resetcode", "recoverycode",
                 "activationcode", "authkey", "verificationkey", "backupkey",
                 # The same in the languages Conduit ships, as a model writes labels in the user's.
                 "passwort", "kennwort", "contraseña", "motdepasse", "senha", "пароль", "hasło", "şifre",
                 "katasandi", "パスワード", "暗証番号", "認証コード", "密码", "密碼", "验证码", "驗證碼",
                 "비밀번호", "인증번호", "인증코드", "bestätigungscode", "verifizierungscode", "zugangscode",
                 "códigodeverificación", "codigodeverificacion", "códigodeverificação", "codedevérification",
                 "codedeverification", "codicediverifica", "kodeverifikasi", "doğrulamakodu", "kodweryfikacyjny",
                 "кодподтверждения", "clavedeacceso", "contrasena")
_SECRET_WORDS = frozenset(("pin", "otp", "cvv", "cvc", "mfa", "pincode", "mfacode"))
# Letters of any script count, so a label in Japanese or Russian is read too.
_NOT_ALNUM = re.compile(r"[\W_]+")
# Where ASCII letters and digits meet another script's letters, a word splits,
# so "PIN码" reads as pin and 码.
_SCRIPT_SEAM = re.compile(r"(?<=[a-z0-9])(?=[^\x00-\x7f])|(?<=[^\x00-\x7f])(?=[a-z0-9])")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2})?$")
_NUMBER = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
# What an open button may open: web pages and the links iOS hands to Maps,
# Phone, Messages, Mail, Calendar and Reminders.
OPEN_SCHEMES = ("https://", "maps:", "tel:", "sms:", "mailto:", "calshow:", "x-apple-reminderkit:")
_OPEN_BANNED = re.compile(r"[\s\"'`\\<>]")


class _Controls:
    """What a card's buttons and fields have used so far."""

    def __init__(self) -> None:
        self.fields: set[str] = set()
        self.taps: set[str] = set()
        self.primary = False
        # Whether a bind, an on or a run button is there, for the code check.
        self.code = False
        # Whether the card has code a run button can call, and the names of
        # its state values a field's value can bind to.
        self.has_code = False
        self.states: set[str] = set()


def _a(word: str) -> str:
    return f"an {word}" if word[:1] in "aeiou" else f"a {word}"


def names_secret(text: str) -> bool:
    """Whether a field's id, label or placeholder asks for a secret."""
    # NFKC first, so full-width ＰＩＮ reads as pin.
    words = _NOT_ALNUM.sub(" ", unicodedata.normalize("NFKC", text).lower()).split()
    joined = "".join(words)
    pieces = [piece for word in words for piece in _SCRIPT_SEAM.sub(" ", word).split()]
    return any(part in joined for part in _SECRET_PARTS) or bool(_SECRET_WORDS.intersection(pieces))


def _real_date(value: str) -> bool:
    """Whether a date value that has the shape is a day on the calendar (and
    its time a time), so the picker shows what a tap sends."""
    if not _DATE.match(value):
        return False
    year, month, day = int(value[0:4]), int(value[5:7]), int(value[8:10])
    if year < 1 or not 1 <= month <= 12:
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]
    if not 1 <= day <= days:
        return False
    return len(value) == 10 or (int(value[11:13]) <= 23 and int(value[14:16]) <= 59)


def _composed_rules(sections: list[dict[str, Any]], controls: _Controls, path: str,
                    notes: list[str] | None) -> list[dict[str, Any]]:
    depths: dict[str, int] = {}
    layouts: dict[str, str] = {}
    placed = []
    for index, section in enumerate(sections):
        where = f"{path}[{index}]"
        if "columns" in section and section.get("layout") != "grid":
            del section["columns"]
            _note(notes, f"{where}.columns: goes with a grid section, left out")
        parent = section.get("in")
        depth = 1
        if parent is not None:
            if parent not in depths:
                del section["in"]
                _note(notes, f"{where}.in: no earlier section has that id, put at the top")
            elif depths[parent] >= MAX_DEPTH:
                del section["in"]
                _note(notes, f"{where}.in: sections nest {MAX_DEPTH} deep at most, put at the top")
            else:
                depth = depths[parent] + 1
        if "label" in section and layouts.get(section.get("in", "")) != "tabs":
            del section["label"]
            _note(notes, f"{where}.label: goes on a section inside a tabs section, left out")
        if "id" in section:
            if section["id"] in depths:
                del section["id"]
                _note(notes, f"{where}.id: another section has it, left out")
            else:
                depths[section["id"]] = depth
                layouts[section["id"]] = section.get("layout", "column")
        items = []
        for number, element in enumerate(section["items"]):
            element = _element_rules(element, controls, f"{where}.items[{number}]", notes)
            if element is not None:
                items.append(element)
        section["items"] = items
        placed.append((where, section))
    return pruned_sections([section for _, section in placed], [where for where, _ in placed], notes)


def pruned_sections(sections: list[dict[str, Any]], places: list[str] | None = None,
                    notes: list[str] | None = None) -> list[dict[str, Any]]:
    """The sections without those that have nothing of their own and nothing
    inside them, from the last up, so emptied children empty their parents too."""
    holding: set[str] = set()
    kept = []
    for index in range(len(sections) - 1, -1, -1):
        section = sections[index]
        if section["items"] or section.get("id") in holding:
            if "in" in section:
                holding.add(section["in"])
            kept.append(section)
        elif places is not None:
            _note(notes, f"{places[index]}: no element is left, left out")
    kept.reverse()
    return kept


def _js_name(name: Any) -> bool:
    return isinstance(name, str) and bool(_JS_NAME.match(name)) and name not in _JS_RESERVED


def _state_rules(state: list[dict[str, Any]], path: str, notes: list[str] | None) -> list[dict[str, Any]]:
    """Each state value keeps its name and exactly one value."""
    kept = []
    names: set[str] = set()
    for index, entry in enumerate(state):
        where = f"{path}[{index}]"
        values = [key for key in _STATE_VALUES if key in entry]
        if not _js_name(entry["name"]):
            _note(notes, f"{where}.name: not a JavaScript name the code can use, dropped")
            continue
        if entry["name"] in names:
            _note(notes, f"{where}.name: another state value has it, dropped")
            continue
        if len(values) != 1:
            _note(notes, f"{where}: needs exactly one of number, text, on, numbers or texts, dropped")
            continue
        names.add(entry["name"])
        kept.append({"name": entry["name"], values[0]: entry[values[0]]})
    return kept


def _bind_rules(element: dict[str, Any], targets: tuple[str, ...], controls: _Controls, path: str,
                notes: list[str] | None) -> None:
    """Keeps the binds that set a value this element has, once each."""
    binds = []
    for index, bind in enumerate(element.get("bind", [])):
        if bind["to"] not in targets:
            _note(notes, f"{path}.bind[{index}].to: {bind['to']} doesn't follow state here, left out")
        elif any(kept["to"] == bind["to"] for kept in binds):
            _note(notes, f"{path}.bind[{index}].to: {bind['to']} is bound already, left out")
        elif element.get("kind") == "field" and bind["to"] == "value" and bind["expr"] not in controls.states:
            _note(notes, f"{path}.bind[{index}].expr: a field's value names one of the card's state values, left out")
        else:
            binds.append(bind)
    if binds:
        element["bind"] = binds
        controls.code = True
    else:
        element.pop("bind", None)


def _element_rules(element: dict[str, Any], controls: _Controls, path: str,
                   notes: list[str] | None) -> dict[str, Any] | None:
    kind = element["kind"]
    fields = _ELEMENT_FIELDS[kind]
    for key in element:
        if key != "kind" and key not in fields:
            _note(notes, f"{path}.{key}: not used on {_a(kind)}, left out")
    element = {key: value for key, value in element.items() if key == "kind" or key in fields}
    for key in _ELEMENT_NEEDS[kind]:
        if key not in element:
            _note(notes, f"{path}.{key}: {_a(kind)} needs it, dropped")
            return None
    if kind == "image":
        if not (_is_https(element["url"]) or is_local_media(element["url"])):
            _note(notes, f"{path}.url: not https or a local image path, dropped")
            return None
        if not is_local_media(element["url"]) and element.pop("mtime", None) is not None:
            _note(notes, f"{path}.mtime: goes with a local image, left out")
    if kind == "field":
        element = _field_rules(element, controls, path, notes)
        if element is not None:
            if "on" in element:
                if _js_name(element["on"]):
                    controls.code = True
                else:
                    del element["on"]
                    _note(notes, f"{path}.on: not the name of a function in the card's code, left out")
            _bind_rules(element, _BIND_TARGETS["field"], controls, path, notes)
        return element
    if kind == "button":
        return element if _button_rules(element, controls, path, notes) else None
    if kind == "chart":
        chart = _chart_rules(element["chart"], f"{path}.chart", notes)
        if chart is None:
            _note(notes, f"{path}.chart: {_NO_SERIES}, dropped")
            return None
        element["chart"] = chart
    if kind == "table" and not _table_rules(element["table"], f"{path}.table", notes):
        # A filter can match nothing: a table whose rows follow the state keeps its place with none.
        if not any(bind["to"] == "rows" for bind in element.get("bind", [])):
            _note(notes, f"{path}.table: no row has one cell per column, dropped")
            return None
    if "bind" in element:
        _bind_rules(element, _BIND_TARGETS[kind], controls, path, notes)
    return element


def _field_rules(field: dict[str, Any], controls: _Controls, path: str,
                 notes: list[str] | None) -> dict[str, Any] | None:
    if any(isinstance(field.get(key), str) and names_secret(field[key]) for key in ("id", "label", "placeholder")):
        _note(notes, f"{path}: a card never asks for a password, code or key, dropped")
        return None
    if field["id"] in controls.fields:
        _note(notes, f"{path}.id: another field has it, dropped")
        return None
    if len(controls.fields) == MAX_FIELDS:
        _note(notes, f"{path}: a card has at most {MAX_FIELDS} fields, dropped")
        return None
    kind = field["input"]
    for key, fits in _FIELD_EXTRAS.items():
        if key in field and kind not in fits:
            del field[key]
            _note(notes, f"{path}.{key}: goes with {_a(' or '.join(fits))} field, left out")
    if kind in ("choice", "segmented") and "options" not in field:
        _note(notes, f"{path}.options: {_a(kind)} field needs them, dropped")
        return None
    if field.get("step") == 0:
        del field["step"]
        _note(notes, f"{path}.step: must be above 0, left out")
    if kind in ("choice", "segmented"):
        # One of each: the phone's picker names its rows by their text.
        options: list[str] = []
        for option in field["options"]:
            if option.lower() in (kept.lower() for kept in options):
                _note(notes, f"{path}.options: \"{option}\" is there twice, kept once")
                continue
            options.append(option)
        if len(options) < 2:
            _note(notes, f"{path}.options: {_a(kind)} field needs two different ones, dropped")
            return None
        field["options"] = options
    if "min" in field and "max" in field and field["min"] > field["max"]:
        del field["min"]
        _note(notes, f"{path}.min: above max, left out")
    if "value" in field:
        value = _field_value(field)
        if value is None:
            del field["value"]
            _note(notes, f"{path}.value: not a {kind} value it can hold, left out")
        else:
            field["value"] = value
    controls.fields.add(field["id"])
    return field


def _field_value(field: dict[str, Any]) -> str | None:
    value = field["value"]
    kind = field["input"]
    if kind in ("choice", "segmented"):
        return next((option for option in field["options"] if option.lower() == value.lower()), None)
    if kind == "toggle":
        return value.lower() if value.lower() in ("on", "off") else None
    if kind == "date":
        return value if _real_date(value) else None
    if kind in ("number", "slider", "stepper"):
        if not _NUMBER.match(value):
            return None
        number = float(value)
        if ("min" in field and number < field["min"]) or ("max" in field and number > field["max"]):
            return None
    return value


def _button_rules(button: dict[str, Any], controls: _Controls, path: str, notes: list[str] | None) -> bool:
    """Whether a button stays; it's tidied in place."""
    action = button["action"]
    if action != "run" and button.pop("on", None) is not None:
        _note(notes, f"{path}.on: only a run button has one, left out")
    if action == "run":
        if not _js_name(button.get("on")):
            _note(notes, f"{path}.on: a run button needs the name of a function in the card's code, dropped")
            return False
        if not controls.has_code:
            # Before the primary is counted, so a run button that goes
            # never makes a later one plain.
            _note(notes, f"{path}: a run button needs code on the card, dropped")
            return False
        for key in ("target", "id", "confirm"):
            if button.pop(key, None) is not None:
                _note(notes, f"{path}.{key}: a run button has none, left out")
        controls.code = True
    elif action == "tap":
        if "id" not in button:
            _note(notes, f"{path}.id: a tap button needs it, dropped")
            return False
        if button.pop("target", None) is not None:
            _note(notes, f"{path}.target: a tap button has none, left out")
        if not plain_message(button["label"]):
            _note(notes, f"{path}.label: \"{button['label']}\" isn't a plain message, and a tap sends it, dropped")
            return False
        if button["id"] in controls.taps:
            _note(notes, f"{path}.id: another tap button has it, dropped")
            return False
        controls.taps.add(button["id"])
    else:
        if "target" not in button:
            _note(notes, f"{path}.target: {_a(action)} button needs it, dropped")
            return False
        if button.pop("id", None) is not None:
            _note(notes, f"{path}.id: only a tap button has one, left out")
        target = button["target"]
        if action == "open" and (not target.lower().startswith(OPEN_SCHEMES) or _OPEN_BANNED.search(target)):
            _note(notes, f"{path}.target: not a link it can open (https, maps, tel, sms, mailto, calshow or "
                         "x-apple-reminderkit, with no spaces or quotes), dropped")
            return False
        if action == "send" and not plain_message(target):
            _note(notes, f"{path}.target: \"{target}\" isn't a plain message, dropped")
            return False
    if "bind" in button:
        _bind_rules(button, ("label", "target") if action in ("send", "copy") else ("label",), controls, path, notes)
    if button.get("style") == "primary":
        if controls.primary:
            button["style"] = "plain"
            _note(notes, f"{path}.style: one primary button per card, made plain")
        controls.primary = True
    return True


def plain_message(text: str) -> bool:
    """A message a tap may send as the user's: never a command, a file
    reference or a shell line, so a tap can only ever ask."""
    return not (text[:1] in ("/", "!") or _NEXT_MENTION.search(text) or "`" in text)


def has_actions(card: dict[str, Any]) -> bool:
    """Whether a card holds buttons or fields (composed elements or actions)."""
    return "actions" in card or any(element["kind"] in ("field", "button") for section in card.get("sections", [])
                                    for element in section["items"])


def without_actions(card: dict[str, Any], keep: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """The card with no buttons but those whose action is in ``keep``, and no
    fields; a composed card with nothing else left is None."""
    card = dict(card)
    if "actions" in card:
        actions = [button for button in card["actions"] if button["action"] in keep]
        if actions:
            card["actions"] = actions
        else:
            del card["actions"]
    if "sections" in card:
        sections = pruned_sections([{**section, "items": [
            element for element in section["items"] if element["kind"] != "field"
            and (element["kind"] != "button" or element["action"] in keep)]} for section in card["sections"]])
        if not sections:
            return None
        card["sections"] = sections
    return card


def has_code(card: dict[str, Any]) -> bool:
    """Whether a card holds what only a Conduit running card code draws:
    state, code, a bind, an on, a run button, a slider, stepper or
    segmented field, nested sections, or more sections than an older one
    draws."""
    if "state" in card or "code" in card:
        return True
    buttons = list(card.get("actions", []))
    sections = card.get("sections", [])
    if len(sections) > MAX_SECTIONS_FLAT:
        return True
    for section in sections:
        if any(key in section for key in ("in", "id", "columns", "label")) or \
                section.get("layout") in ("grid", "tabs") or not section["items"]:
            return True
        for element in section["items"]:
            if "bind" in element or "on" in element or element.get("input") in CODE_INPUTS:
                return True
            if element["kind"] == "button":
                buttons.append(element)
    return any("bind" in button or button["action"] == "run" for button in buttons)


def _without_handlers(card: dict[str, Any], notes: list[str] | None = None, path: str = "card") -> dict[str, Any]:
    """The card with no on and no run button: what's left when no code runs."""
    def button_kept(button: dict[str, Any]) -> bool:
        return button["action"] != "run"

    card = dict(card)
    dropped = False
    if "actions" in card:
        actions = [button for button in card["actions"] if button_kept(button)]
        dropped |= len(actions) != len(card["actions"])
        if actions:
            card["actions"] = actions
        else:
            del card["actions"]
    if "sections" in card:
        sections = []
        for section in card["sections"]:
            items = []
            for element in section["items"]:
                if element["kind"] == "button" and not button_kept(element):
                    dropped = True
                    continue
                if "on" in element:
                    dropped = True
                    element = {key: value for key, value in element.items() if key != "on"}
                items.append(element)
            sections.append({**section, "items": items})
        card["sections"] = pruned_sections(sections)
    if dropped:
        _note(notes, f"{path}: on and run buttons need code on the card, left out")
    return card


def _without_binds(card: dict[str, Any], notes: list[str] | None = None, path: str = "card") -> dict[str, Any]:
    """The card with no bind: what's left when there's no state or code to follow."""
    def unbound(element: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in element.items() if key != "bind"}

    dropped = any("bind" in element for section in card.get("sections", []) for element in section["items"]) or \
        any("bind" in button for button in card.get("actions", []))
    if not dropped:
        return card
    card = dict(card)
    if "actions" in card:
        card["actions"] = [unbound(button) for button in card["actions"]]
    if "sections" in card:
        # A table with no rows stood only for the ones its bind would bring.
        card["sections"] = pruned_sections([
            {**section, "items": [unbound(element) for element in section["items"]
                                  if element["kind"] != "table" or element["table"]["rows"]]}
            for section in card["sections"]])
    _note(notes, f"{path}: bind needs state or code on the card, left out")
    return card


def without_code(card: dict[str, Any], keep_layout: bool = False) -> dict[str, Any] | None:
    """The card as a Conduit that doesn't run card code draws it: no state,
    code, bind, on or run buttons, sliders and steppers as number fields and
    segmented as a choice, every section at the top as a row or a column,
    the first eight kept (with ``keep_layout``, the sections stay as they
    are). What's written in each element is its starting value, so the card
    still reads right. A composed card with nothing left is None."""
    card = {key: value for key, value in card.items() if key not in ("state", "code")}

    def plain(element: dict[str, Any]) -> dict[str, Any] | None:
        # A table with no rows stood only for the ones its bind would bring.
        if element.get("action") == "run" or (element.get("kind") == "table" and not element["table"]["rows"]):
            return None
        element = {key: value for key, value in element.items() if key not in ("bind", "on")}
        if element.get("input") in CODE_INPUTS:
            element["input"] = CODE_INPUTS[element["input"]]
            element.pop("step", None)
        return element

    if "actions" in card:
        actions = [kept for kept in (plain(button) for button in card["actions"]) if kept is not None]
        if actions:
            card["actions"] = actions
        else:
            del card["actions"]
    if "sections" in card:
        sections = []
        for section in card["sections"]:
            items = [kept for kept in (plain(element) for element in section["items"]) if kept is not None]
            if keep_layout:
                sections.append({**section, "items": items})
                continue
            if not items:
                continue
            flat = {key: value for key, value in section.items() if key in ("layout", "more")}
            if flat.get("layout") == "grid":
                flat["layout"] = "row"
            elif flat.get("layout") == "tabs":
                flat["layout"] = "column"
            sections.append({**flat, "items": items})
        if not keep_layout:
            sections = sections[:MAX_SECTIONS_FLAT]
        if not sections:
            return None
        card["sections"] = sections
    return card


def _old_chart(chart: dict[str, Any]) -> bool:
    return chart["kind"] in ("line", "bar", "area", "pie") and len(chart["labels"]) <= _OLD_LABELS


def has_charts(card: dict[str, Any]) -> bool:
    """Whether the card needs a Conduit that says CHARTS_FEATURE."""
    if "chart" in card and not _old_chart(card["chart"]):
        return True
    return any(element["kind"] in ("chart", "table") for section in card.get("sections", []) for element in section["items"])


def without_charts(card: dict[str, Any]) -> dict[str, Any]:
    """The card as a Conduit from before card-charts draws it: a chart of a
    newer kind as bars, its labels thinned to what one held, and a chart or a
    table inside a composed card as its words, in the same place."""
    card = dict(card)
    if "chart" in card and not _old_chart(card["chart"]):
        chart = card["chart"]
        count = len(chart["labels"])
        keep = range(count) if count <= _OLD_LABELS else \
            sorted({round(index * (count - 1) / (_OLD_LABELS - 1)) for index in range(_OLD_LABELS)})
        card["chart"] = {**chart, "kind": _OLD_CHARTS.get(chart["kind"], "bar"),
                         "labels": [chart["labels"][index] for index in keep],
                         "series": [{**line, "values": [line["values"][index] for index in keep]}
                                    for line in chart["series"][:MAX_CHART_SERIES]]}
    if "sections" in card:
        card["sections"] = [{**section, "items": [_data_words(element) if element["kind"] in ("chart", "table") else element
                                                  for element in section["items"]]} for section in card["sections"]]
    return card


def _data_words(element: dict[str, Any]) -> dict[str, Any]:
    """A chart or a table as a text element."""
    if element["kind"] == "table":
        rows = [", ".join(row) for row in [element["table"]["columns"], *element["table"]["rows"]]]
    else:
        chart = element["chart"]
        unit = f" {chart['unit']}" if chart.get("unit") else ""
        rows = [f"{label}: " + ", ".join(_number(line["values"][index]) for line in chart["series"]) + unit
                for index, label in enumerate(chart["labels"])]
    text = "; ".join(rows)
    if element.get("label"):
        text = f"{element['label']}: {text}"
    return {"kind": "text", "text": text if len(text) <= 500 else text[:499].rstrip() + "\u2026"}


def has_local_media(card: dict[str, Any]) -> bool:
    """Whether a card holds any gateway-local MEDIA: image."""
    if any(is_local_media(item["url"]) for item in card.get("media", [])):
        return True
    if any(is_local_media(frame["url"]) for frame in card.get("frames", [])):
        return True
    return any(element["kind"] == "image" and is_local_media(element["url"])
               for section in card.get("sections", []) for element in section["items"])


def without_local_media(card: dict[str, Any]) -> dict[str, Any] | None:
    """The card with gateway-local MEDIA: images removed; None if nothing is left."""
    card = dict(card)
    card.pop("frames", None)
    if "media" in card:
        kept = [item for item in card["media"] if not is_local_media(item["url"])]
        if not kept:
            return None
        card["media"] = kept
    if "sections" in card:
        sections = pruned_sections([{**section, "items": [
            element for element in section["items"]
            if not (element["kind"] == "image" and is_local_media(element["url"]))]}
            for section in card["sections"]])
        if not sections:
            return None
        card["sections"] = sections
    return card


def _diff_rules(diff: dict[str, Any], path: str, notes: list[str] | None = None) -> None:
    """A hunk keeps the lines a patch can hold (+, - or a space first) and
    goes when none is left; a binary file has no lines; an id is the host's."""
    if "id" in diff and not DIFF_ID.fullmatch(diff["id"]):
        del diff["id"]
        _note(notes, f"{path}.id: not an id the host gave, left out")
    for file in diff["files"]:
        if file.get("binary") and file.pop("hunks", None) is not None:
            _note(notes, f'{path}.files "{file["path"]}".hunks: a binary file shows no lines, left out')
        hunks = []
        for hunk in file.get("hunks", []):
            lines = [line for line in hunk["lines"] if line[:1] in ("+", "-", " ")]
            if len(lines) < len(hunk["lines"]):
                _note(notes, f'{path}.files "{file["path"]}": a line not starting with +, - or a space, left out')
            if lines:
                hunk["lines"] = lines
                hunks.append(hunk)
        if hunks:
            file["hunks"] = hunks
        else:
            file.pop("hunks", None)


REVIEW_ID = re.compile(r"rv-[0-9a-f]{16}")
WORK_REF = re.compile(r"W[0-9]{1,6}")


def _review_rules(review: dict[str, Any], path: str, notes: list[str] | None = None) -> dict[str, Any] | None:
    """A review the host keeps (its id), what it's for, and decisions each
    with two or more options of their own ids, an image's url https."""
    if not REVIEW_ID.fullmatch(review["id"]):
        _note(notes, f"{path}.id: not an id the host gave")
        return None
    if "for" in review and not WORK_REF.fullmatch(review["for"]):
        del review["for"]
        _note(notes, f"{path}.for: not a workstream ref like W3, left out")
    decisions = []
    seen_decisions: set[str] = set()
    for decision in review["decisions"]:
        where = f'{path}.decisions "{decision["id"]}"'
        if decision["id"] in seen_decisions:
            _note(notes, f"{where}: another decision has that id, left out")
            continue
        options = []
        seen_options: set[str] = set()
        recommended = False
        for option in decision["options"]:
            named = f'{where}.options "{option["id"]}"'
            if option["id"] in seen_options:
                _note(notes, f"{named}: another option has that id, left out")
                continue
            if option["kind"] == "image":
                if not _is_https(option.get("url", "")):
                    _note(notes, f"{named}: a picture needs an https url, left out")
                    continue
            elif option.pop("url", None) is not None:
                _note(notes, f"{named}.url: a page has no url, left out")
            if option.get("recommended"):
                if recommended:
                    del option["recommended"]
                    _note(notes, f"{named}.recommended: one option at most, left out")
                recommended = True
            seen_options.add(option["id"])
            options.append(option)
        if len(options) < 2:
            _note(notes, f"{where}: needs two options, left out")
            continue
        # Only a decision kept holds its id: a later one may still use it.
        seen_decisions.add(decision["id"])
        decision["options"] = options
        decisions.append(decision)
    if not decisions:
        _note(notes, f"{path}.decisions: none is left")
        return None
    review["decisions"] = decisions
    return review


# Follow-ups a tap sends as the user's message: never a command, a file
# reference or a shell line, so a tap can only ever ask.
_NEXT_MENTION = re.compile(r"@[\w/.~]")
NEXT_SCHEMA: dict[str, Any] = DEFINITION["board"]["next"]
LAYOUT_SCHEMA: dict[str, Any] = DEFINITION["board"]["layout"]


def normalize_next(value: Any, notes: list[str] | None = None) -> list[str]:
    """The follow-ups worth offering under a set of cards (the board's
    rules): each item checked as the schema's text, the ones that aren't a
    plain message and repeats dropped, then the first maxItems kept."""
    if not isinstance(value, list):
        if value is not None:
            _note(notes, "next: not a list of messages, left out")
        return []
    limit = NEXT_SCHEMA["maxItems"]
    kept: list[str] = []
    for index, raw in enumerate(value):
        text = _normalize(NEXT_SCHEMA["items"], raw, f"next[{index}]", notes)
        if text is _INVALID:
            continue
        if not plain_message(text):
            _note(notes, f"next[{index}]: \"{text}\" isn't a plain message, left out")
            continue
        if text.lower() in (other.lower() for other in kept):
            _note(notes, f"next[{index}]: \"{text}\" is there twice, kept once")
            continue
        if len(kept) == limit:
            _note(notes, f"next: at most {limit}, the rest were left out")
            break
        kept.append(text)
    return kept


def normalize_layout(value: Any, notes: list[str] | None = None) -> str | None:
    """tabs, or None for the default stack."""
    layout = _normalize(LAYOUT_SCHEMA, value, "layout", notes) if value is not None else _INVALID
    return "tabs" if layout == "tabs" else None


def _is_https(url: str) -> bool:
    return url[:8].lower() == "https://"


def normalize_local_media(text: str, limit: int | None = None) -> str | None:
    """A gateway-local image reference (``MEDIA:/path/shot.png``, POSIX
    absolute/``~/`` path, Windows ``~\\`` home-relative path, or Windows
    drive-letter path with an allowed image extension) normalized to
    ``MEDIA:<posix-path>``, or None when it isn't one."""
    raw_path = text[6:].lstrip() if text[:6].lower() == "media:" else text
    if _WINDOWS_DRIVE_PATH.match(raw_path) or raw_path.startswith("~\\"):
        raw_path = raw_path.replace("\\", "/")
    elif not (raw_path.startswith("/") or raw_path.startswith("~/")):
        return None
    if _LOCAL_MEDIA_BANNED.search(raw_path):
        return None
    segments = raw_path.split("/")
    if ".." in segments:
        return None
    basename = segments[-1]
    dot = basename.rfind(".")
    if dot <= 0 or basename[dot:].lower() not in MEDIA_IMAGE_EXTENSIONS:
        return None
    normalized = f"MEDIA:{raw_path}"
    if limit is not None and len(normalized) > limit:
        return None
    return normalized


def is_local_media(url: str) -> bool:
    return url.startswith("MEDIA:") and normalize_local_media(url) == url


def local_media_path(url: str) -> str:
    return url[6:] if url.startswith("MEDIA:") else ""


def _phone_ok(phone: str) -> bool:
    return bool(_PHONE.match(phone)) and 3 <= sum(char.isdigit() for char in phone) <= 20


def _place_rules(card: dict[str, Any], raw: dict[str, Any], path: str = "cards[0]",
                 notes: list[str] | None = None) -> dict[str, Any]:
    places = card["places"]
    if card["type"] == "place":
        if len(places) > 1:
            _note(notes, f"{path}.places: a place card shows one, the rest were left out")
        card["places"] = places[:1]
    # The phone loads photos over https only.
    for place in card["places"]:
        if "photo" in place and not _is_https(place["photo"]["url"]):
            del place["photo"]
            _note(notes, f'{path}.places "{place["name"]}".photo: not https, left out')
    route = card.pop("route", None)
    # Only a map carries a route (_TYPE_FIELDS), so this is for maps alone.
    if route is not None:
        given = raw.get("places")
        survived = isinstance(given, list) and len(given) == len(places)
        to, start = route["to"], route.get("from")
        if survived and to < len(places) and (start is None or (start < len(places) and start != to)):
            card["route"] = route
        else:
            _note(notes, f"{path}.route: its places aren't all there, left out")
    return card


def _table_rules(table: dict[str, Any], path: str, notes: list[str] | None) -> bool:
    """Keeps the rows with one cell per column; False when none has."""
    width = len(table["columns"])
    rows = []
    for row in table["rows"]:
        if len(row) == width:
            rows.append(row)
        else:
            # Rows the schema left out are gone by now, so the row is
            # named by its first cell rather than a place that moved.
            _note(notes, f"{path}.rows: the row starting \"{row[0] if row else ''}\" has {len(row)} cells "
                         f"for {width} columns, left out")
    table["rows"] = rows
    return bool(rows)


# Which kinds draw one series, never negative (but a waterfall's changes), and which need two.
_ONE_SERIES = ("pie", "donut", "waterfall", "histogram")
_TWO_SERIES = {"scatter": MAX_CHART_SERIES, "range": 2}


def max_series(kind: str) -> int:
    """How many series a chart of this kind draws."""
    if kind in _ONE_SERIES:
        return 1
    return MAX_HEATMAP_ROWS if kind == "heatmap" else _TWO_SERIES.get(kind, MAX_CHART_SERIES)


_NO_SERIES = ("no series has one value per label (a pie, donut or histogram needs one, never negative; "
              "scatter and range need two)")


def _chart_rules(chart: dict[str, Any], path: str = "cards[0].chart",
                 notes: list[str] | None = None) -> dict[str, Any] | None:
    count = len(chart["labels"])
    series = [line for line in chart["series"] if len(line["values"]) == count]
    kind = chart["kind"]
    if kind in _ONE_SERIES:
        series = series[:1]
        if series and kind != "waterfall" and any(value < 0 for value in series[0]["values"]):
            series = []
    elif kind != "heatmap":
        series = series[:_TWO_SERIES.get(kind, MAX_CHART_SERIES)]
        if kind in _TWO_SERIES and len(series) < 2:
            series = []
    if not series:
        return None
    if len(series) < len(chart["series"]):
        dropped = len(chart["series"]) - len(series)
        _note(notes, f"{path}.series: {dropped} left out: each needs one value per label, and a "
                     f"{kind} shows at most {len(series)}")
    chart["series"] = series
    return chart


# --- Diffs: a patch, a patch file or two texts, read into files and hunks -------

# The most a diff may hold, whatever it came in: a patch file's bytes or a
# patch's (or a text's) characters.
MAX_DIFF_INPUT = 2_000_000
# The longest before or after compared on the host, as the schema says.
MAX_COMPARED_TEXT = 20_000
# What a diff keeps: the files the schema lists, then the lines over all of
# them; past either, the card says how many more and the model hears why.
MAX_DIFF_LINES = 20_000
MAX_DIFF_LINE_CHARS = 1000
# A diff short enough for the card to carry whole (the chat's history, and
# so the model's context, holds it); a longer one is kept on the host and
# the card lists its files (``answer_diff``).
INLINE_DIFF_LINES = 150
INLINE_DIFF_FILES = 20
ANSWER_DIFF_FILES = 100
DIFF_ID = re.compile(r"cd-[0-9a-f]{16}")
_HUNK_HEAD = re.compile(r"^@@+ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@+ ?(.*)$")
_DIFF_INPUTS = ("patch", "patch_file", "before", "after")


def _prepared_diff(raw: dict[str, Any], notes: list[str] | None, path: str) -> dict[str, Any]:
    """A diff card's input read into the files and hunks the card keeps; a
    card already read (one an answer holds) stays as it is."""
    given = raw.get("diff")
    if not isinstance(given, dict) or ("files" in given and not any(key in given for key in _DIFF_INPUTS)):
        return raw
    try:
        files = read_diff(given)
    except DiffError as error:
        _note(notes, f"{path}.diff{error.where}: {error}")
        return {**raw, "diff": None}
    diff, problems = _kept(files)
    for problem in problems:
        _note(notes, f"{path}.diff: {problem}")
    return {**raw, "diff": diff}


class DiffError(ValueError):
    """Why a diff card's input can't be read; ``where`` names its field."""

    def __init__(self, message: str, where: str = "") -> None:
        super().__init__(message)
        self.where = where


def read_diff(given: dict[str, Any]) -> list[dict[str, Any]]:
    """The files a diff card's input changes, each with every hunk and its
    lines (``parse_patch``): from ``patch``, else ``patch_file``, else
    ``before`` and ``after``."""
    if isinstance(given.get("patch"), str) and given["patch"].strip():
        text = given["patch"]
        if len(text) > MAX_DIFF_INPUT:
            raise DiffError("over 2 MB; show a narrower diff (one folder or file)", ".patch")
        files = parse_patch(text, given.get("name"))
        if not files:
            raise DiffError("not a unified diff (no ---/+++ file lines or @@ hunks)", ".patch")
        return files
    if isinstance(given.get("patch_file"), str) and given["patch_file"].strip():
        files = parse_patch(read_patch_file(given["patch_file"]), given.get("name"))
        if not files:
            raise DiffError("not a unified diff (no ---/+++ file lines or @@ hunks), nothing shown", ".patch_file")
        return files
    before, after = given.get("before"), given.get("after")
    if before is not None or after is not None:
        for key, text in (("before", before), ("after", after)):
            if text is not None and not isinstance(text, str):
                raise DiffError("before and after are text", f".{key}")
        before, after = before or "", after or ""
        # difflib grows faster than the texts, so two long ones go as a
        # patch the shell made.
        if len(before) > MAX_COMPARED_TEXT or len(after) > MAX_COMPARED_TEXT:
            raise DiffError(f"over {MAX_COMPARED_TEXT:,} characters; diff them with the shell (diff -u) "
                            "and pass patch or patch_file")
        if before == after:
            raise DiffError("before and after are the same, nothing to show")
        name = clean_text(given["name"]) if isinstance(given.get("name"), str) else ""
        name = name[:200] or "Text"
        lines = difflib.unified_diff(before.splitlines(), after.splitlines(), f"a/{name}", f"b/{name}",
                                     lineterm="", n=3)
        files = parse_patch("\n".join(lines))
        if not files:
            raise DiffError("before and after have the same lines (only line endings differ), nothing to show")
        if not before:
            files[0]["status"] = "added"
        elif not after:
            files[0]["status"] = "deleted"
        return files
    raise DiffError("give patch, patch_file, or before and after")


def read_patch_file(path: Any) -> str:
    """A patch file on this host, up to 2 MB, as text."""
    if not isinstance(path, str):
        raise DiffError("not a path", ".patch_file")
    path = os.path.expanduser(clean_text(path))
    if not os.path.isabs(path):
        raise DiffError("give the file's absolute path", ".patch_file")
    try:
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        if os.path.getsize(path) > MAX_DIFF_INPUT:
            raise DiffError("over 2 MB; show a narrower diff (one folder or file)", ".patch_file")
        with open(path, "rb") as handle:
            data = handle.read(MAX_DIFF_INPUT + 1)
    except DiffError:
        raise
    except FileNotFoundError:
        raise DiffError("no such file on the Hermes host (if your terminal runs in a container or on another "
                        "machine, pass the diff as patch instead)", ".patch_file") from None
    except OSError:
        raise DiffError("can't be read on the Hermes host", ".patch_file") from None
    if b"\0" in data[:8000]:
        raise DiffError("not a unified diff (no ---/+++ file lines or @@ hunks), nothing shown", ".patch_file")
    return data.decode("utf-8", errors="replace")


def parse_patch(text: str, name: Any = None) -> list[dict[str, Any]]:
    """A unified diff's files, in order: each with its path (the new one),
    old_path for a rename, status, binary, the lines added and removed, and
    its hunks (old_start, new_start, context and lines, each starting with
    +, - or a space; tabs as four spaces). git diff, git show, gh pr diff
    and diff -u all read; anything between files (a commit's message, index
    lines) is skipped, and a patch of bare @@ hunks is one file, named
    ``name``."""
    lines = text.splitlines()
    files: list[dict[str, Any]] = []
    file: dict[str, Any] | None = None
    index = 0

    def start(path: str, old: str | None = None) -> dict[str, Any]:
        entry = {"path": path, "old": old or path, "status": "modified", "added": 0, "removed": 0, "hunks": [],
                 "headers": False}
        files.append(entry)
        return entry

    while index < len(lines):
        line = lines[index]
        if line.startswith("diff --git "):
            old, new = _git_paths(line[len("diff --git "):])
            file = start(new, old)
        elif line.startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ "):
            old, new = _header_path(line[4:]), _header_path(lines[index + 1][4:])
            if file is None or file["hunks"] or file["headers"]:
                file = start(new or old or "file", old or new)
            if old is None:
                file["status"] = "added"
            elif new is None:
                file["status"] = "deleted"
            else:
                file["path"], file["old"] = new, old
            file["headers"] = True
            index += 1
        elif file is not None and not file["hunks"] and line.startswith("new file mode"):
            file["status"] = "added"
        elif file is not None and not file["hunks"] and line.startswith("deleted file mode"):
            file["status"] = "deleted"
        elif file is not None and not file["hunks"] and line.startswith("rename from "):
            file["old"] = _unquoted(line[len("rename from "):])
        elif file is not None and not file["hunks"] and line.startswith("rename to "):
            file["path"] = _unquoted(line[len("rename to "):])
        elif file is not None and (line.startswith("Binary files ") or line == "GIT binary patch"):
            file["binary"] = True
        elif _HUNK_HEAD.match(line):
            if file is None:
                file = start(clean_text(name)[:300] if isinstance(name, str) and clean_text(name) else "Changes")
                file["headers"] = True
            index = _read_hunk(lines, index, file)
            continue
        index += 1
    result = []
    for entry in files:
        if not entry["hunks"] and not entry.get("binary") and entry["old"] == entry["path"] \
                and entry["status"] == "modified" and not entry["headers"]:
            # A diff --git line with nothing under it (a mode change): no
            # changes to show.
            continue
        result.append(_file(entry))
    return result


def _read_hunk(lines: list[str], index: int, file: dict[str, Any]) -> int:
    """Reads the hunk whose @@ line is at ``index`` into ``file``; answers
    the index after it. Its lines are counted by the @@ line's lengths, so a
    removed line that reads like a file header stays in the hunk."""
    head = _HUNK_HEAD.match(lines[index])
    old_start, old_count = int(head.group(1)), int(head.group(2) or "1")
    new_start, new_count = int(head.group(3)), int(head.group(4) or "1")
    hunk = {"old_start": old_start, "new_start": new_start, "lines": []}
    context = clean_text(head.group(5))
    if context:
        hunk["context"] = context[:200]
    index += 1
    while index < len(lines) and (old_count > 0 or new_count > 0):
        line = lines[index]
        kind = line[:1]
        if kind == "\\":
            index += 1
            continue
        if kind == "-":
            old_count -= 1
            file["removed"] += 1
        elif kind == "+":
            new_count -= 1
            file["added"] += 1
        elif kind == " " or line == "":
            # A context line some tools wrote with its space trimmed.
            old_count -= 1
            new_count -= 1
            kind = " "
        else:
            break
        hunk["lines"].append(kind + _line_text(line[1:]))
        index += 1
    while index < len(lines) and lines[index].startswith("\\"):
        index += 1
    if hunk["lines"]:
        file["hunks"].append(hunk)
    return index


def _line_text(text: str) -> str:
    text = text.expandtabs(4)
    if len(text) > MAX_DIFF_LINE_CHARS:
        text = text[:MAX_DIFF_LINE_CHARS - 1] + "\u2026"
    return text


def _file(entry: dict[str, Any]) -> dict[str, Any]:
    file: dict[str, Any] = {"path": entry["path"][:300], "status": entry["status"]}
    if entry["old"] != entry["path"] and entry["status"] == "modified":
        file["status"] = "renamed"
        file["old_path"] = entry["old"][:300]
    if entry.get("binary"):
        file["binary"] = True
    file["added"], file["removed"] = entry["added"], entry["removed"]
    if entry["hunks"] and not entry.get("binary"):
        file["hunks"] = entry["hunks"]
    return file


def _git_paths(rest: str) -> tuple[str, str]:
    """The a/ and b/ paths of a ``diff --git`` line, quoted or not."""
    if rest.startswith('"'):
        parts = re.findall(r'"((?:\\.|[^"\\])*)"|(\S+)', rest)
        names = [_unquoted(f'"{quoted}"') if quoted else plain for quoted, plain in parts]
        if len(names) >= 2:
            return _strip_side(names[0], "a/"), _strip_side(names[1], "b/")
    # Unquoted: the two halves are the same path unless it was renamed;
    # split where " b/" starts the second.
    cut = rest.rfind(" b/")
    if cut > 0:
        return _strip_side(rest[:cut], "a/"), _strip_side(rest[cut + 1:], "b/")
    half = rest.split(" ", 1)
    return _strip_side(half[0], "a/"), _strip_side(half[-1], "b/")


def _header_path(text: str) -> str | None:
    """The path of a ---/+++ line: None for /dev/null; a timestamp after a
    tab (diff -u) and git's a/ or b/ taken off."""
    text = text.split("\t", 1)[0].rstrip()
    text = _unquoted(text)
    if text == "/dev/null":
        return None
    for side in ("a/", "b/"):
        if text.startswith(side):
            return text[len(side):]
    return text


def _strip_side(path: str, side: str) -> str:
    path = _unquoted(path.strip())
    return path[len(side):] if path.startswith(side) else path


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13}


def _unquoted(text: str) -> str:
    """A path git quoted: C escapes read, octal ones as the UTF-8 bytes of
    a name like caf\\303\\251.txt (core.quotePath)."""
    text = text.strip()
    if len(text) < 2 or text[0] != text[-1] or text[0] != '"':
        return text
    out = bytearray()
    for octal, named, plain in re.findall(r'\\([0-7]{1,3})|\\(.)|([^\\]+)', text[1:-1], re.S):
        if octal:
            out.append(int(octal, 8) & 0xFF)
        elif named in _C_ESCAPES:
            out.append(_C_ESCAPES[named])
        elif named:
            out.extend(named.encode())
        else:
            out.extend(plain.encode())
    return out.decode("utf-8", errors="replace")


def _kept(files: list[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """The diff a card keeps: the first files the schema lists, and their
    lines up to MAX_DIFF_LINES, with totals over every file; and what was
    left out, for the model."""
    limit = CARD_SCHEMA["properties"]["diff"]["properties"]["files"]["maxItems"]
    problems = []
    added = sum(file["added"] for file in files)
    removed = sum(file["removed"] for file in files)
    listed = files[:limit]
    budget = MAX_DIFF_LINES
    cut = False
    for file in listed:
        kept = []
        for hunk in file.get("hunks", []):
            if budget <= 0:
                file["cut"] = cut = True
                break
            if len(hunk["lines"]) > budget:
                hunk["lines"] = hunk["lines"][:budget]
                file["cut"] = cut = True
            budget -= len(hunk["lines"])
            kept.append(hunk)
        if "hunks" in file:
            if kept:
                file["hunks"] = kept
            else:
                del file["hunks"]
    diff: dict[str, Any] = {"files": listed, "added": added, "removed": removed}
    if len(files) > limit:
        diff["more_files"] = len(files) - limit
        problems.append(f"{len(files)} files, the first {limit} are listed")
    if cut:
        problems.append(f"only the first {MAX_DIFF_LINES} lines are shown")
    long_lines = sum(1 for file in listed for hunk in file.get("hunks", []) for line in hunk["lines"]
                     if line.endswith("\u2026") and len(line) == MAX_DIFF_LINE_CHARS + 1)
    if long_lines:
        problems.append(f"{long_lines} lines over {MAX_DIFF_LINE_CHARS} characters were cut")
    return diff, problems


def diff_lines(diff: dict[str, Any]) -> int:
    """How many lines a diff's hunks hold."""
    return sum(len(hunk["lines"]) for file in diff["files"] for hunk in file.get("hunks", []))


def carries_whole(diff: dict[str, Any]) -> bool:
    """Whether a card can carry this diff whole."""
    return diff_lines(diff) <= INLINE_DIFF_LINES and len(diff["files"]) <= INLINE_DIFF_FILES


def answer_diff(diff: dict[str, Any], diff_id: str | None) -> dict[str, Any]:
    """What a card carries of a diff too long to carry whole: its files
    (the first ANSWER_DIFF_FILES) without their hunks, the totals, and the
    id the host keeps the whole diff under (none when it couldn't)."""
    files = [{key: value for key, value in file.items() if key != "hunks"}
             for file in diff["files"][:ANSWER_DIFF_FILES]]
    answer: dict[str, Any] = {"files": files, "added": diff["added"], "removed": diff["removed"]}
    more = diff.get("more_files", 0) + max(0, len(diff["files"]) - ANSWER_DIFF_FILES)
    if more:
        answer["more_files"] = more
    if diff_id:
        answer["id"] = diff_id
    return answer


# --- Markdown, for a screen or client that doesn't draw cards -----------------

_MODE_FLAGS = {"driving": "d", "walking": "w", "transit": "r"}


def fallback_markdown(cards: list[dict[str, Any]]) -> str:
    """The cards as Markdown: what a phone that doesn't draw them, or another
    client reading the chat, shows instead."""
    parts = [_card_markdown(card) for card in cards]
    return "\n\n".join(part for part in parts if part)


def _card_markdown(card: dict[str, Any]) -> str:
    lines = []
    if card.get("title"):
        lines.append(f"### {_escape(card['title'])}")
    kind = card.get("type")
    if kind in _INFO_MARKDOWN:
        lines.extend(_INFO_MARKDOWN[kind](card))
        lines.extend(_actions_markdown(card.get("actions", [])))
        if card.get("source"):
            lines.append(f"_From {_sourced_name(card['source'])}_")
        return "\n\n".join(line for line in lines if line)
    for place in card["places"]:
        lines.append(_place_markdown(place))
    route = card.get("route")
    places = card["places"]
    # Normalized cards always name places in the list; a card from anywhere
    # else just loses its directions link.
    if route and not all(0 <= index < len(places) for index in (route.get("to", -1), route.get("from", 0))):
        route = None
    if route:
        to = places[route["to"]]
        mode = route.get("mode", "driving")
        query = [("daddr", _maps_query(to))]
        if "from" in route:
            query.insert(0, ("saddr", _maps_query(places[route["from"]])))
        label = f"Directions to {_escape(to['name'])}"
        if mode in _MODE_FLAGS:
            # Apple Maps links have no cycling directions, so a cycling
            # route's link names no mode rather than the wrong one.
            query.append(("dirflg", _MODE_FLAGS[mode]))
            label += f" ({mode})"
        link = "https://maps.apple.com/?" + "&".join(f"{key}={quote(value, safe=',')}" for key, value in query)
        lines.append(f"[{label}]({link})")
    lines.extend(_actions_markdown(card.get("actions", [])))
    return "\n\n".join(line for line in lines if line)


def _place_markdown(place: dict[str, Any]) -> str:
    head = f"**{_escape(place['name'])}**"
    if place.get("address"):
        head += f" · {_escape(place['address'])}"
    lines = [head]
    facts = []
    rating = place.get("rating")
    if rating:
        text = f"★ {rating['value']:g}"
        if "count" in rating:
            text += f" ({rating['count']:,})"
        facts.append(f"{text} · {_sourced(rating)}")
    for key in ("hours", "price"):
        fact = place.get(key)
        if fact:
            facts.append(f"{_escape(fact['text'])} · {_sourced(fact)}")
    if facts:
        lines.append(" — ".join(facts))
    if place.get("note"):
        lines.append(f"_{_escape(place['note'])}_")
    lines.append(f"[Open in Apple Maps](https://maps.apple.com/?{_maps_params(place)})")
    return "  \n".join(lines)


def _stats_markdown(card: dict[str, Any]) -> list[str]:
    rows = []
    for stat in card["stats"]:
        row = f"- **{_escape(stat['label'])}:** {_escape(stat['value'])}"
        if stat.get("change"):
            row += f" ({_escape(stat['change'])})"
        if stat.get("detail"):
            row += f", {_escape(stat['detail'])}"
        rows.append(row)
    return ["\n".join(rows)]


def _chart_markdown(card: dict[str, Any]) -> list[str]:
    chart = card["chart"]
    unit = f" ({_escape(chart['unit'])})" if chart.get("unit") else ""
    names = [_escape(line.get("name", "Value")) + unit for line in chart["series"]]
    rows = ["| | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for index, label in enumerate(chart["labels"]):
        values = " | ".join(_number(line["values"][index]) for line in chart["series"])
        rows.append(f"| {_escape(label)} | {values} |")
    return ["\n".join(rows)]


_CONDITIONS = {"clear": "Clear", "partly_cloudy": "Partly cloudy", "cloudy": "Cloudy", "fog": "Fog",
               "drizzle": "Drizzle", "rain": "Rain", "heavy_rain": "Heavy rain", "thunderstorm": "Thunderstorms",
               "snow": "Snow", "sleet": "Sleet", "wind": "Windy"}


def _weather_markdown(card: dict[str, Any]) -> list[str]:
    weather = card["weather"]
    degree = "°" + weather["unit"]
    lines = []
    now = weather.get("now")
    if now:
        line = f"**{_number(now['temp'])}{degree}**, {_condition_name(now['condition'])}"
        if weather.get("place"):
            line = f"{_escape(weather['place'])}: {line}"
        if now.get("text"):
            line += f". {_escape(now['text'])}"
        lines.append(line)
    elif weather.get("place"):
        lines.append(f"**{_escape(weather['place'])}**")
    if weather.get("hours"):
        lines.append(" · ".join(f"{_escape(hour['time'])} {_number(hour['temp'])}{degree}{_condition(hour)}{_precip(hour)}"
                                for hour in weather["hours"]))
    if weather.get("days"):
        rows = []
        for day in weather["days"]:
            row = f"- **{_escape(day['day'])}:** {_number(day['low'])}–{_number(day['high'])}{degree}"
            if day.get("condition"):
                row += f", {_condition_name(day['condition'])}"
            rows.append(row + _precip(day))
        lines.append("\n".join(rows))
    return lines


def _condition(entry: dict[str, Any]) -> str:
    condition = entry.get("condition")
    return f" {_condition_name(condition).lower()}" if condition else ""


def _condition_name(condition: str) -> str:
    return _CONDITIONS.get(condition) or _escape(condition)


def _precip(entry: dict[str, Any]) -> str:
    return f" ({entry['precip']}% chance of rain)" if entry.get("precip") else ""


def _comparison_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    for option in card["options"]:
        head = f"**{_escape(option['name'])}**"
        if option.get("recommended"):
            head += " (recommended)"
        lines = [head]
        if option.get("summary"):
            lines.append(_escape(option["summary"]))
        lines.extend(f"{_escape(fact['label'])}: {_escape(fact['value'])}" for fact in option.get("facts", []))
        lines.extend(f"+ {_escape(pro)}" for pro in option.get("pros", []))
        lines.extend(f"− {_escape(con)}" for con in option.get("cons", []))
        parts.append("  \n".join(lines))
    return parts


def _steps_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    if card.get("needs"):
        parts.append("\n".join(f"- {_escape(need)}" for need in card["needs"]))
    rows = []
    for number, step in enumerate(card["steps"], start=1):
        row = f"{number}. {_escape(step['text'])}"
        if step.get("timer"):
            row += f" ({_duration(step['timer'])})"
        rows.append(row)
    parts.append("\n".join(rows))
    return parts


def _duration(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = [f"{hours} h" if hours else "", f"{minutes} min" if minutes else "", f"{seconds} s" if seconds else ""]
    return " ".join(part for part in parts if part)


def _number(value: float) -> str:
    """Plain digits, never an exponent: up to four decimals, trailing zeros dropped."""
    text = f"{value:,.4f}".rstrip("0").rstrip(".")
    if text in ("0", "-0") and value:
        # Too small for four decimals: as many as it takes.
        text = f"{value:.12f}".rstrip("0")
    return "0" if text in ("-0", "") else text


def _media_tag(path: str) -> str:
    return f"MEDIA:`{path}`" if any(ch in path for ch in " \t()[]") else f"MEDIA:{path}"


def _media_markdown(card: dict[str, Any]) -> list[str]:
    rows = []
    for item in card["media"]:
        if is_local_media(item["url"]):
            tag = _media_tag(local_media_path(item["url"]))
            meta = []
            if item.get("title"):
                meta.append(f"**{_escape(item['title'])}**")
            if item.get("by"):
                meta.append(_escape(item["by"]))
            if item.get("caption"):
                meta.append(_escape(item["caption"]))
            rows.append(f"{' · '.join(meta)}\n{tag}" if meta else tag)
            continue
        name = _escape(item.get("title") or _MEDIA_KINDS[item["kind"]])
        row = f"- [{name}]({item['url']})"
        if item.get("by"):
            row += f" · {_escape(item['by'])}"
        if item.get("duration"):
            row += f" ({_duration(item['duration'])})"
        if item.get("caption"):
            row += f": {_escape(item['caption'])}"
        rows.append(row)
    return ["\n".join(rows)]


_MEDIA_KINDS = {"image": "Photo", "video": "Video", "audio": "Audio"}


def _contact_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    for person in card["people"]:
        head = f"**{_escape(person['name'])}**"
        if person.get("detail"):
            head += f" · {_escape(person['detail'])}"
        lines = [head]
        lines.extend(_escape(person[key]) for key in ("phone", "email", "address") if person.get(key))
        if person.get("url"):
            lines.append(f"[Website]({person['url']})")
        if person.get("note"):
            lines.append(f"_{_escape(person['note'])}_")
        if person.get("message"):
            lines.append(f"Text to send: {_escape(person['message'])}")
        parts.append("  \n".join(lines))
    return parts


_PHASES = {"waiting": "Not started", "active": "", "done": "Done", "problem": "Problem"}


def _status_markdown(card: dict[str, Any]) -> list[str]:
    status = card["status"]
    head = f"**{_escape(status['state'])}**"
    phase = _PHASES.get(status.get("phase", "active"), "")
    if phase and phase.lower() != status["state"].lower():
        head += f" ({phase})"
    facts = []
    if "progress" in status:
        # Done is complete, as Conduit draws it, whatever was last reported.
        facts.append(f"{100 if status.get('phase') == 'done' else round(status['progress'] * 100)}%")
    if status.get("eta"):
        facts.append(_escape(status["eta"]))
    if facts:
        head += " · " + " · ".join(facts)
    lines = [head]
    if status.get("detail"):
        lines.append(_escape(status["detail"]))
    if status.get("milestones"):
        lines.append(" → ".join(("✓ " if stage.get("done") else "") + _escape(stage["label"])
                                for stage in status["milestones"]))
    return ["  \n".join(lines)]


def _table_markdown(card: dict[str, Any]) -> list[str]:
    table = card["table"]
    rows = ["| " + " | ".join(_escape(name) for name in table["columns"]) + " |",
            "|" + "---|" * len(table["columns"])]
    rows.extend("| " + " | ".join(_escape(cell) for cell in row) + " |" for row in table["rows"])
    return ["\n".join(rows)]


def _timeline_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    for day in card["timeline"]:
        head = f"**{_escape(day['label'])}**"
        if day.get("title"):
            head += f" · {_escape(day['title'])}"
        rows = [head]
        for stop in day["stops"]:
            row = "- "
            if stop.get("time"):
                row += f"{_escape(stop['time'])}: "
            row += _escape(stop["text"])
            if stop.get("place"):
                row += f" ([{_escape(stop['place'])}](https://maps.apple.com/?q={quote(stop['place'], safe=',')}))"
            if stop.get("note"):
                row += f". _{_escape(stop['note'])}_"
            rows.append(row)
        parts.append("\n".join(rows))
    return parts


def _checklist_markdown(card: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    rows: list[str] = []
    group = None
    for item in card["checklist"]:
        if item.get("group") != group:
            if rows:
                parts.append("\n".join(rows))
            group = item.get("group")
            rows = [f"**{_escape(group)}**"] if group else []
        rows.append(f"- [ ] {_escape(item['text'])}")
    if rows:
        parts.append("\n".join(rows))
    return parts


def _list_markdown(card: dict[str, Any]) -> list[str]:
    rows = []
    for number, item in enumerate(card["list"], start=1):
        name = _escape(item["title"])
        if item.get("url"):
            name = f"[{name}]({item['url']})"
        row = f"{number}. **{name}**" if card.get("ranked") else f"- **{name}**"
        if item.get("value"):
            row += f" · {_escape(item['value'])}"
        if item.get("detail"):
            row += f": {_escape(item['detail'])}"
        rows.append(row)
    return ["\n".join(rows)]


def _progress_markdown(card: dict[str, Any]) -> list[str]:
    rows = []
    for item in card["progress"]:
        unit = f" {_escape(item['unit'])}" if item.get("unit") else ""
        share = round(min(item["value"] / item["goal"], 1) * 100)
        rows.append(f"- **{_escape(item['label'])}:** {_number(item['value'])} of {_number(item['goal'])}{unit} "
                    f"({share}%)")
    return ["\n".join(rows)]


_TONES = {"tip": "Tip", "note": "Note", "warning": "Warning"}


def _callout_markdown(card: dict[str, Any]) -> list[str]:
    callout = card["callout"]
    return [f"> **{_TONES[callout.get('tone', 'note')]}:** {_escape(callout['text'])}"]


# How many files and lines a diff's Markdown shows, so a reply stays a reply.
MARKDOWN_DIFF_FILES = 20
MARKDOWN_DIFF_LINES = 40
# What the diff's Markdown holds at most, so a card's Markdown limit never
# cuts it inside its fence.
MARKDOWN_DIFF_CHARS = 6000
_DIFF_STATUS = {"added": " (new)", "deleted": " (deleted)", "renamed": "", "modified": ""}


def _diff_markdown(card: dict[str, Any]) -> list[str]:
    diff = card["diff"]
    files = diff["files"]
    count = len(files) + diff.get("more_files", 0)
    parts = [f"**+{diff['added']:,} \u2212{diff['removed']:,}** in {count:,} file{'s' if count != 1 else ''}"]
    rows = []
    for file in files[:MARKDOWN_DIFF_FILES]:
        name = _escape(file["path"])
        if file["status"] == "renamed" and file.get("old_path"):
            name = f"{_escape(file['old_path'])} \u2192 {name}"
        row = f"- {name}{_DIFF_STATUS[file['status']]}"
        if file.get("binary"):
            row += " · binary"
        elif file["added"] or file["removed"]:
            row += f" · +{file['added']:,} \u2212{file['removed']:,}"
        elif file["status"] == "renamed":
            row += " · renamed"
        rows.append(row)
    more = count - min(len(files), MARKDOWN_DIFF_FILES)
    if more:
        rows.append(f"- and {more:,} more file{'s' if more != 1 else ''}")
    parts.append("\n".join(rows))
    body: list[str] = []
    left = MARKDOWN_DIFF_LINES
    room = MARKDOWN_DIFF_CHARS - sum(len(part) + 2 for part in parts) - 40
    total = diff_lines(diff)
    shown_lines = 0
    for file in files:
        if left <= 0 or not file.get("hunks"):
            continue
        old = file.get("old_path", file["path"])
        heads = ["--- /dev/null" if file["status"] == "added" else f"--- a/{old}",
                 "+++ /dev/null" if file["status"] == "deleted" else f"+++ b/{file['path']}"]
        for hunk in file["hunks"]:
            if left <= 0:
                break
            shown = []
            used = sum(len(line) + 1 for line in heads) + len(hunk.get("context") or "") + 40
            full = False
            for line in hunk["lines"][:left]:
                if used + len(line) + 1 > room:
                    full = True
                    break
                shown.append(line)
                used += len(line) + 1
            if not shown:
                left = 0
                break
            olds = sum(1 for line in shown if line[0] != "+")
            news = sum(1 for line in shown if line[0] != "-")
            head = f"@@ -{hunk['old_start']},{olds} +{hunk['new_start']},{news} @@"
            body.extend(heads)
            heads = []
            body.append(f"{head} {hunk['context']}" if hunk.get("context") else head)
            body.extend(shown)
            room -= used
            left = 0 if full else left - len(shown)
            shown_lines += len(shown)
    if body:
        fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", "\n".join(body))), default=0))
        parts.append(f"{fence}diff\n" + "\n".join(body) + f"\n{fence}")
        hidden = total - shown_lines
        if hidden > 0:
            parts.append(f"_\u2026 {hidden:,} more line{'s' if hidden != 1 else ''}_")
    return parts


def _composed_markdown(card: dict[str, Any]) -> list[str]:
    parts = []
    for section in card["sections"]:
        rows = [f"**{_escape(section['label'])}**"] if section.get("label") else []
        join = "  \n" if section.get("layout") not in ("row", "grid") else " · "
        for element in section["items"]:
            row = _element_markdown(element) if element["kind"] != "button" else ""
            if element["kind"] in ("chart", "table"):
                # A Markdown table stands on its own.
                parts.extend([join.join(rows), row] if rows else [row])
                rows = []
            elif row:
                rows.append(row)
        if rows:
            parts.append(join.join(rows))
    # A run button works only on the device: nothing to say in its place.
    buttons = [element for section in card["sections"] for element in section["items"]
               if element["kind"] == "button" and element["action"] != "run"]
    return parts + _actions_markdown(buttons)


def _element_markdown(element: dict[str, Any]) -> str:
    kind = element["kind"]
    if kind == "text":
        text = _escape(element["text"])
        role = element.get("role", "body")
        if role == "heading":
            return f"**{text}**"
        if role == "caption":
            return f"_{text}_"
        if role == "mono":
            fence = "`" * (1 + max((len(run) for run in re.findall(r"`+", element["text"])), default=0))
            return f"{fence} {element['text']} {fence}"
        return text
    if kind in ("chart", "table"):
        rows = (_chart_markdown if kind == "chart" else _table_markdown)(element)
        return (f"**{_escape(element['label'])}**\n\n" if element.get("label") else "") + rows[0]
    if kind == "metric":
        row = f"**{_escape(element['value'])}**"
        if element.get("label"):
            row = f"{_escape(element['label'])}: {row}"
        if element.get("change"):
            row += f" ({_escape(element['change'])})"
        return row
    if kind == "badge":
        return f"[{_escape(element['text'])}]"
    if kind == "image":
        if is_local_media(element["url"]):
            tag = _media_tag(local_media_path(element["url"]))
            return f"{_escape(element['label'])}: {tag}" if element.get("label") else tag
        return f"![{_escape(element.get('label', ''))}]({element['url']})"
    if kind == "progress":
        share = f"{round(element['progress'] * 100)}%"
        return f"{_escape(element['label'])}: {share}" if element.get("label") else share
    if kind == "divider":
        return "\u2014"
    if kind == "field":
        name = _escape(element.get("label") or element["id"])
        value = element.get("value")
        if element["input"] in ("choice", "segmented"):
            options = " / ".join(_escape(option) for option in element["options"])
            return f"**{name}:** {_escape(value)} ({options})" if value else f"**{name}:** {options}"
        return f"**{name}:** {_escape(value)}" if value else f"**{name}:**"
    return ""


def _actions_markdown(buttons: list[dict[str, Any]]) -> list[str]:
    """Buttons as Markdown: a link opens, text to copy shows, and what a tap
    or a message would say is a reply the user can type instead."""
    rows = []
    replies = []
    for button in buttons:
        label = _escape(button["label"])
        action = button["action"]
        if action == "open":
            if _is_https(button["target"]):
                rows.append(f"[{label}]({button['target']})")
            else:
                rows.append(f"{label}: {_escape(button['target'])}")
        elif action == "copy":
            rows.append(f"{label}: {_escape(button['target'])}")
        elif action == "send":
            replies.append(_escape(button["target"]))
        elif action == "tap":
            replies.append(label)
    if replies:
        rows.append("Reply " + " or ".join(f"_{reply}_" for reply in replies))
    return ["  \n".join(rows)] if rows else []


_MARK_WORDS = {"approve": "approved", "skip": "skipped"}


def _review_markdown(card: dict[str, Any]) -> list[str]:
    """The decisions and their options, for where the review can't be drawn:
    marking happens in Conduit."""
    review = card["review"]
    parts = [f"_Round {review['round']}_" if review["round"] > 1 else ""]
    for decision in review["decisions"]:
        head = f"**{_escape(decision['title'])}**"
        if decision.get("text"):
            head += f": {_escape(decision['text'])}"
        options = []
        for option in decision["options"]:
            line = f"{_escape(option['id'])} · {_escape(option['label'])}"
            if option["kind"] == "image":
                line = f"[{line}]({option['url']})"
            if option.get("recommended"):
                line += " (recommended)"
            if option.get("text"):
                line += f": {_escape(option['text'])}"
            options.append(f"- {line}")
        parts.append(head + "\n" + "\n".join(options))
    for entry in review.get("settled", []):
        choice = f": {_escape(entry['choice'])}" if entry.get("choice") else ""
        parts.append(f"_{_escape(entry['title'])}{choice}, {_MARK_WORDS[entry['mark']]} earlier_")
    parts.append("_Marking these takes a Conduit chat: ask there to see the options._")
    return parts


_INFO_MARKDOWN = {"review": _review_markdown, "composed": _composed_markdown, "diff": _diff_markdown, "stats": _stats_markdown, "chart": _chart_markdown, "weather": _weather_markdown,
                  "comparison": _comparison_markdown, "steps": _steps_markdown, "media": _media_markdown,
                  "contact": _contact_markdown, "status": _status_markdown, "table": _table_markdown,
                  "timeline": _timeline_markdown, "checklist": _checklist_markdown, "list": _list_markdown,
                  "progress": _progress_markdown, "callout": _callout_markdown}


def _sourced_name(source: dict[str, Any]) -> str:
    name = _escape(source["name"])
    return f"[{name}]({source['url']})" if source.get("url") else name


def _sourced(fact: dict[str, Any]) -> str:
    source = _escape(fact["source"])
    return f"[{source}]({fact['url']})" if fact.get("url") else source


def _maps_query(place: dict[str, Any]) -> str:
    if "lat" in place and "lon" in place:
        return f"{place['lat']:.6f},{place['lon']:.6f}"
    return ", ".join(part for part in (place["name"], place.get("address")) if part)


def _maps_params(place: dict[str, Any]) -> str:
    params = [("q", place["name"])]
    if "lat" in place and "lon" in place:
        params.append(("ll", f"{place['lat']:.6f},{place['lon']:.6f}"))
    elif place.get("address"):
        params.append(("address", place["address"]))
    return "&".join(f"{key}={quote(value, safe=',')}" for key, value in params)


# A backslash and brackets are written as character references, never
# backslash-escaped: Hermes Desktop turns `\(…\)` and `\[…\]` into math
# before it parses Markdown, so a title with two bracketed parts showed the
# span between them as KaTeX (notifier#1192). CommonMark decodes a reference
# as plain text, so with no literal backslash or bracket left none of that
# can match. A dollar is escaped, which every math reader here (Hermes
# Desktop's remark-math, Conduit's InlineMath and replyMath) takes as text.
_ENTITIES = {c: f"&#{ord(c)};" for c in "\\[]"}


def _escape(text: str) -> str:
    return re.sub(r"([`*_<>|$])|([\\\[\]])",
                  lambda m: "\\" + m.group(1) if m.group(1) else _ENTITIES[m.group(2)], text)


def open_fence(text: str) -> str | None:
    """The code fence a Markdown text leaves open at its end, if any; a
    composed card's mono element (inline code fenced on its own line, opened
    and closed there) is no fence. The tap note's clip and the answer's
    (present_store.clip_markdown) both read it."""
    fence = None
    for line in text.split("\n"):
        run = re.match(r"`{3,}", line)
        if not run:
            continue
        rest = line[len(run.group()):]
        if fence is None:
            if not (rest.strip() and rest.rstrip().endswith(run.group())):
                fence = run.group()
        elif run.group() == fence and not rest.strip():
            fence = None
    return fence
