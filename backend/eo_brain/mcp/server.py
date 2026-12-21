"""
eo_brain/mcp/server.py - The MCP protocol, written by hand.

The seven tools of the chat orchestrator (eo_brain/agent/brain.py), served to
an external agent over the Model Context Protocol: JSON-RPC 2.0 on the
Streamable HTTP transport, with no MCP library. A client that brings its
own model calls the tools through ``ToolExecutor.call_tool``, the code the
orchestrator's loop runs, so the validators, the geocoder, the session
context and the data agent all stay on this side.

One endpoint serves both protocol eras (a "dual-era" server):

* modern, 2026-07-28: stateless. Every request carries its protocol version
  in ``params._meta`` and in the MCP-Protocol-Version header; there is no
  handshake and no session. The conversation (latest analysis, a pending
  place choice) travels as a ``conversation_id`` tool argument that the
  server mints and every stateful result returns.
* legacy, 2025-11-25 back to 2024-11-05: ``initialize`` negotiates the
  version and opens a session (Mcp-Session-Id), and the session is the
  conversation.

Either way, one conversation is one orchestrator session (same id) in the
tools' SessionStore. What is deliberately not implemented is listed in the
README (MCP endpoint). This module has no HTTP framework in it, so the
offline tests drive it directly; eo_brain/api/mcp.py adapts it to FastAPI.

The orchestrator's skills (eo_brain/skills/) are served as resources, read
only: ``skill://eo-brain/<skill>`` is a SKILL.md and
``skill://eo-brain/<skill>/<file>`` one of its references. Nothing about
them changes while the server runs, so there are no subscriptions.
"""

from __future__ import annotations

import base64
import binascii
import copy
import json
import logging
import math
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Tuple

from eo_brain.agent.brain import CORE_RULES, JOB_TOOLS, TOOL_SPECS, ToolExecutor
from eo_brain.agent.session import _SESSION_TTL_SEC, SessionStore
from eo_brain.agent.skills import SkillError, SkillRegistry, default_registry
from eo_brain.mcp.transport import MAX_BODY_BYTES, accepts, encode, media_type

logger = logging.getLogger(__name__)

# -- Protocol constants --

MODERN_VERSIONS: Tuple[str, ...] = ("2026-07-28",)
LEGACY_VERSIONS: Tuple[str, ...] = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED_VERSIONS: Tuple[str, ...] = MODERN_VERSIONS + LEGACY_VERSIONS
# Revisions are dates, so they compare as strings.
_ANNOTATIONS_SINCE = "2025-03-26"
_STRUCTURED_SINCE = "2025-06-18"
_BATCH_VERSIONS = frozenset({"2025-03-26"})  # the only revision with JSON-RPC batches

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022
# An unknown resource URI: -32002 up to 2025-11-25; 2026-07-28 uses Invalid
# Params (-32602) and asks clients to accept -32002 too.
LEGACY_RESOURCE_NOT_FOUND = -32002
# Legacy era only: an unknown or expired Mcp-Session-Id. Not a code of the
# MCP specification; legacy clients (and the reference SDK server) use it
# with HTTP 404 to tell an expired session from other errors.
SESSION_NOT_FOUND = -32001

_META_VERSION = "io.modelcontextprotocol/protocolVersion"
_META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
_META_SERVER = "io.modelcontextprotocol/serverInfo"
_META_SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"

# Freshness of server/discover and tools/list: the tools change only with a deploy.
_CACHE_TTL_MS = 5 * 60 * 1000

# -- Server-side limits for a client that brings its own model --
# The chat caps one request (tool rounds, place lookups); an external agent
# can make any number of requests, so these bound it across requests. Every
# analysis loads satellite data; every database question runs the data agent.
JOB_CALLS_PER_WINDOW = 10
QUERY_CALLS_PER_WINDOW = 30
RATE_WINDOW_SEC = 10 * 60
MAX_CONVERSATIONS = 256

_SPECS = {spec.name: spec for spec in TOOL_SPECS}
# 2026-07-28 requests whose Mcp-Name header must repeat a field of params.
_NAMED_METHODS = {"tools/call": "name", "resources/read": "uri"}
# Tools that use no conversation state: no conversation_id in or out.
_STATELESS_TOOLS = frozenset({"list_capabilities"})
_QUERY_TOOLS = frozenset({"query_database", "run_catalog_query"})


# -- Instructions (shared rules of the orchestrator and its skills) --

# Skills whose key rules an external agent needs to answer from these tools:
# coverage and its causes, thresholds, zones versus exact areas, flood = water seen.
MCP_SKILL_RULES: Tuple[str, ...] = ("eo-coverage-diagnostics", "eo-postgis-analytics")
RESOURCE_PREFIX = "skill://eo-brain/"


def answering_rules(registry: Optional[SkillRegistry] = None,
                    skills: Tuple[str, ...] = MCP_SKILL_RULES) -> List[str]:
    """
    The rules for answers from these tools, one line each: the core rules the
    orchestrator marks ``mcp`` (errors and limits, the period that ran, numbers
    only from results), then the "Key rules" of ``skills``, verbatim.
    """
    registry = registry or default_registry()
    rules = [rule.text for rule in CORE_RULES if rule.mcp]
    for name in skills:
        key_rules = registry.load(name).key_rules()
        if not key_rules:
            raise RuntimeError(f"Skill {name!r} has no '## Key rules' section")
        rules.extend(key_rules)
    return rules


def instructions(*, modern: bool, ttl_sec: float = _SESSION_TTL_SEC,
                 registry: Optional[SkillRegistry] = None) -> str:
    lines = [
        "EO Brain analyses satellite data of an area for a period. launch_analysis and "
        "rerun_with_different_algorithm only queue a job: call get_job_status with its job_id "
        "until the status is completed or failed (the launch result gives the estimated time), "
        "then answer from that result. view_url opens the job on the map of the EO Brain web "
        "app: give it to the user. Stored analyses: run_catalog_query runs one of eight fixed "
        "queries (prefer it when one fits); query_database answers any other question: pass the "
        "user's question in words, never SQL. load_existing_analysis makes a stored analysis the "
        "one of the conversation and gives its view_url.",
    ]
    if modern:
        lines.append(
            "Stateful results carry a conversation_id: pass it on the next call to stay in the same "
            "conversation (its latest analysis, a place the user is choosing). It expires after "
            f"{int(ttl_sec // 60)} minutes without calls."
        )
    lines.append("Rules of the EO Brain assistant, which apply to answers from these tools:")
    lines.extend(f"- {rule}" for rule in answering_rules(registry))
    lines.append(
        "The assistant's skills are resources (resources/list): read "
        f"{RESOURCE_PREFIX}<skill> before the task a skill describes."
    )
    return "\n".join(lines)


# -- Resources (the skills, read only) --

_MARKDOWN = "text/markdown"


def _title(text: str) -> Optional[str]:
    """The first '# ' heading of a markdown file."""
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return None


def resource_definitions(registry: SkillRegistry) -> List[Dict[str, Any]]:
    """Every skill, then its references, in name order: what resources/list gives."""
    out: List[Dict[str, Any]] = []
    for meta in registry.metadata():
        out.append({"uri": f"{RESOURCE_PREFIX}{meta.name}", "name": meta.name,
                    "description": meta.description, "mimeType": _MARKDOWN})
        for ref in registry.load(meta.name).references:
            file = ref.split("/", 1)[1]
            heading = _title(registry.read_reference(meta.name, ref)) or file
            out.append({"uri": f"{RESOURCE_PREFIX}{meta.name}/{file}", "name": f"{meta.name}/{file}",
                        "description": f"Reference of the skill {meta.name}: {heading}.",
                        "mimeType": _MARKDOWN})
    return out


def read_resource(registry: SkillRegistry, uri: str) -> Optional[str]:
    """The text behind ``uri``, or None when it names no skill or reference."""
    if not uri.startswith(RESOURCE_PREFIX):
        return None
    parts = uri[len(RESOURCE_PREFIX):].split("/")
    try:
        if len(parts) == 1:
            return registry.load(parts[0]).source
        if len(parts) == 2:
            return registry.read_reference(parts[0], parts[1])
    except SkillError:
        return None
    return None


# -- Tool definitions (from TOOL_SPECS) --

def _conversation_property(ttl_sec: float) -> Dict[str, Any]:
    return {
        "type": "string",
        "description": (
            "The conversation_id an earlier result of this server returned: pass it to continue "
            "that conversation (its latest analysis, a place the user is choosing). Omit it to "
            f"start a new conversation. A conversation expires after {int(ttl_sec // 60)} minutes "
            "without calls."
        ),
    }


def _annotations(name: str) -> Dict[str, Any]:
    if name in JOB_TOOLS:
        # Creates a job and starts an analysis on external data; deletes nothing.
        return {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
    return {"readOnlyHint": True, "openWorldHint": False}


def tool_definitions(protocol_version: str, *, ttl_sec: float = _SESSION_TTL_SEC) -> List[Dict[str, Any]]:
    """
    The tools as tools/list gives them for ``protocol_version``: name,
    description and input schema of TOOL_SPECS, in that order. In the modern
    era the stateful tools also take conversation_id.
    """
    modern = protocol_version in MODERN_VERSIONS
    tools = []
    for spec in TOOL_SPECS:
        schema = copy.deepcopy(spec.parameters)
        if modern and spec.name not in _STATELESS_TOOLS:
            schema.setdefault("properties", {})["conversation_id"] = _conversation_property(ttl_sec)
        tool: Dict[str, Any] = {"name": spec.name, "description": spec.description, "inputSchema": schema}
        if protocol_version >= _ANNOTATIONS_SINCE:
            tool["annotations"] = _annotations(spec.name)
        tools.append(tool)
    return tools


# -- Conversations (sessions and handles) --

@dataclass
class Conversation:
    id: str
    era: str  # "legacy": an Mcp-Session-Id; "modern": a conversation_id handle
    protocol_version: Optional[str]
    last_active: float
    initialized: bool = False  # legacy: notifications/initialized received


class Conversations:
    """
    MCP sessions (legacy) and conversation handles (modern). Each one is an
    orchestrator session of the same id in ``store``, touched on every use;
    an idle one expires after the chat's session timeout, and past
    ``max_entries`` the least recently used one is dropped, so a client that
    never ends its session cannot grow memory. Ids are uuid4: an
    unauthenticated server's handle is a bearer token.
    """

    def __init__(self, store: SessionStore, *, ttl_sec: float, max_entries: int,
                 clock: Callable[[], float] = time.monotonic):
        self._store = store
        self._ttl = ttl_sec
        self._max = max_entries
        self._clock = clock
        self._entries: "OrderedDict[str, Conversation]" = OrderedDict()  # least recently used first
        self._lock = threading.Lock()

    def open(self, era: str, protocol_version: Optional[str] = None) -> Conversation:
        with self._lock:
            self._expire()
            while len(self._entries) >= self._max:
                old, _ = self._entries.popitem(last=False)
                self._store.delete(old)
                logger.info(f"MCP conversation {old[:8]} dropped (over {self._max})")
            conv = Conversation(id=uuid.uuid4().hex, era=era, protocol_version=protocol_version,
                                last_active=self._clock())
            self._entries[conv.id] = conv
        self._store.get_or_create(conv.id).touch()
        return conv

    def get(self, conv_id: str, era: str) -> Optional[Conversation]:
        with self._lock:
            self._expire()
            conv = self._entries.get(conv_id)
            if conv is None or conv.era != era:
                return None
            conv.last_active = self._clock()
            self._entries.move_to_end(conv_id)
        self._store.get_or_create(conv_id).touch()
        return conv

    def close(self, conv_id: str, era: str) -> bool:
        with self._lock:
            conv = self._entries.get(conv_id)
            if conv is None or conv.era != era:
                return False
            del self._entries[conv_id]
        self._store.delete(conv_id)
        return True

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _expire(self) -> None:
        now = self._clock()
        while self._entries:
            conv_id, conv = next(iter(self._entries.items()))
            if now - conv.last_active <= self._ttl:
                break
            del self._entries[conv_id]
            self._store.delete(conv_id)


class RateLimit:
    """At most ``limit`` calls in any ``window_sec``, for the whole server."""

    def __init__(self, limit: int, window_sec: float, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window_sec = window_sec
        self._clock = clock
        self._calls: Deque[float] = deque()
        self._lock = threading.Lock()

    def wait(self) -> Optional[float]:
        """None if a call may run now (it is counted), else the seconds until one may."""
        with self._lock:
            now = self._clock()
            while self._calls and now - self._calls[0] >= self.window_sec:
                self._calls.popleft()
            if len(self._calls) >= self.limit:
                return self.window_sec - (now - self._calls[0])
            self._calls.append(now)
            return None


# -- HTTP-neutral request handling --

@dataclass
class HttpResponse:
    status: int
    body: bytes = b""
    headers: Dict[str, str] = field(default_factory=dict)
    # Jobs a tools/call created: the caller schedules them (eo_brain/api/main.py).
    created_jobs: List[str] = field(default_factory=list)

    def json(self) -> Any:
        return json.loads(self.body) if self.body else None


@dataclass
class _Reply:
    """The answer to one JSON-RPC message, before it is written as HTTP."""
    status: int
    message: Optional[Dict[str, Any]] = None  # None: nothing to send (202)
    headers: Dict[str, str] = field(default_factory=dict)
    created_jobs: List[str] = field(default_factory=list)
    preamble: List[Dict[str, Any]] = field(default_factory=list)  # SSE: notifications before the message


def _error(id_: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    msg: Dict[str, Any] = {"jsonrpc": "2.0"}
    if id_ is not None:  # MCP ids are never null: an unreadable id is left out
        msg["id"] = id_
    msg["error"] = err
    return msg


def _result(id_: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _classify(msg: Any) -> Tuple[str, Any, Optional[str]]:
    """("request" | "notification" | "response" | "invalid", id or None, problem or None)."""
    if not isinstance(msg, dict):
        return "invalid", None, "A JSON-RPC message must be an object."
    id_ = msg.get("id") if _valid_id(msg.get("id")) else None
    if msg.get("jsonrpc") != "2.0":
        return "invalid", id_, 'jsonrpc must be "2.0".'
    if "method" in msg:
        if not isinstance(msg["method"], str) or not msg["method"]:
            return "invalid", id_, "method must be a non-empty string."
        if "result" in msg or "error" in msg:
            return "invalid", id_, "A message has either a method or a result or error."
        if "id" not in msg:
            return "notification", None, None
        if id_ is None:
            return "invalid", None, "id must be a string or an integer, never null."
        return "request", id_, None
    if "id" in msg and ("result" in msg) != ("error" in msg):
        return "response", id_, None
    return "invalid", id_, "Not a JSON-RPC request, notification or response."


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _plain(value: Any) -> Any:
    """A tool result as JSON values: dates as ISO text, decimals as numbers, NaN and infinities as null."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, (float, Decimal)):
        number = float(value)
        return number if math.isfinite(number) else None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _decode_header_value(raw: str) -> Optional[str]:
    """An Mcp-Name value, decoded if it uses the =?base64?...?= form; None if that form is malformed."""
    if raw.startswith("=?base64?") and raw.endswith("?=") and len(raw) >= len("=?base64??="):
        try:
            return base64.b64decode(raw[len("=?base64?"):-2], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return None
    return raw


def _argument_problem(name: str, args: Dict[str, Any]) -> Optional[str]:
    """Argument names TOOL_SPECS does not declare, or required ones missing. Values are the validators' job."""
    schema = _SPECS[name].parameters
    known = list(schema.get("properties", {}))
    unknown = sorted(set(args) - set(known))
    if unknown:
        accepted = ", ".join(known) or "none"
        return f"Unknown argument(s) for {name}: {', '.join(unknown)}. Accepted: {accepted}."
    missing = [k for k in schema.get("required", []) if k not in args]
    if missing:
        return f"Missing required argument(s) for {name}: {', '.join(missing)}."
    return None


class McpServer:
    """
    The MCP endpoint on top of ``tools``. ``handle`` takes an HTTP method,
    headers and body and returns the HTTP response; it never raises.
    """

    def __init__(
        self,
        tools: ToolExecutor,
        *,
        web_app_url: str,
        server_version: str = "dev",
        clock: Callable[[], float] = time.monotonic,
        conversation_ttl_sec: float = _SESSION_TTL_SEC,
        max_conversations: int = MAX_CONVERSATIONS,
        job_calls_per_window: int = JOB_CALLS_PER_WINDOW,
        query_calls_per_window: int = QUERY_CALLS_PER_WINDOW,
        rate_window_sec: float = RATE_WINDOW_SEC,
    ):
        self.tools = tools
        self.web_app_url = web_app_url.rstrip("/")
        self.server_info = {"name": "eo-brain", "version": server_version}
        self.ttl_sec = conversation_ttl_sec
        self.conversations = Conversations(tools.sessions, ttl_sec=conversation_ttl_sec,
                                           max_entries=max_conversations, clock=clock)
        job_limit = RateLimit(job_calls_per_window, rate_window_sec, clock)
        self._limits = {name: job_limit for name in JOB_TOOLS}
        # One budget for the database questions, whichever tool asks them.
        query_limit = RateLimit(query_calls_per_window, rate_window_sec, clock)
        for name in ("query_database", "run_catalog_query"):
            self._limits[name] = query_limit
        self.skills = tools.skills
        self.resources = resource_definitions(self.skills)
        self.modern_instructions = instructions(modern=True, ttl_sec=conversation_ttl_sec, registry=self.skills)
        self.legacy_instructions = instructions(modern=False, ttl_sec=conversation_ttl_sec, registry=self.skills)

    # -- HTTP --

    def handle(self, method: str, headers: Mapping[str, str], body: bytes = b"") -> HttpResponse:
        headers = {k.lower(): v for k, v in headers.items()}
        try:
            if method == "POST":
                return self._post(headers, body)
            if method == "DELETE":
                return self._delete(headers)
            # GET opened the server-to-client stream before 2026-07-28; this server
            # sends nothing unsolicited, which those revisions answer with 405.
            return HttpResponse(405, headers={"Allow": "POST, DELETE"})
        except Exception:
            logger.exception("MCP request failed")
            return self._write(_Reply(500, _error(None, INTERNAL_ERROR, "Internal error")))

    def _delete(self, headers: Dict[str, str]) -> HttpResponse:
        sid = headers.get("mcp-session-id")
        if sid is None:
            # Only a legacy session can be ended; without one there is nothing to delete.
            return HttpResponse(405, headers={"Allow": "POST, DELETE"})
        if self.conversations.close(sid, "legacy"):
            logger.info(f"MCP session {sid[:8]} ended by the client")
            return HttpResponse(204)
        return self._write(_Reply(404, _error(None, SESSION_NOT_FOUND, "Session not found")))

    def _post(self, headers: Dict[str, str], body: bytes) -> HttpResponse:
        if media_type(headers.get("content-type")) != "application/json":
            return self._write(_Reply(415, _error(None, INVALID_REQUEST, "Content-Type must be application/json.")))
        if not accepts(headers.get("accept"), "application/json"):
            return self._write(_Reply(406, _error(None, INVALID_REQUEST,
                                                  "Accept must allow application/json (and text/event-stream).")))
        if len(body) > MAX_BODY_BYTES:
            return self._write(_Reply(413, _error(None, INVALID_REQUEST,
                                                  f"Request body over {MAX_BODY_BYTES} bytes.")))
        try:
            payload = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return self._write(_Reply(400, _error(None, PARSE_ERROR, "Parse error: the body is not UTF-8 JSON.")))
        if isinstance(payload, list):
            return self._batch(headers, payload)
        return self._write(self._message(headers, payload))

    def _batch(self, headers: Dict[str, str], batch: List[Any]) -> HttpResponse:
        if not batch:
            return self._write(_Reply(400, _error(None, INVALID_REQUEST, "Empty batch.")))
        sid = headers.get("mcp-session-id")
        conv = self.conversations.get(sid, "legacy") if sid else None
        if conv is None or conv.protocol_version not in _BATCH_VERSIONS:
            return self._write(_Reply(400, _error(None, INVALID_REQUEST, (
                "JSON-RPC batches are accepted only in a session that negotiated 2025-03-26; "
                "send one message per request."))))
        replies = [self._message(headers, msg, in_batch=True) for msg in batch]
        messages = [r.message for r in replies if r.message is not None]
        jobs = [job for r in replies for job in r.created_jobs]
        if not messages:
            return HttpResponse(202, created_jobs=jobs)
        return HttpResponse(200, encode(messages), {"Content-Type": "application/json"}, jobs)

    def _write(self, reply: _Reply) -> HttpResponse:
        if reply.message is None:
            return HttpResponse(reply.status, headers=dict(reply.headers), created_jobs=reply.created_jobs)
        if reply.preamble:
            events = "".join(f"event: message\ndata: {encode(m).decode('utf-8')}\n\n"
                             for m in [*reply.preamble, reply.message])
            headers = {"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                       "X-Accel-Buffering": "no", **reply.headers}
            return HttpResponse(reply.status, events.encode("utf-8"), headers, reply.created_jobs)
        headers = {"Content-Type": "application/json", **reply.headers}
        return HttpResponse(reply.status, encode(reply.message), headers, reply.created_jobs)

    # -- One JSON-RPC message --

    def _message(self, headers: Dict[str, str], msg: Any, *, in_batch: bool = False) -> _Reply:
        kind, id_, problem = _classify(msg)
        if problem is not None:
            return _Reply(400, _error(id_, INVALID_REQUEST, f"Invalid request: {problem}"))
        sid = headers.get("mcp-session-id")

        if kind == "response":
            # This server sends no requests, so there is nothing to answer: a
            # legacy client may still send one, the modern era forbids it.
            if sid is None:
                return _Reply(400, _error(None, INVALID_REQUEST, "This server sends no requests to answer."))
            if self.conversations.get(sid, "legacy") is None:
                return _Reply(404, _error(None, SESSION_NOT_FOUND, "Session not found"))
            return _Reply(202)

        method, params = msg["method"], msg.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        modern = isinstance(meta, dict) and _META_VERSION in meta

        if kind == "notification":
            # Acknowledged, never answered. The modern era defines none over HTTP.
            if not modern and sid is not None and method != "initialize":
                conv = self.conversations.get(sid, "legacy")
                if conv is None:
                    return _Reply(404, _error(None, SESSION_NOT_FOUND, "Session not found"))
                if method == "notifications/initialized":
                    conv.initialized = True
            return _Reply(202)

        if params is not None and not isinstance(params, dict):
            status = 400 if modern else 200
            return _Reply(status, _error(id_, INVALID_PARAMS, "params must be an object."))
        params = params or {}

        if method == "initialize":
            if in_batch:
                return _Reply(200, _error(id_, INVALID_REQUEST, "initialize must not be part of a batch."))
            return self._initialize(id_, params)
        if modern:
            return self._modern(id_, method, params, headers)
        if sid is not None:
            return self._legacy(id_, method, params, headers, sid)
        if method == "ping":
            return _Reply(200, _result(id_, {}))  # allowed before initialize
        return _Reply(400, _error(id_, INVALID_PARAMS, (
            "No protocol version: send initialize first (protocol 2025-11-25 and earlier, then "
            f"Mcp-Session-Id on every request), or carry params._meta[\"{_META_VERSION}\"] "
            "(2026-07-28).")))

    # -- Legacy era --

    def _initialize(self, id_: Any, params: Dict[str, Any]) -> _Reply:
        requested = params.get("protocolVersion")
        if not isinstance(requested, str) or not requested:
            return _Reply(200, _error(id_, INVALID_PARAMS, "initialize needs params.protocolVersion."))
        # The requested version if this server has it, else its latest legacy one
        # (a modern client does not initialize); the client decides whether to go on.
        version = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
        conv = self.conversations.open("legacy", version)
        client = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        logger.info(f"MCP session {conv.id[:8]} opened: {version} (asked {requested}), "
                    f"client={client.get('name')!r} {client.get('version')!r}")
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": dict(self.server_info),
            "instructions": self.legacy_instructions,
        }
        return _Reply(200, _result(id_, result), headers={"Mcp-Session-Id": conv.id})

    def _legacy(self, id_: Any, method: str, params: Dict[str, Any], headers: Dict[str, str], sid: str) -> _Reply:
        conv = self.conversations.get(sid, "legacy")
        if conv is None:
            # 404 tells the client to initialize a new session.
            return _Reply(404, _error(id_, SESSION_NOT_FOUND, "Session not found"))
        header = headers.get("mcp-protocol-version")
        if header is not None and header not in LEGACY_VERSIONS:
            return _Reply(400, _error(id_, INVALID_REQUEST, (
                f"Unsupported MCP-Protocol-Version {header!r} in a session; this session uses "
                f"{conv.protocol_version}.")))
        version = conv.protocol_version or LEGACY_VERSIONS[0]
        if method == "ping":
            return _Reply(200, _result(id_, {}))
        if method == "tools/list":
            return _Reply(200, _result(id_, {"tools": tool_definitions(version, ttl_sec=self.ttl_sec)}))
        if method == "tools/call":
            return self._call(id_, params, version, conv=conv)
        if method == "resources/list":
            return _Reply(200, _result(id_, {"resources": copy.deepcopy(self.resources)}))
        if method == "resources/read":
            return self._read(id_, params, modern=False)
        # Errors to a valid request travel with 200 in this era.
        return _Reply(200, _error(id_, METHOD_NOT_FOUND, f"Method not found: {method}"))

    # -- Modern era --

    def _modern(self, id_: Any, method: str, params: Dict[str, Any], headers: Dict[str, str]) -> _Reply:
        meta = params["_meta"]
        version = meta.get(_META_VERSION)
        if not isinstance(version, str) or not version:
            return _Reply(400, _error(id_, INVALID_PARAMS, f"_meta[\"{_META_VERSION}\"] must be a string."))
        header = headers.get("mcp-protocol-version")
        if header != version:
            told = "is missing" if header is None else f"is {header!r}"
            return _Reply(400, _error(id_, HEADER_MISMATCH, (
                f"Header mismatch: MCP-Protocol-Version {told}, the body says {version!r}.")))
        if version not in MODERN_VERSIONS:
            return _Reply(400, _error(id_, UNSUPPORTED_VERSION, "Unsupported protocol version",
                                      {"supported": list(SUPPORTED_VERSIONS), "requested": version}))
        if not isinstance(meta.get(_META_CAPABILITIES), dict):
            return _Reply(400, _error(id_, INVALID_PARAMS, f"_meta[\"{_META_CAPABILITIES}\"] must be an object."))
        mcp_method = headers.get("mcp-method")
        if mcp_method != method:
            told = "is missing" if mcp_method is None else f"is {mcp_method!r}"
            return _Reply(400, _error(id_, HEADER_MISMATCH, f"Header mismatch: Mcp-Method {told}, the body says {method!r}."))
        if method in _NAMED_METHODS:
            # Mcp-Name carries params.name (tools/call) or params.uri (resources/read).
            field_ = _NAMED_METHODS[method]
            raw = headers.get("mcp-name")
            name = _decode_header_value(raw) if raw is not None else None
            if name is None or name != params.get(field_):
                told = "is missing" if raw is None else f"is {raw!r}"
                return _Reply(400, _error(id_, HEADER_MISMATCH, (
                    f"Header mismatch: Mcp-Name {told}, the body says {params.get(field_)!r}.")))

        server_meta = {_META_SERVER: dict(self.server_info)}
        if method == "server/discover":
            return _Reply(200, _result(id_, {
                "resultType": "complete",
                "supportedVersions": list(SUPPORTED_VERSIONS),
                "capabilities": {"tools": {}, "resources": {}},
                "instructions": self.modern_instructions,
                "ttlMs": _CACHE_TTL_MS, "cacheScope": "public",
                "_meta": server_meta,
            }))
        if method == "tools/list":
            return _Reply(200, _result(id_, {
                "resultType": "complete",
                "tools": tool_definitions(version, ttl_sec=self.ttl_sec),
                "ttlMs": _CACHE_TTL_MS, "cacheScope": "public",
                "_meta": server_meta,
            }))
        if method == "tools/call":
            return self._call(id_, params, version, conv=None)
        if method == "resources/list":
            return _Reply(200, _result(id_, {
                "resultType": "complete",
                "resources": copy.deepcopy(self.resources),
                "ttlMs": _CACHE_TTL_MS, "cacheScope": "public",
                "_meta": server_meta,
            }))
        if method == "resources/read":
            return self._read(id_, params, modern=True, server_meta=server_meta)
        if method == "subscriptions/listen":
            return self._listen(id_, params, headers, server_meta)
        return _Reply(404, _error(id_, METHOD_NOT_FOUND, f"Method not found: {method}"))

    def _listen(self, id_: Any, params: Dict[str, Any], headers: Dict[str, str], server_meta: Dict[str, Any]) -> _Reply:
        """
        Nothing here changes while the server runs (no listChanged, and the
        skills served as resources are fixed), so the stream acknowledges an
        empty filter and ends at once with the graceful completion result.
        """
        if not isinstance(params.get("notifications", {}), dict):
            return _Reply(200, _error(id_, INVALID_PARAMS, "notifications must be an object."))
        if not accepts(headers.get("accept"), "text/event-stream"):
            return _Reply(406, _error(id_, INVALID_REQUEST, "subscriptions/listen answers with text/event-stream."))
        ack = {"jsonrpc": "2.0", "method": "notifications/subscriptions/acknowledged",
               "params": {"_meta": {_META_SUBSCRIPTION: id_}, "notifications": {}}}
        done = _result(id_, {"resultType": "complete", "_meta": {_META_SUBSCRIPTION: id_, **server_meta}})
        return _Reply(200, done, preamble=[ack])

    # -- resources/read (both eras) --

    def _read(self, id_: Any, params: Dict[str, Any], *, modern: bool,
              server_meta: Optional[Dict[str, Any]] = None) -> _Reply:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            return _Reply(200, _error(id_, INVALID_PARAMS, "resources/read needs params.uri, a string."))
        text = read_resource(self.skills, uri)
        if text is None:
            code = INVALID_PARAMS if modern else LEGACY_RESOURCE_NOT_FOUND
            return _Reply(200, _error(id_, code, "Resource not found", {"uri": uri}))
        result: Dict[str, Any] = {"contents": [{"uri": uri, "mimeType": _MARKDOWN, "text": text}]}
        if modern:
            result = {"resultType": "complete", **result, "ttlMs": _CACHE_TTL_MS, "cacheScope": "public",
                      "_meta": server_meta or {}}
        return _Reply(200, _result(id_, result))

    # -- tools/call (both eras) --

    def _call(self, id_: Any, params: Dict[str, Any], version: str, *, conv: Optional[Conversation]) -> _Reply:
        modern = version in MODERN_VERSIONS
        name = params.get("name")
        if not isinstance(name, str):
            return _Reply(200, _error(id_, INVALID_PARAMS, "tools/call needs params.name, a string."))
        if name not in _SPECS:
            return _Reply(200, _error(id_, INVALID_PARAMS, f"Unknown tool: {name}"))
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _Reply(200, _error(id_, INVALID_PARAMS, "params.arguments must be an object."))
        args = dict(args)

        if modern and name not in _STATELESS_TOOLS:
            handle = args.pop("conversation_id", None)
            if handle in (None, ""):
                conv = self.conversations.open("modern")
            else:
                conv = self.conversations.get(handle, "modern") if isinstance(handle, str) else None
                if conv is None:
                    return self._tool_reply(id_, version, name, {"error": (
                        f"Unknown or expired conversation_id {handle!r}. Omit conversation_id to "
                        "start a new conversation; the latest analysis and any pending place choice "
                        "of the old one are gone, so repeat the request in full.")}, None)
        elif modern:
            args.pop("conversation_id", None)

        problem = _argument_problem(name, args)
        if problem is not None:
            return self._tool_reply(id_, version, name, {"error": problem}, conv if modern else None)

        limit = self._limits.get(name)
        wait = limit.wait() if limit is not None else None
        if wait is not None:
            what = "analyses" if name in JOB_TOOLS else "database questions"
            return self._tool_reply(id_, version, name, {"error": (
                f"Too many {what} on this server: at most {limit.limit} in "
                f"{int(limit.window_sec // 60)} minutes. Retry in {math.ceil(wait)} seconds, or tell "
                "the user."), "retry_after_sec": math.ceil(wait)}, conv if modern else None)

        session_id = conv.id if conv is not None and name not in _STATELESS_TOOLS else ""
        logger.info(f"MCP tools/call {name} ({version}, conversation {session_id[:8] or '-'})")
        outcome = self.tools.call_tool(name, args, session_id=session_id)
        result = dict(outcome.result)
        reply = self._tool_reply(id_, version, name, result, conv if modern else None)
        reply.created_jobs = list(outcome.created_jobs)
        return reply

    def _tool_reply(self, id_: Any, version: str, name: str, result: Dict[str, Any],
                    conv: Optional[Conversation]) -> _Reply:
        # A rejection or failure is a tool result the model can act on, not a
        # protocol error. A job that failed is a successful status query.
        is_error = "error" in result or (name in _QUERY_TOOLS and result.get("status") != "ok")
        if not is_error and result.get("job_id"):
            result["view_url"] = f"{self.web_app_url}/?job={result['job_id']}"
        if conv is not None and name not in _STATELESS_TOOLS:
            result["conversation_id"] = conv.id
        plain = _plain(result)
        out: Dict[str, Any] = {
            "content": [{"type": "text", "text": encode(plain).decode("utf-8")}],
            "isError": is_error,
        }
        if version >= _STRUCTURED_SINCE:
            out["structuredContent"] = plain
        if version in MODERN_VERSIONS:
            out = {"resultType": "complete", **out, "_meta": {_META_SERVER: dict(self.server_info)}}
        return _Reply(200, _result(id_, out))
