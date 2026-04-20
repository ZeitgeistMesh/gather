from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.gateway import data_entry as data_entry_gateway
from core.models import (
    AI,
    BusinessPlanDocument,
    BusinessPlanRevision,
    DataEntryDefinition,
    DataEntryEntry,
    DataEntryEntryTag,
    DataEntryGroup,
    DataEntryRun,
    GarminIntegration,
    GatewayFeedback,
    OpenCodeServer,
    OpenCodeSessionLink,
    SystemAgentSettings,
    UserGatewayProfile,
    User,
)
from core.views.data_entry import DataEntrySettingsPage


class DataEntrySettingsPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "data-entry-settings-user",
            "des@example.com",
            "x",
        )
        self.client.force_login(self.user)

    def _default_group(self):
        self.client.get(reverse("data_entry_settings"))
        return DataEntryGroup.objects.get(user=self.user, normalized_name="default")

    def test_get_page_renders(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
        )
        group = self._default_group()
        response = self.client.get(
            reverse("data_entry_group_settings", kwargs={"group_id": group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Gatherers")
        self.assertContains(response, reverse("encryption_settings"))
        self.assertContains(response, reverse("modules_agents_settings"))
        self.assertContains(response, reverse("gather_graphs"))
        self.assertContains(response, "Manual Text")
        self.assertContains(response, "Hours · 4h")
        self.assertContains(response, "Use")
        self.assertContains(response, ".help")
        self.assertContains(response, "Stop + Pause")
        self.assertContains(response, "AI is not available.")
        self.assertContains(response, "Daily time")
        self.assertContains(response, "Custom")
        self.assertContains(response, "Purge records")
        self.assertNotContains(response, "Custom repeat")
        self.assertNotContains(response, "Capture flow")
        self.assertContains(response, "Persist")
        self.assertContains(response, "Use <code>0</code> for no limit.", html=True)
        self.assertContains(response, "String")
        self.assertContains(response, "OpenCode adaptor")

    @patch("core.views.ais.ai_runner.fetch_provider_models", new_callable=AsyncMock)
    def test_ai_fetch_models_accepts_list_responses(self, mocked_fetch):
        mocked_fetch.return_value = ["gpt-oss-20b", "codestral-latest"]

        response = self.client.post(
            reverse("ai_fetch_models"),
            data=json.dumps(
                {
                    "base_url": "https://api.llm7.io/v1",
                    "api_key": "secret",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            ["gpt-oss-20b", "codestral-latest"],
            response.json()["models"],
        )

    def test_ai_create_saves_openai_compatible_provider(self):
        response = self.client.post(
            reverse("ai_create", kwargs={"type": "modal"}),
            {
                "name": "LLM7",
                "base_url": "https://api.llm7.io/v1",
                "api_key": "secret",
                "model": "gpt-oss-20b",
                "available_models_json": json.dumps(
                    [
                        {"name": "gpt-oss-20b", "provider_model": "gpt-oss-20b"},
                        {
                            "name": "codestral-latest",
                            "provider_model": "codestral-latest",
                        },
                    ]
                ),
            },
        )

        self.assertEqual(200, response.status_code)
        row = AI.objects.get(user=self.user)
        self.assertEqual("LLM7", row.name)
        self.assertEqual("https://api.llm7.io/v1", row.base_url)
        self.assertEqual("gpt-oss-20b", row.model)
        self.assertEqual(
            [
                {"name": "gpt-oss-20b", "provider_model": "gpt-oss-20b"},
                {"name": "codestral-latest", "provider_model": "codestral-latest"},
            ],
            row.available_models,
        )

    def test_ai_models_page_shows_ai_name(self):
        AI.objects.create(
            user=self.user,
            name="Research",
            base_url="https://api.llm7.io/v1",
            model="gpt-oss-20b",
        )

        response = self.client.get(reverse("ai_models"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Research")

    def test_save_defaults_supports_reusable_opencode_session_and_group(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="inbox",
            normalized_name="inbox",
            entry_type=DataEntryDefinition.EntryType.STRING,
        )
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Lab",
            normalized_name="lab",
            base_url="http://127.0.0.1:4096",
        )
        session = OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Main session",
            remote_session_id="sess-1",
        )
        group = DataEntryGroup.objects.create(
            user=self.user,
            name="Inbox",
            normalized_name="inbox",
            opencode_session=session,
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_defaults",
                "definition_id": str(definition.id),
                "schedule_mode": "custom",
                "group_id": str(group.id),
                "opencode_enabled": "1",
                "opencode_session_link_id": str(session.id),
                "opencode_mode": "approval",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition.refresh_from_db()
        self.assertEqual(group.id, definition.group_id)
        self.assertEqual(session.id, definition.opencode_session_id)
        self.assertEqual("opencode", definition.settings["adapter_kind"])
        self.assertEqual("approval", definition.settings["adapter_opencode_mode"])

    @patch(
        "core.views.data_entry.data_entry_gateway.clear_definition_opencode_context",
        new_callable=AsyncMock,
    )
    def test_clear_context_creates_fresh_direct_opencode_session(
        self, mocked_clear_context
    ):
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Lab",
            normalized_name="lab",
            base_url="http://127.0.0.1:4096",
        )
        group_session = OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Shared session",
            remote_session_id="sess-1",
        )
        fresh_session = OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Fresh session",
            remote_session_id="sess-2",
        )
        group = DataEntryGroup.objects.create(
            user=self.user,
            name="Inbox",
            normalized_name="inbox",
            opencode_session=group_session,
        )
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="inbox",
            normalized_name="inbox",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={
                "adapter_kind": "opencode",
                "adapter_opencode_mode": "live",
            },
        )
        mocked_clear_context.return_value = (fresh_session, "sess-2")

        response = self.client.post(
            reverse("data_entry_group_settings", kwargs={"group_id": group.id}),
            {
                "action": "definition_clear_context",
                "definition_id": str(definition.id),
                "current_group_id": str(group.id),
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        mocked_clear_context.assert_awaited_once()
        self.assertContains(response, "Cleared OpenCode context for &#x27;inbox&#x27;.")
        self.assertContains(
            response, "Now linked to fresh session &#x27;Fresh session&#x27;."
        )


class OpenCodeSettingsPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("opencode-user", "open@example.com", "x")
        self.client.force_login(self.user)

    def _default_group(self):
        self.client.get(reverse("data_entry_settings"))
        return DataEntryGroup.objects.get(user=self.user, normalized_name="default")

    @patch(
        "core.views.opencode.opencode_adapter.fetch_session_detail",
        new_callable=AsyncMock,
    )
    def test_can_create_server_and_browse_sessions(self, mocked_detail):
        mocked_detail.return_value = {"id": "sess-1", "name": "Fetched session"}

        response = self.client.post(
            reverse("modules_agents_settings"),
            {
                "action": "server_create",
                "name": "Local lab",
                "base_url": "http://127.0.0.1:4096",
                "username": "opencode",
                "password": "secret",
            },
            follow=True,
        )
        self.assertEqual(200, response.status_code)
        server = OpenCodeServer.objects.get(user=self.user)

        response = self.client.post(
            reverse("modules_agents_settings"),
            {
                "action": "session_create",
                "server_id": str(server.id),
                "remote_session_id": "sess-1",
            },
            follow=True,
        )
        self.assertEqual(200, response.status_code)
        session = OpenCodeSessionLink.objects.get(user=self.user, server=server)
        self.assertEqual("Fetched session", session.name)

        response = self.client.get(reverse("modules_agents_settings"))
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Servers + Session Browser")
        self.assertContains(response, "Fetched session")
        self.assertNotContains(response, "Add Gather Group")
        self.assertNotContains(response, "Gather Groups")

    @patch(
        "core.views.opencode.opencode_adapter.fetch_session_detail",
        new_callable=AsyncMock,
    )
    def test_session_create_uses_title_as_remote_name_fallback(self, mocked_detail):
        mocked_detail.return_value = {"id": "sess-2", "title": "Titled session"}
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {
                "action": "session_create",
                "server_id": str(server.id),
                "remote_session_id": "sess-2",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        session = OpenCodeSessionLink.objects.get(
            user=self.user,
            server=server,
            remote_session_id="sess-2",
        )
        self.assertEqual("Titled session", session.name)
        self.assertEqual("Titled session", session.remote_name)

    @patch(
        "core.views.opencode.opencode_adapter.fetch_session_detail",
        new_callable=AsyncMock,
    )
    def test_session_create_handles_adapter_errors(self, mocked_detail):
        mocked_detail.side_effect = RuntimeError("HTTP 404")
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {
                "action": "session_create",
                "server_id": str(server.id),
                "remote_session_id": "sess-missing",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Could not fetch session")
        self.assertFalse(
            OpenCodeSessionLink.objects.filter(
                user=self.user,
                server=server,
                remote_session_id="sess-missing",
            ).exists()
        )

    @patch(
        "core.views.opencode.opencode_adapter.list_sessions_deep",
        new_callable=AsyncMock,
    )
    def test_can_fetch_sessions_from_saved_server(self, mocked_list_sessions):
        mocked_list_sessions.return_value = [
            {"id": "sess-1", "name": "Conversation A"},
            {"id": "sess-2", "title": "Conversation B"},
        ]
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "session_refresh", "server_id": str(server.id)},
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertTrue(
            OpenCodeSessionLink.objects.filter(
                user=self.user,
                server=server,
                remote_session_id="sess-1",
                name="Conversation A",
            ).exists()
        )
        self.assertTrue(
            OpenCodeSessionLink.objects.filter(
                user=self.user,
                server=server,
                remote_session_id="sess-2",
                name="Conversation B",
                remote_name="Conversation B",
            ).exists()
        )
        self.assertContains(response, "Conversation A")
        self.assertContains(response, "Conversation B")

    @patch(
        "core.views.opencode.opencode_adapter.list_sessions_deep",
        new_callable=AsyncMock,
    )
    def test_fetch_sessions_handles_adapter_errors(self, mocked_list_sessions):
        mocked_list_sessions.side_effect = RuntimeError("HTTP 401")
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "session_refresh", "server_id": str(server.id)},
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Could not fetch sessions from")
        self.assertFalse(OpenCodeSessionLink.objects.filter(user=self.user).exists())

    @patch(
        "core.views.opencode.opencode_adapter.list_sessions_deep",
        new_callable=AsyncMock,
    )
    def test_htmx_fetch_sessions_updates_agents_browser_inline(
        self, mocked_list_sessions
    ):
        mocked_list_sessions.return_value = [
            {"id": "sess-1", "name": "Conversation A"},
        ]
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "session_refresh", "server_id": str(server.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'id="modules-agents-browser"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(response, "Fetched 1 session from")
        self.assertContains(response, "Conversation A")

    @patch(
        "core.views.opencode.opencode_adapter.list_sessions_deep",
        new_callable=AsyncMock,
    )
    def test_htmx_fetch_sessions_returns_inline_error(self, mocked_list_sessions):
        mocked_list_sessions.side_effect = RuntimeError("HTTP 401")
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "session_refresh", "server_id": str(server.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'id="modules-agents-browser"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(response, "Could not fetch sessions from")

    def test_can_delete_session_and_empty_server_from_agents_page(self):
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )
        session = OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Fetched session",
            remote_session_id="sess-1",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "session_delete", "session_id": str(session.id)},
            follow=True,
        )
        self.assertEqual(200, response.status_code)
        self.assertFalse(OpenCodeSessionLink.objects.filter(id=session.id).exists())

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "server_delete", "server_id": str(server.id)},
            follow=True,
        )
        self.assertEqual(200, response.status_code)
        self.assertFalse(OpenCodeServer.objects.filter(id=server.id).exists())

    def test_cannot_delete_server_while_sessions_exist(self):
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )
        OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Fetched session",
            remote_session_id="sess-1",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "server_delete", "server_id": str(server.id)},
            follow=True,
        )
        self.assertEqual(200, response.status_code)
        self.assertTrue(OpenCodeServer.objects.filter(id=server.id).exists())
        self.assertContains(response, "Delete linked sessions first")

    def test_htmx_session_delete_updates_agents_browser_inline(self):
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )
        session = OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Fetched session",
            remote_session_id="sess-1",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "session_delete", "session_id": str(session.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertFalse(OpenCodeSessionLink.objects.filter(id=session.id).exists())
        self.assertContains(response, 'id="modules-agents-browser"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(response, "Deleted session")
        self.assertContains(response, "Fetched session")
        self.assertContains(response, "No sessions linked yet.")
        self.assertNotContains(
            response,
            f'id="modules-agents-session-{session.id}"',
            html=False,
        )

    def test_htmx_server_delete_updates_agents_browser_inline(self):
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "server_delete", "server_id": str(server.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertFalse(OpenCodeServer.objects.filter(id=server.id).exists())
        self.assertContains(response, 'id="modules-agents-browser"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(response, "Deleted server")
        self.assertContains(response, "Local lab")
        self.assertContains(response, "No servers yet.")
        self.assertNotContains(
            response,
            f'id="modules-agents-server-{server.id}"',
            html=False,
        )

    def test_htmx_server_delete_with_sessions_returns_inline_error(self):
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Local lab",
            normalized_name="local lab",
            base_url="http://127.0.0.1:4096",
        )
        OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Fetched session",
            remote_session_id="sess-1",
        )

        response = self.client.post(
            reverse("modules_agents_settings"),
            {"action": "server_delete", "server_id": str(server.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertTrue(OpenCodeServer.objects.filter(id=server.id).exists())
        self.assertContains(response, 'id="modules-agents-browser"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(
            response,
            "Delete linked sessions first before deleting that server.",
        )
        self.assertContains(response, "Fetched session")

    def test_help_page_can_submit_feedback(self):
        response = self.client.post(
            reverse("help_settings"),
            {"feedback": "The help page works."},
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        feedback = GatewayFeedback.objects.get(user=self.user)
        self.assertEqual("web", feedback.source_service)
        self.assertEqual("settings/help", feedback.channel_identifier)

    def test_profile_page_can_save_user_timezone(self):
        response = self.client.post(
            reverse("profile_settings"),
            {
                "disable_animations": "1",
                "timezone": "America/New_York",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.user.refresh_from_db()
        self.assertEqual("America/New_York", self.user.timezone)
        self.assertContains(
            response,
            "Profile, accessibility, and timezone settings saved.",
        )

    def test_admin_agent_settings_can_select_global_server(self):
        admin = User.objects.create_superuser("admin", "admin@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("agent-owner", "owner@example.com", "x")
        server = OpenCodeServer.objects.create(
            user=owner,
            name="Lab",
            normalized_name="lab",
            base_url="http://127.0.0.1:4096",
        )

        response = self.client.post(
            reverse("admin_agent_settings"),
            {"action": "set_global_server", "server_id": str(server.id)},
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        settings_row = SystemAgentSettings.objects.get()
        self.assertEqual(server.id, settings_row.opencode_server_id)

    def test_admin_feedback_page_uses_sessions_from_global_server_only(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        server = OpenCodeServer.objects.create(
            user=owner,
            name="Lab",
            normalized_name="lab",
            base_url="http://127.0.0.1:4096",
        )
        session = OpenCodeSessionLink.objects.create(
            user=owner,
            server=server,
            name="Primary",
            remote_session_id="sess-1",
        )
        SystemAgentSettings.objects.create(opencode_server=server, updated_by=admin)
        GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.APPROVED,
            body="Investigate it",
        )

        response = self.client.get(reverse("admin_feedback_settings"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Feedback from Users")
        self.assertContains(response, "Primary")
        self.assertNotContains(response, "Select server")

    def test_admin_feedback_page_htmx_approve_updates_card_inline(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        feedback = GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.SUBMITTED,
            body="Investigate it",
        )

        response = self.client.post(
            reverse("admin_feedback_settings"),
            {"action": "approve", "feedback_id": str(feedback.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        feedback.refresh_from_db()
        self.assertEqual(GatewayFeedback.Status.APPROVED, feedback.status)
        self.assertContains(response, 'id="gateway-feedback-list"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(response, f"Approved feedback #{feedback.id}.")
        self.assertContains(response, "approved")

    def test_admin_feedback_page_approve_only_enables_address_form_for_target_card(
        self,
    ):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        server = OpenCodeServer.objects.create(
            user=owner,
            name="Lab",
            normalized_name="lab",
            base_url="http://127.0.0.1:4096",
        )
        OpenCodeSessionLink.objects.create(
            user=owner,
            server=server,
            name="Primary",
            remote_session_id="sess-1",
        )
        SystemAgentSettings.objects.create(opencode_server=server, updated_by=admin)
        first = GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.SUBMITTED,
            body="First",
        )
        GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.SUBMITTED,
            body="Second",
        )

        response = self.client.post(
            reverse("admin_feedback_settings"),
            {"action": "approve", "feedback_id": str(first.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        html = response.content.decode("utf-8")
        self.assertIn(f'id="gateway-feedback-card-{first.id}"', html)
        self.assertEqual(1, html.count('name="submission_text" rows="8" disabled'))

    def test_admin_feedback_page_focus_activates_single_approved_card(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        server = OpenCodeServer.objects.create(
            user=owner,
            name="Lab",
            normalized_name="lab",
            base_url="http://127.0.0.1:4096",
        )
        OpenCodeSessionLink.objects.create(
            user=owner,
            server=server,
            name="Primary",
            remote_session_id="sess-1",
        )
        SystemAgentSettings.objects.create(opencode_server=server, updated_by=admin)
        first = GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.APPROVED,
            body="First",
        )
        second = GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.APPROVED,
            body="Second",
        )

        initial = self.client.get(reverse("admin_feedback_settings"))

        self.assertEqual(200, initial.status_code)
        initial_html = initial.content.decode("utf-8")
        self.assertEqual(
            2, initial_html.count('name="submission_text" rows="8" disabled')
        )

        response = self.client.post(
            reverse("admin_feedback_settings"),
            {"action": "focus", "feedback_id": str(second.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        html = response.content.decode("utf-8")
        self.assertIn(f'id="gateway-feedback-card-{first.id}"', html)
        self.assertIn(f'id="gateway-feedback-card-{second.id}"', html)
        self.assertEqual(1, html.count('name="submission_text" rows="8" disabled'))

    def test_admin_feedback_page_uses_theme_aware_feedback_panels(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.SUBMITTED,
            body="Theme check",
            context={"source": "web"},
        )

        response = self.client.get(reverse("admin_feedback_settings"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "gia-feedback-pre")
        self.assertNotContains(response, "#f7f7f7")

    @patch(
        "core.gateway.feedback.opencode_adapter.submit_message",
        new_callable=AsyncMock,
    )
    def test_admin_feedback_page_htmx_address_updates_card_inline(
        self, mocked_submit_message
    ):
        mocked_submit_message.return_value = [
            "Likely root cause: gateway feedback admin still posts full-page forms.",
            "Files: core/views/feedback_admin.py",
        ]
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        server = OpenCodeServer.objects.create(
            user=owner,
            name="Lab",
            normalized_name="lab",
            base_url="http://127.0.0.1:4096",
        )
        session = OpenCodeSessionLink.objects.create(
            user=owner,
            server=server,
            name="Primary",
            remote_session_id="sess-1",
        )
        SystemAgentSettings.objects.create(opencode_server=server, updated_by=admin)
        feedback = GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.APPROVED,
            body="Investigate it",
        )

        response = self.client.post(
            reverse("admin_feedback_settings"),
            {
                "action": "address",
                "feedback_id": str(feedback.id),
                "session_id": str(session.id),
                "submission_text": "Investigate it deeply and implement the HTMX fix.",
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        feedback.refresh_from_db()
        self.assertEqual(GatewayFeedback.Status.ADDRESSED, feedback.status)
        self.assertEqual(session.id, feedback.addressed_session_id)
        _args, kwargs = mocked_submit_message.await_args
        prompt = str(kwargs.get("prompt") or "")
        self.assertIn("Implement the following:", prompt)
        self.assertIn(
            "Investigate it deeply and implement the HTMX fix.",
            prompt,
        )
        self.assertNotIn("Captured context:", prompt)
        self.assertContains(response, 'id="gateway-feedback-list"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(response, "Addressed Output")
        self.assertContains(
            response,
            "Likely root cause: gateway feedback admin still posts full-page forms.",
        )
        self.assertContains(
            response,
            f"Addressed feedback #{feedback.id} via Lab / Primary. Returned 2 line(s).",
        )
        feedback.refresh_from_db()
        self.assertEqual(
            "Investigate it deeply and implement the HTMX fix.",
            feedback.address_meta.get("submitted_feedback_text"),
        )

    def test_admin_feedback_page_separates_rejected_feedback(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.SUBMITTED,
            body="Queue item",
        )
        GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.REJECTED,
            body="Rejected item",
        )

        response = self.client.get(reverse("admin_feedback_settings"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Review Queue")
        self.assertContains(response, "Rejected")
        self.assertContains(response, "Remove Rejected")

    def test_admin_feedback_page_shows_remove_for_addressed_feedback(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.ADDRESSED,
            body="Done item",
            addressed_output="Implemented.",
        )

        response = self.client.get(reverse("admin_feedback_settings"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Remove Addressed")

    def test_admin_feedback_page_htmx_reject_moves_feedback_to_rejected_section(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        feedback = GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.SUBMITTED,
            body="Investigate it",
        )

        response = self.client.post(
            reverse("admin_feedback_settings"),
            {"action": "reject", "feedback_id": str(feedback.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        feedback.refresh_from_db()
        self.assertEqual(GatewayFeedback.Status.REJECTED, feedback.status)
        self.assertContains(response, 'id="gateway-feedback-list"', html=False)
        self.assertContains(response, "Rejected")
        self.assertContains(response, "Remove Rejected")
        self.assertContains(response, f"Rejected feedback #{feedback.id}.")

    def test_admin_feedback_page_htmx_delete_removes_rejected_feedback(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        feedback = GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.REJECTED,
            body="Rejected item",
        )

        response = self.client.post(
            reverse("admin_feedback_settings"),
            {"action": "delete", "feedback_id": str(feedback.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertFalse(GatewayFeedback.objects.filter(id=feedback.id).exists())
        self.assertContains(response, 'id="gateway-feedback-list"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(response, "Removed rejected feedback")
        self.assertNotContains(response, "Rejected item")

    def test_admin_feedback_page_htmx_delete_removes_addressed_feedback(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(admin)
        owner = User.objects.create_user("owner", "owner@example.com", "x")
        feedback = GatewayFeedback.objects.create(
            user=owner,
            status=GatewayFeedback.Status.ADDRESSED,
            body="Done item",
            addressed_output="Implemented.",
        )

        response = self.client.post(
            reverse("admin_feedback_settings"),
            {"action": "delete", "feedback_id": str(feedback.id)},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertFalse(GatewayFeedback.objects.filter(id=feedback.id).exists())
        self.assertContains(response, 'id="gateway-feedback-list"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertContains(response, "Removed addressed feedback")
        self.assertNotContains(response, "Done item")

    def test_post_create_definition(self):
        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_create",
                "name": "pushups",
                "entry_type": "float",
                "schedule_expression": "1d",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition = DataEntryDefinition.objects.get(user=self.user)
        self.assertEqual("pushups", definition.normalized_name)
        self.assertEqual("every 1 day", definition.schedule_expression)

    def test_manual_only_gatherer_shows_manual_badge(self):
        DataEntryDefinition.objects.create(
            user=self.user,
            name="workout",
            normalized_name="workout",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
            schedule_expression="",
            active=True,
        )

        group = self._default_group()
        response = self.client.get(
            reverse("data_entry_group_settings", kwargs={"group_id": group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(
            response, '<span class="tag is-link is-light">Manual</span>', html=True
        )

    def test_post_create_definition_supports_persist_defaults(self):
        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_create",
                "name": "journal",
                "entry_type": "manual_text",
                "schedule_expression": "1d",
                "persist_enabled": "1",
                "persist_amount": "0",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition = DataEntryDefinition.objects.get(user=self.user)
        self.assertTrue(definition.settings["persist_enabled"])
        self.assertEqual(0, definition.settings["persist_amount"])

    def test_post_create_definition_supports_ocr_defaults(self):
        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_create",
                "name": "receipts",
                "entry_type": "string",
                "schedule_expression": "1d",
                "ocr_enabled": "1",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition = DataEntryDefinition.objects.get(user=self.user)
        self.assertTrue(definition.settings["ocr_enabled"])

    def test_post_create_image_definition_does_not_enable_ocr(self):
        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_create",
                "name": "photos",
                "entry_type": "image",
                "schedule_expression": "1d",
                "ocr_enabled": "1",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition = DataEntryDefinition.objects.get(user=self.user)
        self.assertFalse(definition.settings["ocr_enabled"])

    def test_post_create_definition_rejects_invalid_persist_amount(self):
        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_create",
                "name": "journal",
                "entry_type": "manual_text",
                "schedule_expression": "1d",
                "persist_enabled": "1",
                "persist_amount": "-3",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(
            response, "Persist amount must be a whole number 0 or greater."
        )
        self.assertFalse(DataEntryDefinition.objects.filter(user=self.user).exists())

    def test_post_create_definition_supports_prompt_and_ai_defaults(self):
        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_create",
                "name": "journal",
                "entry_type": "manual_text",
                "schedule_expression": "1d",
                "description": "Evening reflection",
                "default_prompt": "Summarise the main threads.",
                "default_ai_enabled": "1",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition = DataEntryDefinition.objects.get(user=self.user)
        self.assertEqual("Evening reflection", definition.description)
        self.assertEqual("Summarise the main threads.", definition.default_prompt)
        self.assertTrue(definition.default_ai_enabled)

    def test_htmx_create_definition_returns_notify_and_trigger(self):
        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_create",
                "name": "pushups",
                "entry_type": "float",
                "schedule_expression": "1d",
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'id="gia-toast-stack"', html=False)
        self.assertContains(response, 'hx-swap-oob="outerHTML"', html=False)
        self.assertEqual('{"gatherersChanged": true}', response["HX-Trigger"])
        self.assertContains(
            response, "Created gatherer &#x27;pushups&#x27; (Float).", html=False
        )

    @patch(
        "core.views.data_entry.data_entry_gateway.notify_xmpp_user",
        new_callable=AsyncMock,
    )
    def test_start_now_creates_run(self, mocked_notify_xmpp_user):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "start_now",
                "definition_id": str(definition.id),
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        run = DataEntryRun.objects.get(user=self.user, definition=definition)
        self.assertEqual(DataEntryRun.Status.COLLECTING, run.status)
        self.assertEqual("xmpp", run.service)
        mocked_notify_xmpp_user.assert_awaited_once()

    @patch(
        "core.views.data_entry.data_entry_gateway.notify_xmpp_user",
        new_callable=AsyncMock,
    )
    def test_cancel_active_notifies_xmpp(self, mocked_notify_xmpp_user):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "cancel_active",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        run = DataEntryRun.objects.get(user=self.user, definition=definition)
        self.assertEqual(DataEntryRun.Status.CANCELLED, run.status)
        mocked_notify_xmpp_user.assert_awaited_once()

    @patch(
        "core.views.data_entry.data_entry_gateway.notify_xmpp_user",
        new_callable=AsyncMock,
    )
    def test_stop_all_notifies_xmpp_and_clears_backlog(self, mocked_notify_xmpp_user):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            schedule_expression="1m",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "stop_all",
                "definition_id": str(definition.id),
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            0,
            DataEntryRun.objects.filter(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.SCHEDULED,
            ).count(),
        )
        definition.refresh_from_db()
        self.assertFalse(definition.active)
        mocked_notify_xmpp_user.assert_awaited_once()

    def test_settings_nav_includes_data_entry(self):
        response = self.client.get(reverse("data_entry_settings"), follow=True)

        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Gather", settings_nav["title"])
        labels = [str(item["label"]) for item in settings_nav["tabs"]]
        self.assertIn("Gatherers", labels)
        self.assertIn("Graphs", labels)

    def test_new_settings_slug_redirects_from_legacy_path(self):
        response = self.client.get("/settings/data-entry/")
        self.assertEqual(302, response.status_code)
        self.assertEqual(reverse("data_entry_settings"), response["Location"])

    def test_gather_routes_use_top_level_paths(self):
        self.assertEqual("/gather/", reverse("data_entry_settings"))
        self.assertEqual("/gather/groups/", reverse("data_entry_group_index"))
        self.assertEqual("/gather/graphs/", reverse("gather_graphs"))

        response = self.client.get("/settings/gather/")
        self.assertEqual(302, response.status_code)
        self.assertEqual("/gather/", response["Location"])

        response = self.client.get("/settings/gather/graphs/")
        self.assertEqual(302, response.status_code)
        self.assertEqual("/gather/graphs/", response["Location"])

    def test_root_redirects_to_default_group_when_only_default_exists(self):
        response = self.client.get(reverse("data_entry_settings"))

        group = DataEntryGroup.objects.get(user=self.user, normalized_name="default")
        self.assertEqual(302, response.status_code)
        self.assertEqual(
            reverse("data_entry_group_settings", kwargs={"group_id": group.id}),
            response["Location"],
        )

    def test_root_shows_group_picker_when_multiple_groups_exist(self):
        default_group = self._default_group()
        DataEntryGroup.objects.create(
            user=self.user,
            name="Work",
            normalized_name="work",
        )

        response = self.client.get(reverse("data_entry_settings"))

        self.assertEqual(200, response.status_code)
        body = response.content.decode()
        self.assertIn("Your Groups", body)
        self.assertIn(default_group.name, body)
        self.assertIn("Work", body)

    def test_group_page_only_shows_gatherers_for_current_group(self):
        default_group = self._default_group()
        other_group = DataEntryGroup.objects.create(
            user=self.user,
            name="Work",
            normalized_name="work",
        )
        DataEntryDefinition.objects.create(
            user=self.user,
            group=default_group,
            name="home journal",
            normalized_name="home journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        DataEntryDefinition.objects.create(
            user=self.user,
            group=other_group,
            name="work journal",
            normalized_name="work journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )

        response = self.client.get(
            reverse("data_entry_group_settings", kwargs={"group_id": other_group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "work journal")
        self.assertNotContains(response, "home journal")

    def test_group_data_page_shows_original_and_ai_text(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
            transformed_text="ai text",
        )

        response = self.client.get(
            reverse("data_entry_group_data", kwargs={"group_id": group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Original")
        self.assertContains(response, "AI")
        self.assertContains(response, "raw text")
        self.assertContains(response, "ai text")

    def test_group_data_page_uses_theme_aware_content_blocks(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
            transformed_text="ai text",
        )

        response = self.client.get(
            reverse("data_entry_group_data", kwargs={"group_id": group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "gia-readable-surface")
        self.assertContains(response, "gia-readable-pre")
        self.assertNotContains(response, "#f7f7f7")

    def test_group_data_page_search_matches_tags(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        other_run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        tagged_entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
            transformed_text="ai text",
        )
        other_entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=other_run,
            original_text="other text",
            transformed_text="other ai text",
        )
        DataEntryEntryTag.objects.create(
            user=self.user,
            entry=tagged_entry,
            name="brief snapshot",
            normalized_name="brief snapshot",
            content_variant=DataEntryEntryTag.ContentVariant.TRANSFORMED,
        )

        response = self.client.get(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {"q": "brief snapshot"},
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "raw text")
        self.assertNotContains(response, "other text")

    def test_group_data_page_search_label_mentions_tags(self):
        group = self._default_group()

        response = self.client.get(
            reverse("data_entry_group_data", kwargs={"group_id": group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Search gatherers and tags")
        self.assertContains(response, "Start typing a gatherer or tag")

    def test_group_data_page_can_filter_to_one_gatherer(self):
        group = self._default_group()
        weight = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="Weight",
            normalized_name="weight",
            entry_type=DataEntryDefinition.EntryType.FLOAT,
        )
        mood = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="Mood",
            normalized_name="mood",
            entry_type=DataEntryDefinition.EntryType.STRING,
        )
        weight_run = DataEntryRun.objects.create(
            user=self.user,
            definition=weight,
            status=DataEntryRun.Status.SUBMITTED,
        )
        mood_run = DataEntryRun.objects.create(
            user=self.user,
            definition=mood,
            status=DataEntryRun.Status.SUBMITTED,
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=weight,
            run=weight_run,
            original_text="80.5",
            transformed_text="80.5",
            structured_payload={"value": 80.5},
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=mood,
            run=mood_run,
            original_text="focused",
            transformed_text="focused",
            structured_payload={"text": "focused"},
        )

        response = self.client.get(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {"definition": str(weight.id)},
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Weight")
        self.assertContains(response, "80.5")
        self.assertNotContains(response, "focused")

    def test_group_data_page_paginates_entries(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="Weight",
            normalized_name="weight",
            entry_type=DataEntryDefinition.EntryType.FLOAT,
        )
        for index in range(30):
            run = DataEntryRun.objects.create(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.SUBMITTED,
            )
            DataEntryEntry.objects.create(
                user=self.user,
                definition=definition,
                run=run,
                original_text=str(index),
                transformed_text=str(index),
                structured_payload={"value": float(index)},
            )

        response = self.client.get(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {"page": "2"},
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "pagination")
        self.assertContains(response, "Previous")
        self.assertContains(response, "Next")

    def test_group_data_page_renders_parsed_garmin_summary_above_raw(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="Garmin Weight Measurements",
            normalized_name="garmin weight measurements",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={
                "graph_schema": {
                    "default_field": "weight",
                    "fields": [
                        {
                            "key": "weight",
                            "label": "Weight",
                            "path": "summary.weight",
                            "scale": 0.001,
                            "unit": "kg",
                        },
                        {
                            "key": "body_fat",
                            "label": "Body Fat",
                            "path": "summary.body_fat",
                            "unit": "%",
                        },
                    ],
                }
            },
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text='{"weight": 73750.0}',
            transformed_text='{"weight": 73750.0}',
            structured_payload={
                "source": "garmin",
                "summary": {"weight": 73750.0, "body_fat": 16.2},
                "raw": {"sourceType": "INDEX_SCALE"},
                "source_date": "2024-04-20",
                "measured_at": "2024-04-20T09:18:33+00:00",
            },
        )

        response = self.client.get(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {"definition": str(definition.id)},
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Parsed")
        self.assertContains(response, "Weight")
        self.assertContains(response, "73.75 kg")
        self.assertContains(response, "Body Fat")
        self.assertContains(response, "16.2 %")
        self.assertContains(response, "Raw")

    def test_can_tag_data_entry_from_group_data_page(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
            transformed_text="ai text",
        )

        response = self.client.post(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {
                "action": "tag_entry",
                "entry_id": str(entry.id),
                "tag_name": "brief",
                "content_variant": "transformed",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        tag = DataEntryEntryTag.objects.get(user=self.user, normalized_name="brief")
        self.assertEqual(entry.id, tag.entry_id)
        self.assertEqual(
            DataEntryEntryTag.ContentVariant.TRANSFORMED, tag.content_variant
        )
        self.assertContains(response, "brief")

    def test_can_remove_tag_from_group_data_page(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
        )
        tag = DataEntryEntryTag.objects.create(
            user=self.user,
            entry=entry,
            name="brief",
            normalized_name="brief",
            content_variant=DataEntryEntryTag.ContentVariant.ORIGINAL,
        )

        response = self.client.post(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {
                "action": "delete_tag",
                "tag_id": str(tag.id),
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertFalse(DataEntryEntryTag.objects.filter(id=tag.id).exists())
        self.assertNotContains(response, "brief · Original")

    def test_can_edit_saved_group_data_from_group_data_page(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
            transformed_text="ai text",
            structured_payload={"text": "raw text", "transformed_text": "ai text"},
        )

        response = self.client.post(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {
                "action": "update_entry",
                "entry_id": str(entry.id),
                "original_text": "updated raw",
                "transformed_text": "updated ai",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        entry.refresh_from_db()
        self.assertEqual("updated raw", entry.original_text)
        self.assertEqual("updated ai", entry.transformed_text)
        self.assertEqual(
            {"text": "updated raw", "transformed_text": "updated ai"},
            entry.structured_payload,
        )
        self.assertContains(response, "Updated gather data.")

    def test_group_data_edit_htmx_returns_toast_and_refresh_trigger(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
            transformed_text="ai text",
            structured_payload={"text": "raw text", "transformed_text": "ai text"},
        )

        response = self.client.post(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {
                "action": "update_entry",
                "entry_id": str(entry.id),
                "original_text": "updated raw",
                "transformed_text": "updated ai",
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertJSONEqual(response["HX-Trigger"], {"dataChanged": True})
        self.assertContains(response, "hx-swap-oob=")
        self.assertContains(response, "Updated gather data.")
        entry.refresh_from_db()
        self.assertEqual("updated raw", entry.original_text)
        self.assertEqual("updated ai", entry.transformed_text)

    def test_group_data_tag_htmx_returns_toast_and_refresh_trigger(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
            transformed_text="ai text",
        )

        response = self.client.post(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {
                "action": "tag_entry",
                "entry_id": str(entry.id),
                "tag_name": "brief",
                "content_variant": "transformed",
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertJSONEqual(response["HX-Trigger"], {"dataChanged": True})
        self.assertContains(response, "Saved tag &#x27;brief&#x27;.")
        self.assertTrue(
            DataEntryEntryTag.objects.filter(
                user=self.user,
                entry=entry,
                normalized_name="brief",
            ).exists()
        )

    def test_group_data_delete_tag_htmx_returns_toast_and_refresh_trigger(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="raw text",
        )
        tag = DataEntryEntryTag.objects.create(
            user=self.user,
            entry=entry,
            name="brief",
            normalized_name="brief",
            content_variant=DataEntryEntryTag.ContentVariant.ORIGINAL,
        )

        response = self.client.post(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {
                "action": "delete_tag",
                "tag_id": str(tag.id),
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertJSONEqual(response["HX-Trigger"], {"dataChanged": True})
        self.assertContains(response, "Removed tag &#x27;brief&#x27;.")
        self.assertFalse(DataEntryEntryTag.objects.filter(id=tag.id).exists())

    def test_group_data_edit_rejects_unrecognized_boolean_values(self):
        group = self._default_group()
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="consent",
            normalized_name="consent",
            entry_type=DataEntryDefinition.EntryType.BOOLEAN,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="yes",
            transformed_text="yes",
            structured_payload={"value": True},
        )

        response = self.client.post(
            reverse("data_entry_group_data", kwargs={"group_id": group.id}),
            {
                "action": "update_entry",
                "entry_id": str(entry.id),
                "original_text": "hi",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        entry.refresh_from_db()
        self.assertEqual("yes", entry.original_text)
        self.assertEqual({"value": True}, entry.structured_payload)
        self.assertContains(
            response,
            "Expected a boolean value. Try yes/no, y/n, true/false, on/off, or 1/0.",
        )

    def test_can_add_gather_group_from_gather_root(self):
        self._default_group()

        response = self.client.post(
            reverse("data_entry_settings"),
            {"action": "group_create", "name": "Travel"},
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertTrue(
            DataEntryGroup.objects.filter(
                user=self.user, normalized_name="travel"
            ).exists()
        )
        self.assertContains(response, "Gather Groups")
        self.assertContains(response, "Travel")

    def test_graphs_page_renders(self):
        DataEntryDefinition.objects.create(
            user=self.user,
            name="pushups",
            normalized_name="pushups",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
        )
        response = self.client.get(reverse("gather_graphs"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "grid-stack-main")
        self.assertContains(response, reverse("gather_graphs_launcher_widget"))
        self.assertContains(response, reverse("gather_graphs_viewer_widget"))
        self.assertContains(response, reverse("gather_graphs_setup_widget"))
        launcher = self.client.get(reverse("gather_graphs_launcher_widget"))
        self.assertEqual(200, launcher.status_code)
        self.assertContains(launcher, "Daily bars")
        self.assertContains(launcher, "Hourly bars")
        self.assertContains(launcher, "Weekly bars")
        self.assertContains(launcher, "Weekday bars")
        self.assertContains(launcher, "Rolling average")
        self.assertContains(launcher, reverse("gather_graphs_create_widget"))
        self.assertContains(launcher, reverse("gather_graphs_manage_widget"))
        self.assertContains(
            launcher,
            f'data-gather-chart-endpoint="{reverse("gather_graphs_chart_widget")}"',
            html=False,
        )

    def test_graph_setup_widget_renders_setup_cards(self):
        response = self.client.get(reverse("gather_graphs_setup_widget"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Add gatherer")
        self.assertContains(response, "Manage gatherers")
        self.assertContains(response, "data-gather-graphs-setup", html=False)

    def test_graph_create_widget_renders_form(self):
        response = self.client.get(reverse("gather_graphs_create_widget"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Create gatherer")
        self.assertContains(response, "Default prompt")
        self.assertContains(response, "Finish with AI")
        self.assertContains(response, "String")

    def test_graph_create_widget_spawn_returns_widget_shell(self):
        response = self.client.get(
            reverse("gather_graphs_create_widget"),
            {"spawn": "1"},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'class="js-gia-widget-shell"')
        self.assertContains(response, "Create gatherer")

    def test_graph_manage_widget_renders_existing_definitions(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="pushups",
            normalized_name="pushups",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
            schedule_expression="1d",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
        )

        response = self.client.get(reverse("gather_graphs_manage_widget"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "pushups")
        self.assertContains(response, "Dismiss 1")
        self.assertContains(response, "Open full Gather")

    def test_graph_manage_widget_htmx_refresh_returns_partial_not_nested_widget(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="pushups",
            normalized_name="pushups",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
            schedule_expression="1d",
        )

        response = self.client.get(
            reverse("gather_graphs_manage_widget"),
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "pushups")
        self.assertContains(response, 'class="gia-gather-manage-widget"')
        self.assertNotContains(response, 'class="gia-window"')
        self.assertNotContains(response, 'gs-id="widget-gather-manage')

    def test_graph_manage_widget_spawn_returns_widget_shell(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="pushups",
            normalized_name="pushups",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
            schedule_expression="1d",
        )

        response = self.client.get(
            reverse("gather_graphs_manage_widget"),
            {"spawn": "1"},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'class="js-gia-widget-shell"')
        self.assertContains(response, definition.name)

    def test_graph_chart_widget_renders_numeric_payload(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="pushups",
            normalized_name="pushups",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
            service="xmpp",
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="12",
            transformed_text="12",
            structured_payload={"value": 12},
        )

        response = self.client.get(
            reverse("gather_graphs_chart_widget"),
            {"definition": str(definition.id), "chart": "line", "range": "all"},
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "pushups")
        self.assertContains(response, "12.0")

    def test_graph_chart_widget_supports_weekly_and_daily_average_views(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="weight",
            normalized_name="weight",
            entry_type=DataEntryDefinition.EntryType.FLOAT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
            service="xmpp",
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="80.5",
            transformed_text="80.5",
            structured_payload={"value": 80.5},
        )

        weekly = self.client.get(
            reverse("gather_graphs_chart_widget"),
            {"definition": str(definition.id), "chart": "weekly_bars", "range": "all"},
        )
        self.assertEqual(200, weekly.status_code)
        self.assertContains(weekly, "weekly_bars")

        daily_average = self.client.get(
            reverse("gather_graphs_chart_widget"),
            {
                "definition": str(definition.id),
                "chart": "daily_average",
                "range": "all",
            },
        )
        self.assertEqual(200, daily_average.status_code)
        self.assertContains(daily_average, "daily_average")

    def test_graph_chart_widget_parses_garmin_raw_payload_fields(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="Garmin Weight Measurements",
            normalized_name="garmin weight measurements",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={
                "graph_schema": {
                    "default_field": "weight",
                    "fields": [
                        {
                            "key": "weight",
                            "label": "Weight",
                            "path": "summary.weight",
                        },
                        {
                            "key": "body_fat",
                            "label": "Body Fat",
                            "path": "summary.body_fat",
                        },
                    ],
                }
            },
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
            service="xmpp",
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=run,
            original_text="{}",
            transformed_text="{}",
            structured_payload={
                "summary": {"weight": 73.75, "body_fat": 16.2},
                "measured_at": "2026-04-10T12:00:00+00:00",
            },
        )

        default_response = self.client.get(
            reverse("gather_graphs_chart_widget"),
            {"definition": str(definition.id), "chart": "line", "range": "all"},
        )
        self.assertEqual(200, default_response.status_code)
        self.assertContains(default_response, "Weight")
        self.assertContains(default_response, "73.75")

        field_response = self.client.get(
            reverse("gather_graphs_chart_widget"),
            {
                "definition": str(definition.id),
                "chart": "line",
                "range": "all",
                "field": "body_fat",
            },
        )
        self.assertEqual(200, field_response.status_code)
        self.assertContains(field_response, "Body Fat")
        self.assertContains(field_response, "16.2")

    @patch("core.views.data_entry.get_health_store_backend")
    def test_garmin_chart_widget_reads_manticore_points(self, backend_mock):
        group = self._default_group()
        integration = GarminIntegration.objects.create(
            user=self.user,
            group=group,
            display_name="Mark",
            normalized_name="mark",
            source_namespace="ns-1",
        )
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="Garmin Mark Weight Measurements",
            normalized_name="garmin mark weight measurements",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={
                "source": "garmin",
                "graph_schema": {
                    "default_field": "body_fat",
                    "fields": [
                        {
                            "key": "body_fat",
                            "label": "Body Fat",
                            "path": "summary.body_fat",
                            "unit": "%",
                        }
                    ],
                },
            },
        )
        backend_mock.return_value.fetch_points.return_value = [
            {"measured_at": 1713575913000, "value_float": 16.2},
            {"measured_at": 1713593267000, "value_float": 15.8},
        ]

        response = self.client.get(
            reverse("gather_graphs_chart_widget"),
            {
                "definition": str(definition.id),
                "chart": "line",
                "range": "365d",
                "field": "body_fat",
            },
        )

        self.assertEqual(200, response.status_code)
        backend_mock.return_value.fetch_points.assert_called_once()
        self.assertContains(response, "Garmin Mark Weight Measurements - Body Fat")
        self.assertContains(response, '"point_count": 2')

    @patch("core.views.data_entry.get_health_store_backend")
    def test_garmin_chart_widget_shows_latest_sample_notice_when_range_empty(
        self, backend_mock
    ):
        group = self._default_group()
        GarminIntegration.objects.create(
            user=self.user,
            group=group,
            display_name="Mark",
            normalized_name="mark",
            source_namespace="ns-1",
        )
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="Garmin Mark Body Battery",
            normalized_name="garmin mark body battery",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={
                "source": "garmin",
                "graph_schema": {
                    "default_field": "body_battery",
                    "fields": [
                        {
                            "key": "body_battery",
                            "label": "Body Battery",
                            "path": "summary.body_battery",
                        }
                    ],
                },
            },
        )
        backend_mock.return_value.fetch_points.return_value = []
        backend_mock.return_value.latest_measured_at.return_value = 1775948100000

        response = self.client.get(
            reverse("gather_graphs_chart_widget"),
            {
                "definition": str(definition.id),
                "chart": "line",
                "range": "24h",
                "field": "body_battery",
            },
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "No Garmin samples fall inside last 24 hours")
        self.assertContains(response, "Latest available sample")

    @patch("core.views.data_entry.get_health_store_backend")
    def test_garmin_chart_widget_shows_loaded_history_stage_controls(
        self, backend_mock
    ):
        group = self._default_group()
        GarminIntegration.objects.create(
            user=self.user,
            group=group,
            display_name="Mark",
            normalized_name="mark",
            source_namespace="ns-1",
            loaded_history_days=70,
        )
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="Garmin Mark Body Battery",
            normalized_name="garmin mark body battery",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={
                "source": "garmin",
                "graph_schema": {
                    "default_field": "body_battery",
                    "fields": [
                        {
                            "key": "body_battery",
                            "label": "Body Battery",
                            "path": "summary.body_battery",
                        }
                    ],
                },
            },
        )
        backend_mock.return_value.fetch_points.return_value = []
        backend_mock.return_value.latest_measured_at.return_value = 1775948100000

        response = self.client.get(
            reverse("gather_graphs_chart_widget"),
            {
                "definition": str(definition.id),
                "chart": "line",
                "range": "30d",
                "field": "body_battery",
            },
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Loaded history")
        self.assertContains(response, "70 days")
        self.assertContains(response, "Load 7 more days")

    def test_dismiss_scheduled_clears_definition_backlog(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="probe",
            normalized_name="probe",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            schedule_expression="1m",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "dismiss_scheduled",
                "definition_id": str(definition.id),
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            0,
            DataEntryRun.objects.filter(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.SCHEDULED,
            ).count(),
        )

    def test_purge_records_clears_saved_history_but_keeps_gatherer(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="probe",
            normalized_name="probe",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
            schedule_expression="1d",
        )
        submitted_run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
            service="xmpp",
        )
        DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=submitted_run,
            original_text="12",
            transformed_text="12",
            structured_payload={"value": 12},
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_purge_records",
                "definition_id": str(definition.id),
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertTrue(
            DataEntryDefinition.objects.filter(
                user=self.user, id=definition.id
            ).exists()
        )
        self.assertEqual(
            0,
            DataEntryEntry.objects.filter(
                user=self.user, definition=definition
            ).count(),
        )
        self.assertEqual(
            0,
            DataEntryRun.objects.filter(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.SUBMITTED,
            ).count(),
        )
        self.assertEqual(
            1,
            DataEntryRun.objects.filter(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.SCHEDULED,
            ).count(),
        )

    @patch(
        "core.views.data_entry.data_entry_gateway.notify_xmpp_user",
        new_callable=AsyncMock,
    )
    def test_delete_definition_removes_definition_and_notifies_xmpp(
        self, mocked_notify_xmpp_user
    ):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="probe",
            normalized_name="probe",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_delete",
                "definition_id": str(definition.id),
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertFalse(
            DataEntryDefinition.objects.filter(
                user=self.user, normalized_name="probe"
            ).exists()
        )
        mocked_notify_xmpp_user.assert_awaited_once()

    @patch(
        "core.views.data_entry.data_entry_gateway.notify_xmpp_user",
        new_callable=AsyncMock,
    )
    def test_htmx_delete_definition_returns_notify_and_trigger(
        self, mocked_notify_xmpp_user
    ):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="probe",
            normalized_name="probe",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_delete",
                "definition_id": str(definition.id),
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, 'id="gia-toast-stack"', html=False)
        self.assertEqual('{"gatherersChanged": true}', response["HX-Trigger"])
        self.assertFalse(
            DataEntryDefinition.objects.filter(
                user=self.user, normalized_name="probe"
            ).exists()
        )
        mocked_notify_xmpp_user.assert_awaited_once()

    def test_numeric_gather_defaults_ignore_ai_toggle(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="weight",
            normalized_name="weight",
            entry_type=DataEntryDefinition.EntryType.FLOAT,
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_defaults",
                "definition_id": str(definition.id),
                "schedule_preset": "daily_time",
                "schedule_hour": "09",
                "schedule_minute": "30",
                "default_ai_enabled": "1",
                "default_prompt": "round it",
                "description": "desc",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition.refresh_from_db()
        self.assertFalse(definition.default_ai_enabled)

    def test_definition_defaults_updates_persist_settings(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_defaults",
                "definition_id": str(definition.id),
                "schedule_preset": "daily_time",
                "schedule_hour": "09",
                "schedule_minute": "30",
                "persist_enabled": "1",
                "persist_amount": "3",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition.refresh_from_db()
        self.assertTrue(definition.settings["persist_enabled"])
        self.assertEqual(3, definition.settings["persist_amount"])

    def test_definition_defaults_render_amount_disabled_when_persist_is_off(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )

        group = self._default_group()
        response = self.client.get(
            reverse("data_entry_group_settings", kwargs={"group_id": group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertRegex(
            response.content.decode(),
            rf'id="persist-amount-{definition.id}"[^>]*disabled',
        )

    def test_group_settings_render_display_capsules_for_definitions(self):
        group = self._default_group()
        DataEntryDefinition.objects.create(
            user=self.user,
            group=group,
            name="Garmin Stress",
            normalized_name="garmin stress",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={"display_capsules": ["Raw"]},
        )

        response = self.client.get(
            reverse("data_entry_group_settings", kwargs={"group_id": group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(
            response,
            '<span class="tag is-warning is-light">Raw</span>',
            html=True,
        )

    def test_build_context_for_user_avoids_definition_query_fanout(self):
        group = self._default_group()
        UserGatewayProfile.objects.create(user=self.user)

        for index in range(3):
            definition = DataEntryDefinition.objects.create(
                user=self.user,
                group=group,
                name=f"journal {index}",
                normalized_name=f"journal {index}",
                entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
                schedule_expression=data_entry_gateway.format_interval_expression(
                    "1",
                    "hours",
                ),
            )
            completed_run = DataEntryRun.objects.create(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.SUBMITTED,
                service="xmpp",
            )
            DataEntryEntry.objects.create(
                user=self.user,
                definition=definition,
                run=completed_run,
                original_text=f"entry {index}",
            )
            DataEntryRun.objects.create(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.SCHEDULED,
                service="xmpp",
            )

        with self.assertNumQueries(10):
            context = DataEntrySettingsPage.build_context_for_user(
                self.user,
                group=group,
            )

        definitions = {row.name: row for row in context["definitions"]}
        self.assertEqual(3, len(definitions))
        self.assertEqual(1, definitions["journal 0"].entry_count)
        self.assertEqual(2, definitions["journal 0"].run_count)
        self.assertEqual(1, definitions["journal 0"].queued_count)
        self.assertIsNotNone(definitions["journal 0"].next_due_at)

    def test_build_context_for_user_does_not_write_when_groups_are_normalized(self):
        group = self._default_group()
        UserGatewayProfile.objects.create(user=self.user)

        with CaptureQueriesContext(connection) as captured:
            DataEntrySettingsPage.build_context_for_user(
                self.user,
                group=group,
            )

        self.assertFalse(
            any(
                "UPDATE" in str(query.get("sql") or "").upper()
                and "CORE_DATAENTRYDEFINITION" in str(query.get("sql") or "").upper()
                for query in captured.captured_queries
            )
        )

    def test_definition_defaults_accept_repeat_preset(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="weight",
            normalized_name="weight",
            entry_type=DataEntryDefinition.EntryType.FLOAT,
        )

        response = self.client.post(
            reverse("data_entry_settings"),
            {
                "action": "definition_defaults",
                "definition_id": str(definition.id),
                "schedule_mode": "custom",
                "schedule_interval_value": "0.5",
                "schedule_interval_unit": "hours",
                "description": "desc",
            },
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        definition.refresh_from_db()
        self.assertEqual("every 30 minutes", definition.schedule_expression)

    def test_business_plan_inbox_can_delete_document(self):
        document = BusinessPlanDocument.objects.create(
            user=self.user,
            source_service="xmpp",
            source_channel_identifier="room@example.test",
            title="Plan A",
            status="draft",
            content_markdown="Draft",
        )

        response = self.client.post(
            reverse("business_plan_inbox"),
            {"action": "delete", "doc_id": str(document.id)},
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertFalse(BusinessPlanDocument.objects.filter(id=document.id).exists())

    def test_business_plan_editor_can_delete_document(self):
        document = BusinessPlanDocument.objects.create(
            user=self.user,
            source_service="xmpp",
            source_channel_identifier="room@example.test",
            title="Plan B",
            status="draft",
            content_markdown="Draft",
        )
        BusinessPlanRevision.objects.create(
            document=document,
            editor_user=self.user,
            content_markdown="Draft",
            structured_payload={},
        )

        response = self.client.post(
            reverse("business_plan_editor", kwargs={"doc_id": document.id}),
            {"action": "delete"},
            follow=True,
        )

        self.assertEqual(200, response.status_code)
        self.assertFalse(BusinessPlanDocument.objects.filter(id=document.id).exists())
        self.assertFalse(
            BusinessPlanRevision.objects.filter(document_id=document.id).exists()
        )

    def test_session_page_route_is_not_accessible(self):
        response = self.client.get(reverse("sessions", kwargs={"type": "page"}))

        self.assertEqual(404, response.status_code)

    def test_session_create_route_for_page_type_is_not_accessible(self):
        response = self.client.get(reverse("session_create", kwargs={"type": "page"}))

        self.assertEqual(404, response.status_code)

    def test_data_menu_no_longer_links_to_session_page(self):
        group = self._default_group()
        response = self.client.get(
            reverse("data_entry_group_settings", kwargs={"group_id": group.id})
        )

        self.assertEqual(200, response.status_code)
        self.assertNotContains(response, reverse("sessions", kwargs={"type": "page"}))
