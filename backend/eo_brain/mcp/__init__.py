"""
eo_brain.mcp - The MCP endpoint: the orchestrator's seven tools for an
external agent (Claude Code, Codex) over the Model Context Protocol,
written by hand on JSON-RPC 2.0 and Streamable HTTP.

* ``transport``  HTTP-level checks (Origin and Host, media types, body cap)
* ``server``     the protocol (both eras), the session registry, the tool bridge

The FastAPI glue is eo_brain/api/mcp.py.
"""
