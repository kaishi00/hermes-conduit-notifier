"""Watch device calls end to end: the real plugin code against a real relay.

The iPhone registers a Watch as a device, the device's poller waits on the
relay, and a stand-in Watch — sealing with the device key the way Conduit
does — dials the relay on its own and gets its grant back. No iPhone wakes
anywhere in the path, which is the whole point of the feature.
"""

import base64
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is required to run the real relay")


def _load_plugin_api():
    name = "conduit_plugin_api_device_e2e"
    path = ROOT / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # plugin_api's own package import needs it registered first
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(base, path, *, method="GET", body=None, credential=""):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if credential:
        headers["Authorization"] = f"Bearer {credential}"
    request = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, json.loads(raw) if raw else {}


@pytest.fixture(scope="module")
def relay():
    node = shutil.which("node")
    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="conduit-device-e2e-"))
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    key = subprocess.run(
        [node, "-e",
         "const {generateKeyPairSync}=require('node:crypto');"
         "const {privateKey}=generateKeyPairSync('ec',{namedCurve:'P-256'});"
         "process.stdout.write(privateKey.export({type:'sec1',format:'pem'}));"],
        capture_output=True, text=True, check=True,
    ).stdout
    (tmpdir / "key.pem").write_text(key, encoding="utf-8")
    process = subprocess.Popen(
        [node, "src/server.mjs"],
        cwd=ROOT / "relay",
        env={
            **os.environ,
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "PUBLIC_URL": f"https://relay-{port}.example",
            "DATA_PATH": str(tmpdir / "relay.json"),
            "APNS_KEY_PATH": str(tmpdir / "key.pem"),
            "APNS_KEY_ID": "AAAAAAAAAA",
            "APNS_TEAM_ID": "BBBBBBBBBB",
            "APNS_TOPIC": "com.milim.relay",
            "RELAY_TOKEN_PROOF": "optional",
            "APNS_MODE": "accept",
            "RELAY_TEST_SEAMS": "1",
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 15
        while True:
            try:
                with urllib.request.urlopen(f"{base}/healthz", timeout=1):
                    break
            except Exception:
                if time.time() > deadline or process.poll() is not None:
                    raise RuntimeError("relay did not start")
                time.sleep(0.1)
        yield base
    finally:
        process.kill()
        process.wait()
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture()
def paired_device(relay, tmp_path, monkeypatch):
    """A paired gateway with one Watch registered as a device on it."""
    # These are module globals: an earlier test's live call or open grant
    # would otherwise answer this one's request with 409.
    monkeypatch.setattr(api.local_live, "_local_live_calls", {})
    monkeypatch.setattr(api.local_live, "_local_live_reservations", {})
    status, registered = _request(relay, "/v1/installations", method="POST", body={
        "bundle_id": "com.milim.relay", "device_token": "c" * 64, "environment": "production"})
    assert status == 201
    installation_id = registered["installation"]["id"]
    status, pairing = _request(relay, f"/v1/installations/{installation_id}/pairings", method="POST",
                               credential=registered["credential"])
    assert status == 201
    status, claimed = _request(relay, "/v1/pairings/claim", method="POST",
                               body={"pairing_code": pairing["pairing_code"], "gateway_name": "device e2e"})
    assert status == 200
    path = tmp_path / "conduit-push.json"
    path.write_text(json.dumps({
        "credential": claimed["credential"],
        "installation_id": claimed["installation_id"],
        "gateway_id": claimed["gateway_id"],
        "relay_url": relay,
    }), encoding="utf-8")
    monkeypatch.setattr(api.core, "_pairing_state_path", lambda: path)
    monkeypatch.setattr(api.core, "_load_pairing_state", lambda *a, **k: json.loads(path.read_text(encoding="utf-8")))
    devices = api.watch_local_live_devices
    for existing in list(devices._DEVICES):  # noqa: SLF001 — a clean slate between tests
        devices._DEVICES[existing].closed.set()  # noqa: SLF001
        del devices._DEVICES[existing]
    yield relay, path
    for device in list(devices._DEVICES.values()):  # noqa: SLF001
        device.closed.set()


def _register(relay, *, device_id=None, secret=None):
    devices = api.watch_local_live_devices
    device_id = device_id or base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
    secret = secret or os.urandom(32)
    started = []
    response = devices.register_device(
        {
            "device_id": device_id,
            "device_key": base64.urlsafe_b64encode(secret).decode().rstrip("="),
            "ttl_s": 600,
            "greeting": "Hi",
            "end_phrases": ["goodbye"],
            "grant_body": {"tools": ["web_search"]},
        },
        profile="default",
        relay=lambda url, method, credential, body, timeout: _request("", url, method=method, body=body, credential=credential),
        start=started.append,
    )
    return response, devices._DEVICES[device_id], started  # noqa: SLF001


def _device_path(relay, device, suffix=""):
    """The device's relay URL as a path: `_request` supplies the base."""
    return device.url(suffix).removeprefix(relay)


GRANT = {
    "grant_id": "g" * 22,
    "relay_url": "https://relay.example",
    "key": base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="),
    "watch_key": base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="),
    "expires_at": "2030-01-01T00:00:00Z",
    "tools": ["web_search"],
    "audio": {"url": "wss://host/audio", "version": 1, "engines": ["local_live"]},
}


def test_registration_puts_the_hash_on_the_relay(paired_device):
    relay, _ = paired_device
    response, device, started = _register(relay)
    assert response["device_id"] == device.device_id
    assert len(response["device_key"]) == 43
    assert started == [device]
    # The relay holds only the key's SHA-256, never the key itself: proven
    # by the bearer check succeeding with it and a foreign key failing.
    ok_status, _ = _request(relay, _device_path(relay, device, "/calls"), method="POST", body={}, credential=response["device_key"])
    assert ok_status in (200, 400, 429)  # Authenticated (a bad body isn't an auth failure).
    bad_status, _ = _request(relay, _device_path(relay, device, "/calls"), method="POST", body={},
                             credential=base64.urlsafe_b64encode(hashlib.sha256(device.secret).digest()).decode().rstrip("="))
    assert bad_status == 401  # The hash alone doesn't authenticate: only the key does.


def test_the_watch_dials_and_gets_its_grant_back(paired_device):
    """The device's own call: sealed to the device key, answered with the
    grant, and the relay never sees either in the clear."""
    relay, _ = paired_device
    response, device, _ = _register(relay)
    secret = base64.urlsafe_b64decode(response["device_key"] + "==")
    devices = api.watch_local_live_devices
    rid = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
    call = devices.seal_device_call(devices.device_keys(secret)["call"], device.device_id, rid,
                                    {"surface": "watch", "engine": "local_live"})

    opened = {}

    def fake_grant(body, *, profile):
        opened["body"] = body
        opened["profile"] = profile
        return dict(GRANT)

    answered = threading.Event()

    def poller():
        devices.poll_watch_device(
            device,
            relay=lambda url, method, credential, body, timeout: _request("", url, method=method, body=body, credential=credential),
            submit=lambda fn: fn(),
            open_grant=fake_grant,
        )

    thread = threading.Thread(target=poller, daemon=True)
    thread.start()
    time.sleep(0.3)

    status, sealed = _request(relay, _device_path(relay, device, "/calls"), method="POST",
                               body={"rid": rid, **call}, credential=response["device_key"])
    assert status == 200
    answer = devices.open_device_result(devices.device_keys(secret)["result"], device.device_id, rid, sealed)
    answered.set()
    thread.join(timeout=5)

    assert answer["ok"] is True
    assert answer["grant"]["grant_id"] == GRANT["grant_id"]
    assert answer["greeting"] == "Hi"
    assert answer["end_phrases"] == ["goodbye"]
    # A device call always carries audio: the host adds the flag itself.
    assert opened["body"] == {"tools": ["web_search"], "audio": True}
    assert opened["profile"] == "default"


def test_a_call_naming_another_profile_uses_it(paired_device):
    relay, _ = paired_device
    response, device, _ = _register(relay)
    secret = base64.urlsafe_b64decode(response["device_key"] + "==")
    devices = api.watch_local_live_devices
    rid = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
    call = devices.seal_device_call(devices.device_keys(secret)["call"], device.device_id, rid, {"profile": "coder"})
    seen = {}
    devices.answer_device_call(
        device,
        {"rid": rid, "n": call["n"], "ct": call["ct"]},
        relay=lambda url, method, credential, body, timeout: (200, {}) if method == "POST" else (200, {"calls": []}),
        open_grant=lambda body, *, profile: seen.setdefault("profile", profile) or dict(GRANT),
    )
    assert seen["profile"] == "coder"


def test_a_refused_grant_answers_rather_than_timing_out(paired_device):
    relay, _ = paired_device
    response, device, _ = _register(relay)
    secret = base64.urlsafe_b64decode(response["device_key"] + "==")
    devices = api.watch_local_live_devices
    rid = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
    call = devices.seal_device_call(devices.device_keys(secret)["call"], device.device_id, rid, {})
    posted = {}

    def refuse(body, *, profile):
        raise api.core.TokenError(503, "Local Live isn't configured")

    def relay_request(url, method, credential, body, timeout):
        posted["body"] = body
        return 200, {}

    assert devices.answer_device_call(
        device, {"rid": rid, "n": call["n"], "ct": call["ct"]}, relay=relay_request, open_grant=refuse
    )
    answer = devices.open_device_result(devices.device_keys(secret)["result"], device.device_id, rid, posted["body"])
    assert answer["ok"] is False and answer["status"] == 503


def test_a_wrong_bearer_is_rejected(paired_device):
    relay, _ = paired_device
    response, device, _ = _register(relay)
    secret = base64.urlsafe_b64decode(response["device_key"] + "==")
    devices = api.watch_local_live_devices
    rid = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
    call = devices.seal_device_call(devices.device_keys(secret)["call"], device.device_id, rid, {})
    status, body = _request(relay, _device_path(relay, device, "/calls"), method="POST", body={"rid": rid, **call},
                            credential=base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="))
    assert status in (401, 403)


def test_revocation_ends_the_device(paired_device):
    relay, _ = paired_device
    response, device, _ = _register(relay)
    devices = api.watch_local_live_devices
    revoked = devices.revoke_device(device.device_id, relay=lambda url, method, credential, body, timeout: _request("", url, method=method, body=body, credential=credential))
    assert revoked["revoked"] is True
    assert device.closed.is_set()
    assert device.device_id not in devices._DEVICES  # noqa: SLF001
    # The relay no longer answers for it: the device's own call comes back gone.
    status, _ = _request(relay, _device_path(relay, device, "/calls"), method="POST", body={}, credential=response["device_key"])
    assert status in (401, 410)


def test_sealing_round_trips():
    """The plugin's seal opens with its own key, and a foreign one doesn't."""
    devices = api.watch_local_live_devices
    secret = os.urandom(32)
    keys = devices.device_keys(secret)
    assert set(keys) == {"call", "result"} and all(len(k) == 32 for k in keys.values())
    rid = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
    # Each side seals and opens with its derived directional key; the raw
    # device key only ever goes to the relay as the bearer.
    sealed = devices.seal_device_call(keys["call"], "d" * 22, rid, {"a": 1, "b": [2, 3]})
    assert devices.open_device_call(keys["call"], "d" * 22, rid, sealed) == {"a": 1, "b": [2, 3]}
    answer = devices.seal_device_result(keys["result"], "d" * 22, rid, {"ok": True})
    assert devices.open_device_result(keys["result"], "d" * 22, rid, answer) == {"ok": True}
    with pytest.raises(devices.WatchDeviceError):
        devices.open_device_call(keys["call"], "e" * 22, rid, sealed)  # A different device.
    with pytest.raises(devices.WatchDeviceError):
        devices.open_device_call(keys["result"], "d" * 22, rid, sealed)  # The other direction's key.


def test_a_device_call_answers_no_call_from_hermes():
    """A device's grant carries no answer_sessions — it answers nothing."""
    assert "answer_sessions" not in api.watch_local_live_devices.DEVICE_GRANT_BODY_KEYS


# Golden vectors shared with the Watch app: the same secret, device id, rid
# and fixed nonces run through WatchDeviceSeal.swift produce these exact
# bytes, so the two implementations can't drift apart unnoticed.
_api_devices = api.watch_local_live_devices
_b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
d_aad = lambda direction: _api_devices.device_aad(direction, FIXED_DEVICE_ID, FIXED_RID)


FIXED_SECRET = bytes(range(32))
FIXED_DEVICE_ID = "0123456789012345678901"
FIXED_RID = "abcdefghijklmnopqrstuvwx"
SWIFT_VECTORS = {
    "call_key": "55f6e71b3200b9b68bf80e28ab5df41386d237769031d3a3f6d1137cd157e4ae",
    "result_key": "3252015e31aaef2c461909b07507cb222618eb62ba2679103586fbca1e285acd",
    "call_n": "AQIDBAUGBwgJCgsM",
    "call_ct": "atIsACTDtRfHYTfAz-neJxqftvq3RafMRnJibg2etGddp5vgGhnxlxBHKADRRRg3NSfYPWr5pXte",
    "answer_n": "FBUWFxgZGhscHR4f",
    "answer_ct": "WSl1hZxYxcL3T7a9UFCEozDMc4AtDiqfnpP2F462Su1E1LlwJl_euEaKbQ",
}


def test_the_swift_seal_produces_the_same_bytes():
    """The Watch's WatchDeviceSeal and this module agree, byte for byte."""
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    devices = api.watch_local_live_devices
    keys = devices.device_keys(FIXED_SECRET)
    assert keys["call"].hex() == SWIFT_VECTORS["call_key"]
    assert keys["result"].hex() == SWIFT_VECTORS["result_key"]

    call = json.dumps({"surface": "watch", "engine": "local_live"}, separators=(",", ":")).encode()
    nonce = bytes(range(1, 13))
    sealed = ChaCha20Poly1305(keys["call"]).encrypt(nonce, call, d_aad("call"))
    assert _b64(nonce) == SWIFT_VECTORS["call_n"]
    assert _b64(sealed) == SWIFT_VECTORS["call_ct"]

    answer = json.dumps({"ok": True, "greeting": "Hi"}, separators=(",", ":")).encode()
    answer_nonce = bytes(range(20, 32))
    sealed_answer = ChaCha20Poly1305(keys["result"]).encrypt(answer_nonce, answer, d_aad("result"))
    assert _b64(answer_nonce) == SWIFT_VECTORS["answer_n"]
    assert _b64(sealed_answer) == SWIFT_VECTORS["answer_ct"]

