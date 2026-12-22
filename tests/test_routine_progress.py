"""Routine peer signals carry no user text and never start a turn."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from test_work import (BOT_CHAT, NAHIDA_CHAT, as_bot, bots, call, hermes, home, on, store_mod,  # noqa: F401
                       submitted_to, work)
from test_work_links import KAZUHA_CHAT, as_home, far  # noqa: F401


def ask(bots, hermes, monkeypatch):
    assert call("work_ask", {"bot": "nahida", "text": "Verify staging"})["ok"]
    work.flush_wakes()
    hermes.calls.clear()
    as_bot(monkeypatch, bots, "nahida")
    return store_mod.Store(bots["hermes"])


def ping(**extra):
    return call("work_reply", {"ref": "A1", "open": True, "routine": True, **extra}, session_id=NAHIDA_CHAT)


def test_pending_without_wake_until_replayed_then_retired(bots, hermes, monkeypatch):
    store = ask(bots, hermes, monkeypatch)
    assert ping()["ok"] and ping()["ok"]
    work.flush_wakes()
    assert not hermes.named("prompt.submit")
    assert len(store.routine_pending()) == 1 and store.get("A1").status == "waiting"
    assert not store_mod.Store(bots["nahida"]).routine_pending()
    as_bot(monkeypatch, bots, "hermes")
    current = {"role": "user", "content": "Status?"}
    note = work.digest(BOT_CHAT, history=[current])
    assert note.count("Routine peer progress") == 1 and "A1 still working" in note
    work.work_replay.clear()  # no process memory required; render alone isn't delivery
    assert "A1 still working" in work.digest(BOT_CHAT, history=[current])
    for prior in [dict(current, content=note, api_content=note + "\n\nother"),
                  dict(current, api_content="Status?\n\n" + note[:-3]),
                  dict(current, api_content="Status?\n\n" + note, _compressed_summary=True)]:
        assert "A1 still working" in work.digest(BOT_CHAT, history=[prior, current])
    sent = dict(current, api_content="Status?\n\n" + note)
    assert "A1 still working" not in work.digest(BOT_CHAT, history=[sent, current])
    assert not store.routine_pending() and not hermes.named("prompt.submit")


@pytest.mark.parametrize("text", ["Blocked", "Need a choice?", "Approved", "Correction", "Depends on W1", "Urgent", "Still running"])
def test_any_words_override_routine_and_go_immediately(bots, hermes, monkeypatch, text):
    store = ask(bots, hermes, monkeypatch)
    assert ping(text=text)["ok"] and not store.routine_pending()
    work.flush_wakes()
    message, = submitted_to(hermes, BOT_CHAT)
    assert text in message["text"]


def test_answer_wins_and_no_revival_or_duplicate_wake(bots, hermes, monkeypatch):
    store = ask(bots, hermes, monkeypatch)
    assert ping()["ok"]
    pending, = store.routine_pending()
    assert call("work_reply", {"ref": "A1", "text": "Checked: safe."}, session_id=NAHIDA_CHAT)["ok"]
    assert not store.routine_pending()
    assert not store.routine_progress(pending["ask_id"], pending["peer"])
    work.flush_wakes()
    message, = submitted_to(hermes, BOT_CHAT)
    assert "Checked: safe." in message["text"] and "Routine peer progress" not in message["text"]
    work.flush_wakes()
    assert len(submitted_to(hermes, BOT_CHAT)) == 1


def test_restart_concurrent_ack_and_cancel(bots, hermes, monkeypatch):
    store = ask(bots, hermes, monkeypatch)
    assert ping()["ok"]
    pending = store.routine_pending()
    item, = pending
    other = store_mod.Store(bots["hermes"])
    assert not other.routine_progress(item["ask_id"], "different-peer")
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(store.routine_seen, pending)
        newer = pool.submit(other.routine_progress, item["ask_id"], item["peer"])
        old.result()
        assert newer.result()
    after, = other.routine_pending()
    assert after["receipt"] != item["receipt"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        close = pool.submit(store.update, "A1", closed_at=1, status="stopped")
        later = pool.submit(other.routine_progress, item["ask_id"], item["peer"])
        assert close.result()
        later.result()
    assert not other.routine_pending()


def test_coalesced_status_cannot_use_up_the_last_slot_for_a_blocker(bots, hermes, monkeypatch):
    store = ask(bots, hermes, monkeypatch)
    monkeypatch.setattr(work, "ASK_PAIR_PER_HOUR", 1)
    assert ping()["ok"] and ping()["ok"]
    assert ping(text="Blocked. Hold release.")["ok"] and not store.routine_pending()
    assert ping(text="more")["error"] == "busy"
    work.flush_wakes()
    message, = submitted_to(hermes, BOT_CHAT)
    assert "Hold release" in message["text"]


def test_urgent_text_while_buffered_still_wakes(bots, hermes, monkeypatch):
    store = ask(bots, hermes, monkeypatch)
    assert ping()["ok"]
    assert ping(text="Hold release. New blocker.")["ok"]
    work.flush_wakes()
    message, = submitted_to(hermes, BOT_CHAT)
    assert "Hold release" in message["text"] and not store.routine_pending()
    assert store.get("A1").status == "waiting"
    assert not call("work_reply", {"ref": "A1", "open": True, "routine": "yes"}, session_id=NAHIDA_CHAT)["ok"]
    assert not call("work_reply", {"ref": "A1", "routine": True}, session_id=NAHIDA_CHAT)["ok"]


def test_open_as_a_string_waits_too_and_routine_must_be_true(bots, hermes, monkeypatch):
    store = ask(bots, hermes, monkeypatch)
    refused = call("work_reply", {"ref": "A1", "open": "true", "routine": "true"}, session_id=NAHIDA_CHAT)
    assert refused["error"] == "missing" and not store.routine_pending()
    assert call("work_reply", {"ref": "A1", "open": "true", "routine": True}, session_id=NAHIDA_CHAT)["ok"]
    work.flush_wakes()
    assert len(store.routine_pending()) == 1 and not hermes.named("prompt.submit")


def test_uncertain_buffer_availability_delivers_normally(bots, hermes, monkeypatch):
    ask(bots, hermes, monkeypatch)
    monkeypatch.setattr(store_mod.Store, "routine_progress", lambda *a: (_ for _ in ()).throw(sqlite3.Error()))
    assert ping()["ok"]
    work.flush_wakes()
    message, = submitted_to(hermes, BOT_CHAT)
    assert work.ROUTINE_TEXT in message["text"]


def test_linked_progress_uses_existing_envelope_and_checks_payload(bots, hermes, monkeypatch, far):
    assert call("work_ask", {"bot": "Kazuha on Linux", "text": "Verify staging"})["ok"]
    far.flush()
    work.flush_wakes()
    hermes.calls.clear()
    as_home(monkeypatch, far.kazuha)
    sent = call("work_reply", {"ref": "A1", "open": True, "routine": True}, session_id=KAZUHA_CHAT)
    assert sent["ok"] and "queued for" in sent["note"] and "older" in sent["note"] and "Told" not in sent["note"]
    far.flush()
    work.flush_wakes()
    assert not submitted_to(hermes, BOT_CHAT)
    store = store_mod.Store(bots["hermes"])
    item, = store.routine_pending()
    tell = next(body for _, _, body in far.sent if "-idle-" in body.get("id", ""))
    assert len(tell["id"]) <= 64
    assert not work._progress_ask(bots["hermes"], "lnk_linux_0001", dict(tell, text="Urgent: wait"))
    assert call("work_reply", {"ref": "A1", "text": "Staging passed."}, session_id=KAZUHA_CHAT)["ok"]
    far.flush()
    work.flush_wakes()
    assert not store.routine_pending() and item["ref"] == "A1"
    assert "Staging passed." in submitted_to(hermes, BOT_CHAT)[0]["text"]
