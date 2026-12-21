"""
Offline tests for the progress events of the agent, the NDJSON chat stream
(eo_brain.api.chat_stream) and the status report (eo_brain.api.status).
Scripted model, stub tools: no network, no FastAPI, no database, no key.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from eo_brain.agent import brain
from eo_brain.agent.llm import ModelTurn, ToolCall
from eo_brain.agent.providers.scripted import relay_tool_results
from eo_brain.api import chat_stream, status, stt
from evals.stubs import FIXED_NOW
from tests.test_skills import make_agent

BBOX = [11.15, 43.72, 11.33, 43.83]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("GEMINI_", "AGENT_", "MCP_")):
            monkeypatch.delenv(name)


def call(tool, **args):
    return ModelTurn(tool_calls=[ToolCall(name=tool, args=args)])


def events_of(steps, message="x", **kw):
    agent, _ = make_agent(steps)
    events = []
    result = agent.run(message, "s1", on_event=events.append, **kw)
    return agent, result, events


# ---------------------------------------------------------------- agent events

def test_skill_events_for_skills_and_references_once_each():
    steps = [
        call("load_skill", name="eo-analysis-launch"),
        call("load_skill", name="eo-analysis-launch"),
        call("read_skill_reference", skill_name="eo-analysis-launch", reference="references/algorithms.md"),
        call("read_skill_reference", skill_name="eo-analysis-launch", reference="references/nope.md"),
        call("load_skill", name="nope"),
        ModelTurn(text="ok"),
    ]
    _, result, events = events_of(steps)
    assert events == [
        {"type": "skill", "name": "eo-analysis-launch", "level": "L2"},
        {"type": "skill", "name": "eo-analysis-launch", "level": "L3", "reference": "references/algorithms.md"},
    ]
    assert len(result.skills_loaded) == len(events)


def test_voice_mode_announces_the_preloaded_skill():
    _, result, events = events_of([ModelTurn(text="ok")], response_mode="voice")
    assert events == [{"type": "skill", "name": "eo-voice-briefing", "level": "L2"}]
    assert result.model == "model-a" and result.to_api_dict()["model"] == "model-a"


def test_a_launch_emits_job_tool_and_ui_in_order():
    steps = [call("launch_analysis", location="Firenze", algorithm="ndvi"), relay_tool_results]
    _, result, events = events_of(steps)
    job, tool, ui = events
    assert job == {"type": "job_created", "job_id": result.job_id}
    [entry] = result.tool_trace
    assert tool == {"type": "tool", "name": "launch_analysis", "source": "native", "ok": True, "ms": entry["ms"]}
    assert ui == {"type": "ui", "bbox": pytest.approx(BBOX), "job_id": result.job_id, "load_layer": None}


def test_loading_a_completed_analysis_gives_the_layer():
    agent, _ = make_agent([])
    job = agent.job_repo.create(algorithm="ndvi", provider="element84-s2", bbox=BBOX, start_date=FIXED_NOW,
                                end_date=FIXED_NOW, params={"geocoded_name": "Firenze"})
    job.status = "completed"
    job.result = {"tile_url": "http://t/{z}", "vector_url": None}
    agent.provider.steps.extend([call("load_existing_analysis", analysis_id=str(job.id)), ModelTurn(text="ok")])
    events = []
    agent.run("x", "s1", on_event=events.append)
    assert [e["type"] for e in events] == ["tool", "ui"]
    assert events[1] == {
        "type": "ui", "bbox": BBOX, "job_id": str(job.id),
        "load_layer": {"job_id": str(job.id), "algorithm": "ndvi", "location": "Firenze",
                       "tile_url": "http://t/{z}", "vector_url": None},
    }


def test_a_blocked_call_has_a_tool_event_and_no_ui():
    steps = [call("launch_analysis", location="Firenze", algorithm="ndvi", days_back=900),
             call("launch_analysis", location="Firenze", algorithm="ndvi"), ModelTurn(text="ok")]
    _, _, events = events_of(steps)
    assert [(e["type"], e["ok"]) for e in events] == [("tool", False), ("tool", False)]
    assert events[1]["ms"] is None


def test_a_failing_listener_does_not_change_the_request(caplog):
    agent, _ = make_agent([call("launch_analysis", location="Firenze", algorithm="ndvi"), relay_tool_results])

    def broken(event):
        raise RuntimeError("boom")

    result = agent.run("x", "s1", on_event=broken)
    assert result.job_id and result.tool_trace[0]["ok"] and len(agent.job_repo.all()) == 1


def test_call_tool_has_no_listener():
    agent, _ = make_agent([])
    outcome = agent.call_tool("launch_analysis", {"location": "Firenze", "algorithm": "ndvi"}, session_id="s")
    assert outcome.created_jobs == [outcome.result["job_id"]]


def test_module_chat_passes_the_listener(monkeypatch):
    agent, _ = make_agent([ModelTurn(text="ok")])
    monkeypatch.setattr(brain, "_default_agent", agent)
    events = []
    assert brain.chat("x", "s1", response_mode="voice", on_event=events.append)["model"] == "model-a"
    assert [e["type"] for e in events] == ["skill"]


# ---------------------------------------------------------------- the NDJSON stream

def stream(chat, schedule=lambda job_id: None, **kw):
    return chat_stream.chat_events(chat, message="ndvi firenze", session_id="s1",
                                   response_mode=kw.get("response_mode", "text"), schedule=schedule)


def collect(chat, **kw):
    async def go():
        return [line async for line in stream(chat, **kw)]

    lines = asyncio.run(go())
    assert all(line.endswith(b"\n") and line.count(b"\n") == 1 for line in lines)
    return [json.loads(line) for line in lines]


def test_the_agent_run_as_lines():
    agent, _ = make_agent([call("load_skill", name="eo-analysis-launch"),
                           call("launch_analysis", location="Firenze", algorithm="ndvi"), relay_tool_results])
    scheduled = []
    lines = collect(agent.chat, schedule=scheduled.append)
    assert [e["type"] for e in lines] == ["skill", "tool", "ui", "done"]
    done = lines[-1]
    assert set(done) == {"type", "text", "spoken_text", "job_id", "bbox", "query", "tool_trace",
                         "skills_loaded", "model", "clarify", "session_id"}
    assert done["session_id"] == "s1" and done["model"] == "model-a" and done["bbox"] == pytest.approx(BBOX)
    assert scheduled == [done["job_id"]]


def test_an_event_arrives_before_the_agent_finishes():
    gate = threading.Event()

    def chat(*, on_event, **kw):
        on_event({"type": "skill", "name": "a", "level": "L2"})
        assert gate.wait(5), "the first line never reached the reader"
        return {"text": "fine \u00e8"}

    async def go():
        events = stream(chat)
        first = json.loads(await events.__anext__())
        gate.set()
        return first, [json.loads(line) async for line in events]

    first, rest = asyncio.run(go())
    assert first["type"] == "skill" and [e["type"] for e in rest] == ["done"]
    assert rest[0]["text"] == "fine \u00e8" and rest[0]["tool_trace"] == [] and rest[0]["job_id"] is None


def test_events_of_a_run_that_ends_at_once_still_come_first(monkeypatch):
    async def at_once(fn, **kwargs):  # the await returns without giving the loop a turn
        return fn(**kwargs)

    def chat(*, on_event, **kw):
        on_event({"type": "job_created", "job_id": "a"})
        on_event({"type": "skill", "name": "a", "level": "L2"})
        return {"text": "ok"}

    monkeypatch.setattr(chat_stream.asyncio, "to_thread", at_once)
    scheduled = []
    assert [e["type"] for e in collect(chat, schedule=scheduled.append)] == ["skill", "done"]
    assert scheduled == ["a"]


def test_each_job_is_scheduled_once_and_not_sent():
    def chat(*, on_event, **kw):
        for job in ("a", "a", "b"):
            on_event({"type": "job_created", "job_id": job})
        return {"text": "ok", "job_id": "b"}

    scheduled = []
    assert [e["type"] for e in collect(chat, schedule=scheduled.append)] == ["done"]
    assert scheduled == ["a", "b"]


def test_a_reader_that_leaves_does_not_stop_the_run_or_its_job():
    gate, finished = threading.Event(), threading.Event()
    scheduled = []

    def chat(*, on_event, **kw):
        on_event({"type": "skill", "name": "a", "level": "L2"})
        assert gate.wait(5)
        on_event({"type": "job_created", "job_id": "late"})
        finished.set()
        return {"text": "ok"}

    async def go():
        events = stream(chat, schedule=scheduled.append)
        await events.__anext__()
        await events.aclose()
        assert len(chat_stream._workers) == 1
        [worker] = chat_stream._workers
        gate.set()
        await asyncio.wait_for(worker, 5)
        assert not worker.cancelled()
        await asyncio.sleep(0)
        assert not chat_stream._workers

    asyncio.run(go())
    assert finished.is_set() and scheduled == ["late"]


def test_an_error_line_has_the_type_only(caplog):
    def chat(**kw):
        raise ValueError("password=hunter2")

    caplog.set_level(logging.ERROR)
    assert collect(chat) == [{"type": "error", "detail": "Agent error: ValueError"}]
    assert "hunter2" in caplog.text


def test_non_finite_numbers_become_null_and_other_values_text():
    def chat(**kw):
        return {"text": "ok", "bbox": [float("nan"), float("inf"), 1.5, float("-inf")],
                "query": {"rows": [(float("nan"), FIXED_NOW)]}}

    [done] = collect(chat)
    assert done["bbox"] == [None, None, 1.5, None]
    assert done["query"]["rows"] == [[None, str(FIXED_NOW)]]


def test_the_voice_modules_import_without_the_web_or_sdk_packages():
    code = (
        "import sys\n"
        "from eo_brain.api import stt, tts, voice_models, chat_stream, status\n"
        "bad = [m for m in ('fastapi', 'starlette', 'dask', 'google.genai', 'eo_brain.api.main') "
        "if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    subprocess.run([sys.executable, "-B", "-c", code], check=True, cwd=Path(__file__).resolve().parents[1])


# ---------------------------------------------------------------- status

def fake_tools(*, data_agent=None, toolbox=None):
    return SimpleNamespace(data_agent=data_agent, catalog=SimpleNamespace(toolbox=toolbox), models=["chat-a"])


def fake_data_agent(execute):
    return SimpleNamespace(executor=SimpleNamespace(execute=execute))


def use(monkeypatch, tools, agent=None):
    monkeypatch.setattr(brain, "get_default_agent", lambda: agent)
    monkeypatch.setattr(brain, "get_default_tools", lambda: tools)


def report(check=lambda: None, **kw):
    kw.setdefault("agent_loaded", True)
    return asyncio.run(status.collect_status(check_database=check, **kw))


def fail(*args):
    raise RuntimeError("password=hunter2")


def test_status_all_ok(monkeypatch):
    for name, value in {"GEMINI_API_KEY": "k", "GEMINI_STT_MODEL": "stt-b", "GEMINI_TTS_MODEL": "tts-a",
                        "GEMINI_TTS_VOICE": "Aoede"}.items():
        monkeypatch.setenv(name, value)
    queries = []
    tools = fake_tools(data_agent=fake_data_agent(queries.append),
                       toolbox=SimpleNamespace(is_available=lambda: True))
    use(monkeypatch, tools, agent=tools)
    result = report()
    skills = result.pop("skills")
    assert result == {
        "api": "ok", "database": "ok", "agent": "ok", "data_agent": "ok", "mcp_toolbox": "ok",
        "stt_available": True, "tts_available": True, "model": "chat-a", "stt_models": stt.stt_models(),
        "tts_voices": ["Charon", "Aoede"], "tts_default_voice": "Aoede",
    }
    assert queries == ["SELECT 1"]
    assert [s["name"] for s in skills][0] == "eo-analysis-launch" and set(skills[0]) == {"name", "description"}


def test_status_without_configuration(monkeypatch):
    use(monkeypatch, fake_tools())
    result = report()
    assert (result["agent"], result["data_agent"], result["mcp_toolbox"], result["model"]) == (
        "not_configured", "not_configured", "not_configured", None)
    assert not result["stt_available"] and not result["tts_available"] and result["stt_models"] == []


def test_status_down_without_exception_text(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    tools = fake_tools(data_agent=fake_data_agent(fail), toolbox=SimpleNamespace(is_available=lambda: False))
    use(monkeypatch, tools, agent=tools)
    result = report(fail, agent_loaded=False)
    assert (result["database"], result["agent"], result["data_agent"], result["mcp_toolbox"]) == (
        "down", "down", "down", "down")
    assert "hunter2" not in json.dumps(result)
    monkeypatch.setattr(brain, "get_default_agent", fail)
    result = report()
    assert (result["agent"], result["data_agent"], result["mcp_toolbox"]) == ("down", "down", "down")


def test_status_timeouts_are_down(monkeypatch):
    release = threading.Event()
    slow = lambda *a: release.wait(5)
    use(monkeypatch, fake_tools(data_agent=fake_data_agent(slow), toolbox=SimpleNamespace(is_available=slow)))

    async def go():
        try:
            return await status.collect_status(agent_loaded=True, check_database=slow, timeout_s=0.05)
        finally:
            release.set()

    result = asyncio.run(go())
    assert (result["database"], result["data_agent"], result["mcp_toolbox"]) == ("down", "down", "down")
