"""
eo_brain/api/tts.py - Text-to-speech, streamed as it is generated.

The model ids come from GEMINI_TTS_MODEL and GEMINI_TTS_FALLBACK_MODEL. The
audio is 16-bit mono PCM at 24 kHz without a header. The first chunk is
awaited before the reply starts, so a failure is still an HTTP error. Short
replies repeat, so complete ones are kept in a small in-memory cache. Spoken
text is not logged. Importing this module needs neither FastAPI nor google-genai.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections import OrderedDict
from typing import Any, AsyncGenerator, AsyncIterator, List, Mapping, Optional, Sequence, Tuple

from eo_brain.agent.spoken import prepare_spoken_text
from eo_brain.api import voice_models
from eo_brain.api.voice_models import Cooldown, VoiceError

logger = logging.getLogger(__name__)

VOICES = ("Charon", "Aoede")
SAMPLE_RATE = 24_000
MEDIA_TYPE = "audio/pcm; rate=24000"
MAX_CHARS = 600
CACHE_MAX = 64
_WAV_HEADER_BYTES = 44
_FAILED = "Speech synthesis failed: the voice service did not answer. Try again."

cooldown = Cooldown()
_cache: "OrderedDict[Tuple[str, str], bytes]" = OrderedDict()


def clear_cache() -> None:
    _cache.clear()


def tts_models(env: Optional[Mapping[str, str]] = None) -> List[str]:
    return voice_models.model_ids("GEMINI_TTS_MODEL", "GEMINI_TTS_FALLBACK_MODEL", env=env)


def default_voice(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    voice = (env.get("GEMINI_TTS_VOICE") or "").strip()
    return voice if voice in VOICES else VOICES[0]


def _audio_of(chunk: Any) -> List[bytes]:
    """The audio in one streamed chunk; a chunk may carry none."""
    candidates = getattr(chunk, "candidates", None)
    content = getattr(candidates[0], "content", None) if candidates else None
    found = []
    for part in getattr(content, "parts", None) or []:
        data = getattr(getattr(part, "inline_data", None), "data", None)
        if data:
            found.append(data)
    return found


async def _pcm(stream: Any) -> AsyncGenerator[bytes, None]:
    """The stream's audio without the WAV header some replies start with, however it is split."""
    head: Optional[bytes] = b""  # None once the start of the stream has been decided
    async for chunk in stream:
        for data in _audio_of(chunk):
            if head is not None:
                head += data
                if head[:4] == b"RIFF":
                    if len(head) < _WAV_HEADER_BYTES:
                        continue
                    data = head[_WAV_HEADER_BYTES:]
                elif b"RIFF".startswith(head):
                    continue
                else:
                    data = head
                head = None
            if data:
                yield data
    if head and head[:4] != b"RIFF":
        yield head


async def _synthesize(voice: str, text: str, models: Sequence[str]) -> AsyncGenerator[bytes, None]:
    key = (voice, text)
    cached = _cache.get(key)
    if cached is not None:
        _cache.move_to_end(key)
        yield cached
        return

    from google.genai import types  # lazy: optional dependency

    client = voice_models.voice_client()
    config = types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))),
        temperature=0.0,
        seed=42,
    )
    for model in cooldown.ordered(models):
        sent: List[bytes] = []
        started = time.perf_counter()
        try:
            stream = await client.aio.models.generate_content_stream(model=model, contents=text, config=config)
            try:
                async for data in _pcm(stream):
                    sent.append(data)
                    yield data
            finally:
                # Also when the listener stops early: do not leave the request running.
                close = getattr(stream, "aclose", None)
                if close is not None:
                    with contextlib.suppress(Exception):
                        await close()
        except Exception as exc:
            cooldown.failed("tts", model, exc)
            if sent:
                return  # truncated audio: another model would start over mid-sentence
            continue
        if sent:
            _cache[key] = b"".join(sent)
            while len(_cache) > CACHE_MAX:
                _cache.popitem(last=False)
            logger.info(f"tts model={model} ms={round((time.perf_counter() - started) * 1000)}")
            return
        logger.warning(f"tts model {model} returned no audio")
    raise VoiceError(502, _FAILED)


class _Audio:
    """The first chunk, already received, then the rest. ``aclose`` stops the synthesis."""

    def __init__(self, first: bytes, rest: AsyncGenerator[bytes, None]):
        self._first: Optional[bytes] = first
        self._rest = rest

    def __aiter__(self) -> "_Audio":
        return self

    async def __anext__(self) -> bytes:
        if self._first is not None:
            first, self._first = self._first, None
            return first
        return await self._rest.__anext__()

    async def aclose(self) -> None:
        # Not a generator itself: closing one that never started would leave ``_rest`` open.
        self._first = None
        await self._rest.aclose()


async def speak(text: str, voice: Optional[str] = None) -> Tuple[str, AsyncIterator[bytes]]:
    """(voice used, PCM chunks). Raises VoiceError, also when no model produces a first chunk."""
    # Cleaned but never cut: markdown, URLs, IDs and SQL are not read aloud.
    spoken = prepare_spoken_text(text or "", max_chars=len(text or ""))
    if not spoken:
        raise VoiceError(400, "There is nothing to read aloud.")
    if len(spoken) > MAX_CHARS:
        raise VoiceError(400, f"The text is longer than {MAX_CHARS} characters.")
    voice = voice or default_voice()
    if voice not in VOICES:
        raise VoiceError(400, f"Unknown voice. Allowed: {', '.join(VOICES)}.")
    models = tts_models()
    if not voice_models.api_key_set() or not models:
        raise VoiceError(503, "Speech synthesis is not configured on this server.")
    chunks = _synthesize(voice, spoken, models)
    first = await chunks.__anext__()
    return voice, _Audio(first, chunks)
