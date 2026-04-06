from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from core.middleware.authelia import get_authelia_state


def _configured_app_base_url(request) -> str:
    configured = str(getattr(settings, "URL", "") or "").strip()
    if configured:
        parsed = urlsplit(configured)
        if parsed.scheme and parsed.netloc and parsed.hostname != "example.com":
            return urlunsplit(
                (
                    parsed.scheme,
                    parsed.netloc,
                    parsed.path.rstrip("/"),
                    "",
                    "",
                )
            )
    forwarded_proto = (
        str(request.META.get("HTTP_X_FORWARDED_PROTO", "") or "").split(",", 1)[0].strip()
    )
    host = request.get_host()
    hostname = host.partition(":")[0].strip("[]")
    if request.is_secure() or forwarded_proto == "https":
        scheme = "https"
    elif hostname in {"localhost", "127.0.0.1", "::1"}:
        scheme = "http"
    else:
        scheme = "https"
    return urlunsplit((scheme, host, "", "", ""))


def _build_absolute_local_url(request, path: str = "/") -> str:
    parsed = urlsplit(str(path or "").strip() or "/")
    local_path = urlunsplit(("", "", parsed.path or "/", parsed.query, parsed.fragment))
    if not local_path.startswith("/"):
        local_path = f"/{local_path}"
    return f"{_configured_app_base_url(request)}{local_path}"


def _build_absolute_next(request) -> str:
    next_value = str(request.GET.get("next") or "").strip()
    configured_host = urlsplit(str(getattr(settings, "URL", "") or "")).hostname or ""
    allowed_hosts = {request.get_host()}
    if configured_host:
        allowed_hosts.add(configured_host)
    if next_value and url_has_allowed_host_and_scheme(
        next_value,
        allowed_hosts=allowed_hosts,
        require_https=False,
    ):
        parsed = urlsplit(next_value)
        return _build_absolute_local_url(
            request,
            urlunsplit(("", "", parsed.path or "/", parsed.query, parsed.fragment)),
        )
    return _build_absolute_local_url(request, "/")


def build_authelia_redirect_url(request, *, next_url: str | None = None) -> str:
    base_url = str(getattr(settings, "AUTHELIA_AUTH_PORTAL_URL", "") or "").strip()
    if not base_url:
        base_url = "https://auth.zm.is/"
    target = str(next_url or "").strip() or _build_absolute_local_url(request, "/")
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
    template_name = "pages/security-account.html"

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
            },
        )
