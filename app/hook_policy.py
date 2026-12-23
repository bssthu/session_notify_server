"""Hook 通知"是否值得创建/保留为可见通知"的策略(服务端版)。

与 PC 客户端 notification-logic.js 的 shouldSuppressClientNotification 对齐:
PostToolUse(用于 resolve 权限请求的传输信号)、idle、paused、无内容 completed 是噪声,
不该作为可见通知创建/保留。needs-confirmation / failure / 有内容的通知一律保留。

创建层过滤(main.receive_hook)与历史堆积清理(storage.acknowledge_legacy_noise_notifications)
共享本判定,确保两处行为一致。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

# 匹配小写文本(调用方负责 lower)。
_IDLE_HOOK_RE = re.compile(r"\bidle\b|idle_prompt")
_PAUSED_HOOK_RE = re.compile(r"\bpaused\b")
_COMPLETED_HOOK_RE = re.compile(
    r"\btaskcompleted\b|\bcompleted\b|\bcomplete\b|\bdone\b|\bsuccess\b|\bfinished?\b|\bstop\b"
)
_FAILURE_HOOK_RE = re.compile(r"\bstopfailure\b|\bfailure\b|\bfailed\b|\berror\b")
_APPROVAL_HOOK_RE = re.compile(
    r"\bapproval_requested\b|permission|approval|confirm|auth|elicitation|input|needs confirmation"
)
INTERACTIVE_TOOL_EVENTS = frozenset({"permissionrequest", "pretooluse"})


def strict_hook_id(value: Any) -> str | None:
    """Replay identities must be explicit, non-blank strings."""
    if isinstance(value, str):
        return value.strip() or None
    return None


def effective_hook_event_name(
    hook_event_name: str | None = None, metadata: Any = None, extra: Any = None,
) -> str:
    if isinstance(hook_event_name, str) and hook_event_name.strip():
        return hook_event_name.strip()
    for fields in (metadata, extra):
        if isinstance(fields, dict):
            for key in ("hook_event_name", "hookEventName"):
                value = fields.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return ""


def parse_hook_occurred_at(value: Any) -> datetime | None:
    """Normalize client time without falling back to the server clock."""
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.strip())
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def is_interactive_confirmation_notification(
    title: str | None, metadata: Any = None, *, hook_event_name: str | None = None,
) -> bool:
    """Keep legacy confirmation titles, but require a tool hook for input and approval titles."""
    title_lower = (title or "").lower()
    if "needs confirmation" in title_lower:
        return True
    if "needs input" not in title_lower and "needs approval" not in title_lower:
        return False
    return effective_hook_event_name(hook_event_name, metadata).lower() in INTERACTIVE_TOOL_EVENTS


def _nonempty_list(value: object) -> bool:
    return isinstance(value, list) and len(value) > 0


def _raw_text(raw: dict[str, Any] | None, *keys: str) -> str:
    if not raw:
        return ""
    for key in keys:
        value = raw.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _is_internal_codex_memory_consolidation(
    *,
    source: str,
    event_name: str,
    hook_status: str,
    cwd: str,
    transcript_path: str,
    permission_mode: str,
    raw: dict[str, Any] | None,
) -> bool:
    """Match Codex's transcript-less background memory consolidation session."""
    if source.lower() != "codex" or event_name != "stop" or hook_status != "completed":
        return False

    resolved_cwd = cwd or _raw_text(raw, "cwd", "working_directory", "workingDirectory")
    normalized_cwd = resolved_cwd.replace("\\", "/").rstrip("/").lower()
    if not normalized_cwd.endswith("/.codex/memories"):
        return False

    resolved_transcript = transcript_path or _raw_text(raw, "transcript_path", "transcriptPath")
    if resolved_transcript.strip():
        return False

    resolved_mode = permission_mode or _raw_text(raw, "permission_mode", "permissionMode")
    normalized_mode = re.sub(r"[^a-z]", "", resolved_mode.lower())
    return normalized_mode == "bypasspermissions"


def is_noise_hook_event(
    *,
    source: str = "",
    event_name: str,
    notification_type: str,
    hook_status: str,
    title: str,
    body_generated: bool,
    cwd: str = "",
    transcript_path: str = "",
    permission_mode: str = "",
    raw: dict[str, Any] | None = None,
) -> bool:
    """这组 hook 字段是否属于噪声(不该创建/保留为可见通知)。

    所有文本参数调用前应已 lower;event_name 也应 lower。覆盖 PC 的 4 类 suppress:
    PostToolUse / idle / paused / 无内容 completed。needs-confirmation 与 failure 不命中。
    """
    # 1. PostToolUse:纯传输信号(用于 resolve 权限请求),不弹给用户。
    if event_name == "posttooluse" or (source == "codex" and event_name == "userpromptsubmit"):
        return True


    if _is_internal_codex_memory_consolidation(
        source=source,
        event_name=event_name,
        hook_status=hook_status,
        cwd=cwd,
        transcript_path=transcript_path,
        permission_mode=permission_mode,
        raw=raw,
    ):
        return True

    text = " ".join((event_name, notification_type, hook_status, title))

    # 2. idle 提示。
    if _IDLE_HOOK_RE.search(text):
        return True

    # 3. paused:文本含 paused,或 stop hook 且 raw 含后台任务(codex background_tasks/session_crons)。
    if _PAUSED_HOOK_RE.search(text):
        return True
    if event_name == "stop" and raw:
        if any(
            _nonempty_list(raw.get(key))
            for key in ("background_tasks", "backgroundTasks", "session_crons", "sessionCrons")
        ):
            return True

    # 4. 无内容 completed:body_generated(无真实正文)且非 failure 且命中 completed/stop 类。
    if body_generated and _FAILURE_HOOK_RE.search(text) is None and _COMPLETED_HOOK_RE.search(text):
        return True

    return False


def is_codex_permission_request(
    *,
    source: str,
    event_name: str,
    notification_type: str,
    hook_status: str,
    title: str,
    raw_event_type: str = "",
) -> bool:
    """Match the Windows client's auto-approved Codex permission suppression rule."""
    if source.lower() != "codex" or event_name.lower() != "permissionrequest":
        return False
    text = " ".join(
        (title, hook_status, notification_type, event_name, raw_event_type)
    ).lower()
    return _APPROVAL_HOOK_RE.search(text) is not None
