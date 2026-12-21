"""
eo_brain/agent/index_choice.py - Was a dictated index acronym clear enough?

Spoken in Italian, "NDVI" and "NDWI" sound almost the same, and speech-to-text
once returned one for the other. A wrong index runs a different analysis with
no error, so a dictated request that names the index only by its acronym is
confirmed with the user. Pure functions, standard library only.

Any "nd" + 1 to 4 letters, or letter names written out ("enne ..."), counts
as an acronym: measured 2026-12-21 on synthetic speech, models also wrote
NDVUI, NDVWI, NDIW and NDVVE, and a transcription prompt hint did not help. A
spoken NDWI came out as NDVI (3 of 4 clips), never the reverse, so the answer
to the question is taken only when it says the word, or exactly "NDWI".
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

# The indices that are mistaken for each other aloud, and what each measures.
SIMILAR_INDICES = {"ndvi": "vegetation", "ndwi": "water"}

# Matched against a whole word, so MNDWI is not one: its first letter tells it
# apart. "enne" is the letter N as speech-to-text spells it out.
_ACRONYM = re.compile(r"nd[a-z]{1,4}|enne")

_MEANING_WORDS = {
    "ndvi": frozenset({"vegetazione", "vegetazionale", "vegetativo", "vegetativa", "verde",
                       "vegetation", "green", "greenness"}),
    "ndwi": frozenset({"acqua", "acque", "idrico", "idrica", "idrici", "idriche", "water"}),
}

# Small words that join the parts of a place name ("provincia di Pisa"): hearing
# one of them does not mean that the place was named.
_JOINING_WORDS = frozenset({
    "a", "al", "alla", "con", "d", "da", "del", "dell", "della", "delle", "dei", "degli", "di",
    "e", "i", "il", "in", "l", "la", "le", "lo", "nel", "su", "sul", "sulla",
    "and", "at", "near", "of", "on", "the",
})


def _words(text: str) -> list[str]:
    """Lower-case words without accents; apostrophes split ("dell'acqua" holds "acqua")."""
    decomposed = unicodedata.normalize("NFKD", str(text)).casefold()
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.findall(r"[^\W_]+", plain)


def names_another_place(message: str, location: str, asked: str) -> bool:
    """
    Did the user name a place other than ``asked``? Only a word that
    ``location`` adds to it and that is in the message says so: a model may
    rewrite "Pisa" as "Pisa, Italia" on its own.
    """
    added = set(_words(location)) - set(_words(asked)) - _JOINING_WORDS
    return bool(added & set(_words(message)))


def same_place(one: str, other: str) -> bool:
    """Two writings of one place: the words of one are all in the other."""
    a, b = set(_words(one)), set(_words(other))
    return a <= b or b <= a


def index_unclear(message: str, location: str, algorithm: str, *, answering: bool = False) -> bool:
    """
    True when a dictated message does not settle ``algorithm`` (ndvi or ndwi).

    A first request is unclear when it names the index by an acronym (not by
    both NDVI and NDWI) and no word saying what is to be measured, or one that
    points at the other index.

    ``answering``: the message answers the question about these two, so only a
    positive sign settles it: a word for ``algorithm`` and none for the other,
    or, for ndwi, the acronym "NDWI" and no other.
    """
    if algorithm not in SIMILAR_INDICES:
        return False
    words = _words(message)
    place = Counter(_words(location))
    # A place name is not a request: "Green Bay", "Valle dell'Acqua", "Ndola".
    # Each of its words cancels one occurrence, so a second "acqua" still
    # counts. An answer need not name the place: there, only the whole name is
    # cancelled, or "acqua" alone would be lost to "Valle dell'Acqua".
    if answering and place - Counter(words):
        place = Counter()
    said = set(Counter(words) - place)
    meant = {index for index, meaning in _MEANING_WORDS.items() if said & meaning}
    acronyms = {w for w in said if _ACRONYM.fullmatch(w)}
    if answering:
        if meant:
            return meant != {algorithm}
        return not (algorithm == "ndwi" and acronyms == {"ndwi"})
    if not acronyms or {"ndvi", "ndwi"} <= set(words):
        return False
    return meant != {algorithm}
