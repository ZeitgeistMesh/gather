from __future__ import annotations

from asgiref.sync import async_to_sync
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from core.gateway import data_entry as data_entry_gateway
from core.gateway import opencode_adapter
from core.models import (
    OpenCodeServer,
    OpenCodeSessionLink,
    SystemAgentSettings,
)
from core.views.manage.permissions import SuperUserRequiredMixin


def _normalize_name(value: str) -> str:
    return " ".join(str(value or "").strip().split()).lower()


def system_agent_settings_row():
    row = SystemAgentSettings.objects.order_by("id").first()
    if row is None:
        row = SystemAgentSettings.objects.create()
    return row


class OpenCodeSettingsPage(LoginRequiredMixin, View):
    template_name = "pages/modules-agents-settings.html"

    @classmethod
    def build_context_for_user(cls, user):
        servers = list(OpenCodeServer.objects.filter(user=user).order_by("name", "id"))
        sessions = list(
            OpenCodeSessionLink.objects.filter(user=user)
            .select_related("server")
            .order_by("server__name", "name", "id")
        )
        session_map: dict[int, list[OpenCodeSessionLink]] = {}
        for row in sessions:
            row.definition_count = row.definitions.count()
            row.group_count = row.gather_groups.count()
            session_map.setdefault(int(row.server_id), []).append(row)
        remote_session_map = {}
        for row in servers:
            row.session_rows = session_map.get(int(row.id), [])
            row.remote_session_rows = remote_session_map.get(int(row.id), [])
        return {
            "servers": servers,
            "sessions": sessions,
            "adapter_mode_choices": data_entry_gateway.ADAPTER_MODE_CHOICES,
            "global_agent_settings": system_agent_settings_row(),
        }

    def get(self, request):
        return render(
            request, self.template_name, self.build_context_for_user(request.user)
        )

    def post(self, request):
        action = str(request.POST.get("action") or "").strip()
        if action == "server_create":
            name = " ".join(str(request.POST.get("name") or "").strip().split())
            base_url = str(request.POST.get("base_url") or "").strip()
            if not name or not base_url:
                messages.error(request, "Server name and base URL are required.")
                return redirect("modules_agents_settings")
            OpenCodeServer.objects.update_or_create(
                user=request.user,
                normalized_name=_normalize_name(name),
                defaults={
                    "name": name,
                    "base_url": base_url,
                    "username": str(request.POST.get("username") or "").strip(),
                    "password": str(request.POST.get("password") or "").strip(),
                    "active": True,
                },
            )
            messages.success(request, f"Saved OpenCode server '{name}'.")
            return redirect("modules_agents_settings")

        if action == "session_create":
            server = get_object_or_404(
                OpenCodeServer,
                id=request.POST.get("server_id"),
                user=request.user,
            )
            remote_session_id = str(request.POST.get("remote_session_id") or "").strip()
            name = " ".join(str(request.POST.get("name") or "").strip().split())
            if not remote_session_id:
                messages.error(request, "Session ID is required.")
                return redirect("modules_agents_settings")
            detail = async_to_sync(opencode_adapter.fetch_session_detail)(
                config={
                    "base_url": str(server.base_url or "").strip(),
                    "username": str(server.username or "").strip(),
                    "password": str(server.password or "").strip(),
                },
                session_id=remote_session_id,
            )
            resolved_name = (
                name
                or str(detail.get("name") or "").strip()
                or str(detail.get("title") or "").strip()
                or remote_session_id
            )
            OpenCodeSessionLink.objects.update_or_create(
                user=request.user,
                server=server,
                remote_session_id=remote_session_id,
                defaults={
                    "name": resolved_name,
                    "remote_name": str(detail.get("name") or "").strip(),
                    "metadata": dict(detail or {}),
                    "active": True,
                },
            )
            messages.success(
                request,
                f"Saved session '{resolved_name}' on '{server.name}'.",
            )
            return redirect("modules_agents_settings")

        if action == "session_refresh":
            server = get_object_or_404(
                OpenCodeServer,
                id=request.POST.get("server_id"),
                user=request.user,
            )
            rows = async_to_sync(opencode_adapter.list_sessions)(
                config={
                    "base_url": str(server.base_url or "").strip(),
                    "username": str(server.username or "").strip(),
                    "password": str(server.password or "").strip(),
                }
            )
            saved = 0
            for row in rows:
                remote_session_id = str(
                    row.get("id") or row.get("sessionID") or ""
                ).strip()
                if not remote_session_id:
                    continue
                resolved_name = (
                    str(row.get("name") or "").strip()
                    or str(row.get("title") or "").strip()
                    or remote_session_id
                )
                OpenCodeSessionLink.objects.update_or_create(
                    user=request.user,
                    server=server,
                    remote_session_id=remote_session_id,
                    defaults={
                        "name": resolved_name,
                        "remote_name": str(row.get("name") or "").strip(),
                        "metadata": dict(row or {}),
                        "active": True,
                    },
                )
                saved += 1
            messages.success(
                request,
                f"Fetched {saved} session{'s' if saved != 1 else ''} from '{server.name}'.",
            )
            return redirect("modules_agents_settings")

        if action == "session_delete":
            session = get_object_or_404(
                OpenCodeSessionLink,
                id=request.POST.get("session_id"),
                user=request.user,
            )
            session_name = str(session.name or "").strip()
            session.delete()
            messages.success(request, f"Deleted session '{session_name}'.")
            return redirect("modules_agents_settings")

        if action == "server_delete":
            server = get_object_or_404(
                OpenCodeServer,
                id=request.POST.get("server_id"),
                user=request.user,
            )
            if server.sessions.exists():
                messages.error(
                    request,
                    "Delete linked sessions first before deleting that server.",
                )
                return redirect("modules_agents_settings")
            server_name = str(server.name or "").strip()
            server.delete()
            messages.success(request, f"Deleted server '{server_name}'.")
            return redirect("modules_agents_settings")

        messages.error(request, "Unknown action.")
        return redirect("modules_agents_settings")


class AdminAgentSettingsPage(SuperUserRequiredMixin, View):
    template_name = "pages/admin-agent-settings.html"

    @classmethod
    def build_context(cls):
        settings_row = system_agent_settings_row()
        servers = list(
            OpenCodeServer.objects.select_related("user")
            .filter(active=True)
            .order_by("user__username", "name", "id")
        )
        selected_server = getattr(settings_row, "opencode_server", None)
        sessions = []
        if selected_server is not None:
            sessions = list(
                OpenCodeSessionLink.objects.filter(server=selected_server, active=True)
                .select_related("server", "user")
                .order_by("name", "id")
            )
        return {
            "settings_row": settings_row,
            "servers": servers,
            "selected_server": selected_server,
            "sessions": sessions,
        }

    def get(self, request):
        return render(request, self.template_name, self.build_context())

    def post(self, request):
        action = str(request.POST.get("action") or "").strip()
        settings_row = system_agent_settings_row()
        if action == "set_global_server":
            server = None
            server_id = str(request.POST.get("server_id") or "").strip()
            if server_id:
                server = get_object_or_404(OpenCodeServer, id=server_id, active=True)
            settings_row.opencode_server = server
            settings_row.updated_by = request.user
            settings_row.save(
                update_fields=["opencode_server", "updated_by", "updated_at"]
            )
            if server is None:
                messages.warning(request, "Cleared the global OpenCode server.")
            else:
                messages.success(
                    request,
                    f"Global OpenCode server set to '{server.user.username} / {server.name}'.",
                )
            return redirect("admin_agent_settings")
        messages.error(request, "Unknown action.")
        return redirect("admin_agent_settings")
