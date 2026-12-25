"""Work attribution belongs at memory handoff, not on the queued Bot Chat turn (#1934)."""
from types import SimpleNamespace

import pytest

from test_work import BOT_CHAT, OTHER_CHAT, WORKER, call, hermes, home, on, plugin, start, work  # noqa: F401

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


# What Conduit puts in a workstream's own chat (#1957) ------------------------------

STEER = ("[OUT-OF-BAND USER MESSAGE — a direct message from the user, delivered once]\n", "\n[/OUT-OF-BAND USER MESSAGE]")
CONDUIT = {"id": "conduit:work", "name": "Conduit", "is_bot": True}
OURS = {"submission_id": "conduit-plugin-" + "a" * 32}
THEIRS = {"submission_id": "app-1"}


@pytest.fixture
def worker(on, hermes):
    """A workstream started and sent on by the bot, the way both really go out."""
    assert start()["ok"]
    brief = hermes.named("prompt.submit")[-1][1]["text"]
    assert call("work_send", {"ref": "W1", "text": "Check the cache too."})["ok"]
    note, = [params["text"] for _, params, _ in hermes.calls if "Check the cache too." in str(params.get("text"))]
    assert note.startswith("Furina, who coordinates this work, passes on:")
    return SimpleNamespace(brief=brief, note=note)


def row(text, kind=None, meta=None, role="user"):
    return {"role": role, "content": text, **({"display_kind": kind} if kind else {}), **({"display_metadata": meta} if meta else {})}


def steer(text):
    return row(text.join(STEER), "steer")


def turn(home, text, *, meta=OURS, before=(), after=(), author=None, session=WORKER, rows=None):
    rows = [*before, row(text, meta=meta), *after] if rows is None else rows
    kept = [dict(r) for r in rows]
    saved = handed(home, "sync_all", rows, session=session, text=text)
    assert rows == kept  # the chat's own rows stay as they are
    return saved


@pytest.mark.parametrize("text", ["brief", "note"])
@pytest.mark.parametrize("meta", [OURS, None, {"submission_ids": [OURS["submission_id"]]}])
def test_a_workstreams_brief_and_follow_up_are_conduits(worker, home, text, meta):
    text = getattr(worker, text)
    saved, rows, author = turn(home, text, meta=meta)
    assert (saved, author) == (text, CONDUIT) and rows[0]["content"] == text


def test_every_kind_conduit_sends_a_workstream_is_known(on, home, worker):
    from test_work_coord import coord
    ask = dict(ref="A1", asker="Furina", bot="Nahida", text="Both pass.", answer="Both pass.")
    texts = {"answer": work.ANSWER_INTO_WORK.format(**ask), "screen": work.SCREEN_FREE, "send": work.FOLLOW_UP.format(bot="Furina", text="Go on.")}
    notes = [("answer", work.NOTE_INTO_WORK.format(**ask)), *texts.items(),
             *(("continue", text.format(done="")) for text in (work.CONTINUE, work.WAITED))]
    for kind, text in notes:
        on.outbox_add("W1", kind, WORKER, text)
        assert turn(home, text)[2] == CONDUIT, text[:40]
    on.event_add("W1", "inform", "worker", "The build moved.")
    assert turn(home, coord.PEER_FACT + "The build moved.")[2] == CONDUIT
    assert memory.PEER_FACT == coord.PEER_FACT and memory._NOTED.pattern == coord._NOTED.pattern and memory._ATTACHED == coord._ATTACHED
    assert set(memory.WORKER_KINDS) == set(coord._OURS)


def test_what_the_user_writes_in_a_workstream_stays_theirs(on, worker, home):
    assert turn(home, "Ship it today", meta=THEIRS)[::2] == ("Ship it today", None)
    # A note of the bot's they pasted, alone or with a question: Hermes kept who sent it.
    for text in (worker.note, f"{worker.note}\n\nWhy the cache?"):
        assert turn(home, text, meta=THEIRS)[::2] == (text, None)
    # Quoted inside a line, changed, or from another chat.
    for text in (f'Why "{worker.note}"?', worker.note + " And more"):
        assert turn(home, text, meta=None)[::2] == (text, None)
    assert turn(home, worker.note, session=OTHER_CHAT)[2] is None
    # What they typed in the app goes in through the plugin, and is theirs.
    on.outbox_add("W1", "user_send", WORKER, "Use the blue one")
    assert turn(home, "Use the blue one")[::2] == ("Use the blue one", None)
    on.outbox_add("W1", "user_send", WORKER, worker.note)
    assert turn(home, worker.note)[2] is None


def test_a_reply_sent_with_the_brief_it_never_had_keeps_the_reply(worker, home):
    saved, rows, author = turn(home, f"{worker.brief}\n\nThe user adds, from Conduit:\nStart with Safari")
    assert saved == rows[0]["content"] == "The user adds, from Conduit:\nStart with Safari" and author is None


def test_messages_hermes_ran_as_one_keep_only_the_users(worker, home):
    ids = {"submission_ids": [OURS["submission_id"], "app-1"]}
    for text in (f"{worker.note}\n\nSafari first", f"Safari first\n\n{worker.note}"):
        saved, rows, author = turn(home, text, meta=ids)
        assert saved == "Safari first" and author is None and [r["content"] for r in rows] == [saved]


@pytest.mark.parametrize("added", ["\n\n--- Attached Context ---\n\nfile a.md", "\n\n--- Context Warnings ---\n- a.md not found"])
def test_what_hermes_adds_to_a_follow_up_is_not_the_users(worker, home, added):
    assert turn(home, worker.note + added)[2] == CONDUIT
    assert turn(home, "[System note: Your previous turn was interrupted.]\n\n" + worker.note)[2] == CONDUIT


def test_a_follow_up_added_to_a_running_turn(worker, home):
    # To the user's turn: their words stay theirs, and the note is left out of the transcript.
    saved, rows, author = turn(home, "Look at Safari", meta=THEIRS, after=[row("On it", role="assistant"), steer(worker.note)])
    assert (saved, author) == ("Look at Safari", None) and [r["content"] for r in rows] == ["Look at Safari", "On it"]
    # To the bot's: all Conduit's.
    assert turn(home, worker.brief, after=[steer(worker.note)])[::2] == (worker.brief, CONDUIT)
    # To the bot's, with the user's own beside it, in one row or two: only theirs.
    for after in ([steer(f"{worker.note}\nNo, Firefox")], [steer(f"No, Firefox\n{worker.note}")],
                  [steer(worker.note), steer("No, Firefox")]):
        saved, rows, author = turn(home, worker.brief, after=after)
        assert saved == "No, Firefox" and author is None  # the wrapper is for the model, and stays on the row
        assert [r["content"] for r in rows] == [saved.join(STEER)]


def test_a_turn_condensed_on_the_way_is_still_known(worker, home):
    summary = row("[CONTEXT COMPACTION] What was done so far.")
    assert turn(home, worker.brief, rows=[summary])[::2] == (worker.brief, CONDUIT)
    assert turn(home, worker.brief, rows=[])[2] == CONDUIT
    assert turn(home, worker.brief, rows=[summary, steer("No, Firefox")])[::2] == ("No, Firefox", None)
    # The user's own pasted note, its row kept in another form.
    assert turn(home, worker.note, rows=[row(worker.note + " ", meta=THEIRS)])[2] is None


@pytest.mark.parametrize("method", ["sync_all", "on_session_end", "on_pre_compress"])
def test_earlier_briefs_and_follow_ups_stay_out_of_the_history(worker, home, method):
    rows = [row(worker.brief), row("Found it", role="assistant"), steer(worker.note), row("Cache too", role="assistant"),
            row(f"{worker.note}\n\nWhy?", meta=THEIRS), row("And Monday?", meta=THEIRS)]
    found = handed(home, method, rows, session=WORKER)
    found = found[1] if method == "sync_all" else found
    assert [r["content"] for r in found] == ["Found it", "Cache too", f"{worker.note}\n\nWhy?", "And Monday?"]


def test_a_workstreams_brief_follows_its_chat_through_compactions(worker, home, monkeypatch):
    monkeypatch.setattr(memory, "compaction_ancestors", lambda session_id, home=None: [WORKER] if session_id == OTHER_CHAT else [])
    assert turn(home, worker.brief, session=OTHER_CHAT)[2] == CONDUIT


def test_an_author_hermes_names_and_an_older_store_are_left_alone(wake, on, worker, home):
    bot = {"is_bot": True, "name": "Other"}
    manager = SimpleNamespace()
    memory._initialize_all(lambda *a, **kw: None)(manager, session_id=WORKER, hermes_home=home)
    assert memory._sync_all(lambda self, text, reply, *, session_id, messages, turn_author=None: turn_author)(
        manager, worker.brief, "Noted", session_id=WORKER, messages=[row(worker.brief)], turn_author=bot) == bot
    report = wake(("work", "- Try Sunday"))
    with on._db() as con:
        con.execute("DROP TABLE events")
    assert turn(home, worker.brief)[2] is None
    assert sync(home, report)[2] == CONDUIT  # the Bot Chat's own updates don't need it


def attached(icon, body, fence=""):
    size = (len(body.encode()) + 3) // 4
    return f"{icon} @x:a ({size} tokens)\n" + (f"```{fence}\n{body}\n```" if fence else body)


FILE = attached("\U0001F4C4", "# Title\n\n```\ncode\n```\n\nText", "markdown")
PAGE = attached("\U0001F310", "# A page\n\nWith Größe — and more.\n\n{\n}")
ATTACHED = "\n\n--- Context Warnings ---\n- @file:b.md: file not found\n\n--- Attached Context ---\n\n" + FILE


@pytest.mark.parametrize("meta", [None, {"submission_ids": [OURS["submission_id"], "app-1"]}])
def test_a_correction_after_a_notes_files_is_kept(worker, home, meta):
    saved, rows, author = turn(home, worker.note + ATTACHED + "\n\nUse Firefox", meta=meta)
    assert saved == rows[0]["content"] == "Use Firefox" and author is None
    # A web page and a folder have no fence, only their length.
    for files in (PAGE, attached("\U0001F4C1", "src/\n  main.py"), f"{PAGE}\n\n{FILE}"):
        files = "\n\n--- Attached Context ---\n\n" + files
        assert turn(home, worker.note + files + "\n\nok", meta=meta)[::2] == ("ok", None)
        assert turn(home, worker.note + files + "\nUse Firefox", meta=meta)[::2] == ("Use Firefox", None)
        assert turn(home, worker.note + files, meta=meta)[2] == CONDUIT
    # Nothing of theirs after them: all Conduit's. Files that don't add up: only theirs could be lost, so all stays.
    assert turn(home, worker.note + ATTACHED, meta=meta)[2] == CONDUIT
    listing = "\n\n--- Attached Context ---\n\n\U0001F4C1 @folder:src (99 tokens)\nmain.py\n\nUse Firefox"
    saved, _, author = turn(home, worker.note + listing, meta=meta)
    assert saved.endswith("Use Firefox") and "passes on" not in saved and author is None
    # All of it Conduit's by its id: whatever the files hold.
    assert turn(home, worker.note + listing)[2] == CONDUIT


def test_a_fact_passed_on_is_known_after_the_ledger_forgets_it(on, home, worker):
    on.event_add("W1", "inform", "worker", "An older fact.")
    assert turn(home, memory.PEER_FACT + "An older fact.")[2] == CONDUIT
    on.outbox_add("W1", "peer", WORKER, memory.PEER_FACT + "W2: The build moved.")
    with on._db() as con:
        con.execute("DELETE FROM events")
    assert turn(home, memory.PEER_FACT + "W2: The build moved.")[2] == CONDUIT


def test_a_brief_is_known_however_much_was_sent_since(on, worker, home, monkeypatch):
    monkeypatch.setattr(memory, "MAX_WAKES", 5)
    for n in range(12):
        on.outbox_add("W1", "send", WORKER, work.FOLLOW_UP.format(bot="Furina", text=f"Step {n}"))
    assert turn(home, worker.brief)[2] == CONDUIT


def test_a_work_update_whose_turn_was_condensed_is_still_conduits(wake, home):
    report = wake(("work", "- Try Sunday"))
    summary = row("[CONTEXT COMPACTION] What was done so far.")
    for rows in ([summary], [], [summary, row("Fly Saturday", meta=THEIRS)]):
        assert turn(home, report, rows=rows, session=BOT_CHAT)[2] == CONDUIT
    # Pasted by the user, shown, or its row kept in another form.
    assert turn(home, report, meta=THEIRS, session=BOT_CHAT)[2] is None
    assert turn(home, report, rows=[row(report + " ", meta=THEIRS)], session=BOT_CHAT)[2] is None


def test_an_older_message_of_the_users_says_nothing_of_a_condensed_brief(worker, home):
    assert turn(home, worker.brief, rows=[row("Look at Safari", meta=THEIRS)])[2] == CONDUIT


def test_a_steer_without_words_breaks_nothing(worker, home):
    odd = [{"role": "user", "display_kind": "steer", "content": [{"type": "text", "text": "x"}]}, steer("No, Firefox")]
    assert turn(home, worker.brief, after=odd)[0] == "No, Firefox"
