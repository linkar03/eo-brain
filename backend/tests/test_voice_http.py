"""
tests/test_voice_http.py - The voice, stream and status routes on the real app

The speech services and the agent are fakes; CORS, the /mcp origin guard,
multipart parsing, streaming and job scheduling are the app's own.
"""

import json
import os
import sys
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

# Mock external dependencies before importing app
sys.modules['pystac_client'] = MagicMock()
sys.modules['odc.stac'] = MagicMock()

from eo_brain.api import main, stt, tts
from eo_brain.api.voice_models import VoiceError
from evals.stubs import FIXED_NOW, InMemoryJobRepository

PAGE = {"Origin": "http://localhost:5173"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("GEMINI_", "AGENT_", "MCP_")):
            monkeypatch.delenv(name)


@pytest.fixture
def client():
    return TestClient(main.app, base_url="http://localhost:8001")


def agent_is(chat):
    return patch("eo_brain.api.main._get_agent_chat", return_value=chat)


# ---------------------------------------------------------------- transcribe

def upload(client, data=b"audio", content_type="audio/webm;codecs=opus", **params):
    return client.post("/api/transcribe", files={"audio": ("clip.webm", data, content_type)}, params=params)


def test_transcribe_upload(client):
    seen = {}

    async def fake(data, content_type, *, model=None, lang="auto"):
        seen.update(data=data, content_type=content_type, model=model, lang=lang)
        return stt.Transcript("ciao", "stt-b", 12)

    with patch("eo_brain.api.stt.transcribe", fake):
        r = upload(client, model="stt-b", lang="it")
    assert r.status_code == 200 and r.json() == {"text": "ciao", "model": "stt-b", "latency_ms": 12}
    assert seen == {"data": b"audio", "content_type": "audio/webm;codecs=opus", "model": "stt-b", "lang": "it"}


def test_transcribe_errors(client, monkeypatch):
    assert upload(client).status_code == 503
    assert upload(client, content_type="text/plain").status_code == 400
    assert upload(client, data=b"").status_code == 400
    r = upload(client, data=b"x" * (stt.MAX_AUDIO_BYTES + 100))
    assert r.status_code == 413 and r.json() == {"detail": "The audio is larger than 10 MB."}
    assert upload(client, lang="fr").status_code == 400
    assert client.post("/api/transcribe").status_code == 422


# ---------------------------------------------------------------- tts

def test_tts_streams_audio_with_headers_the_page_can_read(client):
    async def chunks():
        yield b"one"
        yield b"two"

    async def fake(text, voice=None):
        assert (text, voice) == ("Ciao.", "Aoede")
        return "Aoede", chunks()

    with patch("eo_brain.api.tts.speak", fake):
        r = client.post("/api/tts", json={"text": "Ciao.", "voice": "Aoede"}, headers=PAGE)
    assert r.status_code == 200 and r.content == b"onetwo"
    assert r.headers["content-type"] == tts.MEDIA_TYPE
    assert r.headers["x-tts-sample-rate"] == "24000" and r.headers["x-tts-voice"] == "Aoede"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["access-control-expose-headers"] == "X-TTS-Sample-Rate, X-TTS-Voice"


def test_tts_errors(client):
    assert client.post("/api/tts", json={"text": "Ciao."}).status_code == 503
    assert client.post("/api/tts", json={"text": ""}).status_code == 400
    assert client.post("/api/tts", json={"text": "a" * 601}).status_code == 400
    assert client.post("/api/tts", json={"text": "a" * 10_001}).status_code == 422

    async def fake(text, voice=None):
        raise VoiceError(502, "Speech synthesis failed.")

    with patch("eo_brain.api.tts.speak", fake):
        r = client.post("/api/tts", json={"text": "Ciao."})
    assert r.status_code == 502 and r.json() == {"detail": "Speech synthesis failed."}


# ---------------------------------------------------------------- status

def test_status_route(client):
    with agent_is(None), patch("eo_brain.api.main._check_database", side_effect=RuntimeError("no db")), \
            patch("eo_brain.agent.brain.get_default_tools",
                  return_value=MagicMock(data_agent=None, catalog=None)):
        r = client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["api"] == "ok" and body["database"] == "down" and body["agent"] == "down"
    assert body["data_agent"] == body["mcp_toolbox"] == "not_configured"


# ---------------------------------------------------------------- chat

def test_chat_old_request_shape(client):
    chat = MagicMock(return_value={"text": "ok"})
    with agent_is(chat):
        r = client.post("/api/chat", json={"message": "ciao"})
    assert r.status_code == 200
    body = r.json()
    assert body["text"] == "ok" and body["spoken_text"] is None and body["tool_trace"] == []
    assert chat.call_args.kwargs["response_mode"] == "text"


def test_chat_voice_mode(client):
    chat = MagicMock(return_value={"text": "**ok**", "spoken_text": "ok", "model": "model-a",
                                   "skills_loaded": ["eo-voice-briefing"], "tool_trace": []})
    with agent_is(chat):
        r = client.post("/api/chat", json={"message": "ciao", "response_mode": "voice"})
    body = r.json()
    assert body["spoken_text"] == "ok" and body["model"] == "model-a"
    assert body["skills_loaded"] == ["eo-voice-briefing"]
    assert chat.call_args.kwargs["response_mode"] == "voice"
    assert client.post("/api/chat", json={"message": "ciao", "response_mode": "sing"}).status_code == 422


def test_chat_stream_lines_and_job_scheduling(client):
    repo = InMemoryJobRepository()
    job = repo.create(algorithm="ndwi", provider="element84-s2", bbox=[11.15, 43.72, 11.33, 43.83],
                      start_date=FIXED_NOW - timedelta(days=7), end_date=FIXED_NOW,
                      params={"resolution_m": 20, "apply_cloud_mask": True})

    def chat(*, message, session_id, response_mode, input_mode, on_event):
        on_event({"type": "job_created", "job_id": str(job.id)})
        on_event({"type": "tool", "name": "launch_analysis", "source": "native", "ok": True, "ms": 1})
        return {"text": "ok", "job_id": str(job.id)}

    with agent_is(chat), patch("eo_brain.api.main.job_repo", repo), \
            patch("eo_brain.api.main._schedule_job") as schedule:
        r = client.post("/api/chat/stream", json={"message": "ndwi firenze", "session_id": "s1"}, headers=PAGE)
    assert r.status_code == 200 and r.headers["content-type"] == "application/x-ndjson"
    assert r.headers["cache-control"] == "no-store" and r.headers["x-accel-buffering"] == "no"
    lines = [json.loads(line) for line in r.text.splitlines()]
    assert [e["type"] for e in lines] == ["tool", "done"] and lines[-1]["session_id"] == "s1"
    schedule.assert_called_once()
    assert schedule.call_args.args[0] == job.id


def test_chat_stream_without_an_agent(client):
    with agent_is(None):
        r = client.post("/api/chat/stream", json={"message": "ciao"})
        same = client.post("/api/chat", json={"message": "ciao"}).json()["text"]
    [done] = [json.loads(line) for line in r.text.splitlines()]
    assert done["type"] == "done" and done["text"] == same and done["session_id"]


# ---------------------------------------------------------------- dictated input, the index question, job starts

CLARIFY = {"kind": "index", "heard": "ndvi", "options": ["ndvi", "ndwi"]}


def pending_job(repo):
    return repo.create(algorithm="ndvi", provider="element84-s2", bbox=[11.15, 43.72, 11.33, 43.83],
                       start_date=FIXED_NOW - timedelta(days=7), end_date=FIXED_NOW,
                       params={"resolution_m": 20, "apply_cloud_mask": True})


def post_chat(client, route, **body):
    """The reply of either chat route: the JSON body, or the stream's closing line."""
    r = client.post(route, json={"message": "ndvi firenze", "session_id": "s1", **body})
    assert r.status_code == 200
    return r.json() if route == "/api/chat" else json.loads(r.text.splitlines()[-1])


@pytest.mark.parametrize("route", ["/api/chat", "/api/chat/stream"])
def test_input_mode_reaches_the_agent_and_clarify_reaches_the_client(client, route):
    chat = MagicMock(return_value={"text": "?", "clarify": CLARIFY})
    with agent_is(chat):
        assert post_chat(client, route, input_mode="voice")["clarify"] == CLARIFY
        assert chat.call_args.kwargs["input_mode"] == "voice"
        post_chat(client, route)
        assert chat.call_args.kwargs["input_mode"] == "text"
        assert client.post(route, json={"message": "ciao", "input_mode": "sing"}).status_code == 422


def test_chat_schedules_every_created_job_once(client):
    repo = InMemoryJobRepository()
    first, second = pending_job(repo), pending_job(repo)

    def chat(*, on_event, **kw):
        for job in (first, first, second):
            on_event({"type": "job_created", "job_id": str(job.id)})
        return {"text": "ok", "job_id": str(second.id)}

    with agent_is(chat), patch("eo_brain.api.main.job_repo", repo), \
            patch("eo_brain.api.main._schedule_job") as schedule:
        post_chat(client, "/api/chat")
    assert [c.args[0] for c in schedule.call_args_list] == [first.id, second.id]


def test_chat_does_not_schedule_a_loaded_analysis(client):
    repo = InMemoryJobRepository()
    loaded = pending_job(repo)
    chat = MagicMock(return_value={"text": "ok", "job_id": str(loaded.id)})
    with agent_is(chat), patch("eo_brain.api.main.job_repo", repo), \
            patch("eo_brain.api.main._schedule_job") as schedule:
        post_chat(client, "/api/chat")
    schedule.assert_not_called()


def test_chat_schedules_a_job_created_before_the_agent_failed(client):
    repo = InMemoryJobRepository()
    job = pending_job(repo)

    def chat(*, on_event, **kw):
        on_event({"type": "job_created", "job_id": str(job.id)})
        raise RuntimeError("boom")

    with agent_is(chat), patch("eo_brain.api.main.job_repo", repo), \
            patch("eo_brain.api.main._schedule_job") as schedule:
        assert post_chat(client, "/api/chat")["text"].startswith("Agent error: RuntimeError")
    schedule.assert_called_once()
    assert schedule.call_args.args[0] == job.id


# ---------------------------------------------------------------- the MCP guard

def test_mcp_still_refuses_a_foreign_origin(client):
    r = client.post("/mcp", headers={"Origin": "http://evil.example", "Content-Type": "application/json"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 403 and "access-control-allow-origin" not in r.headers
