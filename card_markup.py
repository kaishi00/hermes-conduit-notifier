"""Cards written straight into a reply: a fenced ``ui`` block of JSX-style
tags, compiled to the composed card conduit_show would have drawn.

Hermes writes the block as part of its answer, so a card costs no tool call
and draws while the reply streams: Conduit sends the markup it has so far to
``POST /boards/ui`` (dashboard/api/boards.py) and draws the card that comes
back, first with each part whose tag has closed, then whole. There is one
compiler, here on the host, and what it makes goes through ``card_schema``
as every card does, so a card in a reply can do nothing a conduit_show card
can't, and both Conduits draw the same one.

A block holds one card::

    <Card title="Bagels" live="bagels">
      <State servings={4} />
      <Script>function derive(s) { return { flour: 125 * s.servings } }</Script>
      <Slider bind="servings" min={1} max={24} label="Servings" />
      <Row>
        <Metric label="Flour" value={`${flour} g`} start="500 g" />
      </Row>
    </Card>

A value in braces is a literal (a number, true, a quoted text, a list of
those) or else an expression that follows the card's state: a bind of the
composed card. ``<Image query="sesame bagel">`` is a picture the host finds
(card_pictures), and ``<Data name="temp" tool=… args=… path=… start={72} />``
a state value filled from a tool's answer (card_data). A bound value's starting value is ``start``, or is worked out when the
expression only names state values. ``Column``, ``Row``, ``Grid`` and
``Tabs`` hold the rest; more elements than a section takes go on in the next.

Without ``final`` the block is still being written: a tag cut short, and an
element not closed yet, wait for the rest, and an open box shows what it
has. What was wrong in a finished block is told to Hermes at the chat's next
turn (``problems_note``, from the pre_llm_call hook).
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, NamedTuple

from . import card_data, card_pictures, card_schema

FENCE_INFO = "ui"
# A Conduit that draws ``ui`` blocks says this in its exchange.
FEATURE = "ui-cards"
MAX_MARKUP = 32_000
MAX_BLOCKS = 12
MAX_REPLY = 400_000
# Boxes past this deep add nothing (card_schema.MAX_DEPTH) and are read flat.
MAX_NESTING = 32
MAX_ITEMS = 6
MAX_PICTURES = 6
MAX_DATA = 8
MAX_CALLS = 4
MAX_PROBLEMS = 12
MAX_REGEX = 500
# What a bound value shows until the card's code has run, when neither start
# nor the state says.
UNKNOWN = "\u2026"


@dataclass(frozen=True)
class Expr:
    """JavaScript written in braces."""
    source: str


@dataclass
class Node:
    tag: str
    written: str = ""
    line: int = 0
    attrs: dict[str, Any] = field(default_factory=dict)
    children: list[Any] = field(default_factory=list)
    closed: bool = False
    at: int = 0  # just past its name, where fill writes what a call came back with


class Block(NamedTuple):
    """A ``ui`` block of a reply: where it is, its markup, and whether its fence closed."""
    start: int
    end: int
    markup: str
    closed: bool


# --- Blocks in a reply ----------------------------------------------------------

_FENCE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t]*(?P<info>[^\n]*)$")


def blocks(text: Any) -> list[Block]:
    """The ``ui`` blocks of a reply, in order. One inside another code block
    is an example."""
    if not isinstance(text, str) or FENCE_INFO not in text.lower() or len(text) > MAX_REPLY:
        return []
    found: list[Block] = []
    opened: tuple[str, bool, int, int] | None = None  # its fence, whether it's ours, where it and its markup start
    at = 0
    for line in text.splitlines(keepends=True):
        match = _FENCE.match(line.rstrip("\r\n"))
        end = at + len(line)
        if match and opened is None:
            info = match.group("info").strip()
            if not (match.group("fence")[0] == "`" and "`" in info):
                opened = (match.group("fence"), info.lower() == FENCE_INFO, at, end)
        elif match and opened is not None:
            fence, ours, start, body = opened
            if match.group("fence")[0] == fence[0] and len(match.group("fence")) >= len(fence) \
                    and not match.group("info").strip():
                if ours:
                    found.append(Block(start, end, text[body:at], True))
                opened = None
        at = end
    if opened is not None and opened[1]:
        found.append(Block(opened[2], len(text), text[opened[3]:], False))
    return found[:MAX_BLOCKS]


# --- Reading the markup ---------------------------------------------------------

class _Cut(Exception):
    """The markup ends inside a tag or braces."""


_NAME = re.compile(r"[A-Za-z][\w.-]*")
_ATTR = re.compile(r"[A-Za-z_][\w:.-]*")
_SPACE = re.compile(r"\s*")
_BARE = re.compile(r"[^\s/>\"'={}<`]+")
_RAW_TAGS = frozenset(("script", "code"))
# Tags that hold nothing: one written without its "/" doesn't take in the rest of the card.
_EMPTY = frozenset(("state", "data", "image", "img", "divider", "hr", "br", "input", "slider", "stepper", "toggle", "switch",
                    "checkbox", "date", "number", "series", "table"))


def _key(name: str) -> str:
    return name.lower().replace("-", "").replace("_", "")


def _braces(text: str, at: int) -> int:
    """The index just past the ``}`` that closes the ``{`` at ``at``: braces
    in strings, templates, regular expressions and comments don't count."""
    stack = ["{"]
    index = at + 1
    while index < len(text):
        char = text[index]
        if stack[-1] == "`":
            if char == "\\":
                index += 1
            elif char == "`":
                stack.pop()
            elif text.startswith("${", index):
                stack.append("{")
                index += 1
        elif char in "\"'":
            index = _quoted(text, index) - 1
        elif char == "`":
            stack.append("`")
        elif text.startswith("//", index):
            end = text.find("\n", index)
            if end < 0:
                raise _Cut
            index = end
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            if end < 0:
                raise _Cut
            index = end + 1
        elif char == "/":
            index = _regex_end(text, index) - 1
        elif char == "{":
            stack.append("{")
        elif char == "}":
            stack.pop()
            if not stack:
                return index + 1
        index += 1
    raise _Cut


# What a / follows when it starts a regular expression rather than divides.
_BEFORE_REGEX = frozenset("(,=:[!&|?{};+-*%<>~^")


def _regex_end(text: str, at: int) -> int:
    """The index just past the regular expression at ``at``, or past the
    slash when it only divides."""
    before = at - 1
    while before >= 0 and text[before].isspace():
        before -= 1
    # n++ / 2 divides.
    if before >= 1 and text[before] in "+-" and text[before - 1] == text[before]:
        return at + 1
    if before >= 0 and text[before] not in _BEFORE_REGEX and not re.search(r"\b(?:return|typeof|in|of)$", text[max(0, before - 9):before + 1]):
        return at + 1
    index, listed = at + 1, False
    while index < len(text):
        char = text[index]
        if char == "\n" or index - at > MAX_REGEX:
            return at + 1
        if char == "\\":
            index += 1
        elif char == "[":
            listed = True
        elif char == "]":
            listed = False
        elif char == "/" and not listed:
            return index + 1
        index += 1
    raise _Cut


def _quoted(text: str, at: int) -> int:
    """The index just past a JavaScript string's closing quote."""
    index = at + 1
    while index < len(text):
        if text[index] == "\\":
            index += 1
        elif text[index] == text[at]:
            return index + 1
        index += 1
    raise _Cut


def _tag(text: str, at: int) -> tuple[str, dict[str, Any], bool, int]:
    """The opening tag at ``at``: its name, its attributes, whether it closes
    itself, and the index past it."""
    name = _NAME.match(text, at + 1)
    assert name is not None
    if name.end() == len(text):
        raise _Cut
    attrs: dict[str, Any] = {}
    index = name.end()
    while True:
        index = _SPACE.match(text, index).end()  # type: ignore[union-attr]
        if index >= len(text):
            raise _Cut
        if text[index] == ">":
            return name.group(0), attrs, False, index + 1
        if text.startswith("/>", index):
            return name.group(0), attrs, True, index + 2
        if text[index] == "/" and index + 1 == len(text):
            raise _Cut
        attr = _ATTR.match(text, index)
        if not attr:
            # A stray character, or {...props}: nothing here to read.
            index = _braces(text, index) if text[index] == "{" else index + 1
            continue
        index = _SPACE.match(text, attr.end()).end()  # type: ignore[union-attr]
        if index >= len(text):
            raise _Cut
        value: Any = True
        if text[index] == "=":
            index = _SPACE.match(text, index + 1).end()  # type: ignore[union-attr]
            if index >= len(text):
                raise _Cut
            if text[index] in "\"'":
                end = text.find(text[index], index + 1)
                if end < 0:
                    raise _Cut
                value, index = html.unescape(text[index + 1:end]), end + 1
            elif text[index] == "{":
                end = _braces(text, index)
                value, index = _value(text[index + 1:end - 1]), end
            elif text[index] == "`":
                # A template with no braces around it: read as if it had them.
                end = _template_end(text, index)
                value, index = _value(text[index:end]), end
            else:
                bare = _BARE.match(text, index)
                if bare:
                    value, index = bare.group(0), bare.end()
        attrs.setdefault(_key(attr.group(0)), (attr.group(0), value))


def _template_end(text: str, at: int) -> int:
    """The index just past a template literal's closing backtick."""
    index = at + 1
    while index < len(text):
        if text[index] == "\\":
            index += 1
        elif text[index] == "`":
            return index + 1
        elif text.startswith("${", index):
            index = _braces(text, index + 1) - 1
        index += 1
    raise _Cut


def _read(text: str, final: bool, problems: list[str]) -> Node:
    """The tree a block's markup writes. A tag cut short ends the reading."""
    root = Node("", closed=True)
    stack = [root]
    at = 0
    line_at, line = 0, 1

    def line_of(index: int) -> int:
        nonlocal line_at, line
        line += text.count("\n", line_at, index)
        line_at = index
        return line

    try:
        while at < len(text):
            char = text[at]
            if text.startswith("<!--", at):
                end = text.find("-->", at)
                if end < 0:
                    raise _Cut
                at = end + 3
            elif char == "<" and at + 1 == len(text):
                raise _Cut
            elif char == "<" and _NAME.match(text, at + 1):
                where, past = line_of(at), _NAME.match(text, at + 1).end()  # type: ignore[union-attr]
                name, attrs, alone, at = _tag(text, at)
                alone = alone or _key(name) in _EMPTY
                node = Node(_key(name), name, where, attrs, closed=alone, at=past)
                stack[-1].children.append(node)
                if alone:
                    continue
                if node.tag in _RAW_TAGS:
                    end = re.compile(rf"</\s*{re.escape(name)}\s*>", re.IGNORECASE).search(text, at)
                    if not end:
                        node.children.append(text[at:])
                        stack.append(node)
                        at = len(text)
                        break
                    node.children.append(text[at:end.start()])
                    node.closed = True
                    at = end.end()
                elif len(stack) <= MAX_NESTING:
                    stack.append(node)
            elif text.startswith("</", at):
                end = text.find(">", at)
                if end < 0:
                    raise _Cut
                name = _key(text[at + 2:end].strip())
                place = next((index for index in range(len(stack) - 1, 0, -1) if stack[index].tag == name), None)
                if place is None:
                    if name and name not in _EMPTY:
                        problems.append(f"line {line_of(at)}: </{text[at + 2:end].strip()[:40]}> closes nothing, left out")
                else:
                    for node in stack[place + 1:]:
                        # A forgotten closing tag: the one around it closes it.
                        node.closed = True
                    stack[place].closed = True
                    del stack[place:]
                at = end + 1
            elif char == "{":
                end = _braces(text, at)
                source = text[at + 1:end - 1]
                if re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL).strip():
                    stack[-1].children.append(_value(source))
                at = end
            else:
                end = min((found for found in (text.find("<", at + 1), text.find("{", at + 1)) if found >= 0),
                          default=len(text))
                stack[-1].children.append(html.unescape(text[at:end]))
                at = end
    except _Cut:
        if final:
            problems.append(f"line {line_of(at)}: the block ends inside a tag or braces, so the rest was left out")
    if final:
        for node in stack[1:]:
            problems.append(f"line {node.line}: <{node.written}> is never closed")
            node.closed = True
    return root


_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_ESCAPE = re.compile(r"\\(?:u\{([0-9A-Fa-f]{1,6})\}|u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2})|(\r\n|[\s\S]))")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "", "\n": "", "\r\n": ""}


def _unescaped(text: str) -> str:
    def read(match: re.Match) -> str:
        code = match.group(1) or match.group(2) or match.group(3)
        if code:
            number = int(code, 16)
            return chr(number) if number < 0x110000 and not 0xD800 <= number < 0xE000 else "\ufffd"
        return _ESCAPES.get(match.group(4), match.group(4))
    return _ESCAPE.sub(read, text)


def _value(source: str) -> Any:
    """What braces hold: a literal's value, else the expression."""
    text = source.strip()
    known, value = _literal(text)
    return value if known else Expr(text)


def _literal(text: str, inside: bool = False) -> tuple[bool, Any]:
    if _NUMBER.fullmatch(text):
        number = float(text)
        if number in (float("inf"), float("-inf")):
            return False, None
        return True, int(number) if number.is_integer() and abs(number) < 2 ** 53 else number
    if text in ("true", "false"):
        return True, text == "true"
    if text[:1] in ("\"", "'", "`") and len(text) > 1:
        try:
            end = _template_end(text, 0) if text[0] == "`" else _quoted(text, 0)
        except _Cut:
            return False, None
        if end == len(text) and not (text[0] == "`" and re.search(r"(?<!\\)\$\{", text)):
            return True, _unescaped(text[1:-1])
        return False, None
    if text[:1] == "[" and text[-1:] == "]" and not inside:
        items = []
        for part in _parts(text[1:-1]):
            known, value = _literal(part, inside=True)
            if not known:
                return False, None
            items.append(value)
        return True, items
    return False, None


def _parts(text: str) -> list[str]:
    """A list's items: its text split at the commas outside strings."""
    parts, start, index = [], 0, 0
    try:
        while index < len(text):
            if text[index] in "\"'":
                index = _quoted(text, index)
                continue
            if text[index] == "`":
                index = _template_end(text, index)
                continue
            if text[index] == ",":
                parts.append(text[start:index].strip())
                start = index + 1
            index += 1
    except _Cut:
        return [text]
    parts.append(text[start:].strip())
    if not parts[-1]:
        parts.pop()
    return parts


_BARE_KEY = re.compile(r"[A-Za-z_$][\w$]*")


def _object(source: str) -> dict[str, Any] | None:
    """An object written out in braces, ``{city: "Boston", days: 3}``, with
    lists and objects inside it; None when any of it is worked out. The
    empty one is ``args={}`` too."""
    if not source.strip():
        return {}
    try:
        value, end = _json(source, _skip(source, 0), 0)
    except (_Cut, ValueError):
        return None
    return value if isinstance(value, dict) and _skip(source, end) == len(source) else None


def _data(source: str) -> list[Any] | None:
    """A list written out with lists or objects in it, or None when it holds an expression."""
    text = source.strip()
    if text[:1] != "[":
        return None
    try:
        value, end = _json(text, 0, 0)
    except (_Cut, ValueError):
        return None
    return value if isinstance(value, list) and not text[end:].strip() else None


def _texts(value: Any) -> list[str] | None:
    texts = [as_text(item) for item in value] if isinstance(value, list) else [None]
    return [text for text in texts if text is not None] if None not in texts else None


def _numbers(value: Any) -> list[Any] | None:
    return value if isinstance(value, list) and _kind(value) == "numbers" else None


def _skip(text: str, at: int) -> int:
    return _SPACE.match(text, at).end()  # type: ignore[union-attr]


def _json(text: str, at: int, depth: int) -> tuple[Any, int]:
    if at >= len(text) or depth > MAX_NESTING:
        raise ValueError
    if text[at] in "{[":
        close = "}" if text[at] == "{" else "]"
        named: dict[str, Any] = {}
        listed: list[Any] = []
        at = _skip(text, at + 1)
        while at < len(text) and text[at] != close:
            key = ""
            if close == "}":
                bare = _BARE_KEY.match(text, at)
                end = bare.end() if bare else _quoted(text, at) if text[at] in "\"'" else at
                if end == at:
                    raise ValueError
                key = text[at:end] if bare else _unescaped(text[at + 1:end - 1])
                at = _skip(text, end)
                if text[at:at + 1] != ":":
                    raise ValueError
                at = _skip(text, at + 1)
            value, at = _json(text, at, depth + 1)
            named[key] = value
            listed.append(value)
            at = _skip(text, at)
            if text[at:at + 1] == ",":
                at = _skip(text, at + 1)
            elif text[at:at + 1] != close:
                raise ValueError
        if at >= len(text):
            raise ValueError
        return (named if close == "}" else listed), at + 1
    if text[at] in "\"'`":
        end = _template_end(text, at) if text[at] == "`" else _quoted(text, at)
    else:
        end = at
        while end < len(text) and text[end] not in ",}]" and not text[end].isspace():
            end += 1
    if text[at:end] == "null":
        return None, end
    known, value = _literal(text[at:end])
    if not known:
        raise ValueError
    return value, end


# --- The card -------------------------------------------------------------------

_TEXT_ROLES = {"text": None, "p": None, "body": "body", "heading": "heading", "title": "heading", "h1": "heading",
               "h2": "heading", "h3": "heading", "caption": "caption", "mono": "mono"}
_INPUTS = {"input": "text", "field": "text", "textfield": "text", "textarea": "text", "select": "choice",
           "choice": "choice", "toggle": "toggle", "switch": "toggle", "checkbox": "toggle", "date": "date",
           "number": "number", "slider": "slider", "stepper": "stepper", "segmented": "segmented"}
_BOXES = {"column": "column", "section": "column", "stack": "column", "div": "column", "tab": "column", "row": "row",
          "grid": "grid", "tabs": "tabs"}
_LEAVES = {*_TEXT_ROLES, *_INPUTS, "metric", "badge", "icon", "image", "img", "progress", "divider", "hr", "button",
           "link", "chart", "table"}
_SETUP = {"state", "data", "script", "code"}
_TAGS_SAID = ("Column, Row, Grid, Tabs, Tab, Text, Metric, Badge, Icon, Image, Progress, Divider, Input, Select, "
              "Toggle, Date, Number, Slider, Stepper, Segmented, Button, Chart, Series, Table, State, Data and Script")
# Other names models give an attribute.
_SAME = {"src": "url", "href": "target", "alt": "label", "onclick": "on", "ontap": "on", "onpress": "on",
         "onchange": "on", "name": "id", "variant": "style"}
_TONES = {"success": "good", "positive": "good", "danger": "bad", "error": "bad", "negative": "bad",
          "critical": "bad", "info": "accent", "muted": "neutral", "default": "neutral", "warn": "warning"}
_SLUG = re.compile(r"[^\w]+")


def as_text(value: Any) -> str | None:
    """A value as the card shows it (cards/runtime.js asText)."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() and abs(value) < 1e21 else repr(value)
    if isinstance(value, int):
        return str(value)
    return value if isinstance(value, str) else None


_KINDS_SAID = {"number": "number", "text": "text", "on": "true or false", "numbers": "list of numbers",
               "texts": "list of texts"}


_GOT = re.compile(r"\s+got=\{(\{?[^<>}]*\}?)\}")
_DATA_GOT = re.compile(r"(<data)\s+got=\{\{?[^<>}]*\}?\}", re.IGNORECASE)


class Fills:
    """The calls a reply's Data tags make (``fill``): asked for on the first
    reading, and on the second written down where each tag takes its answer."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: list[card_data.Answer] | None = None
        self.written: list[tuple[int, int, str]] = []
        self.markup = ""
        self.failed: dict[str, str] = {}  # the values that couldn't be had, and why

    def take(self, node: Node, tool: str, args: dict[str, Any], path: str, kind: str) -> None:
        if self.answers is None:
            if (tool, args) not in self.calls:
                self.calls.append((tool, args))
            return
        answer = self.answers[self.calls.index((tool, args))]
        value = None if answer.error else card_data.find(answer.value, path, kind)
        # What an earlier call came back with sits right after the name too, when a kept card asks again.
        before = _GOT.match(self.markup, node.at)
        error = answer.error or (f"there's no {_KINDS_SAID[kind]} at \"{path}\" in {tool}'s answer" if value is None else "")
        if error:
            self.failed[node.attrs["name"][1]] = error
            if before is not None and not before.group(1).startswith("{"):
                return  # what it showed last stays
        # Nothing in it ends the tag, its braces or the block around it, and
        # Conduit finds its end at the first "}" (ReplyCards.unfilled).
        text = json.dumps(error or value, ensure_ascii=False)
        for mark in "<>`&{}":
            text = text.replace(mark, f"\\u{ord(mark):04x}")
        self.written.append((node.at, before.end() if before else node.at,
                             f' got={{{{error: {text}}}}}' if error else f" got={{{text}}}"))


def _kind(value: Any) -> str | None:
    """Which kind of state value one is."""
    if isinstance(value, bool):
        return "on"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list) and value and all(
            isinstance(item, (int, float)) and not isinstance(item, bool) for item in value):
        return "numbers"
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return "texts"
    return None


class _Compiler:
    def __init__(self, problems: list[str], pictures: Callable[[str], str], fills: Fills | None):
        self.problems = problems
        self.fills = fills
        self.filled: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.pictures = pictures
        self.queries: set[str] = set()
        self.state: list[dict[str, Any]] = []
        self.starts: dict[str, Any] = {}
        self.code = ""
        self.sections: list[dict[str, Any]] = []
        self.written: list[list[Node]] = []  # each section's elements as written, for the problems

    def note(self, node: Node, text: str) -> None:
        self.problems.append(f"line {node.line}, <{node.written}>: {text}")

    # What the card keeps and runs.

    def setup(self, node: Node) -> None:
        for child in node.children:
            if not isinstance(child, Node):
                continue
            if child.tag == "state":
                self._state(child)
            elif child.tag == "data":
                self._data(child)
            elif child.tag in ("script", "code"):
                if child.closed:
                    self.code += ("\n" if self.code else "") + "".join(
                        part for part in child.children if isinstance(part, str)).strip("\n")
            else:
                self.setup(child)

    def _state(self, node: Node) -> None:
        for name, value in node.attrs.values():
            kind = _kind(value)
            if kind is None:
                self.note(node, f"{name} starts as a number, a text, true or false, or a list of numbers or texts, "
                                "left out")
                continue
            self.state.append({"name": name, kind: value})
            self.starts.setdefault(name, value)

    def _data(self, node: Node) -> None:
        """A state value filled from a tool's answer (card_data)."""
        given = {key: value for key, (_, value) in node.attrs.items()}
        name, tool, path = given.get("name"), given.get("tool"), given.get("path", "")
        start = given.get("start")
        kind = _kind(start)
        if not isinstance(name, str) or kind is None:
            self.note(node, "needs name, and start: what it is until the answer is here, which also says its type, "
                            "left out")
            return
        if name in self.starts or len(self.filled) >= MAX_DATA:
            self.note(node, f"{name} is a state value already, left out" if name in self.starts
                      else f"a card has at most {MAX_DATA} of these, left out")
            return
        self.state.append({"name": name, kind: start})
        self.starts[name] = start
        args = given.get("args", {})
        args = _object(args.source if isinstance(args, Expr) else args) if isinstance(args, (Expr, str)) else args
        if not isinstance(path, str):
            wrong: str | None = "path is written out"
        else:
            wrong = card_data.refusal(tool, args)
        if wrong is None and (tool, args) not in self.calls:
            if len(self.calls) >= MAX_CALLS:
                wrong = f"a card asks at most {MAX_CALLS} different calls"
            else:
                self.calls.append((tool, args))
        got = given.get("got")
        value = card_data.as_kind(kind, got)
        if wrong is not None and self.fills is not None:
            self.fills.failed[name] = wrong
        # What it came back with stays when the tool can't be asked now (its server isn't connected yet).
        if wrong is not None and value is None:
            self.note(node, f"{wrong}, so {name} stays as it starts")
            return
        self.filled.append(name)
        if self.fills is not None and wrong is None:
            self.fills.take(node, tool, args, path, kind)
        failed = _object(got.source) if isinstance(got, Expr) else None
        if failed is not None:
            self.note(node, f"{str(failed.get('error') or 'it failed')[:300]}, so {name} stays as it starts")
            return
        if value is not None:
            self.state[-1][kind] = value
            self.starts[name] = value

    # An element's values.

    def _start(self, parts: list[Any]) -> str | None:
        """What literal text and expressions show at the start, when each
        expression only names a state value."""
        shown = ""
        for part in parts:
            value = self.starts.get(part.source) if isinstance(part, Expr) else part
            text = as_text(value)
            if text is None:
                return None
            shown += text
        return shown

    def words(self, node: Node) -> tuple[Any, list[Any]]:
        """An element's words (a text, or an expression), and their parts."""
        parts: list[Any] = []

        def gather(at: Node) -> None:
            for child in at.children:
                if isinstance(child, Node):
                    if child.tag == "br":
                        parts.append(" ")
                    gather(child)
                else:
                    parts.append(child)
        gather(node)
        if not any(isinstance(part, Expr) for part in parts):
            return " ".join("".join(as_text(part) or "" for part in parts).split()), []
        # Spaces as JSX reads them: line breaks and indents go, the rest is one space.
        read = [part if isinstance(part, Expr) else re.sub(r"\s+", " ", as_text(part) or "") for part in parts]
        if isinstance(read[0], str):
            read[0] = read[0].lstrip()
        if isinstance(read[-1], str):
            read[-1] = read[-1].rstrip()
        read = [part for part in read if part != ""]
        # A template literal among them starts as its own texts and values do.
        shown = [each for part in read for each in (_template_parts(part) if isinstance(part, Expr) else [part])]
        if len(read) == 1:
            return read[0], shown
        source = "".join("${" + part.source + "}" if isinstance(part, Expr)
                         else re.sub(r"([\\`]|\$(?=\{))", r"\\\1", part) for part in read)
        return Expr(f"`{source}`"), shown

    def follow(self, element: dict[str, Any], node: Node, key: str, value: Any, parts: list[Any] | None = None,
               number: bool = False) -> bool:
        """Puts a value on an element: as it is, or as a bind with the value
        it starts at. False when it can be neither."""
        if not isinstance(value, Expr):
            if number:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    try:
                        value = float(str(value).strip().rstrip("%")) / (100 if str(value).strip().endswith("%") else 1)
                    except ValueError:
                        self.note(node, f"{key} is a number, left out")
                        return False
                element[key] = value
                return True
            text = as_text(value)
            if text is None:
                self.note(node, f"{key} is a text, left out")
                return False
            element[key] = text
            return True
        if key not in card_schema._BIND_TARGETS[element["kind"]]:
            self.note(node, f"{key} is written out, not worked out from the card's state, left out")
            return False
        element.setdefault("bind", []).append({"to": key, "expr": value.source})
        start = node.attrs.get("start", (None, None))[1]
        if number:
            known = start if isinstance(start, (int, float)) and not isinstance(start, bool) \
                else self.starts.get(value.source)
            element[key] = known if isinstance(known, (int, float)) and not isinstance(known, bool) else 0
            return True
        if key == "tone":
            return True
        # start is the element's own value: a label beside one starts from the state.
        shown = as_text(start) if key in ("text", "value", "target") or element["kind"] == "button" else None
        if shown is None:
            shown = self._start(parts if parts else _template_parts(value))
        if key == "target" and not (shown or "").strip():
            # Never a button that sends a placeholder where no code runs.
            self.note(node, "a target that follows the state needs start, what it says at the starting values, "
                            "left out")
            element["bind"].pop()
            return False
        element[key] = shown if shown and shown.strip() else UNKNOWN
        return True

    def attrs(self, node: Node) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for key, (_, value) in node.attrs.items():
            found.setdefault(_SAME.get(key, key), value)
        return found

    def element(self, node: Node) -> dict[str, Any] | None:
        given = self.attrs(node)
        tag = node.tag
        words, parts = self.words(node)
        has_words = isinstance(words, Expr) or bool(words)
        if tag in _TEXT_ROLES:
            out: dict[str, Any] = {"kind": "text"}
            role = _TEXT_ROLES[tag] or given.get("role")
            if role:
                out["role"] = role
            text = words if has_words else given.get("text", given.get("value"))
            if text is None:
                return None
            self.follow(out, node, "text", text, parts)
        elif tag == "metric":
            out = {"kind": "metric"}
            if "value" in given:
                self.follow(out, node, "value", given["value"])
            elif has_words:
                self.follow(out, node, "value", words, parts)
            for key in ("label", "change"):
                if key in given:
                    self.follow(out, node, key, given[key])
        elif tag == "badge":
            out = {"kind": "badge"}
            self.follow(out, node, "text", words if has_words else given.get("text", ""), parts)
        elif tag == "icon":
            out = {"kind": "icon", "symbol": given.get("symbol", given.get("id", words))}
        elif tag in ("image", "img"):
            out = {"kind": "image"}
            if "url" not in given and "query" in given:
                return self._picture(out, node, given)
            if "url" in given:
                self.follow(out, node, "url", given["url"])
            if "label" in given:
                self.follow(out, node, "label", given["label"])
            if not str(out.get("url", "")).lower().startswith("https://"):
                self.note(node, "a picture's src is an https link you found, dropped")
                return None
        elif tag == "progress":
            out = {"kind": "progress"}
            self.follow(out, node, "progress", given.get("progress", given.get("value", 0)), number=True)
            if "label" in given or has_words:
                self.follow(out, node, "label", given.get("label", words), None if "label" in given else parts)
        elif tag in ("chart", "table"):
            out = self._chart(node, given) if tag == "chart" else self._table(node, given)
            if out is not None and ("label" in given or "title" in given):
                self.follow(out, node, "label", given.get("label", given.get("title")))
            return out
        elif tag in ("divider", "hr"):
            return {"kind": "divider"}
        elif tag in _INPUTS:
            return self._field(node, given)
        else:
            return self._button(node, given, words, parts)
        tone = given.get("tone")
        if isinstance(tone, Expr):
            self.follow(out, node, "tone", tone)
        elif isinstance(tone, str):
            out["tone"] = _TONES.get(tone.lower(), tone)
        return out

    def _list(self, value: Any) -> Any:
        """A list as it starts: written out, or a state value's."""
        value = self.starts.get(value.source) if isinstance(value, Expr) else value
        return value if isinstance(value, list) else None

    def _chart(self, node: Node, given: dict[str, Any]) -> dict[str, Any]:
        """A chart, its series written as ``values``, as ``series`` or as
        <Series> tags inside it. What isn't known until the code runs starts
        as one empty point, or as ``start`` says the first series does."""
        lines: list[tuple[Any, Any]] = [(each.attrs.get("name", (None, None))[1], each.attrs.get("values", (None, None))[1])
                                        for each in node.children if isinstance(each, Node) and each.tag == "series"]
        series, whole = given.get("series"), None
        if not lines and isinstance(series, Expr):
            written = _data(series.source)
            if written is not None:
                series = written
            else:
                # [{name: "Interest", values: interest}]: its names as written, its values once the code runs.
                whole = series
                lines = [(name, series) for name in re.findall(r"""\bname["']?\s*:\s*["']([^"'\n]{1,40})["']""", series.source)]
        if not lines and isinstance(series, list):
            lines = [(line.get("name"), line.get("values")) if isinstance(line, dict) else (None, line) for line in series]
        if not lines:
            lines = [(given.get("id"), whole or given.get("values", given.get("data")))]
        labels = given.get("labels")
        if isinstance(labels, Expr) and _data(labels.source) is not None:
            labels = _data(labels.source)
        known = [_texts(self._list(labels)), *(_numbers(self._list(values)) for _, values in lines)]
        start = given.get("start")
        if known[1] is None and isinstance(start, list):
            known[1] = _numbers(start)
        kind = str(given.get("kind", given.get("type", "line"))).lower()
        if not all(known) or len({len(each or []) for each in known}) != 1:
            follows = isinstance(labels, Expr) or any(isinstance(values, Expr) for _, values in lines)
            if follows:
                # What's written out stays, and sets how many points the rest starts with.
                fixed = [not isinstance(each, Expr) for each in (labels, *(values for _, values in lines))]
                lengths = [len(each) for each, stays in zip(known, fixed) if stays and each]
                # The labels', or when those come from the code the one most of the series have (a donut's, its first).
                first = fixed[0] and known[0] or card_schema.max_series(kind) == 1
                count = lengths[0] if first and lengths else max(lengths, key=lengths.count, default=1)
                known = [each if stays and each else [UNKNOWN if place == 0 else 0] * count
                         for place, (each, stays) in enumerate(zip(known, fixed))]
        if whole is None and any(isinstance(values, Expr) for _, values in lines):
            # What the schema would leave out goes from the binding too: the code gives a list for each series drawn.
            fits = [place for place, each in enumerate(known[1:]) if len(each or []) == len(known[0] or [])]
            fits = fits[:card_schema.max_series(kind)]
            if len(fits) < len(lines):
                self.note(node, f"{len(lines) - len(fits)} series left out: each needs one value per label, and a "
                                f"{kind} shows at most {card_schema.max_series(kind)}")
                lines, known = [lines[place] for place in fits], [known[0], *(known[place + 1] for place in fits)]
        chart: dict[str, Any] = {"kind": kind, "labels": known[0] or [],
                                 "series": [{**({"name": name} if isinstance(name, str) and name else {}), "values": values or []}
                                            for (name, _), values in zip(lines, known[1:])]}
        if isinstance(given.get("unit"), str):
            chart["unit"] = given["unit"]
        out: dict[str, Any] = {"kind": "chart", "chart": chart}
        if isinstance(labels, Expr):
            out["bind"] = [{"to": "labels", "expr": labels.source}]
        if whole is not None:
            # One list for each series drawn: a donut takes the first.
            most = card_schema.max_series(kind)
            expr = whole.source if len(lines) <= most else f"({whole.source}).slice(0, {most})"
            out.setdefault("bind", []).append({"to": "values", "expr": expr})
        elif any(isinstance(values, Expr) for _, values in lines):
            each = [values.source if isinstance(values, Expr) else json.dumps(values) for _, values in lines]
            out.setdefault("bind", []).append({"to": "values", "expr": each[0] if len(each) == 1 else f"[{', '.join(each)}]"})
        return out

    def _table(self, node: Node, given: dict[str, Any]) -> dict[str, Any] | None:
        columns, rows = given.get("columns", given.get("headers")), given.get("rows", given.get("data"))
        if isinstance(columns, str):
            columns = [part.strip() for part in columns.split(",")]
        columns = _texts(_data(columns.source) if isinstance(columns, Expr) else columns) or []
        if not columns and isinstance(given.get("columns", given.get("headers")), Expr):
            self.note(node, "a table's columns are written out, dropped")
            return None
        out: dict[str, Any] = {"kind": "table"}
        if isinstance(rows, Expr):
            written = _data(rows.source)
            if written is None:
                out["bind"] = [{"to": "rows", "expr": rows.source}]
                start = given.get("start")
                rows = start if isinstance(start, list) and start else [[UNKNOWN] * len(columns)]
            else:
                rows = written
        out["table"] = {"columns": columns, "rows": rows if isinstance(rows, list) else []}
        return out

    def _handler(self, node: Node, value: Any) -> str | None:
        """The name of the function a control calls."""
        name = value.source if isinstance(value, Expr) else value
        if isinstance(name, str):
            # onClick={() => reset()} is a common way to write onClick={reset}.
            name = re.sub(r"^\(?\s*\w*\s*\)?\s*=>\s*([\w$]+)\(\s*\w*\s*\)\s*;?$", r"\1", name.strip())
            if re.fullmatch(r"[A-Za-z_$][\w$]*", name):
                return name
        self.note(node, "on names a function in <Script>, left out")
        return None

    def _field(self, node: Node, given: dict[str, Any]) -> dict[str, Any]:
        kind = given.get("input", given.get("type")) if node.tag == "field" else None
        out: dict[str, Any] = {"kind": "field", "input": kind if isinstance(kind, str) else _INPUTS[node.tag]}
        bound = given.get("bind", given.get("value") if isinstance(given.get("value"), Expr) else None)
        bound = bound.source if isinstance(bound, Expr) else bound
        label = given.get("label")
        for key in ("label", "placeholder"):
            if isinstance(given.get(key), str):
                out[key] = given[key]
            elif key in given:
                self.note(node, f"a field's {key} is written out, left out")
        own = given.get("id")
        slug = _SLUG.sub("-", label.lower()).strip("-") if isinstance(label, str) else ""
        out["id"] = (own if isinstance(own, str) and own else bound if isinstance(bound, str) else slug or "field")[:40]
        value: Any = None if isinstance(given.get("value"), Expr) else given.get("value")
        if isinstance(bound, str):
            out["bind"] = [{"to": "value", "expr": bound}]
            value = self.starts.get(bound, value)
        elif value is None and "checked" in given:
            value = given["checked"]
        text = as_text(value)
        if text:
            out["value"] = text
        if node.tag == "textarea":
            out["lines"] = 4
        for key in ("min", "max", "step", "lines"):
            number = given.get(key, given.get("rows") if key == "lines" else None)
            if isinstance(number, str) and _NUMBER.fullmatch(number.strip()):
                number = _literal(number.strip())[1]
            if isinstance(number, (int, float)) and not isinstance(number, bool):
                out[key] = number
            elif number is not None:
                self.note(node, f"{key} is a number, left out")
        options = given.get("options")
        if isinstance(options, str):
            options = [part.strip() for part in options.split(",")]
        if options is None:
            options = [self.words(child)[0] for child in node.children
                       if isinstance(child, Node) and child.tag == "option"] or None
        if isinstance(options, list):
            out["options"] = [text for text in map(as_text, options) if text]
        elif options is not None:
            self.note(node, "options is a list of texts, left out")
        if "on" in given:
            handler = self._handler(node, given["on"])
            if handler:
                out["on"] = handler
        return out

    def _picture(self, out: dict[str, Any], node: Node, given: dict[str, Any]) -> dict[str, Any] | None:
        """A picture named by what it shows: the file the host finds for it
        (card_pictures), which may come after the card."""
        query = card_pictures.clean(given["query"])
        if not query:
            self.note(node, f"a picture's query is written out, up to {card_pictures.MAX_QUERY} characters, dropped")
            return None
        if query not in self.queries and len(self.queries) >= MAX_PICTURES:
            self.note(node, f"a card finds at most {MAX_PICTURES} pictures by query, dropped")
            return None
        self.queries.add(query)
        out["url"] = self.pictures(query)
        if "label" in given:
            self.follow(out, node, "label", given["label"])
        return out

    def _button(self, node: Node, given: dict[str, Any], words: Any, parts: list[Any]) -> dict[str, Any] | None:
        action = given.get("action")
        if not isinstance(action, str):
            action = "run" if "on" in given else "open" if "target" in given else "tap"
        action = action.lower()
        if action == "tap" and "target" in given:
            self.note(node, "a tap button has no target, left out")
            given = {key: value for key, value in given.items() if key != "target"}
        out: dict[str, Any] = {"kind": "button", "action": action}
        label = words if isinstance(words, Expr) or words else given.get("label", "")
        if isinstance(label, Expr) and action == "tap":
            self.note(node, "a tap button's label is written out, since a tap sends it, dropped")
            return None
        if action == "open" and isinstance(given.get("target"), Expr):
            self.note(node, "a link is written out and never follows the state, dropped")
            return None
        # start says a send or copy's target; the label's own start comes from the state.
        kept = node.attrs.pop("start", None) if "target" in given else None
        self.follow(out, node, "label", label, parts if label is words else None)
        if kept is not None:
            node.attrs["start"] = kept
        if "target" in given and not self.follow(out, node, "target", given["target"]):
            return None
        if action == "run" and "on" in given:
            handler = self._handler(node, given["on"])
            if handler:
                out["on"] = handler
        if action == "tap":
            own = given.get("id")
            out["id"] = (own if isinstance(own, str) and own
                         else _SLUG.sub("-", str(out.get("label", "")).lower()).strip("-") or "tap")[:40]
        for key in ("symbol", "style", "confirm"):
            if isinstance(given.get(key), str):
                out[key] = given[key]
        for style in ("primary", "destructive"):
            if given.get(style) is True:
                out["style"] = style
        return out

    # Where the elements go.

    def children(self, node: Node) -> list[Node]:
        """A box's boxes and elements that are ready to draw."""
        found: list[Node] = []
        for child in node.children:
            if not isinstance(child, Node):
                text = as_text(child) if not isinstance(child, Expr) else child
                if isinstance(text, Expr) or (text and text.strip()):
                    # Loose words in a box are a text.
                    found.append(Node("text", "Text", node.line, {}, [child], True))
            elif child.tag in _SETUP or child.tag == "option":
                continue
            elif child.tag in _BOXES:
                found.append(child)
            elif child.tag in _LEAVES:
                if child.closed:
                    found.append(child)
            else:
                if child.tag not in ("card", "ui", "fragment"):
                    self.note(child, f"no such tag, so only what's inside it is drawn. The tags are {_TAGS_SAID}")
                found.extend(self.children(child))
        return found

    def section(self, layout: str, inside: str | None, extra: dict[str, Any] | None = None) -> int:
        """Opens a section; its index."""
        section: dict[str, Any] = {"layout": layout, "items": [], **(extra or {})}
        if inside:
            section["in"] = inside
        self.sections.append(section)
        self.written.append([])
        return len(self.sections) - 1

    def add(self, section: int, node: Node) -> None:
        element = self.element(node)
        if element is not None:
            self.sections[section]["items"].append(element)
            self.written[section].append(node)

    def full(self, section: int, most: int = MAX_ITEMS) -> bool:
        return len(self.sections[section]["items"]) >= most

    def hold(self, section: int) -> str:
        """The id of a section others sit inside."""
        return self.sections[section].setdefault("id", f"box{section + 1}")

    # An element's place never changes as more of the card arrives, or what the user did to it would be another
    # element's: sections and elements are only ever added after the ones there are.

    def place(self, nodes: list[Node], inside: str | None = None) -> None:
        """Boxes and elements one under another. A plain column among them is
        just more of the same."""
        open_: int | None = None

        def lay(nodes: list[Node]) -> None:
            nonlocal open_
            for node in nodes:
                if node.tag not in _BOXES:
                    if open_ is None or self.full(open_):
                        open_ = self.section("column", inside)
                    self.add(open_, node)
                elif _BOXES[node.tag] == "column" and not self._extra(node):
                    lay(self.children(node))
                else:
                    open_ = None
                    self.box(node, inside)
        lay(nodes)

    def _extra(self, node: Node, label: bool = False) -> dict[str, Any]:
        given = self.attrs(node)
        extra: dict[str, Any] = {}
        if given.get("more") is True:
            extra["more"] = True
        if label:
            name = given.get("label", given.get("title", given.get("id")))
            extra["label"] = name if isinstance(name, str) and name.strip() else f"{len(self.sections)}"
        if _BOXES[node.tag] == "grid":
            columns = given.get("columns", given.get("cols"))
            if isinstance(columns, str) and columns.isdigit():
                columns = int(columns)
            if isinstance(columns, int) and not isinstance(columns, bool):
                extra["columns"] = min(4, max(2, columns))
        return extra

    def box(self, node: Node, inside: str | None, tab: bool = False) -> None:
        layout = _BOXES[node.tag]
        nodes = self.children(node)
        extra = self._extra(node, label=tab)
        if layout == "tabs":
            tabs = [child for child in nodes if child.tag == "tab"]
            if len(tabs) != len(nodes):
                self.note(node, "holds only <Tab label=\"\u2026\">, so the rest was left out")
            held = self.hold(self.section("tabs", inside, extra))
            for child in tabs:
                self.box(child, held, tab=True)
            return
        section = self.section(layout, inside, extra)
        if layout == "column":
            # Its first elements are its own; from the first box on, or past what it holds, the rest sits inside it.
            own = 0
            while own < len(nodes) and nodes[own].tag not in _BOXES and not self.full(section):
                self.add(section, nodes[own])
                own += 1
            if nodes[own:]:
                self.place(nodes[own:], self.hold(section))
            return
        # Whole lines of a grid in each section, so its columns line up.
        columns = extra.get("columns", 2)
        most = MAX_ITEMS // columns * columns if layout == "grid" else MAX_ITEMS
        for child in nodes:
            if child.tag in _BOXES:
                self.box(child, self.hold(section))
            elif "id" in self.sections[section]:
                # After a box, an element is a cell of its own, or it would be drawn before it.
                self.add(self.section("column", self.hold(section)), child)
            else:
                if self.full(section, most):
                    section = self.section(layout, inside, extra)
                self.add(section, child)


def _template_parts(value: Expr) -> list[Any]:
    """A template literal's texts and expressions; any other expression alone."""
    source = value.source
    if not source.startswith("`"):
        return [value]
    try:
        if _template_end(source, 0) != len(source):
            return [value]
        parts: list[Any] = []
        start = at = 1
        while at < len(source) - 1:
            if source[at] == "\\":
                at += 2
            elif source.startswith("${", at):
                parts.append(_unescaped(source[start:at]))
                end = _braces(source, at + 1)
                parts.append(_value(source[at + 2:end - 1]))
                start = at = end
            else:
                at += 1
        parts.append(_unescaped(source[start:-1]))
        return parts
    except _Cut:
        return [value]


_PLACE = re.compile(r"^cards\[0\](?:\.sections\[(\d+)\](?:\.items\[(\d+)\])?)?")


def compile_card(markup: Any, final: bool = True, problems: list[str] | None = None,
                 pictures: Callable[[str], str] | None = None, filled: list[str] | None = None,
                 fills: Fills | None = None) -> dict[str, Any] | None:
    """The card a block's markup writes, normalized as conduit_show's are, or
    None while (or when) there's nothing to draw. ``problems`` gets what was
    left out, by the line of the block it's on. ``pictures`` says where the
    picture for a query is: card_pictures.wanted where the card is drawn, so
    it's found; reading the card alone finds nothing. ``filled`` gets the
    names of the state values a tool's answer fills, and ``fills`` the calls
    that takes (``fill``)."""
    said: list[str] = []
    try:
        return _compiled(markup, final, said, pictures or card_pictures.url_for, filled, fills)
    finally:
        if problems is not None:
            problems.extend(dict.fromkeys(said))


def _compiled(markup: Any, final: bool, said: list[str], pictures: Callable[[str], str],
              filled: list[str] | None, fills: Fills | None) -> dict[str, Any] | None:
    if not isinstance(markup, str):
        return None
    if len(markup) > MAX_MARKUP:
        said.append(f"the block is longer than {MAX_MARKUP} characters, so it wasn't drawn")
        return None
    root = _read(markup, final, said)
    cards = [node for node in root.children if isinstance(node, Node) and node.tag == "card"]
    if len(cards) > 1:
        said.append("a block holds one card, so only the first was drawn: write another block for each")
    # What sits beside the card (a State above it) is its too, but never another card.
    top = Node("card", "Card", 1, dict(cards[0].attrs) if cards else {}, [
        node for node in root.children if not (isinstance(node, Node) and node.tag == "card" and node is not cards[0])],
        True)
    compiler = _Compiler(said, pictures, fills)
    compiler.setup(top)
    compiler.place(compiler.children(top))
    if not any(section["items"] for section in compiler.sections):
        if final:
            said.append("nothing in the block can be drawn")
        return None
    raw: dict[str, Any] = {"type": "composed", "sections": compiler.sections}
    given = {key: value for key, (_, value) in top.attrs.items()}
    for key in ("title", "live"):
        if isinstance(given.get(key), str) and given[key].strip():
            raw[key] = given[key]
    if isinstance(given.get("source"), str) and given["source"].strip():
        raw["source"] = {"name": given["source"]}
        if isinstance(given.get("sourceurl"), str):
            raw["source"]["url"] = given["sourceurl"]
    if filled is not None:
        filled.extend(compiler.filled)
    if compiler.state:
        raw["state"] = compiler.state
    if compiler.code.strip():
        raw["code"] = compiler.code
    notes: list[str] = []
    kept = card_schema.normalize_cards([raw], notes)
    said.extend(line for line in (_said(note, compiler.written) for note in notes) if line)
    return kept[0] if kept else None


def _said(note: str, written: list[list[Node]]) -> str | None:
    """A normalizer's note with the tag it's about instead of the place in a
    card the model never wrote; None for a section left empty, which says
    nothing its elements' own notes don't."""
    match = _PLACE.match(note)
    if not match:
        return note
    rest = note[match.end():].lstrip(".")
    section, item = match.group(1), match.group(2)
    if section is not None and item is not None:
        nodes = written[int(section)] if int(section) < len(written) else []
        if int(item) < len(nodes):
            node = nodes[int(item)]
            return f"line {node.line}, <{node.written}>: {rest.lstrip(': ')}"
    if section is not None and rest.startswith(": no element is left"):
        return None
    return f"the card: {rest.lstrip(': ')}"


def markdown(card: dict[str, Any]) -> str:
    """The card as Markdown, at its starting values: what's read out, quoted
    or shown where it can't be drawn."""
    return card_schema.fallback_markdown([card])


def fill(text: str, run: Callable[[list[tuple[str, dict[str, Any]]]], list[card_data.Answer]]) -> str | None:
    """The reply with each Data tag's answer written into it (``got``), its
    calls made by ``run``; None when its blocks ask nothing."""
    fills = Fills()
    found = blocks(text)
    for block in found:
        compile_card(block.markup, True, fills=fills)
    if not fills.calls:
        return None
    fills.answers = run(fills.calls)
    pieces, at = [], 0
    for block in found:
        body = text.index(block.markup, block.start)
        pieces.extend((text[at:body], _answered(block.markup, fills)))
        at = body + len(block.markup)
    return "".join((*pieces, text[at:]))


def _answered(markup: str, fills: Fills) -> str:
    """The block's markup with its calls' answers in it."""
    fills.written, fills.markup = [], markup
    compile_card(markup, True, fills=fills)
    pieces, at = [], 0
    for start, end, got in sorted(fills.written):
        pieces.extend((markup[at:start], got))
        at = end
    answered = "".join((*pieces, markup[at:]))
    return answered if len(answered) <= MAX_MARKUP else markup  # longer, it would no longer draw


def refill(markup: str, run: Callable[[list[tuple[str, dict[str, Any]]]], list[card_data.Answer]]
           ) -> tuple[str, list[str]]:
    """One card's markup with its Data tags asked again, and which failed: a
    value that can't be had now stays as it last was."""
    fills = Fills()
    compile_card(markup, True, fills=fills)
    if fills.calls:
        fills.answers = run(fills.calls)
        markup = _answered(markup, fills)
    return markup, [f"{name}: {why}" for name, why in fills.failed.items()]


def unanswered(markup: str) -> str:
    """The markup as the model wrote it, without what its calls came back with."""
    return _DATA_GOT.sub(r"\1", markup)


def problems_note(history: Any) -> str | None:
    """What was left out of the ``ui`` blocks in the reply before this turn,
    for Hermes to put right; None when they drew whole. ``history`` is the
    ``conversation_history`` Hermes hands pre_llm_call, so it's told once: at
    the next turn, another reply is the last one."""
    if not isinstance(history, list):
        return None
    for message in reversed(history):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        text = message.get("content")
        if not isinstance(text, str) or not text.strip():
            continue
        problems: list[str] = []
        found = blocks(text)
        for number, block in enumerate(found, 1):
            wrong: list[str] = []
            compile_card(block.markup, True, wrong)
            problems.extend(f"block {number}, {line}" if len(found) > 1 else line for line in wrong)
        if not problems:
            return None
        listed = "\n".join(f"- {line[:300]}" for line in problems[:MAX_PROBLEMS])
        return ("[Conduit: part of the ui block in your last reply wasn't drawn. Don't bring it up unless the user "
                f"asks or it matters to them; when you write the card again, fix this:\n{listed}]")
    return None
