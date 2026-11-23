"""Checks the mode system's hooks into ToolExecutor and BasicMemoryAgent."""

import pytest

from open_llm_vtuber.agent.agents.basic_memory_agent import BasicMemoryAgent
from open_llm_vtuber.agent.stateless_llm.stateless_llm_interface import (
    StatelessLLMInterface,
)
from open_llm_vtuber.mcpp.tool_executor import ToolExecutor
from open_llm_vtuber.mcpp.tool_manager import ToolManager
from open_llm_vtuber.modes import LocalTool, LocalToolRegistry, LocalToolResult


class _NoLLM(StatelessLLMInterface):
    async def chat_completion(self, messages, system=None, tools=None):
        if False:
            yield ""


def _registry():
    async def echo(args):
        return LocalToolResult(f"echo {args.get('x')}")

    reg = LocalToolRegistry()
    reg.register(
        LocalTool(
            "echo",
            "Echo x.",
            {"properties": {"x": {"type": "string"}}, "required": ["x"]},
            echo,
        )
    )
    return reg


@pytest.mark.asyncio
async def test_executor_runs_local_tool_without_mcp():
    reg = _registry()
    executor = ToolExecutor(None, ToolManager(), local_tools=reg)
    calls = [{"id": "t1", "name": "echo", "input": {"x": "hi"}}]
    updates = [u async for u in executor.execute_tools(calls, caller_mode="Claude")]
    final = updates[-1]
    assert final["type"] == "final_tool_results"
    assert final["results"][0] == {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": "echo hi",
        "is_error": False,
    }
    assert any(u.get("status") == "completed" for u in updates[:-1])


@pytest.mark.asyncio
async def test_executor_unknown_tool_is_error_not_crash():
    executor = ToolExecutor(None, ToolManager(), local_tools=_registry())
    calls = [{"id": "t2", "name": "missing", "input": {}}]
    updates = [u async for u in executor.execute_tools(calls, caller_mode="OpenAI")]
    assert updates[-1]["results"][0]["role"] == "tool"
    assert any(u.get("status") == "error" for u in updates[:-1])


def test_agent_configure_turn_swaps_prompt_and_tools():
    agent = BasicMemoryAgent(llm=_NoLLM(), system="Base persona.", live2d_model=None)
    reg = _registry()
    tm = ToolManager(
        formatted_tools_openai=reg.formatted(["echo"], "OpenAI"),
        formatted_tools_claude=reg.formatted(["echo"], "Claude"),
    )
    executor = ToolExecutor(None, tm, local_tools=reg)

    agent.configure_turn("Base persona.\nMode: COOK", tm, executor)
    assert "Mode: COOK" in agent._system
    assert agent._use_mcpp is True
    assert agent._formatted_tools_claude[0]["name"] == "echo"

    agent.configure_turn("Base persona.", None, None)
    assert "Mode: COOK" not in agent._system
    assert agent._use_mcpp is False and agent._formatted_tools_openai == []
