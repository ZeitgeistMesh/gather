from __future__ import annotations

from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone

from core.gateway import data_entry
from core.gateway.builtin import dispatch_builtin_gateway_command
from core.models import (
    AI,
    DataEntryDefinition,
    DataEntryEntry,
    DataEntryEntryTag,
    DataEntryFragment,
    DataEntryRun,
    GatewayFeedback,
    User,
)


class DataEntryGatewayTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "data-entry-user",
            "data-entry@example.com",
            "x",
        )

    def _dispatch(self, text: str) -> list[str]:
        rows: list[str] = []

        def _emit(value: str) -> None:
            rows.append(str(value or ""))

        handled = async_to_sync(dispatch_builtin_gateway_command)(
            user=self.user,
            command_text=text,
            service="xmpp",
            channel_identifier="tester@example.com",
            sender_identifier="tester@example.com",
            source_message=None,
            message_meta={},
            payload={},
            emit=_emit,
        )
        self.assertTrue(handled)
        return rows

    def test_create_start_and_numeric_auto_submit(self):
        rows = self._dispatch(".create pushups float")
        self.assertTrue(any("Created gatherer 'pushups'" in row for row in rows))

        rows = self._dispatch(".sta pushups")
        self.assertTrue(any("Started 'pushups'" in row for row in rows))

        rows = self._dispatch("12.5")
        self.assertTrue(any("Saved 'pushups'" in row for row in rows))

        definition = DataEntryDefinition.objects.get(
            user=self.user, normalized_name="pushups"
        )
        run = DataEntryRun.objects.get(user=self.user, definition=definition)
        entry = DataEntryEntry.objects.get(user=self.user, run=run)
        self.assertEqual(DataEntryRun.Status.SUBMITTED, run.status)
        self.assertEqual("12.5", entry.original_text)
        self.assertEqual({"value": 12.5}, entry.structured_payload)

    def test_create_supports_multiword_name_and_schedule_from_xmpp(self):
        rows = self._dispatch(".create morning journal text every 0.5 hours")
        self.assertTrue(
            any("Created gatherer 'morning journal'" in row for row in rows)
        )
        definition = DataEntryDefinition.objects.get(
            user=self.user,
            normalized_name="morning journal",
        )
        self.assertEqual(
            DataEntryDefinition.EntryType.MANUAL_TEXT, definition.entry_type
        )
        self.assertEqual("every 30 minutes", definition.schedule_expression)

    def test_describe_schedule_expression_normalizes_float_hours(self):
        self.assertEqual(
            "Every 30 minutes",
            data_entry.describe_schedule_expression("every 0.5 hours"),
        )

    def test_unknown_prefixed_text_is_stored_as_content_during_active_run(self):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")

        rows = self._dispatch(".literal note")
        self.assertEqual([], rows)

        run = DataEntryRun.objects.get(
            user=self.user, status=DataEntryRun.Status.COLLECTING
        )
        fragment = DataEntryFragment.objects.get(run=run, deleted_at__isnull=True)
        self.assertEqual(".literal note", fragment.text)

    def test_plain_text_without_active_gather_reports_no_capture(self):
        rows = self._dispatch("hello there")
        self.assertEqual(
            ["Nothing was captured. Start a gatherer with .start <name> or use .help."],
            rows,
        )

    def test_short_prefixed_input_without_active_gather_always_gets_feedback(self):
        rows = self._dispatch(".t")
        self.assertTrue(rows)
        self.assertIn(
            rows[0],
            {
                "no open tasks",
                "tasks: .lt | .tasks list [status] [limit] | .tasks add <project> :: <title> | .tasks show #<ref> | .tasks complete #<ref> | .tasks undo #<ref>",
            },
        )

    def test_unknown_prefixed_input_without_active_gather_uses_guided_feedback(self):
        rows = self._dispatch(".sdsd")
        self.assertEqual(
            [
                "No active gather. Use .create <name> <type> [schedule] or .start <name>."
            ],
            rows,
        )

    def test_prompt_command_without_active_gather_uses_guided_feedback(self):
        rows = self._dispatch(".prompt sharpen this")
        self.assertEqual(
            [
                "No active gather. Use .create <name> <type> [schedule] or .start <name>."
            ],
            rows,
        )

    def test_prompt_updates_definition_and_persists_after_cancel(self):
        self._dispatch(".create manual text")
        self._dispatch(".start manual")

        rows = self._dispatch(".prompt Summarise the key themes.")
        self.assertEqual(
            ["Updated the active prompt and saved it to the gatherer."],
            rows,
        )

        self._dispatch(".cancel")
        definition = DataEntryDefinition.objects.get(
            user=self.user, normalized_name="manual"
        )
        self.assertEqual("Summarise the key themes.", definition.default_prompt)

        self._dispatch(".start manual")
        rows = self._dispatch(".prompt")
        self.assertEqual(["Prompt: Summarise the key themes."], rows)

    def test_prompt_persists_when_start_promotes_existing_scheduled_run(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            schedule_expression="daily 09:00",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            prompt_text="",
        )

        self._dispatch(".start manual")
        self._dispatch(".prompt Summarise the key themes.")
        self._dispatch(".cancel")

        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            prompt_text="",
        )

        self._dispatch(".start manual")
        rows = self._dispatch(".prompt")
        self.assertEqual(["Prompt: Summarise the key themes."], rows)

    @patch("core.gateway.data_entry.ai_runner.run_prompt", new_callable=AsyncMock)
    def test_ai_preview_retries_transient_failures(self, mocked_run_prompt):
        AI.objects.create(user=self.user, model="gpt-test", api_key="x")
        mocked_run_prompt.side_effect = [
            RuntimeError("boom"),
            RuntimeError("still boom"),
            "done",
        ]
        self._dispatch(".create manual text")
        self._dispatch(".start manual")
        self._dispatch("hello world")

        rows = self._dispatch(".ai")

        self.assertEqual(["done"], rows)
        self.assertEqual(3, mocked_run_prompt.await_count)

    def test_short_list_alias_lists_active_objects_but_can_target_gathers_and_tasks(
        self,
    ):
        self._dispatch(".create manual text")
        self._dispatch(".start manual")
        self._dispatch("first object")
        self._dispatch("second object")

        rows = self._dispatch(".l")
        rendered = "\n".join(rows)
        self.assertIn("Objects in 'manual':", rendered)
        self.assertIn("1. first object", rendered)
        self.assertIn("2. second object", rendered)

        rows = self._dispatch(".l gather")
        self.assertIn("Gatherers:", rows[0])

        rows = self._dispatch(".lg")
        self.assertIn("Gatherers:", rows[0])

        rows = self._dispatch(".lt")
        self.assertEqual(["no open tasks"], rows)

    def test_show_command_returns_composed_text_so_far(self):
        self._dispatch(".create manual text")
        self._dispatch(".start manual")
        self._dispatch("alpha")
        self._dispatch("beta")

        rows = self._dispatch(".show")

        rendered = "\n".join(rows)
        self.assertIn("So far for 'manual':", rendered)
        self.assertIn("alpha", rendered)
        self.assertIn("beta", rendered)

    def test_tags_command_lists_saved_tags(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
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
            original_text="raw content",
            transformed_text="ai content",
        )
        DataEntryEntryTag.objects.create(
            user=self.user,
            entry=entry,
            name="brief",
            normalized_name="brief",
            content_variant=DataEntryEntryTag.ContentVariant.TRANSFORMED,
        )

        rows = self._dispatch(".tags")

        rendered = "\n".join(rows)
        self.assertIn("Tags:", rendered)
        self.assertIn("brief (AI) · manual", rendered)

    @patch("core.gateway.data_entry._submit_run_to_opencode", new_callable=AsyncMock)
    def test_tag_command_submits_tagged_record_to_live_opencode(self, mocked_submit):
        mocked_submit.return_value = ["agent reply"]
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={
                "adapter_kind": "opencode",
                "adapter_opencode_mode": "live",
                "adapter_opencode_base_url": "http://localhost:4096",
                "adapter_opencode_session_id": "sess-1",
            },
        )
        entry_run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=entry_run,
            original_text="raw content",
            transformed_text="ai content",
        )
        DataEntryEntryTag.objects.create(
            user=self.user,
            entry=entry,
            name="brief",
            normalized_name="brief",
            content_variant=DataEntryEntryTag.ContentVariant.TRANSFORMED,
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            channel_identifier="user@example.com",
            sender_identifier="user@example.com",
        )

        rows = self._dispatch(".tag brief")

        self.assertEqual(["Loaded tag 'brief'.", "agent reply"], rows)
        mocked_submit.assert_awaited_once()
        args, kwargs = mocked_submit.await_args
        self.assertEqual(["ai content"], kwargs["fragments"])

    def test_model_command_lists_and_sets_active_ai_model(self):
        first = AI.objects.create(user=self.user, model="alpha", api_key="a")
        second = AI.objects.create(user=self.user, model="beta", api_key="b")
        self._dispatch(".create manual text")
        self._dispatch(".start manual")

        rows = self._dispatch(".model")
        rendered = "\n".join(rows)
        self.assertIn(f"#{first.id} alpha", rendered)
        self.assertIn(f"#{second.id} beta", rendered)

        rows = self._dispatch(f".model #{second.id}")
        self.assertEqual([f"AI model set to #{second.id} beta."], rows)

        definition = DataEntryDefinition.objects.get(
            user=self.user, normalized_name="manual"
        )
        run = DataEntryRun.objects.get(
            user=self.user, definition=definition, status=DataEntryRun.Status.COLLECTING
        )
        self.assertEqual(second.id, definition.settings["ai_model_id"])
        self.assertEqual(second.id, run.settings["ai_model_id"])

    def test_feedback_mode_collects_and_submits_contextual_feedback(self):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")
        rows = self._dispatch(".f")
        self.assertTrue(any("Feedback mode started" in row for row in rows))

        rows = self._dispatch("ai invocation says always ai cannot be completed")
        self.assertEqual(["Feedback noted (1 line)."], rows)

        rows = self._dispatch(".save")
        self.assertTrue(any("Submitted feedback #" in row for row in rows))

        feedback = GatewayFeedback.objects.get(user=self.user)
        self.assertEqual(GatewayFeedback.Status.SUBMITTED, feedback.status)
        self.assertIn("ai invocation says always ai cannot be completed", feedback.body)
        self.assertEqual("journal", feedback.context["active_run"]["definition_name"])

    def test_cancel_prefers_feedback_draft_when_feedback_mode_is_active(self):
        self._dispatch(".f")
        self._dispatch("this should be discarded")

        rows = self._dispatch(".cancel")

        self.assertEqual(["Discarded feedback draft #1."], rows)
        feedback = GatewayFeedback.objects.get(user=self.user)
        self.assertEqual(GatewayFeedback.Status.CANCELLED, feedback.status)

    def test_undo_removes_only_previous_fragment_from_final_entry(self):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")
        self._dispatch("first line")
        self._dispatch("second line")

        rows = self._dispatch(".undo")
        self.assertTrue(any("Removed the previous fragment" in row for row in rows))

        rows = self._dispatch(".done")
        self.assertTrue(any("Saved 'journal'" in row for row in rows))

        definition = DataEntryDefinition.objects.get(
            user=self.user, normalized_name="journal"
        )
        run = DataEntryRun.objects.get(user=self.user, definition=definition)
        entry = DataEntryEntry.objects.get(user=self.user, run=run)
        fragments = list(DataEntryFragment.objects.filter(run=run).order_by("ordinal"))
        self.assertEqual("first line", entry.original_text)
        self.assertEqual(2, len(fragments))
        self.assertIsNone(fragments[0].deleted_at)
        self.assertIsNotNone(fragments[1].deleted_at)

    def test_undo_without_active_gather_removes_latest_saved_capture(self):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")
        self._dispatch("first line")
        self._dispatch(".done")

        rows = self._dispatch(".undo")

        self.assertEqual(
            ["Removed the latest saved capture from 'journal'."],
            rows,
        )
        self.assertFalse(DataEntryEntry.objects.filter(user=self.user).exists())
        self.assertFalse(
            DataEntryRun.objects.filter(
                user=self.user,
                definition__normalized_name="journal",
            ).exists()
        )

    def test_typo_suggestion_prefers_primary_command_and_alias(self):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")

        rows = self._dispatch(".remore")
        self.assertEqual(["Did you mean: .undo (.remove)?"], rows)

    def test_help_is_context_aware_for_numeric_entry(self):
        self._dispatch(".create weight float")
        self._dispatch(".start weight")

        rows = self._dispatch(".help")
        rendered = "\n".join(rows)
        self.assertIn("Active gather: weight", rendered)
        self.assertIn("To leave this capture now, use .cancel.", rendered)
        self.assertIn(
            "To leave this capture, clear queued future prompts, and pause this gatherer, use .stopall.",
            rendered,
        )
        self.assertIn("Enter one numeric value", rendered)
        self.assertIn(".save", rendered)
        self.assertIn(
            ".undo removes the previous fragment while you are capturing.", rendered
        )

    def test_help_without_active_gather_mentions_undo_saved_capture(self):
        rows = self._dispatch(".help")
        rendered = "\n".join(rows)
        self.assertIn(".undo", rendered)
        self.assertIn(
            ".undo — remove the last fragment or latest saved entry",
            rendered,
        )

    def test_ai_cannot_be_enabled_for_numeric_gather(self):
        self._dispatch(".create weight float")
        self._dispatch(".start weight")

        rows = self._dispatch(".ai on")

        rendered = "\n".join(rows)
        self.assertIn("AI is not available for float gathers.", rendered)

    def test_ai_preview_is_rejected_for_numeric_gather(self):
        self._dispatch(".create weight float")
        self._dispatch(".start weight")

        rows = self._dispatch(".ai")

        rendered = "\n".join(rows)
        self.assertIn("AI preview is not available for float gathers.", rendered)

    def test_delete_gatherer_removes_definition_and_entries(self):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")
        self._dispatch("first line")
        self._dispatch(".done")

        rows = self._dispatch(".delete journal")

        self.assertTrue(any("Deleted gatherer 'journal'" in row for row in rows))
        self.assertFalse(
            DataEntryDefinition.objects.filter(
                user=self.user, normalized_name="journal"
            ).exists()
        )

    def test_start_promotes_matching_scheduled_run(self):
        self._dispatch(".create journal text 1d")
        definition = DataEntryDefinition.objects.get(
            user=self.user,
            normalized_name="journal",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            scheduled_for=timezone.now(),
            service="xmpp",
        )

        self._dispatch(".start journal")
        run = DataEntryRun.objects.get(user=self.user, definition=definition)
        self.assertEqual(DataEntryRun.Status.COLLECTING, run.status)

    def test_start_persistent_run_reports_remaining_count(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            settings={"persist_enabled": True, "persist_amount": 3},
        )

        rows = self._dispatch(".start journal")

        rendered = "\n".join(rows)
        self.assertIn("Started 'journal' (Manual Text).", rendered)
        self.assertIn("Persist entries left including this one: 3.", rendered)
        self.assertIn(".save", rendered)

        run = DataEntryRun.objects.get(user=self.user, definition=definition)
        self.assertEqual(
            {
                "persist_enabled": True,
                "persist_unlimited": False,
                "persist_remaining": 3,
            },
            run.settings,
        )

    def test_unlimited_persistent_run_reports_unlimited(self):
        DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            settings={"persist_enabled": True, "persist_amount": 0},
        )

        rows = self._dispatch(".start journal")

        rendered = "\n".join(rows)
        self.assertIn("Persist entries left: unlimited.", rendered)
        self.assertNotIn("Persist entries left including this one: 0.", rendered)

    def test_persistent_integer_run_does_not_advertise_save_and_continue_hint(self):
        DataEntryDefinition.objects.create(
            user=self.user,
            name="workout",
            normalized_name="workout",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
            settings={"persist_enabled": True, "persist_amount": 3},
        )

        rows = self._dispatch(".start workout")

        rendered = "\n".join(rows)
        self.assertIn("Each message saves immediately.", rendered)
        self.assertNotIn(".save to save and continue", rendered)

    def test_save_command_without_active_feedback_finishes_active_manual_gather(self):
        DataEntryDefinition.objects.create(
            user=self.user,
            name="workout",
            normalized_name="workout",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )

        self._dispatch(".start workout")
        self._dispatch("line one")
        rows = self._dispatch(".save")

        self.assertTrue(any("Saved 'workout'" in row for row in rows))

    def test_scheduler_queues_due_runs_without_interrupting_active_capture(self):
        due_definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            schedule_expression="1d",
        )
        due_definition.created_at = timezone.now() - timezone.timedelta(days=2)
        due_definition.save(update_fields=["created_at", "updated_at"])

        active_definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="mood",
            normalized_name="mood",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=active_definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
            channel_identifier="data-entry-user@example.test",
            sender_identifier="data-entry-user@example.test",
        )

        summary = data_entry.enqueue_due_runs(now=timezone.now())

        self.assertEqual(1, summary["created"])
        active_run = data_entry._current_active_run(self.user)
        self.assertIsNotNone(active_run)
        self.assertEqual(active_definition.id, active_run.definition_id)
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user,
                definition=due_definition,
                status=DataEntryRun.Status.SCHEDULED,
            ).exists()
        )

    def test_finalize_promotes_next_scheduled_run(self):
        current_definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="current",
            normalized_name="current",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        next_definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="next",
            normalized_name="next",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        current_run = DataEntryRun.objects.create(
            user=self.user,
            definition=current_definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
            channel_identifier="data-entry-user@example.test",
            sender_identifier="data-entry-user@example.test",
        )
        DataEntryFragment.objects.create(
            user=self.user,
            run=current_run,
            ordinal=1,
            text="hello",
            source_service="xmpp",
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=next_definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
            scheduled_for=timezone.now(),
        )

        result = async_to_sync(data_entry.finalize_run)(self.user)

        self.assertIn("Saved 'current'.", result.responses)
        self.assertIn("Started 'next' (Manual Text).", result.responses)
        promoted = DataEntryRun.objects.get(
            user=self.user,
            definition=next_definition,
        )
        self.assertEqual(DataEntryRun.Status.COLLECTING, promoted.status)

    def test_finalize_persistent_run_continues_without_showing_zero_remaining(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            settings={"persist_enabled": True, "persist_amount": 2},
        )

        self._dispatch(".start journal")
        self._dispatch("first")

        rows = self._dispatch(".done")

        rendered = "\n".join(rows)
        self.assertEqual(1, len(rows))
        self.assertIn("Saved 'journal'.", rendered)
        self.assertIn("Continued 'journal' (Manual Text).", rendered)
        self.assertIn("Persist entries left including this one: 1.", rendered)
        self.assertNotIn("Persist entries left including this one: 0.", rendered)
        self.assertEqual(
            1,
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
                status=DataEntryRun.Status.COLLECTING,
            ).count(),
        )

    def test_persistent_done_saves_current_entry_and_stops_chain(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            settings={"persist_enabled": True, "persist_amount": 4},
        )

        self._dispatch(".start journal")
        self._dispatch("first")

        result = async_to_sync(data_entry.persistent_done)(self.user)

        rendered = "\n".join(result.responses)
        self.assertIn("Saved 'journal'.", rendered)
        self.assertNotIn("Continued 'journal'", rendered)
        self.assertEqual(
            1,
            DataEntryEntry.objects.filter(
                user=self.user, definition=definition
            ).count(),
        )
        self.assertEqual(
            1,
            DataEntryRun.objects.filter(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.SUBMITTED,
            ).count(),
        )
        self.assertFalse(
            DataEntryRun.objects.filter(
                user=self.user,
                definition=definition,
                status=DataEntryRun.Status.COLLECTING,
            ).exists()
        )

    def test_dismiss_scheduled_runs_keeps_active_run(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="current",
            normalized_name="current",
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
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
        )

        result = async_to_sync(data_entry.dismiss_scheduled_runs)(
            self.user,
            definition=definition,
        )

        self.assertIn("Dismissed 2 queued prompt(s) for 'current'.", result.responses)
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

    def test_stopall_cancels_active_and_dismisses_future_runs(self):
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

        rows = self._dispatch(".stopall")

        rendered = "\n".join(rows)
        self.assertIn("Cancelled 'journal'.", rendered)
        self.assertIn("Dismissed 1 queued prompt(s) for 'journal'.", rendered)
        self.assertIn("Paused 'journal' for future prompts.", rendered)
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

    def test_timeout_stale_runs_marks_old_active_runs(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="notes",
            normalized_name="notes",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
        )
        stale_updated_at = timezone.now() - timezone.timedelta(hours=24)
        DataEntryRun.objects.filter(id=run.id).update(updated_at=stale_updated_at)

        summary = data_entry.timeout_stale_runs(now=timezone.now())

        self.assertEqual(1, summary["timed_out"])
        run.refresh_from_db()
        self.assertEqual(DataEntryRun.Status.TIMED_OUT, run.status)
        self.assertIsNotNone(run.timed_out_at)

    def test_timeout_does_not_mark_scheduled_runs(self):
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="notes",
            normalized_name="notes",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            schedule_expression="1m",
        )
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
            scheduled_for=timezone.now() - timezone.timedelta(minutes=5),
        )
        stale_updated_at = timezone.now() - timezone.timedelta(hours=24)
        DataEntryRun.objects.filter(id=run.id).update(updated_at=stale_updated_at)

        summary = data_entry.timeout_stale_runs(now=timezone.now())

        self.assertEqual(0, summary["timed_out"])
        run.refresh_from_db()
        self.assertEqual(DataEntryRun.Status.SCHEDULED, run.status)

    def test_scheduler_promotes_existing_scheduled_backlog(self):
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
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
            scheduled_for=timezone.now() - timezone.timedelta(minutes=1),
        )

        summary = async_to_sync(data_entry.process_scheduler_tick)(now=timezone.now())

        self.assertEqual(1, summary["promoted"])
        collecting = DataEntryRun.objects.filter(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
        ).count()
        scheduled = DataEntryRun.objects.filter(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SCHEDULED,
        ).count()
        self.assertEqual(1, collecting)
        self.assertGreaterEqual(scheduled, 1)

    def test_all_entry_types_can_be_captured(self):
        cases = [
            (
                "trip_report",
                "string",
                ["checkpoint alpha"],
                {"text": "checkpoint alpha", "transformed_text": "checkpoint alpha"},
            ),
            (
                "journal",
                "text",
                ["line one", "line two", ".done"],
                {
                    "text": "line one\nline two",
                    "transformed_text": "line one\nline two",
                },
            ),
            (
                "journal_ai",
                "text_ai",
                ["line one", ".done"],
                {"text": "line one", "transformed_text": "line one"},
            ),
            (
                "bullets",
                "bullets",
                ["first", "second", ".done"],
                {
                    "items": ["first", "second"],
                    "transformed_items": ["first", "second"],
                },
            ),
            (
                "bullets_ai",
                "bullets_ai",
                ["first", "second", ".done"],
                {
                    "items": ["first", "second"],
                    "transformed_items": ["first", "second"],
                },
            ),
            (
                "whole_number",
                "int",
                ["7"],
                {"value": 7},
            ),
            (
                "fractional",
                "float",
                ["7.5"],
                {"value": 7.5},
            ),
            (
                "morning_walk",
                "bool",
                ["yes"],
                {"value": True},
            ),
            (
                "did_not_do_it",
                "bool",
                ["nope"],
                {"value": False},
            ),
            (
                "photo",
                "image",
                ["https://example.test/photo.jpg", ".done"],
                {
                    "media_type": "image",
                    "items": [{"url": "https://example.test/photo.jpg"}],
                    "text": "https://example.test/photo.jpg",
                    "transformed_text": "https://example.test/photo.jpg",
                },
            ),
            (
                "clip",
                "video",
                ["https://example.test/clip.mp4", ".done"],
                {
                    "media_type": "video",
                    "items": [{"url": "https://example.test/clip.mp4"}],
                    "text": "https://example.test/clip.mp4",
                    "transformed_text": "https://example.test/clip.mp4",
                },
            ),
            (
                "memo",
                "audio",
                ["https://example.test/memo.ogg", ".done"],
                {
                    "media_type": "audio",
                    "items": [{"url": "https://example.test/memo.ogg"}],
                    "text": "https://example.test/memo.ogg",
                    "transformed_text": "https://example.test/memo.ogg",
                },
            ),
        ]

        for name, entry_type, commands, expected_payload in cases:
            with self.subTest(entry_type=entry_type):
                self._dispatch(f".create {name} {entry_type}")
                self._dispatch(f".start {name}")
                last_rows = []
                for command in commands:
                    last_rows = self._dispatch(command)
                definition = DataEntryDefinition.objects.get(
                    user=self.user,
                    normalized_name=name,
                )
                run = DataEntryRun.objects.filter(
                    user=self.user,
                    definition=definition,
                ).latest("created_at")
                entry = DataEntryEntry.objects.get(user=self.user, run=run)
                self.assertEqual(expected_payload, entry.structured_payload)
                self.assertEqual(DataEntryRun.Status.SUBMITTED, run.status)
                if entry_type in {"string", "int", "float"}:
                    self.assertTrue(any("Saved" in row for row in last_rows))


class SessionLogEdgeCaseTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "session-log-user",
            "session-log@example.com",
            "x",
        )

    def _dispatch(self, text: str) -> list[str]:
        rows: list[str] = []

        def _emit(value: str) -> None:
            rows.append(str(value or ""))

        async_to_sync(dispatch_builtin_gateway_command)(
            user=self.user,
            command_text=text,
            service="xmpp",
            channel_identifier="tester@example.com",
            sender_identifier="tester@example.com",
            source_message=None,
            message_meta={},
            payload={},
            emit=_emit,
        )
        return rows

    def test_session_log_standard_mode_requires_two_steps(self):
        """First message sets level, second is a reading."""
        self._dispatch(".create workout session_log")
        self._dispatch(".start workout")
        rows = self._dispatch("170")
        self.assertTrue(any("Level set to 170" in row for row in rows))
        # Run still active — not auto-submitted
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user, status=DataEntryRun.Status.COLLECTING
            ).exists()
        )

        rows = self._dispatch("30")
        self.assertTrue(any("Reading 1" in row for row in rows))
        # Still active
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user, status=DataEntryRun.Status.COLLECTING
            ).exists()
        )

        rows = self._dispatch(".done")
        self.assertTrue(any("Saved" in row for row in rows))
        entry = DataEntryEntry.objects.get(user=self.user)
        self.assertEqual(
            {"groups": [{"level": 170.0, "readings": [30.0]}], "total_readings": 1},
            entry.structured_payload,
        )

    def test_session_log_single_mode_auto_submits_on_one_number(self):
        """In single mode, one number = one saved entry immediately."""
        self._dispatch(".create steps session_log")
        self._dispatch(".start steps")
        self._dispatch(".single on")
        rows = self._dispatch("8000")
        # Should have auto-saved
        run = DataEntryRun.objects.filter(user=self.user).latest("created_at")
        entry = DataEntryEntry.objects.get(user=self.user, run=run)
        self.assertEqual(DataEntryRun.Status.SUBMITTED, run.status)
        self.assertEqual(
            {"groups": [{"level": 0.0, "readings": [8000.0]}], "total_readings": 1},
            entry.structured_payload,
        )

    def test_session_log_single_mode_with_custom_level(self):
        """Single mode respects .set for level before reading."""
        self._dispatch(".create hr session_log")
        self._dispatch(".start hr")
        self._dispatch(".single on")
        self._dispatch(".set 160")
        self._dispatch("72")  # reading at level 160
        run = DataEntryRun.objects.filter(user=self.user).latest("created_at")
        entry = DataEntryEntry.objects.get(user=self.user, run=run)
        self.assertEqual(DataEntryRun.Status.SUBMITTED, run.status)
        self.assertEqual(
            {"groups": [{"level": 160.0, "readings": [72.0]}], "total_readings": 1},
            entry.structured_payload,
        )

    def test_session_log_single_mode_toggle_off_restores_standard_flow(self):
        """Toggling single off returns to standard two-step flow."""
        self._dispatch(".create bpm session_log")
        self._dispatch(".start bpm")
        self._dispatch(".single on")
        self._dispatch(".single off")
        rows = self._dispatch("170")
        self.assertTrue(any("Level set to 170" in row for row in rows))
        # Not auto-submitted
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user, status=DataEntryRun.Status.COLLECTING
            ).exists()
        )

    def test_session_log_cannot_finalize_without_readings(self):
        """Standard mode: .done with only a level (no readings) is rejected."""
        self._dispatch(".create workout session_log")
        self._dispatch(".start workout")
        self._dispatch("170")  # sets level only
        rows = self._dispatch(".done")
        self.assertTrue(any("No readings" in row for row in rows))
        # Run still active
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user, status=DataEntryRun.Status.COLLECTING
            ).exists()
        )

    def test_session_log_single_rejects_non_numeric(self):
        """Non-numeric input in single mode returns an error, does not crash."""
        self._dispatch(".create workout session_log")
        self._dispatch(".start workout")
        self._dispatch(".single on")
        rows = self._dispatch("hello")
        self.assertTrue(any("number" in row.lower() for row in rows))
        # Run still active — nothing submitted
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user, status=DataEntryRun.Status.COLLECTING
            ).exists()
        )

    def test_convert_integer_to_session_log_single(self):
        """Converting an integer gatherer with existing entries to session_log single mode."""
        self._dispatch(".create pushups int")
        self._dispatch(".start pushups")
        self._dispatch("20")  # creates entry with value: 20

        rows = self._dispatch(".convert pushups session_log --single")
        self.assertTrue(any("Converted" in row for row in rows))

        definition = DataEntryDefinition.objects.get(
            user=self.user, normalized_name="pushups"
        )
        self.assertEqual("session_log", definition.entry_type)
        self.assertTrue(definition.settings.get("session_log_single"))

        entry = DataEntryEntry.objects.get(user=self.user, definition=definition)
        self.assertEqual(
            {"groups": [{"level": 0.0, "readings": [20.0]}], "total_readings": 1},
            entry.structured_payload,
        )

    def test_convert_integer_to_session_log_grouped(self):
        """Converting an integer gatherer to session_log grouped mode with level."""
        self._dispatch(".create reps int")
        self._dispatch(".start reps")
        self._dispatch("15")

        self._dispatch(".convert reps session_log --level 50")

        definition = DataEntryDefinition.objects.get(
            user=self.user, normalized_name="reps"
        )
        self.assertEqual("session_log", definition.entry_type)
        self.assertFalse(definition.settings.get("session_log_single"))

        entry = DataEntryEntry.objects.get(user=self.user, definition=definition)
        self.assertEqual(
            {"groups": [{"level": 50.0, "readings": [15.0]}], "total_readings": 1},
            entry.structured_payload,
        )

    def test_integer_and_session_log_together_do_not_interfere(self):
        """Integer gatherer and session_log gatherer are independent."""
        self._dispatch(".create pushups int")
        self._dispatch(".create workout session_log")

        # Submit integer
        self._dispatch(".start pushups")
        self._dispatch("25")
        self.assertEqual(1, DataEntryEntry.objects.filter(user=self.user).count())

        # Submit session_log
        self._dispatch(".start workout")
        self._dispatch("100")  # level
        self._dispatch("30")  # reading
        self._dispatch(".done")
        self.assertEqual(2, DataEntryEntry.objects.filter(user=self.user).count())

        entries = {
            e.definition.normalized_name: e
            for e in DataEntryEntry.objects.filter(user=self.user).select_related(
                "definition"
            )
        }
        self.assertEqual({"value": 25.0}, entries["pushups"].structured_payload)
        self.assertEqual(
            {"groups": [{"level": 100.0, "readings": [30.0]}], "total_readings": 1},
            entries["workout"].structured_payload,
        )

    def test_helpall_resolves_via_ha_alias(self):
        """'.ha' resolves to '.helpall' and prints the full manual."""
        rows = self._dispatch(".ha")
        self.assertGreaterEqual(len(rows), 1)
        self.assertIn("GIA Gateway Manual", "\n".join(rows))

    def test_ha_is_not_blocked_by_disambiguation(self):
        """'.ha' resolves without ambiguity; '.he' resolves to 'help' (exempt logic)."""
        from core.gateway.definitions import (
            ambiguous_command_candidates,
            resolve_command,
        )

        # '.he' → help + helpall; helpall is exempt so only 1 non-exempt → not ambiguous
        result_he = ambiguous_command_candidates(".he")
        self.assertIsNone(result_he)
        # '.he' resolves directly to 'help' (single non-exempt candidate)
        resolution = resolve_command(".he")
        self.assertIsNotNone(resolution)
        self.assertEqual("help", resolution.spec.name)
        # '.ha' → only helpall alias → not ambiguous at all
        result_ha = ambiguous_command_candidates(".ha")
        self.assertIsNone(result_ha)

    def test_elitist_mode_reduces_response_to_dot(self):
        """In elitist mode, all gateway responses collapse to a single dot."""
        from core.models import UserGatewayProfile

        profile, _ = UserGatewayProfile.objects.get_or_create(user=self.user)
        profile.elitist_mode = True
        profile.save()

        self._dispatch(".create steps int")
        rows = self._dispatch(".start steps")
        self.assertEqual(["."], rows)

        rows = self._dispatch("100")
        self.assertEqual(["Saved 'steps'."], rows)

    def test_elitist_mode_shows_description_on_start(self):
        """In elitist mode, gatherer description appears instead of dot if set."""
        from core.models import UserGatewayProfile, DataEntryDefinition

        self._dispatch(".create mood int")
        DataEntryDefinition.objects.filter(
            user=self.user, normalized_name="mood"
        ).update(description="Rate your mood 1–10.")

        profile, _ = UserGatewayProfile.objects.get_or_create(user=self.user)
        profile.elitist_mode = True
        profile.save()

        rows = self._dispatch(".start mood")
        self.assertIn("Rate your mood 1–10.", rows)
        self.assertNotIn(".", rows)  # dot not shown when description present
