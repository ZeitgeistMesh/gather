from __future__ import annotations

import base64
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from core.models import UserXmppSecuritySettings


def _b64url(value: str) -> str:
    return (
        base64.b64encode(value.encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
        .replace("+", "-")
        .replace("/", "_")
    )


@override_settings(XMPP_SECRET="test-secret")
class ProsodyAuthBridgeTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="bridge-user",
            email="bridge@example.com",
            password="unused",
            is_active=True,
        )

    def test_unix_socket_style_isuser_request_is_allowed_without_remote_addr(self):
        response = self.client.get(
            "/internal/prosody/auth/",
            {
                "secret_b64": _b64url("test-secret"),
                "line_b64": _b64url("isuser:bridge-user:zm.is"),
            },
            HTTP_HOST="gather.zm.is",
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual("1\n", response.content.decode())

    def test_non_loopback_tcp_request_is_still_rejected(self):
        response = self.client.get(
            "/internal/prosody/auth/",
            {
                "secret_b64": _b64url("test-secret"),
                "line_b64": _b64url("isuser:bridge-user:zm.is"),
            },
            HTTP_HOST="gather.zm.is",
            REMOTE_ADDR="10.10.10.10",
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual("0\n", response.content.decode())

    def test_app_password_auth_succeeds_without_authelia_firstfactor(self):
        settings_row = UserXmppSecuritySettings.objects.create(user=self.user)
        settings_row.set_xmpp_login_password("correct horse battery")
        settings_row.save(
            update_fields=[
                "xmpp_login_password_hash",
                "xmpp_login_password_set_at",
                "updated_at",
            ]
        )

        with patch(
            "core.views.prosody.ProsodyAuthBridge._authelia_firstfactor_ok",
            return_value=False,
        ):
            response = self.client.get(
                "/internal/prosody/auth/",
                {
                    "secret_b64": _b64url("test-secret"),
                    "line_b64": _b64url(
                        "auth:bridge-user:zm.is:correct horse battery"
                    ),
                },
                HTTP_HOST="gather.zm.is",
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual("1\n", response.content.decode())

    def test_wrong_app_password_is_rejected(self):
        settings_row = UserXmppSecuritySettings.objects.create(user=self.user)
        settings_row.set_xmpp_login_password("correct horse battery")
        settings_row.save(
            update_fields=[
                "xmpp_login_password_hash",
                "xmpp_login_password_set_at",
                "updated_at",
            ]
        )

        with patch(
            "core.views.prosody.ProsodyAuthBridge._authelia_firstfactor_ok",
            return_value=False,
        ):
            response = self.client.get(
                "/internal/prosody/auth/",
                {
                    "secret_b64": _b64url("test-secret"),
                    "line_b64": _b64url("auth:bridge-user:zm.is:nope"),
                },
                HTTP_HOST="gather.zm.is",
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual("0\n", response.content.decode())

    def test_legacy_authelia_password_path_still_works(self):
        with patch(
            "core.views.prosody.ProsodyAuthBridge._authelia_firstfactor_ok",
            return_value=True,
        ):
            response = self.client.get(
                "/internal/prosody/auth/",
                {
                    "secret_b64": _b64url("test-secret"),
                    "line_b64": _b64url("auth:bridge-user:zm.is:legacy-password"),
                },
                HTTP_HOST="gather.zm.is",
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual("1\n", response.content.decode())
