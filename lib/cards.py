"""Feishu Interactive Card JSON 2.0 builders with native collapsible_panel support.

Follows official Feishu Card JSON 2.0 specification:
- Explicit `"schema": "2.0"` with `"body": {"elements": [...]}`.
- Uses native `"collapsible_panel"` (expanded=false) for long replies/prompts/errors
  so users see a crisp preview and can click to expand full Markdown directly inside Feishu.
- Uses `"markdown"` with `"text_size": "notation"` instead of deprecated JSON 1.0 `"note"`.
"""
from __future__ import annotations

import datetime
import socket
from typing import Any, Dict, List, Optional

EXPAND_THRESHOLD_CHARS = 260


def _fmt_time(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _clean_md(text: str) -> str:
    return (text or "").replace("\r\n", "\n").strip()


def _collapsible_panel(
    panel_title: str,
    full_markdown: str,
    element_id: str = "detail_panel",
) -> Dict[str, Any]:
    return {
        "tag": "collapsible_panel",
        "element_id": element_id,
        "direction": "vertical",
        "vertical_spacing": "8px",
        "padding": "8px",
        "expanded": False,
        "background_color": "grey",
        "border": {
            "color": "grey",
            "corner_radius": "6px",
        },
        "header": {
            "title": {
                "tag": "markdown",
                "content": f"**{panel_title}**",
            },
            "background_color": "grey",
            "icon": {
                "tag": "standard_icon",
                "token": "down-bold_outlined",
                "color": "grey",
                "size": "12px 12px",
            },
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "elements": [
            {
                "tag": "markdown",
                "content": _clean_md(full_markdown),
            }
        ],
    }


def _base_card_v2(
    title: str,
    template: str,
    lines: List[str],
    footer: str,
    collapsible: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    elements: List[Dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": "\n".join(ln for ln in lines if ln),
        }
    ]
    if collapsible is not None:
        elements.append(collapsible)
    if footer:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>{_clean_md(footer)}</font>",
                "text_size": "notation",
            }
        )
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "enable_forward": False,
        },
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "body": {
            "elements": elements,
        },
    }


def build_fallback_plain_card(card: Dict[str, Any]) -> Dict[str, Any]:
    """Strip collapsible_panel / rich markdown to a guaranteed-safe Card 2.0 fallback."""
    header = card.get("header") or {}
    title = str((header.get("title") or {}).get("content") or "🔔 Antigravity 通知")
    template = str(header.get("template") or "blue")
    elems = ((card.get("body") or {}).get("elements") or [])
    first_md = ""
    for el in elems:
        if isinstance(el, dict) and el.get("tag") == "markdown":
            first_md = str(el.get("content") or "")
            break
    safe_text = first_md[:1800] if first_md else "任务状态已更新，请查看本机 Antigravity App。"
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "enable_forward": False},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "body": {
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "plain_text", "content": safe_text},
                }
            ]
        },
    }


def _title_label(session_title: str, project: str, short_id: str, max_len: int = 26) -> str:
    cand = (session_title or "").strip()
    if not cand:
        proj = (project or "").strip()
        cand = proj if (proj and proj != "无工作区会话") else (short_id or "Antigravity")
    if len(cand) > max_len:
        return cand[: max_len - 1].rstrip() + "…"
    return cand


def build_event_card(
    event: Dict[str, Any],
    privacy_mode: str = "summary",
    remote_reply_enabled: bool = True,
) -> Dict[str, Any]:
    ev_type = str(event.get("event_type", "unknown"))
    project = str(event.get("project", "本机 Antigravity"))
    short_id = str(event.get("short_id", "unknown"))
    session_title = str(event.get("session_title") or "").strip()
    title_name = _title_label(session_title, project, short_id)
    ts = float(event.get("timestamp", 0) or 0)
    host = socket.gethostname().split(".")[0]
    time_str = _fmt_time(ts) if ts > 0 else "--:--:--"
    minimal = privacy_mode == "minimal"

    if ev_type == "task_start":
        trigger_kind = str(event.get("trigger_kind") or "")
        trigger_label = str(event.get("trigger_label") or "").strip()
        if trigger_kind == "scheduled_sidecar":
            title = f"🤖 {title_name} 自动化任务开始"
        elif trigger_kind == "scheduled_wakeup":
            title = f"⏰ {title_name} 定时任务开始"
        else:
            title = f"🚀 {title_name} 任务开始执行"
        template = "blue"
        lines = [
            f"**项目**：`{project}`　|　**会话**：`{short_id}`",
            f"**时间**：{time_str}（{host}）",
        ]
        if trigger_label:
            lines.append(f"**触发来源**：{_clean_md(trigger_label)}")

        collapsible = None
        if not minimal:
            full_prompt = _clean_md(str(event.get("prompt_full") or ""))
            preview_prompt = _clean_md(str(event.get("prompt_summary") or ""))
            if full_prompt and len(full_prompt) > EXPAND_THRESHOLD_CHARS:
                if preview_prompt:
                    lines.append(f"**任务摘要**：\n{preview_prompt}")
                collapsible = _collapsible_panel(
                    f"📄 点击展开完整任务指令（共 {len(full_prompt)} 字）",
                    full_prompt,
                    element_id="start_prompt_panel",
                )
            elif full_prompt or preview_prompt:
                lines.append(f"**指令**：{full_prompt or preview_prompt}")

        footer = "任务完成后将自动推送结果卡片"
        return _base_card_v2(title, template, lines, footer, collapsible=collapsible)

    if ev_type == "need_input":
        title = f"⏸️ {title_name} 需要你的输入"
        template = "orange"
        tool_name = str(event.get("tool_name", "ask_question"))
        lines = [
            f"**项目**：`{project}`　|　**会话**：`{short_id}`",
            f"**等待类型**：{'交互式提问' if tool_name == 'ask_question' else '自定义权限确认'}（{time_str}）",
        ]
        collapsible = None
        if not minimal:
            questions = event.get("questions") or []
            if isinstance(questions, list) and questions:
                q_blocks: List[str] = []
                for idx, q in enumerate(questions, start=1):
                    q_text = _clean_md(str(q.get("question", "")))
                    opts = q.get("options") or []
                    block = f"**问题 {idx}**：{q_text}"
                    if isinstance(opts, list) and opts:
                        opt_lines = "\n".join(f"- {o}" for o in opts)
                        block += f"\n{opt_lines}"
                    q_blocks.append(block)
                full_q = "\n\n".join(q_blocks)
                if len(full_q) > EXPAND_THRESHOLD_CHARS and len(questions) > 1:
                    lines.append(q_blocks[0])
                    collapsible = _collapsible_panel(
                        f"📋 点击展开全部 {len(questions)} 个问题与选项",
                        full_q,
                        element_id="questions_panel",
                    )
                else:
                    lines.append(full_q)
            elif event.get("detail"):
                lines.append(f"**详情**：{_clean_md(str(event['detail']))}")
        footer = "此类弹窗需回到 Mac Antigravity App 点选确认（安全规范：绝不自动代点权限）"
        return _base_card_v2(title, template, lines, footer, collapsible=collapsible)

    if ev_type == "review_requested":
        title = f"📝 {title_name} 有待审方案等待确认"
        template = "orange"
        lines = [
            f"**项目**：`{project}`　|　**会话**：`{short_id}`",
            f"**时间**：{time_str}（{host}）",
        ]
        collapsible = None
        if not minimal and event.get("detail"):
            detail_full = _clean_md(str(event.get("detail_full") or event.get("detail") or ""))
            detail_short = _clean_md(str(event["detail"]))
            if len(detail_full) > EXPAND_THRESHOLD_CHARS:
                lines.append(f"**摘要**：{detail_short}")
                collapsible = _collapsible_panel(
                    f"📄 点击展开完整文档说明（共 {len(detail_full)} 字）",
                    detail_full,
                    element_id="review_panel",
                )
            else:
                lines.append(f"**摘要**：{detail_full}")
        footer = (
            "可在 Mac 点选 Proceed，或直接引用回复此卡片下达修改意见"
            if remote_reply_enabled
            else "请回到 Mac Antigravity App 查看并确认"
        )
        return _base_card_v2(title, template, lines, footer, collapsible=collapsible)

    if ev_type == "permission_wait":
        title = f"🔐 {title_name} 可能等待权限审批"
        template = "orange"
        tool_name = str(event.get("tool_name", "tool"))
        waited = int(event.get("waited_sec", 0) or 0)
        lines = [
            f"**项目**：`{project}`　|　**会话**：`{short_id}`",
            f"**挂起工具**：`{tool_name}`（已等待约 {waited} 秒）",
        ]
        if not minimal and event.get("detail"):
            lines.append(f"**操作摘要**：`{_clean_md(str(event['detail']))}`")
        if event.get("bypass_sandbox"):
            lines.append("⚠️ 该命令申请在沙箱外执行，大概率正在等待你点击「允许」")
        footer = "安全合规约束：权限审批需在 Mac 本地亲自点击，本插件不会自动放行"
        return _base_card_v2(title, template, lines, footer)

    if ev_type == "task_stop":
        reason = str(event.get("termination_reason", "NO_TOOL_CALL"))
        is_error = reason in ("ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED")
        is_cancel = reason == "USER_CANCELED"
        fully_idle = bool(event.get("fully_idle", True))

        if is_error:
            title = f"⚠️ {title_name} 任务异常中断"
            template = "red"
        elif is_cancel:
            title = f"🛑 {title_name} 任务已取消"
            template = "grey"
        else:
            title = f"✅ {title_name} 任务已结束"
            template = "green"

        reason_label = {
            "NO_TOOL_CALL": "本轮已完成，等待你的下一步指令",
            "ERROR": "运行报错中断",
            "MAX_INVOCATIONS": "达到单轮调用次数上限",
            "MAX_FORCED_INVOCATIONS": "达到连续执行上限",
            "MAX_TOKEN_BUDGET_EXCEEDED": "超出 Token 预算上限",
            "USER_CANCELED": "已由你手动取消",
            "TERMINAL_STEP_TYPE": "触发终止步骤结束",
        }.get(reason, reason)

        lines = [
            f"**项目**：`{project}`　|　**会话**：`{short_id}`",
            f"**状态**：{reason_label}（{time_str}）",
        ]
        if not fully_idle and not is_error:
            lines.append("⏳ **后台提示**：当前仍有子代理或后台命令在继续运行")

        collapsible = None
        if not minimal:
            err_full = _clean_md(str(event.get("error_full") or event.get("error") or ""))
            if err_full:
                if len(err_full) > EXPAND_THRESHOLD_CHARS:
                    lines.append(f"**错误摘要**：{_clean_md(str(event.get('error') or err_full[:200]))}")
                    collapsible = _collapsible_panel(
                        f"🪵 点击展开完整报错信息（共 {len(err_full)} 字）",
                        err_full,
                        element_id="error_panel",
                    )
                else:
                    lines.append(f"**错误信息**：{err_full}")

            full_reply = _clean_md(str(event.get("assistant_full") or ""))
            preview_reply = _clean_md(str(event.get("assistant_excerpt") or ""))
            raw_chars = int(event.get("assistant_char_count") or len(full_reply) or len(preview_reply))

            if full_reply and len(full_reply) > EXPAND_THRESHOLD_CHARS:
                if preview_reply:
                    lines.append(f"**回复预览**：\n{preview_reply}")
                # If no error panel already occupies collapsible, attach full reply panel
                if collapsible is None:
                    collapsible = _collapsible_panel(
                        f"📄 点击展开完整回复（共 {raw_chars} 字）",
                        full_reply,
                        element_id="reply_panel",
                    )
            elif full_reply or preview_reply:
                lines.append(f"**回复内容**：\n{full_reply or preview_reply}")

        footer = (
            "直接引用回复此卡片，即可通过官方 agentapi 向该会话继续发指令"
            if remote_reply_enabled
            else f"来源：{host} · 发送 /status 可查看最近会话"
        )
        return _base_card_v2(title, template, lines, footer, collapsible=collapsible)

    # Generic fallback / test card
    title = str(event.get("title") or "🔔 Antigravity 通知")
    template = str(event.get("template") or "indigo")
    detail_full = _clean_md(str(event.get("detail_full") or event.get("detail") or "飞书长连接与通知通道正常。"))
    detail_short = _clean_md(str(event.get("detail") or detail_full[:200]))
    lines = [
        f"**主机**：`{host}`　|　**时间**：{time_str}",
        detail_short if len(detail_full) > EXPAND_THRESHOLD_CHARS else detail_full,
    ]
    collapsible = None
    if len(detail_full) > EXPAND_THRESHOLD_CHARS:
        collapsible = _collapsible_panel(
            f"📄 点击展开完整详情（共 {len(detail_full)} 字）",
            detail_full,
            element_id="test_panel",
        )
    return _base_card_v2(title, template, lines, "Antigravity Feishu Notifier", collapsible=collapsible)


def build_info_card(title: str, lines: List[str], template: str = "wathet", footer: str = "") -> Dict[str, Any]:
    return _base_card_v2(title, template, lines, footer)
