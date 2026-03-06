from __future__ import annotations

from django.test import TestCase

from core.models import Person, PersonIdentifier, User
from core.presence import (
    AvailabilitySignal,
    latest_state_for_people,
    record_native_signal,
)
from core.presence.inference import now_ms
from core.views.compose import _compose_availability_payload, _context_base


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
