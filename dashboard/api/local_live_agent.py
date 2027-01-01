"""Local Live agent mode: a fast front model in front of Hermes."""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import contextlib
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request, Response

from . import capabilities, core, gemini_qwen_live, local_live, local_live_omni, speech_server

logger = core.logger
router = core.router


# --- Local Live agent mode: a fast front model in front of Hermes ------------
#
# One Hermes turn per utterance is slow to start talking (a full agent turn,
# often 8-15 s). In agent mode a quick model of the user's choosing holds the
# conversation and hands real work to Hermes as background jobs, like
# GPT-Live, Gemini and Grok do:
#
#   phone -> plugin: conduit.agent {instructions, tools}   (on connecting)
#   speech server -> /local-live/v1/chat/completions       (each utterance)
#   plugin -> front model (voice.local_live.front_model), streamed back
#   front model calls a tool -> plugin -> phone: conduit.tool.call
#   phone runs it (start_job, list_jobs, cancel_job, ...) -> conduit.tool.result
#
# The phone owns the tools and the jobs, exactly as for Grok Live: it starts
# a job in the call's chat and answers at once, and a job's outcome comes
# back later as a typed turn the phone sends while the call is quiet, which
# the speech server asks this route about like any utterance. The speech
# server never sees a tool (HF speech-to-speech errors on tool_choice).
#
# With no front model configured the call goes on as before: one Hermes turn
# per utterance, through conduit.turn. An engine that runs its own front
# model (Pipecat behind the relay, say) uses the same tools through
# /local-live/v1/tools and /local-live/v1/tools/call with the Local Live key.

LOCAL_LIVE_READY_PREFIX = "conduit-ready-"
LOCAL_LIVE_AGENT_MAX_INSTRUCTIONS = 64_000
LOCAL_LIVE_AGENT_MAX_TOOLS = 64
LOCAL_LIVE_AGENT_MAX_NOTE_CHARS = 4_000
# Messages kept for the front model: the call's recent conversation, tool
# calls included. Older ones go first, a user message always leads.
LOCAL_LIVE_AGENT_MAX_HISTORY = 60
LOCAL_LIVE_AGENT_MAX_HISTORY_CHARS = 60_000
LOCAL_LIVE_AGENT_MAX_TOOL_OUTPUT_CHARS = 16_000
# Tool rounds in one reply: a model that keeps calling tools stops here.
LOCAL_LIVE_AGENT_MAX_ROUNDS = 5
# How long one tool call waits for the phone. start_job answers once the
# job runs; a web lookup takes a few seconds.
LOCAL_LIVE_AGENT_TOOL_TIMEOUT_S = 30.0
# To connect, and between chunks of the front model's stream.
LOCAL_LIVE_FRONT_TIMEOUT_S = 30.0
LOCAL_LIVE_FRONT_MAX_LINE_BYTES = 1024 * 1024
# Said in the first person, as the call's one assistant: the fast model and
# Hermes are one voice to the user, never a go-between (issue 583).
LOCAL_LIVE_FRONT_UNREACHABLE_REPLY = "My quick model isn't answering right now, so this one will take me a little longer."
LOCAL_LIVE_AGENT_SPEECH_HINT = (
    "\nEverything you write is spoken aloud by a speech server as it streams: plain spoken sentences only, "
    "no markdown, lists, code, emoji or links. Keep replies short unless the user asks for more.")
# Ends a reply that broke off, in the fast model's conversation, so its next
# answer neither copies the fragment nor takes it for finished (notifier 1291).
LOCAL_LIVE_AGENT_CUT_OFF = " [cut off: this reply didn't finish]"
_LOCAL_LIVE_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_LOCAL_LIVE_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,64}")
_local_live_front_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="conduit-local-live-front")
_local_live_front_opener = urllib.request.build_opener(gemini_qwen_live._NoRedirect)
# Plain http only reaches private hosts; like the pairing claim, it skips any
# proxy so the key never crosses one in cleartext.
_local_live_front_direct_opener = urllib.request.build_opener(gemini_qwen_live._NoRedirect, urllib.request.ProxyHandler({}))


def _local_live_front_model_settings() -> Dict[str, Any]:
    """The profile's ``voice.local_live.front_model`` block (profile-scoped), or {}."""
    try:
        from hermes_cli.config import load_config
        config = load_config()
    except ImportError:
        return {}
    except Exception as exc:
        logger.warning("Local Live could not read the Hermes config: %s", type(exc).__name__)
        raise core.TokenError(503, f"The Hermes host could not read its config ({type(exc).__name__}).")
    voice = config.get("voice") if isinstance(config, dict) else None
    local = voice.get("local_live") if isinstance(voice, dict) else None
    front = local.get("front_model") if isinstance(local, dict) else None
    return front if isinstance(front, dict) else {}


def local_live_front_model_url(raw: Any) -> str:
    """The configured base URL as its chat-completions address.

    Any OpenAI-compatible server: ``http://box:8080/v1`` asks
    ``http://box:8080/v1/chat/completions``. Plain http only reaches private
    hosts, since the key travels with every request.
    """
    text = str(raw or "").strip()
    if not text:
        raise core.TokenError(503, "No fast model is set for Local Live (voice.local_live.front_model.base_url).")
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise core.TokenError(503, "The fast model's address is not valid.")
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    if scheme not in ("http", "https") or not host or parts.username or parts.password or parts.fragment \
            or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in text):
        raise core.TokenError(503, "The fast model's address must look like http://host:8080/v1.")
    if speech_server._speech_server_host_is_metadata(host):
        raise core.TokenError(503, "The fast model's address can't be a cloud metadata address.")
    if scheme == "http" and not speech_server._speech_server_host_is_private(host):
        raise core.TokenError(503, f"{host} is a public address, so the fast model needs https://.")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    return urllib.parse.urlunsplit((scheme, netloc, path, parts.query, ""))


def local_live_front_model_reasoning_effort(settings: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """The fast model's ``reasoning_effort`` (for a model that thinks before
    it answers: ``none`` asks for no thinking), or None when unset.
    TokenError(503) when what is set is not valid."""
    if settings is None:
        settings = _local_live_front_model_settings()
    raw_effort = settings.get("reasoning_effort")
    if raw_effort is None:
        return None
    if raw_effort is False:  # YAML's bare `off`
        return "none"
    effort = raw_effort.strip() if isinstance(raw_effort, str) else ""
    if (not isinstance(raw_effort, str) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw_effort)
            or (effort and not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", effort))):
        raise core.TokenError(503, "The fast model's reasoning_effort is not valid "
                                   "(voice.local_live.front_model.reasoning_effort).")
    return effort or None


def local_live_front_model_headers(settings: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """The fast model's extra HTTP request headers (``voice.local_live.
    front_model.headers``), or {} when unset; TokenError(503) when a name or
    value is not valid."""
    if settings is None:
        settings = _local_live_front_model_settings()
    raw_headers = settings.get("headers")
    if raw_headers is None:
        return {}
    if not isinstance(raw_headers, dict) or len(raw_headers) > 32:
        raise core.TokenError(503, "The fast model's headers must be a mapping of up to 32 names to "
                                   "values (voice.local_live.front_model.headers).")
    headers: Dict[str, str] = {}
    for name, value in raw_headers.items():
        if (not isinstance(name, str) or not _LOCAL_LIVE_HEADER_NAME.fullmatch(name)
                or not isinstance(value, str) or len(value) > 2048
                # A header goes out as latin-1: anything past it would fail every request.
                or any(ord(c) < 0x20 or ord(c) == 0x7F or ord(c) > 0xFF for c in value)):
            raise core.TokenError(503, "One of the fast model's headers has a name or value that is not valid "
                                       "(voice.local_live.front_model.headers).")
        headers[name] = value.strip()
    return headers


def local_live_front_model_target(
        settings: Optional[Dict[str, Any]] = None) -> Tuple[str, str, str, Optional[str], Dict[str, str]]:
    """(url, model, key, reasoning_effort, headers) for this profile's front
    model; TokenError(503) when unset or invalid."""
    if settings is None:
        settings = _local_live_front_model_settings()
    url = local_live_front_model_url(settings.get("base_url"))
    model = str(settings.get("model") or "").strip()
    if not model:
        raise core.TokenError(503, "Local Live's fast model has no model name (voice.local_live.front_model.model).")
    try:
        key = speech_server._speech_server_key(settings, config_key="voice.local_live.front_model.api_key_file")
    except core.TokenError:
        raise core.TokenError(503, "The fast model's key file (voice.local_live.front_model.api_key_file) can't be used.")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in key + model):
        raise core.TokenError(503, "The fast model's key or name contains a control character.")
    return (url, model, key, local_live_front_model_reasoning_effort(settings),
            local_live_front_model_headers(settings))


def local_live_front_model_status() -> Dict[str, Any]:
    """What Conduit's Local settings show about the front model. Conduit offers
    the reasoning_effort choice only when the key is here (an older plugin
    would ignore it), so it's in every answer."""
    try:
        settings = _local_live_front_model_settings()
    except core.TokenError as exc:
        return {"configured": False, "available": False, "base_url": None, "model": None, "has_key": False,
                "reasoning_effort": None, "reason": str(exc)}
    base_url = str(settings.get("base_url") or "").strip() or None
    model = str(settings.get("model") or "").strip() or None
    has_key = bool(str(settings.get("api_key") or "").strip() or str(settings.get("api_key_file") or "").strip())
    configured = base_url is not None or model is not None
    raw_effort = settings.get("reasoning_effort")
    # As it's set, valid or not, so Conduit can show it and change it.
    effort = "none" if raw_effort is False else str(raw_effort or "").strip() or None
    omni = local_live_omni.front_model_omni_settings(settings)
    extra: Dict[str, Any] = {}
    if omni["audio_input"] or omni["vision"] or omni["speech_url"] is not None:
        extra = {
            "audio_input": omni["audio_input"],
            "vision": omni["vision"],
            "speech_url": omni["speech_url"],
            "speech_model": omni["speech_model"],
            "speech_voice": omni["speech_voice"],
            "speech_available": omni["speech_available"],
            "speech_reason": omni["speech_reason"],
        }
    try:
        local_live_front_model_target(settings)
    except core.TokenError as exc:
        return {"configured": configured, "available": False, "base_url": base_url, "model": model,
                "has_key": has_key, "reasoning_effort": effort, "reason": str(exc) if configured else None, **extra}
    return {"configured": True, "available": True, "base_url": base_url, "model": model, "has_key": has_key,
            "reasoning_effort": effort, "reason": None, **extra}


def _local_live_sorted_keys(value: Any) -> Any:
    """``value`` with every object's keys in sorted order, lists as they were."""
    if isinstance(value, dict):
        return {key: _local_live_sorted_keys(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, list):
        return [_local_live_sorted_keys(item) for item in value]
    return value


def _local_live_agent_tool(raw: Any) -> Optional[Dict[str, Any]]:
    """A tool as chat completions takes it, from either the Realtime shape
    ({type, name, description, parameters}) or the chat one ({type, function}).
    Its keys go out in one fixed order whatever order the phone sent them in:
    a local server reuses its cached prompt only when the tools read the same
    on every call (Conduit builds before #2669 sent them in a new order each
    call)."""
    if not isinstance(raw, dict):
        return None
    function = raw.get("function") if isinstance(raw.get("function"), dict) else raw
    name = function.get("name")
    if not isinstance(name, str) or not _LOCAL_LIVE_TOOL_NAME.fullmatch(name):
        return None
    parameters = function.get("parameters")
    tool: Dict[str, Any] = {"name": name,
                            "parameters": parameters if isinstance(parameters, dict) else {"type": "object",
                                                                                           "properties": {}}}
    if isinstance(function.get("description"), str):
        tool["description"] = function["description"]
    return _local_live_sorted_keys({"type": "function", "function": tool})


class _LocalLiveAgent:
    """One call's front-model conversation and the tool calls it waits on."""

    def __init__(self, instructions: str, tools: List[Dict[str, Any]]) -> None:
        self.instructions = instructions
        self.tools = tools
        self.history: List[Dict[str, Any]] = []
        self.waiters: Dict[str, "asyncio.Future[str]"] = {}
        # Bumped by each new reply: an older one stops at its next step.
        self.generation = 0
        self.numbers = itertools.count(1)

    @classmethod
    def configured(cls, frame: Dict[str, Any], previous: Optional["_LocalLiveAgent"] = None) -> "_LocalLiveAgent":
        instructions = frame.get("instructions")
        instructions = instructions[:LOCAL_LIVE_AGENT_MAX_INSTRUCTIONS] if isinstance(instructions, str) else ""
        raw_tools = frame.get("tools") if isinstance(frame.get("tools"), list) else []
        tools, names = [], set()
        for raw in raw_tools[:LOCAL_LIVE_AGENT_MAX_TOOLS]:
            tool = _local_live_agent_tool(raw)
            if tool is not None and tool["function"]["name"] not in names:
                names.add(tool["function"]["name"])
                tools.append(tool)
        agent = cls(instructions, tools)
        if previous is not None:
            agent.history = previous.history
            agent.numbers = previous.numbers
            previous.close()
        return agent

    def note(self, text: Any) -> None:
        """Context the front model keeps without answering it (a turn typed
        in the attached chat)."""
        if isinstance(text, str) and text.strip():
            self._append({"role": "user", "content": text.strip()[:LOCAL_LIVE_AGENT_MAX_NOTE_CHARS]})

    def messages(self) -> List[Dict[str, Any]]:
        system = (self.instructions or "You are a helpful voice assistant.") + LOCAL_LIVE_AGENT_SPEECH_HINT
        messages: List[Dict[str, Any]] = [{"role": "system", "content": system}]
        # Every tool call needs its result next, or the server refuses the
        # conversation: one the user talked over gets a stand-in.
        owed: List[str] = []
        for message in self.history:
            if message.get("role") == "tool":
                if message.get("tool_call_id") in owed:
                    owed.remove(message["tool_call_id"])
                    messages.append(message)
                continue
            messages.extend(self._stand_ins(owed))
            owed = [item["id"] for item in message.get("tool_calls") or []]
            messages.append(message)
        messages.extend(self._stand_ins(owed))
        return messages

    @staticmethod
    def _stand_ins(owed: List[str]) -> List[Dict[str, Any]]:
        return [{"role": "tool", "tool_call_id": call_id,
                 "content": json.dumps({"status": "interrupted", "note": "The user spoke before this answered."})}
                for call_id in owed]

    @staticmethod
    def _history_entry_chars(message: Dict[str, Any]) -> int:
        content = message.get("content")
        if isinstance(content, list):
            # Active multimodal turn: base64 audio/image payloads are transient
            # and normalized back to short plain text when reply() finishes, so
            # count only their text parts against the text history budget.
            text_len = sum(
                len(p.get("text") or "")
                for p in content
                if isinstance(p, dict) and p.get("type") in ("text", "input_text")
            )
            return max(text_len, 64)
        return len(json.dumps(message))

    def _append(self, message: Dict[str, Any]) -> None:
        self.history.append(message)
        total = sum(self._history_entry_chars(m) for m in self.history)
        while len(self.history) > 1 and (len(self.history) > LOCAL_LIVE_AGENT_MAX_HISTORY
                                         or total > LOCAL_LIVE_AGENT_MAX_HISTORY_CHARS):
            total -= self._history_entry_chars(self.history.pop(0))
            # Never start on a tool result or an assistant's tool calls whose
            # user message went: the server would refuse the conversation.
            while len(self.history) > 1 and self.history[0].get("role") != "user":
                total -= self._history_entry_chars(self.history.pop(0))

    def resolve(self, call_id: str, output: str) -> bool:
        # Keep a resolved tool pending until run_tool has returned it to
        # the reply loop. A Canvas note must not split the call and result.
        waiter = self.waiters.get(call_id)
        if waiter is None or waiter.done():
            return False
        waiter.set_result(output[:LOCAL_LIVE_AGENT_MAX_TOOL_OUTPUT_CHARS])
        return True

    def close(self) -> None:
        self.generation += 1
        for waiter in self.waiters.values():
            if not waiter.done():
                waiter.cancel()
        self.waiters.clear()

    async def run_tool(self, call: Any, name: str, arguments: str, call_id: Optional[str] = None) -> str:
        """Asks the phone to run one tool; its output, or an error the model reads."""
        call_id = call_id or f"ll{next(self.numbers)}"
        waiter: "asyncio.Future[str]" = asyncio.get_running_loop().create_future()
        self.waiters[call_id] = waiter
        try:
            sent = await call.send({"type": "conduit.tool.call", "call_id": call_id, "name": name,
                                    "arguments": arguments or "{}"})
            if not sent:
                return json.dumps({"error": "Conduit isn't connected, so the tool couldn't run."})
            return await asyncio.wait_for(asyncio.shield(waiter), timeout=LOCAL_LIVE_AGENT_TOOL_TIMEOUT_S)
        except asyncio.TimeoutError:
            # Kept waiting: a late answer still reaches the phone as an update.
            return json.dumps({"status": "still_running",
                               "note": "No answer yet. If it comes, it arrives later as its own message."})
        except asyncio.CancelledError:
            if waiter.cancelled():
                return json.dumps({"error": "The call ended."})
            # The reply was dropped (the user talked over it): a later
            # answer is the phone's to say.
            raise
        finally:
            if self.waiters.get(call_id) is waiter:
                self.waiters.pop(call_id)

    def _drop_unanswered(self, user_entry: Dict[str, Any]) -> None:
        if self.history and self.history[-1] is user_entry:
            self.history.pop()

    @staticmethod
    def _tool_call_signature(name: str, arguments: str) -> Tuple[str, str]:
        raw = (arguments or "").strip()
        if raw:
            try:
                parsed = json.loads(raw)
                return (name, json.dumps(parsed, sort_keys=True, separators=(",", ":")))
            except Exception:
                pass
        return (name, " ".join(raw.split()))

    @staticmethod
    def replace_user_message_text(user_entry: Optional[Dict[str, Any]], text: str, *, had_visual: bool = False) -> None:
        """Normalizes a turn's user history entry to plain text once the turn
        finishes or off-path transcription completes, preserving multi-turn
        prefix caching and single-slot ``input_audio`` servers."""
        if not isinstance(user_entry, dict) or user_entry.get("role") != "user":
            return
        clean = " ".join((text or "").split())
        if had_visual and clean and not clean.startswith("[Shared "):
            clean = f"[Shared live video frame] {clean}"
        elif had_visual and not clean:
            clean = "[Shared live video frame]"
        user_entry["content"] = clean or "[Spoken audio turn]"

    async def reply(self, call: Any, text: str, target: Tuple[str, str, str, Optional[str], Dict[str, str]],
                    *, wav_bytes: Optional[bytes] = None,
                    video_frame: Optional[Tuple[str, str, str]] = None,
                    turn_box: Optional[List[Dict[str, Any]]] = None) -> Any:
        """The front model's spoken answer to ``text``, as it streams. Raises
        _LocalLiveFrontUnavailable when the model failed before saying or
        doing anything (Hermes may take the words), and _LocalLiveReplyFailed
        when it failed after that: the reply is unfinished, and handing the
        words on could do again what a tool already did (notifier 1291)."""
        utterance_buf = getattr(call, "utterance_audio", None)
        video_buf = getattr(call, "video", None)
        video_epoch = getattr(call, "video_epoch", None)
        if wav_bytes is None and video_frame is None and (utterance_buf is not None or video_buf is not None):
            has_buffered_audio = utterance_buf is not None and len(utterance_buf._pcm16_16k) > 0
            has_buffered_video = video_buf is not None and (video_buf.active or video_buf.pinned_b64 is not None)
            if has_buffered_audio or has_buffered_video:
                try:
                    omni_cfg = await core._run_scoped(
                        getattr(call, "profile", None) or None,
                        local_live_omni.front_model_omni_settings,
                        speech_server._speech_server_executor,
                    )
                except Exception:
                    omni_cfg = {}
                if omni_cfg.get("audio_input") and utterance_buf is not None:
                    wav_bytes = utterance_buf.take_wav()
                elif utterance_buf is not None:
                    utterance_buf.reset()
                if video_buf is not None and has_buffered_video:
                    if omni_cfg.get("vision"):
                        video_frame = video_buf.take_for_turn()
                    elif video_epoch is not None:
                        call.revoke_video()

        self.generation += 1
        generation = self.generation
        user_content = local_live_omni.build_multimodal_user_content(text, wav_bytes, video_frame)
        user_entry: Dict[str, Any] = {"role": "user", "content": user_content}
        if turn_box is not None:
            turn_box.append(user_entry)
        self._append(user_entry)
        said_anything = False
        ran_a_tool = False
        seen_calls: set = set()
        repeat_question = False
        budget = local_live.LOCAL_LIVE_MAX_REPLY_CHARS
        try:
            for round_number in range(LOCAL_LIVE_AGENT_MAX_ROUNDS):
                spoken: List[str] = []
                tool_calls: Dict[int, Dict[str, Any]] = {}
                completed = False
                failed = False
                try:
                    source = _local_live_front_stream
                    if round_number == 0 and self.history and self.history[-1] is user_entry and any(_canvas_delegates(t) for t in self.tools):
                        source = _canvas_first_response
                    # Tool rounds and HTTP retries can both outlive the grant
                    # for a photo. Carry its original epoch through to dispatch.
                    options = {}
                    if video_frame is not None and video_epoch is not None:
                        options["video_grant"] = (call, video_epoch)
                    # Other turns may still be streaming. Their model copies
                    # belong only to those turns, not this request's history.
                    messages = [_without_photo(m) if m is not user_entry else m for m in self.messages()]
                    if repeat_question:
                        # A read did not change the Canvas. Preserve the question for
                        # this one answer even on servers without transcription.
                        # Do not persist the audio, or replay a mutating tool.
                        prompt = {"type":"text", "text":"The Canvas read is complete. Use the returned data to answer the original spoken question exactly. Do not read it again. Only edit if the user explicitly requested it."}
                        messages = [dict(m, content=user_content + [prompt]) if m is user_entry else m for m in messages]
                        repeat_question = False
                    async with contextlib.aclosing(source(target, messages, self.tools, **options)) as stream:
                        async for kind, value in stream:
                            if generation != self.generation:
                                # A reconnect took over: the new connection
                                # starts with a conversation that alternates.
                                if not said_anything and not tool_calls:
                                    self._drop_unanswered(user_entry)
                                return
                            if kind == "text":
                                # A model that never stops talking is cut off
                                # like an over-long Hermes reply.
                                value = value[:budget]
                                budget -= len(value)
                                spoken.append(value)
                                said_anything = True
                                yield value
                                if budget <= 0:
                                    return
                            elif kind == "tool_call":
                                slot = tool_calls.setdefault(value["index"], {"id": "", "name": "", "arguments": ""})
                                slot["id"] = value.get("id") or slot["id"]
                                slot["name"] = value.get("name") or slot["name"]
                                slot["arguments"] += value.get("arguments") or ""
                    completed = True
                    for index, slot in tool_calls.items():
                        slot["id"] = slot["id"] or f"call_{generation}_{index}"
                except _LocalLiveFrontUnavailable as exc:
                    if said_anything or ran_a_tool:
                        failed = True
                        raise _LocalLiveReplyFailed(str(exc)) from exc
                    self._drop_unanswered(user_entry)
                    raise
                finally:
                    # What was said stays in the conversation, even when the user
                    # talked over it and the stream was dropped.
                    if spoken or (completed and tool_calls):
                        content = "".join(spoken)
                        if failed and content:
                            # The next answer shouldn't take the fragment for a
                            # finished reply. A fixed suffix, so the conversation
                            # before it stays byte for byte for the prompt cache.
                            content += LOCAL_LIVE_AGENT_CUT_OFF
                        message: Dict[str, Any] = {"role": "assistant", "content": content}
                        if completed and tool_calls:
                            message["tool_calls"] = [
                                {"id": slot["id"], "type": "function",
                                 "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"}}
                                for _, slot in sorted(tool_calls.items()) if slot["name"]]
                            if not message["tool_calls"]:
                                del message["tool_calls"]
                        self._append(message)
                calls = [slot for _, slot in sorted(tool_calls.items()) if slot["name"]]
                if not calls:
                    if round_number == 0 and not said_anything:
                        # An empty answer (a wrong address that answers with a
                        # web page, say) is a failure too: Hermes takes it.
                        self._drop_unanswered(user_entry)
                        raise _LocalLiveFrontUnavailable("The fast model gave no answer")
                    return
                all_duplicate = True
                for slot in calls:
                    if generation != self.generation:
                        return
                    sig = self._tool_call_signature(slot["name"], slot["arguments"])
                    if round_number == 0 and not text and isinstance(user_content, list) and len(calls) == 1 and slot["name"] == "conduit_canvas":
                        try:
                            repeat_question = json.loads(slot["arguments"]).get("action") == "read"
                        except (ValueError, AttributeError, TypeError):
                            pass
                    if sig in seen_calls:
                        output = json.dumps({
                            "status": "already_sent",
                            "note": "Already sent to Hermes in this turn. Stop calling tools and wait for Hermes to finish.",
                        })
                    else:
                        all_duplicate = False
                        seen_calls.add(sig)
                        ran_a_tool = True
                        output = await self.run_tool(call, slot["name"], slot["arguments"])
                    self._append({"role": "tool", "tool_call_id": slot["id"], "content": output})
                    # A confirmed Canvas submission has its own visual progress and
                    # silent revision updates. Do not hold the mic for a second
                    # inference and a lengthy spoken summary while Hermes works.
                    if len(calls) == 1 and slot["name"] == "conduit_canvas" and not said_anything:
                        try:
                            delegated = json.loads(slot["arguments"]).get("action") == "delegate"
                            admitted = json.loads(output).get("status") == "queued for Hermes, not yet saved"
                        except (ValueError, TypeError, AttributeError):
                            delegated = admitted = False
                        if delegated and admitted:
                            self._append({"role":"assistant","content":"Queued."})
                            yield "Queued."
                            return
                if all_duplicate and said_anything:
                    return
                # Normalize raw input_audio/image_url before the tool-result round:
                # re-sending raw audio tokens on round 1+ causes omni models (MiniCPM-o)
                # to re-trigger the same tool call in a loop instead of answering the result.
                if isinstance(user_entry.get("content"), list):
                    self.replace_user_message_text(user_entry, text, had_visual=video_frame is not None)
                if generation != self.generation:
                    return
        finally:
            if isinstance(user_entry.get("content"), list):
                self.replace_user_message_text(user_entry, text, had_visual=video_frame is not None)


class _LocalLiveFrontUnavailable(Exception):
    """The front model couldn't be asked (unreachable, refused, broken stream)."""


class _LocalLiveReplyFailed(Exception):
    """The front model's reply broke off unfinished: never a finished reply,
    and never handed to Hermes, which could repeat a tool's work."""


# The finish reasons of a reply the model meant to end there.
LOCAL_LIVE_FRONT_FINISHED = ("stop", "tool_calls", "function_call")


class _ThinkFilter:
    """Drops <think>…</think> from a streamed reply: reasoning models put
    their thinking there, and the speech server would read it out."""

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.thinking = False
        self.pending = ""

    def feed(self, text: str) -> str:
        self.pending += text
        out: List[str] = []
        while self.pending:
            tag = self.CLOSE if self.thinking else self.OPEN
            at = self.pending.find(tag)
            if at >= 0:
                if not self.thinking:
                    out.append(self.pending[:at])
                self.pending = self.pending[at + len(tag):]
                self.thinking = not self.thinking
                continue
            # Keep a tail that could be the start of the tag.
            keep = next((n for n in range(len(tag) - 1, 0, -1) if self.pending.endswith(tag[:n])), 0)
            if not self.thinking:
                out.append(self.pending[:len(self.pending) - keep])
            self.pending = self.pending[len(self.pending) - keep:]
            break
        return "".join(out)

    def flush(self) -> str:
        rest, self.pending = ("" if self.thinking else self.pending), ""
        return rest


_SENSITIVE_ERROR_RE = re.compile(
    r'(?i)(?<![A-Za-z0-9])(?:bearer\s+\S+|sk-[A-Za-z0-9_-]+)'
    # A quoted value goes whole, up to its closing quote or where the snippet was cut.
    r'|[A-Za-z0-9_-]*(?:api[_-]?key|token|secret|password)["\']?\s*[:=]\s*'
    r'(?:"(?:[^"\\]|\\.)*(?:"|\\?$)|\'(?:[^\'\\]|\\.)*(?:\'|\\?$)'
    # One without quotes runs to the space, or to the next key named.
    r'|(?:(?![,;&{\s]["\']?[A-Za-z0-9_-]*(?:api[_-]?key|token|secret|password)["\']?\s*[:=])\S)+)'
)


def _redact_error_snippet(raw: bytes, limit: int = 200) -> str:
    text = " ".join(raw[: limit * 2].decode("utf-8", "replace").split())
    if not text:
        return ""
    text = _SENSITIVE_ERROR_RE.sub("[redacted]", text)
    return text[:limit]


def _canvas_delegates(tool: Dict[str, Any]) -> bool:
    fn = tool.get("function") or {}
    if fn.get("name") != "conduit_canvas":
        return False
    schema = fn.get("parameters")
    for field in ("properties", "action", "enum"):
        schema = schema.get(field) if isinstance(schema, dict) else None
    return isinstance(schema, list) and "delegate" in schema


# Small audio models sometimes speak a handoff instead of producing a tool
# call. Only check the first response, before any side effect. No tool is
# synthesized from an assistant's words. Keep normal conversation streaming.
_PROMISE = re.compile(
    r"\b(?:queu(?:e|ed|ing)|queueing|delegat(?:e|ed|ing)|send(?:ing)?|sent|hand(?:ing|ed)? (?:off|over)|"
    r"ask(?:ing|ed)? hermes|forward(?:ing|ed)?|(?:am|now|currently) (?:checking|verifying))\b", re.I)


async def _canvas_first_response(target, messages, tools, **options):
    pending = []
    streaming = False
    async with contextlib.aclosing(_local_live_front_stream(target, messages, tools, **options)) as stream:
        async for kind, value in stream:
            if streaming:
                yield kind, value
                continue
            if kind == "tool_call":
                # Do not speak a premature promise. The tool result round
                # will say whether the request really went through.
                pending.clear()
                streaming = True
                yield kind, value
                continue
            pending.append(value)
            prefix = "".join(pending).lstrip()
            if not re.match(r"^(?:i|we|let|sure|ok|all right|yes|sending|queu|delegat|hermes)", prefix, re.I) or (
                    len(prefix) > 80 and not _PROMISE.search(prefix)):
                streaming = True
                yield "text", "".join(pending)
                pending.clear()
    if not pending:
        return
    phrase = "".join(pending)
    if (not _PROMISE.search(phrase) or re.search(r"\b(?:a|the|message) queue (?:node|box|connects|is|between)\b", phrase, re.I) or
            not re.search(r"\b(?:hermes|canvas|box(?:es)?|diagram|tree|badge[s]?|cards?|nodes?|labels?|titles?)\b", phrase, re.I) or
            re.search(r"\b(?:cannot|can't|not|unable|couldn't|didn't|don't)\b", phrase, re.I)):
        yield "text", phrase
        return

    # One transient clarification appended to the original audio/text.
    # Never alter cached history, resend a real job, or ask the model to
    # treat its own ungrounded promise as the user's authorization.
    instruction = ("If the user requested a Canvas enrichment, verification or correction, call conduit_canvas now, "
                   "action delegate, goal the user's exact request. Do not speak first. "
                   "If no change requested, do not call a tool.")
    if not messages or messages[-1].get("role") != "user":
        yield "text", "I couldn't confirm a Canvas request."
        return
    raw = messages[-1].get("content")
    clarified = (raw + [{"type":"text", "text":instruction}] if isinstance(raw, list)
                 else str(raw) + "\n" + instruction)
    retry = messages[:-1] + [{"role":"user", "content":clarified}]
    logger.info("Canvas handoff had no tool receipt. Checking the original request once.")
    pieces = []
    async with contextlib.aclosing(_local_live_front_stream(target, retry, tools, **options)) as stream:
        async for kind, value in stream:
            if kind == "tool_call":
                pieces.append(value)
    try:
        if (pieces and {p["index"] for p in pieces} == {0}
                and {p["name"] for p in pieces if p.get("name")} == {"conduit_canvas"}
                and json.loads("".join(p.get("arguments","") for p in pieces)).get("action") == "delegate"):
            for piece in pieces:
                yield "tool_call", piece
            return
    except (ValueError, AttributeError, TypeError, KeyError):
        pass
    yield "text", "I couldn't confirm a Canvas request. Nothing was sent."


def _without_photo(message: Dict[str, Any]) -> Dict[str, Any]:
    content = message.get("content")
    if not isinstance(content, list):
        return message
    kept = [part for part in content if not isinstance(part, dict) or part.get("type") != "image_url"]
    return {**message, "content": kept or "[Photo unavailable]"}


async def _local_live_front_stream(target: Tuple[str, str, str, Optional[str], Dict[str, str]],
                                   messages: List[Dict[str, Any]],
                                   tools: List[Dict[str, Any]], *,
                                   video_grant: Optional[Tuple[Any, int]] = None) -> Any:
    """("text", words) and ("tool_call", {index, id, name, arguments}) from
    the front model as they arrive. The request runs on a worker thread
    (urllib), which stops at its next line once this generator closes."""
    url, model, key, reasoning_effort, extra_headers = target
    body: Dict[str, Any] = {"model": model, "messages": messages, "stream": True}
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    loop = asyncio.get_running_loop()
    queue: "asyncio.Queue[Tuple[str, Any]]" = asyncio.Queue()
    stop = threading.Event()

    def put(item: Tuple[str, Any]) -> None:
        if not stop.is_set():
            loop.call_soon_threadsafe(queue.put_nowait, item)

    image_withdrawn = False

    def ask(payload: Dict[str, Any]) -> Tuple[Optional[int], str]:
        """Streams one request into the queue; (HTTP status, redacted error snippet) on refusal."""
        nonlocal image_withdrawn
        addresses = speech_server._speech_server_check_resolved_host(url)
        if url.startswith("http:"):
            # Never through a proxy: dial the addresses just checked.
            direct, opener = True, _local_live_front_direct_opener
        else:
            opener = core._proxy_opener(_local_live_front_opener, gemini_qwen_live._proxied_opener)
            # Direct unless a proxy will really take it: CONDUIT_PUSH_PROXY or
            # the environment's, either skipped for a NO_PROXY host.
            push_proxy = core._push_proxy()
            pushed = push_proxy is not None and push_proxy.proxies("https", urllib.parse.urlsplit(url).hostname or "")
            direct = not pushed and not speech_server._speech_server_https_proxied(url)
        pinned = speech_server._speech_server_pinned(url, addresses, direct)
        if pinned is not None:
            opener = speech_server._speech_server_pinned_opener(pinned, gemini_qwen_live._NoRedirect)
        headers: Dict[str, str] = {
            name: value for name, value in extra_headers.items()
            if name.lower() not in ("accept", "authorization", "content-type", "user-agent")}
        headers.update({"Content-Type": "application/json", "Accept": "text/event-stream",
                        # Some providers refuse Python's own.
                        "User-Agent": f"Hermes-Conduit-Notifier/{capabilities.LOADED_VERSION or 'unknown'}"})
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if video_grant is not None:
            call, epoch = video_grant
            try:
                with core._profile_scope(call.profile or None):
                    settings = _local_live_front_model_settings()
                    allowed = (local_live_omni._as_bool(settings.get("vision"))
                               and local_live_front_model_target(settings)[:2] == target[:2])
            except Exception:
                allowed = False
            if image_withdrawn or not allowed or call.closed or call.video_epoch != epoch:
                # Never mutate the event loop's history from this worker.
                image_withdrawn = True
                payload = {**payload, "messages": [_without_photo(m) for m in payload["messages"]]}
        request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers,
                                         method="POST")
        try:
            response = opener.open(request, timeout=LOCAL_LIVE_FRONT_TIMEOUT_S)
        except urllib.error.HTTPError as exc:
            snippet = ""
            try:
                if exc.code == 400:
                    snippet = _redact_error_snippet(exc.read(512))
            except Exception:
                snippet = ""
            finally:
                exc.close()
            return exc.code, snippet
        with response:
            if "json" in (response.headers.get("Content-Type") or "") and \
                    "event-stream" not in (response.headers.get("Content-Type") or ""):
                # A server that ignored "stream": one whole answer.
                put(("whole", response.read(LOCAL_LIVE_FRONT_MAX_LINE_BYTES * 4)))
                return None, ""
            while not stop.is_set():
                line = response.readline(LOCAL_LIVE_FRONT_MAX_LINE_BYTES)
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text.startswith("data:"):
                    continue
                data = text[5:].strip()
                if data == "[DONE]":
                    put(("finished", None))
                    break
                put(("data", data))
        return None, ""

    def _plain_messages(msgs: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
        changed = False
        out: List[Dict[str, Any]] = []
        for msg in msgs:
            content = msg.get("content")
            if isinstance(content, list):
                text_parts = [p["text"] for p in content if isinstance(p, dict)
                              and p.get("type") in ("text", "input_text") and isinstance(p.get("text"), str)
                              and p["text"].strip()]
                if not text_parts:
                    has_audio = any(isinstance(p, dict) and p.get("type") == "input_audio" for p in content)
                    has_image = any(isinstance(p, dict) and p.get("type") == "image_url" for p in content)
                    if has_audio:
                        text_parts = ["[Spoken audio turn with call video frame]" if has_image else "[Spoken audio turn]"]
                    elif has_image:
                        text_parts = ["[Call video frame]"]
                    else:
                        return None
                changed = True
                out.append({**msg, "content": " ".join(text_parts)})
            else:
                out.append(msg)
        return out if changed else None

    def ask_with_502_retry(payload: Dict[str, Any]) -> Tuple[Optional[int], str]:
        status, detail = ask(payload)
        if status == 502 and not stop.is_set() and not stop.wait(0.3):
            logger.info("Local Live's fast model returned HTTP 502; retrying once after 300ms")
            status, detail = ask(payload)
        return status, detail

    def run() -> None:
        try:
            current = dict(body)
            status, detail = ask_with_502_retry(current)
            if status == 400 and "reasoning_effort" in current:
                logger.info("Local Live's fast model refused reasoning_effort (%s); retrying without it", detail or "400")
                current = {k: v for k, v in current.items() if k != "reasoning_effort"}
                status, detail = ask_with_502_retry(current)
            if status == 400:
                plain = _plain_messages(current["messages"])
                if plain is not None:
                    logger.info("Local Live's fast model refused multimodal input (%s); retrying with text", detail or "400")
                    current = {**current, "messages": plain}
                    status, detail = ask_with_502_retry(current)
            if status == 400 and tools:
                # A server without tool support refuses the request: talk
                # without them rather than not at all.
                logger.info("Local Live's fast model refused tools (%s); answering without them", detail or "400")
                current = {k: v for k, v in current.items() if k not in ("tools", "tool_choice")}
                status, detail = ask_with_502_retry(current)
            put(("status", status) if status is not None else ("end", None))
        except core.ProxyUnavailableError:
            put(("error", "CONDUIT_PUSH_PROXY could not be applied on this Hermes host"))
        except Exception as exc:  # noqa: BLE001 — any failure ends the stream
            put(("error", type(exc).__name__))

    _local_live_front_executor.submit(run)
    think = _ThinkFilter()
    # A stream is finished by [DONE] or a finish reason, never by its
    # connection closing: one that drops mid-reply is broken, its last tool
    # call perhaps cut off mid-arguments (notifier 1291).
    finished = False
    try:
        while True:
            kind, value = await queue.get()
            if kind == "finished":
                finished = True
                continue
            if kind == "error" and finished:
                # A connection that broke after the reply's end lost nothing.
                kind = "end"
            if kind == "end":
                if not finished:
                    logger.warning("Local Live's fast model stream ended before its reply did")
                    raise _LocalLiveFrontUnavailable("The stream ended before the reply did")
                rest = think.flush()
                if rest:
                    yield "text", rest
                return
            if kind == "status":
                logger.warning("Local Live's fast model refused the request: HTTP %s", value)
                raise _LocalLiveFrontUnavailable(f"HTTP {value}")
            if kind == "error":
                logger.warning("Local Live couldn't reach its fast model: %s", value)
                raise _LocalLiveFrontUnavailable(value)
            if kind == "whole":
                try:
                    whole = json.loads(value)["choices"][0]
                    choice = whole["message"]
                except (ValueError, KeyError, IndexError, TypeError):
                    raise _LocalLiveFrontUnavailable("unreadable answer")
                if not isinstance(choice, dict):
                    raise _LocalLiveFrontUnavailable("unreadable answer")
                reason = whole.get("finish_reason")
                if reason is not None and reason not in LOCAL_LIVE_FRONT_FINISHED:
                    raise _LocalLiveFrontUnavailable(f"The answer stopped: {reason}")
                finished = True
                content = choice.get("content")
                words = think.feed(content if isinstance(content, str) else "") + think.flush()
                if words:
                    yield "text", words
                items = choice.get("tool_calls")
                for index, item in enumerate(items if isinstance(items, list) else []):
                    if not isinstance(item, dict):
                        continue
                    function = item.get("function") if isinstance(item.get("function"), dict) else {}
                    yield "tool_call", {"index": index, "id": item.get("id"), "name": function.get("name"),
                                        "arguments": function.get("arguments") or ""}
                continue
            try:
                chunk = json.loads(value)
            except ValueError:
                continue
            if isinstance(chunk, dict) and chunk.get("error") is not None:
                logger.warning("Local Live's fast model reported an error mid-reply")
                raise _LocalLiveFrontUnavailable("The model reported an error")
            try:
                choice = chunk["choices"][0]
                delta = choice.get("delta") or {}
            except (KeyError, IndexError, TypeError, AttributeError):
                # A usage chunk after the last choice, say.
                continue
            if not isinstance(delta, dict):
                continue
            reason = choice.get("finish_reason")
            if reason is not None:
                if reason not in LOCAL_LIVE_FRONT_FINISHED:
                    # Cut off by the server's own length limit or filter.
                    raise _LocalLiveFrontUnavailable(f"The reply stopped: {reason}")
                finished = True
            content = delta.get("content")
            if isinstance(content, str) and content:
                words = think.feed(content)
                if words:
                    yield "text", words
            items = delta.get("tool_calls")
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                function = item.get("function") if isinstance(item.get("function"), dict) else {}
                index = item.get("index") if isinstance(item.get("index"), int) else 0
                arguments = function.get("arguments")
                yield "tool_call", {"index": index, "id": item.get("id"), "name": function.get("name"),
                                    "arguments": arguments if isinstance(arguments, str)
                                    else (json.dumps(arguments) if arguments is not None else "")}
    finally:
        stop.set()


async def _local_live_front_target(profile: str) -> Optional[Tuple[str, str, str, Optional[str], Dict[str, str]]]:
    """The front model to ask, or None (not set up: Hermes answers each turn)."""
    try:
        return await core._run_scoped(profile, local_live_front_model_target, speech_server._speech_server_executor)
    except core.TokenError:
        return None
    except Exception:  # noqa: BLE001 — a broken config falls back to Hermes turns
        logger.warning("Local Live couldn't read its fast model's settings", exc_info=True)
        return None


@router.get("/local-live/v1/tools")
async def get_local_live_tools(request: Request, response: Response) -> Dict[str, Any]:
    """The tools the profile's live call offers, for an engine that runs its
    own front model."""
    response.headers["Cache-Control"] = "no-store"
    local_live._local_live_start_auth()
    profile = local_live._local_live_request_profile(request)
    local_live._local_live_acquire(profile)
    call = local_live._local_live_active_call(profile)
    agent = getattr(call, "agent", None) if call is not None else None
    return {"in_call": call is not None, "instructions": agent.instructions if agent else None,
            "tools": agent.tools if agent else []}


@router.post("/local-live/v1/tools/call")
async def post_local_live_tool_call(request: Request, response: Response) -> Dict[str, Any]:
    """Runs one of the call's tools on the phone: {name, arguments} ->
    {output}. start_job answers once the job runs; its outcome reaches the
    engine later as a conversation item and response.create on the relay."""
    response.headers["Cache-Control"] = "no-store"
    no_store = {"Cache-Control": "no-store"}
    local_live._local_live_start_auth()
    profile = local_live._local_live_request_profile(request)
    body = await core._read_json_body(request, local_live.LOCAL_LIVE_MAX_BODY_BYTES)
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name, str) or not _LOCAL_LIVE_TOOL_NAME.fullmatch(name):
        raise HTTPException(status_code=400, detail="Missing or invalid 'name'", headers=no_store)
    arguments = body.get("arguments")
    if isinstance(arguments, dict):
        arguments = json.dumps(arguments)
    elif arguments is None:
        arguments = "{}"
    elif not isinstance(arguments, str):
        raise HTTPException(status_code=400, detail="'arguments' must be an object or a JSON string", headers=no_store)
    local_live._local_live_acquire(profile)
    call = local_live._local_live_active_call(profile)
    agent = getattr(call, "agent", None) if call is not None else None
    if call is None or agent is None:
        raise HTTPException(status_code=409, detail=local_live.LOCAL_LIVE_NO_CALL_REPLY, headers=no_store)
    if not any(tool["function"]["name"] == name for tool in agent.tools):
        raise HTTPException(status_code=404, detail=f"This call has no tool named {name}", headers=no_store)
    return {"output": await agent.run_tool(call, name, arguments)}
