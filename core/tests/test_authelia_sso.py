from __future__ import annotations

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse
from unittest.mock import patch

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
        self.assertEqual(
            bool(getattr(settings, "AUTHELIA_REQUIRE_SECOND_FACTOR", True)),
            bool(session.get(SESSION_SECOND_FACTOR_KEY)),
        )

    def test_unknown_remote_user_does_not_create_session(self):
        response = self.client.get(reverse("home"), HTTP_REMOTE_USER="unknown")
        self.assertEqual(403, response.status_code)
        self.assertNotIn("_auth_user_id", self.client.session)

    @patch("core.middleware.authelia.hub_billing.fetch_entitlements_for_identity")
    def test_granted_remote_user_is_auto_provisioned(self, fetch_entitlements):
        fetch_entitlements.return_value = {
            "ok": True,
            "entitlements": {
                "workspace": {"app_key": "gia", "name": "Gather workspace"},
                "features": [],
            },
        }

        response = self.client.get(
            reverse("home"),
            HTTP_REMOTE_USER="new-user",
            HTTP_REMOTE_EMAIL="new-user@example.com",
            HTTP_REMOTE_NAME="New User",
        )

        self.assertEqual(200, response.status_code)
        created = User.objects.get(username="new-user")
        self.assertEqual("new-user@example.com", created.email)
        self.assertEqual(str(created.pk), self.client.session.get("_auth_user_id"))

    @patch("core.middleware.authelia.hub_billing.fetch_entitlements_for_identity")
    def test_denied_remote_user_sees_access_feedback(self, fetch_entitlements):
        fetch_entitlements.return_value = {
            "ok": False,
            "error": "project_access_denied",
            "project": {"name": "Gather", "url": "https://gather.zm.is/"},
        }

        response = self.client.get(
            reverse("home"),
            HTTP_REMOTE_USER="denied-user",
            HTTP_REMOTE_EMAIL="denied@example.com",
        )

        self.assertEqual(403, response.status_code)
        self.assertContains(
            response, "do not have access to Gather yet", status_code=403
        )
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_remote_user_cgi_variable_bootstraps_session(self):
        response = self.client.get(reverse("home"), REMOTE_USER="m")
        self.assertEqual(200, response.status_code)
        self.assertEqual(str(self.user.pk), self.client.session.get("_auth_user_id"))

    @override_settings(AUTHELIA_AUTO_CREATE_USERS=False)
    @patch("core.middleware.authelia.hub_billing.fetch_entitlements_for_identity")
    def test_auto_create_can_be_disabled_for_entitled_remote_user(
        self, fetch_entitlements
    ):
        fetch_entitlements.return_value = {
            "ok": True,
            "project": {"name": "Gather", "url": "https://gather.zm.is/"},
        }

        response = self.client.get(
            reverse("home"),
            HTTP_REMOTE_USER="new-user",
            HTTP_REMOTE_EMAIL="new-user@example.com",
        )

        self.assertEqual(403, response.status_code)
        self.assertContains(
            response, "does not have a linked local account", status_code=403
        )
        self.assertFalse(User.objects.filter(username="new-user").exists())

    def test_loopback_hosts_are_allowed_for_internal_bridges(self):
        self.assertIn("localhost", settings.ALLOWED_HOSTS)
        self.assertIn("127.0.0.1", settings.ALLOWED_HOSTS)
        self.assertIn("::1", settings.ALLOWED_HOSTS)

    def test_security_page_keeps_authelia_session_when_headers_are_temporarily_absent(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["_auth_source"] = "authelia"
        session["_authelia_username"] = self.user.username
        session["_authelia_second_factor"] = True
        session.save()
        self.client.cookies["authelia_session"] = "present"

        response = self.client.get(reverse("security_account"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Account")

    def test_security_page_reports_authelia_state(self):
        response = self.client.get(
            reverse("security_account"),
            HTTP_REMOTE_USER="m",
            HTTP_REMOTE_GROUPS="admins",
            HTTP_REMOTE_NAME="M",
            HTTP_REMOTE_EMAIL="m@example.com",
        )
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Session protected.")
        self.assertContains(response, "Strong auth required")
        self.assertContains(response, "Strong auth satisfied")
        self.assertContains(response, "m@example.com")
        self.assertContains(response, "https://auth.zm.is/settings/security")
        if getattr(settings, "AUTHELIA_REQUIRE_SECOND_FACTOR", True):
            self.assertContains(response, "Strong-auth requirement satisfied.")
        else:
            self.assertContains(
                response,
                "This app does not currently require stronger authentication.",
            )
