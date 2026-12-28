"""Files guests send and are shown (guest access, stage 3).

A guest sends a file as ``guest.upload`` chunks of ``guest_protocol.CHUNK_BYTES``.
They wait in ``conduit-guests/incoming/<guest>/<upload>/`` until the file is
whole. Then the file is checked against its digest and kept as
``<hermes root>/conduit/guest-files/<upload>/<name>``, beside room files. Its
row in the turn ledger's ``uploads`` names the guest it came from, and a send
names it by folder and name (``stored_path``). The folder is a date and 32
random hex the guest's app makes, as room files' are, so no one finds it by
guessing.

A file a guest is shown (a reply's picture, an upload in a Shared chat, a
bot's picture) is an offer: an id the ledger's ``offers`` keeps for that guest
and that path, while its size and mtime hold (``offer``). ``read_window`` reads
an offer back in chunks, and answers ``gone`` once the file changed. An offer
never names a file under the guest lane's folder, another guest's upload
outside a Shared chat it was sent in, or a path Hermes wouldn't deliver as
media (``validate_media_delivery_path``; without that check only uploads and
bots' pictures are offered). Inside Hermes' storage (the owner's keys,
pairings, memories, chats and Hermes' own caches) a file must also be in a
media folder (``MEDIA_FOLDERS``) of the bot showing it, whatever Hermes would
deliver. A fetch holds an offer to the same rule again (``still_shown``), so
one made before the rule, or before a folder moved, stops too. A user's
message offers only the uploads it sent.

Limits per guest: GUEST_INCOMING_BYTES of unfinished uploads and
GUEST_DAY_BYTES uploaded in a day. Unfinished uploads go after INCOMING_TTL_S.
Kept files stay until the guest is revoked with their chats (``drop_uploads``); one sent in a
chat that stays (a Shared one) stays with it. A guest's turn reads the files sent in its
chat with ``read_file`` (guest_rules lets just those through the Hermes root's block).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import mimetypes
import os
import re
import stat
import shutil
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from . import guest_lane, guest_ledger, guest_protocol, room_envelope, room_files_link

logger = logging.getLogger(__name__)

GUEST_FILES = ("conduit", "guest-files")
INCOMING = "incoming"
GUEST_INCOMING_BYTES = 64 * 1024 * 1024
GUEST_DAY_BYTES = 256 * 1024 * 1024
INCOMING_TTL_S = 24 * 3600
# Leave this much of the disk free, as room files do.
FREE_FLOOR_BYTES = room_files_link.FREE_FLOOR_BYTES
_META = "meta.json"
# A picture up to this size goes to the model as an image part; a bigger one, and every other file,
# as an @file: reference line.
IMAGE_PART_BYTES = 5 * 1024 * 1024
_IMAGE_PARTS = frozenset({"jpg", "jpeg", "png", "webp", "gif"})
_KINDS = {
    "image": frozenset({"jpg", "jpeg", "png", "webp", "gif", "heic"}),
    "audio": frozenset({"m4a", "mp3", "wav", "ogg", "opus", "aac"}),
    "video": frozenset({"mp4", "mov", "m4v", "webm"}),
}
_MIMES = {"heic": "image/heic", "webp": "image/webp", "m4a": "audio/mp4", "opus": "audio/ogg",
          "aac": "audio/aac", "m4v": "video/x-m4v", "webm": "video/webm"}
_DAY = 86_400


class GuestFileError(Exception):
    """A guest file request refused; ``code`` is what the guest is told."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def files_root(root: Any) -> Path:
    """Where guests' files are kept: the Hermes root's ``conduit/guest-files``."""
    return Path(root).joinpath(*GUEST_FILES)


def kind_of(name: str) -> str:
    """What a file is, by its extension: image, audio, video or file."""
    extension = os.path.splitext(name)[1][1:].lower()
    for kind, extensions in _KINDS.items():
        if extension in extensions:
            return kind
    return "file"


def mime_of(name: str) -> str:
    extension = os.path.splitext(name)[1][1:].lower()
    return _MIMES.get(extension) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def _reference(path: Path) -> str:
    text = str(path)
    return f"@file:`{text}`" if "`" not in text else f'@file:"{text}"'


def turn_message(framed_text: str, files: list[Path], voice: Optional[Path] = None) -> Any:
    """What a guest's turn sends Hermes: an @file: line for each file that isn't
    an image part (and the voice message's audio), then ``framed_text``; a list
    of parts, the text first, when a picture goes as an image part."""
    lines: list[str] = []
    images: list[dict] = []
    for path in files:
        extension = path.suffix[1:].lower()
        if extension in _IMAGE_PARTS and path.stat().st_size <= IMAGE_PART_BYTES:
            data = base64.b64encode(path.read_bytes()).decode("ascii")
            mime = "image/jpeg" if extension == "jpg" else mime_of(path.name)
            images.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
        else:
            lines.append(_reference(path))
    if voice is not None:
        lines.append(_reference(voice))
    text = "\n".join([*lines, framed_text])
    if not images:
        return text
    return [{"type": "text", "text": text}, *images]


# A file a reply names: Hermes' MEDIA: tag, an @file: reference (room files' quotings) or an @image: one.
_QUOTED = r"(?:`([^`\r\n]+)`|\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s`\"'<>]+))"
_REFERENCES = re.compile(r"MEDIA:[ \t]*" + _QUOTED + r"|@(?:file|image):" + _QUOTED)
_DATA_IMAGE = re.compile(r"!\[[^\]\n]*\]\(data:[^)\s]+\)")
_BOARD_LINE = re.compile(r"^[ \t]*::conduit-board\{[^}\n]*\}[ \t]*$", re.M)
_TRAILING = ".,;:!?)]}*_"
# The folders of a home's ``cache`` that hold media: the ones Hermes itself delivers from, in every home
# (gateway.platforms.base._MEDIA_DELIVERY_CACHE_SUBDIRS; upstream/test_guest_files_upstream.py compares them). Anything
# else in ``cache`` is Hermes' own, not media to share.
MEDIA_FOLDERS = ("images", "audio", "videos", "documents", "screenshots", "generated")
# Hermes' picture of a bot: its profile's assets/avatar.<ext>, in profiles.get_asset's order.
AVATAR_EXTS = ("png", "jpg", "webp")


def references_in(text: Any) -> list[str]:
    """The paths a message's text names as files (MEDIA:, @file:, @image:), in order, once each."""
    if not isinstance(text, str) or not any(tag in text for tag in ("MEDIA:", "@file:", "@image:")):
        return []
    found: list[str] = []
    for match in _REFERENCES.finditer(text):
        groups = [g for g in match.groups() if g is not None]
        path = groups[0] if groups else ""
        if match.group(4) is not None or match.group(8) is not None:  # unquoted: a sentence's end isn't the path's
            path = path.rstrip(_TRAILING)
        if path and path not in found:
            found.append(path)
    return found


def shown_text(text: Any) -> str:
    """A message's text as a guest reads it: without the file references (they
    come as offers), inlined data-URL pictures or board lines."""
    if not isinstance(text, str):
        return ""
    cleaned = _DATA_IMAGE.sub("", _BOARD_LINE.sub("", _REFERENCES.sub("", text)))
    if cleaned == text:
        return text
    lines = [line.rstrip() for line in cleaned.split("\n")]
    out: list[str] = []
    for line in lines:
        if not line and out and not out[-1]:
            continue  # one blank line where a reference stood on its own
        out.append(line)
    return "\n".join(out).strip("\n")


CARD_BYTES = 64 * 1024


def cards_of(answers: Any) -> Optional[dict]:
    """One message's cards from its conduit_show answers (``guest_protocol.cards_entry`` of each, joined):
    every card, the boards' Markdown, the last board's layout and follow-ups. Past CARD_BYTES encoded,
    only the Markdown goes (None without any)."""
    cards: list = []
    markdown: list[str] = []
    layout = follow_ups = None
    for answer in answers if isinstance(answers, list) else []:
        entry = guest_protocol.cards_entry(answer)
        if entry is None:
            continue
        cards.extend(entry.get("cards") or [])
        if entry.get("markdown"):
            markdown.append(entry["markdown"])
        layout = entry.get("layout", layout)
        follow_ups = entry.get("next", follow_ups)
    out: dict = {}
    if cards:
        out["cards"] = cards
    if layout is not None and cards:
        out["layout"] = layout
    if follow_ups:
        out["next"] = follow_ups
    if markdown:
        out["markdown"] = "\n\n".join(markdown)
    if not out.get("cards") and not out.get("markdown"):
        return None
    if len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > CARD_BYTES:
        return markdown_only(out)
    return out


def markdown_only(cards: Optional[dict]) -> Optional[dict]:
    """A message's cards cut to their Markdown (its start, within CARD_BYTES), None without any."""
    if not isinstance(cards, dict) or not cards.get("markdown"):
        return None
    markdown = cards["markdown"]
    if len(markdown.encode("utf-8")) > CARD_BYTES:
        markdown = markdown.encode("utf-8")[:CARD_BYTES - 16].decode("utf-8", "ignore").rstrip() + "\n\n…"
    return {"markdown": markdown}


def picture_path(home: Any) -> Optional[Path]:
    """A profile's picture file (any file, an empty one too, as Hermes' has_avatar counts it), None without one."""
    for ext in AVATAR_EXTS:
        path = Path(home) / "assets" / f"avatar.{ext}"
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def picture_revision(home: Any) -> Optional[str]:
    """``<ext>:<mtime ns>:<size>`` of the profile's picture, None without one."""
    path = picture_path(home)
    if path is None:
        return None
    try:
        info = path.stat()
    except OSError:
        return None
    return f"{path.suffix[1:]}:{info.st_mtime_ns}:{info.st_size}"


def _validator() -> Optional[Callable[[str], Optional[str]]]:
    """Hermes' check of a path it would deliver as media, None without Hermes."""
    try:
        from gateway.platforms.base import validate_media_delivery_path
    except Exception:  # noqa: BLE001 — no Hermes here, or one without it
        return None
    return validate_media_delivery_path


def _hermes_delivers(real: str) -> bool:
    """Whether Hermes would deliver exactly ``real`` as media. False without its check, when the check
    fails, and when it answers with another file (it maps a sandbox's paths to the host's)."""
    validate = _validator()
    if validate is None:
        return False
    try:
        answer = validate(real)
        return isinstance(answer, (str, os.PathLike)) and os.path.realpath(os.fspath(answer)) == real
    except Exception as exc:  # noqa: BLE001 — what can't be checked isn't offered
        logger.info("Media path check failed (%s): no offer", type(exc).__name__)
        return False


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _profile_home(root: Path, profile: str) -> Path:
    return root if profile == "default" else root / "profiles" / profile


def _granted_profiles(guest: Any) -> tuple:
    return tuple(getattr(guest, "live_bots", getattr(guest, "bots", ())))


class GuestFiles:
    def __init__(self, root: Any, ledger: guest_ledger.Ledger, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.ledger = ledger
        self.clock = clock
        self._lock = threading.RLock()
        self._swept_at = 0.0

    # --- paths ----------------------------------------------------------------------

    def _incoming(self, guest_id: str) -> Path:
        return self.root / guest_lane.DIRECTORY / INCOMING / guest_id

    def _upload_dir(self, guest_id: str, upload: str) -> Path:
        return self._incoming(guest_id) / upload

    def _meta(self, folder: Path) -> Optional[dict]:
        try:
            meta = json.loads((folder / _META).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return meta if isinstance(meta, dict) else None

    def _held(self, folder: Path, of: int) -> list[int]:
        return [i for i in range(of) if (folder / str(i)).is_file()]

    # --- uploads --------------------------------------------------------------------

    def take_chunk(self, guest_id: str, chunk: dict) -> None:
        """Keeps one chunk of an upload (a repeated one changes nothing) and
        stores the file once every chunk is held. Raises GuestFileError
        ``not_yours``, ``bad_name``, ``bad_upload``, ``too_large``,
        ``upload_budget`` or ``no_space``."""
        upload, name = chunk["upload"], chunk["name"]
        if not room_files_link._name_ok(name):
            raise GuestFileError("bad_name")
        if chunk["size"] > guest_protocol.MAX_FILE_BYTES:
            raise GuestFileError("too_large")
        with self._lock:
            self._sweep_if_due()
            stored = self.ledger.upload(upload)
            if stored is not None:
                if stored["guest"] != guest_id:
                    raise GuestFileError("not_yours")
                return  # already whole
            if any(other != guest_id and (self._incoming(other) / upload).exists()
                   for other in self._guests_holding()):
                raise GuestFileError("not_yours")
            folder = self._upload_dir(guest_id, upload)
            meta = self._meta(folder)
            wanted = {"name": name, "size": chunk["size"], "sha256": chunk["sha256"], "of": chunk["of"]}
            if meta is None:
                failure = self.ledger.upload_failure(upload)
                if failure is not None and failure["guest"] != guest_id:
                    raise GuestFileError("not_yours")
                self._check_budgets(guest_id, chunk["size"])
                if failure is not None:
                    self.ledger.clear_upload_failure(upload, guest_id)
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                self._write_atomic(folder / _META,
                                   json.dumps({**wanted, "at": int(self.clock())}).encode("utf-8"))
            elif any(meta.get(key) != value for key, value in wanted.items()):
                raise GuestFileError("bad_upload")
            part = folder / str(chunk["i"])
            if not part.exists():
                data = base64.b64decode(chunk["data"])
                expected = min(guest_protocol.CHUNK_BYTES, chunk["size"] - chunk["i"] * guest_protocol.CHUNK_BYTES)
                if len(data) != expected:
                    self._discard(folder)
                    raise GuestFileError("bad_upload")
                self._write_atomic(part, data)
            if len(self._held(folder, chunk["of"])) == chunk["of"]:
                self._finish(guest_id, upload, folder, wanted)

    def status(self, guest_id: str, upload: str) -> dict:
        """``{"stored": True, "size", "name"}`` for a whole upload, else
        ``{"missing": [i…]}``. Raises GuestFileError ``not_yours`` (another
        guest's) or ``no_upload`` (no chunk of it has come)."""
        with self._lock:
            stored = self.ledger.upload(upload)
            if stored is not None:
                if stored["guest"] != guest_id:
                    raise GuestFileError("not_yours")
                return {"stored": True, "size": stored["size"], "name": stored["name"]}
            folder = self._upload_dir(guest_id, upload)
            meta = self._meta(folder)
            if meta is None:
                failure = self.ledger.upload_failure(upload)
                if failure is not None:
                    if failure["guest"] != guest_id:
                        raise GuestFileError("not_yours")
                    raise GuestFileError(failure["code"])
                if any(other != guest_id and (self._incoming(other) / upload).exists()
                       for other in self._guests_holding()):
                    raise GuestFileError("not_yours")
                raise GuestFileError("no_upload")
            held = set(self._held(folder, int(meta["of"])))
            return {"missing": [i for i in range(int(meta["of"])) if i not in held]}

    def stored_path(self, guest_id: str, upload: str, name: str) -> Path:
        """The kept file a send names. Raises GuestFileError ``not_yours`` (no
        such upload of this guest's) or ``upload_incomplete`` (still coming)."""
        stored = self.ledger.upload(upload)
        if stored is None:
            if self._meta(self._upload_dir(guest_id, upload)) is not None:
                raise GuestFileError("upload_incomplete")
            raise GuestFileError("not_yours")
        if stored["guest"] != guest_id or stored["name"] != name:
            raise GuestFileError("not_yours")
        path = files_root(self.root) / upload / name
        if not path.is_file():
            raise GuestFileError("not_yours")
        return path

    # --- offers ---------------------------------------------------------------------

    def offer(self, guest: Any, path: Any, *, chat: Optional[guest_ledger.Chat] = None,
              chat_id: Optional[str] = None, bot: Optional[str] = None) -> Optional[dict]:
        """The ``file_entry`` ``guest`` fetches ``path`` by, shown by ``bot`` in
        chat ``chat_id`` (``chat`` its ledger row, None for the owner's chats),
        or None for a file they may not have. Judged where the path really
        leads; fetching it checks the chat and bot are still the guest's
        (``still_shown``)."""
        try:
            real = os.path.realpath(os.fspath(path))
            info = os.stat(real)
        except (OSError, TypeError, ValueError):
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_size > guest_protocol.MAX_FILE_BYTES:
            return None
        uploads = os.path.realpath(files_root(self.root))
        if _within(real, uploads):
            if not self._upload_offerable(guest, os.path.relpath(real, uploads), chat, chat_id):
                return None
        else:
            shown_by = chat.profile if chat is not None else bot
            profiles = (shown_by,) if shown_by is not None else _granted_profiles(guest)
            try:
                if not self._well_placed(real, profiles) or not _hermes_delivers(real):
                    return None
            except OSError as exc:  # the profiles can't be listed: whose file it is can't be told
                logger.info("Hermes' folders unreadable (%s): no offer", type(exc).__name__)
                return None
        name = os.path.basename(real)
        if chat is not None:
            chat_id, bot = chat.id, chat.profile
        try:
            offer = self.ledger.put_offer(guest.id, real, info.st_size, info.st_mtime_ns, name, mime_of(name),
                                          bot=bot, chat=chat_id, ino=info.st_ino, dev=info.st_dev)
            return guest_protocol.file_entry(offer, name, info.st_size, mime_of(name), kind_of(name))
        except room_envelope.EnvelopeError:  # a name no guest message could carry
            return None

    def offer_picture(self, guest: Any, bot: str, profile_home: Any) -> Optional[dict]:
        """A guest's bot's picture (its profile's assets/avatar file) as an offer, None without one."""
        if bot not in _granted_profiles(guest):
            return None
        path = picture_path(profile_home)
        if path is None:
            return None
        try:
            real = os.path.realpath(path)
            info = os.stat(real)
        except OSError:
            return None
        if (not stat.S_ISREG(info.st_mode) or info.st_size > guest_protocol.MAX_FILE_BYTES
                or not _within(real, os.path.realpath(Path(profile_home) / "assets"))):
            return None  # a link out of the profile's assets is no picture of the bot's
        name = os.path.basename(real)
        offer = self.ledger.put_offer(guest.id, real, info.st_size, info.st_mtime_ns, name, mime_of(name), bot=bot,
                                      ino=info.st_ino, dev=info.st_dev)
        return guest_protocol.file_entry(offer, name, info.st_size, mime_of(name), "image")

    def still_shown(self, guest: Any, offer_id: str, *, owner_chat: bool = True) -> bool:
        """Whether ``guest`` may still fetch offer ``offer_id``: its bot is still
        theirs and the chat it was shown in is one they can still see (an owner
        or Shared chat no longer is once they're Private), and its file is one
        that would be offered today (``_still_offerable``). With ``owner_chat``
        false, an offer in an owner's chat stops at the cheap ledger/guest
        checks (the caller rechecks the session off the reading thread). Raises
        what the ledger raises when it can't be read, OSError when the profiles
        can't be listed."""
        row = self.ledger.offer(guest.id, offer_id)
        if row is None or row["bot"] is None or row["bot"] not in _granted_profiles(guest):
            return False
        if not self._still_offerable(row):
            return False
        if row["chat"] is None:
            return bool(getattr(guest, "active", False))  # a bot's picture
        from . import guest_chats  # here: guest_chats reads Hermes' API server

        chat = self.ledger.chat(row["chat"])
        if chat is not None:
            return chat.profile == row["bot"] and guest_chats.can_see(guest, chat, None, self.ledger)
        if not (bool(getattr(guest, "active", False)) and guest.mode != "private"
                and row["chat"] not in self.ledger.private_chat_ids()):
            return False
        if not owner_chat:
            return True
        try:
            profile, _ = guest_chats._find_owner_chat(guest, row["chat"], self.ledger, self.root)
        except guest_chats.GuestRefused:
            return False
        return profile == row["bot"]

    def _upload_offerable(self, guest: Any, relative: str, chat: Optional[guest_ledger.Chat],
                          chat_id: Optional[str] = None) -> bool:
        """A guest's upload: theirs, or one sent in a Shared chat this guest can
        see (a Shared guest chat, or the owner's chat ``chat_id`` for a Shared guest)."""
        parts = relative.split(os.sep)
        if len(parts) != 2:
            return False
        stored = self.ledger.upload(parts[0])
        if stored is None or stored["name"] != parts[1]:
            return False
        if stored["guest"] == guest.id:
            return True
        if chat is None:
            # The owner's chat (the ledger has no row for it): the caller found it visible.
            return (bool(chat_id) and chat_id in stored["chats"] and bool(getattr(guest, "active", False))
                    and guest.mode != "private" and chat_id not in self.ledger.private_chat_ids())
        if chat.mode != "shared" or chat.id not in stored["chats"]:
            return False
        from . import guest_chats  # here: guest_chats reads Hermes' API server

        return guest_chats.can_see(guest, chat, None, self.ledger)

    def _still_offerable(self, row: dict) -> bool:
        """Whether an offer's file still passes the rule offers are made by, so one kept from an older
        plugin gives nothing a new one wouldn't. An upload keeps the ledger's own rights, a bot's picture
        stays in that bot's assets. A file gone or swapped is left for ``read_window`` to call ``gone``."""
        path = row["path"]
        try:
            there = stat.S_ISREG(os.lstat(path).st_mode)
        except (OSError, ValueError):
            there = False
        if there and os.path.realpath(path) != path:
            return False  # a folder on the way is a link now
        if row["chat"] is None:
            return _within(path, os.path.realpath(_profile_home(self.root, row["bot"]) / "assets"))
        if _within(path, os.path.realpath(files_root(self.root))):
            return True
        return self._well_placed(path, (row["bot"],)) and (not there or _hermes_delivers(path))

    def _well_placed(self, real: str, profiles: tuple) -> bool:
        """Outside Hermes' storage, or in a media folder of one of ``profiles``; never in the guest
        lane's folder, wherever a link puts it. Raises OSError when the profiles can't be listed."""
        if _within(real.casefold(), os.path.realpath(self.root / guest_lane.DIRECTORY).casefold()):
            return False
        return self._in_media(real, profiles) or not self._in_storage(real)

    def _in_media(self, real: str, profiles: tuple) -> bool:
        """In one of ``profiles``' MEDIA_FOLDERS (exact case), also one the owner moved out of the
        Hermes root by a link. Inside the root only the folder itself counts, never where a link leads."""
        root = os.path.realpath(self.root)
        in_root = _within(real.casefold(), root.casefold())
        for profile in profiles:
            for name in MEDIA_FOLDERS:
                plain = str(_profile_home(Path(root), profile) / "cache" / name)
                folder = os.path.realpath(plain)
                if _within(real, folder) and (folder == plain or not in_root):
                    return True
        return False

    def _in_storage(self, real: str) -> bool:
        """In the Hermes root, or where a profile's home, its cache or a media folder really is when a
        link moved it. Compared case-folded, so a differently cased path on a case-insensitive disk
        counts too."""
        try:
            profiles = list((self.root / "profiles").iterdir())
        except FileNotFoundError:
            profiles = []
        folders = []
        for home in (self.root, *profiles):
            folders += [home, home / "cache", *(home / "cache" / name for name in MEDIA_FOLDERS)]
        return any(_within(real.casefold(), os.path.realpath(folder).casefold()) for folder in folders)

    def read_window(self, guest_id: str, offer_id: str, start: int) -> tuple[dict, list[bytes]]:
        """Up to FILE_WINDOW chunks of an offer from chunk ``start``, and its
        ``{file, name, size, mime, sha256, of, from}``. Raises GuestFileError
        ``not_yours`` (not this guest's offer) or ``gone`` (changed or removed
        since it was offered): nothing of a different file is ever read out."""
        row = self.ledger.offer(guest_id, offer_id)
        if row is None:
            raise GuestFileError("not_yours")
        try:
            fd = os.open(row["path"], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            raise GuestFileError("gone") from None
        with os.fdopen(fd, "rb") as handle:
            def unchanged() -> bool:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    return False  # a FIFO or device swapped in: never read it
                if info.st_size != row["size"] or info.st_mtime_ns != row["mtime_ns"]:
                    return False
                if row.get("ino") is None or row.get("dev") is None:
                    return False  # an offer from before inodes were kept: re-offered on the next read
                if info.st_ino != row["ino"] or info.st_dev != row["dev"]:
                    return False
                return True

            if not unchanged():
                raise GuestFileError("gone")
            size = int(row["size"])
            of = max(1, -(-size // guest_protocol.CHUNK_BYTES))
            digest = row["sha256"]
            if digest is None:
                hasher = hashlib.sha256()
                for block in iter(lambda: handle.read(1 << 20), b""):
                    hasher.update(block)
                digest = hasher.hexdigest()
            chunks = []
            for i in range(start, min(of, start + guest_protocol.FILE_WINDOW)):
                handle.seek(i * guest_protocol.CHUNK_BYTES)
                chunks.append(handle.read(guest_protocol.CHUNK_BYTES))
            if not unchanged():
                raise GuestFileError("gone")
        if row["sha256"] is None:
            self.ledger.set_offer_sha(offer_id, digest)
        return ({"file": offer_id, "name": row["name"], "size": size, "mime": row["mime"], "sha256": digest,
                 "of": of, "from": start}, chunks)

    def drop_uploads(self, guest_id: str, *, gone_chats: frozenset = frozenset()) -> None:
        """Deletes the files ``guest_id`` sent, and their rows, except those sent in a chat
        that stays (any chat not in ``gone_chats``: the owner's, a Shared one, one Hermes kept).
        A file that can't be deleted keeps its row, so a later revoke tries again."""
        for upload in self.ledger.uploads_of(guest_id):
            if any(chat not in gone_chats for chat in upload["chats"]):
                continue
            folder = files_root(self.root) / upload["folder"]
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                self.ledger.forget_upload(upload["folder"])
        for name in (guest_id,):
            self._discard(self._incoming(name))

    # --- housekeeping ---------------------------------------------------------------

    def sweep(self) -> None:
        """Drops unfinished uploads older than INCOMING_TTL_S."""
        base = self.root / guest_lane.DIRECTORY / INCOMING
        cutoff = self.clock() - INCOMING_TTL_S
        with self._lock:
            self._swept_at = self.clock()
            if not base.is_dir():
                return
            for guest_dir in base.iterdir():
                if not guest_dir.is_dir():
                    continue
                for folder in guest_dir.iterdir():
                    meta = self._meta(folder)
                    if meta is None or int(meta.get("at") or 0) < cutoff:
                        self._discard(folder)

    def sweep_if_due(self) -> None:
        """Sweeps unfinished uploads when the hour since the last sweep is up
        (the loop's housekeeping calls this too, so an upload no one asks
        about again still goes)."""
        if self.clock() - self._swept_at >= 3600:
            with contextlib.suppress(OSError):
                self.sweep()

    _sweep_if_due = sweep_if_due

    def _guests_holding(self) -> list[str]:
        base = self.root / guest_lane.DIRECTORY / INCOMING
        try:
            return [entry.name for entry in base.iterdir() if entry.is_dir()]
        except OSError:
            return []

    def _check_budgets(self, guest_id: str, size: int) -> None:
        unfinished = 0
        incoming = self._incoming(guest_id)
        if incoming.is_dir():
            for folder in incoming.iterdir():
                meta = self._meta(folder)
                if meta is not None:
                    unfinished += int(meta.get("size") or 0)
        if unfinished + size > GUEST_INCOMING_BYTES:
            raise GuestFileError("upload_budget")
        day_start = int(datetime.fromtimestamp(self.clock()).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp())
        if self.ledger.uploaded_since(guest_id, day_start) + unfinished + size > GUEST_DAY_BYTES:
            raise GuestFileError("upload_budget")
        target = files_root(self.root)
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        if shutil.disk_usage(target).free - size < FREE_FLOOR_BYTES:
            raise GuestFileError("no_space")

    def _finish(self, guest_id: str, upload: str, folder: Path, meta: dict) -> None:
        digest = hashlib.sha256()
        target_dir = files_root(self.root) / upload
        with room_files_link.disk_lock(self.root):
            target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temp = tempfile.mkstemp(dir=target_dir, prefix=".upload-")
            try:
                with os.fdopen(fd, "wb") as out:
                    for i in range(meta["of"]):
                        data = (folder / str(i)).read_bytes()
                        digest.update(data)
                        out.write(data)
                if digest.hexdigest() != meta["sha256"]:
                    with contextlib.suppress(Exception):
                        self.ledger.fail_upload(upload, guest_id, "bad_upload")
                    raise GuestFileError("bad_upload")
                os.chmod(temp, 0o600)
                os.replace(temp, target_dir / meta["name"])
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temp)
                with contextlib.suppress(OSError):
                    target_dir.rmdir()
                self._discard(folder)
                raise
        self.ledger.add_upload(upload, guest_id, meta["name"], meta["size"], meta["sha256"])
        self._discard(folder)
        logger.info("A guest upload was stored (%d bytes)", meta["size"])

    def _discard(self, folder: Path) -> None:
        shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def _write_atomic(path: Path, data: bytes) -> None:
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".part-")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            os.chmod(temp, 0o600)
            os.replace(temp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise
