from __future__ import annotations

from asgiref.sync import async_to_sync
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from core.gateway import feedback as gateway_feedback
from core.models import GatewayFeedback, OpenCodeSessionLink
from core.views.manage.permissions import SuperUserRequiredMixin
from core.views.opencode import system_agent_settings_row


class GatewayFeedbackAdminPage(SuperUserRequiredMixin, View):
    template_name = "pages/gateway-feedback-admin.html"
    list_partial_template_name = "partials/gateway-feedback-admin-list.html"
    list_response_template_name = "partials/gateway-feedback-admin-list-response.html"

    @classmethod
    def feedback_queryset(cls):
        return GatewayFeedback.objects.select_related(
            "user",
            "approved_by",
            "addressed_by",
            "addressed_server",
            "addressed_session",
        ).order_by("-created_at")

    @staticmethod
    def _parse_feedback_id(value):
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    @classmethod
    def build_context(cls, *, active_feedback_id=None):
        feedback_rows = list(cls.feedback_queryset()[:200])
        active_feedback_rows = [
            row
            for row in feedback_rows
            if row.status != GatewayFeedback.Status.REJECTED
        ]
        rejected_feedback_rows = [
            row
            for row in feedback_rows
            if row.status == GatewayFeedback.Status.REJECTED
        ]
        agent_settings = system_agent_settings_row()
        configured_server = getattr(agent_settings, "opencode_server", None)
        sessions = []
        if configured_server is not None:
            sessions = list(
                OpenCodeSessionLink.objects.filter(
                    server=configured_server,
                    active=True,
                )
                .select_related("server", "user")
                .order_by("name", "id")
            )
        return {
            "feedback_rows": feedback_rows,
            "active_feedback_rows": active_feedback_rows,
            "rejected_feedback_rows": rejected_feedback_rows,
            "configured_server": configured_server,
            "sessions": sessions,
            "active_feedback_id": active_feedback_id,
            "now": timezone.now(),
        }

    @staticmethod
    def _submission_text_for_feedback(feedback):
        address_meta = dict(getattr(feedback, "address_meta", {}) or {})
        saved_text = str(address_meta.get("submitted_feedback_text") or "").strip()
        if saved_text:
            return saved_text
        return str(getattr(feedback, "body", "") or "").strip()

    @classmethod
    def _toast_context(cls, message_text: str, *, level: int):
        return {
            "toast_messages": [
                {
                    "message": str(message_text or "").strip(),
                    "tags": messages.DEFAULT_TAGS.get(level, "info"),
                }
            ],
            "oob": True,
        }

    def _render_htmx_list_response(
        self,
        request,
        *,
        message_text: str,
        level: int,
        active_feedback_id=None,
    ):
        context = self.build_context(active_feedback_id=active_feedback_id)
        context.update(self._toast_context(message_text, level=level))
        return render(request, self.list_response_template_name, context)

    def get(self, request):
        active_feedback_id = self._parse_feedback_id(
            request.GET.get("active_feedback_id")
        )
        template_name = (
            self.list_partial_template_name
            if getattr(request, "htmx", False)
            else self.template_name
        )
        return render(
            request,
            template_name,
            self.build_context(active_feedback_id=active_feedback_id),
        )

    def post(self, request):
        action = str(request.POST.get("action") or "").strip()
        feedback = get_object_or_404(
            GatewayFeedback, id=request.POST.get("feedback_id")
        )
        if action == "approve":
            feedback.status = GatewayFeedback.Status.APPROVED
            feedback.approved_by = request.user
            feedback.approved_at = timezone.now()
            feedback.save(
                update_fields=["status", "approved_by", "approved_at", "updated_at"]
            )
            message_text = f"Approved feedback #{feedback.id}."
            if getattr(request, "htmx", False):
                return self._render_htmx_list_response(
                    request,
                    message_text=message_text,
                    level=messages.SUCCESS,
                    active_feedback_id=feedback.id,
                )
            messages.success(request, message_text)
            return redirect(
                f"{reverse('admin_feedback_settings')}?active_feedback_id={feedback.id}"
            )
        if action == "focus":
            if feedback.status != GatewayFeedback.Status.APPROVED:
                message_text = "Only approved feedback can be edited for addressing."
                if getattr(request, "htmx", False):
                    return self._render_htmx_list_response(
                        request,
                        message_text=message_text,
                        level=messages.ERROR,
                        active_feedback_id=feedback.id,
                    )
                messages.error(request, message_text)
                return redirect("admin_feedback_settings")
            message_text = f"Editing feedback #{feedback.id}."
            if getattr(request, "htmx", False):
                return self._render_htmx_list_response(
                    request,
                    message_text=message_text,
                    level=messages.INFO,
                    active_feedback_id=feedback.id,
                )
            messages.info(request, message_text)
            return redirect(
                f"{reverse('admin_feedback_settings')}?active_feedback_id={feedback.id}"
            )
        if action == "reject":
            feedback.status = GatewayFeedback.Status.REJECTED
            feedback.save(update_fields=["status", "updated_at"])
            message_text = f"Rejected feedback #{feedback.id}."
            if getattr(request, "htmx", False):
                return self._render_htmx_list_response(
                    request,
                    message_text=message_text,
                    level=messages.WARNING,
                    active_feedback_id=None,
                )
            messages.warning(request, message_text)
            return redirect("admin_feedback_settings")
        if action == "delete":
            if feedback.status not in {
                GatewayFeedback.Status.REJECTED,
                GatewayFeedback.Status.ADDRESSED,
            }:
                message_text = "Only rejected or addressed feedback can be removed."
                if getattr(request, "htmx", False):
                    return self._render_htmx_list_response(
                        request,
                        message_text=message_text,
                        level=messages.ERROR,
                        active_feedback_id=feedback.id,
                    )
                messages.error(request, message_text)
                return redirect("admin_feedback_settings")
            feedback_id = feedback.id
            feedback_label = str(
                feedback.get_status_display() or feedback.status
            ).lower()
            feedback.delete()
            message_text = f"Removed {feedback_label} feedback #{feedback_id}."
            if getattr(request, "htmx", False):
                return self._render_htmx_list_response(
                    request,
                    message_text=message_text,
                    level=messages.SUCCESS,
                    active_feedback_id=None,
                )
            messages.success(request, message_text)
            return redirect("admin_feedback_settings")
        if action == "address":
            if feedback.status != GatewayFeedback.Status.APPROVED:
                message_text = "Only approved feedback can be addressed."
                if getattr(request, "htmx", False):
                    return self._render_htmx_list_response(
                        request,
                        message_text=message_text,
                        level=messages.ERROR,
                        active_feedback_id=feedback.id,
                    )
                messages.error(request, message_text)
                return redirect("admin_feedback_settings")
            configured_server = getattr(
                system_agent_settings_row(), "opencode_server", None
            )
            if configured_server is None:
                message_text = "Set a global OpenCode server in Admin > Agents before addressing feedback."
                if getattr(request, "htmx", False):
                    return self._render_htmx_list_response(
                        request,
                        message_text=message_text,
                        level=messages.ERROR,
                        active_feedback_id=feedback.id,
                    )
                messages.error(request, message_text)
                return redirect("admin_feedback_settings")
            session = get_object_or_404(
                OpenCodeSessionLink,
                id=request.POST.get("session_id"),
                server=configured_server,
                active=True,
            )
            submission_text = str(
                request.POST.get("submission_text") or feedback.body or ""
            ).strip()
            if not submission_text:
                message_text = (
                    "Add the text you want to submit before addressing feedback."
                )
                if getattr(request, "htmx", False):
                    return self._render_htmx_list_response(
                        request,
                        message_text=message_text,
                        level=messages.ERROR,
                        active_feedback_id=feedback.id,
                    )
                messages.error(request, message_text)
                return redirect("admin_feedback_settings")
            rows = async_to_sync(gateway_feedback.address_feedback)(
                feedback,
                operator=request.user,
                server=configured_server,
                session=session,
                submission_text=submission_text,
            )
            message_text = (
                f"Addressed feedback #{feedback.id} via {configured_server.name} / "
                f"{session.name}. Returned {len(rows)} line(s)."
            )
            if getattr(request, "htmx", False):
                return self._render_htmx_list_response(
                    request,
                    message_text=message_text,
                    level=messages.SUCCESS,
                    active_feedback_id=None,
                )
            messages.success(request, message_text)
            return redirect("admin_feedback_settings")
        message_text = "Unknown action."
        if getattr(request, "htmx", False):
            return self._render_htmx_list_response(
                request,
                message_text=message_text,
                level=messages.ERROR,
            )
        messages.error(request, message_text)
        return redirect("admin_feedback_settings")
