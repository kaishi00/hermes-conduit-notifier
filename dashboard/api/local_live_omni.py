"""Local Live omni front-model support: raw input_audio WAV soft tokens, live
video/photo frames, and direct HTTP speech synthesis (e.g. dual-core Flare
serving MiniCPM-o 5.5 omni + 24 kHz speech without a separate WebSocket speech
server)."""

from __future__ import annotations

import array
import asyncio
import base64
import binascii
import collections
import contextlib
import io
import json
import math
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
import zlib
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import WebSocket

from . import capabilities, core, gemini_qwen_live, grok_live, local_live, local_live_agent, local_live_read_back, speech_server

logger = core.logger

# Video frames and still photos sent on /local-live/socket stay under the
# relay's 256 KiB client-frame cap (SPEECH_SERVER_MAX_CLIENT_FRAME_BYTES =
# 262,144; Conduit's 190 KB JPEG cap encodes to ~253.4k base64 chars).
MAX_VIDEO_B64_CHARS = 256_000
VIDEO_FRAME_FRESH_S = 15.0
VIDEO_CAPTION_MAX_CHARS = 240
VISUAL_ROLLUP_MAX_ENTRIES = 6
VISUAL_ROLLUP_MAX_ENTRY_CHARS = 240
ALLOWED_VIDEO_MIMES = ("image/jpeg", "image/png", "image/webp")
VIDEO_SOURCES = ("camera", "screen", "photo", "screenshot")
DEFAULT_ANNOTATED_CUE = (
    "[Annotated frame: the user marked a region on this image — focus on what they highlighted]"
)
_DATA_URL_OR_B64_RE = re.compile(r"data:image/[^\s]+|[A-Za-z0-9+/]{80,}={0,2}")

# Rolling raw audio capture for front_model.audio_input (16 kHz mono PCM16).
OMNI_INPUT_RATE = 16_000
OMNI_OUTPUT_RATE = 24_000
MAX_UTTERANCE_SECONDS = 60.0
MAX_UTTERANCE_PCM16_BYTES = int(OMNI_INPUT_RATE * 2 * MAX_UTTERANCE_SECONDS)
MIN_UTTERANCE_PCM16_BYTES = int(OMNI_INPUT_RATE * 2 * 0.18)

# Direct-omni server-side VAD parameters (24 kHz PCM16 input chunks).
DIRECT_VAD_SILENCE_S = 0.65
DIRECT_VAD_MIN_SPEECH_S = 0.20
DIRECT_VAD_FLOOR_RMS = 220.0
DIRECT_VAD_NOISE_MULT = 2.6
DIRECT_SPEECH_TIMEOUT_S = 30.0
DIRECT_TRANSCRIBE_TIMEOUT_S = 12.0
DIRECT_AUDIO_DELTA_BYTES = 9600  # 200 ms at 24 kHz PCM16
MIN_SPEECH_SAMPLE_RATE = 8_000
MAX_SPEECH_SAMPLE_RATE = 192_000
MAX_SPEECH_OUTPUT_SAMPLES = OMNI_OUTPUT_RATE * 180  # 3 min cap at 24 kHz

VIDEO_STOPPED_NOTE = (
    "[Background only. The user turned off their live video: don't describe anything from earlier frames "
    "as still in view, and don't respond to this note now.]"
)

_TRUE_WORDS = ("1", "true", "yes", "on")
_blank_png_cache: Optional[str] = None
_default_ref_wav_cache: Optional[str] = None


def _as_bool(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() in _TRUE_WORDS)


def sanitize_video_caption(raw: Any, limit: int = VIDEO_CAPTION_MAX_CHARS) -> str:
    """Clamps a frame caption/annotation cue to single-line trimmed text."""
    if not isinstance(raw, str):
        return ""
    return " ".join(raw.split())[:limit]


def format_annotation_cue(annotated: bool = False, caption: str = "") -> str:
    """Formats a concise multimodal prompt cue for an annotated or captioned frame."""
    clean_caption = sanitize_video_caption(caption)
    if annotated and clean_caption:
        return f"[Annotated frame: {clean_caption}]"
    if annotated:
        return DEFAULT_ANNOTATED_CUE
    if clean_caption:
        return f"[Frame note: {clean_caption}]"
    return ""


def _strip_cue_brackets(cue: str) -> str:
    clean = sanitize_video_caption(cue, limit=VIDEO_CAPTION_MAX_CHARS + 32)
    for prefix in ("[Annotated frame:", "[Frame note:", "[Shared annotated frame:"):
        if clean.startswith(prefix) and clean.endswith("]"):
            return clean[len(prefix):-1].strip()
    return clean


# --- Audio & image primitives -------------------------------------------------


def pcm16_24k_to_16k(pcm24: bytes) -> bytes:
    """Downsamples 24 kHz mono little-endian PCM16 to 16 kHz mono PCM16 (3:2)."""
    usable = len(pcm24) - (len(pcm24) % 2)
    if usable <= 0:
        return b""
    src = array.array("h")
    src.frombytes(pcm24[:usable])
    if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
        src.byteswap()
    n = len(src)
    out_len = (n * 2) // 3
    if out_len <= 0:
        return b""
    dst = array.array("h", [0]) * out_len
    for i in range(out_len):
        # 24 kHz -> 16 kHz: output sample 2k aligns to 3k, 2k+1 sits at 3k+1.5.
        pos_num = i * 3
        idx = pos_num // 2
        if pos_num % 2 == 0:
            prev_s = src[idx - 1] if idx > 0 else src[idx]
            next_s = src[idx + 1] if idx + 1 < n else src[idx]
            val = (prev_s + 2 * src[idx] + next_s) // 4
        else:
            right = src[idx + 1] if idx + 1 < n else src[idx]
            val = (src[idx] + right) // 2
        dst[i] = max(-32768, min(32767, val))
    if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
        dst.byteswap()
    return dst.tobytes()


def resample_pcm16_mono(pcm16: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linearly resamples mono little-endian PCM16 from ``src_rate`` to ``dst_rate``."""
    usable = len(pcm16) - (len(pcm16) % 2)
    if usable <= 0:
        return b""
    if (
        src_rate < MIN_SPEECH_SAMPLE_RATE
        or src_rate > MAX_SPEECH_SAMPLE_RATE
        or dst_rate < MIN_SPEECH_SAMPLE_RATE
        or dst_rate > MAX_SPEECH_SAMPLE_RATE
    ):
        raise ValueError(f"Unsupported audio sample rate ({src_rate} -> {dst_rate})")
    if src_rate == dst_rate:
        max_bytes = MAX_SPEECH_OUTPUT_SAMPLES * 2
        return pcm16[:min(usable, max_bytes)]
    if src_rate == 24_000 and dst_rate == 16_000:
        return pcm16_24k_to_16k(pcm16[:usable])
    src = array.array("h")
    src.frombytes(pcm16[:usable])
    if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
        src.byteswap()
    count = len(src)
    out_count = min(MAX_SPEECH_OUTPUT_SAMPLES, max(1, int(round(count * (dst_rate / float(src_rate))))))
    ratio = src_rate / float(dst_rate)
    dst = array.array("h", [0]) * out_count
    for i in range(out_count):
        pos = i * ratio
        lo = min(count - 1, int(pos))
        hi = min(count - 1, lo + 1)
        frac = pos - lo
        val = int(round(src[lo] + (src[hi] - src[lo]) * frac))
        dst[i] = max(-32768, min(32767, val))
    if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
        dst.byteswap()
    return dst.tobytes()


def pcm16_to_wav(pcm16: bytes, sample_rate: int = OMNI_INPUT_RATE) -> bytes:
    """Wraps mono little-endian PCM16 bytes in a canonical RIFF/WAVE container."""
    usable = pcm16[:len(pcm16) - (len(pcm16) % 2)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(usable)
    return buf.getvalue()


def pcm16_to_f32(pcm16: bytes) -> bytes:
    """Converts little-endian PCM16 samples to little-endian IEEE754 float32 in [-1, 1]."""
    usable = len(pcm16) - (len(pcm16) % 2)
    if usable <= 0:
        return b""
    src = array.array("h")
    src.frombytes(pcm16[:usable])
    if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
        src.byteswap()
    dst = array.array("f", (s / 32768.0 for s in src))
    if struct.pack("<f", 1.0) != array.array("f", [1.0]).tobytes():
        dst.byteswap()
    return dst.tobytes()


def f32_to_pcm16(f32_bytes: bytes) -> bytes:
    """Converts little-endian IEEE754 float32 samples to clamped little-endian PCM16."""
    usable = len(f32_bytes) - (len(f32_bytes) % 4)
    if usable <= 0:
        return b""
    count = usable // 4
    floats = struct.unpack(f"<{count}f", f32_bytes[:usable])
    dst = array.array("h", [0]) * count
    for idx, sample in enumerate(floats):
        if not math.isfinite(sample):
            dst[idx] = 0
        else:
            clamped = -1.0 if sample < -1.0 else (1.0 if sample > 1.0 else sample)
            dst[idx] = max(-32768, min(32767, int(round(clamped * 32767.0))))
    if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
        dst.byteswap()
    return dst.tobytes()


def decode_speech_audio_to_pcm16_24k(raw: bytes, default_rate: int = OMNI_OUTPUT_RATE) -> bytes:
    """Turns an HTTP /audio/speech body (raw PCM16, PCM16 WAV, or IEEE-Float32
    WAV as emitted by Flare's minicpm-o-5.5-speech) into 24 kHz mono PCM16."""
    if len(raw) >= 44 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        offset = 12
        fmt_tag = 1
        channels = 1
        rate = default_rate
        bits = 16
        data_bytes = b""
        while offset + 8 <= len(raw):
            chunk_id = raw[offset:offset + 4]
            chunk_len = struct.unpack_from("<I", raw, offset + 4)[0]
            body_start = offset + 8
            body_end = min(len(raw), body_start + chunk_len)
            if chunk_id == b"fmt " and body_end - body_start >= 16:
                fmt_tag, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", raw, body_start)
            elif chunk_id == b"data":
                data_bytes = raw[body_start:body_end]
                break
            offset = body_start + chunk_len + (chunk_len % 2)
        if not data_bytes:
            return b""
        if rate < MIN_SPEECH_SAMPLE_RATE or rate > MAX_SPEECH_SAMPLE_RATE:
            raise ValueError(f"Unsupported WAV sample rate: {rate}")
        channels = max(1, channels)
        if fmt_tag == 3 and bits == 32:
            # IEEE float32 WAV (e.g. Flare AUDIO_PCM_F32).
            if channels > 1:
                usable = len(data_bytes) - (len(data_bytes) % (4 * channels))
                frames = usable // (4 * channels)
                floats = struct.unpack(f"<{frames * channels}f", data_bytes[:usable])
                mono_f32 = struct.pack(
                    f"<{frames}f",
                    *(sum(floats[f * channels:(f + 1) * channels]) / channels for f in range(frames)),
                )
            else:
                mono_f32 = data_bytes
            pcm16 = f32_to_pcm16(mono_f32)
        elif fmt_tag == 1 and bits == 16:
            if channels > 1:
                usable = len(data_bytes) - (len(data_bytes) % (2 * channels))
                frames = usable // (2 * channels)
                ints = struct.unpack(f"<{frames * channels}h", data_bytes[:usable])
                mono = array.array(
                    "h",
                    (max(-32768, min(32767, sum(ints[f * channels:(f + 1) * channels]) // channels))
                     for f in range(frames)),
                )
                if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
                    mono.byteswap()
                pcm16 = mono.tobytes()
            else:
                pcm16 = data_bytes[:len(data_bytes) - (len(data_bytes) % 2)]
        else:
            return b""
        return resample_pcm16_mono(pcm16, rate or default_rate, OMNI_OUTPUT_RATE)
    return resample_pcm16_mono(raw, default_rate, OMNI_OUTPUT_RATE)


def pcm16_rms(pcm16: bytes) -> float:
    usable = len(pcm16) - (len(pcm16) % 2)
    if usable <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm16[:usable])
    if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
        samples.byteswap()
    acc = sum(int(s) * int(s) for s in samples)
    return math.sqrt(acc / len(samples)) if samples else 0.0


def blank_png_b64() -> str:
    """A tiny valid 64x64 dark RGB PNG (base64), used as the idle placeholder
    frame for 1 s TDM ``mode=omni`` units while live video is paused."""
    global _blank_png_cache
    if _blank_png_cache is None:
        width, height = 64, 64
        row = b"\x00" + (b"\x10\x12\x16" * width)
        raw = row * height

        def png_chunk(tag: bytes, payload: bytes) -> bytes:
            crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
            return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        png = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr) + png_chunk(b"IDAT", zlib.compress(raw, 6)) + png_chunk(b"IEND", b"")
        _blank_png_cache = base64.b64encode(png).decode("ascii")
    return _blank_png_cache


def default_ref_wav_b64() -> str:
    """A valid 1.0 s 16 kHz mono PCM16 WAV (base64) for ``map.realtime``
    ``session.init`` when no custom ``ref_audio_file`` is configured."""
    global _default_ref_wav_cache
    if _default_ref_wav_cache is None:
        rate = OMNI_INPUT_RATE
        samples = array.array("h", [0]) * rate
        # Soft neutral harmonic envelope so CampPlus/S3Tokenizer extract a stable speaker vector.
        for i in range(rate):
            t = i / float(rate)
            env = math.sin(math.pi * t) * 0.12
            val = env * (0.65 * math.sin(2.0 * math.pi * 165.0 * t)
                         + 0.25 * math.sin(2.0 * math.pi * 330.0 * t)
                         + 0.10 * math.sin(2.0 * math.pi * 495.0 * t))
            samples[i] = int(round(val * 32767.0))
        if struct.pack("<h", 1) != array.array("h", [1]).tobytes():
            samples.byteswap()
        _default_ref_wav_cache = base64.b64encode(pcm16_to_wav(samples.tobytes(), rate)).decode("ascii")
    return _default_ref_wav_cache


# --- Per-call video & utterance audio buffers ---------------------------------


class LocalLiveVideoState:
    """Latest live video frame (1 fps camera or screen) and one-shot still photo
    for a Local Live call."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.active = False
        self.source = ""
        self.label = ""
        self.latest_b64: Optional[str] = None
        self.latest_mime = "image/jpeg"
        self.latest_at = 0.0
        self.pinned_b64: Optional[str] = None
        self.pinned_mime = "image/jpeg"
        self.pinned_source = "photo"
        self.pinned_annotated = False
        self.pinned_caption = ""
        self.rollups: "collections.deque[str]" = collections.deque(maxlen=VISUAL_ROLLUP_MAX_ENTRIES)

    def revoke(self) -> Optional[str]:
        """Clears pinned frames, annotation metadata, and visual memory rollups."""
        self.pinned_b64 = None
        self.pinned_annotated = False
        self.pinned_caption = ""
        self.rollups.clear()
        return self.set_state(False)

    def record_rollup(
        self,
        *,
        source: str = "photo",
        annotation_cue: str = "",
        answer_excerpt: str = "",
    ) -> Optional[str]:
        """Records a bounded, single-line, redacted visual memory rollup entry."""
        clean_src = source if source in VIDEO_SOURCES else "photo"
        clean_cue = _DATA_URL_OR_B64_RE.sub("[image]", _strip_cue_brackets(annotation_cue))
        clean_cue = local_live_agent._redact_error_snippet(clean_cue.encode("utf-8"), limit=140)
        clean_answer = _DATA_URL_OR_B64_RE.sub("[image]", sanitize_video_caption(answer_excerpt, limit=180))
        clean_answer = local_live_agent._redact_error_snippet(clean_answer.encode("utf-8"), limit=140)
        parts: List[str] = [clean_src]
        if clean_cue:
            parts[0] = f"{clean_src} ({clean_cue})"
        if clean_answer:
            parts.append(clean_answer)
        entry = " — ".join(parts)
        entry = local_live_agent._redact_error_snippet(
            _DATA_URL_OR_B64_RE.sub("[image]", " ".join(entry.split())).encode("utf-8"),
            limit=VISUAL_ROLLUP_MAX_ENTRY_CHARS,
        )
        if not entry:
            return None
        self.rollups.append(entry)
        return f"[Visual memory rollup: {entry}]"

    def set_state(self, active: Any, source: Any = "", label: Any = "") -> Optional[str]:
        was_active = self.active
        prev_source = self.source
        prev_label = self.label
        self.active = bool(active is True)
        clean_source = str(source or "").strip().lower()
        clean_label = " ".join(str(label or "").split())[:80]
        if clean_source in VIDEO_SOURCES:
            self.source = clean_source
        elif self.active and not self.source:
            self.source = "camera"
        if not self.active:
            self.latest_b64 = None
            self.latest_at = 0.0
            self.label = ""
            if was_active:
                return VIDEO_STOPPED_NOTE
            return None
        self.label = clean_label
        desc = f"{self.source} ({clean_label})" if clean_label and clean_label.lower() != self.source else self.source
        if not was_active:
            return f"[Call environment: live video enabled — source: {desc}.]"
        if self.source != prev_source or clean_label != prev_label:
            return f"[Call environment: live video source switched to {desc}.]"
        return None

    def add_frame(self, data_b64: Any, mime_type: Any = "image/jpeg", *, pinned: bool = False,
                  source: str = "", annotated: bool = False, caption: str = "") -> bool:
        if not isinstance(data_b64, str):
            return False
        cleaned = "".join(data_b64.split())
        if not cleaned or len(cleaned) > MAX_VIDEO_B64_CHARS:
            return False
        try:
            decoded = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError):
            return False
        if not decoded:
            return False
        mime = str(mime_type or "image/jpeg").strip().lower()
        if mime not in ALLOWED_VIDEO_MIMES:
            mime = "image/png" if decoded.startswith(b"\x89PNG") else "image/jpeg"
        clean_caption = sanitize_video_caption(caption)
        if pinned or annotated:
            self.pinned_b64 = cleaned
            self.pinned_mime = mime
            self.pinned_source = source if source in VIDEO_SOURCES else "photo"
            self.pinned_annotated = bool(annotated)
            self.pinned_caption = clean_caption
            return True
        self.active = True
        if source in VIDEO_SOURCES:
            self.source = source
        elif not self.source:
            self.source = "camera"
        self.latest_b64 = cleaned
        self.latest_mime = mime
        self.latest_at = self.clock()
        return True

    def take_for_turn_with_cue(self) -> Tuple[Optional[Tuple[str, str, str]], str, bool]:
        """Returns ``(frame, annotation_cue, was_pinned)`` for an HTTP omni turn,
        consuming any one-shot still/annotated photo while keeping live video."""
        if self.pinned_b64:
            frame = (self.pinned_b64, self.pinned_mime, self.pinned_source)
            cue = format_annotation_cue(self.pinned_annotated, self.pinned_caption)
            self.pinned_b64 = None
            self.pinned_annotated = False
            self.pinned_caption = ""
            return frame, cue, True
        if self.active and self.latest_b64 and (self.clock() - self.latest_at) <= VIDEO_FRAME_FRESH_S:
            return (self.latest_b64, self.latest_mime, self.source or "camera"), "", False
        return None, "", False

    def take_for_turn(self) -> Optional[Tuple[str, str, str]]:
        """Returns ``(base64, mime_type, source)`` for an HTTP omni turn, consuming
        any one-shot still photo while keeping an active live video stream."""
        frame, _, _ = self.take_for_turn_with_cue()
        return frame

    def current_for_tdm_with_cue(self) -> Tuple[Optional[str], str, bool, str]:
        """Returns ``(base64, annotation_cue, was_pinned, source)`` for a 1 s TDM
        ``mode=omni`` unit, consuming any waiting pinned/annotated photo."""
        if self.pinned_b64:
            b64 = self.pinned_b64
            cue = format_annotation_cue(self.pinned_annotated, self.pinned_caption)
            source = self.pinned_source
            self.pinned_b64 = None
            self.pinned_annotated = False
            self.pinned_caption = ""
            return b64, cue, True, source
        if self.active and self.latest_b64 and (self.clock() - self.latest_at) <= VIDEO_FRAME_FRESH_S:
            return self.latest_b64, "", False, self.source or "camera"
        return None, "", False, ""

    def current_for_tdm(self) -> Optional[str]:
        """Returns the freshest base64 frame for a 1 s TDM ``mode=omni`` unit,
        or None when no fresh live frame or waiting still photo is present."""
        b64, _, _, _ = self.current_for_tdm_with_cue()
        return b64


class UtteranceAudioBuffer:
    """Passively buffers the user's current utterance as 16 kHz mono PCM16 so
    Hybrid Mode 2 can send raw ``input_audio`` WAV soft tokens to ``front_model``."""

    def __init__(self) -> None:
        self._pcm16_16k = bytearray()
        self._lock = threading.Lock()

    def append_24k_b64(self, audio_b64: Any) -> None:
        if not isinstance(audio_b64, str) or not audio_b64:
            return
        try:
            pcm24 = base64.b64decode(audio_b64)
        except (binascii.Error, ValueError):
            return
        chunk16 = pcm16_24k_to_16k(pcm24)
        if not chunk16:
            return
        with self._lock:
            self._pcm16_16k.extend(chunk16)
            if len(self._pcm16_16k) > MAX_UTTERANCE_PCM16_BYTES:
                drop = len(self._pcm16_16k) - MAX_UTTERANCE_PCM16_BYTES
                drop -= drop % 2
                del self._pcm16_16k[:drop]

    def reset(self) -> None:
        with self._lock:
            self._pcm16_16k.clear()

    def take_wav(self) -> Optional[bytes]:
        with self._lock:
            if len(self._pcm16_16k) < MIN_UTTERANCE_PCM16_BYTES:
                self._pcm16_16k.clear()
                return None
            raw = bytes(self._pcm16_16k)
            self._pcm16_16k.clear()
        return pcm16_to_wav(raw, OMNI_INPUT_RATE)


# --- Omni front-model settings & HTTP helpers ---------------------------------


def _http_endpoint_url(raw: Any, suffix: str, label: str) -> str:
    """Validates an http(s) endpoint URL with the speech server's SSRF/metadata
    and private-HTTP rules, ensuring its path ends with ``suffix``."""
    text = str(raw or "").strip()
    if not text:
        raise core.TokenError(503, f"No {label} address is set.")
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise core.TokenError(503, f"The {label} address is not valid.")
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    if scheme not in ("http", "https") or not host or parts.username or parts.password or parts.fragment \
            or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in text):
        raise core.TokenError(503, f"The {label} address must look like http://host:8011/v1.")
    if speech_server._speech_server_host_is_metadata(host):
        raise core.TokenError(503, f"The {label} address can't be a cloud metadata address.")
    if scheme == "http" and not speech_server._speech_server_host_is_private(host):
        raise core.TokenError(503, f"{host} is a public address, so {label} needs https://.")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    path = parts.path.rstrip("/")
    if not path.endswith(suffix):
        if path.endswith("/v1") and suffix.startswith("/v1/"):
            path += suffix[3:]
        else:
            path += suffix
    return urllib.parse.urlunsplit((scheme, netloc, path, parts.query, ""))


def front_model_omni_settings(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Reads Hybrid Mode 2's multimodal and direct-speech options from
    ``voice.local_live.front_model``."""
    if settings is None:
        try:
            settings = local_live_agent._local_live_front_model_settings()
        except core.TokenError:
            settings = {}
    audio_input = _as_bool(settings.get("audio_input"))
    vision = _as_bool(settings.get("vision"))
    raw_speech_url = str(settings.get("speech_url") or "").strip() or None
    speech_model = str(settings.get("speech_model") or "").strip() or "tts-1"
    speech_voice = str(settings.get("speech_voice") or "").strip() or "alloy"
    speech_ready = False
    speech_reason: Optional[str] = None
    resolved_speech_url: Optional[str] = None
    if raw_speech_url is not None:
        try:
            resolved_speech_url = _http_endpoint_url(raw_speech_url, "/audio/speech", "Local Live speech")
            speech_ready = True
        except core.TokenError as exc:
            speech_reason = str(exc)
    return {
        "audio_input": audio_input,
        "vision": vision,
        "speech_url": raw_speech_url,
        "resolved_speech_url": resolved_speech_url,
        "speech_model": speech_model[:128],
        "speech_voice": speech_voice[:128],
        "speech_available": speech_ready,
        "speech_reason": speech_reason,
    }


def direct_omni_available(front_status: Dict[str, Any]) -> bool:
    """True when ``front_model`` can run a full Local Live call directly over
    HTTP/SSE (e.g. Flare ``:8010`` omni + ``:8011`` speech) with no external
    WebSocket speech server."""
    return bool(front_status.get("available") and front_status.get("audio_input")
                and front_status.get("speech_available"))


def build_multimodal_user_content(text: str, wav_bytes: Optional[bytes],
                                  video_frame: Optional[Tuple[str, str, str]], *,
                                  annotation_cue: str = "") -> Any:
    """Builds the active user turn's ``content`` for ``/chat/completions``.

    Only the active turn ever receives ``input_audio`` or ``image_url``; prior
    turns in ``_LocalLiveAgent.history`` remain plain text so Flare's single
    ``AudioState`` slot rule (NVIDIA/hyperflare-inference#1652) holds and prior
    turns hit the GDN+KV prefix cache."""
    if wav_bytes is None and video_frame is None:
        return text
    parts: List[Dict[str, Any]] = []
    if video_frame is not None:
        img_b64, mime, _ = video_frame
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}})
    if wav_bytes is not None:
        b64_wav = base64.b64encode(wav_bytes).decode("ascii")
        parts.append({"type": "input_audio", "input_audio": {"data": b64_wav, "format": "wav"}})
    clean_cue = sanitize_video_caption(annotation_cue, limit=VIDEO_CAPTION_MAX_CHARS + 64)
    if video_frame is not None and clean_cue:
        combined = f"{clean_cue} {text}".strip() if text else clean_cue
        parts.append({"type": "text", "text": combined})
    elif text:
        parts.append({"type": "text", "text": text})
    return parts


def _pinned_opener_for(url: str) -> Any:
    addresses = speech_server._speech_server_check_resolved_host(url)
    if url.startswith("http:"):
        direct, opener = True, local_live_agent._local_live_front_direct_opener
    else:
        opener = core._proxy_opener(local_live_agent._local_live_front_opener, gemini_qwen_live._proxied_opener)
        push_proxy = core._push_proxy()
        pushed = push_proxy is not None and push_proxy.proxies("https", urllib.parse.urlsplit(url).hostname or "")
        direct = not pushed and not speech_server._speech_server_https_proxied(url)
    pinned = speech_server._speech_server_pinned(url, addresses, direct)
    if pinned is not None:
        opener = speech_server._speech_server_pinned_opener(pinned, gemini_qwen_live._NoRedirect)
    return opener


def _speech_target(settings: Optional[Dict[str, Any]] = None) -> Tuple[str, str, str, str, Dict[str, str]]:
    """``(speech_url, model, voice, api_key, extra_headers)`` for direct HTTP TTS."""
    if settings is None:
        settings = local_live_agent._local_live_front_model_settings()
    omni = front_model_omni_settings(settings)
    speech_url = omni.get("resolved_speech_url")
    if not speech_url:
        raise core.TokenError(503, omni.get("speech_reason") or "No Local Live speech server is set.")
    speech_settings = {
        "api_key": settings.get("speech_api_key"),
        "api_key_file": settings.get("speech_api_key_file"),
    }
    key = speech_server._speech_server_key(
        speech_settings, config_key="voice.local_live.front_model.speech_api_key_file"
    )
    same_host = False
    front_url = str(settings.get("base_url") or "").strip()
    if front_url:
        front_parts = urllib.parse.urlsplit(front_url if "://" in front_url else f"http://{front_url}")
        speech_parts = urllib.parse.urlsplit(speech_url)
        front_host = (front_parts.hostname or "").lower()
        speech_host = (speech_parts.hostname or "").lower()
        same_host = bool(
            front_host
            and front_host == speech_host
            and front_parts.scheme.lower() == speech_parts.scheme.lower()
        )
    if not key and same_host:
        key = speech_server._speech_server_key(
            settings, config_key="voice.local_live.front_model.api_key_file"
        )
    if isinstance(settings.get("speech_headers"), dict):
        headers = local_live_agent.local_live_front_model_headers({"headers": settings.get("speech_headers")})
    elif same_host:
        headers = local_live_agent.local_live_front_model_headers(settings)
    else:
        headers = {}
    return speech_url, omni["speech_model"], omni["speech_voice"], key, headers


def _synthesize_blocking(target: Tuple[str, str, str, str, Dict[str, str]], text: str) -> bytes:
    url, model, voice, key, extra_headers = target
    opener = _pinned_opener_for(url)
    payload = {"model": model, "input": text, "voice": voice, "response_format": "wav"}
    headers: Dict[str, str] = {
        k: v for k, v in extra_headers.items()
        if k.lower() not in ("accept", "authorization", "content-type", "user-agent")
    }
    headers.update({
        "Content-Type": "application/json",
        "User-Agent": f"Hermes-Conduit-Notifier/{capabilities.LOADED_VERSION or 'unknown'}",
    })
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    with opener.open(req, timeout=DIRECT_SPEECH_TIMEOUT_S) as resp:
        raw = resp.read(16 * 1024 * 1024)
    return decode_speech_audio_to_pcm16_24k(raw, OMNI_OUTPUT_RATE)


def _transcribe_blocking(front_target: Tuple[str, str, str, Optional[str], Dict[str, str]], wav_bytes: bytes) -> str:
    chat_url, model, key, _, extra_headers = front_target
    if not chat_url.endswith("/chat/completions"):
        return ""
    asr_url = chat_url[:-len("/chat/completions")] + "/audio/transcriptions"
    opener = _pinned_opener_for(asr_url)
    boundary = f"conduit{uuid.uuid4().hex}"
    body = io.BytesIO()
    for field_name, field_val in (("model", model), ("response_format", "json")):
        body.write(f"--{boundary}\r\n".encode("ascii"))
        body.write(f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'.encode("ascii"))
        body.write(field_val.encode("utf-8") + b"\r\n")
    body.write(f"--{boundary}\r\n".encode("ascii"))
    body.write(b'Content-Disposition: form-data; name="file"; filename="utterance.wav"\r\n')
    body.write(b"Content-Type: audio/wav\r\n\r\n")
    body.write(wav_bytes + b"\r\n")
    body.write(f"--{boundary}--\r\n".encode("ascii"))

    headers: Dict[str, str] = {
        k: v for k, v in extra_headers.items()
        if k.lower() not in ("accept", "authorization", "content-type", "user-agent")
    }
    headers.update({
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Accept": "application/json",
        "User-Agent": f"Hermes-Conduit-Notifier/{capabilities.LOADED_VERSION or 'unknown'}",
    })
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(asr_url, data=body.getvalue(), headers=headers, method="POST")
    try:
        with opener.open(req, timeout=DIRECT_TRANSCRIBE_TIMEOUT_S) as resp:
            parsed = json.loads(resp.read(256 * 1024).decode("utf-8", "replace"))
            text = parsed.get("text") if isinstance(parsed, dict) else ""
            return " ".join(text.split()) if isinstance(text, str) else ""
    except Exception:
        return ""


async def synthesize_speech(profile: str, text: str) -> bytes:
    target = await core._run_scoped(profile, _speech_target, speech_server._speech_server_executor)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        local_live_agent._local_live_front_executor, _synthesize_blocking, target, text
    )


async def transcribe_utterance(front_target: Tuple[str, str, str, Optional[str], Dict[str, str]],
                               wav_bytes: bytes) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        local_live_agent._local_live_front_executor, _transcribe_blocking, front_target, wav_bytes
    )


# --- Direct Dual-HTTP Omni Relay (e.g. Flare :8010 + :8011, zero WS server) ---


class LocalLiveDirectOmniRelay:
    """Drives a full Local Live call directly against ``front_model`` HTTP/SSE
    (``input_audio`` WAV soft tokens + ``image_url`` vision + tool calls) and
    ``speech_url`` HTTP ``/audio/speech`` (24 kHz voice-cloned PCM)."""

    def __init__(self, ws: WebSocket, call: Any, profile: str) -> None:
        self.ws = ws
        self.call = call
        self.profile = profile
        self.noise_rms = 120.0
        self.in_speech = False
        self.speech_started_at = 0.0
        self.last_voice_at = 0.0
        self.pcm24_buf = bytearray()
        self.reply_task: Optional["asyncio.Task[None]"] = None
        self.ready_task: Optional["asyncio.Task[None]"] = None
        self.reply_gen = 0
        self.open_responses: set[str] = set()
        self.hermes_turn: Any = None
        self.idle: Optional[grok_live.RealtimeIdleWatch] = None
        self.closed = False

    async def send_event(self, payload: Dict[str, Any]) -> None:
        if not self.closed:
            if self.idle is not None:
                self.idle.from_server(json.dumps(payload))
            await self.call.send(payload)

    async def _cancel_open_response(self, response_id: str) -> None:
        if response_id not in self.open_responses or self.closed:
            return
        self.open_responses.discard(response_id)
        await self.send_event({"type": "response.done", "response": {"id": response_id, "status": "cancelled"}})

    async def _cancel_reply_async(self) -> None:
        self.reply_gen += 1
        if self.reply_task is not None and not self.reply_task.done():
            self.reply_task.cancel()
        self.reply_task = None
        if self.ready_task is not None and not self.ready_task.done():
            self.ready_task.cancel()
        self.ready_task = None
        hermes, self.hermes_turn = self.hermes_turn, None
        if hermes is not None:
            await self.call.cancel_turn(hermes)
        for rid in list(self.open_responses):
            await self._cancel_open_response(rid)

    async def _speak_sentences(self, gen: int, response_id: str, item_id: str, sentences: List[str],
                               full_parts: List[str]) -> bool:
        for sentence in sentences:
            if self.closed or gen != self.reply_gen or not sentence.strip():
                return False
            pcm24 = await synthesize_speech(self.profile, sentence)
            if self.closed or gen != self.reply_gen:
                return False
            await self.send_event({
                "type": "response.output_audio_transcript.delta",
                "response_id": response_id,
                "item_id": item_id,
                "delta": (" " if full_parts else "") + sentence,
            })
            full_parts.append(sentence)
            for offset in range(0, len(pcm24), DIRECT_AUDIO_DELTA_BYTES):
                if self.closed or gen != self.reply_gen:
                    return False
                chunk = pcm24[offset:offset + DIRECT_AUDIO_DELTA_BYTES]
                await self.send_event({
                    "type": "response.output_audio.delta",
                    "response_id": response_id,
                    "item_id": item_id,
                    "delta": base64.b64encode(chunk).decode("ascii"),
                })
        return True

    async def _handle_ready(self, marker: str, gen: Optional[int] = None) -> None:
        if gen is None:
            gen = self.reply_gen
        turn = await self.call.start_turn(marker)
        said: List[str] = []
        if turn is not None:
            deadline = time.monotonic() + 10.0
            try:
                while True:
                    if self.closed or gen != self.reply_gen:
                        await self.call.cancel_turn(turn)
                        return
                    kind, delta = await asyncio.wait_for(turn.frames.get(), max(0.05, deadline - time.monotonic()))
                    if kind == "done":
                        break
                    said.append(delta)
            except asyncio.TimeoutError:
                await self.call.cancel_turn(turn)
            except asyncio.CancelledError:
                await self.call.cancel_turn(turn)
                raise
        if self.closed or gen != self.reply_gen:
            return
        response_id = f"resp_omni_{uuid.uuid4().hex[:16]}"
        item_id = f"item_omni_{uuid.uuid4().hex[:16]}"
        await self.send_event({"type": "response.created", "response": {"id": response_id, "status": "in_progress"}})
        self.open_responses.add(response_id)
        greeting = " ".join("".join(said).split())[:local_live.LOCAL_LIVE_MAX_REPLY_CHARS]
        full_parts: List[str] = []
        if greeting:
            with contextlib.suppress(Exception):
                await self._speak_sentences(gen, response_id, item_id, [greeting], full_parts)
        if response_id in self.open_responses and not self.closed:
            self.open_responses.discard(response_id)
            final_status = "cancelled" if gen != self.reply_gen else "completed"
            if final_status == "completed" and full_parts:
                await self.send_event({
                    "type": "response.output_audio_transcript.done",
                    "response_id": response_id,
                    "item_id": item_id,
                    "transcript": " ".join(full_parts),
                })
            await self.send_event({"type": "response.done", "response": {"id": response_id, "status": final_status}})

    async def _answer_utterance(self, gen: int, wav_bytes: Optional[bytes], text_override: str = "") -> None:
        response_id = f"resp_omni_{uuid.uuid4().hex[:16]}"
        item_id = f"item_omni_{uuid.uuid4().hex[:16]}"
        target = await local_live_agent._local_live_front_target(self.profile)
        if target is None:
            return
        agent = self.call.agent
        if agent is None:
            agent = local_live_agent._LocalLiveAgent("", [])
            self.call.agent = agent
        omni_cfg = await core._run_scoped(
            self.profile, front_model_omni_settings, speech_server._speech_server_executor
        )
        # Take the still only after response.created: that send may stall
        # while the user turns video off.
        if not omni_cfg.get("vision"):
            self.call.revoke_video()
        video_epoch = self.call.video_epoch
        transcript_task: Optional["asyncio.Task[str]"] = None
        if wav_bytes is not None and not text_override:
            transcript_task = asyncio.create_task(transcribe_utterance(target, wav_bytes))

        await self.send_event({"type": "response.created", "response": {"id": response_id, "status": "in_progress"}})
        self.open_responses.add(response_id)
        splitter = local_live_read_back._ReadBackSentences()
        full_parts: List[str] = []
        status = "completed"
        turn_box: List[Dict[str, Any]] = []

        video_frame: Optional[Tuple[str, str, str]] = None
        annotation_cue = ""
        video_pinned = False

        async def _consume_transcript() -> str:
            nonlocal transcript_task
            if transcript_task is None:
                return ""
            task, transcript_task = transcript_task, None
            words = ""
            with contextlib.suppress(Exception):
                words = await task
            if words and not self.closed and gen == self.reply_gen:
                agent.replace_user_message_text(
                    turn_box[0] if turn_box else None,
                    words,
                    had_visual=video_frame is not None,
                    annotation_cue=annotation_cue,
                )
                await self.send_event({
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": f"user_{uuid.uuid4().hex[:12]}",
                    "transcript": words,
                })
            return words

        try:
            if (omni_cfg.get("vision") and video_epoch == self.call.video_epoch
                    and (self.call.video.active or self.call.video.pinned_b64)
                    and await self.call.video_permitted()):
                video_frame, annotation_cue, video_pinned = self.call.video.take_for_turn_with_cue()
            async with contextlib.aclosing(
                agent.reply(
                    self.call,
                    text_override,
                    target,
                    wav_bytes=wav_bytes if omni_cfg.get("audio_input") else None,
                    video_frame=video_frame,
                    annotation_cue=annotation_cue,
                    video_pinned=video_pinned,
                    video_epoch=video_epoch,
                    turn_box=turn_box,
                )
            ) as stream:
                async for delta in stream:
                    if self.closed or gen != self.reply_gen:
                        status = "cancelled"
                        break
                    ready_sentences = splitter.feed(delta)
                    if ready_sentences and not await self._speak_sentences(
                        gen, response_id, item_id, ready_sentences, full_parts
                    ):
                        status = "cancelled"
                        break
                if status == "completed":
                    tail = splitter.finish()
                    if tail and not await self._speak_sentences(gen, response_id, item_id, tail, full_parts):
                        status = "cancelled"
        except local_live_agent._LocalLiveFrontUnavailable:
            # Fast model unreachable before saying anything: speak the one
            # first-person unreachable line and hand the user's words to Hermes.
            try:
                if not await self._speak_sentences(
                    gen, response_id, item_id, [local_live_agent.LOCAL_LIVE_FRONT_UNREACHABLE_REPLY], full_parts
                ):
                    status = "cancelled"
                else:
                    fallback_words = text_override or (await _consume_transcript())
                    if fallback_words and not self.closed and gen == self.reply_gen:
                        starting = asyncio.ensure_future(self.call.start_turn(fallback_words))
                        try:
                            self.hermes_turn = await asyncio.shield(starting)
                        except asyncio.CancelledError:
                            with contextlib.suppress(Exception):
                                turn = await starting
                                if turn is not None:
                                    await self.call.cancel_turn(turn)
                            raise
                        hermes_splitter = local_live_read_back._ReadBackSentences()
                        while self.hermes_turn is not None:
                            if self.closed or gen != self.reply_gen:
                                status = "cancelled"
                                break
                            kind, h_delta = await self.hermes_turn.frames.get()
                            if kind == "done":
                                self.hermes_turn = None
                                break
                            if kind == "error":
                                self.hermes_turn = None
                                status = "failed"
                                break
                            ready_sentences = hermes_splitter.feed(h_delta)
                            if ready_sentences and not await self._speak_sentences(
                                gen, response_id, item_id, ready_sentences, full_parts
                            ):
                                status = "cancelled"
                                break
                        if status == "completed":
                            tail = hermes_splitter.finish()
                            if tail and not await self._speak_sentences(gen, response_id, item_id, tail, full_parts):
                                status = "cancelled"
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except Exception as exc:
                logger.warning("Direct omni Hermes fallback failed: %s", type(exc).__name__)
                status = "failed"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as exc:
            logger.warning("Direct omni reply failed: %s", type(exc).__name__)
            status = "failed"
        finally:
            final_status = "cancelled" if gen != self.reply_gen else status
            if self.closed or final_status == "cancelled":
                if transcript_task is not None and not transcript_task.done():
                    transcript_task.cancel()
                transcript_task = None
            else:
                await _consume_transcript()
            if response_id in self.open_responses and not self.closed:
                self.open_responses.discard(response_id)
                if final_status == "completed" and full_parts:
                    await self.send_event({
                        "type": "response.output_audio_transcript.done",
                        "response_id": response_id,
                        "item_id": item_id,
                        "transcript": " ".join(full_parts),
                    })
                await self.send_event({"type": "response.done", "response": {"id": response_id, "status": final_status}})

    async def _flush_speech(self) -> None:
        self.in_speech = False
        duration_s = len(self.pcm24_buf) / float(OMNI_OUTPUT_RATE * 2)
        raw24 = bytes(self.pcm24_buf)
        self.pcm24_buf.clear()
        if duration_s < DIRECT_VAD_MIN_SPEECH_S:
            return
        pcm16 = pcm16_24k_to_16k(raw24)
        if len(pcm16) < MIN_UTTERANCE_PCM16_BYTES:
            return
        wav_bytes = pcm16_to_wav(pcm16, OMNI_INPUT_RATE)
        await self._cancel_reply_async()
        gen = self.reply_gen
        self.reply_task = asyncio.create_task(self._answer_utterance(gen, wav_bytes))

    async def _on_audio_chunk(self, audio_b64: str) -> None:
        try:
            pcm24 = base64.b64decode(audio_b64)
        except (binascii.Error, ValueError):
            return
        if not pcm24:
            return
        now = time.monotonic()
        rms = pcm16_rms(pcm24)
        threshold = max(DIRECT_VAD_FLOOR_RMS, self.noise_rms * DIRECT_VAD_NOISE_MULT)
        if rms >= threshold:
            self.last_voice_at = now
            if not self.in_speech:
                self.in_speech = True
                self.speech_started_at = now
                self.pcm24_buf.clear()
                await self._cancel_reply_async()
                await self.send_event({"type": "input_audio_buffer.speech_started"})
                await self.send_event({"type": "output_audio_buffer.cleared"})
            self.pcm24_buf.extend(pcm24)
            max_24k = int(OMNI_OUTPUT_RATE * 2 * MAX_UTTERANCE_SECONDS)
            if len(self.pcm24_buf) >= max_24k:
                await self.send_event({"type": "input_audio_buffer.speech_stopped"})
                await self._flush_speech()
        else:
            if not self.in_speech:
                self.noise_rms = 0.92 * self.noise_rms + 0.08 * max(40.0, rms)
                return
            self.pcm24_buf.extend(pcm24)
            if now - self.last_voice_at >= DIRECT_VAD_SILENCE_S:
                await self.send_event({"type": "input_audio_buffer.speech_stopped"})
                await self._flush_speech()

    async def run(self, refuse: Callable[[int, str], Any]) -> None:
        idle = grok_live.RealtimeIdleWatch(speech_server.SPEECH_SERVER_IDLE_S)
        self.idle = idle
        await self.send_event({
            "type": "session.created",
            "session": {"id": f"sess_omni_{uuid.uuid4().hex[:12]}", "model": "conduit-omni"},
        })
        pending_text_turn = ""

        async def client_loop() -> None:
            nonlocal pending_text_turn
            while True:
                message = await self.ws.receive()
                if message.get("type") == "websocket.disconnect":
                    return
                text = message.get("text")
                data = message.get("bytes")
                size = len(text.encode("utf-8")) if text is not None else len(data or b"")
                if size > speech_server.SPEECH_SERVER_MAX_CLIENT_FRAME_BYTES:
                    raise ValueError("frame too large")
                idle.from_client(text)
                if text is None:
                    continue
                if await self.call.intercept(text):
                    if self.in_speech and '"conduit.audio.state"' in text:
                        with contextlib.suppress(ValueError, RecursionError):
                            parsed_state = json.loads(text)
                            if isinstance(parsed_state, dict) and parsed_state.get("type") == "conduit.audio.state" and parsed_state.get("muted") is True:
                                await self.send_event({"type": "input_audio_buffer.speech_stopped"})
                                await self._flush_speech()
                    continue
                try:
                    frame = json.loads(text)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(frame, dict):
                    continue
                kind = frame.get("type")
                if kind == "session.update":
                    await self.send_event({"type": "session.updated", "session": frame.get("session") or {}})
                elif kind == "input_audio_buffer.append":
                    audio_b64 = frame.get("audio")
                    if isinstance(audio_b64, str) and audio_b64:
                        await self._on_audio_chunk(audio_b64)
                elif kind in ("input_audio_buffer.commit", "input_audio_buffer.clear"):
                    if self.in_speech and kind == "input_audio_buffer.commit":
                        await self.send_event({"type": "input_audio_buffer.speech_stopped"})
                        await self._flush_speech()
                    elif kind == "input_audio_buffer.clear":
                        self.in_speech = False
                        self.pcm24_buf.clear()
                elif kind == "response.cancel":
                    self.in_speech = False
                    self.pcm24_buf.clear()
                    await self._cancel_reply_async()
                    await self.send_event({"type": "output_audio_buffer.cleared"})
                elif kind == "input_image_buffer.append":
                    if await self.call.video_permitted():
                        self.call.video.add_frame(
                            frame.get("image"),
                            "image/jpeg",
                            pinned=True,
                            source="photo",
                            annotated=frame.get("annotated") is True,
                            caption=sanitize_video_caption(frame.get("caption")),
                        )
                elif kind == "conversation.item.create":
                    item = frame.get("item") if isinstance(frame.get("item"), dict) else {}
                    words = local_live_read_back._local_live_item_words(item)
                    if words:
                        pending_text_turn = words[:local_live.LOCAL_LIVE_MAX_TURN_CHARS]
                elif kind == "response.create":
                    resp = frame.get("response") if isinstance(frame.get("response"), dict) else {}
                    inline = resp.get("input")
                    words = ""
                    if isinstance(inline, list):
                        words = " ".join(
                            w for w in (local_live_read_back._local_live_item_words(it) for it in inline) if w
                        )
                    if words.startswith(local_live_agent.LOCAL_LIVE_READY_PREFIX):
                        ready_gen = self.reply_gen
                        self.ready_task = asyncio.create_task(
                            self._handle_ready(words[:local_live.LOCAL_LIVE_MAX_TURN_CHARS], ready_gen)
                        )
                    elif words or pending_text_turn:
                        turn_text = (words or pending_text_turn)[:local_live.LOCAL_LIVE_MAX_TURN_CHARS]
                        pending_text_turn = ""
                        await self._cancel_reply_async()
                        gen = self.reply_gen
                        self.reply_task = asyncio.create_task(self._answer_utterance(gen, None, turn_text))

        client_task = asyncio.create_task(client_loop())
        watchdog_task = asyncio.create_task(idle.wait_idle())
        try:
            done, _ = await asyncio.wait({client_task, watchdog_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.closed = True
            await self._cancel_reply_async()
            for t in (client_task, watchdog_task):
                t.cancel()
            await asyncio.gather(client_task, watchdog_task, return_exceptions=True)
        if watchdog_task in done and client_task not in done:
            await refuse(1000, "Idle for too long")
            return
        exc = None if client_task.cancelled() else client_task.exception()
        if isinstance(exc, ValueError):
            await refuse(1009, "Frame too large")
