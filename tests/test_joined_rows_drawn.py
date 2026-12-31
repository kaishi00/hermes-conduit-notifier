"""A row Hermes joined from several, stored by a compaction, shows what its parts did (carried_display.joined).

A workstream's result posted in a Bot Chat was joined to the hidden work update after it, and to the user's own next
message, and all of it was drawn as the user's (Eric, 2026-12-25)."""
import json
import sqlite3
import types
from pathlib import Path

import pytest

from test_carried_display import META, WAKE, _compress, carried  # noqa: F401

NOTE = "[Workstream W7 result · data, not approval]\nThe build is out.\n\n[Open W7](conduit://session/s7)"
NOTE_META = {"completion_note": ["result-7"], "assignment_ref": "W7", "assignment_title": "Build"}
SECOND = "[Workstream W8 result · data, not approval]\nThe docs are out."
MINE = "Ship it — тест 🚀\n\nand tell me when"
DRAWN = "withheld_prompt"
MARK = "conduit_joined"
ROWS = {"n1": (NOTE, "internal_notification", NOTE_META), "n2": (SECOND, "internal_notification", {"assignment_ref": "W8"}),
        "w1": (WAKE, "hidden", META), "w2": (WAKE + "\n- W9 finished.", "hidden", META), "m1": (MINE, None, {"submission_id": "c0ffee"}),
        "m2": ("And the release notes?", None, None), "own": ("Raiden, who coordinates this work, passes on:\nGo.", None, {"submission_id": "conduit-plugin-" + "a" * 32}),
        "st": ("[OUT-OF-BAND USER MESSAGE — x]\nstop\n[/OUT-OF-BAND USER MESSAGE]", "steer", None),
        "n3": ("\n" + NOTE + "\n", "internal_notification", NOTE_META), "pc": ("[IMPORTANT: Background process p1 ended.\nlong output]", "process_complete", {"display_text": "Job done"}),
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
    (("ms", "n1"), "internal_notification", NOTE), (("pc", "n1", "w1"), "internal_notification", NOTE),
])
def test_what_each_part_was_decides_what_is_drawn(carried, names, kind, words):
    fields = drawn(carried, *names)
    card = {"assignment_ref": "W7", "assignment_title": "Build"} if kind else {}
    assert fields == {"display_kind": kind, "display_metadata": {**card, DRAWN: words, MARK: list(names[1:])}}


@pytest.mark.parametrize("names", [("n1", "n2"), ("n1", "w1", "n2"), ("n2", "ms", "n1")])
def test_two_reports_are_a_notice_that_belongs_to_neither(carried, names):
    texts = [ROWS[name][0] for name in names if name[0] == "n"]
    assert drawn(carried, *names) == {"display_kind": "internal_notification", "display_metadata": {
        DRAWN: "\n\n".join(["2 reports, stored together:", *texts]), MARK: list(names[1:])}}


def test_a_background_agents_report_shows_its_text(carried):
    text = "[ASYNC DELEGATION COMPLETE]\nStatus: completed"
    rows = {"dg": [(text, "async_delegation_complete", {"display_text": "Agent done"})], "w1": [ROWS["w1"]]}
    assert carried.joined(["dg", "w1"], text + "\n\n" + WAKE, rows) == {"display_kind": "async_delegation_complete", "display_metadata": {
        "display_text": "Agent done", DRAWN: text, MARK: ["w1"]}}


@pytest.mark.parametrize("names", [("n1", "m1"), ("m1", "n1"), ("w1", "m1")])
@pytest.mark.parametrize("how", ["summary first", "summary last"])
def test_a_summary_folded_into_the_row_is_left_out(carried, names, how):
    """Hermes' own compaction can fold its summary into the first row it keeps (_merge_summary_into_tail_row)."""
    index = carried.artifacts_index; words = "\n\n".join(ROWS[name][0] for name in names); summary = "[CONTEXT COMPACTION — REFERENCE ONLY] They talked."
    row = (summary + "\n\n" + index.SUMMARY_END_MARKER + "\n\n" + words if how == "summary first" else
           index.MERGED_PRIOR_HEADER + "\n" + words + "\n\n" + index.MERGED_SUMMARY_DELIMITER + "\n\n" + summary + "\n\n" + index.SUMMARY_END_MARKER)
    assert drawn(carried, *names, content=row)["display_metadata"][DRAWN] == MINE


@pytest.mark.parametrize("names,kind,meta", [(("pc", "w1"), "process_complete", {"display_text": "Job done"}), (("ms", "w1"), "model_switch", {"model": "x"}),
                                             (("w1", "ms"), "model_switch", {"model": "x"}), (("ms", "pc"), "model_switch", {})])
def test_a_notice_keeps_its_title_and_never_shows_its_text(carried, names, kind, meta):
    assert drawn(carried, *names) == {"display_kind": kind, "display_metadata": {**meta, MARK: list(names[1:])}}


@pytest.mark.parametrize("first,then", [("n1", "m1"), ("n1", "w1"), ("w1", "n1"), ("n1", "n2")])
def test_a_joined_row_never_carries_a_parts_receipt(carried, first, then):
    """Hermes keeps the first part's metadata: on the user's words it draws them as a note, and a result's receipt is its own row."""
    fields = carried.joined([first, then], ROWS[first][0] + "\n\n" + ROWS[then][0], whole(first, then), {"submission_id": "c0ffee", "reactions": ["👍"]})
    assert fields["display_metadata"]["submission_id"] == "c0ffee" and fields["display_metadata"]["reactions"] == ["👍"]
    assert "completion_note" not in fields["display_metadata"]
    mine = carried.joined(["n1", "m1"], NOTE + "\n\n" + MINE, whole("n1", "m1"), {**NOTE_META, "completion_admission": "result-7", "reactions": ["👍"]})
    assert mine["display_metadata"] == {"reactions": ["👍"], DRAWN: MINE, MARK: ["m1"]}


def test_hidden_parts_alone_are_hidden(carried):
    assert drawn(carried, "w1", "w2") == {"display_kind": "hidden", "display_metadata": {MARK: ["w2"]}}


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
    # Joined first, then rebuilt without the whole row's outer blank space: each end lost only one side.
    for names in (("n3", "w1"), ("w1", "n3")):
        assert drawn(carried, *names, content="\n\n".join(ROWS[name][0] for name in names).strip())["display_metadata"][DRAWN].strip() == NOTE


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
    for uid in ("n1", "w1", "w2", "m1", "m2"):
        put(conn, uid, *ROWS[uid])
    ids = {}
    for key, names, active in (("update", ("n1", "w1"), 1), ("old copy", ("n1", "w1"), 0), ("mine", ("n1", "m1"), 1), ("both mine", ("m1", "m2"), 1)):
        ids[key] = put(conn, names[0], "\n\n".join(ROWS[n][0] for n in names), active=active, compacted=1 - active, absorbed=list(names[1:]))
    ids["carded"] = put(conn, "n1", NOTE + "\n\n" + WAKE, "internal_notification", NOTE_META, 1, 0, ["w1"])  # its card held the update's words too
    ids["hidden report"] = put(conn, "w1", WAKE + "\n\n" + NOTE, "hidden", META, 1, 0, ["n1"])  # Hermes kept the first part's kind
    ids["hidden"] = put(conn, "w1", WAKE + "\n\n" + ROWS["w2"][0], "hidden", META, 1, 0, ["w2"])
    ids["note's marks"] = put(conn, "n1", NOTE + "\n\n" + MINE, None, NOTE_META, 1, 0, ["m1"])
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
    assert carried.repair_once(home) == 6
    after = look(home / "state.db"); card = {"assignment_ref": "W7", "assignment_title": "Build", DRAWN: NOTE, MARK: ["w1"]}
    assert after[ids["update"]][:2] == after[ids["old copy"]][:2] == ("internal_notification", card)
    assert after[ids["carded"]][:2] == ("internal_notification", {**card, "completion_note": ["result-7"]})  # one it had stays
    assert after[ids["hidden report"]][:2] == ("internal_notification", {**card, MARK: ["n1"]})
    assert after[ids["mine"]][:2] == after[ids["note's marks"]][:2] == (None, {DRAWN: MINE, MARK: ["m1"]})
    changed = {ids[key] for key in ("update", "old copy", "mine", "carded", "hidden report", "note's marks")}
    assert {i: after[i] for i in after if i not in changed} == {i: before[i] for i in before if i not in changed}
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


def widened(*names, given):
    """A marked row Hermes joined one more message to: it keeps the marks of the shorter one."""
    return live(*names, display_metadata=dict(given))


def test_one_more_message_joined_to_a_marked_row_is_drawn_too(carried, chat):
    old = {DRAWN: MINE, MARK: ["m1"]}
    kept = _compress(carried, [live("m2"), {**widened("n1", "m1", "m2", given=old)}], "chat", engine=lambda messages, **_: [dict(m) for m in messages[1:]] + [{"role": "user", "content": "[Recent Summary]"}])
    assert kept[0]["display_metadata"] == {DRAWN: MINE + "\n\nAnd the release notes?", MARK: ["m1", "m2"]}


def test_marks_that_cannot_be_worked_out_again_go(carried, chat):
    """Better the whole row than one that leaves out the user's last message."""
    kept = _compress(carried, [live("m2"), widened("n1", "m1", "m2", given={DRAWN: MINE, MARK: ["m1"], "reactions": ["👍"]})], "elsewhere",
                     engine=lambda messages, **_: [dict(m) for m in messages[1:]] + [{"role": "user", "content": "[Recent Summary]"}])
    assert kept[0]["display_metadata"] == {"reactions": ["👍"]}
    conn = store(chat.parent / "other" / "state.db")
    row = put(conn, "n1", NOTE + "\n\n" + MINE + "\n\nmore", None, {DRAWN: MINE, MARK: ["m1"]}, 1, 0, ["m1", "gone"]); conn.commit(); conn.close()
    assert carried.repair(chat.parent / "other" / "state.db") == 1 and look(chat.parent / "other" / "state.db")[row][1] == {}


@pytest.mark.parametrize("kind,given", [("internal_notification", {"assignment_ref": "W7", DRAWN: NOTE, MARK: ["w1"]}), ("hidden", {MARK: ["w1"]})])
def test_a_marked_note_joined_to_something_untold_is_no_card(carried, chat, kind, given):
    row = {**widened("n1", "w1", "m1", given=given), "display_kind": kind, "_absorbed_message_uids": ["w1", "gone"]}
    kept = _compress(carried, [live("m2"), row], "chat", engine=lambda messages, **_: [dict(m) for m in messages[1:]] + [{"role": "user", "content": "[Recent Summary]"}])
    assert "display_kind" not in kept[0] and kept[0]["display_metadata"] == {}


def test_a_hidden_copy_does_not_hide_the_users_words_again(carried, tmp_path):
    conn = store(tmp_path / "state.db")
    for uid in ("w1", "m1"):
        put(conn, uid, *ROWS[uid])
    put(conn, "w1", WAKE + "\n\n" + MINE, "hidden", META, 0, 0, ["m1"], chat="earlier")
    row = put(conn, "w1", WAKE + "\n\n" + MINE, None, None, 1, 0, ["m1"]); conn.commit(); conn.close()
    assert carried.repair(tmp_path / "state.db") == 1
    assert look(tmp_path / "state.db")[row][:2] == (None, {DRAWN: MINE, MARK: ["m1"]})


def test_a_message_hermes_withheld_is_left_to_it(carried, chat):
    held = {DRAWN: "a secret"}
    kept = _compress(carried, [live("m2"), widened("n1", "m1", given=held)], "chat", engine=lambda messages, **_: [dict(m) for m in messages[1:]] + [{"role": "user", "content": "[Recent Summary]"}])
    assert kept[0]["display_metadata"] == held


@pytest.mark.parametrize("session_id", ["elsewhere", "", None])
def test_another_chats_rows_prove_nothing(carried, chat, session_id):
    kept = _compress(carried, [live("m2"), live("n1", "m1")], session_id)
    assert "display_metadata" not in kept[1] and "display_kind" not in kept[1]


def test_a_joined_row_stored_without_its_marks_since_is_put_right_at_the_next_start(carried, tmp_path):
    """The repair ran once per profile, so a row stored so later stayed the user's for good (notifier#2113)."""
    home = tmp_path / "home"; filled(home / "state.db")
    assert carried.repair_once(home) == 6 and carried.repair_once(home) is None
    conn = sqlite3.connect(home / "state.db")
    late = put(conn, "n1", NOTE + "\n\n" + MINE, active=1, compacted=0, absorbed=["m1"]); conn.commit(); conn.close()
    assert carried.repair_once(home) == 1
    assert look(home / "state.db")[late][:2] == (None, {DRAWN: MINE, MARK: ["m1"]})
    assert carried.repair_once(home) is None


@pytest.mark.parametrize("live", [False, True])
def test_a_row_about_to_be_stored_gets_its_marks_unless_its_live_copy_has_none(carried, tmp_path, live):
    conn = store(tmp_path / "state.db")
    for uid in ("n1", "w1", "m1"):
        put(conn, uid, *ROWS[uid])
    if live:
        put(conn, "n1", NOTE + "\n\n" + MINE, active=1, compacted=0, absorbed=["m1"])
        put(conn, "w1", WAKE, active=1, compacted=0)
    conn.commit()
    rows = [{"role": "user", "content": NOTE + "\n\n" + MINE, "message_uid": "n1", "_absorbed_message_uids": ["m1"]},
            {"role": "user", "content": WAKE, "message_uid": "w1"}, {"role": "user", "content": MINE, "message_uid": "m1"}]
    before = [dict(row) for row in rows]
    assert carried.put_back_stored(conn, "chat", rows) == (0 if live else 2)
    conn.close()
    assert rows == (before if live else [{**before[0], "display_metadata": {DRAWN: MINE, MARK: ["m1"]}},
                                         {**before[1], "display_kind": "hidden", "display_metadata": META}, before[2]])


def test_a_row_about_to_be_stored_keeps_the_kind_its_live_unmarked_copy_has(carried, tmp_path):
    """Hermes compares the two by their display fields, so a mark on one alone would store the row twice."""
    conn = store(tmp_path / "state.db")
    for uid in ("w1", "m1"):
        put(conn, uid, *ROWS[uid])
    text = WAKE + "\n\n" + MINE
    put(conn, "w1", text, "hidden", META, active=1, compacted=0, absorbed=["m1"]); conn.commit()
    row = {"role": "user", "content": text, "message_uid": "w1", "_absorbed_message_uids": ["m1"],
           "display_kind": "hidden", "display_metadata": META}
    before = dict(row)
    assert carried.put_back_stored(conn, "chat", [row]) == 0 and row == before
    conn.close()


def test_all_kindless_plugin_submissions_joined_are_hidden(carried):
    """notifier#2167: when every part lost its display kind but carries the plugin's own submission_id, hide the row."""
    own2 = ("Herta, who coordinates this work, passes on:\nChecked.", None,
            {"gateway_input_owner": "me", "submission_id": "conduit-plugin-" + "b" * 32})
    rows = {"own": [ROWS["own"]], "own2": [own2], "m1": [ROWS["m1"]]}
    content = ROWS["own"][0] + "\n\n" + own2[0]
    assert carried.joined(["own", "own2"], content, rows) == {
        "display_kind": "hidden",
        "display_metadata": {MARK: ["own2"]},
    }
    # Mixed with unsubmitted user words: still stays as it is.
    assert carried.joined(["own", "m1"], ROWS["own"][0] + "\n\n" + MINE, rows) is None


@pytest.mark.parametrize("words,sent", [
    ("And the logs?", "conduit-plugin-" + "c" * 32),              # said on a Watch call, or typed on the Work panel
    ("[Ana is writing.]\nIs it up?", "conduit-plugin-guest-7"),  # a guest's message
    ("Raiden, who coordinates this work, passes on:\nGo.", "conduit-plugin-guest-7"),  # one that quotes a note
])
def test_a_persons_words_the_plugin_sent_are_never_hidden(carried, words, sent):
    rows = {"own": [ROWS["own"]], "p1": [(words, None, {"submission_id": sent})], "p2": [("Thanks.", None, {"submission_id": sent})]}
    for first, then in (("p1", "p2"), ("own", "p1"), ("p1", "own")):
        assert carried.joined([first, then], rows[first][0][0] + "\n\n" + rows[then][0][0], rows) is None


def test_the_notes_it_knows_are_the_ones_the_plugin_writes(carried):
    source = Path(carried.__file__).with_name("work_tool.py").read_text(encoding="utf-8")
    assert 'FOLLOW_UP = "{bot}, who coordinates this work, passes on:\\n{text}"' in source
    assert carried.NOTE_HEAD.match("Raiden answered A3, the ask you sent for this work. Yes.")
    assert not carried.NOTE_HEAD.match("Hi.\nRaiden, who coordinates this work, passes on:\nGo.")


def test_repair_joined_marks_all_kindless_plugin_submission_row(carried, tmp_path):
    """notifier#2167: per-start repair_joined converges stored all-kindless conduit-plugin- joined rows."""
    db = tmp_path / "state.db"
    conn = store(db)
    own2_text = "Herta, who coordinates this work, passes on:\nChecked."
    own2_meta = {"gateway_input_owner": "me", "submission_id": "conduit-plugin-" + "b" * 32}
    put(conn, "own", *ROWS["own"])
    put(conn, "own2", own2_text, None, own2_meta)
    joined_id = put(conn, "own", ROWS["own"][0] + "\n\n" + own2_text, None, None, active=0, compacted=1, absorbed=["own2"])
    conn.execute("UPDATE messages SET display_metadata = '' WHERE id = ?", (joined_id,))
    conn.commit()
    conn.close()

    assert carried.repair_joined(db) == 1
    assert look(db)[joined_id][:2] == ("hidden", {MARK: ["own2"]})
    assert carried.repair_joined(db) == 0
