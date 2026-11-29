"""
eo_brain/mcp/transport.py - HTTP-level checks of the MCP endpoint.

Standard library only: the Origin and Host checks (DNS rebinding), the
media-type checks and the body cap, shared by the protocol module
(eo_brain/mcp/server.py) and the API glue (eo_brain/api/mcp.py).

The endpoint is for agents on this PC. A CLI client sends no Origin header
and is let through; a browser always sends one, and only a page served
from this PC (localhost, 127.0.0.1 or [::1], any port) is let through. A
page on another site that reaches the port by DNS rebinding sends its own
Origin and a Host header with its own name, so either check refuses it.
"""

from __future__ import annotations

import json
from typing import Any, Optional
from urllib.parse import urlsplit

# Requests are a few hundred bytes (the longest argument, a database
# question, is capped at 2000 characters); 1 MiB leaves room and bounds memory.
MAX_BODY_BYTES = 1024 * 1024

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _loopback(netloc: str) -> bool:
    """True if ``netloc`` is a loopback host with an optional port and nothing else."""
    try:
        parts = urlsplit("//" + netloc)
        host, _ = parts.hostname, parts.port  # .port raises on a malformed port
    except ValueError:
        return False
    if parts.username is not None or parts.password is not None or parts.path or parts.query or parts.fragment:
        return False
    return host in LOOPBACK_HOSTS


def origin_allowed(origin: Optional[str]) -> bool:
    """No Origin (a CLI client), or an http(s) origin on a loopback host. "null" is refused."""
    if origin is None:
        return True
    try:
        parts = urlsplit(origin.strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or parts.path or parts.query or parts.fragment:
        return False
    return _loopback(parts.netloc)


def host_allowed(host: Optional[str]) -> bool:
    """No Host header (no browser omits it), or a loopback name with an optional port."""
    if host is None:
        return True
    return _loopback(host.strip())


def refusal(origin: Optional[str], host: Optional[str]) -> Optional[str]:
    """Why a request to the endpoint is refused (HTTP 403), or None."""
    if not origin_allowed(origin):
        return f"Origin {origin!r} is not allowed: the MCP endpoint accepts requests from this PC only."
    if not host_allowed(host):
        return f"Host {host!r} is not allowed: the MCP endpoint answers on localhost only."
    return None


def media_type(value: Optional[str]) -> str:
    """The media type of a Content-Type value, without parameters, lower case."""
    return (value or "").split(";", 1)[0].strip().lower()


def accepts(accept: Optional[str], wanted: str) -> bool:
    """
    True if an Accept header allows ``wanted``. No header (or an empty one)
    allows anything: clients must list application/json and
    text/event-stream, but refusing one that omits the header helps no one.
    """
    if accept is None or not accept.strip():
        return True
    major = wanted.split("/", 1)[0]
    for item in accept.split(","):
        name, *params = item.split(";")
        q = 1.0
        for p in params:
            key, _, val = p.partition("=")
            if key.strip().lower() == "q":
                try:
                    q = float(val)
                except ValueError:
                    q = 0.0
        if q > 0 and name.strip().lower() in (wanted, f"{major}/*", "*/*"):
            return True
    return False


def encode(message: Any) -> bytes:
    """A JSON-RPC message as compact UTF-8 JSON."""
    return json.dumps(message, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def error_body(code: int, message: str) -> bytes:
    """A JSON-RPC error response with no id (the request is refused before it is read)."""
    return encode({"jsonrpc": "2.0", "error": {"code": code, "message": message}})
