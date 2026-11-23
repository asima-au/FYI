"""In-process tools that run inside the server rather than in an MCP subprocess.

They exist for tools that need the live session: a cooking timer must make the
avatar speak when it fires, and a vision tool must read the frame the browser
just sent. Both are impossible from a separate MCP server process.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from loguru import logger

LOCAL_SERVER_NAME = "__local__"


@dataclass
class LocalToolResult:
    """Result shaped like MCPClient.call_tool output so ToolExecutor can reuse it."""

    text: str
    is_error: bool = False
    images: List[Dict[str, str]] = field(default_factory=list)

    def to_content_items(self) -> List[Dict[str, Any]]:
        if self.is_error:
            return [{"type": "error", "text": self.text}]
        items: List[Dict[str, Any]] = [{"type": "text", "text": self.text}]
        items.extend(self.images)
        return items


LocalToolHandler = Callable[[Dict[str, Any]], Awaitable[LocalToolResult]]


@dataclass
class LocalTool:
    name: str
    description: str
    input_schema: Dict[str, Any]
    handler: LocalToolHandler

    def openai_format(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": self.input_schema.get("properties", {}),
                    "required": self.input_schema.get("required", []),
                    "additionalProperties": False,
                },
            },
        }

    def claude_format(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": self.input_schema.get("properties", {}),
                "required": self.input_schema.get("required", []),
            },
        }


class LocalToolRegistry:
    """Holds a session's in-process tools and runs them by name."""

    def __init__(self) -> None:
        self._tools: Dict[str, LocalTool] = {}

    def register(self, tool: LocalTool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Local tool '{tool.name}' is already registered")
        self._tools[tool.name] = tool

    def has(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> List[str]:
        return list(self._tools)

    def formatted(self, names: List[str], mode: str) -> List[Dict[str, Any]]:
        """Tool definitions for the given names, in OpenAI or Claude format."""
        out = []
        for name in names:
            tool = self._tools.get(name)
            if tool is None:
                continue
            out.append(
                tool.openai_format() if mode == "OpenAI" else tool.claude_format()
            )
        return out

    async def call(self, name: str, args: Optional[Dict[str, Any]]) -> LocalToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return LocalToolResult(f"Tool '{name}' is not available.", is_error=True)
        try:
            return await tool.handler(args or {})
        except (ValueError, TypeError) as e:
            return LocalToolResult(
                f"Invalid arguments for '{name}': {e}", is_error=True
            )
        except Exception as e:
            logger.exception(f"Local tool '{name}' failed: {e}")
            return LocalToolResult(f"Tool '{name}' failed: {e}", is_error=True)
