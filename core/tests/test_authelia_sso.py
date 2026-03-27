from __future__ import annotations

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from core.middleware.authelia import (
    SESSION_SECOND_FACTOR_KEY,
    SESSION_SOURCE_AUTHELIA,
    SESSION_SOURCE_KEY,
    SESSION_USERNAME_KEY,
)
from core.models import User


class AutheliaSSOTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="m",
            email="m@example.com",
            password="x",
        )

    def test_remote_user_bootstraps_django_session(self):
        response = self.client.get(
            reverse("home"),
            HTTP_REMOTE_USER="m",
            HTTP_REMOTE_GROUPS="admins,operators",
        )
        self.assertEqual(200, response.status_code)
        session = self.client.session
        self.assertEqual(str(self.user.pk), session.get("_auth_user_id"))
        self.assertEqual(SESSION_SOURCE_AUTHELIA, session.get(SESSION_SOURCE_KEY))
        self.assertEqual("m", session.get(SESSION_USERNAME_KEY))
        self.assertTrue(session.get(SESSION_SECOND_FACTOR_KEY))

    def test_unknown_remote_user_does_not_create_session(self):
        response = self.client.get(reverse("home"), HTTP_REMOTE_USER="unknown")
        self.assertEqual(200, response.status_code)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_remote_user_cgi_variable_bootstraps_session(self):
        response = self.client.get(reverse("home"), REMOTE_USER="m")
        self.assertEqual(200, response.status_code)
        self.assertEqual(str(self.user.pk), self.client.session.get("_auth_user_id"))

    def test_loopback_hosts_are_allowed_for_internal_bridges(self):
        self.assertIn("localhost", settings.ALLOWED_HOSTS)
        self.assertIn("127.0.0.1", settings.ALLOWED_HOSTS)
        self.assertIn("::1", settings.ALLOWED_HOSTS)

    def test_security_page_reports_authelia_state(self):
        response = self.client.get(
            reverse("security_2fa"),
            HTTP_REMOTE_USER="m",
            HTTP_REMOTE_GROUPS="admins",
            HTTP_REMOTE_NAME="M",
            HTTP_REMOTE_EMAIL="m@example.com",
        )
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "This session is protected.")
        self.assertContains(response, "Second factor required")
        self.assertContains(response, "Second factor satisfied")
        self.assertContains(response, "m@example.com")
        self.assertContains(response, "https://auth.zm.is/settings/security")
        self.assertContains(
            response,
            "https://auth.zm.is/settings/two-factor-authentication",
        )
