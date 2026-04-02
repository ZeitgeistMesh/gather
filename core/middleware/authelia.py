from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model, login, logout
from django.db.models import Q
from django.shortcuts import render
from django.urls import reverse

from core.lib import hub_billing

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


def _name_parts(value: str) -> tuple[str, str]:
    cleaned = _clean(value)
    if not cleaned:
        return "", ""
    parts = cleaned.split()
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def _access_denied_state(
    *,
    remote_user: str,
    remote_email: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    error = _clean(payload.get("error"))
    project = dict(payload.get("project") or {})
    app_name = _clean(project.get("name")) or str(
        getattr(settings, "APP_NAME", "this project") or "this project"
    )
    message = {
        "project_access_denied": f"You are signed in as {remote_user}, but you do not have access to {app_name} yet. Ask an administrator to grant {app_name} access from Hub -> Users.",
        "user_not_found": f"You are signed in as {remote_user}, but Hub does not have a linked local account for {app_name} yet. Ask an administrator to grant access from Hub -> Users.",
        "billing_bridge_unconfigured": f"You are signed in as {remote_user}, but {app_name} cannot verify your project access right now.",
    }.get(
        error,
        f"You are signed in as {remote_user}, but {app_name} could not verify your project access.",
    )
    return {
        "username": remote_user,
        "email": remote_email,
        "error": error or "project_access_denied",
        "message": message,
        "app_name": app_name,
        "app_url": _clean(project.get("url"))
        or str(getattr(settings, "URL", "") or "").strip(),
    }




def _auto_create_enabled() -> bool:
    return bool(getattr(settings, "AUTHELIA_AUTO_CREATE_USERS", True))


def _sync_privileges(user, remote_groups):
    groups = {str(i or '').strip() for i in remote_groups if str(i or '').strip()}
    superuser_groups = {
        str(i or '').strip()
        for i in (getattr(settings, 'GIA_SUPERUSER_GROUPS', []) or [])
        if str(i or '').strip()
    }
    hub_superadmin = False
    payload = hub_billing.fetch_entitlements_for_user(user)
    if isinstance(payload, dict):
        project_access = dict(payload.get('project_access') or {})
        hub_superadmin = bool(project_access.get('is_superadmin'))
    should_be_superuser = bool(groups.intersection(superuser_groups)) or hub_superadmin
    changed = []
    if bool(getattr(user, 'is_superuser', False)) != should_be_superuser:
        user.is_superuser = should_be_superuser
        changed.append('is_superuser')
    if bool(getattr(user, 'is_staff', False)) != should_be_superuser:
        user.is_staff = should_be_superuser
        changed.append('is_staff')
    if changed:
        user.save(update_fields=changed)


def _resolve_user(remote_user: str, remote_email: str, remote_name: str):
    User = get_user_model()
    query = Q(username=remote_user)
    if remote_email:
        query |= Q(email=remote_email)
    user = User.objects.filter(query).order_by("id").first()
    if user is None:
        payload = hub_billing.fetch_entitlements_for_identity(
            username=remote_user,
            email=remote_email,
        )
        if not payload.get("ok"):
            return None, _access_denied_state(
                remote_user=remote_user,
                remote_email=remote_email,
                payload=payload,
            )
        if not _auto_create_enabled():
            return None, _access_denied_state(
                remote_user=remote_user,
                remote_email=remote_email,
                payload={
                    "error": "user_not_found",
                    "project": payload.get("project"),
                },
            )
        first_name, last_name = _name_parts(remote_name)
        user = User.objects.create(
            username=remote_user,
            email=remote_email or f"{remote_user}@users.invalid",
            first_name=first_name,
            last_name=last_name,
            is_active=True,
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])
        return user, None

    changed_fields: list[str] = []
    if remote_email and getattr(user, "email", "") != remote_email:
        user.email = remote_email
        changed_fields.append("email")
    if getattr(user, "username", "") != remote_user:
        user.username = remote_user
        changed_fields.append("username")
    first_name, last_name = _name_parts(remote_name)
    if first_name and getattr(user, "first_name", "") != first_name:
        user.first_name = first_name
        changed_fields.append("first_name")
    if last_name and getattr(user, "last_name", "") != last_name:
        user.last_name = last_name
        changed_fields.append("last_name")
    if changed_fields:
        user.save(update_fields=changed_fields)
    return user, None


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


def _authelia_session_cookie_present(request) -> bool:
    cookie_name = (
        str(
            getattr(settings, "AUTHELIA_SESSION_COOKIE_NAME", "authelia_session") or ""
        ).strip()
        or "authelia_session"
    )
    return bool(_clean(request.COOKIES.get(cookie_name)))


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
        request.authelia_access_denied = None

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
                if _authelia_session_cookie_present(request):
                    request.authelia_state = get_authelia_state(request)
                    return self.get_response(request)
                logout(request)
                clear_authelia_session_state(request)
            request.authelia_state = get_authelia_state(request)
            return self.get_response(request)

        user, access_denied = _resolve_user(remote_user, remote_email, remote_name)
        request.authelia_access_denied = access_denied
        if access_denied is not None:
            if (
                request.user.is_authenticated
                and request.session.get(SESSION_SOURCE_KEY) == SESSION_SOURCE_AUTHELIA
            ):
                logout(request)
                clear_authelia_session_state(request)
            request.authelia_state = get_authelia_state(request)
            if request.path != reverse("logout"):
                return render(
                    request,
                    "pages/project-access-denied.html",
                    {"project_access": access_denied},
                    status=403,
                )
            return self.get_response(request)

        if user is not None and (
            not request.user.is_authenticated or request.user.pk != user.pk
        ):
            user.backend = "django.contrib.auth.backends.ModelBackend"
            login(request, user)

        if user is not None:
            _sync_privileges(user, remote_groups)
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
