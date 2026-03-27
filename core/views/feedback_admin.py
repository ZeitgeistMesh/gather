from __future__ import annotations

from asgiref.sync import async_to_sync
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from core.gateway import feedback as gateway_feedback
from core.models import GatewayFeedback, OpenCodeSessionLink
from core.views.manage.permissions import SuperUserRequiredMixin
from core.views.opencode import system_agent_settings_row


class GatewayFeedbackAdminPage(SuperUserRequiredMixin, View):
    template_name = "pages/gateway-feedback-admin.html"

    @classmethod
    def build_context(cls):
        feedback_rows = list(
            GatewayFeedback.objects.select_related(
                "user",
                "approved_by",
                "addressed_by",
                "addressed_server",
                "addressed_session",
            ).order_by("status", "-updated_at", "-created_at")[:200]
        )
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
            "configured_server": configured_server,
            "sessions": sessions,
            "now": timezone.now(),
        }

    def get(self, request):
        return render(request, self.template_name, self.build_context())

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
            messages.success(request, f"Approved feedback #{feedback.id}.")
            return redirect("admin_feedback_settings")
        if action == "reject":
            feedback.status = GatewayFeedback.Status.REJECTED
            feedback.save(update_fields=["status", "updated_at"])
            messages.warning(request, f"Rejected feedback #{feedback.id}.")
            return redirect("admin_feedback_settings")
        if action == "address":
            if feedback.status != GatewayFeedback.Status.APPROVED:
                messages.error(request, "Only approved feedback can be addressed.")
                return redirect("admin_feedback_settings")
            configured_server = getattr(
                system_agent_settings_row(), "opencode_server", None
            )
            if configured_server is None:
                messages.error(
                    request,
                    "Set a global OpenCode server in Admin > Agents before addressing feedback.",
                )
                return redirect("admin_feedback_settings")
            session = get_object_or_404(
                OpenCodeSessionLink,
                id=request.POST.get("session_id"),
                server=configured_server,
                active=True,
            )
            rows = async_to_sync(gateway_feedback.address_feedback)(
                feedback,
                operator=request.user,
                server=configured_server,
                session=session,
            )
            messages.success(
                request,
                f"Addressed feedback #{feedback.id} via {configured_server.name} / {session.name}. Returned {len(rows)} line(s).",
            )
            return redirect("admin_feedback_settings")
        messages.error(request, "Unknown action.")
        return redirect("admin_feedback_settings")
