"""Pulse's chat stays small without Hermes' compaction (pulse_transcript, notifier issue 2170)."""

import contextlib
import sqlite3
import time

import pytest

from test_pulse import FIXTURE_SCHEMA, SID, StateDB, host, live, pulse, store  # noqa: F401 (live is a fixture)

transcript = pulse.transcript
BIG = "x" * 10_000


class Store:
    """The two calls set_aside makes, on the tests' state.db, as Hermes makes them."""

    def __init__(self, path, tips=None):
        self.path, self.tips, self.calls = path, tips or {}, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def get_compression_tip(self, sid):
        return self.tips.get(sid, sid)

    def archive_and_compact(self, sid, messages, *, covered_ids):
        self.calls.append((sid, messages, covered_ids))
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            rest = conn.execute("SELECT role, content, timestamp, display_kind FROM messages WHERE session_id=? AND "
                                f"active=1 AND id NOT IN ({','.join('?' * len(covered_ids))}) ORDER BY id",
                                (sid, *covered_ids)).fetchall()
            conn.execute("UPDATE messages SET active=0, compacted=1 WHERE session_id=? AND active=1", (sid,))
            conn.executemany("INSERT INTO messages(session_id, role, content, timestamp, display_kind) VALUES(?,?,?,?,?)",
                             [(sid, m["role"], m["content"], time.time(), m["display_kind"]) for m in messages]
                             + [(sid, *row) for row in rest])


@pytest.fixture
def chat(live, tmp_path, monkeypatch):  # noqa: F811
    live.db = StateDB(tmp_path, FIXTURE_SCHEMA)
    live.db.session()
    live.home = tmp_path
    live.hermes = Store(live.db.path)
    monkeypatch.setattr(transcript.hermes_store, "open_store", lambda home: live.hermes)
    monkeypatch.setattr(transcript.hermes_store, "can", lambda method: True)
    return live


def pulse_turn(chat, n, size=BIG, sid=SID):
    tag = f"p{n:08x}-1"
    ask = f"Pulse report {tag}. {size}"
    chat.store.add_attempt(attempt_id=f"{n}:1", item_id=str(n), attempt=1, kind="report", tag=tag, text=ask,
                           session_key=sid)
    chat.store.update_attempt(f"{n}:1", state=store.DELIVERED)
    chat.db.message("user", ask, sid=sid, display_kind="hidden")
    chat.db.message("assistant", f"report {n}", sid=sid)


def texts(chat, sid=SID):
    return [row["content"][:22] for row in pulse.hermes.live_rows(chat.home, sid)]


def test_old_turns_go_and_the_newest_and_the_users_stay(chat):
    pulse_turn(chat, 1)
    chat.db.message("user", "Leave work out on Sundays.")
    chat.db.message("assistant", "I will.")
    for n in range(2, 9):
        pulse_turn(chat, n)
    assert transcript.set_aside(chat.home, SID) == 12
    assert texts(chat)[2:] == ["Leave work out on Sund", "I will.",
                               "Pulse report p00000007", "report 7", "Pulse report p00000008", "report 8"]
    (sid, note, _), = chat.hermes.calls
    assert sid == SID and [m["role"] for m in note] == ["user", "assistant"]
    assert all(m["display_kind"] == "hidden" for m in note) and note[0]["_compressed_summary"] is True
    # Pulse finds a reply it set aside, as it does after Hermes' own compaction.
    assert pulse.hermes.find_turn(chat.home, chat_id=SID, tag="p00000001-1", since=0).reply == "report 1"
    assert transcript.set_aside(chat.home, SID) == 0  # it fits now


def test_a_chat_that_fits_and_one_the_user_filled_are_left_alone(chat):
    for n in range(5):
        pulse_turn(chat, n)
    for _ in range(20):
        chat.db.message("user", BIG)
        chat.db.message("assistant", BIG)
    assert transcript.set_aside(chat.home, SID) == 0 and not chat.hermes.calls


def test_the_newest_turn_stays_however_long(chat):
    pulse_turn(chat, 1)
    pulse_turn(chat, 2, size="x" * 70_000)
    assert transcript.set_aside(chat.home, SID) == 2
    assert texts(chat)[-2:] == ["Pulse report p00000002", "report 2"]
    assert transcript.set_aside(chat.home, SID) == 0  # nothing older left, the note included


@pytest.mark.parametrize("head", [transcript.NOTE_HEAD, "[CONTEXT COMPACTION] Earlier turns:", "[CONTEXT SUMMARY]: Earlier turns:",
                                  pulse.hermes._MERGED_PRIOR_HEADER])
def test_what_the_user_quotes_and_hermes_own_summary_stay(chat, head):
    for n in range(8):
        pulse_turn(chat, n)
    # The user pastes a whole ask back; Hermes joined its summary with one.
    chat.db.message("user", f"What is this? Pulse report p00000001-1. {BIG}")
    chat.db.message("assistant", "A report.")
    chat.db.message("user", f"{head} The user moves in May.\n\nPulse report p00000001-1. {BIG}",
                    display_kind="hidden")
    assert transcript.set_aside(chat.home, SID) == 12
    assert texts(chat)[-3:] == ["What is this? Pulse re", "A report.", head[:22]]


def test_a_report_that_quotes_a_summarys_heading_still_goes(chat):
    for n in range(8):
        pulse_turn(chat, n, size=f"From a chat: [CONTEXT SUMMARY]: old. [CONTEXT COMPACTION] {BIG}")
    assert transcript.set_aside(chat.home, SID) == 12


def test_the_note_is_no_news_to_a_memory_provider(chat):
    for n in range(8):
        pulse_turn(chat, n)
    transcript.set_aside(chat.home, SID)
    note = chat.hermes.calls[0][1]
    said = {"role": "user", "content": "I moved."}
    assert transcript.room_memory.without_pulse(chat.home, [*note, said]) == [said]
    assert transcript.room_memory.without_pulse(chat.home, note) == []


def test_a_hermes_that_cant_is_left_alone(chat, monkeypatch):
    for n in range(8):
        pulse_turn(chat, n)
    monkeypatch.setattr(transcript.hermes_store, "can", lambda method: False)
    assert transcript.set_aside(chat.home, SID) == 0


def test_the_last_note_goes_with_the_next_ones(chat):
    for round_ in range(3):
        for n in range(8):
            pulse_turn(chat, round_ * 8 + n)
        assert transcript.set_aside(chat.home, SID)
        rows = pulse.hermes.live_rows(chat.home, SID)
        assert sum(transcript._is_note(row) for row in rows) == 1 and len(rows) == 6


def test_a_user_quoting_a_report_keeps_their_message(chat):
    for n in range(8):
        pulse_turn(chat, n)
    chat.db.message("user", "Why did Pulse say p00000001-1?")
    assert transcript.set_aside(chat.home, SID)
    assert texts(chat)[-1] == "Why did Pulse say p000"


def test_hermes_newest_session_of_the_chat_is_the_one_trimmed(chat):
    chat.db.session("tip", parent=SID)
    chat.hermes.tips = {SID: "tip"}
    for n in range(8):
        pulse_turn(chat, n, sid="tip")
    assert transcript.set_aside(chat.home, SID) == 12 and chat.hermes.calls[0][0] == "tip"


def test_a_turn_trims_the_chat_before_it_goes(chat, monkeypatch):
    for n in range(8):
        pulse_turn(chat, n)
    seen = []
    monkeypatch.setattr(pulse.host, "send", lambda *a, **k: seen.append(len(texts(chat))) or host.Sent(True, "streaming"))
    pulse._send(chat.store, kind=pulse.PROBE, chat_id=SID, text=lambda tag: pulse.PROBE_TEXT.format(tag=tag))
    assert seen == [6]


def test_a_running_turn_is_never_trimmed_under(chat, monkeypatch):
    for n in range(8):
        pulse_turn(chat, n)
    monkeypatch.setattr(pulse, "_started", {(SID, "t1"): time.time()})
    pulse._set_aside(chat.store, SID)
    assert not chat.hermes.calls
    pulse.turn_ended(SID, "t1")
    for n in (90, 91):  # two attempts in flight: another than the one about to go
        chat.store.add_attempt(attempt_id=f"{n}:1", item_id=str(n), attempt=1, kind="report", tag=f"p{n:08x}-1",
                               text="t", session_key=SID)
    pulse._set_aside(chat.store, SID)
    assert not chat.hermes.calls


def test_the_turn_still_goes_when_trimming_fails(chat, monkeypatch):
    def broken(home):
        raise RuntimeError("locked")

    for n in range(8):
        pulse_turn(chat, n)
    monkeypatch.setattr(transcript.hermes_store, "open_store", broken)
    row = pulse._send(chat.store, kind=pulse.PROBE, chat_id=SID, text=lambda tag: pulse.PROBE_TEXT.format(tag=tag))
    assert row["state"] == store.SUBMITTED and len(chat.sent()) == 1
