---
name: qqfarmer
description: 通过文件桥操作 QQ_Farm 程序的 DSH 门控农场循环。用户说开始种地、回复 1/已偷、停止、查看状态时使用。程序负责截图识别与点击，DSH 负责提醒和对话控制；支持成熟时提醒、确认后收获补种。
---

# qqfarmer

## 路径

- 项目根目录：`D:\04_Workspace\qqfarmer`
- CLI：`<项目>\tools\dsh_ctl.py`
- Python：`<项目>\.venv\Scripts\python.exe`
- 程序状态：`instances\{实例}\dsh\state.json`（默认实例 `default`，以 `instances/profiles.json` 的 active_instance_id 为准）

运行前程序侧必须在 `instances\{id}\configs\config.json` 中启用：

```json
"dsh": { "enabled": true, ... }
```

程序必须由用户从 Windows 资源管理器/桌面以正常或管理员方式启动（双击 `start_qqfarm.bat`，或在普通终端运行 `.venv\Scripts\python.exe main.py`；如果启动后仍是 Low，请在右键菜单选择“以管理员身份运行”）。**不要点击本会话里的文件链接来启动**，那会继承 DSH 的低完整性沙箱，导致程序无法调整/点击游戏窗口。判断方法：`status` 里的 `integrity_level` 必须是 Medium（S-1-16-8192）或 High（S-1-16-12288），不能是 Low（S-1-16-4096）。循环开始时会主动把游戏窗口激活到前台。

## 命令

使用项目虚拟环境的 Python 运行：

```powershell
$pin = 'D:\04_Workspace\qqfarmer\.venv\Scripts\python.exe'
$ctl = 'D:\04_Workspace\qqfarmer\tools\dsh_ctl.py'

& $pin $ctl status          # 读 state.json；看 engine.running、cycle.phase、mature_at/remind_at
& $pin $ctl ping            # 确认程序桥活着
& $pin $ctl cycle-start     # 开始“我的农场”循环（买种/播种/扫描），自动等到 waiting_maturity
& $pin $ctl confirm         # 用户确认后：一键收获→买种→播种→扫描，等到新的 waiting_maturity
& $pin $ctl stop            # 停止程序和当前循环
```

输出是 JSON。`cycle-start`/`confirm` 成功后，`state.cycle` 里会有：

- `phase`: `waiting_maturity` / `error` / `stopped`
- `mature_at`: 下次成熟时间
- `remind_at`: 建议的提醒时间（mature_at + offset）
- `plots`: 每个地块的成熟信息
- `warnings`: 未播种/OCR 警告

若 `cycle.phase` 是 `error`，把 `cycle.error` 告诉用户；不要自行反复重试。

## 提醒调度（必须做）

用户已明确要求自动提醒，因此在这些时点创建 DSH 定时任务（`schedule_create`，`target=this_session`，一次性）是授权行为：

1. `cycle-start` 或 `confirm` 成功后，如果 phase 是 `waiting_maturity`：
   - 读取 `state.cycle.remind_at`。
   - 在 `remind_at` 创建一次性提醒，推荐 RRULE：`FREQ=DAILY;COUNT=1`，DTSTART 用 `remind_at` 的本地时间（Asia/Shanghai）。
   - 标题：`QQ农场：成熟提醒`。
   - 提醒 prompt 必须说明：到点先运行 `status`；只有 `cycle.phase == waiting_maturity` 才向用户发送：
     `我已成熟，回复「1」或「已偷」继续。`
     然后等待用户回复；如果状态不是 `waiting_maturity`，不发送提醒。
2. 用户回复 `1` 或 `已偷`：
   - 先 `status` 确认 phase 是 `waiting_maturity`（避免重复确认）。
   - 调 `confirm`，成功后读取新的 `remind_at`，再创建下一次提醒。
3. 用户说「停/停止/暂停」：
   - 立刻调 `stop`；报告结果。
   - 不要创建新的提醒；旧的定时提醒到点后因状态是 `stopped` 不会发通知。
4. 用户说「开始种地/开始/种地」：
   - 调 `cycle-start`，成功后创建提醒。
5. 用户说「状态/现在怎么样」：
   - 调 `status`，汇报 phase、mature_at/remind_at、error。

注意：
- 提醒文案固定为「我已成熟，回复「1」或「已偷」继续。」（可在后续迭代改为配置）。
- 不要用微信窗口/大号发消息；只用 DSH 本会话。
- 用户说停之后，除非用户重新明确要求开始，否则不要重新启动循环。
- `cycle-start`/`confirm` 可能耗时数十秒到几分钟（要执行收获、买种、播种、OCR 巡查）；使用足够长的等待时间，超时后用 `status` 查看进度，不要立刻重复发命令。

## 当前状态

- 已实现：程序侧文件桥、门控循环（开始/确认/收获/买种/播种/土地扫描/成熟时间）、商店第一列最高品选种、DSH CLI。每次循环动作开始前会把游戏窗口激活到前台，避免程序主窗口遮挡后台截图。
- 每次循环动作前会校验当前是否自己的农场：通过头像区 OCR 读取农场昵称（自己 `Z`，好友 `火华`）并检查好友/干扰页标志。若在好友农场、宠物/图鉴等页面，会先尝试返回自己的农场；回不去则以 `cycle.phase=error` 停止，不得继续点击。
- `dsh_cycle` 是桥接命令触发的一次性任务；不要在未收到新命令时让它按 interval 自动重跑。
- 程序以 Low 完整性运行时无法操作游戏窗口；启动后首先用 `ping` 和状态确认 bridge 正常。
- 选种规则：每次 `cycle-start` / `confirm` 先扫描商店种子页，选择第一列中未锁定的最高品作物（当前为茉莉花 14品）；仓库有该种子时优先用库存。结果写入 `state.cycle.seed_target`。
- 好友 `scan_friend` 仍是占位，尚未实现 M3；不要向用户承诺已可用。
- 程序输出前先确认 `state.json` 的 `updated_at` 新鲜（几秒内），否则说明程序未运行或已暂停。
