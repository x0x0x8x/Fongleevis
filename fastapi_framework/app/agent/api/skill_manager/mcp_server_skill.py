# app/agent/api/skill_manager/mcp_server_skill.py

from typing import Dict, Any, Optional, List
import json
from .common import BaseSkill, SkillResult


class MCPServerSkill(BaseSkill):
    """
    MCP Server 技能包装器

    每个 MCP Server 对应一个 Skill 实例，
    通过 tool 参数路由到具体的 MCP 工具
    """

    def __init__(self, server_name: str, tools: List[Dict], mcp_client):
        self.name = f"mcp.{server_name}"
        self._server_name = server_name
        self._tools = tools
        self._mcp_client = mcp_client
        self._tool_names = [t.get("name") for t in tools if t.get("name")]

    def init(self):
        pass

    def get_tool_description(self) -> Dict:
        """返回 LLM 格式的工具描述"""
        # 生成工具列表描述
        tool_descriptions = []
        for tool in self._tools:
            name = tool.get("name", "unknown")
            desc = tool.get("description", "")
            tool_descriptions.append(f"  - {name}: {desc}")

        tools_text = "\n".join(tool_descriptions)

        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": f"MCP Server '{self._server_name}'。可用工具:\n{tools_text}",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "tool": {
                            "type": "string",
                            "description": "要调用的工具名称",
                            "enum": self._tool_names
                        },
                        "args": {
                            "type": "object",
                            "description": "工具参数（JSON 对象）"
                        }
                    },
                    "required": ["tool", "args"]
                }
            }
        }

    def execute(self, **kwargs) -> SkillResult:
        """
        执行 MCP 工具调用

        Args:
            tool: 工具名称
            args: 工具参数（dict）
        """
        tool_name = kwargs.get("tool")
        args = kwargs.get("args", {})

        if not tool_name:
            return SkillResult(
                success=False,
                error_message="Missing 'tool' parameter",
                data=json.dumps({"error": "Missing 'tool' parameter"})
            )

        if tool_name not in self._tool_names:
            return SkillResult(
                success=False,
                error_message=f"Unknown tool '{tool_name}'. Available: {', '.join(self._tool_names)}",
                data=json.dumps({"error": f"Unknown tool '{tool_name}'"})
            )

        # 调用 MCP 工具
        result = self._mcp_client.call_tool(
            self._server_name,
            tool_name,
            args
        )

        if result is None:
            return SkillResult(
                success=False,
                error_message=f"MCP tool '{tool_name}' call failed",
                data=json.dumps({"error": "Tool call failed"})
            )

        # 提取响应内容
        content = result.get("content", [])
        if content and len(content) > 0:
            first = content[0]
            if isinstance(first, dict):
                text = first.get("text", json.dumps(result))
            else:
                text = json.dumps(result)
        else:
            text = json.dumps(result)

        return SkillResult(
            success=True,
            data=text,
            error_message=None
        )

    def drop(self):
        pass