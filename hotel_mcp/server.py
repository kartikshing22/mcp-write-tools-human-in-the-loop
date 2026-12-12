"""The HTTP server: the MCP endpoint plus the approval routes.

    POST /mcp                          MCP (streamable HTTP). Needs an `mcp` token.
    POST /approvals/{id}/approve       Runs the write. Needs the user's `web` token.
    POST /approvals/{id}/cancel        Cancels it.     Needs the user's `web` token.
    GET  /health

Run it with:  python -m hotel_mcp.server
"""

from __future__ import annotations

import json
import logging
from typing import Any

import anyio
import mcp_types as types
import uvicorn
from mcp.server.lowlevel import Server
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .auth import AuthError, Caller, mcp_caller, web_caller
from .config import Settings
from .db import Database
from .framework.contracts import Refused, Tool
from .framework.dispatcher import ApprovalError, Dispatcher
from .tools.bookings import TOOLS

logger = logging.getLogger("hotel_mcp.server")

INSTRUCTIONS = (
    "Hotel booking tools. Write tools (create_booking, cancel_booking) never change "
    "anything by themselves: they return a preview and the user approves it in the app. "
    "You cannot approve on the user's behalf."
)


def _mcp_tool(tool: Tool) -> types.Tool:
    return types.Tool(
        name=tool.name,
        description=tool.description,
        input_schema=tool.input_schema,
        annotations=types.ToolAnnotations(
            read_only_hint=not tool.mutation,
            destructive_hint=tool.destructive,
            idempotent_hint=not tool.mutation,
            open_world_hint=False,
        ),
    )


def _result(data: dict, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data, indent=2))],
        structured_content=data,
        is_error=is_error,
    )


def build_mcp_server(settings: Settings, dispatcher: Dispatcher) -> Server:
    def caller_from(ctx: Any) -> Caller:
        headers = ctx.request.headers if ctx.request is not None else {}
        return mcp_caller(settings, headers.get("authorization"))

    async def list_tools(ctx, params) -> types.ListToolsResult:
        caller = caller_from(ctx)
        return types.ListToolsResult(tools=[_mcp_tool(t) for t in dispatcher.visible_tools(caller)])

    async def call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        caller = caller_from(ctx)
        args = dict(params.arguments or {})
        try:
            data = await anyio.to_thread.run_sync(dispatcher.call, params.name, args, caller)
        except Refused as exc:
            return _result({"status": "refused", "error": str(exc)}, is_error=True)
        return _result(data)

    return Server(
        "hotel-bookings",
        version="1.0.0",
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


class RequireMcpToken:
    """Reject requests to /mcp that don't carry a valid `mcp` token (HTTP 401).

    A web-app token is refused here, and an `mcp` token is refused by the
    approve route, so the two can never be swapped.
    """

    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            try:
                mcp_caller(self.settings, headers.get("authorization"))
            except AuthError as exc:
                response = JSONResponse({"error": str(exc)}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_approval_routes(settings: Settings, dispatcher: Dispatcher) -> list[Route]:
    async def decide(request: Request, action: str) -> JSONResponse:
        try:
            caller = web_caller(settings, request.headers.get("authorization"))
        except AuthError as exc:
            return JSONResponse({"error": str(exc)}, status_code=401)
        approval_id = request.path_params["approval_id"]
        fn = dispatcher.approve if action == "approve" else dispatcher.cancel
        try:
            data = await anyio.to_thread.run_sync(fn, approval_id, caller)
        except ApprovalError as exc:
            return JSONResponse({"status": "error", "error": exc.message}, status_code=exc.status)
        return JSONResponse(data)

    async def approve(request: Request) -> JSONResponse:
        return await decide(request, "approve")

    async def cancel(request: Request) -> JSONResponse:
        return await decide(request, "cancel")

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "writes_enabled": settings.writes_enabled})

    return [
        Route("/approvals/{approval_id}/approve", approve, methods=["POST"]),
        Route("/approvals/{approval_id}/cancel", cancel, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
    ]


def create_app(settings: Settings | None = None) -> tuple[Any, Dispatcher]:
    settings = settings or Settings.from_env()
    db = Database(settings.db_path)
    db.init()
    dispatcher = Dispatcher(settings, db, TOOLS)
    server = build_mcp_server(settings, dispatcher)
    app: Starlette = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        custom_starlette_routes=build_approval_routes(settings, dispatcher),
    )
    return RequireMcpToken(app, settings), dispatcher


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings.from_env()
    app, _ = create_app(settings)
    host_port = settings.public_url.split("://", 1)[-1]
    host, _, port = host_port.partition(":")
    uvicorn.run(app, host=host or "127.0.0.1", port=int(port or 8000))


if __name__ == "__main__":
    main()
