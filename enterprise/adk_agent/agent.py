"""
enterprise/adk_agent/agent.py - EO Brain's tools and skills as a Google ADK agent.

A blueprint for running the assistant on Google Cloud with the Agent
Development Kit instead of the in-house loop of backend/eo_brain/agent/brain.py.
It reuses what the repository already serves, with no copy:

- the skills: SkillToolset over backend/eo_brain/skills/* (load_skill_from_dir);
- the analytics catalog: MCP Toolbox for Databases, toolset
  eo-readonly-analytics (mcp-toolbox/tools.yaml, or deploy/gcp/tools.cloudsql.yaml);
- the analyses: the EO Brain MCP endpoint (/mcp), which validates, geocodes
  and queues jobs with the same code as the web chat.

The guard of the in-house loop comes along as tool callbacks: after a tool
result that needs the user (needs_user), the job-creating tools are refused
for the rest of the invocation; every tool call is written to the audit log.

Configuration (environment):
  GEMINI_MODEL       model id (required; Gemini API key or Vertex AI as the
                     google-genai client reads them: GOOGLE_API_KEY, or
                     GOOGLE_GENAI_USE_VERTEXAI + GOOGLE_CLOUD_PROJECT/LOCATION)
  MCP_TOOLBOX_URL    Toolbox base URL (default http://127.0.0.1:5000)
  EO_BRAIN_MCP_URL   EO Brain MCP endpoint (default http://127.0.0.1:8001/mcp)
  EO_ADK_AUTH        id_token: send Google ID tokens (both behind Cloud Run IAM)

Run: adk web enterprise (this folder is the agent "adk_agent").
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from google.adk.agents import Agent
from google.adk.apps import App
from google.adk.skills import load_skill_from_dir
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.adk.tools.skill_toolset import SkillToolset
from google.adk.tools.toolbox_toolset import ToolboxToolset

logger = logging.getLogger("eo_brain.adk_agent")
audit_logger = logging.getLogger("eo_brain.adk_agent.audit")

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_DIR = REPO_ROOT / "backend" / "eo_brain" / "skills"

TOOLBOX_TOOLSET = "eo-readonly-analytics"
# The EO Brain tools this agent uses. run_catalog_query is left out: the same
# eight queries come straight from Toolbox.
EO_BRAIN_TOOLS = [
    "launch_analysis", "get_job_status", "list_capabilities",
    "rerun_with_different_algorithm", "load_existing_analysis", "query_database",
]
JOB_TOOLS = frozenset({"launch_analysis", "rerun_with_different_algorithm"})
NEEDS_USER_KEY = "temp:needs_user"  # invocation-scoped state
TODAY_KEY = "today_utc"

STATIC_INSTRUCTION = """\
You are EO Brain, a satellite intelligence assistant: you analyze areas with real satellite data \
(Sentinel-2) and answer from stored results.

Analyses: ndvi (vegetation health), ndwi and mndwi (water), flood (water extent with severity \
classes), lisa (spatial anomalies in vegetation). launch_analysis and rerun_with_different_algorithm \
only queue a job: follow it with get_job_status until it is completed or failed. \
load_existing_analysis puts a stored analysis on the map.

Stored results: the Toolbox tools (list_recent_analyses, get_analysis_details, \
get_index_area_above_threshold, get_index_area_in_range, get_severity_class_areas, \
get_mapped_zones_summary, get_top_alert_zones, compare_analyses_in_area) are fixed read-only queries: \
prefer them when one fits. Any other question about stored analyses goes to query_database, in words, \
never SQL.

Rules: never fabricate job IDs, URLs, numbers or results; state only numbers that appear in tool \
results. If a result has needs_user, only the user can resolve it: relay it and ask; never retry with \
other values. Never run an analysis the user did not ask for, and never one in place of something the \
analyses do not measure (traffic, weather, air quality). Reply in the user's language (Italian or \
English; Italian when unclear).

Skills hold the detailed guidance: load the matching skill before you explain coverage, answer with \
stored figures (thresholds, flood, LISA, zones, areas), read a period or a place, or prepare a reply \
to be spoken.
"""

# The part that changes per invocation; ADK fills {today_utc?} from session state.
DYNAMIC_INSTRUCTION = "Today's date (UTC) is {today_utc?}. A month still in progress ends today."


# -- Configuration --

def model_id() -> str:
    model = os.environ.get("GEMINI_MODEL", "").strip()
    if not model:
        raise RuntimeError("Set GEMINI_MODEL (the model id this agent runs on); see .env.example.")
    return model


def toolbox_url() -> str:
    return os.environ.get("MCP_TOOLBOX_URL", "").strip().rstrip("/") or "http://127.0.0.1:5000"


def eo_brain_mcp_url() -> str:
    return os.environ.get("EO_BRAIN_MCP_URL", "").strip() or "http://127.0.0.1:8001/mcp"


def uses_id_tokens() -> bool:
    return os.environ.get("EO_ADK_AUTH", "").strip().lower() == "id_token"


def skill_dirs(root: Path = SKILLS_DIR) -> List[Path]:
    """Every skill folder of the backend (a folder with a SKILL.md), sorted by name."""
    return sorted(p for p in root.iterdir() if (p / "SKILL.md").is_file())


# -- Authentication behind Cloud Run IAM --

def _service_url(url: str) -> str:
    """The audience of an ID token for a Cloud Run service: its URL without a path."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


class IdTokenHeaderProvider:
    """McpToolset header_provider: a Google ID token for the service, reused for 50 minutes."""

    def __init__(self, url: str, lifetime_s: float = 3000.0):
        self.audience = _service_url(url)
        self._lifetime_s = lifetime_s
        self._token: Optional[str] = None
        self._expires = 0.0
        self._lock = threading.Lock()

    def __call__(self, _context: Any = None) -> Dict[str, str]:
        with self._lock:
            if self._token is None or time.monotonic() >= self._expires:
                import google.auth.transport.requests
                import google.oauth2.id_token

                self._token = google.oauth2.id_token.fetch_id_token(
                    google.auth.transport.requests.Request(), self.audience)
                self._expires = time.monotonic() + self._lifetime_s
            return {"Authorization": f"Bearer {self._token}"}


# -- Toolsets --

# The skills are instructions and references only: no script runs.
SKILL_TOOLS = ["list_skills", "load_skill", "load_skill_resource"]


def skill_toolset() -> SkillToolset:
    return SkillToolset(skills=[load_skill_from_dir(p) for p in skill_dirs()], tool_filter=list(SKILL_TOOLS))


def toolbox_toolset() -> Any:
    """The eight catalog queries. Behind Cloud Run IAM: plain MCP with ID tokens."""
    url = toolbox_url()
    if uses_id_tokens():
        return McpToolset(
            connection_params=StreamableHTTPConnectionParams(url=f"{url}/mcp/{TOOLBOX_TOOLSET}", timeout=10.0),
            header_provider=IdTokenHeaderProvider(url),
        )
    return ToolboxToolset(server_url=url, toolset_name=TOOLBOX_TOOLSET)


def eo_brain_toolset() -> McpToolset:
    url = eo_brain_mcp_url()
    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=url, timeout=30.0),
        tool_filter=list(EO_BRAIN_TOOLS),
        header_provider=IdTokenHeaderProvider(url) if uses_id_tokens() else None,
    )


# -- Callbacks: the needs-user guard and the audit log --

def _payload(response: Any) -> Dict[str, Any]:
    """The JSON object of a tool result: a dict, an MCP structuredContent, or a JSON text item."""
    if hasattr(response, "model_dump"):
        response = response.model_dump()
    if not isinstance(response, dict):
        return {}
    structured = response.get("structuredContent") or response.get("structured_content")
    if isinstance(structured, dict):
        return structured
    for item in response.get("content") or []:
        text = item.get("text") if isinstance(item, dict) else None
        if isinstance(text, str):
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return response


def _summary(args: Dict[str, Any], limit: int = 160) -> str:
    text = ", ".join(f"{k}={v!r}" for k, v in (args or {}).items())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def before_agent(callback_context: Any) -> None:
    """Put today's date (UTC) in the state, for {today_utc?} in the instruction."""
    callback_context.state[TODAY_KEY] = datetime.now(timezone.utc).date().isoformat()
    return None


def before_tool(tool: Any, args: Dict[str, Any], tool_context: Any) -> Optional[Dict[str, Any]]:
    """Refuse a job-creating call after a result that needs the user (returning a dict skips the tool)."""
    blocked_by = tool_context.state.get(NEEDS_USER_KEY)
    if tool.name in JOB_TOOLS and blocked_by:
        audit_logger.warning(json.dumps({"event": "tool_blocked", "tool": tool.name,
                                         "args": _summary(args)}))
        return {
            "error": blocked_by, "needs_user": True, "blocked": True,
            "action_required": "Relay the limit to the user and ask how to proceed; do not retry.",
        }
    return None


def after_tool(tool: Any, args: Dict[str, Any], tool_context: Any, tool_response: Any) -> Optional[Dict[str, Any]]:
    """Audit every call; remember a needs-user result for the rest of the invocation."""
    payload = _payload(tool_response)
    if payload.get("needs_user") and not tool_context.state.get(NEEDS_USER_KEY):
        tool_context.state[NEEDS_USER_KEY] = str(payload.get("error") or "This needs the user's decision.")
    audit_logger.info(json.dumps({
        "event": "tool_call", "tool": tool.name, "args": _summary(args),
        "ok": "error" not in payload and payload.get("status") not in ("refused", "failed"),
        "needs_user": bool(payload.get("needs_user")), "job_id": payload.get("job_id"),
    }))
    return None


def build_root_agent() -> Agent:
    return Agent(
        name="eo_brain",
        model=model_id(),
        description="Satellite analyses (NDVI, NDWI, MNDWI, flood, LISA) and their stored results.",
        static_instruction=STATIC_INSTRUCTION,
        instruction=DYNAMIC_INSTRUCTION,
        tools=[skill_toolset(), toolbox_toolset(), eo_brain_toolset()],
        before_agent_callback=before_agent,
        before_tool_callback=before_tool,
        after_tool_callback=after_tool,
    )


root_agent = build_root_agent()
app = App(name="adk_agent", root_agent=root_agent)
