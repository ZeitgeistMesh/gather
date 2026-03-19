from __future__ import annotations

import json

from asgiref.sync import async_to_sync
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from core.gateway import data_entry as data_entry_gateway
from core.models import DataEntryDefinition, DataEntryRun


class DataEntrySettingsPage(LoginRequiredMixin, View):
    template_name = "pages/data-entry-settings.html"
    partial_template_name = "partials/gatherers/page-shell.html"

    SCHEDULE_PRESETS = (
        ("daily_time", "Every day at a time"),
        ("", "Manual only"),
        ("1m", "Every minute"),
        ("15m", "Every 15 minutes"),
        ("1h", "Every hour"),
        ("custom", "Custom"),
    )

    ENTRY_TYPE_HELP = (
        {
            "label": "Manual Text",
            "details": "Free text. Stays open until you finish with .done.",
        },
        {
            "label": "Manual Text (AI)",
            "details": "Free text with AI enabled on submit by default.",
        },
        {
            "label": "Bullet Points",
            "details": "One bullet point per message. Stays open until you finish with .done.",
        },
        {
            "label": "Bullet Points (AI)",
            "details": "Bullet points with AI enabled on submit by default. Bullet count is preserved.",
        },
        {
            "label": "Integer",
            "details": "Whole numbers only. Saves immediately after one valid value. AI is not available.",
        },
        {
            "label": "Float",
            "details": "Decimal numbers. Saves immediately after one valid value. AI is not available.",
        },
        {
            "label": "Image",
            "details": "Reserved for image capture flow. Not fully built yet.",
        },
        {
            "label": "Video",
            "details": "Reserved for video capture flow. Not fully built yet.",
        },
        {
            "label": "Audio",
            "details": "Reserved for audio capture flow. Not fully built yet.",
        },
    )

    @classmethod
    def _split_schedule(cls, schedule_expression: str) -> tuple[str, str, str, str]:
        value = str(schedule_expression or "").strip()
        preset_values = {item[0] for item in cls.SCHEDULE_PRESETS if item[0]}
        daily_time = data_entry_gateway.parse_daily_time_expression(value)
        if daily_time is not None:
            return "daily_time", "", f"{daily_time.hour:02d}", f"{daily_time.minute:02d}"
        if not value:
            return "", "", "", ""
        if value in preset_values and value != "custom":
            return value, "", "", ""
        return "custom", value, "", ""

    @classmethod
    def _resolve_schedule_expression(cls, request) -> str:
        direct = str(request.POST.get("schedule_expression") or "").strip()
        if direct:
            return direct

        preset = str(request.POST.get("schedule_preset") or "daily_time").strip()
        if preset == "daily_time":
            return data_entry_gateway.format_daily_time_expression(
                request.POST.get("schedule_hour"),
                request.POST.get("schedule_minute"),
            )
        if preset == "custom":
            return str(request.POST.get("schedule_custom") or "").strip()
        return preset

    def _context(self, request):
        definitions = list(
            DataEntryDefinition.objects.filter(user=request.user).order_by("name")
        )
        for row in definitions:
            row.schedule_display = data_entry_gateway.describe_schedule_expression(
                row.schedule_expression
            )
            row.next_due_at = data_entry_gateway.next_due_at_for_definition(row)
            row.entry_count = row.entries.count()
            row.run_count = row.runs.count()
            row.queued_count = row.runs.filter(
                status=DataEntryRun.Status.SCHEDULED,
            ).count()
            (
                row.schedule_preset_value,
                row.schedule_custom_value,
                row.schedule_hour_value,
                row.schedule_minute_value,
            ) = self._split_schedule(row.schedule_expression)
        recent_runs = list(
            DataEntryRun.objects.filter(user=request.user)
            .select_related("definition")
            .order_by("-updated_at")[:20]
        )
        active_run = (
            DataEntryRun.objects.filter(
                user=request.user,
                status__in=data_entry_gateway.ACTIVE_RUN_STATUSES,
            )
            .select_related("definition")
            .order_by("-updated_at")
            .first()
        )
        if active_run is not None:
            active_run.definition.queued_count = active_run.definition.runs.filter(
                status=DataEntryRun.Status.SCHEDULED,
            ).count()
        return {
            "definitions": definitions,
            "recent_runs": recent_runs,
            "active_run": active_run,
            "schedule_examples": ("15m", "2h", "1d", "hourly", "daily"),
            "schedule_presets": self.SCHEDULE_PRESETS,
            "entry_type_choices": DataEntryDefinition.EntryType.choices,
            "entry_type_help": self.ENTRY_TYPE_HELP,
            "now": timezone.now(),
        }

    def get(self, request):
        template_name = (
            self.partial_template_name if getattr(request, "htmx", False) else self.template_name
        )
        return render(request, template_name, self._context(request))

    def _notify_response(self, request, responses, *, level=messages.INFO):
        message_text = "\n".join(str(line) for line in responses if str(line).strip())
        level_name = messages.DEFAULT_TAGS.get(level, "info")
        response = render(
            request,
            "partials/toast-stack.html",
            {
                "toast_messages": [
                    {
                        "message": message_text,
                        "tags": level_name,
                    }
                ],
                "oob": True,
            },
        )
        response["HX-Trigger"] = json.dumps({"gatherersChanged": True})
        return response

    def _emit_result(self, request, result, *, level=messages.INFO, notify_xmpp=False):
        if notify_xmpp:
            async_to_sync(data_entry_gateway.notify_xmpp_user)(
                request.user,
                result.responses,
            )
        if getattr(request, "htmx", False):
            return self._notify_response(request, result.responses, level=level)
        for line in result.responses:
            messages.add_message(request, level, line)
        return redirect("data_entry_settings")

    def post(self, request):
        action = str(request.POST.get("action") or "").strip()
        daily_time_selected = (
            str(request.POST.get("schedule_preset") or "daily_time").strip() == "daily_time"
        )

        if action == "definition_create":
            schedule_expression = self._resolve_schedule_expression(request)
            if daily_time_selected and not schedule_expression:
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        ["Enter a valid daily time."],
                        level=messages.ERROR,
                    )
                messages.error(request, "Enter a valid daily time.")
                return redirect("data_entry_settings")
            result = async_to_sync(data_entry_gateway.create_definition)(
                request.user,
                name=str(request.POST.get("name") or "").strip(),
                entry_type=str(request.POST.get("entry_type") or "").strip(),
                schedule_expression=schedule_expression,
                description=str(request.POST.get("description") or "").strip(),
            )
            return self._emit_result(request, result)

        if action == "definition_toggle":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            definition.active = not bool(definition.active)
            definition.save(update_fields=["active", "updated_at"])
            return self._emit_result(
                request,
                data_entry_gateway.DataEntryActionResult(
                    handled=True,
                    responses=[
                        f"{'Enabled' if definition.active else 'Disabled'} '{definition.name}'."
                    ],
                ),
            )

        if action == "definition_defaults":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            schedule_expression = self._resolve_schedule_expression(request)
            if daily_time_selected and not schedule_expression:
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        ["Enter a valid daily time."],
                        level=messages.ERROR,
                    )
                messages.error(request, "Enter a valid daily time.")
                return redirect("data_entry_settings")
            if schedule_expression and (
                data_entry_gateway.parse_schedule_expression(schedule_expression) is None
            ):
                if getattr(request, "htmx", False):
                    return self._notify_response(
                        request,
                        ["Unknown schedule. Try 15m, 2h, 1d, hourly, or daily."],
                        level=messages.ERROR,
                    )
                messages.error(
                    request,
                    "Unknown schedule. Try 15m, 2h, 1d, hourly, or daily.",
                )
                return redirect("data_entry_settings")
            definition.schedule_expression = schedule_expression
            definition.default_ai_enabled = bool(
                request.POST.get("default_ai_enabled") or ""
            ) and data_entry_gateway.entry_type_supports_ai(definition.entry_type)
            definition.default_prompt = str(
                request.POST.get("default_prompt") or ""
            ).strip()
            definition.description = str(request.POST.get("description") or "").strip()
            definition.save(
                update_fields=[
                    "schedule_expression",
                    "default_ai_enabled",
                    "default_prompt",
                    "description",
                    "updated_at",
                ]
            )
            return self._emit_result(
                request,
                data_entry_gateway.DataEntryActionResult(
                    handled=True,
                    responses=[f"Updated defaults for '{definition.name}'."],
                ),
            )

        if action == "start_now":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.start_run)(
                request.user,
                name=definition.name,
                service="xmpp",
                channel_identifier=data_entry_gateway.xmpp_jid_for_user(request.user),
                sender_identifier=data_entry_gateway.xmpp_jid_for_user(request.user),
            )
            level = messages.SUCCESS
            if any("already active" in str(line).lower() for line in result.responses):
                level = messages.WARNING
            return self._emit_result(request, result, level=level, notify_xmpp=True)

        if action == "dismiss_scheduled":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.dismiss_scheduled_runs)(
                request.user,
                definition=definition,
            )
            return self._emit_result(request, result, notify_xmpp=True)

        if action == "definition_delete":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.delete_definition)(
                request.user,
                name=definition.name,
            )
            return self._emit_result(request, result, level=messages.WARNING, notify_xmpp=True)

        if action == "stop_all":
            definition = get_object_or_404(
                DataEntryDefinition,
                id=request.POST.get("definition_id"),
                user=request.user,
            )
            result = async_to_sync(data_entry_gateway.stop_all_runs)(
                request.user,
                name=definition.name,
            )
            return self._emit_result(request, result, notify_xmpp=True)

        if action == "cancel_active":
            result = async_to_sync(data_entry_gateway.cancel_run)(request.user)
            return self._emit_result(request, result, notify_xmpp=True)

        if getattr(request, "htmx", False):
            return self._notify_response(
                request,
                ["Unknown action."],
                level=messages.ERROR,
            )
        messages.error(request, "Unknown action.")
        return redirect("data_entry_settings")
