from __future__ import annotations

import json

from django.contrib import messages
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views import View

from core.integrations.garmin import (
    authenticate_garmin_integration,
    disconnect_garmin_integration,
    ensure_default_garmin_definitions,
    provision_garmin_integration,
    sync_garmin_integration_raw,
    validate_garmin_integration,
)
from core.models import GarminIntegration
from core.views.manage.permissions import SuperUserRequiredMixin


def _garmin_status_tag_class(status: str) -> str:
    value = str(status or "").strip()
    if value == GarminIntegration.Status.CONNECTED:
        return "is-success is-light"
    if value == GarminIntegration.Status.CONNECTING:
        return "is-info is-light"
    if value == GarminIntegration.Status.REAUTH_REQUIRED:
        return "is-warning is-light"
    if value == GarminIntegration.Status.SYNC_FAILED:
        return "is-danger is-light"
    return "is-light"


class Garmin(SuperUserRequiredMixin, View):
    template_name = "pages/admin-service-settings.html"
    service = "garmin"
    page_title = "Garmin"
    accounts_url_name = "garmin_accounts"
    service_subtitle = (
        "Manage Garmin Connect accounts, provision Gather groups, and authenticate "
        "through Garmin's live SSO token flow so the full Garmin history available "
        "to each account can land in the existing graphs pipeline."
    )

    def get(self, request):
        return render(
            request,
            self.template_name,
            {
                "service": self.service,
                "service_label": self.page_title,
                "accounts_url_name": self.accounts_url_name,
                "service_subtitle": self.service_subtitle,
            },
        )


class GarminAccounts(SuperUserRequiredMixin, View):
    template_name = "partials/garmin-accounts.html"
    response_template_name = "partials/garmin-accounts-response.html"

    @staticmethod
    def _rows_for_user(user):
        rows = list(
            GarminIntegration.objects.filter(user=user)
            .select_related("group")
            .order_by("display_name", "created_at")
        )
        for row in rows:
            ensure_default_garmin_definitions(row)
            row.group_settings_url = (
                reverse("data_entry_group_settings", kwargs={"group_id": row.group_id})
                if row.group_id
                else ""
            )
            row.status_tag_class = _garmin_status_tag_class(row.status)
            row.metric_count = (
                row.group.definitions.filter(settings__source="garmin").count()
                if row.group_id
                else 0
            )
            row.token_present = bool(
                str((row.session_payload or {}).get("tokenstore") or "").strip()
            )
        return rows

    @staticmethod
    def _base_context(request, *, list_type: str):
        rows = GarminAccounts._rows_for_user(request.user)
        return {
            "service": "garmin",
            "service_label": "Garmin",
            "type": list_type,
            "list_url": reverse("garmin_accounts", kwargs={"type": list_type}),
            "object_list": rows,
            "connected_count": sum(
                1 for row in rows if row.status == GarminIntegration.Status.CONNECTED
            ),
            "group_count": sum(1 for row in rows if row.group_id),
        }

    def render_accounts(self, request, *, list_type: str):
        return render(
            request,
            self.template_name,
            self._base_context(request, list_type=list_type),
        )

    def render_accounts_response(
        self,
        request,
        *,
        list_type: str,
        message_text: str,
        level: int,
    ):
        context = self._base_context(request, list_type=list_type)
        context.update(
            {
                "toast_messages": [
                    {
                        "message": str(message_text or "").strip(),
                        "tags": messages.DEFAULT_TAGS.get(level, "info"),
                    }
                ],
                "oob": True,
            }
        )
        response = render(request, self.response_template_name, context)
        response["HX-Trigger"] = json.dumps({"garmin-accounts-event": True})
        return response

    def get(self, request, *args, **kwargs):
        return self.render_accounts(
            request, list_type=str(kwargs.get("type") or "page")
        )


class GarminAccountAdd(SuperUserRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        list_type = str(kwargs.get("type") or "page")
        account_name = str(request.POST.get("device") or "").strip()
        account_email = str(request.POST.get("email") or "").strip()
        password = str(request.POST.get("password") or "")
        mfa_code = str(request.POST.get("mfa_code") or "").strip()
        accounts_view = GarminAccounts()
        try:
            integration = provision_garmin_integration(
                request.user,
                account_name,
                account_email=account_email,
            )
            if password:
                authenticate_garmin_integration(
                    integration,
                    account_email=account_email,
                    password=password,
                    mfa_code=mfa_code,
                )
                message_text = (
                    f"Garmin account '{integration.display_name}' connected. "
                    f"Gather group '{integration.group.name}' is ready for imports."
                )
            else:
                message_text = (
                    f"Garmin account '{integration.display_name}' prepared. "
                    "Add a password later to complete authentication."
                )
            level = messages.SUCCESS
        except ValueError as exc:
            return accounts_view.render_accounts_response(
                request,
                list_type=list_type,
                message_text=str(exc),
                level=messages.ERROR,
            )
        return accounts_view.render_accounts_response(
            request,
            list_type=list_type,
            message_text=message_text,
            level=level,
        )


class GarminAccountConnect(SuperUserRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        list_type = str(kwargs.get("type") or "page")
        integration = get_object_or_404(
            GarminIntegration,
            id=kwargs.get("pk"),
            user=request.user,
        )
        account_email = str(
            request.POST.get("email")
            or request.POST.get("account_email")
            or integration.account_email
            or ""
        ).strip()
        password = str(request.POST.get("password") or "")
        mfa_code = str(request.POST.get("mfa_code") or "").strip()
        accounts_view = GarminAccounts()
        try:
            authenticate_garmin_integration(
                integration,
                account_email=account_email,
                password=password,
                mfa_code=mfa_code,
            )
        except ValueError as exc:
            return accounts_view.render_accounts_response(
                request,
                list_type=list_type,
                message_text=str(exc),
                level=messages.ERROR,
            )
        return accounts_view.render_accounts_response(
            request,
            list_type=list_type,
            message_text=f"Garmin account '{integration.display_name}' connected.",
            level=messages.SUCCESS,
        )


class GarminAccountValidate(SuperUserRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        list_type = str(kwargs.get("type") or "page")
        integration = get_object_or_404(
            GarminIntegration,
            id=kwargs.get("pk"),
            user=request.user,
        )
        accounts_view = GarminAccounts()
        try:
            validate_garmin_integration(integration)
        except ValueError as exc:
            return accounts_view.render_accounts_response(
                request,
                list_type=list_type,
                message_text=str(exc),
                level=messages.ERROR,
            )
        return accounts_view.render_accounts_response(
            request,
            list_type=list_type,
            message_text=(
                f"Garmin account '{integration.display_name}' session is valid."
            ),
            level=messages.SUCCESS,
        )


class GarminAccountSync(SuperUserRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        list_type = str(kwargs.get("type") or "page")
        integration = get_object_or_404(
            GarminIntegration,
            id=kwargs.get("pk"),
            user=request.user,
        )
        accounts_view = GarminAccounts()
        try:
            result = sync_garmin_integration_raw(integration)
        except ValueError as exc:
            return accounts_view.render_accounts_response(
                request,
                list_type=list_type,
                message_text=str(exc),
                level=messages.ERROR,
            )
        return accounts_view.render_accounts_response(
            request,
            list_type=list_type,
            message_text=(
                f"Garmin raw sync stored {result['created']} new rows, updated "
                f"{result['updated']}, and left {result['unchanged']} unchanged."
                + (
                    f" Removed {len(result.get('deleted_definitions') or [])} empty legacy definitions."
                    if result.get("deleted_definitions")
                    else ""
                )
            ),
            level=messages.SUCCESS,
        )


class GarminAccountDisconnect(SuperUserRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        list_type = str(kwargs.get("type") or "page")
        integration = get_object_or_404(
            GarminIntegration,
            id=kwargs.get("pk"),
            user=request.user,
        )
        disconnect_garmin_integration(integration)
        return GarminAccounts().render_accounts_response(
            request,
            list_type=list_type,
            message_text=(
                f"Garmin account '{integration.display_name}' disconnected. "
                "The Gather group stays in place for existing and future imports."
            ),
            level=messages.SUCCESS,
        )
