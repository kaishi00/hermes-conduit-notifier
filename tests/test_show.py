import os
import importlib.util
import json
import pathlib
import sys
import time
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

PresentStore = store_module.PresentStore
PresentError = store_module.PresentError

PHONE = "phone-installation-1"
TABLE = "| Day | High |\n|---|---|\n| Mon | 20 |"


def _exchange(store, features=("show-cards",)):
    return store.exchange({"installation_id": PHONE, "device": "iPhone", "app_version": "2.0", "results": [],
                           "features": list(features)})


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def store(tmp_path, clock):
    return PresentStore(tmp_path, clock=clock)


def test_a_card_reaches_the_phone_until_it_expires(store, clock):
    _exchange(store)
    card = store.show("  Forecast ", f"\n{TABLE}\n\n", session_id="s1")
    [shown] = _exchange(store)["cards"]
    assert shown == card
    assert shown["title"] == "Forecast" and shown["markdown"] == TABLE and shown["session_id"] == "s1"
    assert _exchange(store)["cards"] == [shown], "every exchange lists it; the phone shows each card once"
    clock.now += store_module.CARD_TTL_S
    assert "cards" not in _exchange(store)
    assert json.loads(store.path.read_text())["cards"] == [], "an expired card isn't kept"


def test_a_card_reaches_only_a_phone_that_shows_cards(store):
    _exchange(store)
    store.show("Forecast", TABLE)
    other = store.exchange({"installation_id": "ipad-installation-2", "results": [], "features": ["maps-navigate"]})
    assert "cards" not in other
    assert len(_exchange(store)["cards"]) == 1


def test_a_phone_not_seen_for_hours_doesnt_count(store, clock):
    _exchange(store)
    clock.now += store_module.SHOW_DEVICE_RECENT_S
    assert store.can_show() is False
    with pytest.raises(PresentError) as error:
        store.show("Forecast", TABLE)
    assert error.value.code == "no_device"
    _exchange(store)
    assert store.can_show() is True


def test_only_a_phone_that_shows_cards_gets_them(store):
    with pytest.raises(PresentError) as error:
        store.show("Forecast", TABLE)
    assert error.value.code == "no_device"
    _exchange(store, features=("maps-navigate",))
    with pytest.raises(PresentError):
        store.show("Forecast", TABLE)
    _exchange(store)
    assert store.show("Forecast", TABLE)["id"]


def test_cards_are_checked_capped_and_rate_limited(store, clock):
    _exchange(store)
    for title, markdown, code in (("", TABLE, "no_title"), ("x" * 81, TABLE, "too_long"),
                                  ("Forecast", "  \n ", "no_markdown"), ("Forecast", "x" * 8001, "too_long"),
                                  (None, TABLE, "no_title"), ("Forecast", 5, "no_markdown")):
        with pytest.raises(PresentError) as error:
            store.show(title, markdown)
        assert error.value.code == code
    for index in range(store_module.CARDS_PER_HOUR):
        store.show(f"Card {index}", TABLE)
    with pytest.raises(PresentError) as error:
        store.show("One more", TABLE)
    assert error.value.code == "rate_limited"
    cards = _exchange(store)["cards"]
    assert len(cards) == store_module.MAX_CARDS and cards[-1]["title"] == f"Card {store_module.CARDS_PER_HOUR - 1}"
    clock.now += 3600
    assert store.show("Next hour", TABLE)


def test_a_hand_edited_card_is_cleaned_or_dropped(store, clock):
    _exchange(store)
    state = json.loads(store.path.read_text())
    state["cards"] = [
        {"id": "good-card-1", "title": "Ok\u0007", "markdown": "a\u0000b", "created_at": 1_000_000,
         "expires_at": 1_000_600},
        {"id": "x", "title": "Bad id", "markdown": "m", "created_at": 1, "expires_at": 1_000_600},
        {"id": "no-text-01", "title": "", "markdown": "m", "created_at": 1, "expires_at": 1_000_600},
        {"id": "year-long-1", "title": "Long", "markdown": "m", "created_at": 1_000_000, "expires_at": 40_000_000},
        "not a card",
    ]
    store.path.write_text(json.dumps(state))
    [card] = _exchange(store)["cards"]
    assert card["id"] == "good-card-1" and card["title"] == "Ok" and card["markdown"] == "a b"


@pytest.fixture()
def tool_home(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "get_hermes_home", lambda: tmp_path)
    # A call is live unless a test says otherwise: only a call's screen
    # claims a card kept for it (notifier#1002).
    monkeypatch.setattr(tool.calls, "in_call", lambda: True)
    return tmp_path


def _call(args, session_id="s1", **kwargs):
    return json.loads(tool.handle(args, session_id=session_id, **kwargs))


def test_the_tool_is_offered_once_a_phone_that_shows_cards_exchanged(tool_home, monkeypatch):
    assert tool.available() is False
    _exchange(PresentStore(tool_home), features=("maps-navigate",))
    assert tool.available() is False
    _exchange(PresentStore(tool_home))
    assert tool.available() is True, "nothing here is paired with the relay: cards go through the dashboard"
    assert tool.call_screen() is True


def test_a_desktop_without_a_pairing_gets_the_cards_in_the_chat(tool_home, monkeypatch):
    # Conduit for desktop can't pair with the relay; it signs in to the
    # dashboard and says which cards it draws in its exchange (notifier#1352).
    monkeypatch.setattr(tool.calls, "in_call", lambda: False)
    assert tool.available() is False, "a desktop that draws no cards doesn't get the tool"
    assert tool.call_screen() is False
    PresentStore(tool_home).exchange({"installation_id": "desktop-install-1", "device": "Conduit for desktop",
                                       "app_version": "0.1.0", "results": [],
                                       "features": ["room-asks", "link-asks", "chat-cards", "board-cards"]})
    assert tool.available() is True
    assert tool.call_screen() is False, "no call screen: a call's turn isn't told of one"
    assert tool.board_rule("conduit") == tool.BOARD_RULE
    answer = _call({"title": "Caps", "cards": [TABLE_CARD]})
    assert answer["ok"] is True and answer["cards"][0]["type"] == "table"
    assert answer["note"] == tool.IN_CHAT_NOTE, "the desktop draws them from the tool's row"
    left = _call({"title": "Call", "cards": [{"type": "contact", "people": [{"name": "Dr Lee", "phone": "+1 415 555 0100"}]}]})
    assert left["error"] == "unsupported_cards", "a contact is left out: this Conduit draws no contacts"


def test_show_keeps_the_card_for_the_phone(tool_home):
    _exchange(PresentStore(tool_home))
    answer = _call({"title": "Forecast", "markdown": TABLE})
    assert answer["ok"] is True and "on the user's screen" in answer["note"].lower()
    [card] = _exchange(PresentStore(tool_home))["cards"]
    assert card["id"] == answer["id"] and card["session_id"] == "s1"


def test_show_says_when_it_cant(tool_home):
    assert _call({"title": "Forecast", "markdown": TABLE})["error"] == "no_device"
    _exchange(PresentStore(tool_home))
    refused = _call({"title": "Forecast"})
    assert refused["ok"] is False and refused["error"] == "no_markdown"
    assert _call("not an object")["ok"] is False


def test_a_subagent_cannot_show(tool_home):
    _exchange(PresentStore(tool_home))
    answer = _call({"title": "Forecast", "markdown": TABLE}, session_id="child", is_child=lambda s: s == "child")
    assert answer["error"] == "subagent"
    assert "cards" not in _exchange(PresentStore(tool_home))


def test_a_broken_store_never_raises(tool_home, monkeypatch):
    def broken():
        raise OSError("disk")
    monkeypatch.setattr(tool, "_store", broken)
    assert _call({"title": "Forecast", "markdown": TABLE})["error"] == "unavailable"


def test_the_schema_matches_the_store():
    properties = tool.SCHEMA["parameters"]["properties"]
    assert properties["title"]["maxLength"] == store_module.MAX_CARD_TITLE_CHARS
    assert properties["markdown"]["maxLength"] == store_module.MAX_CARD_MARKDOWN_CHARS
    assert tool.SCHEMA["parameters"]["required"] == ["title"]
    assert "voice call" in tool.SCHEMA["description"]
    assert properties["cards"] == tool.card_schema.tool_parameter(
        properties["cards"]["description"], {"template": tool.card_templates.TEMPLATE_INPUT},
        fields_on_request=True), "the card schema comes from the one file"


def test_the_schema_outlines_card_fields_and_answers_their_shape_on_request(tool_home):
    # notifier#1476: the whole card schema rode every request (~35 KB); the fields' insides are asked for.
    size = len(json.dumps(tool.SCHEMA, ensure_ascii=False, separators=(",", ":")))
    print("conduit_show schema:", size)
    assert size < 16000
    cards = tool.SCHEMA["parameters"]["properties"]["cards"]["items"]["properties"]
    whole = tool.card_schema._card_properties({"template": tool.card_templates.TEMPLATE_INPUT})
    assert cards["type"] == whole["type"] and cards["title"] == whole["title"]
    assert "properties" not in json.dumps(cards["places"]) and cards["places"]["items"] == {"type": "object"}
    for name, spec in cards.items():
        if spec.get("type") == "array":
            assert spec.get("items"), name  # providers refuse an array without items
    asked = tool.SCHEMA["parameters"]["properties"]["card_fields"]["items"]["enum"]
    assert "places" in asked and "sections" in asked and "type" not in asked
    answer = json.loads(tool.handle({"title": "x", "card_fields": ["places", "weather", "nope"]}))
    assert answer["ok"] is True and answer["card_fields"]["places"] == whole["places"]
    assert set(answer["card_fields"]) == {"places", "weather"}
    assert "isn't a card field" in answer["problems"][0] and "Nothing was shown" in answer["note"]
    assert json.loads(tool.handle({"title": "x", "card_fields": ["nope"]}))["ok"] is False


MAP = {"type": "map", "places": [{"name": "Kin Khao", "lat": 37.7853, "lon": -122.4089,
                                  "rating": {"value": 4.4}}], "theme": "dark"}
CLEAN_MAP = {"type": "map", "places": [{"name": "Kin Khao", "lat": 37.7853, "lon": -122.4089}]}


def test_card_fields_beside_a_board_answer_the_shapes_and_name_what_was_left_out(tool_home):
    _exchange(PresentStore(tool_home))
    answer = _call({"title": "Dinner", "cards": [MAP], "card_fields": ["places", "wether"]})
    assert answer["ok"] is True and answer["cards"] == [CLEAN_MAP]
    assert set(answer["card_fields"]) == {"places"}
    assert any("'wether' isn't a card field" in problem for problem in answer["problems"])
    shapes_only = json.loads(tool.handle({"title": "x", "card_fields": ["places"],
                                          "save_templates": [{"name": "t", "card": CLEAN_MAP}]}))
    assert "nothing saved" in shapes_only["problems"][0] and "saved" not in shapes_only
    many = json.loads(tool.handle({"title": "x", "card_fields": [f"no{n}" for n in range(30)],
                                   "save_templates": [{"name": "t", "card": CLEAN_MAP}]}))
    assert len(many["problems"]) == 20 and "nothing saved" in many["problems"][0], "the cap never drops it"


def test_cards_go_to_the_call_screen_and_come_back_normalized(tool_home):
    _exchange(PresentStore(tool_home))
    answer = _call({"title": "Dinner", "cards": [MAP]})
    assert answer["ok"] is True and answer["cards"] == [CLEAN_MAP], "the answer keeps them in the chat's history"
    [card] = _exchange(PresentStore(tool_home))["cards"]
    assert card["cards"] == [CLEAN_MAP]
    assert "**Kin Khao**" in card["markdown"] and "maps.apple.com" in card["markdown"], \
        "a screen that doesn't draw cards shows their Markdown"
    assert "4.4" not in card["markdown"], "an unsourced rating is shown nowhere"
    assert card["fallback"] is True, "a phone that draws the cards leaves their Markdown out"


def test_given_markdown_is_kept_beside_cards(tool_home):
    _exchange(PresentStore(tool_home))
    _call({"title": "Dinner", "markdown": TABLE, "cards": [MAP]})
    [card] = _exchange(PresentStore(tool_home))["cards"]
    assert card["markdown"] == TABLE and card["cards"] == [CLEAN_MAP]
    assert "fallback" not in card, "Markdown Hermes wrote shows beside the cards"


def test_cards_show_in_a_chat_without_a_call_screen(tool_home):
    assert tool.available() is False
    _exchange(PresentStore(tool_home), features=("maps-navigate", "chat-cards"))
    assert tool.available() is True, "a Conduit that draws chat cards gets the tool"
    answer = _call({"title": "Dinner", "cards": [MAP]})
    assert answer["ok"] is True and answer["cards"] == [CLEAN_MAP]
    assert answer["note"] == f"{tool.IN_CHAT_NOTE} {tool.PROBLEMS_NOTE}"
    assert "cards[0].places[0].rating.source: missing" in answer["problems"], "Hermes hears what was dropped"
    assert answer["markdown"].startswith("**Kin Khao**"), "Conduit shows it wherever a card can't be drawn"
    assert _call({"title": "Forecast", "markdown": TABLE})["error"] == "no_device", \
        "Markdown alone still needs a call screen"


@pytest.fixture()
def typed_turn():
    """A turn whose message Conduit reported as typed (hermes-conduit#1808)."""
    turn_surface = tool.turn_surface
    turn_surface._keep_entry("s1", "typed")
    yield
    turn_surface.start_turn("s1")


def test_markdown_alone_in_a_typed_chat_is_refused_and_kept_off_the_call_screen(tool_home, typed_turn):
    # A phone that polled in the last hours counts as a call screen; the
    # typed message says no call screen is open (hermes-conduit#1808).
    _exchange(PresentStore(tool_home), features=("show-cards", "chat-cards"))
    answer = _call({"title": "Forecast", "markdown": TABLE})
    assert answer == {"ok": False, "error": "typed_chat", "note": tool.TYPED_CHAT_NOTE}
    assert "cards" not in _exchange(PresentStore(tool_home), features=("show-cards", "chat-cards")), \
        "nothing waits for a call screen that isn't open"


def test_cards_in_a_typed_chat_are_drawn_there_and_not_kept_for_a_call(tool_home, typed_turn):
    _exchange(PresentStore(tool_home), features=("show-cards", "chat-cards"))
    answer = _call({"title": "Dinner", "markdown": TABLE, "cards": [MAP]})
    assert answer["ok"] is True and answer["cards"] == [CLEAN_MAP] and "id" not in answer
    assert answer["note"].startswith(tool.IN_CHAT_NOTE), "Hermes hears its Markdown wasn't shown"
    assert "cards" not in _exchange(PresentStore(tool_home), features=("show-cards", "chat-cards"))


def test_a_spoken_or_unreported_turn_still_reaches_the_call_screen(tool_home):
    _exchange(PresentStore(tool_home))
    turn_surface = tool.turn_surface
    for entry in ("spoken", None):
        turn_surface._keep_entry("s1", entry)
        answer = _call({"title": "Forecast", "markdown": TABLE})
        assert answer["ok"] is True and answer["note"] == tool.SHOWN_NOTE, entry
    turn_surface.start_turn("s1")


def test_a_turn_with_no_call_live_is_drawn_in_the_chat_not_kept_for_a_screen(tool_home, monkeypatch):
    # A message sent with an attachment reports no entry; with no call live
    # nothing would claim the card, and Hermes said it was on the user's
    # screen (notifier#1002).
    monkeypatch.setattr(tool.calls, "in_call", lambda: False)
    _exchange(PresentStore(tool_home), features=("show-cards", "chat-cards"))
    for entry in ("spoken", None):
        tool.turn_surface._keep_entry("s1", entry)
        answer = _call({"title": "Dinner", "markdown": TABLE, "cards": [MAP]})
        assert answer["ok"] is True and answer["cards"] == [CLEAN_MAP] and "id" not in answer, entry
        assert answer["note"].startswith(tool.IN_CHAT_NOTE), entry
        assert _call({"title": "Forecast", "markdown": TABLE}) == \
            {"ok": False, "error": "typed_chat", "note": tool.TYPED_CHAT_NOTE}, entry
    tool.turn_surface.start_turn("s1")
    assert "cards" not in _exchange(PresentStore(tool_home), features=("show-cards", "chat-cards")), \
        "nothing waits for a screen that isn't open"
    _exchange(PresentStore(tool_home))
    answer = _call({"title": "Forecast", "markdown": TABLE, "cards": [MAP]}, session_id="s2")
    assert answer["error"] == "typed_chat" and answer["markdown"].startswith("**Kin Khao**"), \
        "a Conduit that draws no chat cards gets the Markdown for the reply"


def test_a_typed_turn_counts_only_for_its_own_chat_until_the_next_turn(tool_home):
    _exchange(PresentStore(tool_home))
    turn_surface = tool.turn_surface
    turn_surface._keep_entry("s1", "typed")
    assert _call({"title": "Forecast", "markdown": TABLE}, session_id="s2")["ok"] is True, "another chat's turn"
    turn_surface.start_turn("s1")
    assert _call({"title": "Forecast", "markdown": TABLE})["ok"] is True, "the next turn starts unknown"


def test_cards_that_are_all_invalid_are_refused(tool_home):
    _exchange(PresentStore(tool_home))
    answer = _call({"title": "Dinner", "cards": [{"type": "weather", "places": [{"name": "x"}]}]})
    assert answer["ok"] is False and answer["error"] == "invalid_cards"
    assert "cards" not in _exchange(PresentStore(tool_home))


STATS = {"type": "stats", "stats": [{"label": "Steps", "value": "8,412"}], "source": {"name": "Health"}}


def test_cards_wrapped_another_way_are_still_drawn(tool_home):
    # MiniMax M3.1 sent [[{...}]] and kept showing the board again (2026-11-18).
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"))
    for given in ([[STATS]], [[[STATS]]], STATS, {"cards": [STATS]}, json.dumps([STATS]), json.dumps([[STATS]]),
                  {"cards": [[STATS]]}, json.dumps({"cards": [[STATS]]}), {"cards": json.dumps([STATS])},
                  [{"cards": [STATS]}], [[{"cards": [STATS]}]], {"cards": {"cards": [STATS]}},
                  [json.dumps([STATS])], [json.dumps(STATS)], {"cards": [json.dumps([STATS])]}):
        answer = _call({"title": "Today", "cards": given})
        assert answer["ok"] is True and answer["cards"] == [STATS], given
    assert _call({"title": "Today", "cards": "[not json"})["error"] == "cards_not_json", "says the JSON is broken"
    assert _call({"title": "Today", "cards": "[" * 100_000})["error"] == "invalid_cards", "too deep to parse"
    deep = _call({"title": "Today", "cards": [[[[[[[[[[[STATS]]]]]]]]]]]})
    assert deep["error"] == "invalid_cards", "too deep to open"
    assert any("wrapped more than 8 deep" in problem for problem in deep["problems"]), "and Hermes hears why (879)"
    def lists(count):
        given = [STATS]
        for _ in range(count - 1):
            given = [given]
        return _call({"title": "Today", "cards": given})
    nine = lists(9)
    assert nine["cards"] == [STATS] and not any("deep" in problem for problem in nine.get("problems", [])), nine
    ten = lists(10)
    assert ten.get("error") == "invalid_cards", "a card the note leaves out isn't drawn"
    assert any("wrapped more than 8 deep" in problem for problem in ten["problems"]), ten
    answer = _call({"title": "Today", "cards": [[[[[[[[[{"cards": [STATS]}, MAP]]]]]]]]]})
    assert any("wrapped more than 8 deep" in problem for problem in answer["problems"]), answer
    answer = _call({"title": "Today", "cards": [[STATS], "x"]})
    assert answer["cards"] == [STATS] and "cards[1]: dropped" in answer["problems"], "a list among cards opens"


def test_information_cards_go_only_to_a_conduit_that_draws_them(tool_home):
    _exchange(PresentStore(tool_home), features=("chat-cards",))
    answer = _call({"title": "Today", "cards": [STATS]})
    assert answer["ok"] is False and answer["error"] == "unsupported_cards", "an older Conduit would draw nothing"
    answer = _call({"title": "Today", "cards": [STATS, MAP]})
    assert answer["ok"] is True and answer["cards"] == [CLEAN_MAP], "the cards it can draw still go"
    assert "can't draw stats cards" in answer["note"], "Hermes hears what was left out"
    answer = _call({"title": "Today", "markdown": "**Steps** 8,000", "cards": [STATS]})
    assert answer["error"] == "no_device", "Markdown Hermes wrote still goes to a call screen, without the cards"
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"))
    answer = _call({"title": "Today", "cards": [STATS]})
    assert answer == {"ok": True, "cards": [STATS], "markdown": "- **Steps:** 8,412\n\n_From Health_",
                      "note": tool.IN_CHAT_NOTE}


def test_a_phone_without_information_cards_gets_only_what_it_draws(store):
    _exchange(store, features=("show-cards", "info-cards"))
    store.show("Today", TABLE, cards=[STATS, CLEAN_MAP], markdown_is_fallback=True)
    store.show("Steps", TABLE, cards=[STATS], markdown_is_fallback=True)
    old = {"installation_id": "older-phone", "device": "iPhone", "app_version": "1.9", "results": [],
           "features": ["show-cards"]}
    mixed, info_only = store.exchange(old)["cards"]
    assert mixed["cards"] == [CLEAN_MAP], "an older build gets the cards it draws"
    assert "fallback" not in mixed, "and the Markdown, which covers what was left out"
    assert "cards" not in info_only and "fallback" not in info_only, "and the Markdown when nothing else is left"
    assert [card["cards"] for card in _exchange(store, features=("show-cards", "info-cards"))["cards"]] == \
        [[STATS, CLEAN_MAP], [STATS]]


def test_each_group_of_cards_needs_its_own_feature(store):
    contact = {"type": "contact", "people": [{"name": "Dr Lee", "phone": "+1 415 555 0100"}]}
    status = {"type": "status", "live": "order", "status": {"state": "Shipped"}}
    _exchange(store, features=("show-cards", "info-cards", "media-cards", "live-cards"))
    store.show("Today", TABLE, cards=[STATS, contact, status], markdown_is_fallback=True)
    older = {"installation_id": "older-phone", "device": "iPhone", "app_version": "1.9", "results": [],
             "features": ["show-cards", "info-cards"]}
    [card] = store.exchange(older)["cards"]
    assert card["cards"] == [STATS], "media and live cards wait for a Conduit that draws them"


def test_a_live_card_replaces_the_conversations_earlier_one(store):
    _exchange(store, features=("show-cards", "live-cards"))
    status = {"type": "status", "live": "order", "status": {"state": "Shipped"}}
    store.show("Order", TABLE, session_id="s1", cards=[status])
    store.show("Order", TABLE, session_id="s2", cards=[status])
    store.show("Map", TABLE, session_id="s1", cards=[CLEAN_MAP])
    later = {**status, "status": {"state": "Delivered", "phase": "done"}}
    store.show("Order", TABLE, session_id="s1", cards=[later])
    shown = _exchange(store, features=("show-cards", "live-cards"))["cards"]
    assert [(card["session_id"], card["cards"][0].get("status", {}).get("state")) for card in shown] == \
        [("s2", "Shipped"), ("s1", None), ("s1", "Delivered")]


def test_a_live_card_leaves_the_earlier_cards_beside_it(store):
    _exchange(store, features=("show-cards", "info-cards", "live-cards"))
    packed = {"type": "status", "live": "order", "status": {"state": "Packed"}}
    steps = {"type": "steps", "steps": [{"text": "Unbox it"}]}
    store.show("Order", "x", session_id="s1", cards=[packed, steps], markdown_is_fallback=True)
    store.show("Order", "Your order, as told", session_id="s1", cards=[packed, steps])
    shipped = {**packed, "status": {"state": "Shipped"}}
    store.show("Order", "x", session_id="s1", cards=[shipped], markdown_is_fallback=True)
    shown = _exchange(store, features=("show-cards", "info-cards", "live-cards"))["cards"]
    assert [card["cards"] for card in shown] == [[steps], [steps], [shipped]], "only the live card is replaced"
    assert shown[0]["markdown"] == tool.card_schema.fallback_markdown([steps]), "its own Markdown is redone"
    assert shown[1]["markdown"] == "Your order, as told", "Markdown that was given stays"


def test_cards_are_refused_where_conduit_isnt_drawing_them(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=("chat-cards",))
    monkeypatch.setattr(tool, "_turn_source", lambda: "messaging")
    answer = _call({"title": "Dinner", "cards": [MAP]})
    assert answer["ok"] is False and answer["error"] == "not_conduit"
    assert answer["markdown"].startswith("**Kin Khao**") and "markdown below" in answer["note"], \
        "Hermes gets the board as Markdown to put in its reply"
    monkeypatch.setattr(tool, "_turn_source", lambda: "conduit")
    assert _call({"title": "Dinner", "cards": [MAP]})["ok"] is True


def test_a_group_room_gets_its_board_as_markdown(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=("chat-cards",))
    monkeypatch.setattr(tool, "_turn_source", lambda: "conduit")
    answer = _call({"title": "Dinner", "cards": [MAP]}, session_id="room-1", is_room=lambda s: s == "room-1")
    assert answer["ok"] is False and answer["error"] == "group_room"
    assert answer["markdown"].startswith("**Kin Khao**") and "markdown below" in answer["note"]
    assert _call({"title": "Dinner", "cards": [MAP]}, is_room=lambda s: s == "room-1")["ok"] is True, "a chat draws it"


def test_markdown_alone_in_a_group_room_is_refused_and_kept_off_the_call_screen(tool_home):
    _exchange(PresentStore(tool_home))
    answer = _call({"title": "Forecast", "markdown": TABLE}, is_room=lambda s: s == "s1")
    assert answer == {"ok": False, "error": "group_room", "note": tool.ROOM_MARKDOWN_NOTE}
    assert "cards" not in _exchange(PresentStore(tool_home))


def test_a_room_this_host_runs_keeps_its_board_for_conduit(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=(*BOARD_FEATURES, tool.ROOM_BOARDS_FEATURE))
    monkeypatch.setattr(tool, "_turn_source", lambda: "conduit")
    kept = []
    answer = _call({"title": "Caps", "cards": [TABLE_CARD, CALLOUT, TEXT], "layout": "tabs", "next": ["More"]},
                   session_id="room-1", is_room=lambda s: s == "room-1",
                   room_board=lambda session, board: kept.append((session, board)) or True)
    assert answer["ok"] is True and answer["note"].startswith(tool.ROOM_SHOWN_NOTE)
    assert [card["type"] for card in answer["cards"]] == ["table", "callout"], "no contact in a room"
    assert answer["layout"] == "tabs" and "next" not in answer, "no follow-ups in a room"
    assert kept == [("room-1", {"cards": answer["cards"], "markdown": answer["markdown"], "layout": "tabs"})]
    assert tool.TEXT_NEXT_NOTE in answer["problems"] and tool.ROOM_CONTACTS_NOTE in answer["problems"]
    elsewhere = _call({"title": "Caps", "cards": [TABLE_CARD]}, session_id="room-1",
                      is_room=lambda s: s == "room-1", room_board=lambda *_: False)
    assert elsewhere["error"] == "group_room" and elsewhere["markdown"], "a room run elsewhere gets text"


def test_an_older_conduit_gets_a_rooms_board_as_text(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    monkeypatch.setattr(tool, "_turn_source", lambda: "conduit")
    kept = []
    answer = _call({"title": "Caps", "cards": [TABLE_CARD]}, session_id="room-1", is_room=lambda s: s == "room-1",
                   room_board=lambda session, board: kept.append(board) or True)
    assert answer["error"] == "group_room" and not kept


def test_a_group_room_never_gets_a_contact_or_a_drafted_text(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=("chat-cards",))
    for source in ("conduit", "messaging"):
        monkeypatch.setattr(tool, "_turn_source", lambda: source)
        answer = _call({"title": "Mei", "cards": [MAP, TEXT]}, session_id="room-1", is_room=lambda s: s == "room-1")
        assert answer["error"] == "group_room", source
        assert "Landed safe" not in answer["markdown"] and "139" not in answer["markdown"], source
        assert answer["markdown"].startswith("**Kin Khao**")
        assert answer["problems"][0] == tool.ROOM_CONTACTS_NOTE, "first, so the cap never cuts it"
        assert "leave it out of your reply" in answer["problems"][0]
        assert "give them in your reply" not in answer["note"] and "never the contact" in answer["note"]
    with_next = _call({"title": "Dinner", "cards": [MAP], "next": ["More"]}, session_id="room-1",
                      is_room=lambda s: s == "room-1")
    assert with_next["problems"][0] == tool.TEXT_NEXT_NOTE
    only = _call({"title": "Mei", "cards": [TEXT]}, session_id="room-1", is_room=lambda s: s == "room-1")
    assert "markdown" not in only and only["note"].startswith(tool.ROOM_NOTHING_NOTE)
    tabs = _call({"title": "Dinner", "cards": [MAP, MAP], "layout": "tabs"}, session_id="room-1",
                 is_room=lambda s: s == "room-1")
    assert tabs["problems"][0] == tool.TEXT_LAYOUT_NOTE


def test_long_fallback_markdown_is_cut_at_a_line(tool_home, monkeypatch):
    monkeypatch.setattr(tool.card_schema, "fallback_markdown", lambda cards: ("line\n" * 3000))
    text = tool._fallback([CLEAN_MAP])
    assert len(text) <= store_module.MAX_CARD_MARKDOWN_CHARS and text.endswith("line")


def test_a_card_on_disk_keeps_only_valid_rich_cards(store):
    _exchange(store)
    store.show("Dinner", TABLE, cards=[CLEAN_MAP])
    state = json.loads(store.path.read_text())
    state["cards"][0]["cards"].append({"type": "weather"})
    state["cards"][0]["fallback"] = "yes"
    store.path.write_text(json.dumps(state))
    [card] = _exchange(store)["cards"]
    assert card["cards"] == [CLEAN_MAP]
    assert "fallback" not in card, "only a true flag is kept"


def test_the_plugins_own_work_update_draws_cards_whichever_client_has_the_chat_open(tool_home, monkeypatch):
    # .52, 2026-11-09: Desktop alone had Furina's Bot Chat open when W18's
    # update came, and the review card was refused as not_conduit.
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"))
    monkeypatch.setattr(tool, "_turn_source", lambda: "desktop")
    tool.turn_surface.expect_wake("Work update from your workstreams. ...")
    tool.turn_surface.start_turn("s1", "Work update from your workstreams. ...")
    try:
        answer = _call({"title": "Dinner", "cards": [MAP]})
        assert answer["ok"] is True and answer["cards"] and answer["note"].startswith(tool.IN_CHAT_NOTE), answer
        tool.turn_surface.start_turn("s1", "Show me dinner")
        assert _call({"title": "Dinner", "cards": [MAP]})["error"] == "not_conduit", "the user's own turn as before"
        # The same text sent twice (one question to two bots) counts for two turns.
        tool.turn_surface.expect_wake("Work update from your workstreams. ...")
        tool.turn_surface.expect_wake("Work update from your workstreams. ...")
        tool.turn_surface.start_turn("s2", "Work update from your workstreams. ...")
        tool.turn_surface.start_turn("s1", "Work update from your workstreams. ...")
        assert tool.turn_surface.woken("s1") and tool.turn_surface.woken("s2")
        tool.turn_surface.start_turn("s2")
        # Only a text the plugin sent counts, and once: a message that reads
        # like one (pasted in Desktop) is the user's.
        tool.turn_surface.start_turn("s1", "Work update from your workstreams. ...")
        assert _call({"title": "Dinner", "cards": [MAP]})["error"] == "not_conduit", "a look-alike isn't a wake"
    finally:
        tool.turn_surface.start_turn("s1")


def test_a_work_update_counts_while_it_waits_behind_a_long_turn_and_not_after_its_window():
    turns = tool.turn_surface
    text = "Work update from your workstreams. ..."
    now = [1000.0]
    clock = lambda: now[0]  # noqa: E731
    try:
        turns.expect_wake(text, clock)
        now[0] += 3600  # queued behind an hour-long turn
        turns.start_turn("s1", text, clock)
        assert turns.woken("s1")
        turns.expect_wake(text, clock)
        now[0] += turns.WAKE_TTL_S + 1
        fresh = turns.expect_wake(text, clock)  # the stale sending goes as this one comes
        assert turns._wakes[text] == [fresh]
        turns.start_turn("s1", text, clock)
        assert turns.woken("s1"), "the fresh sending still wakes its turn"
        turns.expect_wake(text, clock)
        now[0] += turns.WAKE_TTL_S + 1
        turns.start_turn("s1", text, clock)
        assert not turns.woken("s1"), "past the window it's any other turn"
        # A sending that didn't go out is taken back, and only it.
        kept = turns.expect_wake(text, clock)
        now[0] += 1
        dropped = turns.expect_wake(text, clock)
        turns.discard_wake(text, dropped)
        assert turns._wakes[text] == [kept]
    finally:
        turns._wakes.pop(text, None)
        turns.start_turn("s1")


def test_a_cli_labelled_turn_conduit_reported_draws_its_cards(tool_home, monkeypatch):
    # The gateway's authority labels a chat made without a source cli.
    _exchange(PresentStore(tool_home), features=("chat-cards",))
    _bound_platform(monkeypatch, "cli")
    turns = tool.turn_surface
    assert _call({"title": "Dinner", "cards": [MAP]}, session_id="s1")["error"] == "not_conduit", "the terminal's own turn"
    monkeypatch.setitem(turns._authority_turns, "s1", True)
    assert _call({"title": "Dinner", "cards": [MAP]}, session_id="s1")["ok"] is True
    assert _call({"title": "Dinner", "cards": [MAP]}, session_id="s2")["error"] == "not_conduit", "another chat's"


@pytest.mark.parametrize("client, drawn", [("desktop", False), ("terminal", False), (None, True)])
def test_a_turn_another_client_sent_on_the_authority_draws_no_cards(tool_home, monkeypatch, client, drawn):
    # No socket and a local label: the client's own announcement tells it apart.
    _exchange(PresentStore(tool_home), features=("chat-cards",))
    _bound_platform(monkeypatch, "local")
    monkeypatch.setattr(tool.reply_sources, "turn_client_source", lambda: client)
    answer = _call({"title": "Dinner", "cards": [MAP]}, session_id="s1")
    assert (answer.get("ok") is True) is drawn
    assert drawn or answer["error"] == "not_conduit"
    monkeypatch.setitem(tool.turn_surface._authority_turns, "s1", True)
    assert _call({"title": "Dinner", "cards": [MAP]}, session_id="s1")["ok"] is True, "Conduit's report outranks it"


def test_a_turn_source_lookup_that_fails_draws_no_cards(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=("chat-cards",))

    def broken(*args):
        raise RuntimeError("no gateway")

    monkeypatch.setattr(tool.reply_sources, "turn_source", broken)
    assert _call({"title": "Dinner", "cards": [MAP]})["error"] == "not_conduit"


def _bound_platform(monkeypatch, platform, transport=None):
    """The turn's platform as Hermes' gateway binds it, and its app connection."""
    context = types.ModuleType("gateway.session_context")
    context.get_session_env = lambda name, default="": platform if name == "HERMES_SESSION_PLATFORM" else default
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.session_context", context)
    connection = types.ModuleType("tui_gateway.transport")
    connection.current_transport = lambda: transport
    monkeypatch.setitem(sys.modules, "tui_gateway.transport", connection)


def test_a_messaging_turn_draws_no_cards(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=("chat-cards",))
    _bound_platform(monkeypatch, "telegram")
    answer = _call({"title": "Dinner", "cards": [MAP]})
    assert answer["ok"] is False and answer["error"] == "not_conduit", answer


@pytest.mark.parametrize("platform", ["", "tui", "desktop"])
def test_conduit_app_and_cron_turns_still_draw_cards(tool_home, monkeypatch, platform):
    _exchange(PresentStore(tool_home), features=("chat-cards",))
    _bound_platform(monkeypatch, platform)
    assert _call({"title": "Dinner", "cards": [MAP]})["ok"] is True
    _bound_platform(monkeypatch, platform, transport=types.SimpleNamespace(conduit_client="conduit"))
    assert _call({"title": "Dinner", "cards": [MAP]})["ok"] is True


def test_cards_are_left_out_when_the_schema_is_missing(store, monkeypatch):
    monkeypatch.setattr(store_module, "_card_schema_module", store_module._CARD_SCHEMA_MISSING)
    _exchange(store)
    card = store.show("Dinner", TABLE, cards=[CLEAN_MAP])
    assert "cards" not in card
    [shown] = _exchange(store)["cards"]
    assert shown["markdown"] == TABLE, "everything else still works"


def test_feature_cards_go_only_where_every_recent_conduit_draws_them(tool_home):
    store = PresentStore(tool_home)
    # A newer iPad draws stats; the iPhone also in use draws chat cards only,
    # and either may open the chat that keeps the cards.
    store.exchange({"installation_id": "ipad-installation-2", "results": [],
                    "features": ["chat-cards", "info-cards"]})
    store.exchange({"installation_id": PHONE, "results": [], "features": ["chat-cards"]})
    answer = _call({"title": "Steps", "cards": [STATS]})
    assert answer["ok"] is False and answer["error"] == "unsupported_cards", answer
    answer = _call({"title": "Steps", "cards": [STATS, MAP]})
    assert answer["cards"] == [CLEAN_MAP] and "can't draw stats cards" in answer["note"]


def test_a_conduit_not_seen_for_weeks_no_longer_holds_cards_back(tool_home):
    # Seen last weeks ago, a day before it would be forgotten altogether.
    weeks_ago = time.time() - store_module.DEVICE_TTL_S + 24 * 3600
    PresentStore(tool_home, clock=lambda: weeks_ago).exchange(
        {"installation_id": PHONE, "results": [], "features": ["chat-cards"]})
    store = PresentStore(tool_home)
    store.exchange({"installation_id": "ipad-installation-2", "results": [],
                    "features": ["chat-cards", "info-cards"]})
    assert _call({"title": "Steps", "cards": [STATS]}) == {"ok": True, "cards": [STATS], "note": tool.IN_CHAT_NOTE,
                                                           "markdown": "- **Steps:** 8,412\n\n_From Health_"}


TEXT = {"type": "contact", "people": [{"name": "Mei", "detail": "Wife", "phone": "+86 139 6261 8677",
                                       "message": "Landed safe, see you soon"}]}


def test_a_text_message_goes_only_to_a_conduit_that_offers_send_text(tool_home):
    _exchange(PresentStore(tool_home), features=("chat-cards", "media-cards"))
    answer = _call({"title": "Text Mei", "cards": [TEXT]})
    assert answer["ok"] is True and "message" not in answer["cards"][0]["people"][0], \
        "an older Conduit would show no Send text"
    assert answer["cards"][0]["people"][0]["phone"] == "+86 139 6261 8677", "the person still shows"
    assert tool.NO_TEXT_DRAFTS_NOTE in answer["note"], "Hermes hears to give the text in its reply"
    _exchange(PresentStore(tool_home), features=("chat-cards", "media-cards", tool.TEXT_DRAFTS_FEATURE))
    answer = _call({"title": "Text Mei", "cards": [TEXT]})
    assert answer == {"ok": True, "cards": [TEXT], "note": tool.IN_CHAT_NOTE,
                      "markdown": "**Mei** · Wife  \n+86 139 6261 8677  \nText to send: Landed safe, see you soon"}


EMAIL_TEXT = {"type": "contact", "people": [
    {"name": "Mei", "phone": "+86 139 6261 8677", "message": "Landed safe"},
    {"name": "Bo", "email": "bo@example.com", "message": "Running late"}]}


def test_a_text_to_an_email_goes_only_to_a_conduit_that_sends_one(tool_home):
    # hermes-conduit#2465: Messages takes an email as an iMessage recipient.
    _exchange(PresentStore(tool_home), features=("chat-cards", "media-cards", tool.TEXT_DRAFTS_FEATURE))
    answer = _call({"title": "Texts", "cards": [EMAIL_TEXT]})
    mei, bo = answer["cards"][0]["people"]
    assert mei["message"] == "Landed safe", "a text to a phone still goes"
    assert "message" not in bo and bo["email"] == "bo@example.com", "an older Conduit keeps a text only with a phone"
    assert tool.NO_EMAIL_TEXTS_NOTE in answer["note"] and tool.NO_TEXT_DRAFTS_NOTE not in answer["note"]
    assert "Running late" not in answer["markdown"]
    _exchange(PresentStore(tool_home), features=("chat-cards", "media-cards", tool.TEXT_DRAFTS_FEATURE,
                                                 tool.EMAIL_TEXTS_FEATURE))
    answer = _call({"title": "Texts", "cards": [EMAIL_TEXT]})
    assert answer["cards"] == [EMAIL_TEXT] and answer["note"] == tool.IN_CHAT_NOTE
    assert "Text to send: Running late" in answer["markdown"]


def test_the_tool_says_a_text_is_sent_only_by_the_users_tap():
    description = tool.SCHEMA["description"]
    assert "Send text" in description and "never that it was sent" in description



def test_a_text_left_off_is_left_out_of_the_markdown_and_named_when_nothing_shows(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=("show-cards", "media-cards"))
    _call({"title": "Text Mei", "cards": [TEXT]})
    [card] = _exchange(PresentStore(tool_home), features=("show-cards", "media-cards"))["cards"]
    assert "Text to send" not in card["markdown"], "the Markdown is built from the cards without the text"
    monkeypatch.setattr(store_module, "CARDS_PER_HOUR", 1)
    answer = _call({"title": "Text Mei", "cards": [TEXT]})
    assert answer["error"] == "rate_limited" and tool.NO_TEXT_DRAFTS_NOTE in answer["note"], \
        "an answer that shows nothing still says the text was left off"


STATS_CARD = {"type": "stats", "stats": [{"label": "N", "value": "1"}]}
BOARD_FEATURES = ("chat-cards", "info-cards", "media-cards", "live-cards", "board-cards")
TABLE_CARD = {"type": "table", "title": "Caps", "table": {"columns": ["Company", "Cap"], "rows": [["Apple", 3.1]]}}
CALLOUT = {"type": "callout", "title": "Tip", "callout": {"text": "Book early", "tone": "tip"}}


def test_a_board_carries_its_layout_follow_ups_and_markdown(tool_home):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    answer = _call({"title": "Trip", "cards": [TABLE_CARD, CALLOUT], "layout": "tabs",
                    "next": ["Make it $1,500", "/new"]})
    assert answer["ok"] is True and [card["type"] for card in answer["cards"]] == ["table", "callout"]
    assert answer["cards"][0]["table"]["rows"] == [["Apple", "3.1"]], "a number cell becomes text"
    assert answer["layout"] == "tabs" and answer["next"] == ["Make it $1,500"]
    assert answer["markdown"] == tool.card_schema.fallback_markdown(answer["cards"])
    assert answer["problems"] == ['next[1]: "/new" isn\'t a plain message, left out']
    one = _call({"title": "Tip", "cards": [CALLOUT], "layout": "tabs"})
    assert "layout" not in one and "next" not in one, "one card has no tabs"


def test_a_board_says_exactly_what_it_dropped(tool_home):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    answer = _call({"title": "Caps", "cards": [{"type": "table", "table": {"columns": ["A", "B"],
                                                                           "rows": [["1", "2"], ["3"]]}}]})
    assert answer["problems"] == ['cards[0].table.rows: the row starting "3" has 1 cells for 2 columns, left out']
    refused = _call({"title": "Caps", "cards": [{"type": "table", "table": {"columns": ["A"], "rows": []}}]})
    assert refused["error"] == "invalid_cards"
    assert "cards[0].table.rows: needs at least 1 valid items" in refused["problems"]


def test_an_older_conduit_gets_four_cards_and_no_follow_ups(tool_home):
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards", "board-cards"))
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"), )
    stats = [{"type": "stats", "title": str(index), "stats": [{"label": "N", "value": str(index)}]}
             for index in range(6)]
    answer = _call({"title": "Numbers", "cards": stats + [CALLOUT], "layout": "tabs", "next": ["More"]})
    assert [card["title"] for card in answer["cards"]] == ["0", "1", "2", "3"]
    assert "layout" not in answer and "next" not in answer
    assert "can't draw callout cards" in answer["note"]
    assert any("at most 4 cards" in problem for problem in answer["problems"]), "Hermes says the rest"


def test_follow_ups_without_cards_are_said_to_be_left_out(tool_home):
    _exchange(PresentStore(tool_home), features=("show-cards", *BOARD_FEATURES))
    answer = _call({"title": "Plain", "markdown": "Hi", "next": ["More"]})
    assert answer["ok"] is True and "next" not in answer
    assert answer["problems"] == ["next: follow-ups go under cards, and none were shown, left out"]


def test_an_older_conduit_hears_its_tabs_and_follow_ups_were_left_out(tool_home):
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"))
    answer = _call({"title": "Two", "cards": [STATS_CARD] * 2, "layout": "tabs", "next": ["More"]})
    assert len(answer["cards"]) == 2 and "layout" not in answer and "next" not in answer
    assert answer["problems"] == [tool.OLD_BOARD_LAYOUT_NOTE, tool.OLD_BOARD_NEXT_NOTE]
    tabs_only = _call({"title": "Two", "cards": [STATS_CARD] * 2, "layout": "tabs"})
    assert tabs_only["problems"] == [tool.OLD_BOARD_LAYOUT_NOTE], "no follow-ups to offer when none were given"


def test_tabs_for_a_single_card_are_said_to_be_left_out(tool_home):
    _exchange(PresentStore(tool_home), features=("show-cards", *BOARD_FEATURES))
    answer = _call({"title": "One", "cards": [STATS_CARD], "layout": "tabs"})
    assert answer["ok"] is True and "layout" not in answer
    assert answer["problems"] == ["layout: it lays out two or more cards, and fewer were shown, left out"]


def test_an_older_conduit_hears_of_follow_ups_left_out_without_cards(tool_home):
    _exchange(PresentStore(tool_home), features=("show-cards", "chat-cards", "info-cards"))
    answer = _call({"title": "Plain", "markdown": "Hi", "next": ["More"]})
    assert answer["ok"] is True and "next" not in answer
    assert answer["problems"] == [tool.OLD_BOARD_NEXT_NOTE]


def test_an_older_conduit_hears_of_a_cut_only_when_cards_were_cut(tool_home):
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"))
    stats = [{"type": "stats", "title": str(index), "stats": [{"label": "N", "value": str(index)}]}
             for index in range(2)]
    answer = _call({"title": "Mixed", "cards": stats + [CALLOUT] * 3})
    assert [card["type"] for card in answer["cards"]] == ["stats", "stats"]
    assert not any("at most 4 cards" in problem for problem in answer.get("problems", [])), \
        "the callouts weren't cut for the count, they can't be drawn"


def test_what_is_left_out_is_said_wherever_the_board_goes(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    table = {"type": "table", "table": {"columns": ["A", "B"], "rows": [["1", "2"], ["3"]]}}
    answer = _call({"title": "Caps", "cards": [table], "layout": "grid", "next": "More"})
    assert "layout: not one of stack, tabs" in answer["problems"]
    assert "next: not a list of messages, left out" in answer["problems"]
    monkeypatch.setattr(tool, "_turn_source", lambda: "desktop")
    away = _call({"title": "Caps", "cards": [table]})
    assert away["error"] == "not_conduit" and len(away["problems"]) == 1 and "problems says" in away["note"]
    monkeypatch.setattr(tool, "_turn_source", lambda: "conduit")
    room = _call({"title": "Caps", "cards": [table]}, is_room=lambda _: True)
    assert room["error"] == "group_room" and room["problems"] == away["problems"]


def test_a_conduit_that_places_boards_gets_the_boards_line(tool_home, typed_turn):
    # hermes-conduit issue 3215: the reply can put the board under the words
    # it goes with; without the line the chat draws it above the reply.
    line = '::conduit-board{id="cb-0123456789ab"}'
    kept = []
    keep = lambda board: kept.append(board) or "cb-0123456789ab"  # noqa: E731
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    older = _call({"title": "Caps", "cards": [TABLE_CARD]}, line_board=keep)
    assert older["note"] == tool.IN_CHAT_NOTE and "directive" not in older and not kept, \
        "a Conduit that hides the line is never asked for it"
    _exchange(PresentStore(tool_home), features=(*BOARD_FEATURES, tool.PLACED_BOARDS_FEATURE))
    answer = _call({"title": "Caps", "cards": [TABLE_CARD, CALLOUT], "layout": "tabs", "next": ["More"]},
                   line_board=keep)
    assert answer["ok"] is True and answer["directive"] == line
    assert answer["note"] == f"{tool.IN_CHAT_NOTE} {tool.PLACED_NOTE.format(line=line)}"
    assert "_for_desktop" not in answer
    [board] = kept
    assert board["cards"] == answer["cards"] and board["markdown"] == answer["markdown"]
    assert board["card_markdown"] == [tool.card_schema.fallback_markdown([card]) for card in answer["cards"]]
    assert board["layout"] == "tabs" and board["next"] == ["More"]
    unkept = _call({"title": "Caps", "cards": [TABLE_CARD]}, line_board=lambda board: None)
    assert unkept["ok"] is True and unkept["note"] == tool.IN_CHAT_NOTE and "directive" not in unkept, \
        "a board the host couldn't keep is drawn above the reply, as before"


def test_a_desktop_chat_with_the_half_gets_the_boards_line(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    monkeypatch.setattr(tool, "_turn_source", lambda: "desktop")
    monkeypatch.setattr(tool, "_desktop_app", lambda: True)
    kept = []
    answer = _call({"title": "Caps", "cards": [TABLE_CARD, CALLOUT], "layout": "tabs", "next": ["More"]},
                   desktop_board=lambda board: kept.append(board) or "cb-0123456789ab")
    line = '::conduit-board{id="cb-0123456789ab"}'
    assert answer["ok"] is True and answer["directive"] == line and line in answer["note"]
    assert answer["layout"] == "tabs" and answer["next"] == ["More"], "Desktop's half draws tabs and follow-ups"
    assert "_for_desktop" not in answer, "the plugin's own mark never leaves it"
    [board] = kept
    assert board["cards"] == answer["cards"] and board["markdown"] == answer["markdown"]
    assert board["card_markdown"] == [tool.card_schema.fallback_markdown([card]) for card in answer["cards"]]
    assert board["layout"] == "tabs" and board["next"] == ["More"]
    without = _call({"title": "Caps", "cards": [TABLE_CARD]}, desktop_board=lambda board: None)
    assert without["error"] == "not_conduit" and without["markdown"], "no half: the board goes as Markdown"
    chart = {"title": "Rain", "type": "chart", "chart": {"kind": "waterfall", "labels": [str(n) for n in range(60)],
                                                         "series": [{"values": list(range(60))}]}}
    whole = _call({"cards": [chart]}, desktop_board=lambda board: kept.append(board))
    told = _call({"cards": [chart]}, desktop_board=lambda board: "cb-0123456789ab")
    assert told["problems"][0] == tool.DESKTOP_CHARTS_NOTE and "problems" not in answer
    assert kept[-1]["cards"][0]["chart"]["kind"] == "bar" and "| 1 | 1 |" in whole["markdown"], "all of it, as Markdown"
    monkeypatch.setattr(tool, "_desktop_app", lambda: False)
    web = _call({"title": "Caps", "cards": [TABLE_CARD]}, desktop_board=lambda board: "cb-0123456789ab")
    assert web["error"] == "not_conduit" and web["markdown"], "the web dashboard draws no line: Markdown"
    monkeypatch.setattr(tool, "_desktop_app", lambda: True)
    monkeypatch.setattr(tool, "_turn_source", lambda: "messaging")
    assert _call({"title": "Caps", "cards": [TABLE_CARD]}, desktop_board=lambda board: "cb-0123456789ab")["error"] \
        == "not_conduit", "only Desktop draws the line"


def test_desktop_hears_the_board_rule_only_with_its_half(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    monkeypatch.setattr(tool, "_desktop_app", lambda: True)
    assert tool.board_rule("desktop", desktop_half=lambda: True) == tool.DESKTOP_BOARD_RULE
    assert tool.DESKTOP_BOARD_RULE.startswith("[Hermes Desktop draws boards")
    seen = []
    _load_display(monkeypatch, {}, seen)
    assert tool.board_rule("desktop", desktop_half=lambda: False) is None
    assert tool.board_rule("desktop") is None
    assert seen == [], "no rule, so the config isn't read"
    monkeypatch.setattr(tool, "_desktop_app", lambda: False)
    assert tool.board_rule("desktop", desktop_half=lambda: True) is None, "the web dashboard hears no rule"


def test_only_hermes_desktops_own_socket_counts_as_the_desktop_app():
    class WSTransport:
        def __init__(self, agent):
            self._ws = type("WS", (), {"headers": {"User-Agent": agent}})()
    electron = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/138.0 Electron/37.2.0 Safari/537.36"
    chrome = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/138.0 Safari/537.36"
    assert tool.reply_sources.is_desktop_app(WSTransport(electron)) is True
    assert tool.reply_sources.is_desktop_app(WSTransport(chrome)) is False
    assert tool.reply_sources.is_desktop_app(None) is False
    assert tool.reply_sources.turn_source(None, WSTransport(chrome)) == "desktop", "both still Desktop for pushes"


def test_a_call_screen_shows_a_board_as_its_phone_can(store):
    store.exchange({"installation_id": PHONE, "device": "iPhone", "app_version": "2.3", "results": [],
                    "features": ["show-cards", "info-cards", "board-cards"]})
    stats = [{"type": "stats", "title": str(index), "stats": [{"label": "N", "value": str(index)}]}
             for index in range(6)]
    store.show("Numbers", "x", session_id="s1", cards=stats, markdown_is_fallback=True, layout="tabs")
    [card] = store.exchange({"installation_id": PHONE, "device": "iPhone", "app_version": "2.3", "results": [],
                             "features": ["show-cards", "info-cards", "board-cards"]})["cards"]
    assert len(card["cards"]) == 6 and card["layout"] == "tabs" and card["fallback"] is True
    [old] = store.exchange({"installation_id": PHONE.replace("1", "2"), "device": "iPhone", "app_version": "2.2", "results": [],
                            "features": ["show-cards", "info-cards"]})["cards"]
    assert len(old["cards"]) == 4 and "layout" not in old, "a phone from before boards draws a stack of four"
    assert "fallback" not in old, "its Markdown shows what was left out"


def test_the_board_rule_is_only_for_a_conduit_that_draws_boards(tool_home):
    assert tool.board_rule("conduit") is None, "no Conduit yet"
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"))
    assert tool.board_rule("conduit") is None, "a Conduit from before boards"
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    assert tool.board_rule("conduit") == tool.BOARD_RULE
    assert tool.board_rule("messaging") is None and tool.board_rule(None) is None


def test_a_conduit_that_draws_reply_html_hears_it_may_but_only_where_no_card_fits(tool_home):
    # Eric, 2026-11-26: HTML in a reply draws, but data stays on conduit_show.
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    assert tool.board_rule("conduit") == tool.BOARD_RULE
    assert "Never draw data as an HTML ::preview page." in tool.BOARD_RULE
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES + (tool.REPLY_HTML_FEATURE,))
    rule = tool.board_rule("conduit")
    assert rule == tool.REPLY_HTML_BOARD_RULE != tool.BOARD_RULE
    assert "HTML written in your reply draws too" in rule
    assert "only for a visual no card covers: never draw data a card can show as HTML" in rule
    assert "<details>" in rule and rule.startswith("[Conduit draws boards")
    assert tool.board_rule("desktop", desktop_half=lambda: True) in (None, tool.DESKTOP_BOARD_RULE), \
        "Hermes Desktop doesn't draw it"


def test_a_conduit_that_draws_ui_blocks_hears_how_to_write_one(tool_home):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES + (tool.card_markup.FEATURE,))
    assert tool.board_rule("conduit") == f"{tool.BOARD_RULE}\n{tool.UI_RULE}"
    # One block of its own, so it is told once (standing_notes splits at blank lines).
    assert "\n\n" not in tool.UI_RULE


def _load_display(monkeypatch, display, seen=None):
    hermes_cli = types.ModuleType("hermes_cli")
    hermes_cli.__path__ = []
    effective = types.ModuleType("hermes_cli.config_effective")

    def load(path):
        if seen is not None:
            seen.append(path)
        return {"display": display}

    effective.load_user_config_effective = load
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.config_effective", effective)


def test_proactive_boards_setting_adds_the_proactive_rule(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    _load_display(monkeypatch, {})
    assert tool.board_rule("conduit") == tool.BOARD_RULE
    seen = []
    _load_display(monkeypatch, {"conduit_proactive_boards": True}, seen)
    rule = tool.board_rule("conduit")
    assert rule == tool.PROACTIVE_BOARD_RULE != tool.BOARD_RULE
    assert pathlib.Path(seen[0]).parent == tool_home and pathlib.Path(seen[0]).name == "config.yaml"
    for phrase in ("This profile switched on Proactive boards", "without being asked",
                   "the weather or a forecast", "options or numbers to compare",
                   "a system's parts", "a process with stages", "UI states", "changes to code or a config as a diff",
                   "A short answer, a few points or a conversation still gets none",
                   "Where the conduit_show description or the drawing-boards skill say to draw only when the user asks",
                   "never for an explanation, follow this rule instead", "Keep the explanation in your reply",
                   "```mermaid diagram in your reply",
                   "second board in a reply only when it shows something the first doesn't",
                   "When the user has said how they want cards used, do as they say",
                   "Never draw data as an HTML ::preview page."):
        assert phrase in rule
    assert "architecture" not in tool.BOARD_RULE, "the default rule stays the #942 wording"

    _exchange(PresentStore(tool_home), features=BOARD_FEATURES + (tool.REPLY_HTML_FEATURE,))
    html = tool.board_rule("conduit")
    assert html == tool.REPLY_HTML_PROACTIVE_BOARD_RULE != tool.REPLY_HTML_BOARD_RULE
    assert "HTML written in your reply draws too" in html
    assert "never draw data a card can show as HTML" in html

    assert tool.board_rule("conduit", spoken=True) == tool.REPLY_HTML_BOARD_RULE, "no diagram in a reply read aloud"

    monkeypatch.setattr(tool, "_desktop_app", lambda: True)
    assert tool.board_rule("desktop", desktop_half=lambda: True) == tool.DESKTOP_PROACTIVE_BOARD_RULE
    assert tool.DESKTOP_PROACTIVE_BOARD_RULE.startswith("[Hermes Desktop draws boards")
    assert "mermaid" not in tool.DESKTOP_PROACTIVE_BOARD_RULE and "Conduit draws in" not in tool.DESKTOP_PROACTIVE_BOARD_RULE


def test_proactive_boards_setting_is_off_unless_true_and_readable(tool_home, monkeypatch):
    _exchange(PresentStore(tool_home), features=BOARD_FEATURES)
    for display in ({}, {"conduit_proactive_boards": "true"}, {"conduit_proactive_boards": 1},
                    {"conduit_proactive_boards": False}, {"other": True}):
        _load_display(monkeypatch, display)
        assert tool.board_rule("conduit") == tool.BOARD_RULE, display

    hermes_cli = types.ModuleType("hermes_cli")
    hermes_cli.__path__ = []
    broken = types.ModuleType("hermes_cli.config_effective")

    def fail(path):
        raise OSError("no config")

    broken.load_user_config_effective = fail
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.config_effective", broken)
    assert tool.board_rule("conduit") == tool.BOARD_RULE, "a config that can't be read keeps today's rule"


def test_the_tool_description_and_skill_defer_to_proactive_boards():
    skill = " ".join((pathlib.Path(tool.__file__).parent / "skills" / tool.SKILL_NAME / "SKILL.md")
                     .read_text(encoding="utf-8").split())
    assert "unless this profile's drawing rule switched on Proactive boards" in tool.SCHEMA["description"]
    assert "unless the per-turn drawing rule says this profile switched on Proactive boards" in skill
    assert "then draw proactively when a visual materially improves understanding" in skill


def test_the_tool_offers_the_boards_layout_and_follow_ups():
    properties = tool.SCHEMA["parameters"]["properties"]
    assert properties["layout"]["enum"] == ["stack", "tabs"] and properties["next"]["maxItems"] == 4
    assert properties["cards"]["maxItems"] == 12
    for phrase in ("timeline", "checklist", "layout tabs", "problems"):
        assert phrase in tool.SCHEMA["description"]


def test_the_model_draws_cards_without_asking_first():
    # A smaller model read "ask first" as asking before every board (Reddit, MiniMax M3.1, 2026-11-18).
    assert "Never ask whether to show a card" in tool.SCHEMA["description"]
    skill = (pathlib.Path(tool.__file__).parent / "skills" / tool.SKILL_NAME / "SKILL.md").read_text(encoding="utf-8")
    assert "Never ask whether to show a card" in skill and "Ask first when" not in skill


def test_the_model_draws_cards_only_when_they_help():
    # Build 279: Hermes put a board in nearly every reply, even after the user asked for fewer.
    # The rule beside every turn and the description set the bar; the user's own wishes come first.
    skill = (pathlib.Path(tool.__file__).parent / "skills" / tool.SKILL_NAME / "SKILL.md").read_text(encoding="utf-8")
    for text in (tool.BOARD_RULE, tool.SCHEMA["description"], skill):
        assert "most answers" in text.lower() and "how they want cards used, do as they say" in text
    assert "Prefer cards, which Conduit draws natively, on a call or in a typed chat" not in tool.SCHEMA["description"]
    # Eric, 2026-11-24: nothing stops a reply drawing several boards.
    assert "At most one board" not in tool.BOARD_RULE
    assert "a second board in a reply only when it shows something the first doesn't" in tool.BOARD_RULE
    assert "One board per answer" not in skill
    assert "second board in a reply only when" in " ".join(skill.split())
    for text in (tool.BOARD_RULE, tool.SCHEMA["description"], skill):
        assert "the weather" in text, "the three set the same bar"
    # The user's wishes stand as their own sentence, not inside the "never" list.
    assert "a few points, unless this profile's drawing rule switched on Proactive boards. When the user has said how they want cards used" in tool.SCHEMA["description"]
    assert "bullet points — unless the per-turn drawing rule says this profile switched on Proactive boards, then draw proactively when a visual materially improves understanding, even without an explicit request. When the user has said how they want cards used" in " ".join(skill.split())


FRENCH_ITEMS = ["Le CLAC de la pédale: par le plancher, pas par l'air. Le seul bruit qu'un voisin entend",
                "Le « toud » doux des mailles: plus faible qu’une télé", 'Les cymbales "low volume": atténuées']
FRENCH_CHECKLIST = {"type": "checklist", "title": "Le bruit quand tu pratiques",
                    "checklist": [{"text": text} for text in FRENCH_ITEMS]}


@pytest.mark.parametrize("cards", [[FRENCH_CHECKLIST], json.dumps([FRENCH_CHECKLIST]),
                                   json.dumps([FRENCH_CHECKLIST], ensure_ascii=False)],
                         ids=["array", "ascii-json-string", "utf8-json-string"])
def test_french_quotes_and_accents_reach_the_card_as_written(tool_home, cards):
    _exchange(PresentStore(tool_home), features=("show-cards", "board-cards"))
    answer = _call({"title": "Bruit", "cards": cards})
    assert answer["ok"] is True
    assert [item["text"] for item in answer["cards"][0]["checklist"]] == FRENCH_ITEMS, \
        "' \" « » ’ and accents are kept as written"
    [card] = _exchange(PresentStore(tool_home))["cards"]
    assert "qu'un voisin" in card["markdown"] and "« toud »" in card["markdown"] and "atténuées" in card["markdown"]


def test_a_cards_string_that_doesnt_parse_says_where(tool_home):
    """Angelos's broken call (2026-11-22): cards as a JSON string with a } missing.
    The answer said only that each card needs a type, so he blamed the French
    quotes and sent the card again without apostrophes or accents."""
    _exchange(PresentStore(tool_home), features=("show-cards", "board-cards"))
    broken = json.dumps([{"type": "callout", "callout": {"text": "Bon choix"}}, FRENCH_CHECKLIST],
                        ensure_ascii=False).replace("}}, {", "}, {", 1)
    with pytest.raises(json.JSONDecodeError):
        json.loads(broken)
    # Hermes's coerce_tool_args wraps a JSON array string it can't parse as
    # [string] before the plugin sees it; both shapes say where it broke.
    for given in (broken, [broken]):
        answer = _call({"title": "Bruit", "cards": given})
        assert answer["ok"] is False and answer["error"] == "cards_not_json", given
        assert "not a string" in answer["note"] and "accents" in answer["note"]
        [where] = [problem for problem in answer["problems"] if problem.startswith("cards: sent as a JSON string")]
        assert "at character" in where and "near:" in where and "not a string" in where
    assert "cards" not in _exchange(PresentStore(tool_home)), "nothing reaches the phone"


def test_a_cards_string_may_hold_raw_line_breaks(tool_home):
    # As Hermes reads a call's own JSON (notifier #1848).
    _exchange(PresentStore(tool_home), features=("show-cards", "board-cards"))
    answer = _call({"title": "Today", "cards": '[{"type": "callout", "callout": {"text": "One\n\tTwo"}}]'})
    assert answer["ok"] is True and "problems" not in answer, answer
    assert answer["cards"][0]["callout"]["text"].startswith("One")


def test_cards_that_parse_but_are_invalid_keep_the_old_answer(tool_home):
    _exchange(PresentStore(tool_home), features=("show-cards", "board-cards"))
    answer = _call({"title": "Bruit", "cards": json.dumps([{"type": "checklist"}])})
    assert answer["error"] == "invalid_cards"
    assert not any(problem.startswith("cards: sent as a JSON string") for problem in answer["problems"])


def test_a_broken_string_beside_a_good_card_names_its_place(tool_home):
    """Review on #1006: a broken string next to a card that's drawn isn't
    "nothing shown"; the note says which card it was and that only its cards
    were left out."""
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"))
    answer = _call({"title": "Today", "cards": [STATS, "[{\"type\": \"callout\""]})
    assert answer["ok"] is True and answer["cards"] == [STATS]
    [where] = [problem for problem in answer["problems"] if tool.CARDS_NOT_JSON_MARK in problem]
    assert where.startswith("cards[1]: sent as a JSON string") and "its cards left out" in where
    assert "nothing shown" not in where


def test_cards_not_json_only_from_a_string_that_doesnt_parse(tool_home):
    """Review on #1010: a card's own text carrying the note's words is
    still invalid_cards, and a lone surrogate near the break can't break
    the answer's UTF-8."""
    _exchange(PresentStore(tool_home), features=("chat-cards", "info-cards"))
    table = {"type": "table", "table": {"columns": ["A", "B"],
                                        "rows": [[tool.CARDS_NOT_JSON_MARK]]}}
    assert _call({"title": "Today", "cards": [table]})["error"] == "invalid_cards"
    answer = _call({"title": "Today", "cards": "[{\"type\": \"\ud800\""})
    assert answer["error"] == "cards_not_json"
    json.dumps(answer, ensure_ascii=False).encode("utf-8")


def test_a_tab_whose_child_keeps_an_element_survives_a_dropped_local_image(tool_home):
    """Review on #1763: a tabs parent has no items of its own, so the
    local-image check keeps it while a child holds something, and drops the
    child that only had a missing picture."""
    _exchange(PresentStore(tool_home),
              features=("chat-cards", "composed-cards", tool.card_schema.LOCAL_MEDIA_FEATURE,
                        tool.card_schema.CARD_CODE_FEATURE))
    answer = _call({"title": "Tabs", "cards": [{
        "type": "composed",
        "sections": [
            {"id": "tabs", "layout": "tabs", "items": []},
            {"in": "tabs", "label": "Shot", "items": [
                {"kind": "image", "url": str(tool_home / "screenshots" / "missing.png")}]},
            {"in": "tabs", "label": "Notes", "items": [{"kind": "text", "text": "Still here"}]},
        ],
    }]})
    assert answer["ok"] is True
    assert answer["cards"][0]["sections"] == [
        {"id": "tabs", "layout": "tabs", "items": []},
        {"in": "tabs", "label": "Notes", "items": [{"kind": "text", "text": "Still here"}]},
    ]
    assert any("sections[1]: no element is left" in problem for problem in answer["problems"])


def test_local_card_media_validates_roots_symlinks_size_and_stamps_mtime(tool_home, tmp_path, monkeypatch):
    _exchange(PresentStore(tool_home),
              features=("chat-cards", "media-cards", "composed-cards", tool.card_schema.LOCAL_MEDIA_FEATURE))
    shots = tool_home / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    shot = shots / "step1.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    cache_imgs = tool_home / "cache" / "images"
    cache_imgs.mkdir(parents=True, exist_ok=True)
    nested = cache_imgs / "img_01.webp"
    nested.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    empty = shots / "empty.png"
    empty.write_bytes(b"")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    escaped_link = shots / "escape.png"
    escaped_link.symlink_to(outside)
    non_image = shots / "secret.txt"
    non_image.write_text("top secret", encoding="utf-8")
    disguised_link = shots / "disguised.png"
    disguised_link.symlink_to(non_image)

    answer = _call({
        "title": "Agent screen",
        "cards": [
            {
                "type": "media",
                "title": "Desktop",
                "live": "agent-screen",
                "source": {"name": "Desktop"},
                "media": [
                    {"kind": "image", "url": str(shot), "caption": "Step 1"},
                    {"kind": "image", "url": f"MEDIA:{nested}"},
                    {"kind": "image", "url": str(outside)},
                    {"kind": "image", "url": str(escaped_link)},
                    {"kind": "image", "url": str(disguised_link)},
                    {"kind": "image", "url": str(empty)},
                    {"kind": "image", "url": str(shots / "missing.png")},
                ],
            },
            {
                "type": "composed",
                "title": "Live status",
                "live": "agent-status",
                "sections": [
                    {"items": [{"kind": "text", "text": "Clicking Continue"},
                               {"kind": "image", "url": str(shot), "label": "Current frame"}]}
                ],
            },
        ],
    })
    assert answer["ok"] is True
    media_items = answer["cards"][0]["media"]
    assert len(media_items) == 2
    assert media_items[0]["url"] == f"MEDIA:{shot.resolve()}"
    assert isinstance(media_items[0]["mtime"], int) and media_items[0]["mtime"] > 0
    assert media_items[1]["url"] == f"MEDIA:{nested.resolve()}"
    composed_img = answer["cards"][1]["sections"][0]["items"][1]
    assert composed_img["url"] == f"MEDIA:{shot.resolve()}"
    assert composed_img["mtime"] == media_items[0]["mtime"]
    problems = "\n".join(answer.get("problems", []))
    assert "outside the gateway's media folders" in problems
    assert "not an allowed image type" in problems
    assert "empty image file" in problems
    assert "image file not found" in problems

    # Overwriting the same file updates mtime on the next live card show.
    old_mtime = media_items[0]["mtime"]
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x01" * 64)
    os.utime(shot, ns=(shot.stat().st_atime_ns, shot.stat().st_mtime_ns + 5_000_000_000))
    updated = _call({
        "title": "Agent screen",
        "cards": [{"type": "media", "live": "agent-screen", "source": {"name": "Desktop"}, "media": str(shot)}],
    })
    assert updated["ok"] is True
    assert updated["cards"][0]["media"][0]["mtime"] > old_mtime

    # Over-limit file is dropped with a note.
    monkeypatch.setattr(tool, "LOCAL_MEDIA_MAX_BYTES", 10)
    too_big = _call({
        "title": "Agent screen",
        "cards": [{"type": "media", "source": {"name": "Desktop"}, "media": str(shot)}],
    })
    assert too_big["ok"] is False
    assert any("over" in p for p in too_big["problems"])


def test_local_card_media_is_gated_for_older_conduits(tool_home):
    _exchange(PresentStore(tool_home), features=("chat-cards", "media-cards", "composed-cards"))
    shots = tool_home / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    shot = shots / "frame.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    only_local = _call({
        "title": "Screen",
        "cards": [{"type": "media", "source": {"name": "Browser"}, "media": str(shot)}],
    })
    assert only_local["ok"] is False and only_local["error"] == "unsupported_cards"
    assert "MEDIA:<path>" in only_local["note"]

    mixed = _call({
        "title": "Status",
        "cards": [{"type": "composed", "title": "Working",
                   "sections": [{"items": [{"kind": "text", "text": "Step 2"},
                                           {"kind": "image", "url": str(shot)}]}]}],
    })
    assert mixed["ok"] is True
    assert mixed["cards"][0]["sections"] == [{"items": [{"kind": "text", "text": "Step 2"}]}]
    assert tool.NO_LOCAL_MEDIA_NOTE in mixed["problems"]


def test_local_media_validation_uses_original_card_index(tool_home):
    _exchange(PresentStore(tool_home), features=("chat-cards", "media-cards", "local-card-media"))
    missing = tool_home / "screenshots" / "missing.png"

    answer = _call({
        "title": "Mixed",
        "cards": [
            {"type": "weather", "title": "Bad"},  # missing required weather payload -> dropped by normalize_cards
            {"type": "media", "source": {"name": "Browser"}, "media": str(missing)},
        ],
    })
    assert answer["ok"] is False
    assert any(p.startswith("cards[1].media[0]:") and "not found" in p for p in answer["problems"])
    assert "cards[1]: dropped" in answer["problems"]


def test_local_card_media_is_gated_in_group_rooms(tool_home):
    shots = tool_home / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    shot = shots / "room.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    saved_boards = []

    def save_room_board(session, board):
        saved_boards.append((session, board))
        return True

    # Room boards supported, but local-card-media missing -> local image stripped with note.
    _exchange(PresentStore(tool_home), features=("chat-cards", "media-cards", "composed-cards", "room-boards"))
    mixed = json.loads(tool.handle({
        "title": "Room update",
        "cards": [{"type": "composed", "title": "Status",
                   "sections": [{"items": [{"kind": "text", "text": "Step 1"},
                                           {"kind": "image", "url": str(shot)}]}]}],
    }, session_id="room-1", is_room=lambda _: True, room_board=save_room_board))
    assert mixed["ok"] is True
    assert tool.NO_LOCAL_MEDIA_NOTE in mixed["problems"]
    assert saved_boards[-1][1]["cards"][0]["sections"] == [{"items": [{"kind": "text", "text": "Step 1"}]}]

    only_local = json.loads(tool.handle({
        "title": "Room shot",
        "cards": [{"type": "media", "source": {"name": "Browser"}, "media": str(shot)}],
    }, session_id="room-1", is_room=lambda _: True, room_board=save_room_board))
    assert only_local["ok"] is False and only_local["error"] == "unsupported_cards"

    # With local-card-media advertised, room board keeps the validated local image.
    _exchange(PresentStore(tool_home),
              features=("chat-cards", "media-cards", "composed-cards", "room-boards", "local-card-media"))
    kept = json.loads(tool.handle({
        "title": "Room shot",
        "cards": [{"type": "media", "source": {"name": "Browser"}, "media": str(shot)}],
    }, session_id="room-1", is_room=lambda _: True, room_board=save_room_board))
    assert kept["ok"] is True
    assert saved_boards[-1][1]["cards"][0]["media"][0]["url"] == f"MEDIA:{shot.resolve().as_posix()}"


def test_live_frames_attached_when_feature_present_and_spoofed_stripped(tool_home):
    shots = tool_home / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    f1 = shots / "step1.png"
    f2 = shots / "step2.png"
    f3 = shots / "step3.png"
    f1.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x01" * 32)
    f2.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x02" * 40)
    f3.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x03" * 48)

    _exchange(
        PresentStore(tool_home),
        features=("chat-cards", "board-cards", "media-cards", "composed-cards",
                  "local-card-media", "live-card-frames"),
    )

    # Frame 1: recorded on host, no frames array yet, spoofed model frames stripped.
    ans1 = json.loads(tool.handle({
        "title": "Agent Screen",
        "cards": [{
            "type": "media",
            "title": "Agent Screen",
            "live": "agent-screen",
            "source": {"name": "Browser"},
            "media": [{"kind": "image", "url": str(f1), "caption": "Opening page"}],
            "frames": [{"url": "MEDIA:/outside/spoofed.png", "label": "Spoofed"}],
        }],
    }, session_id="chat-frames-1"))
    assert ans1["ok"] is True
    assert "frames" not in ans1["cards"][0]

    # Frame 2: ring now has 2 frames, attached to card.
    ans2 = json.loads(tool.handle({
        "title": "Agent Screen",
        "cards": [{
            "type": "media",
            "title": "Agent Screen",
            "live": "agent-screen",
            "source": {"name": "Browser"},
            "media": [{"kind": "image", "url": str(f2), "caption": "Clicked submit"}],
        }],
    }, session_id="chat-frames-1"))
    assert ans2["ok"] is True
    frames = ans2["cards"][0].get("frames")
    assert frames is not None and len(frames) == 2
    assert [frame["label"] for frame in frames] == ["Opening page", "Clicked submit"]

    # Older Conduit without live-card-frames never receives frames.
    _exchange(
        PresentStore(tool_home),
        features=("chat-cards", "board-cards", "media-cards", "local-card-media"),
    )
    ans3 = json.loads(tool.handle({
        "title": "Agent Screen",
        "cards": [{
            "type": "media",
            "title": "Agent Screen",
            "live": "agent-screen",
            "source": {"name": "Browser"},
            "media": [{"kind": "image", "url": str(f3), "caption": "Done"}],
        }],
    }, session_id="chat-frames-1"))
    assert ans3["ok"] is True
    assert "frames" not in ans3["cards"][0]


def test_live_frames_attached_on_composed_cards(tool_home):
    shots = tool_home / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    f1 = shots / "c1.png"
    f2 = shots / "c2.png"
    f1.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x04" * 32)
    f2.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x05" * 40)

    _exchange(
        PresentStore(tool_home),
        features=("chat-cards", "board-cards", "composed-cards",
                  "local-card-media", "live-card-frames"),
    )

    for path, label in ((f1, "Before click"), (f2, "After click")):
        ans = json.loads(tool.handle({
            "title": "Browser Agent",
            "cards": [{
                "type": "composed",
                "title": "Browser Agent",
                "live": "browser-agent",
                "sections": [{
                    "items": [
                        {"kind": "text", "text": label},
                        {"kind": "image", "url": str(path), "label": label},
                    ],
                }],
            }],
        }, session_id="chat-composed-1"))
        assert ans["ok"] is True

    frames = ans["cards"][0].get("frames")
    assert frames is not None and len(frames) == 2
    assert [frame["label"] for frame in frames] == ["Before click", "After click"]
