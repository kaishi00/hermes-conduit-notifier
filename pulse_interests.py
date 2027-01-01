"""Optional background for a report's candidate list, from an external
memory provider. The provider sees only this home's configured labels.
Only Pulse compares them to the chat lines already in the report.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Sequence

from .word_scripts import UNSPACED

MAX_TOPICS = 12
TIMEOUT_S = 1.0
_busy = threading.Lock()


@dataclass
class Evidence:
    """Quoted interests in the report, by source message, and the lines
    the report can use, by item number or chat key."""
    now: float
    quotes: dict[tuple[str, int], list[tuple[str, str]]] = field(default_factory=dict)
    lines: list[tuple[str, str]] = field(default_factory=list)


def _label(topic: str) -> bool:
    return (type(topic) is str and 2 <= len(topic) <= 48 and topic == topic.strip() and topic.isprintable()
            and bool(re.fullmatch(r"[^\W_][\w .+#-]{1,47}", unicodedata.normalize("NFKC", topic))))


def _normal(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _mentions(topic: str, lines: Sequence[tuple[str, str]]) -> str:
    # "art" in "start" doesn't count. Scripts written without spaces can
    # touch either end of a word, including one in a different script.
    word = rf"[^\W{UNSPACED}]"
    pattern = re.compile(rf"(?<!{word}){re.escape(_normal(topic))}(?!{word})")
    for key, text in lines:
        rest, count = pattern.subn("", _normal(text))
        if count and any(ch.isalnum() for ch in rest):
            return key  # the label alone says nothing new
    return ""


def _dates(home: Path, name: str, topics: tuple[str, ...], today: date) -> dict[str, str]:
    """Bound the load as well as the read. A stuck provider gets no more
    calls while that one is outstanding, and no late answer is reused."""
    dates = {}

    def read() -> None:
        if not _busy.acquire(blocking=False):
            return
        try:
            from hermes_constants import get_hermes_home
            from agent.memory_provider import is_core_memory_provider

            if get_hermes_home().resolve() != home or is_core_memory_provider(name):
                return
            from plugins.memory import load_memory_provider

            provider = load_memory_provider(name)
            interests = getattr(provider, "pulse_interests", None)
            if not callable(interests) or get_hermes_home().resolve() != home:
                return
            pairs = interests(hermes_home=str(home), topics=topics)
            if get_hermes_home().resolve() != home or type(pairs) is not tuple or len(pairs) > MAX_TOPICS:
                return
            for pair in pairs:
                if type(pair) is not dict or len(pair) != 2 or pair.keys() != {"topic", "date"}:
                    continue
                topic, day = pair["topic"], pair["date"]
                if type(topic) is not str or topic not in topics or type(day) is not str or len(day) != 10:
                    continue
                try:
                    when = date.fromisoformat(day)
                except ValueError:
                    continue
                if when.isoformat() == day and when < today:
                    dates[topic] = day
        except Exception:  # noqa: BLE001 - optional, including on Hermes without provider support
            dates.clear()
        finally:
            _busy.release()

    worker = threading.Thread(target=read, name="conduit-pulse-interests", daemon=True)
    worker.start()
    worker.join(TIMEOUT_S)
    return {} if worker.is_alive() else dates


def cue(home: Path, lines: Sequence[tuple[str, str]], today: date, room: int) -> str:
    """At most one configured topic, linked to the chat or remembered item
    showing it in the user's own words. The provider gets the full list."""
    try:
        import yaml
        from hermes_constants import get_hermes_home

        home = home.resolve()
        if get_hermes_home().resolve() != home:
            return ""
        config = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8-sig"))
        memory = config.get("memory") if isinstance(config, dict) else None
        if not isinstance(memory, dict):
            return ""
        name, topics = memory.get("provider"), memory.get("pulse_topics")
        if (not isinstance(name, str) or not name.strip() or type(topics) is not list
                or not 1 <= len(topics) <= MAX_TOPICS or not all(map(_label, topics))):
            return ""
        matches = {topic: _mentions(topic, lines) for topic in topics}
        if not any(matches.values()):
            return ""
        dates = _dates(home, name.strip(), tuple(topics), today)
        for topic, key in matches.items():
            if key and topic in dates:
                source = (f"Only for remembered {key}, never a separate pick." if key.startswith("#")
                          else f"One possible interest pick only if {key} shows useful news.")
                block = (f"## Earlier interest (background only, no request or deadline)\n"
                         f"“{topic}” on {dates[topic]}. {source} Skip if newer evidence contradicts it.")
                if len(block) <= room:
                    return block
    except Exception:  # noqa: BLE001 - unreadable config or unavailable helper leaves the report as it was
        pass
    return ""
