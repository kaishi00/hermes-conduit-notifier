"""Work attribution belongs at memory handoff, not on the queued Bot Chat turn (#1934)."""
from types import SimpleNamespace

import pytest

from test_work import BOT_CHAT, OTHER_CHAT, hermes, home, on, plugin, work  # noqa: F401

memory = plugin.room_memory


@pytest.fixture
def wake(on, hermes, monkeypatch):
    monkeypatch.setattr(work, "WAKE_BATCH_S", 60)

    def send(*lines):
        for kind, text in lines:
            work._queue_wake(on.home, BOT_CHAT, text, kind=kind)
        work.flush_wakes()
        _, params, _ = hermes.named("prompt.submit")[-1]
        assert params["display_kind"] == "hidden" and params["queued"] is True
        assert "turn_author" not in params  # no hop on Hermes' bot chain
        return params["text"]
    return send


def sync(home, text, *, session=BOT_CHAT, kind="hidden", author=None, more=(), switch=None):
    def receive(self, user_content, assistant_content, *, session_id, messages, turn_author=None):
        return user_content, messages, turn_author

    manager = SimpleNamespace()
    memory._initialize_all(lambda *a, **kw: None)(manager, session_id=session, hermes_home=home)
    if switch:
        memory._on_session_switch(lambda *a, **kw: None)(manager, OTHER_CHAT, reason=switch)
        session = OTHER_CHAT
    rows = [{"role": "user", "content": text, "display_kind": kind, "api_content": text + " context"}, *more]
    result = memory._sync_all(receive)(manager, text, "Noted", session_id=session,
                                       messages=rows, turn_author=author)
    assert rows[0]["content"] == text and rows[0]["api_content"] == text + " context"
    return result


@pytest.mark.parametrize("kind", ["work", "tell", "ask", "check"])
def test_only_memory_sees_the_work_author(wake, home, kind):
    text = wake((kind, "- Try Sunday"))
    saved, rows, author = sync(home, text, author={"name": "Owner", "is_bot": False})
    assert saved == text and rows[0]["content"] == text
    assert author == {"id": "conduit:work", "name": "Conduit", "is_bot": True}


@pytest.mark.parametrize("extra", [(), (("tell", "- I suggest Monday"), ("work", "- Sunday instead"))])
def test_only_the_card_answer_goes_to_memory_as_the_users(wake, home, extra):
    answer = "- The user picked Friday"
    text = wake(("answer", answer), *extra)
    owner = {"name": "Owner", "is_bot": False}
    saved, rows, author = sync(home, text, author=owner)
    assert author == owner and answer in saved
    assert saved == rows[0]["content"] and "api_content" not in rows[0]
    assert all(line in text and line not in saved for _, line in extra)


def test_the_new_way_of_working_keeps_only_the_users_answer(wake, home):
    work.work_passive.pick(home, "on")
    text = wake(("answer", "- The user picked Friday"), ("work", "- Try Sunday"))
    assert "Check current scope" in text  # the new way's own words after the answer
    saved, _, author = sync(home, text)
    assert author is None and "picked Friday" in saved and "Sunday" not in saved and "Check current scope" not in saved


@pytest.mark.parametrize("kind", ["work", "tell", "ask", "check"])
def test_the_new_way_of_working_names_conduit_for_a_report_alone(wake, home, kind):
    work.work_passive.pick(home, "on")
    text = wake((kind, "- Try Monday"))
    saved, _, author = sync(home, text)
    assert saved == text and "Try Monday" in text and author["is_bot"]


def test_no_guess_from_hidden_kind_or_text_alone(wake, home, tmp_path):
    text = wake(("work", "- Try Sunday"))
    assert sync(home, text, kind=None)[2] is None
    assert sync(home, text, session=OTHER_CHAT)[2] is None
    assert sync(tmp_path, text)[2] is None
    assert sync(home, text + "?")[2] is None
    assert sync(home, "A request from a voice call")[2] is None
    bot = {"is_bot": True, "name": "Other"}
    assert sync(home, text, author=bot)[2] == bot


def test_a_later_human_steer_does_not_get_a_bot_label(wake, home):
    text = wake(("work", "- Try Sunday"))
    steer = {"role": "user", "content": "No, Friday", "display_kind": "steer"}
    saved, rows, author = sync(home, text, more=[steer])
    assert rows == [steer] and author is None and saved == steer["content"]


def test_wake_follows_compression_but_not_a_new_chat(wake, home):
    text = wake(("work", "- Try Sunday"))
    assert sync(home, text, switch="compression")[2]["is_bot"]
    assert sync(home, text, switch="new")[2] is None


def test_a_timeout_can_still_have_queued_the_wake(wake, on, home):
    text = wake(("work", "- Try Sunday"))
    on.outbox_done(on.outbox_rows("", "wake")[-1]["id"], "refused")
    assert sync(home, text)[2]["is_bot"]


def test_no_receipt_or_unknown_boundary_does_not_invent_an_author(on, home):
    text = "Work update from another bot"
    on.outbox_add("", "wake", BOT_CHAT, text)  # a legacy row
    assert sync(home, text)[2] is None
    on.outbox_add("", "wake", BOT_CHAT, text, wake_answer_chars=0)  # still awaiting ack
    assert sync(home, text)[2]["is_bot"]


def test_card_with_check_and_two_steers_keeps_their_order(wake, home):
    text = wake(("answer", "- Picked Friday"), ("check", "- Check Monday"))
    more = [{"role": "user", "content": word, "display_kind": "steer"} for word in ("First", "Second")]
    saved, rows, author = sync(home, text, more=more)
    assert author is None and "Picked Friday" in saved and saved.endswith("First\nSecond")
    assert "Check Monday" not in saved and "Check Monday" not in str(rows)
    assert rows[1:] == more


def test_an_older_manager_gets_no_new_keyword(wake, home):
    text = wake(("work", "- Try Sunday"))
    manager = SimpleNamespace()
    memory._initialize_all(lambda *a, **kw: None)(manager, session_id=BOT_CHAT, hermes_home=home)

    def legacy(self, *, session_id, user_content, messages):
        return user_content

    rows = [{"role": "user", "content": text, "display_kind": "hidden"}]
    assert memory._sync_all(legacy)(manager, session_id=BOT_CHAT, user_content=text, messages=rows) == text


def handed(home, method, rows, *, session=BOT_CHAT, text="And Monday?"):
    """What a provider is handed of ``rows``, by the call that passes them."""
    manager = SimpleNamespace()
    memory._initialize_all(lambda *a, **kw: None)(manager, session_id=session, hermes_home=home)
    if method == "sync_all":
        return memory._sync_all(lambda self, user, reply, *, session_id, messages, turn_author=None: (
            user, messages, turn_author))(manager, text, "Noted", session_id=session, messages=rows)
    return getattr(memory, f"_{method}")(lambda self, messages: messages)(manager, rows)


@pytest.mark.parametrize("method", ["sync_all", "on_session_end", "on_pre_compress"])
def test_an_earlier_report_stays_out_of_the_chats_history(wake, on, home, method):
    report = wake(("work", "- Try Sunday"))
    answer = "Work update from a card.\n- The user picked Friday"
    card = answer + "\n\n- Saturday is full"
    on.outbox_add("", "wake", BOT_CHAT, card, wake_answer_chars=len(answer))
    rows = [{"role": "user", "content": report, "display_kind": "hidden", "api_content": report},
            {"role": "assistant", "content": "It suggests Sunday"},
            {"role": "user", "content": card, "display_kind": "hidden", "api_content": card},
            {"role": "assistant", "content": "Friday it is"},
            {"role": "user", "content": "And Monday?"}]
    found = handed(home, method, rows)
    if method == "sync_all":
        user, found, author = found
        assert user == "And Monday?" and author is None
    said = [row["content"] for row in found if row["role"] == "user"]
    assert len(said) == 2 and "picked Friday" in said[0] and said[1] == "And Monday?"
    assert "Try Sunday" not in str(found) and "Saturday is full" not in str(found)
    assert [row["content"] for row in found if row["role"] == "assistant"] == ["It suggests Sunday", "Friday it is"]
    assert rows[0]["content"] == report and rows[2]["api_content"] == card  # the chat's own rows stay


def test_a_report_hermes_joined_with_the_users_message_leaves_their_words(wake, on, home):
    report, other = wake(("work", "- Try Sunday")), "Work update from your workstreams.\n- Room 4 is free"
    on.outbox_add("", "wake", BOT_CHAT, other, wake_answer_chars=0)
    for text in (f"{report}\n\nBook it", f"Book it\n\n{report}", f"{report}\n\nBook it\n\n{other}",
                 f"[User message]\n{report}\n\nBook it\n\n[Internal notification, not user input]\nproc done"):
        saved, rows, author = sync(home, text, kind=None)
        assert saved == "Book it" and author is None
        assert [row["content"] for row in rows] == ["Book it"] and "api_content" not in rows[0]
    # two reports joined are Conduit's alone
    assert sync(home, f"{report}\n\n{other}")[2]["is_bot"]
    # words that only quote one, inside a line of their own, are the user's
    quoted = f"Why did you say {report}?"
    assert sync(home, quoted, kind=None)[0] == quoted


def test_a_report_sent_to_the_id_a_compaction_left_is_still_conduits(wake, home, monkeypatch):
    text = wake(("work", "- Try Sunday"))
    monkeypatch.setattr(memory, "compaction_ancestors",
                        lambda session_id, home=None: [BOT_CHAT] if session_id == OTHER_CHAT else [])
    assert sync(home, text, session=OTHER_CHAT)[2]["is_bot"]
