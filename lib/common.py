"""Core utilities (stdlib only) shared by hooks, sidecar daemon, and CLI.

Compliance & security invariants:
- Never reads or writes ~/.gemini/config/config.json.
- Uses a private state directory (chmod 0700) and private JSON files (chmod 0600).
- Redacts tokens, API keys, passwords, and private keys before any text leaves localhost.
- Uses atomic file writes (temp file + os.replace) for lock-free hook -> sidecar spooling.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import re
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_ID = "feishu-notifier"
DEFAULT_STATE_DIR = pathlib.Path.home() / ".gemini" / "antigravity" / "feishu-notifier"

DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "notify_on_start": True,
    "start_notify_mode": "automation_only",  # "automation_only" | "all" | "off"
    "notify_on_stop": True,
    "notify_only_when_fully_idle": True,  # Skip intermediate Stop while subagents/background tasks still run
    "notify_on_input": True,
    "notify_on_permission_wait": True,
    "notify_on_cancel": False,
    "notify_subagents": False,
    "remote_reply_enabled": True,
    "privacy_mode": "summary",  # "summary" (redacted excerpt) | "minimal" (no prompt/output text)
    "turbo_projects": [],  # Project names with Turbo/auto-proceed enabled (skip permission/review alerts)
    "turbo_conversations": [],  # Conversation IDs (or 8-char prefixes) with Turbo enabled
    "permission_wait_cmd_sec": 10,  # Notify if a run_command has NOT started executing within 10s
    "permission_wait_default_sec": 15,
    "permission_wait_bypass_sec": 10,
    "permission_wait_mcp_sec": 25,
    "event_ttl_sec": 300,
    "muted_until_ts": 0,
}

# Patterns for redacting sensitive material before sending text to external IM
_REDACT_RULES: List[Tuple[re.Pattern, str]] = [
    # Private key blocks
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.MULTILINE,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # Bearer / Authorization tokens
    (
        re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}"),
        r"\1 [REDACTED_TOKEN]",
    ),
    # Common cloud / LLM / VCS key prefixes
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
            r"|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[0-9A-Za-z-]{16,}|AKIA[0-9A-Z]{16}"
            r"|t1\.[A-Za-z0-9_-]{20,}|cli_[a-f0-9]{16,})\b"
        ),
        "[REDACTED_KEY]",
    ),
    # Key=value secrets in env/CLI/JSON strings
    (
        re.compile(
            r'(?i)(["\']?(?:api[_-]?key|app[_-]?secret|client[_-]?secret|access[_-]?token'
            r'|refresh[_-]?token|csrf[_-]?token|password|passwd|pwd|secret|token)["\']?'
            r'\s*[:=]\s*["\']?)([^\s"\',;}{]{6,})'
        ),
        r"\1[REDACTED]",
    ),
    # URLs with embedded credentials https://user:pass@host
    (
        re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@"),
        r"\1[REDACTED_USER]:[REDACTED_PASS]@",
    ),
]


def get_state_dir() -> pathlib.Path:
    raw = os.environ.get("FEISHU_NOTIFIER_STATE_DIR", "").strip()
    base = pathlib.Path(raw).expanduser() if raw else DEFAULT_STATE_DIR
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def get_queue_dir(state_dir: Optional[pathlib.Path] = None) -> pathlib.Path:
    d = (state_dir or get_state_dir()) / "queue"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_inflight_dir(state_dir: Optional[pathlib.Path] = None) -> pathlib.Path:
    d = (state_dir or get_state_dir()) / "inflight"
    d.mkdir(parents=True, exist_ok=True)
    return d


def atomic_write_json(path: pathlib.Path, data: Dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    encoded = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def safe_read_json(path: pathlib.Path, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not path.is_file():
        return copy.deepcopy(default) if default is not None else {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return copy.deepcopy(default) if default is not None else {}


def load_settings(state_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    base = state_dir or get_state_dir()
    merged = copy.deepcopy(DEFAULT_SETTINGS)
    saved = safe_read_json(base / "settings.json", {})
    for k, v in saved.items():
        if k in DEFAULT_SETTINGS:
            merged[k] = v
    return merged


def save_settings(settings: Dict[str, Any], state_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    base = state_dir or get_state_dir()
    merged = copy.deepcopy(DEFAULT_SETTINGS)
    for k, v in settings.items():
        if k in DEFAULT_SETTINGS:
            merged[k] = v
    atomic_write_json(base / "settings.json", merged, mode=0o600)
    return merged


def load_state(state_dir: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    base = state_dir or get_state_dir()
    state = safe_read_json(base / "state.json", {})
    changed = False
    if not state.get("bind_code"):
        state["bind_code"] = f"{secrets.randbelow(900000) + 100000}"
        changed = True
    state.setdefault("owner_open_id", "")
    state.setdefault("owner_chat_id", "")
    state.setdefault("bound_at", 0)
    state.setdefault("last_conversation_id", "")
    state.setdefault("conversations", {})
    state.setdefault("msg_to_conversation", {})
    state.setdefault("daemon_heartbeat", 0)
    state.setdefault("daemon_pid", 0)
    state.setdefault("ws_connected", False)
    if changed:
        atomic_write_json(base / "state.json", state, mode=0o600)
    return state


def save_state(state: Dict[str, Any], state_dir: Optional[pathlib.Path] = None) -> None:
    base = state_dir or get_state_dir()
    # Cap tracked maps to keep state.json small and fast
    msg_map = state.get("msg_to_conversation")
    if isinstance(msg_map, dict) and len(msg_map) > 200:
        keys = list(msg_map.keys())[-200:]
        state["msg_to_conversation"] = {k: msg_map[k] for k in keys}
    convs = state.get("conversations")
    if isinstance(convs, dict) and len(convs) > 60:
        items = sorted(
            convs.items(),
            key=lambda kv: float((kv[1] or {}).get("updated_at", 0)),
        )[-60:]
        state["conversations"] = dict(items)
    atomic_write_json(base / "state.json", state, mode=0o600)


def load_credentials(state_dir: Optional[pathlib.Path] = None) -> Tuple[str, str]:
    """Read Feishu App ID & App Secret from Sidecar env first, fallback to private secrets.json."""
    app_id = os.environ.get("FEISHU_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
    if app_id and app_secret and not app_id.startswith("${") and not app_secret.startswith("${"):
        return app_id, app_secret
    base = state_dir or get_state_dir()
    sec = safe_read_json(base / "secrets.json", {})
    app_id = app_id if (app_id and not app_id.startswith("${")) else str(sec.get("app_id", "")).strip()
    app_secret = (
        app_secret if (app_secret and not app_secret.startswith("${")) else str(sec.get("app_secret", "")).strip()
    )
    return app_id, app_secret


def redact_text(text: str, extra_secrets: Optional[List[str]] = None) -> str:
    if not text:
        return ""
    cleaned = str(text)
    for sec in extra_secrets or []:
        if sec and len(sec) >= 6:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    for pat, repl in _REDACT_RULES:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def truncate_text(text: str, max_chars: int = 240) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= max_chars:
        return s
    return s[: max(1, max_chars - 1)].rstrip() + "…"


def format_markdown_for_feishu(text: str, max_chars: int = 5500) -> str:
    """Format assistant/prompt Markdown cleanly for Feishu Card JSON 2.0 markdown component.

    - Redacts sensitive secrets first.
    - Preserves line breaks, paragraphs, lists, and code blocks.
    - Converts local file:// links like [foo.py](file:///path/to/foo.py) into `foo.py`.
    - Converts ATX headings (# / ## / ###) into bold lines (**Heading**) per Feishu Card 2.0 guidelines.
    - Caps total length safely below Feishu's 30 KB card JSON limit.
    """
    if not text:
        return ""
    s = redact_text(str(text)).replace("\r\n", "\n").replace("\r", "\n").strip()
    # Replace local file:// markdown links with readable inline code
    s = re.sub(r"\[([^\]]+)\]\(file://[^)]+\)", r"`\1`", s)
    # Replace customization:// links with readable inline code
    s = re.sub(r"\[([^\]]+)\]\(customization://[^)]+\)", r"`\1`", s)

    out_lines: List[str] = []
    in_code_block = False
    for line in s.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            out_lines.append(line)
            continue
        if not in_code_block:
            # Convert ATX headings (#..######) to bold lines so cards stay visually clean
            m_head = re.match(r"^\s*#{1,6}\s+(.+?)\s*#*$", line)
            if m_head:
                heading = m_head.group(1).strip()
                out_lines.append(f"**{heading}**")
                continue
        out_lines.append(line)

    # Collapse 3+ consecutive blank lines into at most 1 blank line
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    # Close unclosed fenced code block if truncated mid-block
    cut = cleaned[: max(1, max_chars - 40)].rstrip()
    if cut.count("```") % 2 == 1:
        cut += "\n```"
    return cut + "\n\n*（内容较长，卡片已截断至前 5,500 字，完整全文请在 Mac Antigravity 查看）*"


def build_preview_text(markdown_text: str, max_chars: int = 220) -> str:
    """Create a readable multi-line preview (preserving paragraph breaks) for card summary."""
    s = (markdown_text or "").strip()
    if len(s) <= max_chars:
        return s
    # Avoid leaving broken code fences inside a short preview
    snippet = s[:max_chars]
    if "```" in snippet:
        snippet = snippet.split("```", 1)[0].strip()
        if not snippet:
            snippet = re.sub(r"```[a-zA-Z0-9_-]*", "", s)[:max_chars].strip()
    # Prefer breaking cleanly on a newline or Chinese/English sentence boundary
    for sep in ("\n\n", "\n", "。", "！", "？", ". "):
        pos = snippet.rfind(sep)
        if pos >= max_chars // 2:
            snippet = snippet[: pos + (0 if sep.startswith("\n") else len(sep))].rstrip()
            break
    return snippet.rstrip() + "…"


def safe_filename_token(raw: str, max_len: int = 64) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip())
    return cleaned[:max_len] or secrets.token_hex(6)


def short_conv_id(conversation_id: str) -> str:
    cid = (conversation_id or "").strip()
    return cid[:8] if len(cid) >= 8 else (cid or "unknown")


def extract_project_label(payload: Dict[str, Any]) -> str:
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws:
        first = str(ws[0]).strip()
        if first:
            return pathlib.Path(first).name or first
    cwd = str(payload.get("cwd") or "").strip()
    if cwd:
        p = pathlib.Path(cwd)
        if ".gemini/antigravity/brain/" in cwd:
            return "无工作区会话"
        return p.name or cwd
    return "本机 Antigravity"


def resolve_transcript_path(payload: Dict[str, Any]) -> Optional[pathlib.Path]:
    tp_raw = payload.get("transcriptPath")
    if isinstance(tp_raw, str) and tp_raw.strip():
        cand = pathlib.Path(tp_raw).expanduser()
        if cand.is_file():
            return cand
    cid = str(payload.get("conversationId") or "").strip()
    if cid:
        cand = (
            pathlib.Path.home()
            / ".gemini"
            / "antigravity"
            / "brain"
            / cid
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        if cand.is_file():
            return cand
    return None


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _extract_schedule_sidecar_matchers(
    extra_roots: Optional[List[pathlib.Path]] = None,
) -> List[Tuple[str, str]]:
    """Return [(display_name, static_prompt_prefix)] for configured builtin:schedule sidecars."""
    roots = extra_roots
    if roots is None:
        cfg_root = pathlib.Path.home() / ".gemini" / "config"
        roots = [cfg_root / "sidecars"]
        plugins_dir = cfg_root / "plugins"
        if plugins_dir.is_dir():
            for p_sidecars in plugins_dir.glob("*/sidecars"):
                if p_sidecars.is_dir():
                    roots.append(p_sidecars)

    matchers: List[Tuple[str, str]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for sc_file in root.glob("*/sidecar.json"):
            try:
                cfg = json.loads(sc_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(cfg, dict) or cfg.get("builtin") != "schedule":
                continue
            args = cfg.get("args")
            if not isinstance(args, list) or not args:
                continue
            prompt_raw = ""
            if "--" in args:
                idx = args.index("--")
                if idx + 1 < len(args):
                    prompt_raw = str(args[idx + 1])
            elif "new-conversation" in args:
                idx = args.index("new-conversation")
                for candidate in args[idx + 1 :]:
                    s = str(candidate)
                    if not s.startswith("-"):
                        prompt_raw = s
                        break
            if not prompt_raw:
                continue
            # Strip template variables like ${repo_dir} to find a stable static prefix
            static_part = prompt_raw.split("${", 1)[0]
            prefix = _normalize_ws(static_part)[:40]
            if len(prefix) >= 12:
                display = str(cfg.get("display_name") or sc_file.parent.name).strip()
                matchers.append((display, prefix))
    return matchers


def _parse_system_message_entry(content: str) -> Tuple[str, str, str]:
    """Parse Antigravity <SYSTEM_MESSAGE> header -> (sender, priority, body)."""
    m = re.search(
        r"\[Message\]\s+timestamp=\S+\s+sender=(\S+)\s+priority=(\S+)\s+content=([\s\S]*)$",
        content or "",
    )
    if not m:
        return "", "", ""
    body = m.group(3)
    end_tag = body.find("</SYSTEM_MESSAGE>")
    if end_tag >= 0:
        body = body[:end_tag]
    return m.group(1).strip(), m.group(2).strip(), body.strip()


def classify_turn_trigger(
    payload: Dict[str, Any],
    sidecar_roots: Optional[List[pathlib.Path]] = None,
) -> Tuple[str, str, str]:
    """Classify what triggered a PreInvocation(invocationNum=0) turn.

    Returns (kind, label, prompt_summary):
      - ("subagent", "", "")
      - ("scheduled_wakeup", "定时唤醒", extracted_prompt)
      - ("scheduled_sidecar", sidecar_display_name, prompt_summary)
      - ("manual_user", "", prompt_summary)
    """
    conv_id = str(payload.get("conversationId") or "").strip()
    last_input_raw = str(payload.get("lastUserInput") or "")
    last_input_unwrapped = re.sub(r"^\s*<USER_REQUEST>\s*", "", last_input_raw)
    last_input_norm = _normalize_ws(last_input_unwrapped)
    last_input_clean = truncate_text(redact_text(last_input_unwrapped), 180)
    try:
        initial_steps = int(payload.get("initialNumSteps", 0) or 0)
    except (TypeError, ValueError):
        initial_steps = 0

    tp = resolve_transcript_path(payload)
    if tp is None:
        # Freshly spawned subagent on step 0 before transcript flushes has empty lastUserInput
        if not last_input_norm:
            return "subagent", "", ""
        if initial_steps <= 2:
            for display, prefix in _extract_schedule_sidecar_matchers(sidecar_roots):
                if last_input_norm.startswith(prefix):
                    return "scheduled_sidecar", display, last_input_clean
        return "manual_user", "", last_input_clean

    try:
        st = tp.stat()
        with tp.open("rb") as fh:
            first_line = fh.readline(4096).decode("utf-8", errors="replace")
            if st.st_size > 49152:
                fh.seek(st.st_size - 49152)
                fh.readline()
                tail_text = fh.read(49152).decode("utf-8", errors="replace")
            else:
                fh.seek(0)
                tail_text = fh.read(49152).decode("utf-8", errors="replace")
    except OSError:
        if not last_input_norm:
            return "subagent", "", ""
        return "manual_user", "", last_input_clean

    if ('"type":"SYSTEM_MESSAGE"' in first_line) or ('"type": "SYSTEM_MESSAGE"' in first_line):
        return "subagent", "", ""

    # Inspect trailing trigger steps right before this model invocation
    sys_batch: List[Dict[str, Any]] = []
    latest_trigger_type = ""
    for raw_ln in reversed(tail_text.splitlines()):
        raw_ln = raw_ln.strip()
        if not raw_ln:
            continue
        try:
            obj = json.loads(raw_ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        typ = str(obj.get("type") or "")
        if typ == "SYSTEM_MESSAGE":
            if not latest_trigger_type:
                latest_trigger_type = "SYSTEM_MESSAGE"
            if latest_trigger_type == "SYSTEM_MESSAGE":
                sys_batch.append(obj)
            continue
        if typ == "USER_INPUT":
            if not latest_trigger_type:
                latest_trigger_type = "USER_INPUT"
            break
        if typ in ("PLANNER_RESPONSE", "ASSISTANT_MESSAGE", "TEXT_RESPONSE", "RESPONSE", "GENERIC"):
            # Stop immediately at the previous turn's model/tool output so older SYSTEM_MESSAGEs never leak into a new manual turn
            break

    if latest_trigger_type == "SYSTEM_MESSAGE" and sys_batch:
        # Look for a genuine scheduled cron/timer trigger in the trailing SYSTEM_MESSAGE batch
        for obj in reversed(sys_batch):
            sender, _priority, body = _parse_system_message_entry(str(obj.get("content") or ""))
            if not body:
                continue
            # Skip regular background command completions / cancellations
            if body.startswith('Task id "') or body.startswith("Cron schedule completed after"):
                continue
            # Scheduled timers/crons originate from <self_conv_id>/task-<N>
            if conv_id and sender.startswith(f"{conv_id}/task-"):
                return "scheduled_wakeup", "定时任务唤醒", truncate_text(redact_text(body), 180)
        # Other system wakeups (e.g. background command exit or subagent reply) are mid-task continuations
        return "system_continuation", "", ""

    # USER_INPUT turn: check if launched by a configured builtin:schedule sidecar (first turn)
    if initial_steps <= 2 and last_input_norm:
        for display, prefix in _extract_schedule_sidecar_matchers(sidecar_roots):
            if last_input_norm.startswith(prefix):
                return "scheduled_sidecar", display, last_input_clean

    return "manual_user", "", last_input_clean


def extract_command_signatures(command_line: str) -> List[List[str]]:
    """Extract safe, non-secret [prog_stem, arg_hint] signatures from each segment of a shell command.

    Used strictly locally to verify via `ps` whether a `run_command` has actually started
    executing under Antigravity's `language_server` process tree.
    """
    redacted = redact_text(command_line or "")
    if not redacted.strip():
        return []

    segments = re.split(r"\s*(?:&&|\|\||;|\|)\s*", redacted)
    sigs: List[List[str]] = []
    seen = set()

    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        # Strip leading shell redirections or simple VAR=VAL env assignments
        parts = seg.split()
        idx = 0
        while idx < len(parts) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", parts[idx]):
            idx += 1
        if idx >= len(parts):
            continue
        cmd_tok = parts[idx].strip("\"'")
        # Skip pure directory changes / no-op shell builtins that exit instantly
        prog_base = pathlib.Path(cmd_tok).name.lower()
        if prog_base in ("cd", "export", "unset", "true", "false", "echo", "set"):
            continue
        # Normalize python3 / python3.11 -> python, bash / zsh -> sh
        if prog_base.startswith("python"):
            prog_stem = "python"
        elif prog_base in ("bash", "zsh", "sh"):
            prog_stem = "sh"
        else:
            prog_stem = prog_base

        # Pick first distinctive non-flag, non-redacted argument token as secondary hint
        arg_hint = ""
        for tok in parts[idx + 1 : idx + 8]:
            t = tok.strip("\"'")
            if not t or t.startswith("-") or "[REDACTED" in t or len(t) < 2:
                continue
            # Prefer script filename / subcommand / URL host / path basename
            if "/" in t and not t.startswith("http"):
                arg_hint = pathlib.Path(t).name[:40]
            else:
                arg_hint = t[:40]
            break

        key = (prog_stem, arg_hint.lower())
        if prog_stem and key not in seen:
            seen.add(key)
            sigs.append([prog_stem, arg_hint])
        if len(sigs) >= 5:
            break
    return sigs


def is_command_running_under_antigravity(
    signatures: List[List[str]],
    ps_output: Optional[str] = None,
) -> bool:
    """Return True if any Antigravity `language_server` descendant process matches `signatures`."""
    if not signatures:
        return False
    if ps_output is None:
        import subprocess

        try:
            ps_output = subprocess.check_output(
                ["ps", "-eo", "pid,ppid,args"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except Exception:
            return False

    children_map: Dict[int, List[int]] = {}
    args_map: Dict[int, str] = {}
    ls_pids: List[int] = []

    for line in (ps_output or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid, cmd_args = int(parts[0]), int(parts[1]), parts[2]
        args_map[pid] = cmd_args
        children_map.setdefault(ppid, []).append(pid)
        if "language_server" in cmd_args and ("Antigravity" in cmd_args or "antigravity" in cmd_args):
            ls_pids.append(pid)

    if not ls_pids:
        return False

    # BFS all descendants of Antigravity language_server
    descendants: List[int] = []
    queue = list(ls_pids)
    visited = set(ls_pids)
    while queue:
        cur = queue.pop(0)
        for ch in children_map.get(cur, ()):
            if ch not in visited:
                visited.add(ch)
                descendants.append(ch)
                queue.append(ch)

    own_pid = os.getpid()
    for pid in descendants:
        if pid == own_pid:
            continue
        cmd_args = args_map.get(pid, "")
        # Never self-match our own plugin daemon or hook dispatcher
        if "feishu-notifier" in cmd_args and ("daemon.py" in cmd_args or "hook_dispatch.py" in cmd_args):
            continue
        low_args = cmd_args.lower()
        for sig in signatures:
            if not isinstance(sig, list) or not sig:
                continue
            prog_stem = str(sig[0]).lower()
            arg_hint = str(sig[1]).lower() if len(sig) > 1 else ""
            if prog_stem and prog_stem in low_args:
                if not arg_hint or arg_hint in low_args:
                    return True
    return False


def is_turbo_exempt(settings: Dict[str, Any], project: str = "", conversation_id: str = "") -> bool:
    """Return True if this project or conversation is marked as Turbo (auto-proceed)."""
    proj = (project or "").strip().lower()
    cid = (conversation_id or "").strip().lower()
    t_projs = settings.get("turbo_projects") or []
    if proj and isinstance(t_projs, list):
        for p in t_projs:
            if str(p).strip().lower() == proj:
                return True
    t_convs = settings.get("turbo_conversations") or []
    if cid and isinstance(t_convs, list):
        for c in t_convs:
            tok = str(c).strip().lower()
            if tok and (cid == tok or cid.startswith(tok)):
                return True
    return False


def is_tool_still_blocked_in_transcript(
    transcript_path: str,
    step_idx: Optional[int],
    conversation_id: str = "",
) -> bool:
    """Verify via transcript.jsonl tail whether a tool step may still be waiting on a permission dialog.

    Returns False (NOT waiting on permission) when:
    - The exact step_idx is already DONE, or already transitioned to a background task.
    - A subsequent model/user/system step (step_index > step_idx) has already been recorded.
    """
    tp = pathlib.Path(transcript_path).expanduser() if transcript_path else None
    if (tp is None or not tp.is_file()) and conversation_id:
        tp = resolve_transcript_path({"conversationId": conversation_id})
    if tp is None or not tp.is_file() or step_idx is None:
        return True

    try:
        st = tp.stat()
        read_bytes = 65536
        with tp.open("rb") as fh:
            if st.st_size > read_bytes:
                fh.seek(st.st_size - read_bytes)
                fh.readline()
            tail = fh.read(read_bytes).decode("utf-8", errors="replace")
    except OSError:
        return True

    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        s_idx = obj.get("step_index")
        if not isinstance(s_idx, int):
            continue
        typ = str(obj.get("type") or "")
        status = str(obj.get("status") or "")
        content = str(obj.get("content") or "")

        if s_idx > step_idx and typ in ("PLANNER_RESPONSE", "USER_INPUT", "SYSTEM_MESSAGE", "ASSISTANT_MESSAGE"):
            return False
        if s_idx == step_idx:
            if status == "DONE":
                return False
            if "Tool is running as a background task" in content:
                return False
            return True
    return True


def is_subagent_conversation(payload: Dict[str, Any]) -> bool:
    """Detect Antigravity subagents whose transcript starts with SYSTEM_MESSAGE."""
    tp = resolve_transcript_path(payload)
    if tp is None:
        return False
    try:
        with tp.open("rb") as fh:
            first_line = fh.readline(4096).decode("utf-8", errors="replace")
        return ('"type":"SYSTEM_MESSAGE"' in first_line) or ('"type": "SYSTEM_MESSAGE"' in first_line)
    except OSError:
        return False


def read_last_assistant_reply(payload: Dict[str, Any], max_chars: int = 5500) -> Tuple[str, str, int]:
    """Read tail of transcript.jsonl (<= 128 KB) to extract the latest visible assistant reply.

    Returns (preview_markdown, full_markdown, raw_char_count).
    """
    tp = resolve_transcript_path(payload)
    if tp is None:
        return "", "", 0
    try:
        st = tp.stat()
        read_bytes = 131072
        with tp.open("rb") as fh:
            if st.st_size > read_bytes:
                fh.seek(st.st_size - read_bytes)
                fh.readline()
            tail = fh.read(read_bytes).decode("utf-8", errors="replace")
    except OSError:
        return "", "", 0

    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("source") != "MODEL":
            continue
        typ = str(obj.get("type") or "")
        if typ not in ("PLANNER_RESPONSE", "ASSISTANT_MESSAGE", "TEXT_RESPONSE", "RESPONSE"):
            continue
        for key in ("response", "content", "text", "message"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                raw_len = len(val.strip())
                full_md = format_markdown_for_feishu(val, max_chars=max_chars)
                preview_md = build_preview_text(full_md, max_chars=220)
                return preview_md, full_md, raw_len
    return "", "", 0


def read_last_assistant_excerpt(payload: Dict[str, Any], max_chars: int = 320) -> str:
    """Backward-compatible wrapper returning a short preview excerpt."""
    preview, _full, _raw_len = read_last_assistant_reply(payload, max_chars=max(500, max_chars))
    return truncate_text(preview, max_chars=max_chars)


def spool_event(event: Dict[str, Any], state_dir: Optional[pathlib.Path] = None) -> pathlib.Path:
    qdir = get_queue_dir(state_dir)
    ts_ns = time.time_ns()
    ev_type = safe_filename_token(str(event.get("event_type", "ev")), max_len=24)
    fname = f"{ts_ns}_{ev_type}_{secrets.token_hex(4)}.json"
    target = qdir / fname
    atomic_write_json(target, event, mode=0o600)
    return target
