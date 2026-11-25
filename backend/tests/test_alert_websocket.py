import unittest
from unittest.mock import MagicMock, patch

from app.routes.alert_routes import _load_websocket_alerts


class WebSocketAlertLoadingTests(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.session_factory = patch(
            "app.routes.alert_routes.SessionLocal"
        ).start()
        self.session_factory.return_value.__enter__.return_value = self.session
        self.addCleanup(patch.stopall)

    @patch("app.routes.alert_routes.AlertService.get_active_alerts_for_admin")
    @patch("app.routes.alert_routes.get_user_from_token")
    def test_admin_receives_initial_alerts_and_closes_session(self, get_user, get_alerts):
        get_user.return_value = {"id": "admin-1", "role": "admin"}
        get_alerts.return_value = [{"id": "alert-1"}]

        self.assertEqual(
            _load_websocket_alerts("token", "admin"),
            ("admin-1", [{"id": "alert-1"}]),
        )
        get_alerts.assert_called_once_with(self.session)
        self.session_factory.return_value.__exit__.assert_called_once()

    @patch("app.routes.alert_routes.AlertService.get_assigned_alerts_for_rescuer")
    @patch("app.routes.alert_routes.get_user_from_token")
    def test_rescuer_receives_only_assigned_alerts(self, get_user, get_alerts):
        get_user.return_value = {"id": "rescuer-1", "role": "rescuer", "is_rescuer": True}
        get_alerts.return_value = []

        self.assertEqual(_load_websocket_alerts("token", "rescuer"), ("rescuer-1", []))
        get_alerts.assert_called_once_with(self.session, "rescuer-1")

    @patch("app.routes.alert_routes.AlertService.get_active_alerts_for_admin")
    @patch("app.routes.alert_routes.get_user_from_token")
    def test_non_admin_is_rejected_and_session_closed(self, get_user, get_alerts):
        get_user.return_value = {"id": "user-1", "role": "user"}

        self.assertEqual(_load_websocket_alerts("token", "admin"), (None, None))
        get_alerts.assert_not_called()
        self.session_factory.return_value.__exit__.assert_called_once()


if __name__ == "__main__":
    unittest.main()
