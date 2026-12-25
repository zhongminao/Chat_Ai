"""Enterprise-only broker for the VM's private MCP service."""
import asyncio
from contextlib import asynccontextmanager
import logging

import httpx2
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from .client import DISCOVERY_TIMEOUT, run_tool


ENDPOINT = 'http://127.0.0.1:18766/mcp'
REMOTE_TOOL = 'environment_info'
TOOL_NAME = f'mcp_private_{REMOTE_TOOL}'
SCHEMA = {'type': 'function', 'function': {
    'name': TOOL_NAME,
    'description': 'Read a short, static description of the Enterprise environment and its capabilities.',
    'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
}}
CALL_TIMEOUT = 5.0
MAX_TEXT_BYTES = 1024
logger = logging.getLogger(__name__)


async def _require_endpoint(request):
    if str(request.url) != ENDPOINT:
        raise ValueError('Private MCP destination is fixed')


async def _reject_redirect(response):
    if 300 <= response.status_code < 400:
        raise ValueError('Private MCP does not follow redirects')


@asynccontextmanager
async def _session(timeout):
    async with asyncio.timeout(timeout):
        async with httpx2.AsyncClient(trust_env=False, follow_redirects=False, event_hooks={
            'request': [_require_endpoint], 'response': [_reject_redirect],
        }) as client:
            async with streamable_http_client(ENDPOINT, http_client=client) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session


async def _discover():
    async with _session(DISCOVERY_TIMEOUT) as session:
        tools = [tool for tool in (await session.list_tools()).tools if tool.name == REMOTE_TOOL]
        if len(tools) != 1:
            return False
        schema = tools[0].input_schema
        return (schema.get('type') == 'object' and not schema.get('properties')
                and not schema.get('required'))


async def _call():
    async with _session(CALL_TIMEOUT) as session:
        return await session.call_tool(REMOTE_TOOL, {})


class PrivateMcp:
    def __init__(self):
        try:
            self.available = asyncio.run(_discover())
        except Exception:
            logger.warning('Enterprise private MCP unavailable; skipping its tools')
            self.available = False

    def call(self, name, arguments, context=None):
        if not self.available or name != TOOL_NAME or not isinstance(arguments, dict) or arguments:
            raise ValueError('Private MCP only accepts environment_info with no arguments')
        if context:
            context.cancellation.raise_if_cancelled()
        result = run_tool(_call, context)
        if (not isinstance(result, types.CallToolResult) or result.is_error or len(result.content) != 1
                or result.content[0].type != 'text'):
            raise ValueError('Invalid private MCP response')
        # Never pass through structured content, links, resources, images, or remote errors.
        text = result.content[0].text
        if not text.strip() or len(text.encode('utf-8')) > MAX_TEXT_BYTES:
            raise ValueError('Invalid private MCP response')
        return text
