"""A guest's past-chat search has of a chat's messages what its page shows (guest_rules._as_guests_see), through the hook."""
import importlib
import json
import sqlite3
import sys
import types

import pytest

from test_guest_rules import FAILED, _search, home, ledger, plugin, pushed  # noqa: F401

HIDDEN, REMINDER = "hidden palladium", "[Reminder for Mei: shown in the chat, no reply asked for]\nWater the plants"
END = importlib.import_module("conduit_push.artifacts_index").SUMMARY_END_MARKER


@pytest.fixture
def turn(ledger, home, monkeypatch):  # noqa: F811
    """A Shared guest's running turn; the owner's chat has each kind of row."""
    redact = types.SimpleNamespace(redact_derived_text=lambda text: text.replace("sk-secret", "[key]"))
    monkeypatch.setitem(sys.modules, "agent", types.SimpleNamespace(redact=redact))
    monkeypatch.setitem(sys.modules, "agent.redact", redact)
    ledger.begin("turn-1", "g-c", "api_shared_c", "laifu")
    calls = json.dumps([{"id": "c", "function": {"name": "read_file", "arguments": "{\"path\": \"/argument\"}"}}])
    rows = [  # id, role, content, kind, uid, absorbed, calls, active
        (20, "user", "owner marzipan", None, "o", None, None, 1),
        (21, "user", HIDDEN, "hidden", "h", None, None, 0),
        (22, "user", "[Mei is writing.]\nmei marzipan sk-secret", None, "m", None, None, 0),
        (23, "user", HIDDEN + "\n\n[Mei is writing.]\nmei marzipan sk-secret", None, "h", "[\"m\"]", None, 1),
        (24, "assistant", "bot marzipan", None, "a", None, calls, 1),
        (25, "tool", "tool answer palladium", None, "t", None, None, 1),
        (26, "assistant", "", None, "b", None, calls, 1),
        (27, "user", "[CONTEXT COMPACTION] summary palladium", None, "s", None, None, 1),
        (28, "user", f"[CONTEXT COMPACTION] summary palladium\n\n{END}\n\nafter the summary", None, "c", None, None, 1),
        (29, "user", "lone " + HIDDEN, "hidden", "l", None, None, 1),
        (30, "user", REMINDER, "internal_notification", "r", None, None, 1),
    ]
    with sqlite3.connect(home / "state.db") as db:
        for row in rows:
            db.execute("INSERT INTO messages (id, role, content, display_kind, message_uid, absorbed_message_uids, tool_calls, active, "
                       "session_id, timestamp) VALUES (?,?,?,?,?,?,?,?,'owner_chat',?)", (*row, float(row[0])))
    return {row[0]: {"id": row[0], "role": row[1], "content": row[2], "timestamp": float(row[0]),
                     **({"tool_calls": json.loads(row[6])} if row[6] else {})} for row in rows}


def found(messages, anchor, snippet, query="marzipan", **more):
    return {"success": True, "mode": "discover", "query": query, "count": 1, "results": [{
        "session_id": "owner_chat", "title": "A chat", "matched_role": messages[anchor]["role"], "match_message_id": anchor, "snippet": snippet,
        "bookend_start": [], "messages": [{**messages[anchor], "anchor": True}], "bookend_end": [], **more}]}


def answer(result, **args):
    given = _search("api_shared_c", result, args=args)
    return result if given is None else json.loads(given)


@pytest.mark.parametrize("shape", ["read", "scroll"])
def test_a_read_chat_has_what_its_page_shows(turn, shape):
    got = answer({"success": True, "mode": shape, "session_id": "owner_chat", "messages": list(turn.values())})
    assert [(m["id"], m["role"], m["content"]) for m in got["messages"]] == [
        (20, "user", "owner marzipan"), (22, "user", "[Mei is writing.]\nmei marzipan sk-secret"),
        (23, "user", "[Mei is writing.]\nmei marzipan sk-secret"), (24, "assistant", "bot marzipan"), (26, "assistant", ""),
        (28, "user", "after the summary"), (30, "user", REMINDER)]
    assert got["messages"][3]["tool_calls"] == [{"function": {"name": "read_file"}}]
    assert "palladium" not in json.dumps(got) and "/argument" not in json.dumps(got)


def test_what_a_search_found_around_a_match_is_the_same(turn):
    got = answer(found(turn, 20, "owner >>>marzipan<<<", bookend_start=[turn[21], turn[29]], bookend_end=[turn[23], turn[25], turn[27]],
                       later_user_messages=[{"id": 29, "content": turn[29]["content"]}, {"id": 28, "content": turn[28]["content"]}],
                       something_new=[{"id": 29, "content": turn[29]["content"]}]))
    entry, = got["results"]
    assert entry["snippet"] == "owner >>>marzipan<<<" and entry["bookend_start"] == []
    assert [m["content"] for m in entry["bookend_end"]] == ["[Mei is writing.]\nmei marzipan [key]"]  # as Hermes' search gives words
    assert entry["later_user_messages"] == [{"id": 28, "content": "after the summary"}]
    assert "palladium" not in json.dumps(got) and "something_new" not in entry


def test_a_match_in_visible_words_of_a_joined_row_keeps_them_alone(turn):
    entry, = answer(found(turn, 23, HIDDEN + " mei >>>marzipan<<<"))["results"]
    assert entry["snippet"] == "[Mei is writing.]\nmei >>>marzipan<<< [key]" and entry["match_message_id"] == 23


@pytest.mark.parametrize("anchor,snippet", [(23, "hidden >>>palladium<<<"), (25, "tool answer >>>palladium<<<"), (27, "summary >>>palladium<<<"),
                                            (24, "{\"path\": \"/>>>argument<<<\"}"), (29, "lone hidden palladium")])
def test_a_match_only_in_what_isnt_shown_is_no_match(turn, anchor, snippet):
    got = answer({**found(turn, anchor, snippet, "argument" if anchor == 24 else "palladium"), "sessions_searched": 1})
    assert got["results"] == [] and (got["count"], got["sessions_searched"]) == (0, 0)


def test_a_hidden_match_beside_a_visible_one_gives_the_visible_one(turn):
    entry, = answer(found(turn, 25, ">>>marzipan<<<", bookend_start=[turn[20]]))["results"]
    assert (entry["match_message_id"], entry["matched_role"], entry["snippet"]) == (20, "user", "owner >>>marzipan<<<")


def test_a_chat_with_nothing_hidden_comes_back_as_hermes_gave_it(turn):
    assert _search("api_shared_c", found(turn, 20, "owner >>>marzipan<<<")) is None
    long = {**turn[20], "content": "owner", "content_truncated": True}
    assert _search("api_shared_c", found({20: long}, 20, "owner >>>marzipan<<<")) is None


@pytest.mark.parametrize("preview,kept", [("owner marzipan", True), ("[Mei is writing.] mei mar...", True), ("hidden palladium [Mei...", False)])
def test_a_listed_chats_preview_is_words_a_guest_sees(turn, home, preview, kept):  # noqa: F811
    with sqlite3.connect(home / "state.db") as db:
        db.execute("DELETE FROM messages WHERE id=7")
    entry, = answer({"success": True, "mode": "browse", "results": [{"session_id": "owner_chat", "title": "A chat", "preview": preview}]})["results"]
    assert entry["preview"] == (preview if kept else "") and entry["title"] == "A chat"


def test_the_owners_own_search_is_untouched(turn, ledger):  # noqa: F811
    read = {"success": True, "mode": "read", "session_id": "owner_chat", "messages": list(turn.values())}
    assert _search("owner_chat", read) is None
    assert _search("owner_chat", found(turn, 23, "hidden >>>palladium<<<")) is None


def test_words_that_cant_have_keys_taken_out_are_left_out(turn, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent.redact", None)
    assert answer(found(turn, 23, "mei >>>marzipan<<<"))["results"] == []


def test_a_store_that_cant_be_read_is_a_failed_search(turn, monkeypatch):
    from conduit_push import guest_joined

    def broken(*_args):
        raise guest_joined.Unreadable("DatabaseError")
    monkeypatch.setattr(guest_joined, "seen", broken)
    assert answer(found(turn, 20, "owner >>>marzipan<<<")) == FAILED


def put(home, row, content, role="assistant", kind=None):  # noqa: F811
    with sqlite3.connect(home / "state.db") as db:
        db.execute("INSERT INTO messages (id, role, content, display_kind, message_uid, active, session_id, timestamp) "
                   "VALUES (?,?,?,?,?,1,'owner_chat',?)", (row, role, content, kind, f"n{row}", float(row)))
    return {"id": row, "role": role, "content": content, "timestamp": float(row)}


def test_words_are_as_a_page_shows_them_without_file_references_or_pictures(turn, home):  # noqa: F811
    named = put(home, 40, "The marzipan chart:\nMEDIA:/made-up/cache/images/chart.png\nThere it is.")
    parts = [{"type": "text", "text": "[Mei is writing.]\nmarzipan photo"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    pictured = {**put(home, 41, "\x00json:" + json.dumps(parts), "user"), "content": parts}
    got = answer({"success": True, "mode": "read", "session_id": "owner_chat", "messages": [named, pictured]})
    assert [m["content"] for m in got["messages"]] == ["The marzipan chart:\n\nThere it is.", "[Mei is writing.]\nmarzipan photo"]
    entry, = answer(found({40: named}, 40, "The >>>marzipan<<< chart:\nMEDIA:/made-up/cache/images/chart.png"))["results"]
    assert "made-up" not in json.dumps(entry) and ">>>marzipan<<< chart" in entry["snippet"]


def test_a_snippet_made_of_a_tools_arguments_isnt_given_though_the_words_match_too(turn):
    entry, = answer(found(turn, 24, "{\"path\": \"/argument >>>marzipan<<<\"}"))["results"]
    assert entry["snippet"] == "bot >>>marzipan<<<"


def test_a_search_for_several_words_matches_only_where_a_guest_sees_them_all(turn):
    both = found(turn, 23, "hidden >>>palladium<<< mei >>>marzipan<<<", "palladium marzipan", bookend_start=[turn[20]])
    assert answer(both)["results"] == []
    entry, = answer({**both, "query": "palladium OR marzipan"})["results"]
    assert entry["match_message_id"] == 23 and "palladium" not in json.dumps(entry)
    assert answer({**both, "relaxed_from": "palladium marzipan"})["results"]
    assert answer({**both, "query": "marzipan NOT palladium"})["results"]


def test_another_message_is_the_match_only_if_the_search_asked_for_its_writer(turn):
    hit = found(turn, 25, ">>>marzipan<<<", bookend_start=[turn[20]])
    assert answer(hit, role_filter="tool")["results"] == [] and answer(hit, role_filter="user, tool")["results"]


def test_a_match_past_what_the_result_has_of_a_message_counts(turn, home):  # noqa: F811
    text = f"[CONTEXT COMPACTION] summary\n\n{END}\n\n" + "long " * 200 + "marzipan at the end"
    row = {**put(home, 42, text, "user"), "content": text[:300], "content_truncated": True}
    entry, = answer(found({42: row}, 42, "at >>>marzipan<<<"))["results"]
    assert ">>>marzipan<<< at the end" in entry["snippet"] and len(entry["messages"][0]["content"]) <= 301


def test_a_reply_that_quotes_a_summarys_end_is_whole(turn, home):  # noqa: F811
    text = f"It ends with\n{END}\nand then the message."
    row = put(home, 43, text)
    assert _search("api_shared_c", {"success": True, "mode": "read", "session_id": "owner_chat", "messages": [row]}) is None


def test_a_chat_is_read_once_however_many_of_its_messages_came_back(turn, home, monkeypatch):  # noqa: F811
    from conduit_push import guest_joined

    made = []
    real = guest_joined._Chat.__init__
    monkeypatch.setattr(guest_joined._Chat, "__init__", lambda self, *args: made.append(1) or real(self, *args))
    answer({"success": True, "mode": "read", "session_id": "owner_chat", "messages": list(turn.values())})
    assert len(made) == 1
