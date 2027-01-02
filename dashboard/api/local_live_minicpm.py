"""Local Live on a MiniCPM-o 5.5 ``map.realtime`` WebSocket server (Flare
``minicpmo-flare-realtime`` and OpenBMB ``minicpmo-serve``)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import collections
import contextlib
import json
import time
import urllib.parse
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from . import core, local_live, local_live_agent, local_live_omni, local_live_read_back, speech_server

logger = core.logger

MAP_REALTIME_SUBPROTOCOL = "map.realtime"
MAP_API_KEY_PREFIX = "map-api-key."
MINICPM_DEFAULT_MODEL = "minicpm-o5-5-realtime"
TDM_UNIT_SAMPLES_16K = 16_000
TDM_UNIT_F32_BYTES = TDM_UNIT_SAMPLES_16K * 4
TDM_PACER_INTERVAL_S = 1.0
TDM_SILENCE_F32_B64 = base64.b64encode(b"\x00" * TDM_UNIT_F32_BYTES).decode("ascii")
MINICPM_BARGE_IN_RMS = 340.0
MINICPM_READY_TIMEOUT_S = 10.0
MINICPM_MAX_CALL_IDS = 256


def is_minicpm_protocol(settings: Optional[Dict[str, Any]] = None, url: str = "") -> bool:
    """True when ``voice.speech_server`` names a MiniCPM ``map.realtime`` server."""
    if settings is None:
        settings = speech_server._speech_server_settings()
    proto = str(settings.get("protocol") or "").strip().lower()
    if proto in ("map.realtime", "minicpm", "minicpm-o"):
        return True
    model = str(settings.get("model") or "").strip().lower()
    if "minicpm" in model:
        return True
    if url:
        parsed = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if "minicpm" in (query.get("model") or "").lower():
            return True
        if (query.get("mode") or "").lower() in ("audio", "omni") and parsed.path.rstrip("/").endswith("/realtime"):
            return True
    return False


def speech_server_supports_video(settings: Optional[Dict[str, Any]] = None, url: str = "") -> bool:
    """True when the configured speech server accepts live video / still frames."""
    if settings is None:
        settings = speech_server._speech_server_settings()
    explicit = settings.get("video")
    if explicit is False or (isinstance(explicit, str) and explicit.strip().lower() in ("0", "false", "no", "off")):
        return False
    if local_live_omni._as_bool(explicit):
        return True
    return "video" not in settings and is_minicpm_protocol(settings, url)


def subprotocols_for(settings: Optional[Dict[str, Any]] = None, url: str = "") -> Optional[List[str]]:
    """WebSocket subprotocols to offer when dialing the speech server, or None."""
    if is_minicpm_protocol(settings, url):
        return [MAP_REALTIME_SUBPROTOCOL]
    return None


def dial_url(url: str, settings: Optional[Dict[str, Any]] = None, *, omni: bool = False) -> str:
    """Ensures a MiniCPM ``map.realtime`` URL carries ``model`` and ``mode``."""
    if not is_minicpm_protocol(settings, url):
        return url
    parts = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    keys = {k for k, _ in pairs}
    if "model" not in keys:
        model = speech_server.speech_server_model(settings) if settings is not None else ""
        pairs.append(("model", model or MINICPM_DEFAULT_MODEL))
    if "mode" not in keys:
        pairs.append(("mode", "omni" if omni else "audio"))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(pairs)))


def abilities_from_first_event(parsed: Any, settings: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Recognizes ``session.queue_done`` from a ``map.realtime`` server during
    ``POST /speech-server/test``."""
    if not isinstance(parsed, dict) or parsed.get("type") != "session.queue_done":
        return None
    if settings is None:
        settings = speech_server._speech_server_settings()
    model = speech_server.speech_server_model(settings)
    voice = speech_server.speech_server_voice(settings)
    return {
        "model": model or MINICPM_DEFAULT_MODEL,
        "voice": voice or None,
        "answers_alone": True,
        "protocol": MAP_REALTIME_SUBPROTOCOL,
        "video": speech_server_supports_video(settings),
    }


def _reference_wav_b64(settings: Optional[Dict[str, Any]] = None) -> str:
    """Returns a 16 kHz mono WAV (base64) for ``session.init.tts_prompt_audio``."""
    if settings is None:
        settings = speech_server._speech_server_settings()
    ref_path = str(settings.get("ref_audio_file") or "").strip()
    if ref_path:
        try:
            import os
            import stat
            expanded = os.path.expanduser(ref_path)
            if not speech_server._speech_server_key_file_pinned("voice.speech_server.ref_audio_file") and (
                speech_server._speech_server_key_file_refused(expanded)
                or speech_server._speech_server_key_file_refused(os.path.realpath(expanded))
            ):
                raise ValueError("refused path")
            fd = os.open(expanded, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as handle:
                if stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raw = handle.read(4 * 1024 * 1024)
                    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
                        return base64.b64encode(raw).decode("ascii")
        except Exception as exc:
            logger.warning("MiniCPM ref_audio_file could not be used (%s); using built-in reference WAV",
                           type(exc).__name__)
    return local_live_omni.default_ref_wav_b64()


class LocalLiveMiniCPM:
    """Translates Conduit's OpenAI-Realtime ``/local-live/socket`` session onto
    MiniCPM-o 5.5's 1 s TDM ``map.realtime`` full-duplex WebSocket protocol."""

    def __init__(self, call: Any, to_client: Callable[[str], Awaitable[None]],
                 fail: Callable[[str], Awaitable[None]], settings: Dict[str, Any],
                 *, omni_mode: bool = False, clock: Callable[[], float] = time.monotonic) -> None:
        self.call = call
        self.to_client = to_client
        self.fail = fail
        self.settings = settings
        self.omni_mode = omni_mode
        self.clock = clock
        self.to_server: Optional[Callable[[str], Awaitable[None]]] = None
        self.close_server: Optional[Callable[[], Awaitable[None]]] = None

        self.queue_done = False
        self.init_sent = False
        self.created = False
        self.client_updated = False
        self.session_update: Optional[Dict[str, Any]] = None

        self.f32_buf = bytearray()
        self.unit_counter = 0
        self.last_unit_at = 0.0
        self.pending_work = 0  # in-flight tool calls or queued events needing TDM ticks
        self.speaking = False
        self._suppress_cancelled_deltas = False
        self._pending_visual_rollup: Optional[Tuple[int, str, str]] = None
        self.response_id: Optional[str] = None
        self.item_id: Optional[str] = None
        self.spoken_text_parts: List[str] = []
        self.seen_calls: "collections.OrderedDict[str, None]" = collections.OrderedDict()
        self.pending_text_turn = ""
        self.tasks: Set["asyncio.Task[Any]"] = set()
        self.pacer_task: Optional["asyncio.Task[None]"] = None
        self.init_wait_task: Optional["asyncio.Task[None]"] = None
        self.closed = False
        call.own_model = self

    def attach(self, to_server: Callable[[str], Awaitable[None]],
               close_server: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        self.to_server = to_server
        self.close_server = close_server
        if self.pacer_task is None:
            self.pacer_task = asyncio.create_task(self._pacer_loop())

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.pacer_task is not None:
            self.pacer_task.cancel()
        if self.init_wait_task is not None:
            self.init_wait_task.cancel()
        for task in list(self.tasks):
            task.cancel()
        if self.to_server is not None and self.init_sent:
            with contextlib.suppress(Exception):
                close_task = asyncio.ensure_future(self.to_server(json.dumps({"type": "session.close"})))
                local_live._local_live_tasks.add(close_task)
                close_task.add_done_callback(local_live._local_live_task_done)

    def passed_on(self, text: str) -> str:
        return text

    async def agent_changed(self) -> None:
        await self._maybe_init()

    async def note(self, text: Any) -> None:
        if self.closed or not isinstance(text, str) or not text.strip():
            return
        words = text.strip()[:local_live_agent.LOCAL_LIVE_AGENT_MAX_NOTE_CHARS]
        if self.created:
            await self._send_upstream({"type": "input.standalone_event", "content": words})

    async def _maybe_init(self) -> None:
        if self.closed or self.init_sent or not self.queue_done or self.session_update is None:
            return
        agent = getattr(self.call, "agent", None)
        if agent is None:
            if self.init_wait_task is None:
                self.init_wait_task = asyncio.create_task(self._wait_for_agent())
            return
        if self.init_wait_task is not None:
            self.init_wait_task.cancel()
            self.init_wait_task = None
        self.init_sent = True
        profile = getattr(self.call, "profile", None)
        if isinstance(profile, str):
            local_live._local_live_answered_alone.pop(profile, None)
        payload: Dict[str, Any] = {
            "fc_duplex": True,
            "generate_audio": True,
            "tts_prompt_audio": _reference_wav_b64(self.settings),
            "system_prompt": agent.instructions or "You are operating in duplex Agent mode.",
            "tools": list(agent.tools),
        }
        await self._send_upstream({"type": "session.init", "payload": payload})

    async def _wait_for_agent(self) -> None:
        try:
            await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            return
        if self.closed or self.init_sent:
            return
        if getattr(self.call, "agent", None) is not None:
            await self._maybe_init()
            return
        await self.fail(
            "MiniCPM-o 5.5 Realtime answers Live > Local calls with its own model. "
            "Start the call from Live > Local in Conduit."
        )

    async def _emit_unit(self, f32_chunk: bytes) -> None:
        if self.closed or not self.created:
            return
        self.unit_counter += 1
        self.last_unit_at = self.clock()
        unit_input: Dict[str, Any] = {
            "input_id": f"u{self.unit_counter}",
            "audio_base64": base64.b64encode(f32_chunk).decode("ascii"),
        }
        annotation_cue = ""
        if self.omni_mode:
            video = self.call.video
            frame_b64 = None
            was_pinned = False
            frame_source = ""
            video_epoch = getattr(self.call, "video_epoch", None)
            if (video.active or video.pinned_b64) and await self.call.video_permitted():
                frame_b64, annotation_cue, was_pinned, frame_source = video.current_for_tdm_with_cue()
                if was_pinned and video_epoch is not None and video_epoch == getattr(self.call, "video_epoch", None):
                    self._pending_visual_rollup = (video_epoch, frame_source, annotation_cue)
            frame_b64 = frame_b64 or local_live_omni.blank_png_b64()
            unit_input["video_frames"] = [frame_b64]
        await self._send_upstream({"type": "input.append", "input": unit_input})
        if annotation_cue and self.created and not self.closed:
            await self._send_upstream({"type": "input.standalone_event", "content": annotation_cue})

    async def _pacer_loop(self) -> None:
        """Keeps 1 s TDM ticks flowing while MiniCPM is actively speaking or
        digesting a tool result and the client's microphone is echo-gated."""
        try:
            while not self.closed:
                await asyncio.sleep(0.25)
                if not self.created or self.closed:
                    continue
                if (self.speaking or self.pending_work > 0) and (
                    self.clock() - self.last_unit_at >= TDM_PACER_INTERVAL_S
                ):
                    if len(self.f32_buf) >= TDM_UNIT_F32_BYTES:
                        chunk = bytes(self.f32_buf[:TDM_UNIT_F32_BYTES])
                        del self.f32_buf[:TDM_UNIT_F32_BYTES]
                    elif self.f32_buf:
                        pad = TDM_UNIT_F32_BYTES - len(self.f32_buf)
                        chunk = bytes(self.f32_buf) + (b"\x00" * pad)
                        self.f32_buf.clear()
                    else:
                        chunk = b"\x00" * TDM_UNIT_F32_BYTES
                    if self.pending_work > 0 and not self.speaking:
                        self.pending_work = max(0, self.pending_work - 1)
                    await self._emit_unit(chunk)
        except asyncio.CancelledError:
            return

    async def from_client(self, text: str) -> bool:
        """Consumes every client frame and translates it to ``map.realtime``."""
        if self.closed:
            return True
        try:
            frame = json.loads(text)
        except (ValueError, RecursionError):
            return True
        if not isinstance(frame, dict):
            return True
        kind = frame.get("type")
        if kind == "session.update":
            self.session_update = frame
            await self._maybe_init()
            if self.created and not self.client_updated:
                self.client_updated = True
                await self._send_client({"type": "session.updated", "session": frame.get("session") or {}})
            return True
        if kind == "input_audio_buffer.append":
            audio_b64 = frame.get("audio")
            if isinstance(audio_b64, str) and audio_b64:
                try:
                    pcm24 = base64.b64decode(audio_b64)
                except (binascii.Error, ValueError):
                    return True
                if self.speaking and local_live_omni.pcm16_rms(pcm24) >= MINICPM_BARGE_IN_RMS:
                    await self._finish_spoken_response(cancelled=True)
                    await self._send_client({"type": "input_audio_buffer.speech_started"})
                    await self._send_client({"type": "output_audio_buffer.cleared"})
                pcm16 = local_live_omni.pcm16_24k_to_16k(pcm24)
                self.f32_buf.extend(local_live_omni.pcm16_to_f32(pcm16))
                if not self.created:
                    max_pre_init = TDM_UNIT_F32_BYTES * 2
                    if len(self.f32_buf) > max_pre_init:
                        del self.f32_buf[:len(self.f32_buf) - max_pre_init]
                while self.created and len(self.f32_buf) >= TDM_UNIT_F32_BYTES:
                    chunk = bytes(self.f32_buf[:TDM_UNIT_F32_BYTES])
                    del self.f32_buf[:TDM_UNIT_F32_BYTES]
                    await self._emit_unit(chunk)
            return True
        if kind in ("input_audio_buffer.commit", "input_audio_buffer.clear"):
            if kind == "input_audio_buffer.commit" and self.created and self.f32_buf:
                pad = TDM_UNIT_F32_BYTES - (len(self.f32_buf) % TDM_UNIT_F32_BYTES)
                chunk = bytes(self.f32_buf) + (b"\x00" * (0 if pad == TDM_UNIT_F32_BYTES else pad))
                self.f32_buf.clear()
                for offset in range(0, len(chunk), TDM_UNIT_F32_BYTES):
                    await self._emit_unit(chunk[offset:offset + TDM_UNIT_F32_BYTES])
            elif kind == "input_audio_buffer.clear":
                self.f32_buf.clear()
            return True
        if kind == "input_image_buffer.append":
            if await self.call.video_permitted():
                self.call.video.add_frame(
                    frame.get("image"),
                    "image/jpeg",
                    pinned=True,
                    source="photo",
                    annotated=frame.get("annotated") is True,
                    caption=local_live_omni.sanitize_video_caption(frame.get("caption")),
                )
            return True
        if kind == "response.cancel":
            await self._finish_spoken_response(cancelled=True)
            await self._send_client({"type": "output_audio_buffer.cleared"})
            return True
        if kind == "conversation.item.create":
            item = frame.get("item") if isinstance(frame.get("item"), dict) else {}
            words = local_live_read_back._local_live_item_words(item)
            if words:
                self.pending_text_turn = words[:local_live.LOCAL_LIVE_MAX_TURN_CHARS]
            return True
        if kind == "response.create":
            resp = frame.get("response") if isinstance(frame.get("response"), dict) else {}
            inline = resp.get("input")
            words = ""
            if isinstance(inline, list):
                words = " ".join(
                    w for w in (local_live_read_back._local_live_item_words(it) for it in inline) if w
                )
            if words.startswith(local_live_agent.LOCAL_LIVE_READY_PREFIX):
                self._spawn(self._ready(words[:local_live.LOCAL_LIVE_MAX_TURN_CHARS]))
            elif self.created and (words or self.pending_text_turn):
                turn_text = (words or self.pending_text_turn)[:local_live.LOCAL_LIVE_MAX_TURN_CHARS]
                self.pending_text_turn = ""
                self._suppress_cancelled_deltas = False
                await self._send_upstream({"type": "input.standalone_event", "content": turn_text})
                self.pending_work += 2
            return True
        return True

    async def _ready(self, marker: str) -> None:
        turn = await self.call.start_turn(marker)
        said: List[str] = []
        if turn is not None:
            deadline = self.clock() + MINICPM_READY_TIMEOUT_S
            try:
                while True:
                    kind, delta = await asyncio.wait_for(turn.frames.get(), max(0.05, deadline - self.clock()))
                    if kind == "done":
                        break
                    said.append(delta)
            except asyncio.TimeoutError:
                await self.call.cancel_turn(turn)
        if self.closed:
            return
        greeting = " ".join("".join(said).split())[:local_live.LOCAL_LIVE_MAX_REPLY_CHARS]
        if greeting and self.created:
            await self._send_upstream({
                "type": "input.standalone_event",
                "content": f"[Call connected. Greet the user naturally with: {greeting}]",
            })
            self.pending_work += 2
            return
        response_id = f"resp_conduit_{uuid.uuid4().hex[:16]}"
        for frame in (
            local_live_read_back._local_live_read_back_response(None, response_id),
            local_live_read_back._local_live_read_back_response("completed", response_id),
        ):
            await self.to_client(frame)

    async def _ensure_response_started(self) -> Tuple[str, str]:
        if not self.speaking or self.response_id is None or self.item_id is None:
            self.speaking = True
            self.response_id = f"resp_mcpm_{uuid.uuid4().hex[:16]}"
            self.item_id = f"item_mcpm_{uuid.uuid4().hex[:16]}"
            self.spoken_text_parts = []
            await self._send_client({
                "type": "response.created",
                "response": {"id": self.response_id, "status": "in_progress"},
            })
        return self.response_id, self.item_id

    async def _finish_spoken_response(self, *, full_text: str = "", cancelled: bool = False) -> None:
        if not self.speaking or self.response_id is None:
            return
        if cancelled:
            self._suppress_cancelled_deltas = True
        resp_id = self.response_id
        it_id = self.item_id or f"item_mcpm_{uuid.uuid4().hex[:16]}"
        transcript = full_text.strip() or "".join(self.spoken_text_parts).strip()
        self.speaking = False
        self.response_id = None
        self.item_id = None
        self.spoken_text_parts = []
        if transcript and not cancelled:
            await self._send_client({
                "type": "response.output_audio_transcript.done",
                "response_id": resp_id,
                "item_id": it_id,
                "transcript": transcript,
            })
        await self._send_client({
            "type": "response.done",
            "response": {"id": resp_id, "status": "cancelled" if cancelled else "completed"},
        })
        pending = self._pending_visual_rollup
        self._pending_visual_rollup = None
        if pending is not None and not cancelled and transcript and hasattr(self.call, "record_visual_rollup"):
            epoch, src, cue = pending
            await self.call.record_visual_rollup(
                epoch,
                source=src,
                annotation_cue=cue,
                answer_excerpt=transcript,
            )

    async def from_server(self, text: str) -> Optional[str]:
        """Consumes ``map.realtime`` upstream frames and emits OpenAI-Realtime
        frames to Conduit via ``to_client``."""
        if self.closed:
            return None
        try:
            event = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        if kind == "session.queue_done":
            self.queue_done = True
            await self._maybe_init()
            return None
        if kind == "session.created":
            self.created = True
            self.last_unit_at = self.clock()
            await self._send_client({"type": "session.created", "session": {"id": event.get("session_id") or "mcpm"}})
            if self.session_update is not None and not self.client_updated:
                self.client_updated = True
                await self._send_client({
                    "type": "session.updated",
                    "session": self.session_update.get("session") or {},
                })
            while len(self.f32_buf) >= TDM_UNIT_F32_BYTES:
                chunk = bytes(self.f32_buf[:TDM_UNIT_F32_BYTES])
                del self.f32_buf[:TDM_UNIT_F32_BYTES]
                await self._emit_unit(chunk)
            return None
        if kind == "response.unit.committed":
            self._suppress_cancelled_deltas = False
            return None
        if kind in ("response.think.begin", "response.think.delta", "response.think.end",
                    "response.non_spoken.end", "response.unit.started",
                    "response.tool_call.begin", "response.tool_call.delta"):
            # Reasoning and internal slot framing never reach speech or captions.
            return None
        if kind == "response.spoken.delta":
            if self._suppress_cancelled_deltas:
                return None
            audio_b64 = event.get("audio")
            delta_text = event.get("text")
            if isinstance(delta_text, str) and delta_text:
                resp_id, it_id = await self._ensure_response_started()
                self.spoken_text_parts.append(delta_text)
                await self._send_client({
                    "type": "response.output_audio_transcript.delta",
                    "response_id": resp_id,
                    "item_id": it_id,
                    "delta": delta_text,
                })
            if isinstance(audio_b64, str) and audio_b64:
                try:
                    f32_bytes = base64.b64decode(audio_b64)
                except (binascii.Error, ValueError):
                    return None
                pcm16 = local_live_omni.f32_to_pcm16(f32_bytes)
                if pcm16:
                    resp_id, it_id = await self._ensure_response_started()
                    await self._send_client({
                        "type": "response.output_audio.delta",
                        "response_id": resp_id,
                        "item_id": it_id,
                        "delta": base64.b64encode(pcm16).decode("ascii"),
                    })
            return None
        if kind == "response.output.delta":
            out_kind = event.get("kind")
            if out_kind == "listen":
                self._suppress_cancelled_deltas = False
                if self.speaking:
                    await self._finish_spoken_response()
                return None
            if self._suppress_cancelled_deltas:
                return None
            if out_kind == "text":
                delta_text = event.get("text")
                if isinstance(delta_text, str) and delta_text:
                    resp_id, it_id = await self._ensure_response_started()
                    self.spoken_text_parts.append(delta_text)
                    await self._send_client({
                        "type": "response.output_audio_transcript.delta",
                        "response_id": resp_id,
                        "item_id": it_id,
                        "delta": delta_text,
                    })
            elif out_kind == "audio":
                audio_b64 = event.get("audio") or event.get("data")
                if isinstance(audio_b64, str) and audio_b64:
                    try:
                        f32_bytes = base64.b64decode(audio_b64)
                    except (binascii.Error, ValueError):
                        return None
                    pcm16 = local_live_omni.f32_to_pcm16(f32_bytes)
                    if pcm16:
                        resp_id, it_id = await self._ensure_response_started()
                        await self._send_client({
                            "type": "response.output_audio.delta",
                            "response_id": resp_id,
                            "item_id": it_id,
                            "delta": base64.b64encode(pcm16).decode("ascii"),
                        })
            return None
        if kind == "response.spoken.end":
            if self._suppress_cancelled_deltas:
                self._suppress_cancelled_deltas = False
                return None
            reason = str(event.get("reason") or "")
            full_text = event.get("full_text") if isinstance(event.get("full_text"), str) else ""
            if self.speaking and reason in ("turn_eos", "listen", "slot_eos", ""):
                await self._finish_spoken_response(full_text=full_text)
            elif full_text and self.speaking:
                self.spoken_text_parts.append(full_text)
            return None
        if kind == "response.tool_call.done":
            call_id = event.get("tool_call_id") or event.get("call_id") or f"mcpm_{uuid.uuid4().hex[:10]}"
            name = event.get("name")
            arguments = event.get("arguments")
            if isinstance(call_id, str) and call_id and isinstance(name, str) and name and call_id not in self.seen_calls:
                self.seen_calls[call_id] = None
                if len(self.seen_calls) > MINICPM_MAX_CALL_IDS:
                    self.seen_calls.popitem(last=False)
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments if isinstance(arguments, dict) else {})
                self.pending_work += 2
                self._spawn(self._run_tool(call_id, name, arguments))
            return None
        if kind == "error":
            err = event.get("error") if isinstance(event.get("error"), dict) else {}
            code = str(err.get("code") or "")
            msg = str(err.get("message") or code or "The MiniCPM speech server reported an error.")
            if code == "worker_busy":
                await self.fail("Your MiniCPM speech server is busy with another call.")
                return None
            await self._send_client({"type": "error", "error": {"code": code or "server_error", "message": msg[:240]}})
            return None
        if kind == "session.closed":
            self._suppress_cancelled_deltas = False
            await self._finish_spoken_response()
            if self.close_server is not None:
                with contextlib.suppress(Exception):
                    await self.close_server()
            return None
        return None

    async def _run_tool(self, call_id: str, name: str, arguments: str) -> None:
        agent = getattr(self.call, "agent", None)
        if agent is None:
            output = json.dumps({"error": "The call has no tools."})
        else:
            output = await agent.run_tool(self.call, name, arguments, call_id=call_id)
        if self.closed:
            return
        await self._send_upstream({
            "type": "input.tool_result",
            "tool_call_id": call_id,
            "content": output,
        })
        self.pending_work += 2

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        local_live._local_live_tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(local_live._local_live_task_done)

    async def _send_upstream(self, payload: Dict[str, Any]) -> None:
        if self.to_server is not None and not self.closed:
            with contextlib.suppress(Exception):
                await self.to_server(json.dumps(payload))

    async def _send_client(self, payload: Dict[str, Any]) -> None:
        if not self.closed:
            with contextlib.suppress(Exception):
                await self.to_client(json.dumps(payload))
