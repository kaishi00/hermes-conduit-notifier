"""The sound of a guest's Live call on their Watch, which has no WebRTC: this host carries it.

guest_live.py makes, checks, counts and ends the call exactly as it does a
phone's. Here is only the way of the sound: the WebRTC helper the owner's
Watch calls use (watch_audio.py) joins the call, and the relay's audio bridge
takes it on to the Watch, sealed with a key only the guest's device gets.

What differs from an owner's Watch call, on purpose:

- The relay grant is for sound alone. It has no tools, jobs, memory or chat,
  and nothing here answers a lookup.
- It never touches the owner's call presence: Hermes may still ring them.
- What the Watch sends besides sound is dropped, as OpenAI refuses a guest
  phone's events. Requests come over the guest lane, as every guest's do.
- A Watch that drops and comes back finds the same call. One that stays away
  for ``AWAY_S`` ends it, since nobody hears what is being paid for.
- One such call at a time per paired profile. The relay carries two per host,
  the owner's own among them, and closes a host's oldest grant for room.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

from . import core, pairing, watch_audio, watch_tools

logger = core.logger

ENGINE = "gpt_live"
# The Watch's first connection, or the next one after a drop, comes within this.
AWAY_S = 45.0
# A new relay grant is opened this long before the old one runs out.
RENEW_S = 180.0
RENEW_RETRY_S = 20.0
# A call whose sound is just closing is waited for this long.
CLOSING_S = 8.0
# The host's own link to the relay is up within this, or no call is made.
LINK_S = 10.0
# A relay that said it has no Watch audio isn't offered again for this long.
NO_AUDIO_S = 3600.0

_busy: Dict[str, "Carrier"] = {}
_busy_lock = threading.Lock()
_no_audio: Dict[str, float] = {}


class CarryError(Exception):
    """The sound can't be carried; ``code`` is what the guest is told."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _pairing(bot: str) -> Optional[Tuple[str, str]]:
    """(relay URL, credential) of the bot's profile, or None when it can't carry sound."""
    with core._profile_scope(bot):
        state = core._load_pairing_state(core._pairing_state_path()) or {}
    url, credential = str(state.get("relay_url") or "").rstrip("/"), str(state.get("credential") or "")
    if not state.get("gateway_id") or not credential or not url.startswith(watch_tools._WATCH_RELAY_SCHEMES):
        return None
    if _no_audio.get(url, 0.0) > time.monotonic():
        return None
    relay_urls = pairing._relay_urls()
    try:
        relay_urls.check_request_url(url)
    except relay_urls.RelayURLError:
        return None
    return url, credential


def ready(bot: str) -> bool:
    """Whether this host could carry a guest's Watch call with ``bot``. Never makes the helper's Python."""
    return (watch_audio._watch_audio_runtime.python() is not None and watch_audio._watch_audio_client_available()
            and pairing._e2e_crypto_available() and _pairing(bot) is not None)


class _Heard:
    """The Watch's one stream, as the bridge's session: its sound goes to the call, nothing else does."""

    engine = ENGINE
    reason = "ended"

    def __init__(self, carrier: "Carrier", stream: Any) -> None:
        self.carrier, self.stream = carrier, stream

    async def audio(self, pcm: bytes) -> None:
        if self.carrier.joined and self.carrier.helper is not None:
            await self.carrier.helper.write("P", pcm)

    async def event(self, data: bytes) -> None:
        return


class _GuestBridge(watch_audio._WatchAudioBridge):
    """The relay's audio bridge for a call that outlives the Watch's connection."""

    def __init__(self, carrier: "Carrier", grant: Any, secret: bytes) -> None:
        super().__init__(grant, secret, runtime=carrier.runtime, connect=carrier.connect)
        self.carrier = carrier
        self.linked = asyncio.Event()
        dial = self.connect

        async def connect(url: str, credential: str) -> Any:
            socket = await dial(url, credential)
            self.linked.set()
            return socket

        self.connect = connect

    async def _start(self, stream: Any, request: Dict[str, Any]) -> None:
        if request.get("engine") != ENGINE:
            await self.control(stream, {"type": "error", "code": "bad_request", "message": f"engine must be {ENGINE}"})
            return
        self.session = _Heard(self.carrier, stream)
        self.carrier.attached(True)
        if self.carrier.joined:
            await self.tell_started()

    async def tell_started(self) -> None:
        if self.session is not None:
            stream = self.session.stream
            await self.control(stream, watch_audio._gpt_live_started(ENGINE, {"events": "ga"}))
            # What was heard and handed over while the Watch was away. Each stays held until it's sent, so a
            # newer one waits behind it (Carrier.forward), and one that didn't go is there for the next link.
            held = self.carrier.held
            while held and self.session is not None and self.session.stream is stream:
                event = held[0]
                if not await self.send(stream, watch_audio.WATCH_AUDIO_EVENT, event):
                    return
                if held and held[0] is event:
                    held.popleft()

    async def _end_session(self, reason: str) -> None:
        if self.session is not None:
            self.session = None
            self.carrier.attached(False)

    async def _release_presence(self) -> None:
        return  # the owner's, never a guest's


class Carrier:
    """One call's sound. Made and closed from the call's thread; it runs on a thread and loop of its own."""

    def __init__(self, bot: str, on_lost: Callable[[], None], *, relay: Optional[Callable[..., Any]] = None,
                 connect: Optional[Callable[..., Any]] = None, runtime: Any = None) -> None:
        self.bot, self.on_lost = bot, on_lost
        self.relay = relay or watch_tools._relay_request
        self.connect = connect
        self.runtime = runtime or watch_audio._watch_audio_runtime
        self.helper: Any = None
        self.joined = False
        # OpenAI's events (never its sound) while the Watch is away, the newest ones, for when it's back.
        self.held: "deque[bytes]" = deque(maxlen=watch_audio.WATCH_AUDIO_MAX_HELD)
        # What the Watch connects with; replaced when the relay's grant is renewed.
        self.audio: Optional[Dict[str, Any]] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._bridge: Optional[_GuestBridge] = None
        self._bridging: Optional[asyncio.Task] = None
        # Counted from when the call has its sound: before that there's nothing to hear.
        self._away_since: Optional[float] = None
        self._was_joined = self._told_lost = False
        self._closing = threading.Event()
        self._done = threading.Event()
        self._ready = threading.Event()
        self._offered: Optional[str] = None
        self._failure: Optional[str] = None
        found = _pairing(bot)
        # What ``ready`` asks, too: the plugin's packages can go after the call was offered.
        if (found is None or self.runtime.python() is None or not watch_audio._watch_audio_client_available()
                or not pairing._e2e_crypto_available()):
            raise CarryError("unavailable")
        self.relay_url, self.credential = found
        with _busy_lock:
            other = _busy.get(self.credential)
        if other is not None and other._closing.is_set():
            other._done.wait(CLOSING_S)  # this Watch's last call, say, on its way out
        with _busy_lock:
            if self.credential in _busy:
                raise CarryError("busy")
            _busy[self.credential] = self
        try:
            threading.Thread(target=self._run, name="conduit-guest-watch-call", daemon=True).start()
        except BaseException:
            self._let_go()
            raise

    # --- From the call's thread ---------------------------------------------------------

    def offer(self) -> str:
        """The helper's WebRTC offer, with the way to the Watch open."""
        # As long as each of _main's steps may take, one after the other.
        self._ready.wait(watch_audio.WATCH_AUDIO_OFFER_TIMEOUT_S + watch_tools.WATCH_RELAY_TIMEOUT_S + LINK_S + 5.0)
        if self._offered is None:
            raise CarryError(self._failure or "live_failed")
        return self._offered

    def join(self, answer: str, over: Optional[threading.Event] = None) -> None:
        """Joins the call OpenAI answered; raises when its sound doesn't come up, or the call is ``over`` first."""
        loop = self._loop
        if loop is None or self._done.is_set():
            raise CarryError("live_failed")
        joining = asyncio.run_coroutine_threadsafe(self._join(answer), loop)
        until, up = time.monotonic() + watch_audio.WATCH_AUDIO_CONNECT_TIMEOUT_S + 5.0, None
        while up is None:
            try:
                up = joining.result(0.1)
            except Exception as exc:  # noqa: BLE001 - the loop went, or it never connected
                if joining.done() or time.monotonic() >= until or (over is not None and over.is_set()):
                    joining.cancel()
                    raise CarryError("live_failed") from exc
        if not up:
            raise CarryError("live_failed")

    def close(self, wait: bool = True) -> None:
        """Stops the sound and closes the relay's grant. Safe to call twice."""
        self._closing.set()
        loop = self._loop
        if loop is not None:
            with contextlib.suppress(RuntimeError):  # its loop already closed
                loop.call_soon_threadsafe(self._wake.set)
        if wait:
            self._done.wait(watch_audio.WATCH_AUDIO_HELPER_EXIT_S + 2.0)

    # --- On its own loop ------------------------------------------------------------------

    def _let_go(self) -> None:
        with _busy_lock:
            if _busy.get(self.credential) is self:
                del _busy[self.credential]

    def attached(self, here: bool) -> None:
        self._away_since = time.monotonic() if self.joined and not here else None

    async def forward(self, kind: int, plain: bytes) -> None:
        """What the helper hears from OpenAI, to the Watch while it's there."""
        bridge = self._bridge
        if self.joined and bridge is not None and bridge.session is not None and not self.held:
            if await bridge.send(bridge.session.stream, kind, plain):
                return
        if kind == watch_audio.WATCH_AUDIO_EVENT:
            self.held.append(plain)

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:  # noqa: BLE001 - the call ends below
            logger.warning("A guest's Watch call lost its sound (%s)", type(exc).__name__)
        finally:
            self._let_go()
            self._ready.set()
            self._lost()
            self._done.set()

    def _lost(self) -> None:
        """Ends a call that had its sound and lost it, once. One that never got it is refused where it's started."""
        if self._was_joined and not self._closing.is_set() and not self._told_lost:
            self._told_lost = True
            self.on_lost()

    async def _main(self) -> None:
        self._wake = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        if self._closing.is_set():
            return
        self.helper = watch_audio._GptLiveHelper(self)
        try:
            await self.helper.start(self.runtime.python(), watch_audio.WATCH_AUDIO_STUN)
            await watch_audio._first_done(watch_audio.WATCH_AUDIO_OFFER_TIMEOUT_S, self.helper.offer, self.helper.ended.wait(),
                                          self._wake.wait())
            if self._closing.is_set() or not self.helper.offer.done() or self.helper.offer.cancelled():
                return
            grant = await self._open_grant()
            if grant is None:
                return
            self._cross(*grant)
            assert self._bridge is not None and self._bridging is not None
            # OpenAI is asked for nothing before the way to the Watch is there: the relay may have no link to spare.
            await watch_audio._first_done(LINK_S, self._bridge.linked.wait(), asyncio.shield(self._bridging),
                                          self.helper.ended.wait(), self._wake.wait())
            if not self._bridge.linked.is_set():
                logger.warning("The relay gave a guest's Watch call no audio link")
                return
            self._offered = self.helper.offer.result()
            self._ready.set()
            await self._keep()
        finally:
            self.joined = False
            self._lost()  # what's billed ends now, whatever closing the rest takes
            await self.helper.close()
            await self._uncross()

    async def _keep(self) -> None:
        """Until the call is closed, its sound stops or nobody is there to hear it."""
        retry = 0.0
        while not self._closing.is_set() and not self.helper.ended.is_set():
            now = time.monotonic()
            if self._away_since is not None and now - self._away_since >= AWAY_S:
                logger.info("A guest's Watch stayed away from its Live call")
                return
            assert self._bridge is not None and self._bridging is not None
            left = self._bridge.grant.expires_at - now
            if left <= 0:
                return
            # Also when the relay closed it early (it restarted, say).
            if (left <= RENEW_S or self._bridging.done()) and now >= retry:
                retry = now + RENEW_RETRY_S
                await self._renew()
            await watch_audio._first_done(1.0, self.helper.ended.wait(), self._wake.wait())

    async def _join(self, answer: str) -> bool:
        await self.helper.write("A", answer.encode("utf-8"))
        await watch_audio._first_done(watch_audio.WATCH_AUDIO_CONNECT_TIMEOUT_S, self.helper.connected.wait(),
                                      self.helper.ended.wait(), self._wake.wait())
        if not self.helper.connected.is_set() or self.helper.ended.is_set() or self._closing.is_set():
            return False
        self.joined = self._was_joined = True
        self._away_since = None if self._bridge is not None and self._bridge.session is not None else time.monotonic()
        if self._bridge is not None:
            await self._bridge.tell_started()
        return True

    async def _open_grant(self) -> Optional[Tuple[Any, bytes, Dict[str, Any]]]:
        """A relay grant for sound alone: (grant, its secret, what the Watch connects with)."""
        secret, watch_key = os.urandom(32), watch_tools._b64u(os.urandom(32))

        def ask() -> Any:
            return self.relay(f"{self.relay_url}/v1/watch-tools/grants", "POST", self.credential, {
                "watch_key_sha256": hashlib.sha256(watch_key.encode("ascii")).hexdigest(),
                "ttl_s": watch_tools.WATCH_GRANT_TTL_S, "max_calls": 1, "audio": True}, watch_tools.WATCH_RELAY_TIMEOUT_S)

        try:
            status, body = await asyncio.to_thread(ask)
        except Exception as exc:  # noqa: BLE001 - said to the guest as a call that couldn't start
            logger.warning("Opening a guest's Watch call on the relay failed: %s", type(exc).__name__)
            return None
        known = body.get("grant_id") if isinstance(body, dict) else None
        if status != 201 or not isinstance(known, str) or not watch_tools._WATCH_ID.match(known):
            logger.warning("The relay refused a guest's Watch call (%s)", status)
            return None
        ttl = watch_tools._watch_grant_ttl(body.get("expires_at"), datetime.now(timezone.utc))
        grant = watch_tools._WatchGrant(grant_id=known, profile=self.bot, tools=(), secret=secret, relay_url=self.relay_url,
                                        credential=self.credential, expires_at=time.monotonic() + ttl, max_calls=1)
        if body.get("audio") is not True:
            self._close_grant(grant)
            _no_audio[self.relay_url] = time.monotonic() + NO_AUDIO_S
            self._failure = "unavailable"  # a relay from before Watch audio
            return None
        return grant, secret, {
            "url": watch_audio._watch_audio_ws_url(self.relay_url, known, "watch"), "grant": known,
            "key": watch_tools._b64u(secret), "watch_key": watch_key, "version": watch_audio.WATCH_AUDIO_VERSION}

    def _cross(self, grant: Any, secret: bytes, audio: Dict[str, Any]) -> None:
        self._bridge = _GuestBridge(self, grant, secret)
        self._bridging = asyncio.ensure_future(self._bridge._main())
        self.audio = audio

    async def _uncross(self) -> None:
        bridge, bridging = self._bridge, self._bridging
        self._bridge = self._bridging = None
        if bridge is None or bridging is None:
            return
        bridge.stop()
        done, _ = await asyncio.wait({bridging}, timeout=watch_audio.WATCH_AUDIO_STOP_TIMEOUT_S)
        if not done:
            bridging.cancel()
            await asyncio.gather(bridging, return_exceptions=True)
        bridge.grant.closed.set()
        self._close_grant(bridge.grant)

    async def _renew(self) -> None:
        """A new way for the sound, before the relay closes this one; the call goes on. The Watch hears of
        it on the old one, and in its next check-in's answer. One at a time, as the other link is the owner's:
        so the Watch may be turned away for a moment, and dials again. One that was away already keeps its clock."""
        fresh = await self._open_grant()
        if fresh is None:
            return
        old = self._bridge
        if old is not None and old.session is not None:
            await old.control(old.session.stream, {"type": "moved", "audio": fresh[2]})
        await self._uncross()
        self._cross(*fresh)

    def _close_grant(self, grant: Any) -> None:
        # Never waited for: a slow relay would hold up the end of what's billed.
        watch_tools._close_watch_grant_on_relay_later(grant, self.relay)
