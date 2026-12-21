"""
eo_brain/api/status.py - Which parts of the server work right now.

For the web app's status panel: the database, the agent, its data agent, MCP
Toolbox, the voice features and the skills. It reports states, never error
texts, and never raises. Importing this module needs neither FastAPI nor the
agent's dependencies.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, List

from eo_brain.api import stt, tts, voice_models

logger = logging.getLogger(__name__)

OK, DOWN, NOT_CONFIGURED = "ok", "down", "not_configured"


def _agent_and_tools() -> Any:
    """(the chat agent or None, whatever holds the data agent and the catalog)."""
    from eo_brain.agent.brain import get_default_agent, get_default_tools

    agent = get_default_agent() if voice_models.api_key_set() else None
    return agent, agent or get_default_tools()  # the tools exist without a key


def _skills() -> List[Dict[str, str]]:
    from eo_brain.agent.skills import default_registry

    return [{"name": m.name, "description": m.description} for m in default_registry().metadata()]


async def _run(what: str, fn: Callable[[], Any], timeout_s: float) -> Any:
    """(True, fn's result) from a thread, or (False, None) when it raises or takes too long."""
    try:
        return True, await asyncio.wait_for(asyncio.to_thread(fn), timeout_s)
    except Exception as e:
        logger.warning(f"Status check of {what} failed: {type(e).__name__}")
        return False, None


async def collect_status(
    *, agent_loaded: bool, check_database: Callable[[], None], timeout_s: float = 4.0
) -> Dict[str, Any]:
    """
    ``check_database`` raises when the database does not answer. The agent is
    "ok" when its module loaded and a key is set: no model call is made, so it
    says nothing about quota or whether the key is accepted.
    """
    (database_ok, _), (built, pair) = await asyncio.gather(
        _run("the database", check_database, timeout_s),
        _run("the agent", _agent_and_tools, timeout_s),
    )
    agent, tools = pair if built else (None, None)

    if not agent_loaded:
        agent_state = DOWN
    elif not voice_models.api_key_set():
        agent_state = NOT_CONFIGURED
    else:
        agent_state = OK if agent is not None else DOWN
    model = agent.models[0] if agent_state == OK else None

    async def data_agent_state() -> str:
        if not built:
            return DOWN
        if tools.data_agent is None:
            return NOT_CONFIGURED
        executor = tools.data_agent.executor
        answered, _ = await _run("the data agent", lambda: executor.execute("SELECT 1"), timeout_s)
        return OK if answered else DOWN

    async def toolbox_state() -> str:
        if not built:
            return DOWN
        toolbox = getattr(tools.catalog, "toolbox", None)
        if toolbox is None:
            return NOT_CONFIGURED
        answered, available = await _run("MCP Toolbox", toolbox.is_available, timeout_s)
        return OK if answered and available else DOWN

    data_agent, mcp_toolbox = await asyncio.gather(data_agent_state(), toolbox_state())
    _, skills = await _run("the skills", _skills, timeout_s)
    stt_models = stt.stt_models()
    key = voice_models.api_key_set()
    return {
        "api": OK,
        "database": OK if database_ok else DOWN,
        "agent": agent_state,
        "data_agent": data_agent,
        "mcp_toolbox": mcp_toolbox,
        "stt_available": key and bool(stt_models),
        "tts_available": key and bool(tts.tts_models()),
        "model": model,
        "stt_models": stt_models,
        "tts_voices": list(tts.VOICES),
        "tts_default_voice": tts.default_voice(),
        "skills": skills or [],
    }
