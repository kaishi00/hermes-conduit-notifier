"""A row Hermes joined from several messages, as a guest reads it (guest_joined): made-up chats in a store laid out as Hermes'."""
import json
import sqlite3

import pytest

from test_guest_chats import KEY, FakeApi, add, chats, guest, ledger, records, turns  # noqa: F401

from conduit_push import guest_joined

HIDDEN = "[Conduit update: made-up hidden note]"
MARK = {turns.REMINDER_MARK: True}
SENT = ("internal_notification", {"submission_id": "conduit-plugin-1"})  # how Hermes keeps what a guest's turn sent
MEI, OWNER = ("[Mei is writing.]\nmine", *SENT), ("The owner's own words", None, None)
UNMARKED = ("[Mei is writing.]\nmine", None, None)
NOTE = ("[Background process p1 ended]", "process_complete", None)
REMINDER = ("[Reminder for Mei: shown in the chat, no reply asked for]\nWater the plants", "internal_notification", MARK)
NAMES = {"g-ayaka": "Ayaka", "g-mei": "Mei"}
BY_MEI = {"id": "g-mei", "name": "Mei"}


class Chat:
    """One chat, its rows in the store and as the API server serves them: no marks and no list of what a row holds."""

    def __init__(self, home, api):
        self.home, self.api, self.served, self.uid = home / "profiles" / "laifu", api, [], 0
        self.home.mkdir(parents=True)
        with self.db() as db:
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT)")
            db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, message_uid TEXT, "
                       "display_kind TEXT, display_metadata TEXT, absorbed_message_uids TEXT, active INTEGER, timestamp REAL)")
            db.execute("INSERT INTO sessions VALUES ('c1', NULL)")

    def db(self):
        return sqlite3.connect(self.home / "state.db")

    def put(self, content, kind=None, meta=None, *, role="user", uid=None, absorbed=None, live=True, chat="c1", at=None):
        self.uid += 1
        uid = uid or f"u{self.uid}"
        with self.db() as db:
            row = db.execute("INSERT INTO messages (session_id, role, content, message_uid, display_kind, display_metadata, "
                             "absorbed_message_uids, active, timestamp) VALUES (?,?,?,?,?,?,?,?,?)",
                             (chat, role, content, uid, kind, json.dumps(meta) if meta else None,
                              json.dumps(absorbed) if absorbed else None, int(live), 100.0 + self.uid if at is None else at)).lastrowid
        if live:
            self.served.append({"id": row, "role": role, "content": content, "timestamp": 100.0 + row, "display_kind": kind})
        return uid

    def join(self, *parts, kind=None, content=None, keep=True, chat="c1", into="c1"):
        """The parts as a compaction leaves them (archived), and the one row that holds them."""
        uids = [self.put(*part, live=False, chat=chat) if keep else f"gone{n}" for n, part in enumerate(parts)]
        text = "\n\n".join(part[0] for part in parts) if content is None else content
        self.put(text, kind, uid=uids[0], absorbed=uids[1:], chat=into)
        return uids

    def read(self, before=None, who=None):
        self.api.routes["/api/sessions/c1/messages"] = {"data": self.served, "session_id": "c1", "pagination": {"has_more": False}}
        return chats.page_for(who or guest(), "c1", before, self.ledger, self.home, names=NAMES)

    def page(self, who=None):
        return self.read(who=who)["messages"]

    def seen(self, who=None):
        return [(m["role"], m.get("author"), m["text"]) for m in self.page(who)]


@pytest.fixture
def chat(tmp_path, ledger, monkeypatch):  # noqa: F811
    api = FakeApi()
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: (api.url, KEY))
    made = Chat(tmp_path / "hermes", api)
    made.ledger = ledger
    add(ledger, "c1", "owner")
    yield made
    api.close()


O, M, NOBODY = ("user", "owner", OWNER[0]), ("user", BY_MEI, "mine"), ("assistant", None, "Water the plants")
BEN = ("[Ben is writing.]\nben's", *SENT)


@pytest.mark.parametrize("parts,shown", [
    (((HIDDEN, "hidden", None), OWNER), [O]),
    (((HIDDEN, "hidden", None), MEI), [M]),
    ((MEI, (HIDDEN, "hidden", None)), [M]),
    ((MEI, (HIDDEN, "hidden", None), OWNER), [M, O]),
    ((REMINDER, MEI), [NOBODY, M]),
    ((MEI, REMINDER), [M, NOBODY]),
    ((NOTE, MEI), [M]),                      # a note to the bot is nobody's in the chat: never the owner's words
    ((MEI, NOTE, OWNER), [M, O]),
    ((NOTE, (NOTE[0] + " again", *NOTE[1:])), []),
    ((MEI, OWNER), [M, O]),
    ((OWNER, MEI), [O, M]),
    ((OWNER, UNMARKED), [O, M]),
    ((OWNER, BEN, MEI), [O, ("user", {"name": "Ben"}, "ben's"), M]),
    ((OWNER, MEI, ("And this", None, None)), [O, M, ("user", "owner", "And this")]),
    ((MEI, ("[Mei is writing.]\nmore of mine", *SENT)), [M, ("user", BY_MEI, "more of mine")]),
    ((OWNER, ("Second paragraph\n\nand third", None, None)), [O, ("user", "owner", "Second paragraph\n\nand third")]),
    (((HIDDEN, "hidden", None), REMINDER), [NOBODY]),
])
def test_a_joined_row_shows_each_message_it_holds_under_its_own_writer(chat, parts, shown):
    chat.join(*parts)
    assert chat.seen() == shown


@pytest.mark.parametrize("kind", ["hidden", None])
def test_hidden_messages_joined_together_stay_hidden(chat, kind):
    chat.join((HIDDEN, "hidden", None), (HIDDEN + " again", "hidden", None), kind=kind)
    assert chat.seen() == []


def test_marks_a_compaction_took_off_an_archived_copy_dont_unhide_it(chat):
    uids = chat.join((HIDDEN, "hidden", None), OWNER)
    chat.put(HIDDEN, None, uid=uids[0], live=False)
    assert chat.seen() == [("user", "owner", OWNER[0])]


@pytest.mark.parametrize("why", ["an original is gone", "the text isn't its originals'", "only another chat has them"])
def test_what_cannot_be_taken_apart_is_left_out_and_the_rest_stays(chat, why):
    chat.put("Before", None)
    if why == "an original is gone":
        chat.join((HIDDEN, "hidden", None), MEI, keep=False)
    elif why == "the text isn't its originals'":
        chat.join((HIDDEN, "hidden", None), MEI, content=HIDDEN + " changed\n\n" + MEI[0])
    else:
        chat.join((HIDDEN, "hidden", None), MEI, chat="another")
    chat.put("After", role="assistant")
    known = [M] if why == "the text isn't its originals'" else []  # the store has that message itself
    assert chat.seen() == [("user", "owner", "Before"), *known, ("assistant", None, "After")]


@pytest.mark.parametrize("parts,shown", [
    ((REMINDER, MEI), [NOBODY, M]),
    ((REMINDER, MEI, OWNER), [NOBODY, M, O]),
    (((HIDDEN, "hidden", None), MEI), [("user", BY_MEI, "mine")]),
])
def test_a_joined_row_that_names_none_of_its_messages_is_taken_apart_too(chat, parts, shown):
    """As Hermes keeps a reminder joined with the message after it: the first one's id, kind and marks, and no list."""
    chat.put("Before", live=False)
    uids = [chat.put(*part, live=False) for part in parts]
    chat.put("A later one", live=False)
    chat.put("\n\n".join(part[0] for part in parts), *parts[0][1:], uid=uids[0])
    if parts[0][1] == "hidden":
        chat.served[-1]["display_kind"] = None  # a join can take the kind off
    assert chat.seen() == shown


@pytest.mark.parametrize("between", ["a reply", "other words", "nothing after"])
def test_one_that_names_none_and_doesnt_add_up_is_left_out(chat, between):
    first = chat.put(*REMINDER, live=False)
    if between == "a reply":
        chat.put("Sure", role="assistant", live=False)
        chat.put(*MEI, live=False)
    elif between == "other words":
        chat.put("Something else", live=False)
    chat.put(REMINDER[0] + "\n\n" + MEI[0], *REMINDER[1:], uid=first)
    assert chat.seen() == []


def test_one_message_with_paragraphs_and_an_archived_copy_stays_whole(chat):
    text = "First paragraph\n\nsecond"
    uid = chat.put(text, live=False)
    chat.put("Another", live=False)
    chat.put(text, uid=uid)
    assert chat.seen() == [("user", "owner", text)]


def test_a_message_a_compaction_folded_into_its_summary_is_shown_by_its_own_copy(chat):
    """As one in the middle of a turn leaves it: the summary's own row, whose list has the turn's message."""
    asked = chat.put(*MEI, live=False)
    marker = guest_joined.carried_display.artifacts_index.SUMMARY_END_MARKER
    chat.put(f"[CONTEXT COMPACTION] They talked.\n\n{marker}\n\nThe task under way:\n{MEI[0]}", uid="summary", absorbed=[asked])
    chat.served[-1]["content"] = "The task under way:\n" + MEI[0]
    assert chat.seen() == [M]


def test_of_a_row_that_cant_be_taken_apart_the_messages_the_store_has_are_shown(chat):
    known, hidden = chat.put(*MEI, live=False), chat.put(HIDDEN, "hidden", live=False)
    chat.put("\n\n".join((MEI[0], HIDDEN, "Not known")), uid=known, absorbed=[hidden, "gone"])
    assert chat.seen() == [M]


def test_of_a_row_kept_as_hidden_that_cant_be_taken_apart_its_own_message_stays_out(chat):
    own, other = chat.put(*OWNER, live=False), chat.put(*MEI, live=False)
    chat.put("Not their words", "hidden", uid=own, absorbed=[other])
    assert chat.seen() == [M]


def test_a_picture_sent_with_a_message_in_a_joined_row_is_no_text(chat):
    parts = [{"type": "text", "text": MEI[0]}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    sent = chat.put("\x00json:" + json.dumps(parts), *SENT, live=False)
    note = chat.put(HIDDEN, "hidden", live=False)
    chat.put(HIDDEN + "\n\n" + MEI[0] + "\n[image]", uid=note, absorbed=[sent])
    page = chat.page()
    assert [(m["author"], m["text"], m["missing_pictures"]) for m in page] == [(BY_MEI, "mine", 1)]


def test_a_chat_that_went_on_under_a_new_id_finds_its_first_messages(chat):
    with chat.db() as db:
        db.execute("INSERT INTO sessions VALUES ('c0', NULL)")
        db.execute("UPDATE sessions SET parent_session_id='c0' WHERE id='c1'")
    chat.join((HIDDEN, "hidden", None), MEI, chat="c0")
    assert chat.seen() == [("user", BY_MEI, "mine")]


def test_a_summary_folded_into_the_row_is_no_part_of_it(chat):
    marker = guest_joined.carried_display.artifacts_index.SUMMARY_END_MARKER
    chat.join((HIDDEN, "hidden", None), MEI, content=f"[CONTEXT COMPACTION] They talked.\n\n{marker}\n\n{HIDDEN}\n\n{MEI[0]}")
    assert chat.seen() == [("user", BY_MEI, "mine")]


def test_messages_that_stand_alone_and_their_ids_are_as_before(chat):
    for part in (OWNER, MEI, REMINDER, (HIDDEN, "hidden", None), ("Two\n\n[Mei is writing.]\nparagraphs the owner typed", None, None)):
        chat.put(*part)
    chat.put("An answer", role="assistant")
    chat.join((HIDDEN, "hidden", None), MEI)
    page = chat.page()
    assert [(m["role"], m.get("author"), m["text"]) for m in page] == [
        ("user", "owner", OWNER[0]), ("user", BY_MEI, "mine"), ("assistant", None, "Water the plants"),
        ("user", "owner", "Two\n\n[Mei is writing.]\nparagraphs the owner typed"), ("assistant", None, "An answer"),
        ("user", BY_MEI, "mine")]
    assert [m["id"] for m in page] == [row["id"] for row in chat.served if row["display_kind"] != "hidden"], "one shown of a row keeps its id"


def test_a_private_guests_joined_words_are_theirs(chat):
    add(chat.ledger, "c2", "g-mei", mode="private")
    chat.join(REMINDER, MEI)
    chat.api.routes["/api/sessions/c2/messages"] = {"data": chat.served, "pagination": {"has_more": False}}
    page = chats.page_for(guest("g-mei", mode="private"), "c2", None, chat.ledger, chat.home, names=NAMES)
    assert [(m.get("author"), m["text"]) for m in page["messages"]] == [(None, "Water the plants"), (BY_MEI, "mine")]


@pytest.mark.parametrize("broken", ["not a database", "missing"])
def test_a_store_that_cannot_be_read_shows_nothing_and_asks_again(chat, broken):
    chat.join((HIDDEN, "hidden", None), MEI)
    path = chat.home / "state.db"
    path.unlink()
    if broken != "missing":
        path.write_bytes(b"not a database" * 100)
    with pytest.raises(chats.GuestRefused) as refused:
        chat.page()
    assert refused.value.code == "unavailable" and (broken != "missing" or not path.exists())


def test_a_row_the_store_doesnt_have_is_left_out(chat):
    chat.put("Kept")
    chat.served.append({"id": 999, "role": "user", "content": HIDDEN, "timestamp": 1.0})
    assert chat.seen() == [("user", "owner", "Kept")]


def test_a_hermes_that_keeps_no_such_list_reads_as_before(chat):
    chat.put(*MEI)
    with chat.db() as db:
        db.execute("ALTER TABLE messages DROP COLUMN absorbed_message_uids")
    assert chat.seen() == [("user", BY_MEI, "mine")]


def test_each_keeps_its_own_time_and_a_whole_ascending_id_that_stays(chat):
    chat.put("Before")
    chat.join(OWNER, MEI, REMINDER)
    chat.put("After", role="assistant")
    page = chat.page()
    ids = [m["id"] for m in page]
    assert len(page) == 5 and ids == sorted(set(ids)) and all(type(i) is int and 0 < i < 2 ** 53 for i in ids)
    times = [m["at"] for m in page[1:4]]
    assert times == sorted(set(times)), "a client dates a message it sent by its own time"
    assert [m["id"] for m in chat.page()] == ids
    chat.put("Newer")
    assert [m["id"] for m in chat.page()][:5] == ids


def test_paging_walks_through_joined_rows_and_misses_and_repeats_nothing(chat):
    said = []
    for n in range(30):
        chat.join((f"[Mei is writing.]\nm{n}", *SENT), (HIDDEN + str(n), "hidden", None), (f"o{n}", None, None), (f"[Mei is writing.]\nn{n}", *SENT))
        chat.put(f"a{n}", role="assistant")
        said += [f"m{n}", f"o{n}", f"n{n}", f"a{n}"]
    seen, before = [], None
    for _ in range(20):
        page = chat.read(before)
        rows = page["messages"]
        assert len(rows) <= 40 and (before is None or all(m["id"] < before for m in rows))
        seen = [(m["id"], m["text"]) for m in rows] + seen
        if not page["more"]:
            break
        before = rows[0]["id"]
    assert [text for _, text in seen] == said and len({i for i, _ in seen}) == len(said)


@pytest.mark.parametrize("cut", range(1, 5))
def test_a_page_can_start_at_any_message_of_a_joined_row(chat, cut):
    """The lane drops a page's oldest messages until it fits an envelope: the client asks on from what it got."""
    chat.put("Before")
    chat.join(OWNER, MEI, REMINDER)
    chat.put("After", role="assistant")
    whole = chat.page()
    assert chat.read(whole[cut]["id"])["messages"] == whole[:cut]


def test_an_id_a_client_had_from_before_the_chat_had_a_joined_row_still_pages(chat):
    """In ids below it, or the client would drop them: of a joined row, then, the last message it holds."""
    chat.join(OWNER, MEI)
    for n in range(3):
        chat.put(f"m{n}")
    old = chat.served[-1]["id"]
    assert min(m["id"] for m in chat.page()) > old
    older = chat.read(old)["messages"]
    assert [m["text"] for m in older] == ["mine", "m0", "m1"] and all(m["id"] < old for m in older)


@pytest.mark.parametrize("where", ["c0", "c1"])
def test_every_page_has_the_same_kind_of_ids_across_the_sessions_a_chat_went_on_from(chat, where):
    with chat.db() as db:
        db.execute("INSERT INTO sessions VALUES ('c0', NULL)")
        db.execute("UPDATE sessions SET parent_session_id='c0' WHERE id='c1'")
    for name in ("c0", "c1"):
        for n in range(50):
            chat.put(f"{name} {n}", chat=name)
        if name == where:
            chat.join(OWNER, MEI, chat=name, into=name)
    seen, before = [], None
    while True:
        page = chat.read(before)
        rows = page["messages"]
        assert before is None or all(m["id"] < before for m in rows)
        seen = rows + seen
        if not page["more"]:
            break
        before = rows[0]["id"]
    assert len(seen) == 102 and [m["id"] for m in seen] == sorted({m["id"] for m in seen})


@pytest.mark.parametrize("parts,shown", [(((HIDDEN, "hidden", None), MEI), [M]), (((HIDDEN, "hidden", None), OWNER), [O]),
                                         (((HIDDEN, "hidden", None), (HIDDEN, "hidden", None)), [])])
def test_a_joined_row_kept_as_hidden_still_shows_the_messages_that_are_not(chat, parts, shown):
    chat.join(*parts, kind="hidden")
    chat.put(HIDDEN, "hidden")
    assert chat.seen() == shown


def test_context_hermes_added_to_a_message_sent_with_a_picture_is_no_ones_words(chat):
    asked = "[Mei is writing.]\nlook at this"
    chat.join(REMINDER, (asked + "\n\nRecalled: made-up context", SENT[0], {**SENT[1], "typed_ask": asked}))
    assert chat.seen() == [NOBODY, ("user", BY_MEI, "look at this")]


def test_words_that_quote_a_summarys_end_are_whole(chat):
    marker = guest_joined.carried_display.artifacts_index.SUMMARY_END_MARKER
    text = f"[Mei is writing.]\nwhat does\n{marker}\nmean?"
    chat.join((HIDDEN, "hidden", None), (text, *SENT))
    assert chat.seen() == [("user", BY_MEI, text.partition("\n")[2])]


def test_a_page_of_rows_that_cant_be_shown_goes_on_to_older_ones(chat):
    chat.put("The first")
    for n in range(45):
        chat.join((HIDDEN, "hidden", None), MEI, keep=False)
    page = chat.read()
    assert [m["text"] for m in page["messages"]] == ["The first"] and not page["more"]


LOOKS = [REMINDER[0] + "\n\n" + MEI[0], MEI[0] + "\n\n" + BEN[0], MEI[0] + "\n\n" + REMINDER[0]]


@pytest.mark.parametrize("text", LOOKS)
def test_one_with_another_writers_line_inside_and_no_originals_is_left_out(chat, text):
    chat.put("Kept")
    chat.put(text, *REMINDER[1:] if text.startswith("[Rem") else SENT)
    assert chat.seen() == [("user", "owner", "Kept")]


def test_a_list_that_cant_be_read_is_made_up_for_by_the_stored_messages(chat):
    chat.join((HIDDEN, "hidden", None), MEI)
    with chat.db() as db:
        db.execute("UPDATE messages SET absorbed_message_uids='not a list' WHERE absorbed_message_uids IS NOT NULL")
    assert chat.seen() == [M]


def test_one_message_with_such_a_line_stays_once_the_ledger_has_it_and_a_copy_is_no_proof(chat):
    text = MEI[0] + "\n\n[Ben is writing.]\nquoted by an older version"
    uid = chat.put(text, *SENT)
    chat.put(text, *SENT, uid=uid, live=False)  # as a compaction copies a joined row too
    assert chat.seen() == []
    chat.ledger.begin("t1", "g-mei", "c1", "laifu", prompt_sha=turns.prompt_digest(text))
    (_, author, shown), = chat.seen()
    assert author == BY_MEI and "Guest text: [Ben is writing.]" in shown


def test_a_list_that_misses_one_of_its_messages_is_filled_from_the_stored_ones(chat):
    uids = [chat.put(*part, live=False) for part in (REMINDER, MEI, OWNER)]
    chat.put("\n\n".join(p[0] for p in (REMINDER, MEI, OWNER)), *REMINDER[1:], uid=uids[0], absorbed=uids[2:])
    assert chat.seen() == [NOBODY, M, O]


def test_a_reminder_a_summary_was_folded_into_is_still_the_bots(chat):
    """As Hermes' own compaction leaves one that was the first message it kept: the API server serves its words alone."""
    uid = chat.put(*REMINDER, live=False)
    marker = guest_joined.carried_display.artifacts_index.SUMMARY_END_MARKER
    chat.put(f"[CONTEXT COMPACTION] They talked.\n\n{marker}\n\n{REMINDER[0]}", uid=uid)
    chat.served[-1].update(content=REMINDER[0], display_kind=None)
    chat.put(*MEI)
    assert chat.seen() == [NOBODY, M]


def test_a_hidden_message_whose_kept_row_lost_its_mark_stays_hidden(chat):
    uid = chat.put(HIDDEN, "hidden", live=False)
    chat.put(HIDDEN, uid=uid)
    chat.put(*MEI)
    assert chat.seen() == [M]


def test_every_page_of_a_chat_has_the_same_kind_of_ids(chat):
    """An archived joined row between two the chat kept is no row of it."""
    for n in range(30):
        chat.put(f"m{n}")
    chat.join(OWNER, MEI)
    with chat.db() as db:
        db.execute("UPDATE messages SET active=0 WHERE absorbed_message_uids IS NOT NULL")
    chat.served.pop()
    for n in range(30, 60):
        chat.put(f"m{n}")
    newest = chat.read()
    older = chat.read(newest["messages"][0]["id"])
    assert [m["text"] for m in older["messages"] + newest["messages"]] == [f"m{n}" for n in range(60)]
    assert [m["id"] for m in older["messages"] + newest["messages"]] == [row["id"] for row in chat.served]


def test_a_page_of_a_long_chat_looks_each_message_up_once(chat, monkeypatch):
    """What a page costs grows with the chat, not with its joined rows times its length."""
    for n in range(60):
        chat.join((HIDDEN + str(n), "hidden", None), (f"[Mei is writing.]\nm{n}", *SENT))
    asked = []
    opened = guest_joined._open

    def counted(home):
        conn = opened(home)
        conn.set_trace_callback(asked.append)
        return conn
    monkeypatch.setattr(guest_joined, "_open", counted)
    assert len(chat.page()) == 40
    whole = [sql for sql in asked if "WHERE session_id IN" in sql]
    assert len(whole) == 2, whole  # where each message is, and the rows the chat keeps
