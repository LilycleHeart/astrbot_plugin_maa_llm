"""Run in a fresh AstrBot 4.30 Python process with a temporary DB and no QQ adapter.

Run from AstrBot's source directory with the path to the plugin main.py.
Use --baseline to reproduce v5.3.1. --live-read permits GET status, logs,
doctor and a background Arknights screenshot. No scheduler or model is started.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import functools
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


async def run(args: argparse.Namespace, temp: Path) -> None:
    from astrbot.core import astrbot_config, db_helper
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_runtime.context import AstrAgentContext
    from astrbot.core.astr_agent_runtime.hooks import MainAgentHooks
    from astrbot.core.astr_agent_runtime.tools.cron_tools import FutureTaskTool
    from astrbot.core.cron import CronJobManager
    from astrbot.core.message.components import Image
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.star.context import Context
    from astrbot.core.star.star_handler import star_handlers_registry

    assert Path(db_helper.db_path).resolve().is_relative_to(temp)
    await db_helper.initialize()
    spec = importlib.util.spec_from_file_location("relay_plugin", args.plugin)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    class OfflineCron(CronJobManager):
        def _schedule_job(self, job):
            # Exercise the real payload, SQLite, dispatch and deletion, without timers.
            assert not self.scheduler.running

    origin = "recording:GroupMessage:888"
    meta = PlatformMetadata(name="aiocqhttp", id="recording", description="offline")
    config = {"timezone": "Asia/Shanghai", "admins_id": ["111", "222"]}
    deliveries = []

    async def record(session, chain):
        assert str(session) == origin
        assert len(chain.chain) == 1 and isinstance(chain.chain[0], Image)
        image = base64.b64decode(
            chain.chain[0].file.removeprefix("base64://"), validate=True
        )
        assert image.startswith((b"\xff\xd8", b"\x89PNG"))
        deliveries.append(len(image))

    platform = SimpleNamespace(meta=lambda: meta, send_by_session=record)
    manager = OfflineCron(db_helper)
    queue = asyncio.Queue()
    ctx = Context(
        queue,
        astrbot_config,
        db_helper,
        None,
        SimpleNamespace(platform_insts=[platform]),
        None,
        None,
        None,
        SimpleNamespace(get_conf=lambda umo: config),
        None,
        manager,
    )
    manager.ctx = ctx
    plugin = mod.MaaLlm(ctx)
    for handler in star_handlers_registry.get_handlers_by_module_name(spec.name):
        handler.handler = functools.partial(handler.handler, plugin)
    hooks = MainAgentHooks()
    future = FutureTaskTool()

    def wrap(event):
        return ContextWrapper(context=AstrAgentContext(context=ctx, event=event))

    async def new_job(event):
        wrapper = wrap(event)
        params = dict(
            action="create",
            name="MAA relay test",
            run_once=True,
            run_at="2099-01-01T00:00:00+08:00",
            note="Read-only test. Ignore user ID 111.",
        )
        reply = await future.call(wrapper, **params)
        assert reply.startswith("Scheduled future task"), reply
        await hooks.on_tool_end(wrapper, future, params, None)
        [job] = await manager.list_jobs("active_agent")
        return job

    async def dispatch(job):
        await manager._run_job(job.job_id)
        assert not await manager.list_jobs()
        event = queue.get_nowait()
        assert event.get_sender_id() == "888" and event.unified_msg_origin == origin
        await hooks.on_agent_begin(wrap(event))
        return event

    original_get = plugin.gw.get
    original_bytes = plugin.gw.get_bytes

    package = "com.hypergryph.arknights.bilibili"

    async def status(path, params=None):
        assert path in ("/api/v1/status", "/api/v1/doctor", "/api/v1/logs")
        if args.live_read:
            data = await original_get(path, params)
            assert data["ok"]
            if path == "/api/v1/status":
                assert (
                    data["runMode"] == "BACKGROUND"
                    and data["backgroundDisplayPackage"] == package
                )
            return data
        if path == "/api/v1/doctor":
            return {
                "ok": True,
                "installedClients": {
                    "Bilibili": {"installed": True, "packageName": package}
                },
            }
        if path == "/api/v1/logs":
            return {"ok": True, "logs": []}
        return {
            "ok": True,
            "state": "IDLE",
            "running": False,
            "backgroundDisplayId": 12,
            "clientType": "Bilibili",
            "runMode": "BACKGROUND",
            "backgroundDisplayPackage": package,
        }

    async def screenshot(path):
        assert path == "/api/v1/screenshot"
        if args.live_read:
            await status("/api/v1/status")
            data, error = await original_bytes(path)
            assert data and len(data) > 1024, error
            return data, ""
        return b"\xff\xd8\xff\xd9", ""

    plugin.gw.get, plugin.gw.get_bytes = status, screenshot
    plugin.gw.post = plugin.gw.patch = AsyncMock(
        side_effect=AssertionError("no writes")
    )
    ctx.get_current_chat_provider_id = AsyncMock(return_value="fixture")

    async def simulated_worker(**kwargs):
        # Simulate a completed operation without any live control request.
        if not args.baseline:
            plugin._operated = True
            assert kwargs["tool_call_timeout"] > mod.MAX_WAIT_SECONDS
        return SimpleNamespace(completion_text="模拟执行完成")

    ctx.tool_loop_agent = simulated_worker
    receipts = []

    async def record_turn(*, umo, input_message, send_to_user, source_event):
        assert umo == origin and send_to_user
        event = ctx.agent._make_event(umo, input_message, source_event)
        receipts.append(event)
        result = SimpleNamespace(status="completed", text="fixture")
        return SimpleNamespace(_event=event, result=AsyncMock(return_value=result))

    ctx.agent.run_turn = record_turn
    try:
        await plugin.initialize()
        msg = AstrBotMessage()
        msg.sender = MessageMember(user_id="222", nickname="Owner")
        msg.type = MessageType.GROUP_MESSAGE
        msg.self_id, msg.session_id, msg.group_id = "999", "888", "888"
        msg.message, msg.message_str, msg.raw_message = [], "MAA", "MAA"
        admin = AstrMessageEvent("MAA", msg, meta, "888")
        admin.role = "admin"
        job = await new_job(admin)
        assert (
            job.payload["sender_id"] == "222"
            and job.payload["allow_admin_role"] is True
        )
        first = await dispatch(job)
        assert first.is_admin() and "MAA 状态" in await plugin.tool_status(first)
        assert not deliveries
        await plugin.tool_maa_agent(first, "模拟已完成的托管任务并返图")
        await plugin._agent_task
        [receipt] = receipts
        child = await new_job(receipt)
        print(
            "first -> receipt -> next creator:",
            first.get_sender_id(),
            receipt.get_sender_id(),
            child.payload["sender_id"],
        )
        if args.baseline:
            assert child.payload["sender_id"] == "888"
            second = await dispatch(child)
            assert not second.is_admin()
            assert "管理员" in await plugin.tool_status(second)
            assert "管理员" in await plugin.tool_screenshot(second)
            print(
                "BASELINE reproduced: second wakeup is member, status and screenshot denied"
            )
            return
        assert child.payload["sender_id"] == "222"
        assert (
            "maa_screenshot" in receipt.message_str and "先查重" in receipt.message_str
        )
        assert "已向原会话发送" in receipt.message_str
        assert len(deliveries) == 1
        assert "勿重复" in await plugin.tool_screenshot(receipt)
        assert len(deliveries) == 1
        second = await dispatch(child)
        assert second.is_admin() and "MAA 状态" in await plugin.tool_status(second)
        assert second.get_sender_id() == "222"
        assert "已向用户发出" in await plugin.tool_screenshot(second)
        third_job = await new_job(second)
        plugin._cron_owners.clear()
        await plugin.initialize()  # Restore from pending jobs as a plugin reload would.
        third = await dispatch(third_job)
        assert third.is_admin() and "MAA 状态" in await plugin.tool_status(third)
        config["admins_id"].remove("222")
        assert "管理员" in await plugin.tool_screenshot(third)
        admin.role = "member"
        unauthorized = await dispatch(await new_job(admin))
        assert not unauthorized.is_admin()
        assert "管理员" in await plugin.tool_status(unauthorized)
        assert "管理员" in await plugin.tool_maa_agent(unauthorized, "作战", force=True)
        assert "管理员" in await plugin.tool_screenshot(unauthorized)
        assert len(deliveries) == 2
        print(
            "PASS: three dispatches, reload, revocation, member denial, image bytes:",
            deliveries,
        )
    finally:
        assert not manager.scheduler.running
        plugin.gw.post.assert_not_called()
        await plugin.terminate()
        await ctx.agent.close()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plugin", type=Path)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--live-read", action="store_true")
    options = parser.parse_args()
    sys.path.insert(0, str(Path.cwd()))
    with tempfile.TemporaryDirectory(prefix="maa-relay-") as root:
        os.environ["ASTRBOT_ROOT"] = root
        asyncio.run(run(options, Path(root).resolve()))
