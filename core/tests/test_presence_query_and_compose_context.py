from __future__ import annotations

from django.test import TestCase

from core.models import Person, PersonIdentifier, User
from core.presence import AvailabilitySignal, latest_state_for_people, record_native_signal
from core.presence.inference import now_ms
from core.views.compose import _context_base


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
