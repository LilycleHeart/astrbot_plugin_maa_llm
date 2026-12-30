"""Offline coverage for the MAA worker's round limit and touch observations."""

import asyncio
import json
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

if __package__:
    from .test_v5_plugin import FakeGateway, PLUGIN_PATH, ScheduledEvent, plugin_mod
else:
    from test_v5_plugin import FakeGateway, PLUGIN_PATH, ScheduledEvent, plugin_mod


class WorkerStepTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = {}
        self.ctx = SimpleNamespace(
            get_current_chat_provider_id=AsyncMock(return_value="fixture"),
            tool_loop_agent=AsyncMock(return_value=SimpleNamespace(completion_text="已核实")),
            llm_generate=AsyncMock(
                return_value=SimpleNamespace(completion_text="已打开周常页，按钮在 (77,90)")
            ),
            send_message=AsyncMock(),
        )
        self.event = ScheduledEvent()
        self.event.source = None
        self.event.event_kind = "message"
        with patch.object(plugin_mod, "MeowGatewayClient", return_value=FakeGateway()):
            self.plugin = plugin_mod.MaaLlm(self.ctx, config=self.cfg)
        self.gw = self.plugin.gw
        tools = self.plugin._build_subagent_toolset(self.event.unified_msg_origin, "fixture")
        self.tools = {tool.name: tool for tool in tools.tools}
        self.touch = self.tools["touch"].handler
        self.see = self.tools["see_screen"].handler

    async def test_default_and_live_setting_are_isolated_and_bounded(self):
        schema = json.loads(PLUGIN_PATH.with_name("_conf_schema.json").read_text(encoding="utf-8"))
        setting = schema["agent_max_steps"]
        self.assertEqual(setting["default"], 96)
        self.assertEqual(setting["slider"]["min"], plugin_mod.MIN_AGENT_STEPS)
        self.assertEqual(setting["slider"]["max"], plugin_mod.MAX_AGENT_STEPS)
        for value, expected in (("default", 96), (48, 48), ("112", 112), (0, 16), (999, 192), ("bad", 96)):
            with self.subTest(value=value):
                if value != "default":
                    self.cfg["agent_max_steps"] = value
                await self.plugin._run_worker(self.event, "test", False)
                call = self.ctx.tool_loop_agent.await_args.kwargs
                self.assertEqual(call["max_steps"], expected)
                self.assertEqual(call["tool_call_timeout"], plugin_mod.TOOL_TIMEOUT_SECONDS)

    async def test_touch_observes_in_one_call_and_is_silent(self):
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as delay:
            result = await self.touch(self.event, x=20, y=10, question="周常按钮在哪里？")
        delay.assert_awaited_once_with(1.5)
        self.assertEqual([item.type for item in result.content], ["text"])
        self.assertIn("周常页", result.content[0].text)
        self.assertIn("周常按钮在哪里", self.ctx.llm_generate.await_args.kwargs["prompt"])
        self.assertEqual([c[0] for c in self.gw.calls], ["POST", "GET_BYTES"])
        self.assertEqual(len(self.plugin._agent_steps), 1)
        self.assertIn("question", self.tools["touch"].parameters["properties"])
        self.assertIn("observe", self.tools["touch"].parameters["properties"])
        self.assertGreaterEqual(self.tools["touch"].execution_timeout, 90)
        self.ctx.send_message.assert_not_awaited()
        original = await self.see(self.event)
        self.assertEqual([item.type for item in original.content], ["text", "image"])

    async def test_status_counts_one_round_per_tool_request_not_per_tool(self):
        async def simulate(**kwargs):
            hooks = kwargs["agent_hooks"]
            context = SimpleNamespace(messages=[object()])
            await hooks.on_tool_start(context, self.tools["meow"], {"command": "status"})
            await hooks.on_tool_start(context, self.tools["see_screen"], {})
            self.assertIn("已用工具轮数 1，本次上限 96", await self.plugin.tool_status(self.event))
            context.messages.append(object())
            await hooks.on_tool_start(context, self.tools["touch"], {})
            self.assertIn("已用工具轮数 2，本次上限 96", await self.plugin.tool_status(self.event))
            return SimpleNamespace(completion_text="核实完毕")

        self.ctx.tool_loop_agent.side_effect = simulate
        await self.plugin._run_worker(self.event, "test", False)
        self.assertNotIn("已用工具轮数", await self.plugin.tool_status(self.event))
        self.ctx.send_message.assert_not_awaited()

    async def test_single_step_fallback_preserves_successful_input(self):
        self.ctx.llm_generate.side_effect = asyncio.TimeoutError
        result = await self.touch(self.event, action="key", key="BACK", wait_sec=0, question="到了哪里？")
        self.assertEqual([item.type for item in result.content], ["text", "image"])
        self.assertIn("已提交一次", result.content[0].text)
        self.gw.get_bytes = AsyncMock(return_value=(None, "断开"))
        result = await self.touch(self.event, action="tap", x=10, y=33, wait_sec=0, question="领奖结果")
        self.assertIn("不要重复点击", result.content[0].text)
        self.assertEqual(sum(c[0] == "POST" for c in self.gw.calls), 2)
        self.ctx.send_message.assert_not_awaited()

    async def test_no_vision_on_rejected_or_explicitly_unobserved_input(self):
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            result = await self.touch(self.event, x=90, y=76, observe=False)
            self.assertTrue(json.loads(result)["ok"])
            self.gw.post = AsyncMock(return_value={"ok": False, "error": "disconnected"})
            result = await self.touch(self.event, x=90, y=76)
            self.assertFalse(json.loads(result)["ok"])
        self.assertFalse(any(c[0] == "GET_BYTES" for c in self.gw.calls))
        self.ctx.llm_generate.assert_not_awaited()

    async def test_input_timeout_does_not_resubmit(self):
        self.gw.post = AsyncMock(side_effect=asyncio.TimeoutError)
        result = json.loads(await self.touch(self.event, x=111, y=50))
        self.assertFalse(result["ok"])
        self.assertIn("先用 see_screen 核实", result["error"])
        self.gw.post.assert_awaited_once()

    async def test_same_screen_blocks_fourth_tap_but_a_new_screen_can_progress(self):
        from PIL import Image

        def frame(level):
            buffer = BytesIO()
            Image.new("L", (128, 72), level).save(buffer, "JPEG")
            return buffer.getvalue(), ""

        self.gw.get_bytes = AsyncMock(return_value=frame(40))
        for _ in range(3):
            await self.touch(self.event, x=101, y=200, question="界面变化？", wait_sec=0)
            await self.see(self.event)
        blocked = await self.touch(self.event, x=101, y=200, wait_sec=0)
        self.assertTrue(json.loads(blocked)["blocked"])
        self.assertEqual(len(self.gw.calls), 3)
        self.gw.get_bytes.return_value = frame(230)
        await self.see(self.event)
        self.assertTrue(json.loads(await self.touch(self.event, x=101, y=200, wait_sec=0))["ok"])
        self.assertEqual(len(self.gw.calls), 4)

    async def test_budget_exhaustion_reports_unfinished_work_without_replay(self):
        async def capped(**kwargs):
            await kwargs["agent_hooks"].on_agent_done(SimpleNamespace(run_end_reason="max_steps"), None)
            return SimpleNamespace(completion_text="已领日常，周常尚未核实")

        self.ctx.tool_loop_agent.side_effect = capped
        self.plugin._handoff_to_main_llm = AsyncMock()
        await self.plugin._run_autonomous_agent(self.event, "领取日常和周常", False)
        self.ctx.tool_loop_agent.assert_awaited_once()
        self.plugin._handoff_to_main_llm.assert_awaited_once()
        args = self.plugin._handoff_to_main_llm.await_args.kwargs
        self.assertTrue(args["is_error"])
        self.assertIn("96 轮上限", args["internal_result"])
        self.assertIn("周常尚未核实", args["internal_result"])
        self.assertEqual(self.gw.calls, [])
        self.ctx.tool_loop_agent.side_effect = None
        await self.plugin._run_autonomous_agent(self.event, "新任务", False)
        self.assertFalse(self.plugin._handoff_to_main_llm.await_args.kwargs["is_error"])
        self.assertIsNone(self.plugin._exhausted_steps)

    async def test_forced_summary_waits_for_pending_chain_without_losing_remaining_items(self):
        async def capped(**kwargs):
            self.plugin._pending_log_id = 42
            await kwargs["agent_hooks"].on_agent_done(SimpleNamespace(run_end_reason="max_steps"), None)
            return SimpleNamespace(completion_text="仓库已检查，周常尚未核实")

        self.ctx.tool_loop_agent.side_effect = capped
        self.plugin._wait_for_completion = AsyncMock(return_value={"ok": True, "summary": "已结算"})
        self.plugin._handoff_to_main_llm = AsyncMock()
        await self.plugin._run_autonomous_agent(self.event, "多个目标", False)
        self.plugin._wait_for_completion.assert_awaited_once_with(42, attached=True)
        args = self.plugin._handoff_to_main_llm.await_args.kwargs
        self.assertTrue(args["is_error"])
        self.assertIn("周常尚未核实", args["internal_result"])
        self.assertIn("已结算", args["internal_result"])
