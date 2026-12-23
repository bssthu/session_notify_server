from __future__ import annotations

import asyncio
import base64
import binascii
import json
import math
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Callable, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status

from fastapi.responses import JSONResponse

from .hub import WebSocketHub
from .certs import server_certificate_fingerprint
from .certificate_status import backend_certificate, certificate_status
from .network import list_local_ipv4_addresses
from .logging_setup import configure_server_logging
from .schemas import (
    AckRequest,
    AckResponse,
    AccessTokenResponse,
    CodexAsyncQuestionAsked,
    CodexAsyncQuestionAnswered,
    CodexAsyncQuestionsAnswered,
    DeviceBindRequest,
    DeviceBindResponse,
    DevicePresenceSummary,
    DevicePresenceUpdateRequest,
    DevicePublic,
    DeviceRole,
    DeviceUpdateRequest,
    EventType,
    EventsResponse,
    HookPayload,
    ManualPauseReport,
    NotificationCreate,
    NotificationLevel,
    NotificationPage,
    NotificationPublic,
    NotificationStatus,
    PairConsumeRequest,
    PairIssueRequest,
    PairIssueResponse,
    PairStatusRequest,
    PairStatusResponse,
    SyncEvent,
    TokenRefreshRequest,
    new_id,
    utc_now,
)
from .hook_policy import (
    effective_hook_event_name,
    is_interactive_confirmation_notification,
    is_noise_hook_event,
    parse_hook_occurred_at,
    strict_hook_id,
)
from .storage import AuthenticationError, LastAdministratorError, PublishLimitError, Storage
from .security import sha256_text
from .payload_limits import PayloadValidationError, RequestBodyLimitMiddleware, validate_metadata

configure_server_logging()

# hook 来源的通知默认 24h 后过期(可由 SESSION_NOTIFY_HOOK_TTL_HOURS 覆盖):permission
# request 等若无对应 PostToolUse resolve(用户拒绝 / Notification 超时提醒 / 历史堆积),
# 靠 TTL 兜底,避免永远 active、被客户端重启 reload 重显。
HOOK_NOTIFICATION_TTL = timedelta(hours=int(os.getenv("SESSION_NOTIFY_HOOK_TTL_HOURS", "24")))
# 交互提问和审批通知即时性强,用短 TTL:即便无 PostToolUse resolve、也无
# 会话结束清理,也不会长期 active 被客户端重启 reload 重显。其它 hook 通知维持 24h。
HOOK_PERMISSION_TTL = timedelta(minutes=int(os.getenv("SESSION_NOTIFY_PERMISSION_TTL_MINUTES", "30")))
# 会话结束类 hook:到达即代表该会话的旧 permission request 必然已无意义(用户已拒绝/已处理/
# 会话中断且不会有 PostToolUse),触发按会话批量 acknowledge 兜底清理。
_HOOK_EVENTS_THAT_FINALIZE_SESSION = frozenset({"stop", "taskcompleted", "stopfailure", "subagentstop"})
# 设备 token 寿命:access 短期(请求凭证,到期靠客户端自动 refresh)、refresh 长期(仅换新 access,
# 不轮换)。refresh 到期后等待管理员延期，客户端保留凭据每小时重试。默认 access 2h / refresh 90d。
ACCESS_TOKEN_TTL = timedelta(seconds=int(os.getenv("SESSION_NOTIFY_ACCESS_TTL_SECONDS", "7200")))
REFRESH_TOKEN_TTL = timedelta(days=int(os.getenv("SESSION_NOTIFY_REFRESH_TTL_DAYS", "90")))
# 配对码有效期:已绑设备签发,新设备扫码/输码消费。一次性,默认 5 分钟。
PAIR_CODE_TTL = timedelta(seconds=int(os.getenv("SESSION_NOTIFY_PAIR_CODE_TTL_SECONDS", "300")))
DEVICE_PRESENCE_TTL = timedelta(seconds=int(os.getenv("SESSION_NOTIFY_DEVICE_PRESENCE_TTL_SECONDS", "90")))
_EXPIRE_POLL_INTERVAL_SECONDS = int(os.getenv("SESSION_NOTIFY_EXPIRE_POLL_SECONDS", "60"))
NOTIFICATION_HISTORY_MAX_DAYS = 30
NOTIFICATION_HISTORY_DEFAULT_PAGE_SIZE = 50
NOTIFICATION_HISTORY_MAX_PAGE_SIZE = 100


def _encode_notification_cursor(notification: NotificationPublic) -> str:
    payload = json.dumps(
        {"created_at": notification.created_at.isoformat(), "id": notification.id},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_notification_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        created_at = datetime.fromisoformat(str(payload["created_at"]))
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        else:
            created_at = created_at.astimezone(timezone.utc)
        notification_id = str(payload["id"]).strip()
        if not notification_id:
            raise ValueError("empty notification id")
        return created_at, notification_id
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, binascii.Error) as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid notification cursor",
        ) from error


def _resolve_hook_body(payload: HookPayload) -> tuple[str, bool]:
    command = payload.command
    if command is None and payload.tool_input:
        raw_command = payload.tool_input.get("command")
        command = raw_command if isinstance(raw_command, str) else None

    body = (
        payload.message
        or payload.title
        or payload.prompt
        or command
        or payload.summary
        or payload.last_assistant_message
    )
    if body:
        return body, False
    if _is_plan_mode_stop(payload):
        return "Plan is ready. Choose whether to implement it.", False
    return "Session event received.", True


def _strict_early_resolution_turn_id(payload: HookPayload) -> str | None:
    """Read the original wire identity before legacy matching promotes other IDs."""
    if "turn_id" in payload.model_fields_set:
        return strict_hook_id(payload.turn_id)
    for fields in (payload.model_extra, payload.metadata, payload.metadata.get("raw")):
        if isinstance(fields, dict):
            for key in ("turn_id", "turnId"):
                if key in fields:
                    return strict_hook_id(fields[key])
    return None


def _hook_metadata(payload: HookPayload, body_generated: bool) -> dict[str, object]:
    extra = payload.model_extra or {}
    raw = payload.metadata.get("raw") if isinstance(payload.metadata.get("raw"), dict) else {}
    tool_call = (
        extra.get("toolCall")
        if isinstance(extra.get("toolCall"), dict)
        else extra.get("tool_call")
        if isinstance(extra.get("tool_call"), dict)
        else raw.get("toolCall")
        if isinstance(raw.get("toolCall"), dict)
        else raw.get("tool_call")
        if isinstance(raw.get("tool_call"), dict)
        else {}
    )
    turn_id = (
        payload.turn_id
        or extra.get("turnId")
        or extra.get("generation_id")
        or extra.get("generationId")
        or extra.get("prompt_id")
        or extra.get("promptId")
        or payload.metadata.get("turn_id")
        or payload.metadata.get("turnId")
        or payload.metadata.get("generation_id")
        or payload.metadata.get("generationId")
        or payload.metadata.get("prompt_id")
        or payload.metadata.get("promptId")
        or raw.get("turn_id")
        or raw.get("turnId")
        or raw.get("generation_id")
        or raw.get("generationId")
        or raw.get("prompt_id")
        or raw.get("promptId")
        or tool_call.get("id")
    )
    tool_name = payload.tool_name or tool_call.get("name")
    metadata: dict[str, object] = {
        "hook_event_type": payload.event_type,
        "hook_status": payload.hook_status,
        "notification_type": payload.notification_type,
        "cwd": payload.cwd,
        "transcript_path": payload.transcript_path,
        "tool_name": tool_name,
        "command": payload.command,
        "permission_mode": payload.permission_mode,
        **extra,
        **payload.metadata,
        "hook_event_name": payload.hook_event_name,
    }
    metadata.pop("hookEventName", None)
    metadata.pop("hook_occurred_at", None)
    for fields in (extra, payload.metadata, raw):
        occurred_at = parse_hook_occurred_at(fields.get("occurred_at"))
        if occurred_at is not None:
            metadata["hook_occurred_at"] = occurred_at.isoformat()
            break
    if turn_id:
        metadata["turn_id"] = turn_id
    if payload.tool_input is not None:
        metadata["tool_input"] = payload.tool_input
    if payload.codex_async is not None:
        metadata["codex_async"] = payload.codex_async.model_dump(mode="json")
    metadata["body_generated"] = body_generated
    return {key: value for key, value in metadata.items() if value is not None}


def _terminal_failure_dedupe_key(
    source: str,
    payload: HookPayload,
    metadata: dict[str, object],
    title: str,
) -> str | None:
    if source.lower() != "codex" or title.lower() != "codex needs attention":
        return None
    session_id = str(payload.session_id or "").strip()
    turn_id = str(metadata.get("turn_id") or "").strip()
    if not session_id or not turn_id:
        return None
    metadata["event_family"] = "terminal_failure"
    metadata.setdefault("event_correlation", "hook_only")
    return json.dumps(
        ["codex", session_id, turn_id, "terminal_failure"],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _hook_delivery_dedupe_key(
    source: str,
    payload: HookPayload,
    metadata: dict[str, object],
    title: str,
) -> str | None:
    terminal_key = _terminal_failure_dedupe_key(source, payload, metadata, title)
    if terminal_key:
        # The bridge's per-delivery UUID and the App Server transport describe
        # the same terminal failure. Prefer its stable session/turn identity.
        return terminal_key
    delivery_id = strict_hook_id(metadata.get("delivery_id"))
    if delivery_id:
        return json.dumps(
            ["hook_delivery", source.lower(), delivery_id],
            ensure_ascii=False,
            separators=(",", ":"),
        )
    return None


def _resolve_hook_notification(source: str, payload: HookPayload) -> tuple[NotificationLevel, str]:
    event_type = (payload.event_type or payload.hook_event_name or "").lower()
    notification_type = (payload.notification_type or "").lower()
    hook_status = (payload.hook_status or "").lower()
    text = " ".join((event_type, notification_type, hook_status))

    if any(key in text for key in ("failure", "failed", "error", "stopfailure")):
        level, title = NotificationLevel.critical, f"{source} needs attention"
    elif any(key in text for key in ("auth", "approval", "permission", "confirm", "input", "elicitation")):
        level, title = NotificationLevel.important, f"{source} needs confirmation"
    elif source.lower() == "devin" and event_type == "compaction_completed":
        level, title = NotificationLevel.success, f"{source} compaction completed"
    elif any(key in text for key in ("done", "complete", "success", "finish", "stop", "taskcompleted")):
        level, title = NotificationLevel.success, f"{source} completed"
    elif "idle" in text:
        level, title = NotificationLevel.important, f"{source} idle"
    else:
        level, title = NotificationLevel.info, f"{source} update"

    return payload.notification_level or level, payload.notification_title or title


def _hook_payload_raw(payload: HookPayload) -> dict[str, Any]:
    extra = payload.model_extra or {}
    raw = extra.get("raw")
    if not isinstance(raw, dict):
        raw = payload.metadata.get("raw")
    return raw if isinstance(raw, dict) else {}


def _hook_permission_mode(payload: HookPayload) -> str:
    extra = payload.model_extra or {}
    raw = _hook_payload_raw(payload)
    value = (
        payload.permission_mode
        or extra.get("permission_mode")
        or extra.get("permissionMode")
        or payload.metadata.get("permission_mode")
        or payload.metadata.get("permissionMode")
        or raw.get("permission_mode")
        or raw.get("permissionMode")
    )
    return str(value or "").lower()


def _is_plan_mode_stop(payload: HookPayload) -> bool:
    event_name = (payload.hook_event_name or payload.event_type or "").lower()
    return event_name == "stop" and _hook_permission_mode(payload) == "plan"


def _should_suppress_hook_notification(
    source: str,
    payload: HookPayload,
    body_generated: bool,
    title: str,
) -> bool:
    """信号/噪声类 hook 不创建可见通知。判定委托 hook_policy.is_noise_hook_event(与 PC
    客户端 shouldSuppressClientNotification、storage 历史清理迁移共享同一策略)。

    PostToolUse(idle/paused/无内容 completed)是传输信号或无行动价值的噪声;needs-confirmation
    / failure / 有内容的通知保留。仅在 hook 来源生效,不影响直接 POST /api/v1/notifications。
    """
    source_lower = (source or "").lower()
    is_hook_source = (
        source_lower in ("claude", "codex", "cursor", "devin", "dsh", "antigravity")
        or bool(payload.hook_event_name)
        or bool(payload.event_type)
        or bool(payload.hook_status)
        or bool(payload.notification_type)
    )
    if not is_hook_source:
        return False
    return is_noise_hook_event(
        source=source_lower,
        event_name=(payload.hook_event_name or payload.event_type or "").lower(),
        notification_type=(payload.notification_type or "").lower(),
        hook_status=(payload.hook_status or "").lower(),
        title=(title or "").lower(),
        body_generated=body_generated,
        cwd=str(payload.cwd or ""),
        transcript_path=str(payload.transcript_path or ""),
        permission_mode=_hook_permission_mode(payload),
        raw=_hook_payload_raw(payload),
    )


def create_app(db_path: str | Path | None = None) -> FastAPI:
    # Snapshot the certificate used when this server process starts. A later file
    # replacement must not silently advertise a certificate the process did not load.
    loaded_backend_certificate = backend_certificate()
    pair_mode = os.getenv("SESSION_NOTIFY_PAIR_MODE", "strict").strip().lower()
    if pair_mode not in {"strict", "easy"}:
        raise ValueError("SESSION_NOTIFY_PAIR_MODE must be strict or easy")
    storage = Storage(
        db_path or os.getenv("SESSION_NOTIFY_DB", "runtime/session_notify.db"),
        access_ttl=ACCESS_TOKEN_TTL,
        refresh_ttl=REFRESH_TOKEN_TTL,
        pair_code_ttl=PAIR_CODE_TTL,
    )
    hub = WebSocketHub()

    async def publish(
        event: SyncEvent,
        should_deliver: Callable[[SyncEvent, str], bool] | None = None,
    ) -> None:
        await hub.broadcast(
            event,
            lambda event, device_id: storage.should_deliver_event_to_device(event, device_id)
            and (should_deliver is None or should_deliver(event, device_id)),
            storage.event_for_device_id,
        )

    # strict also requires a locally issued pairing code for the first device.
    # easy is an explicit development-only opt-out.

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 一次性回填历史 hook 通知的 TTL(幂等),并立即过期一轮 + 广播,
        # 清理 TTL 上线前堆积的 active hook 通知(重启即生效)。
        storage.backfill_hook_expiry(HOOK_NOTIFICATION_TTL)
        # 一次性清理 resolve 机制(d67e95d, 2026-06-19)上线前的 active permission request 历史
        # 残留(幂等,只动 active):它们永不会被 PostToolUse resolve,会一直 active 到 TTL,期间
        # 客户端重启 reload 会重显。置 acknowledged 后不再重显。
        for event in storage.acknowledge_legacy_permission_requests():
            await publish(event)
        # 一次性清空"创建层类型过滤"上线前的噪声历史堆积(主要是 PostToolUse),让客户端
        # reload/轮询立即干净,不必等 24h TTL。幂等:只动 active。
        for event in storage.acknowledge_legacy_noise_notifications():
            await publish(event)
        storage.enforce_admin_expiry_invariant()
        for event in storage.expire_due_notifications():
            await publish(event)
        expire_task = asyncio.create_task(_expire_due_loop(storage, hub))
        try:
            yield
        finally:
            expire_task.cancel()
            try:
                await expire_task
            except asyncio.CancelledError:
                pass
            except Exception:  # pragma: no cover
                pass
            storage.close()

    app = FastAPI(title="Session Notify", version="0.1.0", lifespan=lifespan)
    app.add_middleware(RequestBodyLimitMiddleware)
    app.state.storage = storage
    app.state.hub = hub

    @app.exception_handler(PayloadValidationError)
    async def payload_validation_handler(_request: Request, error: PayloadValidationError):
        return JSONResponse(status_code=422, content={"detail": {"code": "invalid_metadata", "message": str(error)}})

    @app.exception_handler(PublishLimitError)
    async def publish_limit_handler(_request: Request, error: PublishLimitError):
        return JSONResponse(status_code=429, headers={"Retry-After": str(error.retry_after)},
                            content={"detail": {"code": error.code, "message": str(error)}})

    @app.exception_handler(AuthenticationError)
    async def authentication_error_handler(_request: Request, error: AuthenticationError):
        return JSONResponse(status_code=401, content={"detail": {
            "code": error.code, "message": str(error), "server_time": utc_now().isoformat(),
        }})

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/v1/devices/bind", response_model=DeviceBindResponse)
    def bind_device(request: DeviceBindRequest) -> DeviceBindResponse:
        # An explicitly supplied credential always means rebind, even in easy mode.
        if request.refresh_token is not None:
            return storage.rebind_device(request.refresh_token, request.name, request.platform, raise_errors=True)
        if pair_mode == "strict":
            raise HTTPException(status_code=401, detail={
                "code": "invalid_token", "message": "Pairing code required for a new device",
                "server_time": utc_now().isoformat(),
            })
        return storage.bind_device(request.name, request.platform)

    @app.post("/api/v1/auth/refresh", response_model=AccessTokenResponse)
    def refresh_access_token(request: TokenRefreshRequest) -> AccessTokenResponse:
        return storage.refresh_access_token(request.refresh_token, raise_errors=True)

    def current_device(
        authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    ) -> DevicePublic:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise AuthenticationError("invalid_token")
        token = authorization.split(" ", 1)[1].strip()
        return storage.authenticate(token, raise_errors=True)

    @app.post("/api/v1/devices/pair/issue", response_model=PairIssueResponse)
    def issue_pair_code(
        request: Request,
        payload: PairIssueRequest | None = None,
        device: DevicePublic = Depends(current_device),
    ) -> PairIssueResponse:
        try:
            role = payload.role if payload else DeviceRole.member
            policy = payload.model_dump(include={"refresh_ttl_days", "refresh_expires_at"}, exclude_unset=True) if payload else {}
            code, expires_at = storage.issue_pair_code(device, role, **policy)
        except AuthenticationError:
            raise
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        scheme = request.url.scheme or "https"
        port = request.url.port or int(os.getenv("SESSION_NOTIFY_PORT", "8765"))
        candidate_base_urls = [f"{scheme}://{ip}:{port}" for ip in list_local_ipv4_addresses()]
        return PairIssueResponse(
            code=code,
            expires_at=expires_at,
            role=role,
            candidate_base_urls=candidate_base_urls,
            server_fingerprint=server_certificate_fingerprint(),
        )

    @app.post("/api/v1/devices/pair/consume", response_model=DeviceBindResponse)
    async def consume_pair_code(request: PairConsumeRequest) -> DeviceBindResponse:
        result = storage.consume_pair_code(request.code, request.name, request.platform)
        if result is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid, expired, or already-used pairing code",
            )
        response, meta = result
        # 推送 pair.consumed 给签发方设备:隔离 Android(在线不推给它,且此事件不落 events 表,
        # catch-up 也拿不到),让签发端面板即时隐藏二维码。WS 断线时由签发端轮询 /pair/status 兜底。
        event = SyncEvent(
            event_id=new_id(),
            event_type=EventType.pair_consumed,
            created_at=utc_now(),
            pair_code_hash=meta["code_hash"],
            pair_consumed_device_name=meta["consumed_device_name"],
        )
        issued_by_device_id = meta["issued_by_device_id"]
        await publish(event, lambda _event, device_id: device_id == issued_by_device_id)
        return response

    @app.post("/api/v1/devices/pair/status", response_model=PairStatusResponse)
    def pair_status(
        request: PairStatusRequest,
        device: DevicePublic = Depends(current_device),
    ) -> PairStatusResponse:
        if device.role != DeviceRole.admin:
            raise HTTPException(status_code=403, detail="Only administrators may inspect pairing codes")
        status_info = storage.pair_code_status(request.code)
        if status_info is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pairing code not found")
        return PairStatusResponse(**status_info)

    @app.get("/api/v1/server/certificates")
    def get_certificate_status(device: DevicePublic = Depends(current_device)) -> dict:
        if device.role != DeviceRole.admin:
            raise HTTPException(status_code=403, detail="Only administrators can inspect server certificates")
        return certificate_status(loaded_backend_certificate)

    @app.get("/api/v1/devices", response_model=list[DevicePublic])
    def list_devices(
        device: DevicePublic = Depends(current_device),
    ) -> list[DevicePublic]:
        return storage.list_devices(viewer_device_id=device.id)

    @app.get("/api/v1/devices/presence", response_model=DevicePresenceSummary)
    def get_device_presence(
        device: DevicePublic = Depends(current_device),
    ) -> DevicePresenceSummary:
        return storage.device_presence_summary(DEVICE_PRESENCE_TTL, viewer_device_id=device.id)

    @app.get("/api/v1/devices/me/notification-policy")
    def get_notification_policy(device: DevicePublic = Depends(current_device)) -> dict[str, bool]:
        return {
            "hook_notifications_enabled": device.hook_notifications_enabled,
            "silent_notifications": device.silent_notifications,
        }

    @app.post("/api/v1/devices/me/presence", response_model=DevicePresenceSummary)
    async def update_current_device_presence(
        request: DevicePresenceUpdateRequest,
        device: DevicePublic = Depends(current_device),
    ) -> DevicePresenceSummary:
        try:
            updated, availability_changed = storage.update_device_session_state(
                device.id,
                request.session_state,
                notification_pause_until=request.notification_pause_until,
                suppress_codex_permission_requests=request.suppress_codex_permission_requests,
                stale_after=DEVICE_PRESENCE_TTL,
            )
        except KeyError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found") from None
        except AuthenticationError:
            raise
        except ValueError as error:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(error)) from None

        summary = storage.device_presence_summary(DEVICE_PRESENCE_TTL)
        if availability_changed:
            event = SyncEvent(
                event_id=new_id(),
                event_type=EventType.device_presence_changed,
                created_at=utc_now(),
                device_id=updated.id,
                device_platform=updated.platform,
                device_session_state=updated.session_state,
                device_session_state_updated_at=updated.session_state_updated_at,
                any_unlocked_windows=summary.any_unlocked_windows,
                any_unlocked_unpaused_windows=summary.any_unlocked_unpaused_windows,
            )
            await publish(event, lambda _event, device_id: storage.is_android_device(device_id))
        return storage.device_presence_summary(DEVICE_PRESENCE_TTL, viewer_device_id=device.id)

    @app.post("/api/v1/devices/me/manual-pause", status_code=204)
    def report_manual_pause(request: ManualPauseReport, device: DevicePublic = Depends(current_device)):
        storage.report_manual_pause(device.id, request.revision, request.until)

    @app.patch("/api/v1/devices/{device_id}", response_model=DevicePublic)
    async def update_device(
        device_id: str,
        request: DeviceUpdateRequest,
        device: DevicePublic = Depends(current_device),
    ) -> DevicePublic:
        try:
            updated = storage.update_device(
                device_id,
                name=request.name,
                notifications_enabled=request.notifications_enabled,
                hook_notifications_enabled=request.hook_notifications_enabled,
                silent_notifications=request.silent_notifications,
                role=request.role,
                actor_id=device.id,
                **request.model_dump(include={"refresh_ttl_days", "refresh_expires_at", "manual_pause_until"}, exclude_unset=True),
            )
            if request.role is not None or {"refresh_ttl_days", "refresh_expires_at"} & request.model_fields_set:
                await hub.reconnect_device(device_id, reason="Device authorization changed")
            if "manual_pause_until" in request.model_fields_set:
                event = SyncEvent(event_id=new_id(), event_type=EventType.device_pause_changed,
                                  created_at=utc_now(), device_id=device_id)
                await publish(event, lambda _event, recipient: recipient == device_id)
            return updated
        except AuthenticationError:
            raise
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None
        except LastAdministratorError as error:
            raise HTTPException(status_code=409, detail={"code": error.code, "message": str(error)}) from None
        except KeyError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found") from None
        except ValueError as error:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(error)) from None

    @app.delete("/api/v1/devices/{device_id}", response_model=DevicePublic)
    async def revoke_device(
        device_id: str,
        device: DevicePublic = Depends(current_device),
    ) -> DevicePublic:
        try:
            revoked = storage.revoke_device(device_id, actor_id=device.id)
            await hub.reconnect_device(device_id, code=1008, reason="device_revoked")
            return revoked
        except AuthenticationError:
            raise
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None
        except LastAdministratorError as error:
            raise HTTPException(status_code=409, detail={"code": error.code, "message": str(error)}) from None
        except KeyError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found") from None

    @app.post("/api/v1/notifications", response_model=NotificationPublic)
    async def create_notification(
        request: NotificationCreate,
        device: DevicePublic = Depends(current_device),
    ) -> NotificationPublic:
        storage.admit_publication(device.id, len(request.model_dump_json().encode("utf-8")))
        notification, event = storage.create_notification(request, origin_device=device)
        if event is not None:
            await publish(event)
        return storage.notification_for_device(notification, device.id)

    @app.post("/api/v1/hooks/{source}", response_model=Optional[NotificationPublic])
    async def receive_hook(
        source: str,
        payload: HookPayload,
        device: DevicePublic = Depends(current_device),
    ) -> Optional[NotificationPublic]:
        storage.admit_publication(device.id, len(payload.model_dump_json().encode("utf-8")))
        # Normalize once before title, body, suppression, persistence and control routing.
        payload.hook_event_name = effective_hook_event_name(
            payload.hook_event_name, payload.metadata, payload.model_extra,
        ) or None
        level, title = _resolve_hook_notification(source, payload)
        body, body_generated = _resolve_hook_body(payload)
        early_turn_id = _strict_early_resolution_turn_id(payload) if source.strip().lower() == "orca" else None
        hook_meta = validate_metadata(_hook_metadata(payload, body_generated))
        hook_meta.setdefault("ingest_source", "hook_bridge")
        dedupe_key = _hook_delivery_dedupe_key(source, payload, hook_meta, title)
        signal = payload.codex_async
        event_name = (payload.hook_event_name or "").lower()
        valid_signal = source.lower() == "codex" and bool(payload.session_id) and (
            isinstance(signal, CodexAsyncQuestionAsked) and event_name == "pretooluse"
            and payload.tool_name in ("request_user_input_async", "functions.request_user_input_async")
            or isinstance(signal, (CodexAsyncQuestionAnswered, CodexAsyncQuestionsAnswered)) and event_name == "userpromptsubmit"
        )
        if valid_signal and isinstance(signal, CodexAsyncQuestionAsked):
            dedupe_key = json.dumps(["codex_async_question", device.id, payload.session_id, signal.call_id])
        # 信号/噪声类 hook(PostToolUse/idle/paused/无内容 completed)不创建可见通知,从源头
        # 避免 active 堆积。resolve/ack 副作用与 suppress 无关,照常执行。
        suppress = _should_suppress_hook_notification(source, payload, body_generated, title)
        notification: Optional[NotificationPublic] = None
        events_to_broadcast: list[SyncEvent] = []
        if not suppress and device.hook_notifications_enabled:
            interactive = is_interactive_confirmation_notification(
                title, hook_meta, hook_event_name=payload.hook_event_name,
            )
            ttl = HOOK_PERMISSION_TTL if interactive else HOOK_NOTIFICATION_TTL
            request = NotificationCreate(
                source=source,
                session_id=payload.session_id or "local",
                title=title,
                body=body,
                level=level,
                expires_at=utc_now() + ttl,
                metadata=hook_meta,
            )
            notification, event = storage.create_notification(
                request,
                origin_device=device,
                dedupe_key=dedupe_key,
                correlate_claude_approval=True,
                enforce_hook_policy=True,
                early_turn_id=early_turn_id,
            )
            if event is not None:
                events_to_broadcast.append(event)
        if valid_signal and (notification is not None or isinstance(signal, (CodexAsyncQuestionAnswered, CodexAsyncQuestionsAnswered))):
            delivery_id = strict_hook_id(hook_meta.get("delivery_id"))
            if delivery_id:
                resolved_events = storage.correlate_codex_async_question(
                    device_id=device.id, session_id=payload.session_id, delivery_id=delivery_id,
                    signal=signal, notification_id=notification.id if notification else None,
                )
                events_to_broadcast.extend(resolved_events)
                if notification is not None:
                    for resolved in resolved_events:
                        if resolved.notification is not None and resolved.notification.id == notification.id:
                            notification = resolved.notification
                        elif resolved.notification_id == notification.id:
                            notification = notification.model_copy(update={
                                "status": NotificationStatus.acknowledged, "updated_at": resolved.ack_at,
                            })
        for event in events_to_broadcast:
            await publish(event)
        # 工具执行完成(PostToolUse)可作为审批已通过的尽力清理信号:按基础键 + turn_id
        # 仅 resolve 唯一匹配的活跃 PermissionRequest / PreToolUse 提问；歧义时保持
        # active，交给会话结束或 TTL 兜底。Codex 异步提问不走这条路径(PostToolUse 会
        # 在用户回答前到达)。PostToolUse 本身被 suppress(不创建通知),但此副作用必须保留。
        if event_name == "posttooluse":
            resolved = storage.resolve_pending_permission(
                source=source,
                session_id=payload.session_id or "local",
                metadata=hook_meta,
                device_id=device.id,
                reason="auto_resolved",
                early_turn_id=early_turn_id,
            )
            if resolved is not None:
                await publish(resolved)
        # 会话结束类 hook = 该 session 的旧 permission request 必然已无意义(用户已拒绝/已处理/
        # 会话中断,不会有 PostToolUse 到达)。按会话批量 acknowledge 兜底清理,覆盖
        # resolve_pending_permission(只处理 PostToolUse)漏掉的拒绝/中断场景,避免短 TTL
        # 窗口内客户端重启 reload 重显。
        if event_name in _HOOK_EVENTS_THAT_FINALIZE_SESSION:
            preserved_notification_id = (
                notification.id
                if notification is not None and _is_plan_mode_stop(payload)
                else None
            )
            for ev in storage.acknowledge_pending_permissions_for_session(
                source=source,
                session_id=payload.session_id or "local",
                device_id=device.id,
                reason="session_finalized",
                finalized_at=parse_hook_occurred_at(hook_meta.get("hook_occurred_at")),
                exclude_notification_id=preserved_notification_id,
            ):
                await publish(ev)
        return None if notification is None else storage.notification_for_device(notification, device.id)

    @app.get("/api/v1/notifications", response_model=list[NotificationPublic])
    def list_notifications(
        status_filter: list[NotificationStatus] | None = Query(default=None, alias="status"),
        device: DevicePublic = Depends(current_device),
    ) -> list[NotificationPublic]:
        if not device.notifications_enabled:
            return []
        return [
            storage.notification_for_device(item, device.id)
            for item in storage.list_notifications(
                status_filter or [NotificationStatus.active],
                created_since=utc_now() - timedelta(days=NOTIFICATION_HISTORY_MAX_DAYS),
                viewer_device_id=device.id,
            )
        ]

    @app.get("/api/v1/notifications/recent", response_model=NotificationPage)
    def list_recent_notifications(
        status_filter: list[NotificationStatus] | None = Query(default=None, alias="status"),
        level_filter: list[NotificationLevel] | None = Query(default=None, alias="level"),
        days: int = Query(default=1, ge=1),
        limit: int = Query(
            default=NOTIFICATION_HISTORY_DEFAULT_PAGE_SIZE,
            ge=1,
            le=NOTIFICATION_HISTORY_MAX_PAGE_SIZE,
        ),
        cursor: str | None = Query(default=None, min_length=1, max_length=1024),
        visible_only: bool = Query(default=True),
        suppress_codex_permission_requests: bool = Query(default=False),
        machine: str | None = Query(default=None, max_length=120),
        agent: str | None = Query(default=None, max_length=40),
        tag: str | None = Query(default=None, max_length=120),
        q: str | None = Query(default=None, max_length=160),
        device: DevicePublic = Depends(current_device),
    ) -> NotificationPage:
        effective_days = min(days, NOTIFICATION_HISTORY_MAX_DAYS)
        if not device.notifications_enabled:
            return NotificationPage(
                items=[],
                has_more=False,
                requested_days=days,
                effective_days=effective_days,
                limit=limit,
                total_count=0,
                total_pages=0,
            )
        before_created_at: datetime | None = None
        before_id: str | None = None
        if cursor:
            before_created_at, before_id = _decode_notification_cursor(cursor)
        items, has_more, total_count, filter_options = storage.list_recent_notifications(
            statuses=status_filter,
            levels=level_filter,
            created_since=utc_now() - timedelta(days=effective_days),
            limit=limit,
            before_created_at=before_created_at,
            before_id=before_id,
            visible_only=visible_only,
            suppress_codex_permission_requests=suppress_codex_permission_requests,
            machine=machine,
            agent=agent,
            tag=tag,
            query_text=q,
            viewer_device_id=device.id,
        )
        items = [storage.notification_for_device(item, device.id) for item in items]
        next_cursor = _encode_notification_cursor(items[-1]) if has_more and items else None
        return NotificationPage(
            items=items,
            next_cursor=next_cursor,
            has_more=has_more,
            requested_days=days,
            effective_days=effective_days,
            limit=limit,
            total_count=total_count,
            total_pages=math.ceil(total_count / limit),
            filter_options=filter_options,
            can_delete=device.role == DeviceRole.admin,
        )

    @app.delete("/api/v1/notifications/{notification_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_notification(
        notification_id: str,
        device: DevicePublic = Depends(current_device),
    ) -> Response:
        try:
            event = storage.delete_notification(notification_id, device.id)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None
        except KeyError:
            raise HTTPException(status_code=404, detail="Notification not found") from None
        if event is not None:
            await publish(event)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/api/v1/notifications/{notification_id}/ack", response_model=AckResponse)
    async def acknowledge_notification(
        notification_id: str,
        request: AckRequest,
        device: DevicePublic = Depends(current_device),
    ) -> AckResponse:
        try:
            response, event = storage.acknowledge(notification_id, device.id, request.reason)
        except KeyError:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found") from None
        if event is not None:
            await publish(event)
        for related_event in storage.acknowledge_correlated_claude_approvals(
            response.notification,
            device_id=device.id,
            reason=request.reason,
        ):
            await publish(related_event)
        return response.model_copy(
            update={
                "notification": storage.notification_for_device(response.notification, device.id),
            }
        )

    @app.get("/api/v1/events", response_model=EventsResponse)
    def list_events(
        since_event_id: str | None = None,
        limit: int | None = Query(default=None, ge=1, le=500),
        device: DevicePublic = Depends(current_device),
    ) -> EventsResponse:
        if limit is None:
            events = storage.events_after(since_event_id, device)
            return EventsResponse(
                events=events,
                latest_event_id=events[-1].event_id if events else since_event_id,
            )

        events, latest_event_id, cursor_found, has_more = storage.event_window(
            since_event_id,
            limit,
            device,
        )
        return EventsResponse(
            events=events,
            latest_event_id=latest_event_id,
            cursor_found=cursor_found,
            has_more=has_more,
        )

    @app.websocket("/api/v1/ws")
    async def websocket_endpoint(websocket: WebSocket, token: str | None = None) -> None:
        auth_header = websocket.headers.get("authorization")
        header_token = None
        if auth_header and auth_header.lower().startswith("bearer "):
            header_token = auth_header.split(" ", 1)[1].strip()
        access_token = header_token or token or ""
        try:
            device = storage.authenticate(access_token, raise_errors=True)
        except AuthenticationError as error:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=error.code)
            return
        token_hash = sha256_text(access_token)
        authorized = lambda: storage.access_token_is_valid(token_hash)
        await hub.connect(websocket, device.id, authorized)
        try:
            while True:
                error = storage.access_token_error(token_hash)
                if error:
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=error)
                    break
                try:
                    await asyncio.wait_for(websocket.receive_text(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            await hub.disconnect(websocket)

    return app


async def _expire_due_loop(storage: Storage, hub: WebSocketHub) -> None:
    """定期过期到期通知并广播 expire 事件,让实时连接的客户端及时移除。
    后台任务:瞬时错误不应终止循环。
    """
    while True:
        await asyncio.sleep(_EXPIRE_POLL_INTERVAL_SECONDS)
        try:
            storage.enforce_admin_expiry_invariant()
            for event in storage.expire_due_notifications():
                await hub.broadcast(
                    event,
                    storage.should_deliver_event_to_device,
                    storage.event_for_device_id,
                )
        except Exception:  # pragma: no cover
            pass


app = create_app()
