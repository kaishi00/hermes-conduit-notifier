"""A guest's Apple Watch: its own device, let in by the guest's iPhone and never more than it (guest.watch)."""
import json
import threading
from dataclasses import replace
from types import SimpleNamespace

from test_guest_join import (WAIT, GuestApp, Waits, _frame, _joined, _payload, _revocable, _until, fast,  # noqa: F401
                             handlers, host, loop_module, mailbox_module, protocol, records_module)
from test_guest_loop import api, peer, records, replies, root, send, settle  # noqa: F401
from test_room_mailbox import needs_node  # noqa: F401

import pytest

pytestmark = needs_node


def _answer(host, app, body, kind=protocol.WATCH):
    app.ask(kind, body)
    host.poll_once(wait=0)
    assert host.wait_idle(10)
    return app.read()


def _invited(host, phone, req="watch-0001"):
    [(kind, _, body)] = _answer(host, phone, {"req": req, "do": "invite", "owner": "Eric"})
    assert kind == protocol.REPLY and body["ok"], body
    return _payload(body["data"]["url"])


def _watch(host, tmp_path, mailbox_url, phone, name="watch", req="watch-0001"):
    app = GuestApp(tmp_path, name, mailbox_url)
    app.join(_invited(host, phone, req))
    host.poll_once(wait=0)
    assert host.wait_idle(10)
    [(kind, _, welcome)] = app.read()
    assert kind == protocol.WELCOME, welcome
    app.send_token = welcome["token"]
    return app, welcome


def _refused(host, tmp_path, mailbox_url, invite):
    """A cancelled invite lets nothing in: the mailbox turns it away once its sender is gone, else the lane does."""
    late = GuestApp(tmp_path, "late", mailbox_url)
    try:
        late.join(invite)
    except mailbox_module.MailboxError:
        return True
    host.poll_once(wait=0)
    return [(kind, body["code"]) for kind, _, body in late.read()] == [(protocol.REPLY, "invite_unknown")]


def _devices(host, guest_id):
    return {d.id: d.parent for d in host.records.get(guest_id).devices}


def test_the_iphone_lets_its_watch_in_as_a_device_of_its_own(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url, bots=("laifu",))
    watch, on_watch = _watch(host, tmp_path, mailbox_url, phone)

    assert on_watch["guest"] == welcome["guest"] and on_watch["owner"] == "Eric"
    assert on_watch["bots"] == [{"id": "laifu", "name": "Laifu"}]
    assert _devices(host, welcome["guest"]) == {phone.device: None, watch.device: phone.device}
    assert watch.send_token != phone.send_token and watch.identity.inbox != phone.identity.inbox
    # It asks by itself, and is told by itself.
    [(kind, _, reply)] = _answer(host, watch, {"req": "bots-0001"}, protocol.BOTS)
    assert kind == protocol.REPLY and reply["data"]["bots"] == on_watch["bots"]
    assert phone.read() == []


def test_the_watch_has_what_the_iphone_has_as_the_owner_changes_it(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    watch, _ = _watch(host, tmp_path, mailbox_url, phone)
    host.records.update(welcome["guest"], bots=("kumo",))

    seen = [[b["id"] for b in _answer(host, app, {"req": "bots-0002"}, protocol.BOTS)[0][2]["data"]["bots"]]
            for app in (phone, watch)]
    assert seen == [["kumo"], ["kumo"]]


def test_turning_it_off_ends_the_watch_and_an_invite_still_waiting(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    watch, _ = _watch(host, tmp_path, mailbox_url, phone)
    waiting = _invited(host, phone, "watch-0002")

    [(_, _, reply)] = _answer(host, phone, {"req": "watch-0003", "do": "remove"})
    assert reply == protocol.reply_body("watch-0003", {"watch": False})
    assert _devices(host, welcome["guest"]) == {phone.device: None}
    assert [kind for kind, _, _ in watch.read()] == [protocol.REVOKED]
    assert _refused(host, tmp_path, mailbox_url, waiting)
    # The iPhone goes on.
    assert _answer(host, phone, {"req": "bots-0003"}, protocol.BOTS)[0][2]["ok"]


def test_an_invite_being_made_as_the_switch_goes_off_lets_nothing_in(host, tmp_path, mailbox_url, monkeypatch):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    made, real = [], handlers.invite_link

    def slow(*args, **kwargs):
        made.append(real(*args, **kwargs))
        host.watch_asked[phone.device] = "watch-0009"  # the switch went off while the mailbox answered
        return made[-1]

    monkeypatch.setattr(handlers, "invite_link", slow)
    # The iPhone is answered, not left to its timeout.
    [(_, _, reply)] = _answer(host, phone, {"req": "watch-0001", "do": "invite"})
    assert reply == protocol.reply_body("watch-0001", code="unavailable")
    assert made and made[0]["invite"]["id"] not in host.records.invite_ids()


@pytest.mark.parametrize("kind, body", [(protocol.WATCH, {"req": "leave-0001", "do": "leave"}),
                                        (protocol.LEAVE, {"req": "leave-0001"})])
def test_leaving_on_the_watch_leaves_the_iphone(host, tmp_path, mailbox_url, kind, body):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    watch, _ = _watch(host, tmp_path, mailbox_url, phone)

    assert [k for k, _, _ in _answer(host, watch, body, kind)] == [protocol.REVOKED]
    assert host.records.get(welcome["guest"]).active
    assert _devices(host, welcome["guest"]) == {phone.device: None}
    assert _answer(host, phone, {"req": "bots-0004"}, protocol.BOTS)[0][2]["ok"]


def test_a_watch_lets_nothing_in_and_an_iphone_cant_leave_as_one(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    watch, _ = _watch(host, tmp_path, mailbox_url, phone)
    before = _devices(host, welcome["guest"])

    for app, do in ((watch, "invite"), (watch, "remove"), (phone, "leave")):
        [(_, _, reply)] = _answer(host, app, {"req": f"no-{do}-01", "do": do})
        assert reply == protocol.reply_body(f"no-{do}-01", code="not_yours")
    assert _devices(host, welcome["guest"]) == before


def test_removing_the_iphone_or_revoking_the_guest_ends_the_watch(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    watch, _ = _watch(host, tmp_path, mailbox_url, phone)
    tablet, _, _ = _joined(host, tmp_path, mailbox_url, name="tablet", guest_id=welcome["guest"])
    waiting = _invited(host, phone, "watch-0002")

    handlers.remove_device(host.root, welcome["guest"], phone.device, loop=host)
    assert _devices(host, welcome["guest"]) == {tablet.device: None}
    assert [k for k, _, _ in watch.read()] == [protocol.REVOKED]
    assert host.lane.peer(watch.device) is None
    assert _refused(host, tmp_path, mailbox_url, waiting)

    second, _ = _watch(host, tmp_path, mailbox_url, tablet, name="second", req="watch-0004")
    handlers.revoke(host.root, welcome["guest"], loop=host)
    assert [k for k, _, _ in second.read()] == [protocol.REVOKED]


def test_one_guests_switch_never_touches_anothers_watch(host, tmp_path, mailbox_url):
    mei, on_mei, _ = _joined(host, tmp_path, mailbox_url)
    ken, on_ken, _ = _joined(host, tmp_path, mailbox_url, name="ken")
    watch, _ = _watch(host, tmp_path, mailbox_url, ken)

    _answer(host, mei, {"req": "watch-0005", "do": "remove"})
    assert _devices(host, on_ken["guest"]) == {ken.device: None, watch.device: ken.device}


def test_the_same_request_again_gets_the_same_invite_and_nothing_keeps_it(host, tmp_path, mailbox_url):
    phone, _, _ = _joined(host, tmp_path, mailbox_url)
    first = _invited(host, phone)
    sent = []
    host._send_reply = lambda guest, peer, body, **_: sent.append((guest, body))
    phone.ask(protocol.WATCH, {"req": "watch-0001", "do": "invite", "owner": "Eric"})
    host.poll_once(wait=0)
    assert host.wait_idle(10)

    [(kept_for, again)] = sent
    assert kept_for is None and _payload(again["data"]["url"]) == first
    kept = b"".join(p.read_bytes() for p in (host.root / "conduit-guests").rglob("*") if p.is_file())
    assert first["secret"].encode() not in kept


def test_watch_invites_are_short_and_never_use_up_the_owners(tmp_path):
    now = [1_800_000_000]
    made = records_module.GuestRecords(tmp_path, profile_names=lambda: {"laifu"}, clock=lambda: now[0])
    invite, secret = made.invite("Mei", "shared", ("laifu",))
    guest = made.join(invite.id, secret, records_module.Device("phone", "iPhone", 0, 0))
    for _ in range(records_module.MAX_INVITES + 2):
        last, last_secret = made.invite("Mei", "shared", ("laifu",), guest_id=guest.id, parent="phone")
    assert made.invite_ids() == {invite.id, last.id}
    for _ in range(records_module.MAX_INVITES):
        made.invite("Ann", "shared", ("laifu",))
    with pytest.raises(records_module.GuestRecordError, match="At most"):
        made.invite("Ann", "shared", ("laifu",))
    now[0] += records_module.WATCH_INVITE_TTL_S
    with pytest.raises(records_module.GuestRecordError) as late:
        made.join(last.id, last_secret, records_module.Device("watch", "Apple Watch", 0, 0))
    assert late.value.code == "invite_expired"


def test_a_watch_set_up_again_makes_the_oldest_give_way(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    watches = [_watch(host, tmp_path, mailbox_url, phone, name=f"w{i}", req=f"watch-001{i}")[0]
               for i in range(records_module.WATCHES_PER_DEVICE + 1)]

    kept = _devices(host, welcome["guest"])
    assert len(kept) == records_module.WATCHES_PER_DEVICE + 1 and watches[-1].device in kept
    assert phone.device in kept


def test_a_watch_is_never_what_a_reminder_reached(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    watch, _ = _watch(host, tmp_path, mailbox_url, phone)
    store = host.reminders.store

    [(_, _, reply)] = _answer(host, watch, {"req": "rem-00001", "zone": "Europe/Oslo"}, protocol.REMINDERS)
    assert reply["ok"] and store.shows_on(welcome["guest"]) == frozenset()
    _answer(host, phone, {"req": "rem-00002", "zone": "Europe/Oslo"}, protocol.REMINDERS)
    assert store.shows_on(welcome["guest"]) == {phone.device}


def test_records_keep_whose_watch_it_is(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    watch, _ = _watch(host, tmp_path, mailbox_url, phone)

    rows = json.loads((host.root / "conduit-guests" / "guests.json").read_text())["guests"][welcome["guest"]]["devices"]
    assert [row.get("parent") for row in rows] == [None, phone.device]
    shown = handlers.guest_row(host.records.get(welcome["guest"]), host.ledger)["devices"]
    assert "watch_of" not in shown[0] and shown[1]["watch_of"] == phone.device


def test_an_earlier_switch_arriving_again_undoes_nothing(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    old_invite = {"req": "watch-0001", "do": "invite", "owner": "Eric"}
    old_remove = {"req": "watch-0002", "do": "remove"}
    _answer(host, phone, old_invite)
    assert _answer(host, phone, old_remove)[0][2]["ok"]
    waiting = _invited(host, phone, "watch-0003")

    [(_, _, reply)] = _answer(host, phone, old_invite)
    assert reply == protocol.reply_body("watch-0001", code="unavailable")
    [(_, _, reply)] = _answer(host, phone, old_remove)
    assert reply == protocol.reply_body("watch-0002", {"watch": False})  # what it was told then
    assert waiting["invite"] in host.records.invite_ids()
    watch = GuestApp(tmp_path, "watch", mailbox_url)
    watch.join(waiting)
    host.poll_once(wait=0)
    assert host.wait_idle(10)
    assert watch.read()[0][0] == protocol.WELCOME
    # Also in a dashboard started since, which kept nothing in memory.
    host.watch_asked.clear()
    assert _answer(host, phone, old_remove)[0][2]["ok"]
    assert _devices(host, welcome["guest"])[watch.device] == phone.device


def test_the_same_request_after_its_invite_ran_out_gets_one_that_works(host, tmp_path, mailbox_url):
    phone, _, _ = _joined(host, tmp_path, mailbox_url)
    first = _invited(host, phone)
    req, body = host.watch_invites[phone.device]
    body["data"]["expires_at"] = int(host.clock()) - 1
    again = _invited(host, phone)
    assert again["invite"] != first["invite"] and again["exp"] > host.clock()


def test_an_invite_no_longer_kept_leaves_no_sender_behind(host, tmp_path, mailbox_url):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    host.poll_once(wait=0)

    def senders():
        host.poll_once(wait=0)
        assert host.wait_idle(10)
        return host.lane.invite_senders()

    _invited(host, phone, "watch-0001")
    second = _invited(host, phone, "watch-0002")["invite"]
    assert senders() == {second}
    host.watch_invites.clear()  # as after a restart
    third = _invited(host, phone, "watch-0005")["invite"]
    assert senders() == {third}
    _answer(host, phone, {"req": "watch-0003", "do": "remove"})
    assert senders() == set()
    _invited(host, phone, "watch-0004")
    handlers.remove_device(host.root, welcome["guest"], phone.device, loop=host)
    assert senders() == set()
    assert phone.device not in host.watch_asked and phone.device not in host.watch_invites


def test_a_revoked_guests_watch_invite_goes_with_them(host, tmp_path, mailbox_url, monkeypatch):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    host.records.invite("Ben", "shared", ("laifu",))  # so the lane still reads once the guest is gone
    host.poll_once(wait=0)
    waiting = _invited(host, phone)["invite"]
    host.watch_invites.clear()  # as after a restart
    handlers.revoke(host.root, welcome["guest"], loop=host)
    assert waiting not in host.records.invite_ids()
    with monkeypatch.context() as down:
        def fails(wait):
            raise RuntimeError("the mailbox didn't answer")
        down.setattr(host.lane, "read_once", fails)
        with pytest.raises(RuntimeError):
            host.poll_once(wait=0)
    host.poll_once(wait=0)  # the read that failed didn't use the sweep up
    assert waiting not in host.lane.invite_senders()


def test_a_join_finished_after_a_crash_makes_the_oldest_give_way_too(host, tmp_path, mailbox_url, monkeypatch):
    phone, welcome, _ = _joined(host, tmp_path, mailbox_url)
    for i in range(records_module.WATCHES_PER_DEVICE):
        _watch(host, tmp_path, mailbox_url, phone, name=f"w{i}", req=f"watch-001{i}")
    last = GuestApp(tmp_path, "last", mailbox_url)
    invite = _invited(host, phone, "watch-0020")
    with monkeypatch.context() as crash:
        def dies(*args, **kwargs):
            raise RuntimeError("the dashboard went away")
        crash.setattr(handlers, "_welcome", dies)
        last.join(invite, req="join-0020", message_id="join-try1")
        host.poll_once(wait=0)
    assert len(_devices(host, welcome["guest"])) == records_module.WATCHES_PER_DEVICE + 2

    last.join(invite, req="join-0020", message_id="join-try2")
    host.poll_once(wait=0)
    assert host.wait_idle(10)
    kept = _devices(host, welcome["guest"])
    assert len(kept) == records_module.WATCHES_PER_DEVICE + 1 and last.device in kept


def test_removing_a_watch_stops_only_what_it_sent(root, api, fast):  # noqa: F811
    """The iPhone's running reply goes on, and no more of it goes to the Watch that joined it."""
    loop, guest = _revocable(root)
    records = loop.records
    invite, secret = records.invite("Ann", "shared", ("laifu",), guest_id=guest.id, parent="dev-a")
    records.join(invite.id, secret, records_module.Device(id="dev-w", name="Apple Watch", joined_at=0, last_seen=0))
    loop.lane.peers["dev-w"] = peer("dev-w")
    going_on = SimpleNamespace(posted=threading.Semaphore(0))  # the iPhone's own wait: a stop only ends the Watch's

    def reply_that_waits(on, run, ends):
        api.stream = lambda session_id, body: Waits(on, [
            _frame("run.started", {"run_id": run}) + _frame("assistant.delta", {"delta": "Working"}), WAIT,
            _frame("assistant.delta", {"delta": " on"}) + _frame(ends, {}) + _frame("done", {})])

    try:
        for device, turn, on, ends in (("dev-a", "turn-3001", going_on, "run.completed"),
                                       ("dev-w", "turn-3002", api, "run.cancelled")):
            reply_that_waits(on, f"run_{device}", ends)
            loop.lane.deliver(peer(device), protocol.SEND, send(turn))
            assert loop.poll_once(wait=0) == 1
            assert _until(lambda: loop.lane.to(device, protocol.STREAM))
        loop.live_audience("turn-3001").add(peer("dev-w"))
        with loop.records._update() as state:  # a removal cut short: off the record, its turn still going
            state.guests[guest.id] = replace(state.guests[guest.id], devices=tuple(
                d for d in state.guests[guest.id].devices if d.id != "dev-w"))
        assert loop._goes_on(loop.ledger.get("turn-3001"), {"dev-x"})
        assert not loop._goes_on(loop.ledger.get("turn-3002"), {"dev-x"})

        handlers.remove_device(root, guest.id, "dev-w", loop=loop)
        assert loop.ledger.get("turn-3002").failure == "stopped"
        assert loop.ledger.get("turn-3001").state == "running"
        told = len(loop.lane.to("dev-w"))
        going_on.posted.release()
        settle(loop)
        assert loop.ledger.get("turn-3001").state == "done"
        assert len(loop.lane.to("dev-w")) == told and loop.lane.to("dev-w")[-1][1] == protocol.REVOKED
    finally:
        going_on.posted.release()
        api.posted.release()
        loop.stop()
