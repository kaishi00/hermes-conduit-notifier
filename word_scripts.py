"""How text in any script splits into words, for comparing two texts by the
words they share (work_tool's lookalike tasks, Pulse's evidence and memory).
"""

from __future__ import annotations

import re
import unicodedata

# Scripts written without spaces between words: Chinese and Japanese, Thai, Lao, Burmese and Khmer. The Thai to
# Khmer blocks hold their vowel signs too, which \w leaves out; their digits stay out, so a number is one word.
UNSPACED = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff\u0e00-\u0e4f\u0e5a-\u0ecf\u0eda-\u0eff\u1000-\u103f\u104a-\u108f\u109a-\u109f\u1780-\u17df\u17ea-\u17ff"
# A letter or a digit of any other script, as a pattern. India's write their vowels as marks (U+0964 and
# U+0965 are full stops), Hebrew and Arabic may.
LETTER = r"(?:[^\W_]|[\u0300-\u036f\u0591-\u05bd\u05bf\u05c1\u05c2\u05c4\u05c5\u05c7\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06dc\u06df-\u06e4\u06e7\u06e8\u06ea-\u06ed\u0900-\u0963\u0966-\u0dff])"
_UNSPACED_RUN = re.compile(f"[{UNSPACED}]+")
_HANGUL_WORD = re.compile("[\uac00-\ud7a3]+")
# Japanese grammar: endings and particles are hiragana, what a sentence is about seldom is.
_HIRAGANA = re.compile("[\u3040-\u309f]+")
# Vowel signs Hebrew and Arabic text may carry or leave out, and Arabic's stretched line.
_OPTIONAL_MARKS = re.compile("[\u0591-\u05bd\u05bf\u05c1\u05c2\u05c4\u05c5\u05c7\u0640\u064b-\u0652\u0670]")


def pairs(run: str) -> set[str]:
    """Each two neighbouring characters of ``run``, which stand in for its
    words; a lone character is itself."""
    return {run[at:at + 2] for at in range(max(1, len(run) - 1))}


def subject_words(text: str, word: re.Pattern[str], shortest: int) -> set[str]:
    """The words of ``text`` (lower case) that can say what it's about, in
    any script: what ``word`` finds, of ``shortest`` letters or more in
    English and 2 in other languages. A script without spaces counts by its
    pairs, Japanese endings left out, and Korean by each word's first two
    syllables, since its endings and particles come after them."""
    text = _OPTIONAL_MARKS.sub("", unicodedata.normalize("NFC", text))
    found = set().union(*(pairs(run) for run in _UNSPACED_RUN.findall(text)))
    found = {pair for pair in found if not _HIRAGANA.fullmatch(pair)}
    found |= {korean[:2] for korean in _HANGUL_WORD.findall(text) if len(korean) > 1}
    rest = _HANGUL_WORD.sub(" ", _UNSPACED_RUN.sub(" ", text))
    return found | {one for one in word.findall(rest) if len(one) >= (shortest if one.isascii() else 2)}
