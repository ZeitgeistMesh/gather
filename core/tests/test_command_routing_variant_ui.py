from __future__ import annotations

from django.test import TestCase
from django.urls import reverse

from core.models import User


class CommandRoutingRedirectTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="routing-user",
            email="routing@example.com",
            password="x",
        )
        self.client.force_login(self.user)

    def test_command_routing_get_redirects_to_compose_workspace(self):
        response = self.client.get(reverse("command_routing"))
        self.assertEqual(302, response.status_code)
        self.assertEqual(reverse("compose_workspace"), response["Location"])

    def test_command_routing_scoped_redirects_to_compose_page(self):
        response = self.client.get(
            reverse("command_routing"),
            {"service": "signal", "identifier": "+15551230000"},
        )
        self.assertEqual(302, response.status_code)
        self.assertEqual(
            f"{reverse('compose_page')}?service=signal&identifier=%2B15551230000",
            response["Location"],
        )
