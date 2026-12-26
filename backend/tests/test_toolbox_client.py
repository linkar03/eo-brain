"""
The analytics catalog (mcp-toolbox/tools.yaml), its MCP Toolbox client and
the tools built on it: run_catalog_query and load_existing_analysis.

Offline: Toolbox is a small HTTP server in a thread that answers like the
real one (checked against toolbox 1.21.0: server/discover, tools/list,
tools/call with one JSON text item per row, isError for a bad value), and
the in-process executor is a fake. The statements themselves run on
PostGIS in tests/test_db_toolbox_sql.py.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

import pytest
import yaml

from eo_brain.agent import toolbox_client as tc
from eo_brain.agent.brain import AGENT_TOOL_SPECS, TOOL_SPECS, ToolInvocation, tool_ok, tool_source, trace_entry
from eo_brain.agent.sql_exec import QueryError, QueryResult
from eo_brain.agent.toolbox_client import (
    CATALOG_QUERIES,
    AnalyticsCatalog,
    CatalogError,
    CatalogUnavailable,
    IdTokenHeaders,
    ToolboxClient,
    ToolboxToolError,
    ToolboxUnavailable,
    bind_arguments,
    catalog_from_env,
    load_catalog,
    parse_catalog,
    pyformat,
)
from evals.stubs import FIXED_NOW
from tests.test_agent_brain import Harness as AgentHarness, call, text
from tests.test_mcp_server import Harness as McpHarness, tool_result

REPO = Path(__file__).resolve().parents[2]
CATALOG_FILE = REPO / "mcp-toolbox" / "tools.yaml"
CATALOG = load_catalog(CATALOG_FILE)
ID4 = "00000000-0000-4000-a000-000000000004"


def documents(path=CATALOG_FILE):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


# -- A Toolbox stand-in --

class FakeToolbox:
    """
    Answers MCP like toolbox 1.21.0. ``rows[name]`` are the rows of a tool;
    ``mode`` changes the next answers: ok, tool_error, rpc_error, http_403,
    sse, garbage, slow, old (no 2026-07-28).
    """

    def __init__(self):
        self.rows = {name: [] for name in CATALOG_QUERIES}
        self.mode = "ok"
        self.requests = []  # (path, headers, body)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                headers = {k.lower(): v for k, v in self.headers.items()}  # case-insensitive
                fake.requests.append((self.path, headers, body))
                status, ctype, payload = fake.answer(body)
                if fake.mode == "slow":
                    time.sleep(0.5)
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client gave up first (mode "slow")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = False  # close() waits for every request it is answering
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                                       daemon=True)
        self.thread.start()

    def result(self, body, result):
        return {"jsonrpc": "2.0", "id": body["id"], "result": {"resultType": "complete", **result}}

    def answer(self, body):
        if self.mode == "http_403":
            return 403, "text/plain", b"Forbidden"
        if self.mode == "garbage":
            return 200, "application/json", b"<html>not json</html>"
        method = body["method"]
        if method == "server/discover":
            versions = ["2025-11-25"] if self.mode == "old" else ["2025-11-25", "2026-07-28"]
            reply = self.result(body, {"supportedVersions": versions, "capabilities": {"tools": {}}})
        elif method == "tools/list":
            reply = self.result(body, {"tools": [{"name": n, "inputSchema": {"type": "object"}}
                                                 for n in CATALOG_QUERIES]})
        elif self.mode == "rpc_error":
            reply = {"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32602, "message": "unknown tool"}}
        elif self.mode == "tool_error":
            reply = self.result(body, {"content": [{"type": "text", "text": "provided parameters were invalid"}],
                                       "isError": True})
        else:
            name = body["params"]["name"]
            reply = self.result(body, {"content": [{"type": "text", "text": json.dumps(r)}
                                                   for r in self.rows[name]]})
        payload = json.dumps(reply).encode()
        if self.mode == "sse":
            return 200, "text/event-stream", b"event: message\ndata: " + payload + b"\n\n"
        return 200, "application/json", payload

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def toolbox():
    fake = FakeToolbox()
    yield fake
    fake.close()


def closed_port_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


class FakeExecutor:
    """The in-process executor: records (sql, params) and returns canned rows."""

    def __init__(self, columns=(), rows=(), error=None):
        self.columns, self.rows, self.error = list(columns), [list(r) for r in rows], error
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, dict(params or {})))
        if self.error:
            raise self.error
        return QueryResult(columns=self.columns, rows=self.rows, row_count=len(self.rows), truncated=False)


# -- The catalog file --

def test_catalog_has_the_eight_queries_in_order():
    assert list(CATALOG) == list(CATALOG_QUERIES)
    assert all(t.source == "eo-postgis-ro" for t in CATALOG.values())


def test_catalog_toolsets():
    sets = {d["name"]: d["tools"] for d in documents() if d["kind"] == "toolset"}
    assert sets == {"eo-readonly-analytics": list(CATALOG_QUERIES),
                    "eo-diagnostics": ["list_recent_analyses", "get_analysis_details"]}


def test_source_is_the_read_only_role_from_the_environment():
    [source] = [d for d in documents() if d["kind"] == "source"]
    assert source == {
        "kind": "source", "name": "eo-postgis-ro", "type": "postgres",
        "host": "${AGENT_DB_HOST}", "port": "${AGENT_DB_PORT:5432}",
        "database": "${AGENT_DB_NAME:eo_brain}", "user": "${AGENT_DB_USER:agent_reader}",
        "password": "${AGENT_DB_PASSWORD}",
    }


def test_every_tool_is_annotated_read_only():
    for doc in documents():
        if doc["kind"] == "tool":
            assert doc["annotations"] == {"readOnlyHint": True, "destructiveHint": False,
                                          "idempotentHint": True, "openWorldHint": False}, doc["name"]


def test_statements_read_only_the_agent_views_and_never_return_geometry():
    for tool in CATALOG.values():
        sql = " ".join(tool.statement.split())
        assert sql.upper().startswith("SELECT ")
        assert ";" not in sql and "--" not in sql and "/*" not in sql
        relations = set(re.findall(r"\b(?:FROM|JOIN)\s+([a-z_.]+)", sql, flags=re.I))
        assert relations <= {"agent.analyses", "agent.index_value_distribution", "agent.severity_areas",
                             "agent.analysis_severity_summary", "agent.alert_areas"}, (tool.name, relations)
        assert not re.search(r"\bselect\s+\*|\.\*", sql, flags=re.I), tool.name
        # footprint and geometry only inside the overlap predicate and the overlap area
        spatial = sql.replace("ST_Area(ST_Intersection(a.footprint, b.footprint)::geography)", "")
        spatial = spatial.replace("ST_Intersects(a.footprint, b.footprint)", "")
        assert not re.search(r"\b(footprint|geometry|geom)\b", spatial), tool.name


def test_every_limit_is_a_parameter_capped_at_100():
    limits = 0
    for tool in CATALOG.values():
        for m in re.finditer(r"LIMIT\s+(.*)", tool.statement):
            limits += 1
            cap = re.fullmatch(r"LEAST\(GREATEST\(\$(\d+)::integer, 1\), 100\)", m.group(1).strip())
            assert cap, (tool.name, m.group(0))
            assert tool.parameters[int(cap.group(1)) - 1].type == "integer"
    assert limits == 2  # list_recent_analyses, get_top_alert_zones


def test_placeholders_are_the_parameters_and_none_is_inside_a_string():
    for tool in CATALOG.values():
        used = {int(n) for n in re.findall(r"\$(\d+)", tool.statement)}
        assert used == set(range(1, len(tool.parameters) + 1)), tool.name
        for literal in re.findall(r"'[^']*'", tool.statement):
            assert "$" not in literal, (tool.name, literal)


def test_parameter_types_and_ranges():
    by = {(t.name, p.name): p for t in CATALOG.values() for p in t.parameters}
    for (tool, name), p in by.items():
        if name.startswith("analysis_id"):
            assert p.type == "string" and p.required, (tool, name)
        if name in ("threshold", "value_from", "value_to"):
            assert (p.type, p.min_value, p.max_value, p.required) == ("float", -1, 1, True), (tool, name)
        if name == "limit_rows":
            assert p.type == "integer" and not p.required and isinstance(p.default, int)
    assert [p.name for p in CATALOG["list_recent_analyses"].parameters if not p.required] == [
        "algorithm", "location_pattern", "status", "limit_rows"]


def test_limit_rows_is_described_as_the_number_the_user_asks_for():
    spec = next(t for t in TOOL_SPECS if t.name == "run_catalog_query")
    described = spec.parameters["properties"]["limit_rows"]["description"]
    assert described == 'How many rows the user asks for, 1 to 100: 1 for "the largest", 3 for "the top three".'


def test_the_chat_tool_spec_matches_the_catalog():
    spec = next(t for t in TOOL_SPECS if t.name == "run_catalog_query")
    props = spec.parameters["properties"]
    assert props["query"]["enum"] == list(CATALOG_QUERIES)
    assert spec.parameters["required"] == ["query"]
    json_type = {"string": "string", "integer": "integer", "float": "number"}
    params = {}
    for tool in CATALOG.values():
        for p in tool.parameters:
            assert params.setdefault(p.name, json_type[p.type]) == json_type[p.type], p.name
    assert {k: v["type"] for k, v in props.items() if k != "query"} == params
    for tool in CATALOG.values():  # the description lists every query with its parameters
        listed = re.search(rf"{tool.name} \(([^)]*)\)", spec.description) or re.search(
            rf"{tool.name}(?:, [a-z_]+)* \(([^)]*)\)", spec.description)
        assert listed, tool.name
        assert listed.group(1).split(", ") == list(tool.param_names), tool.name
    assert "run_catalog_query" in {t.name for t in AGENT_TOOL_SPECS}
    assert "load_existing_analysis" in {t.name for t in AGENT_TOOL_SPECS}


@pytest.mark.parametrize("bad, message", [
    ("kind: tool\nname: x\ntype: postgres-execute-sql\nsource: s\nstatement: SELECT 1\n", "only postgres-sql"),
    ("kind: tool\nname: x\ntype: postgres-sql\nsource: s\n", "needs a name and a statement"),
    ("kind: tool\nname: x\ntype: postgres-sql\nstatement: SELECT 1\n---\n"
     "kind: tool\nname: x\ntype: postgres-sql\nstatement: SELECT 2\n", "defined twice"),
    ("kind: tool\nname: x\ntype: postgres-sql\nstatement: SELECT $1\nparameters:\n"
     "  - {name: p, type: map}\n", "type must be one of"),
    ("kind: tool\nname: [unclosed\n", "not valid YAML"),
])
def test_parse_catalog_rejects_what_it_cannot_run(bad, message):
    with pytest.raises(CatalogError, match=re.escape(message)):
        parse_catalog(bad)


# -- Arguments --

def test_bind_applies_defaults_and_keeps_the_declared_order():
    assert bind_arguments(CATALOG["list_recent_analyses"], {"algorithm": "ndvi"}) == {
        "algorithm": "ndvi", "location_pattern": "", "status": "", "limit_rows": 10}


def test_bind_rejects_a_parameter_of_another_query():
    with pytest.raises(CatalogError, match=r"does not take threshold \(it takes: analysis_id\)"):
        bind_arguments(CATALOG["get_analysis_details"], {"analysis_id": ID4, "threshold": 0.5})


def test_bind_needs_every_required_parameter():
    with pytest.raises(CatalogError, match="needs threshold"):
        bind_arguments(CATALOG["get_index_area_above_threshold"], {"analysis_id": ID4})


@pytest.mark.parametrize("args, message", [
    ({"analysis_id": ID4, "threshold": "0.65"}, "must be a number"),
    ({"analysis_id": ID4, "threshold": True}, "must be a number"),
    ({"analysis_id": ID4, "threshold": float("nan")}, "must be a number"),
    ({"analysis_id": ID4, "threshold": float("inf")}, "must be a number"),
    ({"analysis_id": ID4, "threshold": 1.5}, "must be at most 1"),
    ({"analysis_id": ID4, "threshold": -2}, "must be at least -1"),
    ({"analysis_id": 4, "threshold": 0.5}, "must be text"),
    ({"analysis_id": "x" * 201, "threshold": 0.5}, "too long"),
    ({"analysis_id": "a\x00b", "threshold": 0.5}, "too long"),
])
def test_bind_checks_each_value(args, message):
    with pytest.raises(CatalogError, match=message):
        bind_arguments(CATALOG["get_index_area_above_threshold"], args)


def test_bind_takes_a_whole_float_as_an_integer_and_none_as_not_given():
    tool = CATALOG["get_top_alert_zones"]
    assert bind_arguments(tool, {"analysis_id": ID4, "limit_rows": 3.0, "severity_label": None}) == {
        "analysis_id": ID4, "severity_label": "", "limit_rows": 3}
    with pytest.raises(CatalogError, match="whole number"):
        bind_arguments(tool, {"analysis_id": ID4, "limit_rows": 2.5})


def test_pyformat_names_the_placeholders_and_escapes_percent():
    sql = pyformat(CATALOG["list_recent_analyses"])
    assert "'%%' || %(location_pattern)s::text || '%%'" in sql
    assert "LEAST(GREATEST(%(limit_rows)s::integer, 1), 100)" in sql
    for tool in CATALOG.values():
        converted = pyformat(tool)
        assert not re.search(r"\$\d", converted), tool.name
        assert set(re.findall(r"%\((\w+)\)s", converted)) == set(tool.param_names)
    above = pyformat(CATALOG["get_index_area_above_threshold"])
    assert above.count("%(threshold)s") == 4  # $2 is used four times


def test_pyformat_rejects_a_placeholder_without_parameter():
    tool = tc.CatalogTool(name="x", description="", parameters=(), statement="SELECT $1")
    with pytest.raises(CatalogError, match=r"\$1 has no parameter"):
        pyformat(tool)


# -- ToolboxClient over MCP --

def test_client_discovers_lists_and_invokes(toolbox):
    toolbox.rows["get_analysis_details"] = [{"analysis_id": ID4, "status": "completed", "coverage_pct": 41.5}]
    client = ToolboxClient(toolbox.url)
    assert client.is_available()
    assert [t["name"] for t in client.list_tools()] == list(CATALOG_QUERIES)
    columns, rows = client.invoke("get_analysis_details", {"analysis_id": ID4})
    assert columns == ["analysis_id", "status", "coverage_pct"]
    assert rows == [[ID4, "completed", 41.5]]

    path, headers, body = toolbox.requests[-1]
    assert path == "/mcp"
    assert headers["mcp-protocol-version"] == "2026-07-28"
    assert headers["mcp-method"] == "tools/call" and headers["mcp-name"] == "get_analysis_details"
    assert "application/json" in headers["accept"] and "text/event-stream" in headers["accept"]
    assert body["params"]["arguments"] == {"analysis_id": ID4}
    assert body["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
    discover = toolbox.requests[0]
    assert discover[2]["method"] == "server/discover" and "mcp-name" not in discover[1]


def test_no_rows_is_an_empty_result(toolbox):
    assert ToolboxClient(toolbox.url).invoke("list_recent_analyses", {}) == ([], [])


def test_toolset_endpoint(toolbox):
    client = ToolboxClient(toolbox.url + "/", toolset="eo-readonly-analytics")
    assert client.endpoint == toolbox.url + "/mcp/eo-readonly-analytics"
    assert client.is_available()
    assert toolbox.requests[-1][0] == "/mcp/eo-readonly-analytics"


@pytest.mark.parametrize("mode, error, message", [
    ("tool_error", ToolboxToolError, "provided parameters were invalid"),
    ("rpc_error", ToolboxToolError, "unknown tool"),
    ("http_403", ToolboxUnavailable, "HTTP 403"),
    ("garbage", ToolboxUnavailable, "other than JSON"),
])
def test_invoke_errors(toolbox, mode, error, message):
    toolbox.mode = mode
    with pytest.raises(error, match=message):
        ToolboxClient(toolbox.url).invoke("get_analysis_details", {"analysis_id": ID4})


def test_server_sent_events_are_read(toolbox):
    toolbox.mode = "sse"
    toolbox.rows["list_recent_analyses"] = [{"analysis_id": ID4}]
    assert ToolboxClient(toolbox.url).invoke("list_recent_analyses", {}) == (["analysis_id"], [[ID4]])


def test_a_toolbox_without_protocol_2026_is_not_used(toolbox):
    toolbox.mode = "old"
    assert not ToolboxClient(toolbox.url).is_available()


def test_unreachable_and_slow_toolbox_are_unavailable(toolbox):
    assert not ToolboxClient(closed_port_url(), timeout_s=1.0).is_available()
    toolbox.mode = "slow"
    started = time.monotonic()
    assert not ToolboxClient(toolbox.url, timeout_s=0.2).is_available()
    assert time.monotonic() - started < 0.45


def test_availability_is_remembered_for_a_while():
    calls, now = [], [100.0]

    def transport(url, body, headers, timeout):
        calls.append(json.loads(body)["method"])
        raise ConnectionRefusedError("refused")

    client = ToolboxClient("http://toolbox:5000", transport=transport, clock=lambda: now[0],
                           availability_ttl_s=30)
    assert not client.is_available() and not client.is_available()
    assert calls == ["server/discover"]
    now[0] += 31
    assert not client.is_available()
    assert calls == ["server/discover"] * 2


def test_headers_provider_is_sent_and_its_failure_is_unavailability(toolbox):
    client = ToolboxClient(toolbox.url, headers=lambda: {"Authorization": "Bearer t0k"})
    assert client.is_available()
    assert toolbox.requests[-1][1]["authorization"] == "Bearer t0k"

    def broken():
        raise RuntimeError("no credentials")

    assert not ToolboxClient(toolbox.url, headers=broken).is_available()


def test_id_token_headers_reuse_a_token_until_it_expires():
    fetched, now = [], [0.0]

    def fetch(audience):
        fetched.append(audience)
        return f"token-{len(fetched)}"

    headers = IdTokenHeaders("https://toolbox-abc.a.run.app", fetch=fetch, clock=lambda: now[0], lifetime_s=100)
    assert headers() == {"Authorization": "Bearer token-1"}
    now[0] = 99
    assert headers() == {"Authorization": "Bearer token-1"}
    now[0] = 100
    assert headers() == {"Authorization": "Bearer token-2"}
    assert fetched == ["https://toolbox-abc.a.run.app"] * 2


def test_client_needs_an_http_url():
    with pytest.raises(ValueError, match="http"):
        ToolboxClient("toolbox:5000")


# -- AnalyticsCatalog: Toolbox first, then the in-process executor --

def test_toolbox_answers_when_it_is_up(toolbox):
    toolbox.rows["get_index_area_above_threshold"] = [{"threshold": 0.65, "area_ha": 554.32}]
    executor = FakeExecutor()
    catalog = AnalyticsCatalog(CATALOG, toolbox=ToolboxClient(toolbox.url), executor=executor)
    result = catalog.run("get_index_area_above_threshold", {"analysis_id": ID4, "threshold": 0.65})
    assert (result.source, result.columns, result.rows) == ("mcp_toolbox", ["threshold", "area_ha"],
                                                            [[0.65, 554.32]])
    assert result.sql == CATALOG["get_index_area_above_threshold"].statement.strip()
    assert executor.calls == []
    assert toolbox.requests[-1][2]["params"]["arguments"] == {"analysis_id": ID4, "threshold": 0.65}


def test_executor_answers_when_toolbox_is_down():
    executor = FakeExecutor(["mapped_zones"], [[3]])
    catalog = AnalyticsCatalog(CATALOG, toolbox=ToolboxClient(closed_port_url(), timeout_s=1.0),
                               executor=executor)
    result = catalog.run("list_recent_analyses", {"status": "completed"})
    assert (result.source, result.rows) == ("data_agent_sql", [[3]])
    [(sql, params)] = executor.calls
    assert sql == pyformat(CATALOG["list_recent_analyses"])
    assert params == {"algorithm": "", "location_pattern": "", "status": "completed", "limit_rows": 10}


def test_a_toolbox_that_fails_mid_call_falls_back_and_is_skipped_for_a_while(toolbox):
    client = ToolboxClient(toolbox.url)
    assert client.is_available()
    toolbox.mode = "http_403"
    executor = FakeExecutor()
    catalog = AnalyticsCatalog(CATALOG, toolbox=client, executor=executor)
    assert catalog.run("get_analysis_details", {"analysis_id": ID4}).source == "data_agent_sql"
    seen = len(toolbox.requests)
    catalog.run("get_analysis_details", {"analysis_id": ID4})
    assert len(toolbox.requests) == seen  # not asked again within the availability window
    assert len(executor.calls) == 2


def test_a_tool_error_from_toolbox_is_not_retried_in_process(toolbox):
    toolbox.mode = "tool_error"
    executor = FakeExecutor()
    catalog = AnalyticsCatalog(CATALOG, toolbox=ToolboxClient(toolbox.url), executor=executor)
    with pytest.raises(ToolboxToolError):
        catalog.run("get_analysis_details", {"analysis_id": ID4})
    assert executor.calls == []


def test_without_toolbox_and_executor_the_catalog_is_unavailable():
    with pytest.raises(CatalogUnavailable, match="neither MCP Toolbox nor the analytics database"):
        AnalyticsCatalog(CATALOG).run("get_analysis_details", {"analysis_id": ID4})


def test_bad_arguments_are_rejected_before_any_call(toolbox):
    executor = FakeExecutor()
    catalog = AnalyticsCatalog(CATALOG, toolbox=ToolboxClient(toolbox.url), executor=executor)
    with pytest.raises(CatalogError, match="Unknown query 'drop_everything'"):
        catalog.run("drop_everything", {})
    with pytest.raises(CatalogError, match="needs analysis_id"):
        catalog.run("get_analysis_details", {})
    assert toolbox.requests == [] and executor.calls == []


def test_toolbox_rows_get_the_executor_caps(toolbox):
    toolbox.rows["get_top_alert_zones"] = [{"feature_id": i, "note": "x" * 50} for i in range(10)]
    catalog = AnalyticsCatalog(CATALOG, toolbox=ToolboxClient(toolbox.url), max_rows=4)
    result = catalog.run("get_top_alert_zones", {"analysis_id": ID4})
    assert (result.row_count, result.truncated) == (4, True)
    catalog = AnalyticsCatalog(CATALOG, toolbox=ToolboxClient(toolbox.url), max_payload_chars=200)
    result = catalog.run("get_top_alert_zones", {"analysis_id": ID4})
    assert result.truncated and 0 < result.row_count < 4


def test_long_text_from_toolbox_is_cut_like_the_executor_cuts_it(toolbox):
    toolbox.rows["get_analysis_details"] = [{"status_message": "x" * 400, "coverage_pct": 41.5}]
    result = AnalyticsCatalog(CATALOG, toolbox=ToolboxClient(toolbox.url)).run(
        "get_analysis_details", {"analysis_id": ID4})
    assert result.rows == [["x" * tc.MAX_TEXT_VALUE_CHARS + "...", 41.5]]


def test_responses_for_the_model_and_for_the_api():
    result = tc.CatalogResult(query="get_mapped_zones_summary", params={"analysis_id": ID4},
                              source="mcp_toolbox", sql="SELECT ...", columns=["severity", "mapped_zones"],
                              rows=[[3, 2], [2, 0]], row_count=2, truncated=False)
    assert result.to_tool_response() == {
        "status": "ok", "query": "get_mapped_zones_summary", "params": {"analysis_id": ID4},
        "source": "mcp_toolbox", "rows": [{"severity": 3, "mapped_zones": 2}, {"severity": 2, "mapped_zones": 0}],
        "row_count": 2, "truncated": False}
    assert result.to_api_payload() == {
        "sql": "SELECT ...", "columns": ["severity", "mapped_zones"], "rows": [[3, 2], [2, 0]],
        "row_count": 2, "truncated": False, "tool": "get_mapped_zones_summary",
        "params": {"analysis_id": ID4}, "source": "mcp_toolbox"}
    empty = tc.CatalogResult(query="q", params={}, source="data_agent_sql", sql="", columns=[], rows=[],
                             row_count=0, truncated=False)
    assert empty.to_tool_response()["note"] == (
        "No rows: nothing is stored for these values, and another query will not find it. Tell the user.")
    assert "note" not in empty.to_api_payload()


# -- Configuration from the environment --

@pytest.fixture
def clean_env(monkeypatch):
    for name in ("MCP_TOOLBOX_URL", "MCP_TOOLBOX_TOOLSET", "MCP_TOOLBOX_AUTH", "MCP_TOOLBOX_TOOLS_FILE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_catalog_from_env(clean_env):
    assert catalog_from_env(None) is None
    executor = FakeExecutor()
    local = catalog_from_env(executor)
    assert local.toolbox is None and local.executor is executor and list(local.tools) == list(CATALOG_QUERIES)

    clean_env.setenv("MCP_TOOLBOX_URL", "http://toolbox:5000")
    clean_env.setenv("MCP_TOOLBOX_TOOLSET", "eo-readonly-analytics")
    both = catalog_from_env(executor)
    assert both.toolbox.endpoint == "http://toolbox:5000/mcp/eo-readonly-analytics"
    assert both.toolbox._headers is None

    clean_env.setenv("MCP_TOOLBOX_AUTH", "id_token")
    assert isinstance(catalog_from_env(None).toolbox._headers, IdTokenHeaders)


@pytest.mark.parametrize("name, value", [("MCP_TOOLBOX_AUTH", "basic"), ("MCP_TOOLBOX_URL", "toolbox:5000")])
def test_a_misconfigured_toolbox_is_left_out(clean_env, name, value):
    clean_env.setenv("MCP_TOOLBOX_URL", "http://toolbox:5000")
    clean_env.setenv(name, value)
    assert catalog_from_env(None) is None
    assert catalog_from_env(FakeExecutor()).toolbox is None


def test_an_unreadable_catalog_file_turns_the_catalog_off(clean_env, tmp_path):
    clean_env.setenv("MCP_TOOLBOX_TOOLS_FILE", str(tmp_path / "missing.yaml"))
    assert catalog_from_env(FakeExecutor()) is None


# -- run_catalog_query in the agent --

def toolbox_catalog(fake):
    return AnalyticsCatalog(CATALOG, toolbox=ToolboxClient(fake.url))


def test_a_query_without_analysis_id_runs_on_the_analysis_of_the_conversation(toolbox):
    toolbox.rows["get_index_area_above_threshold"] = [{"threshold": 0.65, "area_ha": 12.5}]
    h = AgentHarness([
        call("launch_analysis", location="Firenze", algorithm="ndvi"), text("Launched."),
        call("run_catalog_query", query="get_index_area_above_threshold", threshold=0.65), text("12.5 ha."),
    ], catalog=toolbox_catalog(toolbox))
    first = h.agent.run("ndvi firenze", "s1")
    second = h.agent.run("quanto verde denso?", "s1")
    sent = toolbox.requests[-1][2]["params"]["arguments"]
    assert sent == {"analysis_id": first.job_id, "threshold": 0.65}
    assert second.job_id is None and second.created_jobs == []
    assert second.query == {
        "sql": CATALOG["get_index_area_above_threshold"].statement.strip(), "columns": ["threshold", "area_ha"],
        "rows": [[0.65, 12.5]], "row_count": 1, "truncated": False,
        "tool": "get_index_area_above_threshold", "params": sent, "source": "mcp_toolbox"}
    [entry] = second.tool_trace
    assert (entry["name"], entry["source"], entry["ok"]) == ("run_catalog_query", "mcp_toolbox", True)
    assert second.to_api_dict()["query"]["source"] == "mcp_toolbox"


def test_the_fallback_is_traced_as_the_data_agent_connection():
    executor = FakeExecutor(["analysis_id"], [[ID4]])
    h = AgentHarness([call("run_catalog_query", query="list_recent_analyses", algorithm="ndvi"), text("One.")],
                     catalog=AnalyticsCatalog(CATALOG, executor=executor))
    result = h.agent.run("which ndvi analyses?", "s1")
    [entry] = result.tool_trace
    assert (entry["source"], entry["ok"]) == ("data_agent_sql", True)
    assert result.query["source"] == "data_agent_sql" and executor.calls[0][1]["algorithm"] == "ndvi"


def test_query_errors_reach_the_model_as_failed():
    executor = FakeExecutor(error=QueryError("query cancelled after 3000 ms (statement timeout)"))
    h = AgentHarness([call("run_catalog_query", query="get_analysis_details", analysis_id=f"  {ID4} "),
                      text("It failed.")], catalog=AnalyticsCatalog(CATALOG, executor=executor))
    result = h.agent.run("details?", "s1")
    seen = h.tool_results_seen(1)[0].response
    assert seen == {"status": "failed", "query": "get_analysis_details",
                    "error": "query cancelled after 3000 ms (statement timeout)"}
    assert executor.calls[0][1] == {"analysis_id": ID4}  # surrounding spaces dropped
    assert result.query is None and result.tool_trace[0]["ok"] is False


@pytest.mark.parametrize("args, message", [
    ({"query": "get_analysis_details"}, "No analysis in this conversation"),
    ({"query": "rm_rf"}, "Unknown query 'rm_rf'"),
    ({"query": "get_analysis_details", "analysis_id": ID4, "limit_rows": 5}, "does not take limit_rows"),
    ({"query": "compare_analyses_in_area", "analysis_id_a": ID4}, "needs analysis_id_b"),
])
def test_run_catalog_query_rejections(args, message):
    executor = FakeExecutor()
    h = AgentHarness(catalog=AnalyticsCatalog(CATALOG, executor=executor))
    result = h.agent.call_tool("run_catalog_query", args, session_id="fresh").result
    assert message in result["error"] and executor.calls == []


def test_without_a_catalog_run_catalog_query_says_so():
    result = AgentHarness().agent.call_tool("run_catalog_query", {"query": "get_analysis_details"},
                                            session_id="s").result
    assert result == {"error": "Stored results cannot be queried on this server."}


# -- load_existing_analysis --

def store(repo, *, status="completed", algorithm="flood", name="Valencia, Comunitat Valenciana, España",
          bbox=(-0.45, 39.40, -0.30, 39.52), result=None, message=None):
    job = repo.create(algorithm=algorithm, provider="element84-s2", bbox=list(bbox),
                      start_date=FIXED_NOW.replace(month=1, day=1), end_date=FIXED_NOW,
                      params={"geocoded_name": name, "resolution_m": 10})
    if result is None and status == "completed":
        result = {"tile_url": f"http://api/tiles/{job.id}/{{z}}/{{x}}/{{y}}.png",
                  "vector_url": f"http://api/vectors/{job.id}/{{z}}/{{x}}/{{y}}.pbf",
                  "coverage": {"coverage_pct": 92.5, "low_coverage": False}}
    job = job.model_copy(update={"status": status, "result": result, "message": message})
    repo._jobs[job.id] = job
    return job


def test_load_by_id_puts_it_on_the_map_and_in_the_conversation():
    h = AgentHarness()
    job = store(h.repo)
    h.add(call("load_existing_analysis", analysis_id=str(job.id)), text("Here it is."),
          call("rerun_with_different_algorithm", algorithm="ndvi"), text("Launched."))
    loaded = h.agent.run("open that flood analysis", "s1")
    assert (loaded.job_id, loaded.bbox, loaded.created_jobs) == (str(job.id), list(job.bbox), [])
    result = loaded.tool_calls[0].result
    assert result["tile_url"] == job.result["tile_url"] and result["vector_url"] == job.result["vector_url"]
    assert result["bbox"] == [-0.45, 39.40, -0.30, 39.52] and result["source"] == "native"
    assert result["coverage"]["coverage_pct"] == 92.5 and result["note"].startswith("Loaded")
    assert loaded.tool_trace[0]["source"] == "native"
    assert loaded.text == "Here it is."  # no launch period appended

    rerun = h.agent.run("same area, vegetation", "s1")  # "same area" is the loaded one
    new = h.repo.get(UUID(rerun.job_id))
    assert rerun.created_jobs == [rerun.job_id] and new.algorithm == "ndvi"
    assert new.bbox == pytest.approx(job.bbox) and new.params["geocoded_name"] == "Valencia, Comunitat Valenciana, España"


def test_load_by_place_uses_the_catalog(toolbox):
    h = AgentHarness(catalog=toolbox_catalog(toolbox))
    job = store(h.repo)
    toolbox.rows["list_recent_analyses"] = [{"analysis_id": str(job.id), "algorithm": "flood"}]
    result = h.agent.call_tool("load_existing_analysis", {"location": "Valencia", "algorithm": "flood"},
                               session_id="s1").result
    assert result["job_id"] == str(job.id) and result["source"] == "mcp_toolbox"
    assert toolbox.requests[-1][2]["params"]["arguments"] == {
        "algorithm": "flood", "location_pattern": "Valencia", "status": "completed", "limit_rows": 1}
    assert h.sessions.get_or_create("s1").get_context("last_job_id") == str(job.id)
    assert trace_entry(ToolInvocation("load_existing_analysis", {}, result))["source"] == "mcp_toolbox"


def test_load_by_place_without_a_catalog_reads_the_job_table():
    h = AgentHarness()
    store(h.repo, algorithm="ndvi", name="Firenze, Toscana, Italia")
    newest_flood = store(h.repo, name="Valencia, Comunitat Valenciana, España")
    store(h.repo, status="pending", name="Valencia, Comunitat Valenciana, España")
    ndvi = h.agent.call_tool("load_existing_analysis", {"location": "firenze", "algorithm": "vegetation"},
                             session_id="s").result
    assert ndvi["algorithm"] == "ndvi" and ndvi["source"] == "native"
    flood = h.agent.call_tool("load_existing_analysis", {"location": "VALENCIA"}, session_id="s").result
    assert flood["job_id"] == str(newest_flood.id)  # the latest completed one, not the pending one


def test_load_falls_back_to_the_job_table_when_the_catalog_fails():
    h = AgentHarness(catalog=AnalyticsCatalog(CATALOG))  # neither Toolbox nor executor
    job = store(h.repo)
    result = h.agent.call_tool("load_existing_analysis", {"location": "Valencia"}, session_id="s").result
    assert result["job_id"] == str(job.id) and result["source"] == "native"


@pytest.mark.parametrize("args, setup, message", [
    ({}, None, "Give the analysis_id, or the place"),
    ({"location": "Atlantis"}, None, "No completed analysis whose place name contains 'Atlantis'"),
    ({"location": "Valencia", "algorithm": "lisa"}, None, "No completed lisa analysis"),
    ({"location": "Valencia", "algorithm": "traffic"}, None, "traffic"),
    ({"analysis_id": "not-a-uuid"}, None, "Invalid analysis ID"),
    ({"analysis_id": "00000000-0000-0000-0000-0000000000ff"}, None, "not found"),
    ({}, {"status": "failed", "message": "No scenes"}, "failed: No scenes"),
])
def test_load_rejections(args, setup, message):
    h = AgentHarness()
    job = store(h.repo, **(setup or {}))
    if setup:
        args = {"analysis_id": str(job.id)}
    result = h.agent.call_tool("load_existing_analysis", args, session_id="s").result
    assert message in result["error"]
    assert h.sessions.get_or_create("s").get_context("last_job_id") is None


def test_a_pending_analysis_loads_without_tiles():
    h = AgentHarness()
    job = store(h.repo, status="pending")
    result = h.agent.call_tool("load_existing_analysis", {"analysis_id": str(job.id)}, session_id="s").result
    assert result["status"] == "pending" and result["tile_url"] is None and result["coverage"] is None
    assert result["note"].startswith("Not finished yet")


# -- Trace helpers and the MCP endpoint --

def test_tool_source_and_outcome():
    assert tool_source("query_database") == "data_agent_sql"
    assert tool_source("load_skill") == "skills"
    assert tool_source("launch_analysis", {"source": "mcp_toolbox"}) == "native"  # only the catalog tools
    assert tool_source("run_catalog_query", {"source": "mcp_toolbox"}) == "mcp_toolbox"
    assert tool_source("run_catalog_query", {"source": "anything"}) == "native"
    assert tool_source("run_catalog_query", {"error": "x"}) == "native"
    assert tool_ok(ToolInvocation("run_catalog_query", {}, {"status": "ok"}))
    assert not tool_ok(ToolInvocation("run_catalog_query", {}, {"error": "x"}))


def test_mcp_serves_the_new_tools(toolbox):
    h = McpHarness()
    h.tools.catalog = toolbox_catalog(toolbox)
    names = [t["name"] for t in h.modern("tools/list").json()["result"]["tools"]]
    assert names[-2:] == ["run_catalog_query", "load_existing_analysis"]
    toolbox.rows["get_analysis_details"] = [{"analysis_id": ID4, "coverage_pct": 41.5}]
    result, data = tool_result(h.modern_call("run_catalog_query", query="get_analysis_details", analysis_id=ID4))
    assert result["isError"] is False and data["rows"] == [{"analysis_id": ID4, "coverage_pct": 41.5}]
    assert data["source"] == "mcp_toolbox"

    job = store(h.repo)
    result, data = tool_result(h.modern_call("load_existing_analysis", analysis_id=str(job.id)))
    assert result["isError"] is False and data["view_url"] == f"http://localhost:5173/?job={job.id}"

    result, data = tool_result(h.modern_call("run_catalog_query", query="get_analysis_details"))
    assert result["isError"] is True and "No analysis in this conversation" in data["error"]


def test_mcp_catalog_queries_share_the_database_budget(toolbox):
    h = McpHarness(query_calls_per_window=2)
    h.tools.catalog = toolbox_catalog(toolbox)
    for _ in range(2):
        result, _data = tool_result(h.modern_call("run_catalog_query", query="list_recent_analyses"))
        assert result["isError"] is False
    result, data = tool_result(h.modern_call("query_database", question="how many analyses?"))
    assert result["isError"] is True and "Too many database questions" in data["error"]
