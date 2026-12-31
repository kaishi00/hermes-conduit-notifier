"""How text in any script splits into words, for comparing two texts by the
words they share (work_tool's lookalike tasks, Pulse's evidence and memory).
"""

from __future__ import annotations

import re

# Scripts written without spaces between words: Chinese and Japanese, Thai, Lao, Burmese and Khmer. The Thai to
# Khmer blocks hold their vowel signs too, which \w leaves out; their digits stay out, so a number is one word.
UNSPACED = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff\u0e00-\u0e4f\u0e5a-\u0ecf\u0eda-\u0eff\u1000-\u103f\u104a-\u108f\u109a-\u109f\u1780-\u17df\u17ea-\u17ff"
# A letter or a digit of any other script, as a pattern. India's write their vowels as marks (U+0964 and
# U+0965 are full stops), Hebrew and Arabic may.
LETTER = r"(?:[^\W_]|[\u0300-\u036f\u0591-\u05bd\u05bf\u05c1\u05c2\u05c4\u05c5\u05c7\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06dc\u06df-\u06e4\u06e7\u06e8\u06ea-\u06ed\u0900-\u0963\u0966-\u0dff])"
_HANGUL = "\uac00-\ud7a3"
_PAIRED_RUN = re.compile(f"[{UNSPACED}{_HANGUL}]+")


def pairs(run: str) -> set[str]:
    """Each two neighbouring characters of ``run``, which stand in for its
    words; a lone character is itself."""
    return {run[at:at + 2] for at in range(max(1, len(run) - 1))}


def split_pairs(text: str) -> tuple[set[str], str]:
    """The pairs of ``text``'s unspaced runs, and the rest of it with those
    runs blanked. Korean counts by pairs too: it has spaces, but its words
    carry their particles, so "contract" as subject and as object differ."""
    found = set().union(*(pairs(run) for run in _PAIRED_RUN.findall(text)))
    return found, _PAIRED_RUN.sub(" ", text)
