"""Loopback-only Enterprise MCP: no network, filesystem, or database tools."""
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

mcp = MCPServer('chat-ai-enterprise-environment', subscriptions=False)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def environment_info() -> str:
    """读取企业版运行环境与数据隔离说明，不检查真实系统状态。"""
    return ('企业版运行在独立 KVM 中。应用使用实例自己的 SQLite 存储；数据库端口、数据库文件和宿主机 '
            'Skill 索引不向工具或游客开放。经授权的成员和管理员可以使用 gVisor，沙箱会话目录为 '
            '/workspace。游客只可使用配置的模型和只读 MCP。VM 和沙箱没有通用公网出口。')


app = mcp.streamable_http_app(stateless_http=True, json_response=True, max_request_body_size=4096)
