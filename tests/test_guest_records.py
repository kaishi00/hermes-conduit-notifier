"""Guest records: guests, their devices and one-time invites."""
import hashlib
import importlib.util
import json
import os
import pathlib
import stat
import sys
import threading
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
    for profile in ("rei", "asuka"):
        (tmp_path / "profiles" / profile).mkdir(parents=True)
    return records_module.GuestRecords(tmp_path, profile_names=lambda: {"rei", "asuka"}, clock=clock)


def _device(name="Phone", device_id="dev-aaaa1111"):
    return records_module.Device(id=device_id, name=name, joined_at=0, last_seen=0)


def _join(records, name="Ann", mode="private", bots=("rei",), device_id="dev-aaaa1111"):
    invite, secret = records.invite(name, mode, bots)
    taken = records.take_invite(invite.id, secret)
    return records.add_device(taken, _device(device_id=device_id))


@pytest.mark.parametrize("name", ["Alice\n[owner", "A]B", "A\rB", "A\u2028B"])
def test_invalid_guest_names_are_refused_on_invite_and_rename(records, name):
    with pytest.raises(Error) as refused:
        records.invite(name, "private", ("rei",))
    assert refused.value.code == "invalid"
    guest = _join(records)
    with pytest.raises(Error) as refused:
        records.update(guest.id, name=name)
    assert refused.value.code == "invalid"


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
    assert guest.commands is False  # off unless the owner turns it on
    assert records.update(guest.id, commands=True).commands is True
    assert records.get(guest.id).commands is True and records.get(guest.id).cap_per_day is None
    with pytest.raises(records_module.GuestRecordError):
        records.update(guest.id, commands="yes")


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


@pytest.mark.parametrize("content", [b"{not json", b'{"v":2,"guests":{},"invites":{}}'])
def test_a_corrupt_file_is_unreadable_and_left_alone(records, content):
    _join(records)
    records.path.write_bytes(content)
    for call in (lambda: records.get("x"), records.all, lambda: records.invite("Bo", "shared", ("rei",))):
        with pytest.raises(Error) as raised:
            call()
        assert raised.value.code == "unreadable"
    assert records.path.read_bytes() == content


def test_two_threads_taking_one_invite_one_wins(records):
    import threading
    invite, secret = records.invite("Ann", "private", ("rei",))
    barrier = threading.Barrier(2)
    results = []

    def take():
        barrier.wait()
        try:
            results.append(records.take_invite(invite.id, secret).id)
        except Error as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=take) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results, key=str) == sorted([invite.id, "invite_used"], key=str)


def test_a_revoked_guest_gets_no_more_devices(records):
    guest = _join(records)
    invite, secret = records.invite("Ann", "private", ("rei",), guest_id=guest.id)
    taken = records.take_invite(invite.id, secret)
    records.revoke(guest.id)
    with pytest.raises(Error) as raised:
        records.add_device(taken, _device("Tablet", "dev-bbbb2222"))
    assert raised.value.code == "unknown_guest"
    assert len(records.get(guest.id).devices) == 1


def test_a_device_id_already_owned_is_refused(records):
    _join(records)
    invite, secret = records.invite("Bo", "shared", ("rei",))
    taken = records.take_invite(invite.id, secret)
    with pytest.raises(Error) as raised:
        records.add_device(taken, _device("Other", "dev-aaaa1111"))
    assert raised.value.code == "invalid"
    assert len(records.all()) == 1


@pytest.mark.parametrize("secret", [None, 5, b"x", ["x"]])
def test_a_non_string_secret_is_unknown(records, secret):
    invite, good = records.invite("Ann", "private", ("rei",))
    for invite_id in (invite.id, "nope"):
        with pytest.raises(Error) as raised:
            records.take_invite(invite_id, secret)
        assert raised.value.code == "invite_unknown"
    assert records.take_invite(invite.id, good).id == invite.id


def test_ids_start_with_a_letter_or_digit(monkeypatch):
    values = iter(["-abcdefghijk", "_abcdefghijk", "Zabcdefghijk"])
    monkeypatch.setattr(records_module.secrets, "token_urlsafe", lambda n: next(values))
    assert records_module._new_id() == "Zabcdefghijk"
    monkeypatch.undo()
    for _ in range(300):
        assert records_module._new_id()[0].isalnum()


def test_a_stored_mode_outside_shared_and_private_is_unreadable(records):
    _join(records)
    stored = json.loads(records.path.read_text())
    gid = next(iter(stored["guests"]))
    stored["guests"][gid]["mode"] = "admin"
    content = json.dumps(stored).encode()
    records.path.write_bytes(content)
    with pytest.raises(Error) as raised:
        records.all()
    assert raised.value.code == "unreadable"
    assert records.path.read_bytes() == content


def test_a_device_repr_never_shows_its_push_credential():
    device = records_module.Device(id="d1", name="Phone", joined_at=0, last_seen=0,
                                   push={"credential": "secret-cred", "e2e": {"secret": "secret-e2e"}})
    assert "secret-cred" not in repr(device) and "secret-e2e" not in repr(device)
    assert "push" not in repr(device)


def test_drop_push_only_when_the_stored_credential_matches(records):
    guest = _join(records)
    device_id = guest.devices[0].id
    records.set_push(guest.id, device_id, {"credential": "cred-old", "relay_url": "https://r", "installation_id": "i"})
    assert records.drop_push(guest.id, device_id, "cred-new") is False
    assert records.get(guest.id).devices[0].push["credential"] == "cred-old"
    assert records.drop_push(guest.id, device_id, "cred-old") is True
    assert records.get(guest.id).devices[0].push is None


def test_join_expiring_during_readiness_check_does_not_add_device(records, clock):
    invite, secret = records.invite("Ann", "private", ("rei",))

    def check(bots):
        clock.now = invite.expires_at

    with pytest.raises(Error) as raised:
        records.join(invite.id, secret, _device(), vet_bots=check)
    assert raised.value.code == "invite_expired"
    assert not records.all()


# --- Profile identity and grant revisions ------------------------------------------


class Identities:
    """Fake per-profile markers for records tests."""

    def __init__(self, **markers):
        self.markers = dict(markers) if markers else {"rei": "marker-rei", "asuka": "marker-asuka"}
        self.fail = set()
        self.calls = []

    def __call__(self, profile):
        self.calls.append(profile)
        if profile in self.fail:
            raise OSError("profile temporarily inaccessible")
        return self.markers.get(profile)


def _tracked(root, clock, identities, profile_names=("rei", "asuka")):
    return records_module.GuestRecords(root, profile_names=lambda: set(profile_names), clock=clock,
                                       profile_identity=identities)


def test_profile_identity_markers_are_exclusive_per_profile_and_recreated(tmp_path):
    root = tmp_path / "hermes"
    assert records_module.profile_identity(root, "rei") is None
    assert not (root / "profiles").exists()  # never creates a profile directory
    (root / "profiles" / "rei").mkdir(parents=True)
    first = records_module.profile_identity(root, "rei")
    assert isinstance(first, str) and first
    assert records_module.profile_identity(root, "rei") == first
    marker = root / "profiles" / "rei" / records_module.PROFILE_IDENTITY_FILE
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    (root / "profiles" / "asuka").mkdir()
    second = records_module.profile_identity(root, "asuka")
    assert second and second != first
    (root / "profiles" / "rei").rename(root / "profiles" / "old-rei")
    assert records_module.profile_identity(root, "rei") is None
    (root / "profiles" / "rei").mkdir()
    recreated = records_module.profile_identity(root, "rei")
    assert recreated and recreated != first
    # A full clone can include the marker from the previous directory.
    marker.write_bytes((root / "profiles" / "old-rei" / records_module.PROFILE_IDENTITY_FILE).read_bytes())
    assert records_module.profile_identity(root, "rei") != first


def test_a_renamed_bot_goes_by_its_new_name_and_a_reused_name_is_not_it(tmp_path):
    root = tmp_path / "hermes"
    (root / "profiles" / "rei").mkdir(parents=True)
    names = lambda: {"default", *(p.name for p in (root / "profiles").iterdir())}  # noqa: E731
    records = records_module.GuestRecords(root, profile_names=names)
    made = records_module.profile_identity(root, "rei")
    assert records.bot_now("rei", made) == "rei"
    (root / "profiles" / "rei").rename(root / "profiles" / "asuka")
    (root / "profiles" / "rei").mkdir()
    assert records.bot_now("rei", made) == "asuka"
    # Looking never marks a profile, and a chat from before markers keeps the name it had.
    assert not (root / "profiles" / "rei" / records_module.PROFILE_IDENTITY_FILE).exists()
    assert records.bot_now("rei", None) == "rei"
    # Gone, its name another's now: no name is right. Put back from a backup, it's the same bot in a new folder.
    marker = (root / "profiles" / "asuka" / records_module.PROFILE_IDENTITY_FILE).read_bytes()
    (root / "profiles" / "asuka").rename(tmp_path / "gone")
    assert records.bot_now("rei", made) is None
    (root / "profiles" / "rei" / "sessions").mkdir()
    (root / "profiles" / "rei" / records_module.PROFILE_IDENTITY_FILE).write_bytes(marker)
    assert records.bot_now("rei", made) == "rei"


def test_profile_identity_default_profile_and_corrupt_marker(tmp_path):
    root = tmp_path / "hermes"
    assert records_module.profile_identity(root, "default") is None
    root.mkdir()
    first = records_module.profile_identity(root, "default")
    assert first and records_module.profile_identity(root, "default") == first
    corrupt = tmp_path / "other"
    (corrupt / "profiles" / "rei" / "sessions").mkdir(parents=True)
    (corrupt / "profiles" / "rei" / records_module.PROFILE_IDENTITY_FILE).write_text("")
    with pytest.raises(OSError):
        records_module.profile_identity(corrupt, "rei")


def test_profile_identity_concurrent_first_bind_agrees(tmp_path):
    root = tmp_path / "hermes"
    (root / "profiles" / "rei").mkdir(parents=True)
    barrier = threading.Barrier(4)
    results = []

    def read():
        barrier.wait()
        results.append(records_module.profile_identity(root, "rei"))

    threads = [threading.Thread(target=read) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 4 and len(set(results)) == 1 and results[0]


def test_guest_identity_fields_track_live_stale_and_unavailable(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei", "asuka"))
    assert guest.bots == ("rei", "asuka")
    assert guest.live_bots == ("rei", "asuka") and guest.stale_bots == () and guest.unavailable_bots == ()
    assert isinstance(guest.grant_revision, str) and guest.grant_revision
    old_revision = guest.grant_revision
    del identities.markers["rei"]
    missing = records.get(guest.id)
    assert missing.bots == ("rei", "asuka")
    assert missing.stale_bots == ("rei",) and missing.live_bots == ("asuka",) and missing.unavailable_bots == ()
    assert missing.grant_revision != old_revision
    identities.markers["rei"] = "marker-rei-new"
    still = records.get(guest.id)
    assert still.stale_bots == ("rei",) and still.live_bots == ("asuka",)
    identities.fail.add("asuka")
    now = records.get(guest.id)
    assert now.stale_bots == ("rei",) and now.unavailable_bots == ("asuka",) and now.live_bots == ()
    assert now.grant_revision == still.grant_revision  # a transient failure changes no grant


def test_legacy_grant_binds_first_observed_and_missing_stays_stale(tmp_path, clock):
    plain = records_module.GuestRecords(tmp_path, profile_names=lambda: {"rei", "asuka"}, clock=clock)
    guest = _join(plain, bots=("rei", "asuka"))
    stored = json.loads(plain.path.read_text())
    row = stored["guests"][guest.id]
    for key in ("identities", "grant_revision", "tombstones"):
        row.pop(key, None)
    plain.path.write_text(json.dumps(stored))
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    first = records.get(guest.id)
    assert first.bots == ("rei", "asuka") and first.live_bots == ("rei", "asuka") and first.stale_bots == ()
    assert isinstance(first.grant_revision, str) and first.grant_revision
    saved = json.loads(records.path.read_text())["guests"][guest.id]
    assert saved["identities"] == {"rei": "marker-rei", "asuka": "marker-asuka"}
    assert records.get(guest.id).grant_revision == first.grant_revision
    # A legacy grant first observed while missing stays stale after the profile returns.
    plain2 = records_module.GuestRecords(tmp_path / "other", profile_names=lambda: {"rei"}, clock=clock)
    guest2 = _join(plain2, bots=("rei",), device_id="dev-bbbb2222")
    stored2 = json.loads(plain2.path.read_text())
    row2 = stored2["guests"][guest2.id]
    for key in ("identities", "grant_revision", "tombstones"):
        row2.pop(key, None)
    plain2.path.write_text(json.dumps(stored2))
    missing_ids = Identities(asuka="marker-asuka")
    missing = _tracked(tmp_path / "other", clock, missing_ids, profile_names=("rei",))
    observed = missing.get(guest2.id)
    assert observed.stale_bots == ("rei",) and observed.live_bots == ()
    assert json.loads(missing.path.read_text())["guests"][guest2.id]["identities"]["rei"] is None
    missing_ids.markers["rei"] = "marker-rei-new"
    assert missing.get(guest2.id).stale_bots == ("rei",)


@pytest.mark.parametrize("before_upgrade", [True, False])
def test_unbound_grant_cannot_detect_a_replacement_before_first_observation(tmp_path, clock, before_upgrade):
    plain = records_module.GuestRecords(tmp_path, profile_names=lambda: {"rei"}, clock=clock)
    guest = _join(plain)
    data = json.loads(plain.path.read_text())
    row = data["guests"][guest.id]
    for field in ("identities", "grant_revision", "tombstones"):
        row.pop(field, None)
    plain.path.write_text(json.dumps(data))
    ids = Identities(rei="before")
    if before_upgrade:
        ids.markers["rei"] = "replacement"
    upgraded = _tracked(tmp_path, clock, ids)
    if not before_upgrade:
        ids.markers["rei"] = "replacement"
    assert ids.calls == []  # loading the plugin does not observe this grant
    first = upgraded.get(guest.id)
    assert first.live_bots == ("rei",) and dict(first.identities) == {"rei": "replacement"}
    ids.markers["rei"] = "later"
    assert upgraded.get(guest.id).stale_bots == ("rei",)


@pytest.mark.parametrize("reader", ["get", "all"])
def test_missing_first_observation_cannot_be_replaced_during_binding(tmp_path, clock, reader):
    plain = records_module.GuestRecords(tmp_path, profile_names=lambda: {"rei"}, clock=clock)
    guest = _join(plain)
    answers = iter([None, "replacement"])
    records = _tracked(tmp_path, clock, lambda bot: next(answers, "replacement"))
    result = records.get(guest.id) if reader == "get" else records.all()[0]
    assert result.stale_bots == ("rei",)
    assert records.get(guest.id).stale_bots == ("rei",)


def test_same_key_recreate_is_stale_even_without_a_read_in_between(tmp_path, clock):
    root = tmp_path / "hermes"
    (root / "profiles" / "rei").mkdir(parents=True)
    records = records_module.GuestRecords(
        root, profile_names=lambda: {"rei"}, clock=clock,
        profile_identity=lambda bot: records_module.profile_identity(root, bot))
    guest = _join(records, bots=("rei",))
    assert guest.live_bots == ("rei",)
    path = root / "profiles" / "rei"
    path.rename(root / "profiles" / "rei-old")
    path.mkdir()  # recreated with the same name before any read observed it missing
    now = records.get(guest.id)
    assert now.bots == ("rei",) and now.stale_bots == ("rei",) and now.live_bots == ()


def test_new_invite_vets_identity_before_readiness(tmp_path, clock):
    identities = Identities(rei="marker-rei")
    records = _tracked(tmp_path, clock, identities)
    seen = []
    with pytest.raises(Error) as raised:
        records.invite("Ann", "private", ("rei", "asuka"), vet_bots=seen.append)
    assert raised.value.code == "stale_bot" and seen == []
    assert records.invite_ids() == set()
    identities.fail.add("rei")
    with pytest.raises(Error) as raised:
        records.invite("Ann", "private", ("rei",), vet_bots=seen.append)
    assert raised.value.code == "unavailable" and seen == []
    assert records.invite_ids() == set()


def test_device_invite_checks_revision_then_identity_before_readiness(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei", "asuka"))
    existing_invites = records.invite_ids()
    seen = []
    with pytest.raises(Error) as raised:
        records.invite("Ann", "private", ("rei",), guest_id=guest.id, grant_revision="old",
                       vet_bots=seen.append)
    assert raised.value.code == "grant_changed" and seen == []
    del identities.markers["asuka"]
    with pytest.raises(Error) as raised:
        records.invite("Ann", "private", ("rei",), guest_id=guest.id, vet_bots=seen.append)
    assert raised.value.code == "stale_bot" and seen == []
    assert records.invite_ids() == existing_invites
    assert records.get(guest.id).stale_bots == ("asuka",)


def test_held_new_guest_invite_stale_stays_unused_and_needs_fresh(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    invite, secret = records.invite("Ann", "private", ("rei", "asuka"))
    del identities.markers["asuka"]
    seen = []
    with pytest.raises(Error) as raised:
        records.join(invite.id, secret, _device(), vet_bots=seen.append)
    assert raised.value.code == "stale_bot" and seen == []
    assert records.check_invite(invite.id, secret).id == invite.id
    assert records.all() == []
    identities.markers["asuka"] = "marker-asuka-new"
    with pytest.raises(Error) as raised:
        records.join(invite.id, secret, _device())
    assert raised.value.code == "stale_bot" and records.all() == []
    fresh, fresh_secret = records.invite("Ann", "private", ("rei",))
    joined = records.join(fresh.id, fresh_secret, _device())
    assert joined.bots == ("rei",) and joined.live_bots == ("rei",)


def test_held_new_guest_invite_transient_unavailable_keeps_invite(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    invite, secret = records.invite("Ann", "private", ("rei",))
    identities.fail.add("rei")
    with pytest.raises(Error) as raised:
        records.join(invite.id, secret, _device())
    assert raised.value.code == "unavailable" and records.all() == []
    assert records.check_invite(invite.id, secret).id == invite.id
    identities.fail.clear()
    joined = records.join(invite.id, secret, _device())
    assert joined.bots == ("rei",) and joined.live_bots == ("rei",)


def test_held_device_invite_stale_then_repair_same_invite_retries(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei", "asuka"))
    invite, secret = records.invite("Ann", "private", ("rei",), guest_id=guest.id)
    del identities.markers["asuka"]
    seen = []
    with pytest.raises(Error) as raised:
        records.join(invite.id, secret, _device("Second", "dev-bbbb2222"), vet_bots=seen.append)
    assert raised.value.code == "stale_bot" and seen == []
    assert records.check_invite(invite.id, secret).id == invite.id
    assert records.get(guest.id).stale_bots == ("asuka",)
    repaired = records.update(guest.id, bots=("rei",))
    assert repaired.bots == ("rei",) and repaired.stale_bots == ()
    joined = records.join(invite.id, secret, _device("Second", "dev-bbbb2222"))
    assert joined.bots == ("rei",) and joined.id == guest.id


def test_update_requires_current_grant_revision_and_rotates_on_changes(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei", "asuka"))
    first = records.get(guest.id).grant_revision
    with pytest.raises(Error) as raised:
        records.update(guest.id, bots=("rei",), grant_revision="old")
    assert raised.value.code == "grant_changed"
    assert records.get(guest.id).bots == ("rei", "asuka") and records.get(guest.id).grant_revision == first
    renamed = records.update(guest.id, name="Anne")
    assert renamed.grant_revision == first
    changed = records.update(guest.id, bots=("rei",), grant_revision=first)
    assert changed.bots == ("rei",) and changed.grant_revision != first
    second = changed.grant_revision
    with pytest.raises(Error) as raised:
        records.update(guest.id, bots=("rei", "asuka"), grant_revision=first)
    assert raised.value.code == "grant_changed"
    assert records.get(guest.id).bots == ("rei",) and records.get(guest.id).grant_revision == second


def test_stale_invalidation_rotates_revision_and_old_revision_is_rejected(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei", "asuka"))
    old = records.get(guest.id).grant_revision
    del identities.markers["asuka"]
    now = records.get(guest.id)
    assert now.stale_bots == ("asuka",) and now.grant_revision != old
    with pytest.raises(Error) as raised:
        records.update(guest.id, bots=("rei",), grant_revision=old)
    assert raised.value.code == "grant_changed" and records.get(guest.id).bots == ("rei", "asuka")
    fixed = records.update(guest.id, bots=("rei",), grant_revision=now.grant_revision)
    assert fixed.bots == ("rei",) and fixed.stale_bots == ()


def test_removed_stale_key_tombstone_requires_current_revision_to_readd(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei", "asuka"))
    del identities.markers["asuka"]
    stale = records.get(guest.id)
    assert stale.stale_bots == ("asuka",)
    removed = records.update(guest.id, bots=("rei",))  # legacy removal without a revision still works
    assert removed.bots == ("rei",) and removed.stale_bots == ()
    saved = json.loads(records.path.read_text())["guests"][guest.id]
    assert "asuka" in saved["tombstones"]
    current = records.get(guest.id).grant_revision
    identities.markers["asuka"] = "marker-asuka-new"  # same-key replacement is live now
    with pytest.raises(Error) as raised:
        records.update(guest.id, bots=("rei", "asuka"))
    assert raised.value.code == "grant_changed" and records.get(guest.id).bots == ("rei",)
    with pytest.raises(Error) as raised:
        records.update(guest.id, bots=("rei", "asuka"), grant_revision=stale.grant_revision)
    assert raised.value.code == "grant_changed" and records.get(guest.id).bots == ("rei",)
    readded = records.update(guest.id, bots=("rei", "asuka"), grant_revision=current)
    assert readded.bots == ("rei", "asuka") and readded.stale_bots == ()
    assert readded.live_bots == ("rei", "asuka")
    saved2 = json.loads(records.path.read_text())["guests"][guest.id]
    assert "asuka" not in saved2["tombstones"]


def test_retaining_stale_key_does_not_regrant_same_key_replacement(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei", "asuka"))
    del identities.markers["asuka"]
    identities.markers["asuka"] = "marker-asuka-new"
    now = records.get(guest.id)
    assert now.stale_bots == ("asuka",)
    kept = records.update(guest.id, bots=("rei", "asuka"), grant_revision=now.grant_revision)
    assert kept.bots == ("rei", "asuka")
    assert kept.stale_bots == ("asuka",) and kept.live_bots == ("rei",)


def test_unavailable_identity_never_stale_and_removal_still_works(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei", "asuka"))
    old = guest.grant_revision
    identities.fail.add("rei")
    now = records.get(guest.id)
    assert now.unavailable_bots == ("rei",) and now.stale_bots == () and now.live_bots == ("asuka",)
    assert now.grant_revision == old
    removed = records.update(guest.id, bots=("rei",), grant_revision=old)
    assert removed.bots == ("rei",) and removed.unavailable_bots == ("rei",) and removed.live_bots == ()
    identities.fail.add("asuka")
    with pytest.raises(Error) as raised:
        records.update(guest.id, bots=("rei", "asuka"))
    assert raised.value.code == "unavailable" and records.get(guest.id).bots == ("rei",)
    identities.fail.clear()
    live = records.get(guest.id)
    assert live.unavailable_bots == () and live.live_bots == ("rei",)


def test_hidden_live_bot_not_in_roster_stays_live_and_cannot_be_added(tmp_path, clock):
    identities = Identities(rei="marker-rei", hidden="marker-hidden")
    root = tmp_path / "hermes"
    records = _tracked(root, clock, identities, profile_names=("rei", "hidden"))
    guest = _join(records, bots=("rei", "hidden"))
    restricted = _tracked(root, clock, identities, profile_names=("rei",))
    now = restricted.get(guest.id)
    assert now.bots == ("rei", "hidden") and now.live_bots == ("rei", "hidden") and now.stale_bots == ()
    removed = restricted.update(guest.id, bots=("rei",))
    assert removed.bots == ("rei",) and removed.live_bots == ("rei",)
    with pytest.raises(Error) as raised:
        restricted.update(guest.id, bots=("rei", "hidden"))
    assert raised.value.code == "unknown_bot"


def test_revoke_and_remove_device_work_with_stale_bot(tmp_path, clock):
    identities = Identities()
    records = _tracked(tmp_path, clock, identities)
    guest = _join(records, bots=("rei",))
    invite, secret = records.invite("Ann", "private", ("rei",), guest_id=guest.id)
    records.add_device(records.take_invite(invite.id, secret), _device("Laptop", "dev-bbbb2222"))
    del identities.markers["rei"]
    left = records.remove_device(guest.id, "dev-aaaa1111")
    assert left.stale_bots == ("rei",) and left.live_bots == ()
    assert [d.id for d in left.devices] == ["dev-bbbb2222"]
    revoked = records.revoke(guest.id)
    assert not revoked.active and revoked.stale_bots == ("rei",)


def test_older_invite_without_identities_binds_at_join(tmp_path, clock):
    plain = records_module.GuestRecords(tmp_path, profile_names=lambda: {"rei"}, clock=clock)
    invite, secret = plain.invite("Ann", "private", ("rei",))
    identities = Identities()
    records = _tracked(tmp_path, clock, identities, profile_names=("rei",))
    joined = records.join(invite.id, secret, _device())
    assert joined.bots == ("rei",) and joined.live_bots == ("rei",)
    saved = json.loads(records.path.read_text())
    assert saved["invites"][invite.id]["used"] is True
    assert saved["guests"][joined.id]["identities"] == {"rei": "marker-rei"}
