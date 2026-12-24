"""Thin layer over the MCP SDK (2.x): a table-driven tool server and a reconnecting tool client.

From Week 2 (delivery-harness@e1e8859, harness/kit/mcpx.py), unchanged."""
from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx2
from mcp import types
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings


@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    fn: Callable[[dict[str, Any]], Awaitable[Any]]


class ToolError(Exception):
    """Raised by a tool function to return an MCP tool error, and by the client on one."""


def obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": True}


def make_server(name: str, version: str, tools: list[Tool] | Callable[[], list[Tool]]):
    """An MCP server whose tools come from a table (or a function returning one, for dynamic sets)."""
    get = tools if callable(tools) else (lambda: tools)

    async def on_list(ctx, params):
        return types.ListToolsResult(
            tools=[types.Tool(name=t.name, description=t.description, input_schema=t.schema) for t in get()]
        )

    async def on_call(ctx, params):
        tool = next((t for t in get() if t.name == params.name), None)
        if tool is None:
            return _result({"error": f"unknown tool {params.name}"}, error=True)
        try:
            return _result(await tool.fn(dict(params.arguments or {})))
        except ToolError as e:
            return _result({"error": str(e)}, error=True)

    return Server(name, version=version, on_list_tools=on_list, on_call_tool=on_call)


def _result(value: Any, error: bool = False) -> types.CallToolResult:
    structured = value if isinstance(value, dict) else {"result": value}
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(value, default=str))],
        structured_content=structured,
        is_error=error,
    )


def http_app(server: Server, path: str = "/mcp"):
    """Stateless JSON Streamable HTTP app. Host checking is off: the front door sits behind a tunnel or proxy."""
    return server.streamable_http_app(
        streamable_http_path=path,
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


class Remote:
    """A tool client for one MCP server and one bearer token. Reconnects once when a call's transport fails.
    `auth`: an httpx2.Auth that changes every request, such as signing it (services/factory.py); added in Week 3."""

    def __init__(self, url: str, token: str | None = None, timeout: float = 60.0, auth: httpx2.Auth | None = None):
        self.url, self.token, self.timeout, self.auth = url, token, timeout, auth
        self._stack: AsyncExitStack | None = None
        self._client: Client | None = None
        self._lock = asyncio.Lock()

    async def _connect(self) -> Client:
        if self._client is None:
            stack = AsyncExitStack()
            try:
                headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
                http = await stack.enter_async_context(httpx2.AsyncClient(headers=headers, timeout=self.timeout, auth=self.auth))
                transport = streamable_http_client(self.url, http_client=http)
                self._client = await stack.enter_async_context(Client(transport, read_timeout_seconds=self.timeout))
            except BaseException:
                # a connection refused partway (a 401 for a wrong key) closes what it opened (Week 3: it was left open)
                try:
                    await stack.aclose()
                except Exception:
                    pass
                raise
            self._stack = stack
        return self._client

    async def close(self) -> None:
        stack, self._stack, self._client = self._stack, None, None
        if stack:
            try:
                await stack.aclose()
            except Exception:
                pass

    async def _with_retry(self, op):
        async with self._lock:
            for attempt in (0, 1):
                async def once():
                    return await op(await self._connect())
                try:
                    # a whole-call limit, connecting included: a server that closes the stream without answering,
                    # or a connection whose set-up never finishes, would leave this call -- and every call queued
                    # behind the lock -- waiting forever (the last run of the Final, 2026-12-19: 21 minutes, no socket open)
                    return await asyncio.wait_for(once(), self.timeout + 30)
                except ToolError:
                    raise
                except Exception:
                    try:
                        await asyncio.wait_for(self.close(), 15)   # close() drops the client first: a hung close leaves none
                    except Exception:
                        pass
                    if attempt:
                        raise

    async def list_tools(self) -> list[dict[str, Any]]:
        res = await self._with_retry(lambda c: c.list_tools())
        return [{"name": t.name, "description": t.description or "", "input_schema": t.input_schema} for t in res.tools]

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        res = await self._with_retry(lambda c: c.call_tool(tool, args or {}))
        value = unwrap(res)
        if res.is_error:
            raise ToolError(value.get("error", value) if isinstance(value, dict) else str(value))
        if is_envelope(value):                   # Sim Hours wraps every result as {ok, data, error, grade}
            if value.get("ok") is False:
                raise ToolError(value.get("error") or value)
            value = value.get("data")
        if is_service_result(value):             # and a service call's inside that as {replayed, response, status, tool}
            if value.get("error") or str(value.get("status", "")).lower() in ("error", "failed", "fault", "unavailable"):
                raise ToolError({"status": value.get("status"), "error": value.get("error"), "response": value.get("response")})
            return value.get("response")
        return value


def is_envelope(v: Any) -> bool:
    return isinstance(v, dict) and "ok" in v and "data" in v and set(v) <= {"ok", "data", "error", "grade", "meta"}


def is_service_result(v: Any) -> bool:
    return isinstance(v, dict) and {"response", "status", "tool"} <= set(v) and set(v) <= {"replayed", "response", "status", "tool", "error", "seq"}


def unwrap(res: types.CallToolResult) -> Any:
    text = "".join(getattr(c, "text", "") for c in res.content or [])
    if text:
        try:
            return json.loads(text)
        except ValueError:
            pass
    if res.structured_content is not None:
        sc = res.structured_content
        return sc["result"] if set(sc) == {"result"} else sc
    return text
