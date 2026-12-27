"""Watch audio: GPT-Live and Grok on a Conduit Watch call through the relay.

The sealing (shared vectors for Conduit), the pacing of Grok's audio, the
helper's Python, the grant's audio flag and the bridge's handling of a
Watch stream, each without a relay. tests/test_watch_audio_relay_e2e.py runs
the same code against a real relay.
"""

import asyncio
import importlib.util
import json
import os
import pathlib
import time
import types

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_watch_audio", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()

GRANT_ID = "G" * 22
SECRET = bytes(range(32))
SID = bytes(range(100, 116))
UP = "watch-to-host"
DOWN = "host-to-watch"


# --- Sealing ------------------------------------------------------------------


def test_stream_keys_follow_the_documented_derivation():
    keys = api.watch_audio.watch_audio_keys(SECRET, SID)
    for direction in (UP, DOWN):
        expected = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"conduit-watch-audio-v1",
                        info=f"conduit-watch-audio-v1 {direction} stream=ZGVmZ2hpamtsbW5vcHFycw".encode()).derive(SECRET)
        assert keys[direction] == expected
    assert keys[UP] != keys[DOWN]
    assert api.watch_audio.watch_audio_keys(SECRET, bytes(16))[UP] != keys[UP]


def test_shared_vectors_for_conduit():
    # Conduit's tests carry the same values.
    keys = api.watch_audio.watch_audio_keys(SECRET, SID)
    assert keys[UP].hex() == "a970c88b4c9fad954c1c7c46e50ba2a6cbb65e7cc660cb9c9903aaba94ec21d5"
    assert keys[DOWN].hex() == "bfba0a519d8cc7330fb2c5eaafbada1094ba8906e9c613cdae24ec67a7f5791a"
    assert api.watch_audio.watch_audio_aad(UP, GRANT_ID, SID, 3) == (
        b"conduit-watch-audio/1\nwatch-to-host\ngrant=GGGGGGGGGGGGGGGGGGGGGG\nsid=ZGVmZ2hpamtsbW5vcHFycw\ntype=3")
    start = api.watch_audio.seal_watch_audio(keys[UP], UP, GRANT_ID, SID, 3, 0, b'{"type":"start","engine":"gpt_live"}')
    assert start.hex() == ("03000000000000000065911b5180de3d861bf69d75d796d56ed8363e51361e991a4f351df10440d35e"
                           "3239930328e694505b7254359bab106607b55cf2")
    audio = api.watch_audio.seal_watch_audio(keys[DOWN], DOWN, GRANT_ID, SID, 1, 1, b"\x01\x00\x02\x00")
    assert audio.hex() == "01000000000000000163f89b82063f879f7eccbfb0b3f896f105565f24"


def test_a_sealed_message_is_chacha20_poly1305_with_the_counter_nonce():
    key = api.watch_audio.watch_audio_keys(SECRET, SID)[UP]
    sealed = api.watch_audio.seal_watch_audio(key, UP, GRANT_ID, SID, 2, 7, b"hello")
    assert sealed[0] == 2 and int.from_bytes(sealed[1:9], "big") == 7
    plain = ChaCha20Poly1305(key).decrypt(b"\0" * 4 + (7).to_bytes(8, "big"), sealed[9:],
                                          api.watch_audio.watch_audio_aad(UP, GRANT_ID, SID, 2))
    assert plain == b"hello"
    assert api.watch_audio.open_watch_audio(key, UP, GRANT_ID, SID, sealed) == (2, 7, b"hello")


@pytest.mark.parametrize("change", ["type", "counter", "body", "grant", "sid", "direction", "short"])
def test_a_changed_message_does_not_open(change):
    key = api.watch_audio.watch_audio_keys(SECRET, SID)[UP]
    sealed = bytearray(api.watch_audio.seal_watch_audio(key, UP, GRANT_ID, SID, 2, 3, b'{"type":"x"}'))
    grant, sid, direction = GRANT_ID, SID, UP
    if change == "type":
        sealed[0] = 1  # replayed as audio
    elif change == "counter":
        sealed[8] ^= 1
    elif change == "body":
        sealed[-1] ^= 1
    elif change == "grant":
        grant = "H" * 22
    elif change == "sid":
        sid = bytes(16)
    elif change == "direction":
        direction = DOWN
    else:
        sealed = sealed[:20]
    with pytest.raises(api.watch_audio.WatchAudioError):
        api.watch_audio.open_watch_audio(key, direction, grant, sid, bytes(sealed))


def test_a_stream_rejects_replays_and_counts_what_it_sends():
    stream = api.watch_audio._WatchAudioStream(GRANT_ID, SECRET, SID)
    up = api.watch_audio.watch_audio_keys(SECRET, SID)[UP]
    first = api.watch_audio.seal_watch_audio(up, UP, GRANT_ID, SID, 1, 0, b"a")
    second = api.watch_audio.seal_watch_audio(up, UP, GRANT_ID, SID, 1, 5, b"b")
    assert stream.open(first) == (1, b"a")
    assert stream.open(second) == (1, b"b")
    for again in (first, second, api.watch_audio.seal_watch_audio(up, UP, GRANT_ID, SID, 1, 4, b"c")):
        with pytest.raises(api.watch_audio.WatchAudioError):
            stream.open(again)
    down = api.watch_audio.watch_audio_keys(SECRET, SID)[DOWN]
    sent = [stream.seal(3, b"x"), stream.seal(1, b"y")]
    assert [api.watch_audio.open_watch_audio(down, DOWN, GRANT_ID, SID, m)[:2] for m in sent] == [(3, 0), (1, 1)]


def test_a_message_too_large_for_the_relay_is_refused():
    key = api.watch_audio.watch_audio_keys(SECRET, SID)[DOWN]
    sealed = api.watch_audio.seal_watch_audio(key, DOWN, GRANT_ID, SID, 2, 0, b"x" * api.watch_audio.WATCH_AUDIO_MAX_PLAIN_BYTES)
    assert len(sealed) == api.watch_audio.WATCH_AUDIO_MAX_MESSAGE_BYTES
    with pytest.raises(api.watch_audio.WatchAudioError):
        api.watch_audio.seal_watch_audio(key, DOWN, GRANT_ID, SID, 2, 0, b"x" * (api.watch_audio.WATCH_AUDIO_MAX_PLAIN_BYTES + 1))
    with pytest.raises(api.watch_audio.WatchAudioError):
        api.watch_audio.seal_watch_audio(key, DOWN, GRANT_ID, SID, 4, 0, b"")


def test_an_event_too_large_to_seal_goes_as_its_type():
    big = json.dumps({"type": "session.updated", "session": {"instructions": "x" * 70_000}})
    assert json.loads(api.watch_audio._watch_audio_event_text(big)) == {"type": "session.updated", "conduit_truncated": True}
    assert api.watch_audio._watch_audio_event_text('{"type":"a"}') == b'{"type":"a"}'


def test_a_frame_too_deep_to_parse_is_unreadable_not_the_bridges_end():
    # #902's rule on the Watch bridge too (notifier 903): RecursionError is
    # an unreadable frame wherever the bridge reads one.
    deep = '{"type":"session.update","x":' + "[" * 100000 + "]" * 100000 + "}"
    assert json.loads(api.watch_audio._watch_audio_event_text(deep)) == {"type": "unknown", "conduit_truncated": True}
    session = object.__new__(api.watch_audio._WatchAudioSession)
    session.owed_since = None
    session.bridge = types.SimpleNamespace(clock=lambda: 1.0)
    session.asked(deep)
    assert session.owed_event == "?" and session.owed_since == 1.0
    # A Watch control message too deep to parse is ignored, not raised.
    bridge = object.__new__(api.watch_audio._WatchAudioBridge)
    assert asyncio.run(bridge._control(None, deep.encode())) is None


# --- Pacing -------------------------------------------------------------------


def _run(coro):
    return asyncio.run(coro)


def test_grok_audio_is_paced_to_real_time_and_events_keep_their_place():
    async def scenario():
        sent = []

        async def send(kind, data):
            sent.append((time.monotonic(), kind, data))
            return True

        pacer = api.watch_audio._WatchAudioPacer(send, 24_000, lead_s=0.0)
        task = asyncio.ensure_future(pacer.run())
        start = time.monotonic()
        pacer.audio(b"\1\0" * 12_000)  # 0.5 s
        pacer.event('{"type":"response.done"}')
        while len(sent) < 6:
            await asyncio.sleep(0.01)
        task.cancel()
        return start, sent

    start, sent = _run(scenario())
    kinds = [kind for _, kind, _ in sent]
    assert kinds == [1, 1, 1, 1, 1, 2]
    assert all(len(data) == 4800 for _, kind, data in sent if kind == 1)
    # Five 100 ms pieces: the last leaves about 400 ms in, and the event right after it.
    assert sent[4][0] - start >= 0.35
    assert sent[5][2] == b'{"type":"response.done"}'


def test_an_interruption_drops_audio_not_yet_sent_but_keeps_events():
    async def scenario():
        sent = []

        async def send(kind, data):
            sent.append((kind, data))
            return True

        pacer = api.watch_audio._WatchAudioPacer(send, 24_000, lead_s=0.0)
        pacer.audio(b"\1\0" * 48_000)  # 2 s
        pacer.event('{"type":"response.output_audio_transcript.delta"}')
        task = asyncio.ensure_future(pacer.run())
        await asyncio.sleep(0.15)
        pacer.interrupt()
        pacer.event('{"type":"input_audio_buffer.speech_started"}')
        await asyncio.sleep(0.1)
        task.cancel()
        return sent

    sent = _run(scenario())
    audio = [data for kind, data in sent if kind == 1]
    assert 1 <= len(audio) <= 3
    assert [data for kind, data in sent if kind == 2] == [b'{"type":"response.output_audio_transcript.delta"}',
                                                           b'{"type":"input_audio_buffer.speech_started"}']


def test_the_lead_lets_the_watch_buffer_ahead():
    async def scenario():
        sent = []

        async def send(kind, data):
            sent.append(kind)
            return True

        pacer = api.watch_audio._WatchAudioPacer(send, 24_000, lead_s=1.0)
        task = asyncio.ensure_future(pacer.run())
        pacer.audio(b"\1\0" * 72_000)  # 3 s
        await asyncio.sleep(0.1)
        task.cancel()
        return sent

    # About a second (ten pieces) goes at once, then real time.
    assert 10 <= len(_run(scenario())) <= 12


def test_events_held_behind_audio_are_bounded(monkeypatch):
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_MAX_QUEUED_EVENT_BYTES", 100)
    pacer = api.watch_audio._WatchAudioPacer(lambda kind, data: True, 24_000)
    pacer.audio(b"\1\0" * 2_400)
    for index in range(10):
        pacer.event(json.dumps({"type": "delta", "n": index}))
    events = [json.loads(data)["n"] for kind, data in pacer.items if kind == 2]
    # The newest fit; the audio ahead of them stays.
    assert events == list(range(10 - len(events), 10)) and 0 < len(events) < 10
    assert pacer.queued_event_bytes == sum(len(data) for kind, data in pacer.items if kind == 2) <= 100
    assert [kind for kind, _ in pacer.items][:1] == [1]


def test_sent_events_leave_the_bound():
    async def scenario():
        async def send(kind, data):
            return True

        pacer = api.watch_audio._WatchAudioPacer(send, 24_000, lead_s=0.0)
        task = asyncio.ensure_future(pacer.run())
        pacer.event('{"type":"response.done"}')
        await asyncio.sleep(0.05)
        task.cancel()
        return pacer.queued_event_bytes

    assert _run(scenario()) == 0


# --- The helper's Python --------------------------------------------------------


class FakeRun:
    def __init__(self, fail=()):
        self.commands = []
        self.envs = []
        self.fail = fail

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        self.envs.append(kwargs.get("env"))
        name = " ".join(str(part) for part in command)
        if any(text in name for text in self.fail):
            return types.SimpleNamespace(returncode=1, stdout="", stderr="Error: ensurepip is not available\n")
        if "-m venv" in name or (command[1:2] == ["venv"]):
            env_dir = pathlib.Path(command[-1])
            (env_dir / "bin").mkdir(parents=True, exist_ok=True)
            (env_dir / "bin" / "python").write_text("")
            (env_dir / "pyvenv.cfg").write_text("home = /usr\n")
        return types.SimpleNamespace(returncode=0, stdout="1.15.0\n" if "import aiortc" in name else "", stderr="")


def _runtime(tmp_path, run=None, which=lambda name: None, has=lambda name: False):
    return api.watch_audio._WatchAudioRuntime(env_dir=lambda: str(tmp_path / "env"), run=run or FakeRun(), which=which,
                                  has_module=has, base_python="/usr/bin/python3")


def test_no_python_with_aiortc_reads_as_missing(tmp_path):
    runtime = _runtime(tmp_path)
    assert runtime.python() is None
    assert runtime.status() == {"runtime": "missing", "source": None, "reason": api.watch_audio.WATCH_AUDIO_NEEDS_RUNTIME}


def test_hermes_own_python_is_used_when_it_has_aiortc(tmp_path):
    runtime = _runtime(tmp_path, has=lambda name: True)
    python, env, flags, source = runtime.python()
    assert (python, flags, source) == ("/usr/bin/python3", (), "hermes")
    assert env["PYTHONPATH"]


@pytest.mark.parametrize("has", [False, True])
def test_the_helper_never_gets_hermes_keys(tmp_path, monkeypatch, has):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("HERMES_GATEWAY_TOKEN", "secret")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    runtime = _runtime(tmp_path, has=lambda name: has)
    if not has:
        runtime.prepare(start=lambda target: target())
    _, env, _, _ = runtime.python()
    assert "OPENAI_API_KEY" not in env and "HERMES_GATEWAY_TOKEN" not in env
    assert env["PATH"] == "/usr/bin" and env["LC_ALL"] == "C.UTF-8"


@pytest.mark.parametrize("hermes_has_aiortc", [False, True])
@pytest.mark.parametrize("marker", ['{"aiortc": "1.14.0", "requirement": "aiortc==1.14.0"}', "not json", "[]"])
def test_an_environment_made_for_another_pin_is_not_ready(tmp_path, marker, hermes_has_aiortc):
    has = {"aiortc": False}
    runtime = _runtime(tmp_path, has=lambda name: has["aiortc"])
    runtime.prepare(start=lambda target: target())
    (tmp_path / "env" / "conduit-watch-audio.json").write_text(marker)
    # Not even Hermes' own aiortc stands in for it.
    has["aiortc"] = hermes_has_aiortc
    assert runtime.python() is None
    # Only a marker naming another pin says the runtime is out of date.
    try:
        pin = json.loads(marker).get("requirement")
    except (ValueError, AttributeError):
        pin = None
    reason = (api.watch_audio.WATCH_AUDIO_STALE_RUNTIME if pin is not None and pin != api.watch_audio.WATCH_AUDIO_AIORTC
              else api.watch_audio.WATCH_AUDIO_NEEDS_RUNTIME)
    assert runtime.status() == {"runtime": "missing", "source": None, "reason": reason}
    assert runtime.missing_reason() == reason
    # Prepare makes it again for the current pin.
    assert runtime.prepare(start=lambda target: target())["runtime"] == "ready"


def test_preparing_makes_a_private_environment_with_venv_and_pip(tmp_path):
    run = FakeRun()
    runtime = _runtime(tmp_path, run=run)
    status = runtime.prepare(start=lambda target: target())
    assert status == {"runtime": "ready", "source": "plugin", "reason": None}
    env = tmp_path / "env"
    assert run.commands[0] == ["/usr/bin/python3", "-m", "venv", str(env)]
    assert run.commands[1][:5] == [str(env / "bin" / "python"), "-I", "-m", "pip", "install"]
    assert run.commands[1][-3:] == ["--require-hashes", "-r", api.watch_audio.WATCH_AUDIO_LOCK]
    assert json.loads((env / "conduit-watch-audio.json").read_text()) == {"aiortc": "1.15.0", "requirement": "aiortc==1.15.0"}
    python, _, flags, source = runtime.python()
    assert (python, flags, source) == (str(env / "bin" / "python"), ("-I",), "plugin")


def test_a_python_without_venv_falls_back_to_uv(tmp_path):
    run = FakeRun(fail=("-m venv",))
    runtime = _runtime(tmp_path, run=run, which=lambda name: "/opt/uv" if name == "uv" else None)
    assert runtime.prepare(start=lambda target: target())["runtime"] == "ready"
    assert [command[:2] for command in run.commands[1:3]] == [["/opt/uv", "venv"], ["/opt/uv", "pip"]]
    assert run.commands[2][-3:] == ["--require-hashes", "-r", api.watch_audio.WATCH_AUDIO_LOCK]


def test_the_lock_pins_aiortc_and_hashes_every_package():
    # pip refuses the whole install under --require-hashes if any line lacks
    # a hash, so this catches a hand edit before a host does.
    import re
    text = pathlib.Path(api.watch_audio.WATCH_AUDIO_LOCK).read_text(encoding="utf-8")
    entries = re.split(r"\n(?=[A-Za-z0-9])", "\n" + "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#")))
    entries = [e.strip() for e in entries if e.strip()]
    assert entries
    for entry in entries:
        assert "==" in entry.split()[0], entry
        assert "--hash=sha256:" in entry, entry
    assert any(entry.split()[0] == api.watch_audio.WATCH_AUDIO_AIORTC for entry in entries), \
        "regenerate dashboard/watch_audio_requirements.txt for the new aiortc pin"
    for name in ("av", "cryptography", "aioice", "pylibsrtp"):
        assert any(entry.startswith(name + "==") for entry in entries), name


def test_a_missing_lock_fails_prepare_without_installing(tmp_path, monkeypatch):
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_LOCK", str(tmp_path / "missing.txt"))
    run = FakeRun()
    status = _runtime(tmp_path, run=run).prepare(start=lambda target: target())
    assert status["runtime"] == "failed" and "watch_audio_requirements.txt" in status["reason"]
    assert run.commands == []


@pytest.mark.parametrize("uv", [False, True])
def test_preparing_leaves_out_hermes_import_path(tmp_path, monkeypatch, uv):
    # Hermes' PYTHONPATH made pip skip cffi and cryptography, so the
    # isolated check failed on _cffi_backend (#340).
    monkeypatch.setenv("PYTHONPATH", "/hermes/venv/lib/python3.14/site-packages")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    run = FakeRun(fail=("-m venv",) if uv else ())
    runtime = _runtime(tmp_path, run=run, which=lambda name: "/opt/uv" if uv else None)
    assert runtime.prepare(start=lambda target: target())["runtime"] == "ready"
    assert all(env is not None and "PYTHONPATH" not in env for env in run.envs)
    # Build steps (venv/pip/uv) get proxy settings; final aiortc probe runs with the minimal helper env.
    assert run.envs[:-1] and all(env["HTTPS_PROXY"] == "http://proxy:3128" for env in run.envs[:-1])
    assert "HTTPS_PROXY" not in run.envs[-1]


@pytest.mark.parametrize("uv", [False, True])
def test_preparing_keeps_keys_out_and_pip_settings_in(tmp_path, monkeypatch, uv):
    secrets = {
        "OPENAI_API_KEY": "sk-openai-secret",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "XAI_API_KEY": "xai-secret",
        "HERMES_DASHBOARD_TOKEN": "dash-secret",
        "UV_PUBLISH_TOKEN": "pypi-secret-token",
        "VIRTUAL_ENV": "/tmp/other-venv",
        "PYTHONPATH": "/hermes/site-packages",
    }
    build_allowed = {
        "HTTP_PROXY": "http://proxy:8080",
        "https_proxy": "http://proxy:8443",
        "NO_PROXY": "localhost,127.0.0.1",
        "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "REQUESTS_CA_BUNDLE": "/etc/ssl/ca.pem",
        "LC_ALL": "C.UTF-8",
        "PIP_CACHE_DIR": "/tmp/pip-cache",
        "PIP_INDEX_URL": "https://user:pass@mirror.example/simple",
        "UV_DEFAULT_INDEX": "https://mirror.example/simple",
        "UV_CACHE_DIR": "/tmp/uv-cache",
        "LD_LIBRARY_PATH": "/usr/local/lib",
        "DYLD_LIBRARY_PATH": "/opt/lib",
    }
    for k, v in {**secrets, **build_allowed}.items():
        monkeypatch.setenv(k, v)
    run = FakeRun(fail=("-m venv",) if uv else ())
    runtime = _runtime(tmp_path, run=run, which=lambda name: "/opt/uv" if uv else None)
    assert runtime.prepare(start=lambda target: target())["runtime"] == "ready"
    assert len(run.envs) >= 3
    for env in run.envs:
        for secret_key in secrets:
            assert secret_key not in env
    for env in run.envs[:-1]:
        for allowed_key, allowed_val in build_allowed.items():
            assert env[allowed_key] == allowed_val
    # Final python -I -c "import aiortc, av" probe uses _watch_audio_helper_env().
    probe_env = run.envs[-1]
    assert probe_env["LC_ALL"] == "C.UTF-8" and probe_env["LD_LIBRARY_PATH"] == "/usr/local/lib"
    assert "PIP_CACHE_DIR" not in probe_env and "UV_CACHE_DIR" not in probe_env and "HTTP_PROXY" not in probe_env


def test_watch_audio_prepare_route_refuses_native_ticket(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(api.core, "_native_ticket_home", lambda request: "/home/x/.hermes/profiles/work")
    monkeypatch.setattr(api.watch_audio._watch_audio_runtime, "prepare", lambda: pytest.fail("should not prepare"))
    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/conduit_push")
    ans = TestClient(app).post("/api/plugins/conduit_push/watch-audio/prepare")
    assert ans.status_code == 403
    assert ans.headers["cache-control"] == "no-store"


def test_a_failed_prepare_says_why_and_can_be_asked_again(tmp_path):
    runtime = _runtime(tmp_path, run=FakeRun(fail=("-m venv",)))
    status = runtime.prepare(start=lambda target: target())
    assert status["runtime"] == "failed"
    assert "ensurepip is not available" in status["reason"] and "uv" in status["reason"]
    # A Watch starting GPT-Live hears the same reason.
    assert runtime.missing_reason() == status["reason"]
    runtime._run = FakeRun()
    assert runtime.prepare(start=lambda target: target())["runtime"] == "ready"


@pytest.mark.parametrize("value", ["off", "OFF", "0", "false"])
def test_prepare_turned_off_runs_nothing_and_says_why(tmp_path, monkeypatch, value):
    # CONDUIT_WATCH_AUDIO_PREPARE=off (notifier issue 156): a locked-down host
    # never runs pip or uv; the status and the Watch hear why.
    monkeypatch.setenv("CONDUIT_WATCH_AUDIO_PREPARE", value)
    run = FakeRun()
    runtime = _runtime(tmp_path, run=run, which=lambda name: "/opt/uv")
    off = api.watch_audio.WATCH_AUDIO_PREPARE_OFF
    assert runtime.status() == {"runtime": "missing", "source": None, "reason": off}
    status = runtime.prepare(start=lambda target: pytest.fail("prepare started"))
    assert status == {"runtime": "failed", "source": None, "reason": off}
    assert runtime.missing_reason() == off
    assert run.commands == []
    assert not (tmp_path / "env").exists()


def test_prepare_turned_off_still_uses_a_hermes_python_with_aiortc(tmp_path, monkeypatch):
    monkeypatch.setenv("CONDUIT_WATCH_AUDIO_PREPARE", "off")
    runtime = _runtime(tmp_path, has=lambda name: True)
    assert runtime.prepare(start=lambda target: pytest.fail("prepare started"))["runtime"] == "ready"
    assert runtime.status()["source"] == "hermes"


def test_an_unknown_prepare_value_leaves_it_on_and_warns_once(monkeypatch, caplog):
    # Status polls read the switch too, so a typo warns once, not on every poll.
    monkeypatch.setenv("CONDUIT_WATCH_AUDIO_PREPARE", "maybe-not-a-value")
    monkeypatch.setattr(api.watch_audio, "_prepare_values_warned", set())
    with caplog.at_level("WARNING"):
        assert api.watch_audio._watch_audio_prepare_off() is False
        assert api.watch_audio._watch_audio_prepare_off() is False
    assert sum("CONDUIT_WATCH_AUDIO_PREPARE" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("value", ["", "on", "1"])
def test_prepare_left_on_makes_the_environment_as_before(tmp_path, monkeypatch, value):
    monkeypatch.setenv("CONDUIT_WATCH_AUDIO_PREPARE", value)
    runtime = _runtime(tmp_path)
    assert runtime.prepare(start=lambda target: target())["runtime"] == "ready"


def test_prepare_never_deletes_a_folder_it_did_not_make(tmp_path):
    env = tmp_path / "env"
    env.mkdir()
    (env / "notes.txt").write_text("keep me")
    status = _runtime(tmp_path).prepare(start=lambda target: target())
    assert status["runtime"] == "failed" and "isn't a Python environment" in status["reason"]
    assert (env / "notes.txt").read_text() == "keep me"


def test_the_status_route_reports_both_engines(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(api.watch_audio, "_watch_audio_runtime", _runtime(tmp_path))
    app = FastAPI()
    app.include_router(api.router, prefix="/p")
    body = TestClient(app).get("/p/watch-audio/status").json()
    assert body["version"] == 1
    assert body["engines"]["gpt_live"]["runtime"] == "missing"
    assert body["engines"]["grok"]["runtime"] == "ready"


# --- The grant's audio flag -------------------------------------------------------


def _pairing(tmp_path):
    path = tmp_path / "conduit-push.json"
    path.write_text(json.dumps({"credential": "install-1.gateway-1.secret", "installation_id": "install-1",
                                "gateway_id": "gateway-1", "relay_url": "https://relay.example"}), encoding="utf-8")
    return path


class GrantRelay:
    def __init__(self, audio_echo=True):
        self.requests = []
        self.audio_echo = audio_echo

    def __call__(self, url, method, credential, payload, timeout):
        self.requests.append((method, url, payload))
        if method == "POST":
            body = {"grant_id": "A" * 22, "expires_at": None}
            if self.audio_echo and payload.get("audio"):
                body["audio"] = True
            return 201, body
        return 204, {}


@pytest.fixture()
def fresh_grants(monkeypatch):
    monkeypatch.setattr(api.watch_tools, "_watch_grants", api.watch_tools._WatchGrants())


def test_an_audio_grant_carries_the_watch_side_url_and_engines(tmp_path, monkeypatch, fresh_grants):
    monkeypatch.setattr(api.watch_audio, "_watch_audio_runtime", _runtime(tmp_path, has=lambda name: True))
    relay = GrantRelay()
    started = []
    grant = api.watch_tools.open_watch_grant({"tools": ["web_search"], "audio": True}, profile=None, path=_pairing(tmp_path),
                                 relay=relay, start=lambda g: None, start_audio=started.append)
    assert relay.requests[0][2]["audio"] is True
    assert grant["audio"] == {"url": f"wss://relay.example/v1/watch-audio/{'A' * 22}/watch", "version": 1,
                              "billing": "subscription", "engines": ["gpt_live", "grok"]}
    [live] = api.watch_tools._watch_grants.all()
    assert started == [live] and live.audio.secret == api.watch_tools._unb64u(grant["key"])
    # Closing the grant stops its bridge.
    api.watch_tools._close_watch_grant_here(live)
    assert live.audio.stop_requested.is_set()


def test_gpt_live_is_left_out_until_its_runtime_is_ready(tmp_path, monkeypatch, fresh_grants):
    monkeypatch.setattr(api.watch_audio, "_watch_audio_runtime", _runtime(tmp_path))
    grant = api.watch_tools.open_watch_grant({"tools": ["web_search"], "audio": True}, profile=None, path=_pairing(tmp_path),
                                 relay=GrantRelay(), start=lambda g: None, start_audio=lambda g: None)
    assert grant["audio"]["engines"] == ["grok"]


def test_a_relay_without_watch_audio_refuses_the_grant_and_closes_it_there(tmp_path, monkeypatch, fresh_grants):
    relay = GrantRelay(audio_echo=False)
    closed = []
    monkeypatch.setattr(api.watch_tools, "_close_watch_grant_on_relay_later", lambda grant, relay: closed.append(grant.grant_id))
    with pytest.raises(api.core.TokenError) as raised:
        api.watch_tools.open_watch_grant({"tools": ["web_search"], "audio": True}, profile=None, path=_pairing(tmp_path),
                             relay=relay, start=lambda g: None, start_audio=lambda g: None)
    assert raised.value.status == 501 and "doesn't support Watch audio" in str(raised.value)
    assert closed == ["A" * 22]
    assert api.watch_tools._watch_grants.all() == []


def test_a_grant_without_audio_asks_the_relay_for_none(tmp_path, fresh_grants):
    relay = GrantRelay()
    grant = api.watch_tools.open_watch_grant({"tools": ["web_search"]}, profile=None, path=_pairing(tmp_path), relay=relay,
                                 start=lambda g: None)
    assert "audio" not in relay.requests[0][2] and "audio" not in grant


def test_audio_must_be_a_boolean(tmp_path, fresh_grants):
    with pytest.raises(api.core.TokenError) as raised:
        api.watch_tools.open_watch_grant({"tools": ["web_search"], "audio": "yes"}, profile=None, path=_pairing(tmp_path),
                             relay=GrantRelay(), start=lambda g: None)
    assert raised.value.status == 400


def test_a_bridge_that_cannot_start_closes_the_grant(tmp_path, monkeypatch, fresh_grants):
    closed = []
    monkeypatch.setattr(api.watch_tools, "_close_watch_grant_on_relay_later", lambda grant, relay: closed.append(grant.grant_id))

    def no_thread(grant):
        raise RuntimeError("can't start new thread")

    with pytest.raises(api.core.TokenError) as raised:
        api.watch_tools.open_watch_grant({"tools": ["web_search"], "audio": True}, profile=None, path=_pairing(tmp_path),
                             relay=GrantRelay(), start=lambda g: None, start_audio=no_thread)
    assert raised.value.status == 503
    assert closed == ["A" * 22] and api.watch_tools._watch_grants.all() == []


# --- The bridge, with a stand-in relay socket --------------------------------------


class FakeSocket:
    """The relay as the bridge sees it: what arrives, and what it sent."""

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.close_code = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def send(self, message):
        self.sent.append(message)

    async def close(self):
        self.incoming.put_nowait(None)


class EchoSession(api.watch_audio._WatchAudioSession):
    """An engine that echoes audio and events and ends when asked."""

    engine = "grok"

    async def run(self):
        await self.bridge.control(self.stream, {"type": "started", "engine": self.engine})
        await self.stopping.wait()

    async def audio(self, pcm):
        await self.send(api.watch_audio.WATCH_AUDIO_AUDIO, pcm[::-1])

    async def event(self, data):
        await self.send(api.watch_audio.WATCH_AUDIO_EVENT, data)


class FailingSession(api.watch_audio._WatchAudioSession):
    engine = "gpt_live"

    async def run(self):
        raise api.watch_audio.WatchAudioFailure("unavailable", api.watch_audio.WATCH_AUDIO_NEEDS_RUNTIME)


class Watch:
    """The Watch's side of one stream, sealing as Conduit does."""

    def __init__(self, sid=None):
        self.sid = sid or os.urandom(16)
        keys = api.watch_audio.watch_audio_keys(SECRET, self.sid)
        self.up, self.down = keys[UP], keys[DOWN]
        self.counter = 0
        self.received = -1

    def hello(self, version=1):
        return bytes([4]) + self.sid + bytes([version])

    def seal(self, kind, plain):
        message = api.watch_audio.seal_watch_audio(self.up, UP, GRANT_ID, self.sid, kind, self.counter, plain)
        self.counter += 1
        return message

    def control(self, payload):
        return self.seal(3, json.dumps(payload).encode())

    def open(self, message):
        kind, counter, plain = api.watch_audio.open_watch_audio(self.down, DOWN, GRANT_ID, self.sid, message)
        assert counter > self.received
        self.received = counter
        return kind, json.loads(plain) if kind == 3 else plain


@pytest.fixture(autouse=True)
def _fresh_presence_holders(monkeypatch):
    """Each test starts with no bridge holding anyone's call presence."""
    monkeypatch.setattr(api.watch_audio, "_watch_presence_holders", {})


def _bridge(sessions=None, slots=None):
    grant = types.SimpleNamespace(grant_id=GRANT_ID, profile=None, relay_url="https://relay.example",
                                  credential="c", expires_at=time.monotonic() + 600, closed=types.SimpleNamespace(is_set=lambda: False))
    bridge = api.watch_audio._WatchAudioBridge(grant, SECRET, slots=slots or api.watch_audio._WatchAudioSlots(4))
    return bridge


@pytest.mark.parametrize("lives", [0.0, 6.0])
def test_a_host_socket_dropped_at_once_reconnects_with_backoff(lives):
    clock = {"now": 0.0}
    bridge = _bridge()
    bridge.clock = lambda: clock["now"]
    bridge.grant.expires_at = 1000.0
    delays = []

    class DroppedSocket(FakeSocket):
        async def __anext__(self):
            clock["now"] += lives  # how long the relay kept it
            raise StopAsyncIteration

    async def connect(url, credential):
        return DroppedSocket()

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 4:
            bridge.stop_requested.set()

    bridge.connect = connect
    bridge._sleep = sleep
    _run(bridge._main())
    assert delays == ([1.0, 2.0, 4.0, 8.0] if lives == 0.0 else [0.5, 0.5, 0.5, 0.5])


async def _attach(bridge):
    socket = FakeSocket()
    bridge.loop = asyncio.get_running_loop()
    bridge.wake = asyncio.Event()
    bridge.send_lock = asyncio.Lock()
    bridge.socket = socket
    return socket


async def _until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


def test_a_watch_stream_starts_echoes_and_ends(monkeypatch):
    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", EchoSession)

    async def scenario():
        bridge = _bridge()
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(bytes([0, 1]))
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        await _until(lambda: len(socket.sent) == 1)
        assert watch.open(socket.sent[0]) == (3, {"type": "started", "engine": "grok"})
        await bridge._handle(watch.seal(1, b"\x01\x02"))
        await bridge._handle(watch.seal(2, b'{"type":"x"}'))
        await _until(lambda: len(socket.sent) == 3)
        assert watch.open(socket.sent[1]) == (1, b"\x02\x01")
        assert watch.open(socket.sent[2]) == (2, b'{"type":"x"}')
        await bridge._handle(watch.control({"type": "end"}))
        await _until(lambda: len(socket.sent) == 4)
        assert watch.open(socket.sent[3]) == (3, {"type": "ended", "engine": "grok", "reason": "ended"})
        assert bridge.session is None and bridge.slots.used == 0

    _run(scenario())


def test_a_watch_call_holds_the_users_call_presence_until_they_hang_up(monkeypatch):
    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", EchoSession)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_PRESENCE_RENEW_S", 0.02)

    async def scenario():
        held = []
        bridge = _bridge()
        bridge.grant.profile = "work"

        async def presence(profile, hold_s):
            held.append((profile, hold_s))
        bridge.presence = presence
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        await _until(lambda: len(held) >= 3)
        assert set(held) == {("work", api.watch_audio.WATCH_AUDIO_PRESENCE_S)}, "renewed while the call runs"
        # The Watch dropping keeps it, for the rejoin.
        await bridge._handle(bytes([0, 2]))
        assert ("work", 0) not in held and bridge.presence_held
        rejoined = Watch()
        await bridge._handle(rejoined.hello())
        await bridge._handle(rejoined.control({"type": "start", "engine": "grok"}))
        await _until(lambda: bridge.session is not None)
        held.clear()
        await bridge._handle(rejoined.control({"type": "end"}))
        await _until(lambda: ("work", 0) in held)
        assert held[-1] == ("work", 0) and not bridge.presence_held, "hung up: let go"
        await asyncio.sleep(0.06)
        assert held[-1] == ("work", 0), "no renewal after the call"
        assert len(socket.sent) >= 2

    _run(scenario())


def test_the_grants_end_lets_go_of_a_presence_a_dropped_call_kept():
    async def scenario():
        held = []
        bridge = _bridge()

        async def presence(profile, hold_s):
            held.append(hold_s)
        bridge.presence = presence
        bridge.stop_requested.set()
        await bridge._main()
        assert held == [], "never held: nothing to let go"
        bridge.presence_held = True
        await bridge._main()
        assert held == [0]

    _run(scenario())


def test_a_presence_that_cant_be_set_never_stops_the_call(monkeypatch):
    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", EchoSession)

    async def scenario():
        bridge = _bridge()
        tried = []

        async def presence(profile, hold_s):
            tried.append(hold_s)
            raise OSError("disk")
        bridge.presence = presence
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        await _until(lambda: len(socket.sent) == 1 and tried)
        assert watch.open(socket.sent[0]) == (3, {"type": "started", "engine": "grok"})
        await bridge._handle(watch.control({"type": "end"}))
        await _until(lambda: len(socket.sent) == 2)
        # Claimed before its first write, so the hang-up still lets go.
        assert not bridge.presence_held and tried == [api.watch_audio.WATCH_AUDIO_PRESENCE_S, 0]

    _run(scenario())


def test_a_failed_watch_session_lets_go_of_the_presence(monkeypatch):
    class FailingGrok(EchoSession):
        async def run(self):
            raise api.watch_audio.WatchAudioFailure("failed", "no runtime")

    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", FailingGrok)

    async def scenario():
        held = []
        bridge = _bridge()

        async def presence(profile, hold_s):
            await asyncio.sleep(0)
            held.append(hold_s)
        bridge.presence = presence
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        await _until(lambda: bridge.session is None and 0 in held)
        assert held[-1] == 0 and not bridge.presence_held, "a failed session is over: let go"
        await asyncio.sleep(0.05)
        assert held[-1] == 0, "nothing written after the release"

    _run(scenario())


def test_one_watch_calls_end_keeps_another_calls_presence(monkeypatch):
    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", EchoSession)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_PRESENCE_RENEW_S", 0.02)
    async def scenario():
        held = []

        async def presence(profile, hold_s):
            held.append((profile, hold_s))
        bridges = []
        for _ in range(2):
            bridge = _bridge()
            bridge.grant.profile = "work"
            bridge.presence = presence
            socket = await _attach(bridge)
            watch = Watch()
            await bridge._handle(watch.hello())
            await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
            await _until(lambda: bridge.session is not None)
            bridges.append((bridge, watch))
        first, first_watch = bridges[0]
        await first._handle(first_watch.control({"type": "end"}))
        await _until(lambda: first.session is None and not first.presence_held)
        assert ("work", 0) not in held, "the other Watch call still holds it"
        second, second_watch = bridges[1]
        await second._handle(second_watch.control({"type": "end"}))
        await _until(lambda: ("work", 0) in held)
        assert held[-1] == ("work", 0)

    _run(scenario())


def test_a_provider_drop_keeps_the_presence_for_the_next_start(monkeypatch):
    class DroppedGrok(EchoSession):
        async def run(self):
            await self.bridge.control(self.stream, {"type": "started", "engine": self.engine})
            self.reason = "The connection to xAI was lost"

    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", DroppedGrok)

    async def scenario():
        held = []
        bridge = _bridge()

        async def presence(profile, hold_s):
            held.append(hold_s)
        bridge.presence = presence
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        await _until(lambda: bridge.session is None and len(socket.sent) == 2)
        assert 0 not in held and bridge.presence_held, "the Watch may start again: kept"
        # The user hangs up with nothing running: let go.
        await bridge._handle(watch.control({"type": "end"}))
        await _until(lambda: 0 in held)
        assert not bridge.presence_held

    _run(scenario())


def test_an_unreachable_provider_keeps_the_presence_and_a_failure_lets_go(monkeypatch):
    async def scenario(code):
        class FailingCode(EchoSession):
            async def run(self):
                # Mid-call: the hold is written before the provider fails.
                await self.bridge.control(self.stream, {"type": "started", "engine": self.engine})
                await _until(lambda: held)
                raise api.watch_audio.WatchAudioFailure(code, "no")

        monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", FailingCode)
        # Each call alone: a kept hold from the call before would hold on.
        monkeypatch.setattr(api.watch_audio, "_watch_presence_holders", {})
        held = []
        bridge = _bridge()

        async def presence(profile, hold_s):
            held.append(hold_s)
        bridge.presence = presence
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        await _until(lambda: bridge.session is None and len(socket.sent) == 3)
        assert held[0] == api.watch_audio.WATCH_AUDIO_PRESENCE_S
        return held, bridge

    for code in ("unreachable", "rate_limited"):
        held, bridge = _run(scenario(code))
        assert 0 not in held and bridge.presence_held, code
    for code in ("unavailable", "failed", "busy", "refused"):
        held, bridge = _run(scenario(code))
        assert held[-1] == 0 and not bridge.presence_held, code


def test_a_write_slower_than_the_wait_is_undone_after_the_release(monkeypatch):
    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", EchoSession)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_STOP_TIMEOUT_S", 0.01)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_PRESENCE_RENEW_S", 0.02)

    async def scenario():
        held = []
        slow = asyncio.Event()
        bridge = _bridge()

        async def presence(profile, hold_s):
            if hold_s and slow.is_set():
                await asyncio.sleep(0.1)
            held.append(hold_s)
        bridge.presence = presence
        await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        await _until(lambda: len(held) >= 1)
        slow.set()
        await asyncio.sleep(0.03)  # a renewal is now in flight
        await bridge._handle(watch.control({"type": "end"}))
        await _until(lambda: bridge.session is None and 0 in held)
        await asyncio.sleep(0.2)
        assert held[-1] == 0 and held.count(0) == 2, "released, then the late write undone"
        assert bridge.slots.used == 0

    _run(scenario())


def test_a_newer_session_on_the_stream_gets_no_ended_for_the_one_before(monkeypatch):
    class Replaced(EchoSession):
        async def run(self):
            # A newer session took this stream before this one's cleanup.
            self.bridge.session = types.SimpleNamespace(stream=self.stream)
            self.reason = "restarted"

    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", Replaced)

    async def scenario():
        bridge = _bridge()

        async def presence(profile, hold_s):
            pass
        bridge.presence = presence
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        task = bridge.session_task
        await asyncio.gather(task, return_exceptions=True)
        assert socket.sent == [], "no ended for the replaced session"
        assert bridge.presence_held, "the newer session keeps the presence"

    _run(scenario())


def test_the_host_sets_presence_only_for_a_paired_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_load_pairing_state", lambda path: None)
    api.watch_audio._watch_call_presence_now(90)
    assert not (tmp_path / "conduit-calls.json").exists()
    monkeypatch.setattr(api.core, "_load_pairing_state", lambda path: {"credential": "x"})
    api.watch_audio._claim_watch_presence(None, object())
    api.watch_audio._watch_call_presence_now(90)
    store = api.hermes_calls._calls_store().CallStore(tmp_path)
    assert store.in_call() is True


def test_a_release_never_clears_a_presence_another_watch_call_claimed(tmp_path, monkeypatch):
    monkeypatch.setattr(api.core, "_calls_home", lambda: tmp_path)
    monkeypatch.setattr(api.core, "_load_pairing_state", lambda path: {"credential": "x"})
    store = api.hermes_calls._calls_store().CallStore(tmp_path)
    api.watch_audio._watch_call_presence_now(90, "work")
    assert store.in_call() is False, "a renewal nobody claims (it landed after the release) writes nothing"
    # Another bridge claimed it after this release was decided.
    api.watch_audio._claim_watch_presence("work", object())
    api.watch_audio._watch_call_presence_now(90, "work")
    api.watch_audio._watch_call_presence_now(0, "work")
    assert store.in_call() is True
    monkeypatch.setattr(api.watch_audio, "_watch_presence_holders", {})
    api.watch_audio._watch_call_presence_now(0, "work")
    assert store.in_call() is False


def test_a_refused_rejoin_after_a_drop_lets_go_of_the_presence():
    async def scenario():
        held = []
        bridge = _bridge()

        async def presence(profile, hold_s):
            held.append(hold_s)
        bridge.presence = presence
        bridge.presence_held = True
        await bridge._end_session("watch_rejoined")
        assert held == [] and bridge.presence_held, "a rejoin keeps it"
        await bridge._end_session("refused")
        assert held == [0] and not bridge.presence_held

    _run(scenario())


def test_the_grants_end_waits_for_a_write_in_flight_before_letting_go():
    async def scenario():
        held = []
        bridge = _bridge()

        async def presence(profile, hold_s):
            held.append(hold_s)

        async def slow_renewal():
            await asyncio.sleep(0.05)
            held.append(api.watch_audio.WATCH_AUDIO_PRESENCE_S)
        bridge.presence = presence
        bridge.presence_held = True
        bridge.stop_requested.set()
        task = asyncio.ensure_future(slow_renewal())
        bridge.holders.add(task)
        task.add_done_callback(bridge.holders.discard)
        await bridge._main()
        assert held == [api.watch_audio.WATCH_AUDIO_PRESENCE_S, 0], "the release lands last"

    _run(scenario())


def test_the_watch_leaving_ends_the_session_without_writing_to_its_stream(monkeypatch):
    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", EchoSession)

    async def scenario():
        bridge = _bridge()
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        await _until(lambda: len(socket.sent) == 1)
        await bridge._handle(bytes([0, 2]))
        assert bridge.session is None and bridge.stream is None and bridge.slots.used == 0
        await asyncio.sleep(0.05)
        assert len(socket.sent) == 1
        # Audio from the old stream goes nowhere.
        await bridge._handle(watch.seal(1, b"\x01\x02"))
        assert len(socket.sent) == 1

    _run(scenario())


def test_a_stream_id_is_taken_once(monkeypatch):
    async def scenario():
        bridge = _bridge()
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        first = bridge.stream
        await bridge._handle(bytes([0, 1]))
        await bridge._handle(watch.hello())
        assert bridge.stream is None and first is not None
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        assert socket.sent == []

    _run(scenario())


def test_replayed_and_forged_messages_are_ignored(monkeypatch):
    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "grok", EchoSession)

    async def scenario():
        bridge = _bridge()
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        start = watch.control({"type": "start", "engine": "grok"})
        await bridge._handle(start)
        await _until(lambda: len(socket.sent) == 1)
        await bridge._handle(start)  # replayed: no second start
        forged = bytearray(watch.seal(1, b"\x01\x02"))
        forged[-1] ^= 1
        await bridge._handle(bytes(forged))
        await asyncio.sleep(0.05)
        assert len(socket.sent) == 1 and bridge.rejected == 2
        await bridge._end_session("test")

    _run(scenario())


def test_an_unknown_engine_a_full_host_and_a_failing_engine_each_say_why(monkeypatch):
    monkeypatch.setitem(api.watch_local_live._WATCH_AUDIO_SESSIONS, "gpt_live", FailingSession)

    async def scenario():
        slots = api.watch_audio._WatchAudioSlots(0)
        bridge = _bridge(slots=slots)
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "gemini"}))
        await bridge._handle(watch.control({"type": "start", "engine": "grok"}))
        slots.limit = 1
        await bridge._handle(watch.control({"type": "start", "engine": "gpt_live"}))
        await _until(lambda: len(socket.sent) == 4)
        replies = [watch.open(message)[1] for message in socket.sent]
        assert [reply.get("code") for reply in replies] == ["bad_request", "busy", "unavailable", None]
        assert replies[3] == {"type": "ended", "engine": "gpt_live", "reason": "error"}
        assert slots.used == 0

    _run(scenario())


@pytest.mark.parametrize("state", ["failed", "stale"])
def test_a_gpt_live_start_without_its_runtime_says_why(tmp_path, state):
    if state == "failed":
        runtime = _runtime(tmp_path, run=FakeRun(fail=("-m venv",)))
        runtime.prepare(start=lambda target: target())
    else:
        runtime = _runtime(tmp_path)
        runtime.prepare(start=lambda target: target())
        (tmp_path / "env" / "conduit-watch-audio.json").write_text('{"requirement": "aiortc==1.14.0"}')

    async def scenario():
        bridge = _bridge()
        bridge.runtime = runtime
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello())
        await bridge._handle(watch.control({"type": "start", "engine": "gpt_live"}))
        await _until(lambda: len(socket.sent) == 2)
        return [watch.open(message)[1] for message in socket.sent]

    error, ended = _run(scenario())
    assert error["type"] == "error" and error["code"] == "unavailable"
    if state == "failed":
        assert "ensurepip is not available" in error["message"]
    else:
        assert error["message"] == api.watch_audio.WATCH_AUDIO_STALE_RUNTIME
    assert ended == {"type": "ended", "engine": "gpt_live", "reason": "error"}


def test_a_watch_on_another_version_is_told_so(monkeypatch):
    async def scenario():
        bridge = _bridge()
        socket = await _attach(bridge)
        watch = Watch()
        await bridge._handle(watch.hello(version=2))
        assert bridge.stream is None
        kind, reply = watch.open(socket.sent[0])
        assert (kind, reply["code"]) == (3, "version")

    _run(scenario())


def test_the_watch_url_is_the_relay_over_websocket():
    assert api.watch_audio._watch_audio_ws_url("https://push.example", "A" * 22, "watch") == \
        f"wss://push.example/v1/watch-audio/{'A' * 22}/watch"
    assert api.watch_audio._watch_audio_ws_url("http://127.0.0.1:9000", "A" * 22, "host") == \
        f"ws://127.0.0.1:9000/v1/watch-audio/{'A' * 22}/host"


@pytest.mark.parametrize("config", [b"not json", b'{"input_rate": "fast"}', b'{"input_rate": 1e999}',
                                    b'{"input_rate": 0}', b'{"output_rate": 96000}', b'{"stun": "stun:x"}', b"[]"])
def test_the_helper_refuses_an_unusable_config_in_one_line(config):
    pytest.importorskip("aiortc")
    import struct
    import subprocess
    import sys

    helper = pathlib.Path(api.__file__).with_name("watch_audio_helper.py")
    done = subprocess.run([sys.executable, str(helper)], input=b"C" + struct.pack(">I", len(config)) + config,
                          capture_output=True, timeout=60)
    assert done.returncode == 2
    assert done.stderr.decode().strip() == "config isn't usable"


def _load_helper():
    spec = importlib.util.spec_from_file_location("conduit_watch_audio_helper", ROOT / "dashboard" / "watch_audio_helper.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = _load_helper()


class _StalledStdout:
    """A pipe the plugin isn't reading: writes block until ``release``."""

    def __init__(self):
        import threading
        self.open = threading.Event()
        self.written = bytearray()

    def write(self, data):
        self.open.wait()
        self.written += data

    def flush(self):
        pass

    def frames(self):
        import struct
        data, frames = bytes(self.written), []
        while data:
            length = struct.unpack(">I", data[1:5])[0]
            frames.append((data[:1].decode(), data[5:5 + length]))
            data = data[5 + length:]
        return frames


def test_the_helpers_writer_drops_old_model_audio_but_never_other_frames():
    stdout = _StalledStdout()
    broken = []
    writer = helper.FrameWriter(stdout, max_audio_bytes=3 * 100, on_broken=lambda: broken.append(True))
    started = time.monotonic()
    writer.send("O", b"offer")
    writer.send("R")
    for index in range(10):
        writer.send("p", bytes([index]) * 100)
        if index == 4:
            writer.send("e", b'{"type":"response.done"}')
    # Queued, never written from the caller's thread: a stalled plugin can't block it.
    assert time.monotonic() - started < 1
    writer.send("X", b'{"reason":"closed"}')
    stdout.open.set()
    assert writer.close(5)
    frames = stdout.frames()
    # The first frame may already have been taken by the writer thread when the pipe stalled.
    assert [kind for kind, _ in frames if kind != "p"] == ["O", "R", "e", "X"]
    audio = [payload[0] for kind, payload in frames if kind == "p"]
    assert audio == [7, 8, 9]
    assert broken == []


def test_the_helpers_writer_gives_up_on_a_broken_pipe_or_a_plugin_that_stopped_reading(monkeypatch):
    class Closed:
        def write(self, data):
            raise BrokenPipeError

        def flush(self):
            pass

    broken = []
    writer = helper.FrameWriter(Closed(), max_audio_bytes=100, on_broken=lambda: broken.append(True))
    writer.send("O", b"offer")
    assert writer.close(5)
    writer.send("e", b"later")
    assert broken == [True]

    monkeypatch.setattr(helper, "MAX_PENDING_OTHER_BYTES", 1000)
    stdout = _StalledStdout()
    broken = []
    writer = helper.FrameWriter(stdout, max_audio_bytes=100, on_broken=lambda: broken.append(True))
    for _ in range(20):
        writer.send("e", b"x" * 100)
    assert broken == [True]
    stdout.open.set()
    assert writer.close(5)
    assert len(stdout.frames()) <= 1


@pytest.mark.parametrize("drained", [True, False], ids=["read", "stalled"])
def test_the_helpers_webrtc_loop_keeps_running_while_the_plugin_stops_reading(drained):
    pytest.importorskip("aiortc")
    import struct
    import subprocess
    import sys
    from aiortc import RTCPeerConnection, RTCSessionDescription
    from aiortc.mediastreams import AudioStreamTrack

    def frame(kind, payload=b""):
        return kind.encode() + struct.pack(">I", len(payload)) + payload

    async def call():
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(ROOT / "dashboard" / "watch_audio_helper.py"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            # A small read buffer, so this side stops taking from the pipe almost at once.
            limit=4096)
        try:
            process.stdin.write(frame("C", b'{"input_rate": 16000, "output_rate": 24000, "stun": []}'))
            header = await asyncio.wait_for(process.stdout.readexactly(5), 30)
            assert header[:1] == b"O"
            offer = (await process.stdout.readexactly(struct.unpack(">I", header[1:])[0])).decode()
            # Stands in for GPT-Live: its audio keeps the helper writing model audio.
            remote = RTCPeerConnection()
            received = asyncio.Event()

            @remote.on("datachannel")
            def _channel(channel):
                @channel.on("message")
                def _message(text):
                    if text == "after the stall":
                        received.set()

            remote.addTrack(AudioStreamTrack())
            await remote.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
            await remote.setLocalDescription(await remote.createAnswer())
            process.stdin.write(frame("A", remote.localDescription.sdp.encode()))
            if drained:
                async def sink():
                    while await process.stdout.read(65536):
                        pass
                asyncio.ensure_future(sink())
            # Unread, the pipe fills with about 1.3 s of model audio.
            await asyncio.sleep(4)
            process.stdin.write(frame("E", b"after the stall"))
            await asyncio.wait_for(received.wait(), 8)
            # And a quit still ends the helper while nothing reads its stdout
            # (wait() would also wait for the unread pipe to close).
            process.stdin.write(frame("Q"))
            deadline = time.monotonic() + 15
            while process.returncode is None:
                assert time.monotonic() < deadline, "the helper didn't quit"
                await asyncio.sleep(0.1)
            while await process.stdout.read(65536):
                pass
            await process.wait()
            await remote.close()
        finally:
            if process.returncode is None:
                process.kill()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(call())
    finally:
        loop.close()


def test_a_current_environment_missing_its_python_is_not_called_out_of_date(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.prepare(start=lambda target: target())
    (tmp_path / "env" / "bin" / "python").unlink()
    assert runtime.python() is None
    assert runtime.missing_reason() == api.watch_audio.WATCH_AUDIO_NEEDS_RUNTIME


def test_a_gpt_live_start_on_the_ga_endpoint_tells_the_watch():
    # Conduit issue 2236: the Watch speaks the GA events and appends the briefing itself.
    answer = {"voice": "cove", "briefing_applied": False, "greeting_applied": False}
    started = api.watch_audio._gpt_live_started("gpt_live", {**answer, "events": "ga"})
    assert started == {"type": "started", "engine": "gpt_live", "voice": "cove", "input_rate": 16_000,
                       "output_rate": 24_000, "briefing_applied": False, "greeting_applied": False, "events": "ga"}
    assert "events" not in api.watch_audio._gpt_live_started("gpt_live", answer)
    assert "events" not in api.watch_audio._gpt_live_started("gpt_live", {**answer, "events": "other"})


def test_a_gpt_live_start_hands_the_watch_what_it_must_send_after_the_start():
    # Conduit issue 4846: the profile's voice instructions reach the Watch's call,
    # unseeded (GA) or in the rest of a briefing too long to seed.
    answer = {"voice": "cove", "briefing_applied": False, "greeting_applied": False,
              "voice_instructions": "<voice_instructions>\nX\n</voice_instructions>"}
    started = api.watch_audio._gpt_live_started("gpt_live", {**answer, "events": "ga"})
    assert started["voice_instructions"] == answer["voice_instructions"]
    assert "briefing_rest" not in started
    seeded = {"voice": "cove", "briefing_applied": True, "greeting_applied": False, "briefing_rest": "[rest]"}
    assert api.watch_audio._gpt_live_started("gpt_live", seeded)["briefing_rest"] == "[rest]"
    assert "voice_instructions" not in api.watch_audio._gpt_live_started("gpt_live", seeded)
    assert "briefing_rest" not in api.watch_audio._gpt_live_started("gpt_live", {**seeded, "briefing_rest": ""})


def test_a_long_briefing_rest_keeps_the_started_control_small_enough_to_seal():
    # A control too large to seal never reaches the Watch, and the call never starts.
    rest = "人" * 40_000 + "\n<voice_instructions>\nX\n</voice_instructions>\nLanguage: en"
    started = api.watch_audio._gpt_live_started(
        "gpt_live", {"voice": "cove", "briefing_applied": True, "greeting_applied": False, "briefing_rest": rest})
    plain = json.dumps(started, separators=(",", ":")).encode("utf-8")
    assert len(plain) <= api.watch_audio.WATCH_AUDIO_MAX_PLAIN_BYTES
    assert started["briefing_rest"].startswith("[…]\n")
    assert started["briefing_rest"].endswith("</voice_instructions>\nLanguage: en")


def test_a_gpt_live_session_on_the_ga_endpoint_sends_the_watch_the_ga_marker():
    sent = []

    class Bridge:
        async def control(self, stream, message):
            sent.append((stream, message))

    session = api.watch_audio._GptLiveWatchSession.__new__(api.watch_audio._GptLiveWatchSession)
    session.bridge, session.stream, session.held = Bridge(), 7, []
    session.answer = {"voice": "cove", "briefing_applied": False, "greeting_applied": False, "events": "ga"}
    asyncio.run(session._started(None))
    assert sent == [(7, api.watch_audio._gpt_live_started("gpt_live", session.answer))]
    assert sent[0][1]["events"] == "ga" and session.live


def test_a_gpt_live_call_that_never_connects_names_the_chosen_voice():
    # Conduit issue 2388: Codex answers the offer for a voice the ChatGPT plan doesn't offer,
    # then never connects the call.
    session = api.watch_audio._GptLiveWatchSession.__new__(api.watch_audio._GptLiveWatchSession)
    session.bridge = types.SimpleNamespace(billing="subscription")
    session.request = {"voice": "haetsal"}
    failure = session._unreachable()
    assert failure.code == "unreachable"
    assert str(failure) == ("GPT-Live's audio connection didn't come up from the Hermes host. If your ChatGPT plan "
                            "doesn't offer the voice Haetsal, pick another in GPT-Live's settings")
    for request in ({}, {"voice": None}, {"voice": ""}, {"voice": "not a voice!"}):
        session.request = request
        assert str(session._unreachable()) == "GPT-Live's audio connection didn't come up from the Hermes host"


def test_a_provider_or_helper_frame_too_deep_to_parse_is_dropped_and_the_session_goes_on():
    # notifier 910 (#907 leftovers): the Grok session's provider reader and
    # the GPT-Live helper's exit frame drop a frame nested past the parser's
    # depth (notifier 903) instead of ending the relay on it.
    deep = '{"type":"session.updated","x":' + "[" * 100000 + "]" * 100000 + "}"

    class Pacer:
        def __init__(self):
            self.pcm, self.events = [], []

        def audio(self, pcm):
            self.pcm.append(pcm)

        def event(self, message):
            self.events.append(message)

        def interrupt(self):
            pass

    async def provider():
        for message in [deep, json.dumps({"type": "response.audio.delta", "delta": "AQA="})]:
            yield message

    grok = object.__new__(api.watch_audio._GrokWatchSession)
    grok.owed_since = 1.0
    pacer = Pacer()
    asyncio.run(grok._read(provider(), pacer))
    assert pacer.pcm == [b"\1\0"], "the frame after the deep one still plays"
    assert pacer.events == []

    async def helper_exit():
        stdout = asyncio.StreamReader()
        payload = ('{"reason":' + "[" * 100000 + "]" * 100000 + "}").encode()
        stdout.feed_data(b"X" + len(payload).to_bytes(4, "big") + payload)
        stdout.feed_eof()
        helper = object.__new__(api.watch_audio._GptLiveHelper)
        helper.process = types.SimpleNamespace(stdout=stdout)
        helper.reason = None
        helper.ended = asyncio.Event()
        helper.offer = asyncio.get_running_loop().create_future()
        await helper._read()
        return helper

    helper = asyncio.run(helper_exit())
    assert helper.ended.is_set() and helper.reason == "GPT-Live ended the call"


def test_a_relay_that_redirects_elsewhere_ends_the_bridge():
    # The bearer isn't sent after a redirect to another origin, and asking
    # the same relay again gets the same redirect (notifier issue 1392).
    bridge = _bridge()
    calls = []

    async def connect(url, credential):
        calls.append(url)
        raise api.watch_audio.WatchAudioRelayRefused(302)

    async def sleep(delay):
        raise AssertionError("retried after a redirect")

    bridge.connect = connect
    bridge._sleep = sleep
    asyncio.run(bridge._bridge())
    assert len(calls) == 1


def test_proxy_unavailable_ends_the_watch_audio_bridge_without_retrying():
    bridge = _bridge()
    calls = []

    async def connect(url, credential):
        calls.append(url)
        raise api.core.ProxyUnavailableError("CONDUIT_PUSH_PROXY requires websockets 15")

    async def sleep(delay):
        raise AssertionError("retried after ProxyUnavailableError")

    bridge.connect = connect
    bridge._sleep = sleep
    asyncio.run(bridge._bridge())
    assert len(calls) == 1


def test_watch_grok_and_local_live_report_proxy_unavailable(monkeypatch):
    async def broken_xai(url, headers):
        raise api.core.ProxyUnavailableError("CONDUIT_PUSH_PROXY requires websockets 15")

    monkeypatch.setattr(api.grok_live, "_grok_live_socket_setup", lambda profile: ("tok", "api", "grok-voice"))
    monkeypatch.setattr(api.grok_live, "grok_live_model_voice", lambda: ("grok-voice", "Ara"))
    monkeypatch.setattr(api.grok_live, "_connect_xai", broken_xai)
    session = api.watch_audio._GrokWatchSession(_bridge(), "s1", "default")
    with pytest.raises(api.watch_audio.WatchAudioFailure) as exc:
        asyncio.run(session.run())
    assert exc.value.code == "refused" and "CONDUIT_PUSH_PROXY" in str(exc.value)

    async def broken_speech(url, headers):
        raise api.core.ProxyUnavailableError("CONDUIT_PUSH_PROXY requires websockets 15")

    monkeypatch.setattr(api.speech_server, "_connect_speech_server", broken_speech)
    local = api.watch_local_live._LocalLiveWatchSession(_bridge(), "s2", {"profile": "default"})
    with pytest.raises(api.watch_audio.WatchAudioFailure) as local_exc:
        asyncio.run(local._dial("wss://speech.example.test/realtime", ""))
    assert local_exc.value.code == "refused" and "CONDUIT_PUSH_PROXY" in str(local_exc.value)


# --- GPT-Live on Nous credits ---------------------------------------------------


@pytest.mark.parametrize("asked, billing, limit_s", [
    ({}, "subscription", 0), ({"audio_billing": "nous", "audio_limit_minutes": 20}, "nous", 1200),
    ({"audio_billing": "nous"}, "nous", 0), ({"audio_limit_minutes": 20}, "subscription", 0)])
def test_the_grant_names_who_pays_for_the_watch_call(tmp_path, fresh_grants, asked, billing, limit_s):
    grant = api.watch_tools.open_watch_grant({"tools": ["web_search"], "audio": True, **asked}, profile=None,
                                             path=_pairing(tmp_path), relay=GrantRelay(), start=lambda g: None,
                                             start_audio=lambda g: None)
    [live] = api.watch_tools._watch_grants.all()
    assert grant["audio"]["billing"] == live.audio.billing == billing and live.audio.limit_s == limit_s


@pytest.mark.parametrize("asked", [{"audio_billing": "api"}, {"audio_billing": 1}, {"audio_limit_minutes": -1},
                                   {"audio_limit_minutes": True}, {"audio_limit_minutes": 100_000}])
def test_a_grant_refuses_a_billing_or_limit_it_does_not_know(tmp_path, fresh_grants, asked):
    relay = GrantRelay()
    with pytest.raises(api.core.TokenError) as raised:
        api.watch_tools.open_watch_grant({"tools": ["web_search"], "audio": True, **asked}, profile=None,
                                         path=_pairing(tmp_path), relay=relay, start=lambda g: None)
    assert raised.value.status == 400 and relay.requests == []


def test_a_nous_start_tells_the_watch_who_pays_and_which_events_it_speaks():
    answer = {"auth": "nous", "voice": "cedar", "briefing_applied": True, "greeting_applied": False}
    started = api.watch_audio._gpt_live_started("gpt_live", answer)
    assert (started["billing"], started["events"], started["briefing_applied"]) == ("nous", "ga", True)
    assert "billing" not in api.watch_audio._gpt_live_started("gpt_live", {**answer, "auth": "subscription"})


class LiveHelper:
    """A WebRTC helper that connects at once."""

    made: list = []

    def __init__(self, session):
        self.writes, self.closed, self.reason = [], False, None
        self.offer = asyncio.get_running_loop().create_future()
        self.connected, self.ended = asyncio.Event(), asyncio.Event()
        LiveHelper.made.append(self)

    async def start(self, runtime, stun):
        self.offer.set_result("v=0 offer")

    async def write(self, kind, payload):
        self.writes.append((kind, payload))
        if kind == "A":
            self.connected.set()

    async def close(self):
        self.closed = True


@pytest.fixture()
def watch_gpt(monkeypatch):
    """GPT-Live Watch sessions with the provider and WebRTC stood in for."""
    state = types.SimpleNamespace(asked=[], released=[], unused=[], auth="nous", during=lambda: None)

    def create(offer, history, **kwargs):
        state.asked.append(kwargs)
        release = {"release_id": f"olg_{len(state.asked)}"} if state.auth == "nous" else {}
        return {"auth": state.auth, "transport": {"sdp": "v=0 answer"}, "voice": "cedar", "briefing_applied": True, **release}

    LiveHelper.made = []
    monkeypatch.setattr(api.gpt_live, "create_gpt_live_session", create)

    def release(rid, home, unused=False):
        state.released.append(rid)
        state.unused.append(unused)

    monkeypatch.setattr(api.gpt_live, "release_nous_session_later", release)
    monkeypatch.setattr(api.watch_audio, "_GptLiveHelper", LiveHelper)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_GOODBYE_S", 0.01)

    async def scoped(profile, fn, executor=None):
        return fn()

    monkeypatch.setattr(api.core, "_run_scoped", scoped)

    def bridge(billing, limit_s=0):
        made = _bridge()
        made.runtime = types.SimpleNamespace(python=lambda: ("python", {}, (), ""))
        made.billing, made.limit_s, made.controls = billing, limit_s, []

        async def control(stream, payload):
            made.controls.append(payload)

        made.control = control
        return made

    state.bridge = bridge
    return state


def test_the_watch_call_is_billed_as_its_grant_says_and_closed_at_hang_up(watch_gpt):
    async def call(bridge):
        # What the Watch itself asks for never changes who pays.
        session = api.watch_audio._GptLiveWatchSession(bridge, None, {"billing": "api", "voice": "marin"})
        task = asyncio.ensure_future(session.run())
        while not bridge.controls:
            await asyncio.sleep(0)
        before = list(watch_gpt.released)
        session.stop("ended")
        await task
        return before

    assert _run(call(watch_gpt.bridge("nous"))) == []  # open for as long as the call runs
    assert watch_gpt.asked[0]["billing"] == "nous" and watch_gpt.released == ["olg_1"] and LiveHelper.made[0].closed
    watch_gpt.auth = "subscription"
    _run(call(watch_gpt.bridge("subscription")))
    assert watch_gpt.asked[1]["billing"] == "subscription" and watch_gpt.released == ["olg_1"]


def test_a_watch_call_on_nous_credits_ends_at_its_time_limit(watch_gpt):
    clock = {"now": 0.0}
    bridge = watch_gpt.bridge("nous", limit_s=60)
    bridge.clock = lambda: clock["now"]

    async def call():
        first = api.watch_audio._GptLiveWatchSession(bridge, None, {})
        task = asyncio.ensure_future(first.run())
        while not bridge.controls:
            await asyncio.sleep(0)
        first.stop("watch_left")  # a drop: the limit runs on across the rejoin
        await task
        clock["now"] = 59.99
        with pytest.raises(api.watch_audio.WatchAudioFailure) as raised:
            await api.watch_audio._GptLiveWatchSession(bridge, None, {}).run()
        assert raised.value.code == "time_limit"
        clock["now"] = 61.0
        with pytest.raises(api.watch_audio.WatchAudioFailure) as raised:
            await api.watch_audio._GptLiveWatchSession(bridge, None, {}).run()
        assert raised.value.code == "time_limit"

    _run(call())
    kind, goodbye = LiveHelper.made[1].writes[-1]
    assert kind == "E" and json.loads(goodbye)["type"] == "session.commentary.append"
    assert len(watch_gpt.asked) == 2 and watch_gpt.released == ["olg_1", "olg_2"]
    assert watch_gpt.unused == [False, False], "both carried audio: each is one of the day's calls"


def test_a_rejoin_that_connects_as_the_limit_runs_out_never_starts(watch_gpt, monkeypatch):
    clock = {"now": 0.0}
    bridge = watch_gpt.bridge("nous", limit_s=60)
    bridge.clock = lambda: clock["now"]
    bridge.limit_ends = 60.0

    class Slow(LiveHelper):
        async def write(self, kind, payload):
            clock["now"] = 60.5  # the limit ran out while WebRTC came up
            await super().write(kind, payload)

    monkeypatch.setattr(api.watch_audio, "_GptLiveHelper", Slow)
    with pytest.raises(api.watch_audio.WatchAudioFailure) as raised:
        _run(api.watch_audio._GptLiveWatchSession(bridge, None, {}).run())
    assert raised.value.code == "time_limit" and bridge.controls == [] and watch_gpt.released == ["olg_1"]
    assert watch_gpt.unused == [True], "it never started for the Watch: not one of the day's calls"


def test_a_watch_start_that_times_out_as_it_opens_is_closed_once(watch_gpt, monkeypatch):
    async def late(profile, fn, executor=None):
        fn()  # opened, but the answer comes back too late
        raise asyncio.TimeoutError()

    monkeypatch.setattr(api.core, "_run_scoped", late)
    with pytest.raises(api.watch_audio.WatchAudioFailure) as raised:
        _run(api.watch_audio._GptLiveWatchSession(watch_gpt.bridge("nous"), None, {}).run())
    assert raised.value.code == "unreachable"
    assert watch_gpt.released == ["olg_1"] and watch_gpt.unused == [True]


@pytest.mark.parametrize("ends", ["closes", "closed just before", "hung up", "never", "out of time"])
def test_a_second_try_refused_for_the_first_ones_place_waits_for_it(watch_gpt, monkeypatch, ends):
    from concurrent.futures import Future

    create, closes, refusals = api.gpt_live.create_gpt_live_session, [], []

    class FirstNeverConnects(LiveHelper):
        async def write(self, kind, payload):
            if kind != "A" or len(LiveHelper.made) > 1:
                await super().write(kind, payload)

    def capped(offer, history, **kwargs):
        if closes and not closes[0].done():
            refusals.append(1)
            if ends == "closed just before":  # the refusal was already on its way
                closes[0].set_result("closed")
            raise api.core.TokenError(429, "no more today")
        return create(offer, history, **kwargs)

    def close_later(release_id, home, unused=False):
        closes.append(Future())
        return closes[-1]

    monkeypatch.setattr(api.gpt_live, "create_gpt_live_session", capped)
    monkeypatch.setattr(api.gpt_live, "release_nous_session_later", close_later)
    monkeypatch.setattr(api.watch_audio, "_GptLiveHelper", FirstNeverConnects)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_CONNECT_TIMEOUT_S", 0.01)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_CLOSE_WAIT_S", 0.01)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_SLOW_CLOSE_WAIT_S", 0.05 if ends == "never" else 5)

    async def call():
        clock = {"now": 0.0}
        bridge = watch_gpt.bridge("nous", limit_s=60 if ends == "out of time" else 0)
        bridge.clock = lambda: clock["now"]
        if ends == "out of time":
            bridge.limit_ends = 60.0  # a rejoin: its limit runs on
        session = api.watch_audio._GptLiveWatchSession(bridge, None, {})
        task = asyncio.ensure_future(session.run())
        while not refusals:
            await asyncio.sleep(0.001)
        if ends.startswith("close"):
            if ends == "closes":
                closes[0].set_result("closed")
            while not bridge.controls and not task.done():
                await asyncio.sleep(0.001)
            session.stop("ended")
            await asyncio.wait_for(task, 2)
        else:
            if ends == "hung up":
                session.stop("ended")
                await asyncio.wait_for(task, 2)  # a hang-up, never an error
            else:
                if ends == "out of time":
                    clock["now"] = 61.0
                    closes[0].set_result("closed")
                with pytest.raises(api.watch_audio.WatchAudioFailure) as raised:
                    await asyncio.wait_for(task, 2)
                assert raised.value.code == ("time_limit" if ends == "out of time" else "rate_limited")
            assert bridge.controls == []
            if not closes[0].done():
                closes[0].set_result("closed")

    _run(call())
    assert len(refusals) == (2 if ends == "never" else 1)
    assert len(watch_gpt.asked) == (2 if ends.startswith("close") else 1)


def test_a_second_try_waits_until_the_first_session_is_closed(watch_gpt, monkeypatch):
    # An account that may hold one session at a time answers 429 to a second.
    from concurrent.futures import Future

    order = []

    class FirstNeverConnects(LiveHelper):
        async def write(self, kind, payload):
            if kind == "A" and len(LiveHelper.made) == 1:
                order.append("first failed")
                return
            await super().write(kind, payload)

        async def start(self, runtime, stun):
            order.append(f"try {len(LiveHelper.made)}")
            await super().start(runtime, stun)

    def close_later(release_id, home, unused=False):
        order.append(f"unused {unused}")
        future = Future()

        def closed():
            order.append(f"closed {release_id}")
            future.set_result("closed")

        asyncio.get_running_loop().call_later(0.05, closed)
        return future

    monkeypatch.setattr(api.gpt_live, "release_nous_session_later", close_later)
    monkeypatch.setattr(api.watch_audio, "_GptLiveHelper", FirstNeverConnects)
    monkeypatch.setattr(api.watch_audio, "WATCH_AUDIO_CONNECT_TIMEOUT_S", 0.01)

    async def call():
        bridge = watch_gpt.bridge("nous")
        session = api.watch_audio._GptLiveWatchSession(bridge, None, {})
        task = asyncio.ensure_future(session.run())
        while not bridge.controls:
            await asyncio.sleep(0.001)
        session.stop("ended")
        await task

    _run(call())
    assert order[:5] == ["try 1", "first failed", "unused True", "closed olg_1", "try 2"]
    assert order[5] == "unused False"
