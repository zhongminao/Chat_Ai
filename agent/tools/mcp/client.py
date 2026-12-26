import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from ...core.cancellation import ExecutionContext, RunCancelled


DISCOVERY_TIMEOUT = 1.0
logger = logging.getLogger(__name__)


class McpClient:
    def __init__(self, servers: dict[str, str], *, allowed_tools: dict[str, list[str]] | None = None):
        self.allowed_tools = allowed_tools
        self.servers = dict(servers)
        self.tools: dict[str, tuple[str, str]] = {}
        self.schemas: list[dict[str, Any]] = []
        for name, url in self.servers.items():
            try:
                tools = self._list(url)
            except Exception as exc:
                logger.warning("MCP %s unavailable; skipping its tools: %r", name, exc)
                continue
            for tool in tools:
                if allowed_tools is not None and tool.name not in allowed_tools[name]:
                    continue
                tool_name = f"mcp_{name}_{tool.name}"
                self.tools[tool_name] = (name, tool.name)
                self.schemas.append({
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "description": tool.description or "",
                        "parameters": tool.input_schema,
                    },
                })

    def discover_url(self, url: str, alias: str) -> tuple[dict[str, tuple[str, str]], list[dict[str, Any]]]:
        """Discover an HTTP MCP endpoint without changing active tools/servers."""
        tools: dict[str, tuple[str, str]] = {}
        schemas: list[dict[str, Any]] = []
        for tool in self._list(url):
            name = f"mcp_{alias}_{tool.name}"
            tools[name] = (alias, tool.name)
            schemas.append({"type": "function", "function": {
                "name": name, "description": tool.description or "", "parameters": tool.input_schema,
            }})
        return tools, schemas

    @asynccontextmanager
    async def _transport(self, url):
        if self.allowed_tools is None:
            async with streamable_http_client(url) as streams:
                yield streams
        else:
            # Use the same HTTP client class as the installed MCP SDK, with no ambient proxy.
            async with create_mcp_http_client() as defaults:
                async with type(defaults)(timeout=defaults.timeout, trust_env=False) as client:
                    async with streamable_http_client(url, http_client=client) as streams:
                        yield streams

    def _list(self, url: str):
        async def request():
            async with asyncio.timeout(DISCOVERY_TIMEOUT):
                async with self._transport(url) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        return (await session.list_tools()).tools
        return asyncio.run(request())

    def call(
        self,
        name: str,
        arguments: dict[str, Any],
        context: ExecutionContext | None = None,
    ) -> types.CallToolResult:
        server, tool = self.tools[name]
        url = self.servers[server]
        return run_tool(lambda: self._call(url, tool, arguments, context), context)

    async def _call(self, url: str, tool: str, arguments: dict[str, Any], context: ExecutionContext | None):
        if context:
            context.cancellation.raise_if_cancelled()
        async with self._transport(url) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, arguments)
                if context:
                    context.cancellation.raise_if_cancelled()
                return result


def run_tool(request, context: ExecutionContext | None):
    """Run an async MCP tool in a worker tied to the active cancellation scope."""
    loop = asyncio.new_event_loop()
    result: dict[str, Any] = {}
    failure: list[BaseException] = []
    completed = threading.Event()
    task_box: dict[str, asyncio.Task] = {}

    def cancel_task() -> None:
        def cancel() -> None:
            task = task_box.get("task")
            if task:
                task.cancel()
        try:
            loop.call_soon_threadsafe(cancel)
        except RuntimeError:
            pass

    def run() -> None:
        asyncio.set_event_loop(loop)
        try:
            with asyncio.Runner(loop_factory=lambda: loop):
                task_box["task"] = loop.create_task(request())
                result["value"] = loop.run_until_complete(task_box["task"])
        except BaseException as exc:
            failure.append(exc)
        finally:
            completed.set()

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    remove_callback = (
        context.cancellation.add_callback(cancel_task)
        if context else lambda: None
    )
    try:
        while not completed.wait(0.1):
            if context:
                context.cancellation.raise_if_cancelled()
        if context:
            context.cancellation.raise_if_cancelled()
        if failure:
            raise failure[0]
        return result["value"]
    except RunCancelled:
        raise
    finally:
        remove_callback()
