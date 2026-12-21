"""
eo_brain/agent/spoken.py - A reply prepared for speech synthesis.

``prepare_spoken_text`` keeps what can be said and drops what is shown on
screen instead: code and SQL blocks, tables, URLs, UUIDs and markdown
markup. The result is cut at the end of a sentence. Deterministic and
offline: it never changes words or numbers, it only removes and trims.
"""

from __future__ import annotations

import re

DEFAULT_MAX_CHARS = 420

_FENCED = re.compile(r"```.*?(```|$)", re.S)
_SQL_LINE = re.compile(r"^\s*(SELECT|WITH|FROM|WHERE|GROUP BY|ORDER BY|LIMIT)\b.*$", re.M)  # SQL keywords in capitals
_TABLE_LINE = re.compile(r"^\s*\|.*$", re.M)
_LINK = re.compile(r"\[([^\]]*)\]\((?:[^)]*)\)")
# A URL ends before a closing bracket and before the punctuation that follows it.
_URL = re.compile(r"\b(?:https?://|www\.)[^\s)\]]*[^\s)\].,;:!?]", re.I)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_LIST_MARK = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+", re.M)
_EMPHASIS = re.compile(r"(\*\*|__|\*|`)")
# Brackets left empty, or with only the label of an ID, once the URL or UUID is gone.
_EMPTY_PARENS = re.compile(r"\(\s*(?:job(?:[ _]id)?|id)?\s*[,;:#]?\s*\)", re.I)
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.;:!?])")
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")


def prepare_spoken_text(text: str, *, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """
    ``text`` without markdown, URLs, UUIDs and SQL, on one line, at most
    ``max_chars`` long and cut after the last full sentence that fits (at
    the last space when no sentence fits).
    """
    if not text:
        return ""
    out = _FENCED.sub(" ", text)
    out = _SQL_LINE.sub(" ", out)
    out = _TABLE_LINE.sub(" ", out)
    out = _LINK.sub(r"\1", out)
    out = _URL.sub(" ", out)
    out = _UUID.sub(" ", out)
    out = _HEADING.sub("", out)
    out = _LIST_MARK.sub("", out)
    out = _EMPHASIS.sub("", out)
    out = _EMPTY_PARENS.sub(" ", out)
    out = " ".join(out.split())
    out = _SPACE_BEFORE_PUNCT.sub(r"\1", out)
    if len(out) <= max_chars:
        return out
    head = out[:max_chars + 1]
    ends = [m.end() for m in _SENTENCE_END.finditer(head)]
    if ends:
        return head[:ends[-1]].strip()
    cut = head.rfind(" ", 0, max_chars)
    return (head[:cut] if cut > 0 else out[:max_chars]).strip()
