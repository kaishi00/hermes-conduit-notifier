"""The user's dictation words: names and terms speech to text should expect,
and corrections (what it heard, what the user meant) learned from their own
edits or typed in Settings, kept once per Hermes so the iPhone, the iPad and
Conduit for desktop share one list (hermes-conduit issue 4858).

Hermes' own speech to text reads them on every recording, whichever app or
platform sent it: ``pre_transcription`` adds them to the prompt Whisper-style
providers condition on, after the host's own ``stt.prompt``, and the live
transcription socket gets the same prompt (``install``). Conduit applies the
corrections to the words that come back, and tells its live calls both.

The list belongs to the person, not to a bot, so it lives in the root Hermes
home, ``conduit-dictation-vocabulary.json``, for every profile. The dashboard
loads this module by path, so it imports nothing from the plugin package
but ``on_duty``, by path when it must.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    from . import on_duty
except ImportError:  # this file loaded on its own, by path (the dashboard, tests, the upstream contract)
    import importlib.util as _util

    _spec = _util.spec_from_file_location("conduit_push_on_duty", Path(__file__).with_name("on_duty.py"))
    on_duty = _util.module_from_spec(_spec)
    _spec.loader.exec_module(on_duty)

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

FILE_NAME = "conduit-dictation-vocabulary.json"
# Apple suggests about a hundred contextual strings; Conduit keeps to that.
MAX_WORDS = 100
MAX_CORRECTIONS = 100
MAX_CHARS = 60
# What the prompt adds, at most: Whisper reads only the prompt's last ~224
# tokens (Hermes keeps the tail), so this leaves the host's own stt.prompt room.
MAX_PROMPT_HINT_CHARS = 600

_lock = threading.Lock()


class VocabularyError(ValueError):
    pass


class VocabularyIdentityError(VocabularyError):
    """The edit's host identity doesn't match the Hermes serving it."""



def clean(value: Any) -> str:
    """One entry as it is kept: control characters dropped, spaces collapsed,
    ends trimmed, capitals left alone (they are how it should be written)."""
    if not isinstance(value, str):
        return ""
    # Spaces are category Zs, so they stay; tabs and newlines go with the other controls.
    text = "".join(char for char in value if unicodedata.category(char)[0] != "C")
    return " ".join(text.split())[:MAX_CHARS]


def clean_words(value: Any) -> list[str]:
    """Entries in order, empty ones dropped, a repeat (ignoring case) keeping the first spelling."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise VocabularyError("words is a list of strings")
    seen: set[str] = set()
    words: list[str] = []
    for raw in value:
        word = clean(raw)
        if word and word.casefold() not in seen:
            seen.add(word.casefold())
            words.append(word)
        if len(words) == MAX_WORDS:
            break
    return words


def clean_correction(value: Any) -> Optional[dict[str, str]]:
    if not isinstance(value, dict):
        return None
    heard, written = clean(value.get("heard")), clean(value.get("written"))
    if not heard or not written or heard == written:
        return None
    return {"heard": heard, "written": written}


def clean_corrections(value: Any) -> list[dict[str, str]]:
    """Pairs in order; a later pair for the same heard words (ignoring case) replaces the earlier one."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise VocabularyError("corrections is a list of {heard, written}")
    pairs: dict[str, dict[str, str]] = {}
    for raw in value:
        pair = clean_correction(raw)
        if pair is not None:
            pairs.pop(pair["heard"].casefold(), None)
            pairs[pair["heard"].casefold()] = pair
    return list(pairs.values())[-MAX_CORRECTIONS:]


def hints(state: dict[str, Any]) -> list[str]:
    """What speech to text should expect: the words, then each correction's written form."""
    seen: set[str] = set()
    out: list[str] = []
    for hint in [*state.get("words", []), *(pair["written"] for pair in state.get("corrections", []))]:
        if hint.casefold() not in seen:
            seen.add(hint.casefold())
            out.append(hint)
    return out


def prompt_with_hints(prompt: Optional[str], state: dict[str, Any]) -> Optional[str]:
    """The host's prompt with the user's words after it, or the prompt as it was without any.
    The newest entries are last, so they're the ones a cut keeps."""
    listed = hints(state)
    if not listed:
        return prompt
    kept: list[str] = []
    size = 0
    for hint in reversed(listed):
        size += len(hint) + 2
        if size > MAX_PROMPT_HINT_CHARS:
            break
        kept.insert(0, hint)
    if not kept:
        return prompt
    base = (prompt or "").strip()
    line = "Glossary: " + ", ".join(kept) + "."
    return f"{base} {line}" if base else line


# Scripts written without spaces: their characters each stand alone (as Conduit's DictationWordChars).
_UNSPACED = ((0x0E00, 0x0EFF), (0x1000, 0x109F), (0x1780, 0x17FF), (0x3040, 0x30FF), (0x3400, 0x4DBF),
             (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0x20000, 0x3FFFF))


def _spaced(char: str) -> bool:
    return char.isalnum() and not any(low <= ord(char) <= high for low, high in _UNSPACED)


def corrected(text: str, corrections: list[dict[str, str]]) -> str:
    """``text`` with every correction made, as Conduit makes them: the heard
    words found whole (ignoring case), the longest first, each part of the
    text changed at most once."""
    # An accent written as a character of its own counts with its letter.
    text = unicodedata.normalize("NFC", text)
    found: list[tuple[int, int, str]] = []
    for pair in sorted(corrections, key=lambda pair: len(pair["heard"]), reverse=True):
        for match in re.finditer(re.escape(unicodedata.normalize("NFC", pair["heard"])), text, re.IGNORECASE):
            start, end = match.span()
            if (start and _spaced(text[start]) and _spaced(text[start - 1])) \
                    or (end < len(text) and _spaced(text[end - 1]) and _spaced(text[end])) \
                    or any(start < other_end and other_start < end for other_start, other_end, _ in found):
                continue
            found.append((start, end, unicodedata.normalize("NFC", pair["written"])))
    for start, end, written in sorted(found, reverse=True):
        text = text[:start] + written + text[end:]
    return text


class VocabularyStore:
    def __init__(self, home: Any, clock: Callable[[], float] = time.time):
        self.path = Path(home) / FILE_NAME
        self.clock = clock

    def _load(self, for_write: bool = False) -> dict[str, Any]:
        """The file's lists; a missing or garbled file reads as none. One that's
        there but can't be read raises for a write, so a save never replaces it."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            if for_write:
                raise
            raw = None
        if not isinstance(raw, dict):
            raw = {}
        try:
            words = clean_words(raw.get("words"))
        except VocabularyError:
            words = []
        try:
            corrections = clean_corrections(raw.get("corrections"))
        except VocabularyError:
            corrections = []
        updated = raw.get("updated_at")
        try:
            updated = float(updated) if isinstance(updated, (int, float)) and not isinstance(updated, bool) else 0.0
        except OverflowError:  # an integer too large for a float
            updated = 0.0
        if updated != updated or updated in (float("inf"), float("-inf")):
            updated = 0.0
        return {"words": words, "corrections": corrections, "updated_at": updated}

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            state = self._load(for_write=True)
            before = json.dumps([state["words"], state["corrections"]], sort_keys=True)
            yield state
            if json.dumps([state["words"], state["corrections"]], sort_keys=True) != before:
                state["updated_at"] = float(self.clock())
                self._save(state)

    def _save(self, state: dict[str, Any]) -> None:
        handle, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".conduit-dictation-vocabulary-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(state, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def view(self, strict: bool = False) -> dict[str, Any]:
        """The lists; `strict` raises for a file that's there but can't be read,
        so a reader isn't shown an empty list for one that's still there."""
        return self._load(for_write=strict)

    def replace(self, body: Any) -> dict[str, Any]:
        """Settings' whole lists. A list left out stays as it was."""
        if not isinstance(body, dict):
            raise VocabularyError("Expected a JSON object")
        words = clean_words(body["words"]) if "words" in body else None
        corrections = clean_corrections(body["corrections"]) if "corrections" in body else None
        with self._locked() as state:
            if words is not None:
                state["words"] = words
            if corrections is not None:
                state["corrections"] = corrections
        # After the lock, which stamps updated_at once the change is saved.
        return dict(state)

    def learn(self, body: Any) -> dict[str, Any]:
        """One correction the user confirmed, added to the end (the newest), or
        replacing the one for the same heard words. Leaves every other entry,
        so a device whose copy is behind loses nothing another one saved."""
        if not isinstance(body, dict):
            raise VocabularyError("Expected a JSON object")
        pair = clean_correction(body)
        if pair is None:
            raise VocabularyError("heard and written are two different phrases")
        with self._locked() as state:
            state["corrections"] = clean_corrections([*state["corrections"], pair])
        return dict(state)

    def edit(self, body: Any, current_identity: Optional[str] = None) -> dict[str, Any]:
        """Apply one device's per-entry changes atomically. Entries are keyed
        case-insensitively: removals run first, then additions/rewrites, with
        the newest accepted edit winning. Excess is refused rather than
        evicting unrelated entries, and a replay changes nothing."""
        if not isinstance(body, dict):
            raise VocabularyError("Expected a JSON object")
        provided = body.get("hermes_id")
        if not isinstance(provided, str):
            raise VocabularyError("hermes_id is a string")
        arrays = {}
        for key in ("add_words", "remove_words", "set_corrections", "remove_corrections"):
            value = body.get(key)
            if not isinstance(value, list):
                raise VocabularyError(f"{key} is a list")
            arrays[key] = value
        for key in ("add_words", "remove_words", "remove_corrections"):
            if any(not isinstance(item, str) for item in arrays[key]):
                raise VocabularyError(f"{key} is a list of strings")
        pairs: list[dict[str, str]] = []
        for raw in arrays["set_corrections"]:
            if (not isinstance(raw, dict) or not isinstance(raw.get("heard"), str)
                    or not isinstance(raw.get("written"), str)):
                raise VocabularyError("set_corrections is a list of {heard, written} strings")
            pair = clean_correction(raw)
            if pair is None:
                raise VocabularyError("set_corrections needs different heard and written phrases")
            pairs.append(pair)
        add_words = [word for word in (clean(raw) for raw in arrays["add_words"]) if word]
        remove_words = {word.casefold() for word in (clean(raw) for raw in arrays["remove_words"]) if word}
        remove_heard = {heard.casefold() for heard in
                        (clean(raw) for raw in arrays["remove_corrections"]) if heard}
        if not current_identity or provided != current_identity:
            raise VocabularyIdentityError("This edit is for another Hermes or this host has no identity")
        with self._locked() as state:
            words = list(state["words"])
            if remove_words:
                words = [word for word in words if word.casefold() not in remove_words]
            for word in add_words:
                key = word.casefold()
                index = next((i for i, existing in enumerate(words)
                              if existing.casefold() == key), None)
                if index is not None:
                    words[index] = word
                else:
                    if len(words) >= MAX_WORDS:
                        raise VocabularyError(
                            f"words is limited to {MAX_WORDS} entries; remove a word first")
                    words.append(word)
            # Move the entire set to the end together, including unchanged
            # pairs. Otherwise replaying an overlapping remove/set can reorder
            # the hints relative to a second, now-unchanged correction.
            replacements: dict[str, dict[str, str]] = {}
            for pair in pairs:
                key = pair["heard"].casefold()
                replacements.pop(key, None)
                replacements[key] = pair
            remove_heard.update(replacements)
            corrections = [pair for pair in state["corrections"]
                           if pair["heard"].casefold() not in remove_heard]
            corrections.extend(replacements.values())
            if len(corrections) > MAX_CORRECTIONS:
                raise VocabularyError(
                    f"corrections is limited to {MAX_CORRECTIONS} pairs; remove a correction first")
            state["words"] = words
            state["corrections"] = corrections
        return dict(state)


def root_home(home: Any = None) -> Path:
    """The root Hermes home, where the person's list lives for every profile."""
    import hermes_constants

    home = Path(hermes_constants.get_hermes_home() if home is None else home)
    root_of = getattr(hermes_constants, "get_default_hermes_root", None)
    if callable(root_of):
        try:
            return Path(root_of(home=home))
        except Exception:  # noqa: BLE001 - a Hermes that answers oddly gets the plain rule
            pass
    if home.parent.name == "profiles":
        return home.parent.parent
    return home


def current_prompt(prompt: Optional[str]) -> Optional[str]:
    """The prompt for a recording on this host now: never raises."""
    try:
        return prompt_with_hints(prompt, VocabularyStore(root_home()).view())
    except Exception:  # noqa: BLE001 - a transcription never fails over the list
        logger.debug("conduit_push: dictation words unavailable", exc_info=True)
        return prompt


def pre_transcription(prompt: Optional[str] = None, **_: Any) -> Optional[dict[str, str]]:
    """Hermes' pre_transcription hook: the user's words after stt.prompt."""
    hinted = current_prompt(prompt)
    return {"prompt": hinted} if hinted and hinted != prompt else None


ON_DUTY = "conduit_push_dictation_streaming"
# This load's wrapper on the live transcription socket: (module, Hermes' own, wrapper).
_installed: Optional[tuple] = None


def _wrap(own: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(own)
    def open_streaming_session(on_partial=None, stt_config=None, *args: Any, **kwargs: Any):
        try:
            from speech.transcription import transcriber

            config = dict(transcriber._load_stt_config() if stt_config is None else stt_config)
            hinted = current_prompt(str(config.get("prompt") or "").strip() or None)
            if hinted:
                config["prompt"] = hinted
            stt_config = config
        except Exception:  # noqa: BLE001 - opens as Hermes would have
            logger.debug("conduit_push: live transcription opened without the dictation words", exc_info=True)
        return own(on_partial, stt_config, *args, **kwargs)

    open_streaming_session._conduit_vocabulary = True  # type: ignore[attr-defined]
    return open_streaming_session


def install() -> None:
    """The live transcription socket (``/api/audio/transcribe-stream``) reads
    stt.prompt itself, not the hook: its sessions get the same prompt. Each
    load of the plugin (one per profile a gateway serves) puts its wrapper
    on duty through ``on_duty``, so one unloading leaves another's on."""
    global _installed
    if _installed is not None:
        return
    try:
        from speech.transcription import streaming
    except Exception:  # noqa: BLE001 - a Hermes without live transcription
        return
    own = getattr(streaming, "open_streaming_session", None)
    # A wrapper an earlier load put on wraps Hermes' own.
    while callable(own) and getattr(own, "_conduit_vocabulary", False):
        own = getattr(own, "__wrapped__", None)
    if not callable(own):
        return
    wrapper = _wrap(own)
    on_duty.put_on(ON_DUTY, streaming, "open_streaming_session", wrapper)
    _installed = (streaming, own, wrapper)


def uninstall() -> None:
    """The plugin unloads: this load's wrapper comes off duty. Another load's
    takes its place, else Hermes' own goes back (on_duty)."""
    global _installed
    installed, _installed = _installed, None
    if installed is not None:
        streaming, own, wrapper = installed
        on_duty.hand_back(ON_DUTY, streaming, "open_streaming_session", own, wrapper)


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                if attempt == 5:
                    raise
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield
