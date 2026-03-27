from __future__ import annotations

from unittest.mock import AsyncMock, patch

from django.test import TestCase
from django.urls import reverse

from core.models import (
    DataEntryDefinition,
    DataEntryEntry,
    DataEntryEntryTag,
    DataEntryGroup,
    DataEntryRun,
    GatewayFeedback,
    OpenCodeServer,
    OpenCodeSessionLink,
    SystemAgentSettings,
    User,
)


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
        "core.views.opencode.opencode_adapter.list_sessions",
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
            ).exists()
        )
        self.assertContains(response, "Conversation A")
        self.assertContains(response, "Conversation B")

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

    def test_graph_create_widget_renders_form(self):
        response = self.client.get(reverse("gather_graphs_create_widget"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Create gatherer")
        self.assertContains(response, "Default prompt")
        self.assertContains(response, "Finish with AI")
        self.assertContains(response, "String")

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
