"""Hermes puts something on the screen of the user's voice call: the
``conduit_show`` tool.

During a spoken conversation in Conduit (Local Live, Classic voice, or a
live call that hands work to Hermes), a table, a chart, steps or links are
better seen than heard. The tool keeps a card (present_store) that the phone
picks up on its next exchange, which it runs as soon as it sees the tool in
the turn and again when the turn ends. Conduit opens the card over the call;
Hermes says in a sentence that it's there. A card nobody picks up within ten
minutes is dropped: it belongs to the conversation it was shown in. A card
is kept for a call's screen only while a call is live (``calls.in_call``)
and the message wasn't typed; any other turn's cards are drawn in the chat
from the tool's answer, and Markdown alone goes in the reply (notifier#1002).

Maps, places, stats, charts, forecasts, comparisons, steps, media, contacts
and statuses go as rich cards (``cards``, checked against ``card_schema``): Conduit draws them
natively, in a typed chat as well as on a call, and fills in what Apple Maps
knows on the phone. The call's normalized
cards come back in the tool's answer, so they stay in the chat's history and
Conduit draws them again whenever the chat is opened. Without ``markdown``,
the cards' own Markdown is shown where they can't be drawn. A card with a
``live`` name replaces the conversation's earlier card of that name, so
Hermes keeps a status up to date by showing it again.

A set of cards is a board: tables, timelines, checklists, lists, progress and
callouts sit beside the rest, ``layout`` "tabs" shows one card at a time, and
``next`` offers the follow-ups a tap sends. The answer says exactly what was
dropped and why (``problems``), so Hermes can fix it and show it again, and
always carries the cards' Markdown, which Conduit shows wherever a card can't
be drawn. Outside Conduit the answer hands Hermes that Markdown for its reply. A contact card can
carry a text message Hermes wrote for the user to send; Conduit opens
Messages with it filled in and the user taps Send, so nothing is ever sent
for them.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Callable

from hermes_constants import get_hermes_home

from . import (calls, card_data, card_markup, card_pictures, card_schema, card_templates, live_frame_store, plugin_skills,
               reply_sources, review_store, turn_surface)
from .present_store import (CHAT_CARDS_FEATURE, MAX_CARD_MARKDOWN_CHARS, MAX_CARD_TITLE_CHARS, PresentError,
                            PresentStore, clip_markdown)

logger = logging.getLogger("hermes.plugins.conduit_push")

TOOL_NAME = "conduit_show"
# The board recipes (skills/drawing-boards).
SKILL_NAME = "drawing-boards"
# Its line in Hermes' skill index (plugin_skills).
SKILL_LINE = "Use when drawing a card, form or board with conduit_show."
# A Conduit that offers Send text for a contact card's message says this in
# its exchange (plugin 0.67+).
TEXT_DRAFTS_FEATURE = "text-drafts"
# Send text to a person with no phone, to their email over iMessage
# (hermes-conduit#2465).
EMAIL_TEXTS_FEATURE = "email-texts"
# Conduit draws a room's boards under its agents' messages (room_boards).
ROOM_BOARDS_FEATURE = "room-boards"
# A Conduit that draws a board where the reply holds its line
# (``::conduit-board{id="cb-…"}``), and leaves it out of the tool call's row
# (hermes-conduit issue 3215).
PLACED_BOARDS_FEATURE = "placed-boards"
# Maximum size of a gateway-local image shown in a card: matches Conduit's
# DataURLLimits (16 MB decoded) and Hermes' /api/fs/read-data-url ceiling,
# well within /api/media's 25 MB cap.
LOCAL_MEDIA_MAX_BYTES = 16 * 1024 * 1024
TOOLSET = "conduit"

SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Show something on the user's phone screen in Conduit. On a voice call, use it for anything better seen "
        "than heard: tables, charts, forecasts, recipes and other step-by-step instructions, lists, comparisons, "
        "code, images and links, and whenever the user asks to see or show something. Never ask whether to show a "
        "card: show it, or answer in text. In a typed chat most answers need no card: use one only when the user "
        "asks to see something or it shows what prose and a short list can't (the weather or a forecast, several "
        "places, a plan by day, numbers to compare, a list to tick off, a diff), never for an explanation, advice, a short "
        "answer or a few points, unless this profile's drawing rule switched on Proactive boards. When the user has said how they want cards used, do as they say. When you do "
        "show something, prefer cards, which Conduit draws natively: a map with pins and a route, one place in detail, several "
        "places to swipe through, big numbers (stats), a line, bar or pie chart, a weather forecast, a comparison "
        "of two to four options, steps the user can tick off (with timers), photos, videos or audio to play, people "
        "to call, message or email, the status of something in progress (a delivery, a flight, a match, a job), "
        "a table to sort, a day-by-day plan (timeline), a checklist whose ticks are kept, a ranked list, progress "
        "toward goals, a tip or warning (callout), or a diff of changes to code, a config or any text (give a patch, "
        "a patch_file for a long one, or before and after; put the pull request or commit in source), or a composed "
        "card you build from text, metrics, badges, icons, images, progress bars, fields and buttons for anything "
        "else (an email ready to send, a day's agenda, an idea to act on). A composed card can also carry state and "
        "JavaScript that run on the device, so sliders, steppers and choices change it at once with no message to "
        "you: a calculator, a recipe scaler, a unit converter, a time-zone or budget planner (the drawing-boards "
        "skill's Interactive cards recipe). When a choice is easier to see than to "
        "describe (layouts, colours, charts, posters, before and after), show a review card: its options as HTML "
        "pages or pictures, one decision as a quick pick or several the user marks Approve, Change or Skip with "
        "notes; their marks come back as their message, and you show the next round with the review's id. Any card can carry up to three buttons "
        "(actions): open a link, copy, send a message as the user, or tap, which reaches you at once as the user's "
        "message with the card's field values: do it with your tools, then show the card again under its live name "
        "with the result. A tap is the user's OK for exactly what the card showed, so put what will happen on the "
        "card and give a send, buy or delete button a confirm. Save a composed card you'll show again with "
        "save_templates and show it by name (type template). Up to 12 "
        "cards make a board: put a short title on each, use "
        "layout tabs for one card at a time, and give next: the follow-ups the user would likely send, which a tap "
        "sends. "
        "When the user asks you to text someone, show a contact card for them with their phone (or, when they "
        "have none, the email they use for iMessage) and the message you wrote: Conduit offers Send text, which opens Messages with it filled in, and the user taps Send there. "
        "Say it's ready to send, never that it was sent. "
        "To keep a card up to date, give it a live name and show the whole card again with the same name as "
        "things change: it replaces the earlier one. For places, Conduit adds what Apple "
        "Maps knows (address, phone, website, travel time), so give names, addresses, coordinates or conduit_maps "
        "place ids, and only ratings, hours, prices and photos you actually found, each with its source; never draw "
        "a map of your own as an HTML page. Name the "
        "source of numbers, forecasts, media and statuses you got from a tool or site; a forecast and media need "
        "one, and media may be a direct https link or a local image file inside the gateway's images, screenshots or "
        "cache folder (such as a screenshot path from a tool result). For anything else, "
        "write Markdown: tables for data, numbered lists for steps, ![description](url) for images (direct image "
        "URLs you actually found) and [title](url) for links. Then say in a sentence that it's on their screen and "
        "give the gist; don't read it out, and don't repeat it in your reply. In a typed chat, use it only for "
        "cards and write the rest in your reply: Markdown alone shows nothing there. If the answer lists "
        f"problems, fix those cards and show the whole board again. The cards parameter lists each card field "
        f"without its inside: before you first fill a field in this chat, call with card_fields naming it (and "
        f"no cards) to read its shape. For a trip plan, a comparison, a dashboard, a tracker or "
        f"options to choose between, load "
        f"skill_view(\"conduit_push:{SKILL_NAME}\") first."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "maxLength": MAX_CARD_TITLE_CHARS,
                      "description": f"A short heading, a few words (up to {MAX_CARD_TITLE_CHARS} characters)."},
            "markdown": {"type": "string", "maxLength": MAX_CARD_MARKDOWN_CHARS,
                         "description": f"What to show, as Markdown (up to {MAX_CARD_MARKDOWN_CHARS} characters). "
                                        "Leave it out when cards say it all."},
            "cards": card_schema.tool_parameter("Cards for Conduit to draw, shown above the Markdown: an array of "
                                                "card objects, not a JSON string. Each card field here says what "
                                                "it is, not what goes inside it: read that with card_fields first.",
                                                {"template": card_templates.TEMPLATE_INPUT}, fields_on_request=True),
            "card_fields": {
                "type": "array", "maxItems": 8,
                "items": {"type": "string",
                          "enum": card_schema.outlined_fields({"template": card_templates.TEMPLATE_INPUT})},
                "description": ("The card fields whose full shape you need (places, weather, sections and the "
                                "rest): the answer gives each one's schema, and shows nothing when you pass no cards. Ask "
                                "once per chat, before you first fill a field, then call again with the cards.")},
            "from_work": {"type": "string",
                          "description": "In a Bot Chat: a workstream's ref (\"W3\") whose update says it showed "
                                         "cards in its own chat, or that its report names options to choose "
                                         "between. Shows those cards here as it drew them, and those options as "
                                         "a review card for it; leave out cards, layout and next."},
            "save_templates": card_templates.SAVE_SCHEMA,
            "layout": card_schema.LAYOUT_SCHEMA,
            "next": card_schema.NEXT_SCHEMA,
        },
        "required": ["title"],
    },
}

INVALID_CARDS_NOTE = ("None of the cards could be shown: each needs a type and that type's field (places with "
                      "names for map, place and places, people for contact; stats, chart, weather, options, steps, "
                      "media, status, table (columns and rows), timeline, checklist, list, progress, callout or diff "
                      "(a patch, a patch_file, or before and after) for the others), "
                      "and a forecast and media need their source. To read a field's shape, call with card_fields "
                      "naming it.")
UNSUPPORTED_CARDS_NOTE = ("This version of Conduit can't draw these cards. On a call, show it as Markdown instead; "
                          "in a typed chat, write it in your reply.")
LEFT_OUT_NOTE = ("This version of Conduit can't draw {kinds} cards, so they weren't shown: give what they held in "
                 "your reply.")
NO_TEXT_DRAFTS_NOTE = ("This version of Conduit can't fill in a text message, so the message was left off the card: "
                       "give the user the text in your reply.")
NO_EMAIL_TEXTS_NOTE = ("This version of Conduit can fill in a text only to a phone number, so the message to someone "
                       "with just an email was left off the card: give the user the text in your reply.")
NO_LOCAL_MEDIA_NOTE = ("This version of Conduit can't draw local host images inside cards, so those were left out: "
                       "attach them with MEDIA:<path> in your reply instead.")
SHOWN_NOTE = ("On the user's screen. Say in a sentence that it's there and give the gist; don't read it out or "
              "repeat it in your reply.")
IN_CHAT_NOTE = ("The cards are shown in the chat; Markdown isn't, so put anything else in your reply. Give the "
                "gist in a sentence or two; don't repeat the cards' details.")
TYPED_CHAT_NOTE = ("This turn shows in the chat, not on a call's screen, and the chat draws cards but not Markdown, "
                   "so nothing was shown: write it in your reply instead.")
CHAT_NO_CARDS_NOTE = ("This version of Conduit draws no cards in a chat. Put the markdown below in your reply "
                      "instead, as it is or tidied up.")
NOT_CONDUIT_NOTE = ("This conversation isn't open in Conduit, so cards can't be drawn. Put the markdown below in "
                    "your reply instead, as it is or tidied up.")
PROBLEMS_NOTE = ("Some of it was left out; problems says what and why. Fix those parts and show the whole board "
                 "again if they matter, or give them in your reply.")
ROOM_NOTE = ("A group room shows messages, not cards. Put the markdown below in your reply instead, as it is or "
             "tidied up.")
OLD_BOARD_NOTE = ("This version of Conduit draws at most {count} cards, one under another, with no follow-ups, so "
                  "the rest weren't shown: give them in your reply.")
OLD_BOARD_LAYOUT_NOTE = ("layout: this version of Conduit draws cards one under another, with no tabs, left out")
OLD_BOARD_NEXT_NOTE = ("next: this version of Conduit draws no follow-ups, left out: offer them in your reply if "
                       "they matter")
ROOM_CONTACTS_NOTE = ("cards: a contact card holds the user's own details and drafts, so it isn't shared into a "
                      "room: leave it out of your reply too")
ROOM_SHOWN_NOTE = ("Shown as cards under your next message in the room, for the people reading it in Conduit. "
                   "The room's other agents read only your message, so give them what they need from it in a "
                   "sentence or two; don't repeat the cards.")
ROOM_MARKDOWN_NOTE = "A group room shows messages, not a screen, so nothing was shown: write it in your reply."
ROOM_NOTHING_NOTE = "A group room shows messages, and nothing on this board can go to one."
ROOM_PROBLEMS_NOTE = ("Some of it was left out; problems says what and why. Give the rest in your reply if it "
                      "matters, never the contact.")
DESKTOP_SHOWN_NOTE = ("Hermes Desktop draws these cards where your reply holds this line, on a line of its own: "
                      "{line} Write it once, where the board goes, and give the gist in a sentence or two; don't "
                      "repeat the cards.")
PLACED_NOTE = ("They're drawn above your reply. To put them at a place in your reply instead (under the paragraph "
               "they illustrate), write this line there, once, on a line of its own: {line}")
TEXT_LAYOUT_NOTE = "layout: these messages show no tabs, left out"
DIFF_NOT_KEPT_NOTE = ("cards: a diff was too long to send whole and couldn't be kept on the host, so its card lists "
                      "the files without their lines: give the changes that matter in your reply")
TEXT_NEXT_NOTE = "next: these messages show no follow-ups, left out: offer them in your reply if they matter"
OLD_ACTIONS_NOTE = ("cards: this version of Conduit draws no buttons or fields, so they were left out: offer what they "
                    "did in your reply")
OLD_CODE_NOTE = ("cards: this version of Conduit runs no card code, so state, code, bind, on and run buttons were left "
                 "out, sliders and steppers became number fields, segmented a choice, and nested sections were put at "
                 "the top: the card shows the values written in it")
OLD_CHARTS_NOTE = ("cards: this version of Conduit draws no charts or tables inside a composed card and fewer chart kinds, so "
                   "those became text, and a chart card its nearest kind with up to 24 labels")
DESKTOP_CHARTS_NOTE = ("cards: Hermes Desktop draws no charts or tables inside a composed card and fewer chart kinds, so "
                       "those became text, and a chart card its nearest kind with up to 24 labels")
ROOM_ACTIONS_NOTE = ("cards: a tap in a room would speak for the user to everyone in it, so fields and send and tap "
                     "buttons were left out; open and copy buttons stay")
SAVED_NOTE = "Saved. Show a template with a card of type template, its name and the values for its slots."
REVIEW_SHOWN_NOTE = ("The review {id} is round {round}: the user marks it in the chat and their marks come back as "
                     "their message. Don't ask them to reply in words, and don't post your own got-it.")
REVIEW_FOR_NOTE = (" Their marks go to {ref}, which builds the next round; show it with this review's id and for "
                   "{ref}.")
REVIEW_NEXT_NOTE = (" Show the next round with this review's id, so it stays the same review, and each decision's "
                    "id (d1, d2…) as this round has it.")
ROOM_REVIEW_NOTE = ("cards: a review in a group room comes later (everyone votes), so it was left out: describe the "
                    "options in your reply")
WORKSTREAM_REVIEW_NOTE = ("cards: only the Bot Chat shows a review, so it was left out: write the options' pages to "
                          "files and name them in your report; the Bot Chat shows them for you")
SPOKEN_REVIEW_NOTE = ("cards: a review is marked in the chat, not on a call, so it was left out: say you'll put the "
                      "options in the chat, and show them once the user types there")
NO_REVIEWS_NOTE = "cards: reviews can't be kept on this host right now, left out"
REVIEW_ELSEWHERE_NOTE = ("cards[{index}].review: {id} belongs to {ref}, which makes every round of it: show its rounds "
                         "with for {ref}, and send what the user says about it to {ref} with work_send")


BOARD_RULE = ("[Conduit draws boards, but most answers read best as plain text: an explanation, advice, a short "
              "answer, a few points or a conversation get no board. Draw one only when the user asks to see "
              "something or the answer would be hard to read without it (the weather or a forecast, places on a map, a plan by "
              "day, numbers to compare across options or over time, a list to tick off, changes to code or a "
              "config as a diff): show it with conduit_show as cards (through tool_search and tool_call when it's "
              "deferred), with next for the obvious follow-ups, and keep your reply to the gist. Draw a second "
              "board in a reply only when it shows something the first doesn't. When the user has said how they want cards used, do as they say. Never draw data "
              "as an HTML ::preview page.]")
# What every version of the rule says (standing_notes): Conduit's and Hermes
# Desktop's, the default and Proactive boards. One slot for them all, so a chat
# whose newest copy is another version hears the rule it now has.
BOARD_RULE_SLOT = " draws boards"
TEMPLATES_RULE = "[Your saved card templates (conduit_show type template): {names}.]"
# A profile's display.conduit_proactive_boards, switched on in Conduit's
# Settings > Chat: when it's true the rule beside a turn draws boards
# proactively for anything a visual explains better, without an explicit
# request; unset or anything else is off, leaving the default rule.
PROACTIVE_BOARDS_SETTING = "conduit_proactive_boards"
# No card draws an architecture or a flow: Conduit draws a mermaid block of the
# reply as a diagram (both apps), which Hermes Desktop's rule leaves out.
_DIAGRAM_RULE = ("For a system's architecture or a workflow, which no card draws, write a short ```mermaid diagram in "
                 "your reply, which Conduit draws in place. ")
PROACTIVE_BOARD_RULE = (
    "[Conduit draws boards. This profile switched on Proactive boards: draw one without being asked when a visual "
    "makes the answer clearly easier to understand (the weather or a forecast, places on a map, a plan by day, "
    "options or numbers to compare, a system's parts, a process with stages, UI states, a list to tick off, changes "
    "to code or a config as a diff). A short answer, a few points or a conversation still gets none. Where the "
    "conduit_show description or the drawing-boards skill say to draw only when the user asks or the answer would be "
    "hard to read without one, or never for an explanation, follow this rule instead. Show it with conduit_show as "
    "cards (through tool_search and tool_call when it's deferred). " + _DIAGRAM_RULE + "Keep the explanation in your "
    "reply, without repeating the board. Draw a second board in a reply only when it shows something the first "
    "doesn't. When the user has said how they want cards used, do as they say. Never draw data as an HTML ::preview "
    "page.]")


DESKTOP_BOARD_RULE = BOARD_RULE.replace("[Conduit draws boards", "[Hermes Desktop draws boards")
DESKTOP_PROACTIVE_BOARD_RULE = PROACTIVE_BOARD_RULE.replace(
    "[Conduit draws boards", "[Hermes Desktop draws boards").replace(_DIAGRAM_RULE, "")
# A Conduit that draws the HTML a reply writes ("reply-html": a page in a card,
# a few tags as text) hears it may, but only for what no card covers (Eric
# 2026-11-26: data stays on conduit_show).
REPLY_HTML_FEATURE = "reply-html"
_REPLY_HTML_DRAWING_RULE = (
    "HTML written in your reply draws too (a page in a card; <details>, <mark>, <kbd> and a colored <span> in the "
    "text), but only for a visual no card covers: never draw data a card can show as HTML or a ::preview page.]")
REPLY_HTML_BOARD_RULE = BOARD_RULE.replace("Never draw data as an HTML ::preview page.]", _REPLY_HTML_DRAWING_RULE)
REPLY_HTML_PROACTIVE_BOARD_RULE = PROACTIVE_BOARD_RULE.replace(
    "Never draw data as an HTML ::preview page.]", _REPLY_HTML_DRAWING_RULE)


# A Conduit that draws a card written straight into the reply (card_markup)
# hears how: for a card built from parts, above all one the user plays with.
# conduit_show keeps the ready-made kinds, calls, templates and rooms.
UI_RULE = """[A card you'd build from parts (type composed: a calculator, a scaler, a planner, a form) goes straight into your reply instead, in a typed chat: a ```ui code block, which Conduit draws as you write it, with no tool call. On a voice call, in a group room, for a saved template and for the other card types use conduit_show. One card per block:
```ui
<Card title="Bagels" live="bagels">
<State servings={4} />
<Script>function derive(s) { return { flour: 125 * s.servings } }
function reset() { return { servings: 4 } }</Script>
<Slider bind="servings" min={1} max={24} label="Servings" />
<Row><Metric label="Flour" value={`${flour} g`} start="500 g" /><Metric label="Bagels" value={servings} /></Row>
<Button on="reset">Reset</Button>
<Button action="send" target={`Scale the method for ${servings}`}>Send</Button>
</Card>
```
State and Script come first. Braces hold a literal or an expression over the state and what derive returns; start is what one shows before the code runs. Script is plain functions: no imports, components, timers or network. Tags: Column, Row, Grid columns={2}, Tabs with Tab label, Text role="heading|caption|mono", Metric, Badge tone, Icon symbol, Image src, Progress value, Divider, Input, Select options={["g","oz"]}, Toggle, Date, Number, Slider, Stepper, Segmented, Button (on, or action open, copy or send with target, or action tap, which sends its label; confirm for a send or a purchase). At most 6 fields. No HTML, className or style.]"""


# With a Conduit that waits for a picture still being found, and a web search
# to find it with (card_pictures).
PICTURES_RULE = ("[In a ui block, <Image query=\"sesame bagel\" /> draws a picture found on the web for those words, so you "
                 "needn't look up a link: name what it should show, never anything private about the user. At most "
                 f"{card_markup.MAX_PICTURES} a card, where a picture helps.]")


# With a Conduit that knows which of a card's values a tool's answer gave (card_data).
DATA_RULE = ("[In a ui block, <Data name=\"temp\" tool=\"mcp__weather__now\" args={{city: \"Boston\"}} "
             "path=\"current.temp\" start={72} /> is a state value filled from a tool's answer as your reply ends, the "
             "card already up. path is where it sits in that answer (hours[].temp for a list of them), start is what it "
             "is until then and sets its type, and args is written out, never worked out from the state. What came "
             "back is written into the tag as got: never write that yourself. Use it for a tool whose answer you know "
             "the shape of. It takes only tools that change nothing: "
             f"{', '.join(card_data.READS)} (their read actions) and MCP tools marked read-only. At most "
             f"{card_markup.MAX_DATA} values from {card_markup.MAX_CALLS} calls a card, {card_data.MAX_CALLS} calls a reply.]")


# With a Conduit that draws charts and tables inside a card.
CHARTS_RULE = ("[In a ui block, <Chart kind=\"area\" label=\"Balance\" labels={years} values={balance} /> and <Table "
               "columns={[\"Year\",\"Balance\"]} rows={rows} /> draw data that follows the state. Name a chart's lines with "
               "<Series name=\"Interest\" values={interest} /> inside it. kind: line, area, bar, stacked, pie, donut, scatter "
               "(the first series is x), range (low, then high), waterfall, histogram, combo (bars, then lines) or heatmap "
               "(a row per series). At most 60 labels, 4 series and 50 rows of 6 columns.]")


def _finds_pictures() -> bool:
    try:
        from tools.web_tools import check_web_api_key

        return bool(check_web_api_key())
    except Exception:  # noqa: BLE001 — a Hermes without a web search finds none
        return False


def proactive_boards_enabled() -> bool:
    """Whether this profile opted into Proactive boards
    (`display.conduit_proactive_boards`). Unset, non-boolean or a config
    that can't be read is off, leaving the default "only when they help" rule."""
    try:
        from hermes_cli.config_effective import load_user_config_effective
        display = load_user_config_effective(Path(get_hermes_home()) / "config.yaml").get("display")
    except Exception:  # noqa: BLE001 — the default rule stands if the setting can't be read
        logger.debug("conduit_push: couldn't read the proactive boards setting", exc_info=True)
        return False
    return isinstance(display, dict) and display.get(PROACTIVE_BOARDS_SETTING) is True


def board_rule(turn_source: str | None, desktop_half: Callable[[], bool] = lambda: False,
               spoken: bool = False) -> str | None:
    """The drawing rule for a turn sent from a Conduit that draws boards, or
    from Hermes Desktop with the plugin's Desktop half loaded; nothing
    elsewhere, where boards would only be Markdown. A ``spoken`` turn, whose
    reply is read aloud, hears the default rule: a diagram there is noise."""
    if turn_source == "desktop" and available():
        try:
            if not (_desktop_app() and desktop_half()):
                return None
            return _with_templates(DESKTOP_PROACTIVE_BOARD_RULE if proactive_boards_enabled() else DESKTOP_BOARD_RULE)
        except Exception:  # noqa: BLE001
            return None
    if turn_source != "conduit" or not available():
        return None
    try:
        store = _store()
        if not store.has_feature_everywhere(card_schema.BOARD_FEATURE):
            return None
        html = store.has_feature_everywhere(REPLY_HTML_FEATURE)
        written = store.has_feature_everywhere(card_markup.FEATURE)
        pictures = written and store.has_feature_everywhere(card_pictures.FEATURE) and _finds_pictures()
        charts = written and store.has_feature_everywhere(card_schema.CHARTS_FEATURE)
        data = written and store.has_feature_everywhere(card_data.FEATURE)
    except Exception:  # noqa: BLE001
        return None
    if not spoken and proactive_boards_enabled():
        rule = REPLY_HTML_PROACTIVE_BOARD_RULE if html else PROACTIVE_BOARD_RULE
    else:
        rule = REPLY_HTML_BOARD_RULE if html else BOARD_RULE
    if written:
        rule = f"{rule}\n{UI_RULE}"
    if charts:
        rule = f"{rule}\n{CHARTS_RULE}"
    if pictures:
        rule = f"{rule}\n{PICTURES_RULE}"
    return _with_templates(f"{rule}\n{DATA_RULE}" if data else rule)


def _with_templates(rule: str) -> str:
    """The drawing rule, and the names of the templates saved here, so the
    model knows what it can fill."""
    try:
        names = card_templates.TemplateStore(get_hermes_home()).names()
    except Exception:  # noqa: BLE001 — the rule goes without them
        names = []
    return f"{rule}\n{TEMPLATES_RULE.format(names=', '.join(names))}" if names else rule


class ReviewHost:
    """What a review card needs from the rest of the plugin: where reviews
    are kept, and which chats and workstreams are the bot's."""

    def store(self) -> review_store.KeptReviews:
        raise NotImplementedError

    def in_workstream(self, session: str) -> bool:
        """Whether the chat is a workstream's whose Bot Chat shows its reviews."""
        return False

    def is_bot_chat(self, session: str) -> bool:
        return False

    def workstream(self, ref: str) -> bool:
        return False


def register(ctx: Any, *, is_child: Callable[[Any], bool] = lambda _: False,
             is_room: Callable[[Any], bool] = lambda _: False,
             room_board: Callable[[Any, dict[str, Any]], bool] = lambda *_: False,
             desktop_board: Callable[[dict[str, Any]], str | None] = lambda _: None,
             line_board: Callable[[dict[str, Any]], str | None] = lambda _: None,
             keep_diff: Callable[[dict[str, Any]], str | None] = lambda _: None, skill_path: Any = None,
             reviews: ReviewHost | None = None) -> None:
    """Registers the tool and its recipes, if this Hermes supports plugin
    tools and skills."""
    if skill_path is not None:
        plugin_skills.register(ctx, SKILL_NAME, skill_path, SKILL_LINE)
    if not hasattr(ctx, "register_tool"):
        return

    def handler(args: Any, session_id: Any = None, **_: Any) -> str:
        return handle(args, session_id=session_id, is_child=is_child, is_room=is_room, room_board=room_board,
                      desktop_board=desktop_board, line_board=line_board, keep_diff=keep_diff, reviews=reviews)

    tool = {"name": TOOL_NAME, "toolset": TOOLSET, "schema": SCHEMA, "handler": handler, "check_fn": available}
    try:
        try:
            ctx.register_tool(**tool, description=SCHEMA["description"], emoji="🖼️")
        except TypeError:
            ctx.register_tool(**tool)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: could not register %s", TOOL_NAME, exc_info=True)


def _as_text(error: str, note: str, cards: list[dict[str, Any]], problems: list[str]) -> dict[str, Any]:
    """The board as Markdown for a reply, where no cards can be drawn."""
    return _with_problems({"ok": False, "error": error, "note": note, "markdown": _fallback(cards)}, problems)


def _with_problems(answer: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    """An answer with what normalization dropped, and what to do about it."""
    if problems:
        # A room's reply never carries the contact it was spared.
        tail = ROOM_PROBLEMS_NOTE if ROOM_CONTACTS_NOTE in problems else PROBLEMS_NOTE
        answer["note"] = f"{answer['note']} {tail}"
        answer["problems"] = problems[:20]
    return answer


def _store() -> PresentStore:
    return PresentStore(get_hermes_home())


def available() -> bool:
    """Shown to the model only while a Conduit that shows cards on a call has
    exchanged with this profile recently, or a Conduit that draws cards in
    chats has exchanged with it in the last 30 days. A relay pairing isn't
    needed: cards go through the dashboard, so a Conduit for desktop, which
    can't pair with the relay, gets the tool too (notifier#1352)."""
    try:
        store = _store()
        return store.can_show() or store.has_feature(CHAT_CARDS_FEATURE)
    except Exception:  # noqa: BLE001
        return False


def call_screen() -> bool:
    """Whether a Conduit that shows cards on a call's screen has exchanged
    with this profile recently. One that only draws cards in chats (Conduit
    for desktop) has no call screen, so a call's turn isn't told of one."""
    try:
        return _store().can_show()
    except Exception:  # noqa: BLE001
        return False


def handle(args: Any, *, session_id: Any = None, is_child: Callable[[Any], bool] = lambda _: False,
           is_room: Callable[[Any], bool] = lambda _: False,
           room_board: Callable[[Any, dict[str, Any]], bool] = lambda *_: False,
           desktop_board: Callable[[dict[str, Any]], str | None] = lambda _: None,
           keep_diff: Callable[[dict[str, Any]], str | None] = lambda _: None,
           reviews: ReviewHost | None = None,
           line_board: Callable[[dict[str, Any]], str | None] = lambda _: None) -> str:
    try:
        return json.dumps(_handle(args if isinstance(args, dict) else {}, session_id, is_child, is_room, room_board,
                                  desktop_board, keep_diff, reviews, line_board), ensure_ascii=False)
    except Exception:  # noqa: BLE001 — a tool must never raise
        logger.warning("conduit_show failed", exc_info=True)
        return json.dumps({"ok": False, "error": "unavailable",
                           "note": "It couldn't be shown. Tell the user the gist instead."})


def _handle(args: dict[str, Any], session_id: Any, is_child: Callable[[Any], bool],
            is_room: Callable[[Any], bool] = lambda _: False,
            room_board: Callable[[Any, dict[str, Any]], bool] = lambda *_: False,
            desktop_board: Callable[[dict[str, Any]], str | None] = lambda _: None,
            keep_diff: Callable[[dict[str, Any]], str | None] = lambda _: None,
            reviews: ReviewHost | None = None,
            line_board: Callable[[dict[str, Any]], str | None] = lambda _: None) -> dict[str, Any]:
    session = session_id.strip() if isinstance(session_id, str) else ""
    # The user's screen belongs to the conversation they're in, not to a
    # subagent's work.
    if is_child(session):
        return {"ok": False, "error": "subagent",
                "note": "Only the main conversation can show things on the user's screen. Report back instead."}
    if args.get("card_fields") is not None:
        # The full shape of the card fields asked for (card_schema.field_shapes, notifier#1476).
        notes: list[str] = []
        shapes = card_schema.field_shapes(args["card_fields"], {"template": card_templates.TEMPLATE_INPUT}, notes)
        if not any(args.get(key) not in (None, "", []) for key in ("cards", "markdown", "from_work")):
            if args.get("save_templates") not in (None, []):
                notes.insert(0, "save_templates: nothing saved, since nothing was shown; send it with the cards")
            return {"ok": bool(shapes), "card_fields": shapes,
                    "note": ("Nothing was shown. Fill the cards with these fields, then call conduit_show again."
                             if shapes else "None of those is a card field."),
                    **({"problems": notes[:20]} if notes else {})}
        args = {key: value for key, value in args.items() if key != "card_fields"}
        answered = _handle(args, session_id, is_child, is_room, room_board, desktop_board, keep_diff, reviews,
                           line_board)
        problems = [*notes, *answered.get("problems", [])][:20]
        return {**answered, "card_fields": shapes, **({"problems": problems} if problems else {})}
    if args.get("from_work") is not None:
        # A workstream's cards, shown in the Bot Chat, where the user is.
        from . import work_tool

        board, why = work_tool.shown_board(session, args["from_work"])
        if board is None:
            return {"ok": False, "error": "no_cards", "note": why}
        args = {**{key: value for key, value in args.items() if key not in ("from_work", "save_templates")},
                "cards": _next_rounds(board["cards"], session, reviews), "layout": board.get("layout"),
                "next": board.get("next")}
        if not (isinstance(args.get("title"), str) and args["title"].strip()):
            args["title"] = board.get("title") or "From your work"
    problems: list[str] = []
    saved: list[str] = []
    templates = card_templates.TemplateStore(get_hermes_home())
    if args.get("save_templates") is not None:
        saved = templates.save(args["save_templates"], problems)
    # Only unwrapping writes a cards_not_json note: told apart there, so a
    # card's own text carrying the same words can't pass for one (#1010).
    not_json = False
    if args.get("cards") is not None:
        unwrapping: list[str] = []
        args = {**args, "cards": _cards_unwrapped(args["cards"], unwrapping)}
        not_json = any(CARDS_NOT_JSON_MARK in problem for problem in unwrapping)
        problems.extend(unwrapping)
    given = _filled_templates(args.get("cards"), templates, problems)
    given = _reviews_kept(given, session, problems, reviews, is_room)
    # Every round kept above, however the card spelled its type.
    kept = [card["review"] for card in given if isinstance(card, dict) and _is_review(card)] \
        if isinstance(given, list) and reviews is not None else []
    card_indices: list[int] = []
    cards = card_schema.normalize_cards(given, problems, indices=card_indices)
    # frames is host-populated from live_frame_store; never trust model-provided frame lists.
    cards = [{k: v for k, v in card.items() if k != "frames"} if "frames" in card else card for card in cards]
    cards = _validate_local_media(cards, problems, card_indices=card_indices)
    if args.get("cards") not in (None, []) and not cards:
        _drop_unshown(reviews, kept, [])
        if not_json:
            return {"ok": False, "error": "cards_not_json", "note": CARDS_NOT_JSON_ERROR_NOTE,
                    "problems": problems[:20], **({"saved": saved} if saved else {})}
        return {"ok": False, "error": "invalid_cards", "note": INVALID_CARDS_NOTE, "problems": problems[:20],
                **({"saved": saved} if saved else {})}
    if saved and not cards and not (isinstance(args.get("markdown"), str) and args["markdown"].strip()):
        return _with_problems({"ok": True, "saved": saved, "note": SAVED_NOTE}, problems)
    try:
        answer = _handle_cards(args, session, cards, problems, is_room, room_board, desktop_board, keep_diff,
                               line_board)
    except BaseException:
        _drop_unshown(reviews, kept, [])  # a show that failed keeps no round
        raise
    if saved:
        answer["saved"] = saved
    # Hermes Desktop's half draws the card but takes no marks (an open gap).
    # Conduit's own answer names a line too, and its review is marked.
    for_desktop = answer.pop(_FOR_DESKTOP, False)
    shown = [card["review"] for card in answer.get("cards", []) if card.get("type") == "review"] \
        if answer.get("ok") and not for_desktop else []
    # A round no card shows (this Conduit draws no reviews, the turn went to
    # Desktop, the card was dropped) isn't kept as one to mark.
    _drop_unshown(reviews, kept, shown)
    if shown and answer.get("ok"):
        review = shown[0]
        answer["note"] += " " + REVIEW_SHOWN_NOTE.format(id=review["id"], round=review["round"]) + (
            REVIEW_FOR_NOTE.format(ref=review["for"]) if review.get("for") else REVIEW_NEXT_NOTE)
    return answer


def _next_rounds(cards: list[Any], session: str, reviews: ReviewHost | None) -> list[Any]:
    """The workstream's cards, a review the plugin made from its report (no
    id) shown as the next round of the review that workstream already has
    open in this chat, so every round stays one review (Eric, 2026-11-08)."""
    if reviews is None or not any(isinstance(card, dict) and _is_review(card) for card in cards):
        return cards
    try:
        open_reviews = reviews.store().open_reviews(session)
    except (review_store.ReviewError, OSError):
        return cards
    shown = []
    for card in cards:
        given = card.get("review") if isinstance(card, dict) and _is_review(card) else None
        if isinstance(given, dict) and given.get("for") and not given.get("id"):
            earlier = next((meta["id"] for meta in open_reviews if meta.get("for") == given["for"]), None)
            if earlier:
                card = {**card, "review": {**given, "id": earlier}}
        shown.append(card)
    return shown


def _drop_unshown(reviews: ReviewHost | None, kept: list[dict[str, Any]], shown: list[dict[str, Any]]) -> None:
    showing = {(review["id"], review["round"]) for review in shown}
    # Newest first: only a review's newest round can be taken back.
    for review in reversed(kept):
        if (review["id"], review["round"]) in showing:
            continue
        try:
            reviews.store().drop_round(review["id"], review["round"])
        except (review_store.ReviewError, OSError):
            logger.debug("conduit_show: couldn't drop an unshown review round", exc_info=True)


def open_reviews_note(reviews: list[dict[str, Any]]) -> str | None:
    """The turn's line on the chat's open reviews (review_store.open_reviews):
    the id to show each one's next round under, and the workstream it stays
    with."""
    if not reviews:
        return None
    lines = []
    for meta in reviews[:3]:
        kept = meta["rounds"][-1]
        marks = kept.get("marks") or {}
        marked = {entry.get("decision") for entry in marks.get("decisions", [])}
        if not marks:
            state = "waiting on the user's marks"
        elif {decision["id"] for decision in kept.get("decisions", [])} <= marked:
            state = "marked, waiting on its next round"
        else:
            state = "partly marked (the user left some decisions unmarked), waiting on its next round"
        line = f'- {meta["id"]} "{meta["title"] or "untitled"}", round {len(meta["rounds"])}: {state}'
        if meta["for"]:
            line += f'; it belongs to {meta["for"]}: what the user says about it goes to {meta["for"]} (work_send)'
        lines.append(line)
    return ("[Conduit: reviews open in this chat (conduit_show review cards). Show a next round with its id; a "
            "new review only for new options:\n" + "\n".join(lines) + "]")


_ID_CHARS = re.compile(r"[^A-Za-z0-9_-]+")


def _short_id(value: Any) -> str:
    """A decision's or option's id as the tool gave it, letters, digits, _ and
    - only."""
    return _ID_CHARS.sub("", card_schema.clean_text(value))[:40] if isinstance(value, str) else ""


def _text(value: Any, limit: int) -> str:
    return card_schema.clean_text(value).strip()[:limit].rstrip() if isinstance(value, str) else ""


def _is_review(card: dict[str, Any]) -> bool:
    return isinstance(card.get("type"), str) and card_schema.clean_text(card["type"]).strip().lower() == "review"


def _reviews_kept(given: Any, session: str, problems: list[str], reviews: ReviewHost | None,
                  is_room: Callable[[Any], bool]) -> Any:
    """The cards with each review's options kept on the host, round by
    round, and the review as the card carries it: labels, ids and pictures'
    links, never a page (review_store)."""
    if not isinstance(given, list):
        return given
    cards = []
    shown: set[str] = set()
    for index, raw in enumerate(given):
        if isinstance(raw, dict) and _is_review(raw):
            wanted = raw.get("review", {}).get("id") if isinstance(raw.get("review"), dict) else None
            if _text(wanted, 40) in shown:
                # One round of a review per answer: a second card's round could never be marked.
                problems.append(f"cards[{index}].review.id: another card here shows that review; left out")
                continue
            raw = _kept_review(raw, index, session, problems, reviews, is_room)
            if raw is None:
                continue
            shown.add(raw["review"]["id"])
        cards.append(raw)
    return cards


def _kept_review(raw: dict[str, Any], index: int, session: str, problems: list[str], reviews: ReviewHost | None,
                 is_room: Callable[[Any], bool]) -> dict[str, Any] | None:
    path = f"cards[{index}]"
    if session and is_room(session):
        problems.append(ROOM_REVIEW_NOTE)
        return None
    if reviews is None:
        problems.append(NO_REVIEWS_NOTE)
        return None
    if session and reviews.in_workstream(session):
        problems.append(WORKSTREAM_REVIEW_NOTE)
        return None
    if turn_surface.turn_entry(session) == "spoken" and calls.in_call():
        # Spoken with no call live (a call's job after the hang-up), the
        # chat is where it shows, and the review is marked there.
        problems.append(SPOKEN_REVIEW_NOTE)
        return None
    given = raw.get("review")
    if not isinstance(given, dict) or not isinstance(given.get("decisions"), list):
        problems.append(f"{path}.review: a review card needs its decisions, each with its options")
        return None
    store = reviews.store()
    wanted = _text(given.get("id"), 40)
    existing = None
    if wanted:
        try:
            existing = store.get(wanted)
        except review_store.ReviewError:
            existing = None
        if existing is None:
            problems.append(f"{path}.review.id: no review {wanted} is kept here (they go after a month); leave id "
                            "out to start a new one")
            return None
    for_ref = _text(given.get("for"), 8)
    if for_ref and not card_schema.WORK_REF.fullmatch(for_ref):
        problems.append(f"{path}.review.for: a workstream ref like W3, left out")
        for_ref = ""
    elif for_ref and not reviews.is_bot_chat(session):
        problems.append(f"{path}.review.for: only a Bot Chat shows a review for a workstream, left out")
        for_ref = ""
    elif for_ref and not reviews.workstream(for_ref):
        problems.append(f"{path}.review.for: {for_ref} isn't one of this bot's workstreams; show the review for "
                        "the one that made the options")
        return None
    if existing is not None and existing["for"] and not reviews.is_bot_chat(session):
        # Its marks go to its workstream from the Bot Chat alone.
        problems.append(f"{path}.review: {wanted} belongs to {existing['for']}, so only the Bot Chat shows its rounds")
        return None
    if existing is not None:
        bound = existing["for"]
        if bound and for_ref and for_ref != bound:
            problems.append(REVIEW_ELSEWHERE_NOTE.format(index=index, id=wanted, ref=bound))
            return None
        if bound:
            for_ref = bound
        elif for_ref:
            problems.append(f"{path}.review.for: {wanted} started outside a workstream, so its rounds stay in this "
                            "chat; left out")
            for_ref = ""
    title = _text(raw.get("title"), card_schema.CARD_SCHEMA["properties"]["title"]["maxLength"])
    decisions, pages = _review_decisions(given["decisions"], f"{path}.review", problems,
                                         existing["rounds"] if existing is not None else [])
    if not decisions:
        problems.append(f"{path}.review: no decision has two options that could be shown")
        return None
    started = ""
    try:
        review_id = wanted or store.start(title, session, for_ref)
        started = "" if wanted else review_id
        number = store.add_round(review_id, title, decisions, pages, session)
        started = ""
        settled = store.settled(review_id, {decision["id"] for decision in decisions}) if existing else []
    except (review_store.ReviewError, OSError) as error:
        if started:
            # A new review whose first round didn't save leaves nothing behind.
            try:
                store.drop_empty(started)
            except (review_store.ReviewError, OSError):
                pass
        problems.append(f"{path}.review: {error}" if isinstance(error, review_store.ReviewError) else NO_REVIEWS_NOTE)
        return None
    review = {"id": review_id, "round": number, **({"for": for_ref} if for_ref else {}), "decisions": decisions,
              **({"settled": settled} if settled else {})}
    return {**{key: value for key, value in raw.items() if key != "review"}, "review": review}


def _review_decisions(given: list[Any], path: str, problems: list[str],
                      rounds: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The decisions as the card shows them, and the pages their options
    open, by decision and option id. A decision given without an id takes
    the id an earlier round gave a decision of the same title, so its marks
    carry over; otherwise the first d1, d2, ... that no decision here or in
    an earlier round has. Ids are given once every decision is checked, so
    one left out holds none."""
    if len(given) > 6:
        problems.append(f"{path}.decisions: six at most, the rest were left out")
    kept: list[tuple[str, str, dict[str, Any], dict[str, str]]] = []
    for d_index, raw in enumerate(given[:6]):
        checked = _review_decision(raw, f"{path}.decisions[{d_index}]", problems)
        if checked is not None:
            kept.append((f"{path}.decisions[{d_index}]", _short_id(raw.get("id")), *checked))
    # Each title's ids in the latest round that showed it, in order.
    by_title: dict[str, list[str]] = {}
    used_before: set[str] = set()
    for earlier_round in rounds or []:
        titled: dict[str, list[str]] = {}
        for earlier in earlier_round.get("decisions", []):
            titled.setdefault(str(earlier.get("title", "")).casefold(), []).append(earlier["id"])
            used_before.add(earlier["id"])
        by_title.update(titled)
    explicit = {named for _, named, _, _ in kept if named}
    decisions: list[dict[str, Any]] = []
    pages: dict[str, str] = {}
    seen: set[str] = set()
    for where, named, decision, option_pages in kept:
        decision_id = named
        if not decision_id:
            # The first of the title's earlier ids that no decision here
            # holds or names.
            decision_id = next((earlier for earlier in by_title.get(decision["title"].casefold(), [])
                                if earlier not in explicit and earlier not in seen), "")
        if not decision_id:
            number = 1
            while f"d{number}" in explicit or f"d{number}" in seen or f"d{number}" in used_before:
                number += 1
            decision_id = f"d{number}"
        if decision_id in seen:
            problems.append(f"{where}.id: another decision has it, left out")
            continue
        seen.add(decision_id)
        decisions.append({"id": decision_id, **decision})
        pages.update({f"{decision_id}/{option_id}": page for option_id, page in option_pages.items()})
    return decisions, pages


def _review_decision(raw: Any, where: str, problems: list[str]) -> tuple[dict[str, Any], dict[str, str]] | None:
    """A decision as the card shows it, without its id, and the pages its
    options open by option id; None when it can't be shown."""
    if not isinstance(raw, dict):
        problems.append(f"{where}: not a decision, left out")
        return None
    title = _text(raw.get("title"), 80)
    if not title:
        problems.append(f"{where}.title: a decision needs one, left out")
        return None
    options: list[dict[str, Any]] = []
    option_pages: dict[str, str] = {}
    taken: set[str] = set()
    recommended = False
    raw_options = raw.get("options") if isinstance(raw.get("options"), list) else []
    if len(raw_options) > 6:
        problems.append(f"{where}.options: six at most, the rest were left out")
    for o_index, option_raw in enumerate(raw_options[:6]):
        named = f"{where}.options[{o_index}]"
        if not isinstance(option_raw, dict):
            problems.append(f"{named}: not an option, left out")
            continue
        label = _text(option_raw.get("label"), 60)
        if not label:
            problems.append(f"{named}.label: an option needs one, left out")
            continue
        option_id = _short_id(option_raw.get("id")) or next(
            letter for letter in "ABCDEFGHIJKL" if letter not in taken)
        if option_id in taken:
            problems.append(f"{named}.id: another option has it, left out")
            continue
        try:
            kind, content = review_store.read_page(option_raw)
        except review_store.ReviewError as error:
            problems.append(f"{named}: {error}, left out")
            continue
        option: dict[str, Any] = {"id": option_id, "label": label, "kind": kind}
        text = _text(option_raw.get("text"), 200)
        if text:
            option["text"] = text
        if option_raw.get("recommended") is True and not recommended:
            option["recommended"] = True
            recommended = True
        if kind == "image":
            option["url"] = content
        else:
            option_pages[option_id] = content
        taken.add(option_id)
        options.append(option)
    if len(options) < 2:
        problems.append(f"{where}: a decision needs two options, left out")
        return None
    decision: dict[str, Any] = {"title": title}
    text = _text(raw.get("text"), 300)
    if text:
        decision["text"] = text
    if raw.get("layout") in ("side", "switch", "before_after"):
        decision["layout"] = raw["layout"]
    decision["options"] = options
    return decision, option_pages


# How deep _cards_unwrapped opens wrappers: past this the cards are refused.
_MAX_CARD_WRAPS = 8

# Both the note and the check for cards_not_json use the mark, so a reword
# of the note can't quietly turn that answer back into invalid_cards.
CARDS_NOT_JSON_MARK = "sent as a JSON string that doesn't parse"
CARDS_NOT_JSON_NOTE = ("{where}: " + CARDS_NOT_JSON_MARK + " ({error}, near: {near}), its cards left out. "
                       "Send cards as an array of card objects, not a string. Quotes, apostrophes and accents "
                       "are fine as they are; check that every {{ and [ is closed")
CARDS_NOT_JSON_ERROR_NOTE = ("No card was shown: cards came as a JSON string that doesn't parse (its problems say "
                             "where). Send cards as an array of card objects, not a string, and keep the text as "
                             "written: quotes, apostrophes and accents need no change.")
_NEAR_CHARS = 40


def _not_json_note(text: str, error: json.JSONDecodeError, where: str) -> str:
    """Where a cards string stops parsing, for the model to fix that spot
    instead of guessing: Angelos blamed French quotes and stripped every
    apostrophe and accent, when a } was missing (2026-11-22)."""
    near = text[max(0, error.pos - _NEAR_CHARS):error.pos + _NEAR_CHARS].replace("\n", " ")
    # A lone surrogate in the model's text would break the answer's UTF-8.
    near = near.encode("utf-8", "replace").decode("utf-8")
    return CARDS_NOT_JSON_NOTE.format(where=where, error=f"{error.msg} at character {error.pos}", near=json.dumps(near, ensure_ascii=False))


CARD_WRAPS_NOTE = ("cards: wrapped more than {depth} deep (lists, JSON strings or {{\"cards\": ...}} "
                   "inside each other), the cards inside left out; send them as one list")


def _cards_unwrapped(given: Any, problems: list[str] | None = None, depth: int = 0, where: str = "cards") -> Any:
    """The cards as the list the schema asks for, however a model wrapped
    them: a list sent as a JSON string, one card on its own, a
    ``{"cards": ...}`` wrapper, or the list inside another list
    (``[[{...}]]``), each of these inside the others too, a JSON string
    sitting in the list included. A smaller model that got those wrong kept
    showing the board again for half an hour (MiniMax M3.1, 2026-11-18).
    Past ``_MAX_CARD_WRAPS`` a wrapper stays unopened, and ``problems`` says
    it was too deep (notifier 879)."""
    if depth > _MAX_CARD_WRAPS:
        if problems is not None and CARD_WRAPS_NOTE.format(depth=_MAX_CARD_WRAPS) not in problems:
            problems.append(CARD_WRAPS_NOTE.format(depth=_MAX_CARD_WRAPS))
        return given
    if _is_card_json(given):
        try:
            given = json.loads(given, strict=False)
        except json.JSONDecodeError as error:
            if problems is not None:
                problems.append(_not_json_note(given, error, where))
            return given
        except (ValueError, RecursionError):
            return given
    if isinstance(given, dict):
        if _is_cards_wrapper(given):
            return _cards_unwrapped(given["cards"], problems, depth + 1, where)
        return [given]
    if not isinstance(given, list):
        return given
    cards: list[Any] = []
    # Hermes sends a cards string it can't parse as [string]: that one item
    # is still "cards" to the model, not cards[0].
    alone = depth == 0 and len(given) == 1
    for index, item in enumerate(given):
        item_where = where if alone else f"{where}[{index}]"
        if isinstance(item, list) or _is_card_json(item) or (isinstance(item, dict) and _is_cards_wrapper(item)):
            if depth + 1 > _MAX_CARD_WRAPS:
                # Left as it is, never spliced in: what the note says was
                # left out isn't drawn.
                _cards_unwrapped(item, problems, depth + 1, item_where)
                cards.append(item)
                continue
            opened = _cards_unwrapped(item, problems, depth + 1, item_where)
            cards.extend(opened if isinstance(opened, list) else [opened])
        else:
            cards.append(item)
    return cards


def _is_card_json(value: Any) -> bool:
    """A string that may be cards sent as JSON: a list or an object."""
    return isinstance(value, str) and value.strip()[:1] in ("[", "{")


def _is_cards_wrapper(value: dict[str, Any]) -> bool:
    """A ``{"cards": ...}`` around cards, not a card of its own. Its value
    is a list of cards, a JSON string of them, or one card on its own."""
    return "type" not in value and isinstance(value.get("cards"), (list, str, dict))


def _filled_templates(given: Any, templates: card_templates.TemplateStore, problems: list[str]) -> Any:
    """The cards with each of type template filled into its composed card."""
    if not isinstance(given, list):
        return given
    cards = []
    for index, raw in enumerate(given):
        if isinstance(raw, dict) and isinstance(raw.get("type"), str) and \
                card_schema.clean_text(raw["type"]).lower() == "template":
            raw = templates.fill(raw, problems, f"cards[{index}]")
            if raw is None:
                continue
        cards.append(raw)
    return cards


def _local_media_roots() -> list[Path]:
    """Directories gateway-local card images may live under, matching
    Hermes' ``/api/media`` (``_media_serve_roots``): ``images``,
    ``screenshots`` and ``cache`` under the active Hermes home."""
    home = Path(get_hermes_home())
    roots: list[Path] = []
    for sub in ("images", "screenshots", "cache"):
        try:
            roots.append((home / sub).resolve())
        except (OSError, RuntimeError):
            continue
    return roots


_MEDIA_URL_MAX_LENGTH = card_schema.CARD_SCHEMA["properties"]["media"]["items"]["properties"]["url"]["maxLength"]
_COMPOSED_IMAGE_URL_MAX_LENGTH = (
    card_schema.CARD_SCHEMA["properties"]["sections"]["items"]["properties"]["items"]["items"]["properties"]["url"]["maxLength"]
)


def _validate_local_media_url(url: str, roots: list[Path], path: str,
                              problems: list[str],
                              max_length: int = _MEDIA_URL_MAX_LENGTH) -> tuple[str, int] | None:
    """Validate a gateway-local ``MEDIA:<path>`` image with the same rules as
    Hermes' ``/api/media`` (symlink-safe inside ``_media_serve_roots()``,
    allowed image extension, regular non-empty file <= ``LOCAL_MEDIA_MAX_BYTES``).
    Returns ``(resolved_url, mtime_ms)`` or None after recording a note."""
    raw_path = card_schema.local_media_path(url)
    try:
        target = Path(raw_path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        problems.append(f"{path}: invalid local image path, left out")
        return None
    if target.suffix.lower() not in card_schema.MEDIA_IMAGE_EXTENSIONS:
        problems.append(f"{path}: not an allowed image type, left out")
        return None
    if not any(target == root or root in target.parents for root in roots):
        problems.append(f"{path}: outside the gateway's media folders (images, screenshots, cache), left out")
        return None
    try:
        if not target.is_file():
            problems.append(f"{path}: image file not found, left out")
            return None
        stat = target.stat()
    except OSError:
        problems.append(f"{path}: image file can't be read, left out")
        return None
    if stat.st_size <= 0:
        problems.append(f"{path}: empty image file, left out")
        return None
    if stat.st_size > LOCAL_MEDIA_MAX_BYTES:
        problems.append(f"{path}: image file is over {LOCAL_MEDIA_MAX_BYTES // (1024 * 1024)} MB, left out")
        return None
    resolved_url = f"MEDIA:{target.as_posix()}"
    if len(resolved_url) > max_length or not card_schema.is_local_media(resolved_url):
        problems.append(f"{path}: resolved image path can't be used in a card, left out")
        return None
    return resolved_url, int(stat.st_mtime_ns // 1_000_000)


def _validate_local_media(cards: list[dict[str, Any]], problems: list[str],
                          card_indices: list[int] | None = None) -> list[dict[str, Any]]:
    """Validate gateway-local images on normalized cards against the host
    filesystem and stamp each surviving image's ``mtime`` (ms) for caching."""
    if not any(card_schema.has_local_media(card) for card in cards):
        return cards
    roots = _local_media_roots()
    kept_cards: list[dict[str, Any]] = []
    for pos, card in enumerate(cards):
        index = card_indices[pos] if card_indices is not None and pos < len(card_indices) else pos
        kind = card["type"]
        if kind == "media":
            items = []
            for item_index, item in enumerate(card["media"]):
                if not card_schema.is_local_media(item["url"]):
                    items.append(item)
                    continue
                checked = _validate_local_media_url(item["url"], roots,
                                                    f"cards[{index}].media[{item_index}]", problems)
                if checked is not None:
                    resolved_url, mtime = checked
                    items.append({**item, "url": resolved_url, "mtime": mtime})
            if not items:
                problems.append(f"cards[{index}]: dropped")
                continue
            kept_cards.append({**card, "media": items})
        elif kind == "composed":
            sections = []
            places = []
            for sec_index, section in enumerate(card["sections"]):
                elements = []
                for el_index, element in enumerate(section["items"]):
                    if element["kind"] != "image" or not card_schema.is_local_media(element["url"]):
                        elements.append(element)
                        continue
                    checked = _validate_local_media_url(
                        element["url"], roots, f"cards[{index}].sections[{sec_index}].items[{el_index}]", problems,
                        max_length=_COMPOSED_IMAGE_URL_MAX_LENGTH)
                    if checked is not None:
                        resolved_url, mtime = checked
                        elements.append({**element, "url": resolved_url, "mtime": mtime})
                # A section that loses its last image goes, and a tab or grid
                # whose children all went goes with them; one holding a
                # surviving child stays though its own items are none.
                sections.append({**section, "items": elements})
                places.append(f"cards[{index}].sections[{sec_index}]")
            sections = card_schema.pruned_sections(sections, places, problems)
            if not sections:
                problems.append(f"cards[{index}]: dropped")
                continue
            kept_cards.append({**card, "sections": sections})
        else:
            kept_cards.append(card)
    return kept_cards


_FRAMES_URL_MAX_LENGTH = (
    card_schema.CARD_SCHEMA["properties"]["frames"]["items"]["properties"]["url"]["maxLength"]
)


def _first_local_image(card: dict[str, Any]) -> tuple[str, int, str | None] | None:
    """First validated gateway-local image on a live media or composed card:
    ``(raw_path, mtime_ms, label)``."""
    kind = card.get("type")
    if kind == "media":
        for item in card.get("media", []):
            if item.get("kind") == "image" and card_schema.is_local_media(item.get("url", "")):
                return (
                    card_schema.local_media_path(item["url"]),
                    int(item.get("mtime", 0)),
                    item.get("caption") or item.get("title") or card.get("title"),
                )
    elif kind == "composed":
        for section in card.get("sections", []):
            for element in section.get("items", []):
                if element.get("kind") == "image" and card_schema.is_local_media(element.get("url", "")):
                    return (
                        card_schema.local_media_path(element["url"]),
                        int(element.get("mtime", 0)),
                        element.get("label") or card.get("title"),
                    )
    return None


def _attach_live_frames(cards: list[dict[str, Any]], session: str) -> list[dict[str, Any]]:
    """Record each live local-image card's current frame in the host ring and
    attach ``frames`` once at least two frames exist so Conduit can offer a
    frame-history scrubber."""
    if not session:
        return cards
    home = Path(get_hermes_home())
    updated: list[dict[str, Any]] = []
    for card in cards:
        live_name = card.get("live")
        if not live_name:
            updated.append(card)
            continue
        first = _first_local_image(card)
        if first is None:
            updated.append(card)
            continue
        raw_path, mtime_ms, label = first
        ring = live_frame_store.record_frame(
            hermes_home=home,
            session_id=session,
            live_name=live_name,
            source_path=Path(raw_path),
            mtime_ms=mtime_ms,
            max_bytes=LOCAL_MEDIA_MAX_BYTES,
            max_url_length=_FRAMES_URL_MAX_LENGTH,
            label=label,
        )
        ring = [frame for frame in ring if card_schema.is_local_media(frame["url"])]
        if len(ring) >= 2:
            updated.append({**card, "frames": ring})
        else:
            updated.append(card)
    return updated


def _handle_cards(args: dict[str, Any], session: str, cards: list[dict[str, Any]], problems: list[str],
                  is_room: Callable[[Any], bool], room_board: Callable[[Any, dict[str, Any]], bool],
                  desktop_board: Callable[[dict[str, Any]], str | None],
                  keep_diff: Callable[[dict[str, Any]], str | None],
                  line_board: Callable[[dict[str, Any]], str | None] = lambda _: None) -> dict[str, Any]:
    cards = _diffs_answered(cards, keep_diff, problems)
    layout = card_schema.normalize_layout(args.get("layout"), problems)
    follow_ups = card_schema.normalize_next(args.get("next"), problems)
    if not cards and session and is_room(session):
        # A room has no call screen: Markdown alone would wait for one.
        return {"ok": False, "error": "group_room", "note": ROOM_MARKDOWN_NOTE}
    if cards and session and is_room(session):
        # A room this host runs keeps the board for Conduit to draw under
        # the agent's message; elsewhere, or for an older Conduit, it goes in
        # the reply as text (Eric, 2026-11-03). Other people's agents may
        # read a room, so a contact's numbers and a text drafted for the user
        # stay out of it, and a tap there would speak for the user to the
        # whole room, so it has no follow-ups.
        if follow_ups:
            problems.insert(0, TEXT_NEXT_NOTE)
        if any(card["type"] == "contact" for card in cards):
            problems.insert(0, ROOM_CONTACTS_NOTE)
            cards = [card for card in cards if card["type"] != "contact"]
            if not cards:
                return _with_problems({"ok": False, "error": "group_room", "note": ROOM_NOTHING_NOTE}, problems)
        if any(card_schema.has_actions(card) for card in cards):
            # A tap or a message from a card in a room would speak for the
            # user to everyone in it, as a follow-up would.
            kept = [card_schema.without_actions(card, keep=("open", "copy")) for card in cards]
            if kept != cards:
                problems.insert(0, ROOM_ACTIONS_NOTE)
            cards = [card for card in kept if card is not None]
            if not cards:
                return _with_problems({"ok": False, "error": "group_room", "note": ROOM_NOTHING_NOTE}, problems)
        store = _store()
        if any(card["type"] in card_schema.DIFF_TYPES for card in cards) and \
                store.has_feature_everywhere(ROOM_BOARDS_FEATURE) and \
                not store.has_feature_everywhere(card_schema.DIFF_FEATURE):
            # A Conduit that draws a room's boards but not diffs would show
            # nothing for one; as text, its Markdown goes in the reply.
            problems.insert(0, LEFT_OUT_NOTE.format(kinds="diff"))
            cards = [card for card in cards if card["type"] not in card_schema.DIFF_TYPES]
            if not cards:
                return {"ok": False, "error": "unsupported_cards", "note": problems.pop(0), "problems": problems[:20]}
        if any(card["type"] in card_schema.COMPOSED_TYPES for card in cards) and \
                store.has_feature_everywhere(ROOM_BOARDS_FEATURE) and \
                not store.has_feature_everywhere(card_schema.COMPOSED_FEATURE):
            # The same for a Conduit that draws a room's boards but not cards built of blocks.
            problems.insert(0, LEFT_OUT_NOTE.format(kinds="composed"))
            cards = [card for card in cards if card["type"] not in card_schema.COMPOSED_TYPES]
            if not cards:
                return {"ok": False, "error": "unsupported_cards", "note": problems.pop(0), "problems": problems[:20]}
        if any(card_schema.has_code(card) for card in cards) and \
                store.has_feature_everywhere(ROOM_BOARDS_FEATURE) and \
                not store.has_feature_everywhere(card_schema.CARD_CODE_FEATURE):
            problems.insert(0, OLD_CODE_NOTE)
            cards = [kept for kept in (card_schema.without_code(card) for card in cards) if kept is not None]
            if not cards:
                return {"ok": False, "error": "unsupported_cards", "note": problems.pop(0), "problems": problems[:20]}
        if any(card_schema.has_charts(card) for card in cards) and \
                store.has_feature_everywhere(ROOM_BOARDS_FEATURE) and \
                not store.has_feature_everywhere(card_schema.CHARTS_FEATURE):
            problems.insert(0, OLD_CHARTS_NOTE)
            cards = [card_schema.without_charts(card) for card in cards]
        if any(card_schema.has_local_media(card) for card in cards) and \
                store.has_feature_everywhere(ROOM_BOARDS_FEATURE) and \
                not store.has_feature_everywhere(card_schema.LOCAL_MEDIA_FEATURE):
            problems.insert(0, NO_LOCAL_MEDIA_NOTE)
            cards = [kept for kept in (card_schema.without_local_media(card) for card in cards) if kept is not None]
            if not cards:
                return {"ok": False, "error": "unsupported_cards", "note": problems.pop(0), "problems": problems[:20]}
        board = {"cards": cards, "markdown": _fallback(cards)}
        if layout and len(cards) > 1:
            board["layout"] = layout
        if store.has_feature_everywhere(ROOM_BOARDS_FEATURE) and room_board(session, board):
            if layout and len(cards) < 2:
                problems.insert(0, "layout: it lays out two or more cards, and fewer were shown, left out")
            return _with_problems({"ok": True, **board, "note": ROOM_SHOWN_NOTE}, problems)
        if layout:
            problems.insert(0, TEXT_LAYOUT_NOTE)
        return _as_text("group_room", ROOM_NOTE, cards, problems)
    # The plugin's own work update was sent by no client: the Bot Chat is
    # Conduit's, and its chat draws the cards from this answer, whichever
    # client has it open (and never a Desktop board).
    woken = turn_surface.woken(session)
    source = _source_of(session) if cards and not woken else None
    if source == "desktop" and _desktop_app():
        # Hermes Desktop (not the web dashboard, which turn_source counts as
        # "desktop" too) draws a board through the plugin's Desktop half,
        # where the reply holds the board's line (Eric, 2026-11-04); without
        # the half the board goes in the reply as Markdown.
        # The Desktop half draws the first four chart kinds, on cards of their own.
        drawn = [card_schema.without_charts(card) for card in cards]
        board_id = desktop_board(_kept_board(drawn, layout, follow_ups))
        if board_id:
            line = f'::conduit-board{{id="{board_id}"}}'
            if drawn != cards:
                problems.insert(0, DESKTOP_CHARTS_NOTE)
            return _board({"ok": True, "directive": line, _FOR_DESKTOP: True}, drawn, layout, follow_ups, problems,
                          DESKTOP_SHOWN_NOTE.format(line=line))
    if cards and source not in (None, "conduit"):
        # Desktop without its half, a messaging app or the terminal draws no
        # cards; the board's Markdown reads well in all of them.
        if follow_ups:
            problems.insert(0, TEXT_NEXT_NOTE)
        if layout:
            problems.insert(0, TEXT_LAYOUT_NOTE)
        return _as_text("not_conduit", NOT_CONDUIT_NOTE, cards, problems)
    store = _store()
    old_board = not store.has_feature_everywhere(card_schema.BOARD_FEATURE)
    dropped_extras = [note for note, given in ((OLD_BOARD_LAYOUT_NOTE, layout), (OLD_BOARD_NEXT_NOTE, follow_ups))
                      if old_board and given]
    if old_board:
        layout, follow_ups = None, []
    markdown = args.get("markdown")
    given_markdown = isinstance(markdown, str) and bool(markdown.strip())
    left_out: list[str] = []
    hidden = {kind for feature, kinds in card_schema.FEATURE_TYPES.items()
              if any(card["type"] in kinds for card in cards) and not store.has_feature_everywhere(feature)
              for kind in kinds}
    if hidden:
        # An older Conduit would draw nothing for them, and the chat keeps
        # them for whichever of the user's Conduits opens it; Hermes hears
        # which ones so it can say what they held.
        left_out = list(dict.fromkeys(card["type"] for card in cards if card["type"] in hidden))
        cards = [card for card in cards if card["type"] not in hidden]
        if not cards and not given_markdown:
            return _with_problems({"ok": False, "error": "unsupported_cards", "note": UNSUPPORTED_CARDS_NOTE},
                                  problems)
    if any(card_schema.has_actions(card) for card in cards) and \
            not store.has_feature_everywhere(card_schema.COMPOSED_FEATURE):
        # An older Conduit would draw the card without its buttons, and
        # Hermes would wait for a tap that can't come.
        problems.insert(0, OLD_ACTIONS_NOTE)
        cards = [card_schema.without_actions(card) or card for card in cards]
    if any(card_schema.has_code(card) for card in cards) and \
            not store.has_feature_everywhere(card_schema.CARD_CODE_FEATURE):
        # An older Conduit would drop the nested sections and new inputs it
        # can't read; drawn plain, the card still shows its starting values.
        problems.insert(0, OLD_CODE_NOTE)
        cards = [kept for kept in (card_schema.without_code(card) for card in cards) if kept is not None]
        if not cards and not given_markdown:
            return {"ok": False, "error": "unsupported_cards", "note": problems.pop(0), "problems": problems[:20]}
    if any(card_schema.has_charts(card) for card in cards) and \
            not store.has_feature_everywhere(card_schema.CHARTS_FEATURE):
        problems.insert(0, OLD_CHARTS_NOTE)
        cards = [card_schema.without_charts(card) for card in cards]
    if any(card_schema.has_local_media(card) for card in cards) and \
            not store.has_feature_everywhere(card_schema.LOCAL_MEDIA_FEATURE):
        # An older Conduit only loads https URLs in cards and would drop local
        # MEDIA: images silently.
        problems.insert(0, NO_LOCAL_MEDIA_NOTE)
        cards = [kept for kept in (card_schema.without_local_media(card) for card in cards) if kept is not None]
        if not cards and not given_markdown:
            return {"ok": False, "error": "unsupported_cards", "note": problems.pop(0), "problems": problems[:20]}
    if session and cards and store.has_feature_everywhere(card_schema.LOCAL_MEDIA_FEATURE) and \
            store.has_feature_everywhere(card_schema.LIVE_FRAMES_FEATURE):
        cards = _attach_live_frames(cards, session)
    if old_board and len(cards) > card_schema.LEGACY_MAX_CARDS:
        # A Conduit from before boards keeps the first four it can draw;
        # Hermes hears to say the rest.
        # First, so the cap on problems never cuts what Hermes must say.
        problems.insert(0, OLD_BOARD_NOTE.format(count=card_schema.LEGACY_MAX_CARDS))
        cards = cards[:card_schema.LEGACY_MAX_CARDS]
    elif dropped_extras:
        problems[:0] = dropped_extras
    # What Hermes hears about a text left off the card, if one was.
    no_texts = ""
    if _has_messages(cards) and not store.has_feature_everywhere(TEXT_DRAFTS_FEATURE):
        no_texts = NO_TEXT_DRAFTS_NOTE
        # An older Conduit would show the person with no Send text, and
        # Hermes would think the message was waiting on the user's phone.
        cards = _without_messages(cards)
    elif _has_messages(cards, email_only=True) and not store.has_feature_everywhere(EMAIL_TEXTS_FEATURE):
        no_texts = NO_EMAIL_TEXTS_NOTE
        # An older Conduit keeps a text only with a phone, and would show the
        # person with no Send text while Hermes says it's ready.
        cards = _without_messages(cards, email_only=True)
    fallback = bool(cards) and not given_markdown
    if fallback:
        markdown = _fallback(cards)
    if woken or turn_surface.turn_entry(session) == "typed" or not calls.in_call():
        # A typed message's chat is open, not a call's screen: the card would
        # wait unclaimed for a screen that isn't there, and Hermes would tell
        # the user to look at it (hermes-conduit#1808). So with no call live,
        # whatever the turn: a message sent with an attachment, a Shortcut, a
        # call's job that ends after the hang-up (notifier#1002). The chat
        # draws the cards from this answer; Markdown goes in the reply.
        if cards and store.has_feature(CHAT_CARDS_FEATURE):
            return _in_chat(cards, layout, follow_ups, problems, _with_left_out(IN_CHAT_NOTE, left_out, no_texts),
                            store, line_board)
        if cards:
            return _as_text("typed_chat", CHAT_NO_CARDS_NOTE, cards, problems)
        return _with_problems({"ok": False, "error": "typed_chat",
                               "note": _with_left_out(TYPED_CHAT_NOTE, left_out, no_texts)}, problems)
    try:
        card = store.show(args.get("title"), markdown, session_id=session, cards=cards,
                          markdown_is_fallback=fallback, layout=layout)
    except PresentError as error:
        if error.code == "no_device" and cards and store.has_feature(CHAT_CARDS_FEATURE):
            # No call screen to put it on, but the chat draws it from this
            # answer.
            return _in_chat(cards, layout, follow_ups, problems, _with_left_out(IN_CHAT_NOTE, left_out, no_texts),
                            store, line_board)
        note = str(error)
        if error.code in ("no_device", "rate_limited"):
            note += " Tell the user the gist instead."
        return _with_problems({"ok": False, "error": error.code, "note": _with_left_out(note, left_out, no_texts)},
                              problems)
    return _board({"ok": True, "id": card["id"]}, cards, layout, follow_ups, problems,
                  _with_left_out(SHOWN_NOTE, left_out, no_texts))


# Marks conduit_show's answer for Hermes Desktop inside the plugin; taken
# off before the answer leaves (_handle).
_FOR_DESKTOP = "_for_desktop"


def _kept_board(cards: list[dict[str, Any]], layout: str | None, follow_ups: list[str]) -> dict[str, Any]:
    """A board as the host keeps it for a reply's line to name: its cards,
    each card's own Markdown and the whole board's, its layout and
    follow-ups."""
    board: dict[str, Any] = {"cards": cards, "card_markdown": [_fallback([card]) for card in cards],
                             "markdown": _fallback(cards)}
    if layout and len(cards) > 1:
        board["layout"] = layout
    if follow_ups:
        board["next"] = follow_ups
    return board


def _in_chat(cards: list[dict[str, Any]], layout: str | None, follow_ups: list[str], problems: list[str], note: str,
             store: Any, line_board: Callable[[dict[str, Any]], str | None]) -> dict[str, Any]:
    """The answer for cards the chat draws. Where every Conduit in use
    places a board by its line, the answer names that line, and the reply
    can put the board under the words it goes with; without the line in the
    reply the chat draws the board above it, as before (hermes-conduit issue
    3215). The board is kept on the host too, so Hermes Desktop's half and a
    chat that no longer holds the call's row can draw it by the line."""
    answer: dict[str, Any] = {"ok": True}
    if store.has_feature_everywhere(PLACED_BOARDS_FEATURE):
        board_id = line_board(_kept_board(cards, layout, follow_ups))
        if board_id:
            line = f'::conduit-board{{id="{board_id}"}}'
            answer["directive"] = line
            note = f"{note} {PLACED_NOTE.format(line=line)}"
    return _board(answer, cards, layout, follow_ups, problems, note)


def _board(answer: dict[str, Any], cards: list[dict[str, Any]], layout: str | None, follow_ups: list[str],
           problems: list[str], note: str) -> dict[str, Any]:
    """The answer the chat's history keeps: the cards, how they're laid out,
    the follow-ups, and the cards' Markdown, which Conduit shows in a card's
    place whenever it can't draw it."""
    if layout and len(cards) < 2:
        problems = ["layout: it lays out two or more cards, and fewer were shown, left out", *problems]
    if follow_ups and not cards:
        problems = ["next: follow-ups go under cards, and none were shown, left out", *problems]
    if cards:
        answer["cards"] = cards
        if layout and len(cards) > 1:
            answer["layout"] = layout
        if follow_ups:
            answer["next"] = follow_ups
        answer["markdown"] = _fallback(cards)
    if problems:
        answer["problems"] = problems[:20]
        note = f"{note} {PROBLEMS_NOTE}"
    answer["note"] = note
    return answer


def _diffs_answered(cards: list[dict[str, Any]], keep_diff: Callable[[dict[str, Any]], str | None],
                    problems: list[str]) -> list[dict[str, Any]]:
    """The cards as the answer carries them: a diff too long to carry whole
    is kept on the host, and its card lists the files and names the id
    Conduit reads the rest by, so the chat's history (and the model's
    context) never holds a long diff."""
    answered = []
    for card in cards:
        # One the host already keeps (a workstream's card shown again with
        # from_work) carries its id as it is: its hunks were left out.
        diff = card.get("diff") if isinstance(card, dict) and card.get("type") == "diff" else None
        files = diff.get("files") if isinstance(diff, dict) else None
        kept = isinstance(files, list) and isinstance(diff.get("id"), str) and diff["id"] \
            and not any(isinstance(file, dict) and file.get("hunks") for file in files)
        if isinstance(files, list) and not kept and not card_schema.carries_whole(diff):
            try:
                diff_id = keep_diff(card["diff"])
            except Exception:  # noqa: BLE001 — the card lists the files alone
                diff_id = None
            if not diff_id:
                problems.append(DIFF_NOT_KEPT_NOTE)
            card = {**card, "diff": card_schema.answer_diff(card["diff"], diff_id)}
        answered.append(card)
    return answered


def _with_left_out(note: str, left_out: list[str], no_texts: str = "") -> str:
    if left_out:
        note = f"{note} {LEFT_OUT_NOTE.format(kinds=', '.join(left_out))}"
    return f"{note} {no_texts}" if no_texts else note


def _has_messages(cards: list[dict[str, Any]], email_only: bool = False) -> bool:
    """Whether a contact card carries a text; with email_only, a text to
    someone with no phone."""
    return any("message" in person and not (email_only and "phone" in person)
               for card in cards if card["type"] == "contact" for person in card["people"])


def _without_messages(cards: list[dict[str, Any]], email_only: bool = False) -> list[dict[str, Any]]:
    """The cards without their texts; with email_only, only the texts to
    someone with no phone."""
    return [{**card, "people": [person if email_only and "phone" in person
                                else {key: value for key, value in person.items() if key != "message"}
                                for person in card["people"]]} if card["type"] == "contact" else card
            for card in cards]


def _fallback(cards: list[dict[str, Any]]) -> str:
    """The cards' Markdown, cut at a line to fit a card."""
    return clip_markdown(card_schema.fallback_markdown(cards))


def _desktop_app() -> bool:
    """Whether this turn came from Hermes Desktop itself, where the half draws."""
    try:
        return reply_sources.is_desktop_app(reply_sources.current_transport())
    except Exception:  # noqa: BLE001 — unknown: the board goes as Markdown
        return False


def _source_of(session: str) -> str | None:
    """Where the turn came from. Conduit's own report outranks the platform
    on the gateway's authority, which can label its chat cli, and any other
    client there says which it is when it connects (the same answers
    __init__._turn_source gives the board rule)."""
    source = _turn_source()
    try:
        if reply_sources.current_transport() is None:
            if turn_surface.sent_from_conduit_on_authority(session):
                return "conduit"
            if source is None:
                return reply_sources.turn_client_source()
    except Exception:  # noqa: BLE001 — _turn_source answers a failed lookup
        logger.debug("conduit_push: the turn's connection is unreadable", exc_info=True)
    return source


def _turn_source() -> str | None:
    try:
        return reply_sources.turn_source(reply_sources.current_platform(), reply_sources.current_transport())
    except Exception:  # noqa: BLE001 — a lookup that failed draws no cards
        return "unknown"
