from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.schemas import NotificationStatus, utc_now


def bind(client: TestClient, name: str = "desktop", platform: str = "windows") -> str:
    response = client.post("/api/v1/devices/bind", json={"name": name, "platform": platform})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def bind_tokens(client: TestClient, name: str = "desktop", platform: str = "windows") -> dict:
    response = client.post("/api/v1/devices/bind", json={"name": name, "platform": platform})
    assert response.status_code == 200, response.text
    return response.json()


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_create_list_and_ack_notification(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    tokens = bind_tokens(client, name="WORKSTATION-01", platform="windows")
    token = tokens["access_token"]

    created = client.post(
        "/api/v1/notifications",
        headers=auth(token),
        json={
            "source": "codex",
            "session_id": "s-1",
            "title": "Codex needs confirmation",
            "body": "Allow npm test?",
            "level": "critical",
            "requires_ack": True,
            "metadata": {"cwd": "I:/Projects/session_notify"},
        },
    )
    assert created.status_code == 200, created.text
    notification = created.json()
    assert notification["status"] == "active"
    assert notification["level"] == "critical"
    assert notification["origin_device_id"] == tokens["device"]["id"]
    assert notification["origin_device_name"] == "WORKSTATION-01"
    assert notification["origin_device_platform"] == "windows"

    listed = client.get("/api/v1/notifications", headers=auth(token))
    assert [item["id"] for item in listed.json()] == [notification["id"]]
    assert listed.json()[0]["origin_device_name"] == "WORKSTATION-01"

    acked = client.post(
        f"/api/v1/notifications/{notification['id']}/ack",
        headers=auth(token),
        json={"reason": "user_confirmed"},
    )
    assert acked.status_code == 200, acked.text
    assert acked.json()["already_acknowledged"] is False
    assert acked.json()["notification"]["status"] == "acknowledged"

    acked_again = client.post(
        f"/api/v1/notifications/{notification['id']}/ack",
        headers=auth(token),
        json={"reason": "user_confirmed"},
    )
    assert acked_again.status_code == 200
    assert acked_again.json()["already_acknowledged"] is True

    active = client.get("/api/v1/notifications", headers=auth(token))
    assert active.json() == []


def test_recent_notifications_are_paginated_and_limited_to_requested_days(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)
    now = utc_now()
    created: list[tuple[str, str, int]] = []

    for index, age_days in enumerate((1, 2, 3, 4, 31), start=1):
        response = client.post(
            "/api/v1/notifications",
            headers=auth(token),
            json={
                "source": "codex",
                "session_id": "history",
                "title": f"History {index}",
                "body": f"Created {age_days} days ago",
            },
        )
        assert response.status_code == 200, response.text
        created.append((response.json()["id"], f"History {index}", age_days))

    storage = app.state.storage
    with storage._lock, storage._conn:
        for notification_id, _title, age_days in created:
            created_at = (now - timedelta(days=age_days)).isoformat()
            storage._conn.execute(
                "UPDATE notifications SET created_at = ?, updated_at = ? WHERE id = ?",
                (created_at, created_at, notification_id),
            )

    first = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"days": 7, "limit": 2},
    )
    assert first.status_code == 200, first.text
    first_page = first.json()
    assert [item["title"] for item in first_page["items"]] == ["History 1", "History 2"]
    assert first_page["has_more"] is True
    assert first_page["next_cursor"]
    assert first_page["requested_days"] == 7
    assert first_page["effective_days"] == 7
    assert first_page["total_count"] == 4
    assert first_page["total_pages"] == 2

    second = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"days": 7, "limit": 2, "cursor": first_page["next_cursor"]},
    )
    assert second.status_code == 200, second.text
    second_page = second.json()
    assert [item["title"] for item in second_page["items"]] == ["History 3", "History 4"]
    assert second_page["has_more"] is False
    assert second_page["next_cursor"] is None
    assert second_page["total_count"] == 4
    assert second_page["total_pages"] == 2


def test_notification_history_has_a_server_side_30_day_hard_limit(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)
    now = utc_now()
    notification_ids: dict[str, str] = {}

    for title in ("Within limit", "Outside limit"):
        response = client.post(
            "/api/v1/notifications",
            headers=auth(token),
            json={
                "source": "codex",
                "session_id": "history-limit",
                "title": title,
                "body": title,
            },
        )
        assert response.status_code == 200, response.text
        notification_ids[title] = response.json()["id"]

    storage = app.state.storage
    with storage._lock, storage._conn:
        for title, age_days in (("Within limit", 29), ("Outside limit", 31)):
            created_at = (now - timedelta(days=age_days)).isoformat()
            storage._conn.execute(
                "UPDATE notifications SET created_at = ?, updated_at = ? WHERE id = ?",
                (created_at, created_at, notification_ids[title]),
            )

    recent = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"days": 60, "limit": 100},
    )
    assert recent.status_code == 200, recent.text
    page = recent.json()
    assert page["requested_days"] == 60
    assert page["effective_days"] == 30
    assert [item["title"] for item in page["items"]] == ["Within limit"]
    assert page["total_count"] == 1
    assert page["total_pages"] == 1

    legacy = client.get("/api/v1/notifications", headers=auth(token))
    assert [item["title"] for item in legacy.json()] == ["Within limit"]


def test_recent_notifications_validate_cursor_limit_and_status(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)
    created = client.post(
        "/api/v1/notifications",
        headers=auth(token),
        json={
            "source": "codex",
            "session_id": "history-status",
            "title": "Acknowledged history",
            "body": "Done",
        },
    ).json()
    client.post(
        f"/api/v1/notifications/{created['id']}/ack",
        headers=auth(token),
        json={"reason": "user_confirmed"},
    )

    filtered = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params=[("status", "acknowledged"), ("days", "7"), ("limit", "20")],
    )
    assert filtered.status_code == 200, filtered.text
    assert [item["id"] for item in filtered.json()["items"]] == [created["id"]]

    invalid_cursor = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"cursor": "not-a-valid-cursor"},
    )
    assert invalid_cursor.status_code == 400

    too_large = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"limit": 101},
    )
    assert too_large.status_code == 422

    invalid_level = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"level": "warning"},
    )
    assert invalid_level.status_code == 422


def test_recent_notifications_filter_client_hidden_events_before_counting(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    notifications = [
        {
            "title": "Visible failure",
            "body": "Command failed",
            "metadata": {
                "hook_event_name": "StopFailure",
                "hook_status": "failed",
            },
        },
        {
            "title": "Codex idle",
            "body": "Session event received.",
            "metadata": {
                "hook_event_name": "Notification",
                "hook_status": "idle",
            },
        },
        {
            "title": "Codex needs confirmation",
            "body": "Run command?",
            "metadata": {
                "hook_event_name": "PermissionRequest",
                "notification_type": "approval_requested",
            },
        },
    ]
    for notification in notifications:
        response = client.post(
            "/api/v1/notifications",
            headers=auth(token),
            json={
                "source": "codex",
                "session_id": "history-visibility",
                **notification,
            },
        )
        assert response.status_code == 200, response.text

    normal = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"days": 1, "limit": 20},
    )
    assert normal.status_code == 200, normal.text
    assert [item["title"] for item in normal.json()["items"]] == [
        "Codex needs confirmation",
        "Visible failure",
    ]
    assert normal.json()["total_count"] == 2
    assert normal.json()["total_pages"] == 1

    auto_approval = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={
            "days": 1,
            "limit": 20,
            "suppress_codex_permission_requests": True,
        },
    )
    assert auto_approval.status_code == 200, auto_approval.text
    assert [item["title"] for item in auto_approval.json()["items"]] == ["Visible failure"]
    assert auto_approval.json()["total_count"] == 1
    assert auto_approval.json()["total_pages"] == 1

    unfiltered = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"days": 1, "limit": 2, "visible_only": False},
    )
    assert unfiltered.status_code == 200, unfiltered.text
    assert unfiltered.json()["total_count"] == 3
    assert unfiltered.json()["total_pages"] == 2


def test_recent_notifications_filter_by_machine_agent_tag_level_and_keyword(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    workstation = bind_tokens(client, name="WORKSTATION-01", platform="windows")
    laptop = bind_tokens(client, name="Build-Laptop", platform="windows")

    notifications = [
        (
            workstation["access_token"],
            {
                "source": "codex",
                "session_id": "nightly-build",
                "title": "Build completed",
                "body": "All verification jobs passed",
                "level": "success",
                "metadata": {"tag": "auto nightly"},
            },
        ),
        (
            laptop["access_token"],
            {
                "source": "claude",
                "session_id": "review-session",
                "title": "Review requested",
                "body": "Please inspect the patch",
                "level": "important",
                "metadata": {"tag": "manual_review"},
            },
        ),
        (
            workstation["access_token"],
            {
                "source": "codex",
                "session_id": "literal-tag",
                "title": "Coverage is complete",
                "body": "Reached the target",
                "level": "info",
                "metadata": {"tag": "100%"},
            },
        ),
    ]
    for token, payload in notifications:
        response = client.post(
            "/api/v1/notifications",
            headers=auth(token),
            json=payload,
        )
        assert response.status_code == 200, response.text

    options_response = client.get(
        "/api/v1/notifications/recent",
        headers=auth(workstation["access_token"]),
        params={"days": 1, "limit": 20},
    )
    assert options_response.status_code == 200, options_response.text
    filter_options = options_response.json()["filter_options"]
    assert [item["name"] for item in filter_options["machines"]] == [
        "Build-Laptop",
        "WORKSTATION-01",
    ]
    assert filter_options["agents"] == ["claude", "codex"]
    assert filter_options["tags"] == ["100%", "auto nightly", "manual_review"]
    assert filter_options["truncated"] is False

    renamed = client.patch(
        f"/api/v1/devices/{workstation['device']['id']}",
        headers=auth(workstation["access_token"]),
        json={"name": "Renamed-Workstation"},
    )
    assert renamed.status_code == 200, renamed.text

    def titles(**params):
        response = client.get(
            "/api/v1/notifications/recent",
            headers=auth(workstation["access_token"]),
            params={"days": 1, "limit": 20, **params},
        )
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["total_count"] == len(page["items"])
        return [item["title"] for item in page["items"]]

    assert titles(machine="workstation") == ["Coverage is complete", "Build completed"]
    assert titles(machine="renamed-workstation") == ["Coverage is complete", "Build completed"]
    assert titles(agent="CLAUDE") == ["Review requested"]
    assert titles(level="success") == ["Build completed"]
    assert titles(level="important") == ["Review requested"]
    assert titles(level=["success", "info"]) == ["Coverage is complete", "Build completed"]
    assert titles(tag="AUTO") == ["Build completed"]
    assert titles(q="verification jobs") == ["Build completed"]
    assert titles(machine="build-lap", agent="claude", tag="review") == ["Review requested"]
    assert titles(tag="%") == ["Coverage is complete"]

    filtered_options = client.get(
        "/api/v1/notifications/recent",
        headers=auth(workstation["access_token"]),
        params={"days": 1, "limit": 20, "agent": "claude", "tag": "review"},
    ).json()["filter_options"]
    assert [item["name"] for item in filtered_options["machines"]] == [
        "Build-Laptop",
        "Renamed-Workstation",
    ]
    assert filtered_options["agents"] == ["claude", "codex"]
    assert filtered_options["tags"] == ["100%", "auto nightly", "manual_review"]


def test_recent_notification_filter_options_are_bounded_and_safe(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    for index in range(101):
        tag = f"tag-{index:03d}"
        if index == 0:
            tag = f"\u202e{tag}"
        if index == 1:
            tag = f"{tag}-{'x' * 200}"
        if index == 2:
            tag = 0
        response = client.post(
            "/api/v1/notifications",
            headers=auth(token),
            json={
                "source": "codex",
                "session_id": f"options-{index}",
                "title": f"Option {index}",
                "body": "Option list bound test",
                "metadata": {"tag": tag},
            },
        )
        assert response.status_code == 200, response.text

    response = client.get(
        "/api/v1/notifications/recent",
        headers=auth(token),
        params={"days": 1, "limit": 1},
    )
    assert response.status_code == 200, response.text
    options = response.json()["filter_options"]
    assert len(options["tags"]) == 100
    assert options["truncated"] is True
    assert "tag-000" in options["tags"]
    assert "0" in options["tags"]
    assert all("\u202e" not in tag and len(tag) <= 120 for tag in options["tags"])


def test_remote_clients_see_notification_origin_device(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    desktop = bind_tokens(client, name="Desktop", platform="windows")
    phone = bind_tokens(client, name="Pixel", platform="android")

    created = client.post(
        "/api/v1/notifications",
        headers=auth(desktop["access_token"]),
        json={
            "source": "codex",
            "session_id": "s-origin",
            "title": "Codex needs confirmation",
            "body": "Allow npm test?",
            "level": "critical",
        },
    )
    assert created.status_code == 200, created.text

    listed = client.get("/api/v1/notifications", headers=auth(phone["access_token"]))
    assert listed.status_code == 200, listed.text
    notification = listed.json()[0]
    assert notification["origin_device_id"] == desktop["device"]["id"]
    assert notification["origin_device_name"] == "Desktop"
    assert notification["origin_device_platform"] == "windows"


def test_windows_presence_summary_and_android_realtime_invalidation(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    desktop = bind_tokens(client, name="Desktop", platform="windows")
    phone = bind_tokens(client, name="Pixel", platform="android")

    initial = client.get(
        "/api/v1/devices/presence",
        headers=auth(phone["access_token"]),
    )
    assert initial.status_code == 200, initial.text
    assert initial.json()["any_unlocked_windows"] is False
    assert initial.json()["any_unlocked_unpaused_windows"] is False
    assert initial.json()["registered_windows"] == 1
    assert initial.json()["fresh_windows"] == 0
    assert initial.json()["windows_devices"][0]["effective_session_state"] == "unknown"

    pause_until = utc_now() + timedelta(hours=1)
    with client.websocket_connect(f"/api/v1/ws?token={phone['access_token']}") as websocket:
        unlocked = client.post(
            "/api/v1/devices/me/presence",
            headers=auth(desktop["access_token"]),
            json={
                "session_state": "unlocked",
                "notification_pause_until": pause_until.isoformat(),
                "suppress_codex_permission_requests": True,
            },
        )
        assert unlocked.status_code == 200, unlocked.text
        assert unlocked.json()["any_unlocked_windows"] is True
        assert unlocked.json()["any_unlocked_unpaused_windows"] is False
        assert unlocked.json()["fresh_windows"] == 1
        assert unlocked.json()["windows_devices"][0][
            "suppress_codex_permission_requests"
        ] is True
        event = websocket.receive_json()
        assert event["event_type"] == "device.presence_changed"
        assert event["device_id"] == desktop["device"]["id"]
        assert event["device_session_state"] == "unlocked"
        assert event["any_unlocked_windows"] is True
        assert event["any_unlocked_unpaused_windows"] is False

        devices = client.get(
            "/api/v1/devices",
            headers=auth(phone["access_token"]),
        )
        desktop_state = next(
            item for item in devices.json() if item["id"] == desktop["device"]["id"]
        )
        assert datetime.fromisoformat(desktop_state["notification_pause_until"]) == pause_until

        resumed = client.post(
            "/api/v1/devices/me/presence",
            headers=auth(desktop["access_token"]),
            json={"session_state": "unlocked", "notification_pause_until": None},
        )
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["any_unlocked_windows"] is True
        assert resumed.json()["any_unlocked_unpaused_windows"] is True
        event = websocket.receive_json()
        assert event["device_session_state"] == "unlocked"
        assert event["any_unlocked_unpaused_windows"] is True

        paused_again = client.post(
            "/api/v1/devices/me/presence",
            headers=auth(desktop["access_token"]),
            json={
                "session_state": "unlocked",
                "notification_pause_until": pause_until.isoformat(),
            },
        )
        assert paused_again.status_code == 200, paused_again.text
        assert paused_again.json()["any_unlocked_windows"] is True
        assert paused_again.json()["any_unlocked_unpaused_windows"] is False
        event = websocket.receive_json()
        assert event["device_session_state"] == "unlocked"
        assert event["any_unlocked_unpaused_windows"] is False

        locked = client.post(
            "/api/v1/devices/me/presence",
            headers=auth(desktop["access_token"]),
            json={"session_state": "locked", "notification_pause_until": None},
        )
        assert locked.status_code == 200, locked.text
        assert locked.json()["any_unlocked_windows"] is False
        assert locked.json()["any_unlocked_unpaused_windows"] is False
        event = websocket.receive_json()
        assert event["event_type"] == "device.presence_changed"
        assert event["device_session_state"] == "locked"

        policy_changed = client.post(
            "/api/v1/devices/me/presence",
            headers=auth(desktop["access_token"]),
            json={
                "session_state": "locked",
                "notification_pause_until": None,
                "suppress_codex_permission_requests": True,
            },
        )
        assert policy_changed.status_code == 200, policy_changed.text
        assert policy_changed.json()["windows_devices"][0][
            "suppress_codex_permission_requests"
        ] is True
        event = websocket.receive_json()
        assert event["event_type"] == "device.presence_changed"
        assert event["device_session_state"] == "locked"

        devices = client.get(
            "/api/v1/devices",
            headers=auth(phone["access_token"]),
        )
        desktop_state = next(
            item for item in devices.json() if item["id"] == desktop["device"]["id"]
        )
        assert desktop_state["notification_pause_until"] is None


def test_presence_expires_and_android_cannot_report_windows_state(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    desktop = bind_tokens(client, name="Desktop", platform="windows")
    phone = bind_tokens(client, name="Pixel", platform="android")

    reported = client.post(
        "/api/v1/devices/me/presence",
        headers=auth(desktop["access_token"]),
        json={
            "session_state": "unlocked",
            "suppress_codex_permission_requests": True,
        },
    )
    assert reported.status_code == 200, reported.text

    stale_at = (utc_now() - timedelta(minutes=5)).isoformat()
    storage = app.state.storage
    with storage._lock, storage._conn:
        storage._conn.execute(
            "UPDATE devices SET session_state_updated_at = ? WHERE id = ?",
            (stale_at, desktop["device"]["id"]),
        )

    summary = client.get(
        "/api/v1/devices/presence",
        headers=auth(phone["access_token"]),
    )
    assert summary.status_code == 200, summary.text
    assert summary.json()["any_unlocked_windows"] is False
    assert summary.json()["fresh_windows"] == 0
    assert summary.json()["windows_devices"][0]["reported_session_state"] == "unlocked"
    assert summary.json()["windows_devices"][0]["effective_session_state"] == "unknown"
    assert summary.json()["windows_devices"][0][
        "suppress_codex_permission_requests"
    ] is True

    rejected = client.post(
        "/api/v1/devices/me/presence",
        headers=auth(phone["access_token"]),
        json={"session_state": "unlocked"},
    )
    assert rejected.status_code == 422


def test_event_pull_and_websocket_push(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    with client.websocket_connect(f"/api/v1/ws?token={token}") as websocket:
        response = client.post(
            "/api/v1/notifications",
            headers=auth(token),
            json={
                "source": "claude",
                "session_id": "s-2",
                "title": "Claude completed",
                "body": "Refactor finished",
                "level": "success",
            },
        )
        assert response.status_code == 200, response.text
        pushed = websocket.receive_json()
        assert pushed["schema_version"] == 1
        assert pushed["event_type"] == "notification.created"
        assert pushed["notification"]["title"] == "Claude completed"

    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    assert len(events) == 1
    assert events[0]["event_id"] == pushed["event_id"]

    after = client.get(
        "/api/v1/events",
        headers=auth(token),
        params={"since_event_id": pushed["event_id"]},
    ).json()["events"]
    assert after == []


def test_bounded_event_window_initializes_and_recovers_without_full_history(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    for index in range(3):
        created = client.post(
            "/api/v1/notifications",
            headers=auth(token),
            json={
                "source": "codex",
                "session_id": f"bounded-{index}",
                "title": f"Completion {index}",
                "body": "Ready for review",
                "level": "success",
            },
        )
        assert created.status_code == 200, created.text

    legacy_events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    assert len(legacy_events) == 3

    initialized = client.get(
        "/api/v1/events",
        headers=auth(token),
        params={"limit": 2},
    )
    assert initialized.status_code == 200, initialized.text
    assert initialized.json() == {
        "events": [],
        "latest_event_id": legacy_events[-1]["event_id"],
        "cursor_found": None,
        "has_more": False,
    }

    bounded = client.get(
        "/api/v1/events",
        headers=auth(token),
        params={"since_event_id": legacy_events[0]["event_id"], "limit": 1},
    )
    assert bounded.status_code == 200, bounded.text
    assert [event["event_id"] for event in bounded.json()["events"]] == [
        legacy_events[1]["event_id"]
    ]
    assert bounded.json()["latest_event_id"] == legacy_events[-1]["event_id"]
    assert bounded.json()["cursor_found"] is True
    assert bounded.json()["has_more"] is True

    missing = client.get(
        "/api/v1/events",
        headers=auth(token),
        params={"since_event_id": "pruned-event", "limit": 2},
    )
    assert missing.status_code == 200, missing.text
    assert missing.json() == {
        "events": [],
        "latest_event_id": legacy_events[-1]["event_id"],
        "cursor_found": False,
        "has_more": False,
    }

    assert client.get(
        "/api/v1/events",
        headers=auth(token),
        params={"limit": 501},
    ).status_code == 422


def test_websocket_accepts_authorization_header(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    with client.websocket_connect("/api/v1/ws", headers=auth(token)) as websocket:
        response = client.post(
            "/api/v1/notifications",
            headers=auth(token),
            json={
                "source": "codex",
                "session_id": "s-ws-header",
                "title": "Header auth works",
                "body": "WebSocket accepted Authorization header",
                "level": "info",
            },
        )
        assert response.status_code == 200, response.text
        assert websocket.receive_json()["notification"]["title"] == "Header auth works"


def test_privacy_tag_redacts_body_on_distribution_but_keeps_storage_plaintext(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    origin = bind_tokens(client, name="OriginPC")
    phone = bind_tokens(client, name="Phone", platform="android")
    secret = "Allow publishing the release notes?"

    with client.websocket_connect("/api/v1/ws", headers=auth(origin["access_token"])) as origin_ws:
        with client.websocket_connect("/api/v1/ws", headers=auth(phone["access_token"])) as phone_ws:
            hidden = client.post(
                "/api/v1/notifications",
                headers=auth(origin["access_token"]),
                json={
                    "source": "codex",
                    "session_id": "s-privacy-hide",
                    "title": "Hidden body",
                    "body": secret,
                    "level": "info",
                    "metadata": {"privacyTag": "HIDE"},
                },
            )
            assert hidden.status_code == 200, hidden.text
            assert hidden.json()["body"] == "***"
            assert hidden.json()["metadata"]["privacy_tag"] == "hide"
            assert origin_ws.receive_json()["notification"]["body"] == "***"
            assert phone_ws.receive_json()["notification"]["body"] == "***"

            local = client.post(
                "/api/v1/notifications",
                headers=auth(origin["access_token"]),
                json={
                    "source": "codex",
                    "session_id": "s-privacy-local",
                    "title": "Local body",
                    "body": secret,
                    "level": "info",
                    "metadata": {"privacy_tag": "local"},
                },
            )
            assert local.status_code == 200, local.text
            assert local.json()["body"] == secret
            assert local.json()["metadata"]["privacy_tag"] == "local"
            assert origin_ws.receive_json()["notification"]["body"] == secret
            assert phone_ws.receive_json()["notification"]["body"] == "***"

    stored = [
        item
        for item in app.state.storage.list_notifications([NotificationStatus.active])
        if item.title in {"Hidden body", "Local body"}
    ]
    assert [item.body for item in stored] == [secret, secret]

    origin_list = client.get("/api/v1/notifications", headers=auth(origin["access_token"])).json()
    phone_list = client.get("/api/v1/notifications", headers=auth(phone["access_token"])).json()
    origin_by_title = {item["title"]: item["body"] for item in origin_list}
    phone_by_title = {item["title"]: item["body"] for item in phone_list}
    assert origin_by_title["Hidden body"] == "***"
    assert origin_by_title["Local body"] == secret
    assert phone_by_title["Hidden body"] == "***"
    assert phone_by_title["Local body"] == "***"

    origin_events = {
        event["notification"]["title"]: event["notification"]["body"]
        for event in client.get("/api/v1/events", headers=auth(origin["access_token"])).json()["events"]
        if event.get("notification") and event["notification"]["title"] in {"Hidden body", "Local body"}
    }
    phone_events = {
        event["notification"]["title"]: event["notification"]["body"]
        for event in client.get("/api/v1/events", headers=auth(phone["access_token"])).json()["events"]
        if event.get("notification") and event["notification"]["title"] in {"Hidden body", "Local body"}
    }
    assert origin_events == {"Hidden body": "***", "Local body": secret}
    assert phone_events == {"Hidden body": "***", "Local body": "***"}

    hidden_id = hidden.json()["id"]
    origin_ack = client.post(
        f"/api/v1/notifications/{hidden_id}/ack",
        headers=auth(origin["access_token"]),
        json={"reason": "user_confirmed"},
    )
    assert origin_ack.json()["notification"]["body"] == "***"

    local_id = local.json()["id"]
    phone_ack = client.post(
        f"/api/v1/notifications/{local_id}/ack",
        headers=auth(phone["access_token"]),
        json={"reason": "user_confirmed"},
    )
    assert phone_ack.json()["notification"]["body"] == "***"

    ignored = client.post(
        "/api/v1/notifications",
        headers=auth(origin["access_token"]),
        json={
            "source": "codex",
            "session_id": "s-privacy-ignored",
            "title": "Ignored privacy",
            "body": secret,
            "level": "info",
            "metadata": {"privacy_tag": "secret"},
        },
    )
    assert ignored.status_code == 200, ignored.text
    assert ignored.json()["body"] == secret
    assert "privacy_tag" not in ignored.json()["metadata"]


def test_privacy_tag_keeps_hidden_bodies_out_of_remote_keyword_search(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    origin = bind_tokens(client, name="OriginPC")
    phone = bind_tokens(client, name="Phone", platform="android")
    secret = "unique-privacy-secret-phrase"

    created = client.post(
        "/api/v1/notifications",
        headers=auth(origin["access_token"]),
        json={
            "source": "codex",
            "session_id": "s-privacy-search",
            "title": "Visible title",
            "body": secret,
            "level": "info",
            "metadata": {"privacy_tag": "local"},
        },
    )
    assert created.status_code == 200, created.text

    origin_by_body = client.get(
        "/api/v1/notifications/recent",
        headers=auth(origin["access_token"]),
        params={"days": 1, "q": secret, "visible_only": False},
    )
    phone_by_body = client.get(
        "/api/v1/notifications/recent",
        headers=auth(phone["access_token"]),
        params={"days": 1, "q": secret, "visible_only": False},
    )
    phone_by_title = client.get(
        "/api/v1/notifications/recent",
        headers=auth(phone["access_token"]),
        params={"days": 1, "q": "Visible title", "visible_only": False},
    )
    assert [item["body"] for item in origin_by_body.json()["items"]] == [secret]
    assert phone_by_body.json()["items"] == []
    assert [item["body"] for item in phone_by_title.json()["items"]] == ["***"]

    hidden = client.post(
        "/api/v1/hooks/codex",
        headers=auth(origin["access_token"]),
        json={
            "hook_event_name": "Stop",
            "session_id": "s-privacy-hook",
            "message": secret,
            "metadata": {"privacy_tag": "hide", "cwd": "I:/Projects/session_notify"},
        },
    )
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["body"] == "***"
    assert hidden.json()["metadata"]["privacy_tag"] == "hide"
    origin_hidden_search = client.get(
        "/api/v1/notifications/recent",
        headers=auth(origin["access_token"]),
        params={"days": 1, "q": secret, "visible_only": False},
    )
    assert [item["id"] for item in origin_hidden_search.json()["items"]] == [created.json()["id"]]


def test_refresh_token_rotates_access_token(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    tokens = bind_tokens(client)
    old_access = tokens["access_token"]
    refresh = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert refresh.status_code == 200, refresh.text
    new_access = refresh.json()["access_token"]
    assert new_access != old_access

    old_auth = client.get("/api/v1/notifications", headers=auth(old_access))
    assert old_auth.status_code == 401
    new_auth = client.get("/api/v1/notifications", headers=auth(new_access))
    assert new_auth.status_code == 200

    bad = client.post("/api/v1/auth/refresh", json={"refresh_token": "bad"})
    assert bad.status_code == 401


def test_android_device_bind_can_sync_and_refresh(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    tokens = bind_tokens(client, name="Pixel", platform="android")
    assert tokens["device"]["platform"] == "android"
    assert tokens["device"]["name"] == "Pixel"

    listed = client.get("/api/v1/notifications", headers=auth(tokens["access_token"]))
    assert listed.status_code == 200, listed.text
    assert listed.json() == []

    refresh = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert refresh.status_code == 200, refresh.text
    refreshed = refresh.json()
    assert refreshed["device"]["platform"] == "android"
    assert refreshed["access_token"] != tokens["access_token"]

    refreshed_list = client.get("/api/v1/notifications", headers=auth(refreshed["access_token"]))
    assert refreshed_list.status_code == 200, refreshed_list.text


def test_managed_manual_pause_is_targeted_and_old_reports_cannot_undo_edits(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    admin = bind_tokens(client)
    phone = bind_tokens(client, "Phone", "android")
    admin_auth, phone_auth = auth(admin["access_token"]), auth(phone["access_token"])
    phone_id = phone["device"]["id"]
    path = f"/api/v1/devices/{phone_id}"
    report = "/api/v1/devices/me/manual-pause"
    until = (utc_now() + timedelta(hours=1)).isoformat()
    assert client.patch(path, headers=admin_auth, json={"manual_pause_until": until}).status_code == 422
    assert client.post(report, headers=phone_auth, json={"revision": 0, "until": None}).status_code == 204
    assert client.patch(path, headers=admin_auth, json={"role": "guest"}).status_code == 200
    assert client.patch(f"/api/v1/devices/{admin['device']['id']}", headers=phone_auth,
                        json={"manual_pause_until": None}).status_code == 403
    assert client.patch(path, headers=admin_auth, json={"manual_pause_until": "2099-01-01T10:00"}).status_code == 422
    assert client.patch(path, headers=admin_auth, json={"manual_pause_until": "2000-01-01T00:00Z"}).status_code == 422
    with client.websocket_connect(f"/api/v1/ws?token={phone['access_token']}") as ws:
        paused = client.patch(path, headers=admin_auth, json={"manual_pause_until": until}).json()
        assert paused["pause_revision"] == 1 and paused["reported_pause_revision"] == 0
        assert ws.receive_json()["event_type"] == "device.pause_changed"
    assert client.post(report, headers=phone_auth, json={"revision": 1, "until": until}).status_code == 204
    paused = client.patch(path, headers=admin_auth, json={"name": "Test phone"}).json()
    assert paused["reported_pause_revision"] == 1 and datetime.fromisoformat(paused["manual_pause_until"]) == datetime.fromisoformat(until)
    resumed = client.patch(path, headers=phone_auth, json={"manual_pause_until": None}).json()
    assert resumed["pause_revision"] == 2 and resumed["manual_pause_until"] is None
    assert client.post(report, headers=phone_auth, json={"revision": 1, "until": until}).status_code == 204
    [pending] = client.get("/api/v1/devices", headers=phone_auth).json()
    assert pending["manual_pause_until"] is None and pending["reported_pause_revision"] == 1
    assert client.post(report, headers=phone_auth, json={"revision": 2, "until": None}).status_code == 204
    [done] = client.get("/api/v1/devices", headers=phone_auth).json()
    assert done["pause_revision"] == done["reported_pause_revision"] == 2


def test_device_management_updates_notification_delivery_and_revokes(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    desktop = bind_tokens(client, name="Desktop", platform="windows")
    phone = bind_tokens(client, name="Pixel", platform="android")

    devices = client.get("/api/v1/devices", headers=auth(desktop["access_token"]))
    assert devices.status_code == 200, devices.text
    assert [item["name"] for item in devices.json()] == ["Desktop", "Pixel"]
    assert all(item["notifications_enabled"] is True for item in devices.json())

    renamed = client.patch(
        f"/api/v1/devices/{desktop['device']['id']}",
        headers=auth(desktop["access_token"]),
        json={"name": "Workstation"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Workstation"

    disabled = client.patch(
        f"/api/v1/devices/{phone['device']['id']}",
        headers=auth(desktop["access_token"]),
        json={"notifications_enabled": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["notifications_enabled"] is False

    created = client.post(
        "/api/v1/notifications",
        headers=auth(desktop["access_token"]),
        json={
            "source": "codex",
            "session_id": "s-device-filter",
            "title": "Filtered notification",
            "body": "Disabled devices should not receive this.",
            "level": "info",
        },
    )
    assert created.status_code == 200, created.text

    disabled_list = client.get("/api/v1/notifications", headers=auth(phone["access_token"]))
    assert disabled_list.status_code == 200, disabled_list.text
    assert disabled_list.json() == []

    disabled_events = client.get("/api/v1/events", headers=auth(phone["access_token"]))
    assert disabled_events.status_code == 200, disabled_events.text
    assert disabled_events.json()["events"][0]["event_type"] == "notification.created"
    assert disabled_events.json()["events"][0]["notification"] is None

    enabled = client.patch(
        f"/api/v1/devices/{phone['device']['id']}",
        headers=auth(desktop["access_token"]),
        json={"notifications_enabled": True},
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["notifications_enabled"] is True
    enabled_list = client.get("/api/v1/notifications", headers=auth(phone["access_token"]))
    assert [item["id"] for item in enabled_list.json()] == [created.json()["id"]]

    revoked = client.delete(
        f"/api/v1/devices/{phone['device']['id']}",
        headers=auth(desktop["access_token"]),
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked_at"] is not None

    devices_after_revoke = client.get("/api/v1/devices", headers=auth(desktop["access_token"]))
    assert [item["id"] for item in devices_after_revoke.json()] == [desktop["device"]["id"]]
    assert client.get("/api/v1/notifications", headers=auth(phone["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": phone["refresh_token"]}).status_code == 401


def test_hook_mapping_and_expiry(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    tokens = bind_tokens(client, name="Hook Host", platform="windows")
    token = tokens["access_token"]

    hook = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json={
            "event_type": "approval_requested",
            "prompt": "Run cargo test?",
            "session_id": "s-3",
        },
    )
    assert hook.status_code == 200, hook.text
    assert hook.json()["level"] == "important"
    assert hook.json()["title"] == "codex needs confirmation"
    assert hook.json()["origin_device_id"] == tokens["device"]["id"]
    assert hook.json()["origin_device_name"] == "Hook Host"

    expired = client.post(
        "/api/v1/notifications",
        headers=auth(token),
        json={
            "source": "codex",
            "session_id": "s-4",
            "title": "Old reminder",
            "body": "Expired already",
            "level": "info",
            "expires_at": (utc_now() - timedelta(seconds=1)).isoformat(),
        },
    )
    assert expired.status_code == 200

    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert [item["title"] for item in active] == ["codex needs confirmation"]


def test_hook_allows_explicit_external_title_and_level_overrides(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    overridden = client.post(
        "/api/v1/hooks/backup-cli",
        headers=auth(token),
        json={
            "event_type": "completed",
            "session_id": "nightly-backup",
            "message": "Database and attachments were backed up.",
            "notification_title": "Nightly backup is ready",
            "notification_level": "important",
            "metadata": {"ingest_source": "hook_bridge"},
        },
    )

    assert overridden.status_code == 200, overridden.text
    assert overridden.json()["source"] == "backup-cli"
    assert overridden.json()["title"] == "Nightly backup is ready"
    assert overridden.json()["level"] == "important"
    assert overridden.json()["body"] == "Database and attachments were backed up."

    normal_hook = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json={
            "hook_event_name": "Stop",
            "session_id": "normal-claude-hook",
            "title": "This remains the hook body",
        },
    )
    assert normal_hook.status_code == 200, normal_hook.text
    assert normal_hook.json()["title"] == "claude completed"
    assert normal_hook.json()["level"] == "success"
    assert normal_hook.json()["body"] == "This remains the hook body"


def test_official_hook_event_mapping(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    completed = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json={
            "hook_event_name": "Stop",
            "last_assistant_message": "Refactor finished.",
            "session_id": "s-stop",
            "cwd": "I:/Projects/session_notify",
            "metadata": {"tag": "auto"},
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["level"] == "success"
    assert completed.json()["title"] == "claude completed"
    assert completed.json()["body"] == "Refactor finished."
    assert completed.json()["metadata"]["hook_event_name"] == "Stop"
    assert completed.json()["metadata"]["cwd"] == "I:/Projects/session_notify"
    assert completed.json()["metadata"]["tag"] == "auto"
    assert completed.json()["metadata"]["body_generated"] is False

    generic_completed = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json={
            "hook_event_name": "TaskCompleted",
            "session_id": "s-task-completed",
        },
    )
    assert generic_completed.status_code == 200, generic_completed.text
    # 无内容 TaskCompleted(body_generated、无真实正文)是噪声,服务端创建层 suppress 不创建通知
    assert generic_completed.json() is None

    permission = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json={
            "hook_event_name": "Notification",
            "notification_type": "permission_prompt",
            "message": "Claude needs your permission",
            "session_id": "s-permission",
        },
    )
    assert permission.status_code == 200, permission.text
    assert permission.json()["level"] == "important"
    assert permission.json()["title"] == "claude needs confirmation"


def test_cursor_hook_event_mapping(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    completed = client.post(
        "/api/v1/hooks/cursor",
        headers=auth(token),
        json={
            "event_type": "completed",
            "hook_event_name": "stop",
            "hook_status": "completed",
            "session_id": "cursor-conversation",
            "message": "Refactor finished.",
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["level"] == "success"
    assert completed.json()["title"] == "cursor completed"
    assert completed.json()["body"] == "Refactor finished."
    assert completed.json()["source"] == "cursor"

    question = client.post(
        "/api/v1/hooks/cursor",
        headers=auth(token),
        json={
            "event_type": "approval_requested",
            "hook_event_name": "preToolUse",
            "hook_status": "approval_requested",
            "tool_name": "AskQuestion",
            "prompt": "Which environment?",
            "session_id": "cursor-question",
        },
    )
    assert question.status_code == 200, question.text
    assert question.json()["level"] == "important"
    assert question.json()["title"] == "cursor needs confirmation"
    assert question.json()["body"] == "Which environment?"

    failed = client.post(
        "/api/v1/hooks/cursor",
        headers=auth(token),
        json={
            "event_type": "failed",
            "hook_event_name": "stop",
            "hook_status": "failed",
            "session_id": "cursor-error",
        },
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["level"] == "critical"
    assert failed.json()["title"] == "cursor needs attention"

    question_id = question.json()["id"]
    resolve = client.post(
        "/api/v1/hooks/cursor",
        headers=auth(token),
        json={
            "event_type": "postToolUse",
            "hook_event_name": "postToolUse",
            "hook_status": "postToolUse",
            "tool_name": "AskQuestion",
            "session_id": "cursor-question",
        },
    )
    assert resolve.status_code == 200, resolve.text
    assert resolve.json() is None
    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert question_id not in active_ids
    question_acks = [
        event
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.acknowledged"
        and event["notification_id"] == question_id
    ]
    assert len(question_acks) == 1
    assert question_acks[0]["reason"] == "auto_resolved"

    aborted = client.post(
        "/api/v1/hooks/cursor",
        headers=auth(token),
        json={
            "event_type": "paused",
            "hook_event_name": "stop",
            "hook_status": "paused",
            "session_id": "cursor-aborted",
        },
    )
    assert aborted.status_code == 200, aborted.text
    assert aborted.json() is None


def test_cursor_generation_id_promoted_to_turn_id(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    question = client.post(
        "/api/v1/hooks/cursor",
        headers=auth(token),
        json={
            "event_type": "approval_requested",
            "hook_event_name": "preToolUse",
            "hook_status": "approval_requested",
            "tool_name": "AskQuestion",
            "prompt": "Which environment?",
            "session_id": "cursor-generation",
            "metadata": {"raw": {"generation_id": "cursor-gen-99"}},
        },
    )
    assert question.status_code == 200, question.text
    assert question.json()["metadata"]["turn_id"] == "cursor-gen-99"


def test_devin_hook_event_mapping_and_prompt_id_resolution(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    completed = client.post(
        "/api/v1/hooks/devin",
        headers=auth(token),
        json={
            "event_type": "completed",
            "hook_event_name": "Stop",
            "hook_status": "completed",
            "session_id": "devin-session",
            "last_assistant_message": "Implemented Devin hook support.",
            "metadata": {"raw": {"prompt_id": "devin-prompt-1"}},
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["level"] == "success"
    assert completed.json()["title"] == "devin completed"
    assert completed.json()["body"] == "Implemented Devin hook support."
    assert completed.json()["source"] == "devin"
    assert completed.json()["metadata"]["turn_id"] == "devin-prompt-1"

    compaction = client.post(
        "/api/v1/hooks/devin",
        headers=auth(token),
        json={
            "event_type": "compaction_completed",
            "hook_event_name": "PostCompact",
            "hook_status": "compaction_completed",
            "session_id": "devin-compact",
            "message": "Devin /compact 上下文压缩完成。",
            "turn_id": "devin-compact-turn",
            "metadata": {"raw": {"trigger": "manual"}},
        },
    )
    assert compaction.status_code == 200, compaction.text
    assert compaction.json()["level"] == "success"
    assert compaction.json()["title"] == "devin compaction completed"
    assert compaction.json()["body"] == "Devin /compact 上下文压缩完成。"
    assert compaction.json()["metadata"]["turn_id"] == "devin-compact-turn"

    question = client.post(
        "/api/v1/hooks/devin",
        headers=auth(token),
        json={
            "event_type": "approval_requested",
            "hook_event_name": "PreToolUse",
            "hook_status": "approval_requested",
            "tool_name": "ask_user_question",
            "prompt": "Which environment?",
            "session_id": "devin-question",
            "cwd": "I:/Projects/session_notify",
            "metadata": {"raw": {"prompt_id": "devin-prompt-2"}},
        },
    )
    assert question.status_code == 200, question.text
    assert question.json()["level"] == "important"
    assert question.json()["title"] == "devin needs confirmation"
    assert question.json()["body"] == "Which environment?"
    assert question.json()["metadata"]["turn_id"] == "devin-prompt-2"
    question_id = question.json()["id"]

    resolve = client.post(
        "/api/v1/hooks/devin",
        headers=auth(token),
        json={
            "event_type": "completed",
            "hook_event_name": "PostToolUse",
            "hook_status": "completed",
            "tool_name": "ask_user_question",
            "session_id": "devin-question",
            "cwd": "I:/Projects/session_notify",
            "metadata": {"raw": {"prompt_id": "devin-prompt-2"}},
        },
    )
    assert resolve.status_code == 200, resolve.text
    assert resolve.json() is None
    _assert_auto_resolved(client, token, question_id)

    permission = client.post(
        "/api/v1/hooks/devin",
        headers=auth(token),
        json={
            "event_type": "approval_requested",
            "hook_event_name": "PermissionRequest",
            "hook_status": "approval_requested",
            "tool_name": "exit_plan_mode",
            "prompt": "Ship Devin hook integration.",
            "session_id": "devin-plan",
            "cwd": "I:/Projects/session_notify",
            "metadata": {"raw": {"prompt_id": "devin-prompt-3"}},
        },
    )
    assert permission.status_code == 200, permission.text
    assert permission.json()["title"] == "devin needs confirmation"
    permission_id = permission.json()["id"]

    resolve_plan = client.post(
        "/api/v1/hooks/devin",
        headers=auth(token),
        json={
            "event_type": "completed",
            "hook_event_name": "PostToolUse",
            "hook_status": "completed",
            "tool_name": "exit_plan_mode",
            "session_id": "devin-plan",
            "cwd": "I:/Projects/session_notify",
            "metadata": {"raw": {"prompt_id": "devin-prompt-3"}},
        },
    )
    assert resolve_plan.status_code == 200, resolve_plan.text
    assert resolve_plan.json() is None
    _assert_auto_resolved(client, token, permission_id)


def test_antigravity_hook_event_mapping_and_tool_call_resolution(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    token = bind(client)

    completed = client.post(
        "/api/v1/hooks/antigravity",
        headers=auth(token),
        json={
            "event_type": "completed",
            "hook_event_name": "Stop",
            "hook_status": "completed",
            "session_id": "ag-conv-1",
            "message": "Implemented Antigravity hook support.",
            "cwd": "I:/Projects/session_notify",
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["level"] == "success"
    assert completed.json()["title"] == "antigravity completed"
    assert completed.json()["body"] == "Implemented Antigravity hook support."
    assert completed.json()["source"] == "antigravity"

    paused = client.post(
        "/api/v1/hooks/antigravity",
        headers=auth(token),
        json={
            "event_type": "paused",
            "hook_event_name": "Stop",
            "hook_status": "paused",
            "session_id": "ag-conv-1",
            "cwd": "I:/Projects/session_notify",
            "metadata": {"raw": {"terminationReason": "USER_CANCELED"}},
        },
    )
    assert paused.status_code == 200, paused.text
    assert paused.json() is None

    question = client.post(
        "/api/v1/hooks/antigravity",
        headers=auth(token),
        json={
            "event_type": "approval_requested",
            "hook_event_name": "PreToolUse",
            "hook_status": "approval_requested",
            "prompt": "Proceed with deployment?",
            "session_id": "ag-conv-2",
            "cwd": "I:/Projects/session_notify",
            "metadata": {
                "raw": {
                    "conversationId": "ag-conv-2",
                    "toolCall": {"id": "toolu_ag_42", "name": "ask_question", "args": {}},
                }
            },
        },
    )
    assert question.status_code == 200, question.text
    assert question.json()["level"] == "important"
    assert question.json()["title"] == "antigravity needs confirmation"
    assert question.json()["body"] == "Proceed with deployment?"
    assert question.json()["metadata"]["turn_id"] == "toolu_ag_42"
    assert question.json()["metadata"]["tool_name"] == "ask_question"
    question_id = question.json()["id"]

    resolve = client.post(
        "/api/v1/hooks/antigravity",
        headers=auth(token),
        json={
            "event_type": "PostToolUse",
            "hook_event_name": "PostToolUse",
            "hook_status": "PostToolUse",
            "session_id": "ag-conv-2",
            "cwd": "I:/Projects/session_notify",
            "metadata": {
                "raw": {
                    "conversationId": "ag-conv-2",
                    "toolCall": {"id": "toolu_ag_42", "name": "ask_question", "args": {}},
                }
            },
        },
    )
    assert resolve.status_code == 200, resolve.text
    assert resolve.json() is None
    _assert_auto_resolved(client, token, question_id)


def test_requires_authorization(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    response = client.get("/api/v1/notifications")
    assert response.status_code == 401


def _hook_payload(
    event_name,
    session_id,
    command,
    *,
    event_type=None,
    cwd="I:/Projects/x",
    tool_name="Bash",
    turn_id=None,
):
    if event_name == "PermissionRequest":
        event_type = event_type or "approval_requested"
    else:
        event_type = event_type or "completed"
    raw = {"command": command, "cwd": cwd, "tool_name": tool_name}
    payload = {
        "hook_event_name": event_name,
        "event_type": event_type,
        "hook_status": event_type,
        "session_id": session_id,
        "cwd": cwd,
        "tool_name": tool_name,
        "metadata": {"raw": raw},
    }
    if turn_id is not None:
        payload["turn_id"] = turn_id
        raw["turn_id"] = turn_id
    return payload


def _claude_interactive_payload(
    event_name: str,
    session_id: str,
    *,
    transcript_path: str,
) -> dict:
    base = {
        "hook_event_name": event_name,
        "event_type": "approval_requested",
        "hook_status": "approval_requested",
        "session_id": session_id,
        "cwd": "R:\\",
        "transcript_path": transcript_path,
    }
    if event_name == "PermissionRequest":
        base.update({
            "prompt": "在 JavaScript 中，`typeof null` 的返回结果是什么？",
            "tool_name": "AskUserQuestion",
            "tool_input": {
                "questions": [{
                    "question": "在 JavaScript 中，`typeof null` 的返回结果是什么？",
                }],
            },
        })
    else:
        base.update({
            "notification_type": "permission_prompt",
            "message": "Claude needs your permission",
        })
    return base


def _claude_plan_payload(
    event_name: str,
    session_id: str,
    *,
    transcript_path: str,
) -> dict:
    base = {
        "hook_event_name": event_name,
        "event_type": "approval_requested",
        "hook_status": "approval_requested",
        "session_id": session_id,
        "cwd": "R:\\",
        "transcript_path": transcript_path,
    }
    if event_name == "PermissionRequest":
        base.update({
            "permission_mode": "plan",
            "tool_name": "ExitPlanMode",
            "metadata": {
                "raw": {
                    "hook_event_name": "PermissionRequest",
                    "permission_mode": "plan",
                    "tool_name": "ExitPlanMode",
                    "tool_input": {"plan": "# Network test plan"},
                },
            },
        })
    else:
        base.update({
            "notification_type": "permission_prompt",
            "message": "Claude Code needs your approval for the plan",
            "metadata": {
                "raw": {
                    "hook_event_name": "Notification",
                    "notification_type": "permission_prompt",
                    "message": "Claude Code needs your approval for the plan",
                },
            },
        })
    return base


def test_claude_interactive_permission_transports_share_one_notification(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    session_id = "s-interactive"
    transcript = "C:/Users/tester/.claude/projects/R--/s-interactive.jsonl"

    detailed = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "PermissionRequest",
            session_id,
            transcript_path=transcript,
        ),
    )
    generic = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "Notification",
            session_id,
            transcript_path=transcript,
        ),
    )

    assert detailed.status_code == 200, detailed.text
    assert generic.status_code == 200, generic.text
    assert generic.json()["id"] == detailed.json()["id"]
    assert generic.json()["body"] == detailed.json()["body"]
    assert generic.json()["metadata"]["hook_event_name"] == "PermissionRequest"
    assert generic.json()["metadata"]["event_family"] == "claude_permission_prompt"
    assert generic.json()["metadata"]["correlated_hook_events"] == [
        "permission_prompt",
        "permission_request",
    ]

    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert [item["id"] for item in active] == [detailed.json()["id"]]
    created_events = [
        event
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.created"
        and event["notification"]["session_id"] == session_id
    ]
    assert len(created_events) == 1


def test_claude_plan_permission_remains_the_canonical_transport(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    session_id = "s-plan-confirmation"
    transcript = "C:/Users/tester/.claude/projects/R--/s-plan-confirmation.jsonl"

    permission = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_plan_payload(
            "PermissionRequest",
            session_id,
            transcript_path=transcript,
        ),
    )
    generic = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_plan_payload(
            "Notification",
            session_id,
            transcript_path=transcript,
        ),
    )

    assert permission.status_code == 200, permission.text
    assert generic.status_code == 200, generic.text
    assert permission.json()["body"] == "Session event received."
    assert generic.json()["id"] == permission.json()["id"]
    assert generic.json()["body"] == permission.json()["body"]
    assert generic.json()["metadata"]["hook_event_name"] == "PermissionRequest"
    assert generic.json()["metadata"]["tool_name"] == "ExitPlanMode"
    assert generic.json()["metadata"]["raw"]["tool_input"]["plan"] == "# Network test plan"

    created_events = [
        event
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.created"
        and event["notification"]["session_id"] == session_id
    ]
    assert len(created_events) == 1


@pytest.mark.parametrize(
    "tool_name,tool_input",
    [
        ("Read", {"file_path": "C:/Users/tester/.claude/settings.json"}),
        ("Edit", {"file_path": "C:/Users/tester/.claude/settings.json", "old_string": "a", "new_string": "b"}),
        ("Grep", {"path": "C:/Users/tester/.claude", "pattern": "hooks"}),
    ],
)
@pytest.mark.parametrize(
    "event_order",
    [
        ("PermissionRequest", "Notification", "PostToolUse"),
        ("Notification", "PermissionRequest", "PostToolUse"),
        ("PermissionRequest", "PostToolUse", "Notification"),
    ],
)
def test_claude_tool_permission_auto_resolves_with_generic_prompt(
    tmp_path, tool_name, tool_input, event_order,
):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    base = {
        "session_id": "s-file-permission",
        "cwd": "R:/",
        "transcript_path": "C:/Users/tester/.claude/projects/R--/s-file-permission.jsonl",
    }
    notification_id = None
    for event_name in event_order:
        raw = {**base, "hook_event_name": event_name}
        if event_name == "Notification":
            raw.update(notification_type="permission_prompt", message="Claude needs your permission")
        else:
            raw.update(tool_name=tool_name, tool_input=tool_input)
        if event_name == "PostToolUse":
            raw["tool_use_id"] = "toolu-file-permission"
        response = client.post(
            "/api/v1/hooks/claude",
            headers=auth(token),
            json={
                **raw,
                "event_type": "completed" if event_name == "PostToolUse" else "approval_requested",
                "metadata": {"raw": raw},
            },
        )
        assert response.status_code == 200, response.text
        if event_name == "PostToolUse":
            assert response.json() is None
        else:
            notification = response.json()
            notification_id = notification_id or notification["id"]
            assert notification["id"] == notification_id

    assert client.get("/api/v1/notifications", headers=auth(token)).json() == []
    recent = client.get("/api/v1/notifications/recent", headers=auth(token)).json()["items"]
    stored = next(item for item in recent if item["id"] == notification_id)
    assert stored["status"] == "acknowledged"
    assert stored["metadata"]["hook_event_name"] == "PermissionRequest"
    assert stored["metadata"]["raw"]["tool_input"] == tool_input
    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    resolved = [
        event for event in events
        if event["event_type"] == "notification.acknowledged"
        and event["notification_id"] == notification_id
    ]
    assert len(resolved) == 1
    assert resolved[0]["reason"] == "auto_resolved"


@pytest.mark.parametrize("merged", [True, False])
@pytest.mark.parametrize("turn_matches", [True, False])
def test_claude_legacy_generic_tool_prompt_only_resolves_with_merge_evidence(
    tmp_path, merged, turn_matches,
):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    metadata = {
        "hook_event_name": "Notification",
        "notification_type": "permission_prompt",
        "tool_name": "Read",
        "cwd": "R:/",
        "turn_id": "turn-file",
    }
    if merged:
        metadata.update(
            event_family="claude_permission_prompt",
            correlated_hook_events=["permission_prompt", "permission_request"],
        )
    created = client.post(
        "/api/v1/notifications",
        headers=auth(token),
        json={
            "source": "claude",
            "session_id": "s-legacy-file",
            "title": "claude needs confirmation",
            "body": "Claude needs your permission",
            "level": "important",
            "metadata": metadata,
        },
    )
    assert created.status_code == 200, created.text
    post = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_hook_payload(
            "PostToolUse", "s-legacy-file", None,
            cwd="R:/", tool_name="Read",
            turn_id="turn-file" if turn_matches else "another-turn",
        ),
    )
    assert post.status_code == 200, post.text
    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert [item["id"] for item in active] == (
        [] if merged and turn_matches else [created.json()["id"]]
    )


def test_claude_interactive_detail_upserts_an_earlier_generic_prompt(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    session_id = "s-interactive-reverse"
    transcript = "C:/Users/tester/.claude/projects/R--/s-interactive-reverse.jsonl"

    generic = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "Notification",
            session_id,
            transcript_path=transcript,
        ),
    )
    detailed = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "PermissionRequest",
            session_id,
            transcript_path=transcript,
        ),
    )

    assert detailed.json()["id"] == generic.json()["id"]
    assert detailed.json()["body"] == "在 JavaScript 中，`typeof null` 的返回结果是什么？"
    created_events = [
        event
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.created"
        and event["notification"]["session_id"] == session_id
    ]
    assert len(created_events) == 2
    assert created_events[-1]["notification"]["id"] == generic.json()["id"]
    assert created_events[-1]["notification"]["body"] == detailed.json()["body"]


def test_acknowledged_claude_prompt_is_not_reopened_by_later_transport(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    session_id = "s-interactive-ack-race"
    transcript = "C:/Users/tester/.claude/projects/R--/s-interactive-ack-race.jsonl"

    detailed = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "PermissionRequest",
            session_id,
            transcript_path=transcript,
        ),
    ).json()
    acknowledged = client.post(
        f"/api/v1/notifications/{detailed['id']}/ack",
        headers=auth(token),
        json={"reason": "user_confirmed"},
    )
    assert acknowledged.status_code == 200, acknowledged.text

    late_generic = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "Notification",
            session_id,
            transcript_path=transcript,
        ),
    )
    assert late_generic.status_code == 200, late_generic.text
    assert late_generic.json()["id"] == detailed["id"]
    assert late_generic.json()["status"] == "acknowledged"
    assert late_generic.json()["updated_at"] == acknowledged.json()["notification"]["updated_at"]
    assert client.get("/api/v1/notifications", headers=auth(token)).json() == []


def test_claude_generic_prompt_correlates_to_the_nearest_question(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    session_id = "s-sequential-questions"
    transcript = "C:/Users/tester/.claude/projects/R--/s-sequential-questions.jsonl"

    first = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "PermissionRequest",
            session_id,
            transcript_path=transcript,
        ),
    ).json()
    client.post(
        f"/api/v1/notifications/{first['id']}/ack",
        headers=auth(token),
        json={"reason": "user_confirmed"},
    )
    second = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "PermissionRequest",
            session_id,
            transcript_path=transcript,
        ),
    ).json()
    generic = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_claude_interactive_payload(
            "Notification",
            session_id,
            transcript_path=transcript,
        ),
    ).json()

    assert first["id"] != second["id"]
    assert generic["id"] == second["id"]
    assert generic["id"] != first["id"]
    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert active_ids == {second["id"]}


def test_acknowledging_one_legacy_claude_transport_acknowledges_its_sibling(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    common = {
        "source": "claude",
        "session_id": "s-legacy-double",
        "title": "claude needs confirmation",
        "level": "critical",
        "metadata": {
            "cwd": "R:\\",
            "transcript_path": "C:/Users/tester/.claude/projects/R--/s-legacy-double.jsonl",
        },
    }
    detailed_payload = {
        **common,
        "body": "Choose a JavaScript answer",
        "metadata": {
            **common["metadata"],
            "hook_event_name": "PermissionRequest",
            "tool_name": "AskUserQuestion",
        },
    }
    generic_payload = {
        **common,
        "body": "Claude needs your permission",
        "metadata": {
            **common["metadata"],
            "hook_event_name": "Notification",
            "notification_type": "permission_prompt",
        },
    }
    detailed = client.post(
        "/api/v1/notifications",
        headers=auth(token),
        json=detailed_payload,
    ).json()
    generic = client.post(
        "/api/v1/notifications",
        headers=auth(token),
        json=generic_payload,
    ).json()
    assert detailed["id"] != generic["id"]

    response = client.post(
        f"/api/v1/notifications/{generic['id']}/ack",
        headers=auth(token),
        json={"reason": "user_confirmed"},
    )
    assert response.status_code == 200, response.text
    assert client.get("/api/v1/notifications", headers=auth(token)).json() == []
    acknowledged_ids = {
        event["notification_id"]
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.acknowledged"
    }
    assert {detailed["id"], generic["id"]} <= acknowledged_ids


def _codex_terminal_failure_payload(
    *,
    session_id: str,
    turn_id: str,
    ingest_source: str,
):
    is_app_server = ingest_source == "app_server"
    return {
        "event_type": "terminal_failure" if is_app_server else "failed",
        "hook_event_name": "turn/completed" if is_app_server else "Stop",
        "hook_status": "failed",
        "session_id": session_id,
        "turn_id": turn_id,
        "message": "stream disconnected before completion",
        "metadata": {
            "ingest_source": ingest_source,
            **({"delivery_id": uuid4().hex} if not is_app_server else {}),
            "event_correlation": "remote_correlated" if is_app_server else "hook_only",
            "app_server_port": 4500 if is_app_server else None,
        },
    }


def test_codex_terminal_failure_is_deduplicated_across_app_server_and_hook(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    app_server = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_codex_terminal_failure_payload(
            session_id="thread-dedupe",
            turn_id="turn-dedupe",
            ingest_source="app_server",
        ),
    )
    hook = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_codex_terminal_failure_payload(
            session_id="thread-dedupe",
            turn_id="turn-dedupe",
            ingest_source="hook_bridge",
        ),
    )

    assert app_server.status_code == 200, app_server.text
    assert hook.status_code == 200, hook.text
    assert app_server.json()["level"] == "critical"
    assert hook.json()["level"] == "critical"
    assert hook.json()["id"] == app_server.json()["id"]
    assert hook.json()["metadata"]["ingest_sources"] == ["app_server", "hook_bridge"]
    assert hook.json()["metadata"]["event_correlation"] == "remote_correlated"

    created = [
        event
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.created"
    ]
    assert len(created) == 1


def test_codex_terminal_failure_dedupe_survives_server_restart(tmp_path):
    db_path = tmp_path / "server.db"
    first_client = TestClient(create_app(db_path))
    token = bind(first_client)
    first = first_client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_codex_terminal_failure_payload(
            session_id="thread-restart",
            turn_id="turn-restart",
            ingest_source="hook_bridge",
        ),
    )
    assert first.status_code == 200, first.text

    second_client = TestClient(create_app(db_path))
    duplicate = second_client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_codex_terminal_failure_payload(
            session_id="thread-restart",
            turn_id="turn-restart",
            ingest_source="app_server",
        ),
    )
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["id"] == first.json()["id"]
    assert duplicate.json()["metadata"]["ingest_sources"] == ["app_server", "hook_bridge"]


@pytest.mark.parametrize("first_source", ["hook_bridge", "app_server"])
def test_terminal_failure_delivery_ids_preserve_ack_and_distinguish_turns(tmp_path, first_source):
    db = tmp_path / "server.db"
    with TestClient(create_app(db)) as client:
        headers = auth(bind(client))
        def failure(transport, turn="turn-1"):
            return _codex_terminal_failure_payload(
                session_id="terminal", turn_id=turn, ingest_source=transport,
            )
        first = client.post("/api/v1/hooks/codex", headers=headers, json=failure(first_source)).json()
        client.post(f"/api/v1/notifications/{first['id']}/ack", headers=headers, json={})
    with TestClient(create_app(db)) as client:
        for transport in ("hook_bridge", "app_server", "hook_bridge"):
            replay = client.post("/api/v1/hooks/codex", headers=headers, json=failure(transport))
            assert replay.status_code == 200, replay.text
            assert replay.json()["id"] == first["id"]
            assert replay.json()["status"] == "acknowledged"
        next_turn = client.post("/api/v1/hooks/codex", headers=headers, json=failure("hook_bridge", "turn-2"))
        assert next_turn.json()["id"] != first["id"]
        assert next_turn.json()["status"] == "active"
        created = [event for event in client.get("/api/v1/events", headers=headers).json()["events"]
                   if event["event_type"] == "notification.created"]
        assert len(created) == 2


def test_hook_delivery_id_makes_replayed_claude_failure_idempotent(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    payload = {
        "hook_event_name": "StopFailure",
        "event_type": "failed",
        "hook_status": "failed",
        "session_id": "claude-offline",
        "message": "API Error: connection failed",
        "metadata": {
            "ingest_source": "hook_bridge",
            "delivery_id": "offline-delivery-1",
            "delivery_guarantee": "durable_outbox",
        },
    }

    first = client.post("/api/v1/hooks/claude", headers=auth(token), json=payload)
    replay = client.post("/api/v1/hooks/claude", headers=auth(token), json=payload)

    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    assert first.json()["level"] == "critical"
    assert replay.json()["id"] == first.json()["id"]
    created = [
        event
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.created"
    ]
    assert len(created) == 1


def test_hook_delivery_id_makes_replayed_normal_update_idempotent(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    payload = {
        "event_type": "completed",
        "session_id": "external-offline",
        "message": "Backup completed",
        "notification_title": "Backup is ready",
        "notification_level": "success",
        "metadata": {
            "ingest_source": "hook_bridge",
            "delivery_id": "offline-normal-delivery-1",
            "delivery_guarantee": "retry_on_failure_outbox",
        },
    }

    first = client.post("/api/v1/hooks/backup-cli", headers=auth(token), json=payload)
    replay = client.post("/api/v1/hooks/backup-cli", headers=auth(token), json=payload)

    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first.json()["id"]
    assert replay.json()["title"] == "Backup is ready"
    created = [
        event
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.created"
    ]
    assert len(created) == 1


def test_posttooluse_resolves_matching_permission_request(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    permission_payload = _hook_payload(
        "PermissionRequest", "s-perm", "npm test", turn_id="turn-perm"
    )
    # 旧 Bridge 只在 metadata.raw 中保留 turn_id；服务端仍应提升并参与匹配。
    permission_payload.pop("turn_id")
    perm = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=permission_payload)
    assert perm.status_code == 200, perm.text
    assert perm.json()["title"] == "claude needs confirmation"
    assert perm.json()["metadata"]["turn_id"] == "turn-perm"
    perm_id = perm.json()["id"]

    post_payload = _hook_payload(
        "PostToolUse", "s-perm", "npm test", turn_id="turn-perm"
    )
    post_payload.pop("turn_id")
    post = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=post_payload)
    assert post.status_code == 200, post.text

    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert perm_id not in [item["id"] for item in active]
    assert "claude needs confirmation" not in [item["title"] for item in active]
    # PostToolUse 是传输信号(用于 resolve 权限),服务端创建层 suppress:自身不创建通知,
    # 故 active 为空(perm 已被 resolve,PostToolUse 未创建)。
    assert active == []
    assert post.json() is None

    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    ack_events = [e for e in events if e["event_type"] == "notification.acknowledged"]
    assert len(ack_events) == 1
    assert ack_events[0]["notification_id"] == perm_id
    assert ack_events[0]["reason"] == "auto_resolved"


def _interactive_question_payload(
    event_name,
    session_id,
    *,
    tool_name,
    prompt="Which environment?",
    cwd="I:/Projects/x",
    event_type=None,
):
    if event_name.lower() == "posttooluse":
        event_type = event_type or "completed"
        hook_status = event_type
    else:
        event_type = event_type or "approval_requested"
        hook_status = "approval_requested"
    payload = {
        "hook_event_name": event_name,
        "event_type": event_type,
        "hook_status": hook_status,
        "session_id": session_id,
        "cwd": cwd,
        "tool_name": tool_name,
    }
    if prompt is not None and event_name.lower() != "posttooluse":
        payload["prompt"] = prompt
    return payload


def _assert_auto_resolved(client, token, notification_id):
    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert notification_id not in active_ids
    ack_events = [
        event
        for event in client.get("/api/v1/events", headers=auth(token)).json()["events"]
        if event["event_type"] == "notification.acknowledged"
        and event["notification_id"] == notification_id
    ]
    assert len(ack_events) == 1
    assert ack_events[0]["reason"] == "auto_resolved"


def test_interactive_confirmation_title_and_event_rules():
    from app.hook_policy import is_interactive_confirmation_notification as interactive

    assert interactive("Claude NEEDS CONFIRMATION", {"hook_event_name": "Notification"})
    assert interactive("Orca Needs Input", {"hookEventName": "PERMISSIONREQUEST"})
    assert interactive("Orca Needs Approval", hook_event_name="preToolUse")
    assert interactive("orca needs input", {"hook_event_name": 13, "hookEventName": " PreToolUse "},
                       hook_event_name="  ")
    assert not interactive("orca needs approval", ["PreToolUse"])
    assert not interactive("orca needs input", {"hook_event_name": "PreToolUse"}, hook_event_name="Stop")
    assert not interactive("orca needs approval")
    assert not interactive(None, {"hook_event_name": "PermissionRequest"})
    assert not interactive("ordinary update", {"hook_event_name": "PreToolUse"})


_ORCA_QUESTION = {
    "hook_event_name": "PreToolUse", "event_type": "input_requested",
    "notification_title": "orca needs input", "tool_name": "orca_question",
}
_ORCA_APPROVAL = {
    "hook_event_name": "PermissionRequest", "event_type": "approval_requested",
    "notification_title": "orca needs approval", "tool_name": "orca_approval",
}
_ORCA_BRIDGE_QUESTION = {**_ORCA_QUESTION, "event_type": "approval_requested"}


@pytest.fixture
def orca_hooks(tmp_path):
    with TestClient(create_app(tmp_path / "server.db")) as client:
        token = bind(client)

        def send(**fields):
            payload = {"session_id": "orca-session", "cwd": "I:/Projects/x", "turn_id": "t1", **fields}
            response = client.post("/api/v1/hooks/orca", headers=auth(token), json=payload)
            assert response.status_code == 200, response.text
            return response.json()

        yield client, token, send


@pytest.mark.parametrize("prompt", [_ORCA_QUESTION, _ORCA_APPROVAL, _ORCA_BRIDGE_QUESTION])
def test_orca_interactive_hook_expires_in_30_minutes_and_broadcasts_resolution(orca_hooks, prompt):
    client, token, send = orca_hooks
    before = utc_now()
    notification = send(**prompt)
    assert notification["title"] == prompt["notification_title"]
    assert notification["status"] == "active"
    expires = datetime.fromisoformat(notification["expires_at"])
    assert before <= expires - timedelta(minutes=30) <= utc_now()

    with client.websocket_connect("/api/v1/ws", headers=auth(token)) as ws:
        assert send(hook_event_name="PostToolUse", tool_name=prompt["tool_name"]) is None
        _assert_auto_resolved(client, token, notification["id"])
        event = ws.receive_json()
        assert event["event_type"] == "notification.acknowledged"
        assert event["notification_id"] == notification["id"]
        assert event["reason"] == "auto_resolved"


@pytest.mark.parametrize("explicit, nested, ttl", [
    (" Notification ", "PreToolUse", timedelta(hours=24)),
    (" PreToolUse ", "Notification", timedelta(minutes=30)),
])
def test_orca_explicit_event_wins_for_ttl_resolution_and_stop(orca_hooks, explicit, nested, ttl):
    client, token, send = orca_hooks
    payload = {
        **_ORCA_BRIDGE_QUESTION, "hook_event_name": explicit,
        "metadata": {"hook_event_name": nested, "hookEventName": nested},
    }
    before = utc_now()
    first = send(**payload)
    assert first["metadata"]["hook_event_name"] == explicit.strip()
    assert before <= datetime.fromisoformat(first["expires_at"]) - ttl <= utc_now()
    assert send(hook_event_name=" PostToolUse ", metadata={"hook_event_name": "Notification"},
                tool_name="orca_question") is None
    second = send(**payload, turn_id="t2")
    assert send(hook_event_name=" Stop ", metadata={"hookEventName": "PreToolUse"}) is None
    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    if explicit.strip() == "Notification":
        assert {item["id"] for item in active} == {first["id"], second["id"]}
    else:
        assert active == []
        _assert_auto_resolved(client, token, first["id"])


@pytest.mark.parametrize("fields, expected", [
    ({"hook_event_name": " PermissionRequest "}, "PermissionRequest"),
    ({"metadata": {"hook_event_name": " PreToolUse ", "hookEventName": "Notification"}}, "PreToolUse"),
    ({"metadata": {"hook_event_name": "  ", "hookEventName": " PermissionRequest "},
      "hookEventName": "Notification"}, "PermissionRequest"),
    ({"hookEventName": " PreToolUse "}, "PreToolUse"),
])
def test_orca_canonical_event_fallback_and_nested_posttooluse(orca_hooks, fields, expected):
    client, token, send = orca_hooks
    before = utc_now()
    prompt = send(**{**_ORCA_BRIDGE_QUESTION, "hook_event_name": "   ", **fields})
    assert prompt["metadata"]["hook_event_name"] == expected
    assert before <= datetime.fromisoformat(prompt["expires_at"]) - timedelta(minutes=30) <= utc_now()
    assert send(metadata={"hookEventName": " PostToolUse "}, tool_name="orca_question") is None
    _assert_auto_resolved(client, token, prompt["id"])


@pytest.mark.parametrize("prompt", [_ORCA_BRIDGE_QUESTION, _ORCA_APPROVAL])
def test_orca_early_resolution_retains_prompt_identity_without_delivery_id(orca_hooks, prompt):
    client, token, send = orca_hooks
    for _ in range(2):
        assert send(hook_event_name="PostToolUse", tool_name=prompt["tool_name"].upper(),
                    cwd=" i:/projects/X ", session_id=" ORCA-SESSION ", turn_id=" t1 ") is None
    assert send(**prompt) is None
    assert client.get("/api/v1/notifications", headers=auth(token)).json() == []
    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    assert not any(event["event_type"] == "notification.created" for event in events)
    assert send(**prompt, turn_id="t2")["status"] == "active"
    assert send(**prompt) is None


def _send_hook(client, token, source, **payload):
    response = client.post(f"/api/v1/hooks/{source}", headers=auth(token), json=payload)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("prompt", [_ORCA_BRIDGE_QUESTION, _ORCA_APPROVAL])
def test_orca_suppressed_creation_retries_across_restart(tmp_path, prompt):
    from unittest.mock import AsyncMock

    path = tmp_path / "server.db"
    identity = {"session_id": "s", "turn_id": "t1", "cwd": "I:/Projects/x", "tool_name": prompt["tool_name"]}
    request = {**identity, **prompt}
    with TestClient(create_app(path)) as client:
        token = bind(client)
        client.app.state.hub.broadcast = AsyncMock()
        assert _send_hook(client, token, "orca", **identity, hook_event_name="PostToolUse",
                          metadata={"delivery_id": "close1"}) is None
        for _ in range(2):
            assert _send_hook(client, token, "orca", **request, metadata={"delivery_id": "d1"}) is None
        client.app.state.hub.broadcast.assert_not_called()

    with TestClient(create_app(path)) as client:
        client.app.state.hub.broadcast = AsyncMock()
        for delivery_id in ("d1", "d2"):
            assert _send_hook(client, token, "orca", **request, metadata={"delivery_id": delivery_id}) is None
        storage = client.app.state.storage
        assert storage._conn.execute("SELECT COUNT(*) FROM early_hook_resolutions").fetchone()[0] == 1
        rows = storage._conn.execute("SELECT delivery_id, kind FROM hook_control_deliveries")
        assert dict(rows) == {"close1": "applied_resolution", "d1": "suppressed_creation", "d2": "suppressed_creation"}
        # The delivery receipt must independently cover a lost response after prompt-key eviction.
        with storage._lock, storage._conn:
            storage._conn.execute("DELETE FROM early_hook_resolutions")
        assert _send_hook(client, token, "orca", **request, metadata={"delivery_id": "d1"}) is None
        assert _send_hook(client, token, "orca", **identity, hook_event_name="PostToolUse",
                          metadata={"delivery_id": "close1"}) is None
        assert storage._conn.execute("SELECT COUNT(*) FROM early_hook_resolutions").fetchone()[0] == 0
        assert storage._conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0
        client.app.state.hub.broadcast.assert_not_called()
        new = _send_hook(client, token, "orca", **{**request, "turn_id": "t2"}, metadata={"delivery_id": "d3"})
        assert new["status"] == "active"
        client.app.state.hub.broadcast.assert_awaited_once()


@pytest.mark.parametrize("source, event, tool", [
    ("codex", "PermissionRequest", "Bash"),
    ("claude", "PermissionRequest", "Bash"),
    ("codex", "PreToolUse", "request_user_input"),
    ("orca", "PreToolUse", "orca_question"),
])
def test_duplicate_posttooluse_does_not_close_next_prompt_or_create_tombstone(tmp_path, source, event, tool):
    path = tmp_path / "server.db"
    identity = {"session_id": "s", "turn_id": "t", "tool_name": tool, "cwd": "I:/x", "command": "run"}
    opening = {**identity, "event_type": "approval_requested", "hook_event_name": event}
    if source == "orca":
        opening["notification_title"] = "orca needs input"
    closing = {**identity, "hook_event_name": "PostToolUse", "metadata": {"delivery_id": "close1"}}
    with TestClient(create_app(path)) as client:
        token = bind(client)
        first = _send_hook(client, token, source, **opening, metadata={"delivery_id": "open1"})
        for _ in range(2):
            assert _send_hook(client, token, source, **closing) is None
        _assert_auto_resolved(client, token, first["id"])
        assert client.app.state.storage._conn.execute("SELECT COUNT(*) FROM early_hook_resolutions").fetchone()[0] == 0

    with TestClient(create_app(path)) as client:
        second = _send_hook(client, token, source, **opening, metadata={"delivery_id": "open2"})
        assert second["status"] == "active" and second["id"] != first["id"]
        assert _send_hook(client, token, source, **closing) is None
        active = client.get("/api/v1/notifications", headers=auth(token)).json()
        assert [row["id"] for row in active] == [second["id"]]
        events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
        assert [e["notification_id"] for e in events if e["event_type"] == "notification.acknowledged"] == [first["id"]]


@pytest.mark.parametrize("source", ["codex", "claude", "orca"])
def test_ambiguous_posttooluse_replay_cannot_close_later_approval(tmp_path, source):
    identity = {"session_id": "s", "turn_id": "t", "cwd": "I:/X", "tool_name": "Bash", "command": "npm test"}
    opening = {**identity, "hook_event_name": "PermissionRequest", "event_type": "approval_requested"}
    closing = {**identity, "hook_event_name": "PostToolUse", "metadata": {"delivery_id": "close1"}}
    with TestClient(create_app(tmp_path / "server.db")) as client:
        token = bind(client)
        storage = client.app.state.storage

        def open_approval(delivery_id):
            return _send_hook(client, token, source, **opening, message=f"Allow {delivery_id}?",
                              metadata={"delivery_id": delivery_id})["id"]

        def active_ids():
            return {row["id"] for row in client.get("/api/v1/notifications", headers=auth(token)).json()}

        first, second = open_approval("open1"), open_approval("open2")
        assert first != second
        assert _send_hook(client, token, source, **closing) is None
        assert active_ids() == {first, second}
        assert storage._conn.execute("SELECT COUNT(*) FROM early_hook_resolutions").fetchone()[0] == 0
        receipt = storage._conn.execute(
            "SELECT kind FROM hook_control_deliveries WHERE source_norm = ? AND delivery_id = 'close1'",
            (source,),
        ).fetchone()
        assert receipt is not None and receipt["kind"] == "applied_resolution"
        for notification_id in (first, second):
            response = client.post(f"/api/v1/notifications/{notification_id}/ack", headers=auth(token),
                                   json={"reason": "user_confirmed"})
            assert response.status_code == 200 and not response.json()["already_acknowledged"]

        third = open_approval("open3")
        assert active_ids() == {third}
        assert _send_hook(client, token, source, **closing) is None
        assert active_ids() == {third}
        events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
        assert not any(e.get("reason") == "auto_resolved" for e in events)


@pytest.mark.parametrize("source", ["codex", "claude", "cursor", "devin"])
def test_unmatched_shared_turn_posttooluse_cannot_suppress_later_approval(tmp_path, source):
    with TestClient(create_app(tmp_path / "server.db")) as client:
        token = bind(client)
        identity = {"session_id": "s", "turn_id": "t", "tool_name": "Bash", "command": "run"}
        assert _send_hook(client, token, source, **identity, hook_event_name="PostToolUse",
                          metadata={"delivery_id": "auto-approved"}) is None
        assert client.app.state.storage._conn.execute("SELECT COUNT(*) FROM early_hook_resolutions").fetchone()[0] == 0
        new = _send_hook(client, token, source, **identity, hook_event_name="PermissionRequest")
        assert new["status"] == "active"
        assert _send_hook(client, token, source, **identity, hook_event_name="PostToolUse",
                          metadata={"delivery_id": "auto-approved"}) is None
        active = client.get("/api/v1/notifications", headers=auth(token)).json()
        assert [item["id"] for item in active] == [new["id"]]


@pytest.mark.parametrize("fields, alias", [
    ({"turn_id": "", "metadata": {"generation_id": "g", "prompt_id": "p"}}, "g"),
    ({"turn_id": "   ", "generation_id": "g"}, "g"),
    ({"turn_id": None, "turnId": "g"}, "g"),
    ({"turnId": "", "metadata": {"turn_id": "g"}}, "g"),
    ({"metadata": {"turn_id": 456, "raw": {"turnId": "456"}}}, "456"),
    ({"metadata": {"raw": {"turn_id": 456}}}, "456"),
    ({"metadata": {"turnId": True}}, "True"),
    ({"generation_id": "g"}, "g"),
    ({"metadata": {"prompt_id": "p"}}, "p"),
    ({"toolCall": {"id": "call"}}, "call"),
])
def test_orca_replay_requires_explicit_string_turn_on_both_sides(tmp_path, fields, alias):
    with TestClient(create_app(tmp_path / "server.db")) as client:
        token = bind(client)
        post = {"hook_event_name": "PostToolUse", "tool_name": "orca_question"}
        assert _send_hook(client, token, "orca", **post, **fields) is None
        assert client.app.state.storage._conn.execute("SELECT COUNT(*) FROM early_hook_resolutions").fetchone()[0] == 0
        assert _send_hook(client, token, "orca", **_ORCA_BRIDGE_QUESTION, turn_id=alias)["status"] == "active"
        assert _send_hook(client, token, "orca", **post, session_id="other", turn_id=alias) is None
        new = _send_hook(client, token, "orca", **_ORCA_BRIDGE_QUESTION, session_id="other", **fields)
        assert new["status"] == "active"


def test_orca_turn_aliases_and_strict_delivery_ids(orca_hooks):
    client, token, send = orca_hooks
    for index, value in enumerate((456, True, "  ")):
        identity = {"session_id": f"s{index}", "tool_name": "orca_question"}
        assert _send_hook(client, token, "orca", **identity, hook_event_name="PostToolUse",
                          turnId=" t ", delivery_id=value) is None
        assert _send_hook(client, token, "orca", **_ORCA_BRIDGE_QUESTION, session_id=f"s{index}",
                          metadata={"raw": {"turnId": "t"}, "delivery_id": value}) is None
    assert client.app.state.storage._conn.execute("SELECT COUNT(*) FROM hook_control_deliveries").fetchone()[0] == 0
    assert send(**_ORCA_BRIDGE_QUESTION, metadata={"delivery_id": "456"})["status"] == "active"


def test_orca_early_resolution_is_scoped_to_device_and_full_key(orca_hooks):
    client, token, send = orca_hooks
    assert send(hook_event_name="PostToolUse", tool_name="orca_question", command="RUN") is None
    prompt = {**_ORCA_BRIDGE_QUESTION, "command": "run"}
    other = bind(client, name="other")
    for source, sender in (("orca", other), ("other", token)):
        response = client.post(f"/api/v1/hooks/{source}", headers=auth(sender), json={
            **prompt, "session_id": "orca-session", "turn_id": "t1", "cwd": "I:/Projects/x",
        })
        assert response.json()["status"] == "active"
    for change in (
        {"turn_id": "T1"}, {"turn_id": " "}, {"session_id": "other"}, {"cwd": "elsewhere"},
        {"tool_name": "other"}, {"command": "other"}, {"hook_event_name": "Notification"},
        {"notification_title": "ordinary update"},
    ):
        assert send(**{**prompt, **change})["status"] == "active"
    assert send(**prompt) is None


def test_orca_empty_turn_and_expired_early_resolution_never_suppress(orca_hooks):
    client, _, send = orca_hooks
    storage = client.app.state.storage
    for turn in (None, "", "  "):
        assert send(hook_event_name="PostToolUse", tool_name="orca_question", turn_id=turn) is None
    assert storage._conn.execute("SELECT COUNT(*) FROM early_hook_resolutions").fetchone()[0] == 0
    assert send(hook_event_name="PostToolUse", tool_name="orca_question") is None
    with storage._lock, storage._conn:
        row = storage._conn.execute("SELECT * FROM early_hook_resolutions").fetchone()
        lifetime = datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(row["resolved_at"])
        assert lifetime == timedelta(days=1)
        storage._conn.execute("UPDATE early_hook_resolutions SET expires_at = ?", (utc_now().isoformat(),))
    assert send(**_ORCA_QUESTION)["status"] == "active"
    assert storage._conn.execute("SELECT COUNT(*) FROM early_hook_resolutions").fetchone()[0] == 0
    assert send(**_ORCA_QUESTION, turn_id="")["status"] == "active"


def test_orca_early_resolutions_bounded_per_device_and_pruned_on_restart(tmp_path, monkeypatch):
    import app.storage

    monkeypatch.setattr(app.storage, "_EARLY_RESOLUTION_DEVICE_LIMIT", 2)
    monkeypatch.setattr(app.storage, "_HOOK_CONTROL_DEVICE_LIMIT", 2)
    path = tmp_path / "server.db"
    with TestClient(create_app(path)) as client:
        first, second = bind(client), bind(client, name="other")
        for token, turn in ((first, "old"), (second, "other"), (first, "new"), (first, "latest")):
            response = client.post("/api/v1/hooks/orca", headers=auth(token), json={
                "hook_event_name": "PostToolUse", "tool_name": "orca_question", "turn_id": turn,
                "delivery_id": f" close-{turn} ",
            })
            assert response.status_code == 200 and response.json() is None
        storage = client.app.state.storage
        with storage._lock, storage._conn:
            assert {row[0] for row in storage._conn.execute("SELECT turn_id FROM early_hook_resolutions")} == {
                "other", "new", "latest",
            }
            receipts = storage._conn.execute("SELECT * FROM hook_control_deliveries").fetchall()
            assert {row["delivery_id"] for row in receipts} == {"close-other", "close-new", "close-latest"}
            for row in receipts:
                lifetime = datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(row["recorded_at"])
                assert lifetime == timedelta(hours=24)
            storage._conn.execute("UPDATE hook_control_deliveries SET expires_at = ? WHERE delivery_id = 'close-new'",
                                  (utc_now().isoformat(),))
            storage._conn.execute("UPDATE early_hook_resolutions SET expires_at = ? WHERE turn_id = 'new'",
                                  (utc_now().isoformat(),))
    with TestClient(create_app(path)) as client:
        rows = client.app.state.storage._conn.execute("SELECT turn_id FROM early_hook_resolutions")
        assert {row[0] for row in rows} == {"other", "latest"}
        receipts = client.app.state.storage._conn.execute("SELECT delivery_id FROM hook_control_deliveries")
        assert {row[0] for row in receipts} == {"close-other", "close-latest"}
        response = client.post("/api/v1/hooks/orca", headers=auth(first), json={
            **_ORCA_BRIDGE_QUESTION, "turn_id": "latest",
        })
        assert response.status_code == 200 and response.json() is None


@pytest.mark.parametrize("event", ["Stop", "StopFailure"])
def test_orca_delayed_finalization_compares_client_timestamps_only(orca_hooks, event):
    client, token, send = orca_hooks
    earlier = send(**_ORCA_BRIDGE_QUESTION, occurred_at="2026-02-01T09:59:59")
    equal = send(**_ORCA_APPROVAL, turn_id="equal", metadata={"occurred_at": "2026-02-01T18:00:00+08:00"})
    missing = send(**_ORCA_BRIDGE_QUESTION, turn_id="missing")
    invalid = send(**_ORCA_APPROVAL, turn_id="invalid", metadata={"raw": {"occurred_at": "bad"}})
    newer = send(**_ORCA_BRIDGE_QUESTION, turn_id="newer",
                 metadata={"raw": {"occurred_at": "2026-02-01T10:00:00.001Z"}})
    assert earlier["metadata"]["hook_occurred_at"] == "2026-02-01T09:59:59+00:00"
    assert equal["metadata"]["hook_occurred_at"] == "2026-02-01T10:00:00+00:00"
    assert newer["metadata"]["hook_occurred_at"] == "2026-02-01T10:00:00.001000+00:00"
    assert "hook_occurred_at" not in invalid["metadata"]
    send(hook_event_name=" ", metadata={
        "hookEventName": f" {event} ", "raw": {"occurred_at": "2026-02-01T10:00:00Z"},
    })
    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    assert {
        e["notification_id"] for e in events
        if e["event_type"] == "notification.acknowledged" and e["reason"] == "session_finalized"
    } == {earlier["id"], equal["id"], missing["id"], invalid["id"]}
    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert newer["id"] in {item["id"] for item in active}
    send(hook_event_name=event, occurred_at="malformed")
    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert newer["id"] not in {item["id"] for item in active}


@pytest.mark.parametrize("tool, turn", [("orca_question", "t2"), ("orca_approval", "t1")])
def test_orca_posttooluse_requires_matching_tool_and_turn(orca_hooks, tool, turn):
    client, token, send = orca_hooks
    question = send(**_ORCA_QUESTION)
    assert send(hook_event_name="PostToolUse", tool_name=tool, turn_id=turn) is None
    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert [item["id"] for item in active] == [question["id"]]


@pytest.mark.parametrize("event, title", [("Stop", "orca completed"), ("StopFailure", "orca failed")])
def test_orca_finalization_only_clears_interactive_prompts_in_session(orca_hooks, event, title):
    client, token, send = orca_hooks
    question = send(**_ORCA_BRIDGE_QUESTION)
    approval = send(**_ORCA_APPROVAL, turn_id="t2")
    other = send(**_ORCA_QUESTION, session_id="another-session")
    ordinary = send(hook_event_name="Notification", notification_title="orca update")
    final = send(hook_event_name=event, notification_title=title, message="Result")

    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert {item["id"] for item in active} == {other["id"], ordinary["id"], final["id"]}
    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    assert {
        e["notification_id"] for e in events
        if e["event_type"] == "notification.acknowledged" and e["reason"] == "session_finalized"
    } == {question["id"], approval["id"]}


def test_orca_needs_input_title_alone_does_not_shorten_ttl_or_auto_resolve(orca_hooks):
    client, token, send = orca_hooks
    before = utc_now()
    ordinary = send(hook_event_name="Notification", notification_title="orca needs input",
                    tool_name="orca_question", event_type="input_requested")
    expires = datetime.fromisoformat(ordinary["expires_at"])
    assert before <= expires - timedelta(hours=24) <= utc_now()
    manual = client.post("/api/v1/notifications", headers=auth(token), json={
        "source": "orca", "session_id": "orca-session", "title": "orca needs input",
        "body": "Manual", "expires_at": expires.isoformat(),
        "metadata": {"tool_name": "orca_question", "turn_id": "t2", "cwd": "I:/Projects/x"},
    })
    assert manual.status_code == 200, manual.text
    assert send(hook_event_name="PostToolUse", tool_name="orca_question") is None
    assert send(hook_event_name="PostToolUse", tool_name="orca_question", turn_id="t2") is None
    assert send(hook_event_name="Stop", notification_title="orca completed") is None
    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert {item["id"] for item in active} == {ordinary["id"], manual.json()["id"]}
    assert all(datetime.fromisoformat(item["expires_at"]) == expires for item in active)


def test_orca_legacy_prompts_are_cleaned_as_permissions_and_excluded_from_noise(tmp_path):
    from app.schemas import EventType, NotificationCreate
    from app.storage import Storage

    path = tmp_path / "server.db"
    storage = Storage(path)

    def seed(title, **metadata):
        notification, _ = storage.create_notification(NotificationCreate(
            source="orca", session_id="legacy", title=title, body="Legacy", metadata=metadata,
        ))
        return notification.id

    # Force a noise match so only the interactive exemption protects these rows.
    prompts = {
        seed(p["notification_title"], hook_event_name=f" {p['hook_event_name']} ", hook_status="idle")
        for p in (_ORCA_QUESTION, _ORCA_APPROVAL)
    }
    manual = seed("orca needs input")
    ordinary = seed("orca needs approval", hook_event_name="Notification")
    idle = seed("orca update", hook_event_name="Notification", hook_status="idle")
    assert [e.notification_id for e in storage.acknowledge_legacy_noise_notifications()] == [idle]
    storage.close()

    app = create_app(path)
    with TestClient(app):
        storage = app.state.storage
        assert {n.id for n in storage.list_notifications([NotificationStatus.active])} == {manual, ordinary}
        events = [
            e for e in storage.events_after(None)
            if e.event_type == EventType.notification_acknowledged and e.reason == "migration_cleanup"
        ]
        assert {e.notification_id for e in events} == prompts | {idle}
        assert storage.acknowledge_legacy_permission_requests() == []


def test_posttooluse_resolves_dsh_interactive_question(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    question = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_interactive_question_payload(
            "PreToolUse", "dsh-question", tool_name="ask_user_question"
        ),
    )
    assert question.status_code == 200, question.text
    assert question.json()["title"] == "dsh needs confirmation"
    question_id = question.json()["id"]

    post = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_interactive_question_payload(
            "PostToolUse", "dsh-question", tool_name="ask_user_question", prompt=None
        ),
    )
    assert post.status_code == 200, post.text
    assert post.json() is None
    _assert_auto_resolved(client, token, question_id)


def test_posttooluse_resolves_dsh_plan_confirmation(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    plan = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_interactive_question_payload(
            "PreToolUse",
            "dsh-plan",
            tool_name="exit_plan_mode",
            prompt="Ship the floating window z-order fix.",
        ),
    )
    assert plan.status_code == 200, plan.text
    plan_id = plan.json()["id"]

    post = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_interactive_question_payload(
            "PostToolUse", "dsh-plan", tool_name="exit_plan_mode", prompt=None
        ),
    )
    assert post.status_code == 200, post.text
    assert post.json() is None
    _assert_auto_resolved(client, token, plan_id)


def test_posttooluse_does_not_resolve_ambiguous_dsh_questions_without_turn_id(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    first = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_interactive_question_payload(
            "PreToolUse", "dsh-ambiguous", tool_name="ask_user_question", prompt="One?"
        ),
    )
    second = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_interactive_question_payload(
            "PreToolUse", "dsh-ambiguous", tool_name="ask_user_question", prompt="Two?"
        ),
    )
    assert first.status_code == 200 and second.status_code == 200

    post = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_interactive_question_payload(
            "PostToolUse", "dsh-ambiguous", tool_name="ask_user_question", prompt=None
        ),
    )
    assert post.status_code == 200, post.text
    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert first.json()["id"] in active_ids
    assert second.json()["id"] in active_ids


def test_posttooluse_resolves_dsh_permission_request(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    permission = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_hook_payload(
            "PermissionRequest",
            "dsh-perm",
            "",
            cwd="R:/project",
            tool_name="bash",
            turn_id="call-77",
        ),
    )
    assert permission.status_code == 200, permission.text
    assert permission.json()["title"] == "dsh needs confirmation"
    permission_id = permission.json()["id"]

    post = client.post(
        "/api/v1/hooks/dsh",
        headers=auth(token),
        json=_hook_payload(
            "PostToolUse",
            "dsh-perm",
            "",
            cwd="R:/project",
            tool_name="bash",
            turn_id="call-77",
        ),
    )
    assert post.status_code == 200, post.text
    assert post.json() is None
    _assert_auto_resolved(client, token, permission_id)


def test_posttooluse_does_not_resolve_same_command_from_another_turn(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    earlier = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", "s-turns", "npm test", turn_id="turn-a"),
    )
    later = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", "s-turns", "npm test", turn_id="turn-b"),
    )
    assert earlier.status_code == 200 and later.status_code == 200

    post = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PostToolUse", "s-turns", "npm test", turn_id="turn-a"),
    )
    assert post.status_code == 200, post.text

    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert earlier.json()["id"] not in active_ids
    assert later.json()["id"] in active_ids


def test_posttooluse_with_different_turn_is_noop(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    permission = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", "s-turn-mismatch", "npm test",
                           turn_id="turn-a"),
    )
    post = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PostToolUse", "s-turn-mismatch", "npm test",
                           turn_id="turn-b"),
    )
    assert permission.status_code == 200 and post.status_code == 200

    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert permission.json()["id"] in active_ids


def test_posttooluse_turn_id_falls_back_to_one_legacy_permission(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    permission = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", "s-legacy-turn", "npm test"),
    )
    post = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_hook_payload("PostToolUse", "s-legacy-turn", "npm test",
                           turn_id="turn-new"),
    )
    assert permission.status_code == 200 and post.status_code == 200

    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert permission.json()["id"] not in active_ids


def test_posttooluse_does_not_guess_between_ambiguous_permissions(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    legacy_a = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", "s-ambiguous", "npm test"),
    )
    legacy_b = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", "s-ambiguous", "npm test"),
    )
    post = client.post(
        "/api/v1/hooks/claude",
        headers=auth(token),
        json=_hook_payload("PostToolUse", "s-ambiguous", "npm test",
                           turn_id="turn-new"),
    )
    assert legacy_a.status_code == 200 and legacy_b.status_code == 200
    assert post.status_code == 200

    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert {legacy_a.json()["id"], legacy_b.json()["id"]} <= active_ids

    same_turn_a = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", "s-same-turn", "npm test",
                           turn_id="turn-shared"),
    )
    same_turn_b = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", "s-same-turn", "npm test",
                           turn_id="turn-shared"),
    )
    same_turn_post = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PostToolUse", "s-same-turn", "npm test",
                           turn_id="turn-shared"),
    )
    assert same_turn_a.status_code == 200 and same_turn_b.status_code == 200
    assert same_turn_post.status_code == 200

    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert {same_turn_a.json()["id"], same_turn_b.json()["id"]} <= active_ids


def test_posttooluse_without_match_is_noop(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    post = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=_hook_payload("PostToolUse", "s-alone", "npm test"))
    assert post.status_code == 200, post.text
    assert post.json() is None  # PostToolUse 被 suppress,不创建通知

    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    assert all(e["event_type"] != "notification.acknowledged" for e in events)
    # PostToolUse 不创建通知 → active 为空(无匹配 permission 也无事可 resolve)
    assert client.get("/api/v1/notifications", headers=auth(token)).json() == []


def test_unrelated_permission_request_not_resolved(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    matched = client.post("/api/v1/hooks/claude", headers=auth(token),
                          json=_hook_payload("PermissionRequest", "s-shared", "npm test"))
    other = client.post("/api/v1/hooks/claude", headers=auth(token),
                        json=_hook_payload("PermissionRequest", "s-shared", "npm run build"))
    assert matched.status_code == 200 and other.status_code == 200

    post = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=_hook_payload("PostToolUse", "s-shared", "npm test"))
    assert post.status_code == 200, post.text

    active_ids = {item["id"] for item in client.get("/api/v1/notifications", headers=auth(token)).json()}
    assert matched.json()["id"] not in active_ids
    assert other.json()["id"] in active_ids

    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    ack_events = [e for e in events if e["event_type"] == "notification.acknowledged"]
    assert len(ack_events) == 1
    assert ack_events[0]["notification_id"] == matched.json()["id"]


def test_long_command_pairing_aligns_via_raw(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    long_command = "echo " + "x" * 500

    perm = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=_hook_payload("PermissionRequest", "s-long", long_command))
    assert perm.status_code == 200, perm.text
    perm_id = perm.json()["id"]

    post = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=_hook_payload("PostToolUse", "s-long", long_command))
    assert post.status_code == 200, post.text

    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    ack_events = [e for e in events if e["event_type"] == "notification.acknowledged"]
    assert len(ack_events) == 1
    assert ack_events[0]["notification_id"] == perm_id
    assert perm_id not in [item["id"] for item in client.get("/api/v1/notifications", headers=auth(token)).json()]


def test_hook_notifications_get_default_ttl(tmp_path):
    from datetime import datetime

    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    resp = client.post("/api/v1/hooks/claude", headers=auth(token), json={
        "hook_event_name": "Stop",
        "last_assistant_message": "done",
        "session_id": "s-ttl",
    })
    assert resp.status_code == 200, resp.text
    expires_at = resp.json()["expires_at"]
    assert expires_at is not None
    expires = datetime.fromisoformat(expires_at)
    delta = expires - datetime.now(expires.tzinfo)
    assert timedelta(hours=23, minutes=55) < delta < timedelta(hours=24, minutes=5)


def test_backfill_expires_stale_hook_history(tmp_path):
    from app.storage import Storage, _dt
    from app.schemas import NotificationCreate, NotificationLevel, NotificationStatus

    storage = Storage(tmp_path / "s.db")
    stale, _ = storage.create_notification(NotificationCreate(
        source="claude", session_id="s-old", title="claude needs confirmation",
        body="stale history", level=NotificationLevel.critical,
        metadata={"hook_event_name": "PermissionRequest"},
    ))
    user_notif, _ = storage.create_notification(NotificationCreate(
        source="session", session_id="s-user", title="Standup",
        body="meeting", level=NotificationLevel.important,
        metadata={},
    ))
    # 模拟历史堆积:把 stale 的 created_at 改到 25h 前(expires_at 仍为 NULL)
    with storage._lock, storage._conn:
        storage._conn.execute(
            "UPDATE notifications SET created_at = ? WHERE id = ?",
            (_dt(utc_now() - timedelta(hours=25)), stale.id),
        )

    backfilled = storage.backfill_hook_expiry(timedelta(hours=24))
    assert backfilled == 1  # 只有 hook 来源的 stale 被回填,非 hook 通知不动

    events = storage.expire_due_notifications()
    assert any(e.notification_id == stale.id for e in events)
    active_ids = {n.id for n in storage.list_notifications([NotificationStatus.active])}
    assert stale.id not in active_ids        # 25h 前 + 24h TTL = 已过期
    assert user_notif.id in active_ids       # 非 hook 通知不受 TTL 影响
    storage.close()


def test_session_stop_acknowledges_pending_permission(tmp_path):
    # 用户在 CLI 拒绝权限 → 不发 PostToolUse → 会话 Stop 到达时按会话兜底清理,
    # 避免残留 active 被重启 reload 重显。
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    perm = client.post("/api/v1/hooks/codex", headers=auth(token),
                       json=_hook_payload("PermissionRequest", "s-deny", "rm -rf x"))
    assert perm.status_code == 200, perm.text
    perm_id = perm.json()["id"]

    stop = client.post("/api/v1/hooks/codex", headers=auth(token),
                       json=_hook_payload("Stop", "s-deny", ""))
    assert stop.status_code == 200, stop.text

    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert perm_id not in [item["id"] for item in active]
    assert "codex needs confirmation" not in [item["title"] for item in active]

    events = client.get("/api/v1/events", headers=auth(token)).json()["events"]
    finalize_events = [
        e for e in events
        if e["event_type"] == "notification.acknowledged" and e["reason"] == "session_finalized"
    ]
    assert any(e["notification_id"] == perm_id for e in finalize_events)


def test_plan_mode_stop_keeps_implementation_confirmation(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    session_id = "s-plan-ready"

    old_permission = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json=_hook_payload("PermissionRequest", session_id, "read plan inputs"),
    )
    assert old_permission.status_code == 200, old_permission.text
    old_permission_id = old_permission.json()["id"]

    plan_ready = client.post(
        "/api/v1/hooks/codex",
        headers=auth(token),
        json={
            "hook_event_name": "Stop",
            "event_type": "approval_requested",
            "hook_status": "approval_requested",
            "permission_mode": "plan",
            "session_id": session_id,
            "metadata": {"raw": {"permission_mode": "plan"}},
        },
    )
    assert plan_ready.status_code == 200, plan_ready.text
    assert plan_ready.json()["title"] == "codex needs confirmation"
    assert plan_ready.json()["level"] == "important"
    assert plan_ready.json()["body"] == "Plan is ready. Choose whether to implement it."
    assert plan_ready.json()["metadata"]["permission_mode"] == "plan"
    assert plan_ready.json()["metadata"]["body_generated"] is False

    active_ids = {
        item["id"]
        for item in client.get("/api/v1/notifications", headers=auth(token)).json()
    }
    assert old_permission_id not in active_ids
    assert plan_ready.json()["id"] in active_ids


def test_session_stop_acknowledges_notification_permission_prompt(tmp_path):
    # claude 权限请求的另一形态:Notification hook + notification_type=permission_prompt,
    # hook_event_name=Notification(非 permissionrequest)。清理按 title(needs confirmation)
    # 判定,也要覆盖这类,否则它会残留 active 被重启 reload 重显。
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    resp = client.post("/api/v1/hooks/claude", headers=auth(token), json={
        "hook_event_name": "Notification",
        "event_type": "approval_requested",
        "hook_status": "approval_requested",
        "notification_type": "permission_prompt",
        "session_id": "s-notif",
        "message": "Claude needs your permission to use Bash",
        "cwd": "I:/Projects/x",
        "tool_name": "Bash",
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "claude needs confirmation"
    nid = resp.json()["id"]

    client.post("/api/v1/hooks/claude", headers=auth(token),
                json=_hook_payload("Stop", "s-notif", ""))

    active_ids = {item["id"] for item in client.get("/api/v1/notifications", headers=auth(token)).json()}
    assert nid not in active_ids


def test_session_finalize_does_not_touch_other_sessions(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    p_a = client.post("/api/v1/hooks/claude", headers=auth(token),
                      json=_hook_payload("PermissionRequest", "s-a", "npm a")).json()["id"]
    p_b = client.post("/api/v1/hooks/claude", headers=auth(token),
                      json=_hook_payload("PermissionRequest", "s-b", "npm b")).json()["id"]

    client.post("/api/v1/hooks/claude", headers=auth(token),
                json=_hook_payload("Stop", "s-a", ""))

    active_ids = {item["id"] for item in client.get("/api/v1/notifications", headers=auth(token)).json()}
    assert p_a not in active_ids   # s-a 会话结束,其 permission 被清理
    assert p_b in active_ids       # s-b 会话不受影响


def test_permission_request_uses_short_ttl(tmp_path, monkeypatch):
    import app.main
    from datetime import datetime

    monkeypatch.setattr(app.main, "HOOK_PERMISSION_TTL", timedelta(minutes=5))
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    resp = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=_hook_payload("PermissionRequest", "s-ttl", "npm test"))
    assert resp.status_code == 200, resp.text
    expires = datetime.fromisoformat(resp.json()["expires_at"])
    delta = expires - datetime.now(expires.tzinfo)
    assert timedelta(minutes=4, seconds=30) < delta < timedelta(minutes=5, seconds=30)


def test_lifespan_cleans_legacy_permission_requests(tmp_path):
    from app.storage import Storage
    from app.schemas import EventType, NotificationCreate, NotificationLevel, NotificationStatus

    db_path = tmp_path / "s.db"
    storage = Storage(db_path)
    legacy, _ = storage.create_notification(NotificationCreate(
        source="codex", session_id="s-old", title="codex needs confirmation",
        body="stale history", level=NotificationLevel.critical,
        expires_at=utc_now() + timedelta(hours=24),   # 未来,不会被 expire_due 清掉
        metadata={"hook_event_name": "PermissionRequest"},
    ))
    storage.close()

    # TestClient 作为 context manager 才触发 lifespan startup → 迁移清理
    client = TestClient(create_app(db_path))
    with client:
        token = bind(client)
        active = client.get("/api/v1/notifications", headers=auth(token)).json()
        assert legacy.id not in [item["id"] for item in active]

    storage = Storage(db_path)
    assert legacy.id in {n.id for n in storage.list_notifications([NotificationStatus.acknowledged])}
    cleanup_events = [
        e for e in storage.events_after(None)
        if e.event_type == EventType.notification_acknowledged
        and e.notification_id == legacy.id
        and e.reason == "migration_cleanup"
    ]
    assert len(cleanup_events) == 1
    storage.close()

    # 幂等:再起一次 app,legacy 已非 active,迁移不再产生新事件
    with TestClient(create_app(db_path)):
        pass
    storage = Storage(db_path)
    cleanup_events2 = [
        e for e in storage.events_after(None)
        if e.event_type == EventType.notification_acknowledged
        and e.notification_id == legacy.id
        and e.reason == "migration_cleanup"
    ]
    assert len(cleanup_events2) == 1
    storage.close()


def test_receive_hook_suppresses_noise_but_keeps_value(tmp_path):
    # PostToolUse/idle/无内容 completed 是噪声,服务端创建层不创建通知(返回 null);
    # needs-confirmation/failure/有内容的通知正常创建。
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    # PostToolUse:被 suppress(传输信号,用于 resolve 权限)
    post = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=_hook_payload("PostToolUse", "s-ptu", "npm test"))
    assert post.status_code == 200
    assert post.json() is None

    # 无内容 Stop(contentless completed):被 suppress
    stop = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=_hook_payload("Stop", "s-stop", ""))
    assert stop.status_code == 200
    assert stop.json() is None

    # idle:被 suppress
    idle = client.post("/api/v1/hooks/claude", headers=auth(token), json={
        "hook_event_name": "Notification",
        "notification_type": "idle_prompt",
        "session_id": "s-idle",
    })
    assert idle.status_code == 200
    assert idle.json() is None

    # needs-confirmation:保留(important)
    perm = client.post("/api/v1/hooks/claude", headers=auth(token),
                       json=_hook_payload("PermissionRequest", "s-perm", "npm test"))
    assert perm.status_code == 200
    assert perm.json()["title"] == "claude needs confirmation"
    assert perm.json()["level"] == "important"

    # failure:保留(critical)——非 contentless completed
    fail = client.post("/api/v1/hooks/claude", headers=auth(token), json={
        "hook_event_name": "StopFailure",
        "event_type": "failure",
        "hook_status": "failed",
        "message": "boom",
        "session_id": "s-fail",
    })
    assert fail.status_code == 200
    assert fail.json()["title"] == "claude needs attention"
    assert fail.json()["level"] == "critical"

    # 有内容 completed(带 last_assistant_message):保留(success)
    done = client.post("/api/v1/hooks/claude", headers=auth(token), json={
        "hook_event_name": "Stop",
        "last_assistant_message": "Refactor finished.",
        "session_id": "s-done",
    })
    assert done.status_code == 200
    assert done.json()["title"] == "claude completed"
    assert done.json()["body"] == "Refactor finished."

    # 只有 3 条有价值通知进入 active(perm/fail/done),噪声全部未创建
    titles = sorted(item["title"] for item in client.get("/api/v1/notifications", headers=auth(token)).json())
    assert titles == ["claude completed", "claude needs attention", "claude needs confirmation"]


def test_hook_failure_severity_wins_over_approval_keyword(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    response = client.post("/api/v1/hooks/claude", headers=auth(token), json={
        "hook_event_name": "PermissionError",
        "event_type": "permission_error",
        "hook_status": "failed",
        "message": "Permission request failed.",
        "session_id": "s-permission-error",
    })

    assert response.status_code == 200
    assert response.json()["title"] == "claude needs attention"
    assert response.json()["level"] == "critical"


def test_direct_non_hook_idle_notification_remains_visible(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)

    response = client.post("/api/v1/notifications", headers=auth(token), json={
        "source": "session",
        "session_id": "s-idle-reminder",
        "title": "Session idle reminder",
        "body": "No activity has been recorded recently.",
        "level": "info",
        "metadata": {},
    })

    assert response.status_code == 200
    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert [item["id"] for item in active] == [response.json()["id"]]


def test_receive_hook_suppresses_internal_codex_memory_consolidation_only(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    token = bind(client)
    consolidation = {
        "hook_event_name": "Stop",
        "event_type": "completed",
        "hook_status": "completed",
        "message": "Consolidation complete.",
        "session_id": "s-memory-consolidation",
        "cwd": r"C:\Users\tester\.codex\memories",
        "permission_mode": "bypassPermissions",
        "metadata": {
            "raw": {
                "cwd": r"C:\Users\tester\.codex\memories",
                "permission_mode": "bypassPermissions",
                "transcript_path": None,
            }
        },
    }

    hidden = client.post("/api/v1/hooks/codex", headers=auth(token), json=consolidation)
    assert hidden.status_code == 200, hidden.text
    assert hidden.json() is None

    interactive = {
        **consolidation,
        "session_id": "s-interactive-memory-work",
        "transcript_path": r"C:\Users\tester\.codex\sessions\interactive.jsonl",
    }
    kept = client.post("/api/v1/hooks/codex", headers=auth(token), json=interactive)
    assert kept.status_code == 200, kept.text
    assert kept.json()["title"] == "codex completed"

    active = client.get("/api/v1/notifications", headers=auth(token)).json()
    assert [item["session_id"] for item in active] == ["s-interactive-memory-work"]


def test_lifespan_cleans_legacy_noise_notifications(tmp_path):
    from app.storage import Storage
    from app.schemas import EventType, NotificationCreate, NotificationLevel, NotificationStatus

    db_path = tmp_path / "s.db"
    storage = Storage(db_path)
    # 模拟"创建层类型过滤"上线前的历史堆积:active 的噪声类(PostToolUse/无内容 completed/idle)
    posttooluse, _ = storage.create_notification(NotificationCreate(
        source="claude", session_id="s-ptu", title="claude update",
        body="Session event received.", level=NotificationLevel.info,
        expires_at=utc_now() + timedelta(hours=24),
        metadata={"hook_event_name": "PostToolUse", "body_generated": True},
    ))
    completed, _ = storage.create_notification(NotificationCreate(
        source="claude", session_id="s-done", title="claude completed",
        body="Session event received.", level=NotificationLevel.success,
        expires_at=utc_now() + timedelta(hours=24),
        metadata={"hook_event_name": "TaskCompleted", "body_generated": True},
    ))
    idle, _ = storage.create_notification(NotificationCreate(
        source="claude", session_id="s-idle", title="claude idle",
        body="Session event received.", level=NotificationLevel.important,
        expires_at=utc_now() + timedelta(hours=24),
        metadata={"hook_event_name": "Notification", "notification_type": "idle_prompt", "body_generated": True},
    ))
    consolidation, _ = storage.create_notification(NotificationCreate(
        source="codex", session_id="s-memory-consolidation", title="codex completed",
        body="Consolidation complete.", level=NotificationLevel.success,
        expires_at=utc_now() + timedelta(hours=24),
        metadata={
            "hook_event_name": "Stop",
            "hook_status": "completed",
            "body_generated": False,
            "cwd": r"C:\Users\tester\.codex\memories",
            "permission_mode": "bypassPermissions",
        },
    ))
    # failure 类 hook 通知:有价值,两个迁移都不应动它
    fail, _ = storage.create_notification(NotificationCreate(
        source="claude", session_id="s-fail", title="claude needs attention",
        body="boom", level=NotificationLevel.important,
        expires_at=utc_now() + timedelta(hours=24),
        metadata={"hook_event_name": "StopFailure", "hook_status": "failed", "body_generated": False},
    ))
    # 非 hook 来源的用户通知:不受 hook 噪声迁移影响
    user_notif, _ = storage.create_notification(NotificationCreate(
        source="session", session_id="s-user", title="Standup",
        body="meeting", level=NotificationLevel.important,
        expires_at=utc_now() + timedelta(hours=24),
        metadata={},
    ))
    storage.close()

    client = TestClient(create_app(db_path))
    with client:
        token = bind(client)
        active_ids = {item["id"] for item in client.get("/api/v1/notifications", headers=auth(token)).json()}

    # 噪声类被清理;有价值通知(failure/用户通知)保留
    assert posttooluse.id not in active_ids
    assert completed.id not in active_ids
    assert idle.id not in active_ids
    assert consolidation.id not in active_ids
    assert fail.id in active_ids
    assert user_notif.id in active_ids

    storage = Storage(db_path)
    acked_ids = {n.id for n in storage.list_notifications([NotificationStatus.acknowledged])}
    assert {posttooluse.id, completed.id, idle.id, consolidation.id} <= acked_ids
    cleanup_events = [
        e for e in storage.events_after(None)
        if e.event_type == EventType.notification_acknowledged
        and e.notification_id in {posttooluse.id, completed.id, idle.id, consolidation.id}
        and e.reason == "migration_cleanup"
    ]
    assert len(cleanup_events) == 4
    storage.close()


def _expire_field(app, device_id, field, *, past: bool = True, null: bool = False):
    """直接把 devices 表某 token 过期列改到过去(模拟到期)或置 NULL(模拟老库迁移态)。"""
    from app.storage import _dt
    storage = app.state.storage
    value = None if null else _dt(utc_now() - timedelta(seconds=1) if past else utc_now() + timedelta(days=1))
    with storage._lock, storage._conn:
        storage._conn.execute(
            f"UPDATE devices SET {field} = ? WHERE id = ?",  # field is internal test constant
            (value, device_id),
        )


def test_bind_response_includes_access_expiry(tmp_path):
    from datetime import datetime

    client = TestClient(create_app(tmp_path / "server.db"))
    tokens = bind_tokens(client)
    assert tokens["access_expires_at"] is not None
    expires = datetime.fromisoformat(tokens["access_expires_at"])
    delta = expires - datetime.now(expires.tzinfo)
    # 默认 access TTL = 2h，为每小时运行的任务留出调度余量。
    assert timedelta(hours=1, minutes=55) < delta < timedelta(hours=2, minutes=5)


def test_expired_access_token_is_rejected_and_refreshable(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    tokens = bind_tokens(client)
    old_access = tokens["access_token"]
    device_id = tokens["device"]["id"]

    assert client.get("/api/v1/notifications", headers=auth(old_access)).status_code == 200

    # access 到期 → 鉴权失败
    _expire_field(app, device_id, "access_expires_at")
    assert client.get("/api/v1/notifications", headers=auth(old_access)).status_code == 401

    # refresh 换发新 access(refresh 仍有效)→ 恢复,且新响应带新的 access_expires_at
    refreshed = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 200, refreshed.text
    new_access = refreshed.json()["access_token"]
    assert new_access != old_access
    assert refreshed.json()["access_expires_at"] is not None
    refreshed_expiry = datetime.fromisoformat(refreshed.json()["access_expires_at"])
    remaining = refreshed_expiry - utc_now()
    assert timedelta(hours=1, minutes=55) < remaining < timedelta(hours=2, minutes=5)
    assert client.get("/api/v1/notifications", headers=auth(new_access)).status_code == 200


def test_expired_member_refresh_token_requires_admin_extension(tmp_path):
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    bind_tokens(client, name="Administrator")
    tokens = bind_tokens(client, name="Member")
    _expire_field(app, tokens["device"]["id"], "refresh_expires_at")

    # A member must wait for administrator extension; self-refresh cannot extend it.
    refresh = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refresh.status_code == 401


def test_null_expiry_is_backward_compatible(tmp_path):
    """老库 migration 后 *_expires_at 为 NULL → 视为不过期,不强制存量设备重绑。"""
    app = create_app(tmp_path / "server.db")
    client = TestClient(app)
    tokens = bind_tokens(client)
    token = tokens["access_token"]
    _expire_field(app, tokens["device"]["id"], "access_expires_at", null=True)
    _expire_field(app, tokens["device"]["id"], "refresh_expires_at", null=True)

    assert client.get("/api/v1/notifications", headers=auth(token)).status_code == 200
    refresh = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refresh.status_code == 200


def test_pair_issue_requires_bearer(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    assert client.post("/api/v1/devices/pair/issue").status_code == 401


def test_pair_issue_and_consume_binds_new_device(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    host = bind_tokens(client, name="Host", platform="windows")

    issued = client.post("/api/v1/devices/pair/issue", headers=auth(host["access_token"]))
    assert issued.status_code == 200, issued.text
    code = issued.json()["code"]
    assert code.count("-") == 1 and len(code.replace("-", "")) == 8  # XXXX-XXXX
    assert issued.json()["expires_at"] is not None
    candidates = issued.json()["candidate_base_urls"]
    assert isinstance(candidates, list)
    for url in candidates:  # 形如 https://192.168.1.20:8765
        assert url.startswith(("http://", "https://"))
        assert url.split("://", 1)[1].count(":") == 1
    fingerprint = issued.json()["server_fingerprint"]
    assert fingerprint is None or len(fingerprint) == 64  # 证书读不到时为 None

    consumed = client.post("/api/v1/devices/pair/consume", json={
        "code": code, "name": "Pixel", "platform": "android"
    })
    assert consumed.status_code == 200, consumed.text
    bound = consumed.json()
    assert bound["device"]["name"] == "Pixel"
    assert bound["device"]["platform"] == "android"
    assert bound["access_token"] and bound["refresh_token"]
    assert client.get("/api/v1/notifications", headers=auth(bound["access_token"])).status_code == 200


def test_pair_consume_invalid_code_rejected(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    bad = client.post("/api/v1/devices/pair/consume", json={
        "code": "NOPE-CODE", "name": "X", "platform": "android"
    })
    assert bad.status_code == 401


def test_pair_code_is_one_shot(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    host = bind_tokens(client)
    code = client.post("/api/v1/devices/pair/issue", headers=auth(host["access_token"])).json()["code"]

    first = client.post("/api/v1/devices/pair/consume", json={"code": code, "name": "A", "platform": "windows"})
    assert first.status_code == 200
    second = client.post("/api/v1/devices/pair/consume", json={"code": code, "name": "B", "platform": "windows"})
    assert second.status_code == 401


def test_pair_code_expiry_rejects(tmp_path):
    from app.storage import _dt

    client = TestClient(create_app(tmp_path / "server.db"))
    host = bind_tokens(client)
    code = client.post("/api/v1/devices/pair/issue", headers=auth(host["access_token"])).json()["code"]
    storage = client.app.state.storage
    with storage._lock, storage._conn:
        storage._conn.execute("UPDATE pair_codes SET expires_at = ?", (_dt(utc_now() - timedelta(seconds=1)),))

    expired = client.post("/api/v1/devices/pair/consume", json={"code": code, "name": "A", "platform": "windows"})
    assert expired.status_code == 401


def test_pair_status_reports_consumed(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    host = bind_tokens(client, name="Host", platform="windows")
    code = client.post("/api/v1/devices/pair/issue", headers=auth(host["access_token"])).json()["code"]

    pending = client.post("/api/v1/devices/pair/status", headers=auth(host["access_token"]), json={"code": code})
    assert pending.status_code == 200, pending.text
    assert pending.json()["consumed"] is False
    assert pending.json()["expired"] is False

    client.post("/api/v1/devices/pair/consume", json={"code": code, "name": "Pixel", "platform": "android"})
    consumed = client.post("/api/v1/devices/pair/status", headers=auth(host["access_token"]), json={"code": code})
    assert consumed.json()["consumed"] is True
    assert consumed.json()["consumed_device_name"] == "Pixel"


def test_pair_status_requires_bearer(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    assert client.post("/api/v1/devices/pair/status", json={"code": "ABCD-EFGH"}).status_code == 401


def test_pair_status_unknown_code_404(tmp_path):
    client = TestClient(create_app(tmp_path / "server.db"))
    host = bind_tokens(client)
    resp = client.post("/api/v1/devices/pair/status", headers=auth(host["access_token"]), json={"code": "NOPE-NOPE"})
    assert resp.status_code == 404


def test_pair_status_expired_not_consumed(tmp_path):
    from app.storage import _dt

    client = TestClient(create_app(tmp_path / "server.db"))
    host = bind_tokens(client)
    code = client.post("/api/v1/devices/pair/issue", headers=auth(host["access_token"])).json()["code"]
    storage = client.app.state.storage
    with storage._lock, storage._conn:
        storage._conn.execute("UPDATE pair_codes SET expires_at = ?", (_dt(utc_now() - timedelta(seconds=1)),))
    resp = client.post("/api/v1/devices/pair/status", headers=auth(host["access_token"]), json={"code": code})
    assert resp.status_code == 200
    assert resp.json()["consumed"] is False
    assert resp.json()["expired"] is True


def test_pair_consume_broadcasts_to_issuer(tmp_path):
    import hashlib

    client = TestClient(create_app(tmp_path / "server.db"))
    host = bind_tokens(client, name="Host", platform="windows")
    with client.websocket_connect("/api/v1/ws?token=" + host["access_token"]) as ws:
        code = client.post("/api/v1/devices/pair/issue", headers=auth(host["access_token"])).json()["code"]
        consumed = client.post(
            "/api/v1/devices/pair/consume",
            json={"code": code, "name": "Pixel", "platform": "android"},
        )
        assert consumed.status_code == 200, consumed.text
        event = ws.receive_json()
        assert event["event_type"] == "pair.consumed"
        assert event["pair_code_hash"] == hashlib.sha256(code.encode("utf-8")).hexdigest()
        assert event["pair_consumed_device_name"] == "Pixel"
        assert event["notification"] is None


def test_strict_mode_first_device_uses_local_pairing_code(tmp_path, monkeypatch):
    # conftest 默认 easy;此处显式切 strict 验证 bootstrap 门禁
    monkeypatch.setenv("SESSION_NOTIFY_PAIR_MODE", "strict")
    client = TestClient(create_app(tmp_path / "server.db"))

    code, _ = client.app.state.storage.issue_bootstrap_code()
    first = client.post("/api/v1/devices/pair/consume", json={"code": code, "name": "Host", "platform": "windows"})
    assert first.status_code == 200, first.text
    host = first.json()

    # 已有已绑设备后,裸 bind 被拒(必须走配对码)
    assert client.post("/api/v1/devices/bind", json={"name": "Sneak", "platform": "windows"}).status_code == 401

    code = client.post("/api/v1/devices/pair/issue", headers=auth(host["access_token"])).json()["code"]
    consumed = client.post("/api/v1/devices/pair/consume", json={"code": code, "name": "Pixel", "platform": "android"})
    assert consumed.status_code == 200


def test_easy_mode_allows_multiple_bare_binds(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_NOTIFY_PAIR_MODE", "easy")
    client = TestClient(create_app(tmp_path / "server.db"))
    assert client.post("/api/v1/devices/bind", json={"name": "A", "platform": "windows"}).status_code == 200
    assert client.post("/api/v1/devices/bind", json={"name": "B", "platform": "windows"}).status_code == 200


def test_strict_mode_rebind_with_old_refresh_token(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_NOTIFY_PAIR_MODE", "strict")
    client = TestClient(create_app(tmp_path / "server.db"))
    code, _ = client.app.state.storage.issue_bootstrap_code()
    first = client.post("/api/v1/devices/pair/consume", json={"code": code, "name": "Host", "platform": "windows"})
    assert first.status_code == 200, first.text
    old_refresh = first.json()["refresh_token"]
    device_id = first.json()["device"]["id"]
    presence = client.post(
        "/api/v1/devices/me/presence",
        headers=auth(first.json()["access_token"]),
        json={"session_state": "unlocked"},
    )
    assert presence.status_code == 200, presence.text

    # 裸 bind(无 refresh)被拒
    assert client.post("/api/v1/devices/bind", json={"name": "Sneak", "platform": "windows"}).status_code == 401

    # 带有效旧 refresh_token → 本机 rebind 放行:同一设备、换发新 token、轮换 refresh
    rebound = client.post("/api/v1/devices/bind", json={
        "name": "Host", "platform": "windows", "refresh_token": old_refresh
    })
    assert rebound.status_code == 200, rebound.text
    assert rebound.json()["device"]["id"] == device_id
    assert rebound.json()["device"]["session_state"] == "unknown"
    assert rebound.json()["refresh_token"] != old_refresh

    # 旧 refresh 已轮换失效
    again = client.post("/api/v1/devices/bind", json={
        "name": "Host", "platform": "windows", "refresh_token": old_refresh
    })
    assert again.status_code == 401


def test_revoke_all_devices_via_storage(tmp_path):
    from app.schemas import DevicePlatform
    from app.storage import Storage
    storage = Storage(tmp_path / "s.db")
    storage.bind_device("A", DevicePlatform.windows)
    storage.bind_device("B", DevicePlatform.android)
    assert storage.has_any_device()
    assert storage.revoke_all_devices() == 2
    assert not storage.has_any_device()
    storage.close()


def test_reset_is_only_a_local_management_operation(tmp_path):
    app = create_app(tmp_path / "server.db")
    assert "/api/v1/devices/reset" not in app.openapi()["paths"]


def test_reset_devices_script_revokes_all(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    from app.schemas import DevicePlatform
    from app.storage import Storage

    db = tmp_path / "s.db"
    storage = Storage(db)
    storage.bind_device("A", DevicePlatform.windows)
    storage.bind_device("B", DevicePlatform.android)
    storage.close()

    script = Path(__file__).resolve().parent.parent / "scripts" / "reset_devices.py"
    result = subprocess.run(
        [sys.executable, str(script), "--yes", "--db", str(db)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "已撤销 2 台设备" in result.stdout

    storage = Storage(db)
    assert not storage.has_any_device()
    storage.close()
