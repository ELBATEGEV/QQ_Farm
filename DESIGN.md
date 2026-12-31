# QQ 农场 + DSH 对话可控设计

**状态**：已确认（2026-12-31），进入实现
**日期**：2026-12-31
**基线**：`LuckyTiger12138/QQ_Farm` v2.0.26（`1b2c2d7`）
**Fork / 分支**：`ELBATEGEV/QQ_Farm`，`feat/dsh-conversation`
**旧版本归档**：`archive/2026-12-31-custom-qqfarmer/`

## 1. 目标

- 上游 QQ_Farm 负责视觉识别与自动化操作。
- DSH 负责对话入口、定时提醒、接收用户确认并转发给程序。
- 实现两个循环：
  1. **我的农场**：买种 → 播种 → 读成熟时间 T → DSH 在 T 提醒 → 用户回复 `1`/`已偷` → 程序一键收获 → 买种 → 播种 → 下一轮。
  2. **好友火华**：每 2 小时读一次好友地块成熟时间，成熟前 30 分钟由 DSH 提醒；只提醒，不需要回复。
- 提醒只走 DSH 当前会话（微信「农场打工人」），不再操作微信窗口给「大号」发消息。

## 2. 已确认的交互约定

| 项 | 约定 |
|---|---|
| 我的农场提醒时间 | T（成熟时） |
| 我的农场回复 | `1` 或 `已偷` 都视为确认，无区别 |
| 确认后动作 | 一键收获 → 买种 → 播种 → 读取新的成熟时间 |
| 好友提醒时间 | 成熟前 30 分钟 |
| 好友触发 | 每 2 小时检查一次 |
| 好友回复 | 不需要回复 |
| 提醒渠道 | DSH 本会话 |
| 程序运行 | 由用户正常启动（程序用正常权限运行，避免 DSH 低完整性限制） |
| 商店买种默认目标 | 商店种子页第一列中品级最高的作物（具体列/品级以实际商店 UI 为准） |
| 仓库已有目标种子 | 优先用库存；库存不足再按商店规则购买 |

## 3. 总体架构

```
你（微信「农场打工人」/ DSH 会话）
        │ 对话
        ▼
DSH：qqfarmer skill
  ├─ 发提醒 / 收回复 / 调程序命令
  ├─ DSH 定时任务（自己的提醒 + 好友检查）
  └─ 读写程序状态
        │ instances/{id}/dsh/ 下 JSON 文件
        ▼
QQ_Farm 程序（上游，PyQt GUI）
  ├─ DSH bridge：state.json / command.json / result.json
  ├─ DSH cycle：门控状态机
  ├─ 上游已有：窗口、截图、模板、OCR、策略、ActionExecutor
  └─ 上游任务：默认关闭，避免自动收获
        │ 截图 + PostMessageW
        ▼
QQ 经典农场窗口
```

角色边界：
- DSH 不直接操作游戏，只做对话、定时、发命令、读状态。
- 程序不主动给 DSH 会话发消息（v1）；提醒由 DSH 定时任务触发。程序主动 push 需要 DSH 插件，列为后续增强。
- 核心自动化全部使用上游，不重写点击/识别。

## 4. 复用与新增

### 4.1 直接复用
- WindowManager、ScreenCapture、CVDetector、SceneDetector
- HarvestStrategy、PlantStrategy（买种/播种/施肥）及其他上游策略
- LandScanTask 的 OCR 成熟倒计时能力
- ActionExecutor 的 foreground/background 两种模式
- TaskExecutor / 配置 / 日志 / 多实例目录

### 4.2 新增
- `core/dsh_bridge.py`：程序侧文件桥 + 后台轮询线程。
- `core/dsh_cycle.py`（或 BotEngine 内方法）：门控循环与状态机。
- 好友只读扫描：复用 `TargetedStealStrategy` 的好友定位 + `LandScanTask` 的 OCR 思路，结果写入 `friend` 状态。
- 商店买种规则：在 `utils/shop_item_ocr.py` 的卡片/OCR 基础上增加“第一列 + 最高品级”选择逻辑。
- `tools/dsh_ctl.py`：DSH 侧命令行。
- `models/config.py` 增加 `dsh` 配置节。
- `.dsh/skills/qqfarmer/SKILL.md` 重建。

### 4.3 不启用 / 不做
- 上游的 `main` 自动收获、`timed_harvest`、好友偷菜、每日礼包、自动出售、多实例/跨实例协同：v1 在 DSH 配置中关闭。
- 不再实现“操作微信窗口给大号发消息”。
- 不实现程序主动推送 DSH；后续如需要再加插件/消息桥。

## 5. 程序侧设计

### 5.1 文件桥

位置：`instances/{instance_id}/dsh/`

- `state.json`：程序写，DSH 读。内容包含时间、引擎状态、`cycle`、`friend`、上次错误等。
- `command.json`：DSH 写，程序读。`{id, cmd, args, created_at}`。
- `result.json`：程序写，DSH 读。`{id, ok, data, error, finished_at}`。
- 写入方式：临时文件 + 原子替换；DSH 侧按 `id` 匹配结果，超时返回错误。
- 轮询：程序每 0.2 秒检查命令；DSH CLI 等待结果。
- 同一时间只允许一条命令；DSH skill 串行调用。

命令：
- `ping/status`：查看引擎和循环状态。
- `start_engine` / `stop_engine`：启动/停止上游引擎（可选）。
- `cycle_start`：开始“我的农场”循环；程序执行收获→买种→播种→扫描，返回 `mature_at`。
- `confirm`：用户确认；程序执行收获→买种→播种→扫描，返回新的 `mature_at`。
- `stop_cycle`：停止当前循环。
- `scan_friend`：读取指定好友的成熟时间（只读）。
- `cycle_status` / `scan_friend_status`：可选，读状态文件即可。

### 5.2 门控状态机

阶段：

```
idle
  └─ cycle_start → preparing
preparing: 收获(如有成熟) → 买种/播种 → 土地扫描
  ├─ 成功 → waiting_maturity (mature_at)
  └─ 失败 → error
waiting_maturity
  └─ confirm → preparing (同一流程)
error / stopped
```

- `cycle_start` 和 `confirm` 复用同一套“执行循环步骤”的函数。
- 上游 `main` 等自动任务关闭；循环只由 DSH 命令触发。
- 程序在 `confirm` 后若 `now < mature_at`，允许等待到成熟时间或返回错误（实现时二选一；推荐在 DSH 提醒时间上加几秒缓冲，避免提前收获）。
- 等待确认期间不收获、不自动进入下一轮。

### 5.3 成熟时间来源

- 复用 `LandScanTask` 读取 `maturity_countdown` 和 `countdown_sync_time`。
- 计算：`mature_at = countdown_sync_time + countdown`，优先取最早/下一次成熟地块。
- 扫描后写入 `state.json.cycle.mature_at`。
- OCR 失败时不猜时间：阶段置为 `error` 或保留上次有效值并标记 `needs_rescan`。
- 行动（买种/播种/收获/施肥）完成后重新扫描，刷新成熟时间。

### 5.4 好友只读扫描

- 通过上游好友定位逻辑进入“火华”的农场。
- 只读扫描，不偷、不帮忙、不执行任何改变农场的操作。
- 复用土地网格 + 成熟倒计时 OCR；结果写 `state.json.friend`。
- 需要实测好友农场 UI 与自家是否一致；若不一致，只调整扫描模板/锚点，不改主流程。

### 5.5 停止

- DSH 对话停止：skill 调 `stop_cycle`/`stop_engine`，程序停止当前循环和动作。
- 程序保留上游热键（F9/F10/F11 等）作为本地急停。
- 停止后，旧定时提醒在触发时发现状态非 `waiting_maturity`，直接结束，不误发确认。

### 5.6 商店买种规则

- 默认在商店种子页选择**第一列中品级最高的作物**作为本轮买种目标。
- 仓库已有目标种子时优先使用库存，库存不足再按商店规则购买。
- 实现时复用上游 `utils/shop_item_ocr.py` 的卡片识别/OCR，增加“列位置 + 品级”解析；把选中的作物作为 `planting` 的 preferred crop 传给后续播种流程。
- 识别不到第一列或品级时：停止本轮买种并写错误状态，不随便选一个种子。
- 实际商店列布局和“品”的显示方式需要用真实窗口截图确认；确认前先保留规则开关，便于调整。

## 6. DSH 侧设计

### 6.1 对话命令

| 用户说 | DSH 动作 |
|---|---|
| 「开始种地 / 开始」 | 检查程序状态 → `cycle_start` → 读取 `mature_at` → 创建一次性 T 提醒 |
| 「1」或「已偷」 | 校验当前阶段为 waiting_maturity → 调 `confirm` → 读取新的 `mature_at` → 创建下一次提醒 |
| 「看看火华 / 查看好友」 | 调 `scan_friend 火华` → 返回成熟时间 |
| 「停 / 停止」 | 调 `stop_cycle`/`stop_engine`，确认停止 |
| 「状态」 | 读 state.json，汇报循环阶段和下一时间 |

### 6.2 提醒调度

- **我的农场**：程序在 `cycle_start` 或 `confirm` 后写 `mature_at`；DSH 创建一次性定时任务，到点（推荐 T+5 秒）唤醒我；我读状态确认后在本会话发：
  `我已成熟，回复「1」或「已偷」继续。`
  用户未回复则保持等待，不自动收获。
- **好友火华**：DSH 创建一个每 2 小时执行一次的定时任务；每次唤醒我调 `scan_friend 火华`，读取 `friend.mature_at`；若 T-30 分钟在未来，创建一次性提醒；
  到点发：`火华还有 30 分钟成熟，提醒收获。`
  - 若扫描时成熟时间已不足 30 分钟，立即提醒一次；
  - 已过成熟时间则忽略，等下次检查。
- 提醒文案可在 skill/配置中调整；默认按上面两句。
- 依赖 DSH 处于运行状态；DSH 停机期间错过的定时只按 DSH 规则处理，恢复后由状态文件判断是否还处于 waiting_maturity。

### 6.3 用户确认

- 只接受 `1` 或 `已偷` 作为确认；其它回复不触发确认。
- 确认前先检查程序状态，避免重复或过期确认。
- 若 `confirm` 返回“未到成熟时间/执行失败/OCR 失败”，告知用户并保留等待状态，由用户决定稍后重试或停止。

## 7. 配置改动

建议新增（最终字段名以实现为准）：

```json
"dsh": {
  "enabled": true,
  "instance": "default",
  "friend_name": "火华",
  "own_name": "Z",
  "friend_check_interval_seconds": 7200,
  "friend_reminder_before_seconds": 1800,
  "own_reminder_offset_seconds": 5,
  "seed_rule": "shop_first_column_highest_quality"
}
```

- `planting.player_level`：沿用上游字段，当前按 26 配置（截图中的等级，需实际确认）。
- DSH 模式下买种目标由 `dsh.seed_rule` 决定（默认“商店第一列最高品”）；`planting.strategy` 仅保留给上游非 DSH 模式。
- `safety.run_mode`：`background`（上游默认）。
- DSH 模式下关闭：main、timed_harvest、land_scan、friend、gift、sell、task、share、fertilize、捣乱、profile、repair、restart。
- 运行状态目录 `instances/{id}/dsh/` 不纳入 Git。

## 8. 验收与测试

1. 用真实游戏窗口验证上游主流程（收获/务农/买种/播种）和模板阈值。
2. `cycle_start`：能完成买种/播种并写入 `mature_at`。
3. 到 T 由 DSH 发出提醒；用户回复 `1`/`已偷` 后调 `confirm`；程序执行收获、买种、播种并写入新 T。
4. 好友 `scan_friend`：能看到火华的成熟时间，只读；提前 30 分钟提醒；不要求回复。
5. 中断场景：程序未启动、窗口关闭、OCR 失败、用户不回复、DSH 休息/重启、连续错误。
6. 回归：确认上游默认任务未在后台自动收获（检查任务列表和日志）。
7. 模拟测试：不依赖窗口对状态机、桥、时间计算做单元/脚本测试。

## 9. 里程碑

- M0（已完成）：旧项目归档、上游拉取、Python 3.12 环境、GUI 启动验证、模板兼容性初测。
- M1：文件桥 + `dsh_ctl.py` + 新 skill 基础命令。
- M2：自家农场门控循环并实机验证。
- M3：好友火华只读扫描 + DSH 2h 检查/30 分钟提醒。
- M4：异常处理、日志、文档、Git 提交推送。
- M5（以后）：程序主动推送 DSH / headless 模式 / Web API / 自动化测试扩展。

## 10. 待确认 / 风险

- 自己账号头像昵称 `Z`、等级 26；好友火华头像昵称 `火华`、等级 56（2026-12-31 从存档截图与当前好友农场页面确认）。
- 商店“第一列最高品”已于 2026-12-31 用真实商店截图确认：第一列当前未锁定最高品为茉莉花 14 品；识别使用 OCR 坐标与「N品」「N级解锁」文本，不依赖上游卡片轮廓检测。
- 当前 DSH 实例配置已启用 `dsh.enabled`，上游自动任务（main 等）已关闭。
- 上游模板在当前游戏版本（1.19.0.8）和 581×1054 窗口下的阈值需要实机校准。
- 好友农场是否能用自家 LandScan 同样读数，需实机验证。
- DSH 每 2 小时检查好友会产生一次会话回合；若无法静默结束而带来消息噪音，后续改为程序主动推送插件。
- DSH 定时任务依赖 DSH 运行；程序主动推送/断线补发不在 v1。
- 确认后的顺序按“一键收获 → 买种 → 播种”；若只想买种/播种不收获请指出。

## 11. 场景纠错与安全守卫（2026-12-31 补充）

首轮实机测试暴露了两个必须处理的边界：

- 游戏停在好友火华（56级）的农场时，上游 `check_farm()` 没有校验农场归属，执行了 3 次“特殊作物收获”操作；自己账号是 Z（26级）。
- 桥接命令使用 `task_call(..., force_call=True)` 会把 `dsh_cycle` 重新启用，导致它按 30 秒间隔自动重跑。

已加入的守卫：

1. 每次循环开始前，OCR 游戏左上角头像区昵称，并与配置 `dsh.own_name`（Z）/`dsh.friend_name`（火华）比较；同时在画面中寻找好友农场标志（`btn_home`、`icon_steal_in_friend_detail` 等）。
2. 若在好友农场：点击回家按钮（模板 + 581×1054 兜底坐标），回到自己农场后再继续；回不去则停止。
3. 若在宠物、图鉴、个人信息、商城等干扰页：调用已有的关闭逻辑；若仍不能确认自己农场则停止，不再继续点击。
4. 在选种扫描前、收获后、地块巡查前后都执行场景校验；错误处理里再做一次尽力回退。
5. 地块巡查等待地块弹窗失败时，检测宠物/图鉴等意外页面并尝试关闭，避免一直停留在错误界面。
6. `dsh_cycle` 在任务入口立即关闭自己的自动调度，桥接强制触发只执行一次。

注意：这些守卫解决的是“不继续做错事”，不会撤销本次已经在火华农场执行的 3 次特殊作物收获；需用户确认对方农场的情况。
