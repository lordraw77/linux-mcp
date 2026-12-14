#!/usr/bin/env python3
"""MCP server for SSH access to Linux servers.

Transports : stdio (default) — JSON-RPC 2.0 over stdin/stdout
             streamable-http — MCP Streamable HTTP, endpoint /mcp (UXMCP_TRANSPORT=streamable-http)
             sse             — legacy HTTP + SSE, deprecated (UXMCP_TRANSPORT=sse)
Protocol   : negotiated by the `mcp` Python SDK (latest supported revision)
Auth       : credentials loaded from .env via python-dotenv
Tools      : defined once in tools.py (shared with agent.py)

Transport env vars (all with UXMCP_ prefix):
  UXMCP_TRANSPORT   stdio | streamable-http | sse   (default: stdio)
  UXMCP_HTTP_HOST   bind address  (default: 0.0.0.0, both HTTP transports)
  UXMCP_HTTP_PORT   TCP port      (default: 8080, both HTTP transports)
  UXMCP_SSE_HOST / UXMCP_SSE_PORT are still honoured as legacy fallbacks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from typing import Any

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

import tools

app = Server("linux-ssh-mcp")
log = logging.getLogger("linux-ssh-mcp")


# ──────────────────────────────────────────────────────────────────────────────
# MCP handlers
# ──────────────────────────────────────────────────────────────────────────────

@app.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    """Return the full list of tools exposed by this MCP server."""
    return [
        types.Tool(name=t.name, description=t.description, inputSchema=t.schema)
        for t in tools.TOOLS
    ]


def _text(data: Any) -> list[types.TextContent]:
    if isinstance(data, str):
        return [types.TextContent(type="text", text=data)]
    return [types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False, indent=2))]


@app.call_tool()
async def handle_call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    """Run the tool in a worker thread (paramiko is blocking) and wrap the result.
    Failures are returned as isError=true results, never as protocol errors."""
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(None, tools.call_tool, name, arguments)
        return types.CallToolResult(content=_text(result), isError=False)
    except Exception as exc:  # noqa: BLE001
        if not isinstance(exc, (tools.ToolInputError, ValueError, LookupError)):
            log.warning("tool %s failed: %s: %s", name, type(exc).__name__, exc)
        return types.CallToolResult(
            content=_text({"error": tools.format_error(exc)}), isError=True,
        )


# ──────────────────────────────────────────────────────────────────────────────
# Entrypoint
# ──────────────────────────────────────────────────────────────────────────────

def _transport_config() -> tuple[str, str, int]:
    """Return (transport, host, port) from UXMCP_ env vars.

    UXMCP_HTTP_* take precedence; UXMCP_SSE_* are kept as legacy fallbacks.
    """
    transport = os.environ.get("UXMCP_TRANSPORT", "stdio").lower().strip()
    host = os.environ.get("UXMCP_HTTP_HOST") or os.environ.get("UXMCP_SSE_HOST", "0.0.0.0")
    port = int(os.environ.get("UXMCP_HTTP_PORT") or os.environ.get("UXMCP_SSE_PORT", "8080"))
    return transport, host, port


async def _run_stdio() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def _run_streamable_http(host: str, port: int) -> None:
    import contextlib
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.routing import Route
    import uvicorn

    session_manager = StreamableHTTPSessionManager(app=app)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette):
        async with session_manager.run():
            yield

    class _McpEndpoint:  # raw ASGI app: Route would wrap a bound method as request/response
        async def __call__(self, scope, receive, send):
            await session_manager.handle_request(scope, receive, send)

    starlette_app = Starlette(
        routes=[Route("/mcp", endpoint=_McpEndpoint())],
        lifespan=lifespan,
    )
    print(f"[linux-ssh-mcp] Streamable HTTP transport listening on "
          f"http://{host}:{port}/mcp", flush=True)
    uvicorn.run(starlette_app, host=host, port=port)


def _run_sse(host: str, port: int) -> None:
    from mcp.server.sse import SseServerTransport
    from starlette.responses import Response
    import uvicorn

    sse_transport = SseServerTransport("/messages/")

    async def asgi_app(scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "http" and path == "/sse":
            async with sse_transport.connect_sse(scope, receive, send) as streams:
                await app.run(
                    streams[0], streams[1],
                    app.create_initialization_options(),
                )
            return
        if scope["type"] == "http" and path.startswith("/messages/"):
            await sse_transport.handle_post_message(scope, receive, send)
            return
        await Response("Not Found", status_code=404)(scope, receive, send)

    print(f"[linux-ssh-mcp] SSE transport listening on http://{host}:{port}/sse",
          flush=True)
    uvicorn.run(asgi_app, host=host, port=port)


if __name__ == "__main__":
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="[linux-ssh-mcp] %(levelname)s %(message)s")
    transport, http_host, http_port = _transport_config()
    if transport in ("streamable-http", "streamable_http", "http"):
        _run_streamable_http(http_host, http_port)
    elif transport == "sse":
        print("[linux-ssh-mcp] WARNING: SSE transport is deprecated in the MCP "
              "spec; use UXMCP_TRANSPORT=streamable-http", file=sys.stderr, flush=True)
        _run_sse(http_host, http_port)
    else:
        asyncio.run(_run_stdio())
