from __future__ import annotations

from django.test import RequestFactory, TestCase

from core.models import User
from core.views.garmin import GarminAccounts
from core.views.signal import SignalAccounts
from core.views.whatsapp import WhatsAppAccounts


class ObjectListHtmxTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_superuser(
            username="admin",
            email="admin@example.com",
            password="password123",
        )

    def test_signal_accounts_htmx_without_target_header_does_not_crash(self):
        request = self.factory.get("/services/signal/page/", HTTP_HX_REQUEST="true")
        request.user = self.user
        request.htmx = True

        response = SignalAccounts.as_view()(request, type="page")
        response.render()

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Signal account")

    def test_whatsapp_accounts_page_uses_visible_inline_add_account_panel(self):
        request = self.factory.get("/services/whatsapp/page/", HTTP_HX_REQUEST="true")
        request.user = self.user
        request.htmx = True

        response = WhatsAppAccounts.as_view()(request, type="page")
        response.render()

        self.assertEqual(200, response.status_code)
        self.assertContains(
            response,
            'hx-target="#whatsapp-accounts-account-add-panel"',
            html=False,
        )
        self.assertContains(
            response,
            'id="whatsapp-accounts-account-add-panel"',
            html=False,
        )

    def test_garmin_accounts_page_renders_empty_state(self):
        request = self.factory.get("/services/garmin/page/", HTTP_HX_REQUEST="true")
        request.user = self.user
        request.htmx = True

        response = GarminAccounts.as_view()(request, type="page")

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "No Garmin accounts yet")
        self.assertContains(response, "Garmin email")
        self.assertContains(response, "full Garmin history")
