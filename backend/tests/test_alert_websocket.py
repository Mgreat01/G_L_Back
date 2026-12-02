import unittest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from app.routes.alert_routes import (
    _authenticate_websocket_user,
    _load_initial_alerts,
    _receive_while_authorized,
    admin_alerts_websocket,
)
from app.services.websocket_manager import WebSocketManager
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


class WebSocketDeliveryTests(unittest.IsolatedAsyncioTestCase):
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
