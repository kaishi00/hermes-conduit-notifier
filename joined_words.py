"""What a stored user row shows, for readers of the store.

Hermes can join a bot's note, a hidden work update and the user's message into one stored row. The plugin's
``carried_display.joined`` (#2000) marks such a row with the words a transcript draws, in the field Hermes keeps for them
(``display_metadata.withheld_prompt``). Whoever reads the stored text instead takes the bot's words for the user's: the chat
list's preview, Pulse, and the quote of the user that goes to another bot.

Hermes also uses that field for a message a policy hook kept from the model: the stored text is a placeholder, and no
reader that feeds a model may see the message. So the field counts only for words the stored text holds itself.
"""

from __future__ import annotations

import json
from typing import Any

from .artifacts_index import MERGED_PRIOR_HEADER, MERGED_SUMMARY_DELIMITER, SUMMARY_END_MARKER

DRAWN = "withheld_prompt"
_JOINT = "\n\n"


def unfolded(content: str) -> str:
    """``content`` without the summary a compaction folded into the row (``pulse_hermes._shown`` in Python)."""
    if content.startswith(MERGED_PRIOR_HEADER) and MERGED_SUMMARY_DELIMITER in content:
        return content[len(MERGED_PRIOR_HEADER):content.index(MERGED_SUMMARY_DELIMITER)].strip()
    _, marker, words = content.partition(SUMMARY_END_MARKER)
    return words.lstrip() if marker else content


def drawn(content: Any, metadata: Any) -> Any:
    """A user row's stored ``content`` as a transcript shows it: the words its ``metadata`` marks, when each paragraph of
    them stands in the content, in that order, outside a summary folded into the row. Else the content itself."""
    if isinstance(metadata, str):
        if DRAWN not in metadata:
            return content
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return content
    words = metadata.get(DRAWN) if isinstance(metadata, dict) else None
    if not isinstance(content, str) or not isinstance(words, str) or not words.strip():
        return content
    stored = iter(unfolded(content).split(_JOINT))
    return words if all(paragraph in stored for paragraph in words.split(_JOINT)) else content
