"""Hermes calls you (#449): this profile's call settings and job watches.

A watch says "call the user when this job ends". Conduit registers one as
soon as the user asks a Live Voice call for it ("call me when it's done"),
keyed to the job's own Hermes session ids (runtime and stored), never to the
voice conversation. The agent's turn-end hooks fire it: the first turn end of
any of its sessions consumes it, under the file lock, so a replayed hook finds
nothing and the user is called at most once per watch.

While the call is still going the watch is held: Conduit renews a short hold
during the call and releases it at hang-up. A job that ends while held is
told in the call itself (Conduit then removes the watch), or, when the call
ends without that, at release (Conduit tells the user itself) or once the
hold runs out because the phone went away (the hooks' delivery calls then).
So the call never depends on the phone reaching the host after hanging up.

Hermes can also ask for a call itself (the ``conduit_call_user`` tool): a
watch on the asking session that calls when its turn ends, with the reason
Hermes gave. With "approval, question and failure calls" on, a request for
the user's approval or answer that goes unanswered for a minute calls too
(an alert: a watch that is already due), and so does a failed turn.

While the user is in a Live Voice call (Conduit renews a presence hold, and
so does the host while it relays an Apple Watch call), nothing rings: a call
that would go out then sends the usual push instead, and the call tool says
so at once.

A call the user declines, or that goes unanswered, comes back from Conduit
as an outcome on the call's sessions; the next turn of one of them takes it,
so Hermes hears it once (``calls.outcome_note``).

While an alert can call, what Hermes waits on is kept too: a question
batch's choices, or an approval's command and description. A call answered
on the Apple Watch, with no chat open, reads them from here and leaves the
user's spoken answer, which the agent's process passes on to the waiting
clarify loop or approval (``answer_waiting``, ``take_answers``,
``take_approval``).

State lives in the profile's ``conduit-calls.json`` beside the pairing state,
so watches survive gateway and dashboard restarts. The hooks (agent process)
and the dashboard routes (dashboard process) both use this module: the
dashboard loads it by path, so it imports nothing from the plugin package.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everything but Windows
    msvcrt = None  # type: ignore[assignment]

FILE_NAME = "conduit-calls.json"
VERSION = 1

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,
    # Call when the user asked for it ("call me when it's done").
    "when_asked": True,
    # Hermes may call on its own judgment (the conduit_call_user tool).
    "decides": False,
    # Call when Hermes waits on the user's approval or answer, or a turn fails.
    "alerts": False,
    # An alert about a turn the user follows on a screen (Hermes Desktop, the
    # dashboard, a terminal, or its chat open in Conduit) waits longer, and a
    # failed one there sends its notification (calls.py, notifier #474).
    "quiet_at_screen": True,
    # An approval's call rings shortly before Hermes gives the approval up
    # (approvals.timeout) instead of a minute after it's raised (notifier #1883).
    "ring_near_expiry": False,
    "min_gap_s": 120,
    "per_hour": 6,
    "per_day": 20,
    # The user's own words on what's worth a call Hermes decides to make
    # ("only if production is down"): Hermes reads them before such a call
    # (call_tool). Empty: the skill's rule alone.
    "rules": "",
    # Saved places (Conduit's ids, location sharing) where the phone must
    # not ring: a call then sends the usual notification.
    # avoid_unknown_place: also hold calls while Conduit can't say where the
    # user is (no recent location, or sharing paused or off).
    "avoid_places": [],
    "avoid_unknown_place": False,
}
BOOL_SETTINGS = ("enabled", "when_asked", "decides", "alerts", "quiet_at_screen", "ring_near_expiry",
                 "avoid_unknown_place")
MAX_AVOID_PLACES = 20
_PLACE_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}\Z")
MAX_RULES_CHARS = 500
# Inclusive bounds. per_day stops at 60, a quarter of the relay's daily
# ceiling, which one iPhone's profiles share (relay 0.32.2, issue 1507).
INT_BOUNDS: dict[str, tuple[int, int]] = {
    "min_gap_s": (30, 3600),
    "per_hour": (1, 30),
    "per_day": (1, 60),
}

OUTCOMES = ("done", "failed", "stopped")
# What an alert calls about: Hermes waits on the user.
ALERT_KINDS = ("approval", "question")
# Who asked for the watch: Conduit (the user, in a call), Hermes' tool, or an
# alert.
ORIGINS = ("conduit", "tool", "alert")
# An approval or question the user hasn't answered in this long calls.
ALERT_DELAY_S = 60
MAX_REASON_CHARS = 200
WATCH_TTL_S = 24 * 3600
MAX_WATCHES = 20
MAX_WATCH_SESSIONS = 4
MAX_TITLE_CHARS = 120
# A hold covers a running call between Conduit's renewals.
MAX_HOLD_S = 600
# Turn ends remembered so a watch that arrives just after its job ended still
# calls (the user hung up as the job finished). Only kept while calls are on.
RECENT_END_TTL_S = 30 * 60
MAX_RECENT_ENDS = 64
# Call times kept for the limits: no more than the highest daily limit allows.
MAX_HISTORY = INT_BOUNDS["per_day"][1]
HOUR_S = 3600
DAY_S = 24 * 3600
# Failed turns' decisions by seeded call id, for a replayed hook: kept as long
# as the relay remembers an event id.
MAX_SEEDED = 64
# How a call that rang ended without the user answering, as Conduit reports
# it: declined, or missed (rang out, silenced by Do Not Disturb, or reached a
# phone that was offline).
CALL_OUTCOMES = ("declined", "missed")
# What a call is about (the call request's kind).
CALL_KINDS = (*OUTCOMES, *ALERT_KINDS)
# Outcomes waiting for their session's next turn: older ones say nothing
# worth saying.
OUTCOME_TTL_S = 24 * 3600
MAX_OUTCOMES = 20
# Calls whose outcome a turn has taken, so a late retry of the report isn't
# heard twice: kept as long as an outcome could still arrive.
MAX_TOLD = 64
# What Hermes waits on in a chat: Conduit's "Needs you" list reads every
# one (``waiting_list``, issue 1705), and while an alert can call about it,
# a call answered on the Apple Watch, with no chat open, can read the
# choices or the command and answer them (hermes-conduit
# designs/hermes-call-clarify.md). Only a wait kept with alert calls on is
# ``followed``, so only those are a call's to read or answer. Gone once
# answered anywhere.
# As long as Hermes' longest clarify wait (clarify_loop's day), so a question
# still waiting stays listed; the list itself drops one Hermes gave up on
# sooner (``waiting_list``'s ``max_age``).
WAITING_TTL_S = 24 * 3600
# A call reads and answers a followed wait for as long as it always could, so
# an approval's follower still ends once its wait is that old.
FOLLOWED_TTL_S = 2 * 3600
# The choices a question's card shows, the first ones offered (events.MAX_BATCH_CHOICES).
CARD_MAX_CHOICES = 8
# Every chat waiting at once, in one profile.
MAX_WAITING = 32
# The list's line for a wait: an approval's description, a question's text.
MAX_WAITING_SUMMARY_CHARS = 240
MAX_WAITING_TITLE_CHARS = 120
MAX_WAITING_QUESTIONS = 8
MAX_WAITING_CHOICES = 12
MAX_WAITING_TEXT_CHARS = 600
MAX_WAITING_CHOICE_CHARS = 200
MAX_WAITING_COMMAND_CHARS = 600
MAX_WAITING_ANSWER_CHARS = 2000
# A kept answer: a multi-select's JSON list of choices can outgrow the
# words' limit, and a cut list would reach Hermes as broken JSON.
MAX_WAITING_KEPT_ANSWER_CHARS = MAX_WAITING_ANSWER_CHARS + MAX_WAITING_CHOICES * (2 * MAX_WAITING_CHOICE_CHARS + 4)
APPROVAL_CHOICES = ("once", "deny")
# How a call's answer to an approval fared, so the call says so: sent (on
# its way), claimed (the agent's process is passing it on), resolved (Hermes
# took it), missed (no pending request was the one the call read out:
# answered on its card, or timed out), withdrawn (nothing picked it up in
# time, so it was taken back and the user answers in Conduit).
DELIVERY_STATES = ("sent", "claimed", "resolved", "missed", "withdrawn")
DELIVERY_TTL_S = 10 * 60
MAX_DELIVERED = 32
# Calls kept for Conduit on a computer, which hears of them by asking
# (GET /calls/rings), not from the relay: long enough for a few missed polls,
# short enough that a computer waking up never rings for an old call.
RING_TTL_S = 2 * 60
MAX_RINGS = 16
# Conduit on a computer asks for rings every few seconds while it runs. With
# no iPhone paired, a call rings a computer that asked within COMPUTER_LISTENS_S,
# and the call tool shows while one asked within COMPUTER_KNOWN_S (Hermes keeps
# a tool's availability for the whole process, so it can't follow the minute).
COMPUTER_LISTENS_S = 2 * 60
COMPUTER_KNOWN_S = 30 * DAY_S
# A computer's asks are noted at most this often: no write every few seconds.
COMPUTER_NOTE_EVERY_S = 30
RING_KINDS = ("done", "failed", "stopped", "approval", "question")
# Where a ring stands: still ringing, or settled by the device that acted on
# it (a call started on any device answers it; a decline or a missed call
# reported from any device settles it so). A computer stops ringing for one
# settled anywhere.
RING_STATES = ("ringing", "answered", "declined", "missed")
# A call started this soon after a ring answers it, whichever device still
# rang or declined: longer than the iPhone and a computer ring.
RING_ANSWER_WINDOW_S = 60
# What the relay gives back for a call that rang: a ring's id (22) and its
# settle token (43), both URL-safe base64 characters. Kept per call so a
# computer that answers can tell the relay to stop the phone and the Watch.
_RING_HANDLE_ID = re.compile(r"[A-Za-z0-9_-]{22}\Z")
_RING_HANDLE_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
# How long a call waits to hear how its approval answer fared: longer than
# the agent's process takes to pass it on (calls.APPROVAL_ANSWER_POLL_S and
# APPROVAL_MATCH_TRIES), well within the Watch relay's wait.
APPROVAL_DELIVERY_WAIT_S = 10.0
RECOMMENDED_LABEL = "(Recommended)"
# Words a spoken answer is read with, as Conduit reads them
# (HermesCallWaiting.pickedChoices): the two move together.
# Words beside "recommended" that ask for the marked choice, and words that say
# a label by name: Conduit's HermesCallWaiting.recommendationAsks and
# namingWords. The two move together.
_RECOMMENDATION_ASKS = frozenset({"one", "your", "suggestion", "option", "choice"})
_NAMING_WORDS = frozenset({"called", "named", "labeled", "labelled", "titled"})
_NEGATIONS = frozenset({"not", "no", "don", "dont", "never", "without", "except", "neither", "nor", "instead"})
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
    "ninth": 9, "tenth": 10,
    "1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "5th": 5, "6th": 6, "7th": 7, "8th": 8, "9th": 9, "10th": 10,
}
# Words that may stand around choice numbers ("option 2, please").
_NUMBER_FILLER = frozenset({"the", "a", "an", "and", "or", "option", "options", "choice", "choices", "number",
                            "numbers", "please", "pick", "choose", "go", "with", "take", "i", "ll", "d", "want",
                            "that", "this", "both"})
# The words after which "one" is still a number ("option one").
_ONE_LEADS = frozenset({"option", "choice", "number", "and", "or", "with", "take", "pick", "choose"})
# A spoken request for Hermes to say more before the user chooses: sent as
# the answer, so Hermes explains and asks again.
ASKS_FIRST_LEAD = "Before I choose:"
# Any question of a batch may be left blank, as its card's Skip leaves it
# (hermes-conduit#3080; before, only a form's): by these words, as Conduit reads them
# (HermesCallWaiting.isSkip), in the app's languages. The two move together.
# What the call says back for one left blank.
SKIPPED_ANSWER = "left blank"
# Words that leave it blank on their own ("skip", "I'll pass").
_SKIP_WORDS = frozenset({
    "skip", "skipped", "skipping", "pass",
    "überspringen", "überspring", "überspringe", "überspringt", "auslassen", "weglassen", "passe",
    "saltar", "salta", "sáltalo", "sáltala", "sáltate", "saltemos", "salto", "omitir", "omite", "omítelo", "omítela",
    "saltarla", "saltarlo", "paso",
    "passer", "passons", "passez", "sauter", "saute", "sautons", "sautez",
    "lewati", "lewatkan", "lewat", "lompati", "lompat", "kosongkan",
    "saltare", "saltala", "saltalo", "saltiamo", "passo", "passa",
    "pomiń", "pomin", "pomijam", "pominąć", "pomińmy",
    "pular", "pula", "pulá", "pule", "pulo", "pulamos",
    "пропустить", "пропусти", "пропустите", "пропустим", "пропускаю", "пропуск", "пас",
    "atla", "atlayalım", "atlıyorum", "atlayın", "geçelim", "geçiyorum",
})
# Words that leave it blank only with a word that leaves ("leave it
# blank"): alone, "blanco" is a colour.
_BLANK_WORDS = frozenset({
    "blank", "empty", "leer", "frei", "vacío", "vacía", "blanco", "vide", "blanc", "kosong", "vuoto", "vuota", "bianco",
    "puste", "pusty", "pusta", "vazio", "vazia", "branco", "пустым", "пустой", "пустое", "пусто", "пустую", "пустая",
    "boş",
})
_LEAVE_WORDS = frozenset({
    "leave", "keep", "left", "lass", "lassen", "lasse", "lasst", "deja", "déjalo", "déjala", "dejar", "dejarlo",
    "dejarla", "déjelo", "dejo", "laisse", "laisser", "laissez", "laissons", "biarkan", "biar", "dibiarkan", "lascia",
    "lascialo", "lasciala", "lasciare", "lasciamo", "zostaw", "zostawić", "zostawmy", "deixa", "deixe", "deixar",
    "deixo", "deixamos", "оставь", "оставить", "оставьте", "оставим", "оставляю", "bırak", "bırakalım", "bırakın",
    "bırakıyorum", "geç",
})
# Words that may stand around them ("skip this one, please"). Never a
# negation: "don't skip it" is an answer.
_SKIP_FILLER = frozenset({
    "i", "ll", "d", "let", "lets", "s", "we", "it", "this", "that", "one", "question", "field", "please", "just",
    "for", "now", "the", "a", "ok", "okay", "and", "then", "can", "you", "on", "go", "ahead",
    "ich", "es", "das", "die", "den", "diese", "dieses", "diesen", "frage", "feld", "bitte", "einfach", "mal", "wir",
    "hier", "jetzt", "erstmal", "und", "dann", "du", "sie", "lieber",
    "lo", "la", "le", "esto", "esta", "este", "eso", "esa", "ese", "pregunta", "campo", "por", "favor", "solo", "sólo",
    "en", "yo", "me", "mejor", "vamos", "vale", "y", "entonces", "de", "momento", "puedes", "podemos",
    "je", "les", "l", "ça", "ca", "cette", "ce", "champ", "il", "te", "vous", "plaît", "plait", "stp", "svp",
    "juste", "pour", "instant", "maintenant", "accord", "et", "alors", "tu", "peux", "va", "celle", "ci",
    "aku", "saya", "ini", "itu", "pertanyaan", "kolom", "tolong", "saja", "aja", "dulu", "ya", "kita", "deh", "dong",
    "oke", "yang",
    "questa", "questo", "domanda", "per", "favore", "in", "io", "bene", "e", "allora", "pure",
    "to", "tę", "pytanie", "pole", "proszę", "prosze", "po", "prostu", "ja", "dobra", "tylko", "teraz", "na", "razie",
    "essa", "esse", "isso", "isto", "pergunta", "só", "em", "eu", "o", "pode", "então", "agora",
    "это", "этот", "эту", "вопрос", "поле", "пожалуйста", "просто", "я", "его", "её", "ее", "ок", "давай", "давайте",
    "пока", "можно", "и", "тогда", "лучше",
    "bunu", "bu", "soruyu", "soru", "alanı", "lütfen", "sadece", "ben", "şimdilik", "tamam", "ve", "zaman", "onu",
    # On to the next one ("skip to the next question").
    "next", "nächste", "nächsten", "nächstes", "zur", "zum", "weiter", "siguiente", "próxima", "próximo", "al", "à",
    "suivante", "suivant", "prochaine", "prochain", "berikutnya", "selanjutnya", "lanjut", "ke", "alla", "prossima",
    "prossimo", "successiva", "następne", "następnego", "następny", "kolejne", "kolejnego", "do", "dalej", "pra",
    "para", "seguinte", "ao", "следующий", "следующему", "следующая", "следующую", "следующее", "дальше", "к",
    "sonraki", "sonrakine",
})
_SKIP_KNOWN = _SKIP_WORDS | _BLANK_WORDS | _LEAVE_WORDS | _SKIP_FILLER
SKIP_MAX_WORDS = 6
# Japanese, Chinese and Korean, read with no word breaks: a skip word with
# only these before it ("这个跳过") and after it ("スキップでお願いします").
_CJK_SKIP = ("スキップ", "パス", "飛ばす", "飛ばして", "飛ばします", "とばす", "とばして", "空欄", "空白", "未記入",
             "跳过", "跳過", "略过", "略過", "不填", "空着", "空著", "留空", "下一题", "下一題", "下一个问题", "下一個問題",
             "건너뛰기", "건너뛰어", "건너뛰자", "건너뛸게", "건너뛸래", "넘어가", "넘어가자", "넘어갈게", "넘겨", "넘기자",
             "넘길게", "패스", "스킵", "비워", "비워둬", "빈칸", "빈칸으로", "공란", "공란으로", "skip", "pass")
_CJK_SKIP_LEADS = ("この質問は", "この質問", "これは", "ここは", "それは", "今回は", "とりあえず", "じゃあ", "じゃ", "では",
                   "えっと", "这个问题", "這個問題", "这一题", "這一題", "这个", "這個", "这题", "這題", "那就", "我们",
                   "我們", "直接", "还是", "還是", "那", "就", "请", "請", "先", "我", "이질문은", "이질문", "질문은",
                   "이거는", "이건", "이거", "그건", "그거", "그냥", "일단", "저는", "나는", "다음질문으로", "다음으로")
_CJK_SKIP_TAILS = ("お願いします", "お願い", "ください", "しておいて", "しといて", "しましょう", "します", "して", "しよう",
                   "にして", "にします", "のまま", "でいい", "で大丈夫", "です", "で", "ね", "よ", "吧", "了", "啊", "呀",
                   "一下", "就好", "就行", "就可以", "即可", "好了", "掉", "谢谢", "謝謝", "这个问题", "這個問題", "这一题",
                   "這一題", "这个", "這個", "这题", "這題", "해주세요", "해줘요", "해줘", "해요", "할게요", "할게",
                   "합시다", "하자", "할래요", "할래", "해", "주세요", "줘요", "줘", "두세요", "둬요", "둬", "둘게요",
                   "둘게", "놔", "요", "次へ", "次に", "次の質問へ", "次の質問に", "次の質問", "次に行って", "次に進んで",
                   "下一题", "下一題", "下一个", "下一個", "下一个问题", "下一個問題", "다음", "다음질문", "다음질문으로",
                   "다음으로")
_CJK_SKIP_LEADS_LONGEST_FIRST = sorted(_CJK_SKIP_LEADS, key=len, reverse=True)
_CJK_SKIP_TAILS_LONGEST_FIRST = sorted(_CJK_SKIP_TAILS, key=len, reverse=True)
_CJK = re.compile("[ᄀ-ᇿ぀-ヿ㄰-㆏㐀-䶿一-鿿가-힯豈-﫿]")

# A Hermes session key, kept whole: one with a control character or over this
# many UTF-8 bytes is dropped, never cut. The same rule as the plugin's
# events.session_key; this module imports nothing from the plugin package.
SESSION_KEY_MAX_BYTES = 512
_SESSION_KEY_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# The shape the call event carries (events.sanitize_call).
_WATCH_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
# A group room's id, as events.py checks it.
_ROOM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_thread_lock = threading.Lock()

# answers_ready's "not yet" per (file, batch), kept while the file is unchanged.
_not_ready: dict[tuple[str, str], tuple[int, int, int, int]] = {}
_not_ready_lock = threading.Lock()
NOT_READY_KEPT = 64
# A file written this recently could be written again within the same
# timestamp tick, unseen by a stat (git's "racy" files): never trusted.
SETTLED_NS = 2_000_000_000


def _settled_signature(path: Path) -> tuple[int, int, int, int] | None:
    """The file as a stat sees it, once it is old enough that any later write
    shows up as a change; None while it is missing or just written. Every
    writer replaces the file whole (_save), so a write always changes this."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if time.time_ns() - stat.st_mtime_ns < SETTLED_NS:
        return None
    return (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)


class CallStore:
    def __init__(self, home: Path, clock: Callable[[], float] = time.time,
                 place_blocked: Callable[[dict[str, Any]], bool] | None = None) -> None:
        self.path = Path(home) / FILE_NAME
        self.clock = clock
        # Whether the user is at a place they don't want calls at, given the
        # settings (calls.py asks the location store; the dashboard never
        # decides calls, so it passes nothing).
        self.place_blocked = place_blocked

    # --- Settings ---------------------------------------------------------

    def settings(self) -> dict[str, Any]:
        return dict(self._load()["settings"])

    def update_settings(self, changes: Any) -> dict[str, Any]:
        if not isinstance(changes, dict):
            raise ValueError("settings must be an object")
        kept = dict(changes)
        for key, value in changes.items():
            if key in BOOL_SETTINGS:
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be true or false")
            elif key in INT_BOUNDS:
                low, high = INT_BOUNDS[key]
                if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                    raise ValueError(f"{key} must be a whole number from {low} to {high}")
            elif key == "rules":
                rules = _rules(value)
                if rules is None:
                    raise ValueError(f"rules must be text of up to {MAX_RULES_CHARS} characters")
                kept[key] = rules
            elif key == "avoid_places":
                places = _place_ids(value)
                if places is None:
                    raise ValueError(f"avoid_places must be a list of up to {MAX_AVOID_PLACES} place ids")
                kept[key] = places
            else:
                raise ValueError(f"unknown setting {key}")
        with self._locked() as state:
            state["settings"].update(kept)
            return dict(state["settings"])

    # --- Watches ------------------------------------------------------------

    def add_watch(self, session_ids: Any, title: Any, hold_s: Any = 0, ended_within_s: Any = None) -> dict[str, Any]:
        """Watches a job, held for ``hold_s`` seconds while the user's call
        goes on. ``{"status": "watching", "id"}``, or ``{"status": "ended",
        "outcome"}`` when one of the job's sessions ended within the last
        ``ended_within_s`` seconds (how long ago the job's request went out,
        on the phone's clock, so an earlier turn of the same chat never
        counts): no watch is kept and the caller tells the user itself. An
        interrupted turn doesn't count: during a call that is the call putting
        a correction into the job, which goes on in a new turn. Raises ValueError("calls_off") unless calls and "call when I ask" are
        on."""
        ids = _session_ids(session_ids)
        clean_title = _title(title)
        hold = _seconds(hold_s, "hold_s", MAX_HOLD_S)
        within = None if ended_within_s is None else _seconds(ended_within_s, "ended_within_s", RECENT_END_TTL_S)
        with self._locked() as state:
            settings = state["settings"]
            if not settings["enabled"] or not settings["when_asked"]:
                raise ValueError("calls_off")
            now = self.clock()
            if within is not None:
                for end in state["ends"]:
                    if end["session_id"] in ids and end["outcome"] != "stopped" and now - end["at"] <= within:
                        return {"status": "ended", "outcome": end["outcome"]}
            # A retried request (the first answer lost) gets the same watch,
            # never a second one that would call again.
            for watch in state["watches"]:
                if watch["origin"] != "alert" and set(watch["session_ids"]).issubset(ids):
                    watch["session_ids"] = ids
                    # A watch Hermes set on its own becomes the user's: their
                    # request calls even with "Hermes decides" off.
                    watch["origin"] = "conduit"
                    watch["asked"] = True
                    if not watch["title"]:
                        watch["title"] = clean_title
                    if hold:
                        watch["hold_until"] = max(watch["hold_until"], now + hold)
                    return {"status": "watching", "id": watch["id"]}
            if len(state["watches"]) >= MAX_WATCHES:
                raise ValueError("too_many")
            watch = _new_watch(ids, now, title=clean_title, hold_until=now + hold if hold else 0.0)
            state["watches"].append(watch)
            return {"status": "watching", "id": watch["id"]}

    def add_tool_watch(self, session_id: Any, reason: Any, asked: bool, *, scheduled: bool = False) -> dict[str, Any]:
        """Hermes asked to call the user when this turn of ``session_id``
        ends (``asked``: because the user asked it to; ``scheduled``: the turn
        is a scheduled job's run, which the call says). ``{"status":
        "watching", "id"}``; a session already watched keeps its watch,
        taking the reason if it had none. Raises ValueError("calls_off") when
        calls, or this kind of call, are off, or ("too_many")."""
        ids = _session_ids([session_id])
        clean_reason = _reason(reason)
        with self._locked() as state:
            settings = state["settings"]
            if not settings["enabled"] or not settings["when_asked" if asked else "decides"]:
                raise ValueError("calls_off")
            now = self.clock()
            for watch in state["watches"]:
                if watch["origin"] != "alert" and ids[0] in watch["session_ids"]:
                    if not watch["reason"]:
                        watch["reason"] = clean_reason
                    watch["asked"] = watch["asked"] or asked
                    if scheduled:
                        watch["scheduled"] = True
                    return {"status": "watching", "id": watch["id"]}
            if len(state["watches"]) >= MAX_WATCHES:
                raise ValueError("too_many")
            watch = _new_watch(ids, now, origin="tool", reason=clean_reason, asked=asked)
            if scheduled:
                watch["scheduled"] = True
            state["watches"].append(watch)
            return {"status": "watching", "id": watch["id"]}

    def mark_scheduled(self, session_id: Any) -> None:
        """A turn of ``session_id`` is a scheduled job's run: every watch on
        it says so, so its call runs its requests in a chat of its own. A
        gateway-owned run's ``local-…`` id doesn't show it; the turn's task id
        does (hermes-conduit issue 4376)."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return
        session_id = session_id.strip()
        with self._locked() as state:
            for watch in state["watches"]:
                if session_id in watch["session_ids"]:
                    watch["scheduled"] = True

    def add_alert(self, session_id: str | list[str], kind: str, reason: Any,
                  delay_s: int = ALERT_DELAY_S) -> str | None:
        """Hermes is waiting on the user's approval or answer in
        ``session_id`` (or a list of the ids one session goes by, the first
        the one the call opens): unless it's answered within ``delay_s``
        seconds (``cancel_alerts``), the waiter calls. The alert's id, or None
        when alerts are off (nothing is written then) or one is already
        waiting. An id that isn't a session key is left out, so the others
        still call."""
        if kind not in ALERT_KINDS:
            raise ValueError(f"unknown alert {kind}")
        named = session_id if isinstance(session_id, list) else [session_id]
        ids = _session_ids([value for value in named if isinstance(value, str) and _session_key(value.strip())])
        delay = _seconds(delay_s, "delay_s", MAX_HOLD_S)
        settings = self.settings()
        if not settings["enabled"] or not settings["alerts"]:
            return None
        with self._locked() as state:
            if not state["settings"]["enabled"] or not state["settings"]["alerts"]:
                return None
            # The same wait, whichever of its ids a replayed hook names.
            if any(watch["origin"] == "alert" and set(watch["session_ids"]) & set(ids)
                   and watch["pending"]["outcome"] == kind for watch in state["watches"]):
                return None
            if len(state["watches"]) >= MAX_WATCHES:
                return None
            now = self.clock()
            watch = _new_watch(ids, now, origin="alert", reason=_reason(reason), hold_until=now + delay)
            watch["pending"] = {"outcome": kind, "session_id": ids[0]}
            state["watches"].append(watch)
            return watch["id"]

    def cancel_alerts(self, session_id: Any, kind: str | None = None) -> int:
        """The user answered (or the turn moved on): ``session_id``'s waiting
        alerts, of ``kind`` or all, call no more. How many were removed."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return 0
        session_id = session_id.strip()

        def cancelled(watch: dict[str, Any]) -> bool:
            return (watch["origin"] == "alert" and session_id in watch["session_ids"]
                    and (kind is None or watch["pending"]["outcome"] == kind))

        if not any(cancelled(watch) for watch in self._load()["watches"]):
            return 0
        with self._locked() as state:
            kept = [watch for watch in state["watches"] if not cancelled(watch)]
            removed = len(state["watches"]) - len(kept)
            state["watches"] = kept
            return removed

    def alert_now(self, session_id: Any, kind: str, reason: Any, *, seed: str = "",
                  at_screen: bool = False) -> dict[str, Any] | None:
        """A failed turn with alerts on: the result ``fire`` would give for a
        watch on it (``call``, ``limited``, ``busy``), counted against the
        limits. None when alerts are off: nothing is written then. ``seed``
        (the turn) fixes the call's id, so a replayed hook is the same call
        to the relay, which rings it once, and gets the first hook's
        decision without counting again. ``at_screen``: the user follows the
        turn on a screen (calls.py), so it doesn't call (``limited``, reason
        ``screen``, not counted), and a replay that can't tell agrees."""
        ids = _session_ids([session_id])
        settings = self.settings()
        if not settings["enabled"] or not settings["alerts"]:
            return None
        with self._locked() as state:
            now = self.clock()
            watch = _new_watch(ids, now, origin="alert", reason=_reason(reason))
            def decide() -> dict[str, Any]:
                if at_screen:
                    return {"watch": watch, "outcome": kind, "status": "limited", "reason": "screen"}
                return _decide(state, watch, kind, now, self.place_blocked)

            if not seed:
                return decide()
            watch["id"] = hashlib.sha256("\0".join([kind, *ids, seed]).encode()).hexdigest()[:24]
            earlier = next((entry for entry in state["seeded"] if entry["id"] == watch["id"]), None)
            if earlier is not None:
                # Not held back by the gap the first call opened: that would
                # send the failure notification beside its ring.
                return {"watch": watch, "outcome": kind, "status": earlier["status"]}
            result = decide()
            state["seeded"] = [*state["seeded"], {"id": watch["id"], "status": result["status"], "at": now}][-MAX_SEEDED:]
            return result

    # --- What Hermes waits on -----------------------------------------------

    def note_waiting(self, session_id: str | list[str], kind: str, *, request_id: str = "",
                     questions: Any = None, description: Any = "", command: Any = "",
                     title: Any = "", room: Any = "", decision: Any = None, pushed: bool = False,
                     listed_only: bool = False) -> bool:
        """Hermes waits on the user in ``session_id`` (or the ids its session
        goes by, the chat titled ``title``): a question batch (``request_id``,
        the clarify loop's own decision id, and ``questions``) or an approval
        (``description`` and ``command``), in the group room ``room`` this
        Hermes hosts when it's a room member's turn (hermes-conduit#2064:
        Needs you opens the room). ``decision`` is a question's card as its
        push carried it, which the list hands Conduit so an open app can draw
        it (hermes-conduit#2556). Kept for Conduit's "Needs you"
        list always, and so a call about it can read and answer it with no
        chat open while alert calls are on: True only then (the wait is
        ``followed``). An approval whose notification may answer it
        (``pushed``: its sealed push carried the command, hermes-conduit
        issue 3548) keeps its command too, whatever the alert calls, and is
        True as well: its answer may come from outside the chat
        (``answer_pushed_approval``). ``listed_only`` keeps it for the list
        alone, whatever the alert calls: a question only the chat can answer.
        A newer wait of the same kind in the session replaces the older one."""
        if kind not in ALERT_KINDS:
            raise ValueError(f"unknown wait {kind}")
        named = session_id if isinstance(session_id, list) else [session_id]
        try:
            ids = _session_ids([value for value in named if isinstance(value, str) and _session_key(value.strip())])
        except ValueError:
            return False
        settings = self.settings()
        followed = bool(settings["enabled"] and settings["alerts"]) and not listed_only
        entry = _waiting_entry({
            "id": secrets.token_hex(12), "session_ids": ids, "kind": kind, "at": self.clock(),
            "followed": followed, "title": title, "room": room,
            "request_id": request_id, "questions": questions, "decision": decision,
            "description": description,
            "command": command if isinstance(command, str) else "",
            "command_sha": hashlib.sha256(command.encode("utf-8")).hexdigest() if isinstance(command, str) and command else "",
            "cut": isinstance(command, str) and len(command) > MAX_WAITING_COMMAND_CHARS,
            "pushed": bool(pushed) and kind == "approval", "listed_only": listed_only,
        }, self.clock())
        if entry is None:
            return False
        with self._locked() as state:
            entry["followed"] = bool(state["settings"]["enabled"] and state["settings"]["alerts"]) and not listed_only
            if not entry["followed"] and not entry.get("pushed"):
                # Only listed: nothing outside the chat ever answers it, so no
                # command is kept.
                entry.update(command="", command_sha="", cut=False)
            kept = [item for item in state["waiting"]
                    if not (item["kind"] == kind and set(item["session_ids"]) & set(ids))]
            state["waiting"] = _capped_waiting([*kept, entry])
            return entry["followed"] or bool(entry.get("pushed"))

    def forget_waiting(self, session_id: Any, kind: str | None = None) -> int:
        """The wait ended (answered anywhere, or the turn moved on): how many
        were dropped."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return 0
        session_id = session_id.strip()

        def ended(item: dict[str, Any]) -> bool:
            return session_id in item["session_ids"] and (kind is None or item["kind"] == kind)

        if not any(ended(item) for item in self._load()["waiting"]):
            return 0
        with self._locked() as state:
            kept = [item for item in state["waiting"] if not ended(item)]
            removed = len(state["waiting"]) - len(kept)
            state["waiting"] = kept
            return removed

    def keep_waiting_card(self, request_id: Any, decision: Any) -> bool:
        """The relay holds the question ``request_id`` and takes answers for
        it: its wait now carries the card (``decision``, as the push carried
        it) for the Needs you list to hand Conduit. True when it was kept."""
        if not isinstance(request_id, str) or not request_id or not self.path.exists():
            return False
        card = _waiting_decision(decision, request_id)
        if card is None:
            return False
        with self._locked() as state:
            kept = False
            for item in state["waiting"]:
                if item["kind"] == "question" and item["request_id"] == request_id:
                    item["decision"] = card
                    kept = True
            return kept

    def forget_waiting_card(self, request_id: Any) -> bool:
        """The question ``request_id`` can no longer be answered on its card
        (the relay released it, or never showed it), though Hermes may still
        wait on its own prompt: the wait stays listed, without the card, so
        Conduit draws none that would refuse the answer. True when one was
        dropped."""
        if not isinstance(request_id, str) or not request_id or not self.path.exists():
            return False

        def carried(item: dict[str, Any]) -> bool:
            return item["kind"] == "question" and item["request_id"] == request_id and "decision" in item

        if not any(carried(item) for item in self._load()["waiting"]):
            return False
        with self._locked() as state:
            dropped = False
            for item in state["waiting"]:
                if carried(item):
                    del item["decision"]
                    dropped = True
            return dropped

    def waiting_for(self, session_id: Any) -> dict[str, Any] | None:
        """What Hermes waits on in ``session_id``, as a call reads it: the
        newest wait, with its questions numbered and the ones answered from a
        call marked. None when nothing waits."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return None
        session_id = session_id.strip()
        now = self.clock()
        found = [item for item in self._load()["waiting"] if _calls_wait(item, now) and session_id in item["session_ids"]]
        return _public_waiting(max(found, key=lambda item: item["at"])) if found else None

    def waiting_list(self, *, max_age: dict[str, float] | None = None) -> list[dict[str, Any]]:
        """Every chat Hermes waits on the user in, newest first, for
        Conduit's "Needs you" list: each wait's kind, the ids its chat goes
        by, the chat's title, a line saying what it waits on and when it
        began. A wait older than ``max_age`` for its kind (Hermes gives up
        on it then) is left out, a workstream's chat's included. Never
        answers anything."""
        if not self.path.exists():
            return []
        now = self.clock()
        ages = max_age or {}
        out = []
        for item in self._load()["waiting"]:
            limit = ages.get(item["kind"])
            if limit is not None and now - item["at"] >= limit:
                continue
            out.append(_listed_waiting(item))
        return sorted(out, key=lambda entry: entry["at"], reverse=True)

    def answer_waiting(self, session_id: Any, *, answer: Any = None, choice: Any = None,
                       question: Any = None, reason: Any = None) -> dict[str, Any]:
        """The user's spoken answer, from a call, to what Hermes waits on in
        ``session_id``. A question takes ``answer`` (a choice's number or
        label, "the recommended one", or their own words) for ``question``
        (its number in the batch; the first unanswered one by default); one
        is left blank by "skip", as its card's Skip leaves it. An
        approval takes ``choice`` (once or deny) and, for a deny, ``reason``.
        The agent's process passes it on (``take_answers``,
        ``take_approval``): ``{"status": "answered", ...}`` says it's on
        its way, with the batch's next question to ask, if any. An
        approval's answer also carries ``answer_id``: whether Hermes took it
        is ``approval_delivery``'s to say."""
        if not isinstance(session_id, str) or not _session_key(session_id.strip()):
            raise ValueError("session_id must be a session id")
        session_id = session_id.strip()
        with self._locked() as state:
            now = self.clock()
            found = [item for item in state["waiting"] if _calls_wait(item, now) and session_id in item["session_ids"]]
            if not found:
                return {"status": "not_waiting", "message": "Hermes isn't waiting on the user in that chat any more."}
            item = max(found, key=lambda entry: entry["at"])
            if item["kind"] == "approval":
                picked = choice.strip().lower() if isinstance(choice, str) else ""
                if picked not in APPROVAL_CHOICES:
                    raise ValueError("choice must be once or deny")
                if picked == "once" and item["cut"]:
                    return {"status": "refused",
                            "message": "The command is too long to read out whole, so it can only be denied here. "
                                       "The user can approve it in Conduit."}
                if picked == "once" and not item["command"]:
                    # Never approve what wasn't shown (as the Watch's job cards).
                    return {"status": "refused",
                            "message": "Hermes didn't say which command it wants to run, so it can only be denied "
                                       "here. The user can approve it in Conduit."}
                return self._answer_approval(state, item, picked, reason)
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("answer must be the user's answer")
            open_numbers = [index for index, entry in enumerate(item["questions"]) if entry["answer"] is None]
            if not open_numbers:
                return {"status": "answered", "message": "Every question is answered already."}
            if question is None:
                index = open_numbers[0]
            elif isinstance(question, int) and not isinstance(question, bool) and 1 <= question <= len(item["questions"]):
                index = question - 1
            else:
                raise ValueError(f"question must be a number from 1 to {len(item['questions'])}")
            entry = item["questions"][index]
            if entry["answer"] is not None:
                return {"status": "answered", "message": f"Question {index + 1} is answered already."}
            result: dict[str, Any] = {"status": "answered", "question": index + 1}
            # A choice named whole ("Pass") is picked; other words that
            # leave it blank do, even with a choice's name in them ("leave
            # it blank" beside a choice called Blank).
            if is_skip(answer) and not names_one_choice(answer, entry["choices"]):
                # Blank, as the card's Skip sends it: Hermes reads it as skipped.
                entry["answer"] = ""
                result.update(answer=SKIPPED_ANSWER, skipped=True)
            else:
                value, labels = map_answer(answer[:MAX_WAITING_ANSWER_CHARS], entry["choices"], entry["multi_select"])
                entry["answer"] = value
                result["answer"] = ", ".join(labels) if labels else value
            following = next((number for number in open_numbers if number != index), None)
            if following is not None:
                result["next"] = _public_question(item["questions"][following], following)
            return result

    def _answer_approval(self, state: dict[str, Any], item: dict[str, Any], picked: str,
                         reason: Any) -> dict[str, Any]:
        """Records ``picked`` on the approval ``item`` for the agent's process
        to pass on (``take_approval``); one answered already keeps its first
        answer. Call with the store locked."""
        if item["choice"] is not None:
            return {"status": "answered", "choice": item["choice"], "answer_id": item["answer_id"]}
        item["choice"] = picked
        item["reason"] = _waiting_text(reason, MAX_WAITING_ANSWER_CHARS) if picked == "deny" else ""
        item["answer_id"] = secrets.token_hex(12)
        state["delivered"] = [*state["delivered"],
                              {"id": item["answer_id"], "state": "sent", "at": self.clock()}][-MAX_DELIVERED:]
        return {"status": "answered", "choice": picked, "answer_id": item["answer_id"]}

    def answer_pushed_approval(self, session_id: Any, *, choice: Any, command_sha: Any) -> dict[str, Any]:
        """Approve or Deny on an approval's notification (hermes-conduit
        issue 3548): ``choice`` (once or deny) for the approval waiting in
        ``session_id`` whose command is the one the notification showed,
        named by ``command_sha``. Approving needs that sha and the wait's own
        command (never approve what wasn't shown); denying needs neither,
        but a sha that names another command refuses either way, since the
        notification was about that one. The agent's process passes it on,
        as a call's (``approval_delivery`` says whether Hermes took it)."""
        if not isinstance(session_id, str) or not _session_key(session_id.strip()):
            raise ValueError("session_id must be a session id")
        picked = choice.strip().lower() if isinstance(choice, str) else ""
        if picked not in APPROVAL_CHOICES:
            raise ValueError("choice must be once or deny")
        sha = command_sha.strip().lower() if isinstance(command_sha, str) else ""
        if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("command_sha must be a sha256")
        session_id = session_id.strip()
        with self._locked() as state:
            now = self.clock()
            found = [item for item in state["waiting"]
                     if item["kind"] == "approval" and item.get("pushed") and session_id in item["session_ids"]
                     and now - item["at"] < FOLLOWED_TTL_S]
            if not found:
                return {"status": "not_waiting", "message": "Hermes isn't waiting on an approval in that chat any more."}
            item = max(found, key=lambda entry: entry["at"])
            if sha and sha != item["command_sha"]:
                return {"status": "changed", "message": "Hermes is waiting on another command in that chat now."}
            if picked == "once" and (not sha or not item["command"] or item["cut"]):
                return {"status": "refused",
                        "message": "Only a command the notification showed can be approved from it."}
            return self._answer_approval(state, item, picked, None)

    def answer_in_writing(self, session_id: Any, words: Any, *, asked_before: float | None = None) -> bool:
        """The user's written answer, from outside the chat (the Bot Chat
        passing it on, a workstream's card in Conduit), to the question batch
        Hermes waits on in ``session_id``: every question still open takes
        the words as written, as a reply typed on the card would, whether
        or not a call follows the wait. True when the batch is answered now,
        for the clarify loop to take (``take_answers``); False when no
        question waits there (an approval, or nothing), only one asked
        after ``asked_before`` (when the user wrote the words), or one only
        listed, whose answer nothing would take: the words then go into the
        chat's turn."""
        if not isinstance(session_id, str) or not session_id.strip() or not isinstance(words, str) \
                or not words.strip() or not self.path.exists():
            return False
        session_id = session_id.strip()
        text = words.strip()[:MAX_WAITING_ANSWER_CHARS]
        with self._locked() as state:
            found = [item for item in state["waiting"] if session_id in item["session_ids"]]
            if not found:
                return False
            # The newest wait is what the chat waits on: a question left from
            # before a restart doesn't take words meant for a newer approval.
            item = max(found, key=lambda entry: entry["at"])
            if item["kind"] != "question" or not item["questions"] or item.get("listed_only") \
                    or (asked_before is not None and item["at"] >= asked_before):
                return False
            filled = False
            for entry in item["questions"]:
                if entry["answer"] is None:
                    entry["answer"] = text
                    filled = True
            # Already answered, and not taken yet: these words aren't its answer.
            return filled

    def answer_card(self, request_id: Any, question_id: Any, answer: Any, *,
                    max_age: float | None = None) -> dict[str, Any]:
        """The user's answer, tapped on the card Conduit drew from a question's
        Needs you row (its ``decision``), to question ``question_id`` of the
        clarify loop's batch ``request_id``: on a computer, which no
        notification's relay card reaches (hermes-conduit issue 3626). A
        choice is taken as tapped (several, for a question that takes several),
        words as written, and None or blank leaves it blank, as the card's
        Skip. Whether or not a call follows the wait; the loop takes the batch
        once every question has its answer (``take_answers``).
        ``{"status": "answered", "remaining": [...]}`` lists the questions
        still open; ``not_waiting`` once the wait is gone (answered elsewhere,
        or it ran out) or older than ``max_age`` (Hermes gave up on it, as
        waiting_list leaves it out), so a card drawn before then refuses the
        answer nobody would take."""
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id must be the question's id")
        if not isinstance(question_id, str) or not question_id.strip():
            raise ValueError("question_id must be one of its questions")
        if answer is not None and not isinstance(answer, str) and not (
                isinstance(answer, list) and all(isinstance(item, str) for item in answer)):
            raise ValueError("answer must be words, the choices picked, or null to leave it blank")
        if not self.path.exists():
            return {"status": "not_waiting"}
        with self._locked() as state:
            item = next((entry for entry in state["waiting"]
                         if entry["kind"] == "question" and entry["request_id"] == request_id), None)
            if item is None or (max_age is not None and self.clock() - item["at"] >= max_age):
                return {"status": "not_waiting"}
            entry = next((question for question in item["questions"] if question["qid"] == question_id), None)
            if entry is None:
                raise ValueError("question_id must be one of its questions")

            def remaining() -> list[str]:
                return [question["qid"] for question in item["questions"] if question["answer"] is None]

            if entry["answer"] is not None:
                return {"status": "already_answered", "remaining": remaining()}
            picked = [answer] if isinstance(answer, str) else list(answer or [])
            picked = [" ".join(text.split()) for text in picked if text.strip()]

            shown = _card_choices(item, entry)
            # The card's choices stand in the store's places: the push keeps the first 8 in order and drops
            # none of them (a duplicate label or a blank one would shift the rest, so a shorter card maps
            # nothing by place), and every label of it that names a stored choice names the one in its place.
            aligned = len(shown) == min(CARD_MAX_CHOICES, len(entry["choices"])) and all(
                index == next((at for at, choice in enumerate(entry["choices"]) if label in _card_labels(choice)), index)
                for index, label in enumerate(shown))

            def stored(text: str) -> str | None:
                # The choice as Hermes offered it, from the label the card showed: whitespace collapsed
                # and cut to 80, by this plugin or by the relay (events.card_choice_labels).
                hit = next((choice for choice in entry["choices"] if text in _card_labels(choice)), None)
                if hit is not None or not aligned:
                    return hit
                # A label the card drew otherwise (a MEDIA tag read as its file, a tab kept as a space
                # where the store dropped it): the kept card's choice in the same place.
                return next((entry["choices"][index] for index, label in enumerate(shown)
                             if text in _card_labels(label)), None)

            labels = [stored(text) for text in picked]
            if not picked:
                value = ""
            elif all(label is not None for label in labels):
                kept = list(dict.fromkeys(label for label in labels if label is not None))
                value = json.dumps(kept, ensure_ascii=False) if entry["multi_select"] else ", ".join(kept)
            else:
                # The user's own words.
                value = ", ".join(picked)[:MAX_WAITING_ANSWER_CHARS]
            entry["answer"] = value
            return {"status": "answered", "remaining": remaining()}

    def answers_ready(self, request_id: Any) -> bool:
        """Whether a call has answered every question of the clarify loop's
        batch ``request_id``. Reads only.

        A parked question asks every second for up to an hour (#563), so a
        "not yet" is remembered against the file as it was: until the file
        changes, the answer can't have come (only expiry happens without a
        write, and that can't complete a batch)."""
        if not isinstance(request_id, str) or not request_id:
            return False
        signature = _settled_signature(self.path)
        key = (str(self.path), request_id)
        if signature is None and not self.path.exists():
            return False
        if signature is not None:
            with _not_ready_lock:
                if _not_ready.get(key) == signature:
                    return False
        try:
            # Read as a write does: a read that failed (too many open files,
            # a brief I/O error) says nothing about the file, so it isn't
            # remembered, and the next ask reads again.
            state = self._load(for_write=True)
            read = True
        except OSError:
            state, read = self._load(), False
        ready = any(_complete(item, request_id) for item in state["waiting"])
        if not ready and read and signature is not None:
            # Each parked question asks from its own thread.
            with _not_ready_lock:
                if len(_not_ready) >= NOT_READY_KEPT:
                    _not_ready.pop(next(iter(_not_ready)), None)
                _not_ready[key] = signature
        return ready

    def take_answers(self, request_id: Any) -> dict[str, str] | None:
        """The clarify loop's question batch ``request_id``, once every
        question has an answer from a call: ``{qid: answer}``, taken."""
        if not self.answers_ready(request_id):
            return None

        def complete(item: dict[str, Any]) -> bool:
            return _complete(item, request_id)

        with self._locked() as state:
            item = next((entry for entry in state["waiting"] if complete(entry)), None)
            if item is None:
                return None
            state["waiting"] = [entry for entry in state["waiting"] if entry is not item]
            return {entry["qid"]: entry["answer"] for entry in item["questions"]}

    def take_approval(self, session_id: Any, *, keep: bool = False) -> dict[str, Any] | None:
        """An approval in ``session_id`` answered from a call: its
        ``choice``, ``reason``, ``command_sha`` and ``answer_id``, taken
        (with ``keep``, kept and claimed: the agent's process is passing it
        on, and settles it with ``settle_approval``). None while unanswered
        or gone."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return None
        session_id = session_id.strip()

        def answered(item: dict[str, Any]) -> bool:
            return item["kind"] == "approval" and session_id in item["session_ids"] and item["choice"] is not None

        if not any(answered(item) for item in self._load()["waiting"]):
            return None
        with self._locked() as state:
            item = next((entry for entry in state["waiting"] if answered(entry)), None)
            if item is None:
                return None
            if not keep:
                state["waiting"] = [entry for entry in state["waiting"] if entry is not item]
            else:
                for delivery in state["delivered"]:
                    if delivery["id"] == item["answer_id"] and delivery["state"] == "sent":
                        delivery["state"] = "claimed"
            return {"choice": item["choice"], "reason": item["reason"], "command_sha": item["command_sha"],
                    "answer_id": item["answer_id"]}

    def settle_approval(self, answer_id: Any, resolved: bool) -> None:
        """The agent's process passed a call's approval answer to Hermes
        (``resolved``) or found no pending request it was for: the call
        hears which (``approval_delivery``), and the answer is taken."""
        if not isinstance(answer_id, str) or not answer_id:
            return
        with self._locked() as state:
            state["waiting"] = [entry for entry in state["waiting"]
                                if not (entry["kind"] == "approval" and entry["answer_id"] == answer_id)]
            for delivery in state["delivered"]:
                if delivery["id"] == answer_id:
                    delivery["state"] = "resolved" if resolved else "missed"

    def approval_delivery(self, answer_id: Any, *, wait_s: float = APPROVAL_DELIVERY_WAIT_S, poll_s: float = 0.2,
                          sleep: Callable[[float], None] = time.sleep) -> str:
        """How a call's approval answer (``answer_waiting``'s ``answer_id``)
        fared, waiting up to ``wait_s`` to hear: resolved, missed, or
        withdrawn. One nothing picked up in time is taken back, so it can't
        land after the call said it didn't; one being passed on that still
        isn't settled stays claimed. Only resolved means Hermes took it."""
        if not isinstance(answer_id, str) or not answer_id:
            return "missed"
        deadline = time.monotonic() + wait_s
        while True:
            fared = self.approval_fared(answer_id)
            if fared is not None:
                return fared
            if time.monotonic() >= deadline:
                return self._withdraw(answer_id, "withdrawn")
            sleep(poll_s)

    def approval_fared(self, answer_id: Any) -> str | None:
        """``approval_delivery`` without the wait: how the answer fared, or
        None while it's still on its way."""
        if not isinstance(answer_id, str) or not answer_id:
            return "missed"
        fared, kept = self._delivery(answer_id)
        if fared in ("resolved", "missed", "withdrawn"):
            return fared
        if fared == "sent" and not kept:
            # Answered on its card (or timed out) before anything took it.
            return self._withdraw(answer_id, "missed")
        if fared is None and not kept:
            # Its record is gone (a burst of answers outlived it): how it
            # fared can't be told.
            return "claimed"
        return None

    def _delivery(self, answer_id: str) -> tuple[str | None, bool]:
        """An answer's delivery state, and whether its wait still holds it:
        one read."""
        if not self.path.exists():
            return None, False
        state = self._load()
        return (next((entry["state"] for entry in state["delivered"] if entry["id"] == answer_id), None),
                any(entry["kind"] == "approval" and entry["answer_id"] == answer_id for entry in state["waiting"]))

    def _withdraw(self, answer_id: str, fared: str) -> str:
        """Takes back an answer nothing has claimed: ``fared`` it is. One
        claimed or settled meanwhile keeps its own state."""
        with self._locked() as state:
            delivery = next((entry for entry in state["delivered"] if entry["id"] == answer_id), None)
            if delivery is not None and delivery["state"] != "sent":
                return delivery["state"]
            if delivery is not None:
                delivery["state"] = fared
            for entry in state["waiting"]:
                if entry["kind"] == "approval" and entry["answer_id"] == answer_id:
                    # Still waiting: the user can answer it again.
                    entry.update(choice=None, reason="", answer_id="")
            return fared

    def has_waiting(self, session_id: Any, kind: str) -> bool:
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return False
        # Waits answered from outside the chat only: an approval's follower,
        # started with alert calls on, ends once they're off even as
        # unfollowed ones arrive, unless their notification may answer them.
        now = self.clock()
        return any(_answered_outside(item, now) and item["kind"] == kind and session_id.strip() in item["session_ids"]
                   for item in self._load()["waiting"])

    # --- Presence -----------------------------------------------------------

    def set_presence(self, hold_s: Any) -> dict[str, Any]:
        """The user is in a Live Voice call for ``hold_s`` more seconds
        (Conduit renews it during the call), or not (0, at hang-up): nothing
        rings meanwhile."""
        return self.set_presence_settling(hold_s)[0]

    def set_presence_settling(self, hold_s: Any, device: Any = None,
                              call_id: Any = None) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """``set_presence``, and the relay's handle for the ring a computer
        just answered, taken out in the same lock (so one answer settles a
        ring once). The handle comes back only for ``device`` ``computer``
        with ``hold_s`` above 0, for the ring ``call_id`` names, when it's
        under RING_ANSWER_WINDOW_S old and was still ringing or answered
        before this call (a declined or missed ring never settles). It is
        never part of the answer, which goes out over HTTP."""
        hold = _seconds(hold_s, "hold_s", MAX_HOLD_S)
        if not hold and not self.path.exists():
            return {"status": "away"}, None
        handle = None
        with self._locked() as state:
            state["presence_until"] = self.clock() + hold if hold else 0.0
            if hold:
                now = self.clock()
                if device == "computer" and isinstance(call_id, str):
                    named = next((ring for ring in state["rings"] if ring["id"] == call_id), None)
                    if named is not None and named["state"] in ("declined", "missed"):
                        # The flip below turns this ring answered: a second
                        # PUT must not find it settleable, so the handle goes.
                        state["ring_handles"].pop(call_id, None)
                    elif (named is not None and now - named["at"] < RING_ANSWER_WINDOW_S
                            and named["state"] in ("ringing", "answered")):
                        handle = state["ring_handles"].pop(call_id, None)
                # A call starting on any device answers the rings of the last
                # RING_ANSWER_WINDOW_S (below): a computer still ringing stops,
                # and a decline or miss another device reported (or reports
                # later) for one of them isn't heard, since the user took it.
                recent = [ring for ring in state["rings"] if now - ring["at"] < RING_ANSWER_WINDOW_S]
                # The rings still ringing, and the newest one even if a device
                # declined it (the iPhone answered what the computer declined);
                # an older declined one stays declined: the user turned that
                # call down and took a later one.
                # Newest of them all, answered ones included: a renewal once
                # the newer ring was answered leaves the older decline alone.
                answered = {ring["id"] for ring in recent if ring["state"] == "ringing"}
                newest = max(recent, key=lambda ring: ring["at"]) if recent else None
                if newest is not None and newest["state"] != "answered":
                    answered.add(newest["id"])
                for ring in state["rings"]:
                    if ring["id"] in answered:
                        ring["state"], ring["changed"] = "answered", now
                if answered:
                    state["outcomes"] = [entry for entry in state["outcomes"] if entry["id"] not in answered]
            return {"status": "present" if hold else "away"}, handle

    def in_call(self) -> bool:
        """Whether the user is talking to Hermes right now (a call's presence,
        or a watch Conduit holds through the call it was asked for in), so a
        call would not ring (``_decide``'s "busy")."""
        state = self._load()
        now = self.clock()
        return state["presence_until"] > now or _in_call(state, now)

    def hold(self, watch_id: Any, hold_s: Any) -> dict[str, Any]:
        """Renews a watch's hold for ``hold_s`` seconds while the call goes
        on, or releases it with 0 at hang-up. Releasing a watch whose job
        ended during the hold answers ``{"status": "ended", "outcome"}`` and
        consumes it: the caller tells the user itself. Otherwise
        ``{"status": "watching"}``, or ``{"status": "gone"}`` for a watch that
        no longer exists (fired, removed or expired)."""
        hold = _seconds(hold_s, "hold_s", MAX_HOLD_S)
        if not isinstance(watch_id, str) or not watch_id or not self.path.exists():
            return {"status": "gone"}
        with self._locked() as state:
            now = self.clock()
            index = next((i for i, watch in enumerate(state["watches"]) if watch["id"] == watch_id), None)
            if index is None:
                return {"status": "gone"}
            watch = state["watches"][index]
            if hold:
                watch["hold_until"] = now + hold
                return {"status": "watching"}
            if watch["pending"] is not None:
                state["watches"].pop(index)
                return {"status": "ended", "outcome": watch["pending"]["outcome"]}
            watch["hold_until"] = 0.0
            return {"status": "watching"}

    def remove_watch(self, watch_id: Any) -> bool:
        if not isinstance(watch_id, str) or not watch_id:
            return False
        if not self.path.exists():
            return False
        with self._locked() as state:
            kept = [watch for watch in state["watches"] if watch["id"] != watch_id]
            removed = len(kept) != len(state["watches"])
            state["watches"] = kept
            return removed

    # --- Outcomes -----------------------------------------------------------

    def record_outcome(self, call_id: Any, session_ids: Any, outcome: Any, *, kind: Any = None, title: Any = "",
                       reason: Any = "", age_s: Any = 0) -> dict[str, Any]:
        """The user declined call ``call_id`` or didn't answer it, ``age_s``
        seconds ago (on the phone's clock, so the host's never matters):
        kept until the next turn of one of ``session_ids`` takes it. A
        retried report keeps the first. ``{"status": "recorded"}``; raises
        ValueError for anything malformed."""
        return self._record_outcome(call_id, session_ids, outcome, kind=kind, title=title,
                                    reason=reason, age_s=age_s)[0]

    def record_outcome_settling(self, call_id: Any, session_ids: Any, outcome: Any, *, kind: Any = None,
                                title: Any = "", reason: Any = "", age_s: Any = 0
                                ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """``record_outcome``, and the relay handle for a still-ringing ring
        of that call whose decline should settle it, taken out in the same
        lock so it settles once. An answered ring is never settled, nor a
        missed one: the iPhone reports a miss once it has stopped ringing,
        and iOS kills Conduit over a stop push that finds no call there
        (hermes-conduit issue 5499)."""
        return self._record_outcome(call_id, session_ids, outcome, kind=kind, title=title,
                                    reason=reason, age_s=age_s, take_handle=True)

    def _record_outcome(self, call_id: Any, session_ids: Any, outcome: Any, *, kind: Any = None, title: Any = "",
                        reason: Any = "", age_s: Any = 0, take_handle: bool = False
                        ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        if not isinstance(call_id, str) or not _WATCH_ID.fullmatch(call_id):
            raise ValueError("call_id must be the call's id")
        ids = _session_ids(session_ids)
        if outcome not in CALL_OUTCOMES:
            raise ValueError("outcome must be declined or missed")
        # Below the TTL: one exactly a day old would be dropped unheard.
        age = _seconds(age_s, "age_s", OUTCOME_TTL_S - 1)
        handle = None
        with self._locked() as state:
            ring = next((entry for entry in state["rings"] if entry["id"] == call_id), None)
            # Answered on another device (a computer, or the iPhone after the
            # computer declined): the user took the call, so Hermes hears no
            # decline or miss for it.
            if ring is not None and ring["state"] == "answered":
                return {"status": "recorded"}, None
            now = self.clock()
            if (take_handle and outcome == "declined" and ring is not None and ring["state"] == "ringing"
                    and now - ring["at"] < RING_ANSWER_WINDOW_S):
                handle = state["ring_handles"].pop(call_id, None)
            self._settle_rings(state, outcome, call_id)
            known = {entry["id"] for entry in state["outcomes"]} | {entry["id"] for entry in state["told"]}
            if call_id not in known:
                state["outcomes"] = [*state["outcomes"], {
                    "id": call_id,
                    "session_ids": ids,
                    "outcome": outcome,
                    # A kind a newer Conduit knows reads as none.
                    "kind": kind if kind in CALL_KINDS else None,
                    "title": _title(title),
                    "reason": _reason(reason),
                    "at": now - age,
                }][-MAX_OUTCOMES:]
            return {"status": "recorded"}, handle

    def take_outcomes(self, session_id: Any) -> list[dict[str, Any]]:
        """The outcomes waiting for a turn of ``session_id``, oldest first:
        taken, so the next turn doesn't hear them again, nor a late retry of
        their report."""
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return []
        session_id = session_id.strip()
        # Every turn asks: only one with something to take writes.
        if not any(session_id in entry["session_ids"] for entry in self._load()["outcomes"]):
            return []
        with self._locked() as state:
            taken = sorted((entry for entry in state["outcomes"] if session_id in entry["session_ids"]),
                           key=lambda entry: entry["at"])
            state["outcomes"] = [entry for entry in state["outcomes"] if session_id not in entry["session_ids"]]
            now = self.clock()
            state["told"] = [*state["told"], *({"id": entry["id"], "at": now} for entry in taken)][-MAX_TOLD:]
            return taken

    def watch_count(self) -> int:
        now = self.clock()
        return sum(1 for watch in self._load()["watches"] if watch["expires_at"] > now)

    # --- Firing -------------------------------------------------------------

    def fire(self, session_id: Any, outcome: str) -> dict[str, Any] | None:
        """A turn of ``session_id`` ended with ``outcome``.

        None when no watch covers the session (its waiting alerts are
        dropped: the turn no longer waits on the user). A held watch keeps the first
        outcome and answers ``held`` (with ``until``): the call waits for the
        hold to end. An interrupted turn isn't kept while held: the call
        interrupts a job to put a correction into it, and the job goes on in
        a new turn (a job the user stops in the call has its watch removed).
        Otherwise the watch is consumed and the result says what
        to do: ``call`` (counted against the limits), ``limited`` (with
        ``reason`` gap, hour or day), ``busy`` (the user is in a Live Voice
        call) or ``off`` (calls, or this kind of call, were turned off after
        the watch was registered).
        """
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome}")
        if not isinstance(session_id, str) or not session_id.strip() or not self.path.exists():
            return None
        session_id = session_id.strip()
        with self._locked() as state:
            now = self.clock()
            settings = state["settings"]
            if settings["enabled"]:
                ends = [end for end in state["ends"] if end["session_id"] != session_id]
                ends.append({"session_id": session_id, "outcome": outcome, "at": now})
                state["ends"] = ends[-MAX_RECENT_ENDS:]
            # The turn moved on: nothing it waited on calls any more.
            state["watches"] = [watch for watch in state["watches"]
                                if not (watch["origin"] == "alert" and session_id in watch["session_ids"])]
            index = next((i for i, watch in enumerate(state["watches"]) if session_id in watch["session_ids"]), None)
            if index is None:
                return None
            watch = state["watches"][index]
            if watch["hold_until"] > now:
                if watch["pending"] is None and outcome != "stopped":
                    watch["pending"] = {"outcome": outcome, "session_id": session_id}
                pending = watch["pending"]
                return {"watch": dict(watch), "outcome": pending["outcome"] if pending else None, "status": "held",
                        "until": watch["hold_until"]}
            state["watches"].pop(index)
            return _decide(state, watch, outcome, now, self.place_blocked)

    def fire_due(self) -> list[dict[str, Any]]:
        """Watches whose job ended while held and whose hold has run out
        (the call's phone went away without releasing them), and alerts left
        unanswered: consumed, each with the result ``fire`` would give, plus
        the ``session_id`` that ended."""
        if not self.path.exists():
            return []
        with self._locked() as state:
            now = self.clock()
            due = [watch for watch in state["watches"] if watch["pending"] is not None and watch["hold_until"] <= now]
            if not due:
                return []
            due_ids = {watch["id"] for watch in due}
            state["watches"] = [watch for watch in state["watches"] if watch["id"] not in due_ids]
            return [{**_decide(state, watch, watch["pending"]["outcome"], now, self.place_blocked),
                     "session_id": watch["pending"]["session_id"]} for watch in due]

    def add_ring(self, call: Any, *, name: Any = "", title: Any = "", body: Any = "", handle: Any = None,
                 relay_url: Any = None) -> None:
        """Keeps a call that just went out, so Conduit on a computer rings for
        it too. A resend of the same call keeps the first entry. ``handle`` is
        the relay's ``{id, token}`` for the ring: only a well-formed one is
        kept, beside the rings and never in them (``set_presence_settling``
        hands it out once). ``relay_url`` is the pairing's relay the answer
        came from, kept with the handle (never taken from the relay's answer)."""
        if not isinstance(call, dict) or not _WATCH_ID.match(str(call.get("id") or "")):
            return
        entry = {
            "id": str(call["id"]),
            "kind": call.get("kind") if call.get("kind") in RING_KINDS else None,
            "title": _title(call.get("title")),
            "reason": _reason(call.get("reason")),
            "session_ids": _ring_sessions(call.get("session_ids")),
            "name": _clip(name, 64),
            "heading": _clip(title, 120),
            "body": _clip(body, 500),
            **({"scheduled": True} if call.get("scheduled") is True else {}),
        }
        with self._locked() as state:
            # A replay of the same call (a failure hook seeded to its id) keeps
            # the first: a computer asking since then doesn't ring again.
            if any(ring["id"] == entry["id"] for ring in state["rings"]):
                return
            entry["at"] = entry["changed"] = self.clock()
            entry["state"] = "ringing"
            state["rings"] = [*state["rings"], entry]
            state["rings"] = state["rings"][-MAX_RINGS:]
            if isinstance(handle, dict):
                handle = {key: value for key, value in handle.items() if key != "relay_url"}
                if isinstance(relay_url, str):
                    handle["relay_url"] = relay_url
            kept = _ring_handle(handle, entry["at"], entry["at"])
            if kept is not None:
                state["ring_handles"][entry["id"]] = kept
                state["ring_handles"] = _capped_handles(state["ring_handles"])

    def note_computer(self) -> None:
        """Conduit on a computer asked for rings: with no iPhone paired, calls
        ring it while it keeps asking."""
        at = self._load()["computer_at"]
        if at and self.clock() - at < COMPUTER_NOTE_EVERY_S:
            return
        with self._locked() as state:
            state["computer_at"] = self.clock()

    def computer_listens(self) -> bool:
        """Whether a computer asked for rings in the last COMPUTER_LISTENS_S."""
        at = self._load()["computer_at"]
        # 0 is never: a clock near the epoch mustn't read it as lately.
        return bool(at) and self.clock() - at < COMPUTER_LISTENS_S

    def computer_known(self) -> bool:
        """Whether a computer asked for rings in the last COMPUTER_KNOWN_S."""
        at = self._load()["computer_at"]
        return bool(at) and self.clock() - at < COMPUTER_KNOWN_S

    def rings(self, after: Any = None) -> dict[str, Any]:
        """The calls of the last RING_TTL_S seconds that went out or settled
        after ``after`` (the ``now`` an earlier answer gave), oldest first:
        each with its ``state`` (RING_STATES), so a computer still ringing
        for one answered on the iPhone stops."""
        since = float(after) if isinstance(after, (int, float)) and not isinstance(after, bool) else None
        # Read before the clock: a ring kept in between is in this answer,
        # or newer than its ``now`` and in the next one.
        kept = self._load()["rings"]
        now = self.clock()
        rings = [dict(ring) for ring in kept if since is None or ring["changed"] > since]
        return {"rings": rings, "now": now}

    def pending_ring(self, call_id: str) -> dict[str, Any] | None:
        state = self._load()
        if any(r['id'] == call_id and r['state'] == 'ringing' for r in state['rings']):
            return state['ring_handles'].get(call_id)
        return None

    def followed_rings(self) -> list[str]:
        """The calls still ringing, under RING_ANSWER_WINDOW_S old, whose
        relay handle names a relay: the ones worth asking the relay about."""
        state = self._load()
        now = self.clock()
        handles = state['ring_handles']
        return [ring['id'] for ring in state['rings']
                if ring['state'] == 'ringing' and now - ring['at'] < RING_ANSWER_WINDOW_S
                and (handles.get(ring['id']) or {}).get('relay_url')]

    def remote_stop(self, call_id: str, ring_id: str, outcome: str) -> None:
        if outcome not in ('answered', 'declined'):
            return
        with self._locked() as state:
            if state['ring_handles'].get(call_id, {}).get('id') == ring_id:
                self._settle_rings(state, outcome, call_id)
                state['ring_handles'].pop(call_id, None)

    def _settle_rings(self, state: dict[str, Any], outcome: str, call_id: str | None = None) -> None:
        """Settles the rings still ringing (only ``call_id``'s, when named)."""
        now = self.clock()
        for ring in state["rings"]:
            if ring["state"] == "ringing" and (call_id is None or ring["id"] == call_id):
                ring["state"] = outcome
                ring["changed"] = now

    def next_due(self) -> float | None:
        """When the earliest hold over an ended job runs out, if any."""
        holds = [watch["hold_until"] for watch in self._load()["watches"] if watch["pending"] is not None]
        return min(holds) if holds else None

    # --- Storage ------------------------------------------------------------

    def _load(self, *, for_write: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            raw = None
        except OSError:
            # Unreadable for now (not missing, not corrupt): a write would
            # replace the watches it couldn't read, so it fails instead.
            if for_write:
                raise
            raw = None
        return _normalized(raw, self.clock())

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        """Load, let the caller change, then save: all under the file lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with _thread_lock, open(lock_path, "a+b") as handle, _exclusive(handle):
            state = self._load(for_write=True)
            before = _encoded(state)
            yield state
            # Most turn ends change nothing: no write then.
            after = _encoded(state)
            if after != before or not self.path.exists():
                self._save(after)

    def _save(self, encoded: str) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        # Private from the first byte: it holds job titles and session ids.
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        temporary.chmod(0o600)
        temporary.replace(self.path)
        self.path.chmod(0o600)


def _encoded(state: dict[str, Any]) -> str:
    return json.dumps(state, separators=(",", ":")) + "\n"


def _new_watch(ids: list[str], now: float, *, title: str = "", origin: str = "conduit", reason: str = "",
               asked: bool = False, hold_until: float = 0.0) -> dict[str, Any]:
    return {
        "id": secrets.token_hex(12),
        "session_ids": ids,
        "title": title,
        "created_at": now,
        "expires_at": now + WATCH_TTL_S,
        "hold_until": hold_until,
        "pending": None,
        "origin": origin,
        "reason": reason,
        "asked": asked,
    }


def _allowed(settings: dict[str, Any], watch: dict[str, Any]) -> bool:
    """Whether the user's settings still allow this kind of call."""
    if not settings["enabled"]:
        return False
    if watch["origin"] == "alert":
        return settings["alerts"]
    if watch["origin"] == "tool":
        return settings["when_asked"] if watch["asked"] else settings["decides"]
    return True


def _decide(state: dict[str, Any], watch: dict[str, Any], outcome: str, now: float,
            place_blocked: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
    """Whether a consumed watch calls, within the user's settings and limits.
    A call counts against them once decided, even if its delivery later fails
    (the usual push goes out then): erring towards fewer calls, never more."""
    settings = state["settings"]
    result: dict[str, Any] = {"watch": watch, "outcome": outcome}
    if not _allowed(settings, watch):
        return {**result, "status": "off"}
    if state["presence_until"] > now or (watch["origin"] != "conduit" and _in_call(state, now)):
        # The user is talking to Hermes right now: no ringing over it.
        return {**result, "status": "busy"}
    if place_blocked is not None and (settings["avoid_places"] or settings["avoid_unknown_place"]):
        try:
            blocked = place_blocked(settings)
        except Exception:  # noqa: BLE001 — a broken location store never stops a call
            blocked = False
        if blocked:
            # Not counted against the limits: nothing rang.
            return {**result, "status": "limited", "reason": "place"}
    history = state["history"]
    if history and now - max(history) < settings["min_gap_s"]:
        return {**result, "status": "limited", "reason": "gap"}
    if sum(1 for at in history if now - at < HOUR_S) >= settings["per_hour"]:
        return {**result, "status": "limited", "reason": "hour"}
    if sum(1 for at in history if now - at < DAY_S) >= settings["per_day"]:
        return {**result, "status": "limited", "reason": "day"}
    history.append(now)
    return {**result, "status": "call"}


def _in_call(state: dict[str, Any], now: float) -> bool:
    """Conduit holds a watch through the call it was asked for in (an app
    without presence too). Not for a held watch's own call: its siblings in
    that call run out moments apart once the phone has gone away. A call
    with no held watch (one a ringing call opened) is covered by presence
    alone."""
    return any(watch["origin"] == "conduit" and watch["hold_until"] > now for watch in state["watches"])


def _normalized(raw: Any, now: float) -> dict[str, Any]:
    """A well-formed state from whatever is on disk, with expired entries
    dropped. Anything malformed reads as its default."""
    raw = raw if isinstance(raw, dict) else {}
    settings = dict(DEFAULT_SETTINGS)
    stored = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    for key in BOOL_SETTINGS:
        if isinstance(stored.get(key), bool):
            settings[key] = stored[key]
    for key, (low, high) in INT_BOUNDS.items():
        value = stored.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
            settings[key] = value
    settings["rules"] = _rules(stored.get("rules")) or ""
    settings["avoid_places"] = _place_ids(stored.get("avoid_places")) or []
    watches = []
    for watch in raw.get("watches") if isinstance(raw.get("watches"), list) else []:
        try:
            if watch["expires_at"] > now and _WATCH_ID.match(str(watch["id"])):
                origin = watch.get("origin") if watch.get("origin") in ORIGINS else "conduit"
                pending = watch.get("pending")
                kinds = ALERT_KINDS if origin == "alert" else OUTCOMES
                if not (isinstance(pending, dict) and pending.get("outcome") in kinds
                        and isinstance(pending.get("session_id"), str)):
                    pending = None
                if origin == "alert" and pending is None:
                    continue
                hold_until = watch.get("hold_until", 0.0)
                watches.append({
                    "id": str(watch["id"]),
                    "session_ids": _session_ids(watch["session_ids"]),
                    "title": _title(watch.get("title")),
                    "created_at": float(watch["created_at"]),
                    "expires_at": float(watch["expires_at"]),
                    "hold_until": float(hold_until) if isinstance(hold_until, (int, float)) and not isinstance(hold_until, bool) else 0.0,
                    "pending": {"outcome": pending["outcome"], "session_id": pending["session_id"]} if pending else None,
                    "origin": origin,
                    "reason": _reason(watch.get("reason")),
                    "asked": watch.get("asked") is True,
                    **({"scheduled": True} if watch.get("scheduled") is True else {}),
                })
        except (KeyError, TypeError, ValueError):
            continue
    stored_history = raw.get("history") if isinstance(raw.get("history"), list) else []
    history = sorted(float(at) for at in stored_history
                     if isinstance(at, (int, float)) and not isinstance(at, bool) and now - at < DAY_S)
    history = history[-MAX_HISTORY:]
    ends = []
    for end in raw.get("ends") if isinstance(raw.get("ends"), list) else []:
        if (isinstance(end, dict) and isinstance(end.get("session_id"), str) and end.get("outcome") in OUTCOMES
                and isinstance(end.get("at"), (int, float)) and now - end["at"] < RECENT_END_TTL_S):
            ends.append({"session_id": end["session_id"], "outcome": end["outcome"], "at": float(end["at"])})
    seeded = []
    for entry in raw.get("seeded") if isinstance(raw.get("seeded"), list) else []:
        if (isinstance(entry, dict) and isinstance(entry.get("id"), str) and _WATCH_ID.match(entry["id"])
                and isinstance(entry.get("status"), str) and isinstance(entry.get("at"), (int, float))
                and not isinstance(entry.get("at"), bool) and now - entry["at"] < DAY_S):
            seeded.append({"id": entry["id"], "status": entry["status"], "at": float(entry["at"])})
    outcomes = []
    for entry in raw.get("outcomes") if isinstance(raw.get("outcomes"), list) else []:
        try:
            at = entry["at"]
            if (isinstance(at, (int, float)) and not isinstance(at, bool) and now - at < OUTCOME_TTL_S
                    and _WATCH_ID.match(str(entry["id"])) and entry["outcome"] in CALL_OUTCOMES):
                outcomes.append({
                    "id": str(entry["id"]),
                    "session_ids": _session_ids(entry["session_ids"]),
                    "outcome": entry["outcome"],
                    "kind": entry.get("kind") if entry.get("kind") in CALL_KINDS else None,
                    "title": _title(entry.get("title")),
                    "reason": _reason(entry.get("reason")),
                    "at": float(at),
                })
        except (KeyError, TypeError, ValueError):
            continue
    told = []
    for entry in raw.get("told") if isinstance(raw.get("told"), list) else []:
        if (isinstance(entry, dict) and isinstance(entry.get("id"), str) and _WATCH_ID.fullmatch(entry["id"])
                and isinstance(entry.get("at"), (int, float)) and not isinstance(entry.get("at"), bool)
                and now - entry["at"] < OUTCOME_TTL_S):
            told.append({"id": entry["id"], "at": float(entry["at"])})
    computer = raw.get("computer_at", 0.0)
    computer_at = float(computer) if isinstance(computer, (int, float)) and not isinstance(computer, bool) and computer <= now else 0.0
    presence = raw.get("presence_until", 0.0)
    presence_until = float(presence) if isinstance(presence, (int, float)) and not isinstance(presence, bool) and presence > now else 0.0
    waiting = []
    for entry in raw.get("waiting") if isinstance(raw.get("waiting"), list) else []:
        kept = _waiting_entry(entry, now) if isinstance(entry, dict) else None
        if kept is not None:
            waiting.append(kept)
    delivered = []
    for entry in raw.get("delivered") if isinstance(raw.get("delivered"), list) else []:
        if (isinstance(entry, dict) and isinstance(entry.get("id"), str) and _WATCH_ID.match(entry["id"])
                and entry.get("state") in DELIVERY_STATES and isinstance(entry.get("at"), (int, float))
                and not isinstance(entry.get("at"), bool) and now - entry["at"] < DELIVERY_TTL_S):
            delivered.append({"id": entry["id"], "state": entry["state"], "at": float(entry["at"])})
    rings = []
    for entry in raw.get("rings") if isinstance(raw.get("rings"), list) else []:
        kept = _ring_entry(entry, now) if isinstance(entry, dict) else None
        if kept is not None:
            rings.append(kept)
    handles = {}
    stored_handles = raw.get("ring_handles")
    for call_id, entry in (stored_handles if isinstance(stored_handles, dict) else {}).items():
        kept = _ring_handle(entry, entry.get("at") if isinstance(entry, dict) else None, now)
        if kept is not None and isinstance(call_id, str) and _WATCH_ID.match(call_id):
            handles[call_id] = kept
    return {"v": VERSION, "ring_handles": _capped_handles(handles), "settings": settings, "watches": watches, "history": history,
            "ends": ends[-MAX_RECENT_ENDS:], "seeded": seeded[-MAX_SEEDED:], "presence_until": presence_until,
            "outcomes": outcomes[-MAX_OUTCOMES:], "told": told[-MAX_TOLD:], "waiting": _capped_waiting(waiting),
            "delivered": delivered[-MAX_DELIVERED:], "rings": rings[-MAX_RINGS:], "computer_at": computer_at}


def _ring_handle(value: Any, at: Any, now: float) -> dict[str, Any] | None:
    """The relay's handle for a ring when it has the shape of one and is
    younger than RING_TTL_S, else None. Keeps only ``id``, ``token``, ``at`` and the pairing's ``relay_url``."""
    if (not isinstance(value, dict) or not isinstance(at, (int, float)) or isinstance(at, bool)
            or not 0 <= now - at < RING_TTL_S):
        return None
    ring_id, token = value.get("id"), value.get("token")
    if (not isinstance(ring_id, str) or not _RING_HANDLE_ID.fullmatch(ring_id)
            or not isinstance(token, str) or not _RING_HANDLE_TOKEN.fullmatch(token)):
        return None
    kept = {"id": ring_id, "token": token, "at": float(at)}
    url = value.get("relay_url")
    if isinstance(url, str) and 0 < len(url) <= 300 and url.isprintable() and " " not in url:
        kept["relay_url"] = url
    return kept


def _capped_handles(handles: dict[str, Any]) -> dict[str, Any]:
    return dict(sorted(handles.items(), key=lambda item: item[1]["at"])[-MAX_RINGS:])


def _clip(value: Any, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _ring_sessions(value: Any) -> list[str]:
    """A ring's sessions; none when the call lost them (it still rings)."""
    try:
        return _session_ids(value)
    except (TypeError, ValueError):
        return []


def _ring_entry(entry: dict[str, Any], now: float) -> dict[str, Any] | None:
    at = entry.get("at")
    if (not isinstance(at, (int, float)) or isinstance(at, bool) or not 0 <= now - at < RING_TTL_S
            or not isinstance(entry.get("id"), str) or not _WATCH_ID.match(entry["id"])):
        return None
    session_ids = _ring_sessions(entry.get("session_ids"))
    changed = entry.get("changed")
    return {
        "id": entry["id"],
        "kind": entry.get("kind") if entry.get("kind") in RING_KINDS else None,
        "title": _title(entry.get("title")),
        "reason": _reason(entry.get("reason")),
        "session_ids": session_ids,
        "name": _clip(entry.get("name"), 64),
        "heading": _clip(entry.get("heading"), 120),
        "body": _clip(entry.get("body"), 500),
        "at": float(at),
        "state": entry.get("state") if entry.get("state") in RING_STATES else "ringing",
        **({"scheduled": True} if entry.get("scheduled") is True else {}),
        "changed": float(changed) if isinstance(changed, (int, float)) and not isinstance(changed, bool) and changed >= at else float(at),
    }


def _calls_wait(item: dict[str, Any], now: float) -> bool:
    """Whether a call may read or answer this wait: kept with alert calls on,
    and no older than a call could ever answer one."""
    return bool(item["followed"]) and now - item["at"] < FOLLOWED_TTL_S


def _answered_outside(item: dict[str, Any], now: float) -> bool:
    """Whether an answer from outside the chat may come for this wait: a
    call's (``_calls_wait``) or, for an approval, its notification's
    (hermes-conduit issue 3548), within a call's age limit."""
    return bool(item["followed"] or item.get("pushed")) and now - item["at"] < FOLLOWED_TTL_S


def _capped_waiting(waiting: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """At most MAX_WAITING, oldest out first, but a wait only listed goes
    before one a call may be answering."""
    over = len(waiting) - MAX_WAITING
    if over <= 0:
        return waiting
    listed_only = [id(item) for item in waiting if not item["followed"] and not item.get("pushed")][:over]
    kept = [item for item in waiting if id(item) not in set(listed_only)]
    return kept[-MAX_WAITING:]


def _waiting_text(value: Any, limit: int) -> str:
    text = value.strip() if isinstance(value, str) else ""
    text = "".join(char for char in text if char.isprintable() or char == "\n")
    return text[:limit]


def _waiting_entry(raw: dict[str, Any], now: float) -> dict[str, Any] | None:
    """A well-formed wait from ``raw``, or None when it is malformed or
    older than WAITING_TTL_S."""
    try:
        at = raw["at"]
        if not isinstance(at, (int, float)) or isinstance(at, bool) or now - at >= WAITING_TTL_S:
            return None
        kind = raw["kind"]
        if kind not in ALERT_KINDS or not _WATCH_ID.match(str(raw["id"])):
            return None
        entry: dict[str, Any] = {"id": str(raw["id"]), "session_ids": _session_ids(raw["session_ids"]),
                                 "kind": kind, "at": float(at),
                                 # A wait kept before the list was kept only with alerts on.
                                 "followed": raw.get("followed", True) is not False,
                                 "title": _waiting_text(raw.get("title"), MAX_WAITING_TITLE_CHARS).replace("\n", " ")}
    except (KeyError, TypeError, ValueError):
        return None
    room = raw.get("room")
    if isinstance(room, str) and _ROOM_ID.fullmatch(room):
        # The group room this Hermes hosts that the wait is in.
        entry["room"] = room
    if kind == "approval":
        description = _waiting_text(raw.get("description"), MAX_WAITING_TEXT_CHARS)
        if not description:
            return None
        answer_id = raw.get("answer_id")
        answer_id = answer_id if isinstance(answer_id, str) and _WATCH_ID.match(answer_id) else ""
        # An answer is followed by its id: one without (a plugin before) reads as unanswered.
        choice = raw.get("choice") if answer_id else None
        sha = raw.get("command_sha")
        entry.update({
            "description": description,
            "command": _waiting_text(raw.get("command"), MAX_WAITING_COMMAND_CHARS),
            "command_sha": sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha) else "",
            "cut": raw.get("cut") is True,
            # Its notification may answer it (issue 3548).
            "pushed": raw.get("pushed") is True,
            "choice": choice if choice in APPROVAL_CHOICES else None,
            "reason": _waiting_text(raw.get("reason"), MAX_WAITING_ANSWER_CHARS),
            "answer_id": answer_id if choice in APPROVAL_CHOICES else "",
        })
        return entry
    request_id = raw.get("request_id")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
        return None
    questions = []
    for item in raw.get("questions") if isinstance(raw.get("questions"), list) else []:
        if not isinstance(item, dict) or len(questions) >= MAX_WAITING_QUESTIONS:
            continue
        qid = item.get("qid")
        text = _waiting_text(item.get("question"), MAX_WAITING_TEXT_CHARS)
        if not isinstance(qid, str) or not qid or len(qid) > 128 or not text:
            continue
        choices = [_waiting_text(choice, MAX_WAITING_CHOICE_CHARS) for choice in item.get("choices") or []
                   if isinstance(choice, str) and choice.strip()][:MAX_WAITING_CHOICES]
        answer = item.get("answer")
        questions.append({
            "qid": qid, "question": text, "choices": choices, "multi_select": item.get("multi_select") is True,
            "answer": answer[:MAX_WAITING_KEPT_ANSWER_CHARS] if isinstance(answer, str) else None,
        })
    if not questions:
        return None
    entry.update({"request_id": request_id, "questions": questions})
    if raw.get("listed_only") is True:
        # Nothing polls for its answer: only its own chat takes one.
        entry["listed_only"] = True
    decision = _waiting_decision(raw.get("decision"), request_id)
    if decision:
        entry["decision"] = decision
    return entry


def _waiting_decision(raw: Any, request_id: str) -> dict[str, Any] | None:
    """A question's card as its push carried it (events.sanitize_decision's
    shape, kept field by field), or None when it isn't this wait's."""
    if not isinstance(raw, dict) or raw.get("kind") != "clarify" or raw.get("request_id") != request_id:
        return None
    question = raw.get("question")
    if not isinstance(question, str) or not question.strip():
        return None

    def labels(value: Any) -> list[str]:
        return [label[:MAX_WAITING_CHOICE_CHARS] for label in value if isinstance(label, str) and label.strip()
                ][:MAX_WAITING_CHOICES] if isinstance(value, list) else []

    decision: dict[str, Any] = {"kind": "clarify", "request_id": request_id,
                                "question": question[:MAX_WAITING_TEXT_CHARS]}
    if labels(raw.get("choices")):
        decision["choices"] = labels(raw.get("choices"))
    questions = []
    for item in raw.get("questions") if isinstance(raw.get("questions"), list) else []:
        if not isinstance(item, dict) or len(questions) >= MAX_WAITING_QUESTIONS:
            continue
        qid, text = item.get("qid"), item.get("question")
        if not isinstance(qid, str) or not qid or len(qid) > 128 or not isinstance(text, str) or not text.strip():
            continue
        entry: dict[str, Any] = {"qid": qid, "question": text[:MAX_WAITING_TEXT_CHARS]}
        if labels(item.get("choices")):
            entry["choices"] = labels(item.get("choices"))
        if item.get("multi_select") is True:
            entry["multi_select"] = True
        questions.append(entry)
    if questions:
        decision["questions"] = questions
    return decision


def _complete(item: dict[str, Any], request_id: str) -> bool:
    return (item["kind"] == "question" and item["request_id"] == request_id and bool(item["questions"])
            and all(entry["answer"] is not None for entry in item["questions"]))


def _public_question(entry: dict[str, Any], index: int) -> dict[str, Any]:
    return {"number": index + 1, "question": entry["question"], "choices": list(entry["choices"]),
            "multi_select": entry["multi_select"], "answered": entry["answer"] is not None,
            # Every question here has its qid, so each may go blank, as
            # ClarifyActivity.mayLeaveBlank reads one Hermes named
            # (hermes-conduit#3080); older Conduits read only a form's.
            "may_leave_blank": True}


def _listed_waiting(item: dict[str, Any]) -> dict[str, Any]:
    """A wait as the "Needs you" list shows it: never a command, and only
    the first question of a batch, with how many there are, then the
    question's whole card when its push carried one."""
    if item["kind"] == "approval":
        summary, count = item["description"], 1
    else:
        summary, count = item["questions"][0]["question"], len(item["questions"])
    return {"id": item["id"], "kind": item["kind"], "session_ids": list(item["session_ids"]),
            "title": item["title"], "summary": " ".join(summary.split())[:MAX_WAITING_SUMMARY_CHARS],
            "questions": count if item["kind"] == "question" else 0, "at": item["at"],
            # A wait in a group room this Hermes hosts opens the room (hermes-conduit#2064).
            **({"room": item["room"]} if item.get("room") else {}),
            # A question's card, for a Conduit on screen to draw in its chat
            # when Hermes drew none there (hermes-conduit#2556).
            **({"decision": item["decision"]} if item.get("decision") else {})}


def _public_waiting(item: dict[str, Any]) -> dict[str, Any]:
    if item["kind"] == "approval":
        return {"kind": "approval", "description": item["description"], "command": item["command"],
                "command_cut": item["cut"], "answered": item["choice"] is not None}
    return {"kind": "question",
            "questions": [_public_question(entry, index) for index, entry in enumerate(item["questions"])]}


def _card_labels(choice: str) -> set[str]:
    """The labels a clarify card can show for ``choice``, the way
    events.card_choice_labels cuts them (this module can't import the plugin
    package): the whole choice with its whitespace collapsed, and its cut to
    80 code points or, by the relay, 80 UTF-16 units. Unlike that one it
    doesn't read MEDIA tags as their files; answer_card matches those through
    the kept card's choices (``_card_choices``)."""
    whole = " ".join(choice.split())
    cut = whole[:80]
    units = cut.encode("utf-16-le", "surrogatepass")[:160].decode("utf-16-le", "ignore").strip()
    return {label for label in (whole, cut, units) if label}


def _card_choices(item: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    """The choices the wait's kept card (``decision``) showed for question
    ``entry``, in order: its batch's question with that qid, or a one-question
    card's own choices (up to 8 offered). Empty when no card is kept."""
    card = item.get("decision") if isinstance(item.get("decision"), dict) else {}
    batch = card.get("questions") if isinstance(card.get("questions"), list) else []
    question = next((each for each in batch if isinstance(each, dict) and each.get("qid") == entry["qid"]), None)
    if question is None and not batch and len(item["questions"]) == 1:
        # A one-question card cleans every choice before it keeps 8, so past 8 a dropped one pulls
        # in the next and the card no longer stands in the store's places: none to map by.
        if len(entry["choices"]) > CARD_MAX_CHOICES:
            return []
        question = card
    choices = question.get("choices") if isinstance(question, dict) else None
    return [choice for choice in choices if isinstance(choice, str)] if isinstance(choices, list) else []


def map_answer(answer: str, choices: list[str], multi_select: bool) -> tuple[str, list[str]]:
    """The value a spoken answer sends for a question with ``choices``, and
    the labels it picked: a choice's number or ordinal ("two", "the second
    one", "1 and 3" for several), its label as written, or "the recommended
    one" pick choices, as the card's tap would. Anything else, and an answer
    that asks Hermes to say more first (``ASKS_FIRST_LEAD``), goes as the
    user's own words. Conduit's own mapping is HermesCallWaiting.answerValue
    (Conduit/Voice/HermesCallWaiting.swift): the two move together."""
    text = " ".join(answer.split())
    if not choices or text.casefold().startswith(ASKS_FIRST_LEAD.rstrip(":").casefold()):
        return text, []
    picked = _picked_choices(text, choices, multi_select)
    if not picked:
        return text, []
    labels = [_without_recommended(choices[index]) for index in picked]
    if multi_select:
        return json.dumps([choices[index] for index in picked], ensure_ascii=False), labels
    return choices[picked[0]], labels


def is_skip(answer: Any) -> bool:
    """Whether a spoken answer leaves its question blank: "skip", "I'll
    pass", "leave it blank", "überspringen", "跳过", in the app's languages,
    with at most words like "this one, please" around it. Never a question
    or a negation. Conduit's own is HermesCallWaiting.isSkip
    (Conduit/Voice/HermesCallWaiting.swift): the two move together."""
    if not isinstance(answer, str):
        return False
    text = unicodedata.normalize("NFC", answer).lower()
    if "?" in text or "？" in text:
        return False
    if _CJK.search(text):
        return _cjk_skip("".join(char for char in text if char.isalnum()))
    words = _words(text)
    if not words or len(words) > SKIP_MAX_WORDS or any(word not in _SKIP_KNOWN for word in words):
        return False
    return any(word in _SKIP_WORDS for word in words) or (
        any(word in _BLANK_WORDS for word in words) and any(word in _LEAVE_WORDS for word in words))


def _cjk_skip(text: str) -> bool:
    # Leads go one at a time, the longest first: "这个问题" before "这个".
    while text:
        if any(text.startswith(word) and _only_cjk_tails(text[len(word):]) for word in _CJK_SKIP):
            return True
        lead = next((lead for lead in _CJK_SKIP_LEADS_LONGEST_FIRST if text.startswith(lead)), None)
        if lead is None:
            return False
        text = text[len(lead):]
    return False


def _only_cjk_tails(text: str) -> bool:
    while text:
        tail = next((tail for tail in _CJK_SKIP_TAILS_LONGEST_FIRST if text.startswith(tail)), None)
        if tail is None:
            return False
        text = text[len(tail):]
    return True


def _without_recommended(choice: str) -> str:
    stripped = choice.strip()
    if stripped.casefold().endswith(RECOMMENDED_LABEL.casefold()):
        return stripped[: -len(RECOMMENDED_LABEL)].strip()
    return stripped


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.lower())


def names_one_choice(text: str, choices: list[str]) -> bool:
    """Whether the whole answer is one choice's label, as written ("Pass").
    Conduit's own is HermesCallWaiting.namesOneChoice: the two move
    together."""
    said = _words(text)
    return bool(said) and [_words(_without_recommended(choice)) for choice in choices].count(said) == 1


def _picked_choices(text: str, choices: list[str], multi_select: bool) -> list[int]:
    said = _words(text)
    if not said:
        return []
    labels = [_words(_without_recommended(choice)) for choice in choices]
    # The whole answer is one choice's label.
    if labels.count(said) == 1:
        return [labels.index(said)]
    # Never past a negation: "not the recommended one".
    if any(word in _NEGATIONS for word in said):
        return []
    # "The recommended one", unless the word belongs to a label said
    # ("Recommended settings, please"): Conduit's HermesCallWaiting.pickedChoices.
    def recommend_word(word: str) -> bool:
        return word.startswith("recommend") or word == "suggested"
    # A label that is only the word ("Recommended") is said by name unless the
    # words ask for the recommendation ("the recommended one", "your recommendation",
    # "the recommended option").
    # Words that name a label ("the one called Recommended") say it by name
    # (Conduit issue 3993).
    names_a_label = any(word in _NAMING_WORDS for word in said)
    asks_for_it = not names_a_label and any(word in _RECOMMENDATION_ASKS or word.startswith("recommendation")
                                            for word in said)
    says_a_recommend_label = any(any(map(recommend_word, label)) and _contains(said, label)
                                 and not (all(map(recommend_word, label)) and asks_for_it) for label in labels)
    if not says_a_recommend_label and any(map(recommend_word, said)):
        marked = [index for index, choice in enumerate(choices) if choice.strip().lower().endswith(RECOMMENDED_LABEL.lower())]
        if len(marked) == 1:
            return marked
    # Numbers, when the words are only numbers and the words around them;
    # "one" after another word ("the second one") stands for a choice.
    counted = [index for index, word in enumerate(said)
               if word != "one" or index == 0 or said[index - 1] in _ONE_LEADS]
    numbers = [_NUMBER_WORDS.get(said[index]) or (int(said[index]) if said[index].isdecimal() else None)
               for index in counted]
    numbers = [number for number in numbers if number is not None]
    filler = all(word in _NUMBER_WORDS or word.isdecimal() or word in _NUMBER_FILLER for word in said)
    if filler and numbers:
        seen = list(dict.fromkeys(numbers))
        if not all(1 <= number <= len(choices) for number in seen):
            return []
        if not multi_select and len(seen) != 1:
            return []
        return [number - 1 for number in seen]
    # A label said within a few more words ("staging, please").
    found = [index for index, label in enumerate(labels)
             if label and len(" ".join(label)) >= 3 and len(said) <= len(label) + 4 and _contains(said, label)]
    # A label inside a longer one that was said ("Production" in "Production
    # East, please") isn't picked too, unless it's said again on its own
    # ("Production East and Production").
    def said_alone(index: int) -> bool:
        longer = [labels[other] for other in found
                  if len(labels[other]) > len(labels[index]) and _contains(labels[other], labels[index])]
        return _contains(_masked(said, longer), labels[index])
    contained = [index for index in found if said_alone(index)]
    if len(contained) == 1 or (multi_select and contained):
        return contained
    return []


def _contains(words: list[str], part: list[str]) -> bool:
    return any(words[start:start + len(part)] == part for start in range(len(words) - len(part) + 1))


def _masked(words: list[str], parts: list[list[str]]) -> list[str]:
    """The words with every occurrence of each part blanked out, the
    occurrences all found in the words as said, so overlapping ones count."""
    blank: set[int] = set()
    for part in parts:
        for start in range(len(words) - len(part) + 1):
            if part and words[start:start + len(part)] == part:
                blank.update(range(start, start + len(part)))
    return ["" if index in blank else word for index, word in enumerate(words)]

def _session_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("session_ids must be a list")
    ids: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _session_key(item.strip()):
            raise ValueError("session_ids must be session ids")
        if item.strip() not in ids:
            ids.append(item.strip())
    if not ids:
        raise ValueError("session_ids must name the job's session")
    return ids[:MAX_WATCH_SESSIONS]


def _session_key(value: Any) -> str:
    """``value`` unchanged when it is a session key, else "" (events.session_key)."""
    if not isinstance(value, str) or not value or _SESSION_KEY_CONTROL.search(value):
        return ""
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate
        return ""
    return value if size <= SESSION_KEY_MAX_BYTES else ""


def _seconds(value: Any, name: str, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= maximum:
        raise ValueError(f"{name} must be a whole number of seconds from 0 to {maximum}")
    return value


def _title(value: Any) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text[:MAX_TITLE_CHARS]


def _reason(value: Any) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text[:MAX_REASON_CHARS]


def _rules(value: Any) -> str | None:
    """The user's call rules as kept: lines trimmed, blank lines and control
    characters dropped. None when ``value`` isn't text or is too long."""
    if not isinstance(value, str):
        return None
    lines = ("".join(char for char in line if char.isprintable()).strip() for line in value.splitlines())
    text = "\n".join(line for line in lines if line)
    return text if len(text) <= MAX_RULES_CHARS else None


def _place_ids(value: Any) -> list[str] | None:
    """Saved place ids, deduplicated in order. None when malformed."""
    if not isinstance(value, list) or len(value) > MAX_AVOID_PLACES:
        return None
    if any(not isinstance(item, str) or not _PLACE_ID.match(item) for item in value):
        return None
    return list(dict.fromkeys(value))


@contextmanager
def _exclusive(handle: Any) -> Iterator[None]:
    # The same locking as client.state_file_lock: flock where there is one,
    # a first-byte lock on Windows.
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        handle.seek(0)
        for attempt in range(6):  # about a minute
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
