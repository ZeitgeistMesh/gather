from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from core.integrations.garmin import (
    provision_garmin_integration,
    sync_garmin_integration_raw,
)
from core.models import DataEntryDefinition, GarminIntegration, GarminSyncRecord, User


class GarminSettingsPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username="garmin-admin",
            email="garmin-admin@example.com",
            password="password123",
        )
        self.client.force_login(self.user)

    def test_admin_services_garmin_page_renders(self):
        response = self.client.get(reverse("admin_services_garmin"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Garmin")
        self.assertContains(response, "full Garmin history")
        self.assertContains(
            response, reverse("garmin_accounts", kwargs={"type": "page"})
        )

        accounts_response = self.client.get(
            reverse("garmin_accounts", kwargs={"type": "page"})
        )
        self.assertEqual(200, accounts_response.status_code)
        self.assertContains(accounts_response, "gia-garmin-overview-card")
        self.assertNotContains(accounts_response, "is-white")

    def test_add_account_provisions_group_and_default_definitions(self):
        response = self.client.post(
            reverse("garmin_account_add", kwargs={"type": "page"}),
            {
                "device": "Primary",
                "email": "primary@example.com",
            },
        )

        self.assertEqual(200, response.status_code)
        integration = GarminIntegration.objects.get(
            user=self.user,
            normalized_name="primary",
        )
        self.assertEqual("Garmin Primary", integration.group.name)
        self.assertEqual("primary@example.com", integration.account_email)
        self.assertContains(response, "Garmin Primary")
        definitions = list(
            DataEntryDefinition.objects.filter(
                user=self.user,
                group=integration.group,
            ).values_list("normalized_name", flat=True)
        )
        self.assertEqual(12, len(definitions))
        self.assertIn("garmin primary steps", definitions)
        self.assertIn("garmin primary activities", definitions)
        self.assertIn("garmin primary hrv night readings", definitions)

    def test_disconnect_clears_session_state_but_keeps_group(self):
        self.client.post(
            reverse("garmin_account_add", kwargs={"type": "page"}),
            {
                "device": "Primary",
                "email": "primary@example.com",
            },
        )
        integration = GarminIntegration.objects.get(
            user=self.user,
            normalized_name="primary",
        )
        group_id = integration.group_id
        integration.status = GarminIntegration.Status.CONNECTED
        integration.session_payload = {"token": "abc"}
        integration.last_sync_error = "bad cookie"
        integration.save(
            update_fields=["status", "session_payload", "last_sync_error", "updated_at"]
        )

        response = self.client.post(
            reverse(
                "garmin_account_disconnect",
                kwargs={"type": "page", "pk": integration.id},
            )
        )

        self.assertEqual(200, response.status_code)
        integration.refresh_from_db()
        self.assertFalse(integration.enabled)
        self.assertEqual(GarminIntegration.Status.DISCONNECTED, integration.status)
        self.assertEqual({}, integration.session_payload)
        self.assertEqual("", integration.last_sync_error)
        self.assertEqual(group_id, integration.group_id)

    @patch("core.views.garmin.authenticate_garmin_integration")
    def test_add_account_can_authenticate_immediately(self, authenticate_mock):
        def _mark_connected(integration, *, account_email, password, mfa_code=""):
            integration.account_email = account_email
            integration.status = GarminIntegration.Status.CONNECTED
            integration.session_payload = {"tokenstore": "x" * 600}
            integration.save(
                update_fields=[
                    "account_email",
                    "status",
                    "session_payload",
                    "updated_at",
                ]
            )
            return integration

        authenticate_mock.side_effect = _mark_connected

        response = self.client.post(
            reverse("garmin_account_add", kwargs={"type": "page"}),
            {
                "device": "Primary",
                "email": "primary@example.com",
                "password": "secret",
                "mfa_code": "123456",
            },
        )

        self.assertEqual(200, response.status_code)
        authenticate_mock.assert_called_once()
        integration = GarminIntegration.objects.get(
            user=self.user,
            normalized_name="primary",
        )
        self.assertEqual(GarminIntegration.Status.CONNECTED, integration.status)
        self.assertContains(response, "connected")
        self.assertNotContains(response, "Backfill")

    @patch("core.views.garmin.validate_garmin_integration")
    def test_validate_account_action_uses_saved_integration(self, validate_mock):
        integration = GarminIntegration.objects.create(
            user=self.user,
            display_name="Primary",
            normalized_name="primary",
            account_email="primary@example.com",
            status=GarminIntegration.Status.CONNECTED,
            session_payload={"tokenstore": "x" * 600},
        )

        response = self.client.post(
            reverse(
                "garmin_account_validate",
                kwargs={"type": "page", "pk": integration.id},
            )
        )

        self.assertEqual(200, response.status_code)
        validate_mock.assert_called_once()
        self.assertContains(response, "session is valid")

    @patch("core.views.garmin.sync_garmin_integration_raw")
    def test_sync_account_action_reports_storage_counts(self, sync_mock):
        integration = GarminIntegration.objects.create(
            user=self.user,
            display_name="Primary",
            normalized_name="primary",
            account_email="primary@example.com",
            status=GarminIntegration.Status.CONNECTED,
            session_payload={"tokenstore": "x" * 600},
        )
        sync_mock.return_value = {"created": 5, "updated": 2, "unchanged": 1}

        response = self.client.post(
            reverse(
                "garmin_account_sync",
                kwargs={"type": "page", "pk": integration.id},
            )
        )

        self.assertEqual(200, response.status_code)
        sync_mock.assert_called_once()
        self.assertContains(response, "stored 5 new rows, updated 2")

    def test_sync_garmin_raw_creates_and_updates_entries_idempotently(self):
        integration = provision_garmin_integration(
            self.user,
            "Primary",
            account_email="primary@example.com",
        )
        integration.status = GarminIntegration.Status.CONNECTED
        integration.session_payload = {"tokenstore": "x" * 600}
        integration.save(update_fields=["status", "session_payload", "updated_at"])
        definitions = {
            row.settings["entity_key"]: row
            for row in DataEntryDefinition.objects.filter(
                user=self.user,
                group=integration.group,
            )
        }

        class FakeGarminClient:
            display_name = "Primary"

            def get_activities(self, start=0, limit=100):
                if start:
                    return []
                return [
                    {
                        "activityId": 99,
                        "activityName": "Test ride",
                        "startTimeLocal": "2026-04-10 10:00:00",
                        "startTimeGMT": "2026-04-10 09:00:00",
                        "activityType": {"typeKey": "cycling"},
                        "distance": 1234.0,
                        "duration": 456.0,
                    }
                ]

            def get_stats(self, cdate):
                if cdate != "2026-04-10":
                    return {
                        "calendarDate": cdate,
                        "includesWellnessData": False,
                        "includesActivityData": False,
                    }
                return {
                    "calendarDate": cdate,
                    "includesWellnessData": True,
                    "includesActivityData": True,
                    "totalSteps": 100,
                    "totalKilocalories": 200,
                    "totalDistanceMeters": 300,
                }

            def get_steps_data(self, cdate):
                if cdate != "2026-04-10":
                    return []
                return [
                    {
                        "startGMT": "2026-04-10T09:00:00.0",
                        "endGMT": "2026-04-10T09:15:00.0",
                        "steps": 12,
                        "primaryActivityLevel": "active",
                    }
                ]

            def get_stress_data(self, cdate):
                return (
                    {"stressValuesArray": [[1775811600000, 31]]}
                    if cdate == "2026-04-10"
                    else {"stressValuesArray": []}
                )

            def get_body_battery(self, cdate):
                if cdate != "2026-04-10":
                    return []
                return [{"bodyBatteryValuesArray": [[1775811600000, 55]]}]

            def get_heart_rates(self, cdate):
                return (
                    {"heartRateValues": [[1775811600000, 77]]}
                    if cdate == "2026-04-10"
                    else {"heartRateValues": []}
                )

            def get_respiration_data(self, cdate):
                return (
                    {"respirationValuesArray": [[1775811600000, 13.0]]}
                    if cdate == "2026-04-10"
                    else {"respirationValuesArray": []}
                )

            def get_hrv_data(self, cdate):
                if cdate != "2026-04-10":
                    return {}
                return {
                    "hrvSummary": {
                        "calendarDate": cdate,
                        "lastNightAvg": 66,
                        "lastNight5MinHigh": 90,
                        "weeklyAvg": 60,
                        "status": "BALANCED",
                        "createTimeStamp": "2026-04-10T07:42:29.688",
                    },
                    "hrvReadings": [
                        {
                            "readingTimeGMT": "2026-04-09T22:26:16.0",
                            "readingTimeLocal": "2026-04-09T23:26:16.0",
                            "hrvValue": 56,
                        }
                    ],
                }

            def get_sleep_data(self, cdate):
                if cdate != "2026-04-10":
                    return {"dailySleepDTO": {}}
                return {
                    "dailySleepDTO": {
                        "id": 123,
                        "calendarDate": cdate,
                        "sleepEndTimestampGMT": 1775795580000,
                        "sleepTimeSeconds": 21300,
                        "avgSleepStress": 11,
                        "sleepScores": {"overall": {"value": 74}},
                    }
                }

            def get_hydration_data(self, cdate):
                if cdate != "2026-04-10":
                    return {"goalInML": None, "valueInML": None, "sweatLossInML": None}
                return {
                    "calendarDate": cdate,
                    "goalInML": 3583.0,
                    "valueInML": 0.0,
                    "sweatLossInML": 783.0,
                }

            def get_weigh_ins(self, startdate, enddate):
                return {
                    "dailyWeightSummaries": [
                        {
                            "summaryDate": "2026-04-10",
                            "allWeightMetrics": [
                                {
                                    "samplePk": 1,
                                    "timestampGMT": 1775790000000,
                                    "weight": 77100.0,
                                    "calendarDate": "2026-04-10",
                                }
                            ],
                        }
                    ]
                }

        with (
            patch(
                "core.integrations.garmin._load_client_for_integration",
                return_value=FakeGarminClient(),
            ),
            patch("core.integrations.garmin.get_health_store_backend") as backend_mock,
        ):
            result = sync_garmin_integration_raw(integration)
            again = sync_garmin_integration_raw(integration)

        self.assertGreater(result["created"], 0)
        self.assertEqual(0, again["created"])
        self.assertGreaterEqual(again["unchanged"], result["created"])
        self.assertTrue(backend_mock.return_value.upsert_point.called)
        self.assertTrue(
            GarminSyncRecord.objects.filter(
                integration=integration,
                definition=definitions["activities"],
                external_key="activity:99",
            ).exists()
        )
        activity_entry = definitions["activities"].entries.get()
        self.assertEqual("garmin", activity_entry.structured_payload["source"])
        self.assertEqual(["Raw"], activity_entry.structured_payload["display_capsules"])
        self.assertEqual(
            "kline_source",
            definitions["stress"].settings["internal_series_kind"],
        )

    @patch("core.integrations.garmin.get_health_store_backend")
    def test_disconnect_purges_existing_garmin_data_and_rotates_namespace(
        self, backend_mock
    ):
        integration = provision_garmin_integration(
            self.user,
            "Primary",
            account_email="primary@example.com",
        )
        original_namespace = integration.source_namespace
        definition = DataEntryDefinition.objects.filter(group=integration.group).first()
        run = definition.runs.create(
            user=self.user,
            service="xmpp",
            status="submitted",
        )
        entry = definition.entries.create(
            user=self.user,
            run=run,
            original_text="{}",
            transformed_text="{}",
            structured_payload={"source": "garmin"},
        )
        GarminSyncRecord.objects.create(
            integration=integration,
            definition=definition,
            entry=entry,
            entity_key="steps",
            external_key="test-key",
        )

        from core.integrations.garmin import disconnect_garmin_integration

        disconnect_garmin_integration(integration)
        integration.refresh_from_db()

        backend_mock.return_value.purge_namespace.assert_called_once()
        self.assertNotEqual(original_namespace, integration.source_namespace)
        self.assertEqual(
            0, GarminSyncRecord.objects.filter(integration=integration).count()
        )

    def test_garmin_group_page_hides_manual_gather_controls(self):
        integration = provision_garmin_integration(
            self.user,
            "Primary",
            account_email="primary@example.com",
        )

        response = self.client.get(
            reverse(
                "data_entry_group_settings",
                kwargs={"group_id": integration.group_id},
            )
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "source of truth")
        self.assertNotContains(response, "Add Gatherer")
        self.assertNotContains(response, ">Start<", html=True)
        self.assertNotContains(response, ">Delete<", html=True)

    @patch("core.views.data_entry.expand_garmin_integration_history")
    def test_chart_load_more_endpoint_expands_history_window(self, expand_mock):
        integration = provision_garmin_integration(
            self.user,
            "Primary",
            account_email="primary@example.com",
        )
        definition = DataEntryDefinition.objects.filter(group=integration.group).first()
        expand_mock.return_value = (70, {"created": 4, "updated": 2, "unchanged": 1})

        response = self.client.post(
            reverse("gather_graphs_chart_widget_load_more"),
            {
                "definition": str(definition.id),
                "chart": "line",
                "range": "30d",
            },
        )

        self.assertEqual(200, response.status_code)
        expand_mock.assert_called_once()
        self.assertContains(response, "Loaded history")
        self.assertContains(response, "Load 35 more days")
