"""
eo_brain/api/stt.py - Speech-to-text for the voice input.

One request per recording. The model ids come from GEMINI_STT_MODEL and
GEMINI_STT_FALLBACK_MODEL; gemini-4 ids are never used here, because they
invent speech on silence. The reply is filtered for "no speech" answers and
the EO terms get their usual spelling. Audio and transcripts are not logged.
Importing this module needs neither FastAPI nor google-genai.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional

from eo_brain.api import voice_models
from eo_brain.api.voice_models import Cooldown, VoiceError

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 10 * 1024 * 1024
AUDIO_TYPES = ("audio/webm", "audio/ogg", "audio/wav", "audio/mp4")
_TYPE_ALIASES = {"audio/x-wav": "audio/wav", "audio/wave": "audio/wav"}
LANGS = ("auto", "it", "en")
GLOSSARY = (
    "Sentinel-2", "Landsat", "NDVI", "NDWI", "MNDWI", "LISA", "Moran", "HL", "LH", "PostGIS", "STAC",
    "COG", "SCL", "Toscana", "Fiesole", "Casentino", "Firenze", "Pisa", "Valencia", "Po",
    "copertura nuvolosa", "riflettanza", "ettari", "allagamenti", "anomalie vegetazione",
    "watch", "suspect", "alert",
)
_LANGUAGE_LINES = {
    "auto": "The speaker uses Italian or English: write in the language spoken, do not translate.",
    "it": "The speaker uses Italian.",
    "en": "The speaker uses English.",
}

cooldown = Cooldown()


@dataclass(frozen=True)
class Transcript:
    text: str
    model: str
    latency_ms: int


def build_prompt(lang: str) -> str:
    return "\n".join((
        "Transcribe verbatim, with correct punctuation, only the human speech that is actually audible.",
        _LANGUAGE_LINES[lang],
        "Glossary, only to spell words that were really spoken: " + ", ".join(GLOSSARY) + ".",
        "Write numbers in digits (for example 30, 2025, 0.65).",
        "Do not answer or comment on what is said.",
        "If there is no human voice (silence, noise, hiss), reply exactly: [silence]",
    ))


def stt_models(env: Optional[Mapping[str, str]] = None) -> List[str]:
    models = voice_models.model_ids("GEMINI_STT_MODEL", "GEMINI_STT_FALLBACK_MODEL", env=env)
    return [m for m in models if not m.lower().split("/")[-1].startswith("gemini-4")]


def no_thinking() -> Any:
    """Config for the general models: transcription needs no reasoning, and it adds latency."""
    from google.genai import types

    return types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_budget=0))


# -- The reply --

_QUOTES = {'"': '"', "'": "'", "\u201c": "\u201d", "\u2018": "\u2019", "\u00ab": "\u00bb"}
_ANNOTATION = re.compile(r"[\[(][^\[\]()]*[\])]\s*[.!?]?")
_NO_SPEECH = re.compile(
    r"(silenzio|silence|nessun parlato|nessun audio|audio vuoto|inaudibile|inaudible|no speech)"
    r"\s*[.!?\u2026]*", re.I,
)


def _spelt(term: str) -> str:
    """The term written solid, or spelt out with a space, dot or hyphen between every letter."""
    return term + "|" + r"(?:\.\s?|[\s-])".join(term)


# A separator between every letter or none: "li sa" are two Italian words, not LISA.
# The second group is a full stop right after the term.
_ACRONYMS = [
    (term, re.compile(rf"(?<!\w)((?:{pattern}))(?!\w)(\.?)", re.I))
    for term, pattern in (
        ("MNDWI", _spelt("MNDWI") + r"|M[\s.-]+NDWI"),
        ("NDVI", _spelt("NDVI")),
        ("NDWI", _spelt("NDWI")),
        ("LISA", _spelt("LISA")),
        ("STAC", _spelt("STAC")),
        ("COG", _spelt("COG")),
        ("SCL", _spelt("SCL")),
    )
]
_WORDS = (
    # Near misses the speech models return. None is a term of the app and only one term fits each.
    # "NDV" is left as heard: it could be NDVI or NDWI.
    (re.compile(r"(?<!\w)(?:mndv|mndvi|mndw)(?!\w)", re.I), "MNDWI"),
    (re.compile(r"(?<!\w)ndw(?!\w)", re.I), "NDWI"),
    (re.compile(r"(?<!\w)(hl|lh)(?!\w)", re.I), lambda m: m.group(1).upper()),
    (re.compile(r"(?<!\w)post[\s-]?gis(?!\w)", re.I), "PostGIS"),
    (re.compile(r"(?<!\w)sentinel[\s-]?(?:2|due|two)(?!\w|[.,]\d)", re.I), "Sentinel-2"),
)


# A one-word "Acqua." comes back like this (measured 2026-12-21, synthetic speech,
# both models), and it is the natural answer to "vegetation or water?". Only as
# the whole text: "Agua Caliente" is a place.
_WATER_MISHEARD = re.compile(r"(?:agua|aqua|acua|akua)\s*[.!?\u2026]*", re.I)


def _wrong_script(text: str) -> bool:
    """Letters, but not one Latin: speech in Italian or English is never written so."""
    letters = [ch for ch in text if ch.isalpha()]
    return bool(letters) and not any("LATIN" in unicodedata.name(ch, "") for ch in letters)


def _acronym(term: str, match: "re.Match[str]") -> str:
    """``term`` in place of the match; a dotted form ("N.D.V.I.") also takes its own last dot."""
    dot = match.group(2)
    if dot and "." in match.group(1):
        # That dot also ends the sentence when nothing, or a capital letter, follows.
        rest = match.string[match.end():].lstrip()
        if rest and not rest[0].isupper():
            dot = ""
    return term + dot


def clean_transcript(text: Optional[str]) -> str:
    """The reply as a transcript: "" when it says there was no speech, EO terms spelt as usual."""
    out = (text or "").strip()
    while len(out) >= 2 and _QUOTES.get(out[0]) == out[-1] and out[-1] not in out[1:-1]:
        out = out[1:-1].strip()
    if not re.search(r"\w", out) or _ANNOTATION.fullmatch(out) or _NO_SPEECH.fullmatch(out):
        return ""
    if _WATER_MISHEARD.fullmatch(out):
        return "acqua"
    for term, pattern in _ACRONYMS:
        out = pattern.sub(lambda m, term=term: _acronym(term, m), out)
    for pattern, replacement in _WORDS:
        out = pattern.sub(replacement, out)
    return out


# -- The request --

async def transcribe(
    data: bytes, content_type: Optional[str], *, model: Optional[str] = None, lang: str = "auto"
) -> Transcript:
    """The words spoken in ``data``. Raises VoiceError."""
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    mime = _TYPE_ALIASES.get(mime, mime)
    if mime not in AUDIO_TYPES:
        raise VoiceError(400, f"Unsupported audio type. Send one of: {', '.join(AUDIO_TYPES)}.")
    if not data:
        raise VoiceError(400, "The audio is empty.")
    if len(data) > MAX_AUDIO_BYTES:
        raise VoiceError(413, f"The audio is larger than {MAX_AUDIO_BYTES // (1024 * 1024)} MB.")
    if lang not in LANGS:
        raise VoiceError(400, f"lang must be one of: {', '.join(LANGS)}.")
    models = stt_models()
    if not voice_models.api_key_set() or not models:
        raise VoiceError(503, "Speech-to-text is not configured on this server.")
    if model is not None and model not in models:
        raise VoiceError(400, f"Unknown model. Allowed: {', '.join(models)}.")

    from google.genai import types  # lazy: optional dependency

    started = time.perf_counter()
    client = voice_models.voice_client()
    contents = [types.Part.from_bytes(data=data, mime_type=mime), build_prompt(lang)]
    unreadable = None  # the model that answered in another script
    for candidate in [model] if model is not None else cooldown.ordered(models):
        # The transcription models take no config.
        kwargs = {} if "transcribe" in candidate else {"config": no_thinking()}
        try:
            response = await client.aio.models.generate_content(model=candidate, contents=contents, **kwargs)
            reply = response.text
        except Exception as exc:
            cooldown.failed("stt", candidate, exc)
            continue
        ms = round((time.perf_counter() - started) * 1000)
        logger.info(f"stt model={candidate} ms={ms}")
        text = clean_transcript(reply)
        if _wrong_script(text):
            # Not a quota problem: no cooldown. The text is never logged.
            logger.warning(f"stt model={candidate} answered with no Latin letter")
            unreadable = candidate
            continue
        return Transcript(text=text, model=candidate, latency_ms=ms)
    if unreadable is not None:
        # As for silence: nothing usable was heard.
        return Transcript(text="", model=unreadable, latency_ms=round((time.perf_counter() - started) * 1000))
    raise VoiceError(502, "Transcription failed: the speech service did not answer. Try again.")
