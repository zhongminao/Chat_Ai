import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx2
from mcp import types

from agent.tools.mcp import private
from agent.tools.router import ToolRouter
from deploy.enterprise.private.environment_mcp import app


class PrivateMcpTests(unittest.TestCase):
    def test_real_protocol_static_only(self):
        async def run():
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), trust_env=False) as c:
                    headers = {'Accept': 'application/json, text/event-stream'}
                    async def rpc(method, params=None):
                        r = await c.post(private.ENDPOINT, headers=headers, json={
                            'jsonrpc': '2.0', 'id': 1, 'method': method, **({'params': params} if params else {}),
                        })
                        r.raise_for_status()
                        return r.json()
                    tools = (await rpc('tools/list'))['result']['tools']
                    self.assertEqual([t['name'] for t in tools], ['environment_info'])
                    result = await rpc('tools/call', {'name': 'environment_info', 'arguments': {}})
                    self.assertIn('SQLite', result['result']['content'][0]['text'])
                    result = await rpc('tools/call', {'name': 'fetch', 'arguments': {'url': 'https://example.test'}})
                    self.assertTrue(result['result']['isError'])
        asyncio.run(run())

    def test_guest_router_never_dispatches_shell_or_dynamic_services(self):
        with patch.object(private, '_discover', return_value=True), patch.object(private, 'run_tool', return_value=(
                types.CallToolResult(content=[types.TextContent(type='text', text='static')]))):
            router = ToolRouter(Path('.'), text_only=True, private_mcp=private.PrivateMcp())
            self.assertEqual([item['function']['name'] for item in router.schemas], [private.TOOL_NAME])
            self.assertEqual(router.call(private.TOOL_NAME, {}), 'static')
            for name in ('bash', 'enable_mcp', 'search_skills', 'read_file'):
                self.assertIn('不可用', router.call(name, {}))
            self.assertIn('only accepts', router.call(private.TOOL_NAME, {'url': 'https://example.test'}))
