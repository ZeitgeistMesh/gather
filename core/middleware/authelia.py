from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model, login, logout

SESSION_SOURCE_KEY = "_auth_source"
SESSION_SOURCE_AUTHELIA = "authelia"
SESSION_USERNAME_KEY = "_authelia_username"
SESSION_GROUPS_KEY = "_authelia_groups"
SESSION_NAME_KEY = "_authelia_name"
SESSION_EMAIL_KEY = "_authelia_email"
SESSION_SECOND_FACTOR_KEY = "_authelia_second_factor"


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _groups(value: Any) -> list[str]:
    raw = _clean(value)
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _meta_value(request, setting_name: str, *fallback_keys: str) -> str:
    candidate_keys = [str(getattr(settings, setting_name, "") or "").strip()]
    candidate_keys.extend(str(key or "").strip() for key in fallback_keys)
    for key in candidate_keys:
        if not key:
            continue
        value = _clean(request.META.get(key))
        if value:
            return value
    return ""


def clear_authelia_session_state(request) -> None:
    for key in (
        SESSION_SOURCE_KEY,
        SESSION_USERNAME_KEY,
        SESSION_GROUPS_KEY,
        SESSION_NAME_KEY,
        SESSION_EMAIL_KEY,
        SESSION_SECOND_FACTOR_KEY,
    ):
        request.session.pop(key, None)


def get_authelia_state(request) -> dict[str, Any]:
    remote_user = _clean(getattr(request, "authelia_remote_user", ""))
    remote_groups = list(getattr(request, "authelia_remote_groups", []) or [])
    remote_name = _clean(getattr(request, "authelia_remote_name", ""))
    remote_email = _clean(getattr(request, "authelia_remote_email", ""))

    session_username = _clean(request.session.get(SESSION_USERNAME_KEY))
    session_groups = _groups(request.session.get(SESSION_GROUPS_KEY))
    session_name = _clean(request.session.get(SESSION_NAME_KEY))
    session_email = _clean(request.session.get(SESSION_EMAIL_KEY))

    headers_present = bool(remote_user)
    known_user = bool(request.user.is_authenticated)
    second_factor_required = bool(
        getattr(settings, "AUTHELIA_REQUIRE_SECOND_FACTOR", True)
    )
    second_factor_satisfied = bool(request.session.get(SESSION_SECOND_FACTOR_KEY))

    return {
        "enabled": bool(getattr(settings, "AUTHELIA_TRUST_HEADERS", True)),
        "headers_present": headers_present,
        "remote_user": remote_user or session_username,
        "remote_groups": remote_groups or session_groups,
        "remote_name": remote_name or session_name,
        "remote_email": remote_email or session_email,
        "known_user": known_user,
        "session_source": _clean(request.session.get(SESSION_SOURCE_KEY)),
        "second_factor_required": second_factor_required,
        "second_factor_satisfied": second_factor_satisfied,
    }


class AutheliaHeaderMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.authelia_remote_user = ""
        request.authelia_remote_groups = []
        request.authelia_remote_name = ""
        request.authelia_remote_email = ""

        if not getattr(settings, "AUTHELIA_TRUST_HEADERS", True):
            request.authelia_state = get_authelia_state(request)
            return self.get_response(request)

        remote_user = _meta_value(request, "AUTHELIA_REMOTE_USER_HEADER", "REMOTE_USER")
        remote_groups = _groups(
            _meta_value(
                request,
                "AUTHELIA_REMOTE_GROUPS_HEADER",
                "REMOTE_GROUPS",
            )
        )
        remote_name = _meta_value(request, "AUTHELIA_REMOTE_NAME_HEADER", "REMOTE_NAME")
        remote_email = _meta_value(
            request, "AUTHELIA_REMOTE_EMAIL_HEADER", "REMOTE_EMAIL"
        )

        request.authelia_remote_user = remote_user
        request.authelia_remote_groups = remote_groups
        request.authelia_remote_name = remote_name
        request.authelia_remote_email = remote_email

        if not remote_user:
            if (
                request.user.is_authenticated
                and request.session.get(SESSION_SOURCE_KEY) == SESSION_SOURCE_AUTHELIA
            ):
                logout(request)
                clear_authelia_session_state(request)
            request.authelia_state = get_authelia_state(request)
            return self.get_response(request)

        User = get_user_model()
        user = User.objects.filter(username=remote_user).first()
        if user is not None and (
            not request.user.is_authenticated or request.user.pk != user.pk
        ):
            user.backend = "django.contrib.auth.backends.ModelBackend"
            login(request, user)

        if user is not None:
            request.session[SESSION_SOURCE_KEY] = SESSION_SOURCE_AUTHELIA
            request.session[SESSION_USERNAME_KEY] = remote_user
            request.session[SESSION_GROUPS_KEY] = ",".join(remote_groups)
            request.session[SESSION_NAME_KEY] = remote_name
            request.session[SESSION_EMAIL_KEY] = remote_email
            request.session[SESSION_SECOND_FACTOR_KEY] = bool(
                getattr(settings, "AUTHELIA_REQUIRE_SECOND_FACTOR", True)
            )

        request.authelia_state = get_authelia_state(request)
        return self.get_response(request)
