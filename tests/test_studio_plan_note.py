"""A film's chat in Conduit Studio is told what goes on the Plan's pages, and
nudged every few messages it writes none (studio_plan_note)."""
import importlib
import json
import pathlib

import pytest
from test_turn_surface import plugin  # noqa: F401

note_mod = importlib.import_module("conduit_push.studio_plan_note")

FILM = "a1b2c3d4e5"
CHAT = "20261215_190000_abcd"


@pytest.fixture(autouse=True)
def plain_root(monkeypatch):
    import sys

    if "hermes_constants" in sys.modules:
        monkeypatch.delattr(sys.modules["hermes_constants"], "get_default_hermes_root", raising=False)


def _film(home, agents, pages=(), film=FILM, title="Moon Song"):
    folder = home / "conduit-studio" / "films" / film
    folder.mkdir(parents=True, exist_ok=True)
    view = {"title": title, "agents": agents,
            "pages": [{"name": name, "text": text, "edited": 1, "versions": []} for name, text in pages]}
    (folder / "film.json").write_text(json.dumps({"id": film, "title": title, "computer": "pc", "updated": 1,
                                                  "view": view}), encoding="utf-8")


def _bot(chat=CHAT, profile="nahida", name="", state="idle"):
    return {"id": "a1", "name": "Nahida", "kind": "hermes", "chat": chat, "chatName": name, "profile": profile,
            "state": state}


def _page_call(page="Script"):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "function": {"name": "conduit_studio",
                                  "arguments": json.dumps({"action": "page", "page": page, "text": "# Script"})}}]}


def _done(call_id="c1", ok=True):
    return {"role": "tool", "tool_call_id": call_id, "content": json.dumps({"ok": ok, "page": "Script"})}


def _user(text="what about the ending?"):
    return {"role": "user", "content": text}


def no_title(_session):
    raise AssertionError("the title is read only when a film could match by it")


def test_a_chat_that_is_no_films_gets_nothing(tmp_path):
    assert note_mod.note(tmp_path, CHAT, "nahida", [], no_title) is None
    _film(tmp_path, [_bot(chat="another")])
    assert note_mod.note(tmp_path, CHAT, "nahida", [], no_title) is None


def test_another_profiles_bot_in_the_same_chat_id_gets_nothing(tmp_path):
    _film(tmp_path, [_bot(profile="furina")])
    assert note_mod.note(tmp_path, CHAT, "nahida", [], no_title) is None


def test_a_gone_agent_or_a_claude_code_agent_is_no_film_chat(tmp_path):
    _film(tmp_path, [_bot(state="gone"), {"kind": "claude-code", "chat": CHAT}])
    assert note_mod.note(tmp_path, CHAT, "nahida", [], no_title) is None


def test_the_films_chat_is_told_what_goes_on_each_page(tmp_path):
    _film(tmp_path, [_bot()])
    text = note_mod.note(tmp_path, CHAT, "nahida", [_user()], no_title)
    assert text.startswith("[Conduit Studio's Plan for “Moon Song”")
    for page in ("Start here", "Script", "Characters and look", "Decisions"):
        assert page in text
    assert "conduit_studio" in text and "same turn" in text
    # the second message: no nudge yet
    assert "messages in this chat" not in text


def test_the_guidance_is_told_once_while_the_chat_holds_it(tmp_path):
    _film(tmp_path, [_bot()])
    told = plugin.standing_notes.told_by(["hi\n\n" + note_mod.guidance("Moon Song")])
    assert note_mod.note(tmp_path, CHAT, "nahida", [_user()], no_title, told=told) is None


def test_every_third_message_without_a_page_is_nudged_naming_the_unwritten_pages(tmp_path):
    _film(tmp_path, [_bot()], pages=[("Start here", "# Moon Song"), ("Script", "")])
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    # as Hermes hands it: the history ends with this turn's own message
    ok = {"role": "assistant", "content": "ok"}
    history = [_user(), ok, _user(), ok, _user("and the title?")]
    text = note_mod.note(tmp_path, CHAT, "nahida", history, no_title, told=told, user_message="and the title?")
    assert text.startswith("[Conduit Studio's Plan: the user has sent 3 messages")
    # an empty page counts as unwritten
    assert "Script, Characters and look and Decisions are not written yet." in text
    assert note_mod.note(tmp_path, CHAT, "nahida", history + [_user()], no_title, told=told) is None
    six = history + [_user(), _user(), _user()]
    assert "the user has sent 6 messages" in note_mod.note(tmp_path, CHAT, "nahida", six, no_title, told=told)


def test_a_page_written_starts_the_count_again(tmp_path):
    _film(tmp_path, [_bot()], pages=[(p, "x") for p in note_mod.STARTERS])
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    history = [_user(), _user(), _page_call(), _done(), _user()]
    assert note_mod.messages_since_page(history) == 1
    assert note_mod.note(tmp_path, CHAT, "nahida", history, no_title, told=told) is None
    history += [_user(), _user()]
    text = note_mod.note(tmp_path, CHAT, "nahida", history, no_title, told=told)
    assert "sent 3 messages" in text and "not written" not in text


def test_a_page_written_with_raw_line_breaks_counts(tmp_path):
    # As Hermes reads a call's arguments (notifier #1848).
    call = {"role": "assistant", "tool_calls": [{"id": "c1", "function": {
        "name": "conduit_studio", "arguments": '{"action": "page", "page": "Script", "text": "# One\n\tTwo"}'}}]}
    assert note_mod.messages_since_page([_user(), _user(), call, _done(), _user()]) == 1


def test_a_call_nested_too_deep_is_no_page(tmp_path):
    call = {"role": "assistant", "tool_calls": [{"id": "c1", "function": {
        "name": "conduit_studio", "arguments": "[" * 100_000}}]}
    assert note_mod.messages_since_page([_user(), call, _done(), _user()]) == 2


def test_reading_a_page_is_no_write(tmp_path):
    read = {"role": "assistant", "tool_calls": [{"function": {"name": "conduit_studio",
                                                              "arguments": {"action": "page", "page": "Script"}}}]}
    assert note_mod.messages_since_page([_user(), read, _user()]) == 2
    assert note_mod.messages_since_page([_user(), "junk", None, {"role": "assistant", "tool_calls": [None]}]) == 1


def test_a_compacted_chat_is_found_by_the_title_studio_gave_it(tmp_path):
    _film(tmp_path, [_bot(chat="older-session", name="Moon Song · Studio")])
    assert note_mod.note(tmp_path, CHAT, "nahida", [], lambda s: "Moon Song · Studio") is not None
    assert note_mod.note(tmp_path, CHAT, "nahida", [], lambda s: "Something else") is None


def test_the_hook_tells_a_films_chat_and_never_breaks_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(note_mod, "note", lambda *a, **k: "[Conduit Studio's Plan: x]")
    assert plugin._studio_plan_note(CHAT, [], plugin.standing_notes.never_told) == "[Conduit Studio's Plan: x]"

    def broken(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(note_mod, "note", broken)
    assert plugin._studio_plan_note(CHAT, [], plugin.standing_notes.never_told) is None


def test_a_failed_page_write_is_no_write():
    call = _page_call()
    assert note_mod.messages_since_page([_user(), _user(), call, _done(ok=False), _user()]) == 3
    assert note_mod.messages_since_page([_user(), _user(), call, _done(), _user()]) == 1
    # an interrupted turn's call has no result; one Hermes failed in plain text isn't the tool's answer
    assert note_mod.messages_since_page([_user(), _user(), call, _user()]) == 3
    plain = {"role": "tool", "tool_call_id": "c1", "content": "Error: tool timed out"}
    assert note_mod.messages_since_page([_user(), _user(), call, plain, _user()]) == 3


def test_this_turns_message_counts_once_whether_or_not_the_history_holds_it(tmp_path):
    _film(tmp_path, [_bot()], pages=[(p, "x") for p in note_mod.STARTERS])
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    two = [_user("a"), _user("b")]
    assert "sent 3 messages" in note_mod.note(tmp_path, CHAT, "nahida", two, no_title, told=told, user_message="c")
    assert note_mod.note(tmp_path, CHAT, "nahida", two, no_title, told=told, user_message="b") is None


def test_a_long_chat_keeps_the_cadence():
    long = [m for _ in range(300) for m in (_user(), {"role": "assistant", "content": "ok"})]
    assert note_mod.messages_since_page(long) == 300


def test_lock_files_beside_the_films_never_crowd_them_out(tmp_path, monkeypatch):
    films = tmp_path / "conduit-studio" / "films"
    films.mkdir(parents=True)
    for i in range(5):
        (films / f".{i:010d}.lock").write_text("", encoding="utf-8")
    # an id-shaped folder with no record doesn't take a film's place either
    (films / "aaaaaaaaaa").mkdir()
    _film(tmp_path, [_bot()], film="zzzzzzzzzz")
    monkeypatch.setattr(note_mod, "MAX_FILMS", 1)
    assert note_mod.film_of(tmp_path, CHAT, "nahida", no_title) is not None


def _hidden(text="[Conduit Studio] This is your chat for the film"):
    return {"role": "user", "content": text, "display_kind": "hidden"}


def test_studios_hidden_handoff_and_pokes_are_not_the_users_messages(tmp_path):
    _film(tmp_path, [_bot()], pages=[(p, "x") for p in note_mod.STARTERS])
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    assert note_mod.messages_since_page([_hidden(), _user("a"), _hidden("[Conduit Studio] a note"), _user("b")]) == 2
    two = [_hidden(), _user("a"), _user("b")]
    assert note_mod.note(tmp_path, CHAT, "nahida", two, no_title, told=told, user_message="b") is None
    three = two + [_user("c")]
    assert "sent 3 messages" in note_mod.note(tmp_path, CHAT, "nahida", three, no_title, told=told, user_message="c")
    # a poke turn after that isn't the user talking: no nudge on it
    poke = three + [{"role": "assistant", "content": "ok"}, _hidden("[Conduit Studio] a note")]
    assert note_mod.note(tmp_path, CHAT, "nahida", poke, no_title, told=told,
                         user_message="[Conduit Studio] a note") is None


def test_a_message_with_a_picture_is_this_turns_own(tmp_path):
    _film(tmp_path, [_bot()], pages=[(p, "x") for p in note_mod.STARTERS])
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    picture = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:,"}},
                                           {"type": "text", "text": "like this"}]}
    three = [_user("a"), _user("b"), picture]
    assert "sent 3 messages" in note_mod.note(tmp_path, CHAT, "nahida", three, no_title, told=told,
                                              user_message="like this")


def test_studios_note_steered_into_a_running_turn_is_not_the_users_but_their_own_steer_is():
    studio = {"role": "user", "display_kind": "steer", "content": 'Conduit Studio: Eric left a note on shot 3 in "Moon Song"'}
    theirs = {"role": "user", "display_kind": "steer", "content": "make it shorter"}
    assert note_mod.messages_since_page([_user("a"), studio, theirs]) == 2


def test_studios_note_is_found_inside_the_out_of_band_wrapper_hermes_saves_a_steer_in():
    wrapped = {"role": "user", "display_kind": "steer", "content":
               "[OUT-OF-BAND USER MESSAGE — sent while you were working]\n"
               'Conduit Studio: Eric left a note on shot 3 in "Moon Song"\n[/OUT-OF-BAND USER MESSAGE]'}
    theirs = {"role": "user", "display_kind": "steer", "content":
              "[OUT-OF-BAND USER MESSAGE]\nmake it shorter\n[/OUT-OF-BAND USER MESSAGE]"}
    assert note_mod.messages_since_page([_user("a"), wrapped, theirs]) == 2


def test_hermes_own_rows_after_a_compaction_are_not_the_users():
    summary = _user("[CONTEXT COMPACTION] Earlier turns were summarized: the film is a moon song")
    nudge = _user("[System: Continue now. Your previous reply was cut off]")
    assert note_mod.messages_since_page([summary, _hidden(), _user("a"), nudge, _user("b")]) == 2


def test_a_message_of_two_text_parts_is_this_turns_own(tmp_path):
    _film(tmp_path, [_bot()], pages=[(p, "x") for p in note_mod.STARTERS])
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    parts = {"role": "user", "content": [{"type": "text", "text": "[voice note]"}, {"type": "text", "text": "like this"}]}
    three = [_user("a"), _user("b"), parts]
    assert "sent 3 messages" in note_mod.note(tmp_path, CHAT, "nahida", three, no_title, told=told,
                                              user_message="[voice note]\nlike this")


def test_a_steer_hermes_saved_with_studios_note_and_the_users_words_counts():
    merged = {"role": "user", "display_kind": "steer", "content":
              "[OUT-OF-BAND USER MESSAGE]\nConduit Studio: Eric left a note on shot 3\nmake it shorter\n"
              "[/OUT-OF-BAND USER MESSAGE]"}
    assert note_mod.messages_since_page([_user("a"), merged]) == 2


def test_rows_of_other_kinds_are_not_the_users():
    done = {"role": "user", "display_kind": "async_delegation_complete", "content": "[ASYNC COMPLETE] the render"}
    assert note_mod.messages_since_page([_user("a"), done, _user("b")]) == 2


def test_a_turn_hermes_started_itself_gets_no_nudge(tmp_path):
    _film(tmp_path, [_bot()], pages=[(p, "x") for p in note_mod.STARTERS])
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    nudge = "[System: Continue now. Your previous reply was cut off]"
    three = [_user("a"), _user("b"), _user("c"), {"role": "assistant", "content": "ok"}, _user(nudge)]
    assert note_mod.note(tmp_path, CHAT, "nahida", three, no_title, told=told, user_message=nudge) is None


def test_studios_note_quoting_an_answer_of_several_lines_is_still_studios():
    note = {"role": "user", "display_kind": "steer", "content":
            '[OUT-OF-BAND USER MESSAGE]\nConduit Studio: Eric answered on n3 in "Moon Song": "shorter\nand warmer". '
            "Call studio_notes to read the whole thread.\n[/OUT-OF-BAND USER MESSAGE]"}
    assert note_mod.messages_since_page([_user("a"), note]) == 1


def test_where_the_cut_lags_behind_what_was_approved_is_told_until_it_changes(tmp_path):
    lag = ["Shot s1 plays version 1 of “Opening”; Eric approved version 2."]
    _film(tmp_path, [_bot()], pages=[(p, "x") for p in note_mod.STARTERS])
    record = tmp_path / "conduit-studio" / "films" / FILM / "film.json"
    data = json.loads(record.read_text(encoding="utf-8"))
    data["view"]["outOfStep"] = lag
    record.write_text(json.dumps(data), encoding="utf-8")
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    text = note_mod.note(tmp_path, CHAT, "nahida", [_user("a")], no_title, told=told, user_message="a")
    assert "the Cut of “Moon Song” is behind what the user approved. Shot s1 plays version 1" in text
    assert "conduit_studio (action plan" in text
    # held back while the chat still carries it
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song"), text])
    assert note_mod.note(tmp_path, CHAT, "nahida", [_user("a")], no_title, told=told, user_message="a") is None
    data["view"]["outOfStep"] = []
    record.write_text(json.dumps(data), encoding="utf-8")
    assert note_mod.note(tmp_path, CHAT, "nahida", [_user("a")], no_title, told=told, user_message="a") is None


def test_the_guidance_says_approving_a_version_doesnt_change_the_cut():
    assert "nothing the user approves on the shelf reaches it by itself" in note_mod.guidance("Moon Song")


def test_a_record_whose_lag_isnt_a_list_still_gets_the_plan_note(tmp_path):
    _film(tmp_path, [_bot()])
    record = tmp_path / "conduit-studio" / "films" / FILM / "film.json"
    data = json.loads(record.read_text(encoding="utf-8"))
    data["view"]["outOfStep"] = {"not": "a list"}
    record.write_text(json.dumps(data), encoding="utf-8")
    text = note_mod.note(tmp_path, CHAT, "nahida", [_user("a")], no_title, user_message="a")
    assert "Conduit Studio's Plan for “Moon Song”" in text and "is behind" not in text


def test_junk_in_the_lag_never_crowds_out_its_lines():
    lines = ["", 3, None, "  "] * 3 + [f"line {n}" for n in range(12)]
    film = note_mod._films_plan({"title": "Moon Song", "view": {"outOfStep": lines}})
    assert film["behind"] == [f"line {n}" for n in range(10)]


def test_studios_note_quoting_an_odd_quote_or_a_batch_across_lines_is_still_studios():
    odd = {"role": "user", "display_kind": "steer", "content":
           '[OUT-OF-BAND USER MESSAGE]\nConduit Studio: Eric answered on n3 in "Moon Song": "make it 12" wide\n'
           'and warmer". Call studio_notes to read the whole thread.\n[/OUT-OF-BAND USER MESSAGE]'}
    batch = {"role": "user", "display_kind": "steer", "content":
             'Conduit Studio: Eric sent 2 changes together on "Moon Song" (b1): n1 "cut the\nintro"; n2 "louder". '
             "Call studio_notes to get them with their frames."}
    assert note_mod.messages_since_page([_user("a"), odd, batch]) == 1


def test_studios_note_naming_older_open_notes_quoted_across_lines_is_still_studios():
    still_open = {"role": "user", "display_kind": "steer", "content":
                  '[OUT-OF-BAND USER MESSAGE]\nConduit Studio: Eric answered on n3 in "Moon Song": "shorter". '
                  "Call studio_notes to read the whole thread, then answer with studio_reply or close it with "
                  'studio_ack. Still open from before: n1 "cut the\ndolly shot"; n2 "warmer\nlight". '
                  "The same call returns them; close each once it is handled.\n[/OUT-OF-BAND USER MESSAGE]"}
    assert note_mod.messages_since_page([_user("a"), still_open]) == 1
    with_words = dict(still_open, content=still_open["content"].replace("[/OUT", "and the drums softer\n[/OUT"))
    assert note_mod.messages_since_page([_user("a"), with_words]) == 2


def test_an_answer_that_itself_holds_a_call_line_is_still_studios():
    # The person's answer holds `". Call studio_notes` and a line break: the note runs on to Studio's own call.
    note = {"role": "user", "display_kind": "steer", "content":
            '[OUT-OF-BAND USER MESSAGE]\nConduit Studio: Eric answered on n3 in "Moon Song": "say "hi". Call '
            'studio_notes\nafter". Call conduit_studio with action notes to read the whole thread.\n[/OUT-OF-BAND USER MESSAGE]'}
    assert note_mod.messages_since_page([_user("a"), note]) == 1


def test_the_quoting_note_matches_the_engines_wording():
    # Studio's engine writes these notes; template drift there must fail here.
    engine = (pathlib.Path(note_mod.__file__).parent / "studio_engine" / "studio-engine.mjs").read_text()
    for call in note_mod._STUDIO_NOTES_CALLS:
        assert f'"{call}"' in engine, "the notes tool Studio names"
    assert '". Call ${notes} to read the whole thread' in engine, "an answer's note"
    assert '.join("; ")}. Call ${notes} to get them' in engine, "a batch's note"
    assert "` Still open from before: ${" in engine
    assert "}. The same call returns them; close each once it is handled.`" in engine
    assert note_mod.STUDIO_SAYS[1] + " ${this.person} answered on" in engine


def test_a_steer_with_studios_quoting_note_and_the_users_words_counts():
    merged = {"role": "user", "display_kind": "steer", "content":
              '[OUT-OF-BAND USER MESSAGE]\nConduit Studio: Eric answered on n3 in "Moon Song": "shorter". '
              "Call studio_notes to read the whole thread.\nand make the drums softer\n[/OUT-OF-BAND USER MESSAGE]"}
    assert note_mod.messages_since_page([_user("a"), merged]) == 2


def test_an_empty_steer_is_not_the_users():
    empty = {"role": "user", "display_kind": "steer", "content": "[OUT-OF-BAND USER MESSAGE]\n\n[/OUT-OF-BAND USER MESSAGE]"}
    assert note_mod.messages_since_page([_user("a"), empty]) == 1


def test_the_nudge_fires_on_a_merged_steer_holding_the_users_words(tmp_path):
    _film(tmp_path, [_bot()], pages=[(p, "x") for p in note_mod.STARTERS])
    told = plugin.standing_notes.told_by([note_mod.guidance("Moon Song")])
    merged = {"role": "user", "display_kind": "steer", "content":
              "[OUT-OF-BAND USER MESSAGE]\nConduit Studio: Eric left a note on shot 3\nmake it shorter\n"
              "[/OUT-OF-BAND USER MESSAGE]"}
    three = [_user("a"), _user("b"), merged]
    assert "sent 3 messages" in note_mod.note(tmp_path, CHAT, "nahida", three, no_title, told=told,
                                              user_message=merged["content"])
