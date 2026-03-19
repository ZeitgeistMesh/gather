from __future__ import annotations

from unittest.mock import AsyncMock, patch

from django.test import TestCase
from django.urls import reverse

from core.models import DataEntryDefinition, DataEntryRun, User


class DataEntrySettingsPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "data-entry-settings-user",
            "des@example.com",
            "x",
        )
        self.client.force_login(self.user)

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
        response = self.client.get(reverse("data_entry_settings"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Gatherers")
        self.assertContains(response, reverse("encryption_settings"))
        self.assertContains(response, "Manual Text")
        self.assertContains(response, "Every 15 minutes")
        self.assertContains(response, "Use")
        self.assertContains(response, ".help")
        self.assertContains(response, "Stop + Pause Future")
        self.assertContains(response, "AI is not available.")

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
        self.assertEqual("1d", definition.schedule_expression)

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
        self.assertContains(response, "Created gatherer &#x27;pushups&#x27; (Float).", html=False)

    @patch("core.views.data_entry.data_entry_gateway.notify_xmpp_user", new_callable=AsyncMock)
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

    @patch("core.views.data_entry.data_entry_gateway.notify_xmpp_user", new_callable=AsyncMock)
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

    @patch("core.views.data_entry.data_entry_gateway.notify_xmpp_user", new_callable=AsyncMock)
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
        response = self.client.get(reverse("data_entry_settings"))

        settings_nav = response.context.get("settings_nav")
        self.assertIsNotNone(settings_nav)
        self.assertEqual("Gatherers", settings_nav["title"])
        labels = [str(item["label"]) for item in settings_nav["tabs"]]
        self.assertIn("Gatherers", labels)
        self.assertNotIn("Behavioral Signals", labels)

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
        self.assertEqual(
            1,
            DataEntryRun.objects.filter(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.COLLECTING,
            ).count(),
        )

    @patch("core.views.data_entry.data_entry_gateway.notify_xmpp_user", new_callable=AsyncMock)
    def test_delete_definition_removes_definition_and_notifies_xmpp(self, mocked_notify_xmpp_user):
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
            DataEntryDefinition.objects.filter(user=self.user, normalized_name="probe").exists()
        )
        mocked_notify_xmpp_user.assert_awaited_once()

    @patch("core.views.data_entry.data_entry_gateway.notify_xmpp_user", new_callable=AsyncMock)
    def test_htmx_delete_definition_returns_notify_and_trigger(self, mocked_notify_xmpp_user):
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
            DataEntryDefinition.objects.filter(user=self.user, normalized_name="probe").exists()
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
