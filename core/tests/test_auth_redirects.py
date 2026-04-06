from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(
    URL="https://gather.zm.is",
    AUTHELIA_AUTH_PORTAL_URL="https://auth.zm.is/",
)
class AuthRedirectTests(TestCase):
    def test_login_redirect_uses_https_canonical_return_url(self):
        response = self.client.get(reverse("auth_login"), HTTP_HOST="gather.zm.is")

        self.assertEqual(response.status_code, 302)
        location = response["Location"]
        parsed = urlsplit(location)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "auth.zm.is")
        self.assertEqual(parsed.path, "/")
        self.assertEqual(parse_qs(parsed.query)["rd"], ["https://gather.zm.is/"])

    def test_login_redirect_preserves_relative_next_path_on_https_origin(self):
        response = self.client.get(
            reverse("auth_login"),
            {"next": reverse("security_account")},
            HTTP_HOST="gather.zm.is",
        )

        self.assertEqual(response.status_code, 302)
        rd = parse_qs(urlsplit(response["Location"]).query)["rd"]
        self.assertEqual(rd, ["https://gather.zm.is/settings/security/account/"])

    def test_login_redirect_canonicalizes_same_host_absolute_next_url(self):
        response = self.client.get(
            reverse("auth_login"),
            {"next": "http://gather.zm.is/settings/security/account/?tab=devices"},
            HTTP_HOST="gather.zm.is",
        )

        self.assertEqual(response.status_code, 302)
        rd = parse_qs(urlsplit(response["Location"]).query)["rd"]
        self.assertEqual(rd, ["https://gather.zm.is/settings/security/account/?tab=devices"])

    @override_settings(URL="https://example.com")
    def test_login_redirect_ignores_placeholder_url_setting_for_live_host(self):
        response = self.client.get(
            reverse("auth_login"),
            HTTP_HOST="gather.zm.is",
            HTTP_X_FORWARDED_PROTO="https",
        )

        self.assertEqual(response.status_code, 302)
        rd = parse_qs(urlsplit(response["Location"]).query)["rd"]
        self.assertEqual(rd, ["https://gather.zm.is/"])
