#!/usr/bin/env python3
"""
scripts/check_models.py - which Gemini models answer on the key in .env.

One small request per model:

  chat  GEMINI_MODEL + GEMINI_FALLBACK_MODELS (unset = the app's defaults in
        backend/eo_brain/agent/providers/gemini.py): asks for a one-word reply.
  stt   GEMINI_STT_MODEL + GEMINI_STT_FALLBACK_MODEL: sends one second of
        generated silence (WAV) with a transcription prompt and reports whether
        the model stays silent or invents speech. gemini-4-* ids are never
        probed for speech-to-text: they hallucinate on silence.
  tts   GEMINI_TTS_MODEL + GEMINI_TTS_FALLBACK_MODEL, voice GEMINI_TTS_VOICE
        (empty = Charon): streams a short sentence and reports the audio MIME
        type, the bytes received and the time to the first chunk.

Chat goes through the SDK's default API version, as the app's provider does.
STT, TTS and --list go through v1beta: on the default (v1) the speech models
are not listed, a transcribe model answers 404 and speechConfig is rejected
(observed with google-genai 3.6.1).

--list prints the models the key can see (no generation request), to pick ids
from; --chat/--stt/--tts MODEL probe more ids without editing .env.

Variables come from the environment, else from .env at the repository root.
GEMINI_API_KEY is never printed: error texts are redacted before printing.
Without a key the script says so and exits 0. Exit status 1 = at least one
probed model failed.

    python scripts/check_models.py
    python scripts/check_models.py --list
    python scripts/check_models.py --only tts --tts <model-id> --voice Aoede
"""

from __future__ import annotations

import argparse
import io
import os
import re
import sys
import time
import wave
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))

from eo_brain.agent.providers.gemini import model_chain_from_env  # noqa: E402

KINDS = ("chat", "stt", "tts")
VOICE_API_VERSION = "v1beta"
DEFAULT_VOICE = "Charon"
STT_EXCLUDED_PREFIX = "gemini-4"
CHAT_PROMPT = "Reply with the single word OK."
STT_PROMPT = (
    "Transcribe verbatim, in its own language (Italian or English), only the human speech "
    "that is audible in the audio. Do not answer or comment. If there is no human voice "
    "(silence, noise, hiss), reply exactly: [silence]"
)
TTS_TEXT = "Prova di sintesi vocale."
SILENCE_RE = re.compile(
    r"[\[(]?\s*(silence|silenzio|no speech|nessun parlato)\s*[\])]?[.!]?", re.IGNORECASE
)
MAX_DETAIL = 160


# -- configuration -----------------------------------------------------------

def read_env_file(path: Path) -> Dict[str, str]:
    """KEY=VALUE lines of a .env file; comments, blanks and malformed lines are skipped."""
    values: Dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key.strip()] = value
    return values


def setting_reader(file_values: Dict[str, str]) -> Callable[[str], str]:
    """A non-empty environment variable wins over the same name in .env."""
    def get(name: str) -> str:
        return (os.environ.get(name) or file_values.get(name) or "").strip()
    return get


def bare(model: str) -> str:
    return model.strip().removeprefix("models/")


def unique(models: Iterable[str]) -> List[str]:
    return [m for m in dict.fromkeys(bare(m) for m in models) if m]


def split_stt(models: Sequence[str]) -> Tuple[List[str], List[str]]:
    """(probed, excluded): gemini-4-* never does speech-to-text."""
    names = unique(models)
    return (
        [m for m in names if not m.startswith(STT_EXCLUDED_PREFIX)],
        [m for m in names if m.startswith(STT_EXCLUDED_PREFIX)],
    )


# -- output ------------------------------------------------------------------

def redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    text = " ".join(text.split())
    return text if len(text) <= MAX_DETAIL else text[: MAX_DETAIL - 3] + "..."


def describe_error(exc: BaseException, secrets: Sequence[str]) -> str:
    code = getattr(exc, "code", None)
    head = f"{type(exc).__name__} {code}" if code is not None else type(exc).__name__
    return redact(f"{head}: {exc}", secrets)


def row(kind: str, model: str, result: str, ms: object, detail: str) -> str:
    return f"{kind:<5} {model:<34} {result:<7} {'-' if ms is None else ms:>6}  {detail}"


# -- probes ------------------------------------------------------------------

def silence_wav(seconds: float = 1.0, rate: int = 16_000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


def is_silence(text: Optional[str]) -> bool:
    t = (text or "").strip().strip("\"'").strip()
    return not re.search(r"\w", t) or SILENCE_RE.fullmatch(t) is not None


def probe_chat(client, model: str) -> Tuple[str, str]:
    r = client.models.generate_content(model=model, contents=CHAT_PROMPT)
    return "ok", f"reply {(r.text or '').strip()[:40]!r}"


def probe_stt(client, types, model: str) -> Tuple[str, str]:
    # Same call shape the voice endpoint is planned to use: "transcribe" models
    # take no config, the others run without thinking.
    kwargs = {} if "transcribe" in model else {
        "config": types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_budget=0))
    }
    audio = types.Part.from_bytes(data=silence_wav(), mime_type="audio/wav")
    r = client.models.generate_content(model=model, contents=[audio, STT_PROMPT], **kwargs)
    text = (r.text or "").strip()
    if is_silence(text):
        return "ok", f"1 s of silence -> {text[:40]!r} (no speech invented)"
    return "warn", f"1 s of silence -> {text[:60]!r} (invented speech)"


def probe_tts(client, types, model: str, voice: str) -> Tuple[str, str]:
    speech = types.SpeechConfig(
        voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))
    )
    config = types.GenerateContentConfig(response_modalities=["AUDIO"], speech_config=speech)
    t0 = time.monotonic()
    first_ms: Optional[int] = None
    mime, total, riff = "", 0, False
    for chunk in client.models.generate_content_stream(model=model, contents=TTS_TEXT, config=config):
        content = chunk.candidates[0].content if chunk.candidates else None
        for part in (content.parts if content else None) or []:
            data = part.inline_data.data if part.inline_data else None
            if not data:
                continue
            if first_ms is None:
                first_ms = round((time.monotonic() - t0) * 1000)
                mime = part.inline_data.mime_type or "?"
                riff = data.startswith(b"RIFF")
            total += len(data)
    if not total:
        return "fail", "stream ended without audio"
    wav = ", WAV header" if riff else ""
    return "ok", f"voice {voice}, {mime}{wav}, {total} bytes, first chunk {first_ms} ms"


def run_probe(fn: Callable[[], Tuple[str, str]], secrets: Sequence[str]) -> Tuple[str, Optional[int], str]:
    t0 = time.monotonic()
    try:
        result, detail = fn()
    except Exception as exc:  # report every failure and go on with the next model
        return "fail", round((time.monotonic() - t0) * 1000), describe_error(exc, secrets)
    return result, round((time.monotonic() - t0) * 1000), detail


def list_models(client, secrets: Sequence[str]) -> int:
    try:
        models = sorted(client.models.list(), key=lambda m: m.name or "")
    except Exception as exc:
        print(f"model list failed: {describe_error(exc, secrets)}")
        return 1
    for m in models:
        name = bare(m.name or "?")
        actions = ",".join(m.supported_actions or [])
        note = "  (never for STT)" if name.startswith(STT_EXCLUDED_PREFIX) else ""
        print(f"{name:<44} {actions}{note}")
    print(f"\n{len(models)} models visible to this key ({VOICE_API_VERSION})")
    return 0


# -- main --------------------------------------------------------------------

def parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Probe the Gemini chat, STT and TTS models configured in .env.")
    p.add_argument("--env-file", type=Path, default=REPO / ".env", help="default: .env at the repository root")
    p.add_argument("--list", action="store_true", help="list the models the key can see and exit")
    p.add_argument("--only", action="append", choices=KINDS, help="probe only this kind (repeatable)")
    p.add_argument("--chat", action="append", default=[], metavar="MODEL", help="extra chat model id to probe")
    p.add_argument("--stt", action="append", default=[], metavar="MODEL", help="extra STT model id to probe")
    p.add_argument("--tts", action="append", default=[], metavar="MODEL", help="extra TTS model id to probe")
    p.add_argument("--voice", help=f"TTS voice (default: GEMINI_TTS_VOICE, else {DEFAULT_VOICE})")
    p.add_argument("--timeout", type=float, default=30.0, help="seconds per request (default 30)")
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    get = setting_reader(read_env_file(args.env_file))
    key = get("GEMINI_API_KEY")
    source = str(args.env_file) if args.env_file.is_file() else "no .env file read"
    if not key:
        print(f"GEMINI_API_KEY is not set ({source}): nothing to probe.")
        print("Put the key in .env (see .env.example) and run again.")
        return 0

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        print("google-genai is not installed: pip install -r requirements-ci.txt")
        return 1

    secrets = [key]

    def make_client(api_version: Optional[str] = None):
        return genai.Client(
            api_key=key,
            http_options=types.HttpOptions(
                api_version=api_version,
                timeout=int(args.timeout * 1000),
                retry_options=types.HttpRetryOptions(attempts=1),  # one try: report a failure, do not hide it
            ),
        )

    client, voice_client = make_client(), make_client(VOICE_API_VERSION)
    print(f"settings: {source}; GEMINI_API_KEY is set (value not shown)")
    if args.list:
        return list_models(voice_client, secrets)

    kinds = args.only or list(KINDS)
    chat = unique([*model_chain_from_env({
        "GEMINI_MODEL": get("GEMINI_MODEL"),
        "GEMINI_FALLBACK_MODELS": get("GEMINI_FALLBACK_MODELS"),
    }), *args.chat])
    stt, stt_excluded = split_stt([get("GEMINI_STT_MODEL"), get("GEMINI_STT_FALLBACK_MODEL"), *args.stt])
    tts = unique([get("GEMINI_TTS_MODEL"), get("GEMINI_TTS_FALLBACK_MODEL"), *args.tts])
    voice = args.voice or get("GEMINI_TTS_VOICE") or DEFAULT_VOICE

    print(row("kind", "model", "result", "ms", "detail"))
    failures = 0

    def report(kind: str, model: str, fn: Callable[[], Tuple[str, str]]) -> None:
        nonlocal failures
        result, ms, detail = run_probe(fn, secrets)
        if result == "fail":
            failures += 1
        print(row(kind, model, result, ms, detail), flush=True)

    if "chat" in kinds:
        for m in chat:
            report("chat", m, lambda m=m: probe_chat(client, m))
    if "stt" in kinds:
        for m in stt_excluded:
            print(row("stt", m, "skipped", None, "gemini-4-* is never used for speech-to-text"))
        if not stt:
            print(row("stt", "(none configured)", "-", None,
                      "set GEMINI_STT_MODEL / GEMINI_STT_FALLBACK_MODEL or pass --stt"))
        for m in stt:
            report("stt", m, lambda m=m: probe_stt(voice_client, types, m))
    if "tts" in kinds:
        if not tts:
            print(row("tts", "(none configured)", "-", None,
                      "set GEMINI_TTS_MODEL / GEMINI_TTS_FALLBACK_MODEL or pass --tts"))
        for m in tts:
            report("tts", m, lambda m=m: probe_tts(voice_client, types, m, voice))

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
