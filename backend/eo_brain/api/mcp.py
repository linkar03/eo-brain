"""
eo_brain/api/mcp.py - The MCP endpoint on the API (/mcp).

HTTP glue for the hand-written protocol in eo_brain/mcp/server.py:

* ``McpOriginGuard``: ASGI middleware, added after CORSMiddleware so it runs
  before it. On /mcp it refuses (403, no CORS headers) a request whose
  Origin or Host is not local, preflights included, so the API's
  allow_origins=["*"] never answers for this path. Other paths pass untouched.
* ``McpEndpoint``: reads the body with a size cap, runs the protocol in a
  worker thread (a tool call geocodes, writes the job row or asks the data
  agent), then schedules the jobs the call created, as POST /api/chat does.

The protocol module is imported on first use, like the chat agent, so a
broken agent import leaves the rest of the API up.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable, Dict, List, Optional

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from eo_brain.mcp.transport import MAX_BODY_BYTES, error_body, refusal

logger = logging.getLogger(__name__)

MCP_PATHS = frozenset({"/mcp", "/mcp/"})
# A browser client on this PC (an inspector page on localhost) reads these.
_EXPOSED_HEADERS = b"Mcp-Session-Id, MCP-Protocol-Version"
_INVALID_REQUEST = -32600
_INTERNAL_ERROR = -32603


def _header_values(scope: Scope, name: bytes) -> List[str]:
    return [v.decode("latin-1") for k, v in scope.get("headers", []) if k.lower() == name]


class McpOriginGuard:
    def __init__(self, app: ASGIApp, paths: frozenset = MCP_PATHS):
        self.app = app
        self.paths = paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] not in self.paths:
            await self.app(scope, receive, send)
            return
        origins, hosts = _header_values(scope, b"origin"), _header_values(scope, b"host")
        if len(origins) > 1 or len(hosts) > 1:
            reason: Optional[str] = "More than one Origin or Host header."
        else:
            reason = refusal(origins[0] if origins else None, hosts[0] if hosts else None)
        if reason is not None:
            logger.warning(f"MCP request refused: {reason}")
            body = error_body(_INVALID_REQUEST, reason)
            await send({"type": "http.response.start", "status": 403, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            ]})
            await send({"type": "http.response.body", "body": body})
            return
        if not origins:
            await self.app(scope, receive, send)
            return

        async def send_exposing(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), (b"access-control-expose-headers", _EXPOSED_HEADERS)]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_exposing)


async def _read_capped(request: Request, limit: int) -> Optional[bytes]:
    """The request body, or None if it is over ``limit`` bytes (it is not read further)."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


class McpEndpoint:
    """
    The route handler. ``server_factory`` builds the McpServer on first use;
    ``schedule(job_id)`` starts a job a tool call created.
    """

    def __init__(self, server_factory: Callable[[], Any], schedule: Callable[[str], None]):
        self._factory = server_factory
        self._schedule = schedule
        self._lock = threading.Lock()
        self.server: Any = None  # tests may set it

    def _get_server(self) -> Any:
        with self._lock:
            if self.server is None:
                self.server = self._factory()
            return self.server

    def _handle(self, method: str, headers: Dict[str, str], body: bytes):
        return self._get_server().handle(method, headers, body)

    async def __call__(self, request: Request) -> Response:
        body = b""
        if request.method == "POST":
            read = await _read_capped(request, MAX_BODY_BYTES)
            if read is None:
                return Response(error_body(_INVALID_REQUEST, f"Request body over {MAX_BODY_BYTES} bytes."),
                                status_code=413, media_type="application/json")
            body = read
        try:
            reply = await asyncio.to_thread(self._handle, request.method, dict(request.headers), body)
        except Exception as e:
            logger.error(f"MCP endpoint unavailable: {e}", exc_info=True)
            return Response(error_body(_INTERNAL_ERROR, f"MCP endpoint unavailable: {type(e).__name__}"),
                            status_code=503, media_type="application/json")
        for job_id in reply.created_jobs:
            self._schedule(job_id)
        return Response(reply.body, status_code=reply.status, headers=reply.headers)
