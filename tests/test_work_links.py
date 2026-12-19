"""Asks and notes between bots on your own Hermes over Links (work_links.py; notifier issue 1617, Eric
2026-12-17: any bot over an own Link). Furina's Hermes ("Windows") is linked with the user's other one ("Linux"),
where Ayaka (its default profile) and Kazuha live; what one side sends lands in the other's handler."""
import json
import sys

import pytest

from test_work import (BOT_CHAT, CHATS, NAMES, NAHIDA_CHAT, bots, call, hermes, home, on, store_mod,  # noqa: F401
                       work)

links_mod = sys.modules["conduit_push.work_links"]
room_links = sys.modules["conduit_push.room_links"]

LINUX, WINDOWS = "lnk_linux_0001", "lnk_windows_01"
AYAKA_CHAT, KAZUHA_CHAT = "20261217_ayaka_botchat", "20261217_kazuha_botchat"
WINDOWS_BOTS = [{"profile": "default", "handle": "Furina", "display_name": "Furina", "ready": True},
                {"profile": "nahida", "handle": "Nahida", "display_name": "Nahida", "ready": True}]
LINUX_BOTS = [{"profile": "default", "handle": "Ayaka", "display_name": "Ayaka", "ready": True},
              {"profile": "kazuha", "handle": "Kazuha", "display_name": "Kazuha", "ready": True}]


class Pair:
    """The two Hermes' work links, each a fake Link to the other."""

    def __init__(self, near, far, clock):
        self.roots = {"near": near, "far": far}
        self.clock = clock
        self.sent = []
        self.down = False
        self.kinds = {LINUX: list(links_mod.KINDS), WINDOWS: list(links_mod.KINDS)}
        self.bots = {LINUX: LINUX_BOTS, WINDOWS: WINDOWS_BOTS}
        self.own = {LINUX: True, WINDOWS: True}
        self.sides = {"near": self._side("near", LINUX, "Linux", "far", WINDOWS),
                      "far": self._side("far", WINDOWS, "Windows", "near", LINUX)}

    def _side(self, side, link_id, name, other, back):
        def send(link, kind, body, message_id=None):
            if self.down:
                raise room_links.LinkError("unreachable", "the mailbox is down", 503)
            if link != link_id:
                raise room_links.LinkError("not_linked", "no such Link", 404)
            self.sent.append((side, kind, json.loads(json.dumps(body))))
            self.sides[other].handle(room_links.Received(link_id=back, kind=kind, message_id=message_id or "m",
                                                         at=0, body=json.loads(json.dumps(body)),
                                                         root=self.roots[other]))
            return message_id

        def link(wanted):
            return ({"id": link_id, "name": name, "status": "linked", "kinds": self.kinds[link_id]}
                    if wanted == link_id else None)

        return links_mod.WorkLinks(self.roots[side], send=send, link=link,
                                   own=lambda: frozenset({link_id} if self.own[link_id] else ()),
                                   theirs=lambda: {link_id: {"bots": self.bots[link_id]}}, clock=self.clock)

    def for_root(self, root):
        return next(self.sides[side] for side, path in self.roots.items() if str(path) == str(root))

    def flush(self):
        for _ in range(10):
            if not any(side.store.read()["outbox"] for side in self.sides.values()):
                return
            for side in self.sides.values():
                side.flush()

    def kinds_sent(self):
        return [kind for _, kind, _ in self.sent]


@pytest.fixture
def far(tmp_path, bots, monkeypatch):
    root = tmp_path / "linux"
    (root / "profiles" / "kazuha").mkdir(parents=True)
    store_mod.Store(root).set_policy("strict")
    store_mod.Store(root / "profiles" / "kazuha").set_policy("strict")
    monkeypatch.setitem(NAMES, "linux", "Ayaka")
    monkeypatch.setitem(NAMES, "kazuha", "Kazuha")
    monkeypatch.setitem(CHATS, "linux", AYAKA_CHAT)
    monkeypatch.setitem(CHATS, "kazuha", KAZUHA_CHAT)
    chats = set(CHATS.values())
    monkeypatch.setattr(sys.modules["conduit_push.session_titles"], "read_or_raise",
                        lambda h, key: "Bot Chat" if key in chats else "Some chat")
    now = {"t": 1_800_000_000.0}
    pair = Pair(bots["hermes"], root, lambda: now["t"])
    pair.now = now
    pair.kazuha = root / "profiles" / "kazuha"
    monkeypatch.setattr(links_mod, "for_root", pair.for_root)
    return pair


def as_home(monkeypatch, path):
    monkeypatch.setattr(work, "_home", lambda: path)


def submitted(hermes, chat):
    return [params["text"] for _, params, _ in hermes.named("prompt.submit") if params["session_id"] == f"rt-{chat}"]


def test_an_ask_reaches_the_bot_chat_on_the_other_hermes_and_its_answer_comes_back(bots, far, hermes, monkeypatch):
    asked = call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy the site."})
    assert asked["ok"] and asked["bot"] == "Kazuha on Linux" and "other Hermes" in asked["note"]
    mine, = store_mod.Store(bots["hermes"]).list()
    assert mine.kind == "ask_out" and mine.status == "waiting"
    assert mine.executor == {"bot": f"@{LINUX}/kazuha", "name": "Kazuha on Linux", "far": "Linux", "delivered": False}
    shown, = [row for row in work.app_list(bots["hermes"])["work"] if row["ref"] == mine.ref]
    assert shown["bot"] == "Kazuha on Linux" and shown["far"] == "Linux" and shown["delivered"] is False

    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    assert theirs.kind == "ask_in" and theirs.status == "running" and theirs.coordinator == KAZUHA_CHAT
    assert theirs.requested_by["name"] == "Furina on Windows" and theirs.reply_to == {"bot": f"@{WINDOWS}/default",
                                                                                      "ref": mine.ref}
    assert store_mod.Store(bots["hermes"]).get(mine.ref).executor["delivered"] is True
    assert far.kinds_sent() == [links_mod.ASK, links_mod.RECEIPT]
    work.flush_wakes()
    line, = submitted(hermes, KAZUHA_CHAT)
    assert "Furina on Windows asks you" in line and "«Deploy the site.»" in line and theirs.ref in line

    as_home(monkeypatch, far.kazuha)
    replied = call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)
    assert replied["ok"] and "over the user's Link" in replied["note"], replied
    far.flush()
    done = store_mod.Store(bots["hermes"]).get(mine.ref)
    assert done.status == "done" and done.last_result == "Deployed."
    hermes.calls.clear()
    work.flush_wakes()
    answer, = submitted(hermes, BOT_CHAT)
    assert "Kazuha on Linux answered your ask" in answer and "«Deployed.»" in answer


def test_where_a_far_ask_stands_goes_back_and_the_ask_stays_open(bots, far, hermes, monkeypatch):
    asked = call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy the site."})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    work.flush_wakes()
    hermes.calls.clear()
    as_home(monkeypatch, far.kazuha)
    held = call("work_reply", {"ref": theirs.ref, "text": "The deploy is running.", "open": True},
                session_id=KAZUHA_CHAT)
    assert held["ok"] and held["status"] == "running" and "over the user's Link" in held["note"], held
    far.flush()
    assert store_mod.Store(far.kazuha).get(theirs.ref).status == "running"
    assert store_mod.Store(bots["hermes"]).get(asked["ref"]).status == "waiting"
    work.flush_wakes()
    told, = submitted(hermes, BOT_CHAT)
    assert "Kazuha on Linux tells you" in told and "still open" in told and "The deploy is running." in told
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)["ok"]
    far.flush()
    assert store_mod.Store(bots["hermes"]).get(asked["ref"]).last_result == "Deployed."


def test_where_a_far_ask_stood_is_dropped_once_it_was_answered(bots, far, hermes, monkeypatch):
    # Greptile on #1779: a note held for a retry can arrive after the answer.
    asked = call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy the site."})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    work.flush_wakes()
    hermes.calls.clear()
    as_home(monkeypatch, far.kazuha)
    far.down = True
    assert call("work_reply", {"ref": theirs.ref, "text": "Still deploying.", "open": True},
                session_id=KAZUHA_CHAT)["ok"]
    far.down = False
    store_mod.Store(bots["hermes"]).update(asked["ref"], status="done", last_result="Deployed.")
    far.flush()
    work.flush_wakes()
    assert not any("Still deploying." in text for text in submitted(hermes, BOT_CHAT))


def test_where_a_far_ask_stands_is_refused_whole_past_its_room(bots, far, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy the site."})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    as_home(monkeypatch, far.kazuha)
    refused = call("work_reply", {"ref": theirs.ref, "text": "x" * work.ASK_CHARS, "open": True},
                   session_id=KAZUHA_CHAT)
    assert refused["error"] == "too_long" and "Nothing was sent" in refused["note"]


def test_a_bot_here_wins_its_bare_name_and_a_bare_name_only_there_finds_it(bots, far, hermes):
    far.bots[LINUX] = LINUX_BOTS + [{"profile": "nahida", "handle": "Nahida", "display_name": "Nahida", "ready": True}]
    assert call("work_ask", {"bot": "Nahida", "text": "Here?"})["bot"] == "Nahida"
    assert far.sides["near"].store.read()["outbox"] == []
    assert call("work_ask", {"bot": "nahida on linux", "text": "There?"})["bot"] == "Nahida on Linux"
    assert call("work_ask", {"bot": "Kazuha", "text": "There too?"})["bot"] == "Kazuha on Linux"


def test_a_name_two_bots_there_share_is_asked_which(bots, far):
    far.bots[LINUX] = LINUX_BOTS + [{"profile": "kazuha2", "handle": "Kazuha2", "display_name": "Kazuha",
                                     "ready": True}]
    refused = call("work_ask", {"bot": "Kazuha", "text": "Which?"})
    assert refused["error"] == "which_bot" and "Kazuha on Linux" in refused["note"]
    assert store_mod.Store(bots["hermes"]).list() == []


def test_a_bot_neither_here_nor_there_lists_both(bots, far):
    refused = call("work_ask", {"bot": "Venti", "text": "Hi"})
    assert refused["error"] == "no_such_bot" and "On the user's other Hermes: Ayaka on Linux, Kazuha on Linux" \
        in refused["note"]


def test_an_older_plugin_there_is_never_sent_an_ask(bots, far):
    far.kinds[LINUX] = ["room.bots"]
    refused = call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})
    assert refused["error"] == "far_plugin" and "Update the plugin there" in refused["note"]
    assert store_mod.Store(bots["hermes"]).list() == [] and far.sides["near"].store.read()["outbox"] == []


def test_a_link_that_isnt_your_own_carries_no_ask(bots, far):
    far.own[LINUX] = False
    assert call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})["error"] == "no_such_bot"
    # Nor does one side take an ask from a Link it doesn't hold as its own.
    far.own[LINUX] = True
    assert call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})["ok"]
    far.own[WINDOWS] = False
    far.flush()
    assert store_mod.Store(far.kazuha).list() == []


def test_a_bot_there_with_workstreams_off_fails_the_ask_and_its_bot_chat_hears_why(bots, far, hermes):
    store_mod.Store(far.kazuha).set_policy("off")
    assert call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})["ok"]
    far.flush()
    mine, = store_mod.Store(bots["hermes"]).list()
    assert mine.status == "failed" and "workstreams are off on that Hermes" in mine.error
    assert store_mod.Store(far.kazuha).list() == []
    work.flush_wakes()
    told, = submitted(hermes, BOT_CHAT)
    assert "never reached Kazuha on Linux" in told and "message_agent doesn't reach another Hermes" in told


def test_an_ask_taken_twice_is_one_ask_there(bots, far):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})
    item, = far.sides["near"].store.read()["outbox"]
    far.flush()
    far.sides["far"].handle(room_links.Received(link_id=WINDOWS, kind=item["kind"], message_id=item["id"], at=0,
                                                body=item["body"], root=far.roots["far"]))
    far.flush()
    assert len(store_mod.Store(far.kazuha).list()) == 1


def test_a_note_reaches_the_other_hermes_as_another_bots_news(bots, far, hermes):
    told = call("work_tell", {"bot": "Ayaka on Linux", "text": "The merge is verified."})
    assert told["ok"] and told["bot"] == "Ayaka on Linux" and "needs no answer" in told["note"]
    far.flush()
    assert far.kinds_sent() == [links_mod.TELL]
    work.flush_wakes()
    line, = submitted(hermes, AYAKA_CHAT)
    assert "Furina on Windows tells you" in line and "«The merge is verified.»" in line
    assert "work_reply" not in line and store_mod.Store(far.roots["far"]).list() == []


def test_a_note_that_cant_reach_its_bot_is_told_back(bots, far, hermes):
    store_mod.Store(far.roots["far"]).set_policy("off")
    assert call("work_tell", {"bot": "Ayaka on Linux", "text": "Built."})["ok"]
    far.flush()
    work.flush_wakes()
    back, = submitted(hermes, BOT_CHAT)
    assert "Your note to a bot on Linux («Built.») never reached it" in back
    assert "Ayaka's workstreams are off" in back


def test_withdrawing_an_ask_closes_it_there_and_declining_one_tells_the_asker(bots, far, hermes, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "First"})
    far.flush()
    mine = store_mod.Store(bots["hermes"]).list()[0]
    assert call("work_close", {"ref": mine.ref})["ok"]
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list(include_closed=True)
    assert theirs.status == "stopped" and theirs.closed_at
    work.flush_wakes()
    assert any("no longer needs an answer" in text for text in submitted(hermes, KAZUHA_CHAT))

    call("work_ask", {"bot": "Kazuha on Linux", "text": "Second"})
    far.flush()
    second = [row for row in store_mod.Store(far.kazuha).list() if row.status == "running"][0]
    as_home(monkeypatch, far.kazuha)
    assert call("work_close", {"ref": second.ref}, session_id=KAZUHA_CHAT)["ok"]
    far.flush()
    mine = store_mod.Store(bots["hermes"]).by_ask(second.ask_id, "ask_out")
    assert mine.status == "stopped"
    hermes.calls.clear()
    work.flush_wakes()
    assert any("closed your ask “Second” without an answer" in text for text in submitted(hermes, BOT_CHAT))


def test_the_loop_guard_holds_across_hermes(bots, far, hermes, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    mine, = store_mod.Store(bots["hermes"]).list()
    as_home(monkeypatch, far.kazuha)
    refused = call("work_ask", {"bot": "Furina on Windows", "text": "Which branch?"}, session_id=KAZUHA_CHAT)
    assert refused["error"] == "loop"
    # A question back about the open ask goes, and arrives as one.
    theirs, = store_mod.Store(far.kazuha).list()
    back = call("work_ask", {"bot": "Furina on Windows", "text": "Which branch?", "about": theirs.ref},
                session_id=KAZUHA_CHAT)
    assert back["ok"]
    far.flush()
    question, = [row for row in store_mod.Store(bots["hermes"]).list() if row.kind == "ask_in"]
    assert question.requested_by["name"] == "Kazuha on Linux" and question.requested_by["about"] == mine.ref
    work.flush_wakes()
    assert any("Kazuha on Linux asks you back about your ask" in text for text in submitted(hermes, BOT_CHAT))


def test_notes_and_asks_to_a_bot_there_share_the_hourly_cap(bots, far, monkeypatch):
    monkeypatch.setattr(work, "ASK_PAIR_PER_HOUR", 2)
    assert call("work_ask", {"bot": "Kazuha on Linux", "text": "One"})["ok"]
    assert call("work_tell", {"bot": "Kazuha on Linux", "text": "Two"})["ok"]
    assert call("work_ask", {"bot": "Kazuha on Linux", "text": "Three"})["error"] == "busy"
    assert call("work_tell", {"bot": "Kazuha on Linux", "text": "Three"})["error"] == "busy"


def test_an_ask_waits_while_the_mailbox_is_down_and_fails_once_no_receipt_came_in_a_week(bots, far, hermes):
    far.down = True
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})
    far.flush()
    mine, = store_mod.Store(bots["hermes"]).list()
    assert mine.status == "waiting" and far.sides["near"].store.read()["outbox"]
    # The mailbox would have dropped it: the ask fails here.
    far.now["t"] += links_mod.LASTS_S + 1
    far.sides["near"].flush()
    assert store_mod.Store(bots["hermes"]).get(mine.ref).status == "failed"


def test_an_ask_the_mailbox_took_but_nothing_answered_fails_after_a_week(bots, far, hermes, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})
    with far.sides["near"].store.update() as state:
        state["outbox"] = []  # taken by the mailbox, then lost
    mine, = store_mod.Store(bots["hermes"]).list()
    later = mine.created_at + links_mod.UNDELIVERED_S + 1
    work._far_swept.clear()
    work.far_sweep(far.roots["near"], later)
    assert store_mod.Store(bots["hermes"]).get(mine.ref).status == "failed"
    work.flush_wakes()
    assert any("its Hermes didn't read it in a week" in text for text in submitted(hermes, BOT_CHAT))


def test_malformed_envelopes_are_dropped(bots, far):
    for kind, body in ((links_mod.ASK, {"v": 1}), (links_mod.ANSWER, {"v": 1, "ask_id": "x", "to": "../x", "text": "a"}),
                       (links_mod.TELL, {"v": 2, "id": "t", "from": "a", "from_name": "A", "to": "kazuha", "text": "x"})):
        far.sides["far"].handle(room_links.Received(link_id=WINDOWS, kind=kind, message_id="m", at=0, body=body,
                                                    root=far.roots["far"]))
    assert far.sides["far"].store.read()["outbox"] == [] and store_mod.Store(far.kazuha).list() == []


def test_chains_read_each_sides_bots_as_its_own():
    out = links_mod.chain_out(["default", f"@{LINUX}/kazuha", "@lnk_other_01/x"], LINUX)
    assert out == [{"mine": "default"}, {"yours": "kazuha"}, {"other": "@lnk_other_01/x"}]
    assert links_mod.chain_in(out, WINDOWS) == [f"@{WINDOWS}/default", "kazuha", "~@lnk_other_01/x"]


def test_a_whole_name_two_links_share_is_asked_which_with_their_ids(bots, far, monkeypatch):
    other = "lnk_linux_0002"
    near = far.sides["near"]
    monkeypatch.setattr(near, "_own", lambda: frozenset({LINUX, other}))
    monkeypatch.setattr(near, "_theirs", lambda: {LINUX: {"bots": LINUX_BOTS}, other: {"bots": LINUX_BOTS}})
    monkeypatch.setattr(near, "_link", lambda wanted: {"id": wanted, "name": "Linux", "status": "linked",
                                                       "kinds": list(links_mod.KINDS)})
    refused = call("work_ask", {"bot": "Kazuha on Linux", "text": "Which?"})
    assert refused["error"] == "which_bot" and f"@{LINUX}/kazuha" in refused["note"] \
        and f"@{other}/kazuha" in refused["note"]
    assert call("work_ask", {"bot": f"@{other}/kazuha", "text": "That one"})["ok"]


def test_an_ask_waiting_to_go_over_a_link_no_longer_own_fails_unsent(bots, far, hermes):
    far.down = True
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})
    far.sides["near"].flush()
    far.down = False
    far.own[LINUX] = False
    far.now["t"] += links_mod.MAX_BACKOFF_S + 1
    far.sides["near"].flush()
    mine, = store_mod.Store(bots["hermes"]).list()
    assert mine.status == "failed" and "no longer marked as your own" in mine.error
    assert far.kinds_sent() == [] and far.sides["near"].store.read()["outbox"] == []


def test_withdrawing_an_ask_that_hasnt_gone_takes_it_back(bots, far):
    far.down = True
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Hi"})
    far.sides["near"].flush()
    mine, = store_mod.Store(bots["hermes"]).list()
    assert call("work_close", {"ref": mine.ref})["ok"]
    far.down = False
    far.now["t"] += links_mod.MAX_BACKOFF_S + 1
    far.flush()
    assert far.kinds_sent() == [links_mod.CLOSE]
    assert store_mod.Store(far.kazuha).list(include_closed=True) == []


def test_a_note_or_an_answer_that_never_went_is_told_to_its_sender(bots, far, hermes, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    far.down = True
    as_home(monkeypatch, far.kazuha)
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)["ok"]
    assert call("work_tell", {"bot": "Furina on Windows", "text": "Also built."}, session_id=KAZUHA_CHAT)["ok"]
    far.sides["far"].flush()
    far.now["t"] += links_mod.LASTS_S + 1
    far.sides["far"].flush()
    # Only the close that tells the asking side is left to go.
    item, = far.sides["far"].store.read()["outbox"]
    assert item["kind"] == links_mod.CLOSE
    hermes.calls.clear()
    work.flush_wakes()
    told = submitted(hermes, KAZUHA_CHAT)
    assert any(f"{theirs.ref}: your answer to “Deploy” never reached Furina on Windows" in text for text in told)
    assert any("Your note to a bot on Windows («Also built.») never reached it" in text for text in told)

    # The ask there was delivered, so no sweep fails it: the close does, and its Bot Chat hears (issue 1705).
    # A close that runs out too, the mailbox down another week, goes again rather than being dropped.
    far.now["t"] += links_mod.LASTS_S + 1
    far.sides["far"].flush()
    item, = far.sides["far"].store.read()["outbox"]
    assert item["kind"] == links_mod.CLOSE and item["until"] > far.now["t"]
    far.down = False
    far.flush()
    mine, = store_mod.Store(bots["hermes"]).list()
    assert mine.status == "failed" and "answer couldn't be sent from that Hermes" in mine.error
    hermes.calls.clear()
    work.flush_wakes()
    line, = submitted(hermes, BOT_CHAT)
    assert f"{mine.ref}: your ask “Deploy” to Kazuha on Linux closed without an answer: Kazuha answered it" in line


@pytest.mark.parametrize("gone", ["unmarked", "ended"])
def test_a_delivered_ask_whose_link_stops_being_own_fails_on_the_asking_side(bots, far, hermes, monkeypatch,
                                                                              gone):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    mine, = store_mod.Store(bots["hermes"]).list()
    assert store_mod.Store(bots["hermes"]).get(mine.ref).executor["delivered"] is True
    far.down = True
    as_home(monkeypatch, far.kazuha)
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)["ok"]
    if gone == "unmarked":  # on either side: both sides' own_links drop it
        far.own = {LINUX: False, WINDOWS: False}
    else:  # ended here: not linked here, and the far side's send finds no Link
        far.own[LINUX] = False

        def ended(*args, **kwargs):
            raise room_links.LinkError("not_linked", "no such Link", 404)

        monkeypatch.setattr(far.sides["far"], "_send", ended)
    far.down = False
    far.flush()
    assert far.sides["far"].store.read()["outbox"] == [] and far.kinds_sent() == [links_mod.ASK, links_mod.RECEIPT]
    assert store_mod.Store(bots["hermes"]).get(mine.ref).status == "waiting"

    work._far_swept.clear()
    far.sides["near"].pass_once()
    failed = store_mod.Store(bots["hermes"]).get(mine.ref)
    assert failed.status == "failed" and "no longer marked as your own" in failed.error
    hermes.calls.clear()
    work.flush_wakes()
    line, = submitted(hermes, BOT_CHAT)
    assert f"{mine.ref}: your ask “Deploy” to Kazuha on Linux can't be answered any more" in line
    assert "resolve" in work._app_manage(failed)


def test_an_unreadable_links_file_fails_no_ask(bots, far, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    near = links_mod.WorkLinks(far.roots["near"])
    path = far.roots["near"] / room_links.DIRECTORY / room_links.FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not a links file")
    with pytest.raises(room_links.LinkError):
        near.own()
    assert room_links.own_links(far.roots["near"]) == frozenset()
    work._far_swept.clear()
    work.far_sweep(far.roots["near"], far.now["t"], links=near)
    mine, = store_mod.Store(bots["hermes"]).list()
    assert mine.status == "waiting"
    # A pass that couldn't read the Links doesn't count as a sweep: the next one sweeps.
    assert str(far.roots["near"]) not in work._far_swept

    # Nothing still to go is dropped as "no longer own", and an envelope that comes in is tried again later.
    sent = []
    near = links_mod.WorkLinks(far.roots["near"], send=lambda *args, **kwargs: sent.append(args))
    near.queue(LINUX, links_mod.TELL, {"v": 1})
    near.flush()
    assert sent == [] and len(near.store.read()["outbox"]) == 1
    # A well-formed answer waits for the file without spending its handler tries (issue 1713).
    answer = {"v": links_mod.VERSION, "ask_id": "a1", "to": "hermes", "text": "Deployed."}
    with pytest.raises(room_links.HandlerWaits):
        near.handle(room_links.Received(link_id=LINUX, kind=links_mod.ANSWER, message_id="m", at=0,
                                        body=answer, root=far.roots["near"]))


def test_a_lost_answers_sender_hears_before_it_leaves_the_outbox(bots, far, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    far.down = True
    as_home(monkeypatch, far.kazuha)
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)["ok"]
    outbox = far.sides["far"].store
    seen = []
    told = work._answer_unsent

    def telling(*args):
        seen.append([item["kind"] for item in outbox.read()["outbox"]])
        return told(*args)

    monkeypatch.setattr(work, "_answer_unsent", telling)
    far.now["t"] += links_mod.LASTS_S + 1
    far.sides["far"].flush()
    # A stop right after it was told leaves the answer to go again, never the outbox without the close.
    assert seen == [[links_mod.ANSWER]]
    assert [item["kind"] for item in outbox.read()["outbox"]] == [links_mod.CLOSE]


def test_an_envelope_whose_sender_couldnt_be_told_stays_to_tell_later(bots, far, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    far.down = True
    as_home(monkeypatch, far.kazuha)
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)["ok"]
    told = work._answer_unsent

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(work, "_answer_unsent", broken)
    far.now["t"] += links_mod.LASTS_S + 1
    far.sides["far"].flush()
    item, = far.sides["far"].store.read()["outbox"]
    assert item["kind"] == links_mod.ANSWER and item["until"] < far.now["t"] and item["next_at"] > far.now["t"]
    far.sides["far"].flush()  # not before its next try
    monkeypatch.setattr(work, "_answer_unsent", told)
    far.sides["far"].flush()
    assert far.sides["far"].store.read()["outbox"][0]["kind"] == links_mod.ANSWER
    far.now["t"] = item["next_at"] + 1
    far.sides["far"].flush()
    assert [item["kind"] for item in far.sides["far"].store.read()["outbox"]] == [links_mod.CLOSE]


def test_work_list_says_when_an_ask_to_the_other_hermes_hasnt_arrived(bots, far):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy the site."})

    def mine():
        listed = call("work_list", {})
        rows = [row for row in listed.get("work", listed.get("items", [])) if row.get("kind") == "ask_out"]
        assert len(rows) == 1, listed
        return rows[0]

    assert mine()["delivered"].startswith("not yet")
    far.flush()
    assert "delivered" not in mine()


def test_an_answer_that_couldnt_be_marked_isnt_sent(bots, far, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    store_mod.Store(far.kazuha).update(theirs.ref, status="stopped")
    as_home(monkeypatch, far.kazuha)
    # The row is no longer running: the reply is refused, and the answer queued first is taken back.
    monkeypatch.setattr(work.work_store.Store, "get", lambda self, ref: theirs)
    refused = call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)
    assert refused["error"] == "answered", refused
    assert far.sides["far"].store.read()["outbox"] == []


def test_an_answer_survives_a_crash_before_the_ask_is_marked_and_a_retry_sends_the_retry(bots, far, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    as_home(monkeypatch, far.kazuha)
    far.down = True
    real = work.work_store.Store.update

    def crash(self, ref, **fields):
        if fields.get("status") == "done":
            raise RuntimeError("the plugin stopped")
        return real(self, ref, **fields)

    monkeypatch.setattr(work.work_store.Store, "update", crash)
    with pytest.raises(RuntimeError):
        work._reply(far.kazuha, store_mod.Store(far.kazuha), {"ref": theirs.ref, "text": "Deployed."})
    item, = far.sides["far"].store.read()["outbox"]
    assert item["kind"] == links_mod.ANSWER and item["body"]["text"] == "Deployed."
    monkeypatch.setattr(work.work_store.Store, "update", real)
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed to prod."}, session_id=KAZUHA_CHAT)["ok"]
    far.down = False
    far.now["t"] += links_mod.MAX_BACKOFF_S + 1
    far.flush()
    mine = store_mod.Store(bots["hermes"]).by_ask(theirs.ask_id, "ask_out")
    assert mine.status == "done" and mine.last_result == "Deployed to prod."


def test_a_reply_that_loses_a_race_keeps_the_winners_answer_queued(bots, far, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    far.down = True
    as_home(monkeypatch, far.kazuha)
    real_get = work.work_store.Store.get
    calls = {"n": 0}

    def stale_then_done(self, ref):
        calls["n"] += 1
        if calls["n"] == 1:  # this reply reads it running, then the other reply marks it first
            row = real_get(self, ref)
            store_mod.Store(far.kazuha).update(ref, status="done", last_result="Winner.")
            return row
        return real_get(self, ref)

    monkeypatch.setattr(work.work_store.Store, "get", stale_then_done)
    assert call("work_reply", {"ref": theirs.ref, "text": "Loser."}, session_id=KAZUHA_CHAT)["error"] == "answered"
    item, = far.sides["far"].store.read()["outbox"]
    assert item["body"]["text"] == "Winner."


def test_declining_an_ask_takes_back_an_answer_a_stopped_reply_left(bots, far, monkeypatch):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    far.down = True
    far.sides["far"].queue(WINDOWS, links_mod.ANSWER, {"v": links_mod.VERSION, "ask_id": theirs.ask_id,
                                                       "to": "default", "text": "Half done."},
                           message_id=f"answer.{theirs.ask_id}")
    as_home(monkeypatch, far.kazuha)
    assert call("work_close", {"ref": theirs.ref}, session_id=KAZUHA_CHAT)["ok"]
    assert [item["kind"] for item in far.sides["far"].store.read()["outbox"]] == [links_mod.CLOSE]


def test_a_rewritten_envelope_gets_a_fresh_hold_and_goes_at_once(bots, far):
    side = far.sides["near"]
    side.queue(LINUX, links_mod.TELL, {"v": links_mod.VERSION, "id": "t1", "from": "default", "from_name": "Furina",
                                       "to": "default", "text": "One"}, message_id="m1")
    far.down = True
    side.flush()
    side.flush()  # held back now: tried, and its next try is later
    item, = side.store.read()["outbox"]
    assert item["tries"] == 1 and item["next_at"] > far.now["t"]
    far.down = False
    far.now["t"] += links_mod.LASTS_S - 10
    assert side.rewrite("m1", {**item["body"], "text": "Two"})
    item, = side.store.read()["outbox"]
    assert item["tries"] == 0 and item["next_at"] == 0 and item["until"] == int(far.now["t"]) + links_mod.LASTS_S
    side.flush()
    assert far.sent[-1][2]["text"] == "Two" and side.store.read()["outbox"] == []


def test_an_envelope_taken_back_while_another_sends_doesnt_go(bots, far):
    side = far.sides["near"]
    body = {"v": links_mod.VERSION, "id": "t", "from": "default", "from_name": "Furina", "to": "default",
            "text": "x"}
    side.queue(LINUX, links_mod.TELL, {**body, "id": "t1"}, message_id="first")
    side.queue(LINUX, links_mod.TELL, {**body, "id": "t2"}, message_id="second")
    sending = side._send

    def send_then_take_back(link, kind, sent, message_id=None):
        if message_id == "first":
            side.unqueue("second")
        return sending(link, kind, sent, message_id=message_id)

    side._send = send_then_take_back
    side.flush()
    assert [sent["id"] for _, _, sent in far.sent] == ["t1"]


def test_withdrawing_an_ask_takes_back_an_answer_a_stopped_reply_left_there(bots, far):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    mine, = store_mod.Store(bots["hermes"]).list()
    theirs, = store_mod.Store(far.kazuha).list()
    far.sides["far"].queue(WINDOWS, links_mod.ANSWER, {"v": links_mod.VERSION, "ask_id": theirs.ask_id,
                                                       "to": "default", "text": "Half done."},
                           message_id=f"answer.{theirs.ask_id}")
    far.down = True
    assert call("work_close", {"ref": mine.ref})["ok"]
    far.down = False
    far.now["t"] += links_mod.MAX_BACKOFF_S + 1
    far.sides["near"].flush()  # the close reaches the far side, which takes its answer back
    assert far.sides["far"].store.read()["outbox"] == []
    assert store_mod.Store(far.kazuha).get(theirs.ref).status == "stopped"


@pytest.mark.parametrize("side", ["decline", "withdraw"])
def test_a_close_that_stops_midway_leaves_the_ask_open_and_the_answer_taken_back(bots, far, monkeypatch, side):
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    mine, = store_mod.Store(bots["hermes"]).list()
    theirs, = store_mod.Store(far.kazuha).list()
    answer = f"answer.{theirs.ask_id}"
    far.sides["far"].queue(WINDOWS, links_mod.ANSWER, {"v": links_mod.VERSION, "ask_id": theirs.ask_id,
                                                       "to": "default", "text": "Half done."}, message_id=answer)
    real = work.work_store.Store.update

    def stop(self, ref, **fields):
        if fields.get("status") == "stopped":
            raise RuntimeError("the plugin stopped")
        return real(self, ref, **fields)

    monkeypatch.setattr(work.work_store.Store, "update", stop)
    with pytest.raises(RuntimeError):
        if side == "decline":
            work._decline(far.kazuha, store_mod.Store(far.kazuha), theirs)
        else:
            work.far_close(far.sides["far"], WINDOWS, {"v": links_mod.VERSION, "ask_id": theirs.ask_id,
                                                       "to": "kazuha", "by": "asker", "why": ""})
    assert store_mod.Store(far.kazuha).get(theirs.ref).status == "running"
    assert all(item["id"] != answer for item in far.sides["far"].store.read()["outbox"])
    monkeypatch.setattr(work.work_store.Store, "update", real)
    if side == "decline":
        work._decline(far.kazuha, store_mod.Store(far.kazuha), store_mod.Store(far.kazuha).get(theirs.ref))
    else:
        work.far_close(far.sides["far"], WINDOWS, {"v": links_mod.VERSION, "ask_id": theirs.ask_id,
                                                   "to": "kazuha", "by": "asker", "why": ""})
    assert store_mod.Store(far.kazuha).get(theirs.ref).status == "stopped"


def test_an_answer_rewritten_while_its_sender_is_told_goes_as_it_now_is(bots, far, monkeypatch):
    """Issue 1713: a retried work_reply rewrites an answer while flush tells the sender the old one never went;
    the fresh answer stays to go, neither removed nor backed off with the old one."""
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    far.down = True
    as_home(monkeypatch, far.kazuha)
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)["ok"]
    side = far.sides["far"]
    answer, = side.store.read()["outbox"]
    fresh = {**answer["body"], "text": "Deployed, for real."}

    def rewritten_meanwhile(*args, **kwargs):
        side.rewrite(answer["id"], fresh)
        return None  # the sender couldn't be told: the old one would be backed off

    monkeypatch.setattr(links_mod, "_undelivered", rewritten_meanwhile)
    far.now["t"] += links_mod.LASTS_S + 1
    side.flush()
    kept, = side.store.read()["outbox"]
    assert kept["body"] == fresh
    assert kept["next_at"] == 0 and kept["tries"] == 0, "the fresh answer was backed off"

    def told_meanwhile(*args, **kwargs):
        side.rewrite(answer["id"], {**fresh, "text": "Deployed, third time."})
        return False  # told: the old one would be removed

    monkeypatch.setattr(links_mod, "_undelivered", told_meanwhile)
    far.now["t"] += links_mod.LASTS_S + 1
    side.flush()
    kept, = side.store.read()["outbox"]
    assert kept["body"]["text"] == "Deployed, third time."


def test_the_close_for_a_lost_answer_is_taken_back_when_a_fresh_one_replaces_it(bots, far, monkeypatch):
    """Issue 1713: the close the real unsent path queues for an answer that ran out is taken back once a retried
    work_reply rewrote that answer meanwhile, so it can't go first and fail the ask the fresh answer is for."""
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    far.down = True
    as_home(monkeypatch, far.kazuha)
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)["ok"]
    side = far.sides["far"]
    answer, = side.store.read()["outbox"]
    real = links_mod._undelivered

    def told_then_rewritten(*args, **kwargs):
        told = real(*args, **kwargs)
        assert any(item["kind"] == links_mod.CLOSE for item in side.store.read()["outbox"]), "a close was queued"
        side.rewrite(answer["id"], {**answer["body"], "text": "Deployed, for real."})
        return told

    monkeypatch.setattr(links_mod, "_undelivered", told_then_rewritten)
    far.now["t"] += links_mod.LASTS_S + 1
    side.flush()
    kept, = side.store.read()["outbox"]
    assert kept["kind"] == links_mod.ANSWER and kept["body"]["text"] == "Deployed, for real."



def test_an_answer_queued_after_a_lost_one_takes_its_close_back(bots, far, monkeypatch):
    """A retried work_reply queued after flush gave the answer up as lost: the close queued for that one would go
    first and fail the ask, and the fresh answer would then be dropped, so queueing it takes the close back."""
    call("work_ask", {"bot": "Kazuha on Linux", "text": "Deploy"})
    far.flush()
    theirs, = store_mod.Store(far.kazuha).list()
    far.down = True
    as_home(monkeypatch, far.kazuha)
    assert call("work_reply", {"ref": theirs.ref, "text": "Deployed."}, session_id=KAZUHA_CHAT)["ok"]
    side = far.sides["far"]
    answer, = side.store.read()["outbox"]
    far.now["t"] += links_mod.LASTS_S + 1
    side.flush()
    assert [item["kind"] for item in side.store.read()["outbox"]] == [links_mod.CLOSE], "the lost answer's close"
    side.queue(answer["link"], links_mod.ANSWER, {**answer["body"], "text": "Deployed, for real."})
    kept, = side.store.read()["outbox"]
    assert kept["kind"] == links_mod.ANSWER and kept["body"]["text"] == "Deployed, for real."


def test_an_answer_queued_leaves_a_decline_close_to_go(bots, far, monkeypatch):
    """Only the close that says an answer was lost is taken back by a fresh answer: one a decline (or an unreached
    Bot Chat) queued for the same ask still goes, or the far ask would wait forever once the answer is unqueued."""
    side = far.sides["far"]
    link = next(iter(side.store.read().get("links") or {"far": None}))
    closing = side.queue(link, links_mod.CLOSE, {"v": links_mod.VERSION, "ask_id": "a1", "to": "kazuha", "by": "asked",
                                                 "why": ""}, message_id=links_mod.close_id("asked", "a1"))
    side.queue(link, links_mod.ANSWER, {"v": links_mod.VERSION, "ask_id": "a1", "to": "kazuha", "text": "Done."})
    assert [item["id"] for item in side.store.read()["outbox"]][0] == closing


def test_a_lost_answers_close_queued_before_the_mark_is_still_taken_back(bots, far, monkeypatch):
    """A lost answer's close kept from before closes were marked is known by its why, so a fresh answer still takes
    it back after the update."""
    side = far.sides["far"]
    link = next(iter(side.store.read().get("links") or {"far": None}))
    side.queue(link, links_mod.CLOSE, {"v": links_mod.VERSION, "ask_id": "a1", "to": "kazuha", "by": "asked",
                                       "why": f"Raiden answered it, {links_mod.LOST_ANSWER_WHY}"},
               message_id=links_mod.close_id("asked", "a1"))
    side.queue(link, links_mod.ANSWER, {"v": links_mod.VERSION, "ask_id": "a1", "to": "kazuha", "text": "Done."})
    assert [item["kind"] for item in side.store.read()["outbox"]] == [links_mod.ANSWER]
