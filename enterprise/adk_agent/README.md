# EO Brain on Google ADK (blueprint)

`agent.py` runs the EO Brain assistant on the [Agent Development Kit](https://adk.dev)
instead of the in-house loop of `backend/eo_brain/agent/brain.py`. It brings no
copy of the logic, only wiring:

| Piece | Source |
|---|---|
| Skills (instructions and references, loaded on demand) | `SkillToolset` over `backend/eo_brain/skills/*` (`load_skill_from_dir`); scripts are not exposed |
| Stored results: eight fixed read-only queries | MCP Toolbox for Databases, toolset `eo-readonly-analytics` (`ToolboxToolset`, or `McpToolset` with ID tokens behind Cloud Run IAM) |
| Analyses: launch, status, rerun, load, open questions | The EO Brain MCP endpoint `/mcp` (`McpToolset`, filtered to six tools) |
| Needs-user guard | `before_tool_callback` / `after_tool_callback`: after a result with `needs_user`, job-creating calls are refused for the rest of the invocation (`temp:` state) |
| Audit log | `after_tool_callback`: one JSON line per tool call on the logger `eo_brain.adk_agent.audit` |
| Prompt | `static_instruction` (fixed, cacheable prefix) and a short dynamic `instruction` with `{today_utc?}`, set by `before_agent_callback` |

`app = App(name="adk_agent", root_agent=root_agent)` is what `adk web` and
`adk api_server` load.

## Run locally

```bash
python3.11 -m venv .venv-adk && . .venv-adk/bin/activate
pip install -r enterprise/adk_agent/requirements-adk.txt
docker compose up -d db toolbox api          # Toolbox on :5000, EO Brain /mcp on :8001
export GEMINI_MODEL=...                       # the model id, as in .env
export GOOGLE_API_KEY=...                     # or Vertex AI: GOOGLE_GENAI_USE_VERTEXAI=TRUE,
                                              # GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION
adk web enterprise                            # pick "adk_agent"
```

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_MODEL` | (required) | Model id |
| `MCP_TOOLBOX_URL` | `http://127.0.0.1:5000` | Toolbox base URL |
| `EO_BRAIN_MCP_URL` | `http://127.0.0.1:8001/mcp` | EO Brain MCP endpoint |
| `EO_ADK_AUTH` | (empty) | `id_token`: send a Google ID token to both (services behind Cloud Run IAM) |

## What was checked, and what was not

Checked in a `python:3.11-slim` container with `requirements-adk.txt`, against
Toolbox 1.21.0 serving `mcp-toolbox/tools.yaml` on a scratch database with the
synthetic seed, with no model call:

- `agent.py` imports and builds `root_agent` (an `LlmAgent` with the three
  toolsets) and `app`;
- `ToolboxToolset` and `McpToolset` both list the eight Toolbox tools, and an
  ADK MCP tool call returns the rows;
- with a stand-in model that records its request, `static_instruction` is the
  system instruction and the dynamic instruction carries today's date;
- the callbacks block a job-creating retry after a `needs_user` result.

Not checked: a conversation with a real model, the EO Brain `/mcp` toolset
against a running api, and the ID-token path on Cloud Run.
`backend/tests/test_adk_structure.py` checks the file offline (syntax, the
names ADK loads, the skill folders, the pinned requirement) without
installing `google-adk`.
