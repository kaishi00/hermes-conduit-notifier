"""'@pulse' typed in a chat, caught by the plugin (pulse_tag, hermes-conduit issue 4193)."""

import importlib
import json
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from test_pulse import ROOT, _load, store  # noqa: F401
from test_pulse_followup import CHAT, live  # noqa: F401 — the fixture

asks = _load("conduit_push.pulse_asks", ROOT / "pulse_asks.py")
tag = _load("conduit_push.pulse_tag", ROOT / "pulse_tag.py")
UTC = timezone.utc
NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC).timestamp()
FRIDAY_9 = datetime(2026, 12, 4, 9, 0, tzinfo=UTC).timestamp()


@pytest.fixture(autouse=True)
def no_turns(monkeypatch):
    monkeypatch.setattr(tag, "_turns", {})


def on(live):
    live.store.set("memory", True)
    live.store.set("followups", True)


def said(live, text):
    live.db.message("user", text, sid=CHAT, at=time.time() - 5)
    return text


def reader(**reply):
    calls = []

    def ask(instructions, text):
        calls.append(text)
        return reply, 7

    ask.calls = calls
    return ask


def finish(live, text="Sure.", turn="t1", draws=True, ask=None):
    return tag.finish(text, CHAT, turn, home=live.home, draws=lambda: draws, ask=ask, now=NOW, zone=UTC)


@pytest.mark.parametrize("message, found", [
    ("@pulse call Sam friday", True),
    ("Call Sam friday @Pulse", True),
    ("remind me, @pulse: the passport", True),
    ([{"type": "text", "text": "@pulse the passport"}, {"type": "image"}], True),
    ("mail me@pulse.example", False),
    ("ask @pulsefeed", False),
    ("the tag is `@pulse` in any chat", False),
    ("```\n@pulse call Sam\n```", False),
    ("> @pulse call Sam\nwhat did that do?", False),
    ("~/notes/@pulse.md", False),
    ("pulse me later", False),
    (None, False),
])
def test_the_tag_is_a_word_of_its_own_outside_code_and_quotes(message, found):
    assert tag.tagged(message) is found


def test_a_tagged_turn_is_told_to_add_it_and_an_untagged_one_forgets_the_last(monkeypatch):
    monkeypatch.setattr(tag, "_pulse_on", lambda: True)
    assert tag.start(CHAT, "t1", "@pulse call Sam friday") == tag.NOTE
    assert "conduit_pulse_add" in tag.NOTE
    assert tag.start(CHAT, "t2", "thanks") is None
    assert tag._turns == {}
    assert tag.start("", "t1", "@pulse call Sam") is None


def test_with_pulse_off_a_tagged_turn_isnt_told_to_call_the_tool_it_isnt_offered(monkeypatch):
    # notifier#1476: conduit_pulse_add is offered only while Pulse is on.
    monkeypatch.setattr(tag, "_pulse_on", lambda: False)
    note = tag.start(CHAT, "t1", "@pulse call Sam friday")
    assert note == tag.OFF_NOTE and "conduit_pulse_add" not in note
    assert CHAT in tag._turns, "the turn is kept, so its end still says Pulse is off"
    assert "don't say it yourself" in note, "the line is Conduit's, not the model's: it isn't told twice"


def test_a_pulse_read_that_fails_isnt_taken_for_pulse_off(monkeypatch):
    store = importlib.import_module(tag.__package__ + ".pulse_store")

    def busy(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "enabled_read_only", busy)
    assert tag.start(CHAT, "t1", "@pulse call Sam friday") == tag.NOTE
    asks_module = importlib.import_module(tag.__package__ + ".pulse_asks")
    assert asks_module.available() is True, "the note and the tool's offer read it the same way"


def test_the_models_add_ends_the_reply_with_its_line(live):
    on(live)
    tag.start(CHAT, "t1", said(live, "@pulse call Sam friday"))
    answer = json.loads(asks.handle({"what": "Call Sam", "when": "2026-12-04"}, session_id=CHAT, home=live.home,
                                    now=NOW, zone=UTC))
    assert answer["ok"] is True
    out = finish(live, "I'll bring it up Friday.", ask=reader(asks=True, what="never asked", when=""))
    assert out == f'I\'ll bring it up Friday.\n\n::conduit-pulse{{id="{answer["id"]}" at="{int(FRIDAY_9)}"}}'
    assert len(live.store.open_items("commitment")) == 1  # nothing added twice
    assert finish(live) is None  # one line a turn


def test_a_turn_that_adds_nothing_is_added_by_the_plugin_as_pulses_model_reads_it(live):
    on(live)
    tag.start(CHAT, "t1", said(live, "@pulse call Sam about the contract friday"))
    ask = reader(asks=True, what="Call Sam about the contract", when="2026-12-04")
    out = finish(live, "Okay!", ask=ask)
    [item] = live.store.open_items("commitment")
    assert out == f'Okay!\n\n::conduit-pulse{{id="{item["id"]}" at="{int(FRIDAY_9)}"}}'
    assert (item["text"], item["due"], item["asked"], item["chat_id"]) == \
        ("Call Sam about the contract", "2026-12-04", "chat", CHAT)
    assert item["evidence"] == "@pulse call Sam about the contract friday"
    assert "Thursday 2026-12-03 15:00" in ask.calls[0] and "@pulse call Sam" in ask.calls[0]
    assert live.store.followup(item["id"])["next_check_at"] == FRIDAY_9


def test_with_no_model_to_ask_the_message_goes_in_as_written_for_the_morning(live):
    on(live)
    tag.start(CHAT, "t1", said(live, "@pulse: call Sam about the contract"))

    def broken(instructions, text):
        raise RuntimeError("no model")

    out = finish(live, "", ask=broken)
    [item] = live.store.open_items("commitment")
    assert item["text"] == "call Sam about the contract" and item["due"] == "2026-12-04"
    assert out == f'::conduit-pulse{{id="{item["id"]}" at="{int(FRIDAY_9)}"}}'  # a reply with no words is the line


def test_a_time_read_wrong_falls_back_to_the_morning(live):
    on(live)
    tag.start(CHAT, "t1", said(live, "@pulse call Sam yesterday"))
    finish(live, ask=reader(asks=True, what="Call Sam", when="2026-12-01"))
    [item] = live.store.open_items("commitment")
    assert (item["text"], item["due"]) == ("Call Sam", "2026-12-04")


def test_a_day_too_far_off_is_refused_not_moved_to_the_morning(live):
    on(live)
    tag.start(CHAT, "t1", said(live, "@pulse renew passport 2028-01-01"))
    out = finish(live, ask=reader(asks=True, what="Renew passport", when="2028-01-01"))
    assert out == 'Sure.\n\n::conduit-pulse{error="too_far"}'
    assert live.store.open_items("commitment") == []


def test_a_message_that_only_talks_about_the_tag_adds_nothing(live):
    on(live)
    tag.start(CHAT, "t1", said(live, "what does @pulse do?"))
    assert finish(live, "It adds to Pulse.", ask=reader(asks=False, what="", when="")) is None
    assert live.store.open_items("commitment") == []
    tag.start(CHAT, "t2", said(live, "@pulse"))
    assert finish(live, "Yes?", turn="t2") is None
    assert live.store.open_items("commitment") == []


def test_a_refusal_says_why(live):
    on(live)
    live.store.set("enabled", False)
    tag.start(CHAT, "t1", said(live, "@pulse call Sam"))
    assert finish(live, "Hm.") == 'Hm.\n\n::conduit-pulse{error="pulse_off"}'
    assert live.store.open_items("commitment") == []
    # The tool's own refusal, with nothing added after it.
    live.store.set("enabled", True)
    live.store.set("memory", False)
    tag.start(CHAT, "t2", said(live, "@pulse call Sam"))
    asks.handle({"what": "Call Sam"}, session_id=CHAT, home=live.home, now=NOW, zone=UTC)
    assert finish(live, "It's off.", turn="t2") == 'It\'s off.\n\n::conduit-pulse{error="reminders_off"}'


def test_pulse_never_turned_on_leaves_no_file_behind(tmp_path):
    tag.start(CHAT, "t1", "@pulse call Sam")
    out = tag.finish("Hm.", CHAT, "t1", home=tmp_path, draws=lambda: False, now=NOW, zone=UTC)
    assert out == "Hm.\n\nNot added to Pulse: Pulse is off. You can turn it on in Conduit's Settings > Pulse."
    assert not (tmp_path / store.DB_NAME).exists()


def test_where_nothing_draws_the_line_only_the_plugins_own_add_says_so(live):
    on(live)
    # The model added it: its words say so.
    tag.start(CHAT, "t1", said(live, "@pulse call Sam friday"))
    asks.handle({"what": "Call Sam", "when": "2026-12-04"}, session_id=CHAT, home=live.home, now=NOW, zone=UTC)
    assert finish(live, "Friday it is.", draws=False) is None
    # The plugin added it: a sentence.
    tag.start(CHAT, "t2", said(live, "@pulse water the plants"))
    out = finish(live, "Okay.", turn="t2", draws=False)
    assert out == "Okay.\n\nAdded to Pulse: it comes up Friday 04 December, 09:00."


def test_the_tool_with_no_tag_gets_its_line_too(live):
    on(live)
    assert tag.start(CHAT, "t1", said(live, "Pulse, remind me to call Sam friday")) is None
    answer = json.loads(asks.handle({"what": "Call Sam", "when": "2026-12-04T17:30"}, session_id=CHAT,
                                    home=live.home, now=NOW, zone=UTC))
    at = int(datetime(2026, 12, 4, 17, 30, tzinfo=UTC).timestamp())
    assert finish(live, "Done.") == f'Done.\n\n::conduit-pulse{{id="{answer["id"]}" at="{at}"}}'


def test_two_adds_get_two_lines_and_another_turns_reply_waits(live):
    on(live)
    tag.start(CHAT, "t1", said(live, "@pulse call Sam friday, and water the plants"))
    first = json.loads(asks.handle({"what": "Call Sam", "when": "2026-12-04"}, session_id=CHAT, home=live.home,
                                   now=NOW, zone=UTC))
    second = json.loads(asks.handle({"what": "Water the plants"}, session_id=CHAT, home=live.home, now=NOW,
                                    zone=UTC))
    assert finish(live, "Old reply.", turn="t0") is None  # not this turn's
    out = finish(live, "Both added.")
    assert out.split("\n\n")[1:] == [f'::conduit-pulse{{id="{first["id"]}" at="{int(FRIDAY_9)}"}}',
                                    f'::conduit-pulse{{id="{second["id"]}" at="{int(FRIDAY_9)}"}}']


def test_a_line_the_model_wrote_out_itself_is_taken_out():
    copied = 'Added!\n\n::conduit-pulse{id="3" at="1"}\n\nAnything else?'
    assert tag.clean(copied) == "Added!\n\nAnything else?"
    fenced = 'The line is:\n```\n::conduit-pulse{id="3" at="1"}\n```'
    assert tag.clean(fenced) is None
    assert tag.clean("Plain.") is None
    assert tag.clean('It writes `::conduit-pulse{id="3" at="1"}` after it.') is None
    # Among a line's words Conduit reads it too (issue 1415); an example in a code span on that line stays.
    assert tag.clean('Added! ::conduit-pulse{id="3" at="1"} Anything else?') == "Added! Anything else?"
    assert tag.clean('Done. ::conduit-pulse{id="3" at="1"}\n\nMore.') == "Done.\n\nMore."
    assert tag.clean('Like `::conduit-pulse{error="past"}`: ::conduit-pulse{id="3" at="1"}') == \
        'Like `::conduit-pulse{error="past"}`:'
    assert tag.clean('a::conduit-pulse{id="3" at="1"}') is None
    # A span of two backticks is an example too, and only the line that lost a directive loses its end spaces.
    assert tag.clean('Write ``::conduit-pulse{error="past"}`` for a past time.') is None
    assert tag.clean('One  \ntwo ::conduit-pulse{id="3" at="1"}  \nthree  \nfour') == "One  \ntwo\nthree  \nfour"


def hooked(live, monkeypatch, draws=True):
    from test_desktop_boards import _plugin
    plugin = _plugin()
    from conduit_push import pulse as live_pulse, pulse_tag, room_identity
    monkeypatch.setattr(pulse_tag, "_turns", {})
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: live.home)
    monkeypatch.setattr(room_identity, "root_home", lambda home=None: live.home)
    monkeypatch.setattr(plugin, "_in_room_with_others", lambda session_id, platform=None: False)
    monkeypatch.setattr(plugin, "_is_child", lambda session_id: False)
    monkeypatch.setattr(plugin, "_automation_turn", lambda platform=None, session_id=None: False)
    monkeypatch.setattr(plugin.work_tool, "is_workstream", lambda session_id: False)
    monkeypatch.setattr(plugin.calls, "in_call", lambda: False)
    monkeypatch.setattr(plugin.PresentStore, "has_feature_everywhere",
                        lambda self, feature: draws and feature == "pulse-added")
    monkeypatch.setattr(plugin.turn_surface, "from_conduit", lambda session_id: True)
    monkeypatch.setattr(live_pulse, "tag_reader", lambda: None)
    return plugin, pulse_tag


def test_with_pulse_off_the_hooks_tell_the_turn_once_and_add_one_off_line(live, monkeypatch):
    # notifier#1476 review: the off note and the reply's line, end to end through the hooks.
    plugin, pulse_tag = hooked(live, monkeypatch)
    live.store.set("enabled", False)
    said(live, "@pulse water the plants")
    note = plugin._pulse_tag_note(CHAT, "t1", "@pulse water the plants", "tui")
    assert note == pulse_tag.OFF_NOTE and "conduit_pulse_add" not in note
    out = plugin._transform_llm_output(response_text="Your plants will be fine.", session_id=CHAT, model="m",
                                       platform="tui", turn_id="t1")
    assert out.startswith("Your plants will be fine.\n\n") and out.count("::conduit-pulse{") == 1
    assert 'error="pulse_off"' in out
    assert live.store.open_items("commitment") == []


def test_the_hooks_tell_the_turn_and_line_its_reply(live, monkeypatch):
    on(live)
    plugin, pulse_tag = hooked(live, monkeypatch)
    said(live, "@pulse water the plants")
    assert plugin._pulse_tag_note(CHAT, "t1", "@pulse water the plants", "tui") == pulse_tag.NOTE
    out = plugin._transform_llm_output(response_text="Will do.", session_id=CHAT, model="m", platform="tui",
                                       turn_id="t1")
    [item] = live.store.open_items("commitment")
    assert out.startswith("Will do.\n\n::conduit-pulse{id=\"%d\" at=" % item["id"])
    # The next reply is its own: nothing more, and a copied line is taken out.
    assert plugin._transform_llm_output(response_text="Plain.", session_id=CHAT, model="m", platform="tui") is None
    copied = plugin._transform_llm_output(response_text='Added!\n\n::conduit-pulse{id="9" at="1"}', session_id=CHAT,
                                          model="m", platform="tui")
    assert copied == "Added!"
    # A turn that said nothing still gets its line.
    plugin._pulse_tag_note(CHAT, "t3", "@pulse feed the cat", "tui")
    out = plugin._transform_llm_output(response_text="", session_id=CHAT, model="m", platform="tui", turn_id="t3")
    assert out.startswith("::conduit-pulse{id=")


def test_a_room_reply_loses_a_line_the_model_wrote_out(live, monkeypatch):
    """No line is added in a room, and a copied one is taken out there too (issue 1415)."""
    plugin, _ = hooked(live, monkeypatch)
    monkeypatch.setattr(plugin, "_in_room_with_others", lambda session_id, platform=None: True)
    out = plugin._transform_llm_output(response_text='Added!\n\n::conduit-pulse{id="9" at="1"}', session_id=CHAT,
                                       model="m", platform="tui")
    assert out == "Added!"
    assert plugin._transform_llm_output(response_text="Plain.", session_id=CHAT, model="m", platform="tui") is None


def test_a_workstreams_or_an_automations_message_is_never_read_for_the_tag(live, monkeypatch):
    plugin, pulse_tag = hooked(live, monkeypatch)
    monkeypatch.setattr(plugin.work_tool, "is_workstream", lambda session_id: True)
    assert plugin._pulse_tag_note(CHAT, "t1", "The user said: @pulse call Sam", "tui") is None
    monkeypatch.setattr(plugin.work_tool, "is_workstream", lambda session_id: False)
    monkeypatch.setattr(plugin, "_automation_turn", lambda platform=None, session_id=None: True)
    assert plugin._pulse_tag_note(CHAT, "t1", "@pulse call Sam", "cron") is None
    assert pulse_tag._turns == {}


def test_a_turn_no_conduit_sent_gets_the_sentence(live, monkeypatch):
    """Hermes' terminal or its own dashboard, with a Conduit that draws the line signed in."""
    on(live)
    plugin, _ = hooked(live, monkeypatch)
    monkeypatch.setattr(plugin.turn_surface, "from_conduit", lambda session_id: False)
    said(live, "@pulse water the plants")
    plugin._pulse_tag_note(CHAT, "t1", "@pulse water the plants", "tui")
    out = plugin._transform_llm_output(response_text="Will do.", session_id=CHAT, model="m", platform="tui",
                                       turn_id="t1")
    assert out.startswith("Will do.\n\nAdded to Pulse: it comes up ")


def test_only_a_turn_a_conduit_sent_counts_as_from_conduit():
    from conduit_push import turn_surface
    turn_surface.start_turn("s-conduit")
    assert turn_surface.from_conduit("s-conduit") is False
    turn_surface._keep_entry("s-conduit", None, conduit=True)   # a surface with no typed or spoken said
    assert turn_surface.from_conduit("s-conduit") is True and turn_surface.turn_entry("s-conduit") is None
    turn_surface.start_turn("s-conduit")                        # the next turn, from the terminal
    assert turn_surface.from_conduit("s-conduit") is False


def test_a_messaging_chat_gets_the_sentence(live, monkeypatch):
    on(live)
    plugin, _ = hooked(live, monkeypatch)
    monkeypatch.setattr(plugin.reply_sources, "is_messaging", lambda name: name == "telegram")
    said(live, "@pulse water the plants")
    plugin._pulse_tag_note(CHAT, "t1", "@pulse water the plants", "telegram")
    out = plugin._transform_llm_output(response_text="Will do.", session_id=CHAT, model="m", platform="telegram",
                                       turn_id="t1")
    assert out.startswith("Will do.\n\nAdded to Pulse: it comes up ")


def test_tag_read_accounts_tokens_and_falls_back_when_daily_and_reserve_budgets_are_spent(live):
    on(live)
    day = datetime.fromtimestamp(NOW, UTC).strftime("%Y-%m-%d")
    tag.start(CHAT, "t1", said(live, "@pulse call Sam friday"))
    ask = reader(asks=True, what="Call Sam", when="2026-12-04")
    assert finish(live, "Okay!", ask=ask) is not None
    assert live.store.get("memory_today") == {"day": day, "tokens": 7}
    assert live.store.get("reserve_today") is None

    # With memory_today spent, the tag read uses and accounts to reserve_today.
    mem_cap = live.store.get("memory_daily_tokens")
    live.store.set("memory_today", {"day": day, "tokens": mem_cap})
    tag.start(CHAT, "t2", said(live, "@pulse water the plants"))
    ask2 = reader(asks=True, what="Water the plants", when="")
    assert finish(live, "Okay!", turn="t2", ask=ask2) is not None
    assert len(ask2.calls) == 1
    assert live.store.get("memory_today") == {"day": day, "tokens": mem_cap + 7}
    assert live.store.get("reserve_today") == {"day": day, "tokens": 7}

    # With both memory_today and reserve_today spent, no LLM call is made and the raw message still lands.
    live.store.set("reserve_today", {"day": day, "tokens": live.store.get("reserve_daily_tokens")})
    tag.start(CHAT, "t3", said(live, "@pulse: buy milk"))
    ask3 = reader(asks=True, what="never called", when="")
    out = finish(live, "Okay!", turn="t3", ask=ask3)
    assert out is not None and ask3.calls == []
    assert any(item["text"] == "buy milk" for item in live.store.open_items("commitment"))
