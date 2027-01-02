"""Tests for Local Live Wave 3:
- Freeze + Tap-to-Point / Annotate ("Circle & Ask") schema, cues, history, and MiniCPM standalone events
- Full-duplex voice-activated barge-in race fixes (agent history ordering, direct-omni transcript/ready cancel,
  MiniCPM stale-delta suppression, utterance_audio reset on input_audio_buffer.clear)
- Visual memory rollups (bounded, redacted, append-only notes, strict #2200/#2195 epoch & revoke gating)."""

from __future__ import annotations

import array
import asyncio
import base64
import contextlib
import importlib.util
import json
import math
import struct
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location("conduit_plugin_api_wave3", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_plugin_api()


def _sine_pcm16(rate: int, seconds: float, amp: int = 8000, freq: float = 440.0) -> bytes:
    count = int(rate * seconds)
    samples = array.array(
        "h",
        (int(amp * math.sin(2.0 * math.pi * freq * (i / float(rate)))) for i in range(count)),
    )
    return samples.tobytes()


@pytest.fixture
def hermes_cfg(monkeypatch):
    state = types.SimpleNamespace(
        config={
            "voice": {
                "speech_server": {
                    "url": "ws://127.0.0.1:8000/v1/realtime",
                    "model": "minicpm-o5-5-realtime",
                    "own_model": True,
                    "protocol": "map.realtime",
                    "video": True,
                },
                "local_live": {
                    "front_model": {
                        "base_url": "http://127.0.0.1:8010/v1",
                        "model": "minicpm-o-5.5",
                        "audio_input": True,
                        "vision": True,
                        "speech_url": "http://127.0.0.1:8011/v1",
                    }
                },
            }
        },
        profile=None,
    )

    @contextlib.contextmanager
    def scope(profile):
        prev, state.profile = state.profile, profile
        try:
            yield
        finally:
            state.profile = prev

    config_mod = types.ModuleType("hermes_cli.config")
    config_mod.load_config = lambda: state.config
    config_mod.get_env_value = lambda key: None
    profiles_mod = types.ModuleType("hermes_cli.web_server_profiles")
    profiles_mod._config_profile_scope = scope

    for name, mod in {
        "hermes_cli": types.ModuleType("hermes_cli"),
        "hermes_cli.config": config_mod,
        "hermes_cli.web_server_profiles": profiles_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return state


# --- 1. Freeze + Tap-to-Point / Annotate ("Circle & Ask") --------------------


def test_annotated_frame_caption_sanitization_cue_and_history_normalization(hermes_cfg):
    async def run():
        call = api.local_live._LocalLiveCall(None, "")
        call.agent = api.local_live_agent._LocalLiveAgent("Be concise.", [])

        long_caption = "  check\n\tthe   red LED  " + ("x" * 300)
        assert await call.intercept(json.dumps({
            "type": "conduit.video.frame",
            "data": "QUJD",
            "mime_type": "image/jpeg",
            "pinned": True,
            "source": "photo",
            "annotated": True,
            "caption": long_caption,
        }))
        assert call.video.pinned_annotated is True
        assert "\n" not in call.video.pinned_caption
        assert "\t" not in call.video.pinned_caption
        assert len(call.video.pinned_caption) == 240
        assert call.video.pinned_caption.startswith("check the red LED ")

        frame, cue, was_pinned = call.video.take_for_turn_with_cue()
        assert frame == ("QUJD", "image/jpeg", "photo")
        assert was_pinned is True
        assert cue.startswith("[Annotated frame: check the red LED ")
        assert call.video.pinned_b64 is None
        assert call.video.pinned_annotated is False
        assert call.video.pinned_caption == ""

        # Silent turn (no text, only WAV + annotated frame) still gets the cue!
        wav = api.local_live_omni.pcm16_to_wav(_sine_pcm16(16_000, 0.25), 16_000)
        silent_parts = api.local_live_omni.build_multimodal_user_content("", wav, frame, annotation_cue=cue)
        text_parts = [p["text"] for p in silent_parts if p.get("type") == "text"]
        assert text_parts == [cue]

        # Spoken/typed turn prepends the cue before the user's question.
        spoken_parts = api.local_live_omni.build_multimodal_user_content(
            "What is that resistor?", None, frame, annotation_cue="[Annotated frame: red resistor]"
        )
        assert [p["text"] for p in spoken_parts if p.get("type") == "text"] == [
            "[Annotated frame: red resistor] What is that resistor?"
        ]

        # Empty caption with annotated=True gets the default highlight cue.
        assert await call.intercept(json.dumps({
            "type": "input_image_buffer.append",
            "image": "REVG",
            "annotated": True,
            "caption": "",
        }))
        _, default_cue, _ = call.video.take_for_turn_with_cue()
        assert default_cue == api.local_live_omni.DEFAULT_ANNOTATED_CUE

        # Normalized history preserves the compact annotation cue instead of generic live video text.
        entry = {"role": "user", "content": spoken_parts}
        api.local_live_agent._LocalLiveAgent.replace_user_message_text(
            entry,
            "What is that resistor?",
            had_visual=True,
            annotation_cue="[Annotated frame: red resistor]",
        )
        assert entry["content"] == "[Shared annotated frame: red resistor] What is that resistor?"

        # revoke_video clears pinned_annotated & pinned_caption.
        assert await call.intercept(json.dumps({
            "type": "conduit.video.frame",
            "data": "QUJD",
            "annotated": True,
            "caption": "circle here",
        }))
        assert call.video.pinned_annotated is True
        call.revoke_video()
        assert call.video.pinned_b64 is None
        assert call.video.pinned_annotated is False
        assert call.video.pinned_caption == ""
        call.close()

    asyncio.run(run())


def test_minicpm_emit_unit_sends_standalone_event_for_annotated_pinned_frame(hermes_cfg):
    async def run():
        settings = hermes_cfg.config["voice"]["speech_server"]
        call = api.local_live._LocalLiveCall(None, "")
        call.video_server_url = api.speech_server.speech_server_target(settings)[0]
        sent: List[Dict[str, Any]] = []

        async def record(text: str) -> None:
            sent.append(json.loads(text))

        relay = api.local_live_minicpm.LocalLiveMiniCPM(call, record, record, settings.copy(), omni_mode=True)
        relay.to_server = record
        relay.created = True

        assert await call.intercept(json.dumps({
            "type": "conduit.video.frame",
            "data": "QUJD",
            "pinned": True,
            "source": "photo",
            "annotated": True,
            "caption": "circled capacitor C14",
        }))
        await relay._emit_unit(b"\x00" * 64)

        appends = [m for m in sent if m.get("type") == "input.append"]
        events = [m for m in sent if m.get("type") == "input.standalone_event"]
        assert len(appends) == 1
        assert appends[0]["input"]["video_frames"] == ["QUJD"]
        assert events == [{"type": "input.standalone_event", "content": "[Annotated frame: circled capacitor C14]"}]
        assert call.video.pinned_b64 is None
        assert call.video.pinned_annotated is False
        assert call.video.pinned_caption == ""
        relay.close()
        call.close()

    asyncio.run(run())


# --- 2. Full-Duplex Voice-Activated Barge-In hardening -----------------------


def test_agent_reply_cancelled_unwind_preserves_history_alternation(monkeypatch):
    """When Turn 2 starts before cancelled Turn 1 finishes unwinding, Turn 1's
    partial assistant message is inserted right after Turn 1's user message,
    never appended after Turn 2's user message."""

    async def run():
        agent = api.local_live_agent._LocalLiveAgent("Be concise.", [])
        call = types.SimpleNamespace(profile="", video=None, utterance_audio=None, video_epoch=0)
        target = ("http://127.0.0.1:8010/v1/chat/completions", "fast", "", None, {})

        t1_yielded = asyncio.Event()
        release_t1 = asyncio.Event()

        async def fake_stream(t, messages, tools, **kwargs):
            last_user = [m for m in messages if m.get("role") == "user"][-1]["content"]
            if last_user == "First question":
                yield "text", "Partial first answer"
                await release_t1.wait()
                yield "text", " never reached"
            else:
                yield "text", "Second answer"

        monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", fake_stream)

        async def run_turn_1():
            gen = agent.reply(call, "First question", target)
            try:
                first_chunk = await gen.__anext__()
                assert first_chunk == "Partial first answer"
                t1_yielded.set()
                await release_t1.wait()
                with contextlib.suppress(StopAsyncIteration):
                    await gen.__anext__()
            finally:
                await gen.aclose()

        t1 = asyncio.create_task(run_turn_1())
        await t1_yielded.wait()

        # Barge-in: Turn 2 starts while Turn 1 is still open and paused!
        t2_chunks = []
        async for chunk in agent.reply(call, "Second question", target):
            t2_chunks.append(chunk)
        assert "".join(t2_chunks) == "Second answer"

        # Now Turn 1 unwinds into its finally block.
        release_t1.set()
        await t1

        roles_and_contents = [(m["role"], m["content"]) for m in agent.history]
        assert roles_and_contents == [
            ("user", "First question"),
            ("assistant", "Partial first answer"),
            ("user", "Second question"),
            ("assistant", "Second answer"),
        ]

    asyncio.run(run())


def test_direct_omni_barge_in_cancels_transcript_task_and_ready_task(hermes_cfg, monkeypatch):
    async def run():
        sent: List[Dict[str, Any]] = []

        class FakeWS:
            async def send_text(self, text: str) -> None:
                sent.append(json.loads(text))

        call = api.local_live._LocalLiveCall(FakeWS(), "")
        call.agent = api.local_live_agent._LocalLiveAgent("Be concise.", [])
        relay = api.local_live_omni.LocalLiveDirectOmniRelay(call.ws, call, "")

        # 1. Cancelled _answer_utterance cancels transcript_task instead of awaiting it or leaking events.
        transcribe_cancelled = asyncio.Event()
        stream_started = asyncio.Event()
        stream_release = asyncio.Event()

        async def slow_transcribe(target, wav_bytes):
            try:
                await asyncio.sleep(30.0)
                return "stale transcript that must never appear"
            except asyncio.CancelledError:
                transcribe_cancelled.set()
                raise

        async def slow_stream(target, messages, tools, **kwargs):
            yield "text", "Starting reply."
            stream_started.set()
            await stream_release.wait()

        async def fake_tts(profile, text):
            return b"\x00\x00" * 100

        monkeypatch.setattr(api.local_live_omni, "transcribe_utterance", slow_transcribe)
        monkeypatch.setattr(api.local_live_omni, "synthesize_speech", fake_tts)
        monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", slow_stream)

        wav = api.local_live_omni.pcm16_to_wav(_sine_pcm16(16_000, 0.3), 16_000)
        gen = relay.reply_gen
        relay.reply_task = asyncio.create_task(relay._answer_utterance(gen, wav))
        await asyncio.wait_for(stream_started.wait(), timeout=2.0)

        # Simulate barge-in cancel.
        relay.in_speech = True
        relay.pcm24_buf.extend(b"\x01\x02" * 50)
        await relay._cancel_reply_async()
        stream_release.set()
        await asyncio.wait_for(transcribe_cancelled.wait(), timeout=2.0)
        assert not any(
            e.get("type") == "conversation.item.input_audio_transcription.completed" for e in sent
        )

        # 2. _handle_ready is tracked and cancelled cleanly on barge-in (cancels its conduit.turn).
        sent.clear()
        ready_gen = relay.reply_gen
        relay.ready_task = asyncio.create_task(relay._handle_ready("conduit-ready-abc", ready_gen))
        # Wait until conduit.turn is sent.
        for _ in range(50):
            if any(e.get("type") == "conduit.turn" for e in sent):
                break
            await asyncio.sleep(0.01)
        assert any(e.get("type") == "conduit.turn" for e in sent)

        await relay._cancel_reply_async()
        await asyncio.sleep(0.02)
        assert any(e.get("type") == "conduit.turn.cancel" for e in sent)
        assert not any(e.get("type") == "response.created" for e in sent)
        call.close()

    asyncio.run(run())


def test_minicpm_suppresses_stale_deltas_after_cancel_until_end_or_commit(hermes_cfg):
    async def run():
        settings = hermes_cfg.config["voice"]["speech_server"]
        call = api.local_live._LocalLiveCall(None, "")
        client_events: List[Dict[str, Any]] = []
        upstream_events: List[Dict[str, Any]] = []

        async def to_client(text: str) -> None:
            client_events.append(json.loads(text))

        async def to_server(text: str) -> None:
            upstream_events.append(json.loads(text))

        relay = api.local_live_minicpm.LocalLiveMiniCPM(call, to_client, to_client, settings.copy(), omni_mode=False)
        relay.to_server = to_server
        relay.created = True

        # Active spoken response starts.
        f32_audio = base64.b64encode(struct.pack("<4f", 0.2, -0.2, 0.1, -0.1)).decode("ascii")
        await relay.from_server(json.dumps({"type": "response.spoken.delta", "text": "Hello", "audio": f32_audio}))
        assert relay.speaking is True
        assert any(e.get("type") == "response.created" for e in client_events)

        # Client cancels (response.cancel).
        client_events.clear()
        await relay.from_client(json.dumps({"type": "response.cancel"}))
        assert relay.speaking is False
        assert relay._suppress_cancelled_deltas is True
        assert any(e.get("type") == "response.done" and e["response"]["status"] == "cancelled" for e in client_events)

        # Stale in-flight spoken/output deltas from the cancelled turn MUST be dropped!
        client_events.clear()
        await relay.from_server(json.dumps({"type": "response.spoken.delta", "text": " stale", "audio": f32_audio}))
        await relay.from_server(json.dumps({"type": "response.output.delta", "kind": "text", "text": " stale2"}))
        await relay.from_server(json.dumps({"type": "response.output.delta", "kind": "audio", "audio": f32_audio}))
        assert client_events == []
        assert relay.speaking is False

        # Upstream emits response.spoken.end -> clears suppression without emitting a second response.done.
        await relay.from_server(json.dumps({"type": "response.spoken.end", "reason": "turn_eos", "full_text": "Hello stale"}))
        assert relay._suppress_cancelled_deltas is False
        assert client_events == []

        # Next turn's spoken delta starts a fresh response normally!
        await relay.from_server(json.dumps({"type": "response.spoken.delta", "text": "New answer", "audio": f32_audio}))
        assert relay.speaking is True
        assert any(e.get("type") == "response.created" for e in client_events)

        # Also test clearing via response.unit.committed after RMS barge-in.
        loud_b64 = base64.b64encode(_sine_pcm16(24_000, 0.1, amp=14_000)).decode("ascii")
        await relay.from_client(json.dumps({"type": "input_audio_buffer.append", "audio": loud_b64}))
        assert relay._suppress_cancelled_deltas is True
        client_events.clear()
        await relay.from_server(json.dumps({"type": "response.spoken.delta", "text": "more stale"}))
        assert client_events == []
        await relay.from_server(json.dumps({"type": "response.unit.committed"}))
        assert relay._suppress_cancelled_deltas is False
        await relay.from_server(json.dumps({"type": "response.spoken.delta", "text": "After commit"}))
        assert relay.speaking is True
        assert any(e.get("type") == "response.output_audio_transcript.delta" for e in client_events)

        relay.close()
        call.close()

    asyncio.run(run())


def test_input_audio_buffer_clear_resets_utterance_audio():
    async def run():
        call = api.local_live._LocalLiveCall(None, "")
        chunk_b64 = base64.b64encode(_sine_pcm16(24_000, 0.3, amp=6000)).decode("ascii")
        assert await call.intercept(json.dumps({"type": "input_audio_buffer.append", "audio": chunk_b64})) is False
        assert len(call.utterance_audio._pcm16_16k) > 0

        assert await call.intercept(json.dumps({"type": "input_audio_buffer.clear"})) is False
        assert len(call.utterance_audio._pcm16_16k) == 0
        assert call.utterance_audio.take_wav() is None
        call.close()

    asyncio.run(run())


# --- 3. Visual Memory Rollups ------------------------------------------------


def test_visual_memory_rollups_bounded_redacted_and_gated_by_revoke_and_epoch(hermes_cfg):
    async def run():
        call = api.local_live._LocalLiveCall(None, "")
        call.agent = api.local_live_agent._LocalLiveAgent("Be concise.", [])

        # 1. Bounded to 6 entries, <= 240 chars, secrets & raw base64 stripped.
        huge_b64 = "A" * 120
        epoch = call.video_epoch
        for i in range(8):
            note = await call.record_visual_rollup(
                epoch,
                source="photo",
                annotation_cue=f"[Annotated frame: item {i} Bearer secret_tok_{i} data:image/jpeg;base64,{huge_b64}]",
                answer_excerpt=f"Identified part {i} with api_key=sk-supersecret{i} and " + ("detail " * 40),
            )
            assert note is not None
            assert note.startswith("[Visual memory rollup: ")
            assert f"secret_tok_{i}" not in note
            assert f"sk-supersecret{i}" not in note
            assert huge_b64 not in note
            assert "\n" not in note
            assert len(call.video.rollups[-1]) <= api.local_live_omni.VISUAL_ROLLUP_MAX_ENTRY_CHARS

        assert len(call.video.rollups) == api.local_live_omni.VISUAL_ROLLUP_MAX_ENTRIES == 6
        assert all("item 0" not in r and "item 1" not in r for r in call.video.rollups)
        assert any("item 7" in r for r in call.video.rollups)

        # Agent history received append-only rollup notes (never mutating prior history).
        rollup_notes = [
            m["content"] for m in call.agent.history
            if m.get("role") == "user" and isinstance(m.get("content"), str) and m["content"].startswith("[Visual memory rollup:")
        ]
        assert len(rollup_notes) == 8

        # 2. Stale video_epoch is rejected even when video is still permitted.
        assert await call.record_visual_rollup(epoch - 1, source="photo", annotation_cue="stale") is None

        # 3. revoke_video() clears all rollups immediately and bumps video_epoch.
        call.revoke_video()
        assert len(call.video.rollups) == 0
        assert call.video_epoch == epoch + 1
        assert await call.record_visual_rollup(epoch, source="photo", annotation_cue="after revoke") is None

        # 4. Disabling vision in config (#2200) blocks rollup recording even with current epoch.
        hermes_cfg.config["voice"]["local_live"]["front_model"]["vision"] = False
        assert await call.record_visual_rollup(call.video_epoch, source="photo", annotation_cue="blocked") is None
        assert len(call.video.rollups) == 0
        call.close()

    asyncio.run(run())


def test_agent_reply_emits_visual_memory_rollup_after_pinned_annotated_turn(hermes_cfg, monkeypatch):
    async def run():
        call = api.local_live._LocalLiveCall(None, "")
        call.agent = api.local_live_agent._LocalLiveAgent("Be concise.", [])
        target = ("http://127.0.0.1:8010/v1/chat/completions", "minicpm-o-5.5", "", None, {})

        assert await call.intercept(json.dumps({
            "type": "conduit.video.frame",
            "data": "QUJD",
            "pinned": True,
            "source": "photo",
            "annotated": True,
            "caption": "blue jumper J3",
        }))

        async def fake_stream(t, messages, tools, **kwargs):
            yield "text", "That is the CMOS reset jumper J3."

        monkeypatch.setattr(api.local_live_agent, "_local_live_front_stream", fake_stream)

        chunks = []
        async for chunk in call.agent.reply(call, "What is this?", target):
            chunks.append(chunk)
        assert "".join(chunks) == "That is the CMOS reset jumper J3."

        assert len(call.video.rollups) == 1
        assert "blue jumper J3" in call.video.rollups[0]
        assert "CMOS reset jumper J3" in call.video.rollups[0]
        assert any(
            m.get("role") == "user"
            and isinstance(m.get("content"), str)
            and m["content"].startswith("[Visual memory rollup:")
            and "blue jumper J3" in m["content"]
            for m in call.agent.history
        )
        call.close()

    asyncio.run(run())
