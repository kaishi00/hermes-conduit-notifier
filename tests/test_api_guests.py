"""The owner's guest routes (guest access, stage 2): invites, the list, changes,
Always allows, revoke and removing a device, chat authors, and the guest loop
the dashboard starts."""
import importlib.util
import io
import json
import pathlib
import sys
import types
import urllib.error

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_guest_loop import FakeLane, peer  # noqa: F401 - loads the plugin's guest modules too

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"
URL_PREFIX = "conduit://guest#"


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_guests", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()
# The dashboard's own copies of the plugin's modules: what its routes use.
handlers = api.core._plugin_package_module("guest_handlers")
loop_module = api.core._plugin_package_module("guest_loop")
records_module = api.core._plugin_package_module("guest_records")
ledger_module = api.core._plugin_package_module("guest_ledger")
sealing = api.core._plugin_package_module("sealing")
links_module = api.core._plugin_package_module("room_links")


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class InviteLane(FakeLane):
    """The lane without a mailbox: invite senders, device peers and forgets kept here."""

    def __init__(self):
        super().__init__()
        self.senders = {}
        self.peers = {}
        self.forgotten = []

    def identity(self):
        return types.SimpleNamespace(inbox="i" * 43, signing_public=b"\1" * 32, sealing_public=b"\2" * 32)

    def mailbox(self):
        return types.SimpleNamespace(url="https://mailbox.example")

    def put_invite_sender(self, invite_id, token):
        self.senders[invite_id] = token

    def forget_invite_sender(self, invite_id):
        return self.senders.pop(invite_id, None) is not None

    def invite_senders(self):
        return set(self.senders)

    def peer(self, peer_id):
        return self.peers.get(peer_id)

    def forget(self, peer_id):
        self.forgotten.append(peer_id)
        self.peers.pop(peer_id, None)


@pytest.fixture
def host(tmp_path, monkeypatch):
    # Independent host fixtures must not consume one another's route budget.
    monkeypatch.setattr(api.guests, "_guests_limiter", api.core._MintLimiter(
        api.guests.GUESTS_LIMIT, api.guests.GUESTS_WINDOW_S, message="Too many guest requests"))
    root = tmp_path / "hermes"
    for profile, name in (("laifu", "Laifu"), ("kumo", "Kumo the Cloud")):
        (root / "profiles" / profile).mkdir(parents=True)
        (root / "profiles" / profile / "profile.yaml").write_text(f"display_name: {name}\n")
    clock = Clock()
    lane = InviteLane()
    loop = loop_module.GuestLoop(root, home=root, lane=lane, clock=clock)
    monkeypatch.setattr(api.guests, "_loop", lambda: loop)
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: True)  # each bot has its API server key
    yield types.SimpleNamespace(root=root, loop=loop, lane=lane, clock=clock, records=loop.records,
                                ledger=loop.ledger)
    loop.stop()
    assert loop.wait_idle(10)


def _client():
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _payload(url):
    assert url.startswith(URL_PREFIX)
    return json.loads(sealing.unb64u(url[len(URL_PREFIX):], ValueError))


def add_guest(records, device_id, name="Ayaka", mode="shared", bots=("laifu",)):
    invite, secret = records.invite(name, mode, bots)
    return records.join(invite.id, secret, records_module.Device(id=device_id, name="Pixel", joined_at=0, last_seen=0))


# --- Invites ---------------------------------------------------------------------


@pytest.mark.parametrize("replace", [False, True])
def test_deleted_profile_is_not_setup_or_a_replacement(host, monkeypatch, replace):
    guest = add_guest(host.records, "dev-first", bots=("laifu", "kumo"))
    held, secret = host.records.invite("Ayaka", "shared", guest.bots, guest_id=guest.id)
    path = host.root / "profiles" / "kumo"
    path.rename(path.with_name("renamed"))
    if replace:
        path.mkdir()
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: (home / "profiles" / profile).is_dir())
    client = _client()
    url = f"{BASE}/guests"
    request = {"name": "Ayaka", "mode": "shared", "guest_id": guest.id, "bots": ["laifu"]}
    response = client.post(url + "/invites", json=request)
    device = records_module.Device(id="dev-second", name="Phone", joined_at=0, last_seen=0)
    code = "joined"
    try:
        host.records.join(held.id, secret, device, vet_bots=lambda bots: handlers.refuse_unready(host.root, bots))
    except records_module.GuestRecordError as exc:
        code = exc.code
    row = client.get(url).json()["guests"][0]
    assert (response.status_code, response.json().get("code"), code, row.get("stale_bots")) == (
        409, "stale_bot", "stale_bot", ["kumo"])
    assert not host.lane.senders and not host.records.by_device(device.id)
    assert host.records.check_invite(held.id, secret)
    assert row["bots"] == ["laifu", "kumo"]
    assert [b["id"] for b in handlers.on_bots(host.loop, host.records.get(guest.id), None, {"req": "refresh1"})["data"]["bots"]] == ["laifu"]
    repair = client.patch(f"{url}/{guest.id}", json={"bots": ["laifu"], "grant_revision": row["grant_revision"]})
    assert repair.status_code == 200
    assert repair.json()["guest"]["stale_bots"] == []
    joined = host.records.join(held.id, secret, device)
    assert joined.bots == ("laifu",) and joined.id == guest.id
    assert {d.id for d in joined.devices} == {"dev-first", "dev-second"}
    assert host.records.by_device("dev-first").bots == ("laifu",)
    assert host.records.by_device("dev-second").bots == ("laifu",)
    assert client.post(url + "/invites", json=request).status_code == 200

def test_deleted_only_bot_never_redirects_private_or_shared_chats(host):
    guest = add_guest(host.records, "dev-a", mode="private")
    other = add_guest(host.records, "dev-b", bots=("kumo",))
    private = ledger_module.Chat("private-chat", "laifu", guest.id, "private", int(host.clock()))
    host.ledger.add_chat(private)
    client = _client()
    path = host.root / "profiles" / "laifu"
    path.rename(path.with_name("long-gone"))
    missing = host.records.get(guest.id)
    assert handlers.on_bots(host.loop, missing, None, {"req": "list-001"})["data"]["bots"] == []
    assert handlers.on_chats(host.loop, missing, None, {"req": "list-002", "bot": "laifu"})["code"] == "stale_bot"
    assert handlers.on_send(host.loop, missing, None, {
        "turn": "turn-001", "req": "send-001", "bot": "laifu", "chat": "new", "text": "hello"})["code"] == "stale_bot"
    assert handlers.on_send(host.loop, missing, None, {
        "turn": "turn-002", "req": "send-002", "chat": private.id, "text": "hello"})["code"] == "stale_bot"
    assert not handlers.guest_chats.can_see(missing, private, None, host.ledger)
    assert client.patch(f"{BASE}/guests/{guest.id}", json={"mode": "shared"}).status_code == 200
    assert client.patch(f"{BASE}/guests/{guest.id}", json={
        "bots": ["kumo"], "grant_revision": missing.grant_revision}).status_code == 200
    assert host.ledger.chat("private-chat") == private
    assert not handlers.guest_chats.can_see(other, private, None, host.ledger)
    assert not handlers.guest_chats.can_see(host.records.get(guest.id), private, None, host.ledger)


def test_explicit_replacement_does_not_inherit_always_approvals(host):
    guest = add_guest(host.records, "dev-a", bots=("laifu", "kumo"))
    host.ledger.allow(guest.id, "kumo", "ls *")
    host.ledger.allow(guest.id, "laifu", "ls *")
    path = host.root / "profiles" / "kumo"
    path.rename(path.with_name("renamed"))
    path.mkdir()
    stale = host.records.get(guest.id)
    client = _client()
    url = f"{BASE}/guests/{guest.id}"
    removal = client.patch(url, json={"bots": ["laifu"], "grant_revision": stale.grant_revision})
    revision = removal.json()["guest"]["grant_revision"]
    assert client.patch(url, json={"bots": list(guest.bots)}).json()["code"] == "grant_changed"
    assert client.patch(url, json={"bots": list(guest.bots), "grant_revision": revision}).status_code == 200
    assert not host.ledger.allowed(guest.id, "kumo")
    assert host.ledger.is_allowed(guest.id, "laifu", ["ls *"])


def test_stale_revision_cannot_regrant_or_invite_after_owner_repair(host):
    guest = add_guest(host.records, "dev-a", bots=("laifu", "kumo"))
    client = _client()
    url = f"{BASE}/guests"
    old = client.get(url).json()["guests"][0]["grant_revision"]
    assert isinstance(old, str) and old
    assert client.patch(f"{url}/{guest.id}", json={"bots": ["laifu"], "grant_revision": old}).status_code == 200
    stale = {"grant_revision": old, "bots": ["laifu", "kumo"]}
    for reply in (client.patch(f"{url}/{guest.id}", json=stale), client.post(url + "/invites", json={
            **stale, "guest_id": guest.id, "name": guest.name, "mode": guest.mode})):
        assert reply.status_code == 409 and reply.json()["code"] == "grant_changed"
    assert not host.lane.senders
    assert host.records.get(guest.id).bots == ("laifu",)


def test_unreadable_identity_is_not_deletion_and_removal_still_works(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", bots=("laifu", "kumo"))
    identify = records_module.profile_identity

    def unavailable(root, bot):
        if bot == "laifu":
            raise PermissionError("profile temporarily inaccessible")
        return identify(root, bot)

    client = _client()
    with monkeypatch.context() as m:
        m.setattr(records_module, "profile_identity", unavailable)
        now = host.records.get(guest.id)
        assert not now.stale_bots and now.unavailable_bots == ("laifu",)
        assert handlers.on_bots(host.loop, now, None, {"req": "list-003"})["code"] == "unavailable"
        assert client.patch(f"{BASE}/guests/{guest.id}", json={
            "bots": ["laifu"], "grant_revision": now.grant_revision}).status_code == 200
    assert host.records.get(guest.id).live_bots == ("laifu",)


def test_private_chat_on_removed_unchanged_profile_can_still_be_deleted(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", mode="private", bots=("laifu", "kumo"))
    host.ledger.add_chat(ledger_module.Chat("private-chat", "laifu", guest.id, "private", int(host.clock())))
    host.records.update(guest.id, bots=("kumo",))
    deleted = []
    monkeypatch.setattr(handlers.guest_turns, "api_endpoint", lambda home, bot: (bot, "unused"))
    monkeypatch.setattr(handlers.guest_turns, "delete_chat", lambda bot, _, chat: deleted.append((bot, chat)) or True)
    assert _client().delete(f"{BASE}/guests/{guest.id}?delete_chats=1").status_code == 200
    assert deleted == [("laifu", "private-chat")]
    assert host.ledger.chat("private-chat") is None


@pytest.mark.parametrize("removed_again", [False, True])
def test_delete_after_regrant_targets_new_profile_chats_only(host, monkeypatch, removed_again):
    guest = add_guest(host.records, "dev-a", mode="private", bots=("laifu", "kumo"))
    host.ledger.add_chat(ledger_module.Chat("old-private", "laifu", guest.id, "private", int(host.clock())))
    path = host.root / "profiles" / "laifu"
    path.rename(path.with_name("renamed"))
    path.mkdir()
    removed = host.records.update(guest.id, bots=("kumo",))
    fresh = host.records.update(guest.id, bots=("laifu", "kumo"), grant_revision=removed.grant_revision)
    host.ledger.add_chat(ledger_module.Chat("new-private", "laifu", guest.id, "private", int(host.clock()),
                                           profile_identity=dict(fresh.identities)["laifu"]))
    if removed_again:
        host.records.update(guest.id, bots=("kumo",))
    deleted = []
    monkeypatch.setattr(handlers.guest_turns, "api_endpoint", lambda home, bot: (bot, "unused"))
    monkeypatch.setattr(handlers.guest_turns, "delete_chat", lambda bot, _, chat: deleted.append((bot, chat)) or True)
    assert _client().delete(f"{BASE}/guests/{guest.id}?delete_chats=1").status_code == 200
    assert deleted == [("laifu", "new-private")]
    assert host.ledger.chat("old-private") is not None
    assert host.ledger.chat("new-private") is None


def test_same_name_replacement_cannot_use_earlier_chats_or_create_one_from_an_old_send(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", mode="private", bots=("laifu", "kumo"))
    path = host.root / "profiles" / "laifu"
    path.rename(path.with_name("renamed"))
    path.mkdir()
    removed = host.records.update(guest.id, bots=("kumo",))
    fresh = host.records.update(guest.id, bots=guest.bots, grant_revision=removed.grant_revision)
    for snapshot, cid, allowed in [(guest, "old-private", False), (fresh, "new-private", True)]:
        chat = ledger_module.Chat(cid, "laifu", guest.id, "private", int(host.clock()),
                                  profile_identity=dict(snapshot.identities)["laifu"])
        host.ledger.add_chat(chat)
        assert handlers.guest_chats.can_see(fresh, host.ledger.chat(cid), None, host.ledger) is allowed
    req = {"turn": "turn-008", "req": "send-008", "chat": "old-private", "text": "hello"}
    assert handlers.on_send(host.loop, fresh, None, req)["code"] == "not_yours"
    with pytest.raises(handlers.guest_chats.GuestRefused) as refused:
        handlers.guest_chats.page_for(fresh, "old-private", None, host.ledger, host.root)
    assert refused.value.code == "not_yours"
    monkeypatch.setattr(host.loop, "holding", lambda: True)
    monkeypatch.setattr(handlers.guest_turns, "api_endpoint", lambda *_: ("local", "unused"))
    monkeypatch.setattr(handlers.guest_turns, "create_chat", lambda *a, **kw: pytest.fail("old send reached new bot"))
    assert handlers.on_send(host.loop, guest, None, {**req, "chat": "new", "bot": "laifu"})["code"] == "not_yours"


def test_owner_can_revoke_without_deleting_from_an_unrelated_replacement(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", mode="private")
    private = ledger_module.Chat("private-chat", "laifu", guest.id, "private", int(host.clock()))
    host.ledger.add_chat(private)
    path = host.root / "profiles" / "laifu"
    path.rename(path.with_name("renamed"))
    path.mkdir()
    monkeypatch.setattr(handlers.guest_turns, "api_endpoint", lambda *_: pytest.fail("not the same bot"))
    response = _client().delete(f"{BASE}/guests/{guest.id}?delete_chats=1")
    assert response.status_code == 200
    assert host.records.get(guest.id) is None
    assert host.ledger.chat(private.id) == private


@pytest.mark.parametrize("revision", [None, "", "  ", True, [], "x" * 129])
def test_malformed_revision_is_not_a_legacy_edit(host, revision):
    guest = add_guest(host.records, "dev-a")
    change = {"bots": ["kumo"], "grant_revision": revision}
    client = _client()
    assert client.patch(f"{BASE}/guests/{guest.id}", json=change).status_code == 400
    assert client.post(f"{BASE}/guests/invites", json={
        **change, "name": guest.name, "mode": guest.mode, "guest_id": guest.id}).status_code == 400
    assert host.records.get(guest.id).bots == ("laifu",)
    assert not host.lane.senders


def test_invite_route_returns_a_guest_url(host, caplog):
    caplog.set_level("DEBUG")
    response = _client().post(f"{BASE}/guests/invites",
                              json={"name": "Mei", "mode": "private", "bots": ["laifu"], "owner": "Eric"})

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    answer = response.json()
    invite = _payload(answer["url"])
    assert invite["owner"] == "Eric" and invite["bots"] == [{"id": "laifu", "name": "Laifu"}]
    assert answer["invite"] == {"id": invite["invite"], "name": "Mei", "bots": ["laifu"], "mode": "private",
                                "expires_at": invite["exp"]}
    assert set(answer) == {"url", "link", "invite"}
    # The tappable link carries the same invite after ``#``, which the site never sees.
    assert answer["link"] == "https://hermesconduit.app/join#" + answer["url"][len(URL_PREFIX):]
    assert host.lane.senders == {invite["invite"]: invite["token"]}
    # Nothing secret in the log, and no names.
    for secret in (invite["secret"], invite["token"], "Mei", "Eric"):
        assert secret not in caplog.text


def test_an_invite_for_a_bot_not_set_up_answers_bot_not_ready(host, monkeypatch):
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: profile != "kumo")
    response = _client().post(f"{BASE}/guests/invites", json={"name": "Mei", "mode": "shared", "bots": ["kumo"]})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "bot_not_ready"
    assert host.lane.senders == {}


def test_giving_a_guest_a_bot_not_set_up_answers_bot_not_ready(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", bots=("laifu",))
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: profile != "kumo")
    refused = _client().patch(f"{BASE}/guests/{guest.id}", json={"bots": ["laifu", "kumo"]})
    assert refused.status_code == 409 and refused.json()["code"] == "bot_not_ready"
    assert host.records.get(guest.id).bots == ("laifu",)
    # A bot the guest already has isn't checked again: other edits still go through.
    monkeypatch.setattr(handlers, "serves_guests", lambda home, profile, **_: False)
    assert _client().patch(f"{BASE}/guests/{guest.id}", json={"bots": ["laifu"], "name": "Mei"}).status_code == 200


def test_an_invite_with_no_owner_is_from_your_host(host):
    answer = _client().post(f"{BASE}/guests/invites", json={"name": "Mei", "mode": "shared", "bots": ["laifu"]})

    assert answer.status_code == 200, answer.text
    assert _payload(answer.json()["url"])["owner"] == handlers.OWNER_FALLBACK


@pytest.mark.parametrize("body, status, code", [
    ({"name": "Mei", "mode": "shared", "bots": ["nobody"]}, 400, "unknown_bot"),
    ({"name": "Mei", "mode": "public", "bots": ["laifu"]}, 400, "invalid"),
    ({"name": "", "mode": "shared", "bots": ["laifu"]}, 400, "invalid"),
    ({"name": "Mei", "mode": "shared", "bots": []}, 400, "invalid"),
    ({"name": "Mei", "mode": "shared", "bots": "laifu"}, 400, "invalid"),
    ({"name": "Mei", "mode": "shared", "bots": ["laifu"], "owner": 7}, 400, "invalid"),
    ({"name": "Mei", "mode": "shared", "bots": ["laifu"], "guest_id": "nobody"}, 404, "unknown_guest"),
    (["not", "an", "object"], 400, "invalid"),
])
def test_an_invite_route_refuses_bad_input_with_a_code(host, body, status, code):
    response = _client().post(f"{BASE}/guests/invites", json=body)

    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    # Conduit's dashboard bridge passes on `detail`: the code rides there too.
    assert response.json()["detail"]["code"] == code and response.json()["detail"]["message"]
    assert host.lane.senders == {}


def test_an_invite_for_another_device_names_the_guest(host):
    guest = add_guest(host.records, "dev-a")

    answer = _client().post(f"{BASE}/guests/invites",
                            json={"name": "Ayaka", "mode": "shared", "bots": ["laifu"], "guest_id": guest.id})

    assert answer.status_code == 200, answer.text
    made = host.records._read().invites[answer.json()["invite"]["id"]][0]
    assert made.guest_id == guest.id


# --- The list --------------------------------------------------------------------


def test_list_shows_usage_and_private_sessions(host):
    shared = add_guest(host.records, "dev-a", name="Ayaka", bots=("laifu", "kumo"))
    private = add_guest(host.records, "dev-b", name="Ben", mode="private")
    ledger = host.ledger
    ledger.add_chat(ledger_module.Chat("chat_ben", "laifu", private.id, "private", 1))
    ledger.add_chat(ledger_module.Chat("chat_aya", "laifu", shared.id, "shared", 1))
    for n, chat in enumerate(("chat_aya", "chat_aya")):
        ledger.begin(f"turn-{n}", shared.id, chat, "laifu")
        ledger.end(f"turn-{n}", "done", text="Hi", usage={"input_tokens": 10, "output_tokens": 4}, last_n=1)
    ledger.allow(shared.id, "kumo", "recursive delete")

    response = _client().get(f"{BASE}/guests")

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["private_sessions"] == ["chat_ben"]
    by_name = {row["name"]: row for row in answer["guests"]}
    assert by_name["Ayaka"] == {
        "stale_bots": [], "grant_revision": shared.grant_revision,
        "id": shared.id, "name": "Ayaka", "mode": "shared", "bots": ["laifu", "kumo"], "cap_per_day": None,
        "commands": False, "devices": [{"id": "dev-a", "name": "Pixel", "last_seen": int(host.clock.now),
                                                       "notifications": False}],
        "usage": {"today": {"turns": 2, "input_tokens": 20, "output_tokens": 8},
                  "month": {"turns": 2, "input_tokens": 20, "output_tokens": 8}},
        "allowed": [{"bot": "kumo", "pattern": "recursive delete", "at": int(host.clock.now)}],
        "revoked": False}
    assert by_name["Ben"]["usage"]["today"]["turns"] == 0 and by_name["Ben"]["mode"] == "private"


def test_an_empty_host_lists_no_guests(host):
    assert _client().get(f"{BASE}/guests").json() == {"guests": [], "private_sessions": [], "shared_sessions": []}


def test_the_owner_hears_who_started_each_shared_chat_and_no_private_one(host):
    mei = add_guest(host.records, "dev-a", name="Mei")
    ben = add_guest(host.records, "dev-b", name="Ben", mode="private")
    for chat, by, mode in (("chat_mei", mei.id, "shared"), ("chat_ben", ben.id, "private"),
                           ("chat_gone", "g_gone", "shared"), ("chat_own", "owner", "shared")):
        host.ledger.add_chat(ledger_module.Chat(chat, "laifu", by, mode, 1))

    # Its bot is gone and another has the name now: it would label the new bot's chat.
    host.ledger.add_chat(ledger_module.Chat("chat_old_bot", "laifu", mei.id, "shared", 1, "1:" + "0" * 32))

    # A guest made Shared later keeps the chats they started as Private ones Private.
    host.records.update(ben.id, mode="shared")
    host.records.update(mei.id, name="Mei Lin")
    answer = _client().get(f"{BASE}/guests").json()

    assert answer["shared_sessions"] == [{"id": "chat_gone", "bot": "laifu", "guest": "g_gone", "name": None},
                                         {"id": "chat_mei", "bot": "laifu", "guest": mei.id, "name": "Mei Lin"}]
    assert answer["private_sessions"] == ["chat_ben"]


def test_chat_authors_name_the_guest_who_started_a_shared_chat(host):
    guest = add_guest(host.records, "dev-a", name="Mei")
    other = add_guest(host.records, "dev-b", name="Ben", mode="private")
    host.ledger.add_chat(ledger_module.Chat("chat_mei", "laifu", guest.id, "shared", 1))
    host.ledger.add_chat(ledger_module.Chat("chat_ben", "laifu", other.id, "private", 1))

    response = _client().get(f"{BASE}/guests/chat-authors", params={"ids": "chat_mei,chat_ben,chat_owner"})

    assert response.status_code == 200, response.text
    assert response.json() == {"chat_mei": {"guest": guest.id, "name": "Mei"}}


def test_chat_authors_reads_the_ledgers_chats_in_one_batch(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", name="Mei")
    host.ledger.add_chat(ledger_module.Chat("chat_mei", "laifu", guest.id, "shared", 1))
    monkeypatch.setattr(host.ledger, "chat", lambda *_a: pytest.fail("per-chat read"))
    response = _client().get(f"{BASE}/guests/chat-authors", params={"ids": "chat_mei,chat_other"})
    assert response.status_code == 200, response.text
    assert response.json() == {"chat_mei": {"guest": guest.id, "name": "Mei"}}


@pytest.mark.parametrize("ids", ["", ",".join(f"c{n}" for n in range(201)), "a" * 300])
def test_chat_authors_refuses_a_bad_list(host, ids):
    response = _client().get(f"{BASE}/guests/chat-authors", params={"ids": ids})

    assert response.status_code == 400 and response.json()["code"] == "invalid"


# --- Changes ---------------------------------------------------------------------


def test_patch_changes_a_guest(host):
    guest = add_guest(host.records, "dev-a")
    client = _client()

    response = client.patch(f"{BASE}/guests/{guest.id}",
                            json={"name": "Aya", "mode": "private", "bots": ["kumo"], "cap_per_day": 20})

    assert response.status_code == 200, response.text
    row = response.json()["guest"]
    assert (row["name"], row["mode"], row["bots"], row["cap_per_day"]) == ("Aya", "private", ["kumo"], 20)
    # A null cap means no cap; leaving it out leaves it.
    assert client.patch(f"{BASE}/guests/{guest.id}", json={"name": "Ayaka"}).json()["guest"]["cap_per_day"] == 20
    assert client.patch(f"{BASE}/guests/{guest.id}", json={"cap_per_day": None}).json()["guest"]["cap_per_day"] is None
    # The commands switch: off unless turned on, and only true or false.
    assert row["commands"] is False
    assert client.patch(f"{BASE}/guests/{guest.id}", json={"commands": True}).json()["guest"]["commands"] is True
    assert host.records.get(guest.id).commands is True
    assert client.patch(f"{BASE}/guests/{guest.id}", json={"commands": "yes"}).status_code == 400


@pytest.mark.parametrize("body, status, code", [
    ({"bots": ["nobody"]}, 400, "unknown_bot"),
    ({"mode": "public"}, 400, "invalid"),
    ({"cap_per_day": -1}, 400, "invalid"),
    ({"cap_per_day": True}, 400, "invalid"),
    ({"name": 5}, 400, "invalid"),
    ({"colour": "blue"}, 400, "invalid"),
])
def test_patch_refuses_bad_input_with_a_code(host, body, status, code):
    guest = add_guest(host.records, "dev-a")

    response = _client().patch(f"{BASE}/guests/{guest.id}", json=body)

    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    assert host.records.get(guest.id) == guest


def test_routes_for_an_unknown_guest_answer_unknown_guest(host):
    client = _client()
    for response in (client.patch(f"{BASE}/guests/nobody", json={"name": "X"}),
                     client.delete(f"{BASE}/guests/nobody"),
                     client.delete(f"{BASE}/guests/nobody/devices/dev-a"),
                     client.delete(f"{BASE}/guests/nobody/allowed", params={"bot": "laifu", "pattern": "x"})):
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "unknown_guest"


def test_deleting_an_always_allow_clears_only_that_one(host):
    guest = add_guest(host.records, "dev-a", bots=("laifu", "kumo"))
    host.ledger.allow(guest.id, "laifu", "recursive delete")
    host.ledger.allow(guest.id, "kumo", "recursive delete")

    response = _client().delete(f"{BASE}/guests/{guest.id}/allowed",
                                params={"bot": "laifu", "pattern": "recursive delete"})

    assert response.status_code == 200, response.text
    assert response.json()["guest"]["allowed"] == [{"bot": "kumo", "pattern": "recursive delete",
                                                    "at": int(host.clock.now)}]
    assert host.ledger.allowed(guest.id, "laifu") == []
    missing = _client().delete(f"{BASE}/guests/{guest.id}/allowed", params={"bot": "laifu"})
    assert missing.status_code == 400 and missing.json()["code"] == "invalid"


# --- Revoke and devices ----------------------------------------------------------


def test_revoke_route_revokes(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", mode="private")
    host.lane.peers["dev-a"] = peer("dev-a")
    host.ledger.add_chat(ledger_module.Chat("chat_aya", "laifu", guest.id, "private", 1))
    host.ledger.allow(guest.id, "laifu", "recursive delete")
    deleted = []
    turns = api.core._plugin_package_module("guest_turns")
    monkeypatch.setattr(turns, "api_endpoint", lambda home, profile: ("http://api.invalid", "key"))
    monkeypatch.setattr(turns, "delete_chat", lambda url, key, chat_id: deleted.append(chat_id) or True)

    response = _client().delete(f"{BASE}/guests/{guest.id}", params={"delete_chats": "1"})

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    assert host.records.all() == [] and host.lane.forgotten == ["dev-a"]
    assert deleted == ["chat_aya"] and host.ledger.chat("chat_aya") is None
    assert host.ledger.allowed(guest.id, "laifu") == []


def test_revoke_route_keeps_private_chats_by_default_and_checks_delete_chats(host):
    guest = add_guest(host.records, "dev-a", mode="private")
    host.ledger.add_chat(ledger_module.Chat("chat_aya", "laifu", guest.id, "private", 1))
    client = _client()

    bad = client.delete(f"{BASE}/guests/{guest.id}", params={"delete_chats": "yes"})
    assert bad.status_code == 400 and bad.json()["code"] == "invalid"
    assert host.records.get(guest.id).active

    assert client.delete(f"{BASE}/guests/{guest.id}").status_code == 200
    assert host.ledger.chat("chat_aya").mode == "private"


def test_removing_a_device_keeps_the_guest(host):
    guest = add_guest(host.records, "dev-a")
    invite, secret = host.records.invite("Ayaka", "shared", ("laifu",), guest_id=guest.id)
    host.records.join(invite.id, secret, records_module.Device(id="dev-b", name="iPad", joined_at=0, last_seen=0))
    host.lane.peers["dev-a"] = peer("dev-a")
    client = _client()

    response = client.delete(f"{BASE}/guests/{guest.id}/devices/dev-a")

    assert response.status_code == 200, response.text
    assert [d.id for d in host.records.get(guest.id).devices] == ["dev-b"]
    assert host.lane.forgotten == ["dev-a"]
    unknown = client.delete(f"{BASE}/guests/{guest.id}/devices/dev-z")
    assert unknown.status_code == 404 and unknown.json()["code"] == "unknown_device"


def test_a_device_id_is_checked_as_a_link_id(host):
    # A device's id is its envelope link id (room_envelope.LINK_ID, up to 48), longer than a guest id.
    device_id = "d" * 48
    guest = add_guest(host.records, device_id)
    host.lane.peers[device_id] = peer(device_id)
    client = _client()
    response = client.delete(f"{BASE}/guests/{guest.id}/devices/{device_id}")
    assert response.status_code == 200, response.text
    assert host.records.get(guest.id).devices == ()
    assert host.lane.forgotten == [device_id]
    for bad in ("d" * 49, "bad.id"):
        refused = client.delete(f"{BASE}/guests/{guest.id}/devices/{bad}")
        assert refused.status_code == 400 and refused.json()["code"] == "invalid", bad
    # A guest id is still held to the guest id pattern.
    refused = client.delete(f"{BASE}/guests/{'g' * 48}/devices/dev-a")
    assert refused.status_code == 400 and refused.json()["code"] == "invalid"


@pytest.mark.parametrize("path", ["/guests/bad.id", "/guests/" + "x" * 80])
def test_a_malformed_guest_id_is_refused(host, path):
    response = _client().delete(BASE + path)

    assert response.status_code in (400, 404)
    if response.status_code == 400:
        assert response.json()["code"] == "invalid"


# --- The loop in the dashboard ---------------------------------------------------


def test_the_guest_loop_starts_only_in_the_dashboard(host, monkeypatch):
    started = []
    monkeypatch.setattr(loop_module, "start", lambda root, home: started.append((root, home)))
    monkeypatch.setattr(api.guests, "_root", lambda: host.root)

    monkeypatch.delitem(sys.modules, "hermes_cli.web_server", raising=False)
    api.guests._start_guest_loop()
    assert started == []

    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", types.ModuleType("hermes_cli.web_server"))
    api.guests._start_guest_loop()
    assert started == [(host.root, host.root)]


def test_a_loop_with_no_guests_never_reads_the_mailbox(host):
    assert host.loop.poll_once(wait=0) == 0
    assert host.lane.reads == 0


def test_expired_invites_lose_their_senders_when_the_loop_starts(host):
    old, _ = host.records.invite("Mei", "shared", ("laifu",))
    host.lane.senders[old.id] = "token-old"
    host.lane.senders["stray"] = "token-stray"  # an invite another process already dropped
    host.clock.now += links_module.INVITE_TTL_S + 1
    fresh, _ = host.records.invite("Ben", "shared", ("laifu",))
    host.lane.senders[fresh.id] = "token-fresh"

    host.loop.poll_once(wait=0)
    assert host.loop.wait_idle(10)

    assert set(host.lane.senders) == {fresh.id}


def test_a_pruned_invite_loses_its_sender(host):
    host.loop.poll_once(wait=0)  # the start's sweep, with nothing to sweep
    old, _ = host.records.invite("Mei", "shared", ("laifu",))
    host.lane.senders[old.id] = "token-old"
    host.clock.now += links_module.INVITE_TTL_S + 1

    fresh, _ = host.records.invite("Ben", "shared", ("laifu",))  # this write drops the expired invite
    host.lane.senders[fresh.id] = "token-fresh"
    assert host.loop.wait_idle(10)

    assert set(host.lane.senders) == {fresh.id}


def test_a_revoke_left_half_done_finishes_when_the_loop_starts(host):
    guest = add_guest(host.records, "dev-a")
    host.lane.peers["dev-a"] = peer("dev-a")
    host.ledger.allow(guest.id, "laifu", "recursive delete")
    host.records.revoke(guest.id)  # and then the process went away

    host.loop.poll_once(wait=0)
    assert host.loop.wait_idle(10)

    assert host.records.all() == []
    assert host.lane.forgotten == ["dev-a"]
    assert host.ledger.allowed(guest.id, "laifu") == []


def test_the_revoke_handoff_and_the_routes_accept_the_same_ids(host):
    for guest_id, ok in (("a" * 32, True), ("a" * 33, False), ("a-b_C9", True), ("a.b", False), ("", False)):
        route_ok = _client().delete(f"{BASE}/guests/{guest_id}").status_code == 404 if guest_id else False
        try:
            loop_module.ask_revoke(host.root, guest_id, delete_chats=False)
            handoff_ok = True
        except ValueError:
            handoff_ok = False
        assert route_ok == ok == handoff_ok, guest_id
        assert records_module.ID.fullmatch(guest_id) is not None if ok else True
        if ok:
            loop_module.withdraw_revoke(host.root, guest_id)


def test_finishing_a_revoke_a_dead_process_claimed_leaves_no_files(host):
    guest = add_guest(host.records, "dev-a")
    host.lane.peers["dev-a"] = peer("dev-a")
    host.records.revoke(guest.id)
    requests = host.root / "conduit-guests" / "requests"
    requests.mkdir(parents=True, mode=0o700)
    (requests / f"revoke-{guest.id}.taken").write_text('{"delete_chats": false}')

    host.loop.poll_once(wait=0)
    assert host.loop.wait_idle(10)

    assert host.records.all() == []
    assert sorted(path.name for path in requests.iterdir()) == []  # no unread .answer, no .taken


def test_a_claim_whose_guest_is_gone_is_removed(host):
    add_guest(host.records, "dev-a")  # some work, so the loop recovers
    requests = host.root / "conduit-guests" / "requests"
    requests.mkdir(parents=True, mode=0o700)
    (requests / "revoke-gone.taken").write_text('{"delete_chats": true}')

    host.loop.poll_once(wait=0)
    assert host.loop.wait_idle(10)

    assert not (requests / "revoke-gone.taken").exists()


# --- A host that never uses guests ------------------------------------------------------


def test_a_host_with_no_guests_gets_no_ledger_file(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    (root / "profiles" / "laifu").mkdir(parents=True)
    monkeypatch.setattr(api.guests, "_root", lambda: root)
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server", types.ModuleType("hermes_cli.web_server"))
    try:
        api.guests._start_guest_loop()
        answer = _client().get(f"{BASE}/guests")
        assert answer.status_code == 200 and answer.json()["guests"] == []
    finally:
        loop = loop_module._loops.pop(str(root), None)
        if loop is not None:
            loop.stop()
    assert not (root / "conduit-guests" / ledger_module.FILE_NAME).exists()


def test_a_local_file_error_is_storage_unavailable_not_the_mailbox(host, monkeypatch):
    def broken(_loop):
        raise PermissionError("denied")

    monkeypatch.setattr(handlers, "owner_view", lambda *_a, **_k: broken(None))
    answer = _client().get(f"{BASE}/guests")
    assert answer.status_code == 500
    assert answer.json()["code"] == "storage_unavailable"


def _before_write(records, monkeypatch, action):
    """Make a competing write win immediately before the request takes the lock."""
    update = records._update

    def race():
        monkeypatch.setattr(records, "_update", update)
        action()
        return update()

    monkeypatch.setattr(records, "_update", race)


@pytest.mark.parametrize("ready", [False, True])
def test_device_invite_uses_locked_grant_for_check_and_link(host, monkeypatch, ready):
    guest = add_guest(host.records, "dev-a")
    seen = []

    def check(home, profile, **_):
        seen.append((profile, records_module._thread_lock.locked()))
        return ready

    monkeypatch.setattr(handlers, "serves_guests", check)
    _before_write(host.records, monkeypatch, lambda: host.records.update(guest.id, bots=("kumo",)))
    answer = _client().post(f"{BASE}/guests/invites",
                            json={"name": "Ayaka", "mode": "shared", "bots": ["laifu"], "guest_id": guest.id})
    assert seen == [("kumo", True)]
    if ready:
        assert answer.status_code == 200
        assert answer.json()["invite"]["bots"] == ["kumo"]
        assert _payload(answer.json()["url"])["bots"] == [{"id": "kumo", "name": "Kumo the Cloud"}]
    else:
        assert answer.status_code == 409 and answer.json()["code"] == "bot_not_ready"
        assert not host.lane.senders


@pytest.mark.parametrize("body", [{"name": "New"}, {"bots": ["kumo"]}])
def test_patch_cannot_change_a_guest_revoked_before_lock(host, monkeypatch, body):
    guest = add_guest(host.records, "dev-a")
    _before_write(host.records, monkeypatch, lambda: host.records.revoke(guest.id))
    monkeypatch.setattr(handlers, "serves_guests", lambda *_, **__: pytest.fail("already revoked"))
    response = _client().patch(f"{BASE}/guests/{guest.id}", json=body)
    assert response.status_code == 409 and response.json()["code"] == "revoked"
    current = host.records.get(guest.id)
    assert not current.active and current.name == guest.name and current.bots == guest.bots


def test_patch_cannot_regrant_a_removed_unready_bot(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", bots=("laifu", "kumo"))
    _before_write(host.records, monkeypatch, lambda: host.records.update(guest.id, bots=("laifu",)))
    monkeypatch.setattr(handlers, "serves_guests", lambda *_, **__: False)
    response = _client().patch(f"{BASE}/guests/{guest.id}", json={"bots": list(guest.bots)})
    assert response.status_code == 409 and response.json()["code"] == "bot_not_ready"
    assert host.records.get(guest.id).bots == ("laifu",)


def test_patch_removal_does_not_require_retained_bot_to_be_available(host, monkeypatch):
    guest = add_guest(host.records, "dev-a", bots=("laifu", "kumo"))
    monkeypatch.setattr(host.records, "_profile_names", lambda: set())
    monkeypatch.setattr(handlers, "serves_guests", lambda *_, **__: pytest.fail("removal only"))
    response = _client().patch(f"{BASE}/guests/{guest.id}", json={"bots": ["laifu"]})
    assert response.status_code == 200 and host.records.get(guest.id).bots == ("laifu",)


def test_new_invite_vets_each_bot_under_lock_before_registering_sender(host, monkeypatch):
    seen = []

    def check(home, profile, **_):
        seen.append((profile, records_module._thread_lock.locked()))
        return True

    register = host.lane.put_invite_sender

    def put_sender(invite_id, token):
        assert not records_module._thread_lock.locked()
        register(invite_id, token)

    monkeypatch.setattr(host.lane, "put_invite_sender", put_sender)
    monkeypatch.setattr(handlers, "serves_guests", check)
    response = _client().post(f"{BASE}/guests/invites",
                              json={"name": "Mei", "mode": "shared", "bots": ["laifu", "kumo", "laifu"]})
    assert response.status_code == 200
    assert seen == [("laifu", True), ("kumo", True)]


def test_guest_routes_answer_the_dashboard_owner_only(host, monkeypatch):
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "/home/x/.hermes/profiles/work")
    client = _client()
    url = f"{BASE}/guests"
    calls = (
        ("post", url + "/invites", {"json": {"name": "Ayaka", "bots": ["laifu"]}}),
        ("get", url, {}),
        ("get", url + "/chat-authors", {"params": {"ids": "chat-1"}}),
        ("patch", url + "/g1", {"json": {"name": "New"}}),
        ("delete", url + "/g1/allowed", {"params": {"bot": "laifu", "pattern": "*"}}),
        ("delete", url + "/g1", {}),
        ("delete", url + "/g1/devices/d1", {}),
    )
    for method, path, kwargs in calls:
        answer = getattr(client, method)(path, **kwargs)
        assert answer.status_code == 403, f"{method} {path} returned {answer.status_code}"
        assert answer.headers["cache-control"] == "no-store"
        assert answer.json()["detail"] == "Guest access answers the dashboard's owner only"
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: None)
    assert client.get(url).status_code == 200


# --- Lost turns, asked by a lane in a standalone dashboard ----------------------------------


def _unknown_rows(home):
    import sqlite3

    with sqlite3.connect(home / "state.db") as db:
        db.executescript((ROOT / "tests" / "hermes_state_schema.sql").read_text())
        db.execute("INSERT INTO sessions (id, source, started_at) VALUES ('chat-1', 'api_server', 1.0)")
        for admission, principal, payload in (
                ("guest", "api", {"api_turn_v1": {"turn_author": {"id": "g-1"}}}),
                ("other-guest", "api", {"api_turn_v1": {"turn_author": {"id": "g-2"}}}),
                ("other-app", "api", {"api_turn_v1": {}}), ("owner", "uid:0", {"text": "x"})):
            db.execute("INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id, "
                       "lineage_json, payload_json, payload_digest, intent, status, owner_epoch, generation) "
                       "VALUES (?,?,?,'chat-1','[]',?,'d','queue','unknown',1,5)",
                       (admission, admission, principal, json.dumps(payload)))


def test_lost_turns_gives_up_only_the_named_guests_own(tmp_path, monkeypatch):
    _unknown_rows(tmp_path)
    monkeypatch.setattr(api.guests, "_root", lambda: tmp_path)
    asked = []
    monkeypatch.setattr(api.core._plugin_package_module("gateway_chats"), "discard_lost",
                        lambda *args: asked.append(args) or True)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    client = TestClient(app)
    good = {"chat": "chat-1", "bot": "default", "guests": ["g-1"]}
    assert client.post(f"{BASE}/guests/lost-turns", json=good).json() == {"settled": True}
    assert asked == [("chat-1", "default", {"guest": 5})]
    for bad in ({**good, "bot": "../x"}, {**good, "guests": "g-1"}, {**good, "chat": ""}, []):
        assert client.post(f"{BASE}/guests/lost-turns", json=bad).status_code == 400
    (tmp_path / "state.db").write_bytes(b"not a database" * 100)
    assert client.post(f"{BASE}/guests/lost-turns", json=good).json() == {"settled": False}
    # One profile's ticket is not the owner.
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "/some/profile")
    assert client.post(f"{BASE}/guests/lost-turns", json=good).status_code == 403


def test_a_dashboards_lane_reaches_its_gateway_as_its_owner_and_never_starts_one(monkeypatch):
    calls, ticket = [], [("http://127.0.0.1:4242", "T1")]
    monkeypatch.setattr(api.core, "_chats_gateway_home", lambda: "/home")
    monkeypatch.setattr(api.core, "_chats_gateway_ticket", lambda home, start=True: calls.append(start) or ticket[0])
    monkeypatch.setattr(api.core, "_forward_key", lambda create: "K1")
    answer = [(200, {}, b'{"settled": true}')]
    monkeypatch.setattr(api.core, "_chats_gateway_call", lambda *args: calls.append(args) or answer[0])
    assert api.guests._settle_on_gateway("chat-1", "laifu", ["g-1"]) is True
    assert calls[0] is False
    url, method, body, headers, timeout = calls[1]
    assert (url, method) == (f"http://127.0.0.1:4242{BASE}/guests/lost-turns", "POST")
    assert json.loads(body) == {"chat": "chat-1", "bot": "laifu", "guests": ["g-1"]}
    assert headers["x-hermes-gateway-ticket"] == "T1" and headers[api.core.FORWARD_KEY_HEADER] == "K1"
    for bad in ((200, {}, b'{"settled": false}'), (503, {}, b"{}"), (200, {}, b"nope")):
        answer[0] = bad
        assert api.guests._settle_on_gateway("chat-1", "laifu", ["g-1"]) is False
    ticket[0] = (None, "absent")
    assert api.guests._settle_on_gateway("chat-1", "laifu", ["g-1"]) is False


# --- A guest's turn run for a lane in another process ---------------------------------------


@pytest.fixture
def turn_routes(tmp_path, monkeypatch):
    package = api.core._plugin_package_module
    ledger_module, desk = package("guest_ledger"), package("guest_desk")
    ledger = ledger_module.Ledger(tmp_path)
    ledger.begin("turn-1234", "g-1", "chat-1", "default")
    monkeypatch.setattr(api.guests, "_root", lambda: tmp_path)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    spec = {"turn": "turn-1234", "bot": "default", "chat": "chat-1", "message": "Hi", "host": True, "timeout": 5,
            "author": {"id": "g-1", "name": "Mei", "kind": "guest"}}
    return TestClient(app), desk, ledger, spec


def test_a_turn_is_run_for_another_process_only_as_the_ledger_has_it(turn_routes, monkeypatch):
    client, desk, ledger, spec = turn_routes
    ran = []

    def run_host(turn_id, home, profile, chat, message, author, sink, deadline):
        ran.append((turn_id, profile, chat, message, author["id"]))
        sink("run.started", {"run_id": "host_1"})
        sink("keepalive", {})
        return None
    monkeypatch.setattr(desk, "run_host", run_host)
    url = f"{BASE}/guests/turns/run"
    answer = client.post(url, json=spec)
    assert [json.loads(line) for line in answer.text.splitlines() if line] == [
        {"event": "run.started", "data": {"run_id": "host_1"}}, {"end": None}]
    assert ran == [("turn-1234", "default", "chat-1", "Hi", "g-1")]
    # Another guest's, chat's or bot's name, or a turn nobody began, runs nothing.
    for other in ({"author": {"id": "g-2", "name": "Mei"}}, {"chat": "chat-2"}, {"bot": "other"}, {"turn": "turn-9999"}):
        assert client.post(url, json={**spec, **other}).status_code == 409
    for bad in ({"message": 5}, {"message": []}, {"host": "yes"}, {"timeout": 0}, {"bot": "../x"}, {"author": {}}):
        assert client.post(url, json={**spec, **bad}).status_code == 400, bad
    ledger.set_run("turn-1234", "host_1")
    assert client.post(url, json=spec).status_code == 409  # it runs once
    assert len(ran) == 1


def test_a_turns_answer_and_stop_are_the_owners_routes(turn_routes, monkeypatch):
    client, desk, _, spec = turn_routes
    monkeypatch.setattr(desk, "answer", lambda *args: args == ("turn-1234", "p1", "once"))
    monkeypatch.setattr(desk, "stop", lambda home, bot, turn, run: (bot, turn, run) == ("default", "turn-1234", "host_1"))
    answer = {"turn": "turn-1234", "request": "p1", "choice": "once"}
    stop = {"turn": "turn-1234", "bot": "default", "run": "host_1"}
    assert client.post(f"{BASE}/guests/turns/answer", json=answer).json() == {"taken": True}
    assert client.post(f"{BASE}/guests/turns/answer", json={**answer, "request": "p2"}).json() == {"taken": False}
    assert client.post(f"{BASE}/guests/turns/stop", json=stop).json() == {"stopped": True}
    assert client.post(f"{BASE}/guests/turns/stop", json={**stop, "bot": "../x"}).status_code == 400
    assert client.post(f"{BASE}/guests/turns/stop", json={**stop, "turn": "../x-1234"}).status_code == 400
    assert client.post(f"{BASE}/guests/turns/stop", json={**stop, "turn": "_-turn-1234"}).status_code == 200
    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "/some/profile")
    for path, body in (("run", spec), ("answer", answer), ("stop", stop)):
        assert client.post(f"{BASE}/guests/turns/{path}", json=body).status_code == 403


@pytest.mark.parametrize("status,tried_elsewhere", [(404, True), (409, False), (403, False), (500, False)])
def test_a_turn_the_gateway_refuses_isnt_sent_another_way(monkeypatch, status, tried_elsewhere):
    desk = api.core._plugin_package_module("guest_desk")
    remote = api.guests._OnGateway()
    monkeypatch.setattr(remote, "_target", lambda: ("http://127.0.0.1:1/", {}))

    def refuse(request, timeout):
        raise urllib.error.HTTPError(request.full_url, status, "no", {}, io.BytesIO(b""))
    monkeypatch.setattr(api.core, "_chats_gateway_opener", types.SimpleNamespace(open=refuse))
    if tried_elsewhere:
        with pytest.raises(desk.NotReached):
            remote.run({}, lambda name, data: None)
    else:
        assert remote.run({}, lambda name, data: None) == "turn_failed"


def test_a_dashboards_lane_with_no_gateway_sends_nothing(monkeypatch):
    desk = api.core._plugin_package_module("guest_desk")
    turns = api.core._plugin_package_module("guest_turns")
    monkeypatch.setattr(api.core, "_chats_gateway_home", lambda: "/home")
    monkeypatch.setattr(api.core, "_chats_gateway_ticket", lambda home, start=True: (None, "absent"))
    remote = api.guests._OnGateway()
    with pytest.raises(desk.NotReached):
        remote.run({}, lambda name, data: None)
    for ask in (lambda: remote.answer("turn-1234", "p1", "once"), lambda: remote.stop("default", "turn-1234", "host_1")):
        with pytest.raises(turns.GuestTurnError):
            ask()
