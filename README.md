# MAA × AstrBot v5.5.0

在 QQ 里通过 AstrBot 调用手机上的 [maameow-cli](https://github.com/LilycleHeart/maameow-cli)，让后台代理执行明日方舟任务。你可以直接说出需求。

- 「帮我打 UR-EX-8 普通和突袭，缺干员自己找能借助战的作业」
- 「先清日常，再扫一下仓库看看缺什么材料顺便刷了」
- 「看看刚才为什么卡住了，顺便修好打完」

主代理调用 `maa_agent(goal)` 后，后台代理通过 `meow` 执行任务、查看游戏画面和日志。执行期间保持静默，完成后向原会话返图并由主会话模型总结。

## 安装

1. 按 [CLI 仓库的快速上手](https://github.com/LilycleHeart/maameow-cli#快速上手) 安装带 CLI 扩展的 MAA-Meow 和命令行客户端。在手机上执行 `meow doctor`，确认客户端能连接游戏助手。
2. 在手机上启动 `meow serve-compat --listen-port 39001`。已有兼容桥在运行时跳过这一步。插件默认连接 `http://127.0.0.1:39001`，可通过 AstrBot 进程的 `MAA_BRIDGE` 环境变量更改。游戏客户端默认使用 Bilibili 服，可通过 `MAA_CLIENT` 更改。
3. 在已获得仓库读取权限的环境中，从 AstrBot 根目录执行以下命令。已有同名插件时先备份，等当前任务结束后再更新。也可以将仓库下载为 ZIP，通过 AstrBot 插件管理页安装。

   ```sh
   git clone https://github.com/LilycleHeart/astrbot_plugin_maa_llm.git data/plugins/astrbot_plugin_maa_llm
   ```

4. 在 AstrBot 中启用插件，配置支持工具调用和图像输入的模型。使用管理员账号发送 `/maa自检` 和 `/maa状态` 检查连接。已在 AstrBot 4.30.5 和 aiocqhttp 上验证。

**使用前请核对访问范围。** 普通私聊默认允许操作，建议在 AstrBot 侧限制到可信用户。画面观察会将游戏截图交给当前模型。不要提交手机端的 `cli.json`、密钥、运行日志或个人截图。

## 长任务和进度查询

- 在 AstrBot 的「插件 → MAA 自主操控代理 → 插件配置」中，可单独调整 **MAA 后台代理单次任务轮数上限**（`agent_max_steps`）。默认 96 轮，范围 16 至 192，保存后对新任务生效。主会话和其他插件设置不变。上限越高，单个复杂任务可能产生的模型费用越高。
- 一轮可以包含多个工具调用。手动导航时，`touch` 默认在同一次调用里返回操作后的画面解读，用 `question` 指定核实目标。视觉解读仍会调用模型。若只需要操作，可传 `observe=false`。传 `wait_sec=0` 且未提供问题时，也会保留只执行动作的行为。
- 同一位置连续点击三次且画面没有明显变化，插件会拦住第四次点击。观察失败时只用 `see_screen` 补看。到达轮数上限后，不会从头重跑，已交给手机的任务仍会等待结算，回执会区分已完成和未核实的事项。
- 执行期间，`/maa状态` 还会显示已执行的工具轮数和本次上限。轮数指模型请求工具的轮次，与游戏作战次数、等待时间分别计算。
- 发送 `/maa状态` 可查看最近已结算次数、进行中的行动、累计掉落、开战前或结算时的理智以及日志里的用药记录。查询只读，不会触发战斗、续约或自动截图。需要主动看图时仍可用 `/maa截图`。
- 实际操作结束后，插件会先核实原管理员、会话、任务状态和游戏虚拟屏，再尝试发送一次结束截图。只读任务、明确要求不返图、无法确认游戏画面或仍在运行的任务均不自动发图。文字仍由主会话模型生成，模型不可用时可能只有图片。
- 普通材料连刷优先使用 `series=0` 自动选择倍率。内部工具默认等待 4 小时，`wait --timeout 3600`、`status --wait-idle --timeout 3600` 和 `logs --follow --timeout 3600` 都支持按秒指定等待时间，范围是 1 至 21600。单次等待到期不等于卡死，插件保留原进度继续等，不自动重开或重复用药。无进展和导航卡死另行判断。
- 已提交手机的任务即使遇到模型中断，插件仍会等待本轮结算。若定时唤醒只查了状态，模型随后报错且未提交任务，原管理员可以在原会话通过 `/maa状态` 查看失败提示。该提示保留到下一次接单或插件重载。插件不会重放旧任务。运行中请避免重启 AstrBot，重启会中断内存中的等待。

## 架构

```text
QQ 消息（自然语言 或 /maa <目标>）
  → AstrBot 主 Agent（仅暴露 4 个极简工具：maa_agent / maa_status / maa_screenshot / maa_stop）
  → 后台独立 MAA Sub-Agent（AstrBot 原生 context.tool_loop_agent，独立 ToolSet）
       ├─ meow(command, wait=true)     — 执行全量 meow CLI，等待真实结束并校验 asst.log
       ├─ copilot_match(stage, raid)   — 一键搜 PRTS 作业 + 落盘 + 干员箱练度打分排优
       ├─ see_screen(question)         — 抓取后台虚拟屏画面 (1280x720) + 多模态视觉解读与按钮坐标定位
       ├─ nav_template(action, ...)    — 热写 MaaCore 原生导航模板（overrides/tasks.json + 热重载，息屏 100% 原生运行）
       ├─ touch(action, x, y, ...)     — 走 App 原生 RemoteService 操作后台虚拟屏，并在同轮核实画面
       └─ asst_diag(lines)             — 提取底层 asst.log 报错、无模板与原地滑屏循环线索
  → HTTP 127.0.0.1:39001（meow serve-compat，Termux runsvdir 守护）
       ├─ 透明代理全量 /api/v1/*（含 /overrides/tasks、/input、/resource/hot-update）
       ├─ /api/v1/ext/copilot/auto     — 自动拉取落盘 + StartUp + 原生导航模板 Custom + copilot_list 一条龙进关
       └─ /api/v1/ext/asst_diag        — 解析 asst.log 真实成败、无导航模板与卡死滑屏计数
  → MAA-Meow（v0.30.2-cli，极薄 1 行补丁内置 127.0.0.1:39002）
  → 后台虚拟屏 → 明日方舟（主屏无感，免 force-stop，无 30s 倒计时）
```

## 主 Agent 工具与命令

| 工具 / 命令 | 作用 |
| --- | --- |
| `maa_agent(goal, force=False)` | 【总控入口】把任意明日方舟目标全权委派给后台自主 MAA 代理闭环完成 |
| `maa_status` | 查看后台自主代理进度（当前动作/步骤轨迹）与 MAA-Meow 运行状态 |
| `maa_screenshot` | 立即抓取后台虚拟屏实时游戏画面发送真图 |
| `maa_stop(close_game=False)` | 中断后台自主代理与手机 MAA 任务 |
| `/maa <任意需求>` | 直接唤醒后台自主 MAA 代理执行完整目标 |
| `/maa自检` `/maa状态` `/maa截图` `/maa停止` `/maa能力` | 快捷直达命令 |

## 定时托管与权限

在原群用 AstrBot 管理员账号明确委托，例如「恢复方舟自动托管。先查状态，按原策略清日常，不吃药不碎石。每轮完成后返图，按最新回满时间续约，先查重再排程。」只想看状态可发 `/maa状态`。

- 普通群消息按 AstrBot 的管理员身份或当前会话的 `admins_id` 校验，保留原有私聊入口。系统唤醒不能借用私聊权限。不要把群号或 System 加入管理员列表。
- AstrBot 4.30.5 会在投递后删除一次性任务，并把群号作为系统事件的发送人。插件在加载和 `future_task` 增删改后读取调度器记录。只有任务编号、会话、创建人、原始授权和当前管理员身份均匹配，才会在首次使用 MAA 时恢复创建人 ID。群聊目标和事件角色保持不变。任务名、备注和模型写出的 QQ 号都不能授权。
- 已失去创建人信息的旧任务不能自行恢复。由管理员在原会话重新发起一次，确认任务列表里新任务的创建人是本人。仅有「提醒」时也需要明确委托托管。升级插件不会自动创建排程、开始作战或重放过期任务。
- 已授权接力时按 `maa-sanity-scheduler` 检查后续约。状态查询和结束回执禁止再次启动、停止或重复返图。未经明确许可禁止消耗源石或理智药。
- 临时任务使用 `params`。插件会将仅有 `config` 的任务转成手机接口要求的形式，避免指定关卡被忽略。不要混用两种格式。`raw Fight` 使用 `stage` 和 `times`，普通 Fight 使用 `stage1`、`hasTimesLimited` 和 `maxTimes`。空关卡代表当前或上次作战，可能指向剿灭。

## 升级验证

本地安装 Pillow 后，在本目录运行 `python -m unittest discover -s tests -v`。手机端在 AstrBot 源码目录，用安装了 AstrBot 依赖的 Python 运行以下命令。

```sh
python3 data/plugins/astrbot_plugin_maa_llm/tests/phone_cron_relay.py data/plugins/astrbot_plugin_maa_llm/main.py
python3 data/plugins/astrbot_plugin_maa_llm/tests/phone_step_budget.py data/plugins/astrbot_plugin_maa_llm
```

两个脚本都使用临时数据库，计时器保持关闭，模型和 QQ 投递由测试替身接收。

- `phone_cron_relay.py` 验证创建人写入、调度分发、一次性任务删除、插件钩子和回执事件构造。手机 MAA 空闲、游戏仍在后台虚拟屏时，加 `--live-read` 可只读查询网关、日志并抓取结束截图，图片不落盘。对照 v5.3.1 旧文件时可加 `--baseline` 复现第二轮拒绝。
- `phone_step_budget.py` 让手机安装的 AstrBot 工具循环执行模拟点击和画面核实，验证默认上限、调整后的强制收尾、回执次数。它不会接触游戏、调用在线模型或向群内发信。对照 v5.4.0 旧插件目录时加 `--baseline`。

## 手机端位置

| 组件 | 路径 |
| --- | --- |
| CLI 客户端 | `~/maameow-cli`（命令 `$PREFIX/bin/meow`、`$PREFIX/bin/maameow`） |
| 桥守护服务 | `$PREFIX/var/service/maabridge/run`（运行 `meow serve-compat --listen-port 39001`） |
| AstrBot 插件 | `<rootfs>/root/AstrBot/data/plugins/astrbot_plugin_maa_llm/` |
| CLI 源码与自动跟版仓库 | [maameow-cli/](https://github.com/LilycleHeart/maameow-cli) |
