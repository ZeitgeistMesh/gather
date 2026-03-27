from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect, render
from django.views import View

from core.models import GatewayFeedback


class HelpSettingsPage(LoginRequiredMixin, View):
    template_name = "pages/help-settings.html"

    def get(self, request):
        recent_feedback = list(
            GatewayFeedback.objects.filter(
                user=request.user,
                source_service="web",
                channel_identifier="settings/help",
            ).order_by("-created_at")[:8]
        )
        return render(
            request,
            self.template_name,
            {
                "recent_feedback": recent_feedback,
            },
        )

    def post(self, request):
        body = str(request.POST.get("feedback") or "").strip()
        if not body:
            messages.error(request, "Write some feedback first.")
            return redirect("help_settings")
        GatewayFeedback.objects.create(
            user=request.user,
            source_service="web",
            channel_identifier="settings/help",
            sender_identifier=str(request.user.username or "").strip(),
            status=GatewayFeedback.Status.SUBMITTED,
            body=body,
            context={
                "origin": "settings_help",
                "path": str(request.path or "").strip(),
                "user_agent": str(request.headers.get("User-Agent") or "").strip(),
                "referer": str(request.headers.get("Referer") or "").strip(),
            },
        )
        messages.success(request, "Feedback submitted. Thank you.")
        return redirect("help_settings")
