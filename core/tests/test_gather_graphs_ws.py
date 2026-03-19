from __future__ import annotations

from django.test import TestCase

from core.models import DataEntryDefinition, DataEntryEntry, DataEntryRun, User
from core.realtime.gather_graphs_ws import _serialize_entries


class GatherGraphsWebsocketTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "gather-graphs-user",
            "gather-graphs@example.com",
            "x",
        )
        self.definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="pushups",
            normalized_name="pushups",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
        )

    def _create_entry(self, value: int) -> DataEntryEntry:
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=self.definition,
            status=DataEntryRun.Status.SUBMITTED,
            service="web",
        )
        return DataEntryEntry.objects.create(
            user=self.user,
            definition=self.definition,
            run=run,
            original_text=str(value),
            transformed_text=str(value),
            structured_payload={"value": value},
        )

    def test_serialize_entries_keeps_same_second_follow_ups(self):
        first = self._create_entry(25)
        second = self._create_entry(26)
        DataEntryEntry.objects.filter(id=second.id).update(created_at=first.created_at)
        second.refresh_from_db()

        rows, marker = _serialize_entries(self.user.id)

        self.assertCountEqual([25, 26], [row["value"] for row in rows])

        rows, marker = _serialize_entries(self.user.id, since=marker)
        self.assertEqual([], rows)

        third = self._create_entry(27)
        DataEntryEntry.objects.filter(id=third.id).update(created_at=first.created_at)
        third.refresh_from_db()

        rows, _ = _serialize_entries(self.user.id, since=marker)
        self.assertEqual([27], [row["value"] for row in rows])
