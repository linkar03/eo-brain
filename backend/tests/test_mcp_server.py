"""
Offline tests for the hand-written MCP endpoint (eo_brain.mcp.server and
eo_brain.mcp.transport): handshake and version negotiation in both eras,
the tool list against TOOL_SPECS, tool calls through the orchestrator's own
validation (stub geocoder, in-memory jobs, scripted data agent), JSON-RPC
errors, notifications, sessions and conversation handles, and the transport
checks. No network, no database, no LLM, no web framework. The skills served
as resources are tested in test_skills.py.
"""

import base64
import copy
import json
import math
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from eo_brain.agent.brain import CORE_RULES, JOB_TOOLS, SYSTEM_PROMPT, TOOL_SPECS, ToolExecutor
from eo_brain.agent.data_agent import DataAgent
from eo_brain.agent.providers.scripted import ScriptedProvider
from eo_brain.agent.session import SessionStore
from eo_brain.agent.skills import SkillRegistry, default_registry
from eo_brain.mcp import server as mcp
from eo_brain.mcp.server import LEGACY_VERSIONS, MODERN_VERSIONS, SUPPORTED_VERSIONS, McpServer
from eo_brain.mcp.transport import MAX_BODY_BYTES, accepts, host_allowed, origin_allowed, refusal
from evals.stubs import FIXED_NOW, InMemoryJobRepository, StubDataAgent, StubGeocoder, load_recorded_searches
from tests.test_data_agent import GOOD_SQL, ROWS, FakeExecutor, refuse, run_sql

GAZETTEER = [
    {"name": "Firenze, Toscana, Italia", "aliases": ["firenze", "florence"], "bbox": [11.15, 43.72, 11.33, 43.83]},
]
RECORDED = load_recorded_searches(Path(__file__).resolve().parents[1] / "evals" / "fixtures" / "nominatim_recorded.json")
REGION = "Casentino, Arezzo, Tuscany, Italy"
VILLAGE = "Casentino, Sant'Eusanio Forconese, L'Aquila, Abruzzo, 67040, Italy"
WEB = "http://localhost:5173"
MODERN = MODERN_VERSIONS[0]
JSON_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
SPECS_BEFORE = copy.deepcopy([(s.name, s.description, s.parameters) for s in TOOL_SPECS])


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Harness:
    """An McpServer on stub tools, and a minimal client for both eras."""

    def __init__(self, data_agent=None, **server_kw):
        self.repo = InMemoryJobRepository()
        self.geocoder = StubGeocoder(GAZETTEER, RECORDED)
        self.sessions = SessionStore()
        self.clock = Clock()
        self.tools = ToolExecutor(job_repo=self.repo, geocode=self.geocoder, sessions=self.sessions,
                                  clock=lambda: FIXED_NOW, data_agent=data_agent)
        self.server = McpServer(self.tools, web_app_url=WEB + "/", server_version="test",
                                clock=self.clock, **server_kw)
        self._ids = 0

    def next_id(self):
        self._ids += 1
        return self._ids

    def post(self, message, headers=None, raw=None):
        body = raw if raw is not None else json.dumps(message).encode()
        return self.server.handle("POST", {**JSON_HEADERS, **(headers or {})}, body)

    # legacy era
    def initialize(self, version="2025-11-25"):
        r = self.post({"jsonrpc": "2.0", "id": self.next_id(), "method": "initialize", "params": {
            "protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
        assert r.status == 200, r.body
        return r.headers["Mcp-Session-Id"], r.json()["result"]

    def legacy(self, sid, method, params=None, version=None, notification=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if not notification:
            msg["id"] = self.next_id()
        if params is not None:
            msg["params"] = params
        headers = {"Mcp-Session-Id": sid}
        if version:
            headers["MCP-Protocol-Version"] = version
        return self.post(msg, headers)

    def legacy_call(self, sid, name, version="2025-11-25", **args):
        r = self.legacy(sid, "tools/call", {"name": name, "arguments": args}, version)
        assert r.status == 200, r.body
        return r

    # modern era
    def modern(self, method, params=None, *, version=MODERN, headers=None, id_=None):
        params = dict(params or {})
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": version,
                           "io.modelcontextprotocol/clientCapabilities": {},
                           "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"}}
        h = {"MCP-Protocol-Version": version, "Mcp-Method": method}
        if method == "tools/call":
            h["Mcp-Name"] = params.get("name")
        if method == "resources/read":
            h["Mcp-Name"] = params.get("uri")
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        return self.post({"jsonrpc": "2.0", "id": id_ if id_ is not None else self.next_id(),
                          "method": method, "params": params}, h)

    def modern_call(self, name, **args):
        r = self.modern("tools/call", {"name": name, "arguments": args})
        assert r.status == 200, r.body
        return r


def tool_result(r):
    """The parsed tool result of a tools/call response, checked for its two copies."""
    result = r.json()["result"]
    data = json.loads(result["content"][0]["text"])
    if "structuredContent" in result:
        assert result["structuredContent"] == data
    return result, data


def error_of(r):
    return r.json()["error"]


@pytest.fixture
def h():
    return Harness()


# ---------------------------------------------------------------- handshake and versions

@pytest.mark.parametrize("version", LEGACY_VERSIONS)
def test_initialize_echoes_each_legacy_version_and_opens_a_session(h, version):
    sid, result = h.initialize(version)
    assert result["protocolVersion"] == version
    assert result["capabilities"] == {"tools": {}, "resources": {}}  # nothing else declared
    assert result["serverInfo"] == {"name": "eo-brain", "version": "test"}
    assert "get_job_status" in result["instructions"]
    assert len(sid) == 32 and all(c in "0123456789abcdef" for c in sid)


@pytest.mark.parametrize("asked", ["2099-01-01", "1.0.0", MODERN])
def test_initialize_with_another_version_answers_the_latest_legacy_one(h, asked):
    _, result = h.initialize(asked)
    assert result["protocolVersion"] == LEGACY_VERSIONS[0] == "2025-11-25"


def test_initialize_needs_a_protocol_version(h):
    r = h.post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}})
    assert r.status == 200 and error_of(r)["code"] == -32602
    assert len(h.server.conversations) == 0


def test_each_initialize_opens_a_new_session(h):
    sid1, _ = h.initialize()
    r = h.post({"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
               {"Mcp-Session-Id": sid1})
    assert r.headers["Mcp-Session-Id"] != sid1


def test_initialized_notification_is_acknowledged_with_202(h):
    sid, _ = h.initialize()
    r = h.legacy(sid, "notifications/initialized", notification=True, version="2025-11-25")
    assert r.status == 202 and r.body == b""
    assert h.server.conversations.get(sid, "legacy").initialized is True


@pytest.mark.parametrize("method", ["notifications/cancelled", "notifications/roots/list_changed", "notifications/x"])
def test_other_notifications_are_acknowledged_and_ignored(h, method):
    sid, _ = h.initialize()
    assert h.legacy(sid, method, {"requestId": 1}, notification=True).status == 202
    assert h.post({"jsonrpc": "2.0", "method": method}).status == 202  # no session: still never answered


def test_modern_discover_lists_every_version_with_caching_hints(h):
    r = h.modern("server/discover", id_="server-discover-probe-1")
    assert r.status == 200 and r.headers["Content-Type"] == "application/json"
    msg = r.json()
    assert msg["id"] == "server-discover-probe-1"  # echoed: a probe checks it
    result = msg["result"]
    assert result["resultType"] == "complete"
    assert result["supportedVersions"] == list(SUPPORTED_VERSIONS) == [MODERN, *LEGACY_VERSIONS]
    assert result["capabilities"] == {"tools": {}, "resources": {}}
    assert isinstance(result["ttlMs"], int) and result["ttlMs"] >= 0 and result["cacheScope"] == "public"
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "eo-brain"
    assert "conversation_id" in result["instructions"]
    assert "Mcp-Session-Id" not in r.headers


@pytest.mark.parametrize("version", ["2099-01-01", "2025-11-25"])
def test_modern_request_with_an_unsupported_version_lists_the_supported_ones(h, version):
    r = h.modern("tools/list", version=version)
    assert r.status == 400
    err = error_of(r)
    assert err["code"] == -32022
    assert err["data"] == {"supported": list(SUPPORTED_VERSIONS), "requested": version}


@pytest.mark.parametrize("headers, says", [
    ({"MCP-Protocol-Version": None}, "MCP-Protocol-Version is missing"),
    ({"MCP-Protocol-Version": "2025-11-25"}, "MCP-Protocol-Version is '2025-11-25'"),
    ({"Mcp-Method": None}, "Mcp-Method is missing"),
    ({"Mcp-Method": "tools/call"}, "Mcp-Method is 'tools/call'"),
])
def test_modern_headers_must_match_the_body(h, headers, says):
    r = h.modern("tools/list", headers=headers)
    assert r.status == 400 and error_of(r)["code"] == -32020
    assert says in error_of(r)["message"]


def test_modern_tool_call_needs_a_matching_mcp_name(h):
    params = {"name": "list_capabilities", "arguments": {}}
    for name_header in (None, "get_job_status", "=?base64?not base64!?="):
        r = h.modern("tools/call", params, headers={"Mcp-Name": name_header})
        assert r.status == 400 and error_of(r)["code"] == -32020, name_header
    encoded = "=?base64?" + base64.b64encode(b"list_capabilities").decode() + "?="
    r = h.modern("tools/call", params, headers={"Mcp-Name": encoded})
    assert r.status == 200 and r.json()["result"]["isError"] is False


def test_modern_request_needs_client_capabilities_and_a_string_version(h):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
           "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": MODERN}}}
    r = h.post(msg, {"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"})
    assert r.status == 400 and error_of(r)["code"] == -32602
    msg["params"]["_meta"] = {"io.modelcontextprotocol/protocolVersion": 20260728,
                              "io.modelcontextprotocol/clientCapabilities": {}}
    r = h.post(msg, {"MCP-Protocol-Version": "20260728", "Mcp-Method": "tools/list"})
    assert r.status == 400 and error_of(r)["code"] == -32602


@pytest.mark.parametrize("method", ["ping", "resources/subscribe", "resources/templates/list", "prompts/list",
                                    "logging/setLevel", "nope"])
def test_modern_unknown_method_is_404_method_not_found(h, method):
    r = h.modern(method)
    assert r.status == 404 and error_of(r)["code"] == -32601


def test_modern_request_ignores_a_session_id(h):
    r = h.modern("tools/list", headers={"Mcp-Session-Id": "whatever"})
    assert r.status == 200 and "Mcp-Session-Id" not in r.headers


def test_legacy_ping_and_unknown_methods(h):
    sid, _ = h.initialize()
    r = h.legacy(sid, "ping")
    assert r.status == 200 and r.json()["result"] == {}
    for method in ("resources/subscribe", "resources/templates/list", "prompts/list", "logging/setLevel",
                   "server/discover"):
        r = h.legacy(sid, method)
        assert r.status == 200 and error_of(r)["code"] == -32601, method


def test_request_with_no_session_and_no_meta_says_how_to_start(h):
    r = h.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status == 400 and error_of(r)["code"] == -32602
    assert "initialize" in error_of(r)["message"]
    r = h.post({"jsonrpc": "2.0", "id": 2, "method": "ping"})  # allowed before initialize
    assert r.status == 200 and r.json()["result"] == {}


# ---------------------------------------------------------------- tools/list against TOOL_SPECS

@pytest.mark.parametrize("version", LEGACY_VERSIONS)
def test_legacy_tools_list_is_tool_specs(h, version):
    sid, _ = h.initialize(version)
    tools = h.legacy(sid, "tools/list", version=version).json()["result"]["tools"]
    assert [(t["name"], t["description"], t["inputSchema"]) for t in tools] == \
        [(s.name, s.description, s.parameters) for s in TOOL_SPECS]
    for t in tools:
        if version < "2025-03-26":
            assert "annotations" not in t
        else:
            assert t["annotations"]["readOnlyHint"] is (t["name"] not in JOB_TOOLS)


def test_modern_tools_list_adds_only_conversation_id(h):
    result = h.modern("tools/list").json()["result"]
    assert result["resultType"] == "complete" and result["cacheScope"] == "public"
    assert isinstance(result["ttlMs"], int) and result["ttlMs"] >= 0
    tools = result["tools"]
    assert [t["name"] for t in tools] == [s.name for s in TOOL_SPECS]
    for tool, spec in zip(tools, TOOL_SPECS):
        assert tool["description"] == spec.description
        schema = copy.deepcopy(tool["inputSchema"])
        added = schema.get("properties", {}).pop("conversation_id", None)
        assert schema == spec.parameters
        assert (added is None) is (spec.name == "list_capabilities")
        if added:
            assert added["type"] == "string" and "30 minutes" in added["description"]
            assert "conversation_id" not in spec.parameters.get("required", [])


def test_tools_list_leaves_tool_specs_untouched(h):
    h.modern("tools/list")
    sid, _ = h.initialize()
    h.legacy(sid, "tools/list")
    assert [(s.name, s.description, s.parameters) for s in TOOL_SPECS] == SPECS_BEFORE


# ---------------------------------------------------------------- tools/call through the orchestrator's code

@pytest.mark.parametrize("version", LEGACY_VERSIONS)
def test_launch_creates_a_job_for_the_api_to_schedule_with_a_view_url(h, version):
    sid, _ = h.initialize(version)
    r = h.legacy_call(sid, "launch_analysis", version, location="Firenze", algorithm="ndvi", days_back=90)
    result = r.json()["result"]
    data = json.loads(result["content"][0]["text"])
    [job] = h.repo.all()
    assert r.created_jobs == [str(job.id)]
    assert result["isError"] is False and "resultType" not in result
    assert data["job_id"] == str(job.id) and data["status"] == "pending"
    assert data["date_range"] == "2025-10-17 to 2026-01-15"
    assert data["view_url"] == f"{WEB}/?job={job.id}"
    assert "conversation_id" not in data  # the session is the conversation
    assert ("structuredContent" in result) is (version >= "2025-06-18")
    assert job.params["geocoded_name"] == "Firenze, Toscana, Italia"


def test_validator_rejections_are_tool_errors_with_no_job(h):
    sid, _ = h.initialize()
    r = h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="traffic")
    result, data = tool_result(r)
    assert result["isError"] is True and "error" in data and "view_url" not in data
    r = h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="ndvi", days_back=100000)
    result, data = tool_result(r)
    assert result["isError"] is True and data["needs_user"] is True
    r = h.legacy_call(sid, "launch_analysis", location="   ", algorithm="ndvi")
    result, data = tool_result(r)
    assert result["isError"] is True and data["error"].startswith("Location is empty")
    assert h.repo.all() == [] and r.created_jobs == []


def test_argument_names_are_checked_against_tool_specs(h):
    sid, _ = h.initialize()
    result, data = tool_result(h.legacy_call(sid, "launch_analysis", algorithm="ndvi"))
    assert result["isError"] is True
    assert data["error"] == "Missing required argument(s) for launch_analysis: location."
    result, data = tool_result(h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="ndvi", bbox=[1, 2, 3, 4]))
    assert result["isError"] is True and data["error"].startswith("Unknown argument(s) for launch_analysis: bbox.")
    result, data = tool_result(h.legacy_call(sid, "list_capabilities", verbose=True))
    assert result["isError"] is True and "Accepted: none." in data["error"]
    assert h.repo.all() == []


def test_unknown_tool_and_malformed_call_are_protocol_errors(h):
    sid, _ = h.initialize()
    for params in ({"name": "delete_everything", "arguments": {}}, {"arguments": {}},
                   {"name": "launch_analysis", "arguments": ["Firenze"]}):
        r = h.legacy(sid, "tools/call", params)
        assert r.status == 200 and error_of(r)["code"] == -32602, params
    assert "Unknown tool: delete_everything" in error_of(h.legacy(sid, "tools/call", {"name": "delete_everything"}))["message"]


def test_list_capabilities_in_both_eras(h):
    sid, _ = h.initialize()
    _, legacy = tool_result(h.legacy_call(sid, "list_capabilities"))
    before = len(h.server.conversations)
    result, modern = tool_result(h.modern_call("list_capabilities"))
    assert legacy == modern and {a["name"] for a in modern["algorithms"]} >= {"ndvi", "flood", "lisa"}
    assert result["resultType"] == "complete" and "conversation_id" not in modern
    assert len(h.server.conversations) == before  # a stateless tool opens no conversation


def _ask_casentino(call):
    result, data = tool_result(call("launch_analysis", location="Casentino", algorithm="vegetation", days_back=60))
    assert result["isError"] is True and data["needs_user"] is True
    assert [c["location"] for c in data["candidates"]] == [VILLAGE, REGION]
    return data


def test_place_choice_spans_two_calls_of_a_legacy_session(h):
    sid, _ = h.initialize()
    call = lambda name, **a: h.legacy_call(sid, name, **a)  # noqa: E731
    _ask_casentino(call)
    searches = list(h.geocoder.searches)
    r = call("launch_analysis", location=REGION, algorithm="ndvi")
    _, data = tool_result(r)
    [job] = h.repo.all()
    assert job.params["geocoded_name"] == REGION and r.created_jobs == [str(job.id)]
    assert h.geocoder.searches == searches  # the listed candidate, no new lookup
    assert data["days_back"] == 60          # the period of the request that asked


def test_place_choice_spans_two_calls_through_the_conversation_id(h):
    data = _ask_casentino(h.modern_call)
    conv = data["conversation_id"]
    searches = list(h.geocoder.searches)
    r = h.modern_call("launch_analysis", location=REGION, algorithm="ndvi", conversation_id=conv)
    result, data = tool_result(r)
    assert result["isError"] is False and data["conversation_id"] == conv
    assert h.repo.all()[0].params["geocoded_name"] == REGION and h.geocoder.searches == searches
    # Without the handle a call is a new conversation: no choice is pending there.
    result, data = tool_result(h.modern_call("launch_analysis", location="Casentino", algorithm="ndvi"))
    assert data["candidates"] and data["conversation_id"] != conv


def test_conversation_state_carries_to_status_and_rerun(h):
    _, launched = tool_result(h.modern_call("launch_analysis", location="Firenze", algorithm="ndvi"))
    conv = launched["conversation_id"]
    result, status = tool_result(h.modern_call("get_job_status", conversation_id=conv))
    assert result["isError"] is False and status["job_id"] == launched["job_id"]
    assert status["view_url"] == f"{WEB}/?job={launched['job_id']}"
    r = h.modern_call("rerun_with_different_algorithm", algorithm="ndwi", conversation_id=conv)
    _, rerun = tool_result(r)
    first, second = h.repo.all()
    assert second.algorithm == "ndwi" and second.bbox == first.bbox
    assert r.created_jobs == [rerun["job_id"]] == [str(second.id)]
    # A new conversation has neither.
    result, data = tool_result(h.modern_call("get_job_status"))
    assert result["isError"] is True and "No analysis was launched in this conversation" in data["error"]
    result, data = tool_result(h.modern_call("rerun_with_different_algorithm", algorithm="ndwi"))
    assert result["isError"] is True and data["needs_user"] is True


def test_unknown_conversation_id_is_a_tool_error_that_says_to_omit_it(h):
    result, data = tool_result(h.modern_call("get_job_status", conversation_id="0" * 32))
    assert result["isError"] is True and "Omit conversation_id" in data["error"]
    sid, _ = h.initialize()  # a legacy session id is not a conversation handle
    result, data = tool_result(h.modern_call("get_job_status", conversation_id=sid))
    assert result["isError"] is True


def test_status_of_a_failed_job_is_not_a_tool_error(h):
    sid, _ = h.initialize()
    _, launched = tool_result(h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="ndvi"))
    h.repo.get(h.repo.all()[0].id).status = "failed"
    result, data = tool_result(h.legacy_call(sid, "get_job_status", job_id=launched["job_id"]))
    assert result["isError"] is False and data["status"] == "failed" and data["view_url"]


def test_query_database_without_a_data_agent_says_not_configured(h):
    sid, _ = h.initialize()
    result, data = tool_result(h.legacy_call(sid, "query_database", question="quante analisi?"))
    assert result["isError"] is True and data["error"] == "Querying stored results is not configured on this server."


def test_query_database_goes_through_the_data_agent_and_its_gate():
    agent = DataAgent(ScriptedProvider([run_sql(GOOD_SQL), refuse("Not a question about stored analyses.")]),
                      models=["m"], executor=FakeExecutor(ROWS))
    h = Harness(data_agent=agent)
    result, data = tool_result(h.modern_call("query_database", question="quanti ettari in allerta?"))
    assert result["isError"] is False and data["status"] == "ok"
    assert data["rows"] == [{"severity_label": "alert", "total_area_ha": 12.0}] and data["sql"] == GOOD_SQL and "conversation_id" in data
    result, data = tool_result(h.modern_call("query_database", question="che tempo fa?"))
    assert result["isError"] is True and data["status"] == "refused"
    assert h.repo.all() == []


def test_query_database_passes_the_conversation_area_as_a_hint():
    stub = StubDataAgent()
    seen = []
    stub.answer = lambda q, area_hint=None: (seen.append(area_hint), StubDataAgent.answer(stub, q))[1]
    h = Harness(data_agent=stub)
    sid, _ = h.initialize()
    h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="ndvi")
    h.legacy_call(sid, "query_database", question="quanto verde?")
    assert seen and "Firenze, Toscana, Italia" in seen[0]


def test_job_tools_and_database_questions_are_rate_limited():
    h = Harness(data_agent=StubDataAgent(), job_calls_per_window=2, query_calls_per_window=1, rate_window_sec=600)
    sid, _ = h.initialize()
    for _ in range(2):
        assert tool_result(h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="ndvi"))[0]["isError"] is False
    result, data = tool_result(h.legacy_call(sid, "rerun_with_different_algorithm", algorithm="ndwi"))
    assert result["isError"] is True and "at most 2 in 10 minutes" in data["error"]
    assert data["retry_after_sec"] == 600 and len(h.repo.all()) == 2
    assert tool_result(h.legacy_call(sid, "get_job_status"))[0]["isError"] is False  # not limited
    assert tool_result(h.legacy_call(sid, "query_database", question="a"))[0]["isError"] is False
    assert tool_result(h.legacy_call(sid, "query_database", question="b"))[0]["isError"] is True
    h.clock.now += 600
    assert tool_result(h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="ndvi"))[0]["isError"] is False


def test_tool_results_are_plain_json():
    assert mcp._plain({"a": Decimal("12.5"), "b": float("nan"), "c": math.inf, "d": (1, 2),
                       "e": datetime(2026, 1, 15, tzinfo=timezone.utc), "f": date(2026, 1, 1)}) == {
        "a": 12.5, "b": None, "c": None, "d": [1, 2], "e": "2026-01-15T00:00:00+00:00", "f": "2026-01-01"}


# ---------------------------------------------------------------- JSON-RPC envelope

@pytest.mark.parametrize("raw", [b"{not json", b"\xff\xfe{}", b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "x": NaN}', b""])
def test_unparseable_body_is_parse_error_without_id(h, raw):
    r = h.post(None, raw=raw)
    assert r.status == 400 and r.json() == {"jsonrpc": "2.0", "error": {
        "code": -32700, "message": "Parse error: the body is not UTF-8 JSON."}}


@pytest.mark.parametrize("message, has_id", [
    ({"jsonrpc": "1.0", "id": 7, "method": "ping"}, True),
    ({"id": 7, "method": "ping"}, True),
    ({"jsonrpc": "2.0", "id": None, "method": "ping"}, False),
    ({"jsonrpc": "2.0", "id": 1.5, "method": "ping"}, False),
    ({"jsonrpc": "2.0", "id": True, "method": "ping"}, False),
    ({"jsonrpc": "2.0", "id": 7, "method": 12}, True),
    ({"jsonrpc": "2.0", "id": 7, "method": "ping", "result": {}}, True),
    ({"jsonrpc": "2.0", "id": 7}, True),
    (42, False),
    ("ping", False),
])
def test_invalid_requests_are_invalid_request(h, message, has_id):
    r = h.post(message)
    assert r.status == 400 and error_of(r)["code"] == -32600
    assert ("id" in r.json()) is has_id


def test_params_must_be_an_object(h):
    sid, _ = h.initialize()
    r = h.legacy(sid, "tools/list", params=["a"])
    assert r.status == 200 and error_of(r)["code"] == -32602


def test_client_responses_are_accepted_only_in_a_legacy_session(h):
    response = {"jsonrpc": "2.0", "id": "s-1", "result": {}}
    assert h.post(response).status == 400
    sid, _ = h.initialize()
    assert h.post(response, {"Mcp-Session-Id": sid}).status == 202


def test_batches_only_in_a_2025_03_26_session(h):
    sid, _ = h.initialize("2025-03-26")
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "launch_analysis",
                                                                     "arguments": {"location": "Firenze", "algorithm": "ndvi"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
    ]
    r = h.post(batch, {"Mcp-Session-Id": sid})
    assert r.status == 200
    replies = {m["id"]: m for m in r.json()}
    assert set(replies) == {1, 2, 3}  # the notification is not answered
    assert replies[1]["result"] == {} and replies[3]["error"]["code"] == -32600
    assert r.created_jobs == [str(h.repo.all()[0].id)]
    assert h.post([{"jsonrpc": "2.0", "method": "notifications/initialized"}], {"Mcp-Session-Id": sid}).status == 202
    assert h.post([], {"Mcp-Session-Id": sid}).status == 400
    newer, _ = h.initialize("2025-06-18")
    r = h.post([{"jsonrpc": "2.0", "id": 1, "method": "ping"}], {"Mcp-Session-Id": newer})
    assert r.status == 400 and error_of(r)["code"] == -32600
    assert h.post([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]).status == 400


# ---------------------------------------------------------------- transport

@pytest.mark.parametrize("content_type, status", [
    ("application/json", 200), ("application/json; charset=utf-8", 200), ("Application/JSON", 200),
    ("text/plain", 415), ("application/x-www-form-urlencoded", 415), (None, 415),
])
def test_content_type_must_be_json(h, content_type, status):
    headers = {"Accept": "application/json"}
    if content_type:
        headers["Content-Type"] = content_type
    r = h.server.handle("POST", headers, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode())
    assert r.status == status


@pytest.mark.parametrize("accept, status", [
    (None, 200), ("application/json, text/event-stream", 200), ("*/*", 200), ("application/*", 200),
    ("text/html", 406), ("application/json;q=0, text/event-stream", 406),
])
def test_accept_must_allow_json(h, accept, status):
    headers = {"Content-Type": "application/json"}
    if accept:
        headers["Accept"] = accept
    r = h.server.handle("POST", headers, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode())
    assert r.status == status


def test_oversized_body_is_413(h):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * MAX_BODY_BYTES}}).encode()
    r = h.server.handle("POST", JSON_HEADERS, body)
    assert r.status == 413 and error_of(r)["code"] == -32600


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH"])
def test_other_http_methods_are_405(h, method):
    r = h.server.handle(method, {"Accept": "text/event-stream"})
    assert r.status == 405 and r.headers["Allow"] == "POST, DELETE"


def test_listen_acknowledges_an_empty_filter_and_closes_gracefully(h):
    r = h.modern("subscriptions/listen", {"notifications": {"toolsListChanged": True}}, id_="listen-1")
    assert r.status == 200 and r.headers["Content-Type"] == "text/event-stream"
    events = [json.loads(line[len("data: "):]) for line in r.body.decode().splitlines() if line.startswith("data: ")]
    ack, done = events
    assert ack["method"] == "notifications/subscriptions/acknowledged" and "id" not in ack
    assert ack["params"] == {"_meta": {"io.modelcontextprotocol/subscriptionId": "listen-1"}, "notifications": {}}
    assert done["id"] == "listen-1" and done["result"]["resultType"] == "complete"
    assert done["result"]["_meta"]["io.modelcontextprotocol/subscriptionId"] == "listen-1"


# ---------------------------------------------------------------- sessions

def test_delete_ends_the_session_and_its_orchestrator_session(h):
    sid, _ = h.initialize()
    h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="ndvi")
    assert h.sessions.get_or_create(sid).get_context("last_job_id")
    assert h.server.handle("DELETE", {"Mcp-Session-Id": sid}).status == 204
    assert h.sessions.get_or_create(sid).get_context("last_job_id") is None
    r = h.legacy(sid, "tools/list")
    assert r.status == 404 and error_of(r) == {"code": -32001, "message": "Session not found"}
    assert h.server.handle("DELETE", {"Mcp-Session-Id": sid}).status == 404
    assert h.server.handle("DELETE", {}).status == 405


def test_unknown_session_is_404_so_the_client_initializes_again(h):
    r = h.legacy("f" * 32, "tools/list")
    assert r.status == 404 and error_of(r)["code"] == -32001
    assert h.legacy("f" * 32, "notifications/initialized", notification=True).status == 404


@pytest.mark.parametrize("header, status", [(None, 200), ("2025-06-18", 200), ("2025-03-26", 200),
                                            (MODERN, 400), ("garbage", 400)])
def test_protocol_version_header_in_a_session(h, header, status):
    sid, _ = h.initialize("2025-06-18")
    assert h.legacy(sid, "tools/list", version=header).status == status


def test_idle_sessions_expire_and_use_keeps_them_alive(h):
    sid, _ = h.initialize()
    h.legacy_call(sid, "launch_analysis", location="Firenze", algorithm="ndvi")
    ttl = h.server.ttl_sec
    for _ in range(3):  # used every ttl - 1 seconds: alive well past one ttl
        h.clock.now += ttl - 1
        assert h.legacy(sid, "ping").status == 200
    h.clock.now += ttl + 1
    assert h.legacy(sid, "ping").status == 404
    assert h.sessions.get_or_create(sid).get_context("last_job_id") is None


def test_conversations_are_capped_least_recently_used_first():
    h = Harness(max_conversations=2)
    first, _ = h.initialize()
    second, _ = h.initialize()
    h.legacy_call(first, "launch_analysis", location="Firenze", algorithm="ndvi")  # first is now the most recent
    third, _ = h.initialize()
    assert h.legacy(second, "ping").status == 404
    assert h.legacy(first, "ping").status == 200 and h.legacy(third, "ping").status == 200
    assert len(h.server.conversations) == 2


# ---------------------------------------------------------------- Origin and Host (DNS rebinding)

@pytest.mark.parametrize("origin, allowed", [
    (None, True),
    ("http://localhost:5173", True), ("http://localhost", True), ("https://127.0.0.1:8443", True),
    ("http://[::1]:6274", True), ("http://LOCALHOST:5173", True),
    ("null", False), ("", False), ("http://evil.example", False), ("https://evil.example:5173", False),
    ("http://localhost.evil.example", False), ("http://127.0.0.1.nip.io", False), ("http://127.0.0.2", False),
    ("file://", False), ("ws://localhost:5173", False), ("chrome-extension://abc", False),
    ("http://localhost:5173/path", False), ("http://user@localhost", False), ("http://localhost:port", False),
    ("http://[::1", False),
])
def test_origin_check(origin, allowed):
    assert origin_allowed(origin) is allowed
    assert (refusal(origin, "localhost:8001") is None) is allowed


@pytest.mark.parametrize("host, allowed", [
    (None, True), ("localhost:8001", True), ("localhost", True), ("127.0.0.1:8001", True), ("[::1]:8001", True),
    ("evil.example:8001", False), ("rebind.evil.example", False), ("", False), ("localhost:8001/x", False),
    ("user@localhost", False),
])
def test_host_check(host, allowed):
    assert host_allowed(host) is allowed
    assert (refusal(None, host) is None) is allowed


def test_accepts_reads_q_values():
    assert accepts("text/event-stream, application/json;q=0.5", "application/json")
    assert not accepts("application/json;q=0", "application/json")
    assert accepts(None, "text/event-stream") and accepts("", "text/event-stream")


# ---------------------------------------------------------------- instructions

def test_instructions_carry_the_answering_rules_and_stay_short():
    rules = mcp.answering_rules()
    for modern in (True, False):
        text = mcp.instructions(modern=modern)
        assert len(text) < 4096  # clients truncate longer instructions
        for rule in rules:
            assert f"- {rule}" in text
        assert ("conversation_id" in text) is modern
        for phrase in ("get_job_status", "view_url", "date_range", "water seen in the analysis period",
                       "threshold", "smaller patches", "coverage", "never choose one yourself"):
            assert phrase in text, phrase
        assert "skill://eo-brain/" in text and "resources/list" in text


def test_instructions_rules_are_the_orchestrators_own_verbatim():
    """Alignment: the MCP rules are the core rules marked mcp, then the "Key rules" of the
    coverage and analytics skills, word for word, so an external agent and the chat model
    answer under the same rules."""
    rules = mcp.answering_rules()
    core = [rule.text for rule in CORE_RULES if rule.mcp]
    assert {rule.key for rule in CORE_RULES if rule.mcp} == {"errors", "after_launch", "numbers"}
    assert rules[:len(core)] == core
    assert all(f"{i}. {text}" in SYSTEM_PROMPT for i, text in
               ((i, r.text) for i, r in enumerate(CORE_RULES, 1) if r.mcp))
    skill_rules = rules[len(core):]
    registry = default_registry()
    sources = {name: registry.load(name) for name in mcp.MCP_SKILL_RULES}
    assert skill_rules == [rule for name in mcp.MCP_SKILL_RULES for rule in sources[name].key_rules()]
    for name, doc in sources.items():
        for rule in doc.key_rules():
            assert f"- {rule}\n" in doc.body, (name, rule)  # one line each in the SKILL.md
    assert len(skill_rules) == 5


def test_a_skill_without_key_rules_is_an_error(tmp_path):
    skill = tmp_path / "no-rules"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: no-rules\ndescription: d\n---\n# Body\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        mcp.answering_rules(SkillRegistry(tmp_path), ("no-rules",))
