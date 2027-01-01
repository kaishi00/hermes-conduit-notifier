"""A provider's opt-in interest can give the candidate list context only."""

import json
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from test_pulse import FIXTURE_SCHEMA, SID, StateDB, pulse, report, store
from test_pulse_candidates import FOUND, candidates, deliver, learning, listed, reporting  # noqa: F401
from test_pulse_followup import CHAT, live  # noqa: F401

interests = report.pulse_interests
TOPICS = ["pottery", "陶芸", "art"]
PAST = "2024-01-02"
HEADING = "## Earlier interest"


@pytest.fixture
def opted(reporting, monkeypatch):
    p = reporting
    p.store.set("memory", True)
    p.store.set("report_profiles", "this")
    p.store.set("time_zone", "UTC")
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: p.home)
    p.config = p.home / "config.yaml"
    p.config.write_text(json.dumps({"memory": {"provider": "example", "pulse_topics": TOPICS}}))
    p.loads, p.reads = [], []
    p.pairs = tuple({"topic": topic, "date": PAST} for topic in TOPICS)

    def read(**kwargs):
        p.reads.append(kwargs)
        return p.pairs

    def load(name):
        p.loads.append(name)
        return p.provider

    p.provider = types.SimpleNamespace(pulse_interests=read)
    monkeypatch.setitem(sys.modules, "agent.memory_provider",
                        types.SimpleNamespace(is_core_memory_provider=lambda name: name == "builtin"))
    monkeypatch.setitem(sys.modules, "plugins.memory", types.SimpleNamespace(load_memory_provider=load))
    p.gather = lambda **kwargs: report.gather(p.home, p.store, home_chat_id=SID, now=time.time(),
                                             keyed=True, interests=True, **kwargs)
    return p


@pytest.mark.parametrize("muted", [False, True])
def test_an_interest_is_a_regular_chat_pick_once_and_only_if_unmuted(opted, muted):
    p, now = opted, time.time()
    due = (datetime.fromtimestamp(now, timezone.utc) + timedelta(days=2)).date().isoformat()
    if muted:
        p.store.add_lesson({"kind": store.NOTICED, "what": learning.RULE, "value": "Deploy", "profile": "",
                            "chat_id": CHAT, "cause": "not relevant", "created_at": now - 120})
    p.db.message("user", f"ＰＯＴＴＥＲＹ and 陶芸 class registration closes {due}. Private words.", sid=CHAT, at=now - 60)
    pick = {**FOUND, "kind": "interest", "asked": False, "line": f"Pottery registration closes {due}",
            "why": "Registration closes in two days, per Deploy.", "shape": "due", "due": due,
            "facts": {"due": due}, "actions": [{"does": "ask", "label": "Check details",
                                                "say": "What are the class details?"}]}
    p.llm.replies.append({"found": [pick, pick]})
    run = listed(p, now)
    assert run["state"] == pulse.RUN_READY and p.sent() == []
    [call] = p.llm.calls
    text = call["input"][0]["text"]
    assert text.count(HEADING) == 1 and f"“pottery” on {PAST}" in text and "if c1 shows" in text
    assert p.loads == ["example"] and p.reads == [{"hermes_home": str(p.home), "topics": tuple(TOPICS)}]
    rows = p.store.run_candidates(run["id"])
    assert any(r["skip"] == "raised" for r in rows)
    if muted:
        assert candidates.picks(rows) == [] and any(r["decision"] == candidates.MUTED for r in rows)
    else:
        [chosen] = candidates.picks(rows)
        assert chosen["chat_id"] == CHAT and chosen["kind"] == "interest" and not chosen["floor"]
    pulse.tick(now + 1)
    [sent] = p.sent()
    assert HEADING not in sent and PAST not in sent
    assert ("Pottery registration closes" in sent) == (not muted)


def test_a_cue_alone_never_makes_a_card(opted):
    p = opted
    p.db.message("user", "新しい陶芸教室が開きます。", sid=CHAT, at=time.time() - 60)
    assert listed(p)["state"] == pulse.RUN_READY
    [call] = p.llm.calls
    assert f"“陶芸” on {PAST}" in call["input"][0]["text"]
    pulse.tick()
    [sent] = p.sent()
    assert sent.endswith("Reply with exactly: Nothing worth bringing up right now.")
    deliver(p, sent, "Nothing worth bringing up right now.")
    pulse.tick(time.time() + 1)
    assert p.store.cards() == [] and len(p.reads) == 1


@pytest.mark.parametrize("source", ["recent", "old", "peer", "title only", "quote cut", "hidden", "fact", "edited"])
def test_after_memory_read_the_chat_only_a_shown_recent_interest_quote_counts(opted, source):
    p = opted
    at = time.time() - (3 * 86400 if source == "old" else 60)
    quote = "I might take a pottery class next week"
    if source == "title only":
        quote = "I might take a course next week"
    if source == "quote cut":
        quote = "x" * report.ITEM_QUOTE + " " + quote
    mid = p.db.message("user", quote, sid=CHAT, at=at, display_kind="hidden" if source == "hidden" else None)
    if source == "edited":
        p.db._exec("UPDATE messages SET content=? WHERE id=?", ("I might take a different class", mid))
    item = {"kind": "fact" if source == "fact" else "interest", "text": "Pottery classes", "evidence": quote,
            "explicit": 1, "due": "", "due_at": None, "message_id": mid, "mentioned_at": at}
    profile = "other" if source == "peer" else ""
    [number] = p.store.advance(profile, CHAT, message_id=mid, at=at, items=[item])
    if profile:  # same chat and row ids in another profile must not match
        p.store.advance("", CHAT, message_id=mid, at=at)
    if source == "old":  # a later mention updates mentioned_at without changing this evidence
        p.store.advance("", CHAT, after_id=mid, message_id=mid + 1, at=time.time(),
                        items=[{**item, "same_as": number, "mentioned_at": time.time()}])
    gathered = p.gather()
    assert not gathered.chats and f"#{number} [" in gathered.text
    if source == "recent":
        assert f"Only for remembered #{number}, never a separate pick" in gathered.text
        assert len(p.reads) == 1
    else:
        assert HEADING not in gathered.text and p.loads == []


def test_only_the_keyed_list_for_the_active_home_alone_with_pulse_and_memory_on(opted, monkeypatch):
    p = opted
    p.db.message("user", "Pottery registration opened", sid=CHAT, at=time.time() - 60)
    assert HEADING not in report.build(p.home, p.store, home_chat_id=SID, now=time.time())[0]
    for key, value in (("enabled", False), ("memory", False), ("memory", "false"), ("report_profiles", "all")):
        saved = p.store.get(key)
        p.store.set(key, value)
        assert HEADING not in p.gather().text
        p.store.set(key, saved)
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_hermes_home", lambda: p.home / "profiles" / "other")
    assert HEADING not in p.gather().text and p.loads == []


def test_only_the_users_recent_visible_words_in_the_report_count(opted):
    p, now = opted, time.time()
    peer = p.home / "profiles" / "other"
    peer.mkdir(parents=True)
    db = StateDB(peer, FIXTURE_SCHEMA)
    db.session(sid="peer", title="Peer")
    db.message("user", "Pottery registration", sid="peer", at=now - 60)
    p.db.message("user", "Pottery class in the Pulse chat", at=now - 60)
    p.db.message("user", "Pottery class two months ago", sid=CHAT, at=now - 60 * 86400)
    p.db.message("user", "Pottery class hidden", sid=CHAT, at=now - 60, display_kind="hidden")
    p.db.message("assistant", "Pottery class from Hermes", sid=CHAT, at=now - 60)
    p.db.message("user", "Start tomorrow", sid=CHAT, at=now - 60)  # art is only part of start
    p.db.message("user", "Pottery!", sid=CHAT, at=now - 60)
    p.db.message("user", "x" * report.PER_MESSAGE + " pottery class", sid=CHAT, at=now - 60)
    p.db.session(sid="title", title="Pottery")
    p.db.message("user", "New class", sid="title", at=now - 30)
    assert HEADING not in p.gather().text and p.loads == []
    p.db.message("user", "New art class", sid=CHAT, at=now - 15)
    before = p.gather().text
    assert f"“art” on {PAST}" in before
    tight = p.gather(room=len(before) - 1).text
    assert HEADING not in tight and "New art class" in tight and len(tight) < len(before)


@pytest.mark.parametrize("provider,topics", [
    ("", TOPICS), ("builtin", TOPICS), ("example", None), ("example", []), ("example", "art"),
    ("example", ["art"] * 13), ("example", ["art", "broken\nlabel"]), ("example", ["art", 1]),
    ("example", ["art", "x" * 49])])
def test_a_missing_or_malformed_opt_in_never_loads_a_provider(opted, provider, topics):
    p = opted
    p.db.message("user", "New art class", sid=CHAT, at=time.time() - 60)
    p.config.write_text(json.dumps({"memory": {"provider": provider, "pulse_topics": topics}}))
    assert HEADING not in p.gather().text and p.loads == []


def test_only_exact_label_and_earlier_date_pairs_get_in(opted):
    p = opted
    p.db.message("user", "New art class", sid=CHAT, at=time.time() - 60)
    today = datetime.now(timezone.utc).date().isoformat()
    p.pairs = ({"topic": "art", "date": PAST, "text": "secret provider quote"},
               {"topic": "ART", "date": PAST}, {"topic": "art", "date": "2023-02-29"},
               {"topic": "art", "date": today}, {"topic": "art", "date": "2999-01-01"},
               {"topic": "art", "date": PAST + "\nextra"}, {"topic": "private topic", "date": PAST})
    assert HEADING not in p.gather().text
    p.pairs += ({"topic": "art", "date": PAST},)
    text = p.gather().text
    assert HEADING in text and "secret provider quote" not in text and "private topic" not in text
    p.pairs = list(p.pairs)
    assert HEADING not in p.gather().text


def test_an_absent_failing_or_stuck_hook_is_optional_and_cannot_pile_up(opted, monkeypatch):
    p = opted
    p.db.message("user", "New art class", sid=CHAT, at=time.time() - 60)
    p.provider = None
    baseline = p.gather().text
    p.provider = types.SimpleNamespace(pulse_interests=lambda **kw: 1 / 0)
    assert p.gather().text == baseline
    monkeypatch.setattr(interests, "TIMEOUT_S", 0.1)
    unblock, done = threading.Event(), threading.Event()

    def hang(**kwargs):
        unblock.wait(5)
        done.set()
        return p.pairs

    p.provider.pulse_interests = hang
    try:
        assert p.gather().text == p.gather().text == baseline
        assert len(p.loads) == 3 and not done.is_set()
    finally:
        unblock.set()
        assert done.wait(1)
