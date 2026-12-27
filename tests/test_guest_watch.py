"""A guest's Apple Watch: its own device, let in by the guest's iPhone and never more than it (guest.watch)."""
import json

from test_guest_join import (GuestApp, _joined, _payload, _until, fast, handlers, host, loop_module,  # noqa: F401
                             protocol, records_module)
from test_guest_loop import api, records, replies, root  # noqa: F401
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
    late = GuestApp(tmp_path, "late", mailbox_url)
    late.join(waiting)
    host.poll_once(wait=0)
    assert [(kind, body["code"]) for kind, _, body in late.read()] == [(protocol.REPLY, "invite_unknown")]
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
    assert _answer(host, phone, {"req": "watch-0001", "do": "invite"}) == []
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
    late = GuestApp(tmp_path, "late", mailbox_url)
    late.join(waiting)
    host.poll_once(wait=0)
    assert late.read()[0][2]["code"] == "invite_unknown"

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
