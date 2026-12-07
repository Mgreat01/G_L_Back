import unittest
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from app.routes.alert_routes import (
    _authenticate_websocket_user,
    _load_initial_alerts,
    _receive_while_authorized,
    admin_alerts_websocket,
    create_alert,
    user_alerts_websocket,
)
from app.services.websocket_manager import WebSocketManager
from app.services.alert_service import AlertService, _user_can_access_alert
from app.models.location_model import LocationUpdate
from app.models.profile_model import Profile
from app.models.alert_model import Alert
from fastapi import BackgroundTasks, HTTPException
from starlette.websockets import WebSocketDisconnect, WebSocketState


class WebSocketAlertLoadingTests(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        session_patch = patch("app.routes.alert_routes.SessionLocal")
        self.session_factory = session_patch.start()
        self.session_factory.return_value.__enter__.return_value = self.session
        self.addCleanup(session_patch.stop)

    @patch("app.routes.alert_routes.AlertService.get_active_alerts_for_admin")
    @patch("app.routes.alert_routes.get_user_from_token")
    def test_admin_receives_initial_alerts_and_closes_session(self, get_user, get_alerts):
        get_user.return_value = {"id": "admin-1", "role": "admin"}
        get_alerts.return_value = [{"id": "alert-1"}]

        self.assertEqual(_authenticate_websocket_user("token", "admin"), "admin-1")
        self.assertEqual(_load_initial_alerts("admin", "admin-1"), [{"id": "alert-1"}])
        get_alerts.assert_called_once_with(self.session)
        self.assertEqual(self.session_factory.return_value.__exit__.call_count, 2)

    @patch("app.routes.alert_routes.AlertService.get_assigned_alerts_for_rescuer")
    @patch("app.routes.alert_routes.get_user_from_token")
    def test_rescuer_receives_only_assigned_alerts(self, get_user, get_alerts):
        get_user.return_value = {"id": "rescuer-1", "role": "rescuer", "is_rescuer": True}
        get_alerts.return_value = []

        self.assertEqual(_authenticate_websocket_user("token", "rescuer"), "rescuer-1")
        self.assertEqual(_load_initial_alerts("rescuer", "rescuer-1"), [])
        get_alerts.assert_called_once_with(self.session, "rescuer-1")

    @patch("app.routes.alert_routes.AlertService.get_active_alerts_for_admin")
    @patch("app.routes.alert_routes.get_user_from_token")
    def test_non_admin_is_rejected_and_session_closed(self, get_user, get_alerts):
        get_user.return_value = {"id": "user-1", "role": "user"}

        self.assertIsNone(_authenticate_websocket_user("token", "admin"))
        get_alerts.assert_not_called()
        self.session_factory.return_value.__exit__.assert_called_once()

    @patch("app.routes.alert_routes.AlertService.get_alerts")
    @patch("app.routes.alert_routes.get_user_from_token")
    def test_user_snapshot_uses_authenticated_identity(self, get_user, get_alerts):
        current_user = {"id": "user-1", "role": "user"}
        get_user.return_value = current_user
        get_alerts.return_value = [{"id": "alert-1"}]

        self.assertEqual(_authenticate_websocket_user("token", "user"), "user-1")
        self.assertEqual(
            _load_initial_alerts("user", "user-1", "token"),
            [{"id": "alert-1"}],
        )
        get_alerts.assert_called_once_with(self.session, current_user, limit=500)

    @patch("app.routes.alert_routes.get_user_from_token")
    def test_unknown_role_cannot_subscribe_or_list_all_alerts(self, get_user):
        get_user.return_value = {"id": "user-1", "role": "unknown"}
        self.assertIsNone(_authenticate_websocket_user("token", "user"))
        with self.assertRaises(HTTPException) as error:
            AlertService.get_alerts(self.session, get_user.return_value)
        self.assertEqual(error.exception.status_code, 403)
        self.session.execute.assert_not_called()

    def test_disabled_rescuer_sees_only_own_alerts(self):
        self.session.execute.return_value.all.return_value = []
        user = {"id": "rescuer-1", "role": "rescuer", "is_rescuer": False}
        assigned_alert = SimpleNamespace(user_id="owner", assigned_to="rescuer-1")

        with patch("app.routes.alert_routes.get_user_from_token", return_value=user):
            self.assertIsNone(_authenticate_websocket_user("token", "user"))
        self.assertFalse(_user_can_access_alert(user, assigned_alert))
        self.assertEqual(AlertService.get_alerts(self.session, user), [])
        statement = str(self.session.execute.call_args.args[0])
        self.assertIn("alerts.user_id", statement)
        self.assertNotIn("alerts.assigned_to =", statement)

    def test_recipient_can_read_alert_history(self):
        alert = SimpleNamespace(id="alert-1", user_id="owner", assigned_to=None)
        query = self.session.query.return_value
        query.filter.return_value.first.side_effect = [alert, ("key-1",)]
        query.filter.return_value.order_by.return_value.all.return_value = []

        self.assertEqual(
            AlertService.get_alert_history(
                self.session, "alert-1", {"id": "user-1", "role": "user"}
            ),
            [],
        )
        self.assertEqual(query.filter.return_value.first.call_count, 2)

    @patch("app.services.alert_service.serialize_alert_row")
    def test_admin_snapshot_contains_recipient_keys(self, serialize):
        alert_id = uuid4()
        other_alert_id = uuid4()
        recipient_id = uuid4()
        row = SimpleNamespace(id=alert_id)
        other_row = SimpleNamespace(id=other_alert_id)
        key = SimpleNamespace(
            alert_id=alert_id, recipient_user_id=recipient_id,
            encrypted_key="key-1", key_encryption_algorithm="RSA-OAEP-SHA256",
            created_at=None,
        )
        alerts_result = MagicMock()
        alerts_result.all.return_value = [row, other_row]
        keys_result = MagicMock()
        keys_result.scalars.return_value.all.return_value = [key]
        self.session.execute.side_effect = [alerts_result, keys_result]
        serialize.return_value = {"id": str(alert_id)}

        self.assertEqual(
            AlertService.get_active_alerts_for_admin(self.session),
            [serialize.return_value, serialize.return_value],
        )
        self.assertEqual(self.session.execute.call_count, 2)
        self.assertEqual(serialize.call_args_list[0].args, (row, [{
            "recipient_user_id": str(recipient_id),
            "encrypted_key": "key-1",
            "key_encryption_algorithm": "RSA-OAEP-SHA256",
            "created_at": None,
        }]))
        self.assertEqual(serialize.call_args_list[1].args, (other_row, []))

    @patch("app.services.alert_service._recipient_keys_for_user")
    @patch("app.services.alert_service.serialize_alert_row")
    def test_created_alert_returns_creators_recipient_key(self, serialize, get_keys):
        alert_id = uuid4()
        row = SimpleNamespace(id=alert_id)
        self.session.execute.return_value.first.return_value = row
        key = {"recipient_user_id": "owner", "encrypted_key": "key-owner"}
        get_keys.return_value = [key]
        serialize.return_value = {"id": str(alert_id), "recipient_keys": [key]}

        def add(entity):
            if isinstance(entity, Alert):
                entity.id = alert_id

        self.session.add.side_effect = add
        payload = SimpleNamespace(
            encrypted_content="encrypted", encrypted_key="encrypted-key",
            encryption_algorithm="AES-256-GCM", encrypted_content_nonce=None,
            encrypted_content_tag=None, key_encryption_algorithm="RSA-OAEP-SHA256",
            latitude=48.0, longitude=2.0, severity="high", recipient_keys=[],
        )
        current_user = {"id": "owner", "role": "user"}

        self.assertEqual(
            AlertService.create_alert(self.session, payload, current_user),
            serialize.return_value,
        )
        get_keys.assert_called_once_with(self.session, alert_id, current_user)
        serialize.assert_called_once_with(row, [key])


class WebSocketDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_created_alert_reaches_connected_admin(self):
        manager = WebSocketManager()
        websocket = MagicMock()
        websocket.accept = AsyncMock()
        websocket.client_state = WebSocketState.CONNECTED
        websocket.send_json = AsyncMock()
        await manager.connect_admin(websocket)
        created = {"id": "alert-1", "severity": "high"}
        tasks = BackgroundTasks()

        with patch("app.routes.alert_routes.AlertService.create_alert", return_value=created), \
                patch("app.routes.alert_routes.AlertService.resolve_alert_address"), \
                patch("app.routes.alert_routes.websocket_manager", manager):
            create_alert(SimpleNamespace(recipient_keys=[]), tasks, MagicMock(), {"id": "owner"})
            await tasks()

        websocket.send_json.assert_awaited_once_with({
            "type": "new_alert", "data": {**created, "recipient_keys": []}
        })

    async def test_creation_sends_only_recipient_key_to_each_user(self):
        recipient_keys = [
            SimpleNamespace(
                recipient_user_id="user-1", encrypted_key="key-1",
                key_encryption_algorithm="RSA-OAEP-SHA256",
            ),
            SimpleNamespace(
                recipient_user_id="user-2", encrypted_key="key-2",
                key_encryption_algorithm="RSA-OAEP-SHA256",
            ),
        ]
        payload = SimpleNamespace(recipient_keys=recipient_keys)
        created = {"id": "alert-1", "recipient_keys": []}
        tasks = BackgroundTasks()
        manager = MagicMock()
        manager.notify_admins_new_alert = AsyncMock()
        manager.notify_user = AsyncMock()

        with patch("app.routes.alert_routes.AlertService.create_alert", return_value=created), \
                patch("app.routes.alert_routes.AlertService.resolve_alert_address"), \
                patch("app.routes.alert_routes.websocket_manager", manager):
            self.assertIs(create_alert(payload, tasks, MagicMock(), {"id": "owner"}), created)
            await tasks()

        manager.notify_admins_new_alert.assert_awaited_once()
        admin_alert = manager.notify_admins_new_alert.await_args.args[0]
        self.assertEqual(
            {key["recipient_user_id"] for key in admin_alert["recipient_keys"]},
            {"user-1", "user-2"},
        )
        self.assertEqual(manager.notify_user.await_count, 2)
        for call in manager.notify_user.await_args_list:
            recipient_id, message = call.args
            self.assertEqual(message["data"]["recipient_keys"], [{
                "recipient_user_id": recipient_id,
                "encrypted_key": f"key-{recipient_id[-1]}",
                "key_encryption_algorithm": "RSA-OAEP-SHA256",
            }])
        self.assertEqual(created["recipient_keys"], [])

    async def test_user_socket_registers_before_initial_snapshot(self):
        websocket = MagicMock()
        manager = MagicMock()
        manager.connect_user = AsyncMock()
        manager.send_to_user = AsyncMock(return_value=False)
        calls = []

        async def run_sync(function, *args):
            if function.__name__ == "_authenticate_websocket_user":
                return "user-1"
            calls.append("snapshot")
            return []

        async def connect(*_args):
            calls.append("connect")

        manager.connect_user.side_effect = connect
        with patch("app.routes.alert_routes.run_in_threadpool", side_effect=run_sync), \
                patch("app.routes.alert_routes.websocket_manager", manager):
            await user_alerts_websocket(websocket, "token")

        self.assertEqual(calls, ["connect", "snapshot"])
        manager.send_to_user.assert_awaited_once_with(
            "user-1", websocket, {"type": "initial_alerts", "data": []}
        )
        manager.disconnect_user.assert_called_once_with("user-1", websocket)

    async def test_expired_or_revoked_socket_is_closed(self):
        for role in ("admin", "rescuer"):
            with self.subTest(role=role):
                websocket = MagicMock()
                websocket.receive_text = AsyncMock(side_effect=asyncio.TimeoutError)
                websocket.close = AsyncMock()
                with patch(
                    "app.routes.alert_routes.run_in_threadpool",
                    new_callable=AsyncMock,
                    return_value=None,
                ) as authenticate:
                    await _receive_while_authorized(websocket, "token", role, "user-1")

                authenticate.assert_awaited_once_with(
                    _authenticate_websocket_user, "token", role
                )
                websocket.close.assert_awaited_once_with(code=1008)

    async def test_valid_socket_remains_connected_after_auth_check(self):
        websocket = MagicMock()
        websocket.receive_text = AsyncMock(
            side_effect=[asyncio.TimeoutError, WebSocketDisconnect()]
        )
        websocket.close = AsyncMock()
        with patch(
            "app.routes.alert_routes.run_in_threadpool",
            new_callable=AsyncMock,
            return_value="admin-1",
        ):
            with self.assertRaises(WebSocketDisconnect):
                await _receive_while_authorized(websocket, "token", "admin", "admin-1")

        websocket.close.assert_not_awaited()

    async def test_client_messages_do_not_postpone_auth_check(self):
        websocket = MagicMock()
        websocket.receive_text = AsyncMock(return_value="ping")
        websocket.close = AsyncMock()
        with patch("app.routes.alert_routes.WEBSOCKET_AUTH_CHECK_SECONDS", 0), \
                patch(
                    "app.routes.alert_routes.run_in_threadpool",
                    new_callable=AsyncMock,
                    return_value=None,
                ) as authenticate:
            await _receive_while_authorized(websocket, "token", "admin", "admin-1")

        authenticate.assert_awaited_once()
        websocket.close.assert_awaited_once_with(code=1008)

    async def test_initial_snapshot_is_loaded_after_connection(self):
        websocket = MagicMock()
        manager = MagicMock()
        manager.connect_admin = AsyncMock()
        manager.send_initial_alerts = AsyncMock(return_value=False)
        calls = []

        async def run_sync(function, *args):
            if function.__name__ == "_authenticate_websocket_user":
                return "admin-1"
            calls.append("snapshot")
            return []

        async def connect(_websocket):
            calls.append("connect")

        manager.connect_admin.side_effect = connect
        with patch("app.routes.alert_routes.run_in_threadpool", side_effect=run_sync), \
                patch("app.routes.alert_routes.websocket_manager", manager):
            await admin_alerts_websocket(websocket, "token")

        self.assertEqual(calls, ["connect", "snapshot"])
        manager.disconnect_admin.assert_called_once_with(websocket)

    async def test_simultaneous_messages_are_sent_in_sequence(self):
        manager = WebSocketManager()
        websocket = MagicMock()
        websocket.accept = AsyncMock()
        websocket.client_state = WebSocketState.CONNECTED
        active_sends = 0
        max_active_sends = 0

        async def send_json(_message):
            nonlocal active_sends, max_active_sends
            active_sends += 1
            max_active_sends = max(max_active_sends, active_sends)
            await asyncio.sleep(0.01)
            active_sends -= 1

        websocket.send_json = AsyncMock(side_effect=send_json)
        await manager.connect_admin(websocket)
        sent = await asyncio.gather(
            manager.send_to_admin(websocket, {"type": "initial_alerts"}),
            manager.send_to_admin(websocket, {"type": "new_alert"}),
        )

        self.assertEqual(sent, [True, True])
        self.assertEqual(max_active_sends, 1)
        self.assertEqual(websocket.send_json.await_count, 2)

    async def test_failed_admin_send_closes_socket_for_reconnection(self):
        manager = WebSocketManager()
        websocket = MagicMock()
        websocket.accept = AsyncMock()
        websocket.client_state = WebSocketState.CONNECTED
        websocket.send_json = AsyncMock(side_effect=OSError("connection lost"))
        websocket.close = AsyncMock()
        await manager.connect_admin(websocket)

        self.assertFalse(await manager.send_to_admin(websocket, {"type": "new_alert"}))
        self.assertNotIn(websocket, manager.admin_connections)
        self.assertNotIn(websocket, manager._send_locks)
        websocket.close.assert_awaited_once_with(code=1011)


if __name__ == "__main__":
    unittest.main()
