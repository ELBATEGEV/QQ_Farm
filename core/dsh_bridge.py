"""程序侧 DSH 文件桥。

DSH 通过 instances/{id}/dsh/command.json 发送命令，程序轮询处理并写回
result.json；同时持续刷新 state.json，供 DSH 查询循环状态。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, TYPE_CHECKING

from loguru import logger

from utils.instance_paths import InstancePaths, ensure_instance_layout

if TYPE_CHECKING:
    from core.bot_engine import BotEngine


class DshBridge(threading.Thread):
    """Background file bridge running inside the QQ_Farm process."""

    def __init__(self, engine: "BotEngine") -> None:
        super().__init__(name=f"dsh-bridge-{engine.instance_id}", daemon=True)
        self.engine = engine
        paths = ensure_instance_layout(engine.instance_id)
        self._paths: InstancePaths = paths
        self._dir = paths.base_dir / "dsh"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._state_file = self._dir / "state.json"
        self._command_file = self._dir / "command.json"
        self._result_file = self._dir / "result.json"
        self._last_command_id: str | None = None
        self._state_dirty = True
        self._stop = threading.Event()
        self._last_state_write = 0.0
        self._integrity = self._current_integrity()

    # ------------------------------------------------------------------
    # thread loop
    # ------------------------------------------------------------------
    def run(self) -> None:
        try:
            logger.add(
                str(self._dir / "bridge.log"),
                level="DEBUG",
                encoding="utf-8",
                rotation="5 MB",
                retention="7 days",
                enqueue=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[DSH] bridge log setup failed: {exc}")
        logger.info(f"[DSH] bridge started: {self._dir}")
        # 忽略启动前遗留的命令，避免程序重启后重复执行
        stale = self._read_json(self._command_file)
        if stale and stale.get("id"):
            self._last_command_id = str(stale.get("id"))
            previous = self._read_json(self._result_file)
            if not previous or previous.get("id") != stale.get("id"):
                self._write_result(
                    self._last_command_id,
                    {
                        "ok": False,
                        "error": "stale command ignored (QQ_Farm restarted)",
                    },
                )
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                if self._state_dirty or now - self._last_state_write >= 0.5:
                    self._write_state()
                    self._state_dirty = False
                    self._last_state_write = now

                command = self._read_json(self._command_file)
                if command and command.get("id"):
                    command_id = str(command.get("id"))
                    if command_id != self._last_command_id:
                        self._last_command_id = command_id
                        self._process_command(command)
                        self._write_state()
                        self._state_dirty = False
                        self._last_state_write = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                logger.exception(f"[DSH] bridge loop error: {exc}")
            time.sleep(0.2)

        logger.info("[DSH] bridge stopped")

    @staticmethod
    def _current_integrity() -> str:
        """返回当前进程的完整性级别 SID，用于诊断 Low/Medium 启动问题。"""
        try:
            import win32api
            import win32con
            import win32security

            token = win32security.OpenProcessToken(
                win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
            )
            try:
                level = win32security.GetTokenInformation(
                    token, win32security.TokenIntegrityLevel
                )
                return win32security.ConvertSidToStringSid(level[0])
            finally:
                token.Close()
        except Exception:
            return ""

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    # state / result IO
    # ------------------------------------------------------------------
    def _write_state(self) -> None:
        engine = self.engine
        cycle = getattr(engine, "_dsh_cycle", None)
        scheduler_state = getattr(engine.scheduler, "state", "")
        if hasattr(scheduler_state, "value"):
            scheduler_state = scheduler_state.value
        payload = {
            "version": 1,
            "instance_id": engine.instance_id,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "engine": {
                "running": self._engine_running(),
                "state": str(scheduler_state),
                "action_executor": engine.action_executor is not None,
                "stop_requested": bool(getattr(engine, "_bot_stop_requested", False)),
            },
            "cycle": cycle.snapshot() if cycle is not None else None,
            "friend": None,
            "pid": os.getpid(),
            "integrity_level": self._integrity,
        }
        self._atomic_write_json(self._state_file, payload)

    def _write_result(self, command_id: str, result: dict[str, Any]) -> None:
        payload = dict(result)
        payload["id"] = command_id
        payload["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        self._atomic_write_json(self._result_file, payload)

    @staticmethod
    def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
        temp = path.with_name(path.name + f".tmp.{os.getpid()}")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (FileNotFoundError, ValueError, OSError):
            return None

    # ------------------------------------------------------------------
    # command handling
    # ------------------------------------------------------------------
    def _process_command(self, command: dict[str, Any]) -> None:
        command_id = str(command.get("id"))
        name = str(command.get("cmd") or "")
        args = command.get("args") or {}
        logger.info(f"[DSH] command received: {name} id={command_id}")
        handler = {
            "ping": self._cmd_ping,
            "status": self._cmd_ping,
            "start_engine": self._cmd_start_engine,
            "stop_engine": self._cmd_stop_engine,
            "stop_cycle": self._cmd_stop_engine,
            "cycle_start": self._cmd_cycle_start,
            "confirm": self._cmd_confirm,
            "scan_friend": self._cmd_scan_friend,
        }.get(name)
        try:
            if handler is None:
                result = {"ok": False, "error": f"unknown command: {name}"}
            else:
                result = handler(args)
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"[DSH] command failed: {name}")
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        # 先确保 state.json 已反映本命令引起的阶段变化，再让 DSH 轮询状态时看到新状态
        self._write_state()
        self._state_dirty = False
        self._last_state_write = time.monotonic()
        self._write_result(command_id, result)
        logger.info(f"[DSH] command finished: {name} id={command_id} ok={result.get('ok')}")

    def _engine_running(self) -> bool:
        executor = getattr(self.engine, "_async_executor", None)
        return bool(
            self.engine.action_executor is not None
            and executor is not None
            and executor.is_running()
        )

    def _ensure_engine_started(self) -> None:
        if self._engine_running():
            return
        ok = self.engine.start()
        if not ok:
            raise RuntimeError(
                "QQ_Farm 启动失败：请确认游戏窗口已打开，并查看程序日志"
            )

    def _queue_cycle_task(self) -> None:
        executor = self.engine._async_executor
        if executor is None:
            raise RuntimeError("任务执行器未启动")
        if not executor.task_call("dsh_cycle", force_call=True):
            raise RuntimeError("dsh_cycle 任务触发失败")

    def _snapshot(self) -> dict[str, Any]:
        cycle = getattr(self.engine, "_dsh_cycle", None)
        return cycle.snapshot() if cycle is not None else {}

    def _cmd_ping(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "pong": True,
            "engine_running": self._engine_running(),
            "cycle": self._snapshot(),
        }

    def _cmd_start_engine(self, _args: dict[str, Any]) -> dict[str, Any]:
        self._ensure_engine_started()
        return {"ok": True, "engine_running": True, "cycle": self._snapshot()}

    def _cmd_stop_engine(self, _args: dict[str, Any]) -> dict[str, Any]:
        cycle = getattr(self.engine, "_dsh_cycle", None)
        if cycle is not None:
            cycle.request_stop()
        self.engine.stop()
        return {"ok": True, "engine_running": self._engine_running(), "cycle": self._snapshot()}

    def _cmd_cycle_start(self, _args: dict[str, Any]) -> dict[str, Any]:
        self._ensure_engine_started()
        cycle = getattr(self.engine, "_dsh_cycle", None)
        if cycle is None:
            return {"ok": False, "error": "DSH 循环控制器未初始化"}
        ok, message = cycle.request_start()
        if not ok:
            return {"ok": False, "error": message}
        try:
            self._queue_cycle_task()
        except Exception as exc:  # noqa: BLE001
            cycle.set_phase_external("error", error=str(exc))
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "accepted": True, "message": message, "cycle": self._snapshot()}

    def _cmd_confirm(self, _args: dict[str, Any]) -> dict[str, Any]:
        if not self._engine_running():
            return {"ok": False, "error": "QQ_Farm 未运行，无法确认"}
        cycle = getattr(self.engine, "_dsh_cycle", None)
        if cycle is None:
            return {"ok": False, "error": "DSH 循环控制器未初始化"}
        ok, message = cycle.request_confirm()
        if not ok:
            return {"ok": False, "error": message}
        try:
            self._queue_cycle_task()
        except Exception as exc:  # noqa: BLE001
            cycle.set_phase_external("error", error=str(exc))
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "accepted": True, "message": message, "cycle": self._snapshot()}

    def _cmd_scan_friend(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "error": "scan_friend 尚未实现（M3）"}
