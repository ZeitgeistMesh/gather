from __future__ import annotations

from django.test import RequestFactory, TestCase

from core.models import User
from core.views.signal import SignalAccounts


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
