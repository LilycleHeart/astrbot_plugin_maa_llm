"""Offline regression tests for long MAA jobs, status, and end-of-job delivery."""

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

if __package__:
    from .test_v5_plugin import FakeGateway, ScheduledEvent, plugin_mod
else:
    from test_v5_plugin import FakeGateway, ScheduledEvent, plugin_mod


def row(number, text, kind="NORMAL"):
    return {"id": number, "kind": kind, "level": "INFO", "content": text}


START = row(11, "已开始行动 1~10 (60)  理智: 210/210")
DROP = row(12, "1-7 掉落统计:\n固源岩 : 13 (+13)\n龙门币 : 720 (+720)\n当前次数 : 10")
SUMMARY = row(13, "任务已全部完成！\n理智: 150/210", "SUMMARY")


class TimedGateway(FakeGateway):
    def __init__(self):
        super().__init__()
        self.elapsed = 0
        self.finish_at = 90 * 60
        self.rows = [START, DROP, SUMMARY]
        self.package = "com.hypergryph.arknights.bilibili"
        self.offline = False
        self.frozen = False

    async def get(self, path, params=None):
        self.calls.append(("GET", path, params or {}))
        if path == "/api/v1/doctor":
            return {
                "ok": True,
                "installedClients": {
                    "Bilibili": {"packageName": "com.hypergryph.arknights.bilibili", "installed": True}
                },
            }
        if path == "/api/v1/status":
            if self.offline:
                return {"ok": False}
            running = self.elapsed < self.finish_at
            current = 1 if self.frozen else 1 + int(self.elapsed / 96)
            logs = [row(10 + current, f"已开始行动 {current} (6)  理智: 186/210")] if running else self.rows
            return {
                "ok": True,
                "running": running,
                "state": "RUNNING" if running else "IDLE",
                "tasks": [{"taskChain": "Fight", "status": "IN_PROGRESS"}] if running else [],
                "recentLogs": logs,
                "runMode": "BACKGROUND",
                "clientType": "Bilibili",
                "backgroundDisplayPackage": self.package,
                "backgroundDisplayId": 12,
            }
        if path == "/api/v1/logs":
            return {"ok": True, "lastId": 10, "logs": self.rows}
        return {"ok": True}

    async def sleep(self, seconds):
        self.elapsed += seconds


class LongTaskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.gw = TimedGateway()
        self.context = SimpleNamespace(
            get_config=lambda umo: {"admins_id": ["222"]},
            send_message=AsyncMock(return_value=True),
        )
        with patch.object(plugin_mod, "MeowGatewayClient", return_value=self.gw):
            self.plugin = plugin_mod.MaaLlm(self.context)
        self.event = ScheduledEvent()
        self.plugin._cron_owners[(self.event.unified_msg_origin, self.event.source_id)] = "222"
        for mock in (
            patch.object(
                plugin_mod, "time", SimpleNamespace(monotonic=lambda: self.gw.elapsed, strftime=time.strftime)
            ),
            patch.object(plugin_mod.asyncio, "sleep", self.gw.sleep),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_single_and_multi_action_progress_uses_confirmed_drops(self):
        logs = [
            row(1, "已开始行动 26 (6)  理智: 43/210"),
            row(2, "1-7 掉落统计:\n固源岩 : 33 (+1)\n龙门币 : 1872 (+72)"),
            row(3, "已开始行动 27 (6)  理智: 37/210"),
        ]
        text = plugin_mod._fight_summary(logs, True)
        self.assertIn("已结算 26 次", text)
        self.assertIn("第 27 次进行中", text)
        self.assertIn("固源岩×33", text)
        self.assertIn("开战前理智 37/210", text)
        self.assertNotIn("已结算 27", text)
        text = plugin_mod._fight_summary([START, DROP, row(13, "已开始行动 11~20 (60)  理智: 150/210")], True)
        self.assertIn("已结算 10 次", text)
        self.assertIn("第 11~20 次进行中", text)
        self.assertNotIn("当前次数×", text)
        text = plugin_mod._fight_summary([START, DROP, row(13, "已使用理智药 (+1, 累计: 1)"), SUMMARY], False)
        self.assertIn("已使用理智药", text)
        self.assertIn("结算理智 150/210", text)
        self.assertNotIn("开战前理智", text)

    async def test_long_healthy_run_outlives_both_old_deadlines(self):
        result = await self.plugin._exec_meow_cli("run fight --stage 1-7 --times 10", wait=True)
        self.assertTrue(result["ok"])
        self.assertGreater(result["elapsedSec"], 2100)
        self.assertIsNone(self.plugin._pending_log_id)
        self.assertIn("已结算 10 次", result["progress"])
        posts = [call for call in self.gw.calls if call[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertFalse(posts[0][2]["force"])
        tool = self.plugin._build_subagent_toolset("test", "").tools[0]
        self.assertGreater(tool.execution_timeout, plugin_mod.MAX_WAIT_SECONDS)
        self.context.send_message.assert_not_awaited()

    async def test_explicit_timeout_reattaches_and_cannot_replay(self):
        await self.plugin._exec_meow_cli("run fight --stage 1-7 --medicine 1", wait=False)
        timed = await self.plugin._exec_meow_cli("wait --timeout 8")
        self.assertTrue(timed["timedOut"] and timed["inProgress"])
        self.assertFalse(timed["stalled"])
        self.assertEqual(self.gw.elapsed, 8)
        self.assertEqual(self.plugin._pending_log_id, 10)
        blocked = await self.plugin._exec_meow_cli("run fight --stage 1-7 --medicine 1")
        self.assertTrue(blocked["inProgress"])
        self.gw.finish_at = 2700
        retry = await self.plugin._exec_meow_cli("wait --timeout 3600")
        self.assertTrue(retry["ok"])
        self.assertIn(("GET", "/api/v1/logs", {"sinceId": 10}), self.gw.calls)
        self.assertEqual(sum(call[0] == "POST" for call in self.gw.calls), 1)

    async def test_wait_aliases_block_and_reject_invalid_values(self):
        for command in ("status --wait-idle --timeout 4", "logs --tail 3 --follow --timeout 4"):
            self.assertTrue((await self.plugin._exec_meow_cli(command))["inProgress"])
        for command in (
            "wait --timeout -1",
            "wait --timeout 0",
            "wait --timeout xyz",
            "wait --timeout 9999999",
        ):
            self.assertFalse((await self.plugin._exec_meow_cli(command))["ok"])
        self.assertEqual(self.gw.elapsed, 8)
        self.assertFalse(any(call[0] == "POST" for call in self.gw.calls))

    async def test_lost_connection_and_long_in_battle_silence_do_not_stop_the_game(self):
        self.gw.offline = True
        result = await self.plugin._wait_for_completion(10, stall_sec=12)
        self.assertFalse(result["ok"] or result["stalled"])
        self.assertEqual(result["finalState"], "UNKNOWN")
        self.gw.offline = False
        self.gw.frozen = True
        self.gw.finish_at = 900
        result = await self.plugin._wait_for_completion(10)
        self.assertTrue(result["ok"])
        self.assertFalse(any(call[0] == "POST" for call in self.gw.calls))

    async def test_real_stall_still_stops_only_the_plugin_job(self):
        self.gw.frozen = True
        self.plugin._pending_log_id = 10
        result = await self.plugin._wait_for_completion(10, timeout_sec=2400)
        self.assertTrue(result["stalled"])
        self.assertFalse(result["ok"])
        self.assertEqual([c[1] for c in self.gw.calls if c[0] == "POST"], ["/api/v1/stop"])
        another = await self.plugin._wait_for_completion(0, timeout_sec=2400, attached=True)
        self.assertTrue(another["stalled"])
        self.assertIn("未停止", another["hint"])
        self.assertEqual([c[1] for c in self.gw.calls if c[0] == "POST"], ["/api/v1/stop"])

    async def test_provider_failure_after_submit_still_waits_and_sends_one_image(self):
        async def worker(*args):
            await self.plugin._exec_meow_cli("run fight --stage 1-7", wait=False)
            raise RuntimeError("502")

        self.gw.finish_at = 3000
        self.plugin._run_worker = worker
        self.plugin._handoff_to_main_llm = AsyncMock()
        await self.plugin._run_autonomous_agent(self.event, "刷 1-7", False)
        self.assertGreaterEqual(self.gw.elapsed, self.gw.finish_at)
        self.context.send_message.assert_awaited_once()
        self.assertEqual(self.context.send_message.await_args.args[0], self.event.unified_msg_origin)
        self.plugin._handoff_to_main_llm.assert_awaited_once()
        receipt = self.plugin._handoff_to_main_llm.await_args.kwargs
        self.assertIn("固源岩×13", receipt["internal_result"])
        self.assertIn("已向原会话", receipt["screenshot_result"])
        self.assertEqual(sum(c[0] == "POST" for c in self.gw.calls), 1)

    async def test_long_job_image_follows_settlement_and_precedes_final_text(self):
        timeline = []

        async def worker(*args):
            result = await self.plugin._exec_meow_cli("run fight --stage 1-7 --times 10", wait=True)
            self.assertTrue(result["ok"])
            timeline.append("settled")
            return "已完成作战"

        async def send(umo, chain):
            self.assertEqual(umo, self.event.unified_msg_origin)
            self.assertEqual([kind for kind, _ in chain.comps], ["image"])
            timeline.append("image")
            return True

        async def receipt(*args, **kwargs):
            self.assertIn("已向原会话", kwargs["screenshot_result"])
            timeline.append("receipt")

        self.context.send_message = send
        self.plugin._run_worker = worker
        self.plugin._handoff_to_main_llm = receipt
        await self.plugin._run_autonomous_agent(self.event, "刷完后返图", False)
        self.assertEqual(timeline, ["settled", "image", "receipt"])

    async def test_opt_out_and_read_only_missions_do_not_send_screens(self):
        self.gw.finish_at = 0
        self.plugin._handoff_to_main_llm = AsyncMock()
        self.plugin._run_worker = AsyncMock(return_value="只读自检正常")
        await self.plugin._run_autonomous_agent(self.event, "只查状态", False)

        async def action(*args):
            self.plugin._operated = True
            return "已完成"

        self.plugin._run_worker = action
        await self.plugin._run_autonomous_agent(self.event, "刷完不用返图", False)
        self.context.send_message.assert_not_awaited()
        self.assertEqual(self.plugin._handoff_to_main_llm.await_count, 2)

    async def test_changed_display_between_capture_and_send_is_rejected(self):
        self.gw.finish_at = 0

        async def capture(path):
            self.gw.package = "unrelated.app"
            return b"\xff\xd8\xff\xd9", ""

        self.gw.get_bytes = capture
        self.assertIn("未返图", await self.plugin._send_final_screen(self.event))
        self.context.send_message.assert_not_awaited()

    async def test_replaced_task_is_not_stopped_or_photographed(self):
        original = self.gw.get

        async def replaced(path, params=None):
            data = await original(path, params)
            if path == "/api/v1/status":
                data["tasks"][0]["nodeId"] = "first" if self.gw.elapsed <= 4 else "other"
            return data

        self.gw.get = replaced
        result = await self.plugin._exec_meow_cli("run fight --stage 1-7 --times 10", wait=True)
        self.assertEqual(result["finalState"], "REPLACED")
        self.assertFalse(self.plugin._operated)
        self.assertIsNone(self.plugin._pending_log_id)
        self.assertEqual([c[1] for c in self.gw.calls if c[0] == "POST"], ["/api/v1/run"])

    async def test_stale_navigation_diagnostics_cannot_abort_a_confirmed_battle(self):
        original = self.gw.get

        async def stale_diag(path, params=None):
            if path == "/api/v1/ext/asst_diag":
                return {"ok": True, "stageSwipeCount": 4}
            return await original(path, params)

        self.gw.get = stale_diag
        self.gw.finish_at = 240
        result = await self.plugin._exec_meow_cli("run fight --stage 1-7 --times 10", wait=True)
        self.assertTrue(result["ok"])
        self.assertEqual([c[1] for c in self.gw.calls if c[0] == "POST"], ["/api/v1/run"])

    async def test_query_during_run_never_starts_replaces_or_sends_an_image(self):
        self.plugin._agent_task = asyncio.current_task()
        self.plugin._handoff_to_main_llm = AsyncMock()
        self.event.stop_event = lambda: None
        await self.plugin.cmd_status(self.event)
        self.assertIn("进行中", self.plugin._handoff_to_main_llm.await_args.kwargs["internal_result"])
        self.assertIn("进行中", await self.plugin.tool_screenshot(self.event))
        self.assertTrue(all(c[0] == "GET" for c in self.gw.calls))
        self.context.send_message.assert_not_awaited()

    async def test_no_automatic_image_for_unverified_screens_or_replayed_receipt(self):
        self.assertIn("未返图", await self.plugin._send_final_screen(self.event))
        self.gw.finish_at = 0
        self.gw.package = "unrelated.app"
        self.assertIn("未返图", await self.plugin._send_final_screen(self.event))
        self.event.source = "plugin"
        self.event.message_str = plugin_mod.RECEIPT_HEADER + "\n只读查询"
        self.assertIn("重复", await self.plugin.tool_screenshot(self.event))
        self.assertIn("不能重复", await self.plugin.tool_maa_agent(self.event, "刷 1-7", force=True))
        self.assertIn("不能停止", await self.plugin.tool_stop(self.event))
        self.assertTrue(all(c[0] == "GET" for c in self.gw.calls))
        self.context.send_message.assert_not_awaited()

    async def test_failed_cron_after_status_visible_only_to_owner_no_automatic_replay(self):
        self.gw.finish_at = 0
        await self.plugin.tool_status(self.event)
        failure = SimpleNamespace(run_end_reason="error", run_error="502 secret-data")
        await self.plugin.record_failed_dispatch(self.event, failure, None)
        owner = ScheduledEvent()
        admin = ScheduledEvent(job_id="another")
        self.context.get_config = lambda umo: {"admins_id": ["222", "111"]}
        self.plugin._cron_owners[(admin.unified_msg_origin, admin.source_id)] = "111"
        text = await self.plugin.tool_status(owner)
        self.assertIn("502", text)
        self.assertNotIn("secret-data", text)
        self.assertNotIn("502", await self.plugin.tool_status(admin))
        self.context.send_message.assert_not_awaited()
        self.assertFalse(any(c[0] == "POST" for c in self.gw.calls))
        with patch.object(self.plugin, "_run_autonomous_agent", new_callable=AsyncMock):
            await self.plugin.tool_maa_agent(owner, "新任务")
            await self.plugin._agent_task
            await self.plugin.record_failed_dispatch(owner, failure, None)
            self.assertNotIn("502", await self.plugin.tool_status(owner))
