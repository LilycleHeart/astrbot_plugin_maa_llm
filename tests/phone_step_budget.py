"""Exercise the installed AstrBot runner against a scripted provider and a fake phone.

Run from the AstrBot source directory. Pass the plugin directory as the first
argument. Use --baseline only with the original v5.4.0 plugin.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


async def verify(root: Path, source: Path, baseline: bool) -> None:
    from PIL import Image as PillowImage

    from astrbot.core import astrbot_config, db_helper
    from astrbot.core.cron import CronJobManager
    from astrbot.core.message.components import Image, Plain
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, Group, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.provider.entities import LLMResponse, ProviderMeta, TokenUsage
    from astrbot.core.provider.provider import Provider
    from astrbot.core.provider.register import llm_tools
    from astrbot.core.star.context import Context
    from astrbot.core.star.star_manager import PluginManager

    logging.disable(logging.INFO)
    assert Path(db_helper.db_path).resolve().is_relative_to(root)
    await db_helper.initialize()
    name = "astrbot_plugin_maa_llm"
    dst = root / "data" / "plugins" / name
    dst.mkdir(parents=True, exist_ok=True)
    for file in ("main.py", "metadata.yaml", "_conf_schema.json"):
        if (source / file).is_file():
            shutil.copy2(source / file, dst / file)

    class Fixture(Provider):
        def __init__(self):
            super().__init__({"id": "fixture", "type": "fixture", "model": "fixture"}, {})
            self.set_model("fixture")
            self.decisions = self.reads = self.forced = 0

        def meta(self):
            return ProviderMeta("fixture", "fixture", "fixture")

        def get_current_key(self):
            return ""

        def set_key(self, key):
            pass

        async def get_models(self):
            return ["fixture"]

        async def text_chat(self, **kwargs):
            fields = {"role": "assistant", "usage": TokenUsage(input_other=10, output=5)}
            if kwargs.get("image_urls"):
                self.reads += 1
                assert "read-after-action" in kwargs["prompt"]
                return LLMResponse(**fields, completion_text=f"observed-screen-{self.reads}!")
            self.decisions += 1
            if not kwargs.get("func_tool"):
                self.forced += 1
                return LLMResponse(**fields, completion_text="仍有事项未核实")
            # Ask for a separate observation only if the previous input did not
            # supply one to the runner. This reproduces the real tap/read loop.
            observed = not calls or f"observed-screen-{len(calls)}!" in str(kwargs.get("contexts"))
            if not observed:
                name = "see_screen"
                args = {"question": "read-after-action"}
            elif len(calls) == self.target:
                return LLMResponse(**fields, completion_text=f"已核实 {len(calls)} 项")
            else:
                name = "touch"
                args = {"action": "tap", "x": 11 + len(calls), "y": 20, "wait_sec": 0}
                if "question" in kwargs["func_tool"].get_tool(name).parameters["properties"]:
                    args["question"] = "read-after-action"
            return LLMResponse(
                **fields,
                completion_text="",
                tools_call_name=[name],
                tools_call_args=[args],
                tools_call_ids=[f"fixture-{self.decisions}"],
            )

    model = Fixture()
    config = {"admins_id": ["222"], "plugin_set": ["*"]}
    manager = SimpleNamespace(get_provider_by_id=AsyncMock(return_value=model), llm_tools=llm_tools)
    cron = CronJobManager(db_helper)
    ctx = Context(
        asyncio.Queue(),
        astrbot_config,
        db_helper,
        manager,
        SimpleNamespace(platform_insts=[]),
        None,
        None,
        None,
        SimpleNamespace(get_conf=lambda umo: config),
        None,
        cron,
    )
    ctx.get_current_chat_provider_id = AsyncMock(return_value="fixture")
    loader = PluginManager(ctx, astrbot_config)
    ok, error = await loader.reload(name, load_if_missing=True)
    assert ok, error
    meta = ctx.get_registered_star(name)
    plugin = meta.star_cls
    await plugin.gw.aclose()
    calls = []
    timeline = []
    image = BytesIO()
    PillowImage.new("RGB", (128, 72), "white").save(image, format="JPEG")

    async def fake_input(path, body):
        assert path == "/api/v1/ext/input" and body["action"] == "tap"
        if not baseline:
            assert plugin._worker_hooks.tool_rounds == model.decisions
        calls.append(body["x"])
        return {"ok": True}

    async def fake_get(path):
        if path == "/api/v1/doctor":
            return {"ok": True, "installedClients": {"Bilibili": {"installed": True, "packageName": "fixture"}}}
        assert path == "/api/v1/status"
        return {
            "ok": True,
            "state": "IDLE",
            "running": False,
            "runMode": "BACKGROUND",
            "backgroundDisplayPackage": "fixture",
            "backgroundDisplayId": 12,
            "clientType": "Bilibili",
        }

    async def fake_screen(path):
        assert path == "/api/v1/screenshot"
        return image.getvalue(), ""

    plugin.gw = SimpleNamespace(get=fake_get, post=fake_input, get_bytes=fake_screen, aclose=AsyncMock())
    origin = "offline:GroupMessage:888"

    async def record_image(umo, chain):
        assert umo == origin and len(chain.chain) == 1 and isinstance(chain.chain[0], Image)
        timeline.append(("image", len(calls)))
        return True

    async def record_summary(**kwargs):
        assert kwargs["umo"] == origin and kwargs["send_to_user"]
        timeline.append(("summary", len(calls), kwargs["input_message"][0].text))
        return SimpleNamespace(
            _event=None, result=AsyncMock(return_value=SimpleNamespace(status="completed", text="ok"))
        )

    ctx.send_message = record_image
    ctx.agent.run_turn = record_summary
    platform = PlatformMetadata(name="aiocqhttp", id="offline", description="recording")
    msg = AstrBotMessage()
    msg.sender = MessageMember(user_id="222", nickname="owner")
    msg.type = MessageType.GROUP_MESSAGE
    msg.self_id, msg.session_id, msg.group, msg.message_id = "999", "888", Group(group_id="888"), "test"
    msg.message_str = msg.raw_message = "test"
    msg.message = [Plain("test")]
    event = AstrMessageEvent("test", msg, platform, "888")
    event.role = "admin"
    try:
        if not baseline:
            assert meta.config["agent_max_steps"] == 96
            assert (root / "data" / "config" / f"{name}_config.json").is_file()
        cases = (
            [(40, 14, 28, True)] if baseline else [(14, 14, 14, False), (40, 40, 40, False), (40, 16, 16, True)]
        )
        for target, expected, rounds, forced in cases:
            if forced and not baseline:
                meta.config["agent_max_steps"] = rounds
            model.target = target
            calls.clear()
            timeline.clear()
            model.decisions = model.reads = model.forced = 0
            await plugin.tool_maa_agent(event, f"完成 {target} 项测试操作并逐一核实结果")
            await plugin._agent_task
            print(
                "version",
                meta.version,
                "actions",
                len(calls),
                "observations",
                model.reads,
                "decisions",
                model.decisions,
                "forced",
                model.forced,
                "delivery",
                [item[:2] for item in timeline],
            )
            assert calls == list(range(11, 11 + expected))
            assert model.reads == expected
            assert model.decisions == rounds + 1 and model.forced == int(forced)
            assert [part[:2] for part in timeline] == [("image", expected), ("summary", expected)]
            if not baseline:
                assert ("轮上限" in timeline[-1][-1]) == forced
                assert ("仍有事项未核实" if forced else f"已核实 {expected} 项") in timeline[-1][-1]
                assert ("future_task" not in timeline[-1][-1]) == forced
        assert not cron.scheduler.running and not await cron.list_jobs()
        print("PASS: native tool loop, simulated actions and observations, no external delivery")
    finally:
        await plugin.terminate()
        await ctx.agent.close()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plugin", type=Path)
    parser.add_argument("--baseline", action="store_true")
    options = parser.parse_args()
    source = options.plugin.resolve()
    with tempfile.TemporaryDirectory(prefix="maa-steps-") as tmp:
        root = Path(tmp).resolve()
        tempfile.tempdir = str(root)
        sys.path[:0] = [str(root), str(Path.cwd())]
        os.environ["ASTRBOT_ROOT"] = str(root)
        os.chdir(root)
        asyncio.run(asyncio.wait_for(verify(root, source, options.baseline), timeout=90))
