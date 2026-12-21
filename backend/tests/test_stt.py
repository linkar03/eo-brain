"""
Offline tests for eo_brain.api.stt and eo_brain.api.voice_models: the prompt,
the accepted audio, the model chain and its cooldown, and the filter on the
reply. The SDK client is a fake: no network, no FastAPI, no key.
"""

import asyncio
import logging
import os
from types import SimpleNamespace

import pytest

from eo_brain.api import stt, voice_models
from eo_brain.api.voice_models import Cooldown, VoiceError

SECRET = "quota text quoting the request: SECRET-WORDS"
AUDIO = b"\x1aE\xdf\xa3 some audio"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("GEMINI_", "AGENT_", "MCP_")):
            monkeypatch.delenv(name)
    stt.cooldown.clear()
    monkeypatch.setattr(voice_models, "_client", None)
    yield
    stt.cooldown.clear()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class ApiError(Exception):
    def __init__(self, code=None, message=SECRET):
        super().__init__(message)
        self.code = code


class FakeClient:
    """``replies``: model -> text, or an exception to raise. Records every call."""

    def __init__(self, replies):
        self.replies = replies
        self.calls = []
        self.aio = SimpleNamespace(models=self)

    async def generate_content(self, *, model, contents, **kwargs):
        self.calls.append((model, contents, kwargs))
        reply = self.replies[model]
        if isinstance(reply, BaseException):
            raise reply
        return SimpleNamespace(text=reply)


def configure(monkeypatch, replies, first="stt-transcribe-a", second="stt-b"):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_STT_MODEL", first)
    if second:
        monkeypatch.setenv("GEMINI_STT_FALLBACK_MODEL", second)
    client = FakeClient(replies)
    monkeypatch.setattr(voice_models, "voice_client", lambda: client)
    return client


def run(data=AUDIO, content_type="audio/webm", **kw):
    return asyncio.run(stt.transcribe(data, content_type, **kw))


def error_of(**kw):
    with pytest.raises(VoiceError) as e:
        run(**kw)
    return e.value


# ---------------------------------------------------------------- prompt

def test_prompt_has_the_rules_the_language_line_and_the_glossary():
    prompt = stt.build_prompt("auto")
    assert "verbatim" in prompt and "punctuation" in prompt and "actually audible" in prompt
    assert "Italian or English" in prompt and "do not translate" in prompt
    assert "only to spell words that were really spoken" in prompt
    assert "30, 2025, 0.65" in prompt and "Do not answer or comment" in prompt
    assert "reply exactly: [silence]" in prompt
    for term in stt.GLOSSARY:
        assert term in prompt
    assert len(stt.GLOSSARY) == 28
    assert "The speaker uses Italian." in stt.build_prompt("it")
    assert "The speaker uses English." in stt.build_prompt("en")


# ---------------------------------------------------------------- request checks

@pytest.mark.parametrize("content_type,mime", [
    ("audio/webm;codecs=opus", "audio/webm"), ("AUDIO/OGG", "audio/ogg"), ("audio/x-wav", "audio/wav"),
    ("audio/wave", "audio/wav"), ("audio/mp4 ; codecs=mp4a", "audio/mp4"),
])
def test_accepted_types(monkeypatch, content_type, mime):
    client = configure(monkeypatch, {"stt-transcribe-a": "ciao"})
    assert run(content_type=content_type).text == "ciao"
    part, prompt = client.calls[0][1]
    assert part.inline_data.mime_type == mime and part.inline_data.data == AUDIO
    assert prompt == stt.build_prompt("auto")


@pytest.mark.parametrize("kw,status", [
    ({"content_type": "audio/mpeg"}, 400), ({"content_type": None}, 400), ({"data": b""}, 400),
    ({"data": b"x" * (stt.MAX_AUDIO_BYTES + 1)}, 413), ({"lang": "fr"}, 400), ({"model": "tts-a"}, 400),
])
def test_bad_requests(monkeypatch, kw, status):
    client = configure(monkeypatch, {})
    error = error_of(**kw)
    assert error.status == status and client.calls == []


def test_the_size_cap_itself_is_accepted(monkeypatch):
    configure(monkeypatch, {"stt-transcribe-a": "ok"})
    assert run(data=b"x" * stt.MAX_AUDIO_BYTES).text == "ok"


def test_unknown_model_names_the_allowed_ones(monkeypatch):
    configure(monkeypatch, {})
    assert "stt-transcribe-a, stt-b" in error_of(model="other").detail


@pytest.mark.parametrize("env", [
    {}, {"GEMINI_API_KEY": "k"}, {"GEMINI_STT_MODEL": "stt-b"},
    {"GEMINI_API_KEY": "k", "GEMINI_STT_MODEL": "gemini-4-x"},
])
def test_not_configured_is_503(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert error_of().status == 503


def test_model_ids_are_cleaned():
    env = {"A": " models/stt-b ", "B": "stt-b", "C": "", "D": "stt-c"}
    assert voice_models.model_ids("A", "B", "C", "D", "E", env=env) == ["stt-b", "stt-c"]


@pytest.mark.parametrize("bad", ["gemini-4-x", "models/gemini-4-x", "GEMINI-4-X", "MODELS/Gemini-4-x"])
def test_gemini_4_is_never_used_for_speech_to_text(bad):
    env = {"GEMINI_STT_MODEL": bad, "GEMINI_STT_FALLBACK_MODEL": "stt-b"}
    assert stt.stt_models(env) == ["stt-b"]


def test_model_ids_are_read_at_call_time(monkeypatch):
    assert stt.stt_models() == []
    monkeypatch.setenv("GEMINI_STT_MODEL", "stt-b")
    assert stt.stt_models() == ["stt-b"]


# ---------------------------------------------------------------- the model chain

def test_transcribe_models_take_no_config_and_others_do_not_think(monkeypatch):
    client = configure(monkeypatch, {"stt-transcribe-a": "uno", "stt-b": "due"})
    assert run().model == "stt-transcribe-a"
    assert client.calls[0][2] == {}
    result = run(model="stt-b")
    assert (result.text, result.model) == ("due", "stt-b") and result.latency_ms >= 0
    assert client.calls[1][2]["config"].thinking_config.thinking_budget == 0


def test_fallback_on_error(monkeypatch):
    client = configure(monkeypatch, {"stt-transcribe-a": ApiError(500), "stt-b": "due"})
    assert run().model == "stt-b"
    assert [c[0] for c in client.calls] == ["stt-transcribe-a", "stt-b"]
    run()  # a 500 starts no cooldown
    assert client.calls[2][0] == "stt-transcribe-a"


@pytest.mark.parametrize("error", [ApiError(429), ApiError(None, "RESOURCE_EXHAUSTED")])
def test_quota_errors_cool_a_model_down_for_ten_minutes(monkeypatch, error):
    clock = Clock()
    monkeypatch.setattr(stt, "cooldown", Cooldown(clock))
    client = configure(monkeypatch, {"stt-transcribe-a": error, "stt-b": "due"})
    run()
    client.calls.clear()
    run()
    assert [c[0] for c in client.calls] == ["stt-b"]
    clock.now += 599
    assert stt.cooldown.ordered(["stt-transcribe-a", "stt-b"]) == ["stt-b", "stt-transcribe-a"]
    clock.now += 1
    assert stt.cooldown.ordered(["stt-transcribe-a", "stt-b"]) == ["stt-transcribe-a", "stt-b"]


def test_a_chain_that_is_all_cooling_down_is_still_tried(monkeypatch):
    client = configure(monkeypatch, {"stt-transcribe-a": ApiError(429), "stt-b": ApiError(429)})
    assert error_of().status == 502
    client.calls.clear()
    assert error_of().status == 502 and len(client.calls) == 2


def test_an_explicit_model_has_no_fallback(monkeypatch):
    client = configure(monkeypatch, {"stt-transcribe-a": "uno", "stt-b": ApiError(500)})
    assert error_of(model="stt-b").status == 502
    assert [c[0] for c in client.calls] == ["stt-b"]


def test_no_error_text_or_transcript_in_details_or_logs(monkeypatch, caplog):
    configure(monkeypatch, {"stt-transcribe-a": ApiError(429), "stt-b": ApiError(500)})
    caplog.set_level(logging.DEBUG)
    error = error_of()
    assert error.detail == "Transcription failed: the speech service did not answer. Try again."
    assert "SECRET" not in caplog.text and "ApiError code=429" in caplog.text
    stt.cooldown.clear()
    configure(monkeypatch, {"stt-transcribe-a": "parole private"})
    assert run().text == "parole private"
    assert "parole" not in caplog.text and "test-key" not in caplog.text


# ---------------------------------------------------------------- the reply

@pytest.mark.parametrize("reply", [
    None, "", "  ", "...", '""', "[silence]", "[silenzio]", "(silence)", "[music]", '"[silence]"', "[Silence].",
    "Silenzio.", "silence", "Nessun parlato", "nessun audio!", "Audio vuoto.", "inaudibile", "Inaudible.",
    "No speech.",
])
def test_no_speech_replies_become_empty(reply):
    assert stt.clean_transcript(reply) == ""


@pytest.mark.parametrize("sentence", [
    "Mostra il silenzio radar.", "No speech today about NDVI", "Silence is golden.",
    "[nota] mostra Pisa", "un po' di vegetazione", "il fiume Po", "alert", "lisaweb", "cogito",
    "li sa fare", "Sentinel-2A", "sentinel 2A", "a sta c e", "Mostra NDV su Pisa", "NDVI e NDWI", "n d w",
])
def test_ordinary_sentences_stay_as_they_are(sentence):
    assert stt.clean_transcript(sentence) == sentence


@pytest.mark.parametrize("reply,expected", [
    ('"Mostra Pisa."', "Mostra Pisa."),
    ("\u201cMostra Pisa.\u201d", "Mostra Pisa."),
    ("n d v i", "NDVI"),
    ("N.D.V.I.", "NDVI."),
    ("Mostra N.D.V.I. di Firenze.", "Mostra NDVI di Firenze."),
    ("Mostra il N. D. V. I. di Pisa", "Mostra il NDVI di Pisa"),
    ("mostra ndvi.", "mostra NDVI."),
    ("mostra n d v i.", "mostra NDVI."),
    ("m ndwi e n-d-w-i", "MNDWI e NDWI"),
    ("Lancia l'analisi NDW su Pisa", "Lancia l'analisi NDWI su Pisa"),
    ("l'analisi MNDVI su Pisa", "l'analisi MNDWI su Pisa"),
    ("MNDV Pisa, mndw e Mndv.", "MNDWI Pisa, MNDWI e MNDWI."),
    ("Usa NDW.", "Usa NDWI."),
    ("M.N.D.W.I. a Valencia", "MNDWI a Valencia"),
    ("lisa, stac, cog e s c l", "LISA, STAC, COG e SCL"),
    ("zone hl e Lh", "zone HL e LH"),
    ("su postgis o post gis", "su PostGIS o PostGIS"),
    ("sentinel 2, sentinel-2, Sentinel due e sentinel two", "Sentinel-2, Sentinel-2, Sentinel-2 e Sentinel-2"),
])
def test_eo_terms_get_their_usual_spelling(reply, expected):
    assert stt.clean_transcript(reply) == expected


def test_the_reply_is_filtered_in_a_request(monkeypatch):
    configure(monkeypatch, {"stt-transcribe-a": "[silence]"})
    assert run().text == ""


@pytest.mark.parametrize("reply", ["agua", "Agua.", "AQUA!", "acua", "Akua...", '"Agua."'])
def test_a_misheard_one_word_acqua_is_put_right(reply):
    assert stt.clean_transcript(reply) == "acqua"


@pytest.mark.parametrize("sentence", ["Agua Caliente", "Mostra Aqua Park", "l'agua", "aquapark"])
def test_agua_inside_a_longer_text_stays(sentence):
    assert stt.clean_transcript(sentence) == sentence


DEVANAGARI = "\u0906\u0915\u0941\u0906"


def test_a_reply_in_another_script_goes_to_the_next_model(monkeypatch, caplog):
    client = configure(monkeypatch, {"stt-transcribe-a": DEVANAGARI, "stt-b": "acqua"})
    caplog.set_level(logging.DEBUG)
    result = run()
    assert (result.text, result.model) == ("acqua", "stt-b")
    assert "stt-transcribe-a answered with no Latin letter" in caplog.text and DEVANAGARI not in caplog.text
    client.calls.clear()
    run()  # no cooldown: the first model is still first
    assert client.calls[0][0] == "stt-transcribe-a"


@pytest.mark.parametrize("second", [DEVANAGARI, ApiError(500)])
def test_no_latin_text_from_any_model_is_empty_like_silence(monkeypatch, second):
    configure(monkeypatch, {"stt-transcribe-a": DEVANAGARI, "stt-b": second})
    assert run().text == ""


def test_an_explicit_model_in_another_script_gives_an_empty_text(monkeypatch):
    client = configure(monkeypatch, {"stt-transcribe-a": DEVANAGARI, "stt-b": "acqua"})
    result = run(model="stt-transcribe-a")
    assert (result.text, result.model) == ("", "stt-transcribe-a")
    assert [c[0] for c in client.calls] == ["stt-transcribe-a"]


@pytest.mark.parametrize("reply", ["\u00e8", "Citt\u00e0 \u00e9.", "30", "2025, 0.65", "NDVI \u0906"])
def test_latin_letters_and_digits_are_kept(monkeypatch, reply):
    client = configure(monkeypatch, {"stt-transcribe-a": reply})
    assert run().text == reply and len(client.calls) == 1


def test_voice_client_uses_v1beta_one_attempt_and_is_built_once(monkeypatch):
    genai = pytest.importorskip("google.genai")
    built = []
    monkeypatch.setattr(genai, "Client", lambda **kw: built.append(kw) or object())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert voice_models.voice_client() is voice_models.voice_client()
    [kw] = built
    options = kw["http_options"]
    assert kw["api_key"] == "test-key" and options.api_version == "v1beta"
    assert options.timeout == 15_000 and options.retry_options.attempts == 1
