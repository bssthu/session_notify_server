from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from .payload_limits import validate_json_budget, validate_metadata


SCHEMA_VERSION = 1


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid4())


class DevicePlatform(StrEnum):
    windows = "windows"
    android = "android"


class DeviceRole(StrEnum):
    admin = "admin"
    member = "member"
    guest = "guest"


class DeviceSessionState(StrEnum):
    unknown = "unknown"
    locked = "locked"
    unlocked = "unlocked"


class NotificationLevel(StrEnum):
    info = "info"
    success = "success"
    important = "important"
    critical = "critical"


class NotificationStatus(StrEnum):
    active = "active"
    acknowledged = "acknowledged"
    expired = "expired"
    cancelled = "cancelled"


class EventType(StrEnum):
    notification_created = "notification.created"
    notification_acknowledged = "notification.acknowledged"
    notification_expired = "notification.expired"
    notification_deleted = "notification.deleted"
    # 配对码被消费(扫码绑定成功):瞬态控制事件,只推给签发方设备,不落 events 表。
    pair_consumed = "pair.consumed"
    device_presence_changed = "device.presence_changed"
    device_pause_changed = "device.pause_changed"


class DeviceBindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    platform: DevicePlatform
    # 可选:strict 模式下用于本机重新绑定(rebind)。凭旧 refresh_token 证明本机身份。
    refresh_token: str | None = None


class DevicePublic(BaseModel):
    id: str
    name: str
    platform: DevicePlatform
    role: DeviceRole = DeviceRole.member
    created_at: datetime
    last_seen_at: datetime | None = None
    revoked_at: datetime | None = None
    refresh_expires_at: datetime | None = None
    access_expires_at: datetime | None = None
    notifications_enabled: bool = True
    hook_notifications_enabled: bool = True
    silent_notifications: bool = False
    notification_pause_until: datetime | None = None
    manual_pause_until: datetime | None = None
    pause_revision: int = 0
    reported_pause_revision: int | None = None
    session_state: DeviceSessionState = DeviceSessionState.unknown
    session_state_updated_at: datetime | None = None


class RefreshExpiryPolicy(BaseModel):
    """Omission means default on invitation, unchanged on update; null means permanent."""
    model_config = ConfigDict(extra="forbid")
    refresh_ttl_days: int | None = Field(default=None, strict=True, ge=1, le=36500)
    refresh_expires_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def exclusive_expiry_policy(self):
        if {"refresh_ttl_days", "refresh_expires_at"} <= self.model_fields_set:
            raise ValueError("Supply refresh_ttl_days or refresh_expires_at, never both")
        return self

    @field_validator("refresh_expires_at")
    @classmethod
    def normalize_expiry(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(timezone.utc) if value is not None else None


class DeviceUpdateRequest(RefreshExpiryPolicy):
    manual_pause_until: AwareDatetime | None = None
    name: str | None = Field(default=None, min_length=1, max_length=80)
    notifications_enabled: bool | None = None
    hook_notifications_enabled: bool | None = None
    silent_notifications: bool | None = None
    role: DeviceRole | None = None


class ManualPauseReport(BaseModel):
    revision: int = Field(ge=0)
    until: AwareDatetime | None


class DevicePresenceUpdateRequest(BaseModel):
    session_state: DeviceSessionState
    notification_pause_until: datetime | None = None
    suppress_codex_permission_requests: bool = False

    @field_validator("notification_pause_until")
    @classmethod
    def validate_notification_pause_until(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("notification_pause_until must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class WindowsDevicePresence(BaseModel):
    device_id: str
    device_name: str
    reported_session_state: DeviceSessionState
    effective_session_state: DeviceSessionState
    session_state_updated_at: datetime | None = None
    suppress_codex_permission_requests: bool = False


class DevicePresenceSummary(BaseModel):
    any_unlocked_windows: bool
    any_unlocked_unpaused_windows: bool
    registered_windows: int
    fresh_windows: int
    evaluated_at: datetime
    stale_after_seconds: int
    windows_devices: list[WindowsDevicePresence] = Field(default_factory=list)


class DeviceBindResponse(BaseModel):
    device: DevicePublic
    refresh_token: str
    access_token: str
    access_expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None
    server_time: datetime = Field(default_factory=utc_now)
    token_type: Literal["bearer"] = "bearer"


class TokenRefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class AccessTokenResponse(BaseModel):
    device: DevicePublic
    access_token: str
    access_expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None
    server_time: datetime = Field(default_factory=utc_now)
    token_type: Literal["bearer"] = "bearer"


class PairIssueRequest(RefreshExpiryPolicy):
    role: DeviceRole = DeviceRole.member


class PairIssueResponse(BaseModel):
    code: str
    expires_at: datetime
    role: DeviceRole = DeviceRole.member
    # 本机网卡候选地址(供「绑定新设备」二维码选用真实可达地址,避免 localhost 回环)。
    candidate_base_urls: list[str] = Field(default_factory=list)
    # 服务端证书 SHA-256 指纹(整个 DER 证书)。编入二维码后新设备一扫即绑,无需手填指纹。
    server_fingerprint: str | None = None


class PairConsumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=80)
    platform: DevicePlatform


class PairStatusRequest(BaseModel):
    code: str = Field(min_length=1, max_length=40)


class PairStatusResponse(BaseModel):
    consumed: bool
    expired: bool
    consumed_device_name: str | None = None


class NotificationCreate(BaseModel):
    source: str = Field(min_length=1, max_length=40)
    session_id: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=2000)
    level: NotificationLevel = NotificationLevel.info
    expires_at: datetime | None = None
    requires_ack: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def bounded_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_metadata(value)

    @field_validator("expires_at")
    @classmethod
    def ensure_timezone(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class NotificationPublic(BaseModel):
    id: str
    source: str
    session_id: str
    origin_device_id: str | None = None
    origin_device_name: str | None = None
    origin_device_platform: DevicePlatform | None = None
    title: str
    body: str
    level: NotificationLevel
    status: NotificationStatus
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None
    requires_ack: bool
    metadata: dict[str, Any] = Field(default_factory=dict)


class NotificationHistoryMachineOption(BaseModel):
    id: str | None = None
    name: str


class NotificationHistoryFilterOptions(BaseModel):
    machines: list[NotificationHistoryMachineOption] = Field(default_factory=list)
    agents: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    truncated: bool = False


class NotificationPage(BaseModel):
    can_delete: bool = False
    items: list[NotificationPublic]
    next_cursor: str | None = None
    has_more: bool = False
    requested_days: int
    effective_days: int
    limit: int
    total_count: int
    total_pages: int
    filter_options: NotificationHistoryFilterOptions = Field(
        default_factory=NotificationHistoryFilterOptions
    )


class AckRequest(BaseModel):
    reason: str = Field(default="user_confirmed", min_length=1, max_length=80)


class AckResponse(BaseModel):
    notification: NotificationPublic
    already_acknowledged: bool


class SyncEvent(BaseModel):
    schema_version: Literal[1] = SCHEMA_VERSION
    event_id: str
    event_type: EventType
    created_at: datetime
    notification: NotificationPublic | None = None
    notification_id: str | None = None
    ack_by_device_id: str | None = None
    ack_at: datetime | None = None
    reason: str | None = None
    # pair.consumed 事件专用:被消费配对码的哈希(供签发端比对当前面板码)+ 新绑设备名。
    pair_code_hash: str | None = None
    pair_consumed_device_name: str | None = None
    device_id: str | None = None
    device_platform: DevicePlatform | None = None
    device_session_state: DeviceSessionState | None = None
    device_session_state_updated_at: datetime | None = None
    any_unlocked_windows: bool | None = None
    any_unlocked_unpaused_windows: bool | None = None


class EventsResponse(BaseModel):
    events: list[SyncEvent]
    latest_event_id: str | None = None
    cursor_found: bool | None = None
    has_more: bool = False


QuestionFingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class CodexAsyncQuestionAsked(BaseModel):
    kind: Literal["asked"]
    observed_at: AwareDatetime
    call_id: str = Field(min_length=1, max_length=200)
    question_hashes: list[QuestionFingerprint] = Field(min_length=1, max_length=100)


class CodexAsyncQuestionAnswered(BaseModel):
    kind: Literal["answered"]
    observed_at: AwareDatetime
    question_hash: QuestionFingerprint


class CodexAsyncAnswerItem(BaseModel):
    call_id: str = Field(min_length=1, max_length=200)
    question_index: int = Field(strict=True, ge=0, lt=100)
    question_hash: QuestionFingerprint


class CodexAsyncQuestionsAnswered(BaseModel):
    kind: Literal["answered_batch"]
    observed_at: AwareDatetime
    answers: list[CodexAsyncAnswerItem] = Field(min_length=1, max_length=100)


class HookPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    @model_validator(mode="before")
    @classmethod
    def bounded_payload(cls, value):
        # Extras and raw/tool_input must fit too, not just the metadata property.
        validate_json_budget(value)
        return value

    @field_validator("metadata")
    @classmethod
    def bounded_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_metadata(value)

    event_type: str | None = None
    hook_event_name: str | None = None
    hook_status: str | None = None
    notification_type: str | None = None
    notification_title: str | None = Field(default=None, min_length=1, max_length=120)
    notification_level: NotificationLevel | None = None
    title: str | None = None
    message: str | None = None
    prompt: str | None = None
    command: str | None = None
    summary: str | None = None
    last_assistant_message: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    cwd: str | None = None
    transcript_path: str | None = None
    tool_name: str | None = None
    permission_mode: str | None = None
    tool_input: dict[str, Any] | None = None
    codex_async: CodexAsyncQuestionAsked | CodexAsyncQuestionAnswered | CodexAsyncQuestionsAnswered | None = Field(default=None, discriminator="kind")
    metadata: dict[str, Any] = Field(default_factory=dict)
