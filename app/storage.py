from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import threading
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .schemas import (
    AckResponse,
    AccessTokenResponse,
    CodexAsyncQuestionAsked,
    CodexAsyncQuestionAnswered,
    CodexAsyncQuestionsAnswered,
    DeviceBindResponse,
    DevicePlatform,
    DevicePresenceSummary,
    DevicePublic,
    DeviceRole,
    DeviceSessionState,
    EventType,
    NotificationCreate,
    NotificationHistoryFilterOptions,
    NotificationHistoryMachineOption,
    NotificationLevel,
    NotificationPublic,
    NotificationStatus,
    SCHEMA_VERSION,
    SyncEvent,
    WindowsDevicePresence,
    new_id,
    utc_now,
)
from .hook_policy import (
    INTERACTIVE_TOOL_EVENTS,
    effective_hook_event_name,
    is_codex_permission_request,
    is_interactive_confirmation_notification,
    is_noise_hook_event,
    parse_hook_occurred_at,
    strict_hook_id,
)
from .privacy import (
    canonicalize_privacy_metadata,
    redact_event_for_device,
    redact_notification_for_device,
    sqlite_body_visible_to_device,
)
from .security import new_token, sha256_text
from .payload_limits import validate_metadata


class PublishLimitError(ValueError):
    def __init__(self, code: str, retry_after: int):
        self.code, self.retry_after = code, max(1, retry_after)
        super().__init__("Device publication limit reached; retry after the indicated delay")


class LastAdministratorError(ValueError):
    code = "last_administrator_required"


class LastAdministratorExpiryError(LastAdministratorError):
    code = "last_admin_must_be_permanent"


class AuthenticationError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__({
            "invalid_token": "Invalid token",
            "device_revoked": "Device has been revoked",
            "access_token_expired": "Access token has expired",
            "refresh_token_expired": "Refresh token has expired; ask an administrator to extend it",
        }[code])


_UNSET = object()
_LOG = logging.getLogger(__name__)

# 配对码字符集:去掉易混淆的 I/L/O/U/0/1,生成形如 7Q4K-9XKM 的人类可读码。
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_HISTORY_MACHINE_OPTION_LIMIT = 100
_HISTORY_AGENT_OPTION_LIMIT = 50
_HISTORY_TAG_OPTION_LIMIT = 100
_CLAUDE_APPROVAL_CORRELATION_WINDOW = timedelta(seconds=30)
_HOOK_REPLAY_TTL = timedelta(hours=24)
_EARLY_RESOLUTION_DEVICE_LIMIT = 500
_HOOK_CONTROL_DEVICE_LIMIT = 500


def _is_codex_async_question(source: str, metadata: dict[str, Any]) -> bool:
    raw = metadata.get("raw")
    raw = raw if isinstance(raw, dict) else {}
    tool = str(metadata.get("tool_name") or metadata.get("toolName") or
               raw.get("tool_name") or raw.get("toolName") or "").lower()
    return source.lower() == "codex" and tool in (
        "request_user_input_async", "functions.request_user_input_async",
    )


def _is_posttooluse_resolvable_notification(notification: NotificationPublic) -> bool:
    """PermissionRequest 与交互提问类 PreToolUse 都可由匹配的 PostToolUse 自动 resolve。

    Codex 异步提问必须排除：PostToolUse 会在用户回答之前就到达，真正的关闭靠
    UserPromptSubmit + correlate_codex_async_question。
    """
    metadata = notification.metadata if isinstance(notification.metadata, dict) else {}
    if _is_codex_async_question(notification.source, metadata):
        return False
    if not is_interactive_confirmation_notification(notification.title, metadata):
        return False
    event_name = effective_hook_event_name(metadata=metadata, extra=metadata.get("raw")).lower()
    if event_name in INTERACTIVE_TOOL_EVENTS:
        return True
    # Older merges selected the generic Notification body and overwrote the
    # PermissionRequest event name. Only accept records with evidence of that
    # merge; a standalone permission_prompt has no tool identity to resolve.
    correlated = metadata.get("correlated_hook_events")
    return (
        _claude_approval_transport(notification) == "permission_prompt"
        and metadata.get("event_family") == "claude_permission_prompt"
        and isinstance(correlated, list)
        and "permission_request" in correlated
        and bool(_metadata_text(metadata, "tool_name", "toolName"))
    )


def _dt(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _metadata_bool(metadata: dict[str, Any], *keys: str) -> bool:
    for key in keys:
        if key not in metadata:
            continue
        value = metadata[key]
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() == "true"
    return False


def _notification_visible_for_history(
    source: object,
    title: object,
    metadata_json: object,
    suppress_codex_permission_requests: object,
) -> int:
    """SQLite UDF matching Windows notification visibility without returning hidden rows."""
    try:
        metadata = json.loads(str(metadata_json or "{}"))
        if not isinstance(metadata, dict):
            metadata = {}
    except (TypeError, ValueError):
        metadata = {}
    source_lower = str(source or "").lower()
    title_lower = str(title or "").lower()
    event_name = str(
        metadata.get("hook_event_name")
        or metadata.get("hookEventName")
        or metadata.get("hook_event_type")
        or metadata.get("hookEventType")
        or ""
    ).lower()
    notification_type = str(
        metadata.get("notification_type") or metadata.get("notificationType") or ""
    ).lower()
    hook_status = str(metadata.get("hook_status") or metadata.get("hookStatus") or "").lower()
    raw_event_type = str(
        metadata.get("raw_event_type") or metadata.get("rawEventType") or ""
    ).lower()
    is_hook = (
        source_lower in ("claude", "codex", "cursor", "devin", "dsh", "antigravity")
        or bool(event_name)
        or bool(notification_type)
        or bool(hook_status)
        or bool(raw_event_type)
        or bool(metadata.get("source_tool") or metadata.get("sourceTool"))
    )
    if not is_hook:
        return 1
    raw = metadata.get("raw")
    if is_noise_hook_event(
        source=source_lower,
        event_name=event_name or raw_event_type,
        notification_type=" ".join((notification_type, raw_event_type)),
        hook_status=hook_status,
        title=title_lower,
        body_generated=_metadata_bool(metadata, "body_generated", "bodyGenerated"),
        cwd=str(metadata.get("cwd") or ""),
        transcript_path=str(metadata.get("transcript_path") or metadata.get("transcriptPath") or ""),
        permission_mode=str(metadata.get("permission_mode") or metadata.get("permissionMode") or ""),
        raw=raw if isinstance(raw, dict) else None,
    ):
        return 0
    if bool(suppress_codex_permission_requests) and is_codex_permission_request(
        source=source_lower,
        event_name=event_name,
        notification_type=notification_type,
        hook_status=hook_status,
        title=title_lower,
        raw_event_type=raw_event_type,
    ):
        return 0
    return 1


def _history_option_text(value: object, max_length: int) -> str:
    raw = ("" if value is None else str(value))[:4096]
    normalized: list[str] = []
    pending_space = False
    for character in raw:
        code_point = ord(character)
        unsafe_format = (
            code_point in (0x00AD, 0x061C, 0x180E, 0xFEFF)
            or 0x200B <= code_point <= 0x200F
            or 0x202A <= code_point <= 0x202E
            or 0x2060 <= code_point <= 0x206F
        )
        control = (
            code_point <= 0x1F
            or 0x7F <= code_point <= 0x9F
            or code_point in (0x2028, 0x2029)
        )
        if unsafe_format:
            continue
        if control or character.isspace():
            pending_space = bool(normalized)
            continue
        if pending_space:
            normalized.append(" ")
            pending_space = False
        normalized.append(character)
    text = "".join(normalized)
    if len(text) <= max_length:
        return text
    return f"{text[: max_length - 1]}…"


def _notification_tag_for_filter(metadata_json: object) -> str:
    """Return the scalar notification tag used by history text filters."""
    try:
        metadata = json.loads(str(metadata_json or "{}"))
        if not isinstance(metadata, dict):
            return ""
    except (TypeError, ValueError):
        return ""
    for key in ("tag", "session_notify_tag", "sessionNotifyTag"):
        value = metadata.get(key)
        if isinstance(value, str):
            return _history_option_text(value, 120)
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return _history_option_text(value, 120)
    return ""


def _history_contains_pattern(value: str | None) -> str | None:
    """Build a literal SQLite LIKE contains-pattern with wildcard escaping."""
    normalized = str(value or "").strip()
    if not normalized:
        return None
    escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# 与客户端 hookResolutionIdentity(notification-logic.js)/rawToolCommand 等价的基础
# 配对键。turn_id 单独返回给 resolve_pending_permission 做兼容与歧义判断，不能简单
# 拼接后继续“取最新一条”，否则旧 Bridge/历史通知缺少 turn_id 时无法安全回退。
#
# 关键:command 必须优先从 metadata.raw 取 —— incoming(payload 经 _hook_metadata)与
# stored(notification.metadata)的 raw 同源(同一份 bridge metadata.raw),保证两端
# 一致;顶层 payload.command 已被 Bridge FormatSummary 截断，仅作旧数据兜底。
def _hook_resolution_key(
    *, source: str, session_id: str | None, metadata: Any,
) -> tuple[str, str, str, str, str]:
    meta = metadata if isinstance(metadata, dict) else {}
    raw = meta.get("raw") if isinstance(meta.get("raw"), dict) else {}
    tool_call = (
        raw.get("toolCall")
        if isinstance(raw.get("toolCall"), dict)
        else raw.get("tool_call")
        if isinstance(raw.get("tool_call"), dict)
        else meta.get("toolCall")
        if isinstance(meta.get("toolCall"), dict)
        else meta.get("tool_call")
        if isinstance(meta.get("tool_call"), dict)
        else {}
    )
    tool_call_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}

    def norm(value: Any) -> str:
        return str(value or "").strip().lower()

    def input_command(value: Any) -> str:
        return norm(value.get("command")) if isinstance(value, dict) else ""

    cwd = norm(meta.get("cwd")) or norm(raw.get("cwd"))
    tool_name = (
        norm(meta.get("tool_name")) or norm(meta.get("toolName"))
        or norm(raw.get("tool_name")) or norm(raw.get("toolName"))
        or norm(tool_call.get("name"))
    )
    # rawToolCommand 顺序:raw.command → raw.tool_input.command → metadata 兜底。
    command = (
        norm(raw.get("command"))
        or input_command(raw.get("tool_input"))
        or input_command(raw.get("toolInput"))
        or norm(tool_call_args.get("CommandLine"))
        or norm(tool_call_args.get("commandLine"))
        or norm(tool_call_args.get("command"))
        or norm(meta.get("command"))
        or input_command(meta.get("tool_input"))
        or input_command(meta.get("toolInput"))
    )
    return (
        norm(source) or "session",
        norm(session_id) or "local",
        cwd,
        tool_name,
        command,
    )


def _hook_turn_id(metadata: Any) -> str:
    meta = metadata if isinstance(metadata, dict) else {}
    raw = meta.get("raw") if isinstance(meta.get("raw"), dict) else {}
    tool_call = (
        raw.get("toolCall")
        if isinstance(raw.get("toolCall"), dict)
        else raw.get("tool_call")
        if isinstance(raw.get("tool_call"), dict)
        else meta.get("toolCall")
        if isinstance(meta.get("toolCall"), dict)
        else meta.get("tool_call")
        if isinstance(meta.get("tool_call"), dict)
        else {}
    )
    value = (
        meta.get("turn_id")
        or meta.get("turnId")
        or meta.get("generation_id")
        or meta.get("generationId")
        or meta.get("prompt_id")
        or meta.get("promptId")
        or raw.get("turn_id")
        or raw.get("turnId")
        or raw.get("generation_id")
        or raw.get("generationId")
        or raw.get("prompt_id")
        or raw.get("promptId")
        or tool_call.get("id")
    )
    # turn_id 是不透明标识符，只去除边缘空白，不做大小写归一化。
    return str(value or "").strip()


def _metadata_text(metadata: Any, *keys: str) -> str:
    meta = metadata if isinstance(metadata, dict) else {}
    raw = meta.get("raw") if isinstance(meta.get("raw"), dict) else {}
    for key in keys:
        value = meta.get(key)
        if value is None:
            value = raw.get(key)
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _claude_approval_transport(notification: NotificationPublic) -> str:
    if notification.source.lower() != "claude" or "needs confirmation" not in notification.title.lower():
        return ""
    event_name = _metadata_text(
        notification.metadata,
        "hook_event_name",
        "hookEventName",
        "hook_event_type",
        "hookEventType",
    ).lower()
    notification_type = _metadata_text(
        notification.metadata,
        "notification_type",
        "notificationType",
    ).lower()
    if event_name == "permissionrequest":
        return "permission_request"
    if event_name == "notification" and notification_type == "permission_prompt":
        return "permission_prompt"
    return ""


def _is_correlated_claude_approval_pair(
    left: NotificationPublic,
    right: NotificationPublic,
) -> bool:
    left_transport = _claude_approval_transport(left)
    right_transport = _claude_approval_transport(right)
    if not left_transport or not right_transport or left_transport == right_transport:
        return False
    if left.session_id != right.session_id or left.origin_device_id != right.origin_device_id:
        return False
    if abs(left.created_at - right.created_at) > _CLAUDE_APPROVAL_CORRELATION_WINDOW:
        return False

    for keys in (
        ("cwd", "working_directory", "workingDirectory"),
        ("transcript_path", "transcriptPath"),
    ):
        left_value = _metadata_text(left.metadata, *keys).lower()
        right_value = _metadata_text(right.metadata, *keys).lower()
        if left_value and right_value and left_value != right_value:
            return False

    left_turn_id = _hook_turn_id(left.metadata)
    right_turn_id = _hook_turn_id(right.metadata)
    return not (left_turn_id and right_turn_id and left_turn_id != right_turn_id)


def _approval_detail_score(notification: NotificationPublic) -> tuple[int, int]:
    body = notification.body.strip()
    generic = body.lower() in {
        "claude needs your permission",
        "needs your permission",
        "session event received.",
        "session event received",
    } or body.lower().endswith(" needs your permission")
    # PermissionRequest carries the tool/input used by PostToolUse matching.
    # Keep it canonical even when Read/Edit/Grep have no displayable body and
    # the later generic permission_prompt happens to contain more characters.
    permission_request = _claude_approval_transport(notification) == "permission_request"
    return (
        1 if permission_request else 0,
        len(notification.title) + len(body) - (1000 if generic else 0),
    )


class Storage:
    def __init__(
        self,
        db_path: str | Path,
        *,
        access_ttl: timedelta = timedelta(hours=2),
        refresh_ttl: timedelta = timedelta(days=90),
        pair_code_ttl: timedelta = timedelta(seconds=300),
    ) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # access 短期、refresh 长期;bind/refresh 时写入 *_expires_at,authenticate/refresh
        # 时校验。老库 migration 后该列为 NULL → 视为不过期(向后兼容,不强制存量重绑)。
        if access_ttl <= timedelta(0) or refresh_ttl <= timedelta(0):
            raise ValueError("Token lifetimes must be positive")
        self.access_ttl = access_ttl
        self.refresh_ttl = refresh_ttl
        # 配对码有效期:已绑设备签发,新设备消费后绑定。一次性,过期失效。
        self.pair_code_ttl = pair_code_ttl
        self.publish_per_minute = int(os.getenv("SESSION_NOTIFY_PUBLISH_PER_MINUTE", "600"))
        self.publish_bytes_per_day = int(os.getenv("SESSION_NOTIFY_PUBLISH_BYTES_PER_DAY", str(64 * 1024 * 1024)))
        if min(self.publish_per_minute, self.publish_bytes_per_day) <= 0:
            raise ValueError("Publication limits must be positive")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function(
            "notification_visible_for_history",
            4,
            _notification_visible_for_history,
            deterministic=True,
        )
        self._conn.create_function(
            "notification_tag_for_filter",
            1,
            _notification_tag_for_filter,
            deterministic=True,
        )
        self._conn.create_function(
            "notification_body_visible_to_device",
            3,
            sqlite_body_visible_to_device,
            deterministic=True,
        )
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def admit_publication(self, device_id: str, payload_bytes: int) -> None:
        """Persistent per-device admission, shared across workers and restarts.

        All publish/hook requests count, including retries and suppressed signals.
        No history is deleted when the budget is exhausted; reads/acks still work.
        """
        timestamp = int(utc_now().timestamp())
        minute, day = timestamp // 60, timestamp // 86400
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT * FROM publication_usage WHERE device_id = ?", (device_id,)).fetchone()
            count = row["minute_count"] if row and row["minute"] == minute else 0
            size = row["day_bytes"] if row and row["day"] == day else 0
            if count >= self.publish_per_minute:
                raise PublishLimitError("publish_rate_limited", 60 - timestamp % 60)
            if size + payload_bytes > self.publish_bytes_per_day:
                raise PublishLimitError("publish_daily_quota", 86400 - timestamp % 86400)
            self._conn.execute(
                "INSERT INTO publication_usage VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(device_id) DO UPDATE SET minute=excluded.minute, minute_count=excluded.minute_count, "
                "day=excluded.day, day_bytes=excluded.day_bytes",
                (device_id, minute, count + 1, day, size + payload_bytes),
            )

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'member',
                    refresh_token_hash TEXT NOT NULL UNIQUE,
                    access_token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    revoked_at TEXT,
                    notifications_enabled INTEGER NOT NULL DEFAULT 1,
                    hook_notifications_enabled INTEGER NOT NULL DEFAULT 1,
                    silent_notifications INTEGER NOT NULL DEFAULT 0,
                    notification_pause_until TEXT,
                    manual_pause_until TEXT,
                    pause_revision INTEGER NOT NULL DEFAULT 0,
                    reported_pause_revision INTEGER,
                    session_state TEXT NOT NULL DEFAULT 'unknown',
                    session_state_updated_at TEXT,
                    suppress_codex_permission_requests INTEGER NOT NULL DEFAULT 0,
                    access_expires_at TEXT,
                    refresh_expires_at TEXT
                );

                CREATE TABLE IF NOT EXISTS pair_codes (
                    code_hash TEXT PRIMARY KEY,
                    issued_by_device_id TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'member',
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT,
                    consumed_device_id TEXT
                );

                CREATE TABLE IF NOT EXISTS publication_usage (
                    device_id TEXT PRIMARY KEY REFERENCES devices(id),
                    minute INTEGER NOT NULL,
                    minute_count INTEGER NOT NULL,
                    day INTEGER NOT NULL,
                    day_bytes INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notifications (
                    id TEXT PRIMARY KEY,
                    dedupe_key TEXT,
                    deleted_at TEXT,
                    source TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    origin_device_id TEXT,
                    origin_device_name TEXT,
                    origin_device_platform TEXT,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    level TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    requires_ack INTEGER NOT NULL,
                    metadata TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    schema_version INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS acks (
                    notification_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    ack_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY(notification_id, device_id),
                    FOREIGN KEY(notification_id) REFERENCES notifications(id),
                    FOREIGN KEY(device_id) REFERENCES devices(id)
                );

                CREATE TABLE IF NOT EXISTS early_hook_resolutions (
                    device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                    source_norm TEXT NOT NULL,
                    session_id_norm TEXT NOT NULL,
                    cwd_norm TEXT NOT NULL,
                    tool_name_norm TEXT NOT NULL,
                    command_norm TEXT NOT NULL,
                    turn_id TEXT NOT NULL CHECK (turn_id <> ''),
                    resolved_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY(device_id, source_norm, session_id_norm, cwd_norm,
                                tool_name_norm, command_norm, turn_id)
                );
                CREATE INDEX IF NOT EXISTS idx_early_hook_expiry ON early_hook_resolutions(expires_at);
                CREATE INDEX IF NOT EXISTS idx_early_hook_device_time
                ON early_hook_resolutions(device_id, resolved_at);

                CREATE TABLE IF NOT EXISTS hook_control_deliveries (
                    device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                    source_norm TEXT NOT NULL,
                    delivery_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('suppressed_creation', 'applied_resolution')),
                    recorded_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY(device_id, source_norm, delivery_id)
                );
                CREATE INDEX IF NOT EXISTS idx_hook_control_expiry ON hook_control_deliveries(expires_at);
                CREATE INDEX IF NOT EXISTS idx_hook_control_device_time
                ON hook_control_deliveries(device_id, recorded_at);

                -- Keep answered question history too: identical wording asked
                -- again cannot safely be paired by a quoted title alone.
                CREATE TABLE IF NOT EXISTS codex_async_questions (
                    device_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    call_id TEXT NOT NULL,
                    question_index INTEGER NOT NULL,
                    question_hash TEXT NOT NULL,
                    asked_at TEXT NOT NULL,
                    notification_id TEXT NOT NULL,
                    answered_delivery_id TEXT,
                    PRIMARY KEY(device_id, session_id, call_id, question_index)
                );
                CREATE INDEX IF NOT EXISTS idx_codex_async_question_match
                ON codex_async_questions(device_id, session_id, question_hash, asked_at);

                CREATE TABLE IF NOT EXISTS codex_async_answers (
                    device_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    delivery_id TEXT NOT NULL,
                    question_hash TEXT NOT NULL,
                    answered_at TEXT NOT NULL,
                    PRIMARY KEY(device_id, session_id, delivery_id)
                );

                -- Structured TUI answers identify the tool call and question.
                -- Keep legacy receipts intact when upgrading an existing DB.
                CREATE TABLE IF NOT EXISTS codex_async_exact_answers (
                    device_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    delivery_id TEXT NOT NULL,
                    answer_index INTEGER NOT NULL,
                    call_id TEXT NOT NULL,
                    question_index INTEGER NOT NULL,
                    question_hash TEXT NOT NULL,
                    answered_at TEXT NOT NULL,
                    PRIMARY KEY(device_id, session_id, delivery_id, answer_index)
                );

                CREATE INDEX IF NOT EXISTS idx_notifications_created_id
                ON notifications(created_at DESC, id DESC);

                CREATE INDEX IF NOT EXISTS idx_notifications_status_created_id
                ON notifications(status, created_at DESC, id DESC);
                """
            )
            # Serialize migrations across server workers too.
            self._conn.execute("BEGIN IMMEDIATE")
            self._prune_hook_replays_locked(utc_now())
            self._ensure_device_role_columns()
            self._ensure_device_columns()
            self._ensure_notification_columns()
            self._ensure_notification_dedupe_column()
            self._ensure_pair_expiry_columns()
            self._ensure_admin_invariant_locked(utc_now())
            self._cap_access_expiries_locked()

    def _ensure_device_role_columns(self) -> None:
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(devices)")}
        if "role" not in columns:
            self._conn.execute("ALTER TABLE devices ADD COLUMN role TEXT NOT NULL DEFAULT 'member'")
            # Legacy devices retain their existing management access, once only.
            self._conn.execute("UPDATE devices SET role = 'admin'")
        pair_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(pair_codes)")}
        if "role" not in pair_columns:
            self._conn.execute("ALTER TABLE pair_codes ADD COLUMN role TEXT NOT NULL DEFAULT 'member'")

    def _ensure_device_columns(self) -> None:
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(devices)").fetchall()}
        additions = {
            "notifications_enabled": "INTEGER NOT NULL DEFAULT 1",
            "hook_notifications_enabled": "INTEGER NOT NULL DEFAULT 1",
            "silent_notifications": "INTEGER NOT NULL DEFAULT 0",
            "notification_pause_until": "TEXT",
            "manual_pause_until": "TEXT",
            "pause_revision": "INTEGER NOT NULL DEFAULT 0",
            "reported_pause_revision": "INTEGER",
            "session_state": "TEXT NOT NULL DEFAULT 'unknown'",
            "session_state_updated_at": "TEXT",
            "suppress_codex_permission_requests": "INTEGER NOT NULL DEFAULT 0",
            "access_expires_at": "TEXT",
            "refresh_expires_at": "TEXT",
        }
        for name, definition in additions.items():
            if name not in columns:
                self._conn.execute(f"ALTER TABLE devices ADD COLUMN {name} {definition}")

    def _ensure_notification_columns(self) -> None:
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(notifications)").fetchall()}
        additions = {
            "origin_device_id": "TEXT",
            "origin_device_name": "TEXT",
            "origin_device_platform": "TEXT",
            "deleted_at": "TEXT",
        }
        for name, definition in additions.items():
            if name not in columns:
                self._conn.execute(f"ALTER TABLE notifications ADD COLUMN {name} {definition}")

    def _ensure_notification_dedupe_column(self) -> None:
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(notifications)").fetchall()}
        if "dedupe_key" not in columns:
            self._conn.execute("ALTER TABLE notifications ADD COLUMN dedupe_key TEXT")
        # SQLite UNIQUE indexes allow multiple NULL values. Only notifications with an
        # explicit cross-ingest identity participate in de-duplication.
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_dedupe_key "
            "ON notifications(dedupe_key)"
        )

    def _ensure_pair_expiry_columns(self) -> None:
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(pair_codes)")}
        if "refresh_ttl_days" not in columns:
            # Existing unconsumed invitations retain the default 90-day policy.
            self._conn.execute("ALTER TABLE pair_codes ADD COLUMN refresh_ttl_days INTEGER DEFAULT 90")
        if "refresh_expires_at" not in columns:
            self._conn.execute("ALTER TABLE pair_codes ADD COLUMN refresh_expires_at TEXT")

    def _ensure_admin_invariant_locked(self, now: datetime) -> None:
        """Protect the temporal last administrator before evaluating any credential.

        Multiple finite administrators are allowed. At the penultimate expiry the
        latest-deadline survivor becomes permanent. A late sweep/clock jump applies
        the same transition retrospectively, with stable created_at/id tie breaks.
        No revoked or demoted device is eligible; all other expired devices stay so.
        """
        rows = self._conn.execute(
            "SELECT id, created_at, refresh_expires_at FROM devices "
            "WHERE role = 'admin' AND revoked_at IS NULL"
        ).fetchall()
        if not rows or any(row["refresh_expires_at"] is None for row in rows):
            return
        usable = [row for row in rows if _parse_dt(row["refresh_expires_at"]) > now]
        if len(usable) > 1:
            return
        survivor = max(rows, key=lambda row: (
            _parse_dt(row["refresh_expires_at"]), _parse_dt(row["created_at"]), row["id"],
        ))
        self._conn.execute("UPDATE devices SET refresh_expires_at = NULL WHERE id = ?", (survivor["id"],))
        # Audit only the identity and policy reason, never tokens or their hashes.
        _LOG.info("Device %s refresh expiry made permanent: last usable administrator", survivor["id"])

    def _cap_access_expiries_locked(self) -> None:
        self._conn.execute(
            "UPDATE devices SET access_expires_at = refresh_expires_at "
            "WHERE refresh_expires_at IS NOT NULL AND "
            "(access_expires_at IS NULL OR access_expires_at > refresh_expires_at)"
        )

    def enforce_admin_expiry_invariant(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._ensure_admin_invariant_locked(utc_now())

    def _resolve_expiry(self, now: datetime, *, refresh_ttl_days=_UNSET, refresh_expires_at=_UNSET):
        if refresh_ttl_days is not _UNSET and refresh_expires_at is not _UNSET:
            raise ValueError("Supply refresh_ttl_days or refresh_expires_at, never both")
        if refresh_ttl_days is not _UNSET:
            if refresh_ttl_days is None:
                return None
            if type(refresh_ttl_days) is not int or not 1 <= refresh_ttl_days <= 36500:
                raise ValueError("refresh_ttl_days must be an integer from 1 to 36500, or null")
            return now + timedelta(days=refresh_ttl_days)
        if refresh_expires_at is not _UNSET:
            if refresh_expires_at is None:
                return None
            if not isinstance(refresh_expires_at, datetime) or refresh_expires_at.tzinfo is None:
                raise ValueError("refresh_expires_at must include a timezone")
            expiry = refresh_expires_at.astimezone(timezone.utc)
            if expiry <= now:
                raise ValueError("refresh_expires_at must be in the future")
            return expiry
        return now + self.refresh_ttl

    def _access_expiry(self, now: datetime, refresh_expires_at: datetime | None) -> datetime:
        expiry = now + self.access_ttl
        return min(expiry, refresh_expires_at) if refresh_expires_at is not None else expiry

    @staticmethod
    def _credential_error(row, now: datetime, *, access: bool = False) -> str | None:
        if row is None:
            return "invalid_token"
        if row["revoked_at"] is not None:
            return "device_revoked"
        refresh_expiry = _parse_dt(row["refresh_expires_at"])
        if refresh_expiry is not None and refresh_expiry <= now:
            return "refresh_token_expired"
        access_expiry = _parse_dt(row["access_expires_at"])
        if access and access_expiry is not None and access_expiry <= now:
            return "access_token_expired"
        return None

    def bind_device(self, name: str, platform: DevicePlatform) -> DeviceBindResponse:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._ensure_admin_invariant_locked(utc_now())
            role = DeviceRole.member if self.has_any_device() else DeviceRole.admin
            return self._bind_device_locked(name, platform, role)

    def _bind_device_locked(
        self, name: str, platform: DevicePlatform, role: DeviceRole,
        *, refresh_ttl_days=_UNSET, refresh_expires_at=_UNSET, now: datetime | None = None,
    ) -> DeviceBindResponse:
        created_at = now or utc_now()
        device_id = new_id()
        refresh_token = new_token("sn_refresh")
        access_token = new_token("sn_access")
        refresh_expiry = self._resolve_expiry(created_at, refresh_ttl_days=refresh_ttl_days,
                                              refresh_expires_at=refresh_expires_at)
        # The first administrator is permanent from the very first response.
        if role == DeviceRole.admin and not self._conn.execute(
            "SELECT 1 FROM devices WHERE role = 'admin' AND revoked_at IS NULL"
        ).fetchone():
            refresh_expiry = None
        access_expiry = self._access_expiry(created_at, refresh_expiry)
        self._conn.execute(
            """
            INSERT INTO devices (
                id, name, platform, refresh_token_hash, access_token_hash,
                created_at, last_seen_at, revoked_at, notifications_enabled,
                access_expires_at, refresh_expires_at, role
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 1, ?, ?, ?)
            """,
            (device_id, name, platform.value, sha256_text(refresh_token), sha256_text(access_token),
             _dt(created_at), _dt(created_at), _dt(access_expiry),
             _dt(refresh_expiry) if refresh_expiry else None, role.value),
        )
        self._ensure_admin_invariant_locked(created_at)
        row = self._conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
        return DeviceBindResponse(
            device=self._device_from_row(row), refresh_token=refresh_token, access_token=access_token,
            access_expires_at=_parse_dt(row["access_expires_at"]),
            refresh_expires_at=_parse_dt(row["refresh_expires_at"]), server_time=created_at,
        )

    def rebind_device(
        self, refresh_token: str, name: str, platform: DevicePlatform, *, raise_errors: bool = False,
    ) -> DeviceBindResponse | None:
        """Rotate credentials without extending the administrator-controlled deadline."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._ensure_admin_invariant_locked(now)
            row = self._conn.execute("SELECT * FROM devices WHERE refresh_token_hash = ?",
                                     (sha256_text(refresh_token),)).fetchone()
            error = self._credential_error(row, now)
            if error:
                if raise_errors:
                    raise AuthenticationError(error)
                return None
            new_refresh, new_access = new_token("sn_refresh"), new_token("sn_access")
            refresh_expiry = _parse_dt(row["refresh_expires_at"])
            access_expiry = self._access_expiry(now, refresh_expiry)
            self._conn.execute(
                """
                UPDATE devices
                SET name = ?, platform = ?, refresh_token_hash = ?, access_token_hash = ?,
                    access_expires_at = ?, last_seen_at = ?,
                    session_state = 'unknown', session_state_updated_at = NULL,
                    notification_pause_until = NULL, suppress_codex_permission_requests = 0,
                    manual_pause_until = NULL, pause_revision = 0, reported_pause_revision = NULL
                WHERE id = ?
                """,
                (name, platform.value, sha256_text(new_refresh), sha256_text(new_access),
                 _dt(access_expiry), _dt(now), row["id"]),
            )
            updated = self._conn.execute("SELECT * FROM devices WHERE id = ?", (row["id"],)).fetchone()
            return DeviceBindResponse(
                device=self._device_from_row(updated), refresh_token=new_refresh, access_token=new_access,
                access_expires_at=access_expiry, refresh_expires_at=refresh_expiry, server_time=now,
            )

    def revoke_all_devices(self) -> int:
        """撤销所有未撤销设备,回到 bootstrap 态。仅供服务端本地管理脚本使用。返回撤销数。"""
        now = utc_now()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE devices SET revoked_at = ? WHERE revoked_at IS NULL",
                (_dt(now),),
            )
            self._conn.execute("DELETE FROM pair_codes")
        return cursor.rowcount

    def list_devices(self, viewer_device_id: str | None = None) -> list[DevicePublic]:
        scope, values = self._viewer_scope_sql(viewer_device_id, "devices.id")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._ensure_admin_invariant_locked(utc_now())
            rows = self._conn.execute(
                f"SELECT * FROM devices WHERE revoked_at IS NULL AND {scope} ORDER BY created_at ASC", values,
            ).fetchall()
        return [self._device_from_row(row) for row in rows]

    def update_device(
        self, device_id: str, *, name: str | None = None,
        notifications_enabled: bool | None = None, role: DeviceRole | None = None,
        hook_notifications_enabled: bool | None = None, silent_notifications: bool | None = None,
        actor_id: str | None = None, refresh_ttl_days=_UNSET, refresh_expires_at=_UNSET, manual_pause_until=_UNSET,
    ) -> DevicePublic:
        changing_expiry = refresh_ttl_days is not _UNSET or refresh_expires_at is not _UNSET
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._ensure_admin_invariant_locked(now)
            self._authorize_device_change_locked(actor_id, device_id,
                changing_role=role is not None, changing_expiry=changing_expiry)
            row = self._conn.execute("SELECT * FROM devices WHERE id = ? AND revoked_at IS NULL",
                                     (device_id,)).fetchone()
            if row is None:
                raise KeyError(device_id)
            assignments, values = [], []
            if manual_pause_until is not _UNSET:
                if row["reported_pause_revision"] is None:
                    raise ValueError("目标设备尚未同步临时暂停设置，请更新并连接目标客户端。")
                if manual_pause_until is not None and manual_pause_until <= now:
                    raise ValueError("暂停截止时间必须晚于当前时间。")
                assignments.extend(["manual_pause_until = ?", "pause_revision = pause_revision + 1"])
                values.append(_dt(manual_pause_until) if manual_pause_until else None)
            if name is not None:
                cleaned = name.strip()
                if not cleaned:
                    raise ValueError("Device name is required.")
                assignments.append("name = ?")
                values.append(cleaned)
            if notifications_enabled is not None:
                assignments.append("notifications_enabled = ?")
                values.append(int(notifications_enabled))
            for field, value in (("hook_notifications_enabled", hook_notifications_enabled),
                                 ("silent_notifications", silent_notifications)):
                if value is not None:
                    assignments.append(f"{field} = ?")
                    values.append(int(value))
            new_role = DeviceRole(role) if role is not None else DeviceRole(row["role"])
            if role is not None:
                if new_role != DeviceRole.admin and row["role"] == DeviceRole.admin.value:
                    if actor_id is not None:
                        self._require_another_admin_locked(device_id)
                    self._conn.execute("DELETE FROM pair_codes WHERE issued_by_device_id = ?", (device_id,))
                assignments.append("role = ?")
                values.append(new_role.value)
            if changing_expiry:
                expiry = self._resolve_expiry(now, refresh_ttl_days=refresh_ttl_days,
                                             refresh_expires_at=refresh_expires_at)
                if new_role == DeviceRole.admin and expiry is not None and not self._another_usable_admin_locked(device_id, now):
                    raise LastAdministratorExpiryError("The last usable administrator must remain permanent")
                assignments.append("refresh_expires_at = ?")
                values.append(_dt(expiry) if expiry else None)
                # Shortening takes effect for already-issued access tokens immediately;
                # extension never prolongs an old access credential.
                access_expiry = _parse_dt(row["access_expires_at"])
                if expiry is not None and (access_expiry is None or access_expiry > expiry):
                    assignments.append("access_expires_at = ?")
                    values.append(_dt(expiry))
            if assignments:
                self._conn.execute(f"UPDATE devices SET {', '.join(assignments)} WHERE id = ?", (*values, device_id))
            self._ensure_admin_invariant_locked(now)
            updated = self._conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
            if changing_expiry:
                _LOG.info("Device %s refresh expiry changed by administrator %s", device_id, actor_id or "local")
            return self._device_from_row(updated)

    def report_manual_pause(self, device_id: str, revision: int, until: datetime | None) -> None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._authorize_device_change_locked(device_id, device_id)
            # A report sent before a newer edit cannot acknowledge or overwrite it.
            self._conn.execute(
                "UPDATE devices SET reported_pause_revision = ?, manual_pause_until = ? "
                "WHERE id = ? AND pause_revision = ?",
                (revision, _dt(until) if until and until > utc_now() else None, device_id, revision),
            )

    def revoke_device(self, device_id: str, *, actor_id: str | None = None) -> DevicePublic:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._ensure_admin_invariant_locked(now)
            self._authorize_device_change_locked(actor_id, device_id)
            row = self._conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
            if row is None or row["revoked_at"] is not None:
                raise KeyError(device_id)
            if actor_id is not None and row["role"] == DeviceRole.admin.value:
                self._require_another_admin_locked(device_id)
            self._conn.execute("UPDATE devices SET revoked_at = ? WHERE id = ?", (_dt(now), device_id))
            self._conn.execute("DELETE FROM pair_codes WHERE issued_by_device_id = ?", (device_id,))
            self._ensure_admin_invariant_locked(now)
            updated = self._conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
            return self._device_from_row(updated)

    def _authorize_device_change_locked(
        self, actor_id: str | None, target_id: str, *, changing_role: bool = False,
        changing_expiry: bool = False,
    ) -> None:
        # No actor is reserved for trusted server-local maintenance, never HTTP handlers.
        if actor_id is None:
            return
        now = utc_now()
        self._ensure_admin_invariant_locked(now)
        actor = self._conn.execute("SELECT * FROM devices WHERE id = ?", (actor_id,)).fetchone()
        error = self._credential_error(actor, now, access=True)
        if error:
            raise AuthenticationError(error)
        if actor["role"] != DeviceRole.admin.value and (actor_id != target_id or changing_role or changing_expiry):
            raise PermissionError("Only administrators may manage other devices, roles, or refresh expiry")

    def _another_usable_admin_locked(self, device_id: str, now: datetime) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM devices WHERE role = 'admin' AND revoked_at IS NULL AND id != ? "
            "AND (refresh_expires_at IS NULL OR refresh_expires_at > ?) LIMIT 1", (device_id, _dt(now)),
        ).fetchone() is not None

    def _require_another_admin_locked(self, device_id: str) -> None:
        if not self._another_usable_admin_locked(device_id, utc_now()):
            raise LastAdministratorError("Keep at least one usable administrator; promote or extend another device first")

    def has_any_device(self) -> bool:
        """是否存在未撤销的已绑设备。strict 模式下据此判断:已有设备时裸 bind 被拒。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM devices WHERE revoked_at IS NULL LIMIT 1"
            ).fetchone()
        return row is not None

    def update_device_session_state(
        self,
        device_id: str,
        session_state: DeviceSessionState,
        *,
        notification_pause_until: datetime | None,
        suppress_codex_permission_requests: bool,
        stale_after: timedelta,
    ) -> tuple[DevicePublic, bool]:
        """Store a Windows heartbeat and indicate whether effective availability changed."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            stale_before = now - stale_after
            self._ensure_admin_invariant_locked(now)
            row = self._conn.execute(
                """
                SELECT id, name, platform, role, created_at, last_seen_at, revoked_at, notifications_enabled,
                       hook_notifications_enabled, silent_notifications,
                       notification_pause_until, session_state, session_state_updated_at,
                       suppress_codex_permission_requests, refresh_expires_at, access_expires_at
                FROM devices
                WHERE id = ? AND revoked_at IS NULL
                """,
                (device_id,),
            ).fetchone()
            if row is None:
                raise KeyError(device_id)
            error = self._credential_error(row, now, access=True)
            if error:
                raise AuthenticationError(error)
            if DevicePlatform(row["platform"]) is not DevicePlatform.windows:
                raise ValueError("Only Windows devices can report a desktop session state")

            previous_updated_at = _parse_dt(row["session_state_updated_at"])
            previous_state = DeviceSessionState(row["session_state"] or DeviceSessionState.unknown.value)
            previous_effective = (
                previous_state
                if previous_updated_at is not None and previous_updated_at >= stale_before
                else DeviceSessionState.unknown
            )
            previous_pause_until = _parse_dt(row["notification_pause_until"])
            previous_suppression = bool(row["suppress_codex_permission_requests"])
            previous_pause_active = (
                previous_pause_until is not None and previous_pause_until > now
            )
            next_pause_active = (
                notification_pause_until is not None and notification_pause_until > now
            )
            self._conn.execute(
                """
                UPDATE devices
                SET session_state = ?, session_state_updated_at = ?, notification_pause_until = ?,
                    suppress_codex_permission_requests = ?
                WHERE id = ?
                """,
                (
                    session_state.value,
                    _dt(now),
                    _dt(notification_pause_until)
                    if notification_pause_until is not None and notification_pause_until > now
                    else None,
                    1 if suppress_codex_permission_requests else 0,
                    device_id,
                ),
            )
            row = self._conn.execute(
                """
                SELECT id, name, platform, role, created_at, last_seen_at, revoked_at, notifications_enabled,
                       hook_notifications_enabled, silent_notifications,
                       notification_pause_until, manual_pause_until, pause_revision, reported_pause_revision,
                       session_state, session_state_updated_at, access_expires_at, refresh_expires_at
                FROM devices
                WHERE id = ?
                """,
                (device_id,),
            ).fetchone()
        pause_availability_changed = (
            previous_pause_active != next_pause_active
            # Expired deadlines no longer count as active in the summary, but clearing
            # the stored value is still the first opportunity to wake Android clients
            # after the deadline passed (there is no server-side expiry timer).
            or (previous_pause_until is not None and not next_pause_active)
        )
        return self._device_from_row(row), (
            previous_effective is not session_state
            or pause_availability_changed
            or previous_suppression != suppress_codex_permission_requests
        )

    def device_presence_summary(
        self,
        stale_after: timedelta,
        *,
        now: datetime | None = None,
        viewer_device_id: str | None = None,
    ) -> DevicePresenceSummary:
        evaluated_at = now or utc_now()
        stale_before = evaluated_at - stale_after
        scope, values = self._viewer_scope_sql(viewer_device_id, "devices.id")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._ensure_admin_invariant_locked(utc_now())
            rows = self._conn.execute(
                f"""
                SELECT id, name, notification_pause_until, session_state, session_state_updated_at,
                       suppress_codex_permission_requests, refresh_expires_at
                FROM devices
                WHERE platform = ? AND revoked_at IS NULL AND {scope}
                ORDER BY created_at ASC
                """,
                (DevicePlatform.windows.value, *values),
            ).fetchall()

        windows_devices: list[WindowsDevicePresence] = []
        fresh_windows = 0
        any_unlocked = False
        any_unlocked_unpaused = False
        for row in rows:
            reported = DeviceSessionState(row["session_state"] or DeviceSessionState.unknown.value)
            updated_at = _parse_dt(row["session_state_updated_at"])
            refresh_expiry = _parse_dt(row["refresh_expires_at"])
            authorized = refresh_expiry is None or refresh_expiry > evaluated_at
            fresh = authorized and updated_at is not None and updated_at >= stale_before
            effective = reported if fresh else DeviceSessionState.unknown
            if fresh:
                fresh_windows += 1
            if effective is DeviceSessionState.unlocked:
                any_unlocked = True
                pause_until = _parse_dt(row["notification_pause_until"])
                if pause_until is None or pause_until <= evaluated_at:
                    any_unlocked_unpaused = True
            windows_devices.append(
                WindowsDevicePresence(
                    device_id=row["id"],
                    device_name=row["name"],
                    reported_session_state=reported,
                    effective_session_state=effective,
                    session_state_updated_at=updated_at,
                    suppress_codex_permission_requests=bool(
                        row["suppress_codex_permission_requests"]
                    ),
                )
            )
        return DevicePresenceSummary(
            any_unlocked_windows=any_unlocked,
            any_unlocked_unpaused_windows=any_unlocked_unpaused,
            registered_windows=len(windows_devices),
            fresh_windows=fresh_windows,
            evaluated_at=evaluated_at,
            stale_after_seconds=max(1, int(stale_after.total_seconds())),
            windows_devices=windows_devices,
        )

    def is_android_device(self, device_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT platform FROM devices WHERE id = ? AND revoked_at IS NULL",
                (device_id,),
            ).fetchone()
        return bool(row and row["platform"] == DevicePlatform.android.value)

    def issue_pair_code(
        self, device: DevicePublic, role: DeviceRole = DeviceRole.member,
        *, refresh_ttl_days=_UNSET, refresh_expires_at=_UNSET,
    ) -> tuple[str, datetime]:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._ensure_admin_invariant_locked(now)
            issuer = self._conn.execute("SELECT * FROM devices WHERE id = ?", (device.id,)).fetchone()
            error = self._credential_error(issuer, now, access=True)
            if error:
                raise AuthenticationError(error)
            if issuer["role"] != DeviceRole.admin.value:
                raise PermissionError("Only administrators may invite devices")
            return self._issue_pair_code_locked(device.id, DeviceRole(role),
                refresh_ttl_days=refresh_ttl_days, refresh_expires_at=refresh_expires_at)

    def issue_bootstrap_code(self) -> tuple[str, datetime]:
        """Local administrator operation; deliberately has no HTTP endpoint."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._ensure_admin_invariant_locked(utc_now())
            if self.has_any_device():
                raise ValueError("An active device already exists; issue a code from that device")
            self._conn.execute("DELETE FROM pair_codes WHERE issued_by_device_id = '@bootstrap'")
            return self._issue_pair_code_locked("@bootstrap", DeviceRole.admin, refresh_ttl_days=None)

    def _issue_pair_code_locked(
        self, issuer: str, role: DeviceRole, *, refresh_ttl_days=_UNSET, refresh_expires_at=_UNSET,
    ) -> tuple[str, datetime]:
        now = utc_now()
        self._resolve_expiry(now, refresh_ttl_days=refresh_ttl_days, refresh_expires_at=refresh_expires_at)
        if refresh_expires_at is not _UNSET:
            policy_days = None
            policy_date = _dt(refresh_expires_at) if refresh_expires_at is not None else None
        else:
            policy_days = self.refresh_ttl.days if refresh_ttl_days is _UNSET else refresh_ttl_days
            policy_date = None
        expires_at = now + self.pair_code_ttl
        code = secrets.token_hex(16).upper() if issuer == "@bootstrap" else "{}-{}".format(
            "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(4)),
            "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(4)),
        )
        self._conn.execute(
            "INSERT INTO pair_codes (code_hash, issued_by_device_id, created_at, expires_at, role, "
            "refresh_ttl_days, refresh_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sha256_text(code), issuer, _dt(now), _dt(expires_at), role.value, policy_days, policy_date),
        )
        return code, expires_at

    def consume_pair_code(
        self, code: str, name: str, platform: DevicePlatform,
    ) -> tuple[DeviceBindResponse, dict] | None:
        code_hash = sha256_text(code)
        # Serialize across server workers. Identity, policy and consume are atomic.
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._ensure_admin_invariant_locked(now)
            row = self._conn.execute("SELECT * FROM pair_codes WHERE code_hash = ?", (code_hash,)).fetchone()
            if row is None or row["consumed_at"] is not None or (_parse_dt(row["expires_at"]) or now) <= now:
                return None
            issuer = row["issued_by_device_id"]
            if issuer == "@bootstrap":
                if self.has_any_device():
                    return None
            else:
                issuer_row = self._conn.execute("SELECT * FROM devices WHERE id = ?", (issuer,)).fetchone()
                if self._credential_error(issuer_row, now) or issuer_row["role"] != DeviceRole.admin.value:
                    return None
            role = DeviceRole.admin if issuer == "@bootstrap" else DeviceRole(row["role"])
            if row["refresh_expires_at"] is not None:
                expiry = _parse_dt(row["refresh_expires_at"])
                if expiry <= now:
                    return None
                policy = {"refresh_expires_at": expiry}
            else:
                policy = {"refresh_ttl_days": row["refresh_ttl_days"]}
            response = self._bind_device_locked(name, platform, role, now=now, **policy)
            self._conn.execute("UPDATE pair_codes SET consumed_at = ?, consumed_device_id = ? WHERE code_hash = ?",
                               (_dt(now), response.device.id, code_hash))
            return response, {"code_hash": code_hash, "issued_by_device_id": issuer,
                              "consumed_device_name": response.device.name}

    def pair_code_status(self, code: str) -> dict | None:
        """按明文码查询配对状态(只读,不消费)。查不到返回 None;
        否则返回 {consumed, expired, consumed_device_name}。
        """
        code_hash = sha256_text(code)
        now = utc_now()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT expires_at, consumed_at, consumed_device_id FROM pair_codes WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
            if row is None:
                return None
            expired = (_parse_dt(row["expires_at"]) or now) <= now
            consumed = row["consumed_at"] is not None
            consumed_device_name = None
            if consumed and row["consumed_device_id"]:
                device = self._conn.execute(
                    "SELECT name FROM devices WHERE id = ?", (row["consumed_device_id"],)
                ).fetchone()
                consumed_device_name = device["name"] if device else None
        return {
            "consumed": consumed,
            "expired": expired,
            "consumed_device_name": consumed_device_name,
        }

    def device_notifications_enabled(self, device_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT notifications_enabled
                FROM devices
                WHERE id = ? AND revoked_at IS NULL
                """,
                (device_id,),
            ).fetchone()
        return bool(row and row["notifications_enabled"])

    def event_for_device(self, event: SyncEvent, device: DevicePublic) -> SyncEvent:
        if event.event_type == EventType.notification_created and not device.notifications_enabled:
            event = event.model_copy(update={"notification": None})
        return self.event_for_device_id(event, device.id)

    def event_for_device_id(self, event: SyncEvent, device_id: str) -> SyncEvent:
        # Acknowledgements of our own notifications may come from another device.
        # Guests may learn the resulting state, but not that device's identity or text.
        if self._is_guest(device_id) and event.ack_by_device_id != device_id:
            event = event.model_copy(update={"ack_by_device_id": None, "reason": None})
        return redact_event_for_device(event, device_id)

    def notification_for_device(
        self,
        notification: NotificationPublic,
        device_id: str | None,
    ) -> NotificationPublic:
        return redact_notification_for_device(notification, device_id)

    def should_deliver_event_to_device(self, event: SyncEvent, device_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT notifications_enabled, role FROM devices WHERE id = ? AND revoked_at IS NULL", (device_id,),
            ).fetchone()
            if event.notification and self._conn.execute(
                "SELECT 1 FROM notifications WHERE id = ? AND deleted_at IS NOT NULL",
                (event.notification.id,),
            ).fetchone():
                # A concurrent delete may win while a broadcast awaits another socket.
                return False
            if row and row["role"] == DeviceRole.guest.value:
                if event.event_type == EventType.device_pause_changed:
                    return event.device_id == device_id
                if event.event_type == EventType.device_presence_changed:
                    # Presence broadcasts contain account-wide aggregate state.
                    return False
                notification_id = event.notification.id if event.notification else event.notification_id
                origin = self._conn.execute(
                    "SELECT origin_device_id FROM notifications WHERE id = ?", (notification_id,),
                ).fetchone()
                if origin is None or origin["origin_device_id"] != device_id:
                    return False
        return bool(row) and (event.event_type != EventType.notification_created or bool(row["notifications_enabled"]))

    def _is_guest(self, device_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT role FROM devices WHERE id = ?", (device_id,)).fetchone()
        return bool(row and row["role"] == DeviceRole.guest.value)

    @staticmethod
    def _viewer_scope_sql(viewer_device_id: str | None, origin_column: str) -> tuple[str, tuple]:
        """Scope before pagination/counts/search; read the current role in the query.

        None is reserved for trusted internal maintenance, never an HTTP viewer.
        origin_column is an internal SQL expression, never request input.
        """
        if viewer_device_id is None:
            return "1 = 1", ()
        return (
            "EXISTS (SELECT 1 FROM devices AS viewer WHERE viewer.id = ? "
            "AND viewer.revoked_at IS NULL "
            f"AND (viewer.role != 'guest' OR {origin_column} = viewer.id))",
            (viewer_device_id,),
        )

    def _event_scope_sql(self, device: DevicePublic | None, *, cursor: bool = False) -> tuple[str, tuple]:
        notification_id = (
            "COALESCE(json_extract(events.payload, '$.notification.id'), "
            "json_extract(events.payload, '$.notification_id'))"
        )
        scope, values = self._viewer_scope_sql(
            device.id if device else None,
            f"(SELECT n.origin_device_id FROM notifications AS n WHERE n.id = {notification_id})",
        )
        # A previously delivered event remains a valid cursor. Never replay its
        # embedded notification or ack reason once the notification is deleted.
        if not cursor:
            scope += (
                " AND (events.type = 'notification.deleted' OR NOT EXISTS "
                f"(SELECT 1 FROM notifications n WHERE n.id = {notification_id} AND n.deleted_at IS NOT NULL))"
            )
        return scope, values

    def access_token_error(self, token_hash: str) -> str | None:
        """Current authorization for long-lived transports; never renew last_seen_at."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._ensure_admin_invariant_locked(now)
            row = self._conn.execute("SELECT * FROM devices WHERE access_token_hash = ?", (token_hash,)).fetchone()
            return self._credential_error(row, now, access=True)

    def access_token_is_valid(self, token_hash: str) -> bool:
        return self.access_token_error(token_hash) is None

    def authenticate(self, access_token: str, *, raise_errors: bool = False) -> DevicePublic | None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._ensure_admin_invariant_locked(now)
            row = self._conn.execute("SELECT * FROM devices WHERE access_token_hash = ?",
                                     (sha256_text(access_token),)).fetchone()
            error = self._credential_error(row, now, access=True)
            if not error:
                self._conn.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (_dt(now), row["id"]))
        if error:
            if raise_errors:
                raise AuthenticationError(error)
            return None
        return self._device_from_row(row, last_seen_at=now)

    def refresh_access_token(self, refresh_token: str, *, raise_errors: bool = False) -> AccessTokenResponse | None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            self._ensure_admin_invariant_locked(now)
            row = self._conn.execute("SELECT * FROM devices WHERE refresh_token_hash = ?",
                                     (sha256_text(refresh_token),)).fetchone()
            error = self._credential_error(row, now)
            if not error:
                access_token = new_token("sn_access")
                refresh_expiry = _parse_dt(row["refresh_expires_at"])
                access_expiry = self._access_expiry(now, refresh_expiry)
                self._conn.execute(
                    "UPDATE devices SET access_token_hash = ?, access_expires_at = ?, last_seen_at = ? WHERE id = ?",
                    (sha256_text(access_token), _dt(access_expiry), _dt(now), row["id"]),
                )
                updated = self._conn.execute("SELECT * FROM devices WHERE id = ?", (row["id"],)).fetchone()
        if error:
            if raise_errors:
                raise AuthenticationError(error)
            return None
        return AccessTokenResponse(
            device=self._device_from_row(updated), access_token=access_token,
            access_expires_at=access_expiry, refresh_expires_at=refresh_expiry, server_time=now,
        )

    def create_notification(
        self,
        request: NotificationCreate,
        origin_device: DevicePublic | None = None,
        *,
        dedupe_key: str | None = None,
        correlate_claude_approval: bool = False,
        enforce_hook_policy: bool = False,
        early_turn_id: str | None = None,
    ) -> tuple[NotificationPublic | None, SyncEvent | None]:
        now = utc_now()
        notification = NotificationPublic(
            id=new_id(),
            source=request.source,
            session_id=request.session_id,
            origin_device_id=origin_device.id if origin_device else None,
            origin_device_name=origin_device.name if origin_device else None,
            origin_device_platform=origin_device.platform if origin_device else None,
            title=request.title,
            body=request.body,
            level=request.level,
            status=NotificationStatus.active,
            created_at=now,
            updated_at=now,
            expires_at=request.expires_at,
            requires_ack=request.requires_ack,
            metadata=canonicalize_privacy_metadata(request.metadata),
        )
        with self._lock, self._conn:
            # Serialize policy reads with device changes and publication. A stale
            # authenticated device snapshot must not bypass an administrator's update.
            self._conn.execute("BEGIN IMMEDIATE")
            policy = self._conn.execute(
                "SELECT hook_notifications_enabled, silent_notifications FROM devices WHERE id = ?",
                (origin_device.id,),
            ).fetchone() if origin_device else None
            if enforce_hook_policy and policy and not policy["hook_notifications_enabled"]:
                return None, None
            if enforce_hook_policy and origin_device and self._suppress_hook_replay_locked(
                origin_device.id, notification, early_turn_id,
            ):
                return None, None
            silent = bool(policy and policy["silent_notifications"])
            if correlate_claude_approval:
                correlated = self._find_correlated_claude_approval(notification)
                if correlated is not None:
                    # The other transport can arrive just after an admin deletes the prompt.
                    if correlated["deleted_at"] is not None:
                        return None, None
                    return self._merge_correlated_claude_approval(correlated, notification, silent=silent)
            if dedupe_key:
                # Delivery IDs and session/turn IDs are client supplied. Namespace
                # by the authenticated origin, including when retrying older keys.
                legacy = self._conn.execute(
                    "SELECT * FROM notifications WHERE dedupe_key = ? AND origin_device_id IS ?",
                    (dedupe_key, notification.origin_device_id),
                ).fetchone()
                if legacy is not None:
                    return self._merge_duplicate_notification(legacy, notification, silent=silent)
                dedupe_key = json.dumps(["origin", notification.origin_device_id, dedupe_key])
                existing = self._conn.execute(
                    "SELECT * FROM notifications WHERE dedupe_key = ?",
                    (dedupe_key,),
                ).fetchone()
                if existing is not None:
                    return self._merge_duplicate_notification(existing, notification, silent=silent)
            try:
                self._insert_notification(notification, dedupe_key=dedupe_key)
            except sqlite3.IntegrityError:
                # A second server process can win the unique-key race after the lookup.
                # Only recover when this exact de-duplication key now exists.
                if not dedupe_key:
                    raise
                existing = self._conn.execute(
                    "SELECT * FROM notifications WHERE dedupe_key = ?",
                    (dedupe_key,),
                ).fetchone()
                if existing is None:
                    raise
                return self._merge_duplicate_notification(existing, notification, silent=silent)
            if silent:
                return self._silently_acknowledge_locked(notification)
            event = self._append_event(
                SyncEvent(
                    event_id=new_id(),
                    event_type=EventType.notification_created,
                    created_at=now,
                    notification=notification,
                )
            )
        return notification, event

    def _silently_acknowledge_locked(self, notification: NotificationPublic) -> tuple[NotificationPublic, SyncEvent | None]:
        """Confirm within the publishing transaction, without a created event."""
        if notification.status != NotificationStatus.active:
            return notification, None
        now = utc_now()
        self._conn.execute(
            "UPDATE notifications SET status = ?, updated_at = ? WHERE id = ?",
            (NotificationStatus.acknowledged.value, _dt(now), notification.id),
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO acks(notification_id, device_id, ack_at, reason) VALUES (?, ?, ?, ?)",
            (notification.id, notification.origin_device_id, _dt(now), "silent_send"),
        )
        updated = notification.model_copy(update={"status": NotificationStatus.acknowledged, "updated_at": now})
        event = self._append_event(SyncEvent(
            event_id=new_id(), event_type=EventType.notification_acknowledged, created_at=now,
            notification_id=notification.id, ack_by_device_id=notification.origin_device_id,
            ack_at=now, reason="silent_send",
        ))
        return updated, event

    def _find_correlated_claude_approval(
        self,
        incoming: NotificationPublic,
    ) -> sqlite3.Row | None:
        if not _claude_approval_transport(incoming):
            return None
        rows = self._conn.execute(
            """
            SELECT * FROM notifications
            WHERE source = ? AND session_id = ?
              AND status IN (?, ?)
            ORDER BY created_at DESC
            """,
            (
                incoming.source,
                incoming.session_id,
                NotificationStatus.active.value,
                NotificationStatus.acknowledged.value,
            ),
        ).fetchall()
        matches = [
            (row, abs(self._notification_from_row(row).created_at - incoming.created_at))
            for row in rows
            if _is_correlated_claude_approval_pair(
                self._notification_from_row(row),
                incoming,
            )
        ]
        matches.sort(key=lambda item: item[1])
        if not matches or (len(matches) > 1 and matches[0][1] == matches[1][1]):
            return None
        return matches[0][0]

    def _merge_correlated_claude_approval(
        self,
        existing_row: sqlite3.Row,
        incoming: NotificationPublic,
        *, silent: bool = False,
    ) -> tuple[NotificationPublic, SyncEvent | None]:
        """Upsert Claude's PermissionRequest + permission_prompt transport pair."""
        existing = self._notification_from_row(existing_row)
        incoming_is_preferred = _approval_detail_score(incoming) > _approval_detail_score(existing)
        preferred = incoming if incoming_is_preferred else existing
        secondary = existing if incoming_is_preferred else incoming
        merged_metadata = dict(preferred.metadata)
        for key, value in secondary.metadata.items():
            if key not in merged_metadata and value is not None:
                merged_metadata[key] = value
        merged_metadata["event_family"] = "claude_permission_prompt"
        merged_metadata["correlated_hook_events"] = sorted(
            {
                _claude_approval_transport(existing),
                _claude_approval_transport(incoming),
            }
        )

        now = utc_now()
        updated_at = now if existing.status == NotificationStatus.active else existing.updated_at
        updated = existing.model_copy(
            update={
                "title": preferred.title,
                "body": preferred.body,
                "level": preferred.level,
                "updated_at": updated_at,
                "metadata": validate_metadata(merged_metadata),
            }
        )
        self._conn.execute(
            """
            UPDATE notifications
            SET title = ?, body = ?, level = ?, metadata = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                updated.title,
                updated.body,
                updated.level.value,
                json.dumps(updated.metadata, ensure_ascii=False, sort_keys=True),
                _dt(updated_at),
                updated.id,
            ),
        )

        if silent:
            return self._silently_acknowledge_locked(updated)
        visible_change = incoming_is_preferred and (
            incoming.title != existing.title
            or incoming.body != existing.body
            or incoming.level != existing.level
        )
        if not visible_change or updated.status != NotificationStatus.active:
            return updated, None
        event = self._append_event(
            SyncEvent(
                event_id=new_id(),
                event_type=EventType.notification_created,
                created_at=now,
                notification=updated,
            )
        )
        return updated, event

    def _merge_duplicate_notification(
        self,
        existing_row: sqlite3.Row,
        incoming: NotificationPublic,
        *, silent: bool,
    ) -> tuple[NotificationPublic | None, SyncEvent | None]:
        """Keep the dedupe key reserved even after deletion. Never return the old body."""
        if existing_row["deleted_at"] is not None:
            return None, None
        existing = self._notification_from_row(existing_row)
        merged = dict(existing.metadata)
        incoming_meta = incoming.metadata if isinstance(incoming.metadata, dict) else {}
        sources = {
            str(value)
            for value in (
                merged.get("ingest_source"),
                incoming_meta.get("ingest_source"),
                *(merged.get("ingest_sources") or []),
                *(incoming_meta.get("ingest_sources") or []),
            )
            if value
        }
        for key, value in incoming_meta.items():
            if key not in merged and value is not None:
                merged[key] = value
        if sources:
            merged["ingest_sources"] = sorted(sources)
        if "app_server" in sources and "hook_bridge" in sources:
            merged["event_correlation"] = "remote_correlated"
        merged = validate_metadata(merged)
        if merged != existing.metadata:
            now = utc_now()
            self._conn.execute(
                "UPDATE notifications SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False, sort_keys=True), _dt(now), existing.id),
            )
            existing = existing.model_copy(update={"metadata": merged, "updated_at": now})
        return self._silently_acknowledge_locked(existing) if silent else (existing, None)

    def list_notifications(
        self,
        statuses: Iterable[NotificationStatus] | None = None,
        created_since: datetime | None = None,
        viewer_device_id: str | None = None,
    ) -> list[NotificationPublic]:
        self.expire_due_notifications()
        query = "SELECT * FROM notifications"
        scope, scope_values = self._viewer_scope_sql(viewer_device_id, "origin_device_id")
        values: list[Any] = list(scope_values)
        conditions: list[str] = [scope, "deleted_at IS NULL"]
        if statuses:
            status_values = [status.value for status in statuses]
            conditions.append(f"status IN ({','.join('?' for _ in status_values)})")
            values.extend(status_values)
        if created_since is not None:
            conditions.append("created_at >= ?")
            values.append(_dt(created_since))
        if conditions:
            query += f" WHERE {' AND '.join(conditions)}"
        query += " ORDER BY created_at ASC"
        with self._lock:
            rows = self._conn.execute(query, values).fetchall()
        return [self._notification_from_row(row) for row in rows]

    def list_recent_notifications(
        self,
        *,
        statuses: Iterable[NotificationStatus] | None,
        levels: Iterable[NotificationLevel] | None = None,
        created_since: datetime,
        limit: int,
        before_created_at: datetime | None = None,
        before_id: str | None = None,
        visible_only: bool = True,
        suppress_codex_permission_requests: bool = False,
        machine: str | None = None,
        agent: str | None = None,
        tag: str | None = None,
        query_text: str | None = None,
        viewer_device_id: str | None = None,
    ) -> tuple[list[NotificationPublic], bool, int, NotificationHistoryFilterOptions]:
        """Return one newest-first history page using a stable (created_at, id) cursor."""
        self.expire_due_notifications()
        conditions = ["created_at >= ?", "deleted_at IS NULL"]
        values: list[Any] = [_dt(created_since)]
        scope, scope_values = self._viewer_scope_sql(viewer_device_id, "origin_device_id")
        conditions.append(scope)
        values.extend(scope_values)
        if statuses:
            status_values = [status.value for status in statuses]
            conditions.append(f"status IN ({','.join('?' for _ in status_values)})")
            values.extend(status_values)
        if levels:
            level_values = [level.value for level in levels]
            conditions.append(f"level IN ({','.join('?' for _ in level_values)})")
            values.extend(level_values)
        if visible_only:
            conditions.append("notification_visible_for_history(source, title, metadata, ?) = 1")
            values.append(1 if suppress_codex_permission_requests else 0)
        base_conditions = list(conditions)
        base_values = list(values)
        machine_pattern = _history_contains_pattern(machine)
        if machine_pattern is not None:
            conditions.append(
                "(COALESCE(origin_device_name, '') LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR COALESCE(origin_device_id, '') LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR origin_device_id IN ("
                "SELECT id FROM devices WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE))"
            )
            values.extend([machine_pattern, machine_pattern, machine_pattern])
        agent_pattern = _history_contains_pattern(agent)
        if agent_pattern is not None:
            conditions.append("source LIKE ? ESCAPE '\\' COLLATE NOCASE")
            values.append(agent_pattern)
        tag_pattern = _history_contains_pattern(tag)
        if tag_pattern is not None:
            conditions.append("notification_tag_for_filter(metadata) LIKE ? ESCAPE '\\' COLLATE NOCASE")
            values.append(tag_pattern)
        query_pattern = _history_contains_pattern(query_text)
        if query_pattern is not None:
            body_match = "OR body LIKE ? ESCAPE '\\' COLLATE NOCASE "
            body_values: list[Any] = [query_pattern]
            if viewer_device_id:
                body_match = (
                    "OR (body LIKE ? ESCAPE '\\' COLLATE NOCASE "
                    "AND notification_body_visible_to_device(metadata, origin_device_id, ?) = 1) "
                )
                body_values = [query_pattern, viewer_device_id]
            conditions.append(
                "(title LIKE ? ESCAPE '\\' COLLATE NOCASE "
                f"{body_match}"
                "OR session_id LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR source LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR COALESCE(origin_device_name, '') LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR COALESCE(origin_device_id, '') LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR origin_device_id IN ("
                "SELECT id FROM devices WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE) "
                "OR notification_tag_for_filter(metadata) LIKE ? ESCAPE '\\' COLLATE NOCASE)"
            )
            values.extend(
                [query_pattern, *body_values, query_pattern, query_pattern, query_pattern, query_pattern, query_pattern, query_pattern]
            )

        filter_options = self._recent_notification_filter_options(
            base_conditions,
            base_values,
        )

        where = f" WHERE {' AND '.join(conditions)}"
        with self._lock:
            total_count = int(
                self._conn.execute(
                    f"SELECT COUNT(*) AS count FROM notifications{where}",
                    values,
                ).fetchone()["count"]
            )

        page_conditions = list(conditions)
        page_values = list(values)
        if before_created_at is not None and before_id:
            before_value = _dt(before_created_at)
            page_conditions.append("(created_at < ? OR (created_at = ? AND id < ?))")
            page_values.extend([before_value, before_value, before_id])
        query = f"SELECT * FROM notifications WHERE {' AND '.join(page_conditions)}"
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        page_values.append(limit + 1)
        with self._lock:
            rows = self._conn.execute(query, page_values).fetchall()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        return (
            [self._notification_from_row(row) for row in page_rows],
            has_more,
            total_count,
            filter_options,
        )

    def _recent_notification_filter_options(
        self,
        conditions: list[str],
        values: list[Any],
    ) -> NotificationHistoryFilterOptions:
        """Return stable suggestions for the current time/status/visibility scope."""
        where = f" WHERE {' AND '.join(conditions)}"
        machine_limit = _HISTORY_MACHINE_OPTION_LIMIT
        agent_limit = _HISTORY_AGENT_OPTION_LIMIT
        tag_limit = _HISTORY_TAG_OPTION_LIMIT
        with self._lock:
            machine_rows = self._conn.execute(
                f"""
                WITH scoped AS (
                    SELECT origin_device_id, origin_device_name
                    FROM notifications{where}
                )
                SELECT
                    NULLIF(TRIM(scoped.origin_device_id), '') AS id,
                    COALESCE(
                        MAX(NULLIF(TRIM(devices.name), '')),
                        MAX(NULLIF(TRIM(scoped.origin_device_name), '')),
                        MAX(NULLIF(TRIM(scoped.origin_device_id), ''))
                    ) AS name
                FROM scoped
                LEFT JOIN devices ON devices.id = scoped.origin_device_id
                WHERE COALESCE(TRIM(scoped.origin_device_id), '') <> ''
                   OR COALESCE(TRIM(scoped.origin_device_name), '') <> ''
                GROUP BY COALESCE(
                    NULLIF(TRIM(scoped.origin_device_id), ''),
                    'name:' || LOWER(TRIM(scoped.origin_device_name))
                )
                ORDER BY name COLLATE NOCASE, id
                LIMIT ?
                """,
                [*values, machine_limit + 1],
            ).fetchall()
            agent_rows = self._conn.execute(
                f"""
                SELECT DISTINCT source AS value
                FROM notifications{where}
                  AND TRIM(source) <> ''
                ORDER BY source COLLATE NOCASE
                LIMIT ?
                """,
                [*values, agent_limit + 1],
            ).fetchall()
            tag_rows = self._conn.execute(
                f"""
                SELECT DISTINCT notification_tag_for_filter(metadata) AS value
                FROM notifications{where}
                  AND notification_tag_for_filter(metadata) <> ''
                ORDER BY value COLLATE NOCASE
                LIMIT ?
                """,
                [*values, tag_limit + 1],
            ).fetchall()

        machines = [
            NotificationHistoryMachineOption(
                id=_history_option_text(row["id"], 120) or None,
                name=_history_option_text(row["name"], 120),
            )
            for row in machine_rows[:machine_limit]
            if _history_option_text(row["name"], 120)
        ]
        agents = list(
            dict.fromkeys(
                text
                for row in agent_rows[:agent_limit]
                if (text := _history_option_text(row["value"], 40))
            )
        )
        tags = list(
            dict.fromkeys(
                text
                for row in tag_rows[:tag_limit]
                if (text := _history_option_text(row["value"], 120))
            )
        )
        return NotificationHistoryFilterOptions(
            machines=machines,
            agents=agents,
            tags=tags,
            truncated=(
                len(machine_rows) > machine_limit
                or len(agent_rows) > agent_limit
                or len(tag_rows) > tag_limit
            ),
        )

    def delete_notification(self, notification_id: str, actor_id: str) -> SyncEvent | None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            actor = self._conn.execute("SELECT * FROM devices WHERE id = ?", (actor_id,)).fetchone()
            error = self._credential_error(actor, now, access=True)
            if error:
                raise AuthenticationError(error)
            if actor["role"] != DeviceRole.admin.value:
                raise PermissionError("Only administrators may delete notifications")
            row = self._conn.execute(
                "SELECT deleted_at FROM notifications WHERE id = ?", (notification_id,),
            ).fetchone()
            if row is None:
                raise KeyError(notification_id)
            if row["deleted_at"] is not None:
                return None
            self._conn.execute(
                "UPDATE notifications SET deleted_at = ? WHERE id = ?", (_dt(now), notification_id),
            )
            return self._append_event(SyncEvent(
                event_id=new_id(), event_type=EventType.notification_deleted,
                created_at=now, notification_id=notification_id,
            ))

    def acknowledge(
        self,
        notification_id: str,
        device_id: str,
        reason: str,
    ) -> tuple[AckResponse, SyncEvent | None]:
        now = utc_now()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            scope, scope_values = self._viewer_scope_sql(device_id, "origin_device_id")
            row = self._conn.execute(
                f"SELECT * FROM notifications WHERE deleted_at IS NULL AND id = ? AND {scope}",
                (notification_id, *scope_values),
            ).fetchone()
            if row is None:
                raise KeyError(notification_id)

            notification = self._notification_from_row(row)
            already_acknowledged = notification.status == NotificationStatus.acknowledged

            self._conn.execute(
                """
                INSERT INTO acks(notification_id, device_id, ack_at, reason)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(notification_id, device_id) DO UPDATE
                SET ack_at = excluded.ack_at, reason = excluded.reason
                WHERE acks.reason = 'async_question_answered'
                """,
                (notification_id, device_id, _dt(now), reason),
            )

            event: SyncEvent | None = None
            if not already_acknowledged:
                self._conn.execute(
                    """
                    UPDATE notifications
                    SET status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (NotificationStatus.acknowledged.value, _dt(now), notification_id),
                )
                notification = notification.model_copy(
                    update={"status": NotificationStatus.acknowledged, "updated_at": now}
                )
                event = self._append_event(
                    SyncEvent(
                        event_id=new_id(),
                        event_type=EventType.notification_acknowledged,
                        created_at=now,
                        notification_id=notification_id,
                        ack_by_device_id=device_id,
                        ack_at=now,
                        reason=reason,
                    )
                )

        return AckResponse(notification=notification, already_acknowledged=already_acknowledged), event

    def acknowledge_correlated_claude_approvals(
        self,
        reference: NotificationPublic,
        *,
        device_id: str,
        reason: str,
    ) -> list[SyncEvent]:
        """Acknowledge active transport siblings of one logical Claude prompt."""
        if not _claude_approval_transport(reference):
            return []
        now = utc_now()
        events: list[SyncEvent] = []
        with self._lock, self._conn:
            rows = self._conn.execute(
                """
                SELECT * FROM notifications
                WHERE deleted_at IS NULL AND status = ? AND source = ? AND session_id = ? AND id <> ?
                """,
                (
                    NotificationStatus.active.value,
                    reference.source,
                    reference.session_id,
                    reference.id,
                ),
            ).fetchall()
            candidates = [
                notification
                for row in rows
                if _is_correlated_claude_approval_pair(
                    reference,
                    notification := self._notification_from_row(row),
                )
            ]
            candidates.sort(key=lambda item: abs(item.created_at - reference.created_at))
            if len(candidates) > 1 and (
                abs(candidates[0].created_at - reference.created_at)
                == abs(candidates[1].created_at - reference.created_at)
            ):
                return []
            if not candidates:
                return []
            notification = candidates[0]
            self._conn.execute(
                """
                INSERT OR IGNORE INTO acks(notification_id, device_id, ack_at, reason)
                VALUES (?, ?, ?, ?)
                """,
                (notification.id, device_id, _dt(now), reason),
            )
            self._conn.execute(
                """
                UPDATE notifications
                SET status = ?, updated_at = ?
                WHERE id = ?
                """,
                (NotificationStatus.acknowledged.value, _dt(now), notification.id),
            )
            events.append(
                self._append_event(
                    SyncEvent(
                        event_id=new_id(),
                        event_type=EventType.notification_acknowledged,
                        created_at=now,
                        notification_id=notification.id,
                        ack_by_device_id=device_id,
                        ack_at=now,
                        reason=reason,
                    )
                )
            )
        return events

    def _prune_hook_replays_locked(self, now: datetime) -> None:
        self._conn.execute("DELETE FROM early_hook_resolutions WHERE expires_at <= ?", (_dt(now),))
        self._conn.execute("DELETE FROM hook_control_deliveries WHERE expires_at <= ?", (_dt(now),))

    def _has_hook_control_delivery_locked(
        self, device_id: str, source_norm: str, delivery_id: str, kind: str, now: datetime,
    ) -> bool:
        return self._conn.execute(
            """
            SELECT 1 FROM hook_control_deliveries
            WHERE device_id = ? AND source_norm = ? AND delivery_id = ? AND kind = ? AND expires_at > ?
            """,
            (device_id, source_norm, delivery_id, kind, _dt(now)),
        ).fetchone() is not None

    def _record_hook_control_delivery_locked(
        self, device_id: str, source_norm: str, delivery_id: str, kind: str, now: datetime,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO hook_control_deliveries (device_id, source_norm, delivery_id, kind, recorded_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT DO UPDATE SET kind = excluded.kind, recorded_at = excluded.recorded_at,
                                      expires_at = excluded.expires_at
            """,
            (device_id, source_norm, delivery_id, kind, _dt(now), _dt(now + _HOOK_REPLAY_TTL)),
        )
        self._conn.execute(
            """
            DELETE FROM hook_control_deliveries WHERE rowid IN (
                SELECT rowid FROM hook_control_deliveries WHERE device_id = ?
                ORDER BY recorded_at DESC, rowid DESC LIMIT -1 OFFSET ?
            )
            """,
            (device_id, _HOOK_CONTROL_DEVICE_LIMIT),
        )

    def _suppress_hook_replay_locked(
        self, device_id: str, notification: NotificationPublic, early_turn_id: str | None,
    ) -> bool:
        # Only Orca uses a unique per-prompt turn ID. Other tools reuse it across calls.
        source_norm = notification.source.strip().lower()
        if source_norm != "orca":
            return False
        metadata = notification.metadata
        delivery_id = strict_hook_id(metadata.get("delivery_id"))
        now = utc_now()
        if delivery_id and self._has_hook_control_delivery_locked(
            device_id, source_norm, delivery_id, "suppressed_creation", now,
        ):
            return True
        if (
            not early_turn_id
            or effective_hook_event_name(metadata=metadata).lower() not in INTERACTIVE_TOOL_EVENTS
            or not is_interactive_confirmation_notification(notification.title, metadata)
        ):
            return False
        key = _hook_resolution_key(
            source=notification.source, session_id=notification.session_id, metadata=metadata,
        )
        self._prune_hook_replays_locked(now)
        # Keep the prompt identity even if the Bridge retries with a new delivery ID.
        resolved = self._conn.execute(
            """
            SELECT 1 FROM early_hook_resolutions
            WHERE device_id = ? AND source_norm = ? AND session_id_norm = ? AND cwd_norm = ?
              AND tool_name_norm = ? AND command_norm = ? AND turn_id = ? AND expires_at > ?
            """,
            (device_id, *key, early_turn_id, _dt(now)),
        ).fetchone()
        if resolved is None:
            return False
        if delivery_id:
            self._record_hook_control_delivery_locked(device_id, source_norm, delivery_id, "suppressed_creation", now)
        return True

    def _record_early_hook_resolution_locked(
        self, device_id: str, key: tuple[str, str, str, str, str], turn_id: str, now: datetime,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO early_hook_resolutions (
                device_id, source_norm, session_id_norm, cwd_norm, tool_name_norm, command_norm,
                turn_id, resolved_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO UPDATE SET resolved_at = excluded.resolved_at, expires_at = excluded.expires_at
            """,
            (device_id, *key, turn_id, _dt(now), _dt(now + _HOOK_REPLAY_TTL)),
        )
        self._conn.execute(
            """
            DELETE FROM early_hook_resolutions WHERE rowid IN (
                SELECT rowid FROM early_hook_resolutions WHERE device_id = ?
                ORDER BY resolved_at DESC, rowid DESC LIMIT -1 OFFSET ?
            )
            """,
            (device_id, _EARLY_RESOLUTION_DEVICE_LIMIT),
        )

    def resolve_pending_permission(
        self,
        *,
        source: str,
        session_id: str | None,
        metadata: dict[str, Any],
        device_id: str,
        reason: str,
        early_turn_id: str | None = None,
    ) -> SyncEvent | None:
        """PostToolUse 到达时,按基础键与 turn_id resolve 唯一匹配的活跃审批。

        覆盖 PermissionRequest（Claude/Codex 工具权限）以及 PreToolUse 交互提问
        （DSH ask_user_question/exit_plan_mode、Cursor AskQuestion、Codex 同步
        request_user_input）。Codex 异步提问除外。

        双方都有 turn_id 时必须相等；同一 turn 命中多条视为歧义并保持 no-op。为兼容
        旧 Bridge/历史通知，仅在没有带其它 turn_id 的候选且恰好只有一条 legacy 候选
        时回退。incoming 缺少 turn_id 时也只接受唯一基础键候选。宁可交给会话结束或
        TTL 兜底，也不错误清除仍在等待用户的审批。Orca 带独立 turn_id 的信号先于提问到达时，
        短期记录相同设备和配对键，避免重放已回答的提问。
        """
        incoming_key = _hook_resolution_key(source=source, session_id=session_id, metadata=metadata)
        incoming_turn_id = _hook_turn_id(metadata)
        source_norm = incoming_key[0]
        delivery_id = strict_hook_id(metadata.get("delivery_id"))
        with self._lock, self._conn:
            # Serialize the lookup and any early resolution with concurrent hook creation.
            self._conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            if delivery_id and self._has_hook_control_delivery_locked(
                device_id, source_norm, delivery_id, "applied_resolution", now,
            ):
                return None
            # Reserve the delivery before matching. Even an ambiguous or unmatched
            # close must not be retried against a different set of active prompts.
            if delivery_id or early_turn_id:
                self._prune_hook_replays_locked(now)
            if delivery_id:
                self._record_hook_control_delivery_locked(
                    device_id, source_norm, delivery_id, "applied_resolution", now,
                )
            scope, scope_values = self._viewer_scope_sql(device_id, "origin_device_id")
            rows = self._conn.execute(
                f"SELECT * FROM notifications WHERE deleted_at IS NULL AND status = ? AND {scope} ORDER BY created_at DESC",
                (NotificationStatus.active.value, *scope_values),
            ).fetchall()
            candidates: list[tuple[NotificationPublic, str]] = []
            for row in rows:
                notification = self._notification_from_row(row)
                if not _is_posttooluse_resolvable_notification(notification):
                    continue
                meta = notification.metadata or {}
                stored_key = _hook_resolution_key(
                    source=notification.source,
                    session_id=notification.session_id,
                    metadata=meta,
                )
                if stored_key != incoming_key:
                    continue
                candidates.append((notification, _hook_turn_id(meta)))

            matched: NotificationPublic | None = None
            if incoming_turn_id:
                exact = [
                    notification
                    for notification, stored_turn_id in candidates
                    if stored_turn_id == incoming_turn_id
                ]
                if len(exact) > 1:
                    # Ambiguous active matches are not an early resolution.
                    return None
                if exact:
                    matched = exact[0]
                elif len(candidates) == 1 and not candidates[0][1]:
                    matched = candidates[0][0]
            elif len(candidates) == 1:
                matched = candidates[0][0]

            if matched is None:
                if source_norm == "orca" and early_turn_id:
                    self._record_early_hook_resolution_locked(device_id, incoming_key, early_turn_id, now)
                return None

            self._conn.execute(
                """
                INSERT OR IGNORE INTO acks(notification_id, device_id, ack_at, reason)
                VALUES (?, ?, ?, ?)
                """,
                (matched.id, device_id, _dt(now), reason),
            )
            self._conn.execute(
                """
                UPDATE notifications
                SET status = ?, updated_at = ?
                WHERE id = ?
                """,
                (NotificationStatus.acknowledged.value, _dt(now), matched.id),
            )
            return self._append_event(
                SyncEvent(
                    event_id=new_id(),
                    event_type=EventType.notification_acknowledged,
                    created_at=now,
                    notification_id=matched.id,
                    ack_by_device_id=device_id,
                    ack_at=now,
                    reason=reason,
                )
            )

    def correlate_codex_async_question(
        self,
        *,
        device_id: str,
        session_id: str,
        delivery_id: str,
        signal: CodexAsyncQuestionAsked | CodexAsyncQuestionAnswered | CodexAsyncQuestionsAnswered,
        notification_id: str | None = None,
    ) -> list[SyncEvent]:
        """Persist receipts and uniquely match full-title fingerprints across turns.

        Source timestamps prevent an old answer from clearing a later question.
        Revisit stored answers after registration so failed/out-of-order delivery
        does not lose an answer. A late question can invalidate an earlier unique
        match: recalculate receipts and retract only automatic acknowledgements.
        """
        observed_at = _dt(signal.observed_at.astimezone(timezone.utc))
        events: list[SyncEvent] = []
        with self._lock, self._conn:
            if isinstance(signal, CodexAsyncQuestionAsked):
                if notification_id is None:
                    return []
                for index, fingerprint in enumerate(signal.question_hashes):
                    self._conn.execute(
                        """INSERT OR IGNORE INTO codex_async_questions
                        (device_id, session_id, call_id, question_index, question_hash,
                         asked_at, notification_id) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (device_id, session_id, signal.call_id, index, fingerprint,
                         observed_at, notification_id),
                    )
            elif isinstance(signal, CodexAsyncQuestionsAnswered):
                self._conn.executemany(
                    """INSERT OR IGNORE INTO codex_async_exact_answers
                    (device_id, session_id, delivery_id, answer_index, call_id,
                     question_index, question_hash, answered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    [(device_id, session_id, delivery_id, index, answer.call_id,
                      answer.question_index, answer.question_hash, observed_at)
                     for index, answer in enumerate(signal.answers)],
                )
            else:
                self._conn.execute(
                    """INSERT OR IGNORE INTO codex_async_answers
                    (device_id, session_id, delivery_id, question_hash, answered_at)
                    VALUES (?, ?, ?, ?, ?)""",
                    (device_id, session_id, delivery_id, signal.question_hash, observed_at),
                )

            self._conn.execute(
                """UPDATE codex_async_questions SET answered_delivery_id = NULL
                WHERE device_id = ? AND session_id = ?""", (device_id, session_id),
            )
            answers = self._conn.execute(
                """SELECT delivery_id, question_hash, answered_at,
                          NULL AS call_id, NULL AS question_index
                   FROM codex_async_answers WHERE device_id = ? AND session_id = ?
                   UNION ALL
                   SELECT delivery_id, question_hash, answered_at, call_id, question_index
                   FROM codex_async_exact_answers WHERE device_id = ? AND session_id = ?
                   ORDER BY answered_at, delivery_id""", (device_id, session_id, device_id, session_id),
            ).fetchall()
            for answer in answers:
                # Never fall back to wording when a structured answer names a
                # different call/index. Also verify its full question fingerprint.
                exact = answer["call_id"] is not None
                target = " AND call_id = ? AND question_index = ?" if exact else ""
                parameters = (device_id, session_id, answer["question_hash"], answer["answered_at"])
                if exact:
                    parameters += (answer["call_id"], answer["question_index"])
                matches = self._conn.execute(
                    """SELECT rowid, answered_delivery_id FROM codex_async_questions
                    WHERE device_id = ? AND session_id = ? AND question_hash = ? AND asked_at <= ?""" + target,
                    parameters,
                ).fetchall()
                if len(matches) != 1 or matches[0]["answered_delivery_id"] is not None:
                    continue
                self._conn.execute(
                    "UPDATE codex_async_questions SET answered_delivery_id = ? WHERE rowid = ?",
                    (answer["delivery_id"], matches[0]["rowid"]),
                )

            questions = self._conn.execute(
                """SELECT n.*, COUNT(*) = COUNT(q.answered_delivery_id) AS fully_answered
                FROM codex_async_questions q JOIN notifications n ON n.id = q.notification_id
                WHERE n.deleted_at IS NULL AND q.device_id = ? AND q.session_id = ? GROUP BY n.id""", (device_id, session_id),
            ).fetchall()
            now = utc_now()
            for row in questions:
                notification_id = row["id"]
                expires_at = _parse_dt(row["expires_at"])
                if expires_at is not None and expires_at <= now:
                    continue
                if not row["fully_answered"]:
                    if row["status"] != NotificationStatus.acknowledged.value:
                        continue
                    acknowledgements = self._conn.execute(
                        "SELECT reason FROM acks WHERE notification_id = ?", (notification_id,),
                    ).fetchall()
                    # An explicit acknowledgement, including one made after the
                    # automatic ack on the same device, is never undone.
                    if not acknowledgements or any(
                        ack["reason"] != "async_question_answered" for ack in acknowledgements
                    ):
                        continue
                    self._conn.execute(
                        "UPDATE notifications SET status = ?, updated_at = ? WHERE id = ?",
                        (NotificationStatus.active.value, _dt(now), notification_id),
                    )
                    self._conn.execute(
                        "DELETE FROM acks WHERE notification_id = ? AND reason = ?",
                        (notification_id, "async_question_answered"),
                    )
                    restored = self._notification_from_row(row).model_copy(update={
                        "status": NotificationStatus.active, "updated_at": now,
                    })
                    # notification.created is already an idempotent upsert on
                    # both clients, and also triggers Android's snapshot refresh.
                    events.append(self._append_event(SyncEvent(
                        event_id=new_id(), event_type=EventType.notification_created,
                        created_at=now, notification=restored, reason="async_question_ambiguous",
                    )))
                    continue
                # Conditional update makes retries and simultaneous server workers
                # produce exactly one acknowledgement event.
                changed = self._conn.execute(
                    "UPDATE notifications SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                    (NotificationStatus.acknowledged.value, _dt(now), notification_id, NotificationStatus.active.value),
                ).rowcount
                if not changed:
                    continue
                self._conn.execute(
                    "INSERT OR IGNORE INTO acks(notification_id, device_id, ack_at, reason) VALUES (?, ?, ?, ?)",
                    (notification_id, device_id, _dt(now), "async_question_answered"),
                )
                events.append(self._append_event(SyncEvent(
                    event_id=new_id(), event_type=EventType.notification_acknowledged,
                    created_at=now, notification_id=notification_id,
                    ack_by_device_id=device_id, ack_at=now, reason="async_question_answered",
                )))
        return events

    def acknowledge_pending_permissions_for_session(
        self,
        *,
        source: str,
        session_id: str | None,
        device_id: str,
        reason: str,
        exclude_notification_id: str | None = None,
        finalized_at: datetime | None = None,
    ) -> list[SyncEvent]:
        """会话级兜底清理:把同一 (source, session_id) 下所有 active 的 permission
        request 置为 acknowledged。不依赖 command 配对键,覆盖 PostToolUse 不会到达的
        场景(用户在 CLI 拒绝权限、会话中断、配对失败)。由调用方在会话结束类 hook
        (Stop/TaskCompleted/StopFailure/SubagentStop)到达时触发。

        与 resolve_pending_permission 的区别:那是按 command 精确配对、命中最近一条;
        本方法是按会话批量兜底。device_id 为真实 current_device,写 acks 外键合法。
        返回每个被清理通知的 notification.acknowledged 事件,供调用方逐条广播。
        """
        now = utc_now()
        target_session = session_id or "local"
        events: list[SyncEvent] = []
        with self._lock, self._conn:
            scope, scope_values = self._viewer_scope_sql(device_id, "origin_device_id")
            rows = self._conn.execute(
                f"""
                SELECT * FROM notifications
                WHERE deleted_at IS NULL AND status = ? AND source = ? AND {scope}
                """,
                (NotificationStatus.active.value, source, *scope_values),
            ).fetchall()
            for row in rows:
                notification = self._notification_from_row(row)
                if notification.id == exclude_notification_id:
                    continue
                if notification.session_id != target_session:
                    continue
                if _is_codex_async_question(source, notification.metadata):
                    # Codex can receive the answer in a later turn; Stop does not
                    # mean an asynchronous question was answered or dismissed.
                    continue
                # 交互提问和审批都清理:claude 一次权限请求会产生
                # PermissionRequest 与 Notification(permission_prompt) 两条通知,
                # 二者都要在会话结束时清掉,否则任一残留都会被重启 reload 重显。
                if not is_interactive_confirmation_notification(notification.title, notification.metadata):
                    continue
                if finalized_at is not None:
                    occurred_at = parse_hook_occurred_at(notification.metadata.get("hook_occurred_at"))
                    if occurred_at is not None and occurred_at > finalized_at:
                        continue
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO acks(notification_id, device_id, ack_at, reason)
                    VALUES (?, ?, ?, ?)
                    """,
                    (notification.id, device_id, _dt(now), reason),
                )
                self._conn.execute(
                    """
                    UPDATE notifications
                    SET status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (NotificationStatus.acknowledged.value, _dt(now), notification.id),
                )
                events.append(
                    self._append_event(
                        SyncEvent(
                            event_id=new_id(),
                            event_type=EventType.notification_acknowledged,
                            created_at=now,
                            notification_id=notification.id,
                            ack_by_device_id=device_id,
                            ack_at=now,
                            reason=reason,
                        )
                    )
                )
        return events

    def events_after(self, since_event_id: str | None, device: DevicePublic | None = None) -> list[SyncEvent]:
        values: tuple[Any, ...]
        scope, scope_values = self._event_scope_sql(device)
        cursor_scope, _ = self._event_scope_sql(device, cursor=True)
        where = ""
        if since_event_id:
            with self._lock:
                row = self._conn.execute(
                    f"SELECT seq FROM events WHERE id = ? AND {cursor_scope}",
                    (since_event_id, *scope_values),
                ).fetchone()
            if row is None:
                where = ""
                values = ()
            else:
                where = "WHERE seq > ?"
                values = (row["seq"],)
        else:
            values = ()
        with self._lock:
            rows = self._conn.execute(
                f"SELECT payload FROM events {where + ' AND' if where else 'WHERE'} {scope} ORDER BY seq ASC",
                (*values, *scope_values),
            ).fetchall()
        events = [SyncEvent.model_validate_json(row["payload"]) for row in rows]
        if device is None:
            return events
        return [self.event_for_device(event, device) for event in events]

    def event_window(
        self,
        since_event_id: str | None,
        limit: int,
        device: DevicePublic | None = None,
    ) -> tuple[list[SyncEvent], str | None, bool | None, bool]:
        """Return a bounded catch-up window without expanding a missing cursor to all history.

        A caller without a cursor only needs the latest event id to establish its
        baseline after loading the authoritative active-notification snapshot. If a
        supplied cursor has been pruned or is otherwise unknown, ``cursor_found`` is
        false so the client can reload that snapshot and jump to ``latest_event_id``.
        """
        bounded_limit = max(1, int(limit))
        scope, scope_values = self._event_scope_sql(device)
        cursor_scope, _ = self._event_scope_sql(device, cursor=True)
        with self._lock:
            latest = self._conn.execute(
                f"SELECT id FROM events WHERE {scope} ORDER BY seq DESC LIMIT 1", scope_values,
            ).fetchone()
            latest_event_id = latest["id"] if latest is not None else None

            if not since_event_id:
                return [], latest_event_id, None, False

            cursor = self._conn.execute(
                f"SELECT seq FROM events WHERE id = ? AND {cursor_scope}",
                (since_event_id, *scope_values),
            ).fetchone()
            if cursor is None:
                return [], latest_event_id, False, False

            rows = self._conn.execute(
                f"SELECT payload FROM events WHERE seq > ? AND {scope} ORDER BY seq ASC LIMIT ?",
                (cursor["seq"], *scope_values, bounded_limit + 1),
            ).fetchall()

        has_more = len(rows) > bounded_limit
        events = [
            SyncEvent.model_validate_json(row["payload"])
            for row in rows[:bounded_limit]
        ]
        if device is not None:
            events = [self.event_for_device(event, device) for event in events]
        return events, latest_event_id, True, has_more

    def expire_due_notifications(self) -> list[SyncEvent]:
        now = utc_now()
        with self._lock, self._conn:
            rows = self._conn.execute(
                """
                SELECT * FROM notifications
                WHERE deleted_at IS NULL AND status = ? AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (NotificationStatus.active.value, _dt(now)),
            ).fetchall()
            events: list[SyncEvent] = []
            for row in rows:
                notification_id = row["id"]
                self._conn.execute(
                    "UPDATE notifications SET status = ?, updated_at = ? WHERE id = ?",
                    (NotificationStatus.expired.value, _dt(now), notification_id),
                )
                events.append(
                    self._append_event(
                        SyncEvent(
                            event_id=new_id(),
                            event_type=EventType.notification_expired,
                            created_at=now,
                            notification_id=notification_id,
                        )
                    )
                )
        return events

    def backfill_hook_expiry(self, ttl: timedelta) -> int:
        """幂等回填:给 expires_at 为空且属于 hook 来源(metadata.hook_event_name 非空)
        的通知补上 expires_at = created_at + ttl。用于一次性兼容历史数据(创建于 TTL 上线前)。
        仅改 expires_at IS NULL 的,已设过的不动。返回回填行数。
        """
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id, created_at, metadata FROM notifications WHERE deleted_at IS NULL AND expires_at IS NULL"
            ).fetchall()
            count = 0
            for row in rows:
                try:
                    metadata = json.loads(row["metadata"])
                except (TypeError, ValueError):
                    continue
                if not metadata.get("hook_event_name"):
                    continue
                created = _parse_dt(row["created_at"])
                if created is None:
                    continue
                self._conn.execute(
                    "UPDATE notifications SET expires_at = ? WHERE id = ?",
                    (_dt(created + ttl), row["id"]),
                )
                count += 1
        return count

    def acknowledge_legacy_permission_requests(self, reason: str = "migration_cleanup") -> list[SyncEvent]:
        """一次性迁移:把仍为 active 的历史交互提问和审批 hook 通知
        置为 acknowledged。幂等 —— 只动 status=active 的。用于 resolve 机制(main.py
        d67e95d, 2026-06-19)上线前的历史堆积,避免它们在客户端重启时 reload 重显。

        不写 acks 表:acks 有 device_id REFERENCES devices(id) 外键 + PRAGMA
        foreign_keys=ON,迁移时无真实设备上下文,写入会违反外键。仅 UPDATE status
        + 追加 notification.acknowledged 事件(ack_by_device_id=None),返回供启动广播。
        """
        now = utc_now()
        events: list[SyncEvent] = []
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id, source, title, metadata FROM notifications WHERE deleted_at IS NULL AND status = ?",
                (NotificationStatus.active.value,),
            ).fetchall()
            for row in rows:
                try:
                    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
                except (TypeError, ValueError):
                    metadata = {}
                # 仅限 hook 来源,排除用户手动创建的同名通知。
                if not isinstance(metadata, dict) or not metadata.get("hook_event_name"):
                    continue
                if not is_interactive_confirmation_notification(row["title"], metadata):
                    continue
                if _is_codex_async_question(row["source"], metadata):
                    continue
                self._conn.execute(
                    """
                    UPDATE notifications
                    SET status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (NotificationStatus.acknowledged.value, _dt(now), row["id"]),
                )
                events.append(
                    self._append_event(
                        SyncEvent(
                            event_id=new_id(),
                            event_type=EventType.notification_acknowledged,
                            created_at=now,
                            notification_id=row["id"],
                            ack_by_device_id=None,
                            ack_at=now,
                            reason=reason,
                        )
                    )
                )
        return events

    def acknowledge_legacy_noise_notifications(self, reason: str = "migration_cleanup") -> list[SyncEvent]:
        """一次性迁移:把 active 的噪声类 hook 通知(PostToolUse/idle/paused/无内容 completed)
        置为 acknowledged,清空"服务端创建层过滤"上线前堆积的历史(实测 PostToolUse 占 active
        的 95%)。幂等——只动 status=active。保留未处理的交互提问和审批通知;判定
        委托 hook_policy.is_noise_hook_event,与创建过滤同策略,故 failure/有内容的通知保留。
        不写 acks 表(外键约束,迁移无真实设备),仅 UPDATE status + 追加
        notification.acknowledged 事件(ack_by_device_id=None),返回供启动广播。
        """
        now = utc_now()
        events: list[SyncEvent] = []
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id, source, title, metadata FROM notifications WHERE deleted_at IS NULL AND status = ?",
                (NotificationStatus.active.value,),
            ).fetchall()
            for row in rows:
                try:
                    metadata = json.loads(row["metadata"]) if row["metadata"] else {}
                except (TypeError, ValueError):
                    metadata = {}
                if not isinstance(metadata, dict) or is_interactive_confirmation_notification(row["title"], metadata):
                    continue
                event_name = str(
                    metadata.get("hook_event_name") or metadata.get("hook_event_type") or ""
                ).lower()
                if not event_name:
                    continue
                raw = metadata.get("raw")
                if not is_noise_hook_event(
                    source=str(row["source"] or "").lower(),
                    event_name=event_name,
                    notification_type=str(metadata.get("notification_type") or "").lower(),
                    hook_status=str(metadata.get("hook_status") or "").lower(),
                    title=(row["title"] or "").lower(),
                    body_generated=str(metadata.get("body_generated") or "").lower() == "true",
                    cwd=str(metadata.get("cwd") or ""),
                    transcript_path=str(metadata.get("transcript_path") or metadata.get("transcriptPath") or ""),
                    permission_mode=str(metadata.get("permission_mode") or metadata.get("permissionMode") or ""),
                    raw=raw if isinstance(raw, dict) else None,
                ):
                    continue
                self._conn.execute(
                    """
                    UPDATE notifications
                    SET status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (NotificationStatus.acknowledged.value, _dt(now), row["id"]),
                )
                events.append(
                    self._append_event(
                        SyncEvent(
                            event_id=new_id(),
                            event_type=EventType.notification_acknowledged,
                            created_at=now,
                            notification_id=row["id"],
                            ack_by_device_id=None,
                            ack_at=now,
                            reason=reason,
                        )
                    )
                )
        return events

    def _insert_notification(
        self,
        notification: NotificationPublic,
        *,
        dedupe_key: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO notifications (
                id, dedupe_key, source, session_id, origin_device_id, origin_device_name,
                origin_device_platform, title, body, level, status,
                created_at, updated_at, expires_at, requires_ack, metadata
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                notification.id,
                dedupe_key,
                notification.source,
                notification.session_id,
                notification.origin_device_id,
                notification.origin_device_name,
                notification.origin_device_platform.value if notification.origin_device_platform else None,
                notification.title,
                notification.body,
                notification.level.value,
                notification.status.value,
                _dt(notification.created_at),
                _dt(notification.updated_at),
                _dt(notification.expires_at) if notification.expires_at else None,
                1 if notification.requires_ack else 0,
                json.dumps(notification.metadata, ensure_ascii=False, sort_keys=True),
            ),
        )

    def _append_event(self, event: SyncEvent) -> SyncEvent:
        self._conn.execute(
            """
            INSERT INTO events(id, schema_version, type, payload, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                SCHEMA_VERSION,
                event.event_type.value,
                event.model_dump_json(),
                _dt(event.created_at),
            ),
        )
        return event

    def _notification_from_row(self, row: sqlite3.Row) -> NotificationPublic:
        return NotificationPublic(
            id=row["id"],
            source=row["source"],
            session_id=row["session_id"],
            origin_device_id=row["origin_device_id"],
            origin_device_name=row["origin_device_name"],
            origin_device_platform=DevicePlatform(row["origin_device_platform"]) if row["origin_device_platform"] else None,
            title=row["title"],
            body=row["body"],
            level=NotificationLevel(row["level"]),
            status=NotificationStatus(row["status"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            updated_at=_parse_dt(row["updated_at"]) or utc_now(),
            expires_at=_parse_dt(row["expires_at"]),
            requires_ack=bool(row["requires_ack"]),
            metadata=json.loads(row["metadata"]),
        )

    def _device_from_row(self, row: sqlite3.Row, last_seen_at: datetime | None = None) -> DevicePublic:
        return DevicePublic(
            id=row["id"],
            name=row["name"],
            platform=DevicePlatform(row["platform"]),
            role=DeviceRole(row["role"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            last_seen_at=last_seen_at or _parse_dt(row["last_seen_at"]),
            revoked_at=_parse_dt(row["revoked_at"]),
            access_expires_at=_parse_dt(row["access_expires_at"]),
            refresh_expires_at=_parse_dt(row["refresh_expires_at"]),
            notifications_enabled=bool(row["notifications_enabled"]),
            hook_notifications_enabled=bool(row["hook_notifications_enabled"]),
            silent_notifications=bool(row["silent_notifications"]),
            notification_pause_until=_parse_dt(row["notification_pause_until"]),
            manual_pause_until=_parse_dt(row["manual_pause_until"]),
            pause_revision=row["pause_revision"],
            reported_pause_revision=row["reported_pause_revision"],
            session_state=DeviceSessionState(row["session_state"] or DeviceSessionState.unknown.value),
            session_state_updated_at=_parse_dt(row["session_state_updated_at"]),
        )
