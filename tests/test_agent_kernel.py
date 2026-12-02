from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch



from src.plugins.ai_chat.agent_loop import ask_deepseek_with_tools
from src.plugins.ai_chat.tool_policy import (
    TOOL_POLICIES,
    ToolPolicy,
    policy_for_tool,
)


def _tool(name: str, properties=None, required=None):
    return {
        "type": "function",
        "function": {
            "name": name,
            "parameters": {
                "type": "object",
                "properties": properties or {},
                "required": required or [],
                "additionalProperties": False,
            },
        },
    }


def _tool_response(name: str, arguments: dict[str, object], call_id: str):
    call = SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(
            name=name,
            arguments=json.dumps(arguments, ensure_ascii=False),
        ),
    )
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="", tool_calls=[call])
            )
        ]
    )


def _final(text: str = "完成。"):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=text, tool_calls=[])
            )
        ]
    )


class AgentKernelTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_timeout_returns_read_error_and_continues_turn(self) -> None:
        events = []

        async def blocked(*_):
            await asyncio.Event().wait()

        execute = AsyncMock(side_effect=blocked)
        async def sink(event):
            events.append(event)

        with patch.dict(TOOL_POLICIES, {"history": replace(policy_for_tool("history"), timeout_seconds=0.01)}), patch(
            "src.plugins.ai_chat.agent_loop._create_completion",
            new=AsyncMock(side_effect=[_tool_response("history", {}, "TEST_CALL"), _final()]),
        ) as model:
            answer = await ask_deepseek_with_tools(
                "TEST_QUERY", [_tool("history")], execute, system_prompt="TEST", event_sink=sink,
            )

        self.assertEqual(answer, "完成。")
        execute.assert_awaited_once_with("history", {})
        self.assertEqual(events[-1].state, "timed-out")
        self.assertIn("读取超时", model.await_args.kwargs["messages"][-1]["content"])
        self.assertIn("tools", model.await_args.kwargs)

    async def test_identical_reads_and_cancellations_replay_but_schedule_set_does_not(self) -> None:
        for name, count in (("history", 2), ("schedule_list", 2), ("schedule_cancel", 2), ("schedule_set", 1)):
            with self.subTest(name=name):
                execute = AsyncMock(return_value='{"ok":true}')
                with patch("src.plugins.ai_chat.agent_loop._create_completion", new=AsyncMock(side_effect=[
                    _tool_response(name, {}, "TEST_FIRST"),
                    _tool_response(name, {}, "TEST_SECOND"), _final(),
                ])):
                    answer = await ask_deepseek_with_tools("TEST_QUERY", [_tool(name)], execute, system_prompt="TEST")
                self.assertEqual(answer, "完成。")
                self.assertEqual(execute.await_count, count)

    async def test_unknown_model_tool_is_rejected_without_a_default_policy(self) -> None:
        execute = AsyncMock()
        events = []
        async def sink(event):
            events.append(event)
        with patch("src.plugins.ai_chat.agent_loop._create_completion", new=AsyncMock(side_effect=[
            _tool_response("TEST_UNKNOWN_TOOL", {}, "TEST_CALL"), _final(),
        ])):
            answer = await ask_deepseek_with_tools(
                "TEST_QUERY", [_tool("history")], execute, system_prompt="TEST", event_sink=sink,
            )
        self.assertEqual(answer, "完成。")
        execute.assert_not_awaited()
        self.assertEqual(events[0].kind, "tool_rejected")
        self.assertIn("未向本轮开放", events[0].result)

    async def test_duplicate_non_idempotent_call_is_stopped(self) -> None:
        execute = AsyncMock(return_value='{"ok":true}')
        events = []

        async def sink(event):
            events.append(event)

        with patch(
            "src.plugins.ai_chat.agent_loop._create_completion",
            new=AsyncMock(
                side_effect=[
                    _tool_response("say", {"text": "处理中"}, "call-1"),
                    _tool_response("say", {"text": "处理中"}, "call-2"),
                    _final(),
                ]
            ),
        ):
            await ask_deepseek_with_tools(
                "处理任务",
                [_tool("say", {"text": {"type": "string"}}, ["text"])],
                execute,
                system_prompt="TEST",
                event_sink=sink,
                max_tool_rounds=4,
            )

        execute.assert_awaited_once()
        rejected = [event for event in events if event.kind == "tool_rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertIn("重复", rejected[0].result)
        self.assertTrue(rejected[0].fingerprint)

    async def test_timeout_runs_compensation_and_records_duration(self) -> None:
        async def blocked(_name, _arguments):
            await asyncio.sleep(1)
            return '{"ok":true}'

        compensator = AsyncMock(return_value='{"ok":true,"action":"cancel"}')
        events = []

        async def sink(event):
            events.append(event)

        short_policy = ToolPolicy(
            risk="high",
            idempotency="non-idempotent",
            side_effects=("execute:code",),
            timeout_seconds=0.01,
            compensation="cancel-process",
            max_identical_calls=1,
        )
        command = {"sandbox_id": "s123abc", "command": "sleep 1"}
        batch = _tool_response("sandbox_exec", command, "call-exec")
        batch.choices[0].message.tool_calls.extend(_tool_response("sandbox_exec", command, "call-again").choices[0].message.tool_calls)
        execute = AsyncMock(side_effect=blocked)
        with patch.dict(TOOL_POLICIES, {"sandbox_exec": short_policy}), patch(
            "src.plugins.ai_chat.agent_loop._create_completion",
            new=AsyncMock(
                side_effect=[
                    batch,
                    _final("命令超时。"),
                ]
            ),
        ):
            answer = await ask_deepseek_with_tools(
                "运行命令",
                [
                    _tool(
                        "sandbox_exec",
                        {
                            "sandbox_id": {"type": "string"},
                            "command": {"type": "string"},
                        },
                        ["sandbox_id", "command"],
                    )
                ],
                execute,
                system_prompt="TEST",
                compensate_tool=compensator,
                event_sink=sink,
            )

        self.assertEqual(answer, "命令超时。")
        execute.assert_awaited_once()
        self.assertIn("outcome-unknown", [event.state for event in events])
        self.assertTrue(any(event.kind == 'tool_rejected' and '未知' in event.result for event in events))
        self.assertIn("compensated", [event.state for event in events])
        compensator.assert_awaited_once()

    async def test_background_tool_is_handed_to_durable_executor(self) -> None:
        execute = AsyncMock(return_value='{"ok":true}')
        handoff = AsyncMock(
            return_value='{"ok":true,"job_handle":"job#7"}'
        )
        events = []

        async def sink(event):
            events.append(event)

        with patch(
            "src.plugins.ai_chat.agent_loop._create_completion",
            new=AsyncMock(
                side_effect=[
                    _tool_response(
                        "sandbox_exec",
                        {
                            "sandbox_id": "s123abc",
                            "command": "build",
                            "background": True,
                        },
                        "call-bg",
                    ),
                    _final(),
                ]
            ),
        ):
            await ask_deepseek_with_tools(
                "后台构建",
                [
                    _tool(
                        "sandbox_exec",
                        {
                            "sandbox_id": {"type": "string"},
                            "command": {"type": "string"},
                            "background": {"type": "boolean"},
                        },
                        ["sandbox_id", "command"],
                    )
                ],
                execute,
                system_prompt="TEST",
                handoff_tool=handoff,
                event_sink=sink,
            )

        execute.assert_not_awaited()
        handoff.assert_awaited_once()
        self.assertIn("handed-off", [event.state for event in events])


if __name__ == "__main__":
    unittest.main()
