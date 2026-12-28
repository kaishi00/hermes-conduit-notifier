"""Local Live on a read-back speech server."""

from __future__ import annotations

import array
import asyncio
import base64
import binascii
import difflib
import json
import re
import time
import uuid
from collections import deque
import contextlib
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from . import core, grok_live, local_live, local_live_agent, watch_local_live

logger = core.logger


# --- Local Live on a read-back speech server ----------------------------------
#
# Some speech servers only listen and read aloud: a response reads back the
# user text it's given, with no model behind it (what Classic voice's speak
# socket relies on), and a session that asks for automatic responses
# (turn_detection.create_response true) is refused. The farm's fleet voice
# adapter is one. Such a server never asks the model address for a reply, so
# on a Local Live call the plugin drives the turns itself, on the call's relay:
#
#   server: conversation.item.input_audio_transcription.completed
#     -> the call's turn (call.start_turn), as the model address starts one
#   the turn's reply, as it streams, in sentences
#     -> one read-back response.create per sentence (inline input)
#   server: input_audio_buffer.speech_started -> the reply stops playing
#     (barge-in), and waits: words end it, a sound that wasn't words has it go
#     on from the sentence the user was hearing (notifier issue 2085)
#
# A server that starts a response of its own while a turn is open (a ConvFill
# filler it speaks before the reply lands) is passed through: its response
# opens the reply the call sees, the sentences wait for its end and continue
# it, and its transcript joins with a space. The call still sees one response
# per reply.
#
# In agent mode (the phone sent conduit.agent and voice.local_live.front_model
# is set), the call's fast model answers instead, as on the model address
# (local_live_agent): its words are read back sentence by sentence the same
# way, its tools run on the phone, and the work it hands Hermes comes back as
# a typed turn. The readiness check is always the phone's own turn, and when
# the fast model can't answer the words go to a Hermes turn after the
# unreachable line. The Watch's call has no agent, so it keeps Hermes turns.
#
# The call's own side doesn't change: the phone's or the Watch's
# LocalLiveSession sends the same session.update and readiness check, and
# sees one response per reply, as from a server that answers by itself. The
# plugin finds out from the server's answer to that session.update: a server
# that refuses create_response for that reason gets the same session.update
# with automatic responses off, and the call goes on in read-back.
#
# A server with a model of its own (a hosted realtime model) never refuses:
# left alone it answers the user itself, and Hermes never gets a turn. With
# voice.speech_server.drive_turns the plugin runs the turns from the call's
# first session.update instead (the relay's ``drive``): automatic responses
# go off without waiting for a refusal, the session and every sentence tell
# the server to read the words aloud as written rather than answer them, and
# a response the server starts unasked is cancelled, never heard (a server
# may not honour create_response false). The check that a sentence came back
# as it was given still ends a call whose server answers instead.

# A sentence goes to the server once this long (the first of a reply at any
# length, so the reply starts sooner); shorter ones join the next.
LOCAL_LIVE_READ_BACK_SENTENCE_CHARS = 40
LOCAL_LIVE_READ_BACK_MAX_SENTENCE_CHARS = 400
# Text that waits this long with no sentence end goes anyway.
LOCAL_LIVE_READ_BACK_FLUSH_S = 1.2
LOCAL_LIVE_READ_BACK_TICK_S = 0.25
# A response the server goes quiet on this long (not started, or no audio
# since) is given up on.
LOCAL_LIVE_READ_BACK_RESPONSE_TIMEOUT_S = 30.0
# A cancelled response the server says nothing more about in this long is
# over: a server may drop one it hadn't started without a word.
LOCAL_LIVE_READ_BACK_CANCEL_TIMEOUT_S = 2.0
# Speech heard before the reply says anything holds its first sentence until
# the words are transcribed, at most this long.
LOCAL_LIVE_READ_BACK_HOLD_S = 10.0
# A reply cut by a sound goes on this long after the sound ended when the
# server never says what it heard. The sound's end is the server's
# speech_stopped or, sooner, the call's microphone going quiet: Hugging Face
# speech-to-speech with faster-whisper sends nothing at all after a noise's
# speech_started. Words that come later still stop it.
LOCAL_LIVE_READ_BACK_QUIET_S = 5.0
# A user is still talking while the microphone was last loud this recently.
LOCAL_LIVE_READ_BACK_PAUSE_S = 1.0
# The microphone is loud at this share of the sound's own peak, and never
# below the floor (mean PCM16 level). The peak counts from this long before
# the server announced the sound, which may be over by then.
LOCAL_LIVE_READ_BACK_LOUD_SHARE = 0.15
LOCAL_LIVE_READ_BACK_LOUD_FLOOR = 150.0
LOCAL_LIVE_READ_BACK_LEVEL_WINDOW_S = 2.0
# How far the call's playback runs behind the audio sent to it: a sentence
# that ended this recently may not have been heard whole.
LOCAL_LIVE_READ_BACK_PLAYBACK_LAG_S = 0.3
# A sentence that sounds keep cutting is said again this many times, then
# skipped, so a noisy room can't keep a reply on one sentence for good.
LOCAL_LIVE_READ_BACK_MAX_REPEATS = 2
# A sentence whose spoken transcript matches it this little was answered by a
# server with a model of its own; sentences shorter than this many words (or
# with digits, which a server may say in words) don't count, and it takes
# this many misses in a row to end the call.
LOCAL_LIVE_READ_BACK_MIN_MATCH = 0.6
LOCAL_LIVE_READ_BACK_CHECK_WORDS = 5
LOCAL_LIVE_READ_BACK_MISSES = 2
LOCAL_LIVE_NOT_READ_BACK = ("Your speech server doesn't read text back as it's given, "
                            "so it can't speak Hermes' replies in a Local Live call")
# How a read-back server refuses automatic responses: the error's code, or
# the session field it names.
_LOCAL_LIVE_READ_BACK_REFUSAL_CODES = ("realtime_live_unavailable",)
_LOCAL_LIVE_READ_BACK_REFUSAL_PARAMS = ("session.audio.input.turn_detection.create_response",
                                        "session.turn_detection.create_response")
_LOCAL_LIVE_READ_BACK_AUDIO = ('"response.output_audio.delta"', '"response.audio.delta"')
_LOCAL_LIVE_READ_BACK_CLIENT_KINDS = ('"session.update"', '"conversation.item.create"', '"response.create"',
                                      '"response.cancel"')
_LOCAL_LIVE_READ_BACK_TRANSCRIPT_DELTAS = ("response.output_audio_transcript.delta", "response.audio_transcript.delta")
_LOCAL_LIVE_READ_BACK_TRANSCRIPT_DONE = ("response.output_audio_transcript.done", "response.audio_transcript.done")
# What marks a driven server's sentence as the plugin's.
_LOCAL_LIVE_READ_BACK_MARK = {"conduit": "say"}
_LOCAL_LIVE_READ_BACK_WORD = re.compile(r"[\w']+")


# Text that ends on a sentence's end, as watch_local_live's boundary reads one.
_LOCAL_LIVE_READ_BACK_ENDS_A_SENTENCE = re.compile(r"(?<!\d)[.!?…]+[\"'”’»)\]]*\s*$")


class _ReadBackSentences:
    """A reply's spoken text, as it streams, in sentences for a read-back
    server: the first as soon as it ends, the rest at least
    LOCAL_LIVE_READ_BACK_SENTENCE_CHARS long (shorter ones join the next),
    none past LOCAL_LIVE_READ_BACK_MAX_SENTENCE_CHARS. The text is already
    what's to be said (the phone's and the Watch's turns leave out what's
    written to be seen)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.raw = ""
        self.held = ""
        self.fed_at: Optional[float] = None
        self.emitted = 0

    def feed(self, text: str) -> List[str]:
        self.fed_at = self.clock()
        self.raw += text
        out: List[str] = []
        limit = LOCAL_LIVE_READ_BACK_MAX_SENTENCE_CHARS
        while True:
            match = watch_local_live._LOCAL_LIVE_WATCH_BOUNDARY.search(self.raw)
            if match is not None and match.end() <= limit:
                chunk, self.raw = self.raw[:match.end()], self.raw[match.end():]
                self._take(chunk, out)
            elif len(self.raw) > limit:
                # A sentence too long to wait for its end: cut on a space.
                cut = self.raw.rfind(" ", 0, limit)
                cut = cut if cut > 0 else limit
                chunk, self.raw = self.raw[:cut], self.raw[cut:]
                self._take(chunk, out, whole=True)
            else:
                break
        return out

    def tick(self) -> List[str]:
        """What has waited LOCAL_LIVE_READ_BACK_FLUSH_S since the last text
        with no sentence end (asked only while nothing else is to be said)."""
        out: List[str] = []
        if self.fed_at is None or self.clock() - self.fed_at < LOCAL_LIVE_READ_BACK_FLUSH_S:
            return out
        cut = self.raw.rfind(" ")
        if cut > 0:
            chunk, self.raw = self.raw[:cut], self.raw[cut:]
            self._take(chunk, out, whole=True)
        self._release(out)
        self.fed_at = None
        return out

    def finish(self) -> List[str]:
        out: List[str] = []
        if self.raw:
            chunk, self.raw = self.raw, ""
            self._take(chunk, out, whole=True)
        self._release(out)
        self.fed_at = None
        return out

    def _release(self, out: List[str]) -> None:
        if self.held:
            out.append(self.held)
            self.held = ""
            self.emitted += 1

    def _take(self, chunk: str, out: List[str], whole: bool = False) -> None:
        text = " ".join(chunk.split())
        if not text:
            return
        self.held = f"{self.held} {text}" if self.held else text
        wanted = 1 if self.emitted == 0 else LOCAL_LIVE_READ_BACK_SENTENCE_CHARS
        ends = whole or self.held[-1] in ".!?…:;\"'”’»)]"
        if (len(self.held) >= wanted and ends) or len(self.held) >= LOCAL_LIVE_READ_BACK_MAX_SENTENCE_CHARS:
            self._release(out)


def _local_live_read_back_matches(said: str, asked: str) -> Optional[bool]:
    """Whether the server's transcript of a response is the sentence it was
    given; None when the sentence can't tell (short, or with digits)."""
    said_words = _LOCAL_LIVE_READ_BACK_WORD.findall(said.lower())
    asked_words = _LOCAL_LIVE_READ_BACK_WORD.findall(asked.lower())
    if len(asked_words) < LOCAL_LIVE_READ_BACK_CHECK_WORDS or any(ch.isdigit() for ch in asked):
        return None
    return difflib.SequenceMatcher(None, said_words, asked_words).ratio() >= LOCAL_LIVE_READ_BACK_MIN_MATCH


def _local_live_turn_detections(update: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The session.update's turn detection blocks (the GA one and the beta
    one) that ask for automatic responses."""
    session = update.get("session")
    if not isinstance(session, dict):
        return []
    audio = session.get("audio")
    audio_input = audio.get("input") if isinstance(audio, dict) else None
    blocks = (audio_input.get("turn_detection") if isinstance(audio_input, dict) else None,
              session.get("turn_detection"))
    return [block for block in blocks if isinstance(block, dict) and block.get("create_response", True) is not False]


def _local_live_turn_detection(update: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The first turn detection that asks for automatic responses; None when none does."""
    detections = _local_live_turn_detections(update)
    return detections[0] if detections else None


def _local_live_read_back_update(update: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """The call's session.update with automatic responses off, and whether
    it wanted the reply to stop when the user speaks."""
    copy = json.loads(json.dumps(update))
    detections = _local_live_turn_detections(copy)
    interrupts = all(block.get("interrupt_response", True) is not False for block in detections)
    for block in detections:
        block["create_response"] = False
        block["interrupt_response"] = False
    return copy, interrupts


def _local_live_refuses_live(event: Dict[str, Any]) -> bool:
    """Whether an error is a read-back server refusing automatic responses."""
    error = event.get("error") if isinstance(event.get("error"), dict) else event
    return (error.get("code") in _LOCAL_LIVE_READ_BACK_REFUSAL_CODES
            or error.get("param") in _LOCAL_LIVE_READ_BACK_REFUSAL_PARAMS)


def _local_live_item_words(item: Any) -> Optional[str]:
    """A user message item's text (joined as _local_live_user_text joins a
    request's); None for any other item."""
    if not isinstance(item, dict) or item.get("role") != "user":
        return None
    content = item.get("content")
    if not isinstance(content, list):
        return None
    parts = [part["text"] for part in content if isinstance(part, dict)
             and part.get("type") in ("text", "input_text") and isinstance(part.get("text"), str)]
    return " ".join(" ".join(parts).split())[:local_live.LOCAL_LIVE_MAX_TURN_CHARS]


def _local_live_read_back_response(status: Optional[str], response_id: str) -> str:
    """A response event for the call: created (status None) or done."""
    response: Dict[str, Any] = {"id": response_id, "object": "realtime.response",
                                "status": status or "in_progress", "output": []}
    return json.dumps({"type": "response.done" if status else "response.created", "response": response})


class _ReadBackPlayback:
    """When each sentence sent to the call plays there, estimated from its
    audio's length: a server sends a reply faster than it plays, so what the
    server has finished, the user may not have heard."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        # Reads the audio's format and length, and keeps when it all has played.
        self.audio = grok_live.RealtimeIdleWatch(0.0, clock)
        # Sentences with audio sent, oldest first: [text, when it has played].
        self.sentences: List[List[Any]] = []

    def begin(self, sentence: str) -> None:
        self.sentences = [entry for entry in self.sentences if self._unheard(entry)]
        self.sentences.append([sentence, None])

    def sent(self, text: str, sentence: bool) -> None:
        """An audio frame passed on to the call, ``sentence``'s or a filler's."""
        self.audio.from_server(text)
        if sentence and self.sentences:
            self.sentences[-1][1] = self.audio.playing_until

    def _unheard(self, entry: List[Any]) -> bool:
        return entry[1] is not None and entry[1] + LOCAL_LIVE_READ_BACK_PLAYBACK_LAG_S > self.clock()

    def unheard(self, speaking: bool = False) -> List[str]:
        """The sentences not yet heard whole, the one playing first;
        ``speaking`` when the server is still saying the last one."""
        last = len(self.sentences) - 1
        return [entry[0] for index, entry in enumerate(self.sentences)
                if self._unheard(entry) or (speaking and index == last)]

    def stop(self) -> None:
        """The call stopped playing."""
        self.sentences = []
        self.audio.playing_until = 0.0


class _ReadBackMicrophone:
    """When the call's microphone last heard the sound the server announced,
    from the level of the PCM16 audio on its way there."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        # The latest frames: (when, level).
        self.levels: deque = deque()
        self.peak = 0.0
        # When the sound was announced, and when it was last loud.
        self.since = self.loud_at = 0.0

    def frame(self, audio: Any) -> None:
        """One input_audio_buffer.append's base64 audio."""
        try:
            data = base64.b64decode(audio)
        except (TypeError, ValueError, binascii.Error):
            return
        samples = array.array("h", data[:len(data) // 2 * 2])[::8]
        if not samples:
            return
        level = sum(map(abs, samples)) / len(samples)
        now = self.clock()
        self.levels.append((now, level))
        while now - self.levels[0][0] > LOCAL_LIVE_READ_BACK_LEVEL_WINDOW_S:
            self.levels.popleft()
        self.peak = max(self.peak, level)
        if level >= max(LOCAL_LIVE_READ_BACK_LOUD_FLOOR, self.peak * LOCAL_LIVE_READ_BACK_LOUD_SHARE):
            self.loud_at = now

    def sound(self) -> None:
        """The server heard a sound start."""
        self.since = self.loud_at = self.clock()
        self.peak = max((level for _, level in self.levels), default=0.0)

    def quiet_for(self) -> float:
        return self.clock() - self.loud_at


class _ReadBackFrontTurn:
    """A turn the call's fast model answers (agent mode), shaped like the
    phone's turn: its reply arrives on ``frames`` as ("delta", text) and ends
    with ("done", ""). A fast model that can't answer says so, and the words
    go to a Hermes turn whose reply follows on the same frames, as on the
    model address."""

    def __init__(self, call: Any, words: str, target: Tuple[str, str, str, Optional[str], Dict[str, str]]) -> None:
        self.call = call
        self.frames: "asyncio.Queue[Tuple[str, str]]" = asyncio.Queue()
        # The Hermes turn it fell back to, until its reply ends.
        self.hermes: Any = None
        self.task = asyncio.ensure_future(self._run(words, target))
        local_live._local_live_tasks.add(self.task)
        self.task.add_done_callback(local_live._local_live_task_done)

    async def _run(self, words: str, target: Tuple[str, str, str, Optional[str], Dict[str, str]]) -> None:
        try:
            try:
                async with contextlib.aclosing(self.call.agent.reply(self.call, words, target)) as replies:
                    async for delta in replies:
                        self.frames.put_nowait(("delta", delta))
                return
            except local_live_agent._LocalLiveReplyFailed:
                # Broke off after saying or doing something: unfinished, and
                # never handed to Hermes, which could do a tool's work again.
                self.frames.put_nowait(("error", ""))
                return
            except local_live_agent._LocalLiveFrontUnavailable:
                # The fast model is down: this utterance goes to Hermes.
                self.frames.put_nowait(("delta", local_live_agent.LOCAL_LIVE_FRONT_UNREACHABLE_REPLY + " "))
                starting = asyncio.ensure_future(self.call.start_turn(words))
                try:
                    self.hermes = await asyncio.shield(starting)
                except asyncio.CancelledError:
                    # Let go while the phone was being asked: the turn it
                    # opens is let go too, never left running.
                    with contextlib.suppress(Exception):
                        turn = await starting
                        if turn is not None:
                            await self.call.cancel_turn(turn)
                    raise
            while self.hermes is not None:
                kind, delta = await self.hermes.frames.get()
                if kind == "done":
                    self.hermes = None
                    return
                self.frames.put_nowait((kind, delta))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a broken reply ends the turn, not the call
            logger.warning("Local Live: the fast model's reply failed", exc_info=True)
            self.frames.put_nowait(("error", ""))
        finally:
            self.frames.put_nowait(("done", ""))

    async def cancel(self) -> None:
        self.task.cancel()
        hermes, self.hermes = self.hermes, None
        if hermes is not None:
            await self.call.cancel_turn(hermes)


class _LocalLiveReadBack:
    """One Local Live connection's turns on a read-back speech server, run by
    the plugin between the call and the server (see above).

    ``from_client`` and ``from_server`` see each text frame first; a frame
    either goes on (unchanged, or changed) or stays here. ``to_client`` and
    ``to_server`` send frames of its own, in order with the relayed ones;
    ``fail`` ends the call with a reason. Everything runs on the relay's loop.
    """

    def __init__(self, call: Any, to_client: Callable[[str], Awaitable[None]],
                 fail: Callable[[str], Awaitable[None]], clock: Callable[[], float] = time.monotonic,
                 drive: Any = None) -> None:
        self.call = call
        # The profile has the plugin run the turns (speech_server's
        # SpeechServerDrive): read-back from the start, on any server.
        self.drive = drive if getattr(drive, "drives", False) else None
        # What the profile's settings add to a session.update either way
        # (the voice): speech_server's SpeechServerSetup.
        self.setup = drive
        drive = self.drive
        self.to_client = to_client
        self.fail = fail
        self.clock = clock
        self.to_server: Optional[Callable[[str], Awaitable[None]]] = None
        self.close_server: Optional[Callable[[], Awaitable[None]]] = None
        # Read-back is on: the server refused automatic responses, or the
        # profile has the plugin run the turns.
        self.on = drive is not None
        # A driven server's sentences carry a mark (response.metadata) that a
        # server may echo on the response it starts for one: once it has,
        # a response that starts without the mark is the server's own, even
        # while a sentence waits. A server that refuses the mark gets its
        # sentences without it.
        self.marks = drive is not None
        self.echoes = False
        # The call's session.update, until the server answers it.
        self.update: Optional[Dict[str, Any]] = None
        self.interrupts = True
        # A typed turn's words, until its response.create.
        self.typed: Optional[str] = None
        # The call's open turn, and the task speaking its reply.
        self.turn: Any = None
        self.follower: Optional["asyncio.Task[None]"] = None
        # The open turn's reply is all queued (or there's no turn), and
        # whether it broke off unfinished.
        self.turn_over = True
        self.turn_failed = False
        self.sentences: deque = deque()
        # The sentence of the server's response in progress, and whether the
        # server has started it.
        self.speaking: Optional[str] = None
        self.started = False
        # The id of the response that started while it waited.
        self.started_id: Optional[str] = None
        # When the call opened: a response that ends with the model address
        # not asked since is the server answering by itself.
        self.opened_at = time.time()
        # When the server last sent anything for it.
        self.heard_at = 0.0
        # That response was cancelled: its audio and transcript stay here.
        self.muting = False
        # The server is busy with a response this didn't ask for: the next
        # sentence waits for its end.
        self.blocked = False
        self.watchdog: Optional[asyncio.TimerHandle] = None
        # The reply the call sees: open from its turn until it ends, as one
        # response however many sentences it takes.
        self.reply_open = False
        self.reply_id: Optional[str] = None
        self.reply_sentences = 0
        # Something of the reply went to the server: speech over it stops it.
        self.reply_said = False
        # The server started a response of its own (a ConvFill filler): its
        # audio is the reply's opening — the call hears it, the sentences wait
        # for its end, and its id becomes the reply's. The call keys playback
        # on the active response, not the id (multi-sentence replies already
        # arrive under ids it never saw a created for), so later sentences
        # join it without rewriting.
        self.server_response: Optional[str] = None
        # Only a filler inside an open reply reaches the call: one between
        # turns has no reply to open, and stays with the plugin as before.
        self.filler_plays = False
        # Words of the reply came before this filler: its transcript joins
        # them with a space (its first delta, and its done).
        self.filler_after_words = False
        self.filler_spaced = False
        self.filler_said = False
        # The user started speaking before the reply said anything: it waits
        # for their words (or for nothing to come of them).
        self.held = False
        self.hold_timer: Optional[asyncio.TimerHandle] = None
        # The user's speech is still going, and the item it is.
        self.hearing = False
        self.hearing_item: Optional[str] = None
        # A sound cut the reply while it was being said: it's over for the
        # call, and its turn and unheard sentences wait to go on.
        self.parked = False
        self.playback = _ReadBackPlayback(clock)
        self.microphone = _ReadBackMicrophone(clock)
        # The sentence sounds keep cutting, and how often in a row.
        self.repeats: Tuple[str, int] = ("", 0)
        # The call ended here (the server isn't reading back): nothing more
        # of the server's goes on.
        self.ended = False
        # The response in progress is the reply's second sentence or later:
        # its transcript starts with a space.
        self.spaced = False
        self.misses = 0
        # Bumped by each new turn: a start that another overtook while it
        # waited for the call lets its own turn go.
        self.generation = 0
        self.closed = False

    def attach(self, to_server: Callable[[str], Awaitable[None]],
               close_server: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        self.to_server = to_server
        self.close_server = close_server

    def close(self) -> None:
        self.closed = True
        self._release()
        if isinstance(self.turn, _ReadBackFrontTurn):
            # The fast model stops with the call.
            self.turn.task.cancel()
        if self.follower is not None:
            self.follower.cancel()
            self.follower = None
        if self.watchdog is not None:
            self.watchdog.cancel()
            self.watchdog = None

    # The call's frames.

    def passed_on(self, text: str) -> str:
        """A frame from_client left to the relay, as it goes on to the server:
        a call the server runs itself still gets the profile's voice."""
        if self.setup is None or self.drive is not None:
            return text
        return self.setup.client_frame(text)

    async def from_client(self, text: str) -> bool:
        """True for a frame that stays here (a turn this runs instead)."""
        if self.on and not self.closed and '"input_audio_buffer.append"' in text:
            with contextlib.suppress(ValueError, RecursionError, AttributeError):
                self.microphone.frame(json.loads(text).get("audio"))
            return False
        if self.closed or not any(kind in text for kind in _LOCAL_LIVE_READ_BACK_CLIENT_KINDS):
            return False
        try:
            frame = json.loads(text)
        except (ValueError, RecursionError):
            return False
        kind = frame.get("type") if isinstance(frame, dict) else None
        if kind == "session.update":
            if self.on:
                await self._send_update(frame)
                return True
            if _local_live_turn_detection(frame) is not None:
                self.update = frame
            return False
        if not self.on:
            return False
        if kind == "conversation.item.create":
            words = _local_live_item_words(frame.get("item"))
            if words is None:
                return False
            # A typed turn: its response.create follows.
            self.typed = words
            return True
        if kind == "response.create":
            response = frame.get("response") if isinstance(frame.get("response"), dict) else {}
            inline = response.get("input")
            if isinstance(inline, list):
                # The readiness check's marker, asked out of band.
                words = " ".join(word for word in (_local_live_item_words(item) for item in inline) if word)
            else:
                words = self.typed or ""
            self.typed = None
            await self._start(words[:local_live.LOCAL_LIVE_MAX_TURN_CHARS])
            return True
        if kind == "response.cancel":
            # The user stopped the reply on the phone. With no sentence in
            # progress here, the call's cancel still goes on: one the server
            # finished may still be playing, and a server that shuts its
            # microphone until its audio has played opens it again (#1325).
            return await self._stop(cancel_turn=True)
        return False

    # The server's frames.

    async def from_server(self, text: str) -> Optional[str]:
        """The frame to pass on to the call, or None for one that stays here."""
        if self.ended:
            return None
        if self.closed:
            return text
        if any(kind in text for kind in _LOCAL_LIVE_READ_BACK_AUDIO):
            if not self.on:
                return text
            if self.muting:
                # A cancelled response still being sent isn't over.
                self.heard_at = self.clock()
                return None
            if self.speaking is None and not self.filler_plays:
                return None
            self.heard_at = self.clock()
            if self.speaking is None:
                # Filler audio is reply speech: talking over it stops the turn.
                self.reply_said = True
            self.playback.sent(text, sentence=self.speaking is not None)
            return text
        if not self.on and self.update is None:
            if '"response.done"' in text:
                self._note_who_answered()
            return text
        try:
            event = json.loads(text)
        except (ValueError, RecursionError):
            return text
        kind = event.get("type") if isinstance(event, dict) else None
        if self.update is not None:
            if kind == "error" and _local_live_refuses_live(event):
                update, self.update = self.update, None
                self.on = True
                logger.info("Local Live: the speech server only reads text back; the plugin runs the call's turns")
                await self._send_update(update)
                return None
            if kind in ("session.updated", "error"):
                self.update = None
        if kind == "session.updated":
            self.playback.audio.from_server(text)
        if not self.on:
            return text
        if kind == "conversation.item.input_audio_transcription.completed":
            words = " ".join(str(event.get("transcript") or "").split())
            # The call shows the words before Hermes' turn for them starts.
            await self._tell(text)
            if words:
                self.hearing = False
                await self._start(words[:local_live.LOCAL_LIVE_MAX_TURN_CHARS])
            else:
                await self._heard_nothing(event)
            return None
        if kind == "conversation.item.input_audio_transcription.failed" and self.held:
            await self._tell(text)
            await self._heard_nothing(event)
            return None
        if kind == "input_audio_buffer.speech_stopped":
            self.hearing = False
            if self.parked:
                self._hold(LOCAL_LIVE_READ_BACK_QUIET_S)
            return text
        if kind == "input_audio_buffer.speech_started":
            await self._tell(text)
            # The call stops playing at once. Only words end the reply: until
            # the sound is transcribed its turn goes on, unsaid, and a cough
            # doesn't cost it, whether or not some of it was said already.
            self.hearing = True
            self.microphone.sound()
            self.hearing_item = str(event.get("item_id") or "") or None
            if self.interrupts:
                if self.parked:
                    self._hold()
                elif self.playback.unheard() or (self.reply_open and (
                        self.speaking is not None or self.reply_said or self.server_response is not None)):
                    await self._park()
                elif self.reply_open:
                    self._hold()
            return None
        if kind == "response.created":
            if self.muting:
                if self.speaking is not None:
                    self.started = True
                    # Cancelled before it started: its end should follow soon.
                    self._arm_watchdog(LOCAL_LIVE_READ_BACK_CANCEL_TIMEOUT_S)
                return None
            response = event.get("response") if isinstance(event.get("response"), dict) else {}
            if self.speaking is None and self.drive is not None:
                # A driven server answering by itself (it didn't honour
                # create_response false): its model isn't the call's, so the
                # response is cancelled and nothing of it is heard. The
                # sentences wait for its end, or for the server to say
                # nothing more about it.
                self.server_response = str(response.get("id") or f"resp_conduit_{uuid.uuid4().hex[:16]}")
                self.filler_plays = False
                self.muting = True
                self.started = False
                self._arm_watchdog(LOCAL_LIVE_READ_BACK_CANCEL_TIMEOUT_S)
                await self._send_server(json.dumps({"type": "response.cancel"}))
                return None
            if self.speaking is None:
                # The server started a response of its own (a ConvFill filler):
                # it opens the reply the call already sees, so its frames go
                # on and its id becomes the reply's; the sentences wait for
                # its end (_pump's guard) and join it as later items. One that
                # comes after a sentence plays on the response already open,
                # spaced from its words, so the call still sees one created.
                self.server_response = str(response.get("id")
                                           or f"resp_conduit_{uuid.uuid4().hex[:16]}")
                self.filler_plays = self.reply_open
                self.filler_after_words = self.filler_spaced = (
                    self.reply_open and (self.reply_sentences > 0 or self.filler_said))
                self.started = True
                self.heard_at = self.clock()
                self._arm_watchdog(LOCAL_LIVE_READ_BACK_RESPONSE_TIMEOUT_S)
                if self.reply_open and self.reply_id is None:
                    self.reply_id = self.server_response
                    return text
                return None
            if self.drive is not None and self.marks:
                metadata = response.get("metadata")
                if isinstance(metadata, dict) and metadata.get("conduit") == _LOCAL_LIVE_READ_BACK_MARK["conduit"]:
                    self.echoes = True
                elif self.echoes:
                    # The server's own response, started while the sentence
                    # was on its way: nothing of it is heard. The sentence
                    # goes again once it has ended.
                    self.sentences.appendleft(self.speaking)
                    self.reply_sentences -= 1
                    self.speaking, self.started = None, False
                    self.server_response = str(response.get("id") or f"resp_conduit_{uuid.uuid4().hex[:16]}")
                    self.filler_plays = False
                    self.muting = True
                    self._arm_watchdog(LOCAL_LIVE_READ_BACK_CANCEL_TIMEOUT_S)
                    await self._send_server(json.dumps({"type": "response.cancel"}))
                    return None
            self.started = True
            self.started_id = str(response.get("id") or "") or None
            self.heard_at = self.clock()
            if self.reply_id is None:
                self.reply_id = str(response.get("id") or f"resp_conduit_{uuid.uuid4().hex[:16]}")
                return text
            return None
        if kind in _LOCAL_LIVE_READ_BACK_TRANSCRIPT_DELTAS:
            if self.muting or (self.speaking is None and not self.filler_plays):
                return None
            self.heard_at = self.clock()
            if self.speaking is None:
                # The filler's words are the reply's: spaced from words before
                # them, and the next sentence joins them with a space.
                self.filler_said = True
                if self.filler_spaced and isinstance(event.get("delta"), str):
                    self.filler_spaced = False
                    event["delta"] = " " + event["delta"]
                    text = json.dumps(event)
                self.spaced = True
                return text
            if self.spaced and isinstance(event.get("delta"), str):
                self.spaced = False
                event["delta"] = " " + event["delta"]
                return json.dumps(event)
            return text
        if kind in _LOCAL_LIVE_READ_BACK_TRANSCRIPT_DONE:
            if self.muting or (self.speaking is None and not self.filler_plays):
                return None
            if self.speaking is None:
                # The gate leaves only the filler's own transcript here: the
                # read-back check compares against the sentence this one
                # asked for, and there is none.
                said = event.get("transcript")
                if self.filler_after_words and isinstance(said, str):
                    event["transcript"] = " " + said
                    text = json.dumps(event)
                self.filler_said = True
                return text
            said = event.get("transcript")
            if isinstance(said, str):
                verdict = _local_live_read_back_matches(said, self.speaking)
                if verdict is False:
                    self.misses += 1
                    if self.misses >= LOCAL_LIVE_READ_BACK_MISSES:
                        logger.warning("Local Live: the speech server didn't read Hermes' reply back; ending the call")
                        self.ended = True
                        self.close()
                        await self.fail(LOCAL_LIVE_NOT_READ_BACK)
                        # The relay ends with the server's side.
                        if self.close_server is not None:
                            with contextlib.suppress(Exception):
                                await self.close_server()
                        return None
                elif verdict:
                    self.misses = 0
                if self.reply_sentences > 1 or self.filler_said:
                    event["transcript"] = " " + said
                    return json.dumps(event)
            return text
        if kind == "response.done":
            done = event.get("response") if isinstance(event.get("response"), dict) else {}
            done_id = str(done.get("id") or "")
            if self.server_response is not None and done_id in ("", self.server_response):
                # The filler's end: the reply's response stays open (its
                # sentences go on it), so this end stays here — the plugin
                # ends the call's response itself, as between sentences. A
                # cancelled filler overtaken by a sentence must not clear
                # that sentence's state.
                self.server_response = None
                self.filler_plays = False
                if self.speaking is None:
                    self._response_over()
                await self._pump()
                return None
            self._response_over()
            await self._pump()
            return None
        if kind == "error":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            code = str(error.get("code") or "")
            if "cancel" in code:
                # A cancel that found nothing running (a server may say so).
                return None
            if (self.drive is not None and code == "conversation_already_has_active_response"
                    and self.speaking is not None and self.started and not self.muting):
                # The response that started while this sentence waited was
                # the driven server's own, begun before the sentence reached
                # it: it is cancelled like any it starts unasked, and the
                # sentence is said after it.
                self.sentences.appendleft(self.speaking)
                self.reply_sentences -= 1
                self.speaking, self.started = None, False
                self.server_response = self.started_id or f"resp_conduit_{uuid.uuid4().hex[:16]}"
                self.filler_plays = False
                self.muting = True
                self._arm_watchdog(LOCAL_LIVE_READ_BACK_CANCEL_TIMEOUT_S)
                await self._send_server(json.dumps({"type": "response.cancel"}))
                return None
            if self.speaking is not None and not self.started:
                # The server's answer to the response.create just sent.
                busy = code == "conversation_already_has_active_response"
                if busy and not self.muting:
                    self.sentences.appendleft(self.speaking)
                    # Counted again when it's sent again.
                    self.reply_sentences -= 1
                elif not busy and self.marks and not self.muting:
                    # The mark may be what it refused: the sentence goes
                    # again without it, and so do the ones after.
                    self.marks = False
                    self.sentences.appendleft(self.speaking)
                    self.reply_sentences -= 1
                elif not busy:
                    logger.info("Local Live: the speech server refused a read-back sentence (%s)",
                                (code or "error")[:64])
                self._response_over()
                if busy:
                    # Its own response's end frees it; or this gives up waiting.
                    self.blocked = True
                    self._arm_watchdog(LOCAL_LIVE_READ_BACK_RESPONSE_TIMEOUT_S)
                await self._pump()
                return None
            if self.muting:
                return None
            return text
        if kind in ("response.output_item.added", "response.output_item.done", "response.output_audio.done",
                    "response.audio.done", "response.content_part.added", "response.content_part.done"):
            if self.muting or (self.speaking is None and not self.filler_plays):
                return None
            return text
        return text

    # Turns.

    async def _start(self, words: str) -> None:
        """A new turn for ``words``: the reply before it stops being spoken
        (the call's start_turn lets its turn go)."""
        # _stop bumps the generation before its first await, so this start
        # owns the value it sets: a later start's bump, even one made while
        # this _stop still waits on the call, overtakes it.
        generation = self.generation + 1
        _, popped = await self._stop_reply(cancel_turn=False)
        if self.closed or generation != self.generation:
            # Overtaken while stopping: this start opens nothing, so the
            # phone turn its stop took (left for start_turn to let go) is
            # let go here, or it would keep working with no one following.
            if popped is not None and not isinstance(popped, _ReadBackFrontTurn):
                await self._let_go(popped)
            return
        self.reply_open = True
        self.turn_over = False
        self.turn_failed = False
        turn = await self._open_turn(words) if words else None
        if self.closed or generation != self.generation:
            if turn is not None:
                await self._let_go(turn)
            return
        if turn is None:
            self.turn_over = True
            await self._pump()
            return
        self.turn = turn
        follower = self.follower = asyncio.ensure_future(self._follow(turn))
        local_live._local_live_tasks.add(follower)
        follower.add_done_callback(local_live._local_live_task_done)

    async def _open_turn(self, words: str) -> Any:
        """The turn for ``words``: the call's fast model in agent mode (when
        one is set up), otherwise the phone's Hermes turn. The readiness
        check is always the phone's."""
        agent = getattr(self.call, "agent", None)
        if agent is not None and not words.startswith(local_live_agent.LOCAL_LIVE_READY_PREFIX):
            target = await local_live_agent._local_live_front_target(self.call.profile)
            if target is not None and not self.closed:
                # A phone turn still open (the readiness check's) is over
                # too, let go under the call's turn lock as start_turn does.
                turns = getattr(self.call, "turns", None)
                lock = getattr(self.call, "turn_lock", None)
                if turns and lock is not None:
                    async with lock:
                        for old in list(turns.values()):
                            await self.call.cancel_turn(old)
                return _ReadBackFrontTurn(self.call, words, target)
        return await self.call.start_turn(words)

    async def _let_go(self, turn: Any) -> None:
        if isinstance(turn, _ReadBackFrontTurn):
            await turn.cancel()
        else:
            await self.call.cancel_turn(turn)

    async def _stop(self, cancel_turn: bool) -> bool:
        """The reply stops: nothing more of it is said. True when the server
        was sent a response.cancel for it, now or before (a send that failed
        counts too: the relay ends with a broken upstream anyway)."""
        cancelled, _ = await self._stop_reply(cancel_turn)
        return cancelled

    async def _stop_reply(self, cancel_turn: bool) -> Tuple[bool, Any]:
        """_stop's work; also the turn it took and didn't let go, if any."""
        # A start still waiting on the call is overtaken.
        self.generation += 1
        self._release()
        self.parked = False
        self.repeats = ("", 0)
        self.playback.stop()
        if self.follower is not None:
            self.follower.cancel()
            self.follower = None
        self.sentences.clear()
        cancelled = await self._cancel_response()
        turn, self.turn = self.turn, None
        self.turn_over = True
        # A fast model's turn always stops here: the phone's start_turn lets
        # its own earlier turn go, but nothing else would stop a fast model
        # (and the Hermes turn it may fall back to) from answering words the
        # user has moved on from.
        kept = None
        if turn is not None and (cancel_turn or isinstance(turn, _ReadBackFrontTurn)):
            await self._let_go(turn)
        else:
            kept = turn
        await self._end_reply("cancelled")
        return cancelled, kept

    async def _cancel_response(self) -> bool:
        """Cancels the server's response in progress; whether it was sent a
        cancel for one, now or before."""
        # A response already being cancelled was told before.
        if self.muting or (self.speaking is None and self.server_response is None):
            return self.muting
        self.muting = True
        # A server may drop a response it hadn't started without a word. One
        # it had started ends in response.done, and a server that goes quiet
        # instead mustn't keep the reply waiting any longer than a noise does.
        self.heard_at = self.clock()
        self._arm_watchdog(LOCAL_LIVE_READ_BACK_CANCEL_TIMEOUT_S if not self.started
                           else LOCAL_LIVE_READ_BACK_QUIET_S)
        await self._send_server(json.dumps({"type": "response.cancel"}))
        return True

    async def _follow(self, turn: Any) -> None:
        """The turn's reply, sentence by sentence, as it streams."""
        sentences = _ReadBackSentences(self.clock)
        deadline = self.clock() + local_live.LOCAL_LIVE_TURN_MAX_S
        heard = self.clock()
        failed = False
        while True:
            now = self.clock()
            if now >= deadline or now - heard >= local_live.LOCAL_LIVE_TURN_IDLE_S:
                # A turn that went quiet or ran out of time never finished,
                # as on the model address.
                failed = True
                break
            try:
                kind, delta = await asyncio.wait_for(turn.frames.get(), LOCAL_LIVE_READ_BACK_TICK_S)
            except asyncio.TimeoutError:
                if self.speaking is None and not self.sentences:
                    await self._queue(sentences.tick())
                continue
            if kind == "done":
                break
            if kind == "error":
                failed = True
                break
            heard = self.clock()
            await self._queue(sentences.feed(delta))
        if failed:
            # The sentences already out are said; the fragment after them
            # isn't, and the reply ends failed, not completed (notifier 1291).
            # A sentence whose end came with the last words (no space after
            # it yet) is finished, so it's said too.
            if not _LOCAL_LIVE_READ_BACK_ENDS_A_SENTENCE.search(sentences.raw):
                sentences.raw = ""
        await self._queue(sentences.finish())
        if self.turn is turn:
            self.turn = None
            self.follower = None
            self.turn_failed = failed
            self.turn_over = True
            # A turn that timed out is let go; a finished one is gone already.
            await self._let_go(turn)
            await self._pump()

    async def _queue(self, sentences: List[str]) -> None:
        if sentences:
            self.sentences.extend(sentences)
            await self._pump()

    async def _pump(self) -> None:
        """The next sentence to the server once it's free, or the reply's end."""
        if (self.closed or self.speaking is not None or self.blocked or self.held
                or self.server_response is not None):
            # A filler the server started plays out first: its end is the
            # seam the sentence continues from (ConvFill), and sending over
            # it would have the server cut its own words.
            return
        if self.sentences:
            sentence = self.sentences.popleft()
            self.speaking, self.started = sentence, False
            self.reply_sentences += 1
            self.reply_said = True
            self.spaced = self.reply_sentences > 1 or self.filler_said
            self.heard_at = self.clock()
            self.playback.begin(sentence)
            self._arm_watchdog(LOCAL_LIVE_READ_BACK_RESPONSE_TIMEOUT_S)
            item = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": sentence}]}
            create: Dict[str, Any] = {"type": "response.create", "response": {"conversation": "none", "input": [item]}}
            if self.drive is not None:
                create = self.drive.say(create)
                if self.marks:
                    create["response"]["metadata"] = dict(_LOCAL_LIVE_READ_BACK_MARK)
            await self._send_server(json.dumps(create))
            return
        if self.turn_over:
            await self._end_reply("failed" if self.turn_failed else "completed")

    async def _end_reply(self, status: str) -> None:
        if not self.reply_open:
            return
        self.reply_open = False
        reply_id, self.reply_id = self.reply_id, None
        self.reply_sentences = 0
        self.reply_said = False
        self.spaced = False
        self.filler_said = False
        frames = []
        if reply_id is None:
            # Nothing was said (an empty reply, or the readiness check's):
            # the call still sees a response begin and end.
            reply_id = f"resp_conduit_{uuid.uuid4().hex[:16]}"
            frames.append(_local_live_read_back_response(None, reply_id))
        frames.append(_local_live_read_back_response(status, reply_id))
        # Both or neither, even when the task saying them is cancelled.
        await asyncio.shield(self._tell(*frames))

    async def _tell(self, *frames: str) -> None:
        """Frames for the call; a call that's gone hears them no more."""
        for frame in frames:
            try:
                await self.to_client(frame)
            except Exception:  # noqa: BLE001 — the relay sees the closed socket itself
                return

    def _hold(self, seconds: Optional[float] = None) -> None:
        """Holds what the reply says next while the user may be speaking."""
        self._release()
        self.held = True

        def expire() -> None:
            self.hold_timer = None
            if self.held and not self.closed:
                local_live._local_live_spawn(self._hold_over())

        self.hold_timer = asyncio.get_running_loop().call_later(
            min(LOCAL_LIVE_READ_BACK_QUIET_S, LOCAL_LIVE_READ_BACK_HOLD_S) if seconds is None else seconds, expire)

    async def _hold_over(self) -> None:
        if self.closed or not self.held or self.hold_timer is not None:
            # Words, or another sound, came first.
            return
        quiet = self.microphone.quiet_for()
        if self.hearing and quiet < LOCAL_LIVE_READ_BACK_QUIET_S:
            # The server hasn't said the sound is over, nor has the room.
            left = self.microphone.since + LOCAL_LIVE_READ_BACK_HOLD_S - self.clock()
            if left > 0:
                self._hold(max(0.05, min(left, LOCAL_LIVE_READ_BACK_QUIET_S - quiet)))
                return
            if self.parked:
                if quiet < LOCAL_LIVE_READ_BACK_PAUSE_S:
                    # Still speaking all this while: talked over, not a
                    # passing sound.
                    await self._stop(cancel_turn=True)
                else:
                    self._hold(LOCAL_LIVE_READ_BACK_QUIET_S - quiet)
                return
        self.hearing = False
        await self._go_on()

    async def _park(self) -> None:
        """A sound over the reply: the call hears it end, while its turn runs
        on and what the user hasn't heard of it waits, first in line."""
        generation = self.generation
        self._hold()
        self.parked = True
        unheard = self.playback.unheard(speaking=self.speaking is not None and not self.muting)
        self.playback.stop()
        if unheard:
            cut = unheard[0]
            times = self.repeats[1] + 1 if self.repeats[0] == cut else 1
            self.repeats = (cut, times)
            if times > LOCAL_LIVE_READ_BACK_MAX_REPEATS:
                unheard.pop(0)
                self.repeats = ("", 0)
        self.sentences.extendleft(reversed(unheard))
        await self._cancel_response()
        if generation == self.generation and not self.closed:
            await self._end_reply("cancelled")

    async def _heard_nothing(self, event: Dict[str, Any]) -> None:
        """A sound came to no words: the reply goes on, unless another sound
        has started since, whose own words are still to come."""
        item = str(event.get("item_id") or "")
        if item and self.hearing_item and item != self.hearing_item:
            return
        self.hearing = False
        if self.held:
            await self._go_on()

    async def _go_on(self) -> None:
        """The held reply is said, a parked one as a new response."""
        self._release()
        if self.parked:
            self.parked = False
            self.reply_open = bool(self.sentences) or not self.turn_over
        await self._pump()

    def _release(self) -> None:
        self.held = False
        if self.hold_timer is not None:
            self.hold_timer.cancel()
            self.hold_timer = None

    def _note_who_answered(self) -> None:
        """A response ended on a server left to itself: whether it asked the
        model address for the words, or answered with a model of its own
        (what Local Live's settings then say, with the switch that has the
        plugin run the turns)."""
        profile = getattr(self.call, "profile", None)
        if not isinstance(profile, str):
            return
        asked = local_live._local_live_last_request.get(profile, 0.0) >= self.opened_at
        if asked:
            local_live._local_live_answered_alone.pop(profile, None)
        else:
            local_live._local_live_answered_alone[profile] = time.time()

    def _response_over(self) -> None:
        self.speaking, self.started = None, False
        self.started_id = None
        self.muting = False
        self.blocked = False
        self.server_response = None
        self.filler_plays = False
        if self.watchdog is not None:
            self.watchdog.cancel()
            self.watchdog = None

    def _arm_watchdog(self, timeout: float) -> None:
        """Gives up on the server's response (or its being busy) once it has
        gone quiet for ``timeout``: a response still sending audio isn't
        quiet, however long its sentence."""
        if self.watchdog is not None:
            self.watchdog.cancel()

        def expire() -> None:
            self.watchdog = None
            if self.closed:
                return
            quiet = self.clock() - self.heard_at
            if self.started and not self.blocked and quiet < timeout:
                self.watchdog = asyncio.get_running_loop().call_later(timeout - quiet, expire)
                return
            logger.info("Local Live: the speech server went quiet on a read-back response; going on")
            self._response_over()
            local_live._local_live_spawn(self._pump())

        self.watchdog = asyncio.get_running_loop().call_later(timeout, expire)

    async def _send_update(self, update: Dict[str, Any]) -> None:
        changed, self.interrupts = _local_live_read_back_update(update)
        if self.setup is not None:
            changed = self.setup.update(changed)
        await self._send_server(json.dumps(changed))

    async def _send_server(self, text: str) -> None:
        if self.to_server is not None and not self.closed:
            with contextlib.suppress(Exception):
                await self.to_server(text)
