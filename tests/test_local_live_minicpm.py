"""Tests for MiniCPM-o 5.5 Local Live modes:
- Mode 3: full-duplex ``map.realtime`` WebSocket translator (``local_live_minicpm``)
- Hybrid Mode 2: multimodal ``front_model`` with raw ``input_audio`` WAV soft
  tokens, live 1 fps video / still photos, single-slot ``input_audio`` multi-turn
  history normalization, and standalone dual-HTTP ``LocalLiveDirectOmniRelay``
  (``local_live_omni``)."""

from __future__ import annotations

import abc
import array
import asyncio
import base64
import contextlib
import dataclasses
import http.server
import importlib.util
import io
import json
import math
import socketserver
import struct
import sys
import threading
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/plugins/conduit_push"


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_minicpm", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()

AGENT_TOOLS = [
    {
        "type": "function",
        "name": "start_job",
        "description": "Hand real work to Hermes in the background.",
        "parameters": {"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
    },
    {
        "type": "function",
        "name": "list_jobs",
        "description": "Check background Hermes jobs.",
        "parameters": {"type": "object", "properties": {}},
    },
]


def _sine_pcm16(rate: int, seconds: float, amp: int = 8000, freq: float = 440.0) -> bytes:
    count = int(rate * seconds)
    samples = array.array(
        "h",
        (int(amp * math.sin(2.0 * math.pi * freq * (i / float(rate)))) for i in range(count)),
    )
    return samples.tobytes()


def _silence_pcm16(rate: int, seconds: float) -> bytes:
    return b"\x00\x00" * int(rate * seconds)


def _ieee_float32_wav(samples_f32: List[float], rate: int = 24_000, channels: int = 1) -> bytes:
    """Builds a canonical RIFF/WAVE fmt=3 (32-bit IEEE float) container like Flare speech."""
    data = struct.pack(f"<{len(samples_f32)}f", *samples_f32)
    byte_rate = rate * channels * 4
    block_align = channels * 4
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 3, channels, rate, byte_rate, block_align, 32)
    data_chunk = struct.pack("<4sI", b"data", len(data)) + data
    riff_size = 4 + len(fmt_chunk) + len(data_chunk)
    return struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt_chunk + data_chunk


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    state = types.SimpleNamespace(
        config={
            "voice": {
                "speech_server": {
                    "url": "ws://127.0.0.1:8000/v1/realtime",
                    "model": "minicpm-o5-5-realtime",
                    "own_model": True,
                    "protocol": "map.realtime",
                    "video": True,
                }
            }
        },
        ws_auth=True,
        ws_allowed=True,
        profile=None,
        configs={},
        providers={},
        token_routes=set(),
    )
    homes: Dict[str, Path] = {}

    def home():
        name = state.profile or "default"
        return homes.setdefault(name, tmp_path / name)

    @contextlib.contextmanager
    def scope(profile):
        previous, state.profile = state.profile, profile
        try:
            yield
        finally:
            state.profile = previous

    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = home
    config = types.ModuleType("hermes_cli.config")
    config.load_config = lambda: state.configs.get(state.profile, state.config)
    config.get_env_value = lambda key: None
    profiles = types.ModuleType("hermes_cli.web_server_profiles")
    profiles._config_profile_scope = scope
    chat = types.ModuleType("hermes_cli.web_server_chat")
    chat._ws_auth_ok = lambda ws: state.ws_auth
    chat._ws_request_is_allowed = lambda ws: state.ws_allowed

    base = types.ModuleType("hermes_cli.dashboard_auth.base")

    class DashboardAuthProvider(abc.ABC):
        name = ""
        display_name = ""
        supports_token = False

        @abc.abstractmethod
        def start_login(self, *, redirect_uri): ...

        @abc.abstractmethod
        def complete_login(self, **kwargs): ...

        @abc.abstractmethod
        def verify_session(self, **kwargs): ...

    @dataclasses.dataclass(frozen=True)
    class TokenPrincipal:
        principal: str
        provider: str
        scopes: tuple = ()

    base.DashboardAuthProvider = DashboardAuthProvider
    base.TokenPrincipal = TokenPrincipal
    registry = types.ModuleType("hermes_cli.dashboard_auth.registry")
    registry.get_provider = lambda name: state.providers.get(name)
    registry.list_providers = lambda: list(state.providers.values())
    registry.register_provider = lambda p: state.providers.__setitem__(p.name, p)
    token_auth = types.ModuleType("hermes_cli.dashboard_auth.token_auth")
    token_auth.register_token_route = state.token_routes.add
    dashboard_auth = types.ModuleType("hermes_cli.dashboard_auth")
    dashboard_auth.base, dashboard_auth.registry, dashboard_auth.token_auth = base, registry, token_auth

    for name, mod in {
        "hermes_constants": constants,
        "hermes_cli": types.ModuleType("hermes_cli"),
        "hermes_cli.config": config,
        "hermes_cli.web_server_profiles": profiles,
        "hermes_cli.web_server_chat": chat,
        "hermes_cli.dashboard_auth": dashboard_auth,
        "hermes_cli.dashboard_auth.base": base,
        "hermes_cli.dashboard_auth.registry": registry,
        "hermes_cli.dashboard_auth.token_auth": token_auth,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    monkeypatch.setattr(
        api.speech_server,
        "_speech_server_limiter",
        api.core._MintLimiter(api.speech_server.SPEECH_SERVER_LIMIT, api.speech_server.SPEECH_SERVER_WINDOW_S),
    )
    monkeypatch.setattr(api.speech_server, "_speech_server_presets_cache", None)
    monkeypatch.setattr(api.local_live, "_local_live_auth_state", {"ready": True, "reason": None, "started": True})
    monkeypatch.setattr(api.local_live, "_local_live_calls", {})
    monkeypatch.setattr(api.local_live, "_local_live_last_request", {})
    monkeypatch.setattr(api.local_live, "_local_live_answered_alone", {})
    return state


class FakeMapRealtimeUpstream:
    """Interactive fake ``map.realtime`` server run inside the FastAPI loop."""

    def __init__(self, *, auto_create: bool = True, busy: bool = False) -> None:
        self.auto_create = auto_create
        self.busy = busy
        self.sent: List[Dict[str, Any]] = []
        self.close_code = 1000
        self.close_reason = ""
        self.closed = False
        self._inbox: "asyncio.Queue[Any]" = asyncio.Queue()
        self._inbox.put_nowait(json.dumps({"type": "session.queue_done"}))

    def push_server_event(self, payload: Dict[str, Any]) -> None:
        self._inbox.put_nowait(json.dumps(payload))

    def finish(self) -> None:
        self._inbox.put_nowait(None)

    async def send(self, frame: str) -> None:
        parsed = json.loads(frame)
        self.sent.append(parsed)
        if parsed.get("type") == "session.init":
            if self.busy:
                self.push_server_event({"type": "error", "error": {"code": "worker_busy", "message": "GPU busy"}})
            elif self.auto_create:
                self.push_server_event({"type": "session.created", "session_id": "mcpm-sess-1"})

    async def recv(self) -> str:
        item = await self._inbox.get()
        if item is None:
            await asyncio.sleep(3600)
        return item

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        while True:
            item = await self._inbox.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        self.closed = True
        self._inbox.put_nowait(None)


@pytest.fixture
def map_server(monkeypatch):
    state = types.SimpleNamespace(connects=[], upstream=FakeMapRealtimeUpstream())

    async def connect(url, headers):
        subprotocols = api.local_live_minicpm.subprotocols_for({}, url)
        state.connects.append((url, headers, subprotocols))
        return state.upstream

    monkeypatch.setattr(api.speech_server, "_connect_speech_server", connect)
    return state


@pytest.fixture
def client(hermes, map_server):
    app = FastAPI()

    @app.middleware("http")
    async def token_seam(request: Request, call_next):
        if request.url.path in hermes.token_routes or request.url.path in api.local_live.LOCAL_LIVE_TOKEN_PATHS:
            auth = request.headers.get("authorization", "")
            token = auth.split(" ", 1)[1] if auth.lower().startswith("bearer ") else ""
            provider = hermes.providers.get(api.local_live.LOCAL_LIVE_PROVIDER_NAME) or api.local_live._local_live_provider()
            principal = provider.verify_token(token=token)
            if principal is not None:
                request.state.token_principal = principal
        return await call_next(request)

    app.include_router(api.router, prefix=BASE)
    with TestClient(app) as test_client:
        yield test_client


# --- Presets, status, subprotocol dial & test probe --------------------------


def test_minicpm_preset_and_status_and_test_probe(client, hermes, map_server):
    presets = client.get(f"{BASE}/speech-server/presets").json()["presets"]
    mcpm = next((p for p in presets if p["id"] == "minicpm-o-realtime"), None)
    assert mcpm is not None
    assert mcpm["own_model"] is True
    assert mcpm["protocol"] == "map.realtime"
    assert mcpm["video"] is True
    assert mcpm["model"] == "minicpm-o5-5-realtime"

    caps = client.get(f"{BASE}/capabilities").json()["capabilities"]
    assert "local-live-omni" in caps and "local-live-video" in caps

    speech_status = client.get(f"{BASE}/speech-server/status").json()
    assert speech_status["protocol"] == "map.realtime"
    assert speech_status["video"] is True
    assert speech_status["own_model"] is True

    live_status = client.get(f"{BASE}/local-live/status").json()
    assert live_status["available"] is True
    assert live_status["video"] is True
    assert live_status["omni_direct"] is False

    probe = client.post(f"{BASE}/speech-server/test").json()
    assert probe["connected"] is True
    assert probe["event"] == "session.queue_done"
    assert probe["abilities"] == {
        "model": "minicpm-o5-5-realtime",
        "voice": None,
        "answers_alone": True,
        "protocol": "map.realtime",
        "video": True,
    }
    dialed_url, _, subprotocols = map_server.connects[0]
    assert "model=minicpm-o5-5-realtime" in dialed_url
    assert "mode=omni" in dialed_url
    assert subprotocols == ["map.realtime"]


def test_connect_speech_server_passes_map_realtime_subprotocol(monkeypatch):
    captured: Dict[str, Any] = {}

    async def fake_connect_realtime(url, headers, max_size, timeout, pinned_addresses=None, subprotocols=None):
        captured["url"] = url
        captured["subprotocols"] = subprotocols
        return "ok"

    monkeypatch.setattr(api.speech_server, "_speech_server_check_resolved_host", lambda url: ["127.0.0.1"])
    monkeypatch.setattr(api.grok_live, "_connect_realtime", fake_connect_realtime)

    res = asyncio.run(
        api.speech_server._connect_speech_server(
            "ws://127.0.0.1:8000/v1/realtime?model=minicpm-o5-5-realtime&mode=omni", {}
        )
    )
    assert res == "ok"
    assert captured["subprotocols"] == ["map.realtime"]

    asyncio.run(api.speech_server._connect_speech_server("ws://127.0.0.1:8765/v1/realtime", {}))
    assert captured["subprotocols"] is None


# --- Audio & WAV codec contracts ---------------------------------------------


def test_ieee_float32_wav_and_resampling_codecs():
    # 24 kHz IEEE Float32 WAV (fmt=3), including NaN / Inf clamping, as emitted by Flare speech.
    samples = [0.0, 0.5, -0.5, 1.4, -1.4, float("nan"), float("inf"), float("-inf")] + [0.25] * 240
    wav_f32 = _ieee_float32_wav(samples, rate=24_000)
    pcm16 = api.local_live_omni.decode_speech_audio_to_pcm16_24k(wav_f32)
    decoded = array.array("h")
    decoded.frombytes(pcm16)
    assert len(decoded) == len(samples)
    assert decoded[0] == 0
    assert 16380 <= decoded[1] <= 16386
    assert -16386 <= decoded[2] <= -16380
    assert decoded[3] == 32767
    assert decoded[4] == -32767
    assert decoded[5] == 0  # NaN clamped to silence
    assert decoded[6] == 0  # +Inf clamped to silence
    assert decoded[7] == 0  # -Inf clamped to silence

    # 1.0 s of 24 kHz PCM16 -> 16,000 samples of 16 kHz Float32 (64,000 bytes).
    pcm24_1s = _sine_pcm16(24_000, 1.0)
    pcm16_1s = api.local_live_omni.pcm16_24k_to_16k(pcm24_1s)
    f32_1s = api.local_live_omni.pcm16_to_f32(pcm16_1s)
    assert len(pcm16_1s) == 32_000
    assert len(f32_1s) == api.local_live_minicpm.TDM_UNIT_F32_BYTES == 64_000

    # Built-in reference WAV and blank PNG are valid media payloads.
    ref_wav = base64.b64decode(api.local_live_omni.default_ref_wav_b64())
    assert ref_wav[:4] == b"RIFF" and ref_wav[8:12] == b"WAVE"
    blank_png = base64.b64decode(api.local_live_omni.blank_png_b64())
    assert blank_png.startswith(b"\x89PNG\r\n\x1a\n")


# --- Mode 3: Full-duplex MiniCPM map.realtime WebSocket session --------------


def _recv_until(ws, predicate, limit: int = 20) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []
    for _ in range(limit):
        frame = json.loads(ws.receive_text())
        seen.append(frame)
        if predicate(frame):
            return seen
    raise AssertionError(f"Did not receive matching frame within {limit} events: {seen}")


def test_minicpm_map_realtime_full_call_lifecycle(client, hermes, map_server):
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        upstream: FakeMapRealtimeUpstream = map_server.upstream
        assert upstream is not None

        # 1. Conduit configures agent tools & sends session.update.
        ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "You are Angelos.", "tools": AGENT_TOOLS}))
        ready = json.loads(ws.receive_text())
        assert ready == {"type": "conduit.agent.ready", "tools": 2}

        ws.send_text(json.dumps({"type": "session.update", "session": {"type": "realtime"}}))
        handshake = _recv_until(ws, lambda f: f.get("type") == "session.updated")
        assert any(f.get("type") == "session.created" for f in handshake)

        init_frames = [f for f in upstream.sent if f.get("type") == "session.init"]
        assert len(init_frames) == 1
        init_payload = init_frames[0]["payload"]
        assert init_payload["fc_duplex"] is True
        assert init_payload["generate_audio"] is True
        assert init_payload["system_prompt"] == "You are Angelos."
        assert [t["function"]["name"] for t in init_payload["tools"]] == ["start_job", "list_jobs"]
        assert base64.b64decode(init_payload["tts_prompt_audio"])[:4] == b"RIFF"

        # 2. Readiness check (no greeting): completes cleanly with response.created + response.done.
        marker = "conduit-ready-check-1"
        ws.send_text(
            json.dumps({
                "type": "response.create",
                "response": {"input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": marker}]}]},
            })
        )
        turn_frames = _recv_until(ws, lambda f: f.get("type") == "conduit.turn")
        turn_id = turn_frames[-1]["turn_id"]
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn_id}))
        ready_resp = _recv_until(ws, lambda f: f.get("type") == "response.done")
        assert any(f.get("type") == "response.created" for f in ready_resp)

        # 3. 1.0 s audio without live video -> emits u1 with blank_png_b64 placeholder.
        chunk_1s_b64 = base64.b64encode(_sine_pcm16(24_000, 1.0, amp=1200)).decode("ascii")
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": chunk_1s_b64}))

        # Turn live video on and push a camera JPEG frame, then send another 1.0 s of audio -> u2 carries camera frame!
        cam_b64 = api.local_live_omni.blank_png_b64()
        fake_jpeg_b64 = base64.b64encode(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9").decode("ascii")
        ws.send_text(json.dumps({"type": "conduit.video.state", "active": True, "source": "camera"}))
        ws.send_text(json.dumps({"type": "conduit.video.frame", "data": fake_jpeg_b64, "mime_type": "image/jpeg", "source": "camera"}))
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": chunk_1s_b64}))

        # Turn live video off -> privacy stop note sent via input.standalone_event, u3 reverts to blank_png_b64!
        ws.send_text(json.dumps({"type": "conduit.video.state", "active": False, "source": "camera"}))
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": chunk_1s_b64}))

        # 4. Upstream emits <think> reasoning (filtered!) + Float32 spoken audio + tool_call.done.
        upstream.push_server_event({"type": "response.think.begin"})
        upstream.push_server_event({"type": "response.think.delta", "text": "secret reasoning"})
        upstream.push_server_event({"type": "response.think.end"})
        f32_reply = struct.pack("<6f", 0.25, -0.25, 0.5, -0.5, float("nan"), 0.1)
        upstream.push_server_event({
            "type": "response.spoken.delta",
            "text": "On it, checking now.",
            "audio": base64.b64encode(f32_reply).decode("ascii"),
        })
        upstream.push_server_event({"type": "response.spoken.end", "reason": "turn_eos", "full_text": "On it, checking now."})

        spoken_frames = _recv_until(ws, lambda f: f.get("type") == "response.done")
        types_seen = [f["type"] for f in spoken_frames]
        assert "response.created" in types_seen
        assert "response.output_audio_transcript.delta" in types_seen
        assert "response.output_audio.delta" in types_seen
        assert "response.output_audio_transcript.done" in types_seen
        for f in spoken_frames:
            assert "secret reasoning" not in json.dumps(f)

        # Verify TDM units u1, u2, u3 video frames and privacy note!
        appends = [f["input"] for f in upstream.sent if f.get("type") == "input.append"]
        assert len(appends) >= 3
        assert appends[0]["video_frames"] == [cam_b64]
        assert appends[1]["video_frames"] == [fake_jpeg_b64]
        assert appends[2]["video_frames"] == [cam_b64]
        notes = [f["content"] for f in upstream.sent if f.get("type") == "input.standalone_event"]
        assert any("turned off their live video" in n for n in notes)

        # 5. Tool call round-trip: response.tool_call.done -> conduit.tool.call -> conduit.tool.result -> input.tool_result.
        upstream.push_server_event({
            "type": "response.tool_call.done",
            "tool_call_id": "tc_42",
            "name": "start_job",
            "arguments": {"task": "Inspect deployment logs"},
        })
        tool_req = _recv_until(ws, lambda f: f.get("type") == "conduit.tool.call")[-1]
        assert tool_req == {
            "type": "conduit.tool.call",
            "call_id": "tc_42",
            "name": "start_job",
            "arguments": json.dumps({"task": "Inspect deployment logs"}),
        }
        ws.send_text(json.dumps({
            "type": "conduit.tool.result",
            "call_id": "tc_42",
            "output": json.dumps({"job_id": "job_1", "status": "running"}),
            "speak": True,
        }))

        # Send a background progress note to trigger another round and flush upstream queue.
        ws.send_text(json.dumps({"type": "conduit.agent.note", "text": "[Background progress: reading cluster/lab-edge.yaml]"}))
        upstream.push_server_event({"type": "response.spoken.delta", "text": "Still reading."})
        _recv_until(ws, lambda f: f.get("type") == "response.output_audio_transcript.delta")

        # 6. Barge-in while speaking cancels the active response immediately.
        loud_b64 = base64.b64encode(_sine_pcm16(24_000, 0.2, amp=14_000)).decode("ascii")
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": loud_b64}))
        barge_frames = _recv_until(ws, lambda f: f.get("type") == "output_audio_buffer.cleared")
        assert any(f.get("type") == "input_audio_buffer.speech_started" for f in barge_frames)
        assert any(
            f.get("type") == "response.done" and f.get("response", {}).get("status") == "cancelled"
            for f in barge_frames
        )

        tool_results = [f for f in upstream.sent if f.get("type") == "input.tool_result"]
        assert tool_results == [{
            "type": "input.tool_result",
            "tool_call_id": "tc_42",
            "content": json.dumps({"job_id": "job_1", "status": "running"}),
        }]
        all_notes = [f["content"] for f in upstream.sent if f.get("type") == "input.standalone_event"]
        assert any("reading cluster/lab-edge.yaml" in n for n in all_notes)
        upstream.finish()


def test_minicpm_worker_busy_closes_with_clear_refusal(client, map_server):
    map_server.upstream = FakeMapRealtimeUpstream(busy=True)
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "Hi", "tools": []}))
        ws.receive_text()
        ws.send_text(json.dumps({"type": "session.update", "session": {}}))
        while True:
            msg = ws.receive()
            if msg["type"] == "websocket.close":
                assert msg["code"] == api.speech_server.SPEECH_SERVER_CLOSE_REFUSED
                assert "busy" in (msg.get("reason") or "").lower()
                break


# --- Hybrid Mode 2: Standalone Dual-HTTP Omni + Speech (Flare :8010 + :8011) -


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


@pytest.fixture
def flare_dual_http():
    """Simulates two local Hyperflare HTTP servers:
    - omni ``/v1/chat/completions`` (with ``input_audio`` WAV + ``image_url`` + tool calls)
      and ``/v1/audio/transcriptions``
    - speech ``/v1/audio/speech`` returning 24 kHz 32-bit IEEE Float WAV (``fmt=3``)."""
    state = types.SimpleNamespace(chat_requests=[], speech_requests=[], transcription_count=0)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length)
            if self.path == "/v1/chat/completions":
                payload = json.loads(raw_body.decode("utf-8"))
                state.chat_requests.append(payload)
                # Reject reasoning_effort with 400 to verify automatic retry without it!
                if "reasoning_effort" in payload:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error":"unknown field reasoning_effort"}')
                    return
                # Verify Flare #1652 invariant: at most 1 input_audio block across the entire messages array!
                audio_blocks = 0
                for msg in payload.get("messages") or []:
                    content = msg.get("content")
                    if isinstance(content, list):
                        audio_blocks += sum(1 for p in content if isinstance(p, dict) and p.get("type") == "input_audio")
                assert audio_blocks <= 1, f"Expected <=1 input_audio block for Flare, got {audio_blocks}"

                last_role = (payload["messages"][-1].get("role") if payload.get("messages") else "")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if payload.get("tools") and (
                    last_role == "user" and not any(m.get("role") == "tool" for m in payload["messages"])
                    and sum(1 for m in payload["messages"] if m.get("role") == "user") == 1
                ):
                    # The front model speaks before a tool without trailing whitespace.
                    preface = {"choices": [{"index": 0, "delta": {"content": "On it."}}]}
                    self.wfile.write(f"data: {json.dumps(preface)}\n\n".encode("utf-8"))
                    # Round 0 of Turn 1: call start_job!
                    tc_chunk = {
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "call_flare_1",
                                    "type": "function",
                                    "function": {"name": "start_job", "arguments": '{"task":"Check GPU thermals"}'},
                                }]
                            },
                            "finish_reason": "tool_calls",
                        }]
                    }
                    self.wfile.write(f"data: {json.dumps(tc_chunk)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                else:
                    text = "I see your screen and started the thermal check." if last_role == "tool" else "Second turn answered cleanly."
                    chunk = {"choices": [{"index": 0, "delta": {"content": f"<think>plan</think>{text}"}, "finish_reason": "stop"}]}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                return

            if self.path == "/v1/audio/transcriptions":
                state.transcription_count += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                words = f"Spoken user turn {state.transcription_count}"
                self.wfile.write(json.dumps({"text": words}).encode("utf-8"))
                return

            if self.path == "/v1/audio/speech":
                payload = json.loads(raw_body.decode("utf-8"))
                state.speech_requests.append(payload)
                wav_bytes = _ieee_float32_wav([0.2, -0.2] * 600, rate=24_000)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.end_headers()
                self.wfile.write(wav_bytes)
                return

            self.send_response(404)
            self.end_headers()

    httpd = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state.base_url = f"http://127.0.0.1:{port}/v1"
    try:
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_direct_omni_dual_http_mode_without_websocket_speech_server(client, hermes, flare_dual_http, monkeypatch):
    # Configure ONLY front_model (:8010 + :8011 HTTP) with NO WebSocket speech_server.url!
    monkeypatch.setattr(api.local_live_omni, "DIRECT_VAD_SILENCE_S", 0.12)
    hermes.config = {
        "voice": {
            "speech_server": {"url": ""},
            "local_live": {
                "front_model": {
                    "base_url": flare_dual_http.base_url,
                    "model": "minicpm-o-5.5",
                    "reasoning_effort": "none",
                    "audio_input": True,
                    "vision": True,
                    "speech_url": flare_dual_http.base_url,
                    "speech_model": "minicpm-o-5.5-speech",
                    "speech_voice": "default",
                }
            },
        }
    }

    status = client.get(f"{BASE}/local-live/status").json()
    assert status["available"] is True
    assert status["omni_direct"] is True
    assert status["video"] is True
    assert status["omni"]["audio_input"] is True
    assert status["omni"]["vision"] is True
    assert status["omni"]["speech_available"] is True

    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        created = json.loads(ws.receive_text())
        assert created["type"] == "session.created"

        ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "You are MiniCPM.", "tools": AGENT_TOOLS}))
        assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 2}
        ws.send_text(json.dumps({"type": "session.update", "session": {}}))
        assert json.loads(ws.receive_text())["type"] == "session.updated"

        # Share a live screen frame + speak Turn 1 (0.35 s voice + silence to trigger VAD).
        png_b64 = api.local_live_omni.blank_png_b64()
        ws.send_text(json.dumps({"type": "conduit.video.frame", "data": png_b64, "mime_type": "image/png", "source": "screen"}))
        voice_b64 = base64.b64encode(_sine_pcm16(24_000, 0.35, amp=7000)).decode("ascii")
        quiet_b64 = base64.b64encode(_silence_pcm16(24_000, 0.10)).decode("ascii")
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": voice_b64}))
        _recv_until(ws, lambda f: f.get("type") == "input_audio_buffer.speech_started", limit=15)
        import time as _time
        _time.sleep(0.16)
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": quiet_b64}))

        # Round 0 calls start_job; answer it, then receive synthesized IEEE Float32 WAV -> PCM16 audio + transcript!
        frames_t1 = _recv_until(ws, lambda f: f.get("type") == "conduit.tool.call", limit=30)
        tool_call = frames_t1[-1]
        assert tool_call["name"] == "start_job"
        ws.send_text(json.dumps({
            "type": "conduit.tool.result",
            "call_id": tool_call["call_id"],
            "output": json.dumps({"job_id": "job_9", "status": "running"}),
            "speak": True,
        }))

        done_t1 = _recv_until(ws, lambda f: f.get("type") == "response.done", limit=40)
        assert any(f.get("type") == "response.output_audio.delta" for f in done_t1)
        transcript_done = next(f for f in done_t1 if f.get("type") == "response.output_audio_transcript.done")
        assert transcript_done["transcript"] == "On it. I see your screen and started the thermal check."
        assert "".join(f["delta"] for f in frames_t1 + done_t1
                       if f.get("type") == "response.output_audio_transcript.delta") == transcript_done["transcript"]

        # Speak Turn 2 to prove Turn 1's user history was normalized to plain text (<= 1 input_audio total!).
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": voice_b64}))
        _recv_until(ws, lambda f: f.get("type") == "input_audio_buffer.speech_started", limit=15)
        ws.send_text(json.dumps({"type": "input_audio_buffer.commit"}))
        done_t2 = _recv_until(ws, lambda f: f.get("type") == "response.done", limit=40)
        transcript_t2 = next(f for f in done_t2 if f.get("type") == "response.output_audio_transcript.done")
        assert transcript_t2["transcript"] == "Second turn answered cleanly."

    # Verify multimodal payload on Turn 1 and plain-text history on Turn 2!
    ok_requests = [r for r in flare_dual_http.chat_requests if "reasoning_effort" not in r]
    assert len(ok_requests) == 3  # Turn 1 Round 0, Turn 1 Round 1 (tool result), Turn 2 Round 0
    t1_user = [m for m in ok_requests[0]["messages"] if m["role"] == "user"][-1]
    assert isinstance(t1_user["content"], list)
    part_types = [p["type"] for p in t1_user["content"]]
    assert "image_url" in part_types and "input_audio" in part_types

    t2_users = [m for m in ok_requests[2]["messages"] if m["role"] == "user"]
    assert len(t2_users) == 2
    assert isinstance(t2_users[0]["content"], str)
    assert "Spoken user turn 1" in t2_users[0]["content"]
    assert isinstance(t2_users[1]["content"], list)
    assert len(flare_dual_http.speech_requests) >= 2


def test_external_speech_server_front_model_omni_audio_and_vision(client, hermes, flare_dual_http, monkeypatch):
    """When an external speech server drives /local-live/v1/chat/completions,
    buffered 24 kHz mic audio and live video frames are sent as multimodal
    content to front_model, then normalized to plain text in history."""

    class PlainUpstream:
        def __init__(self):
            self.sent = []
            self.close_code = 1000
            self.close_reason = ""
            self._done = asyncio.Event()

        async def send(self, frame):
            self.sent.append(frame)

        def __aiter__(self):
            return self._iter()

        async def _iter(self):
            await self._done.wait()
            if False:
                yield ""

        async def close(self):
            self._done.set()

    upstream = PlainUpstream()

    async def connect_plain(url, headers):
        return upstream

    monkeypatch.setattr(api.speech_server, "_connect_speech_server", connect_plain)
    hermes.config = {
        "voice": {
            "speech_server": {"url": "ws://127.0.0.1:8765/v1/realtime"},
            "local_live": {
                "front_model": {
                    "base_url": flare_dual_http.base_url,
                    "model": "minicpm-o-5.5",
                    "audio_input": True,
                    "vision": True,
                }
            },
        }
    }

    key = client.get(f"{BASE}/local-live/status").json()["api_key"]
    headers = {"Authorization": f"Bearer {key}"}

    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "You are MiniCPM.", "tools": []}))
        assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 0}

        # Buffer live audio + pinned photo on the call socket before the speech server asks /chat/completions.
        png_b64 = api.local_live_omni.blank_png_b64()
        ws.send_text(json.dumps({"type": "conduit.video.frame", "data": png_b64, "mime_type": "image/png", "pinned": True}))
        voice_b64 = base64.b64encode(_sine_pcm16(24_000, 0.30, amp=6000)).decode("ascii")
        ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": voice_b64}))

        # Speech server requests Turn 1 (flare_dual_http returns a tool call only when tools exist or user==1;
        # send a dummy second request or empty tools -> let's inspect what flare_dual_http received).
        flare_dual_http.chat_requests.append({"seed": True})
        resp = client.post(
            f"{BASE}/local-live/v1/chat/completions",
            headers=headers,
            json={"model": "conduit", "messages": [{"role": "user", "content": "What is in this photo?"}]},
        )
        assert resp.status_code == 200
        upstream._done.set()

    real_reqs = [r for r in flare_dual_http.chat_requests if "messages" in r]
    assert len(real_reqs) == 1
    user_msg = [m for m in real_reqs[0]["messages"] if m["role"] == "user"][-1]
    assert isinstance(user_msg["content"], list)
    kinds = [p["type"] for p in user_msg["content"]]
    assert kinds == ["image_url", "input_audio", "text"]


def test_speech_server_test_reads_minicpm_abilities_in_profile_scope(client, hermes, map_server):
    # Default profile has a plain OpenAI speech server with video=False.
    hermes.config = {
        "voice": {
            "speech_server": {
                "url": "ws://127.0.0.1:9000/v1/realtime",
                "model": "default-voice",
                "own_model": False,
                "video": False,
            }
        }
    }
    # Non-default "work" profile has MiniCPM map.realtime with video=False and custom model/voice.
    hermes.configs["work"] = {
        "voice": {
            "speech_server": {
                "url": "ws://127.0.0.1:8000/v1/realtime",
                "model": "minicpm-work-realtime",
                "voice": "work-clone",
                "own_model": True,
                "protocol": "map.realtime",
                "video": False,
            }
        }
    }
    resp = client.post(f"{BASE}/speech-server/test?profile=work").json()
    assert resp["connected"] is True
    assert resp["abilities"] == {
        "model": "minicpm-work-realtime",
        "voice": "work-clone",
        "answers_alone": True,
        "protocol": "map.realtime",
        "video": False,
    }


def test_direct_omni_front_unavailable_speaks_notice_and_falls_back_to_hermes(client, hermes, flare_dual_http):
    # Front LLM endpoint is unreachable while speech synthesis (:8011) works.
    hermes.config = {
        "voice": {
            "speech_server": {"url": ""},
            "local_live": {
                "front_model": {
                    "base_url": "http://127.0.0.1:9/v1",
                    "model": "minicpm-o-5.5",
                    "audio_input": True,
                    "vision": False,
                    "speech_url": flare_dual_http.base_url,
                    "speech_model": "minicpm-o-5.5-speech",
                }
            },
        }
    }
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        assert json.loads(ws.receive_text())["type"] == "session.created"
        ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "You are MiniCPM.", "tools": AGENT_TOOLS}))
        assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 2}

        ws.send_text(json.dumps({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Summarize pods."}]},
        }))
        ws.send_text(json.dumps({"type": "response.create", "response": {}}))

        frames = _recv_until(ws, lambda f: f.get("type") == "conduit.turn", limit=25)
        turn_req = frames[-1]
        assert turn_req["text"] == "Summarize pods."
        ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn_req["turn_id"], "text": "All pods are green."}))
        ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn_req["turn_id"]}))

        done_frames = _recv_until(ws, lambda f: f.get("type") == "response.done", limit=35)
        all_frames = frames + done_frames
        transcript = "".join(
            f["delta"] for f in all_frames if f.get("type") == "response.output_audio_transcript.delta"
        )
        assert api.local_live_agent.LOCAL_LIVE_FRONT_UNREACHABLE_REPLY in transcript
        assert "All pods are green." in transcript
        assert done_frames[-1]["response"]["status"] == "completed"


def test_direct_omni_cancelled_response_emits_cancelled_response_done(client, hermes, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            if self.path == "/v1/chat/completions":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {"choices": [{"index": 0, "delta": {"content": "First sentence. "}, "finish_reason": None}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.flush()
                started.set()
                release.wait(timeout=3.0)
                self.wfile.write(b"data: [DONE]\n\n")
                return
            if self.path == "/v1/audio/speech":
                wav_bytes = _ieee_float32_wav([0.1, -0.1] * 400, rate=24_000)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.end_headers()
                self.wfile.write(wav_bytes)
                return
            self.send_response(404)
            self.end_headers()

    httpd = _ThreadedHTTPServer(("127.0.0.1", 0), SlowHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}/v1"
    try:
        hermes.config = {
            "voice": {
                "speech_server": {"url": ""},
                "local_live": {
                    "front_model": {
                        "base_url": base_url,
                        "model": "minicpm-o-5.5",
                        "audio_input": True,
                        "vision": False,
                        "speech_url": base_url,
                    }
                },
            }
        }
        with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
            assert json.loads(ws.receive_text())["type"] == "session.created"
            ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "You are MiniCPM.", "tools": []}))
            assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 0}
            ws.send_text(json.dumps({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Long answer"}]},
            }))
            ws.send_text(json.dumps({"type": "response.create", "response": {}}))
            assert started.wait(timeout=3.0)
            created_frames = _recv_until(ws, lambda f: f.get("type") == "response.created", limit=10)
            resp_id = created_frames[-1]["response"]["id"]

            ws.send_text(json.dumps({"type": "response.cancel"}))
            done_frames = _recv_until(ws, lambda f: f.get("type") == "response.done", limit=15)
            assert done_frames[-1]["response"] == {"id": resp_id, "status": "cancelled"}
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()


def test_voice_only_multimodal_turn_retries_as_plain_text_on_http_400(client, hermes, monkeypatch):
    monkeypatch.setattr(api.local_live_omni, "DIRECT_VAD_SILENCE_S", 0.12)
    seen_payloads = []

    class TextOnlyHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            if self.path == "/v1/chat/completions":
                payload = json.loads(raw.decode("utf-8"))
                seen_payloads.append(payload)
                if any(isinstance(m.get("content"), list) for m in payload.get("messages") or []):
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error":"multimodal content not supported"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {"choices": [{"index": 0, "delta": {"content": "Retried cleanly as plain text."}, "finish_reason": "stop"}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                return
            if self.path == "/v1/audio/speech":
                wav_bytes = _ieee_float32_wav([0.15, -0.15] * 400, rate=24_000)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.end_headers()
                self.wfile.write(wav_bytes)
                return
            self.send_response(404)
            self.end_headers()

    httpd = _ThreadedHTTPServer(("127.0.0.1", 0), TextOnlyHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}/v1"
    try:
        hermes.config = {
            "voice": {
                "speech_server": {"url": ""},
                "local_live": {
                    "front_model": {
                        "base_url": base_url,
                        "model": "text-only-front",
                        "audio_input": True,
                        "vision": False,
                        "speech_url": base_url,
                    }
                },
            }
        }
        with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
            assert json.loads(ws.receive_text())["type"] == "session.created"
            ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "You are quick.", "tools": []}))
            assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 0}
            voice_b64 = base64.b64encode(_sine_pcm16(24_000, 0.35, amp=7000)).decode("ascii")
            ws.send_text(json.dumps({"type": "input_audio_buffer.append", "audio": voice_b64}))
            _recv_until(ws, lambda f: f.get("type") == "input_audio_buffer.speech_started", limit=15)
            ws.send_text(json.dumps({"type": "input_audio_buffer.commit"}))
            frames = _recv_until(ws, lambda f: f.get("type") == "response.done", limit=30)
            transcript = "".join(
                f["delta"] for f in frames if f.get("type") == "response.output_audio_transcript.delta"
            )
            assert "Retried cleanly as plain text." in transcript
            assert any(
                isinstance(m.get("content"), str) and "[Spoken audio turn]" in m["content"]
                for p in seen_payloads
                for m in (p.get("messages") or [])
                if m.get("role") == "user"
            )
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_wav_rate_bounds_cross_origin_header_isolation_and_pre_init_audio_cap(hermes):
    # 1. Implausible WAV sample rates (e.g. rate=1 OOM attack) are rejected before allocation.
    bad_wav = _ieee_float32_wav([0.1] * 64, rate=1)
    with pytest.raises(ValueError, match="sample rate"):
        api.local_live_omni.decode_speech_audio_to_pcm16_24k(bad_wav)
    with pytest.raises(ValueError, match="sample rate"):
        api.local_live_omni.resample_pcm16_mono(b"\x00\x01" * 32, 1, 24_000)

    # 2. Custom front_model.headers and api_key never leak to a different speech_url host/scheme.
    cross_settings = {
        "base_url": "https://api.provider.example/v1",
        "model": "fast-cloud",
        "api_key": "sk-front-secret",
        "headers": {"X-Provider-Key": "secret-header"},
        "speech_url": "http://127.0.0.1:8011/v1",
        "speech_model": "minicpm-o-5.5-speech",
    }
    _, _, _, leaked_key, leaked_headers = api.local_live_omni._speech_target(cross_settings)
    assert leaked_key == ""
    assert leaked_headers == {}

    # Same host + scheme (dual-core local Flare :8010 + :8011) still inherits when speech_* aren't set.
    same_settings = {
        "base_url": "http://127.0.0.1:8010/v1",
        "model": "minicpm-o-5.5",
        "api_key": "local-flare-key",
        "headers": {"X-Local": "ok"},
        "speech_url": "http://127.0.0.1:8011/v1",
        "speech_model": "minicpm-o-5.5-speech",
    }
    _, _, _, same_key, same_headers = api.local_live_omni._speech_target(same_settings)
    assert same_key == "local-flare-key"
    assert same_headers == {"X-Local": "ok"}

    # 3. Pre-session.created MiniCPM audio buffer stays strictly bounded to <= 2 s of f32 samples.
    async def check_pre_init_cap():
        call = types.SimpleNamespace(
            profile="default",
            agent=None,
            video=api.local_live_omni.LocalLiveVideoState(),
        )
        mcpm = api.local_live_minicpm.LocalLiveMiniCPM(
            call, lambda _t: asyncio.sleep(0), lambda _r: asyncio.sleep(0), {}, omni_mode=False
        )
        try:
            one_sec_24k = base64.b64encode(_sine_pcm16(24_000, 1.0)).decode("ascii")
            for _ in range(6):
                await mcpm.from_client(json.dumps({"type": "input_audio_buffer.append", "audio": one_sec_24k}))
            assert len(mcpm.f32_buf) <= api.local_live_minicpm.TDM_UNIT_F32_BYTES * 2
        finally:
            mcpm.close()

    asyncio.run(check_pre_init_cap())


def test_direct_omni_ready_greeting_reports_cancelled_on_response_cancel(client, hermes):
    tts_started = threading.Event()
    tts_release = threading.Event()

    class SlowGreetingHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            if self.path == "/v1/audio/speech":
                tts_started.set()
                tts_release.wait(timeout=3.0)
                wav_bytes = _ieee_float32_wav([0.1, -0.1] * 400, rate=24_000)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.end_headers()
                self.wfile.write(wav_bytes)
                return
            self.send_response(404)
            self.end_headers()

    httpd = _ThreadedHTTPServer(("127.0.0.1", 0), SlowGreetingHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}/v1"
    try:
        hermes.config = {
            "voice": {
                "speech_server": {"url": ""},
                "local_live": {
                    "front_model": {
                        "base_url": base_url,
                        "model": "minicpm-o-5.5",
                        "audio_input": True,
                        "vision": False,
                        "speech_url": base_url,
                    }
                },
            }
        }
        with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
            assert json.loads(ws.receive_text())["type"] == "session.created"
            marker = f"{api.local_live_agent.LOCAL_LIVE_READY_PREFIX}greet1"
            ws.send_text(json.dumps({
                "type": "response.create",
                "response": {
                    "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": marker}]}]
                },
            }))
            turn_frames = _recv_until(ws, lambda f: f.get("type") == "conduit.turn", limit=10)
            turn_id = turn_frames[-1]["turn_id"]
            ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn_id, "text": "Hello from Hermes!"}))
            ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn_id}))
            created_frames = _recv_until(ws, lambda f: f.get("type") == "response.created", limit=10)
            resp_id = created_frames[-1]["response"]["id"]
            assert tts_started.wait(timeout=3.0)

            ws.send_text(json.dumps({"type": "response.cancel"}))
            tts_release.set()
            done_frames = _recv_until(ws, lambda f: f.get("type") == "response.done", limit=15)
            assert done_frames[-1]["response"] == {"id": resp_id, "status": "cancelled"}
            assert not any(f.get("type") == "response.output_audio_transcript.done" for f in done_frames)
    finally:
        tts_release.set()
        httpd.shutdown()
        httpd.server_close()


def test_large_multimodal_turn_exceeding_history_char_budget_is_not_evicted():
    """A realistic spoken WAV + JPEG frame (>60 KB base64) must not be evicted by
    _LocalLiveAgent._append() before being sent to the front model."""
    agent = api.local_live_agent._LocalLiveAgent("Answer briefly.", [])
    # 2.5 seconds of 16 kHz mono PCM16 WAV -> >105 KB base64 (well above 60_000 chars)
    wav_bytes = api.local_live_omni.pcm16_to_wav(_sine_pcm16(16_000, 2.5), 16_000)
    jpeg_b64 = base64.b64encode(b"\xff\xd8\xff" + b"\x00" * 30_000).decode("ascii")
    content = api.local_live_omni.build_multimodal_user_content("", wav_bytes, (jpeg_b64, "image/jpeg", "camera"))
    assert len(json.dumps(content)) > api.local_live_agent.LOCAL_LIVE_AGENT_MAX_HISTORY_CHARS

    agent._append({"role": "user", "content": content})
    msgs = agent.messages()
    assert len(msgs) == 2
    assert msgs[1]["role"] == "user"
    assert isinstance(msgs[1]["content"], list)
    part_types = {p.get("type") for p in msgs[1]["content"] if isinstance(p, dict)}
    assert {"input_audio", "image_url"} <= part_types


def test_running_call_rechecks_video_at_ingress_and_before_tdm(hermes):
    async def run():
        call = api.local_live._LocalLiveCall(None, "work")
        settings = dict(hermes.config["voice"]["speech_server"])
        hermes.configs["work"] = {"voice": {"speech_server": settings}}
        sent = []

        async def record(text):
            sent.append(json.loads(text))

        relay = api.local_live_minicpm.LocalLiveMiniCPM(call, record, record, settings.copy(), omni_mode=True)
        call.video_server_url = api.speech_server.speech_server_target(settings)[0]
        relay.to_server = record
        relay.created = True
        sample = b"test-audio"
        blank = api.local_live_omni.blank_png_b64()
        camera = json.dumps({"type": "conduit.video.frame", "data": "QUJD", "source": "camera"})
        photo = json.dumps({"type": "conduit.video.frame", "data": "REVG", "pinned": True})
        await call.intercept(camera)
        await relay._emit_unit(sample)
        await call.intercept(photo)
        settings["video"] = False
        await relay._emit_unit(sample)
        await call.intercept(json.dumps({"type": "conduit.video.state", "active": True}))
        assert not call.video.active and not any("live video enabled" in x.get("content", "") for x in sent)
        await call.intercept(camera)
        await call.intercept(photo)
        assert await call.intercept(json.dumps({"type": "input_image_buffer.append", "image": "R0hJ"}))
        assert not call.video.active and not call.video.pinned_b64
        settings["video"] = True
        await relay._emit_unit(sample)
        await call.intercept(photo)
        await relay._emit_unit(sample)
        units = [x["input"] for x in sent if x["type"] == "input.append"]
        assert [u["video_frames"] for u in units] == [["QUJD"], [blank], [blank], ["REVG"]]
        assert all(base64.b64decode(u["audio_base64"]) == sample for u in units)
        assert any("Access to live video stopped" in x.get("content", "") for x in sent)
        relay.close()
        call.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["url_only", "replacement", "zero", "native", "plain", "slow", "audio_mode"])
def test_video_grant_belongs_to_dialled_transport(hermes, case):
    async def run():
        settings = hermes.config["voice"]["speech_server"]
        if case == "url_only":
            settings.pop("protocol")
            settings.pop("model")
            settings["url"] += "?model=minicpm-o"
        if case in ("native", "plain"):
            settings["own_model"] = case == "native"
            settings.pop("protocol")
            settings.pop("model")
        call = api.local_live._LocalLiveCall(None, "")
        call.video_server_url = api.speech_server.speech_server_target(settings)[0]
        if case in ("native", "plain"):
            if case == "native":
                call.own_model = types.SimpleNamespace(note=lambda _: asyncio.sleep(0))
            image = json.dumps({"type": "input_image_buffer.append", "image": "QUJD"})
            assert not await call.intercept(image)
            settings["video"] = False
            assert await call.intercept(image)
            return
        relay = api.local_live_minicpm.LocalLiveMiniCPM(call, None, None, settings.copy(), omni_mode=case != "audio_mode")
        if case == "replacement":
            settings["url"] = "ws://127.0.0.1:9000/v1/realtime"
        elif case == "zero":
            settings["video"] = 0
        elif case == "slow":
            call.video.add_frame("QUJD")
            async with call.video_lock:
                assert not await asyncio.wait_for(call.video_permitted(), 0.8)
            assert not call.video.active
            return
        assert await call.video_permitted() is (case == "url_only")
        relay.close()
    asyncio.run(run())


def test_plain_relay_does_not_borrow_an_unused_front_models_permission(hermes):
    async def run():
        settings = {"url": "ws://127.0.0.1:8000/realtime", "video": True}
        front = {"base_url": "http://127.0.0.1:8002/v1", "model": "vision", "vision": True}
        hermes.config["voice"] = {"speech_server": settings, "local_live": {"front_model": front}}
        call = api.local_live._LocalLiveCall(None, "")
        call.video_server_url = api.speech_server.speech_server_target(settings)[0]
        assert await call.video_permitted()
        settings["video"] = False
        await call.intercept(json.dumps({"type": "conduit.video.state", "active": True}))
        await call.intercept(json.dumps({"type": "conduit.video.frame", "data": "QUJD"}))
        assert (await call.video_permitted(), call.video.active, call.video.latest_b64) == (False, False, None)
        call.agent = api.local_live_agent._LocalLiveAgent("", [])
        assert await call.video_permitted()
        front["vision"] = False
        settings["video"] = True
        assert not await call.video_permitted()
    asyncio.run(run())


def test_active_video_read_is_scoped_and_never_returns_setup_keys(client, hermes, map_server):
    path = f"{BASE}/local-live/status?video_only=true"
    assert client.get(path).json() == {"ok": True, "video": False}
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        ws.send_json({"type": "conduit.agent", "instructions": "Test", "tools": AGENT_TOOLS})
        assert ws.receive_json()["type"] == "conduit.agent.ready"
        assert client.get(path).json() == {"ok": True, "video": True}
        assert client.get(path + "&profile=work").json()["video"] is False
        hermes.config["voice"]["speech_server"]["video"] = False
        assert client.get(path).json() == {"ok": True, "video": False}
        hermes.config["voice"]["speech_server"]["video"] = True
        assert client.get(path).json() == {"ok": True, "video": True}


def test_video_state_label_and_audio_mute_environmental_notes(hermes):
    """Video enable/source-switch/stop and mic mute/unmute emit deduplicated quiet notes."""
    vs = api.local_live_omni.LocalLiveVideoState()
    assert vs.set_state(True, "camera", "Studio Display Camera") == (
        "[Call environment: live video enabled — source: camera (Studio Display Camera).]"
    )
    # Re-announcing the same active state on reconnect emits no duplicate note.
    assert vs.set_state(True, "camera", "Studio Display Camera") is None
    assert vs.set_state(True, "camera", "iPhone Desk View Camera") == (
        "[Call environment: live video source switched to camera (iPhone Desk View Camera).]"
    )
    assert vs.set_state(True, "screen", "Entire Screen") == (
        "[Call environment: live video source switched to screen (Entire Screen).]"
    )
    assert vs.set_state(False, "screen") == api.local_live_omni.VIDEO_STOPPED_NOTE
    assert vs.set_state(False, "screen") is None


def test_tool_call_signature_canonicalizes_json_key_order():
    sig1 = api.local_live_agent._LocalLiveAgent._tool_call_signature("ask_thread", '{"b": 2, "a": 1}')
    sig2 = api.local_live_agent._LocalLiveAgent._tool_call_signature("ask_thread", '{ "a":1, "b" : 2 }')
    assert sig1 == sig2 == ("ask_thread", '{"a":1,"b":2}')


def test_redact_error_snippet_strips_tokens():
    raw = (
        b'{"error": "bad token Bearer secret123 and sk-abcXYZ999 api_key=foo", '
        b'"details": {"api_key": "supersecret", "client_secret": "topsecret", "access_token": "tok999"}}'
    )
    redacted = api.local_live_agent._redact_error_snippet(raw)
    for leaked in ("secret123", "sk-abcXYZ999", "foo", "supersecret", "topsecret", "tok999"):
        assert leaked not in redacted
    assert "[redacted]" in redacted


@pytest.mark.parametrize("raw,kept", [
    (rb'{"api_key": "abc,LEAK} LEAK", "code": 7}', '"code": 7'),
    (rb'{"client_secret": "ab\"LEAK", "code": 7}', '"code": 7'),
    (rb"{'password': 'ab LEAK', 'code': 7}", "'code': 7"),
    (b'{"code": 7, "token": "ab ' + b"LEAK " * 90, '"code": 7'),  # the snippet ends inside the value
    (b"bad api_key=abc,LEAK'LEAK given", "given"),
    (b"bad api_key=LEAK,token: LEAK given", "given"),
    (b"task-abc123 not found", "task-abc123 not found"),
])
def test_redact_error_snippet_takes_a_quoted_value_whole(raw, kept):
    redacted = api.local_live_agent._redact_error_snippet(raw)
    assert "LEAK" not in redacted and kept in redacted


@pytest.mark.parametrize("with_photo", [False, True, "replaced"])
def test_front_model_retries_once_on_transient_502(client, hermes, with_photo):
    requests = []
    attempts = {"chat": 0}

    class Flaky502Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            if self.path == "/v1/chat/completions":
                requests.append(body)
                front = hermes.config["voice"]["local_live"]["front_model"]
                if with_photo == "replaced":
                    front["base_url"] = "http://127.0.0.1:9001/v1"
                else:
                    front["vision"] = False
                attempts["chat"] += 1
                if attempts["chat"] == 1:
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(b"transient upstream 502")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {"choices": [{"index": 0, "delta": {"content": "Recovered after retry."}, "finish_reason": "stop"}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                return
            if self.path == "/v1/audio/speech":
                wav = _ieee_float32_wav([0.05, -0.05] * 200, rate=24_000)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav)))
                self.end_headers()
                self.wfile.write(wav)
                return
            self.send_response(404)
            self.end_headers()

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Flaky502Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        hermes.config = {
            "voice": {
                "speech_server": {"url": ""},
                "local_live": {
                    "front_model": {
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "model": "minicpm-o-5.5",
                        "audio_input": True,
                        "vision": bool(with_photo),
                        "speech_url": f"http://127.0.0.1:{port}/v1",
                        "speech_model": "minicpm-o-5.5-speech",
                    }
                },
            }
        }
        with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
            assert json.loads(ws.receive_text())["type"] == "session.created"
            ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "Be brief.", "tools": []}))
            assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 0}
            if with_photo:
                ws.send_json({"type": "conduit.video.frame", "data": "QUJD", "pinned": True})
            ws.send_text(json.dumps({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
            }))
            ws.send_text(json.dumps({"type": "response.create", "response": {}}))
            frames = _recv_until(ws, lambda f: f.get("type") == "response.done", limit=30)
            transcript = "".join(
                f["delta"] for f in frames if f.get("type") == "response.output_audio_transcript.delta"
            )
            assert "Recovered after retry." in transcript
            assert attempts["chat"] == 2
            assert (b"image_url" in requests[0]) is bool(with_photo)
            assert b"image_url" not in requests[1] and b"Hello" in requests[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_front_model_502_retry_exhausted_falls_back_to_hermes(client, hermes):
    attempts = {"chat": 0}

    class Always502Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            if self.path == "/v1/chat/completions":
                attempts["chat"] += 1
                self.send_response(502)
                self.end_headers()
                self.wfile.write(b"upstream 502")
                return
            if self.path == "/v1/audio/speech":
                wav = _ieee_float32_wav([0.05, -0.05] * 200, rate=24_000)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav)))
                self.end_headers()
                self.wfile.write(wav)
                return
            self.send_response(404)
            self.end_headers()

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Always502Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        hermes.config = {
            "voice": {
                "speech_server": {"url": ""},
                "local_live": {
                    "front_model": {
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "model": "minicpm-o-5.5",
                        "audio_input": True,
                        "vision": False,
                        "speech_url": f"http://127.0.0.1:{port}/v1",
                        "speech_model": "minicpm-o-5.5-speech",
                    }
                },
            }
        }
        with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
            assert json.loads(ws.receive_text())["type"] == "session.created"
            ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "Be brief.", "tools": []}))
            assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 0}
            ws.send_text(json.dumps({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fallback please"}]},
            }))
            ws.send_text(json.dumps({"type": "response.create", "response": {}}))
            frames = _recv_until(ws, lambda f: f.get("type") == "conduit.turn", limit=25)
            turn_id = frames[-1]["turn_id"]
            ws.send_text(json.dumps({"type": "conduit.turn.delta", "turn_id": turn_id, "text": "Hermes answered."}))
            ws.send_text(json.dumps({"type": "conduit.turn.done", "turn_id": turn_id}))
            done_frames = _recv_until(ws, lambda f: f.get("type") == "response.done", limit=30)
            transcript = "".join(
                f["delta"] for f in (frames + done_frames) if f.get("type") == "response.output_audio_transcript.delta"
            )
            assert attempts["chat"] == 2
            assert "Hermes answered." in transcript
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_direct_omni_audio_state_mute_unmute_notes_and_vad_flush(client, hermes, flare_dual_http):
    """conduit.audio.state emits deduplicated mute/unmute environmental notes and
    flushes buffered direct-omni speech when muted."""
    hermes.config = {
        "voice": {
            "speech_server": {"url": ""},
            "local_live": {
                "front_model": {
                    "base_url": flare_dual_http.base_url,
                    "model": "minicpm-o-5.5",
                    "audio_input": True,
                    "vision": False,
                    "speech_url": flare_dual_http.base_url,
                    "speech_model": "minicpm-o-5.5-speech",
                }
            },
        }
    }
    with client.websocket_connect(f"{BASE}/local-live/socket") as ws:
        assert json.loads(ws.receive_text())["type"] == "session.created"
        ws.send_text(json.dumps({"type": "conduit.agent", "instructions": "Be brief.", "tools": []}))
        assert json.loads(ws.receive_text()) == {"type": "conduit.agent.ready", "tools": 0}

        # Send mute, duplicate mute (no-op), then unmute.
        ws.send_text(json.dumps({"type": "conduit.audio.state", "muted": True}))
        ws.send_text(json.dumps({"type": "conduit.audio.state", "muted": True}))
        ws.send_text(json.dumps({"type": "conduit.audio.state", "muted": False}))

        # Trigger a text turn so we can inspect the agent's accumulated history in flare_dual_http.
        flare_dual_http.chat_requests.clear()
        ws.send_text(json.dumps({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Can you hear me?"}]},
        }))
        ws.send_text(json.dumps({"type": "response.create", "response": {}}))
        _recv_until(ws, lambda f: f.get("type") == "response.done", limit=30)

    assert len(flare_dual_http.chat_requests) >= 1
    contents = [m.get("content") for m in flare_dual_http.chat_requests[0]["messages"] if m.get("role") == "user"]
    mute_notes = [c for c in contents if isinstance(c, str) and "user muted" in c.lower()]
    unmute_notes = [c for c in contents if isinstance(c, str) and "user unmuted" in c.lower()]
    assert len(mute_notes) == 1
    assert len(unmute_notes) == 1







