from django.contrib.auth import get_user_model
from django.test import TestCase

from core.models import UserXmppSecuritySettings


class SecurityPageXmppPasswordTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="security-user",
            email="security@example.com",
            password="unused-password",
        )
        self.client.force_login(self.user)

    def test_user_can_set_xmpp_login_password(self):
        response = self.client.post(
            "/settings/security/",
            {
                "xmpp_password_submit": "1",
                "xmpp_password_action": "set",
                "xmpp_password1": "very secure passphrase",
                "xmpp_password2": "very secure passphrase",
            },
        )

        self.assertEqual(302, response.status_code)
        settings_row = UserXmppSecuritySettings.objects.get(user=self.user)
        self.assertTrue(settings_row.has_xmpp_login_password)
        self.assertTrue(
            settings_row.check_xmpp_login_password("very secure passphrase")
        )

    def test_user_can_clear_xmpp_login_password(self):
        settings_row = UserXmppSecuritySettings.objects.create(user=self.user)
        settings_row.set_xmpp_login_password("very secure passphrase")
        settings_row.save(
            update_fields=[
                "xmpp_login_password_hash",
                "xmpp_login_password_set_at",
                "updated_at",
            ]
        )

        response = self.client.post(
            "/settings/security/",
            {
                "xmpp_password_submit": "1",
                "xmpp_password_action": "clear",
            },
        )

        self.assertEqual(302, response.status_code)
        settings_row.refresh_from_db()
        self.assertFalse(settings_row.has_xmpp_login_password)
