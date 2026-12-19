"""Guest records: guests, their devices and one-time invites."""
import hashlib
import importlib.util
import json
import os
import pathlib
import stat
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if "hermes_constants" not in sys.modules:
    _hermes_constants = types.ModuleType("hermes_constants")
    _hermes_constants.get_hermes_home = lambda: pathlib.Path(os.environ["HERMES_HOME"])
    sys.modules["hermes_constants"] = _hermes_constants
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sealing = _load("conduit_push.sealing", ROOT / "sealing.py")
identity_module = _load("conduit_push.room_identity", ROOT / "room_identity.py")
envelope = _load("conduit_push.room_envelope", ROOT / "room_envelope.py")
mailbox_module = _load("conduit_push.room_mailbox", ROOT / "room_mailbox.py")
protocol = _load("conduit_push.guest_protocol", ROOT / "guest_protocol.py")
links_module = _load("conduit_push.room_links", ROOT / "room_links.py")
lane_module = _load("conduit_push.guest_lane", ROOT / "guest_lane.py")
records_module = _load("conduit_push.guest_records", ROOT / "guest_records.py")

Error = records_module.GuestRecordError


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def records(tmp_path, clock):
    return records_module.GuestRecords(tmp_path, profile_names=lambda: {"rei", "asuka"}, clock=clock)


def _device(name="Phone", device_id="dev-aaaa1111"):
    return records_module.Device(id=device_id, name=name, joined_at=0, last_seen=0)


def _join(records, name="Ann", mode="private", bots=("rei",), device_id="dev-aaaa1111"):
    invite, secret = records.invite(name, mode, bots)
    taken = records.take_invite(invite.id, secret)
    return records.add_device(taken, _device(device_id=device_id))


def test_an_invite_joins_once(records):
    invite, secret = records.invite("Ann", "private", ("rei",))
    assert records.take_invite(invite.id, secret).id == invite.id
    with pytest.raises(Error) as raised:
        records.take_invite(invite.id, secret)
    assert raised.value.code == "invite_used"


def test_an_invite_runs_out_after_a_day(records, clock):
    invite, secret = records.invite("Ann", "private", ("rei",))
    clock.now += 86_401
    with pytest.raises(Error) as raised:
        records.take_invite(invite.id, secret)
    assert raised.value.code == "invite_expired"


def test_a_wrong_secret_is_unknown(records):
    invite, secret = records.invite("Ann", "private", ("rei",))
    with pytest.raises(Error) as raised:
        records.take_invite(invite.id, "not-the-secret")
    assert raised.value.code == "invite_unknown"
    assert records.take_invite(invite.id, secret).id == invite.id


def test_an_unknown_invite_id_is_unknown(records):
    with pytest.raises(Error) as raised:
        records.take_invite("nosuchinvite", "x")
    assert raised.value.code == "invite_unknown"


def test_only_the_secret_hash_is_stored(records, tmp_path):
    invite, secret = records.invite("Ann", "private", ("rei",))
    text = (tmp_path / lane_module.DIRECTORY / "guests.json").read_text()
    assert secret not in text
    assert hashlib.sha256(secret.encode()).hexdigest() in text
    assert invite.secret_hash == hashlib.sha256(secret.encode()).hexdigest()
    assert len(invite.id) == 12 and "." not in invite.id


def test_another_device_joins_the_same_guest(records):
    guest = _join(records)
    invite, secret = records.invite("Ann", "private", ("rei",), guest_id=guest.id)
    joined = records.add_device(records.take_invite(invite.id, secret), _device("Laptop", "dev-bbbb2222"))
    assert joined.id == guest.id
    assert [d.id for d in joined.devices] == ["dev-aaaa1111", "dev-bbbb2222"]
    assert len(records.all()) == 1
    assert records.by_device("dev-bbbb2222").id == guest.id


def test_the_file_is_owner_only(records, tmp_path):
    _join(records)
    path = tmp_path / lane_module.DIRECTORY / "guests.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    stored = json.loads(path.read_text())
    assert stored["v"] == 1 and len(stored["guests"]) == 1 and all(row["used"] for row in stored["invites"].values())


def test_an_unknown_bot_is_refused(records):
    with pytest.raises(Error) as raised:
        records.invite("Ann", "private", ("nobody",))
    assert raised.value.code == "unknown_bot"
    guest = _join(records)
    with pytest.raises(Error) as raised:
        records.update(guest.id, bots=("nobody",))
    assert raised.value.code == "unknown_bot"


def test_revoked_is_not_active(records):
    guest = _join(records)
    assert guest.active
    revoked = records.revoke(guest.id)
    assert not revoked.active and revoked.revoked_at is not None
    assert not records.get(guest.id).active


def test_a_bad_mode_or_empty_bots_is_refused(records):
    for mode, bots in (("open", ("rei",)), ("private", ())):
        with pytest.raises(Error) as raised:
            records.invite("Ann", mode, bots)
        assert raised.value.code == "invalid"


def test_too_many_waiting_invites(records, clock):
    for _ in range(records_module.MAX_INVITES):
        records.invite("Ann", "private", ("rei",))
    with pytest.raises(Error) as raised:
        records.invite("Ann", "private", ("rei",))
    assert raised.value.code == "too_many_invites"
    clock.now += 86_401
    records.invite("Ann", "private", ("rei",))


def test_too_many_guests(records):
    for number in range(records_module.MAX_GUESTS):
        invite, secret = records.invite("G", "private", ("rei",))
        records.add_device(records.take_invite(invite.id, secret), _device(device_id=f"dev-{number:08d}"))
    invite, secret = records.invite("G", "private", ("rei",))
    with pytest.raises(Error) as raised:
        records.add_device(records.take_invite(invite.id, secret), _device(device_id="dev-extra000"))
    assert raised.value.code == "too_many_guests"


def test_update_changes_only_what_is_given(records):
    guest = _join(records)
    changed = records.update(guest.id, mode="shared", cap_per_day=5)
    assert (changed.name, changed.mode, changed.bots, changed.cap_per_day) == ("Ann", "shared", ("rei",), 5)
    renamed = records.update(guest.id, name="Anne", bots=("rei", "asuka"))
    assert (renamed.name, renamed.bots, renamed.cap_per_day) == ("Anne", ("rei", "asuka"), 5)
    assert records.update(guest.id, cap_per_day=None).cap_per_day is None


def test_seen_writes_at_most_once_a_minute(records, clock, tmp_path):
    guest = _join(records)
    path = tmp_path / lane_module.DIRECTORY / "guests.json"
    records.seen("dev-aaaa1111")
    first = path.read_bytes()
    clock.now += 30
    records.seen("dev-aaaa1111")
    assert path.read_bytes() == first
    clock.now += 31
    records.seen("dev-aaaa1111")
    assert records.get(guest.id).devices[0].last_seen == int(clock.now)
    records.seen("dev-unknown00")


def test_remove_device_and_forget(records):
    guest = _join(records)
    invite, secret = records.invite("Ann", "private", ("rei",), guest_id=guest.id)
    records.add_device(records.take_invite(invite.id, secret), _device("Laptop", "dev-bbbb2222"))
    left = records.remove_device(guest.id, "dev-aaaa1111")
    assert [d.id for d in left.devices] == ["dev-bbbb2222"]
    assert records.by_device("dev-aaaa1111") is None
    records.forget(guest.id)
    assert records.get(guest.id) is None and records.all() == []
    records.forget(guest.id)


def test_records_survive_a_new_instance(records, tmp_path, clock):
    guest = _join(records)
    again = records_module.GuestRecords(tmp_path, profile_names=lambda: {"rei"}, clock=clock)
    assert again.get(guest.id) == guest


def test_an_invite_for_a_missing_guest_is_refused(records):
    with pytest.raises(Error) as raised:
        records.invite("Ann", "private", ("rei",), guest_id="nosuchguest")
    assert raised.value.code == "unknown_guest"
