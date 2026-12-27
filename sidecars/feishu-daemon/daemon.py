#!/usr/bin/env python3
"""Antigravity Sidecar daemon: Feishu Official OpenAPI + WebSocket Long Connection.

Compliance & safety guarantees:
- Official Feishu SDK (lark-oapi) + WebSocket long connection (zero public IP / zero unofficial protocol).
- Only accepts private DMs (chat_type == "p2p") from the single verified owner_open_id.
- One-time 6-digit bind code prevents unauthorized binding even in multi-person enterprise tenants.
- Conservative client-side rate limiting + event deduplication + stale event TTL.
- Remote continuation strictly uses official `agentapi send-message --as-user` (never auto-approves permissions).
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import pathlib
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from lib.cards import build_event_card, build_fallback_plain_card, build_info_card  # noqa: E402
from lib.common import (  # noqa: E402
    atomic_write_json,
    get_inflight_dir,
    get_queue_dir,
    get_state_dir,
    is_command_running_under_antigravity,
    is_tool_still_blocked_in_transcript,
    is_turbo_exempt,
    load_credentials,
    load_settings,
    load_state,
    redact_text,
    save_settings,
    save_state,
    short_conv_id,
    truncate_text,
)
from lib.ratelimit import EventDeduplicator, SlidingWindowCounter, TokenBucketRateLimiter  # noqa: E402

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"


def _setup_logging(state_dir: pathlib.Path) -> logging.Logger:
    log_path = state_dir / "daemon.log"
    logger = logging.getLogger("feishu-notifier")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter(LOG_FORMAT)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    try:
        from logging.handlers import RotatingFileHandler

        fh = RotatingFileHandler(str(log_path), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass
    return logger


def _find_agentapi() -> Optional[str]:
    found = shutil.which("agentapi")
    if found:
        return found
    cand = pathlib.Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"
    if cand.is_file():
        return str(cand)
    return None


class FeishuTransport:
    """Thin wrapper over official lark-oapi OpenAPI IM client."""

    def __init__(self, app_id: str, app_secret: str, logger: logging.Logger) -> None:
        import lark_oapi as lark

        self._lark = lark
        self._app_id = app_id
        self._app_secret = app_secret
        self._logger = logger
        self._client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    def _post_card(self, open_id: str, card: Dict[str, Any]) -> Tuple[bool, str, str]:
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        req = (
            CreateMessageRequest.builder()
            .receive_id_type("open_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(open_id)
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.create(req)
        if not resp.success():
            return False, "", f"code={resp.code} msg={resp.msg}"
        msg_id = ""
        if getattr(resp, "data", None) is not None:
            msg_id = str(getattr(resp.data, "message_id", "") or "")
        return True, msg_id, ""

    def send_card(self, open_id: str, card: Dict[str, Any]) -> Tuple[bool, str, str]:
        """Send an interactive Card 2.0 to open_id; auto-fallback to plain card on schema rejection."""
        ok, msg_id, err = self._post_card(open_id, card)
        if ok:
            return True, msg_id, ""
        # Fallback once if rich markdown / collapsible_panel triggered a Feishu card syntax error
        self._logger.warning("Rich Card 2.0 send failed (%s); retrying with plain fallback card.", err)
        fallback = build_fallback_plain_card(card)
        return self._post_card(open_id, fallback)

    def reply_text(self, message_id: str, text: str) -> Tuple[bool, str]:
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.reply(req)
        if not resp.success():
            return False, f"code={resp.code} msg={resp.msg}"
        return True, ""


class NotifierEngine:
    """Core daemon engine (decoupled from WebSocket transport for clean unit testing)."""

    def __init__(
        self,
        state_dir: pathlib.Path,
        transport: Any,
        logger: logging.Logger,
        agentapi_runner: Optional[Any] = None,
        conv_info_fetcher: Optional[Any] = None,
        cmd_running_checker: Optional[Any] = None,
    ) -> None:
        self.state_dir = state_dir
        self.transport = transport
        self.logger = logger
        self._agentapi_runner = agentapi_runner or self._default_agentapi_send
        self._conv_info_fetcher = conv_info_fetcher or self._default_fetch_conversation_info
        self._cmd_running_checker = cmd_running_checker or is_command_running_under_antigravity
        self._lock = threading.RLock()
        self._outbound_limiter = TokenBucketRateLimiter(rate_per_sec=0.65, capacity=3.0)
        self._inbound_reply_limiter = SlidingWindowCounter(max_events=10, window_sec=60.0)
        self._outbound_dedup = EventDeduplicator(max_entries=500)
        self._inbound_dedup = EventDeduplicator(max_entries=500)
        self._conv_info_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._ws_connected = False

    def _default_fetch_conversation_info(self, conversation_id: str) -> Dict[str, Any]:
        """Query official local ConversationService/GetConversation for real sidebar title & parent info."""
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not addr or not conversation_id:
            return {}
        try:
            req = urllib.request.Request(
                f"http://{addr}/product.v1.ConversationService/GetConversation",
                data=json.dumps({"conversationId": conversation_id}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                return {}
            ann = data.get("annotations") if isinstance(data.get("annotations"), dict) else {}
            st = data.get("state") if isinstance(data.get("state"), dict) else {}
            md = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            raw_title = str(ann.get("title") or "").strip()
            raw_summary = str(st.get("summary") or "").strip()
            title = truncate_text(redact_text(raw_title), 40) if raw_title else ""
            summary = truncate_text(redact_text(raw_summary), 26) if raw_summary else ""
            return {
                "title": title,
                "summary": summary,
                "run_state": str(st.get("runState") or ""),
                "is_subagent": bool(str(md.get("parentConversationId") or "").strip()),
            }
        except Exception:
            return {}

    def _get_conversation_info(self, conversation_id: str) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            return {}
        now = time.monotonic()
        cached = self._conv_info_cache.get(cid)
        # Cache 60s when we have a real title, 10s when title is still pending generation
        if cached is not None:
            ts, info = cached
            ttl = 60.0 if info.get("title") else 10.0
            if (now - ts) < ttl:
                return info
        info = self._conv_info_fetcher(cid) or {}
        if len(self._conv_info_cache) > 200:
            self._conv_info_cache.clear()
        self._conv_info_cache[cid] = (now, info)
        return info

    def set_ws_connected(self, connected: bool) -> None:
        with self._lock:
            self._ws_connected = connected
            state = load_state(self.state_dir)
            state["ws_connected"] = connected
            state["daemon_pid"] = os.getpid()
            state["daemon_heartbeat"] = time.time()
            save_state(state, self.state_dir)

    def touch_heartbeat(self) -> None:
        with self._lock:
            state = load_state(self.state_dir)
            state["daemon_pid"] = os.getpid()
            state["daemon_heartbeat"] = time.time()
            state["ws_connected"] = self._ws_connected
            save_state(state, self.state_dir)

    def _default_agentapi_send(self, conversation_id: str, prompt: str) -> Tuple[bool, str]:
        exe = _find_agentapi()
        if not exe:
            return False, "本机未找到 agentapi 可执行文件（需在 Antigravity App 内启用插件运行）"
        try:
            proc = subprocess.run(
                [exe, "send-message", "--as-user", conversation_id, prompt],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "调用 agentapi 超时（15s）"
        except OSError as exc:
            return False, f"调用 agentapi 失败：{exc}"

        if proc.returncode != 0:
            err = truncate_text(redact_text(proc.stderr or proc.stdout or f"exit {proc.returncode}"), 200)
            return False, err
        return True, ""

    def _record_conversation(self, state: Dict[str, Any], event: Dict[str, Any]) -> None:
        cid = str(event.get("conversation_id") or "").strip()
        if not cid:
            return
        convs = state.setdefault("conversations", {})
        prev = convs.get(cid) if isinstance(convs.get(cid), dict) else {}
        convs[cid] = {
            "conversation_id": cid,
            "short_id": short_conv_id(cid),
            "title": str(event.get("session_title") or prev.get("title") or ""),
            "project": str(event.get("project") or prev.get("project") or "本机 Antigravity"),
            "last_event": str(event.get("event_type") or prev.get("last_event") or ""),
            "prompt_summary": str(event.get("prompt_summary") or prev.get("prompt_summary") or ""),
            "updated_at": float(event.get("timestamp") or time.time()),
        }
        state["last_conversation_id"] = cid

    def process_event(self, event: Dict[str, Any]) -> bool:
        """Process one spooled event and send a Feishu card if allowed. Returns True if sent."""
        settings = load_settings(self.state_dir)
        now = time.time()

        ts = float(event.get("timestamp") or now)
        ttl = int(settings.get("event_ttl_sec", 300))
        if (now - ts) > ttl:
            self.logger.info("Skipping stale event (%ss old): %s", int(now - ts), event.get("event_type"))
            return False

        dedup_key = str(event.get("dedup_key") or "").strip()
        if dedup_key and self._outbound_dedup.is_duplicate(dedup_key, ttl_sec=45.0):
            return False

        ev_type = str(event.get("event_type") or "")
        cid = str(event.get("conversation_id") or "").strip()
        if cid and ev_type != "test":
            conv_info = self._get_conversation_info(cid)
            # Second-layer subagent filter backed by ConversationService parentConversationId
            if conv_info.get("is_subagent") and not settings.get("notify_subagents", False):
                self.logger.info("Skipping subagent event (%s) conv=%s", ev_type, short_conv_id(cid))
                return False
            resolved_title = str(
                conv_info.get("title")
                or conv_info.get("summary")
                or event.get("session_title")
                or ""
            ).strip()
            if resolved_title:
                event = dict(event)
                event["session_title"] = resolved_title

        with self._lock:
            state = load_state(self.state_dir)
            self._record_conversation(state, event)
            owner_open_id = str(state.get("owner_open_id") or "").strip()
            save_state(state, self.state_dir)
        if not settings.get("enabled", True) and ev_type != "test":
            return False

        muted_until = float(settings.get("muted_until_ts", 0) or 0)
        if muted_until > now and ev_type != "test":
            self.logger.info("Muted until %s; suppressed event %s", int(muted_until), ev_type)
            return False

        if not owner_open_id:
            self.logger.info("Event %s dropped: no Feishu owner bound yet (send /bind <code> to bot).", ev_type)
            return False

        card = build_event_card(
            event,
            privacy_mode=str(settings.get("privacy_mode", "summary")),
            remote_reply_enabled=bool(settings.get("remote_reply_enabled", True)),
        )

        if not self._outbound_limiter.wait_and_acquire(cost=1.0, max_wait_sec=10.0):
            self.logger.warning("Rate limiter saturated; dropping event %s", ev_type)
            return False

        ok, msg_id, err = self.transport.send_card(owner_open_id, card)
        if not ok:
            self.logger.error("Feishu send_card failed for %s: %s", ev_type, err)
            return False

        cid = str(event.get("conversation_id") or "").strip()
        if msg_id and cid:
            with self._lock:
                state = load_state(self.state_dir)
                state.setdefault("msg_to_conversation", {})[msg_id] = cid
                save_state(state, self.state_dir)

        self.logger.info("Sent Feishu card (%s) conv=%s msg_id=%s", ev_type, short_conv_id(cid), msg_id)
        return True

    def drain_queue_once(self) -> int:
        qdir = get_queue_dir(self.state_dir)
        files = sorted(qdir.glob("*.json"))
        processed = 0
        for fp in files:
            try:
                event = json.loads(fp.read_text(encoding="utf-8"))
            except Exception as exc:
                self.logger.warning("Removing unreadable spool file %s: %s", fp.name, exc)
                fp.unlink(missing_ok=True)
                continue
            # Remove before/after sending: remove first only after reading so crash won't loop-spam
            fp.unlink(missing_ok=True)
            if isinstance(event, dict):
                try:
                    self.process_event(event)
                except Exception as exc:
                    self.logger.exception("Error processing event %s: %s", fp.name, exc)
                processed += 1
        return processed

    def scan_inflight_once(self) -> int:
        """Detect tools stalled past their threshold (likely awaiting user permission approval)."""
        settings = load_settings(self.state_dir)
        if not settings.get("notify_on_permission_wait", True):
            return 0

        inflight_dir = get_inflight_dir(self.state_dir)
        now = time.time()
        alerted_count = 0

        for fp in sorted(inflight_dir.glob("*.json")):
            try:
                marker = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                fp.unlink(missing_ok=True)
                continue
            if not isinstance(marker, dict):
                fp.unlink(missing_ok=True)
                continue

            created_at = float(marker.get("created_at", 0) or 0)
            elapsed = now - created_at
            # Clean up orphaned markers (> 2 hours old)
            if created_at <= 0 or elapsed > 7200:
                fp.unlink(missing_ok=True)
                continue

            if marker.get("alerted"):
                continue

            cid = str(marker.get("conversation_id") or "")
            proj = str(marker.get("project") or "")
            if is_turbo_exempt(settings, proj, cid):
                fp.unlink(missing_ok=True)
                continue

            # For run_command, continuously detect whether the command actually started executing
            # under Antigravity's language_server tree. Once observed running, clear immediately
            # so it will never alert regardless of how long it runs.
            tool_name = str(marker.get("tool_name") or "")
            cmd_sigs = marker.get("cmd_signatures") or []
            if tool_name == "run_command" and cmd_sigs and elapsed >= 1.0:
                if self._cmd_running_checker(cmd_sigs):
                    fp.unlink(missing_ok=True)
                    continue

            threshold = float(marker.get("alert_after_sec", 10) or 10)
            if elapsed >= threshold:
                # Verify against transcript.jsonl so backgrounded/completed tools NEVER false-alarm
                raw_step = marker.get("step_idx")
                step_idx = raw_step if isinstance(raw_step, int) else None
                if not is_tool_still_blocked_in_transcript(
                    str(marker.get("transcript_path") or ""),
                    step_idx,
                    conversation_id=cid,
                ):
                    fp.unlink(missing_ok=True)
                    continue

                # Double-check live runState via ConversationService (bypass short cache)
                if cid:
                    live_info = self._conv_info_fetcher(cid) or {}
                    if live_info.get("run_state") == "RUN_STATE_IDLE" or (
                        live_info.get("is_subagent") and not settings.get("notify_subagents", False)
                    ):
                        fp.unlink(missing_ok=True)
                        continue

                marker["alerted"] = True
                try:
                    atomic_write_json(fp, marker, mode=0o600)
                except OSError:
                    pass
                sent = self.process_event(
                    {
                        "event_type": "permission_wait",
                        "conversation_id": cid,
                        "short_id": marker.get("short_id", "unknown"),
                        "project": proj or "本机 Antigravity",
                        "tool_name": tool_name or "tool",
                        "detail": marker.get("detail", ""),
                        "bypass_sandbox": bool(marker.get("bypass_sandbox", False)),
                        "waited_sec": int(elapsed),
                        "timestamp": now,
                        "dedup_key": f"permwait:{cid}:{marker.get('tool_id', fp.stem)}",
                    }
                )
                if sent:
                    alerted_count += 1
        return alerted_count

    def _recent_conversations_sorted(self, state: Dict[str, Any], limit: int = 5) -> List[Dict[str, Any]]:
        convs = state.get("conversations") or {}
        if not isinstance(convs, dict):
            return []
        items = [v for v in convs.values() if isinstance(v, dict) and v.get("conversation_id")]
        items.sort(key=lambda x: float(x.get("updated_at", 0) or 0), reverse=True)
        return items[:limit]

    def _format_conv_label(self, cid: str, info: Dict[str, Any]) -> str:
        name = str(info.get("title") or info.get("project") or "会话").strip()
        return f"{name} ({short_conv_id(cid)})"

    def _resolve_target_conversation(
        self, state: Dict[str, Any], parent_msg_id: str = "", selector: str = ""
    ) -> Tuple[Optional[str], str]:
        # 1. Explicit quote-reply to a notification card
        if parent_msg_id:
            mapped = (state.get("msg_to_conversation") or {}).get(parent_msg_id)
            if mapped:
                info = (state.get("conversations") or {}).get(mapped) or {}
                return str(mapped), self._format_conv_label(str(mapped), info)

        recent = self._recent_conversations_sorted(state, limit=10)
        # 2. Explicit index (1..N) or short ID prefix
        if selector:
            sel = selector.strip()
            if sel.isdigit():
                idx = int(sel) - 1
                if 0 <= idx < len(recent):
                    item = recent[idx]
                    cid = str(item["conversation_id"])
                    return cid, self._format_conv_label(cid, item)
            for item in recent:
                cid = str(item.get("conversation_id") or "")
                if cid.startswith(sel):
                    return cid, self._format_conv_label(cid, item)
            return None, ""

        # 3. Fallback to most recently active conversation
        last_cid = str(state.get("last_conversation_id") or "").strip()
        if last_cid:
            info = (state.get("conversations") or {}).get(last_cid) or {}
            return last_cid, self._format_conv_label(last_cid, info)
        if recent:
            item = recent[0]
            cid = str(item["conversation_id"])
            return cid, self._format_conv_label(cid, item)
        return None, ""

    def handle_inbound_message(
        self,
        *,
        message_id: str,
        chat_type: str,
        chat_id: str,
        sender_open_id: str,
        message_type: str,
        text: str,
        parent_id: str = "",
    ) -> None:
        """Handle one inbound Feishu DM message with strict owner authorization."""
        if not message_id or self._inbound_dedup.is_duplicate(f"in:{message_id}", ttl_sec=300.0):
            return
        # Strictly private DM only (never respond in group chats)
        if chat_type != "p2p":
            return
        if message_type != "text":
            with self._lock:
                owner = str(load_state(self.state_dir).get("owner_open_id") or "")
            if owner and sender_open_id == owner:
                self.transport.reply_text(message_id, "目前仅支持纯文本指令或文本续聊消息。")
            return

        cleaned = (text or "").strip()
        if not cleaned:
            return

        with self._lock:
            state = load_state(self.state_dir)
            owner_open_id = str(state.get("owner_open_id") or "").strip()
            bind_code = str(state.get("bind_code") or "").strip()

        # 1. Binding flow: /bind <6-digit code>
        if cleaned.startswith("/bind"):
            parts = cleaned.split(maxsplit=1)
            provided = parts[1].strip() if len(parts) > 1 else ""
            if owner_open_id and sender_open_id != owner_open_id:
                # Already bound to another owner -> silently refuse
                self.logger.warning("Rejected /bind attempt from non-owner open_id.")
                return
            if not provided or not bind_code or not hmac.compare_digest(provided, bind_code):
                self.transport.reply_text(
                    message_id,
                    "绑定验证码不正确。请在 Mac 终端或 Antigravity 中运行 status 查看当前 6 位绑定码，然后发送：/bind 123456",
                )
                return
            with self._lock:
                state = load_state(self.state_dir)
                state["owner_open_id"] = sender_open_id
                state["owner_chat_id"] = chat_id
                state["bound_at"] = time.time()
                # Rotate bind code after successful bind (one-time code)
                state["bind_code"] = f"{secrets.randbelow(900000) + 100000}"
                save_state(state, self.state_dir)
            card = build_info_card(
                "✅ 绑定成功：Antigravity 飞书通知已开启",
                [
                    "本机 Antigravity 的任务开始、结束、提问及疑似权限审批等待，都会自动推送到这里。",
                    "常用指令：`/status` 查看状态与会话 · `/mute 30` 静音 30 分钟 · `/reply off` 关闭远程续聊 · `/help` 查看全部指令",
                    "安全说明：仅响应你本人的单聊消息，权限审批弹窗仍需在 Mac 本地亲自点选。",
                ],
                template="green",
                footer="Antigravity Feishu Notifier",
            )
            self.transport.send_card(sender_open_id, card)
            return

        # 2. Unauthorized sender guard
        if not owner_open_id:
            self.transport.reply_text(
                message_id,
                "本机插件尚未绑定。请先在 Antigravity 里问「查看飞书通知绑定码」，再私聊发送 `/bind 6位验证码`。",
            )
            return
        if sender_open_id != owner_open_id:
            self.logger.warning("Ignored DM from unauthorized open_id.")
            return

        # 3. Owner slash commands
        low = cleaned.lower()
        if low in ("/help", "help", "帮助"):
            help_text = (
                "Antigravity 飞书助手可用指令：\n"
                "• /status — 查看连接状态与最近 5 个会话\n"
                "• /mute [分钟] — 临时静音（默认 30 分钟）\n"
                "• /unmute — 取消静音\n"
                "• /reply on|off — 开启或关闭飞书远程续聊\n"
                "• /privacy summary|minimal — 切换摘要/极简隐私模式\n"
                "• /start auto|all|off — 切换开始通知范围（默认仅自动化任务）\n"
                "• /turbo [project 项目名|list|remove 名称] — 将会话或项目标为 Turbo（跳过权限/审查提醒）\n"
                "• /perm on|off — 全局开关疑似权限等待提醒\n"
                "• /r <序号或短ID> <内容> — 给指定会话发消息\n"
                "• 直接引用回复某张通知卡片（或直接发文字）— 向对应/最近会话续聊"
            )
            self.transport.reply_text(message_id, help_text)
            return

        if low in ("/status", "/list", "状态"):
            settings = load_settings(self.state_dir)
            with self._lock:
                state = load_state(self.state_dir)
            recent = self._recent_conversations_sorted(state, limit=5)
            muted_rem = max(0, int(float(settings.get("muted_until_ts", 0) or 0) - time.time()))
            start_mode_label = {
                "automation_only": "仅自动化任务",
                "all": "全部任务",
                "off": "关闭",
            }.get(str(settings.get("start_notify_mode", "automation_only")), "仅自动化任务")
            lines = [
                f"**远程续聊**：{'开启' if settings.get('remote_reply_enabled') else '关闭'}　|　**隐私模式**：`{settings.get('privacy_mode')}`",
                f"**开始提醒**：{start_mode_label}　|　**静音状态**：{f'剩余 {muted_rem // 60 + 1} 分钟' if muted_rem > 0 else '未静音'}",
            ]
            if recent:
                lines.append("**最近活跃会话**：")
                for idx, item in enumerate(recent, start=1):
                    title_str = str(item.get("title") or item.get("project") or "未命名会话")
                    lines.append(
                        f"{idx}. **{title_str}**（`{item.get('short_id')}` · {item.get('project')}）"
                    )
            else:
                lines.append("**最近活跃会话**：暂无记录")
            self.transport.send_card(
                sender_open_id,
                build_info_card("📊 Antigravity 本机状态", lines, template="wathet", footer="用 /r 1 你的内容 可指定回复第 1 个会话"),
            )
            return

        if low.startswith("/mute"):
            parts = cleaned.split(maxsplit=1)
            minutes = 30
            if len(parts) > 1:
                try:
                    minutes = max(1, min(1440, int(parts[1].strip())))
                except ValueError:
                    minutes = 30
            settings = load_settings(self.state_dir)
            settings["muted_until_ts"] = time.time() + minutes * 60
            save_settings(settings, self.state_dir)
            self.transport.reply_text(message_id, f"🔕 已静音 {minutes} 分钟，发送 /unmute 可提前恢复。")
            return

        if low == "/unmute":
            settings = load_settings(self.state_dir)
            settings["muted_until_ts"] = 0
            save_settings(settings, self.state_dir)
            self.transport.reply_text(message_id, "🔔 已恢复 Antigravity 任务推送。")
            return

        if low.startswith("/reply"):
            parts = cleaned.split(maxsplit=1)
            arg = parts[1].strip().lower() if len(parts) > 1 else ""
            if arg not in ("on", "off"):
                self.transport.reply_text(message_id, "用法：/reply on 或 /reply off")
                return
            settings = load_settings(self.state_dir)
            settings["remote_reply_enabled"] = arg == "on"
            save_settings(settings, self.state_dir)
            self.transport.reply_text(message_id, f"✅ 飞书远程续聊已{'开启' if arg == 'on' else '关闭'}。")
            return

        if low.startswith("/privacy"):
            parts = cleaned.split(maxsplit=1)
            arg = parts[1].strip().lower() if len(parts) > 1 else ""
            if arg not in ("summary", "minimal"):
                self.transport.reply_text(message_id, "用法：/privacy summary（脱敏摘要）或 /privacy minimal（极简，不发正文）")
                return
            settings = load_settings(self.state_dir)
            settings["privacy_mode"] = arg
            save_settings(settings, self.state_dir)
            self.transport.reply_text(message_id, f"✅ 隐私模式已切换为：{arg}")
            return

        if low.startswith("/start"):
            parts = cleaned.split(maxsplit=1)
            arg = parts[1].strip().lower() if len(parts) > 1 else ""
            mode_map = {"auto": "automation_only", "automation_only": "automation_only", "all": "all", "off": "off"}
            if arg not in mode_map:
                self.transport.reply_text(message_id, "用法：/start auto（仅自动化任务） / /start all（全部） / /start off（关闭开始提醒）")
                return
            settings = load_settings(self.state_dir)
            settings["start_notify_mode"] = mode_map[arg]
            save_settings(settings, self.state_dir)
            self.transport.reply_text(message_id, f"✅ 任务开始提醒模式已切换为：{mode_map[arg]}")
            return

        if low.startswith("/perm"):
            parts = cleaned.split(maxsplit=1)
            arg = parts[1].strip().lower() if len(parts) > 1 else ""
            if arg not in ("on", "off"):
                self.transport.reply_text(message_id, "用法：/perm on 或 /perm off（控制是否发送「可能等待权限审批」提醒）")
                return
            settings = load_settings(self.state_dir)
            settings["notify_on_permission_wait"] = arg == "on"
            save_settings(settings, self.state_dir)
            self.transport.reply_text(message_id, f"✅ 权限审批等待提醒已{'开启' if arg == 'on' else '关闭'}。")
            return

        if low == "/turbo" or low.startswith("/turbo "):
            parts = cleaned.split()
            settings = load_settings(self.state_dir)
            t_projs = list(settings.get("turbo_projects") or [])
            t_convs = list(settings.get("turbo_conversations") or [])

            if len(parts) == 2 and parts[1].lower() == "list":
                p_str = "、".join(t_projs) if t_projs else "无"
                c_str = "、".join(short_conv_id(c) for c in t_convs) if t_convs else "无"
                self.transport.reply_text(
                    message_id,
                    f"当前 Turbo 免审查列表：\n• 项目：{p_str}\n• 会话：{c_str}\n（引用卡片回复 /turbo 可加会话，/turbo project 项目名 可加整个项目，/turbo remove 名称 可移除）",
                )
                return

            if len(parts) >= 3 and parts[1].lower() == "project":
                pname = " ".join(parts[2:]).strip()
                if pname and pname not in t_projs:
                    t_projs.append(pname)
                    settings["turbo_projects"] = t_projs
                    save_settings(settings, self.state_dir)
                self.transport.reply_text(message_id, f"✅ 已将项目「{pname}」设为 Turbo，不再推送权限与待审提醒（仍保留提问与完成提醒）。")
                return

            if len(parts) >= 3 and parts[1].lower() in ("remove", "rm", "off"):
                target = " ".join(parts[2:]).strip().lower()
                new_projs = [p for p in t_projs if str(p).lower() != target]
                new_convs = [c for c in t_convs if not (str(c).lower() == target or str(c).lower().startswith(target))]
                settings["turbo_projects"] = new_projs
                settings["turbo_conversations"] = new_convs
                save_settings(settings, self.state_dir)
                self.transport.reply_text(message_id, f"✅ 已从 Turbo 免审查列表移除：{target}")
                return

            # Default `/turbo` (optionally with selector or quote-reply): mark that conversation as Turbo
            selector = parts[1] if len(parts) == 2 else ""
            with self._lock:
                state = load_state(self.state_dir)
            target_cid, label = self._resolve_target_conversation(state, parent_msg_id=parent_id, selector=selector)
            if not target_cid:
                self.transport.reply_text(message_id, "未找到目标会话，请引用某张通知卡片回复 /turbo，或用 /turbo project <项目名>。")
                return
            if target_cid not in t_convs:
                t_convs.append(target_cid)
                settings["turbo_conversations"] = t_convs
                save_settings(settings, self.state_dir)
            self.transport.reply_text(message_id, f"✅ 已将会话「{label}」设为 Turbo，不再推送权限与待审提醒。")
            return

        # 4. Remote continuation via official `agentapi send-message --as-user`
        settings = load_settings(self.state_dir)
        if not settings.get("remote_reply_enabled", True):
            self.transport.reply_text(message_id, "远程续聊当前已关闭。如需开启请发送 /reply on。")
            return

        if not self._inbound_reply_limiter.allow():
            self.transport.reply_text(message_id, "发送频率过快（每分钟上限 10 条），请稍后再试。")
            return

        selector = ""
        forward_text = cleaned
        if cleaned.startswith("/r "):
            rest = cleaned[3:].strip()
            parts = rest.split(maxsplit=1)
            if len(parts) < 2:
                self.transport.reply_text(message_id, "用法：/r <会话序号或短ID> <要发送的内容>")
                return
            selector, forward_text = parts[0], parts[1].strip()
        elif cleaned.startswith("/"):
            self.transport.reply_text(message_id, "未识别的指令，发送 /help 查看可用命令。")
            return

        if len(forward_text) > 4000:
            forward_text = forward_text[:4000]

        with self._lock:
            state = load_state(self.state_dir)
        target_cid, label = self._resolve_target_conversation(state, parent_msg_id=parent_id, selector=selector)
        if not target_cid:
            self.transport.reply_text(message_id, "未找到可续聊的本地会话。请先在 Antigravity 跑起一个任务，或发送 /status 查看列表。")
            return

        ok, err = self._agentapi_runner(target_cid, forward_text)
        if ok:
            self.transport.reply_text(message_id, f"✅ 已转发给会话「{label}」继续执行。")
        else:
            self.transport.reply_text(message_id, f"❌ 转发给「{label}」失败：{err}")


def main() -> int:
    state_dir = get_state_dir()
    logger = _setup_logging(state_dir)
    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; shutting down gracefully.", signum)
        stop_event.set()
        os._exit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    # Wait politely if credentials have not been configured yet
    app_id, app_secret = load_credentials(state_dir)
    while (not app_id or not app_secret) and not stop_event.is_set():
        state = load_state(state_dir)
        state["daemon_pid"] = os.getpid()
        state["daemon_heartbeat"] = time.time()
        state["ws_connected"] = False
        save_state(state, state_dir)
        logger.warning(
            "Waiting for FEISHU_APP_ID / FEISHU_APP_SECRET (configure them in Antigravity Plugin settings). Checking again in 15s..."
        )
        stop_event.wait(15)
        app_id, app_secret = load_credentials(state_dir)

    if stop_event.is_set():
        return 0

    import lark_oapi as lark

    transport = FeishuTransport(app_id, app_secret, logger)
    engine = NotifierEngine(state_dir=state_dir, transport=transport, logger=logger)
    state = load_state(state_dir)
    logger.info(
        "Feishu Notifier daemon starting (pid=%s, bound=%s).",
        os.getpid(),
        bool(state.get("owner_open_id")),
    )

    def _outbound_worker() -> None:
        last_inflight = 0.0
        last_hb = 0.0
        while not stop_event.is_set():
            now = time.monotonic()
            try:
                engine.drain_queue_once()
                if now - last_inflight >= 1.0:
                    engine.scan_inflight_once()
                    last_inflight = now
                if now - last_hb >= 5.0:
                    engine.touch_heartbeat()
                    last_hb = now
            except Exception as exc:
                logger.exception("Outbound loop error: %s", exc)
            stop_event.wait(0.25)

    worker = threading.Thread(target=_outbound_worker, name="outbound-queue", daemon=True)
    worker.start()

    def _on_feishu_message(data: Any) -> None:
        # Must return within <3s so Feishu never retries; offload handling immediately
        try:
            ev = data.event
            msg = ev.message
            sender = ev.sender
            sender_id = getattr(sender, "sender_id", None)
            open_id = str(getattr(sender_id, "open_id", "") or "")
            msg_id = str(getattr(msg, "message_id", "") or "")
            chat_type = str(getattr(msg, "chat_type", "") or "")
            chat_id = str(getattr(msg, "chat_id", "") or "")
            msg_type = str(getattr(msg, "message_type", "") or "")
            parent_id = str(getattr(msg, "parent_id", "") or "")
            raw_content = str(getattr(msg, "content", "") or "")
            text = ""
            if msg_type == "text" and raw_content:
                try:
                    text = str(json.loads(raw_content).get("text", ""))
                except Exception:
                    text = raw_content
        except Exception as exc:
            logger.warning("Failed to parse inbound Feishu message event: %s", exc)
            return

        threading.Thread(
            target=engine.handle_inbound_message,
            kwargs={
                "message_id": msg_id,
                "chat_type": chat_type,
                "chat_id": chat_id,
                "sender_open_id": open_id,
                "message_type": msg_type,
                "text": text,
                "parent_id": parent_id,
            },
            daemon=True,
        ).start()

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(_on_feishu_message)
        .build()
    )

    # Exponential backoff on WebSocket errors to avoid hammering Feishu auth endpoints
    # if credentials are mistyped or network is offline.
    backoff_sec = 15
    while not stop_event.is_set():
        try:
            ws_client = lark.ws.Client(
                app_id,
                app_secret,
                event_handler=event_handler,
                log_level=lark.LogLevel.INFO,
            )
            engine.set_ws_connected(True)
            logger.info("Starting official Feishu WebSocket long connection...")
            ws_client.start()
            # If start() returns normally, reset backoff and check stop_event
            backoff_sec = 15
        except Exception as exc:
            engine.set_ws_connected(False)
            logger.error(
                "Feishu WebSocket connection failed (%s). Backing off %ss before retry.",
                redact_text(str(exc), [app_secret]),
                backoff_sec,
            )
            stop_event.wait(backoff_sec)
            backoff_sec = min(300, backoff_sec * 2)
            # Reload credentials in case user updated secrets.json
            new_id, new_secret = load_credentials(state_dir)
            if new_id and new_secret and (new_id != app_id or new_secret != app_secret):
                app_id, app_secret = new_id, new_secret
                engine.transport = FeishuTransport(app_id, app_secret, logger)
                backoff_sec = 15
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
