"""DSH 门控农场循环。

程序侧状态机：由 DSH 发送 cycle_start / confirm 命令驱动；
每个动作完成后写入下一次成熟时间，等待 DSH 提醒用户并转发确认。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Any, TYPE_CHECKING

from loguru import logger

from core.task_executor import TaskContext, TaskResult
from models.config import PlantMode

if TYPE_CHECKING:
    from core.bot_engine import BotEngine

# 这些阶段表示任务正在执行，不接受新的 cycle_start / confirm
BUSY_PHASES = {
    "start_requested",
    "confirm_requested",
    "preparing",
    "scanning",
}


class DshCycle:
    """Own-farm gated cycle controller."""

    def __init__(self, engine: "BotEngine") -> None:
        self.engine = engine
        self._lock = threading.RLock()
        self._pending_action: str | None = None
        self._state: dict[str, Any] = {
            "phase": "idle",
            "cycle_id": 0,
            "mature_at": None,
            "remind_at": None,
            "seed_target": None,
            "plots": [],
            "warnings": [],
            "last_actions": [],
            "error": "",
            "started_at": None,
            "phase_updated_at": self._now_iso(),
        }

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _now_iso() -> str:
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def _set_phase(self, phase: str, **fields: Any) -> None:
        with self._lock:
            self._state["phase"] = phase
            self._state["phase_updated_at"] = self._now_iso()
            for key, value in fields.items():
                self._state[key] = value

    def set_phase_external(self, phase: str, **fields: Any) -> None:
        """Used by the bridge when the engine is stopped/started."""
        self._set_phase(phase, **fields)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            data = dict(self._state)
            data["plots"] = [dict(item) for item in self._state.get("plots", [])]
            data["warnings"] = list(self._state.get("warnings", []))
            data["last_actions"] = list(self._state.get("last_actions", []))
            data["updated_at"] = self._now_iso()
            return data

    # ------------------------------------------------------------------
    # requests from the bridge (fast, non-blocking)
    # ------------------------------------------------------------------
    def request_start(self) -> tuple[bool, str]:
        with self._lock:
            phase = self._state["phase"]
            if phase in BUSY_PHASES:
                return False, f"循环正在执行（phase={phase}），不能重复开始"
            next_id = int(self._state.get("cycle_id", 0)) + 1
            self._pending_action = "start"
            self._state.update(
                {
                    "phase": "start_requested",
                    "cycle_id": next_id,
                    "mature_at": None,
                    "remind_at": None,
                    "seed_target": None,
                    "plots": [],
                    "warnings": [],
                    "last_actions": [],
                    "error": "",
                    "started_at": self._now_iso(),
                }
            )
            self._state["phase_updated_at"] = self._now_iso()
            return True, "cycle_start queued"

    def request_confirm(self) -> tuple[bool, str]:
        with self._lock:
            if self._state["phase"] != "waiting_maturity":
                return False, (
                    f"当前阶段不是等待成熟（phase={self._state['phase']}），"
                    "忽略确认"
                )
            self._pending_action = "confirm"
            self._state.update(
                {
                    "phase": "confirm_requested",
                    "error": "",
                    "started_at": self._now_iso(),
                    "phase_updated_at": self._now_iso(),
                }
            )
            return True, "confirm queued"

    def request_stop(self) -> None:
        with self._lock:
            self._pending_action = None
            self._state["phase"] = "stopped"
            self._state["error"] = ""
            self._state["phase_updated_at"] = self._now_iso()

    # ------------------------------------------------------------------
    # task runner (executor thread)
    # ------------------------------------------------------------------
    def handle_task(self, ctx: TaskContext) -> TaskResult:
        with self._lock:
            action = self._pending_action
            if action is None:
                return TaskResult(success=True)
            if self._state["phase"] not in ("start_requested", "confirm_requested"):
                self._pending_action = None
                return TaskResult(success=True)
            self._pending_action = None
            self._state["phase"] = "preparing"
            self._state["phase_updated_at"] = self._now_iso()
            mature_at_text = self._state.get("mature_at")

        logger.info(f"[DSH] 开始执行循环动作: {action}")
        try:
            if self.engine._bot_stop_requested:
                raise RuntimeError("Bot 已停止")

            # 后台截图在 PrintWindow 失败时会回退到 BitBlt，需要游戏窗口在
            # 前台可见；否则会被程序主窗口等其他窗口遮挡。
            self._activate_game_window()

            if action == "confirm":
                self._wait_until_mature(mature_at_text)

            if not self.engine.action_executor:
                raise RuntimeError("Bot 尚未启动，请先启动程序")

            # 0) 按 DSH 规则先确定本轮买种目标（需要商店 OCR）
            self._select_seed_target()

            # 1) 复用上游主流程：一键收获 + 买种/播种 + 弹窗处理
            farm_result = self.engine.check_farm()
            actions_done = [
                str(item)
                for item in (farm_result.get("actions_done", []) or [])
                if str(item).strip()
            ]
            logger.info(f"[DSH] 农场动作完成: {actions_done or '无'}")
            with self._lock:
                self._state["last_actions"] = actions_done

            if self.engine._bot_stop_requested:
                raise RuntimeError("Bot 已停止")

            # 2) 地块巡查，读取新的成熟时间
            self._set_phase("scanning")
            land_scan = self.engine._ensure_land_scan_task()
            if land_scan is None:
                raise RuntimeError("LandScanTask 未初始化（OCR 不可用）")
            scan_ok = land_scan.run(self.engine)
            if not scan_ok:
                raise RuntimeError("地块巡查失败")

            if self.engine._bot_stop_requested:
                raise RuntimeError("Bot 已停止")

            plots_summary, warnings, remaining = self._collect_maturity()

            mature_at = datetime.now().astimezone() + timedelta(
                seconds=max(0, int(remaining))
            )
            offset = max(0, int(self.engine.config.dsh.own_reminder_offset_seconds))
            remind_at = mature_at + timedelta(seconds=offset)
            with self._lock:
                self._state.update(
                    {
                        "phase": "waiting_maturity",
                        "phase_updated_at": self._now_iso(),
                        "mature_at": mature_at.isoformat(timespec="seconds"),
                        "remind_at": remind_at.isoformat(timespec="seconds"),
                        "plots": plots_summary,
                        "warnings": warnings,
                        "error": "",
                    }
                )
            logger.info(
                f"[DSH] 等待成熟: {mature_at.isoformat(timespec='seconds')} "
                f"(提醒 {remind_at.isoformat(timespec='seconds')})"
            )
            return TaskResult(success=True)

        except Exception as exc:  # noqa: BLE001
            logger.exception(f"[DSH] 循环动作失败: {exc}")
            with self._lock:
                self._state.update(
                    {
                        "phase": "error",
                        "phase_updated_at": self._now_iso(),
                        "error": str(exc),
                    }
                )
            return TaskResult(success=False, error=str(exc))

    # ------------------------------------------------------------------
    # internal steps
    # ------------------------------------------------------------------
    def _wait_until_mature(self, mature_at_text: str | None) -> None:
        if not mature_at_text:
            return
        try:
            target = datetime.fromisoformat(mature_at_text)
        except ValueError:
            return
        while True:
            if self.engine._bot_stop_requested:
                raise RuntimeError("Bot 已停止")
            now = datetime.now().astimezone()
            if now >= target:
                return
            wait_seconds = (target - now).total_seconds()
            if wait_seconds > 300:
                raise RuntimeError(
                    f"尚未到成熟时间（还差 {int(wait_seconds)} 秒），拒绝提前收获"
                )
            with self._lock:
                if self._state["phase"] == "stopped":
                    raise RuntimeError("循环已停止")
            time.sleep(min(0.5, wait_seconds))

    def _activate_game_window(self) -> None:
        window_manager = getattr(self.engine, "window_manager", None)
        if window_manager is None:
            return
        try:
            activated = bool(window_manager.activate_window())
            logger.info(f"[DSH] 激活游戏窗口: {activated}")
            time.sleep(0.3)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[DSH] 激活游戏窗口失败: {exc}")

    def _select_seed_target(self) -> str | None:
        dsh_cfg = getattr(self.engine.config, "dsh", None)
        rule = str(getattr(dsh_cfg, "seed_rule", "") or "").strip()
        if rule != "shop_first_column_highest_quality":
            return None
        rect = self.engine._prepare_window()
        if not rect:
            raise RuntimeError("窗口未找到，无法扫描商店种子")
        target = self.engine.plant.scan_shop_seed_target(rect)
        if not target:
            self.engine._ensure_main_scene(rect)
            target = self.engine.plant.scan_shop_seed_target(rect)
        if not target:
            raise RuntimeError("商店选种失败：无法识别第一列最高品作物")
        planting = self.engine.config.planting
        planting.strategy = PlantMode.PREFERRED
        planting.preferred_crop = target
        planting.secondary_crop = ""
        planting.tertiary_crop = ""
        planting.warehouse_first = True
        with self._lock:
            self._state["seed_target"] = target
        logger.info(f"[DSH] 本轮商店选种目标: {target}")
        return target

    def _collect_maturity(self) -> tuple[list[dict[str, Any]], list[str], int]:
        plots = self.engine.config.land.plots
        if not isinstance(plots, list) or not plots:
            raise RuntimeError("地块数据为空，无法读取成熟时间")

        summary: list[dict[str, Any]] = []
        warnings: list[str] = []
        remaining_values: list[int] = []
        for plot in plots:
            if not isinstance(plot, dict):
                continue
            seconds = self.engine._remaining_seconds_from_plot(plot)
            summary.append(
                {
                    "plot_id": plot.get("plot_id", ""),
                    "level": plot.get("level", ""),
                    "maturity_countdown": plot.get("maturity_countdown", ""),
                    "remaining_seconds": seconds,
                    "need_planting": bool(plot.get("need_planting", False)),
                }
            )
            if seconds is not None:
                if bool(plot.get("need_planting", False)) and seconds <= 0:
                    warnings.append(
                        f"地块 {plot.get('plot_id', '?')} 仍是空地/待播种"
                    )
                    continue
                remaining_values.append(max(0, int(seconds)))
            elif bool(plot.get("need_planting", False)):
                warnings.append(f"地块 {plot.get('plot_id', '?')} 尚未播种")

        if not remaining_values:
            raise RuntimeError("没有识别到可用的成熟时间（地块巡查 OCR 失败）")

        remaining = min(remaining_values)
        return summary, warnings, remaining
