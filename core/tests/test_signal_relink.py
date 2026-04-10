from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from core.models import User


class SignalRelinkTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username="signal-admin",
            email="signal-admin@example.com",
            password="x",
        )
        self.client.force_login(self.user)

    @patch("core.views.signal.transport.list_accounts")
    def test_signal_accounts_view_shows_relink_action(self, mock_list_accounts):
        mock_list_accounts.return_value = ["+447000000001"]
        response = self.client.get(reverse("signal_accounts", kwargs={"type": "page"}))
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Relink")
        self.assertContains(response, "/services/signal/")
        self.assertContains(response, "/unlink/+447000000001/")

    @patch("core.views.signal.transport.list_accounts")
    @patch("core.views.signal.transport.unlink_account")
    def test_signal_account_unlink_calls_transport_and_renders_panel(
        self,
        mock_unlink_account,
        mock_list_accounts,
    ):
        mock_list_accounts.side_effect = [
            ["+447000000001"],
            [],
        ]
        response = self.client.post(
            reverse(
                "signal_account_unlink",
                kwargs={"type": "page", "account": "+447000000001"},
            )
        )
        self.assertEqual(200, response.status_code)
        mock_unlink_account.assert_called_once_with("signal", "+447000000001")

    @patch("core.views.signal.transport.get_link_qr")
    def test_signal_account_add_renders_notify_when_qr_fetch_fails(self, mock_get_link_qr):
        mock_get_link_qr.side_effect = RuntimeError("timeout")

        response = self.client.post(
            reverse(
                "signal_account_add",
                kwargs={"type": "modal"},
            ),
            {"device": "My Device"},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="modals-here",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "modal is-active")
        self.assertContains(response, "Signal QR link is unavailable right now")
        self.assertContains(response, "timeout")

    @patch("core.views.signal.transport.get_link_qr")
    def test_signal_account_add_renders_qr_and_status_probe(self, mock_get_link_qr):
        mock_get_link_qr.return_value = b"png-bytes"

        response = self.client.post(
            reverse(
                "signal_account_add",
                kwargs={"type": "modal"},
            ),
            {"device": "Main"},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="modals-here",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Signal QR code")
        self.assertContains(
            response,
            reverse("signal_account_status", kwargs={"type": "modal"}),
        )
        self.assertContains(response, "Waiting for Signal to finish linking this runtime.")

    @patch("core.views.signal.transport.get_signal_link_state")
    def test_signal_account_status_triggers_accounts_refresh_when_linked(
        self,
        mock_get_signal_link_state,
    ):
        mock_get_signal_link_state.return_value = {
            "linked": True,
            "accounts": ["+447000000001"],
            "device": "Main",
            "poll": False,
            "status_class": "success",
            "title": "Signal Linked",
            "message": "Signal linked as +447000000001.",
        }

        response = self.client.get(
            reverse("signal_account_status", kwargs={"type": "modal"}),
            {"device": "Main"},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Signal linked as +447000000001.")
        self.assertIn("HX-Trigger", response)

    @patch("core.views.signal.transport.get_signal_link_state")
    def test_signal_account_status_keeps_polling_while_pending(
        self,
        mock_get_signal_link_state,
    ):
        mock_get_signal_link_state.return_value = {
            "linked": False,
            "accounts": [],
            "device": "Main",
            "poll": True,
            "status_class": "warning",
            "title": "Waiting For Signal",
            "message": "Waiting for Signal to finish linking this runtime.",
        }

        response = self.client.get(
            reverse("signal_account_status", kwargs={"type": "modal"}),
            {"device": "Main"},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Waiting for Signal to finish linking this runtime.")
        self.assertContains(response, 'hx-trigger="load delay:1800ms"', html=False)
