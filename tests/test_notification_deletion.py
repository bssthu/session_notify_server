import sqlite3

import pytest

from app.schemas import DevicePlatform, NotificationCreate
from app.storage import Storage
from test_device_notification_policy import hook

from test_device_roles import headers, invite, system
from test_guest_roles import post_notification


@pytest.mark.parametrize("acknowledged", [False, True])
def test_delete_retains_original_but_removes_all_client_content(system, acknowledged):
    client, storage, admin, member = system
    guest = invite(client, admin, role="guest")
    other = invite(client, admin, role="guest")
    history = "/api/v1/notifications/recent"
    auth = headers(admin)
    keep = post_notification(client, member, "Keep")
    target = post_notification(client, guest, "Private")
    path = "/api/v1/notifications/" + target["id"]
    created = storage.events_after(None)[-1]
    if acknowledged:
        client.post(path + "/ack", headers=auth, json={"reason": "Private reason"}).raise_for_status()
    for device in (guest, member):
        assert not client.get(history, headers=headers(device)).json()["can_delete"]
        assert client.delete(path, headers=headers(device)).status_code == 403
    assert client.get(history, headers=auth).json()["can_delete"]
    assert client.delete("/api/v1/notifications/missing", headers=auth).status_code == 404
    with client.websocket_connect("/api/v1/ws", headers=headers(guest)) as ws:
        assert client.delete(path, headers=auth).status_code == 204
        event = ws.receive_json()
        assert event["event_type"] == "notification.deleted"
        assert event["notification_id"] == target["id"]
        assert "Private" not in str(event)
    assert client.delete(path, headers=auth).status_code == 204
    row = storage._conn.execute("SELECT * FROM notifications WHERE id = ?", (target["id"],)).fetchone()
    assert row["body"] == "Private" and row["deleted_at"] is not None
    assert not storage.should_deliver_event_to_device(created, member["device"]["id"])
    assert client.post(path + "/ack", headers=auth, json={}).status_code == 404
    for device in (admin, member, guest, other):
        viewer = headers(device)
        page = client.get(history, headers=viewer, params={"limit": 1}).json()
        assert "Private" not in str(page)
        assert page["total_count"] == (1 if device in (admin, member) else 0)
        assert "Private" not in client.get("/api/v1/notifications", headers=viewer).text
        events = client.get("/api/v1/events", headers=viewer).json()["events"]
        assert "Private" not in str(events)
        if device == other:
            assert not events
            continue
        assert [e["event_type"] for e in events if e["notification_id"] == target["id"]] == ["notification.deleted"]
        window = client.get("/api/v1/events", headers=viewer,
                            params={"since_event_id": created.event_id, "limit": 1}).json()
        assert window["cursor_found"] and window["events"] == [event]
    first = storage.events_after(None)[0]
    assert first.notification.id == keep["id"]
    assert storage.event_window(first.event_id, 1)[0][0].event_type == "notification.deleted"


def test_deleted_delivery_retry_is_suppressed(system):
    client, _, admin, member = system
    payload = {"session_id": "s", "event_type": "completed", "message": "Private",
               "metadata": {"delivery_id": "retry"}}
    path = "/api/v1/hooks/codex"
    target = client.post(path, headers=headers(member), json=payload).json()
    client.delete("/api/v1/notifications/" + target["id"], headers=headers(admin)).raise_for_status()
    assert client.post(path, headers=headers(member), json=payload).json() is None
    assert client.get("/api/v1/notifications/recent", headers=headers(admin)).json()["total_count"] == 0


def test_late_correlated_prompt_cannot_restore_deleted_approval(system):
    client, _, admin, member = system
    target = hook(client, member, "first", hook_event_name="PermissionRequest",
                  event_type="approval_requested", tool_name="Bash", tool_input={"command": "pwd"}).json()
    client.delete("/api/v1/notifications/" + target["id"], headers=headers(admin)).raise_for_status()
    late = hook(client, member, "second", hook_event_name="Notification", event_type="approval_requested",
                notification_type="permission_prompt", tool_name="Bash", tool_input={"command": "pwd"})
    assert late.json() is None
    assert client.get("/api/v1/notifications", headers=headers(admin)).json() == []


def test_legacy_database_upgrade_and_restart(tmp_path):
    path = tmp_path / "legacy.db"
    storage = Storage(path)
    admin = storage.bind_device("Admin", DevicePlatform.windows).device
    item, _ = storage.create_notification(
        NotificationCreate(source="legacy", session_id="s", title="Legacy", body="Private"), admin,
    )
    storage.close()
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE notifications DROP COLUMN deleted_at")
    connection.close()
    storage = Storage(path)
    assert storage.list_notifications()[0].id == item.id
    storage.delete_notification(item.id, admin.id)
    storage.close()
    storage = Storage(path)
    try:
        assert storage.list_notifications() == []
        assert [e.event_type for e in storage.events_after(None)] == ["notification.deleted"]
    finally:
        storage.close()
