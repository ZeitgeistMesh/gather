from __future__ import annotations

from django.test import TestCase

from core.clients import transport
from core.models import Person, PersonIdentifier, PlatformChatLink, User
from core.presence import (
    AvailabilitySignal,
    latest_state_for_people,
    record_native_signal,
)
from core.presence.inference import now_ms
from core.views.compose import (
    _compose_availability_payload,
    _context_base,
    _manual_contact_rows,
)


class PresenceQueryAndComposeContextTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ctx-user", "ctx@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="Ctx Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="signal",
            identifier="15551234567",
        )

    def test_latest_state_map_uses_string_person_keys(self):
        record_native_signal(
            AvailabilitySignal(
                user=self.user,
                person=self.person,
                person_identifier=self.identifier,
                service="signal",
                source_kind="message_in",
                availability_state="available",
                confidence=0.8,
                ts=now_ms(),
            )
        )
        state_map = latest_state_for_people(
            user=self.user,
            person_ids=[str(self.person.id)],
            service="signal",
        )
        self.assertIn(str(self.person.id), state_map)

    def test_context_base_matches_signal_identifier_variants(self):
        base = _context_base(
            user=self.user,
            service="signal",
            identifier="+1 (555) 123-4567",
            person=self.person,
        )
        self.assertIsNotNone(base["person_identifier"])
        self.assertEqual(str(self.person.id), str(base["person"].id))

    def test_compose_availability_payload_falls_back_to_cross_service(self):
        ts_value = now_ms()
        record_native_signal(
            AvailabilitySignal(
                user=self.user,
                person=self.person,
                person_identifier=self.identifier,
                service="whatsapp",
                source_kind="message_in",
                availability_state="available",
                confidence=0.9,
                ts=ts_value,
            )
        )
        enabled, slices, summary = _compose_availability_payload(
            user=self.user,
            person=self.person,
            service="signal",
            range_start=ts_value - 60000,
            range_end=ts_value + 60000,
        )
        self.assertTrue(enabled)
        self.assertGreaterEqual(len(slices), 1)
        self.assertEqual("whatsapp", str(slices[0].get("service")))
        self.assertEqual("available", str(summary.get("state")))
        self.assertTrue(bool(summary.get("is_cross_service")))

    def test_context_base_preserves_native_signal_group_identifier(self):
        PlatformChatLink.objects.create(
            user=self.user,
            service="signal",
            chat_identifier="signal-group-123",
            chat_name="Signal Group",
            is_group=True,
        )

        base = _context_base(
            user=self.user,
            service="signal",
            identifier="signal-group-123",
            person=None,
        )

        self.assertTrue(bool(base["is_group"]))
        self.assertEqual("signal-group-123", str(base["identifier"]))

    def test_manual_contact_rows_include_signal_groups(self):
        PlatformChatLink.objects.create(
            user=self.user,
            service="signal",
            chat_identifier="signal-group-123",
            chat_name="Misinformation Club",
            is_group=True,
        )

        rows = _manual_contact_rows(self.user)
        match = next(
            (
                row
                for row in rows
                if str(row.get("service")) == "signal"
                and str(row.get("identifier")) == "signal-group-123"
            ),
            None,
        )

        self.assertIsNotNone(match)
        self.assertEqual("Misinformation Club", str(match.get("detected_name") or ""))

    def test_manual_contact_rows_collapse_signal_group_aliases(self):
        PlatformChatLink.objects.create(
            user=self.user,
            service="signal",
            chat_identifier="group.signal-club",
            chat_name="Misinformation Club",
            is_group=True,
        )
        transport.update_runtime_state(
            "signal",
            accounts=["+447700900001"],
            groups=[
                {
                    "identifier": "group.signal-club",
                    "identifiers": [
                        "group.signal-club",
                        "sEGA9F0HQ/eyLgmvKx23hha9Vp7mDRhpq23/roVSZbI=",
                    ],
                    "name": "Misinformation Club",
                    "id": "group.signal-club",
                    "internal_id": "sEGA9F0HQ/eyLgmvKx23hha9Vp7mDRhpq23/roVSZbI=",
                }
            ],
        )

        rows = [
            row
            for row in _manual_contact_rows(self.user)
            if str(row.get("service")) == "signal"
            and str(row.get("detected_name")) == "Misinformation Club"
        ]

        self.assertEqual(1, len(rows))
        self.assertEqual("group.signal-club", str(rows[0].get("identifier") or ""))
        self.assertEqual(
            ["sEGA9F0HQ/eyLgmvKx23hha9Vp7mDRhpq23/roVSZbI="],
            rows[0].get("identifier_aliases"),
        )
