"""
eo_brain/agent/toolbox_client.py - The analytics catalog: eight fixed queries, two ways to run them.

mcp-toolbox/tools.yaml holds eight parameterized SELECTs over the agent
views: the catalog. MCP Toolbox for Databases serves it (tier 1):
``ToolboxClient`` calls the Toolbox MCP endpoint (Streamable HTTP, protocol
2026-07-28) with a short timeout. When Toolbox is not configured or does not
answer, ``AnalyticsCatalog`` runs the same statement in this process on the
data agent's read-only executor. Either way the statement is the one in the
file, the values are bound by the driver and never spliced into the SQL
text, and the connection is the role agent_reader (read-only transactions,
SELECT on the agent views only, statement timeout). No SQL is written at
run time: a question no query fits goes to query_database and its SQL gate.

Everything here is standard library plus PyYAML: no MCP SDK.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import yaml

from eo_brain.agent.result_rows import rows_for_model
from eo_brain.agent.sql_exec import DEFAULT_MAX_PAYLOAD_CHARS, DEFAULT_MAX_ROWS, MAX_TEXT_VALUE_CHARS

logger = logging.getLogger(__name__)

# The trace sources of a catalog answer (see brain.tool_source).
SOURCE_TOOLBOX = "mcp_toolbox"
SOURCE_LOCAL = "data_agent_sql"

# The eight queries, in the order the catalog file lists them.
CATALOG_QUERIES: Tuple[str, ...] = (
    "list_recent_analyses",
    "get_analysis_details",
    "get_index_area_above_threshold",
    "get_index_area_in_range",
    "get_severity_class_areas",
    "get_mapped_zones_summary",
    "get_top_alert_zones",
    "compare_analyses_in_area",
)

PROTOCOL_VERSION = "2026-07-28"
DEFAULT_TIMEOUT_S = 3.0
DEFAULT_AVAILABILITY_TTL_S = 30.0
MAX_STRING_CHARS = 200
_PARAM_TYPES = ("string", "integer", "float")
_CLIENT_INFO = {"name": "eo-brain", "version": "1"}

_BACKEND_DIR = Path(__file__).resolve().parents[2]
# The repository layout (backend/ next to mcp-toolbox/), then the API image
# layout (the Dockerfile copies mcp-toolbox/ into /app).
_CATALOG_CANDIDATES = (
    _BACKEND_DIR.parent / "mcp-toolbox" / "tools.yaml",
    _BACKEND_DIR / "mcp-toolbox" / "tools.yaml",
)


class CatalogError(ValueError):
    """An invalid catalog file, or a call the catalog does not accept (worded for the model)."""


class CatalogUnavailable(RuntimeError):
    """Neither Toolbox nor the in-process executor can run the query."""


class ToolboxUnavailable(RuntimeError):
    """Toolbox did not answer, or not as an MCP server: the caller may fall back."""


class ToolboxToolError(RuntimeError):
    """Toolbox ran the call and reported an error (bad value, database error): no fallback."""


# -- The catalog file --

@dataclass(frozen=True)
class CatalogParam:
    name: str
    type: str  # string | integer | float
    description: str = ""
    required: bool = True
    default: Any = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None


@dataclass(frozen=True)
class CatalogTool:
    name: str
    description: str
    parameters: Tuple[CatalogParam, ...]
    statement: str
    source: str = ""

    @property
    def param_names(self) -> Tuple[str, ...]:
        return tuple(p.name for p in self.parameters)


def default_catalog_path() -> Path:
    """MCP_TOOLBOX_TOOLS_FILE, else mcp-toolbox/tools.yaml of the repository or of the image."""
    explicit = os.environ.get("MCP_TOOLBOX_TOOLS_FILE", "").strip()
    if explicit:
        return Path(explicit)
    for candidate in _CATALOG_CANDIDATES:
        if candidate.is_file():
            return candidate
    return _CATALOG_CANDIDATES[0]


def _param(raw: Any, tool: str) -> CatalogParam:
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
        raise CatalogError(f"{tool}: every parameter needs a name")
    kind = raw.get("type")
    if kind not in _PARAM_TYPES:
        raise CatalogError(f"{tool}.{raw['name']}: type must be one of {', '.join(_PARAM_TYPES)}")
    has_default = "default" in raw
    return CatalogParam(
        name=raw["name"], type=kind, description=str(raw.get("description", "")),
        required=bool(raw.get("required", not has_default)) and not has_default,
        default=raw.get("default"),
        min_value=raw.get("minValue"), max_value=raw.get("maxValue"),
    )


def parse_catalog(text: str) -> Dict[str, CatalogTool]:
    """The postgres-sql tools of a Toolbox configuration (flat multi-document format), by name."""
    tools: Dict[str, CatalogTool] = {}
    try:
        documents = [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as e:
        raise CatalogError(f"catalog is not valid YAML: {e}") from None
    for doc in documents:
        if not isinstance(doc, dict) or doc.get("kind") != "tool":
            continue
        name = doc.get("name")
        if doc.get("type") != "postgres-sql":
            raise CatalogError(f"{name}: only postgres-sql tools are supported")
        statement = doc.get("statement")
        if not isinstance(name, str) or not isinstance(statement, str):
            raise CatalogError("every tool needs a name and a statement")
        if name in tools:
            raise CatalogError(f"{name}: defined twice")
        params = tuple(_param(p, name) for p in doc.get("parameters") or [])
        tools[name] = CatalogTool(name=name, description=" ".join(str(doc.get("description", "")).split()),
                                  parameters=params, statement=statement, source=str(doc.get("source", "")))
    return tools


_catalog_cache: Dict[str, Dict[str, CatalogTool]] = {}
_catalog_lock = threading.Lock()


def load_catalog(path: Optional[Path] = None) -> Dict[str, CatalogTool]:
    """The catalog file, parsed once per path. Raises CatalogError, OSError."""
    path = Path(path) if path is not None else default_catalog_path()
    key = str(path.resolve())
    with _catalog_lock:
        if key not in _catalog_cache:
            _catalog_cache[key] = parse_catalog(path.read_text(encoding="utf-8"))
        return _catalog_cache[key]


# -- Arguments --

def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(float(value)) else None


def _coerce(param: CatalogParam, value: Any, tool: str) -> Any:
    where = f"{tool}: {param.name}"
    if param.type == "string":
        if not isinstance(value, str):
            raise CatalogError(f"{where} must be text")
        if len(value) > MAX_STRING_CHARS or "\x00" in value:
            raise CatalogError(f"{where} is too long (at most {MAX_STRING_CHARS} characters)")
        return value
    number = _number(value)
    if number is None:
        raise CatalogError(f"{where} must be a number")
    if param.type == "integer":
        if not number.is_integer():
            raise CatalogError(f"{where} must be a whole number")
        number = int(number)
    if param.min_value is not None and number < param.min_value:
        raise CatalogError(f"{where} must be at least {param.min_value:g}")
    if param.max_value is not None and number > param.max_value:
        raise CatalogError(f"{where} must be at most {param.max_value:g}")
    return number


def bind_arguments(tool: CatalogTool, args: Mapping[str, Any]) -> Dict[str, Any]:
    """
    Every parameter of ``tool`` with a checked value: what was given, else
    the catalog default. A missing required value or a name the query does
    not take is an error. None counts as not given.
    """
    given = {k: v for k, v in args.items() if v is not None}
    unknown = sorted(set(given) - set(tool.param_names))
    if unknown:
        accepted = ", ".join(tool.param_names) or "none"
        raise CatalogError(f"{tool.name} does not take {', '.join(unknown)} (it takes: {accepted})")
    bound: Dict[str, Any] = {}
    for p in tool.parameters:
        if p.name in given:
            bound[p.name] = _coerce(p, given[p.name], tool.name)
        elif p.required:
            raise CatalogError(f"{tool.name} needs {p.name}")
        else:
            bound[p.name] = p.default
    return bound


_POSITIONAL = re.compile(r"\$(\d+)")


def pyformat(tool: CatalogTool) -> str:
    """
    The statement for psycopg2: $n (the n-th parameter, as Toolbox binds
    them) becomes %(name)s, and every literal % is doubled.
    """
    names = tool.param_names

    def placeholder(m: re.Match) -> str:
        index = int(m.group(1))
        if not 1 <= index <= len(names):
            raise CatalogError(f"{tool.name}: ${index} has no parameter")
        return f"%({names[index - 1]})s"

    return _POSITIONAL.sub(placeholder, tool.statement.replace("%", "%%"))


def _short(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_TEXT_VALUE_CHARS:
        return value[:MAX_TEXT_VALUE_CHARS] + "..."
    return value


def _cap_rows(columns: List[str], rows: List[List[Any]], *, max_rows: int,
              max_payload_chars: int) -> Tuple[List[List[Any]], bool]:
    """The text, row and payload caps of the read-only executor, for rows that came from Toolbox."""
    truncated = len(rows) > max_rows
    kept: List[List[Any]] = []
    size = len(json.dumps(columns))
    for row in ([_short(v) for v in r] for r in rows[:max_rows]):
        size += len(json.dumps(row, default=str)) + 1
        if size > max_payload_chars:
            return kept, True
        kept.append(row)
    return kept, truncated


# -- Toolbox over MCP --

Transport = Callable[[str, bytes, Dict[str, str], float], Tuple[int, str, bytes]]


def urllib_transport(url: str, body: bytes, headers: Dict[str, str], timeout_s: float) -> Tuple[int, str, bytes]:
    """POST with the standard library: (status, content type, body). Raises OSError when unreachable."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return response.status, response.headers.get("Content-Type", ""), response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "") if e.headers else "", e.read()


def _json_messages(content_type: str, body: bytes) -> List[Any]:
    """The JSON-RPC message(s) of a reply: a JSON body, or the data lines of an SSE stream."""
    text = body.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type:
        return [json.loads(line[5:].strip()) for line in text.splitlines()
                if line.startswith("data:") and line[5:].strip()]
    return [json.loads(text)]


class IdTokenHeaders:
    """
    Authorization headers for a Toolbox behind Cloud Run IAM: a Google ID
    token for ``audience`` (the Toolbox service URL), fetched from the
    environment's credentials and reused until shortly before it expires.
    """

    def __init__(self, audience: str, *, fetch: Optional[Callable[[str], str]] = None,
                 clock: Callable[[], float] = time.monotonic, lifetime_s: float = 3000.0):
        self.audience = audience
        self._fetch = fetch or self._fetch_google
        self._clock = clock
        self._lifetime_s = lifetime_s
        self._token: Optional[str] = None
        self._expires = 0.0
        self._lock = threading.Lock()

    @staticmethod
    def _fetch_google(audience: str) -> str:
        import google.auth.transport.requests
        import google.oauth2.id_token

        return google.oauth2.id_token.fetch_id_token(google.auth.transport.requests.Request(), audience)

    def __call__(self) -> Dict[str, str]:
        with self._lock:
            if self._token is None or self._clock() >= self._expires:
                self._token = self._fetch(self.audience)
                self._expires = self._clock() + self._lifetime_s
            return {"Authorization": f"Bearer {self._token}"}


class ToolboxClient:
    """
    A minimal MCP client for MCP Toolbox for Databases: ``server/discover``,
    ``tools/list`` and ``tools/call`` over Streamable HTTP, protocol
    2026-07-28 (stateless: no session, no initialize). A failed availability
    check is remembered for ``availability_ttl_s`` so that a stopped Toolbox
    costs one timeout, not one per question.
    """

    def __init__(
        self,
        url: str,
        *,
        toolset: Optional[str] = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        availability_ttl_s: float = DEFAULT_AVAILABILITY_TTL_S,
        transport: Transport = urllib_transport,
        headers: Optional[Callable[[], Dict[str, str]]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        base = url.strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValueError(f"MCP_TOOLBOX_URL must be an http(s) URL, not {url!r}")
        self.url = base
        self.endpoint = f"{base}/mcp/{toolset}" if toolset else f"{base}/mcp"
        self.timeout_s = timeout_s
        self.availability_ttl_s = availability_ttl_s
        self._transport = transport
        self._headers = headers
        self._clock = clock
        self._ids = 0
        self._available: Optional[bool] = None
        self._checked_at = 0.0
        self._lock = threading.Lock()

    def _next_id(self) -> int:
        with self._lock:
            self._ids += 1
            return self._ids

    def _request(self, method: str, params: Dict[str, Any], *, name: Optional[str] = None) -> Dict[str, Any]:
        """One JSON-RPC call; its result. Raises ToolboxUnavailable or ToolboxToolError."""
        id_ = self._next_id()
        meta = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": dict(_CLIENT_INFO),
        }
        body = json.dumps({"jsonrpc": "2.0", "id": id_, "method": method,
                           "params": {**params, "_meta": meta}}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            "Mcp-Method": method,
        }
        if name is not None:
            headers["Mcp-Name"] = name
        try:
            if self._headers is not None:
                headers.update(self._headers())
            status, content_type, raw = self._transport(self.endpoint, body, headers, self.timeout_s)
        except Exception as e:  # unreachable, timeout, no credentials
            raise ToolboxUnavailable(f"Toolbox did not answer: {type(e).__name__}: {e}") from None
        if status != 200:
            raise ToolboxUnavailable(f"Toolbox answered HTTP {status}")
        try:
            messages = _json_messages(content_type, raw)
        except ValueError:
            raise ToolboxUnavailable("Toolbox answered with something other than JSON") from None
        reply = next((m for m in messages if isinstance(m, dict) and m.get("id") == id_), None)
        if reply is None:
            raise ToolboxUnavailable("Toolbox sent no reply to the request")
        if "error" in reply:
            error = reply["error"] if isinstance(reply["error"], dict) else {}
            raise ToolboxToolError(str(error.get("message") or "Toolbox reported an error"))
        result = reply.get("result")
        if not isinstance(result, dict):
            raise ToolboxUnavailable("Toolbox sent a reply without a result")
        return result

    def is_available(self) -> bool:
        """Whether Toolbox answers ``server/discover`` and speaks protocol 2026-07-28 (cached)."""
        now = self._clock()
        if self._available is not None and now - self._checked_at < self.availability_ttl_s:
            return self._available
        try:
            result = self._request("server/discover", {})
            available = PROTOCOL_VERSION in (result.get("supportedVersions") or [])
            if not available:
                logger.warning(f"Toolbox at {self.url} does not support MCP {PROTOCOL_VERSION}")
        except (ToolboxUnavailable, ToolboxToolError) as e:
            logger.warning(f"Toolbox at {self.url} is not available: {e}")
            available = False
        self._available, self._checked_at = available, now
        return available

    def mark_unavailable(self) -> None:
        self._available, self._checked_at = False, self._clock()

    def list_tools(self) -> List[Dict[str, Any]]:
        """The tools Toolbox serves on this endpoint (name, description, inputSchema, annotations)."""
        tools = self._request("tools/list", {}).get("tools")
        if not isinstance(tools, list):
            raise ToolboxUnavailable("Toolbox sent a tool list that is not a list")
        return tools

    def invoke(self, name: str, arguments: Mapping[str, Any]) -> Tuple[List[str], List[List[Any]]]:
        """
        Run one tool; its rows as (columns, rows). Toolbox returns one text
        item per row, a JSON object, and no item when there are no rows.
        """
        result = self._request("tools/call", {"name": name, "arguments": dict(arguments)}, name=name)
        items = result.get("content") or []
        texts = [item.get("text", "") for item in items if isinstance(item, dict) and item.get("type") == "text"]
        if result.get("isError"):
            raise ToolboxToolError(" ".join(texts) or f"{name} failed")
        objects: List[Dict[str, Any]] = []
        for text in texts:
            try:
                row = json.loads(text)
            except ValueError:
                raise ToolboxToolError(f"{name} returned text that is not a row: {text[:200]}") from None
            if not isinstance(row, dict):
                raise ToolboxToolError(f"{name} returned a value that is not a row")
            objects.append(row)
        columns: List[str] = list(objects[0]) if objects else []
        return columns, [[row.get(c) for c in columns] for row in objects]


# -- Running a query: Toolbox first, then the in-process executor --

@dataclass
class CatalogResult:
    query: str
    params: Dict[str, Any]
    source: str  # SOURCE_TOOLBOX | SOURCE_LOCAL
    sql: str
    columns: List[str]
    rows: List[List[Any]]
    row_count: int
    truncated: bool
    omitted_columns: List[str] = field(default_factory=list)

    def to_tool_response(self) -> Dict[str, Any]:
        """What the model sees: one object per row, so every value is next to its column name."""
        out: Dict[str, Any] = {
            "status": "ok", "query": self.query, "params": dict(self.params), "source": self.source,
            **rows_for_model(self.columns, self.rows),
            "row_count": self.row_count, "truncated": self.truncated,
        }
        if not self.rows:
            out["note"] = (
                "No rows: nothing is stored for these values, and another query will not find it. Tell the user."
            )
        if self.omitted_columns:
            out["omitted_columns"] = list(self.omitted_columns)
        return out

    def to_api_payload(self) -> Dict[str, Any]:
        """The chat API's query payload: the data agent's fields, plus which query ran where."""
        return {
            "sql": self.sql, "columns": list(self.columns), "rows": [list(r) for r in self.rows],
            "row_count": self.row_count, "truncated": self.truncated,
            "tool": self.query, "params": dict(self.params), "source": self.source,
        }


class AnalyticsCatalog:
    """The catalog's queries, answered by Toolbox when it is up, else by the in-process executor."""

    def __init__(
        self,
        tools: Mapping[str, CatalogTool],
        *,
        toolbox: Optional[ToolboxClient] = None,
        executor: Any = None,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_payload_chars: int = DEFAULT_MAX_PAYLOAD_CHARS,
    ):
        self.tools = dict(tools)
        self.toolbox = toolbox
        self.executor = executor
        self.max_rows = max_rows
        self.max_payload_chars = max_payload_chars

    def names(self) -> List[str]:
        return list(self.tools)

    def tool(self, name: str) -> CatalogTool:
        tool = self.tools.get(str(name).strip()) if isinstance(name, str) else None
        if tool is None:
            raise CatalogError(f"Unknown query {name!r}. Queries: {', '.join(self.tools)}.")
        return tool

    def run(self, name: str, args: Mapping[str, Any]) -> CatalogResult:
        """
        Raises CatalogError (a call the query does not accept), ToolboxToolError
        or QueryError (the database refused or failed), CatalogUnavailable.
        """
        tool = self.tool(name)
        params = bind_arguments(tool, args)
        if self.toolbox is not None and self.toolbox.is_available():
            try:
                columns, rows = self.toolbox.invoke(tool.name, params)
            except ToolboxUnavailable as e:
                logger.warning(f"Toolbox failed on {tool.name}, running it in process: {e}")
                self.toolbox.mark_unavailable()
            else:
                kept, truncated = _cap_rows(columns, rows, max_rows=self.max_rows,
                                            max_payload_chars=self.max_payload_chars)
                return CatalogResult(query=tool.name, params=params, source=SOURCE_TOOLBOX,
                                     sql=tool.statement.strip(), columns=columns, rows=kept,
                                     row_count=len(kept), truncated=truncated)
        if self.executor is None:
            raise CatalogUnavailable(
                "Stored results cannot be queried on this server (neither MCP Toolbox nor the "
                "analytics database is configured)."
            )
        result = self.executor.execute(pyformat(tool), params)
        return CatalogResult(query=tool.name, params=params, source=SOURCE_LOCAL,
                             sql=tool.statement.strip(), columns=result.columns, rows=result.rows,
                             row_count=result.row_count, truncated=result.truncated,
                             omitted_columns=list(result.omitted_columns))


def catalog_from_env(executor: Any = None, *, path: Optional[Path] = None) -> Optional[AnalyticsCatalog]:
    """
    The catalog for this server: Toolbox from MCP_TOOLBOX_URL (optional
    MCP_TOOLBOX_TOOLSET, and MCP_TOOLBOX_AUTH=id_token behind Cloud Run IAM),
    ``executor`` as the fallback. None when neither is configured or the
    catalog file cannot be read.
    """
    url = os.environ.get("MCP_TOOLBOX_URL", "").strip()
    toolbox = None
    if url:
        auth = os.environ.get("MCP_TOOLBOX_AUTH", "").strip().lower()
        if auth not in ("", "none", "id_token"):
            logger.error(f"MCP_TOOLBOX_AUTH={auth!r} is not supported (use id_token); Toolbox is off.")
        else:
            try:
                toolbox = ToolboxClient(
                    url, toolset=os.environ.get("MCP_TOOLBOX_TOOLSET", "").strip() or None,
                    headers=IdTokenHeaders(url.rstrip("/")) if auth == "id_token" else None,
                )
            except ValueError as e:
                logger.error(f"{e}; Toolbox is off.")
    if toolbox is None and executor is None:
        return None
    try:
        tools = load_catalog(path)
    except (OSError, CatalogError) as e:
        logger.error(f"Analytics catalog unavailable: {e}")
        return None
    return AnalyticsCatalog(tools, toolbox=toolbox, executor=executor)


__all__ = [
    "AnalyticsCatalog", "CATALOG_QUERIES", "CatalogError", "CatalogParam", "CatalogResult",
    "CatalogTool", "CatalogUnavailable", "IdTokenHeaders", "SOURCE_LOCAL",
    "SOURCE_TOOLBOX", "ToolboxClient", "ToolboxToolError", "ToolboxUnavailable", "bind_arguments",
    "catalog_from_env", "default_catalog_path", "load_catalog", "parse_catalog", "pyformat",
]
