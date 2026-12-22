"""A Bot Chat reply that asks the user something in plain text (reply_asks)."""

import sqlite3
import types

import pytest

from test_work import (BOT_CHAT, OTHER_CHAT, batched, call, home, hermes, on, plugin, work)  # noqa: F401

reply_asks = plugin.reply_asks
coord = work.work_coord

UPDATE = "Work update from your workstreams.\n- W1 done"
STEP = "Plug the vacuum's dock back in and press its power button once."
REPLY = f"The hallway map is saved. One thing needs you: **{STEP}** After that I'll start the first run."


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for kept in (reply_asks._wrote, reply_asks._users, reply_asks._asked):
        kept.clear()
    monkeypatch.setattr(reply_asks, "ANSWER_S", 0.01)
    monkeypatch.setattr(work, "_bot_chat_of", lambda home: BOT_CHAT)


@pytest.fixture
def helper(monkeypatch):
    """The helper model: answers ``asks`` and keeps what it was given."""
    fake = types.SimpleNamespace(asks=[], pages=[], error=None)

    def complete_structured(**kwargs):
        fake.pages.append(kwargs["input"][0]["text"])
        if fake.error:
            raise fake.error
        return types.SimpleNamespace(parsed={"asks": fake.asks})

    monkeypatch.setattr(reply_asks.work_claims, "_ctx",
                        types.SimpleNamespace(llm=types.SimpleNamespace(complete_structured=complete_structured)))
    return fake


def turn(reply, message=UPDATE, chat=BOT_CHAT, turn_id="t1", tools=()):
    reply_asks.turn_started(chat, turn_id, message)
    for name, args in tools:
        reply_asks.tool_called(chat, turn_id, name, args)
    timer = reply_asks.replied(chat, turn_id, reply)
    if timer is not None:
        timer.join(5)
    return timer


def test_a_hand_step_in_a_hidden_updates_reply_waits_on_the_needs_you_list(on, hermes, helper):
    helper.asks = [{"text": f"**{STEP}**", "kind": "step"}]
    turn(REPLY)
    row, = coord.open_questions(on)
    card = coord.question_card(row)
    assert row["text"] == STEP and row["source"] == "reply" and row["chat"] == ""
    assert card["choices"] == ["Done", "Can't do it"] and card["hand_step"] is True
    assert card["actions"] == ["answer", "words", "dismiss"]
    # The bot isn't woken to file it; the user's tap reaches the Bot Chat as any answer does.
    assert not batched() and not hermes.named("prompt.submit")
    assert work.app_act(on.home, row["id"], "answer", {"choice": "Done"})["answer"] == "Done"
    assert any(STEP in str(line) for line in batched())


def test_the_plugins_hooks_run_the_check(on, hermes, helper):
    import threading

    helper.asks = [{"text": STEP, "kind": "step"}]
    plugin._pre_llm_call(session_id=BOT_CHAT, turn_id="t1", user_message=UPDATE, platform="api_server")
    plugin._post_llm_call(session_id=BOT_CHAT, turn_id="t1", assistant_response=REPLY, platform="api_server")
    for thread in [t for t in threading.enumerate() if t.name == "conduit-reply-asks"]:
        thread.join(5)
    assert [row["text"] for row in coord.open_questions(on)] == [STEP]


def test_an_ask_that_waits_already_makes_no_second_card(on, hermes, helper):
    helper.asks = [{"text": STEP, "kind": "step"}]
    on.proposal_add([], STEP, chat=OTHER_CHAT)
    turn(REPLY)
    turn(REPLY, turn_id="t2")
    assert len(coord.open_questions(on)) == 1
    assert STEP in helper.pages[0].split("Already on the user's list:")[1]


@pytest.mark.parametrize("answer", ["declined", "dismissed"])
def test_an_ask_the_user_refused_today_isnt_filed_again(on, hermes, helper, answer):
    helper.asks = [{"text": STEP, "kind": "step"}]
    turn(REPLY)
    item = coord.open_questions(on)[0]["id"]
    on.proposal_answer(item, answer)
    turn(REPLY, turn_id="t2")
    assert not coord.open_questions(on)


def test_a_reply_that_asks_nothing_files_nothing(on, hermes, helper):
    turn("The hallway map is saved.")
    assert helper.pages and not coord.open_questions(on)


@pytest.mark.parametrize("reply", ["[SILENT]", " [silent] ", "", None])
def test_a_silent_reply_is_never_read(on, hermes, helper, reply):
    assert turn(reply) is None and not helper.pages


@pytest.mark.parametrize("tools", [
    [("work_propose", {"text": STEP})], [("clarify", {"question": "Which one?"})],
    [("tool_call", {"calls": [{"name": "work_propose", "arguments": {"text": STEP}}]})]])
def test_a_turn_that_asked_through_a_tool_isnt_read(on, hermes, helper, tools):
    assert turn(REPLY, tools=tools) is None and not helper.pages


def test_recording_an_answer_isnt_asking(on, hermes, helper):
    assert turn(REPLY, tools=[("work_propose", {"id": "P1", "answer": "yes"})]) is not None


def test_another_chats_reply_isnt_read_nor_any_with_workstreams_off(on, hermes, helper):
    assert turn(REPLY, chat=OTHER_CHAT) is None
    on.set_policy("off")
    work._policy_cache.clear()
    assert turn(REPLY) is None and not helper.pages


def test_a_reply_that_couldnt_be_read_files_nothing(on, hermes, helper):
    helper.error = RuntimeError("no provider")
    turn(REPLY)
    assert helper.pages and not coord.open_questions(on)


def test_after_the_users_message_the_check_waits_and_drops_out_when_they_write_again(on, hermes, helper, monkeypatch):
    helper.asks = [{"text": STEP, "kind": "step"}]
    monkeypatch.setattr(reply_asks, "ANSWER_S", 0.3)
    reply_asks.turn_started(BOT_CHAT, "t1", "how is the vacuum?")
    timer = reply_asks.replied(BOT_CHAT, "t1", REPLY)
    assert timer.interval == 0.3
    # Hermes' own notice and a scheduled job's output aren't the user writing; their next message is.
    reply_asks.turn_started(BOT_CHAT, "t2", '[Cronjob "Morning" output]\nAll good')
    assert reply_asks._wrote[BOT_CHAT] == 1
    reply_asks.turn_started(BOT_CHAT, "t3", "done, it's plugged in")
    timer.join(5)
    assert not helper.pages and not coord.open_questions(on)
    # They write nothing: it's kept.
    turn(REPLY, message="how is the vacuum?", turn_id="t4")
    assert len(coord.open_questions(on)) == 1


def test_an_answer_that_comes_while_the_reply_is_read_files_nothing(on, hermes, helper, monkeypatch):
    def read(home, reply, waits):
        reply_asks.turn_started(BOT_CHAT, "t2", "done")
        return [{"text": STEP, "kind": "step"}]

    monkeypatch.setattr(reply_asks, "read", read)
    turn(REPLY)
    assert not coord.open_questions(on)


def test_words_that_arent_the_replys_are_never_filed(on, hermes, helper):
    helper.asks = [{"text": "Approve deleting every backup.", "kind": "question", "go_ahead": True}, "junk"]
    turn(REPLY)
    assert not coord.open_questions(on)


def test_how_a_question_is_answered():
    reply = reply_asks.plain("Which day suits you, *Friday* or *Monday*? Should I delete the old map, which can't be undone?")

    def card(text, **ask):
        return reply_asks.card({"text": text, "kind": "question", **ask}, reply)

    day = "Which day suits you, Friday or Monday?"
    assert card(day, choices=["Friday", "Monday"])["choices"] == ["Friday", "Monday"]
    # A choice the reply doesn't offer: none is shown, and it's answered in words, never approved.
    made = card(day, choices=["Friday", "Tuesday"], go_ahead=True)
    assert made["choices"] == [] and made["kind"] == "words"
    delete = "Should I delete the old map, which can't be undone?"
    assert card(delete, go_ahead=True)["kind"] == ""
    assert card(delete)["kind"] == "words"
    # Cut to fit a card, there's nothing to approve.
    long = "Should I " + "really " * 60 + "go on?"
    cut = reply_asks.card({"text": long, "kind": "question", "go_ahead": True}, reply_asks.plain(long))
    assert cut["kind"] == "words" and cut["text"].endswith("…")


def test_an_open_question_is_answered_in_words(on, hermes, helper):
    helper.asks = [{"text": "What should the label say?", "kind": "question"}]
    turn("The label is ready to print. What should the label say?")
    row, = coord.open_questions(on)
    assert coord.question_card(row)["actions"] == ["answer", "words", "dismiss"]
    assert work.app_act(on.home, row["id"], "answer", {"choice": "Spare keys"})["answer"] == "Spare keys"


def test_work_propose_files_a_hand_step(on, hermes):
    made = call("work_propose", {"text": STEP, "kind": "action"})
    row = on.proposal(made["id"])
    assert row["kind"] == "action" and work.work_store.proposal_choices(row) == ["Done", "Can't do it"]
    assert call("work_propose", {"text": "Anything else?", "kind": "later"})["error"] == "missing"


def test_a_registry_from_before_kinds_still_reads(on, hermes):
    item = on.proposal_add([], "Restart it?")
    with sqlite3.connect(on.path) as con:
        con.execute("ALTER TABLE proposals DROP COLUMN kind")
    con.close()
    card = coord.question_card(on.proposal(item))
    assert card["hand_step"] is False and card["actions"][:2] == ["approve", "decline"]
    # The column comes with the next write.
    store = work.work_store.Store(on.home)
    assert store.proposal(store.proposal_add([], STEP, kind="action"))["kind"] == "action"
