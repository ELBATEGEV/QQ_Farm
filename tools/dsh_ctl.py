"""DSH-side CLI: talk to the QQ_Farm program through its file bridge.

Examples (use the project's .venv Python):
    python tools/dsh_ctl.py status
    python tools/dsh_ctl.py cycle-start
    python tools/dsh_ctl.py confirm
    python tools/dsh_ctl.py stop
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
INSTANCES_DIR = PROJECT_ROOT / "instances"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, ValueError, OSError):
        return None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".tmp.{os.getpid()}")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def _active_instance(explicit: str | None) -> str:
    if explicit:
        return explicit
    profiles = _read_json(INSTANCES_DIR / "profiles.json") or {}
    active = str(profiles.get("active_instance_id") or "").strip()
    return active or "default"


def _dsh_dir(instance: str) -> Path:
    return INSTANCES_DIR / instance / "dsh"


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def send_command(
    instance: str,
    cmd: str,
    args: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    directory = _dsh_dir(instance)
    command_id = uuid.uuid4().hex
    _atomic_write_json(
        directory / "command.json",
        {
            "id": command_id,
            "cmd": cmd,
            "args": args or {},
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        },
    )
    deadline = time.monotonic() + timeout
    result_path = directory / "result.json"
    while time.monotonic() < deadline:
        result = _read_json(result_path)
        if result and result.get("id") == command_id:
            return result
        time.sleep(0.2)
    return {
        "id": command_id,
        "ok": False,
        "error": f"timeout after {timeout:.0f}s waiting for QQ_Farm bridge result",
    }


def read_state(instance: str) -> dict[str, Any] | None:
    state = _read_json(_dsh_dir(instance) / "state.json")
    if state and state.get("updated_at"):
        try:
            updated = datetime.fromisoformat(str(state["updated_at"]))
            state["age_seconds"] = round(
                (datetime.now().astimezone() - updated).total_seconds(), 1
            )
        except ValueError:
            state["age_seconds"] = None
    return state


def wait_for_settled(
    instance: str,
    phases: set[str],
    timeout: float,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    last_state: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last_state = read_state(instance)
        if last_state is None:
            time.sleep(0.5)
            continue
        cycle = last_state.get("cycle") or {}
        if str(cycle.get("phase") or "") in phases:
            return last_state
        time.sleep(0.5)
    return last_state


def _require_result(result: dict[str, Any]) -> bool:
    return bool(result.get("ok"))


def cmd_status(args: argparse.Namespace) -> int:
    state = read_state(args.instance)
    if state is None:
        _print_json({"ok": False, "error": "state.json not found; QQ_Farm bridge not running"})
        return 1
    _print_json(state)
    return 0


def cmd_ping(args: argparse.Namespace) -> int:
    result = send_command(args.instance, "ping", timeout=args.timeout)
    _print_json(result)
    return 0 if _require_result(result) else 1


def cmd_start_engine(args: argparse.Namespace) -> int:
    result = send_command(
        args.instance,
        "start_engine",
        timeout=max(60.0, args.timeout),
    )
    _print_json(result)
    return 0 if _require_result(result) else 1


def cmd_cycle_start(args: argparse.Namespace) -> int:
    result = send_command(
        args.instance,
        "cycle_start",
        timeout=max(60.0, args.timeout),
    )
    if not _require_result(result):
        _print_json(result)
        return 1
    state = wait_for_settled(
        args.instance,
        {"waiting_maturity", "error", "stopped"},
        args.wait_timeout,
    )
    _print_json({"command": result, "state": state})
    if state is None:
        return 1
    phase = str((state.get("cycle") or {}).get("phase") or "")
    return 0 if phase == "waiting_maturity" else 2


def cmd_confirm(args: argparse.Namespace) -> int:
    result = send_command(
        args.instance,
        "confirm",
        timeout=max(60.0, args.timeout),
    )
    if not _require_result(result):
        _print_json(result)
        return 1
    state = wait_for_settled(
        args.instance,
        {"waiting_maturity", "error", "stopped"},
        args.wait_timeout,
    )
    _print_json({"command": result, "state": state})
    if state is None:
        return 1
    phase = str((state.get("cycle") or {}).get("phase") or "")
    return 0 if phase == "waiting_maturity" else 2


def cmd_stop(args: argparse.Namespace) -> int:
    result = send_command(
        args.instance,
        "stop_engine",
        timeout=max(60.0, args.timeout),
    )
    _print_json({"command": result, "state": read_state(args.instance)})
    return 0 if _require_result(result) else 1


def cmd_scan_friend(args: argparse.Namespace) -> int:
    result = send_command(
        args.instance,
        "scan_friend",
        {"name": args.name},
        timeout=max(60.0, args.timeout),
    )
    _print_json(result)
    return 0 if _require_result(result) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dsh_ctl.py", description="QQ_Farm DSH bridge CLI")
    parser.add_argument("--instance", default=None, help="instance id (default: active instance)")
    parser.add_argument("--timeout", type=float, default=30.0, help="command reply timeout in seconds")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="print the current bridge state").set_defaults(func=cmd_status)
    sub.add_parser("ping", help="ping the program bridge").set_defaults(func=cmd_ping)
    sub.add_parser("start-engine", help="start the upstream bot engine").set_defaults(func=cmd_start_engine)

    p_cycle = sub.add_parser("cycle-start", help="start or restart the gated own-farm cycle")
    p_cycle.add_argument("--wait-timeout", type=float, default=300.0, help="seconds to wait for scan completion")
    p_cycle.set_defaults(func=cmd_cycle_start)

    p_confirm = sub.add_parser("confirm", help="confirm harvest/plant and prepare the next cycle")
    p_confirm.add_argument("--wait-timeout", type=float, default=300.0, help="seconds to wait for scan completion")
    p_confirm.set_defaults(func=cmd_confirm)

    sub.add_parser("stop", help="stop the bot engine and current cycle").set_defaults(func=cmd_stop)

    p_friend = sub.add_parser("scan-friend", help="read a friend's maturity time (not implemented yet)")
    p_friend.add_argument("--name", default="火华")
    p_friend.set_defaults(func=cmd_scan_friend)

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    args.instance = _active_instance(args.instance)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
