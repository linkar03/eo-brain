"""
tests/test_mcp_http.py - The MCP endpoint mounted on the real app (/mcp)

Validates:
- Origin and Host checks run before CORS on /mcp, preflights included,
  and leave the other paths as they were
- Body cap, GET/DELETE answers through FastAPI
- A job launched over MCP is scheduled like a chat job, by the same helper
- The default server needs no Gemini key (query_database then says so)
"""

import json
import sys
from datetime import timedelta
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

# Mock external dependencies before importing app
sys.modules['pystac_client'] = MagicMock()
sys.modules['odc.stac'] = MagicMock()

from eo_brain.agent import brain
from eo_brain.agent.brain import ToolExecutor
from eo_brain.agent.session import SessionStore
from eo_brain.api import main
from eo_brain.api.main import app, mcp_endpoint
from eo_brain.mcp.server import McpServer
from eo_brain.mcp.transport import MAX_BODY_BYTES
from evals.stubs import FIXED_NOW, InMemoryJobRepository, StubGeocoder

GAZETTEER = [{"name": "Firenze, Toscana, Italia", "aliases": ["firenze"], "bbox": [11.15, 43.72, 11.33, 43.83]}]
JSON_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
MODERN_META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
               "io.modelcontextprotocol/clientCapabilities": {}}


@pytest.fixture
def repo():
    return InMemoryJobRepository()


@pytest.fixture
def client(repo):
    """The real app, with the MCP server on stub tools and the API's job store and scheduler patched."""
    tools = ToolExecutor(job_repo=repo, geocode=StubGeocoder(GAZETTEER), sessions=SessionStore(),
                         clock=lambda: FIXED_NOW)
    mcp_endpoint.server = McpServer(tools, web_app_url=main.settings.web_app_url)
    try:
        with patch("eo_brain.api.main.job_repo", repo), patch("eo_brain.api.main._schedule_job") as schedule:
            c = TestClient(app, base_url="http://localhost:8001")
            c.schedule = schedule
            yield c
    finally:
        mcp_endpoint.server = None


def rpc(id_, method, params=None):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def initialize(client, version="2025-11-25"):
    r = client.post("/mcp", headers=JSON_HEADERS, json=rpc(1, "initialize", {"protocolVersion": version, "capabilities": {}}))
    assert r.status_code == 200
    return r.headers["mcp-session-id"]


# ---------------------------------------------------------------- Origin, Host and CORS

def test_cli_client_without_origin_is_served(client):
    sid = initialize(client)
    assert len(sid) == 32
    r = client.post("/mcp", headers={**JSON_HEADERS, "Mcp-Session-Id": sid}, json=rpc(2, "ping"))
    assert r.status_code == 200 and r.json()["result"] == {}


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_foreign_origin_is_refused_before_cors(client, path):
    r = client.post(path, headers={**JSON_HEADERS, "Origin": "http://evil.example"}, json=rpc(1, "ping"))
    assert r.status_code == 403
    assert "access-control-allow-origin" not in r.headers
    body = r.json()
    assert body["error"]["code"] == -32600 and "id" not in body


@pytest.mark.parametrize("origin", ["http://evil.example", "null"])
def test_foreign_preflight_is_refused(client, origin):
    r = client.options("/mcp", headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                                        "Access-Control-Request-Headers": "content-type"})
    assert r.status_code == 403 and "access-control-allow-origin" not in r.headers


def test_local_page_passes_and_can_read_the_session_header(client):
    r = client.options("/mcp", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST",
                                        "Access-Control-Request-Headers": "content-type,mcp-session-id"})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"]
    r = client.post("/mcp", headers={**JSON_HEADERS, "Origin": "http://127.0.0.1:5173"},
                    json=rpc(1, "initialize", {"protocolVersion": "2025-11-25"}))
    assert r.status_code == 200 and r.headers["mcp-session-id"]
    assert "Mcp-Session-Id" in r.headers["access-control-expose-headers"]


def test_rebinding_host_is_refused(client):
    r = client.post("/mcp", headers={**JSON_HEADERS, "Host": "rebind.evil.example:8001"}, json=rpc(1, "ping"))
    assert r.status_code == 403


def test_two_origin_headers_are_refused(client):
    headers = [("Content-Type", "application/json"), ("Origin", "http://localhost:5173"), ("Origin", "http://evil.example")]
    r = client.post("/mcp", headers=headers, content=json.dumps(rpc(1, "ping")))
    assert r.status_code == 403


def test_other_paths_keep_their_cors_policy(client):
    r = client.get("/", headers={"Origin": "http://evil.example"})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
    r = client.options("/health", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"]


# ---------------------------------------------------------------- transport through FastAPI

def test_oversized_body_is_refused_without_reading_it_all(client):
    body = json.dumps(rpc(1, "ping", {"pad": "x" * MAX_BODY_BYTES})).encode()
    r = client.post("/mcp", headers=JSON_HEADERS, content=body)
    assert r.status_code == 413 and r.json()["error"]["code"] == -32600


def test_get_and_delete(client):
    r = client.get("/mcp", headers={"Accept": "text/event-stream"})
    assert r.status_code == 405 and r.headers["allow"] == "POST, DELETE"
    sid = initialize(client)
    assert client.delete("/mcp", headers={"Mcp-Session-Id": sid}).status_code == 204
    r = client.post("/mcp", headers={**JSON_HEADERS, "Mcp-Session-Id": sid}, json=rpc(2, "tools/list"))
    assert r.status_code == 404 and r.json()["error"]["code"] == -32001
    assert client.delete("/mcp").status_code == 405


def test_wrong_content_type_is_415(client):
    r = client.post("/mcp", headers={"Content-Type": "text/plain"}, content=b"{}")
    assert r.status_code == 415


def test_mcp_is_not_in_the_openapi_schema(client):
    assert "/mcp" not in client.get("/openapi.json").json()["paths"]


# ---------------------------------------------------------------- scheduling

def test_legacy_launch_is_scheduled_like_a_chat_job(client, repo):
    sid = initialize(client)
    headers = {**JSON_HEADERS, "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"}
    assert client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    r = client.post("/mcp", headers=headers, json=rpc(3, "tools/call", {
        "name": "launch_analysis", "arguments": {"location": "Firenze", "algorithm": "ndvi", "days_back": 7}}))
    result = r.json()["result"]
    assert result["isError"] is False
    [job] = repo.all()
    assert result["structuredContent"]["view_url"] == f"http://localhost:5173/?job={job.id}"
    client.schedule.assert_called_once()
    uid, request, provider = client.schedule.call_args.args
    assert uid == job.id and provider == "element84-s2"
    assert request.algorithm == "ndvi" and request.bbox == job.bbox
    assert request.resolution_m == job.params["resolution_m"] and request.params == {}


def test_modern_launch_is_scheduled(client, repo):
    headers = {**JSON_HEADERS, "MCP-Protocol-Version": "2026-07-28"}
    r = client.post("/mcp", headers={**headers, "Mcp-Method": "server/discover"},
                    json=rpc("server-discover-probe-1", "server/discover", {"_meta": MODERN_META}))
    assert r.status_code == 200 and r.json()["id"] == "server-discover-probe-1"
    r = client.post("/mcp", headers={**headers, "Mcp-Method": "tools/call", "Mcp-Name": "launch_analysis"},
                    json=rpc(2, "tools/call", {"_meta": MODERN_META, "name": "launch_analysis",
                                               "arguments": {"location": "Firenze", "algorithm": "flood"}}))
    data = r.json()["result"]["structuredContent"]
    assert data["conversation_id"] and data["job_id"] == str(repo.all()[0].id)
    client.schedule.assert_called_once()
    assert client.schedule.call_args.args[0] == UUID(data["job_id"])


def test_a_rejected_launch_schedules_nothing(client, repo):
    sid = initialize(client)
    r = client.post("/mcp", headers={**JSON_HEADERS, "Mcp-Session-Id": sid}, json=rpc(2, "tools/call", {
        "name": "launch_analysis", "arguments": {"location": "Firenze", "algorithm": "traffic"}}))
    assert r.json()["result"]["isError"] is True
    assert repo.all() == [] and not client.schedule.called


def test_chat_schedules_through_the_same_helper(client, repo):
    job = repo.create(algorithm="ndwi", provider="element84-s2", bbox=[11.15, 43.72, 11.33, 43.83],
                      start_date=FIXED_NOW - timedelta(days=7), end_date=FIXED_NOW,
                      params={"resolution_m": 20, "geocoded_name": "Firenze", "apply_cloud_mask": True})
    def chat(*, on_event, **kw):
        on_event({"type": "job_created", "job_id": str(job.id)})
        return {"text": "ok", "job_id": str(job.id)}

    with patch("eo_brain.api.main._get_agent_chat", return_value=chat):
        r = client.post("/api/chat", json={"message": "ndwi firenze", "session_id": "s1"})
    assert r.status_code == 200 and r.json()["job_id"] == str(job.id)
    uid, request, provider = client.schedule.call_args.args
    assert uid == job.id and request.algorithm == "ndwi" and request.resolution_m == 20 and request.params == {}


def test_schedule_helper_tolerates_a_bad_id_and_fails_a_job_it_cannot_start():
    main._schedule_pending_job("not-a-uuid")  # logged, nothing raised
    job = MagicMock(status="pending", provider=None, bbox=[1, 2, 3], params={})  # bbox invalid -> AnalysisRequest fails
    repo = MagicMock()
    repo.get.return_value = job
    uid = "00000000-0000-0000-0000-000000000007"
    with patch("eo_brain.api.main.job_repo", repo), patch("eo_brain.api.main._schedule_job") as schedule:
        main._schedule_pending_job(uid)
    assert not schedule.called
    repo.fail.assert_called_once()
    assert repo.fail.call_args.args[0] == UUID(uid)


def test_endpoint_reports_a_server_that_cannot_be_built(client):
    mcp_endpoint.server = None
    with patch.object(mcp_endpoint, "_factory", side_effect=ImportError("no agent")):
        r = client.post("/mcp", headers=JSON_HEADERS, json=rpc(1, "ping"))
    assert r.status_code == 503 and r.json()["error"]["code"] == -32603


# ---------------------------------------------------------------- default server

def test_default_server_needs_no_gemini_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(brain, "_default_tools", None)
    server = main._mcp_server()
    assert server.tools.data_agent is None and server.web_app_url == main.settings.web_app_url.rstrip("/")
    assert server.server_info["version"] == app.version
    sid = server.handle("POST", JSON_HEADERS, json.dumps(rpc(1, "initialize", {"protocolVersion": "2025-11-25"})).encode()).headers["Mcp-Session-Id"]

    def call(name, **args):
        r = server.handle("POST", {**JSON_HEADERS, "Mcp-Session-Id": sid},
                          json.dumps(rpc(2, "tools/call", {"name": name, "arguments": args})).encode())
        return r.json()["result"]

    assert call("list_capabilities")["isError"] is False
    result = call("query_database", question="quante analisi?")
    assert result["isError"] is True and "not configured" in result["content"][0]["text"]
