#!/usr/bin/env python3
"""Antigravity lifecycle hook dispatcher for feishu-notifier.

Design constraints (Antigravity & Google compliance):
- Pure Python stdlib only: executes in ~20ms and never calls external networks directly.
- Never blocks or overrides Antigravity tool permissions or stop behavior.
- Writes redacted events atomically into the private spool dir for the Sidecar daemon.
- Always fails open with valid protojson on stdout so it can never disrupt an agent turn.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import time
from typing import Any, Dict, List

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from lib.common import (  # noqa: E402
    atomic_write_json,
    build_preview_text,
    classify_turn_trigger,
    extract_command_signatures,
    extract_project_label,
    format_markdown_for_feishu,
    get_inflight_dir,
    get_state_dir,
    is_subagent_conversation,
    is_turbo_exempt,
    load_settings,
    read_last_assistant_reply,
    redact_text,
    safe_filename_token,
    short_conv_id,
    spool_event,
    truncate_text,
)


def _emit_ok(event_name: str) -> None:
    # Strict protojson compliance per Antigravity hooks.md:
    # Stop requires a "decision" field (anything other than "continue" permits stopping).
    # PreToolUse / PostToolUse / PreInvocation / SessionStart accept {}.
    if event_name == "Stop":
        sys.stdout.write('{"decision": "allow"}\n')
    else:
        sys.stdout.write("{}\n")
    sys.stdout.flush()


def _summarize_tool_call(tool_name: str, args: Dict[str, Any]) -> str:
    if tool_name == "run_command":
        summary = str(args.get("toolSummary") or "").strip()
        cmd = str(args.get("CommandLine") or args.get("command") or "").strip()
        text = f"{summary}: {cmd}" if (summary and cmd) else (cmd or summary)
        return truncate_text(redact_text(text), 180)
    if tool_name in ("read_file", "write_file", "edit_file"):
        path = str(args.get("Path") or args.get("path") or "").strip()
        return truncate_text(redact_text(path), 160)
    if tool_name == "call_mcp_tool":
        srv = str(args.get("ServerName") or "").strip()
        tn = str(args.get("ToolName") or "").strip()
        return truncate_text(f"{srv}/{tn}".strip("/"), 120)
    if tool_name == "ask_custom_permission":
        grant = str(args.get("Grant") or "").strip()
        return truncate_text(redact_text(grant), 160)
    return tool_name


def _parse_ask_question(args: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_qs = args.get("questions")
    if not isinstance(raw_qs, list):
        return []
    parsed: List[Dict[str, Any]] = []
    for item in raw_qs[:4]:
        if not isinstance(item, dict):
            continue
        q_text = truncate_text(redact_text(str(item.get("question") or "")), 160)
        opts_raw = item.get("options") or []
        opts: List[str] = []
        if isinstance(opts_raw, list):
            for o in opts_raw[:6]:
                opts.append(truncate_text(redact_text(str(o)), 60))
        if q_text:
            parsed.append({"question": q_text, "options": opts})
    return parsed


def _inflight_path(state_dir: pathlib.Path, conv_id: str, tool_id: str, tool_name: str) -> pathlib.Path:
    key = tool_id.strip() if tool_id.strip() else f"{short_conv_id(conv_id)}_{tool_name}"
    return get_inflight_dir(state_dir) / f"{safe_filename_token(key, 80)}.json"


def _clear_inflight_for_conversation(state_dir: pathlib.Path, conv_id: str) -> None:
    if not conv_id:
        return
    inflight_dir = get_inflight_dir(state_dir)
    for fp in inflight_dir.glob("*.json"):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            if data.get("conversation_id") == conv_id:
                fp.unlink(missing_ok=True)
        except Exception:
            continue


def _handle(payload: Dict[str, Any]) -> str:
    event_name = str(payload.get("hookEventName") or "").strip()
    if not event_name:
        return ""

    # Fast-exit for non-first PreInvocation steps before touching disk
    if event_name == "PreInvocation":
        try:
            inv_num = int(payload.get("invocationNum", 0))
        except (TypeError, ValueError):
            inv_num = 0
        if inv_num != 0:
            return event_name

    state_dir = get_state_dir()
    settings = load_settings(state_dir)
    if not settings.get("enabled", True):
        return event_name

    conv_id = str(payload.get("conversationId") or "").strip()
    short_id = short_conv_id(conv_id)
    project = extract_project_label(payload)
    now = time.time()

    # Subagent filtering (skipped by default to avoid flooding IM)
    is_subagent = is_subagent_conversation(payload)
    if is_subagent and not settings.get("notify_subagents", False):
        # Still clean up inflight markers on Stop/PostToolUse just in case
        if event_name == "Stop" and conv_id:
            _clear_inflight_for_conversation(state_dir, conv_id)
        return event_name

    if event_name == "SessionStart":
        # SessionStart is followed immediately by PreInvocation(invocationNum=0) on first turn;
        # no extra card needed here to prevent duplicate "start" notifications.
        return event_name

    if event_name == "PreInvocation":
        if not settings.get("notify_on_start", True):
            return event_name
        start_mode = str(settings.get("start_notify_mode", "automation_only") or "automation_only")
        if start_mode == "off":
            return event_name

        trigger_kind, trigger_label, prompt_summary = classify_turn_trigger(payload)
        if trigger_kind == "subagent" and not settings.get("notify_subagents", False):
            return event_name
        if trigger_kind == "system_continuation":
            return event_name
        if start_mode == "automation_only" and trigger_kind not in ("scheduled_wakeup", "scheduled_sidecar"):
            return event_name

        prompt_full = format_markdown_for_feishu(str(payload.get("lastUserInput") or ""), max_chars=3000)
        if trigger_kind == "scheduled_wakeup" and prompt_summary:
            # For scheduled wakeups, lastUserInput is the original session prompt; prefer extracted wakeup content
            prompt_full = prompt_summary
        spool_event(
            {
                "event_type": "task_start",
                "conversation_id": conv_id,
                "short_id": short_id,
                "project": project,
                "trigger_kind": trigger_kind,
                "trigger_label": trigger_label,
                "prompt_summary": prompt_summary or build_preview_text(prompt_full, 200),
                "prompt_full": prompt_full,
                "timestamp": now,
                "dedup_key": f"start:{conv_id}:{int(payload.get('initialNumSteps', 0))}",
            },
            state_dir=state_dir,
        )
        return event_name

    if event_name == "PreToolUse":
        tc = payload.get("toolCall") or {}
        tool_name = str(tc.get("name") or "").strip()
        tool_id = str(tc.get("id") or "").strip()
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}

        if tool_name in ("ask_question", "ask_custom_permission"):
            if settings.get("notify_on_input", True):
                questions = _parse_ask_question(args) if tool_name == "ask_question" else []
                detail = _summarize_tool_call(tool_name, args)
                spool_event(
                    {
                        "event_type": "need_input",
                        "conversation_id": conv_id,
                        "short_id": short_id,
                        "project": project,
                        "tool_name": tool_name,
                        "tool_id": tool_id,
                        "questions": questions,
                        "detail": detail,
                        "timestamp": now,
                        "dedup_key": f"input:{conv_id}:{tool_id or payload.get('stepIdx', '')}",
                    },
                    state_dir=state_dir,
                )
            return event_name

        # Track potentially permission-gated tools in inflight/ for watchdog detection
        if settings.get("notify_on_permission_wait", True) and tool_name and not is_turbo_exempt(settings, project, conv_id):
            bypass_sandbox = bool(args.get("BypassSandbox", False))
            cmd_signatures: List[List[str]] = []
            if tool_name == "run_command":
                raw_cmd = str(args.get("CommandLine") or args.get("command") or "")
                cmd_signatures = extract_command_signatures(raw_cmd)
                # Unified 10s check: if the command starts executing within 10s (verified via ps/transcript),
                # the marker is cleared automatically with zero notification; only unexecuted commands alert.
                alert_after = int(settings.get("permission_wait_cmd_sec", 10))
            elif tool_name == "call_mcp_tool":
                alert_after = int(settings.get("permission_wait_mcp_sec", 25))
            else:
                alert_after = int(settings.get("permission_wait_default_sec", 15))

            raw_step = payload.get("stepIdx")
            step_idx = int(raw_step) if isinstance(raw_step, int) else None
            marker = {
                "conversation_id": conv_id,
                "short_id": short_id,
                "project": project,
                "tool_name": tool_name,
                "tool_id": tool_id,
                "step_idx": step_idx,
                "transcript_path": str(payload.get("transcriptPath") or ""),
                "cmd_signatures": cmd_signatures,
                "detail": _summarize_tool_call(tool_name, args),
                "bypass_sandbox": bypass_sandbox,
                "created_at": now,
                "alert_after_sec": alert_after,
                "alerted": False,
            }
            atomic_write_json(_inflight_path(state_dir, conv_id, tool_id, tool_name), marker, mode=0o600)
        return event_name

    if event_name == "PostToolUse":
        tc = payload.get("toolCall") or {}
        tool_name = str(tc.get("name") or "").strip()
        tool_id = str(tc.get("id") or "").strip()
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}

        # Tool completed (or approval was granted) -> remove inflight watchdog marker
        try:
            _inflight_path(state_dir, conv_id, tool_id, tool_name).unlink(missing_ok=True)
        except OSError:
            pass

        # Detect artifacts explicitly requesting user review ("Proceed" button)
        if (
            tool_name in ("write_file", "edit_file")
            and settings.get("notify_on_input", True)
            and not is_turbo_exempt(settings, project, conv_id)
        ):
            meta = args.get("ArtifactMetadata")
            if isinstance(meta, dict) and bool(meta.get("RequestFeedback", False)):
                raw_summary = str(meta.get("Summary") or args.get("Path") or "")
                detail_full = format_markdown_for_feishu(raw_summary, max_chars=3000)
                summary = build_preview_text(detail_full, 200)
                spool_event(
                    {
                        "event_type": "review_requested",
                        "conversation_id": conv_id,
                        "short_id": short_id,
                        "project": project,
                        "detail": summary,
                        "detail_full": detail_full,
                        "timestamp": now,
                        "dedup_key": f"review:{conv_id}:{tool_id or payload.get('stepIdx', '')}",
                    },
                    state_dir=state_dir,
                )
        return event_name

    if event_name == "Stop":
        _clear_inflight_for_conversation(state_dir, conv_id)
        if not settings.get("notify_on_stop", True):
            return event_name
        reason = str(payload.get("terminationReason") or "NO_TOOL_CALL").strip()
        if reason == "USER_CANCELED" and not settings.get("notify_on_cancel", False):
            return event_name
        fully_idle = bool(payload.get("fullyIdle", True))
        is_error_reason = reason in (
            "ERROR",
            "MAX_INVOCATIONS",
            "MAX_FORCED_INVOCATIONS",
            "MAX_TOKEN_BUDGET_EXCEEDED",
        )
        # Do not notify when the main session merely yields while subagents/background tasks are still running
        if settings.get("notify_only_when_fully_idle", True) and (not fully_idle) and (not is_error_reason):
            return event_name

        raw_err = str(payload.get("error") or "")
        error_full = format_markdown_for_feishu(raw_err, max_chars=3000) if raw_err else ""
        error_text = truncate_text(error_full, 220) if error_full else ""
        preview_md, full_md, raw_chars = read_last_assistant_reply(payload, max_chars=5500)
        spool_event(
            {
                "event_type": "task_stop",
                "conversation_id": conv_id,
                "short_id": short_id,
                "project": project,
                "termination_reason": reason,
                "error": error_text,
                "error_full": error_full,
                "fully_idle": fully_idle,
                "assistant_excerpt": preview_md,
                "assistant_full": full_md,
                "assistant_char_count": raw_chars,
                "timestamp": now,
                "dedup_key": f"stop:{conv_id}:{payload.get('executionNum', 0)}:{reason}",
            },
            state_dir=state_dir,
        )
        return event_name

    return event_name


def main() -> None:
    event_name = ""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict):
            event_name = _handle(payload)
    except Exception:
        # Fail-open by design: a notification hook must never break an agent loop.
        pass
    _emit_ok(event_name)


if __name__ == "__main__":
    main()
