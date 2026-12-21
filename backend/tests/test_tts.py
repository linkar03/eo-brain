"""
Offline tests for eo_brain.api.tts: what is read aloud, the streamed audio
(header, fallback, truncation, abandoned streams), the cache and the errors.
The SDK client is a fake: no network, no FastAPI, no key.
"""

import asyncio
import logging
import os
from types import SimpleNamespace

import pytest

from eo_brain.api import tts, voice_models
from eo_brain.api.voice_models import VoiceError

SECRET = "SECRET spoken words"
WAV_HEADER = b"RIFF" + b"\x00" * 40


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("GEMINI_", "AGENT_", "MCP_")):
            monkeypatch.delenv(name)
    tts.cooldown.clear()
    tts.clear_cache()
    yield
    tts.cooldown.clear()
    tts.clear_cache()


class ApiError(Exception):
    def __init__(self, code=None):
        super().__init__(SECRET)
        self.code = code


def chunk(data):
    part = SimpleNamespace(inline_data=SimpleNamespace(data=data))
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])


EMPTY_CHUNKS = [
    SimpleNamespace(candidates=None), SimpleNamespace(candidates=[]),
    SimpleNamespace(candidates=[SimpleNamespace(content=None)]),
    SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=None))]),
    SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(
        parts=[SimpleNamespace(inline_data=None)]))]),
]


class FakeClient:
    """
    ``scripts``: model -> list of items: bytes (a chunk), a ready chunk, or an
    exception to raise at that point; an exception alone fails the request.
    """

    def __init__(self, scripts):
        self.scripts = scripts
        self.calls = []
        self.closed = []
        self.aio = SimpleNamespace(models=self)

    async def generate_content_stream(self, *, model, contents, config):
        self.calls.append((model, contents, config))
        script = self.scripts[model]
        if isinstance(script, BaseException):
            raise script

        async def stream():
            try:
                for item in script:
                    if isinstance(item, BaseException):
                        raise item
                    yield chunk(item) if isinstance(item, bytes) else item
            finally:
                self.closed.append(model)

        return stream()


def configure(monkeypatch, scripts):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_TTS_MODEL", "tts-a")
    monkeypatch.setenv("GEMINI_TTS_FALLBACK_MODEL", "tts-b")
    client = FakeClient(scripts)
    monkeypatch.setattr(voice_models, "voice_client", lambda: client)
    return client


def say(text="Ciao.", voice=None):
    """(voice, list of chunks)."""
    async def go():
        used, chunks = await tts.speak(text, voice)
        return used, [c async for c in chunks]

    return asyncio.run(go())


def error_of(text="Ciao.", voice=None):
    with pytest.raises(VoiceError) as e:
        say(text, voice)
    return e.value


# ---------------------------------------------------------------- request

def test_audio_is_streamed_in_order_with_the_request_settings(monkeypatch):
    client = configure(monkeypatch, {"tts-a": [*EMPTY_CHUNKS, b"one", b"two", b"three"]})
    assert say() == ("Charon", [b"one", b"two", b"three"])
    [(model, contents, config)] = client.calls
    assert (model, contents) == ("tts-a", "Ciao.")
    assert config.response_modalities == ["AUDIO"] and config.temperature == 0.0 and config.seed == 42
    assert config.speech_config.voice_config.prebuilt_voice_config.voice_name == "Charon"


def test_voices(monkeypatch):
    configure(monkeypatch, {"tts-a": [b"x"]})
    assert say(voice="Aoede")[0] == "Aoede"
    assert error_of(voice="Nobody").status == 400
    monkeypatch.setenv("GEMINI_TTS_VOICE", "Aoede")
    assert say(text="Altro.")[0] == "Aoede"
    monkeypatch.setenv("GEMINI_TTS_VOICE", "Nobody")
    assert tts.default_voice() == "Charon"


def test_markdown_urls_ids_and_sql_are_not_read(monkeypatch):
    client = configure(monkeypatch, {"tts-a": [b"x"]})
    say("**Fatto** per [Pisa](http://x/y).\nSELECT * FROM jobs\nhttp://host/tiles "
        "(job_id: 00000000-0000-0000-0000-000000000001)")
    assert client.calls[0][1] == "Fatto per Pisa."


def test_limits(monkeypatch):
    client = configure(monkeypatch, {"tts-a": [b"x"]})
    assert error_of("").status == 400 and error_of("http://only.a/url").status == 400
    error = error_of("a" * (tts.MAX_CHARS + 1))
    assert error.status == 400 and "600" in error.detail
    assert client.calls == []
    text = "a" * tts.MAX_CHARS
    say(text)
    assert client.calls[0][1] == text  # longer than the spoken-reply cut, and not cut
    say("b" * 500 + " https://example.com/" + "c" * 500)  # the limit applies to what is read


@pytest.mark.parametrize("env", [{}, {"GEMINI_API_KEY": "k"}, {"GEMINI_TTS_MODEL": "tts-a"}])
def test_not_configured_is_503(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert error_of().status == 503


# ---------------------------------------------------------------- the stream

@pytest.mark.parametrize("pieces", [
    [WAV_HEADER + b"pcm1", b"pcm2"],
    [b"RI", b"FF", b"\x00" * 30, b"\x00" * 10 + b"pcm1", b"pcm2"],
    [b"R", WAV_HEADER[1:], b"pcm1", b"pcm2"],
])
def test_a_wav_header_is_removed_even_when_split(monkeypatch, pieces):
    configure(monkeypatch, {"tts-a": pieces})
    assert say()[1] == [b"pcm1", b"pcm2"]


@pytest.mark.parametrize("first", [ApiError(500), [ApiError(500)], [], EMPTY_CHUNKS, [WAV_HEADER], [b"RIFF"]])
def test_no_audio_from_a_model_moves_to_the_next(monkeypatch, first):
    client = configure(monkeypatch, {"tts-a": first, "tts-b": [b"two"]})
    assert say()[1] == [b"two"]
    assert [c[0] for c in client.calls] == ["tts-a", "tts-b"]


def test_an_error_after_the_first_byte_truncates_and_is_not_cached(monkeypatch):
    client = configure(monkeypatch, {"tts-a": [b"one", ApiError(429)], "tts-b": [b"two"]})
    assert say()[1] == [b"one"]
    assert [c[0] for c in client.calls] == ["tts-a"] and not tts._cache
    assert say()[1] == [b"two"]  # tts-a is cooling down


def test_every_model_failing_is_a_502_raised_by_speak(monkeypatch, caplog):
    configure(monkeypatch, {"tts-a": ApiError(429), "tts-b": []})
    caplog.set_level(logging.DEBUG)

    async def go():
        with pytest.raises(VoiceError) as e:
            await tts.speak(SECRET)
        return e.value

    error = asyncio.run(go())
    assert error.status == 502
    assert error.detail == "Speech synthesis failed: the voice service did not answer. Try again."
    assert "SECRET" not in caplog.text and "test-key" not in caplog.text


def test_a_complete_stream_is_cached_by_voice_and_text(monkeypatch):
    client = configure(monkeypatch, {"tts-a": [b"one", b"two"]})
    say()
    assert say()[1] == [b"onetwo"] and len(client.calls) == 1
    say(voice="Aoede")
    say(text="Altro.")
    assert len(client.calls) == 3


def test_the_cache_drops_the_least_recently_used(monkeypatch):
    client = configure(monkeypatch, {"tts-a": [b"x"]})
    for i in range(tts.CACHE_MAX):
        say(f"Frase {i}.")
    say("Frase 0.")  # used again
    say("Una in piu.")
    assert len(tts._cache) == tts.CACHE_MAX
    assert ("Charon", "Frase 0.") in tts._cache and ("Charon", "Frase 1.") not in tts._cache
    assert len(client.calls) == tts.CACHE_MAX + 1


@pytest.mark.parametrize("read", [0, 1, 2])
def test_an_abandoned_stream_is_closed_and_not_cached(monkeypatch, read):
    client = configure(monkeypatch, {"tts-a": [b"one", b"two", b"three"]})

    async def go():
        _, chunks = await tts.speak("Ciao.")
        for _ in range(read):
            await chunks.__anext__()
        await chunks.aclose()
        assert client.closed == ["tts-a"]  # before the loop shuts down
        assert [c async for c in chunks] == []

    asyncio.run(go())
    assert not tts._cache


def test_a_cancelled_reader_closes_the_stream(monkeypatch):
    client = configure(monkeypatch, {"tts-a": []})

    async def go():
        stuck = asyncio.Event()

        async def stream():
            try:
                yield chunk(b"one")
                await stuck.wait()
            finally:
                client.closed.append("tts-a")

        async def generate(**kwargs):
            return stream()

        client.generate_content_stream = generate
        _, chunks = await tts.speak("Ciao.")
        await chunks.__anext__()
        reader = asyncio.create_task(chunks.__anext__())
        await asyncio.sleep(0)
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
        assert client.closed == ["tts-a"]

    asyncio.run(go())
    assert not tts._cache
