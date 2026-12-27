#!/usr/bin/env python3
"""Unit and end-to-end simulation tests for the Antigravity Feishu Notifier plugin."""
from __future__ import annotations

import json
import logging
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any, Dict, List, Tuple

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))
sys.path.insert(0, str(PLUGIN_ROOT / "sidecars" / "feishu-daemon"))

from lib.cards import build_event_card, build_fallback_plain_card  # noqa: E402
from lib.common import (  # noqa: E402
    classify_turn_trigger,
    extract_command_signatures,
    format_markdown_for_feishu,
    get_inflight_dir,
    get_queue_dir,
    is_command_running_under_antigravity,
    load_settings,
    load_state,
    redact_text,
    save_settings,
    save_state,
)
from lib.ratelimit import EventDeduplicator, SlidingWindowCounter, TokenBucketRateLimiter  # noqa: E402
from daemon import NotifierEngine  # noqa: E402


class FakeTransport:
    def __init__(self) -> None:
        self.cards: List[Tuple[str, Dict[str, Any], str]] = []
        self.replies: List[Tuple[str, str]] = []
        self._seq = 0

    def send_card(self, open_id: str, card: Dict[str, Any]) -> Tuple[bool, str, str]:
        self._seq += 1
        msg_id = f"om_fake_{self._seq}"
        self.cards.append((open_id, card, msg_id))
        return True, msg_id, ""

    def reply_text(self, message_id: str, text: str) -> Tuple[bool, str]:
        self.replies.append((message_id, text))
        return True, ""


def _run_hook(payload: Dict[str, Any], state_dir: pathlib.Path) -> Dict[str, Any]:
    env = os.environ.copy()
    env["FEISHU_NOTIFIER_STATE_DIR"] = str(state_dir)
    proc = subprocess.run(
        [sys.executable, "-B", str(PLUGIN_ROOT / "scripts" / "hook_dispatch.py")],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=True,
    )
    return json.loads(proc.stdout.strip())


class TestFeishuNotifier(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = pathlib.Path(self.tmp.name) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger("test-feishu-notifier")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_transcript(self, first_type: str = "USER_INPUT", assistant_text: str = "已完成全部单测。") -> pathlib.Path:
        tp = pathlib.Path(self.tmp.name) / f"transcript_{time.time_ns()}.jsonl"
        lines = [
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": first_type, "content": "hi"}),
            json.dumps(
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "thinking": "secret chain of thought",
                    "content": assistant_text,
                }
            ),
        ]
        tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return tp

    def _bind_owner(self, engine: NotifierEngine, open_id: str = "ou_demo_owner_0001") -> str:
        state = load_state(self.state_dir)
        code = state["bind_code"]
        engine.handle_inbound_message(
            message_id="om_bind_1",
            chat_type="p2p",
            chat_id="oc_dm_1",
            sender_open_id=open_id,
            message_type="text",
            text=f"/bind {code}",
        )
        return code

    def test_redaction_strips_secrets(self) -> None:
        fake_sk = "sk-" + "0123456789abcdefghij"
        sample = (
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456 "
            f"OPENAI_API_KEY={fake_sk} "
            "app_secret=\"mySuperSecretValue99\" "
            "https://alice:hunter2@example.com/repo.git"
        )
        cleaned = redact_text(sample)
        self.assertNotIn("eyJhbGciOi", cleaned)
        self.assertNotIn(fake_sk, cleaned)
        self.assertNotIn("mySuperSecretValue99", cleaned)
        self.assertNotIn("hunter2", cleaned)
        self.assertIn("[REDACTED", cleaned)

    def test_hook_contracts_and_automation_only_start(self) -> None:
        fake_sk2 = "sk-" + "abcdef12345678901234"
        user_tp = self._make_transcript("USER_INPUT", f"全部验证通过，API key {fake_sk2} 已隐藏。")
        sub_tp = self._make_transcript("SYSTEM_MESSAGE", "subagent reply")

        # 1. Default mode (automation_only): manual user PreInvocation is suppressed (0 start cards)
        out = _run_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "initialNumSteps": 1,
                "conversationId": "conv-aaaa-1111",
                "workspacePaths": ["/tmp/my-repo"],
                "transcriptPath": str(user_tp),
                "lastUserInput": "帮我跑回归测试",
            },
            self.state_dir,
        )
        self.assertEqual(out, {})
        self.assertEqual(len(list(get_queue_dir(self.state_dir).glob("*.json"))), 0)

        # 2. Scheduled timer/cron wakeup inside a user conversation DOES spool task_start
        sched_tp = pathlib.Path(self.tmp.name) / "transcript_sched.jsonl"
        sched_lines = [
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "init"}),
            json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "scheduled"}),
            json.dumps(
                {
                    "step_index": 2,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": (
                        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                        "<SYSTEM_MESSAGE>\n"
                        "[Message] timestamp=2026-12-24T04:03:00Z sender=conv-aaaa-1111/task-39 "
                        "priority=MESSAGE_PRIORITY_HIGH content=【定时接续】执行上线后双首评与归档\n"
                        "</SYSTEM_MESSAGE>"
                    ),
                }
            ),
        ]
        sched_tp.write_text("\n".join(sched_lines) + "\n", encoding="utf-8")
        out_sched = _run_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "initialNumSteps": 3,
                "conversationId": "conv-aaaa-1111",
                "workspacePaths": ["/tmp/my-repo"],
                "transcriptPath": str(sched_tp),
                "lastUserInput": "init",
            },
            self.state_dir,
        )
        self.assertEqual(out_sched, {})
        queued = [json.loads(f.read_text()) for f in sorted(get_queue_dir(self.state_dir).glob("*.json"))]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["event_type"], "task_start")
        self.assertEqual(queued[0]["trigger_kind"], "scheduled_wakeup")
        self.assertIn("定时接续", queued[0]["prompt_summary"])

        # 3. PreInvocation invocationNum=2 -> ignored (no duplicate start)
        out2 = _run_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 2,
                "initialNumSteps": 5,
                "conversationId": "conv-aaaa-1111",
                "transcriptPath": str(sched_tp),
            },
            self.state_dir,
        )
        self.assertEqual(out2, {})
        self.assertEqual(len(list(get_queue_dir(self.state_dir).glob("*.json"))), 1)

        # 4. Step-0 subagent (empty lastUserInput, transcript not flushed yet) & subagent transcript -> filtered out
        _run_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "initialNumSteps": 0,
                "conversationId": "conv-sub-fresh",
                "lastUserInput": "",
            },
            self.state_dir,
        )
        _run_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-sub-9999",
                "transcriptPath": str(sub_tp),
                "lastUserInput": "",
            },
            self.state_dir,
        )
        self.assertEqual(len(list(get_queue_dir(self.state_dir).glob("*.json"))), 1)

        # 5. Manual turn AFTER an earlier scheduled turn must NOT re-trigger scheduled_wakeup
        sched_after_tp = pathlib.Path(self.tmp.name) / "transcript_after_sched.jsonl"
        sched_after_tp.write_text(
            "\n".join(
                sched_lines
                + [json.dumps({"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "done"})]
            )
            + "\n",
            encoding="utf-8",
        )
        kind, _lbl, _sum = classify_turn_trigger(
            {
                "conversationId": "conv-aaaa-1111",
                "initialNumSteps": 4,
                "transcriptPath": str(sched_after_tp),
                "lastUserInput": "我自己发的一句新指令",
            }
        )
        self.assertEqual(kind, "manual_user")

        # 6. Scheduled sidecar automation prompt matches sidecar.json
        sc_dir = pathlib.Path(self.tmp.name) / "sidecars" / "nightly-job"
        sc_dir.mkdir(parents=True)
        (sc_dir / "sidecar.json").write_text(
            json.dumps(
                {
                    "builtin": "schedule",
                    "display_name": "每晚自动巡检",
                    "args": ["0 20 * * *", "agentapi", "new-conversation", "--", "请自动执行每晚系统健康巡检并输出报告"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        kind_sc, lbl_sc, _ = classify_turn_trigger(
            {
                "conversationId": "conv-sidecar-1",
                "initialNumSteps": 1,
                "lastUserInput": "请自动执行每晚系统健康巡检并输出报告",
            },
            sidecar_roots=[sc_dir.parent],
        )
        self.assertEqual(kind_sc, "scheduled_sidecar")
        self.assertEqual(lbl_sc, "每晚自动巡检")

        # 7. Intermediate Stop (fullyIdle=False, normal yield while subagents run) is suppressed!
        out_yield = _run_hook(
            {
                "hookEventName": "Stop",
                "executionNum": 0,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": False,
                "conversationId": "conv-aaaa-1111",
                "workspacePaths": ["/tmp/my-repo"],
                "transcriptPath": str(user_tp),
            },
            self.state_dir,
        )
        self.assertEqual(out_yield, {"decision": "allow"})
        self.assertEqual(len(list(get_queue_dir(self.state_dir).glob("*.json"))), 1)

        # 7b. Subagent Stop is also suppressed even when fullyIdle=True
        out_sub_stop = _run_hook(
            {
                "hookEventName": "Stop",
                "executionNum": 0,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "conversationId": "conv-sub-9999",
                "transcriptPath": str(sub_tp),
            },
            self.state_dir,
        )
        self.assertEqual(out_sub_stop, {"decision": "allow"})
        self.assertEqual(len(list(get_queue_dir(self.state_dir).glob("*.json"))), 1)

        # 7c. Real ERROR Stop still notifies even if fullyIdle=False
        out_err_stop = _run_hook(
            {
                "hookEventName": "Stop",
                "executionNum": 0,
                "terminationReason": "ERROR",
                "error": "boom",
                "fullyIdle": False,
                "conversationId": "conv-err-1111",
                "workspacePaths": ["/tmp/my-repo"],
                "transcriptPath": str(user_tp),
            },
            self.state_dir,
        )
        self.assertEqual(out_err_stop, {"decision": "allow"})
        self.assertEqual(len(list(get_queue_dir(self.state_dir).glob("*.json"))), 2)

        # 8. Final Stop (fullyIdle=True) -> notifies, emits {"decision": "allow"}, redacts secret
        out_stop = _run_hook(
            {
                "hookEventName": "Stop",
                "executionNum": 0,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "conversationId": "conv-aaaa-1111",
                "workspacePaths": ["/tmp/my-repo"],
                "transcriptPath": str(user_tp),
            },
            self.state_dir,
        )
        self.assertEqual(out_stop, {"decision": "allow"})

        events = [json.loads(f.read_text()) for f in sorted(get_queue_dir(self.state_dir).glob("*.json"))]
        stop_ev = [e for e in events if e["event_type"] == "task_stop" and e["conversation_id"] == "conv-aaaa-1111"][0]
        self.assertNotIn("sk-abcdef", stop_ev["assistant_excerpt"])
        self.assertNotIn("secret chain of thought", stop_ev["assistant_excerpt"])
        self.assertIn("全部验证通过", stop_ev["assistant_excerpt"])

    def test_card_v2_collapsible_panel_and_markdown_cleanup(self) -> None:
        long_md = (
            "## 总结结论\n\n"
            "已完成 [daemon.py](file:///tmp/demo/daemon.py) 的全部改造：\n\n"
            + "\n".join(f"- 第 {i} 项检查验证通过，结果完全符合预期，状态正常。" for i in range(1, 25))
        )
        cleaned = format_markdown_for_feishu(long_md)
        self.assertIn("**总结结论**", cleaned)
        self.assertIn("`daemon.py`", cleaned)
        self.assertNotIn("file://", cleaned)

        card = build_event_card(
            {
                "event_type": "task_stop",
                "conversation_id": "conv-long-1",
                "short_id": "conv-lon",
                "session_title": "飞书插件开发调试",
                "project": "demo",
                "termination_reason": "NO_TOOL_CALL",
                "fully_idle": True,
                "assistant_excerpt": cleaned[:180] + "…",
                "assistant_full": cleaned,
                "assistant_char_count": len(cleaned),
                "timestamp": time.time(),
            }
        )
        self.assertEqual(card.get("schema"), "2.0")
        self.assertEqual(card["header"]["title"]["content"], "✅ 飞书插件开发调试 任务已结束")
        elems = card["body"]["elements"]
        panels = [el for el in elems if el.get("tag") == "collapsible_panel"]
        self.assertEqual(len(panels), 1)
        self.assertFalse(panels[0]["expanded"])
        self.assertIn("第 24 项", panels[0]["elements"][0]["content"])
        # Ensure fallback plain card strips collapsible_panel cleanly
        fb = build_fallback_plain_card(card)
        self.assertEqual(fb.get("schema"), "2.0")
        self.assertFalse(any(el.get("tag") == "collapsible_panel" for el in fb["body"]["elements"]))
        # Verify ConversationService title lookup + second-layer subagent filter in NotifierEngine
        transport = FakeTransport()

        def fake_fetch(cid: str) -> Dict[str, Any]:
            if cid == "conv-sub-hidden":
                return {"title": "子代理", "summary": "", "is_subagent": True}
            return {"title": "Antigravity 插件联调", "summary": "fallback", "is_subagent": False}

        engine = NotifierEngine(self.state_dir, transport, self.logger, conv_info_fetcher=fake_fetch)
        self._bind_owner(engine)
        transport.cards.clear()

        # Subagent detected via ConversationService parentConversationId -> skipped!
        self.assertFalse(
            engine.process_event(
                {
                    "event_type": "task_stop",
                    "conversation_id": "conv-sub-hidden",
                    "short_id": "conv-sub",
                    "project": "demo",
                    "termination_reason": "NO_TOOL_CALL",
                    "timestamp": time.time(),
                }
            )
        )
        self.assertEqual(len(transport.cards), 0)

        # Normal session resolves real sidebar title
        self.assertTrue(
            engine.process_event(
                {
                    "event_type": "task_stop",
                    "conversation_id": "conv-real-1",
                    "short_id": "conv-rea",
                    "project": "demo",
                    "termination_reason": "NO_TOOL_CALL",
                    "timestamp": time.time(),
                }
            )
        )
        self.assertEqual(transport.cards[0][1]["header"]["title"]["content"], "✅ Antigravity 插件联调 任务已结束")

    def test_ask_question_and_permission_wait_watchdog(self) -> None:
        tp = self._make_transcript("USER_INPUT")
        transport = FakeTransport()
        engine = NotifierEngine(self.state_dir, transport, self.logger)
        self._bind_owner(engine)
        transport.cards.clear()

        # 1. ask_question triggers immediate need_input card
        out = _run_hook(
            {
                "hookEventName": "PreToolUse",
                "stepIdx": 4,
                "conversationId": "conv-bbbb-2222",
                "workspacePaths": ["/tmp/demo"],
                "transcriptPath": str(tp),
                "toolCall": {
                    "id": "call_q1",
                    "name": "ask_question",
                    "args": {
                        "questions": [
                            {"question": "是否部署到测试环境？", "options": ["是", "否"]}
                        ]
                    },
                },
            },
            self.state_dir,
        )
        self.assertEqual(out, {})
        engine.drain_queue_once()
        self.assertEqual(len(transport.cards), 1)
        self.assertIn("需要你的输入", transport.cards[0][1]["header"]["title"]["content"])

        # 2. Fast tool PreToolUse + PostToolUse clears inflight -> NO permission alert
        _run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-bbbb-2222",
                "transcriptPath": str(tp),
                "toolCall": {"id": "call_fast", "name": "read_file", "args": {"Path": "/tmp/a.py"}},
            },
            self.state_dir,
        )
        self.assertEqual(len(list(get_inflight_dir(self.state_dir).glob("*.json"))), 1)
        _run_hook(
            {
                "hookEventName": "PostToolUse",
                "conversationId": "conv-bbbb-2222",
                "transcriptPath": str(tp),
                "toolCall": {"id": "call_fast", "name": "read_file", "args": {"Path": "/tmp/a.py"}},
            },
            self.state_dir,
        )
        self.assertEqual(len(list(get_inflight_dir(self.state_dir).glob("*.json"))), 0)

        # 3. Stalled BypassSandbox run_command (NOT executing in ps after 10s) triggers permission_wait once
        engine._cmd_running_checker = lambda _sigs: False
        _run_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-bbbb-2222",
                "transcriptPath": str(tp),
                "toolCall": {
                    "id": "call_bypass",
                    "name": "run_command",
                    "args": {"CommandLine": "curl https://example.com", "BypassSandbox": True},
                },
            },
            self.state_dir,
        )
        marker_files = list(get_inflight_dir(self.state_dir).glob("*.json"))
        self.assertEqual(len(marker_files), 1)
        # Backdate created_at to simulate 12s wait (unexecuted!)
        m = json.loads(marker_files[0].read_text())
        self.assertEqual(m["alert_after_sec"], 10)
        m["created_at"] = time.time() - 12
        marker_files[0].write_text(json.dumps(m))

        alerted = engine.scan_inflight_once()
        self.assertEqual(alerted, 1)
        # Second scan must NOT duplicate
        self.assertEqual(engine.scan_inflight_once(), 0)
        self.assertIn("权限审批", transport.cards[-1][1]["header"]["title"]["content"])

        # 3b. Command that ALREADY started executing within 10s (observed in Antigravity process tree) -> NO alert!
        fake_sk3 = "sk-" + "1234567890abcdefghij"
        sigs = extract_command_signatures(f"cd /tmp && API_KEY={fake_sk3} python3 /app/train_model.py --epochs 10")
        self.assertEqual(sigs, [["python", "train_model.py"]])
        fake_ps = (
            "100 1 /Applications/Antigravity.app/Contents/Resources/bin/language_server --standalone\n"
            "200 100 /opt/homebrew/bin/python3.11 /app/train_model.py --epochs 10\n"
            "300 1 /opt/homebrew/bin/python3.11 /other/unrelated_script.py\n"
        )
        self.assertTrue(is_command_running_under_antigravity(sigs, ps_output=fake_ps))
        self.assertFalse(is_command_running_under_antigravity([["python", "unrelated_script.py"]], ps_output=fake_ps))

        engine._cmd_running_checker = lambda s: is_command_running_under_antigravity(s, ps_output=fake_ps)
        _run_hook(
            {
                "hookEventName": "PreToolUse",
                "stepIdx": 99,
                "conversationId": "conv-exec-5555",
                "workspacePaths": ["/tmp/demo"],
                "transcriptPath": str(tp),
                "toolCall": {
                    "id": "call_running_cmd",
                    "name": "run_command",
                    "args": {"CommandLine": "python3 /app/train_model.py --epochs 10"},
                },
            },
            self.state_dir,
        )
        run_marker = get_inflight_dir(self.state_dir) / "call_running_cmd.json"
        m_run = json.loads(run_marker.read_text())
        m_run["created_at"] = time.time() - 3  # Observed running at T=3s!
        run_marker.write_text(json.dumps(m_run))
        self.assertEqual(engine.scan_inflight_once(), 0)
        self.assertFalse(run_marker.exists())  # Cleared immediately -> will NEVER false-alarm!
        engine._cmd_running_checker = lambda _sigs: False

        # 4. Backgrounded run_command (like Turbo session step 750 -> step 751 PLANNER_RESPONSE) MUST NOT false-alarm!
        bg_tp = pathlib.Path(self.tmp.name) / "transcript_bg.jsonl"
        bg_tp.write_text(
            "\n".join(
                [
                    json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "run"}),
                    json.dumps(
                        {
                            "step_index": 750,
                            "source": "MODEL",
                            "type": "GENERIC",
                            "status": "RUNNING",
                            "content": "Tool is running as a background task with task id: conv-bg/task-1",
                        }
                    ),
                    json.dumps({"step_index": 751, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "running"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        _run_hook(
            {
                "hookEventName": "PreToolUse",
                "stepIdx": 750,
                "conversationId": "conv-bg-3333",
                "workspacePaths": ["/tmp/demo-app"],
                "transcriptPath": str(bg_tp),
                "toolCall": {
                    "id": "call_bg_750",
                    "name": "run_command",
                    "args": {"CommandLine": "python3 build.py", "WaitMsBeforeAsync": 10000},
                },
            },
            self.state_dir,
        )
        bg_marker = get_inflight_dir(self.state_dir) / "call_bg_750.json"
        m2 = json.loads(bg_marker.read_text())
        m2["created_at"] = time.time() - 30
        bg_marker.write_text(json.dumps(m2))
        self.assertEqual(engine.scan_inflight_once(), 0)
        self.assertFalse(bg_marker.exists())

        # 5. Turbo project (/turbo project demo-app) suppresses permission_wait & review_requested
        engine.handle_inbound_message(
            message_id="om_turbo_proj",
            chat_type="p2p",
            chat_id="oc_dm_1",
            sender_open_id="ou_demo_owner_0001",
            message_type="text",
            text="/turbo project demo-app",
        )
        self.assertIn("demo-app", load_settings(self.state_dir)["turbo_projects"])
        _run_hook(
            {
                "hookEventName": "PreToolUse",
                "stepIdx": 5,
                "conversationId": "conv-turbo-4444",
                "workspacePaths": ["/tmp/demo-app"],
                "transcriptPath": str(tp),
                "toolCall": {"id": "call_turbo_cmd", "name": "run_command", "args": {"CommandLine": "echo hi"}},
            },
            self.state_dir,
        )
        self.assertFalse((get_inflight_dir(self.state_dir) / "call_turbo_cmd.json").exists())

    def test_binding_security_and_quote_reply_remote_continuation(self) -> None:
        transport = FakeTransport()
        sent_to_agent: List[Tuple[str, str]] = []

        def fake_agentapi(cid: str, prompt: str) -> Tuple[bool, str]:
            sent_to_agent.append((cid, prompt))
            return True, ""

        engine = NotifierEngine(self.state_dir, transport, self.logger, agentapi_runner=fake_agentapi)

        # Wrong bind code rejected
        engine.handle_inbound_message(
            message_id="om_bad_bind",
            chat_type="p2p",
            chat_id="oc_1",
            sender_open_id="ou_attacker",
            message_type="text",
            text="/bind 000000",
        )
        self.assertEqual(load_state(self.state_dir)["owner_open_id"], "")

        # Group message ignored even with valid code
        valid_code = load_state(self.state_dir)["bind_code"]
        engine.handle_inbound_message(
            message_id="om_grp",
            chat_type="group",
            chat_id="oc_grp",
            sender_open_id="ou_owner",
            message_type="text",
            text=f"/bind {valid_code}",
        )
        self.assertEqual(load_state(self.state_dir)["owner_open_id"], "")

        # Valid DM bind succeeds and rotates code
        self._bind_owner(engine, "ou_owner")
        st = load_state(self.state_dir)
        self.assertEqual(st["owner_open_id"], "ou_owner")
        self.assertNotEqual(st["bind_code"], valid_code)

        # Stranger DM after bind is completely ignored
        transport.replies.clear()
        engine.handle_inbound_message(
            message_id="om_stranger",
            chat_type="p2p",
            chat_id="oc_2",
            sender_open_id="ou_stranger",
            message_type="text",
            text="continue task",
        )
        self.assertEqual(sent_to_agent, [])
        self.assertEqual(transport.replies, [])

        # Push two notification cards for two conversations
        transport.cards.clear()
        engine.process_event(
            {
                "event_type": "task_stop",
                "conversation_id": "conv-1111-aaaa",
                "short_id": "conv-111",
                "project": "proj-A",
                "termination_reason": "NO_TOOL_CALL",
                "timestamp": time.time(),
            }
        )
        engine.process_event(
            {
                "event_type": "task_stop",
                "conversation_id": "conv-2222-bbbb",
                "short_id": "conv-222",
                "project": "proj-B",
                "termination_reason": "NO_TOOL_CALL",
                "timestamp": time.time(),
            }
        )
        card_a_msg_id = transport.cards[0][2]

        # Quote-reply to Card A routes to conv-1111-aaaa (NOT conv-2222-bbbb!)
        engine.handle_inbound_message(
            message_id="om_reply_a",
            chat_type="p2p",
            chat_id="oc_1",
            sender_open_id="ou_owner",
            message_type="text",
            text="请补充一下边界测试用例",
            parent_id=card_a_msg_id,
        )
        self.assertEqual(sent_to_agent, [("conv-1111-aaaa", "请补充一下边界测试用例")])

        # Duplicate Feishu webhook redelivery (same message_id) must NOT resend to agentapi
        engine.handle_inbound_message(
            message_id="om_reply_a",
            chat_type="p2p",
            chat_id="oc_1",
            sender_open_id="ou_owner",
            message_type="text",
            text="请补充一下边界测试用例",
            parent_id=card_a_msg_id,
        )
        self.assertEqual(len(sent_to_agent), 1)

        # Toggle /reply off blocks remote continuation
        engine.handle_inbound_message(
            message_id="om_off",
            chat_type="p2p",
            chat_id="oc_1",
            sender_open_id="ou_owner",
            message_type="text",
            text="/reply off",
        )
        self.assertFalse(load_settings(self.state_dir)["remote_reply_enabled"])
        engine.handle_inbound_message(
            message_id="om_blocked",
            chat_type="p2p",
            chat_id="oc_1",
            sender_open_id="ou_owner",
            message_type="text",
            text="should be blocked",
        )
        self.assertEqual(len(sent_to_agent), 1)

    def test_stale_event_ttl_and_rate_limiter(self) -> None:
        transport = FakeTransport()
        engine = NotifierEngine(self.state_dir, transport, self.logger)
        self._bind_owner(engine)
        transport.cards.clear()

        # Stale event (> 300s) is dropped
        sent = engine.process_event(
            {
                "event_type": "task_start",
                "conversation_id": "conv-old",
                "timestamp": time.time() - 600,
            }
        )
        self.assertFalse(sent)
        self.assertEqual(len(transport.cards), 0)

        # Token bucket limiter caps bursts
        tb = TokenBucketRateLimiter(rate_per_sec=1.0, capacity=2.0)
        self.assertTrue(tb.try_acquire(1.0, now=100.0)[0])
        self.assertTrue(tb.try_acquire(1.0, now=100.0)[0])
        self.assertFalse(tb.try_acquire(1.0, now=100.0)[0])
        self.assertTrue(tb.try_acquire(1.0, now=101.0)[0])

        # Sliding window counter caps inbound replies
        sw = SlidingWindowCounter(max_events=2, window_sec=60.0)
        self.assertTrue(sw.allow(now=10.0))
        self.assertTrue(sw.allow(now=20.0))
        self.assertFalse(sw.allow(now=30.0))
        self.assertTrue(sw.allow(now=71.0))

        # Dedup TTL
        dd = EventDeduplicator()
        self.assertFalse(dd.is_duplicate("k1", ttl_sec=10.0, now=1.0))
        self.assertTrue(dd.is_duplicate("k1", ttl_sec=10.0, now=5.0))
        self.assertFalse(dd.is_duplicate("k1", ttl_sec=10.0, now=12.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
