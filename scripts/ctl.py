#!/usr/bin/env python3
"""Management & diagnostics CLI for feishu-notifier plugin.

Never reads or mutates ~/.gemini/config/config.json.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any, Dict

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from lib.common import (  # noqa: E402
    DEFAULT_SETTINGS,
    atomic_write_json,
    get_inflight_dir,
    get_queue_dir,
    get_state_dir,
    load_credentials,
    load_settings,
    load_state,
    save_settings,
    save_state,
    spool_event,
)


def _cmd_status(args: argparse.Namespace) -> int:
    state_dir = get_state_dir()
    settings = load_settings(state_dir)
    state = load_state(state_dir)
    app_id, app_secret = load_credentials(state_dir)

    hb = float(state.get("daemon_heartbeat", 0) or 0)
    daemon_alive = (time.time() - hb) < 20 if hb > 0 else False
    owner_open_id = str(state.get("owner_open_id") or "")
    muted_until = float(settings.get("muted_until_ts", 0) or 0)
    muted_remaining = max(0, int(muted_until - time.time()))

    out: Dict[str, Any] = {
        "state_dir": str(state_dir),
        "daemon_alive": daemon_alive,
        "daemon_pid": state.get("daemon_pid", 0),
        "ws_connected": bool(state.get("ws_connected", False)) and daemon_alive,
        "credentials_in_local_secrets": bool(app_id and app_secret),
        "bound": bool(owner_open_id),
        "owner_open_id_masked": (owner_open_id[:6] + "…" + owner_open_id[-4:]) if len(owner_open_id) > 10 else "",
        "bind_command": f"/bind {state.get('bind_code', '')}" if (not owner_open_id or args.show_bind_code) else "(已绑定，需查看请加 --show-bind-code)",
        "queue_pending": len(list(get_queue_dir(state_dir).glob("*.json"))),
        "inflight_tools": len(list(get_inflight_dir(state_dir).glob("*.json"))),
        "muted_remaining_sec": muted_remaining,
        "settings": settings,
        "recent_conversations": list((state.get("conversations") or {}).values())[-5:],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    state_dir = get_state_dir()
    settings = load_settings(state_dir)

    bool_fields = (
        "enabled",
        "notify_on_start",
        "notify_on_stop",
        "notify_only_when_fully_idle",
        "notify_on_input",
        "notify_on_permission_wait",
        "notify_on_cancel",
        "notify_subagents",
        "remote_reply_enabled",
    )
    for field in bool_fields:
        val = getattr(args, field, None)
        if val is not None:
            settings[field] = val.lower() in ("1", "true", "yes", "on")

    if args.privacy_mode is not None:
        settings["privacy_mode"] = args.privacy_mode
    if args.start_notify_mode is not None:
        settings["start_notify_mode"] = args.start_notify_mode
    if args.mute_minutes is not None:
        settings["muted_until_ts"] = time.time() + args.mute_minutes * 60 if args.mute_minutes > 0 else 0

    t_projs = list(settings.get("turbo_projects") or [])
    for p in args.add_turbo_project or []:
        if p and p not in t_projs:
            t_projs.append(p)
    for p in args.remove_turbo_project or []:
        t_projs = [x for x in t_projs if str(x).lower() != p.lower()]
    settings["turbo_projects"] = t_projs

    t_convs = list(settings.get("turbo_conversations") or [])
    for c in args.add_turbo_conv or []:
        if c and c not in t_convs:
            t_convs.append(c)
    for c in args.remove_turbo_conv or []:
        t_convs = [x for x in t_convs if not (str(x).lower() == c.lower() or str(x).lower().startswith(c.lower()))]
    settings["turbo_conversations"] = t_convs

    saved = save_settings(settings, state_dir)
    print(json.dumps({"ok": True, "settings": saved}, ensure_ascii=False, indent=2))
    return 0


def _cmd_reset_bind(_args: argparse.Namespace) -> int:
    state_dir = get_state_dir()
    state = load_state(state_dir)
    state["owner_open_id"] = ""
    state["owner_chat_id"] = ""
    state["bound_at"] = 0
    state["bind_code"] = f"{secrets.randbelow(900000) + 100000}"
    save_state(state, state_dir)
    print(json.dumps({"ok": True, "bind_command": f"/bind {state['bind_code']}"}, ensure_ascii=False, indent=2))
    return 0


def _cmd_test_notify(args: argparse.Namespace) -> int:
    state_dir = get_state_dir()
    path = spool_event(
        {
            "event_type": "test",
            "title": "🔔 Antigravity 飞书通知测试卡片",
            "template": "indigo",
            "detail": args.message,
            "timestamp": time.time(),
            "dedup_key": f"test:{time.time_ns()}",
        },
        state_dir=state_dir,
    )
    print(json.dumps({"ok": True, "spooled_file": str(path)}, ensure_ascii=False, indent=2))
    return 0


def _cmd_doctor(_args: argparse.Namespace) -> int:
    checks: Dict[str, Any] = {}
    for rel in ("plugin.json", "hooks.json", "sidecars/feishu-daemon/sidecar.json"):
        p = PLUGIN_ROOT / rel
        try:
            json.loads(p.read_text(encoding="utf-8"))
            checks[rel] = "OK"
        except Exception as exc:
            checks[rel] = f"ERROR: {exc}"

    venv_py = PLUGIN_ROOT / "sidecars" / "feishu-daemon" / ".venv" / "bin" / "python"
    if venv_py.is_file():
        res = subprocess.run(
            [str(venv_py), "-c", "import lark_oapi, websockets; print(lark_oapi.__file__, websockets.__version__)"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        checks["sidecar_venv_lark_oapi"] = "OK: " + res.stdout.strip() if res.returncode == 0 else f"ERROR: {res.stderr.strip()}"
    else:
        checks["sidecar_venv_lark_oapi"] = "MISSING: .venv not created"

    agentapi = shutil.which("agentapi") or str(pathlib.Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi")
    checks["agentapi"] = f"OK: {agentapi}" if pathlib.Path(agentapi).exists() else "MISSING"

    run_sh = PLUGIN_ROOT / "sidecars" / "feishu-daemon" / "run.sh"
    checks["run_sh_executable"] = "OK" if run_sh.is_file() and (run_sh.stat().st_mode & 0o111) else "NOT_EXECUTABLE"

    hook_py = PLUGIN_ROOT / "scripts" / "hook_dispatch.py"
    checks["hook_dispatch_exists"] = "OK" if hook_py.is_file() else "MISSING"

    all_ok = all(str(v).startswith("OK") for v in checks.values())
    print(json.dumps({"all_ok": all_ok, "checks": checks}, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity Feishu Notifier CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Show daemon status, bind code, and settings")
    p_status.add_argument("--show-bind-code", action="store_true")
    p_status.set_defaults(func=_cmd_status)

    p_cfg = sub.add_parser("config", help="Update notification settings")
    for key in DEFAULT_SETTINGS:
        if isinstance(DEFAULT_SETTINGS[key], bool):
            p_cfg.add_argument(f"--{key.replace('_', '-')}", dest=key, choices=["true", "false", "on", "off"])
    p_cfg.add_argument("--privacy-mode", choices=["summary", "minimal"])
    p_cfg.add_argument("--start-notify-mode", choices=["automation_only", "all", "off"])
    p_cfg.add_argument("--mute-minutes", type=int, help="Mute notifications for N minutes (0 to unmute)")
    p_cfg.add_argument("--add-turbo-project", action="append", help="Mark a project as Turbo (skip permission/review alerts)")
    p_cfg.add_argument("--remove-turbo-project", action="append")
    p_cfg.add_argument("--add-turbo-conv", action="append", help="Mark a conversation ID/prefix as Turbo")
    p_cfg.add_argument("--remove-turbo-conv", action="append")
    p_cfg.set_defaults(func=_cmd_config)

    p_reset = sub.add_parser("reset-bind", help="Clear bound Feishu user and rotate 6-digit bind code")
    p_reset.set_defaults(func=_cmd_reset_bind)

    p_test = sub.add_parser("test-notify", help="Enqueue a live test card to Feishu")
    p_test.add_argument("--message", default="本机 Antigravity 飞书通知插件自检消息：连接与推送正常。")
    p_test.set_defaults(func=_cmd_test_notify)

    p_doc = sub.add_parser("doctor", help="Validate plugin manifests, venv, and dependencies")
    p_doc.set_defaults(func=_cmd_doctor)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
