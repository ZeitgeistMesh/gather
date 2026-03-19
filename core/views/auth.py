from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from core.middleware.authelia import get_authelia_state


def _build_absolute_next(request) -> str:
    next_value = str(request.GET.get("next") or "").strip()
    if next_value and url_has_allowed_host_and_scheme(
        next_value,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        if next_value.startswith("/"):
            return request.build_absolute_uri(next_value)
        return next_value
    return request.build_absolute_uri("/")


def build_authelia_redirect_url(request, *, next_url: str | None = None) -> str:
    base_url = str(getattr(settings, "AUTHELIA_AUTH_PORTAL_URL", "") or "").strip()
    if not base_url:
        base_url = "https://auth.zm.is/"
    target = str(next_url or "").strip() or request.build_absolute_uri("/")
    parsed = urlsplit(base_url)
    query = [(key, value) for key, value in parse_qsl(parsed.query) if key != "rd"]
    query.append(("rd", target))
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path or "/",
            urlencode(query),
            parsed.fragment,
        )
    )


def _authelia_settings_url(setting_name: str, default_path: str) -> str:
    explicit = str(getattr(settings, setting_name, "") or "").strip()
    if explicit:
        return explicit
    base_url = str(getattr(settings, "AUTHELIA_AUTH_PORTAL_URL", "") or "").strip()
    if not base_url:
        base_url = "https://auth.zm.is/"
    parsed = urlsplit(base_url)
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            default_path,
            "",
            "",
        )
    )


class AutheliaLoginRedirectView(View):
    def get(self, request, *args, **kwargs):
        return redirect(
            build_authelia_redirect_url(request, next_url=_build_absolute_next(request))
        )


class AutheliaSecurityView(LoginRequiredMixin, View):
    template_name = "pages/security-2fa.html"

    def get(self, request, *args, **kwargs):
        auth_state = get_authelia_state(request)
        return render(
            request,
            self.template_name,
            {
                "auth_state": auth_state,
                "authelia_security_url": _authelia_settings_url(
                    "AUTHELIA_SECURITY_SETTINGS_URL",
                    "/settings/security",
                ),
                "authelia_two_factor_url": _authelia_settings_url(
                    "AUTHELIA_TWO_FACTOR_SETTINGS_URL",
                    "/settings/two-factor-authentication",
                ),
            },
        )
