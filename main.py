"""MAA 自主操控插件（v5.5.0 — CLI-First 自主 MAA Sub-Agent + 纯主 LLM 精简汇总）

核心架构：
  1. 对主 Agent（小赤羽）暴露极简高层委派工具 `maa_agent(goal)`（加 `maa_status` / `maa_stop` / `maa_screenshot`）。
  2. 后台拉起独立自主子代理（AstrBot 原生 `context.tool_loop_agent`），手握 6 把静默工具：
     - `meow(command, wait=False)`、`copilot_match`、`see_screen`、`nav_template`、`touch`、`asst_diag`。
  3. 严格静默输出原则：
     - 插件自身与后台子代理一律不向聊天直接发送任何文本、进度或原始日志；
     - 实际操作结束后，插件向原会话发送一次已核验的游戏截图。文字结果交给主会话 LLM 总结。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any
from urllib.parse import quote
from weakref import WeakKeyDictionary

import httpx
import mcp.types as mcp_types

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image as CompImage
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.message.message_event_result import MessageChain

BRIDGE = os.environ.get("MAA_BRIDGE", "http://127.0.0.1:39001").rstrip("/")
DEFAULT_CLIENT = os.environ.get("MAA_CLIENT", "Bilibili")
DEFAULT_AGENT_MAX_STEPS = 96
MIN_AGENT_STEPS = 16
MAX_AGENT_STEPS = 192
WAIT_SECONDS = 4 * 60 * 60
MAX_WAIT_SECONDS = 6 * 60 * 60
# AstrBot applies a separate deadline to the entire tool, including gateway calls.
TOOL_TIMEOUT_SECONDS = MAX_WAIT_SECONDS + 15 * 60
RECEIPT_HEADER = "[后台 MAA 任务回执（系统内部消息）]"


class _WorkerHooks(BaseAgentRunHooks):
    """Track tool rounds and the native exit reason without parsing model replies."""

    def __init__(self, limit: int):
        self.limit = limit
        self.tool_rounds = 0
        self.end_reason: str | None = None
        self._last_request = None

    async def on_tool_start(self, run_context, tool, tool_args) -> None:
        # Several tools can belong to one assistant message. Count it once.
        messages = getattr(run_context, "messages", None)
        if messages and messages[-1] is not self._last_request:
            self._last_request = messages[-1]
            self.tool_rounds += 1

    async def on_agent_done(self, run_context, llm_response) -> None:
        self.end_reason = getattr(run_context, "run_end_reason", None)


def _is_receipt(event: AstrMessageEvent) -> bool:
    """Identify synthetic summary turns, including status requests."""
    return getattr(event, "source", None) == "plugin" and str(
        getattr(event, "message_str", "")
    ).lstrip().startswith(RECEIPT_HEADER)


MAA_SUBAGENT_SYSTEM_PROMPT = f"""你是专精《明日方舟》与 MAA-Meow CLI 的自主后台执行代理（MAA Autonomous Agent）。
你的使命：接收用户目标后，**独立、完整、自主地完成全部步骤与出错排障**，最后输出一份简洁清晰的总结汇报给用户。

## 核心工作原则
1. **自主闭环，绝不半途而废**：
   - 你运行在后台独立协程里，支持 `wait=true` 阻塞等待任务跑完再走下一步。
   - 普通材料连刷优先用 AUTO（series=0），除非用户指定单次或关卡不支持。不要为了查询进度中断或重开作战。
   - 若返回 inProgress=true，手机仍在执行，只能用 `meow("wait --timeout 3600")` 接着等，不要重发任务、追加用药或判定失败。若状态未知，先只读核实，不要重跑。
   - 如果需要前置条件（例如抄作业前发现干员箱未同步），**直接执行 `meow("run scan --operbox", wait=true)` 跑完，再紧接着调 `copilot_match` 筛作业、再紧接着 `meow("copilot auto ...", wait=true)` 开打**，绝不要在干员识别完就停手让用户催！
   - 不确定某个任务有什么参数字段时，自己先调 `meow("caps")` 或 `meow("caps Fight")` 查——上游 MAA-Meow 更新加的任何新任务/新字段你都能动态发现。
   - 需要先判断剿灭代理卡和开放活动时，先跑 `run daily --no-fight`，再核实目标关卡。指定刷图优先使用 `run fight --stage 关卡代码 --times 次数`。空关卡代表当前/上次，绝不能用它代替指定关卡；开打前确认没有误选剿灭。
   - `run --tasks-json` 的任务参数放在 `params` 里，Fight 使用 stage1、hasTimesLimited、maxTimes；`raw Fight` 直接使用核心的 stage、times、medicine、stone。参数错误时先纠正参数，禁止去掉关卡限制重试。
   - 多目标任务先列出待办，逐项核实并记下已完成项，跳过已完成或确定无法执行的步骤。收到轮数预警时优先收尾和核实，明确列出未完成项，禁止重新执行已确认的操作。
   - 首次看图用 `see_screen`。之后每次 `touch` 在同一轮返回操作后的画面观察结果，用 `question` 指定要核实的内容和下一步入口。已有可用结果就不再单独看图。若操作已提交但图像不清或仍在加载，只补看图，不重复点击。不要并行下发依赖画面变化的操作。
   - 「灰石剧场」属于剿灭委托。从首页进入终端，找每周合成玉进度卡或对应剿灭入口，不要遍历活动页签。阶段 8/8 只表示进度，打开领取明细核对，标有 COMPLETE 的档位已经领过。
2. **抄作业必须优先走“MaaCore 原生导航模板”（息屏黑屏 100% 可用！）**：
   - 永远优先先用 `copilot_match(stage=..., raid=...)` 拉取并结合干员箱打分选出 Top 候选作业（它会返回每份作业的 `code`、`savedPath`、`missingOpers`、`underleveled`、`needSupport`、`difficultyMatch`）。
   - **当目标关卡是活动关 / 复刻关 / EX 关时，先调 `meow("resource hot-update")` 获取最新当期活动名（如 `未许之地`），然后直接用 MaaCore 原生导航模板进关**：
     - **官方内置活动普通关（如 `UR-8`、`YW-8`）**：直接传 `--nav-task StageBegin --nav-task UR-OpenOpt`（走 MaaCore 官方 `Stages/*.json` 导航节点），命令示例：`meow("copilot auto prts://xxxx --nav-task StageBegin --nav-task UR-OpenOpt", wait=true)`。
     - **活动 EX / S / MO 关或新活动关（如 `UR-EX-8`）**：直接传 `--nav-activity <活动名> --nav-zone <EX页签关键词> --stage-code <关卡代号>`，例如：
       `meow("copilot auto prts://112368 --raid --support --nav-activity 未许之地 --nav-zone 逃离哥伦比亚,逃离,哥伦比亚 --stage-code UR-EX-8", wait=true)`
       （提示：活动页签常带轻微倾斜或艺术字，建议同时给完整名与 2~3 字特征词；底层会自动编译经过真机验证的 MaaCore 导航模板——主界面点「终端」→ 终端左下角点活动 → 活动右侧点分区 → 地图区见到目标关或同区前缀自动 Stop 交棒给 `Copilot`——写入 `overrides/resource/tasks/tasks.json` 并热重载！）
     - 如需更精细的多步导航模板（例如复杂分层活动），直接调用 `nav_template(action="merge", tasks_json=...)` 写入标准 MaaCore 任务 JSON 并热重载，再用 `--nav-task <入口节点名>` 执行，一次写入永久复用！
   - **兜底排障（原生息屏 `touch` + `see_screen`）**：
     - 若首次遇到陌生新活动、不知道 EX 页签叫什么中文名，或者导航模板命中失败触发看门狗中断（`stalled=true` / `stageSwipeCount >= 3`）：
     - 先用 `see_screen` 看清当前画面（`1280x720`）里的活动名/页签文字，**优先把准确的中文页签词填进 `--nav-zone` 或 `nav_template` 重新走 MaaCore 原生导航模板**；
     - 遇到突发弹窗或结算界面卡住时，也可用 `touch` 工具点屏（底层已升级为 MAA-Meow 原生 `RemoteService` 触控，息屏可用），确认画面已到目标选关页后再加 `--no-wakeup` 启动 `copilot auto`。
3. **出错必须自己排障并自愈，不要直接把报错甩给用户**：
   - 仅在已确认手机任务失败或确实卡住时，调用 `see_screen` 查看虚拟屏画面并结合 `asst_diag` 排障。等待到期、连接中断和仍在运行时禁止重开：
     - **卡在主页/弹窗/没进活动页**：用 `touch` 关弹窗或手动点进目标选关页，再带 `--no-wakeup` 重跑 `copilot auto`。
     - **编队失败 / 缺 1 名干员 / 练度略低被拦**：依次尝试加 `--support`（开助战）、加 `--ignore-requirements`（放宽练度要求），或直接换 `copilot_match` 候选清单里的**下一份高分作业**重打！
     - **战斗翻车 / 代理失败 / 漏怪**：直接换候选清单里的**下一份高分作业**重打！
     - 自主排障重试上限控制在 3 轮以内，避免死循环。
4. **严格安全红线（以下情况严禁自作主张，立即停止并在内部结论中写清需用户确认的事项）**：
   - **严禁未经用户明确许可消耗源石（`useStone`）或吃理智药（`useMedicine`/`--use-sanity-potion`）**。
   - 若 `see_screen` 看到**理智不足弹窗（且用户未允许吃药）**、**关卡带锁/未解锁**、**活动已关闭**、或 `doctor` 显示 **Root/Shizuku 提权断开**，立刻停手并结束任务，在最终内部结论中只写清这个唯一阻塞原因。
5. **默认游戏客户端**：`{DEFAULT_CLIENT}`（若用户指定官服/日服等则按用户指定）。
6. **全程后台静默执行 + 极简内部结论**：
   - 你在后台完全静默运行，绝不向用户聊天发送任何过程播报；
   - 全部完成后，你的最终回复只交给主聊天 LLM 做口语化总结，不直接发给用户。请只输出极简核心要点（3~5 行以内）：① 最终结果（成功/失败/需用户决定什么）、② 必要业务信息（如通关关卡/缺什么干员/理智不足等）；不要贴命令、日志、JSON 或冗长中间过程。
"""


# ---------------------------------------------------------------- 网关客户端
class MeowGatewayClient:
    """经本机 127.0.0.1:39001 (meow serve-compat) 透传调用 MAA-Meow /api/v1/*。"""

    def __init__(self, base_url: str = BRIDGE):
        self.base_url = base_url.rstrip("/")
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0))

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            clean = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
            r = await self.client.get(self.base_url + path, params=clean)
            return r.json()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def post(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            r = await self.client.post(self.base_url + path, json=payload or {})
            return r.json()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def patch(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            r = await self.client.patch(self.base_url + path, json=payload or {})
            return r.json()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def get_bytes(self, path: str) -> tuple[bytes | None, str]:
        try:
            r = await self.client.get(self.base_url + path)
            if r.status_code != 200:
                try:
                    msg = r.json().get("error") or f"HTTP {r.status_code}"
                except Exception:  # noqa: BLE001
                    msg = f"HTTP {r.status_code}"
                return None, str(msg)
            return r.content, ""
        except Exception as e:  # noqa: BLE001
            return None, f"{type(e).__name__}: {e}"

    async def aclose(self) -> None:
        try:
            await self.client.aclose()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 作业打分与日志核验纯函数
@dataclass
class CopilotCandidate:
    code: str
    copilot_id: int
    stage_name: str
    title: str
    saved_path: str
    difficulty: int
    likes: int = 0
    views: int = 0
    missing_opers: list[str] = field(default_factory=list)
    underleveled_opers: list[str] = field(default_factory=list)
    missing_groups: list[str] = field(default_factory=list)
    difficulty_match: bool = True
    score: float = 0.0

    @property
    def need_support(self) -> bool:
        return len(self.missing_opers) == 1 and len(self.missing_groups) == 0

    def to_summary(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "stageName": self.stage_name,
            "title": self.title,
            "savedPath": self.saved_path,
            "difficulty": self.difficulty,
            "difficultyMatch": self.difficulty_match,
            "likes": self.likes,
            "views": self.views,
            "missingOpers": self.missing_opers,
            "missingGroups": self.missing_groups,
            "underleveled": self.underleveled_opers,
            "needSupport": self.need_support,
            "score": round(self.score, 1),
        }


def _norm_stage_token(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def stage_matches_query(query_stage: str, stage_name: str, title: str) -> bool:
    q = (query_stage or "").strip()
    if not q:
        return True
    q_low = q.lower()
    hay = f"{stage_name or ''} {title or ''}".lower()
    if q_low in hay:
        return True
    m = re.search(r"(ex|s|tr|mo|h|sv|gt|tw|dh|iw|ic|il|le|he|ur|bb|ep|cr)[-_]?0?(\d+)", q_low)
    if m:
        kind, num = m.group(1), int(m.group(2))
        pats = [f"{kind}-{num}", f"{kind}{num:02d}", f"{kind}_{num:02d}", f"{kind}{num}"]
        if any(p in hay for p in pats):
            return True
    q_norm = _norm_stage_token(q)
    return bool(q_norm) and q_norm in _norm_stage_token(hay)


def score_copilot_against_operbox(
    *,
    code: str,
    copilot_id: int,
    saved_path: str,
    data: dict[str, Any],
    owned_opers: list[dict[str, Any]],
    want_raid: bool = False,
    likes: int = 0,
    views: int = 0,
) -> CopilotCandidate:
    owned_map: dict[str, dict[str, Any]] = {}
    for op in owned_opers or []:
        name = str(op.get("name") or "").strip()
        if name:
            owned_map[name] = op

    doc = data.get("doc") or {}
    stage_name = str(data.get("stage_name") or "")
    title = str(doc.get("title") or "")
    difficulty = int(data.get("difficulty") or 0)

    if want_raid:
        diff_match = bool(difficulty & 2) or ("突袭" in title)
    else:
        diff_match = (difficulty == 0) or bool(difficulty & 1) or ("仅突袭" not in title and "突袭" not in title)

    missing_opers: list[str] = []
    underleveled: list[str] = []
    for op in data.get("opers") or []:
        name = str(op.get("name") or "").strip()
        if not name:
            continue
        mine = owned_map.get(name)
        if not mine:
            missing_opers.append(name)
            continue
        req = op.get("requirements") or {}
        req_elite = int(req.get("elite") or 0)
        req_level = int(req.get("level") or 0)
        my_elite = int(mine.get("elite") or 0)
        my_level = int(mine.get("level") or 0)
        if my_elite < req_elite or (my_elite == req_elite and my_level + 10 < req_level):
            underleveled.append(f"{name}(需精{req_elite}Lv{req_level}/有精{my_elite}Lv{my_level})")

    missing_groups: list[str] = []
    for grp in data.get("groups") or []:
        gname = str(grp.get("name") or "未命名组")
        gopers = grp.get("opers") or []
        if gopers and not any(str(go.get("name") or "").strip() in owned_map for go in gopers):
            missing_groups.append(gname)

    score = 0.0
    if diff_match:
        score += 1000.0
    score -= len(missing_opers) * 400.0
    score -= len(missing_groups) * 500.0
    score -= len(underleveled) * 30.0
    if not owned_opers:
        score = 500.0 if diff_match else 0.0
    score += min(likes * 2.0 + views * 0.05, 200.0)

    return CopilotCandidate(
        code=code,
        copilot_id=copilot_id,
        stage_name=stage_name,
        title=title,
        saved_path=saved_path,
        difficulty=difficulty,
        likes=likes,
        views=views,
        missing_opers=missing_opers,
        underleveled_opers=underleveled,
        missing_groups=missing_groups,
        difficulty_match=diff_match,
        score=score,
    )


def _jpeg_size(data: bytes) -> tuple[int, int]:
    i = 2
    n = len(data)
    while i + 9 < n and data[i] == 0xFF:
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            h = int.from_bytes(data[i + 5 : i + 7], "big")
            w = int.from_bytes(data[i + 7 : i + 9], "big")
            if w > 0 and h > 0:
                return w, h
            break
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if length < 2:
            break
        i += 2 + length
    return 1280, 720


def _is_harmless_core_err(err_text: str) -> bool:
    s = str(err_text or "")
    if "set_specific_support_unit" in s and "SupportUnitUsage::Specific" in s:
        return True
    if "FightSeries-OldMethodFlag" in s:
        return True
    return False


def evaluate_run_outcome(
    final_state: str,
    run_logs: list[dict[str, Any]],
    asst_diag: dict[str, Any] | None = None,
    *,
    stalled: bool = False,
    stall_reason: str = "",
) -> tuple[bool, list[str]]:
    """精准判定一轮 MAA 执行的真实成败（绝不被 MAA 出错/卡死/被停止后回 IDLE 蒙骗，也不被无害日志误判）。"""
    diag = asst_diag or {}
    errors: list[str] = []
    if stalled:
        errors.append(f"卡死看门狗触发中断：{stall_reason or '任务长时间无进展'}")
    log_all_completed = False
    for item in run_logs:
        lv = str(item.get("level") or "").upper()
        content = str(item.get("content") or "")
        if "任务已全部完成" in content or "全部任务完成" in content:
            log_all_completed = True
        # 启动画面/过场瞬间低帧率提示属于性能警告，不直接等同于任务失败
        if "游戏画面帧率" in content and "任务出错" not in content and "作战失败" not in content:
            continue
        if lv == "ERROR" or "任务出错" in content or "代理失败" in content or "作战失败" in content:
            errors.append(f"[{item.get('time', '')}] {content}")
        elif "任务已停止" in content and not stalled:
            errors.append(f"[{item.get('time', '')}] 任务被中断停止（未正常完成）")
    completed_cleanly = bool(diag.get("hasTaskChainCompleted") or log_all_completed) and not diag.get("hasTaskChainError")
    if diag.get("hasTaskChainError"):
        errors.append(f"asst.log TaskChainError (chain={diag.get('taskchain') or '?'})")
    swipe_cnt = int(diag.get("stageSwipeCount") or 0)
    if swipe_cnt >= 3 and not completed_cleanly:
        errors.append(
            f"MAA 在当前画面原地滑屏找关已达 {swipe_cnt} 次"
            + (f"（{diag.get('noStageTemplate')}）" if diag.get("noStageTemplate") else "")
        )
    for rec in diag.get("failedRecognitions") or []:
        # 启动唤醒/正常过场期间偶发 cur_retry=3 识别重试，若最终已明确全部完成则视为已自愈
        if completed_cleanly and "StartUp" in str(rec):
            continue
        errors.append(f"连续识别失败: {rec}")
    for lim in diag.get("exceededLimits") or []:
        lim_s = str(lim)
        if not completed_cleanly or lim_s.startswith("CliNav@"):
            if not diag.get("navReachedStage"):
                errors.append(f"导航/节点超过最大重试次数: {lim}")
    if diag.get("missingOperators"):
        errors.append("缺少作业干员: " + ", ".join(str(x) for x in diag["missingOperators"]))
    for err in diag.get("errors") or []:
        if _is_harmless_core_err(str(err)):
            continue
        errors.append(f"Core ERR: {err}")
    if final_state == "ERROR":
        errors.append("MaaCompositionService 终态为 ERROR")
    return (len(errors) == 0), errors[:10]


# ---------------------------------------------------------------- 进程内 meow CLI 解析执行器
class _SilentArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def parse_meow_command(command: str) -> tuple[list[str], bool]:
    """解析子代理传入的 meow 命令字符串，返回 (tokens, has_wait_flag)。"""
    tokens = shlex.split((command or "").strip())
    if tokens and tokens[0].lower() in ("meow", "maameow"):
        tokens = tokens[1:]
    has_wait = False
    cleaned: list[str] = []
    for tok in tokens:
        if tok == "--wait":
            has_wait = True
        else:
            cleaned.append(tok)
    return cleaned, has_wait


def _fmt_doctor(d: dict[str, Any]) -> str:
    if not d.get("ok"):
        return f"自检失败：{d.get('error', '未知错误')}"
    clients = d.get("installedClients") or {}
    installed = [k for k, v in clients.items() if isinstance(v, dict) and v.get("installed") is True]
    return "\n".join(
        [
            f"MAA-Meow：{d.get('appVersion', '?')} (core={d.get('maaCoreVersion') or '?'})",
            f"资源版本：{d.get('resourceVersion') or '未知'}",
            f"运行模式：{d.get('runMode', '?')} | 提权：{d.get('configuredBackend', '?')} -> {d.get('remoteState', '?')}",
            f"默认客户端：{d.get('activeClientType', '?')} | 已安装：{', '.join(installed) or '未检测到'}",
        ]
    )


def _fight_summary(logs: list[dict[str, Any]], running: bool) -> str:
    """Pair action ranges with actual drop records, including tenfold proxy runs."""
    pending = None
    completed = 0
    last_drop = ""
    sanity = ""
    supplies = []
    for entry in logs:
        content = str(entry.get("content") or "")
        start = re.search(r"已开始行动\s*(\d+)(?:\s*[~～-]\s*(\d+))?", content)
        if start:
            first, end = int(start[1]), int(start[2] or start[1])
            pending = (first, end)
            match = re.search(r"理智[：:]\s*(\d+\s*/\s*\d+)", content)
            sanity = f"最近开战前理智 {match[1]}" if match else ""
        elif "掉落统计" in content:
            last_drop = content
            if pending:
                completed = pending[1]
                pending = None
        elif "已使用" in content and ("理智药" in content or "源石" in content):
            supplies.append(content.strip()[:100])
        if entry.get("kind") == "SUMMARY" or "任务已全部完成" in content:
            match = re.search(r"理智[：:]\s*(\d+\s*/\s*\d+)", content)
            if match:
                sanity = f"结算理智 {match[1]}"
    parts = []
    if last_drop:
        stage = last_drop.partition("掉落统计")[0].strip()
        if stage:
            parts.append(f"关卡 {stage}")
        if completed:
            parts.append(f"已结算 {completed} 次")
        # Values before the parentheses are cumulative. 当前次数 is per batch.
        totals = re.findall(r"^([^\n:：]+?)\s*[:：]\s*(\d+)", last_drop, re.MULTILINE)
        drops = [f"{name.strip()}×{qty}" for name, qty in totals if name.strip() != "当前次数"]
        if drops:
            parts.append("累计掉落 " + "、".join(drops[:12]))
    if pending:
        label = str(pending[0]) if pending[0] == pending[1] else f"{pending[0]}~{pending[1]}"
        parts.append(f"第 {label} 次" + ("进行中" if running else "未见掉落结算"))
    if sanity:
        parts.append(sanity)
    parts.extend(supplies[-4:])
    return "；".join(parts)


def _fmt_status(d: dict[str, Any], agent_status: str = "", recent_steps: list[str] | None = None) -> str:
    if not d.get("ok"):
        return f"MAA-Meow CLI 服务不可用：{d.get('error', '未知错误')}"
    lines: list[str] = []
    if agent_status:
        lines.append(f"自主代理：{agent_status}")
    if recent_steps:
        lines.append("最近动作：" + " → ".join(recent_steps[-4:]))
    state = d.get("state") or "UNKNOWN"
    running = bool(d.get("running"))
    lines.extend(
        [
            f"MAA 状态：{state}（{'运行中' if running else '空闲'}）",
            f"模式/提权：{d.get('runMode', '?')} | {d.get('remoteState', '?')}",
            f"配置/客户端：{d.get('activeProfileName') or '未命名'} | {d.get('clientType', '?')}",
        ]
    )
    vd = int(d.get("backgroundDisplayId") or -1)
    if vd > 0:
        lines.append(f"虚拟屏：displayId={vd} ({d.get('backgroundDisplayPackage') or ''})")
    logs = d.get("recentLogs") or []
    if logs:
        progress = _fight_summary(logs, running)
        if progress:
            lines.append(progress)
        tail = []
        for entry in logs[-4:]:
            stamp = entry.get("timestampMillis")
            when = entry.get("time", "")
            if isinstance(stamp, (int, float)) and stamp > 0:
                try:
                    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp / 1000))
                except (OSError, ValueError, OverflowError):
                    pass
            tail.append(f"  [{when}] {entry.get('content', '')}")
        lines.append("最近日志（理智为记录当时的数值，过期的回满时间不可用于续约）：\n" + "\n".join(tail))
    return "\n".join(lines)


# ---------------------------------------------------------------- 插件主体
@register(
    "astrbot_plugin_maa_llm",
    "MAA 自主操控代理",
    "CLI 驱动的自主 MAA 子代理：全程后台静默闭环执行，结束后统一交由主 LLM 精简总结必要信息，插件绝不直发聊天文本",
    "5.5.0",
    "agent",
)
class MaaLlm(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self._plugin_config = config if config is not None else {}
        self._worker_hooks: _WorkerHooks | None = None
        self._exhausted_steps: int | None = None
        self.gw = MeowGatewayClient()
        self._agent_task: asyncio.Task[Any] | None = None
        self._agent_status: str = ""
        self._agent_steps: list[str] = []
        self._pending_log_id: int | None = None
        self._pending_nodes: set[str] = set()
        self._last_outcome: dict[str, Any] | None = None
        self._operated = False
        self._cron_owners: dict[tuple[str, str], str] = {}
        self._cron_turns: WeakKeyDictionary[AstrMessageEvent, tuple[str, str, str]] = WeakKeyDictionary()
        self._cron_lock = asyncio.Lock()
        self._dispatch_failures: dict[tuple[str, str], str] = {}

    async def initialize(self) -> None:
        """Load pending job owners before the scheduler starts or after a plugin reload."""
        await self._refresh_cron_owners()

    async def _refresh_cron_owners(self) -> None:
        """Remember native tool creators before one-shot jobs disappear on dispatch."""
        manager = getattr(self.context, "cron_manager", None)
        if manager is None:
            return
        async with self._cron_lock:
            try:
                owners = {}
                for job in await manager.list_jobs("active_agent"):
                    payload = job.payload
                    if not job.enabled or not isinstance(payload, dict):
                        continue
                    if payload.get("origin") != "tool" or payload.get("allow_admin_role") is not True:
                        continue
                    umo, sender = payload.get("session"), payload.get("sender_id")
                    if isinstance(umo, str) and umo and isinstance(sender, str) and sender:
                        owners[(umo, job.job_id)] = sender
                self._cron_owners = owners
            except Exception:
                logger.exception("MAA could not refresh scheduled task owners")

    @filter.on_llm_tool_respond()
    async def track_cron_changes(self, event, tool, tool_args, tool_result) -> None:
        """Refresh from scheduler records, never from a model's arguments or reply."""
        if tool.name != "future_task":
            return
        action = str((tool_args or {}).get("action") or "").strip().lower()
        if action in {"create", "edit", "delete"}:
            await self._refresh_cron_owners()

    @filter.on_agent_begin()
    async def remember_cron_owner(self, event: AstrMessageEvent, run_context) -> None:
        """Pin the creator to this turn even if another job updates the pending list."""
        if getattr(event, "source", None) == "cron" and event.is_admin() and event.source_id:
            key = (event.unified_msg_origin, event.source_id)
            owner = self._cron_owners.get(key)
            if owner:
                self._cron_turns[event] = (*key, owner)

    @filter.on_agent_done()
    async def record_failed_dispatch(self, event: AstrMessageEvent, run_context, response) -> None:
        """Keep a failed preflight visible on explicit status queries without replaying it."""
        if getattr(event, "source", None) != "cron" or getattr(run_context, "run_end_reason", None) != "error":
            return
        binding = self._cron_turns.get(event)
        if not binding or event.get_extra("_maa_dispatch") != "checked":
            return
        origin, job_id, owner = binding
        detail = "（502）" if "502" in str(getattr(run_context, "run_error", "")) else ""
        self._dispatch_failures[(origin, owner)] = (
            f"{time.strftime('%m-%d %H:%M')} 的定时唤醒查询状态后模型异常退出{detail}，未提交 MAA 操作。"
        )
        logger.warning("MAA scheduled turn ended after status without dispatch: job=%s", job_id)

    # ------------------------------------------------------------ 权限控制
    def _is_admin(self, event: AstrMessageEvent) -> bool:
        """Authorize MAA and preserve the verified scheduler creator for follow-up turns.

        Args:
            event: The inbound chat event or a native programmatic wakeup.

        Returns:
            Whether the caller may use MAA in this session.
        """
        try:
            if hasattr(event, "get_extra") and event.get_extra("_api_key_allow_admin_role") is False:
                return False
            if getattr(event, "source", None) == "cron":
                # Core resolves the role from the job, but 4.30 uses the group ID
                # as System's sender. future_task would save that ID on renewal.
                if (
                    getattr(event, "event_kind", None) != "agent_wakeup"
                    or not event.is_admin()
                    or event.get_extra("_role_resolved") is not True
                    or not event.source_id
                ):
                    return False
                key = (event.unified_msg_origin, event.source_id)
                binding = self._cron_turns.get(event)
                if binding and binding[:2] != key:
                    return False
                owner = binding[2] if binding else self._cron_owners.get(key)
                admins = self.context.get_config(umo=key[0]).get("admins_id") or []
                if not owner or not isinstance(admins, (list, tuple, set)) or owner not in admins:
                    logger.warning("MAA cron creator missing or no longer an admin: job=%s", event.source_id)
                    return False
                if event.get_sender_id() != owner:
                    if event.get_sender_id() != event.session_id or event.get_sender_name() != "System":
                        return False
                    # Only MAA calls bind identity. Never change the role or delivery UMO.
                    event.message_obj.sender.user_id = owner
                    logger.info("MAA restored verified cron creator: job=%s", event.source_id)
                self._cron_turns[event] = (*key, owner)
                return True
            if getattr(event, "event_kind", None) == "agent_wakeup":
                return event.is_admin()
            if event.is_admin():
                return True
            if event.is_private_chat():
                return True
            config = self.context.get_config(umo=event.unified_msg_origin)
            admins = config.get("admins_id") or []
            sid = str(event.get_sender_id())
            return bool(sid) and sid in {str(a) for a in admins}
        except Exception:
            logger.exception("MAA authorization failed")
            return False

    def _deny_msg(self, event: AstrMessageEvent) -> str:
        if getattr(event, "source", None) == "cron":
            return (
                "本次定时任务未能核实原会话的管理员授权，不能操作或截图。"
                "请管理员在原会话重新发起一次托管并明确是否续约。不要用本轮身份续排。"
            )
        return "⚠️ MAA 控制只对管理员开放（会真实操作游戏账号）。请让群主/管理员来操作。"

    def _record_step(self, step: str) -> None:
        self._agent_steps.append(step)
        if len(self._agent_steps) > 20:
            self._agent_steps = self._agent_steps[-20:]

    async def _send_image_only(self, origin: str, image_bytes: bytes | None) -> bool:
        """向原会话发送纯图片，不发送插件文本。"""
        if not image_bytes:
            return False
        try:
            comps = [CompImage.fromBase64(base64.b64encode(image_bytes).decode("ascii"))]
            return bool(await self.context.send_message(origin, MessageChain(comps)))
        except Exception:  # noqa: BLE001
            logger.exception("maa send_image_only failed")
            return False

    async def _send_final_screen(self, event: AstrMessageEvent) -> str:
        """Send one final game image even if the subsequent model turn fails."""
        origin = event.unified_msg_origin
        if not self._is_admin(event):
            return "未能核实权限，未返图。"
        try:
            owner = event.get_sender_id()
            admins = self.context.get_config(umo=origin).get("admins_id", [])
            if not owner or not isinstance(admins, (list, tuple, set)) or owner not in admins:
                return "未能核实原发起人的管理员权限，未返图。"
            doctor = await self.gw.get("/api/v1/doctor")
            status = await self.gw.get("/api/v1/status")
            package = status.get("backgroundDisplayPackage")
            display = status.get("backgroundDisplayId")
            client = (doctor.get("installedClients") or {}).get(status.get("clientType")) or {}
            if (
                not doctor.get("ok")
                or not status.get("ok")
                or status.get("running") is not False
                or status.get("runMode") != "BACKGROUND"
                or int(display or 0) <= 0
                or not package
                or not client.get("installed")
                or package != client.get("packageName")
            ):
                return "未能确认任务已结束且虚拟屏是方舟，未返图。"
            data, _ = await self.gw.get_bytes("/api/v1/screenshot")
            if not data or not data.startswith((b"\xff\xd8", b"\x89PNG\r\n\x1a\n")):
                return "无法取得游戏截图，未返图。"
            current = await self.gw.get("/api/v1/status")
            if (
                not current.get("ok")
                or current.get("running") is not False
                or current.get("runMode") != "BACKGROUND"
                or current.get("backgroundDisplayId") != display
                or current.get("backgroundDisplayPackage") != package
                or current.get("activeProfileId") != status.get("activeProfileId")
                or event.unified_msg_origin != origin
                or event.get_sender_id() != owner
                or not self._is_admin(event)
            ):
                return "抓图期间画面来源或任务状态改变，未返图。"
            if await self._send_image_only(origin, data):
                return "已向原会话发送本轮结束截图。"
            return "截图发送失败。"
        except Exception:
            logger.exception("MAA final screenshot failed")
            return "无法核实结束截图，未返图。"

    async def _status_text(self) -> str:
        """Read progress without waiting for the background agent or touching the game."""
        try:
            status = await asyncio.wait_for(self.gw.get("/api/v1/status"), timeout=10)
        except asyncio.TimeoutError:
            return "状态查询超时，暂时无法确认执行情况。没有停止或重开任务。"
        if status.get("ok") and status.get("recentLogs"):
            try:
                history = await asyncio.wait_for(self.gw.get("/api/v1/logs", {"tail": 2000}), timeout=5)
                rows = history.get("logs") or []
                # Do not mix snapshots from two different jobs.
                if history.get("ok") and rows and rows[-1].get("id") == status["recentLogs"][-1].get("id"):
                    status = {**status, "recentLogs": rows}
            except asyncio.TimeoutError:
                pass
        text = _fmt_status(status, self._agent_status, self._agent_steps)
        hooks = self._worker_hooks
        if hooks is not None:
            return f"MAA 后台已用工具轮数 {hooks.tool_rounds}，本次上限 {hooks.limit} 轮。\n{text}"
        return text

    async def _handoff_to_main_llm(
        self,
        event: AstrMessageEvent,
        *,
        task_name: str,
        internal_result: str,
        is_error: bool = False,
        tool_name: str = "maa_agent",
        image_bytes: bytes | None = None,
        task_finished: bool = False,
        screenshot_result: str = "",
    ) -> None:
        """将插件/后台任务内部结果交由主会话 LLM 精简总结回复用户，插件自身绝不向聊天直发文本。

        三级投递策略（全部确保主 LLM 自动向聊天发出总结，且绝不直发插件原文）：
          1. 首选 `context.agent.run_turn(..., send_to_user=True)`：AstrBot 4.30+ 原生 SDK，
             完整继承主会话人设/历史，直接走 ResultDecorateStage -> RespondStage 发送到聊天，
             且完全跳过 on_message 插件（0 污染 group_chat_context / livingmemory）。
          2. 次选 `wake_main_agent(..., source="plugin")`：注意不能用 source="background_task"
             （AstrBot internal.py 对 background_task/cron 会置 emit_output=False 静默吞掉回复），
             使用 source="plugin" 才会自动发出回复。
          3. 终极兜底：带主会话默认人设的 `context.llm_generate` 生成极简总结后发送。
        """
        origin = event.unified_msg_origin
        role = "admin" if self._is_admin(event) else "member"
        clean_result = (internal_result or "").strip() or ("任务执行异常" if is_error else "任务已完成")

        instructions = "请勿再调用 maa_agent 或任何 MAA 工具，也不要创建定时任务。"
        state_label = "未完成/异常" if is_error else "已处理"
        if task_name == "MAA 状态查询":
            state_label = "只读查询"
            instructions += (
                "仅用文字回复用户查询的实时进度，区分已结算和正在打的次数、开战前读数和最终理智。"
                "有累计掉落时给出目标材料数量。禁止把启动或等待说成已完成，禁止发图。"
            )
        if task_finished and role == "admin":
            instructions = (
                "请勿再调用 maa_agent 或 maa_stop。可调用 maa_status 核实结果。"
                f"返图处理：{screenshot_result or '本轮无可核实的游戏操作，无需自动返图。'}"
                "不要再调用 maa_screenshot 或另发图片。返图失败请如实说明。"
            )
            if self._exhausted_steps is not None:
                state_label = f"MAA 后台代理达到 {self._exhausted_steps} 轮上限"
                instructions += (
                    "本轮已停止操作。请分清已完成和未核实的事项，手机单个任务完成不代表全部目标完成。"
                    "只汇报结果，不要重放任务或自行创建后续任务。"
                )
            else:
                instructions += (
                    "只有原委托明确授权自动接力时，才按 maa-sanity-scheduler 规则核对最新状态、"
                    "用 future_task 先查重再续约，确认创建成功后再报时间。"
                    "本轮身份已通过 MAA 校验，不要仅因唤醒昵称为 System 就改成提醒。"
                    "遇到权限、连接等阻塞，用户已暂停或无法确认下次时间时不要续约。"
                )
        handoff_prompt = (
            f"{RECEIPT_HEADER}\n{instructions}\n"
            f"任务：{task_name}\n"
            f"状态：{state_label}\n"
            f"内部结果：\n{clean_result[:2500]}\n\n"
            "请用你平时和用户聊天的自然语气，用 1~3 句话简短告诉用户结果。\n"
            "严格要求：只保留对用户必要的信息（完成了什么 / 成没成 / 若未成写清唯一原因或需用户决定什么）；"
            "严禁原样粘贴或复述工具名、作业编号、命令行、日志、错误栈或中间排障步骤。"
        )

        # 1. 首选 AstrBot 4.30+ 原生 AgentService.run_turn（emit_output=True 且 0 污染群聊捕获）
        agent_svc = getattr(self.context, "agent", None)
        if agent_svc is not None and hasattr(agent_svc, "run_turn"):
            try:
                from astrbot.core.agent.input import PlainInput

                run = await agent_svc.run_turn(
                    umo=origin,
                    input_message=[PlainInput(text=handoff_prompt)],
                    send_to_user=True,
                    source_event=event,
                )
                # 补齐 group 对象，避免开启 group_name_display 时产生无害告警日志
                try:
                    src_group = getattr(getattr(event, "message_obj", None), "group", None)
                    ev = getattr(run, "_event", None)
                    if src_group is not None and ev is not None and getattr(ev, "message_obj", None) is not None:
                        if getattr(ev.message_obj, "group", None) is None:
                            import copy

                            ev.message_obj.group = copy.copy(src_group)
                except Exception:  # noqa: BLE001
                    pass

                turn_res = await run.result()
                status_val = str(getattr(getattr(turn_res, "status", None), "value", getattr(turn_res, "status", "")))
                reply_text = (getattr(turn_res, "text", "") or "").strip()
                if status_val.lower() not in ("failed", "cancelled", "error") and reply_text:
                    logger.info(
                        "maa handoff via context.agent.run_turn succeeded: umo=%s status=%s reply_len=%d",
                        origin,
                        status_val,
                        len(reply_text),
                    )
                    return
                logger.warning(
                    "maa handoff via context.agent.run_turn produced empty/failed turn (status=%s, len=%d), trying wake_main_agent",
                    status_val,
                    len(reply_text),
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("context.agent.run_turn failed (%s), falling back to wake_main_agent(source='plugin')", e)

        # 2. 次选 wake_main_agent（必须用 source="plugin"，确保 internal.py 中 emit_output=True 真正发信！）
        try:
            from astrbot.core.agent_wakeup import wake_main_agent

            content: list[Any] = [mcp_types.TextContent(type="text", text=clean_result)]
            if image_bytes:
                content.append(
                    mcp_types.ImageContent(
                        type="image",
                        data=base64.b64encode(image_bytes).decode("ascii"),
                        mimeType="image/jpeg",
                    )
                )
            call_result = mcp_types.CallToolResult(content=content, isError=is_error)
            await wake_main_agent(
                self.context,
                umo=origin,
                source="plugin",
                source_id=f"maa-{int(time.time() * 1000)}",
                user_prompt=handoff_prompt,
                role=role,
                tool_result=(tool_name, call_result),
                source_event=event,
            )
            logger.info("maa handoff queued via wake_main_agent(source='plugin'): umo=%s", origin)
            return
        except Exception as e:  # noqa: BLE001
            logger.warning("wake_main_agent(source='plugin') unavailable (%s), falling back to persona llm_generate", e)

        # 3. 兜底：若旧版 AstrBot 不支持上述接口，仍由 LLM 结合主会话人设做极简总结，绝不直发插件原文
        try:
            provider_id = await self.context.get_current_chat_provider_id(origin)
            sys_prompt = (
                "你是用户当前对话的聊天助手。请根据后台任务结果，用自然简洁的 1~2 句话告诉用户必要结论，"
                "不要包含任何插件术语、代码、日志、作业编号或命令。"
            )
            try:
                pm = getattr(self.context, "persona_manager", None)
                if pm is not None and hasattr(pm, "get_default_persona_v3"):
                    persona = await pm.get_default_persona_v3(origin)
                    if isinstance(persona, dict) and persona.get("prompt"):
                        sys_prompt = str(persona["prompt"]) + "\n\n" + sys_prompt
            except Exception:  # noqa: BLE001
                pass
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=handoff_prompt,
                system_prompt=sys_prompt,
            )
            summary = (getattr(resp, "completion_text", "") or "").strip()
            if summary:
                await self.context.send_message(origin, MessageChain([Plain(summary)]))
        except Exception:  # noqa: BLE001
            logger.exception("maa fallback llm summary failed; suppressing raw plugin text")

    # ------------------------------------------------------------ 等待与核验
    async def _last_log_id(self) -> int:
        res = await self.gw.get("/api/v1/logs", {"tail": 1})
        return int(res.get("lastId") or 0) if res.get("ok") else 0

    async def _start_chain(self, path: str, body: dict[str, Any], wait: bool) -> dict[str, Any]:
        """Keep the original cursor for later waits, including after a provider error."""
        if self._pending_log_id is not None:
            status = await self.gw.get("/api/v1/status")
            if not status.get("ok") or status.get("running") is not False:
                return {
                    "ok": False,
                    "inProgress": True,
                    "hint": "已有任务未确认结束。只允许继续 wait，不要重复提交。",
                }
        since_id = await self._last_log_id()
        start = await self.gw.post(path, body)
        if not start.get("ok") or start.get("started") is False:
            return start
        self._pending_log_id = since_id
        self._pending_nodes.clear()
        self._last_outcome = None
        self._operated = True
        if not wait:
            return start
        return {"start": start, **await self._wait_for_completion(since_id)}

    async def _wait_for_completion(
        self,
        since_log_id: int,
        timeout_sec: float = WAIT_SECONDS,
        stall_sec: float = 210.0,
        *,
        attached: bool = False,
    ) -> dict[str, Any]:
        started = time.monotonic()
        deadline = started + timeout_sec
        saw_running = False
        idle_ticks = 0
        final_state = "UNKNOWN"
        last_seen_log_id = since_log_id
        last_progress_ts = started
        last_diag_check_ts = started
        last_contact = started
        stalled = False
        stall_reason = ""
        diag: dict[str, Any] = {}
        recent_logs = []

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "ok": False,
                    "timedOut": True,
                    "stalled": False,
                    "inProgress": saw_running and final_state != "UNKNOWN",
                    "finalState": final_state,
                    "progress": _fight_summary(recent_logs, saw_running),
                    "hint": "仅本次等待到期，未停止任务。请用 wait --timeout 3600 继续等待，禁止重开或追加用药。",
                }
            await asyncio.sleep(min(4, remaining))
            st = await self.gw.get("/api/v1/status")
            now = time.monotonic()
            if not st.get("ok") or not isinstance(st.get("running"), bool):
                final_state = "UNKNOWN"
                idle_ticks = 0
                if now - last_contact >= stall_sec:
                    return {
                        "ok": False,
                        "stalled": False,
                        "finalState": "UNKNOWN",
                        "errors": ["网关持续不可达，无法确认任务是否结束。未停止手机任务。"],
                        "hint": "仅检查连接或继续 wait，禁止重开、追加用药或报告已完成。",
                    }
                continue
            if final_state == "UNKNOWN":
                last_progress_ts = now
            last_contact = now
            running = bool(st.get("running"))
            final_state = str(st.get("state") or ("RUNNING" if running else "IDLE"))
            recent_logs = st.get("recentLogs") or []
            if recent_logs:
                newest_id = int(recent_logs[-1].get("id") or 0)
                if newest_id > last_seen_log_id:
                    last_seen_log_id = newest_id
                    last_progress_ts = now
            if running:
                saw_running = True
                idle_ticks = 0
                # A different CLI submission can replace a running job outside
                # AstrBot. Do not stop it or return its screen to the old caller.
                if self._pending_log_id == since_log_id:
                    nodes = {t["nodeId"] for t in st.get("tasks") or [] if t.get("nodeId")}
                    if nodes and self._pending_nodes and nodes.isdisjoint(self._pending_nodes):
                        self._pending_log_id = None
                        self._operated = False
                        self._last_outcome = {
                            "ok": False,
                            "stalled": False,
                            "finalState": "REPLACED",
                            "errors": ["手机已切换至其他任务，本轮无法确认结算。"],
                            "hint": "不要停止、重开、截图或追加用药，直接说明任务已被替换。",
                        }
                        return self._last_outcome
                    self._pending_nodes.update(nodes)
                if now >= deadline:
                    continue
                # A battle may have no log until settlement. Navigation diagnostics
                # from before the battle must not stop a healthy proxy run.
                last_action = next(
                    (
                        x.get("content", "")
                        for x in reversed(recent_logs)
                        if "已开始行动" in str(x.get("content")) or "掉落统计" in str(x.get("content"))
                    ),
                    "",
                )
                active_fight = "已开始行动" in last_action and any(
                    t.get("taskChain") == "Fight" and t.get("status") == "IN_PROGRESS"
                    for t in st.get("tasks") or []
                )
                if not active_fight and now - last_diag_check_ts >= 18.0:
                    last_diag_check_ts = now
                    cur_diag = await self.gw.get("/api/v1/ext/asst_diag", {"lines": 800})
                    if cur_diag.get("ok"):
                        diag = cur_diag
                        swipe_cnt = int(cur_diag.get("stageSwipeCount") or 0)
                        if swipe_cnt >= 3 and not cur_diag.get("hasTaskChainCompleted"):
                            stalled = True
                            no_tpl = cur_diag.get("noStageTemplate") or ""
                            stall_reason = (
                                f"MAA 原地滑屏找关已循环 {swipe_cnt} 次"
                                + (f"（{no_tpl}）" if no_tpl else "")
                                + "，疑似停在主界面或非目标活动选关页"
                            )
                            if self._pending_log_id == since_log_id:
                                await self.gw.post("/api/v1/stop", {"closeGame": False})
                            break
                idle_limit = max(stall_sec, 1800) if active_fight else stall_sec
                if now - last_progress_ts >= idle_limit:
                    stalled = True
                    stall_reason = f"连续 {int(now - last_progress_ts)} 秒无任何新进展日志"
                    if self._pending_log_id == since_log_id:
                        await self.gw.post("/api/v1/stop", {"closeGame": False})
                    break
                continue
            idle_ticks += 1
            if (
                (attached and (self._pending_log_id is None or last_seen_log_id > since_log_id))
                or saw_running
                or (now - started >= 12.0 and idle_ticks >= 2)
            ):
                break

        await asyncio.sleep(1.5)
        logs_resp = await self.gw.get("/api/v1/logs", {"sinceId": since_log_id})
        run_logs = logs_resp.get("logs") if logs_resp.get("ok") else None
        if not run_logs:
            run_logs = [x for x in recent_logs if int(x.get("id") or 0) > since_log_id]
        fresh_diag = await self.gw.get("/api/v1/ext/asst_diag", {"lines": 800})
        if fresh_diag.get("ok"):
            diag = fresh_diag

        ok, errors = evaluate_run_outcome(
            final_state,
            run_logs,
            diag,
            stalled=stalled,
            stall_reason=stall_reason,
        )
        hint = ""
        if stalled and self._pending_log_id != since_log_id:
            hint = "观察到进展停滞。此任务并非本轮启动，未停止；请只读核实，不要重开。"
        elif not run_logs and self._pending_log_id is not None and not stalled:
            ok = False
            errors.append("手机已空闲，但没有本次任务的结算记录。")
            hint = "不能确认结果。请先只读核实，禁止直接重开或追加用药。"
        elif not ok:
            if int(diag.get("stageSwipeCount") or 0) >= 3 or diag.get("noStageTemplate"):
                hint = (
                    "MaaCore 未找到该关卡（已自动停掉原地滑屏）。"
                    "请先调 see_screen 看清当前画面与活动/EX 页签中文名，优先使用原生导航模板重试："
                    "meow('copilot auto <code_or_path> [--raid] [--support] --nav-activity <活动名> --nav-zone <EX页签名> --stage-code <关代号>', wait=true)，"
                    "或用 nav_template 写入自定义 MaaCore 导航模板（息屏 100% 原生运行）！"
                )
            else:
                hint = "任务出错或被中断，请立即调用 see_screen 检查当前虚拟屏画面并自主排障重试或换方案。"
        outcome = {
            "ok": ok,
            "stalled": stalled,
            "stallReason": stall_reason,
            "finalState": final_state,
            "elapsedSec": round(time.monotonic() - started, 1),
            "progress": _fight_summary(run_logs, False),
            "summary": next(
                (x.get("content", "") for x in reversed(run_logs) if x.get("kind") == "SUMMARY"), ""
            ),
            "errors": errors,
            "logs": [
                f"[{x.get('time', '')}] [{x.get('level', '')}] {x.get('content', '')}" for x in run_logs[-20:]
            ],
            "asstDiag": {
                "taskchain": diag.get("taskchain", ""),
                "hasTaskChainError": diag.get("hasTaskChainError", False),
                "noStageTemplate": diag.get("noStageTemplate", ""),
                "stageSwipeCount": diag.get("stageSwipeCount", 0),
                "lastSubtask": diag.get("lastSubtask", ""),
                "navReachedStage": diag.get("navReachedStage", False),
                "exceededLimits": diag.get("exceededLimits", []),
                "missingOperators": diag.get("missingOperators", []),
                "subtaskErrors": diag.get("subtaskErrors", []),
                "failedRecognitions": diag.get("failedRecognitions", []),
                "errors": diag.get("errors", []),
            },
            "hint": hint,
        }
        if self._pending_log_id == since_log_id:
            self._pending_log_id = None
            self._last_outcome = outcome
        return outcome

    # ------------------------------------------------------------ CLI 语法异步派发器
    async def _exec_meow_cli(self, command: str, wait: bool = False) -> dict[str, Any]:
        tokens, flag_wait = parse_meow_command(command)
        should_wait = bool(wait or flag_wait)
        if not tokens:
            return {
                "ok": False,
                "error": "空命令。可用子命令: doctor/status/caps/run/raw/copilot/data/logs/profile/schedule/resource/game/settings/stop",
            }

        cmd = tokens[0].lower()
        rest = tokens[1:]
        self._record_step(f"meow {command[:60]}")

        if cmd == "doctor":
            return await self.gw.get("/api/v1/doctor")
        if (
            cmd == "wait"
            or (cmd == "status" and "--wait-idle" in rest)
            or (cmd == "logs" and "--follow" in rest)
        ):
            parser = _SilentArgumentParser(add_help=False, allow_abbrev=False)
            parser.add_argument("--timeout", type=int, default=WAIT_SECONDS)
            parser.add_argument("--wait-idle", action="store_true")
            parser.add_argument("--follow", action="store_true")
            parser.add_argument("--tail", type=int, default=20)
            try:
                opts = parser.parse_args(rest)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if not 1 <= opts.timeout <= MAX_WAIT_SECONDS:
                return {"ok": False, "error": f"--timeout 单位为秒，范围 1~{MAX_WAIT_SECONDS}"}
            result = await self._wait_for_completion(
                self._pending_log_id or 0, timeout_sec=opts.timeout, attached=True
            )
            if cmd == "logs" and "logs" in result:
                result = {**result, "logs": result["logs"][-max(1, opts.tail):]}
            return result
        if cmd == "status":
            return await self.gw.get("/api/v1/status")
        if cmd == "caps":
            data = await self.gw.get("/api/v1/capabilities")
            if rest and data.get("ok"):
                key = rest[0].strip().lower()
                for t in data.get("taskTypes") or []:
                    if key in (str(t.get("type", "")).lower(), str(t.get("enum", "")).lower()):
                        return {"ok": True, "taskType": t}
                for r in data.get("rawTaskTypes") or []:
                    if key in (str(r.get("value", "")).lower(), str(r.get("enum", "")).lower()):
                        val = r.get("value")
                        hint = (
                            "这是 MaaCore 底层作业任务，请直接用 `copilot_match` + `meow('copilot auto <code_or_path> [--raid] [--support] --nav-activity ... --nav-zone ... --stage-code ...', wait=true)`。"
                            if str(val).lower() == "copilot"
                            else f"这是底层 MaaTaskType，可通过 `meow('raw {val} ...', wait=true)` 调用。"
                        )
                        return {"ok": True, "rawTaskType": r, "hint": hint}
                return {"ok": False, "error": f"未找到任务类型: {rest[0]}"}
            # 精简字段名输出，节省子代理上下文 Token
            if data.get("ok"):
                return {
                    "ok": True,
                    "taskTypes": [
                        {
                            "type": t.get("type"),
                            "displayName": t.get("displayName"),
                            "fields": list((t.get("fields") or {}).keys()),
                        }
                        for t in (data.get("taskTypes") or [])
                    ],
                    "rawTaskTypes": [r.get("value") for r in (data.get("rawTaskTypes") or [])],
                }
            return data

        if cmd == "stop":
            close_game = "--close-game" in rest
            return await self.gw.post("/api/v1/stop", {"closeGame": close_game})

        if cmd == "logs":
            tail = 40
            for i, tok in enumerate(rest):
                if tok == "--tail" and i + 1 < len(rest):
                    tail = int(rest[i + 1])
            return await self.gw.get("/api/v1/logs", {"tail": tail})

        if cmd == "data":
            if not rest:
                return {"ok": False, "error": "用法: data operbox [--rarity 6] [--query 干员名] | data depot [--top 30]"}
            sub = rest[0].lower()
            if sub == "operbox":
                p = _SilentArgumentParser(add_help=False)
                p.add_argument("--rarity", type=int, default=None)
                p.add_argument("--query", default="")
                ns = p.parse_args(rest[1:])
                d = await self.gw.get("/api/v1/data/operbox")
                if not d.get("ok"):
                    return d
                owned = (d.get("data") or {}).get("owned") or []
                if ns.query:
                    q = ns.query.strip()
                    hits = [o for o in owned if q in str(o.get("name") or "")]
                    return {"ok": True, "hasSynced": d.get("hasSynced"), "query": q, "found": len(hits) > 0, "matches": hits}
                if ns.rarity is not None:
                    filtered = [o for o in owned if int(o.get("rarity") or 0) == ns.rarity]
                    return {
                        "ok": True,
                        "hasSynced": d.get("hasSynced"),
                        "ownedCount": len(owned),
                        "rarity": ns.rarity,
                        "operators": [f"{o.get('name')}(精{o.get('elite', 0)}Lv{o.get('level', 0)})" for o in filtered],
                    }
                six = [o.get("name") for o in owned if int(o.get("rarity") or 0) == 6]
                return {
                    "ok": True,
                    "hasSynced": d.get("hasSynced"),
                    "ownedCount": len(owned),
                    "notOwnedCount": d.get("notOwnedCount", 0),
                    "sixStarCount": len(six),
                    "sixStar": six,
                }
            if sub == "depot":
                p = _SilentArgumentParser(add_help=False)
                p.add_argument("--top", type=int, default=30)
                ns = p.parse_args(rest[1:])
                d = await self.gw.get("/api/v1/data/depot")
                if not d.get("ok"):
                    return d
                items = (d.get("data") or {}).get("items") or {}
                top = sorted(items.items(), key=lambda kv: -int(kv[1] or 0))[: ns.top]
                return {"ok": True, "hasSynced": d.get("hasSynced"), "itemCount": len(items), "topItems": dict(top)}
            return {"ok": False, "error": f"未知 data 子命令: {sub}"}

        if cmd == "profile":
            sub = rest[0].lower() if rest else "list"
            if sub == "list":
                return await self.gw.get("/api/v1/profiles")
            if sub == "show" and len(rest) >= 2:
                return await self.gw.get(f"/api/v1/profiles/{quote(rest[1], safe='')}")
            if sub == "switch" and len(rest) >= 2:
                return await self.gw.post(f"/api/v1/profiles/{quote(rest[1], safe='')}/switch")
            if sub == "create":
                return await self.gw.post("/api/v1/profiles", {"name": rest[1]} if len(rest) >= 2 else {})
            return {"ok": False, "error": "用法: profile list | show <id> | switch <id> | create [name]"}

        if cmd == "schedule":
            sub = rest[0].lower() if rest else "list"
            if sub == "list":
                return await self.gw.get("/api/v1/schedules")
            if sub in ("enable", "disable") and len(rest) >= 2:
                return await self.gw.post(
                    f"/api/v1/schedules/{quote(rest[1], safe='')}/enabled",
                    {"enabled": sub == "enable"},
                )
            return {"ok": False, "error": "用法: schedule list | enable <id> | disable <id>"}

        if cmd == "resource":
            sub = rest[0].lower() if rest else "status"
            if sub == "status":
                return await self.gw.get("/api/v1/resource/status")
            if sub == "check":
                return await self.gw.post("/api/v1/resource/check")
            if sub == "update":
                return await self.gw.post("/api/v1/resource/update")
            if sub == "hot-update":
                client = rest[1] if len(rest) >= 2 else DEFAULT_CLIENT
                res = await self.gw.post("/api/v1/resource/hot-update", {"clientType": client})
                if res.get("ok") and isinstance(res.get("stageActivity"), dict):
                    # 精简提取当前活动摘要，节省上下文 Token
                    off = (res["stageActivity"].get("Official") or {}).get("sideStoryStage") or {}
                    activities = []
                    for k, v in off.items():
                        act = (v or {}).get("Activity") or {}
                        stages = [s.get("Value") for s in ((v or {}).get("Stages") or []) if isinstance(s, dict)]
                        activities.append({"key": k, "stageName": act.get("StageName", ""), "tip": act.get("Tip", ""), "stages": stages[:6]})
                    return {
                        "ok": True,
                        "completed": res.get("completed"),
                        "revision": res.get("revision"),
                        "coreRevision": res.get("coreRevision"),
                        "activities": activities,
                    }
                return res
            return {"ok": False, "error": "用法: resource status | check | update | hot-update [client]"}

        if cmd == "overrides":
            sub = rest[0].lower() if rest else "get"
            if sub == "get":
                return await self.gw.get("/api/v1/overrides/tasks")
            if sub == "merge" and len(rest) >= 2:
                tasks_obj = json.loads(rest[1])
                return await self.gw.post("/api/v1/overrides/tasks", {"mode": "merge", "enabled": True, "tasks": tasks_obj})
            if sub == "delete" and len(rest) >= 2:
                return await self.gw.post("/api/v1/overrides/tasks", {"mode": "merge", "enabled": True, "deleteKeys": rest[1:]})
            return {"ok": False, "error": "用法: overrides get | merge '<json>' | delete <key...>"}

        if cmd == "game":
            sub = rest[0].lower() if rest else ""
            client = rest[1] if len(rest) >= 2 else DEFAULT_CLIENT
            if sub == "launch":
                return await self.gw.post("/api/v1/game/launch", {"clientType": client})
            if sub == "close":
                return await self.gw.post("/api/v1/game/close", {"clientType": client})
            return {"ok": False, "error": "用法: game launch [client] | close [client]"}

        if cmd == "settings":
            sub = rest[0].lower() if rest else "get"
            if sub == "get":
                return await self.gw.get("/api/v1/settings")
            if sub == "set":
                p = _SilentArgumentParser(add_help=False)
                p.add_argument("--run-mode", choices=["BACKGROUND", "FOREGROUND"], default=None)
                ns = p.parse_args(rest[1:])
                body = {"runMode": ns.run_mode} if ns.run_mode else {}
                return await self.gw.patch("/api/v1/settings", body)
            return {"ok": False, "error": "用法: settings get | set --run-mode BACKGROUND|FOREGROUND"}

        if cmd == "copilot":
            if not rest:
                return {"ok": False, "error": "用法: copilot search|inspect|auto ..."}
            sub = rest[0].lower()
            if sub == "search":
                p = _SilentArgumentParser(add_help=False)
                p.add_argument("keyword", nargs="?", default="")
                p.add_argument("--level", default="")
                p.add_argument("--operator", default="")
                p.add_argument("--raid", action="store_true")
                p.add_argument("--limit", type=int, default=10)
                ns = p.parse_args(rest[1:])
                res = await self.gw.get(
                    "/api/v1/copilot/search",
                    {"keyword": ns.keyword, "level": ns.level, "operator": ns.operator, "limit": ns.limit},
                )
                if ns.raid and res.get("ok") and isinstance(res.get("items"), list):
                    raid_items = [
                        it for it in res["items"]
                        if any(w in (str(it.get("title") or "") + " " + str(it.get("stageName") or "")) for w in ("突袭", "难", "EX", "通用", "均可"))
                    ]
                    if raid_items:
                        res = dict(res, items=raid_items)
                return res
            if sub == "inspect" and len(rest) >= 2:
                return await self.gw.post("/api/v1/copilot/inspect", {"code": rest[1]})
            if sub in ("auto", "run"):
                p = _SilentArgumentParser(add_help=False)
                p.add_argument("source")
                p.add_argument("--raid", action="store_true")
                p.add_argument("--times", type=int, default=1)
                p.add_argument("--client", default=DEFAULT_CLIENT)
                p.add_argument("--support", action="store_true")
                p.add_argument("--ignore-requirements", "--ignore-req", dest="ignore_req", action="store_true")
                p.add_argument("--use-sanity-potion", action="store_true")
                p.add_argument("--no-formation", action="store_true")
                p.add_argument("--no-wakeup", action="store_true")
                p.add_argument("--nav-task", dest="nav_tasks", action="append", default=[])
                p.add_argument("--nav-activity", default="")
                p.add_argument("--nav-zone", default="")
                p.add_argument("--stage-code", default="")
                p.add_argument("--force", action="store_true")
                ns = p.parse_args(rest[1:])
                body: dict[str, Any] = {
                    "raid": ns.raid,
                    "times": max(1, ns.times),
                    "clientType": ns.client,
                    "formation": not ns.no_formation,
                    "support": ns.support,
                    "ignoreRequirements": ns.ignore_req,
                    "useSanityPotion": ns.use_sanity_potion,
                    "wakeup": not ns.no_wakeup,
                    "force": ns.force,
                }
                if ns.nav_tasks:
                    body["navTasks"] = list(ns.nav_tasks)
                if ns.nav_activity:
                    body["navActivity"] = ns.nav_activity
                if ns.nav_zone:
                    body["navZone"] = ns.nav_zone
                if ns.stage_code:
                    body["stageCode"] = ns.stage_code
                if ns.source.startswith("/"):
                    body["savedPath"] = ns.source
                else:
                    body["code"] = ns.source
                return await self._start_chain("/api/v1/ext/copilot/auto", body, should_wait)
            return {"ok": False, "error": f"未知 copilot 子命令: {sub}"}

        if cmd == "raw":
            if not rest:
                return {"ok": False, "error": "用法: raw <MaaTaskType> '<json>' [--client Bilibili] [--force]"}
            p = _SilentArgumentParser(add_help=False)
            p.add_argument("task_type")
            p.add_argument("params_json", nargs="?", default="{}")
            p.add_argument("--client", default=DEFAULT_CLIENT)
            p.add_argument("--force", action="store_true")
            ns = p.parse_args(rest)
            parsed_params = json.loads(ns.params_json) if ns.params_json else {}
            if ns.task_type.lower() == "fight" and (
                not isinstance(parsed_params, dict)
                or {
                    "stage1",
                    "hasTimesLimited",
                    "maxTimes",
                    "useMedicine",
                    "useStone",
                    "useExpiringMedicine",
                    "config",
                    "params",
                }.intersection(parsed_params)
            ):
                return {
                    "ok": False,
                    "error": "未开战。raw Fight 使用 stage、times、medicine、stone；使用 stage1 等界面字段请改用 run --tasks-json 的 params。",
                }
            return await self._start_chain(
                "/api/v1/raw",
                {"type": ns.task_type, "params": parsed_params, "clientType": ns.client, "force": ns.force},
                should_wait,
            )

        if cmd == "run":
            try:
                payload = self._parse_run_subcommand(rest)
            except ValueError as exc:
                return {"ok": False, "error": f"未启动任务：{exc}"}
            return await self._start_chain("/api/v1/run", payload, should_wait)

        return {"ok": False, "error": f"不支持的 meow 子命令: {cmd}"}

    def _parse_run_subcommand(self, rest: list[str]) -> dict[str, Any]:
        preset = rest[0].lower() if rest and not rest[0].startswith("-") else ""
        if preset == "daily":
            p = _SilentArgumentParser(add_help=False)
            p.add_argument("--stage", default="")
            p.add_argument("--times", type=int, default=None)
            p.add_argument("--medicine", type=int, default=0)
            p.add_argument("--client", default=DEFAULT_CLIENT)
            p.add_argument("--no-wakeup", action="store_true")
            p.add_argument("--no-recruit", action="store_true")
            p.add_argument("--no-infrast", action="store_true")
            p.add_argument("--no-fight", action="store_true")
            p.add_argument("--no-mall", action="store_true")
            p.add_argument("--no-award", action="store_true")
            p.add_argument("--force", action="store_true")
            ns = p.parse_args(rest[1:])
            tasks: list[dict[str, Any]] = []
            if not ns.no_wakeup:
                tasks.append({"type": "WakeUp", "params": {"clientType": ns.client}})
            if not ns.no_recruit:
                tasks.append({"type": "Recruit", "params": {}})
            if not ns.no_infrast:
                tasks.append({"type": "Infrast", "params": {}})
            if not ns.no_fight:
                fp: dict[str, Any] = {}
                if ns.stage:
                    fp["stage1"] = ns.stage
                if ns.times is not None:
                    fp["hasTimesLimited"] = True
                    fp["maxTimes"] = ns.times
                if ns.medicine > 0:
                    fp["useMedicine"] = True
                    fp["medicineNumber"] = ns.medicine
                tasks.append({"type": "Fight", "params": fp})
            if not ns.no_mall:
                tasks.append({"type": "Mall", "params": {}})
            if not ns.no_award:
                tasks.append({"type": "Award", "params": {}})
            return {"tasks": tasks, "clientType": ns.client, "force": ns.force, "label": "agent-daily"}

        if preset == "fight":
            p = _SilentArgumentParser(add_help=False)
            p.add_argument("--stage", required=True)
            p.add_argument("--times", type=int, default=None)
            p.add_argument("--medicine", type=int, default=0)
            p.add_argument("--client", default=DEFAULT_CLIENT)
            p.add_argument("--no-wakeup", action="store_true")
            p.add_argument("--force", action="store_true")
            ns = p.parse_args(rest[1:])
            fp = {"stage1": ns.stage}
            if ns.times is not None:
                fp["hasTimesLimited"] = True
                fp["maxTimes"] = ns.times
            if ns.medicine > 0:
                fp["useMedicine"] = True
                fp["medicineNumber"] = ns.medicine
            tasks = [] if ns.no_wakeup else [{"type": "WakeUp", "params": {"clientType": ns.client}}]
            tasks.append({"type": "Fight", "params": fp})
            return {"tasks": tasks, "clientType": ns.client, "force": ns.force, "label": f"agent-fight-{ns.stage}"}

        if preset == "scan":
            p = _SilentArgumentParser(add_help=False)
            p.add_argument("--operbox", action="store_true")
            p.add_argument("--depot", action="store_true")
            p.add_argument("--client", default=DEFAULT_CLIENT)
            p.add_argument("--no-wakeup", action="store_true")
            p.add_argument("--force", action="store_true")
            ns = p.parse_args(rest[1:])
            ob = ns.operbox or (not ns.operbox and not ns.depot)
            tasks = [] if ns.no_wakeup else [{"type": "WakeUp", "params": {"clientType": ns.client}}]
            tasks.append(
                {
                    "type": "UserDataUpdate",
                    "params": {"updateOperBox": ob, "updateDepot": ns.depot, "triggerInterval": "EVERY_TIME"},
                }
            )
            return {"tasks": tasks, "clientType": ns.client, "force": ns.force, "label": "agent-scan"}

        p = _SilentArgumentParser(add_help=False)
        p.add_argument("--profile", default=None)
        p.add_argument("--tasks-json", default="")
        p.add_argument("--client", default=DEFAULT_CLIENT)
        p.add_argument("--force", action="store_true")
        ns = p.parse_args(rest)
        body: dict[str, Any] = {"clientType": ns.client, "force": ns.force, "label": "agent-run"}
        if ns.tasks_json:
            parsed = json.loads(ns.tasks_json)
            tasks = [parsed] if isinstance(parsed, dict) else parsed
            if not isinstance(tasks, list) or not tasks:
                raise ValueError("--tasks-json 需要非空任务对象或数组。")
            for task in tasks:
                if (
                    not isinstance(task, dict)
                    or not isinstance(task.get("type"), str)
                    or not task["type"].strip()
                ):
                    raise ValueError("任务需要 type 字段。")
                # The phone's ad-hoc endpoint silently ignores profile-style config.
                # Never let a discarded stage fall back to the last battle.
                from_profile = "config" in task
                if from_profile:
                    if "params" in task:
                        raise ValueError("同一任务不能混用 config 和 params，请只保留 params。")
                    task["params"] = task.pop("config")
                params = task.get("params", {})
                if not isinstance(params, dict):
                    raise ValueError("任务 params 必须是 JSON 对象。")
                if from_profile and any(
                    params.get(flag)
                    for flag in (
                        "useMedicine",
                        "useStone",
                        "useExpiringMedicine",
                        "useExpireMedicineForActivityV2",
                    )
                ):
                    raise ValueError(
                        "不能自动启用配置中的药或源石。确认有用户明确授权后才可在 params 中指定消耗。"
                    )
                if task["type"].strip().lower() == "fight":
                    if {"stage", "times", "medicine", "stone", "params", "config"}.intersection(params):
                        raise ValueError(
                            "Fight 的 params 请用 stage1、hasTimesLimited、maxTimes、useMedicine 和 useStone。"
                        )
                    if {"stage", "stage1", "times", "maxTimes", "hasTimesLimited"}.intersection(task):
                        raise ValueError("Fight 关卡和次数必须写在 params 内，不能放在任务顶层。")
                    if "maxTimes" in params and params.get("hasTimesLimited") is not True:
                        raise ValueError("指定 maxTimes 时请同时设置 hasTimesLimited=true，防止次数限制失效。")
                    if params.get("hasTimesLimited") and (
                        type(params.get("maxTimes")) is not int or params["maxTimes"] < 1
                    ):
                        raise ValueError("限制次数时请指定正整数 maxTimes。")
            body["tasks"] = tasks
        elif ns.profile:
            body["profile"] = ns.profile
        return body

    # ------------------------------------------------------------ 构造自主 MAA Sub-Agent 工具集
    def _build_subagent_toolset(self, origin: str, provider_id: str) -> ToolSet:
        async def _tool_meow(event: AstrMessageEvent, command: str, wait: bool = False) -> str:
            self._agent_status = f"执行 CLI: meow {command[:60]}" + (" (等待完成)" if wait else "")
            try:
                res = await self._exec_meow_cli(command, wait=bool(wait))
            except Exception as e:  # noqa: BLE001
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            return json.dumps(res, ensure_ascii=False)[:6000]

        async def _tool_copilot_match(
            event: AstrMessageEvent,
            stage: str,
            raid: bool = False,
            limit: int = 10,
        ) -> str:
            self._agent_status = f"按干员箱匹配 {stage}{'（突袭）' if raid else ''} 作业..."
            self._record_step(f"copilot_match {stage}")
            operbox = await self.gw.get("/api/v1/data/operbox")
            owned = (operbox.get("data") or {}).get("owned") or []

            # 支持直接传入神秘代码 prts://12345 对干员箱做精确体检
            if re.match(r"^(?:prts://|maa://)\d+$", (stage or "").strip(), re.IGNORECASE):
                fetched = await self.gw.post("/api/v1/ext/copilot/fetch_and_save", {"code": stage.strip()})
                if not fetched.get("ok"):
                    return json.dumps({"ok": False, "error": fetched.get("error")}, ensure_ascii=False)
                cand = score_copilot_against_operbox(
                    code=fetched.get("code") or stage.strip(),
                    copilot_id=int(fetched.get("id") or 0),
                    saved_path=str(fetched.get("savedPath") or ""),
                    data=fetched.get("data") or {},
                    owned_opers=owned,
                    want_raid=bool(raid),
                )
                return json.dumps(
                    {
                        "ok": True,
                        "stage": cand.stage_name or stage,
                        "raid": bool(raid),
                        "operboxSynced": bool(owned),
                        "ownedCount": len(owned),
                        "candidates": [cand.to_summary()],
                    },
                    ensure_ascii=False,
                )

            req_limit = max(5, min(int(limit or 10) * 2, 24))
            search_res = await self.gw.get(
                "/api/v1/copilot/search",
                {"level": stage, "limit": req_limit, "orderBy": "hot"},
            )
            if not search_res.get("ok"):
                return json.dumps({"ok": False, "error": search_res.get("error")}, ensure_ascii=False)

            raw_items = search_res.get("items") or []
            if not raw_items:
                kw_res = await self.gw.get(
                    "/api/v1/copilot/search",
                    {"keyword": stage, "limit": req_limit, "orderBy": "hot"},
                )
                if kw_res.get("ok"):
                    raw_items = kw_res.get("items") or []
            matched = [it for it in raw_items if stage_matches_query(stage, it.get("stageName", ""), it.get("title", ""))]
            if not matched:
                matched = raw_items[:8]

            scored: list[CopilotCandidate] = []
            for it in matched[: max(3, min(int(limit or 10), 12))]:
                c_code = str(it.get("code") or "")
                if not c_code:
                    continue
                fetched = await self.gw.post("/api/v1/ext/copilot/fetch_and_save", {"code": c_code})
                if not fetched.get("ok"):
                    continue
                scored.append(
                    score_copilot_against_operbox(
                        code=fetched.get("code") or c_code,
                        copilot_id=int(fetched.get("id") or 0),
                        saved_path=str(fetched.get("savedPath") or ""),
                        data=fetched.get("data") or {},
                        owned_opers=owned,
                        want_raid=bool(raid),
                        likes=int(it.get("like") or 0),
                        views=int(it.get("views") or 0),
                    )
                )
            scored.sort(key=lambda c: c.score, reverse=True)
            out = {
                "ok": True,
                "stage": stage,
                "raid": bool(raid),
                "operboxSynced": bool(owned),
                "ownedCount": len(owned),
                "candidates": [c.to_summary() for c in scored[:6]],
                "tip": (
                    "operboxSynced=false，建议先执行 meow('run scan --operbox', wait=true) 同步干员箱再筛选。"
                    if not owned
                    else "可直接挑第一条缺口为 0 或 needSupport=true 的作业执行 meow('copilot auto <code> [--raid] [--support]', wait=true)。"
                ),
            }
            return json.dumps(out, ensure_ascii=False)

        # Scope retries to this worker, not to the account or the next task.
        last_tap = None
        tap_count = 0
        last_preview = None

        async def _observe_screen(question: str, *, after_touch: bool) -> mcp_types.CallToolResult:
            nonlocal last_preview, tap_count
            self._agent_status = "正在核实操作后的画面" if after_touch else "正在查看虚拟屏画面"
            prefix = "触控已提交一次，" if after_touch else ""
            try:
                img_bytes, err = await asyncio.wait_for(self.gw.get_bytes("/api/v1/screenshot"), timeout=12)
            except asyncio.TimeoutError:
                img_bytes, err = None, "超时"
            if not img_bytes:
                tip = "只补看 see_screen，不要重复点击。" if after_touch else ""
                return mcp_types.CallToolResult(
                    content=[mcp_types.TextContent(type="text", text=f"{prefix}虚拟屏截图失败（{err}）。{tip}")]
                )
            w, h = _jpeg_size(img_bytes)
            b64 = base64.b64encode(img_bytes).decode("ascii")

            if last_tap is not None:
                # Ignore minor JPEG noise and animation. A new page at the same
                # button coordinates permits another tap without inheriting retries.
                try:
                    from PIL import Image

                    with Image.open(BytesIO(img_bytes)) as frame:
                        frame.draft("L", (32, 18))
                        preview = frame.convert("L").resize((32, 18)).tobytes()
                    if last_preview and sum(abs(a - b) for a, b in zip(preview, last_preview)) > 4 * len(
                        preview
                    ):
                        tap_count = 1 if after_touch else 0
                    last_preview = preview
                except (ImportError, OSError, ValueError):
                    last_preview = None

            # After a touch, keep compact observations in the worker history.
            # A direct screen request, or a failed visual read, retains the image.
            vision_desc = ""
            if provider_id:
                try:
                    vresp = await asyncio.wait_for(
                        self.context.llm_generate(
                            chat_provider_id=provider_id,
                            prompt=(
                                f"你是明日方舟视觉观察员。画面 {w}x{h} 像素，左上角为 (0,0)。"
                                f"简明回答：{question}\n"
                                "只列看清的界面、状态、物品数量及相关按钮中心像素坐标 (x,y)。"
                                "区分已领取和待领取；尚在加载或看不清时明确说明，不要猜测。"
                            ),
                            image_urls=[f"data:image/jpeg;base64,{b64}"],
                        ),
                        timeout=60,
                    )
                    vision_desc = (getattr(vresp, "completion_text", "") or "").strip()
                except Exception as e:  # noqa: BLE001
                    logger.warning("see_screen auxiliary vision failed: %s", e)

            summary = f"{prefix}最新虚拟屏画面（{w}x{h} 像素）。"
            if vision_desc:
                summary += f"\n画面观察结论：{vision_desc[:1400]}"
            if len(vision_desc) > 1400:
                summary += "\n解读较长，完整画面见附图。"
            content = [mcp_types.TextContent(type="text", text=summary)]
            if not after_touch or not vision_desc or len(vision_desc) > 1400:
                content.append(mcp_types.ImageContent(type="image", data=b64, mimeType="image/jpeg"))
            return mcp_types.CallToolResult(content=content)

        async def _tool_see_screen(
            event: AstrMessageEvent,
            question: str = "当前界面、异常提示和关键按钮的像素坐标是什么？",
        ) -> mcp_types.CallToolResult:
            self._record_step("see_screen")
            return await _observe_screen(question, after_touch=False)

        async def _tool_touch(
            event: AstrMessageEvent,
            action: str = "tap",
            x: float | None = None,
            y: float | None = None,
            x2: float | None = None,
            y2: float | None = None,
            duration_ms: int = 350,
            key: str = "",
            normalized: bool = False,
            wait_sec: float = 1.5,
            question: str = "",
            observe: bool = True,
        ) -> str | mcp_types.CallToolResult:
            nonlocal last_tap, tap_count, last_preview
            action = action.strip().lower()
            tap = (x, y, normalized) if action == "tap" else None
            if tap is not None and tap == last_tap and tap_count >= 3:
                return json.dumps(
                    {
                        "ok": False,
                        "blocked": True,
                        "error": "同位置已连续点击 3 次，未确认画面变化。本次未点击。请只读核实后换路径，仍无进展则停止。",
                    },
                    ensure_ascii=False,
                )
            self._agent_status = f"虚拟屏操作: {action} ({x},{y})"
            self._record_step(f"touch {action}")
            body: dict[str, Any] = {
                "action": action,
                "x": x,
                "y": y,
                "x2": x2,
                "y2": y2,
                "durationMs": int(duration_ms or 350),
                "key": key,
                "normalized": bool(normalized),
            }
            try:
                res = await asyncio.wait_for(self.gw.post("/api/v1/ext/input", body), timeout=20)
            except asyncio.TimeoutError:
                return json.dumps(
                    {"ok": False, "error": "触控响应超时，动作可能已执行。先用 see_screen 核实，不要重发。"},
                    ensure_ascii=False,
                )
            if not res.get("ok"):
                return json.dumps(res, ensure_ascii=False)
            self._operated = True
            if tap != last_tap:
                tap_count, last_preview = 0, None
            last_tap = tap
            if tap is not None:
                tap_count += 1
            if wait_sec and wait_sec > 0:
                await asyncio.sleep(min(float(wait_sec), 5.0))
            if not observe or (not wait_sec and not question):
                return json.dumps(res, ensure_ascii=False)
            return await _observe_screen(
                question or "核实操作后的页面、弹窗、可领取状态和下一步入口坐标。",
                after_touch=True,
            )

        async def _tool_nav_template(
            event: AstrMessageEvent,
            action: str = "get",
            tasks_json: str = "",
            delete_keys: list[str] | None = None,
        ) -> str:
            self._agent_status = f"更新 MaaCore 原生导航模板 ({action})..."
            self._record_step(f"nav_template {action}")
            act = (action or "get").strip().lower()
            if act == "get":
                res = await self.gw.get("/api/v1/overrides/tasks")
                return json.dumps(res, ensure_ascii=False)[:6000]
            if act in ("merge", "replace"):
                parsed = json.loads(tasks_json) if tasks_json else {}
                if not isinstance(parsed, dict):
                    return json.dumps({"ok": False, "error": "tasks_json 必须是 JSON 对象"}, ensure_ascii=False)
                res = await self.gw.post(
                    "/api/v1/overrides/tasks",
                    {"mode": act, "enabled": True, "tasks": parsed},
                )
                return json.dumps(res, ensure_ascii=False)
            if act == "delete":
                res = await self.gw.post(
                    "/api/v1/overrides/tasks",
                    {"mode": "merge", "enabled": True, "deleteKeys": list(delete_keys or [])},
                )
                return json.dumps(res, ensure_ascii=False)
            return json.dumps({"ok": False, "error": f"未知 action: {action}（支持 get/merge/replace/delete）"}, ensure_ascii=False)

        async def _tool_asst_diag(event: AstrMessageEvent, lines: int = 800) -> str:
            self._record_step("asst_diag")
            res = await self.gw.get("/api/v1/ext/asst_diag", {"lines": int(lines or 800)})
            return json.dumps(res, ensure_ascii=False)

        ts = ToolSet()
        ts.add_tool(
            FunctionTool(
                name="meow",
                description=(
                    "执行 MAA-Meow CLI 命令。支持子命令："
                    "doctor / status / caps [Type] / "
                    "run daily|fight|scan|--profile|--tasks-json（任务结构为 type + params） / "
                    "raw <MaaTaskType> '<json>' / "
                    "copilot search|inspect|auto <code_or_path> [--raid] [--times N] [--support] [--ignore-requirements] [--use-sanity-potion] [--nav-task T] [--nav-activity 活动名] [--nav-zone EX页签名] [--stage-code 关代号] / "
                    "data operbox [--rarity N] [--query 干员名] / data depot [--top N] / "
                    "logs [--tail N] / profile list|switch / schedule list|enable|disable / resource status|check|update|hot-update / overrides get|merge|delete / game launch|close / stop [--close-game]。"
                    "耗时命令设 wait=true。已有任务使用 wait --timeout 3600 继续等待，单位秒，不要重复启动。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "meow 子命令与参数，例如 'copilot auto prts://112620 --raid' 或 'run scan --operbox'"},
                        "wait": {"type": "boolean", "description": "是否阻塞等到任务跑完并核验真实成败，默认 false；执行类命令建议 true"},
                    },
                    "required": ["command"],
                },
                handler=_tool_meow,
                execution_timeout=TOOL_TIMEOUT_SECONDS,
            )
        )
        ts.add_tool(
            FunctionTool(
                name="copilot_match",
                description="一键搜索指定关卡的 PRTS 作业、下载落盘并结合当前干员箱精确打分排序，返回每份作业的缺口干员、练度差距、是否需助战与本地路径。",
                parameters={
                    "type": "object",
                    "properties": {
                        "stage": {"type": "string", "description": "关卡代号，如 UR-EX-8、12-17"},
                        "raid": {"type": "boolean", "description": "是否筛选突袭作业，默认 false"},
                        "limit": {"type": "number", "description": "拉取评测的候选作业数量，默认 10"},
                    },
                    "required": ["stage"],
                },
                handler=_tool_copilot_match,
                execution_timeout=120.0,
            )
        )
        ts.add_tool(
            FunctionTool(
                name="see_screen",
                description="只读查看虚拟屏原图。用于首次定位、画面仍在加载或确需复核细节时。touch 已返回清晰观察结果时不必重复调用。",
                parameters={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "希望重点观察画面的什么信息"},
                    },
                },
                handler=_tool_see_screen,
                execution_timeout=90.0,
            )
        )
        ts.add_tool(
            FunctionTool(
                name="nav_template",
                description=(
                    "读写并热重载 MaaCore 原生导航模板（overrides/resource/tasks/tasks.json，自动启用 tasksOverrideEnabled 并热重载）。"
                    "息屏黑屏状态下 100% 原生运行！可为任意新活动/EX 关写入 OcrDetect / ClickSelf / ClickRect / Swipe 导航节点，再用 copilot auto --nav-task 执行。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "get（查看）/ merge（合并写入并热重载）/ replace / delete"},
                        "tasks_json": {"type": "string", "description": "标准 MaaCore 任务覆盖 JSON 对象字符串（action=merge/replace 时提供）"},
                        "delete_keys": {"type": "array", "items": {"type": "string"}, "description": "要删除的任务节点名列表（action=delete 时提供）"},
                    },
                    "required": ["action"],
                },
                handler=_tool_nav_template,
                execution_timeout=30.0,
            )
        )
        ts.add_tool(
            FunctionTool(
                name="touch",
                description=(
                    "操作后台虚拟屏一次，默认同轮返回操作后的画面解读。用 question 写清要核实的内容和下一步需要的按钮坐标。"
                    "结果清晰时不要紧接着调用 see_screen。观察失败只能补看图，不能重发点击。进关优先用原生导航。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "动作类型：tap（点击）/ swipe（滑动）/ key（按键，如 BACK）"},
                        "x": {"type": "number", "description": "起点 X 坐标（默认 0~1280 像素；若 normalized=true 则为 0~1000 比例）"},
                        "y": {"type": "number", "description": "起点 Y 坐标（默认 0~720 像素；若 normalized=true 则为 0~1000 比例）"},
                        "x2": {"type": "number", "description": "swipe 终点 X 坐标"},
                        "y2": {"type": "number", "description": "swipe 终点 Y 坐标"},
                        "duration_ms": {"type": "number", "description": "swipe 滑动时长毫秒，默认 350"},
                        "key": {"type": "string", "description": "action=key 时的键名，如 BACK"},
                        "normalized": {"type": "boolean", "description": "是否使用 0~1000 归一化坐标，默认 false（直接用 1280x720 像素）"},
                        "wait_sec": {"type": "number", "description": "操作后等待界面过渡秒数，默认 1.5"},
                        "question": {"type": "string", "description": "操作后要查看的内容，例如奖励清单、下一页入口坐标。"},
                        "observe": {"type": "boolean", "description": "默认 true，触控后直接看图。false 或 wait_sec=0 且无 question 时只执行动作。"},
                    },
                    "required": ["action"],
                },
                handler=_tool_touch,
                execution_timeout=120.0,
            )
        )
        ts.add_tool(
            FunctionTool(
                name="asst_diag",
                description="提取 MAA 底层 asst.log 最近一次任务链的深层错误日志（TaskChainError / noStageTemplate / stageSwipeCount / 连续识别失败目标）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "lines": {"type": "number", "description": "读取尾部行数，默认 800"},
                    },
                },
                handler=_tool_asst_diag,
                execution_timeout=30.0,
            )
        )
        return ts

    # ------------------------------------------------------------ 启动后台自主 MAA Sub-Agent
    def _cancel_agent(self) -> None:
        if self._agent_task and not self._agent_task.done():
            self._agent_task.cancel()
        self._agent_task = None
        self._worker_hooks = None
        self._agent_status = ""
        self._pending_log_id = None
        self._pending_nodes.clear()

    async def _run_worker(self, event: AstrMessageEvent, goal: str, force: bool) -> str:
        """Execute the independent agent without issuing any chat messages."""
        origin = event.unified_msg_origin
        if force:
            await self.gw.post("/api/v1/stop", {"closeGame": False})
            await asyncio.sleep(1.0)
        provider_id = await self.context.get_current_chat_provider_id(origin)
        try:
            limit = int(self._plugin_config.get("agent_max_steps", DEFAULT_AGENT_MAX_STEPS))
        except (TypeError, ValueError, OverflowError):
            limit = DEFAULT_AGENT_MAX_STEPS
        limit = max(MIN_AGENT_STEPS, min(MAX_AGENT_STEPS, limit))
        hooks = _WorkerHooks(limit)
        self._worker_hooks = hooks
        try:
            resp = await self.context.tool_loop_agent(
                event=event,
                chat_provider_id=provider_id,
                prompt=(
                    f"用户目标：{goal}\n\n"
                    "请全程在后台静默规划并完整执行，遇错自行截屏查日志排障。"
                    "全部完成后只输出极简中文内部结果要点（供主聊天 LLM 转述用户），不要写流水账。"
                ),
                system_prompt=MAA_SUBAGENT_SYSTEM_PROMPT,
                tools=self._build_subagent_toolset(origin, provider_id),
                max_steps=limit,
                agent_hooks=hooks,
                tool_call_timeout=TOOL_TIMEOUT_SECONDS,
            )
        finally:
            if self._worker_hooks is hooks:
                self._worker_hooks = None
                if hooks.end_reason == "max_steps":
                    self._exhausted_steps = limit
            logger.info(
                "MAA worker ended: reason=%s tool_rounds=%d max_steps=%d",
                hooks.end_reason,
                hooks.tool_rounds,
                limit,
            )
        return (getattr(resp, "completion_text", "") or "").strip()

    async def _run_autonomous_agent(self, event: AstrMessageEvent, goal: str, force: bool) -> None:
        self._agent_steps = []
        self._exhausted_steps = None
        self._pending_log_id = None
        self._pending_nodes.clear()
        self._last_outcome = None
        self._operated = False
        self._agent_status = f"初始化自主代理：{goal[:40]}"
        try:
            try:
                final_text = await self._run_worker(event, goal, force)
            except Exception as exc:
                logger.exception("MAA worker failed")
                final_text = f"后台模型异常（{type(exc).__name__}），未确认的步骤不能视为已完成。"

            # A provider failure or early return does not cancel a submitted phone job.
            # Reattach only to our own submission. Never replay a billable action.
            while self._pending_log_id is not None:
                self._agent_status = "手机任务已提交，等待实际结算"
                outcome = await self._wait_for_completion(self._pending_log_id, attached=True)
                if outcome.get("timedOut") and outcome.get("inProgress"):
                    continue
                self._last_outcome = outcome
                self._pending_log_id = None
                if self._exhausted_steps is None:
                    final_text = "后台模型提前退出，以下为手机实际结果，请勿推断其他步骤已完成。"
            outcome = self._last_outcome
            is_err = not final_text or any(
                k in final_text for k in ("失败", "未能", "阻塞", "理智不足", "未解锁", "出错", "模型异常")
            )
            if outcome:
                facts = [outcome.get("progress"), outcome.get("summary"), *(outcome.get("errors") or [])]
                verified = "\n".join(str(x) for x in facts if x)
                if verified:
                    final_text = f"手机记录（优先采用）：{verified[:1400]}\n{final_text}"
                is_err = is_err or not outcome["ok"]
            if self._exhausted_steps is not None:
                is_err = True
                final_text = f"达到 MAA 后台代理 {self._exhausted_steps} 轮上限，未核实的事项仍待处理。\n{final_text}"
            self._agent_status = "本轮执行已结束，正在汇总结果"
            screenshot = ""
            if self._operated and not re.search(
                r"(?:不要|不必|不用|无需|禁止|不)(?:再)?(?:返图|发图|截图|发截图)", goal
            ):
                try:
                    screenshot = await asyncio.wait_for(self._send_final_screen(event), timeout=30)
                except asyncio.TimeoutError:
                    screenshot = "结束截图发送超时，无法确认送达。"
            await self._handoff_to_main_llm(
                event,
                task_name=goal,
                internal_result=final_text or "没有收到后台执行结果，请勿声称已完成。",
                is_error=is_err,
                tool_name="maa_agent",
                task_finished=True,
                screenshot_result=screenshot,
            )
        except asyncio.CancelledError:
            logger.info("maa autonomous agent cancelled: %s", goal)
        except Exception as e:  # noqa: BLE001
            logger.exception("maa autonomous agent failed")
            await self._handoff_to_main_llm(
                event,
                task_name=goal,
                internal_result=f"后台执行出现内部异常（{type(e).__name__}: {e}），任务未完成。",
                is_error=True,
                tool_name="maa_agent",
                task_finished=True,
            )
        finally:
            if self._agent_task is asyncio.current_task():
                self._agent_status = ""

    # ------------------------------------------------------------ 暴露给主 Agent（小赤羽）的极简高层工具
    @filter.llm_tool(name="maa_agent")
    async def tool_maa_agent(
        self,
        event: AstrMessageEvent,
        goal: str,
        force: bool = False,
    ) -> str:
        """【MAA 明日方舟总控入口】将用户的任何明日方舟自动化需求全权委派给独立的后台自主 MAA 代理静默执行。
        无论是清日常、抄作业（普通/突袭）、查干员/仓库并按缺口刷图、公招计算、定时管理，还是排查报错并自动修复重跑，
        全部直接调用这一个工具，把用户完整目标原话传给 goal 即可！
        后台代理全程静默执行，完成后会再唤醒你由你精简总结必要结果告诉用户。
        注意：本工具返回值仅供你内部参考，请用自己自然简短的话回复用户，切勿转发插件原文或内部状态。

        Args:
            goal(string): 用户的完整需求描述，尽量保留所有细节（关卡、普通/突袭、次数、是否允许吃理智药、神秘代码、客户端等）。
            force(boolean): 若当前已有 MAA 代理在执行，是否中断旧任务改跑新目标，默认 false。
        """
        if not self._is_admin(event):
            return self._deny_msg(event)
        if _is_receipt(event):
            return "本轮仅汇报结果，不能重复下发 MAA 任务。"
        goal = (goal or "").strip()
        if not goal:
            return "缺少具体目标，请先向用户确认需要 MAA 执行什么任务。"
        if self._agent_task and not self._agent_task.done() and not force:
            return (
                f"后台已有 MAA 任务运行中（{self._agent_status}）。"
                "如需中断改跑新任务，请传 force=true 或先调用 maa_stop。"
            )
        if force:
            self._cancel_agent()
        if getattr(event, "source", None) == "cron":
            event.set_extra("_maa_dispatch", "accepted")
        self._dispatch_failures.pop((event.unified_msg_origin, event.get_sender_id()), None)
        self._agent_task = asyncio.create_task(self._run_autonomous_agent(event, goal, force=bool(force)))
        return f"已在后台静默启动 MAA 任务：「{goal}」。完成后会自动唤醒你总结必要结果。"

    @filter.llm_tool(name="maa_status")
    async def tool_status(self, event: AstrMessageEvent) -> str:
        """快速查看后台 MAA 自主代理当前进度与 MAA-Meow 运行状态（仅供你内部参考，请只提炼必要信息自然回答用户，不要粘贴原始状态文本）。"""
        if not self._is_admin(event):
            return self._deny_msg(event)
        if getattr(event, "source", None) == "cron" and event.get_extra("_maa_dispatch") != "accepted":
            event.set_extra("_maa_dispatch", "checked")
        text = await self._status_text()
        issue = self._dispatch_failures.get((event.unified_msg_origin, event.get_sender_id()))
        return f"{issue}\n{text}" if issue else text

    @filter.llm_tool(name="maa_screenshot")
    async def tool_screenshot(self, event: AstrMessageEvent) -> str:
        """立即抓取手机 MAA 后台虚拟屏当前游戏画面（仅发纯图给用户，插件不发任何文字，由你简短说明即可）。"""
        if not self._is_admin(event):
            return self._deny_msg(event)
        if _is_receipt(event):
            return "本轮回执已处理返图策略，请勿重复发送。"
        if self._agent_task and not self._agent_task.done():
            return "后台任务进行中，结束时才自动返图。请用 maa_status 查询文字进度。"
        img_bytes, err = await self.gw.get_bytes("/api/v1/screenshot")
        if not img_bytes:
            return f"截屏失败（内部原因：{err}），请简短告知用户当前拿不到画面。"
        if not await self._send_image_only(event.unified_msg_origin, img_bytes):
            return "截图已获取，但发送失败，请告知用户未能返图。"
        return "已向用户发出当前画面截图（纯图无文字）。"

    @filter.llm_tool(name="maa_stop")
    async def tool_stop(self, event: AstrMessageEvent, close_game: bool = False) -> str:
        """立即停止后台 MAA 自主代理与手机上正在运行的 MAA 任务（仅供你内部参考，请简短自然告知用户）。

        Args:
            close_game(boolean): 停止后是否同时关闭后台虚拟屏游戏，默认 false。
        """
        if not self._is_admin(event):
            return self._deny_msg(event)
        if _is_receipt(event):
            return "本轮仅汇报结果，不能停止 MAA 任务。"
        self._cancel_agent()
        res = await self.gw.post("/api/v1/stop", {"closeGame": bool(close_game)})
        if not res.get("ok"):
            return f"停止失败（内部原因：{res.get('error') or res}）。"
        return "已停止 MAA 后台任务" + ("并关闭游戏。" if close_game else "。")

    # ------------------------------------------------------------ 快捷斜杠命令（均不直发插件文本，统一交由主 LLM 总结）
    @filter.command("maa")
    async def cmd_maa(self, event: AstrMessageEvent):
        raw_full = (getattr(getattr(event, "message_obj", None), "message_str", "") or event.message_str or "").strip()
        raw_msg = (event.message_str or "").strip()
        goal = re.sub(r"^/?maa\s*", "", raw_msg, count=1, flags=re.IGNORECASE).strip()
        # 防止群聊「@小赤羽 maa 呢 / maa 好了吗 / maa 怎么样」被裸命令误劫持成后台任务：
        # 仅当以明确 `/maa <明确动作>` 触发时才作为快捷命令；疑问/闲聊/无斜杠一律放行给主 LLM 自主决定调什么工具！
        casual_queries = ("呢", "吗", "呀", "啊", "怎么样", "好了吗", "好了没", "在干嘛", "在干啥", "干嘛呢", "干啥呢", "进度", "状态")
        if (not raw_full.startswith("/")) or (not goal) or goal.rstrip("？?！!。.") in casual_queries or goal.endswith(("吗", "呢", "？", "?")):
            return
        event.stop_event()
        if not self._is_admin(event):
            await self._handoff_to_main_llm(
                event, task_name="MAA 权限校验", internal_result=self._deny_msg(event), is_error=True, tool_name="maa_agent"
            )
            return
        msg = await self.tool_maa_agent(event, goal=goal)
        await self._handoff_to_main_llm(event, task_name=f"启动 {goal}", internal_result=msg, tool_name="maa_agent")

    @filter.command("maa自检")
    async def cmd_doctor(self, event: AstrMessageEvent):
        event.stop_event()
        res = self._deny_msg(event) if not self._is_admin(event) else _fmt_doctor(await self.gw.get("/api/v1/doctor"))
        await self._handoff_to_main_llm(event, task_name="MAA 自检", internal_result=res, tool_name="maa_status")

    @filter.command("maa状态")
    async def cmd_status(self, event: AstrMessageEvent):
        event.stop_event()
        res = await self.tool_status(event)
        await self._handoff_to_main_llm(event, task_name="MAA 状态查询", internal_result=res, tool_name="maa_status")

    @filter.command("maa截图")
    async def cmd_screenshot(self, event: AstrMessageEvent):
        event.stop_event()
        if not self._is_admin(event):
            await self._handoff_to_main_llm(
                event, task_name="MAA 截图权限", internal_result=self._deny_msg(event), is_error=True, tool_name="maa_screenshot"
            )
            return
        img_bytes, err = await self.gw.get_bytes("/api/v1/screenshot")
        if not img_bytes:
            await self._handoff_to_main_llm(
                event, task_name="MAA 截图", internal_result=f"截图失败：{err}", is_error=True, tool_name="maa_screenshot"
            )
            return
        if not await self._send_image_only(event.unified_msg_origin, img_bytes):
            await self._handoff_to_main_llm(
                event, task_name="MAA 截图", internal_result="截图已获取，但发送失败。", is_error=True, tool_name="maa_screenshot"
            )

    @filter.command("maa停止")
    async def cmd_stop(self, event: AstrMessageEvent):
        event.stop_event()
        res = self._deny_msg(event) if not self._is_admin(event) else await self.tool_stop(event, close_game=False)
        await self._handoff_to_main_llm(event, task_name="停止 MAA 任务", internal_result=res, tool_name="maa_stop")

    @filter.command("maa能力")
    async def cmd_caps(self, event: AstrMessageEvent):
        event.stop_event()
        if not self._is_admin(event):
            await self._handoff_to_main_llm(
                event, task_name="MAA 能力查询", internal_result=self._deny_msg(event), is_error=True, tool_name="maa_status"
            )
            return
        res = await self._exec_meow_cli("caps")
        await self._handoff_to_main_llm(
            event,
            task_name="MAA 能力查询",
            internal_result=json.dumps(res, ensure_ascii=False)[:3500],
            tool_name="maa_status",
        )

    async def terminate(self):
        self._cancel_agent()
        await self.gw.aclose()
