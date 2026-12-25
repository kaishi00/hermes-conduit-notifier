"""A row Hermes joined from several, stored by a compaction, shows what its parts did (carried_display.joined).

A workstream's result posted in a Bot Chat was joined to the hidden work update after it, and to the user's own next
message, and all of it was drawn as the user's (Eric, 2026-12-25)."""
import json
import sqlite3
import types

import pytest

from test_carried_display import META, WAKE, _compress, carried  # noqa: F401

NOTE = "[Workstream W7 result · data, not approval]\nThe build is out.\n\n[Open W7](conduit://session/s7)"
NOTE_META = {"completion_note": ["result-7"], "assignment_ref": "W7", "assignment_title": "Build"}
SECOND = "[Workstream W8 result · data, not approval]\nThe docs are out."
MINE = "Ship it — тест 🚀\n\nand tell me when"
DRAWN = "withheld_prompt"
ROWS = {"n1": (NOTE, "internal_notification", NOTE_META), "n2": (SECOND, "internal_notification", {"assignment_ref": "W8"}),
        "w1": (WAKE, "hidden", META), "w2": (WAKE + "\n- W9 finished.", "hidden", META), "m1": (MINE, None, {"submission_id": "c0ffee"}),
        "m2": ("And the release notes?", None, None), "own": ("Raiden, who coordinates this work, passes on:\nGo.", None, {"submission_id": "conduit-plugin-" + "a" * 32}),
        "st": ("[OUT-OF-BAND USER MESSAGE — x]\nstop\n[/OUT-OF-BAND USER MESSAGE]", "steer", None),
        "ms": ("[System: The active model for this chat has changed to x.]", "model_switch", {"model": "x"}), "sp": ("\n  spaced  \n", None, None)}


def whole(*names):
    return {name: [ROWS[name]] for name in names}


def drawn(carried, *names, content=None):
    content = "\n\n".join(ROWS[name][0] for name in names) if content is None else content
    return carried.joined(list(names), content, whole(*names))


@pytest.mark.parametrize("names,kind,words", [
    (("n1", "w1"), "internal_notification", NOTE),             # the result keeps its card, without the update's words
    (("n1", "w1", "w2"), "internal_notification", NOTE),
    (("n1", "m1"), None, MINE),                                # only the user's own words, whole
    (("n1", "w1", "m1", "m2"), None, MINE + "\n\nAnd the release notes?"),
    (("m2", "n1", "m1"), None, "And the release notes?\n\n" + MINE),
    (("n1", "n2"), "internal_notification", NOTE + "\n\n" + SECOND),
    (("ms", "w1"), "model_switch", ROWS["ms"][0]),
])
def test_what_each_part_was_decides_what_is_drawn(carried, names, kind, words):
    fields = drawn(carried, *names)
    assert (fields["display_kind"], fields["display_metadata"][DRAWN]) == (kind, words)
    if kind:
        assert fields["display_metadata"] == {**ROWS[names[0]][2], DRAWN: words}


def test_hidden_parts_alone_are_hidden(carried):
    assert drawn(carried, "w1", "w2") == {"display_kind": "hidden", "display_metadata": {}}


@pytest.mark.parametrize("names,content", [
    (("m1", "m2"), None),                                      # all the user's: one message, as they sent them
    (("n1", "st"), None), (("n1", "own"), None),               # whose words these are is settled elsewhere
    (("n1", "m1"), NOTE + "\n" + MINE), (("n1", "m1"), NOTE + "\n\n" + MINE + "!"),  # it doesn't add up
    (("n1", "m1"), MINE + "\n\n" + NOTE), (("n1",), None),
])
def test_what_cannot_be_told_stays_as_it_is(carried, names, content):
    assert drawn(carried, *names, content=content) is None


def test_words_that_quote_a_note_are_the_users(carried):
    """Only the rows it holds count, never how the words read."""
    quote = "You wrote:\n\n" + NOTE + "\n\n" + WAKE
    rows = {"n1": [ROWS["n1"]], "q": [(quote, None, None)]}
    assert carried.joined(["n1", "q"], NOTE + "\n\n" + quote, rows)["display_metadata"][DRAWN] == quote
    assert carried.joined(["q"], quote, rows) is None and carried.joined(["n1", "gone"], NOTE + "\n\nHi", rows) is None


def test_a_copy_that_lost_its_kind_does_not_speak_for_the_row(carried):
    rows = {"n1": [(NOTE, None, None), ROWS["n1"]], "w1": [(WAKE, None, None), ROWS["w1"]]}
    assert carried.joined(["n1", "w1"], NOTE + "\n\n" + WAKE, rows)["display_kind"] == "internal_notification"


def test_a_part_rebuilt_without_its_blank_space_is_found(carried):
    assert carried.joined(["n1", "sp"], NOTE + "\n\nspaced", whole("n1", "sp"))["display_metadata"][DRAWN] == "spaced"


def store(path, columns=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, message_uid TEXT, display_kind TEXT, "
                 "display_metadata TEXT, active INTEGER, compacted INTEGER" + (", absorbed_message_uids TEXT)" if columns else ")"))
    return conn


def put(conn, uid, content, kind=None, meta=None, active=0, compacted=1, absorbed=None, chat="chat"):
    names = "session_id, role, content, message_uid, display_kind, display_metadata, active, compacted" + (", absorbed_message_uids" if absorbed else "")
    values = [chat, "user", content, uid, kind, json.dumps(meta) if meta else None, active, compacted, *([json.dumps(absorbed)] if absorbed else [])]
    return conn.execute(f"INSERT INTO messages ({names}) VALUES ({','.join('?' * len(values))})", values).lastrowid


def filled(path):
    conn = store(path)
    for uid in ("n1", "w1", "m1", "m2"):
        put(conn, uid, *ROWS[uid])
    ids = {}
    for key, names, active in (("update", ("n1", "w1"), 1), ("old copy", ("n1", "w1"), 0), ("mine", ("n1", "m1"), 1), ("both mine", ("m1", "m2"), 1)):
        ids[key] = put(conn, names[0], "\n\n".join(ROWS[n][0] for n in names), active=active, compacted=1 - active, absorbed=list(names[1:]))
    ids["carded"] = put(conn, "n1", NOTE + "\n\n" + WAKE, "internal_notification", NOTE_META, 1, 0, ["w1"])  # its card held the update's words too
    ids["taken back"] = put(conn, "n1", NOTE + "\n\n" + MINE, active=0, compacted=0, absorbed=["m1"])
    ids["kept"] = put(conn, "n1", NOTE + "\n\n" + MINE, None, {DRAWN: "Hermes' own"}, 1, 0, ["m1"])
    conn.commit(); conn.close()
    return ids


def look(path):
    conn = sqlite3.connect(path)
    rows = {i: (k, json.loads(m) if m else None, c) for i, k, m, c in conn.execute("SELECT id, display_kind, display_metadata, content FROM messages")}
    conn.close()
    return rows


def test_stored_joined_rows_are_put_right_once(carried, tmp_path):
    home = tmp_path / "home"; ids = filled(home / "state.db"); before = look(home / "state.db")
    (home / "conduit").mkdir(); (home / "conduit" / "carried-display-repaired-3").write_text("{}")  # the repair before this one ran
    assert carried.repair_once(home) == 4
    after = look(home / "state.db"); card = {**NOTE_META, DRAWN: NOTE}
    assert after[ids["update"]][:2] == after[ids["old copy"]][:2] == after[ids["carded"]][:2] == ("internal_notification", card)
    assert after[ids["mine"]][:2] == (None, {DRAWN: MINE})
    assert {i: after[i] for i in after if i not in (ids["update"], ids["old copy"], ids["mine"], ids["carded"])} == \
           {i: before[i] for i in before if i not in (ids["update"], ids["old copy"], ids["mine"], ids["carded"])}
    assert all(after[i][2] == before[i][2] for i in before)  # what the model reads never changes
    assert carried.repair_once(home) is None and carried.repair(home / "state.db") == 0


def test_a_hermes_that_keeps_no_such_list_is_repaired_as_before(carried, tmp_path):
    conn = store(tmp_path / "state.db", columns=False)
    put(conn, "w1", WAKE, "hidden"); lost = put(conn, "w1", WAKE, active=1, compacted=0); conn.commit(); conn.close()
    assert carried.repair(tmp_path / "state.db") == 1 and look(tmp_path / "state.db")[lost][0] == "hidden"


@pytest.fixture
def chat(carried, tmp_path, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "hermes_constants", types.SimpleNamespace(get_hermes_home=lambda: tmp_path))
    conn = store(tmp_path / "state.db")
    for uid in ("n1", "w1", "m1", "m2"):
        put(conn, uid, *ROWS[uid])
    conn.commit(); conn.close()
    assert carried.install()
    return tmp_path / "state.db"


def live(*names, **more):
    """As a gateway turn has it: joined, and without any display field (gateway.run._build_replay_entry)."""
    return {"role": "user", "message_uid": names[0], "content": "\n\n".join(ROWS[n][0] for n in names), "_absorbed_message_uids": list(names[1:]), **more}


def test_a_compaction_stores_a_joined_row_as_its_parts_were_shown(carried, chat):
    rows = [{"role": "user", "content": "old", "message_uid": "u0"}, live("n1", "w1"), {"role": "assistant", "content": "[SILENT]", "message_uid": "a1"},
            live("n1", "m1"), live("m1", "m2")]
    kept = _compress(carried, rows, "chat")
    assert [(r.get("display_kind"), (r.get("display_metadata") or {}).get(DRAWN)) for r in kept] == \
           [(None, None), ("internal_notification", NOTE), (None, None), (None, MINE), (None, None)]
    assert [r["content"] for r in kept[1:]] == [r["content"] for r in rows[1:]]


def test_it_stays_so_through_the_compactions_after(carried, chat):
    """The next one rebuilds its history without the fields again; the chat may have gone on under a new id by then,
    where the parts aren't stored."""
    conn = sqlite3.connect(chat); first = _compress(carried, [live("n1", "m1"), live("n1", "m1"), live("n1", "w1")], "chat")
    for row in first[1:]:
        put(conn, "n1", row["content"], row.get("display_kind"), row["display_metadata"], 1, 0, row["_absorbed_message_uids"], chat="next")
    conn.commit(); conn.close()
    again = _compress(carried, [live("m2"), live("n1", "m1"), live("n1", "w1")], "next")
    assert [(r.get("display_kind"), r["display_metadata"][DRAWN]) for r in again[1:]] == [(None, MINE), ("internal_notification", NOTE)]


@pytest.mark.parametrize("session_id", ["elsewhere", "", None])
def test_another_chats_rows_prove_nothing(carried, chat, session_id):
    kept = _compress(carried, [live("m2"), live("n1", "m1")], session_id)
    assert "display_metadata" not in kept[1] and "display_kind" not in kept[1]
