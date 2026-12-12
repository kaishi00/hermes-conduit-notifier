import json
import secrets

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_health
from test_health import BASE, DEVICE, ROOT, Phone, _batch, _sample, api, health

VECTOR = json.loads((ROOT / "tests" / "health_vector.json").read_text())["voice"]


class VoicePhone(Phone):
    """Conduit's side of a voice read, as the Swift code does it."""

    def accept(self, answer):
        super().accept(answer)
        host_public = health.unb64u(answer["host_public_key"])
        shared = self.private.exchange(X25519PublicKey.from_public_bytes(host_public))
        self.request_key = health.derive_key(shared, self.device_id, self.public, host_public,
                                             health.INFO_VOICE_REQUEST)
        self.answer_key = health.derive_key(shared, self.device_id, self.public, host_public,
                                            health.INFO_VOICE_ANSWER)

    def ask(self, args, call_id=None, tool="conduit_health"):
        call_id = call_id or secrets.token_urlsafe(12)
        body = json.dumps({"call_id": call_id, "args": args, "provider": "gemini-live"}).encode()
        nonce, ct = health.seal(self.request_key, body, health.voice_aad("request", tool, self.kid, self.device_id, call_id))
        return {"v": 1, "tool": tool, "device_id": self.device_id, "kid": self.kid, "call_id": call_id,
                "nonce": nonce, "ct": ct}

    def read(self, envelope, answer):
        plain = health.open_sealed(self.answer_key, answer["nonce"], answer["ct"],
                                   health.voice_aad("answer", envelope["tool"], self.kid, self.device_id,
                                                   envelope["call_id"]))
        opened = json.loads(plain)
        assert opened["call_id"] == envelope["call_id"]
        return opened["result"]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.phone_data, "_voice_tools_limiter", api.core._MintLimiter(1000, 60))
    monkeypatch.setattr(api.phone_data, "_health_ingest_limiter", api.core._MintLimiter(1000, 60))
    monkeypatch.setattr(api.phone_data, "_health_key_limiter", api.core._MintLimiter(1000, 60))
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def _share(client, phone, batch=None):
    phone.accept(client.post(f"{BASE}/health/key", json=phone.key_request()).json())
    if batch is not None:
        assert client.post(f"{BASE}/health/ingest", json=phone.seal(batch)).status_code == 200


def _call(client, phone, args, **kw):
    envelope = phone.ask(args, **kw)
    response = client.post(f"{BASE}/voice-tools/call", json=envelope)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return phone.read(envelope, response.json())


def test_shared_voice_vector_matches_conduit():
    # ConduitTests/HealthSyncCryptoTests.swift checks the same values.
    host_private, device_private = bytes(range(32)), bytes(range(32, 64))
    host_public = X25519PrivateKey.from_private_bytes(host_private).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    device_public = X25519PrivateKey.from_private_bytes(device_private).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    kid = health.key_id(device_public, host_public)
    shared = health.agree(host_private, device_public)
    request_key = health.derive_key(shared, "device-vector-1", device_public, host_public, health.INFO_VOICE_REQUEST)
    answer_key = health.derive_key(shared, "device-vector-1", device_public, host_public, health.INFO_VOICE_ANSWER)
    assert request_key.hex() == VECTOR["request_key"] and answer_key.hex() == VECTOR["answer_key"]
    request_aad = health.voice_aad("request", "conduit_health", kid, "device-vector-1", VECTOR["call_id"])
    answer_aad = health.voice_aad("answer", "conduit_health", kid, "device-vector-1", VECTOR["call_id"])
    assert request_aad.decode() == VECTOR["request_aad"] and answer_aad.decode() == VECTOR["answer_aad"]
    assert health.seal(request_key, VECTOR["request"].encode(), request_aad, nonce=bytes(12))[1] == VECTOR["request_ct"]
    assert health.seal(answer_key, VECTOR["answer"].encode(), answer_aad, nonce=bytes(12))[1] == VECTOR["answer_ct"]
    # Ingest's key is a different one.
    assert request_key != health.derive_key(shared, "device-vector-1", device_public, host_public)


def test_the_list_offers_health_only_once_data_arrived(client):
    response = client.get(f"{BASE}/voice-tools")
    assert response.status_code == 200 and response.json() == {"ok": True, "tools": []}
    _share(client, VoicePhone(), _batch())
    tools = client.get(f"{BASE}/voice-tools").json()["tools"]
    assert [tool["name"] for tool in tools] == ["conduit_health"]
    assert tools[0]["key"] == "health"
    assert tools[0]["description"].startswith(test_health.tool.SCHEMA["description"][:80])
    assert "voice call" in tools[0]["description"]
    assert tools[0]["parameters"]["required"] == ["action"]
    properties = tools[0]["parameters"]["properties"]
    assert "device" not in properties, "a voice read always covers the asking phone"
    for name in ("action", "sample_start", "sample_end", "sample_offset"):
        assert properties[name] == test_health.tool.SCHEMA["parameters"]["properties"][name]


def test_the_list_offers_health_only_when_the_calling_device_shared_it(client):
    _share(client, VoicePhone(), _batch())
    names = lambda **query: [tool["name"] for tool in client.get(f"{BASE}/voice-tools", params=query).json()["tools"]]
    assert names(health_device=DEVICE) == ["conduit_health"]
    # Another device's call reads only its own data, of which there is none.
    assert names(health_device="another-phone") == []
    assert names(health_device=" ") == ["conduit_health"], "a blank id is no device named"


def test_a_voice_read_comes_back_sealed_for_the_asking_phone(client):
    phone = VoicePhone()
    _share(client, phone, _batch())
    envelope = phone.ask({"action": "daily", "metrics": ["steps"], "from": "2026-10-11", "to": "2026-10-12"})
    raw = client.post(f"{BASE}/voice-tools/call", json=envelope).json()
    assert set(raw) == {"ok", "v", "nonce", "ct"}
    assert "1200" not in json.dumps(raw)
    answer = phone.read(envelope, raw)
    assert answer["ok"] is True
    assert answer["days"] == [{"date": "2026-10-11", "steps": 1200.0}, {"date": "2026-10-12", "steps": 800.0}]
    overview = _call(client, phone, {"action": "overview"})
    assert [device["id"] for device in overview["devices"]] == [DEVICE]


def test_voice_sample_windows_keep_the_existing_device_and_reader_scope(client):
    phone = VoicePhone()
    other_phone = VoicePhone(device_id="other-phone")
    readings = [_sample("first", "2026-10-12T03:00:00+02:00", 60),
                _sample("second", "2026-10-12T03:00:00+02:00", 65),
                _sample("outside-window", "2026-10-12T03:00:01+02:00", 70)]
    _share(client, phone, _batch(detailed=["heart"], events=readings, voice_readers=["gemini-live"]))
    _share(client, other_phone, _batch(detailed=["heart"], events=[{**row, "value": 100} for row in readings]))
    query = {"action": "samples", "metrics": ["heart_rate"], "from": "2026-10-12", "to": "2026-10-12",
             "sample_start": "2026-10-12T01:00:00Z", "sample_end": "2026-10-12T01:00:01Z", "sample_offset": 1,
             "device": other_phone.device_id}
    answer = _call(client, phone, query)
    assert [row["value"] for row in answer["samples"]] == [65]
    assert "id" not in answer["samples"][0]
    payload = {"tool": "conduit_health", "args": query}
    allowed = client.post(f"{BASE}/voice-tools/read", json={**payload, "reader": "gemini-live"})
    assert allowed.json()["result"]["samples"] == answer["samples"]
    denied = client.post(f"{BASE}/voice-tools/read", json={**payload, "reader": "grok-live"})
    assert denied.status_code == 404


def test_another_device_never_reads_this_ones_data(client):
    owner = VoicePhone()
    owner.key_request = lambda: {**VoicePhone.key_request(owner), "device_name": "ericsiphone1"}
    _share(client, owner, _batch())
    # A key registered with dashboard access alone, under an id that matches
    # the owner's device name: it has no data of its own and must get none.
    intruder = VoicePhone(device_id="ERICSIPHONE1")
    store = health.HealthStore(api.core._calls_home())
    with store._read() as db:
        assert store.latest_device(db, "ERICSIPHONE1")[0] == DEVICE, "a name lookup would pick the owner"
        assert store.latest_device(db, "ERICSIPHONE1", exact=True) is None
    _share(client, intruder)
    assert _call(client, intruder, {"action": "daily", "metrics": ["steps"]})["error"] == "nothing_shared"
    assert _call(client, intruder, {"action": "overview"})["error"] == "nothing_shared"
    # Asking for the owner's device by id or name changes nothing.
    assert _call(client, intruder, {"action": "sleep", "device": DEVICE})["error"] == "nothing_shared"


def test_a_request_without_the_device_key_opens_nothing(client):
    phone = VoicePhone()
    _share(client, phone, _batch())
    envelope = phone.ask({"action": "overview"})
    response = client.post(f"{BASE}/voice-tools/call", json={**envelope, "call_id": "call-other-1"})
    assert response.status_code == 409 and response.json()["code"] == "bad_seal"
    response = client.post(f"{BASE}/voice-tools/call", json={**envelope, "kid": "f" * 32})
    assert response.status_code == 409 and response.json()["code"] == "unknown_key"
    stranger = VoicePhone()
    stranger.kid, stranger.request_key = phone.kid, secrets.token_bytes(32)
    assert client.post(f"{BASE}/voice-tools/call", json=stranger.ask({"action": "overview"})).status_code == 409
    assert client.post(f"{BASE}/voice-tools/call", json={"v": 1}).status_code == 404
    assert client.post(f"{BASE}/voice-tools/call", json=phone.ask({}, tool="terminal")).status_code == 404
    assert client.post(f"{BASE}/voice-tools/call", json={**envelope, "v": 2}).status_code == 400


def test_a_bad_action_is_an_answer_not_an_error(client):
    phone = VoicePhone()
    _share(client, phone, _batch())
    assert _call(client, phone, {"action": "wipe"})["error"] == "invalid"
    assert _call(client, phone, {"action": "daily", "metrics": ["password"]})["error"] == "unknown_metric"


def test_voice_reads_are_rate_limited(client, monkeypatch):
    monkeypatch.setattr(api.phone_data, "_voice_tools_limiter", api.core._MintLimiter(1, 60))
    phone = VoicePhone()
    _share(client, phone, _batch())
    _call(client, phone, {"action": "overview"})
    assert client.post(f"{BASE}/voice-tools/call", json=phone.ask({"action": "overview"})).status_code == 429


def test_a_new_key_for_the_same_device_id_reads_none_of_the_old_data(client):
    owner = VoicePhone()
    _share(client, owner, _batch())
    # Dashboard access alone can re-key the owner's device id; that drops what
    # the old key sent instead of handing it to the new key.
    intruder = VoicePhone(device_id=DEVICE)
    _share(client, intruder)
    assert _call(client, intruder, {"action": "daily", "metrics": ["steps"]})["error"] == "nothing_shared"
    status = client.get(f"{BASE}/health/status", params={"device_id": DEVICE}).json()["device"]
    assert not status.get("categories"), "what the old key said it shared goes with its data"
    # The real phone gets 409 on its next sync, sets up a key and sends it all again.
    assert client.post(f"{BASE}/health/ingest", json=owner.seal(_batch("batch-0002"))).status_code == 409


@pytest.mark.parametrize("args", [{"action": "daily", "metrics": ["steps"], "from": "2026-10-11",
                                   "to": "2026-10-12"}, {"action": "overview"}])
def test_a_new_key_during_the_read_seals_nothing_to_the_old_key(client, monkeypatch, args):
    owner = VoicePhone()
    _share(client, owner, _batch())
    tool = api.core._plugin_package_module("health_tool")
    read = tool.voice_handle

    def re_keyed_meanwhile(*args, **kwargs):
        # The request opened with the owner's key; before its read, the same
        # device id registers a new key and uploads under it.
        store = health.HealthStore(api.core._calls_home())
        replacement = VoicePhone(device_id=DEVICE)
        replacement.accept(store.register_key(replacement.key_request()))
        store.ingest(replacement.seal(_batch("batch-0002", steps=(4242, 4343))))
        return read(*args, **kwargs)

    monkeypatch.setattr(tool, "voice_handle", re_keyed_meanwhile)
    response = client.post(f"{BASE}/voice-tools/call", json=owner.ask(args))
    assert response.status_code == 409 and response.json()["code"] == "unknown_key", response.text
    assert "4242" not in response.text


def test_the_same_device_key_again_keeps_the_data(client):
    phone = VoicePhone()
    _share(client, phone, _batch())
    # Re-registering the same device key (only that phone can use what it
    # agrees) refreshes the host key and keeps what was sent.
    _share(client, phone)
    assert _call(client, phone, {"action": "daily", "metrics": ["steps"]})["ok"] is True


def test_a_failed_read_still_comes_back_sealed(client, monkeypatch):
    phone = VoicePhone()
    _share(client, phone, _batch())

    def broken(*_args, **_kwargs):
        raise RuntimeError("disk")

    monkeypatch.setattr(api.core._plugin_package_module("health_tool"), "_handle", broken)
    assert _call(client, phone, {"action": "daily", "metrics": ["steps"]})["error"] == "unavailable"


def test_the_tool_name_is_sealed_into_the_request(client):
    phone = VoicePhone()
    _share(client, phone, _batch())
    envelope = phone.ask({"action": "overview"})
    store = health.HealthStore(api.core._calls_home())
    with pytest.raises(health.HealthError) as error:
        store.open_voice_request({**envelope, "tool": "conduit_location"})
    assert error.value.code == "bad_seal"
    with pytest.raises(health.HealthError):
        store.open_voice_request({**envelope, "tool": "Conduit Health\n"})


def test_the_tool_list_shares_the_voice_rate_limit(client, monkeypatch):
    monkeypatch.setattr(api.phone_data, "_voice_tools_limiter", api.core._MintLimiter(1, 60))
    assert client.get(f"{BASE}/voice-tools").status_code == 200
    assert client.get(f"{BASE}/voice-tools").status_code == 429


@pytest.mark.parametrize("action", ["x\nforged", ["overview"], {"a": 1}])
def test_the_log_line_carries_only_known_words(client, caplog, action):
    phone = VoicePhone()
    _share(client, phone, _batch())
    call_id = "call-log-0001"
    body = json.dumps({"call_id": call_id, "args": {"action": action}, "provider": "Evil\nline"}).encode()
    nonce, ct = health.seal(phone.request_key, body,
                            health.voice_aad("request", "conduit_health", phone.kid, phone.device_id, call_id))
    envelope = {"v": 1, "tool": "conduit_health", "device_id": phone.device_id, "kid": phone.kid,
                "call_id": call_id, "nonce": nonce, "ct": ct}
    with caplog.at_level("INFO"):
        assert client.post(f"{BASE}/voice-tools/call", json=envelope).status_code == 200
    lines = [record.getMessage() for record in caplog.records if "voice read" in record.getMessage()]
    assert lines == ["Conduit voice read: conduit_health other for voice"]


def test_a_signed_in_call_reads_health_only_for_the_modes_the_phone_names(client):
    phone = VoicePhone()
    _share(client, phone, _batch(voice_readers=["grok-live"]))
    names = lambda reader: [tool["name"] for tool in  # noqa: E731
                            client.get(f"{BASE}/voice-tools", params={"reader": reader}).json()["tools"]]
    assert names("grok-live") == ["conduit_health"]
    assert names("gemini-live") == []
    read = client.post(f"{BASE}/voice-tools/read", json={
        "reader": "grok-live", "tool": "conduit_health",
        "args": {"action": "daily", "metrics": ["steps"], "from": "2026-10-11", "to": "2026-10-12"}}).json()
    assert read["result"]["days"] == [{"date": "2026-10-11", "steps": 1200.0}, {"date": "2026-10-12", "steps": 800.0}]
    # A batch without the field keeps what the phone said; an empty list takes it back.
    assert client.post(f"{BASE}/health/ingest", json=phone.seal(_batch("batch-0002"))).status_code == 200
    assert names("grok-live") == ["conduit_health"]
    assert client.post(f"{BASE}/health/ingest",
                       json=phone.seal(_batch("batch-0003", voice_readers=[]))).status_code == 200
    assert names("grok-live") == []


def test_an_older_batch_sent_again_never_brings_back_a_mode_turned_off(client):
    phone = VoicePhone()
    old = _batch(voice_readers=["grok-live"])
    _share(client, phone, old)
    newer = _batch("batch-0002", computed_at="2026-10-13T13:00:00+02:00", voice_readers=[])
    assert client.post(f"{BASE}/health/ingest", json=phone.seal(newer)).status_code == 200
    replayed = client.post(f"{BASE}/health/ingest", json=phone.seal({**old, "batch_id": "batch-0003"}))
    assert replayed.status_code == 200
    assert client.get(f"{BASE}/voice-tools", params={"reader": "grok-live"}).json()["tools"] == []


def test_a_batch_from_the_same_moment_can_only_take_a_mode_away(client):
    phone = VoicePhone()
    grant = _batch(voice_readers=["grok-live", "gemini-live"])
    _share(client, phone, grant)
    revoke = _batch("batch-0002", voice_readers=["gemini-live"])
    assert client.post(f"{BASE}/health/ingest", json=phone.seal(revoke)).status_code == 200
    again = client.post(f"{BASE}/health/ingest", json=phone.seal({**grant, "batch_id": "batch-0003"}))
    assert again.status_code == 200
    names = lambda reader: client.get(f"{BASE}/voice-tools", params={"reader": reader}).json()["tools"]  # noqa: E731
    assert names("grok-live") == []
    assert [tool["name"] for tool in names("gemini-live")] == ["conduit_health"]


def test_wiping_health_forgets_which_modes_could_read_it(client):
    phone = VoicePhone()
    _share(client, phone, _batch(voice_readers=["grok-live"]))
    store = health.HealthStore(api.core._calls_home())
    assert store.voice_reader_device("grok-live") == DEVICE
    store.wipe(DEVICE)
    assert store.voice_reader_device("grok-live") is None
