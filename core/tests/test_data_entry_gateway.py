from __future__ import annotations

from datetime import datetime, timezone as dt_timezone
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone

from core.gateway import data_entry
from core.gateway.builtin import (
    HELP_SCORE_COMPACT,
    HELP_SCORE_MINIMAL,
    dispatch_builtin_gateway_command,
)
from core.gateway.definitions import command_definitions, help_lines_for_command
from core.messaging import media_bridge
from core.models import (
    AI,
    DataEntryDefinition,
    DataEntryEntry,
    DataEntryEntryTag,
    DataEntryFragment,
    DataEntryRun,
    GatewayFeedback,
    OpenCodeServer,
    OpenCodeSessionLink,
    User,
    UserGatewayProfile,
)


class DataEntryGatewayTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "data-entry-user",
            "data-entry@example.com",
            "x",
        )
        data_entry._OPENCODE_RELAY_STATE.clear()

    def _opencode_message(
        self,
        *,
        role: str,
        message_id: str,
        text: str = "",
        created: int = 0,
        parts: list[dict] | None = None,
    ) -> dict:
        payload_parts = list(parts or [])
        if text:
            payload_parts.insert(
                0,
                {
                    "id": f"{message_id}-text",
                    "sessionID": "sess-1",
                    "messageID": message_id,
                    "type": "text",
                    "text": text,
                    "time": {"start": created, "end": created},
                    "metadata": {},
                },
            )
        return {
            "info": {
                "role": role,
                "time": {"created": created},
                "parentID": "",
                "modelID": "model-1",
                "providerID": "provider-1",
                "mode": "live",
                "agent": "",
                "path": "/code/xf",
                "cost": {},
                "tokens": {
                    "total": 0,
                    "input": 0,
                    "output": 0,
                    "reasoning": 0,
                    "cache": {"read": 0, "write": 0},
                },
                "finish": {},
                "id": message_id,
                "sessionID": "sess-1",
            },
            "parts": payload_parts,
        }

    def _live_definition(self) -> DataEntryDefinition:
        return DataEntryDefinition.objects.create(
            user=self.user,
            name="live relay",
            normalized_name="live relay",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            settings={
                "adapter_kind": "opencode",
                "adapter_opencode_base_url": "https://c.zm.is",
                "adapter_opencode_session_id": "sess-1",
                "adapter_opencode_mode": "live",
            },
        )

    def _dispatch(
        self, text: str, *, source_message=None, message_meta=None
    ) -> list[str]:
        rows: list[str] = []

        def _emit(value: str) -> None:
            rows.append(str(value or ""))

        handled = async_to_sync(dispatch_builtin_gateway_command)(
            user=self.user,
            command_text=text,
            service="xmpp",
            channel_identifier="tester@example.com",
            sender_identifier="tester@example.com",
            source_message=source_message,
            message_meta=dict(message_meta or {}),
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

    def test_boolean_auto_submit_accepts_falsy_tokens(self):
        self._dispatch(".create consent boolean")
        self._dispatch(".start consent")

        rows = self._dispatch("No")

        self.assertEqual(["Saved 'consent'."], rows)
        entry = DataEntryEntry.objects.get(user=self.user)
        self.assertEqual({"value": False}, entry.structured_payload)

    def test_boolean_auto_submit_rejects_unrecognized_tokens(self):
        self._dispatch(".create consent boolean")
        self._dispatch(".start consent")

        rows = self._dispatch("hi")

        self.assertEqual(
            [
                "Expected a boolean value. Try yes/no, y/n, true/false, on/off, or 1/0."
            ],
            rows,
        )
        self.assertFalse(DataEntryEntry.objects.filter(user=self.user).exists())
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user,
                status=DataEntryRun.Status.COLLECTING,
            ).exists()
        )

    def test_boolean_auto_submit_rejects_mixed_truthy_phrase(self):
        self._dispatch(".create consent boolean")
        self._dispatch(".start consent")

        rows = self._dispatch("truthy or other")

        self.assertEqual(
            [
                "Expected a boolean value. Try yes/no, y/n, true/false, on/off, or 1/0."
            ],
            rows,
        )
        self.assertFalse(DataEntryEntry.objects.filter(user=self.user).exists())
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user,
                status=DataEntryRun.Status.COLLECTING,
            ).exists()
        )

    @patch("core.gateway.data_entry.hub_billing.record_usage_for_user")
    def test_create_definition_records_gather_definition_usage(
        self, mocked_record_usage
    ):
        rows = self._dispatch(".create pushups float")

        self.assertTrue(any("Created gatherer 'pushups'" in row for row in rows))
        mocked_record_usage.assert_called_once()
        self.assertEqual(
            "gather_definitions", mocked_record_usage.call_args.kwargs["meter_code"]
        )

    @patch("core.gateway.data_entry.hub_billing.record_usage_for_user")
    def test_finalize_run_records_gather_entry_usage(self, mocked_record_usage):
        self._dispatch(".create steps int")
        self._dispatch(".start steps")

        rows = self._dispatch("100")

        self.assertEqual(["Saved 'steps'."], rows)
        self.assertEqual(
            ["gather_definitions", "gather_entries"],
            [call.kwargs["meter_code"] for call in mocked_record_usage.call_args_list],
        )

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

    @patch("core.gateway.data_entry._submit_run_to_opencode", new_callable=AsyncMock)
    def test_live_opencode_string_gather_stages_image_attachment(self, mocked_submit):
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
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            channel_identifier="user@example.com",
            sender_identifier="user@example.com",
        )
        blob_key = media_bridge.put_blob(
            "signal", b"png-bytes", "photo.png", "image/png"
        )
        source_message = SimpleNamespace(
            id="signal-msg-1",
            source_service="signal",
            message_meta={
                "attachments": [
                    {
                        "blob_key": str(blob_key),
                        "filename": "photo.png",
                    }
                ]
            },
        )

        rows = self._dispatch("", source_message=source_message)

        self.assertEqual(["agent reply"], rows)
        mocked_submit.assert_awaited_once()
        _args, kwargs = mocked_submit.await_args
        self.assertEqual(1, len(kwargs["fragments"]))
        fragment_text = kwargs["fragments"][0]
        self.assertIn(data_entry.OPENCODE_ATTACHMENT_LINE_PREFIX, fragment_text)
        self.assertIn("opencode-attachments/", fragment_text)
        self.assertIn("photo.png", fragment_text)

    @patch("core.gateway.data_entry._submit_run_to_opencode", new_callable=AsyncMock)
    def test_queue_opencode_manual_text_gather_submits_staged_image_on_done(
        self, mocked_submit
    ):
        mocked_submit.return_value = ["queued reply"]
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            settings={
                "adapter_kind": "opencode",
                "adapter_opencode_mode": "queue",
                "adapter_opencode_base_url": "http://localhost:4096",
                "adapter_opencode_session_id": "sess-1",
            },
        )
        self._dispatch(".start journal")
        blob_key = media_bridge.put_blob(
            "signal", b"png-bytes", "photo.png", "image/png"
        )
        source_message = SimpleNamespace(
            id="signal-msg-2",
            source_service="signal",
            message_meta={
                "signal": {
                    "attachments": [
                        {
                            "blob_key": str(blob_key),
                            "filename": "photo.png",
                        }
                    ]
                }
            },
        )

        self.assertEqual([], self._dispatch("", source_message=source_message))
        rows = self._dispatch(".done")

        self.assertIn("Saved 'journal'.", rows)
        mocked_submit.assert_awaited_once()
        entry = DataEntryEntry.objects.get(user=self.user, definition=definition)
        self.assertIn(data_entry.OPENCODE_ATTACHMENT_LINE_PREFIX, entry.original_text)
        self.assertIn("opencode-attachments/", entry.original_text)
        self.assertIn("photo.png", entry.original_text)

    @patch(
        "core.gateway.data_entry._extract_attachment_ocr_text", new_callable=AsyncMock
    )
    def test_xmpp_gateway_attachment_ocr_saves_string_entry_from_message_meta(
        self, mocked_ocr
    ):
        mocked_ocr.return_value = "scanned call sign"
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="manual",
            normalized_name="manual",
            entry_type=DataEntryDefinition.EntryType.STRING,
            settings={"ocr_enabled": True},
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            channel_identifier="tester@example.com",
            sender_identifier="tester@example.com",
        )
        blob_key = media_bridge.put_blob("xmpp", b"png-bytes", "photo.png", "image/png")

        rows = self._dispatch(
            "",
            message_meta={
                "xmpp": {
                    "attachments": [
                        {
                            "blob_key": str(blob_key),
                            "filename": "photo.png",
                        }
                    ]
                }
            },
        )

        self.assertTrue(any("Saved 'manual'." in row for row in rows))
        entry = DataEntryEntry.objects.get(user=self.user, definition=definition)
        self.assertEqual("scanned call sign", entry.original_text)

    @patch(
        "core.gateway.data_entry._extract_attachment_ocr_text", new_callable=AsyncMock
    )
    def test_attachment_ocr_supports_integer_gathers(self, mocked_ocr):
        mocked_ocr.return_value = "42"
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="count",
            normalized_name="count",
            entry_type=DataEntryDefinition.EntryType.INTEGER,
            settings={"ocr_enabled": True},
        )
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            channel_identifier="tester@example.com",
            sender_identifier="tester@example.com",
        )
        blob_key = media_bridge.put_blob(
            "xmpp", b"png-bytes", "digits.png", "image/png"
        )

        rows = self._dispatch(
            "",
            message_meta={
                "xmpp": {
                    "attachments": [
                        {
                            "blob_key": str(blob_key),
                            "filename": "digits.png",
                        }
                    ]
                }
            },
        )

        self.assertTrue(any("Saved 'count'." in row for row in rows))
        entry = DataEntryEntry.objects.get(user=self.user, definition=definition)
        self.assertEqual(42, entry.structured_payload["value"])

    def test_provider_command_lists_and_sets_default_provider(self):
        first = AI.objects.create(
            user=self.user, name="Alpha", model="alpha", api_key="a"
        )
        second = AI.objects.create(
            user=self.user, name="Beta", model="beta", api_key="b"
        )

        result = async_to_sync(data_entry.list_ai_providers)(self.user)
        rendered = "\n".join(result.responses)
        self.assertIn(f"1. Alpha -> alpha [current] [#{first.id}]", rendered)
        self.assertIn(f"2. Beta -> beta [#{second.id}]", rendered)

        result = async_to_sync(data_entry.set_ai_provider)(self.user, "2")
        self.assertEqual([f"AI provider set to Beta [#{second.id}]."], result.responses)

        profile = UserGatewayProfile.objects.get(user=self.user)
        self.assertEqual(second.id, profile.settings["default_ai_model_id"])

        result = async_to_sync(data_entry.list_ai_providers)(self.user)
        self.assertIn(
            f"2. Beta -> beta [current] [#{second.id}]", "\n".join(result.responses)
        )

    def test_model_command_lists_adds_sets_and_deletes_saved_provider_models(self):
        provider = AI.objects.create(
            user=self.user,
            name="LLM7",
            base_url="https://api.llm7.io/v1",
            api_key="a",
            model="gpt-oss-20b",
            available_models=[{"name": "gpt-oss-20b", "provider_model": "gpt-oss-20b"}],
        )

        result = async_to_sync(data_entry.list_provider_models)(self.user)
        rendered = "\n".join(result.responses)
        self.assertIn("Models for LLM7:", rendered)
        self.assertIn("1. gpt-oss-20b [current]", rendered)

        result = async_to_sync(data_entry.manage_provider_model)(
            self.user, ["add", "fast", "codestral-latest"]
        )
        self.assertEqual(
            ["Saved model fast (codestral-latest) for LLM7."], result.responses
        )

        result = async_to_sync(data_entry.list_provider_models)(self.user)
        rendered = "\n".join(result.responses)
        self.assertIn("2. fast (codestral-latest)", rendered)

        result = async_to_sync(data_entry.manage_provider_model)(
            self.user, ["set", "2"]
        )
        self.assertEqual(["Provider model set to 2. fast for LLM7."], result.responses)

        provider.refresh_from_db()
        self.assertEqual("codestral-latest", provider.model)

        result = async_to_sync(data_entry.manage_provider_model)(
            self.user, ["del", "2"]
        )
        self.assertEqual(["Deleted saved model 2. fast from LLM7."], result.responses)

        provider.refresh_from_db()
        self.assertEqual("gpt-oss-20b", provider.model)
        self.assertEqual(
            [{"name": "gpt-oss-20b", "provider_model": "gpt-oss-20b"}],
            provider.available_models,
        )

    @patch(
        "core.gateway.data_entry.ai_runner.fetch_provider_models",
        new_callable=AsyncMock,
    )
    def test_model_fetch_refreshes_saved_models_for_current_provider(
        self, mocked_fetch
    ):
        mocked_fetch.return_value = ["gpt-oss-20b", "codestral-latest"]
        provider = AI.objects.create(
            user=self.user,
            name="LLM7",
            base_url="https://api.llm7.io/v1",
            api_key="a",
            model="gpt-oss-20b",
        )

        rows = self._dispatch(".model fetch")

        self.assertIn("Fetched 2 model(s) for LLM7.", "\n".join(rows))
        provider.refresh_from_db()
        self.assertEqual(
            [
                {"name": "gpt-oss-20b", "provider_model": "gpt-oss-20b"},
                {"name": "codestral-latest", "provider_model": "codestral-latest"},
            ],
            provider.available_models,
        )

    def test_plural_provider_and_models_commands_are_visible_and_work(self):
        AI.objects.create(
            user=self.user,
            name="LLM7",
            base_url="https://api.llm7.io/v1",
            api_key="a",
            model="gpt-oss-20b",
            available_models=[{"name": "gpt-oss-20b", "provider_model": "gpt-oss-20b"}],
        )

        provider_rows = self._dispatch(".providers")
        self.assertIn("AI providers:", "\n".join(provider_rows))

        model_rows = self._dispatch(".models")
        self.assertIn("Models for LLM7:", "\n".join(model_rows))

    @patch(
        "core.gateway.data_entry.opencode_adapter.list_available_models",
        new_callable=AsyncMock,
    )
    def test_opencode_model_helper_numbers_available_session_models(
        self, mocked_list_available_models
    ):
        mocked_list_available_models.return_value = [
            {
                "provider_id": "blaze",
                "provider_name": "Blaze",
                "model_id": "alpha-fast",
                "display_name": "Alpha Fast",
            },
            {
                "provider_id": "blaze",
                "provider_name": "Blaze",
                "model_id": "beta-deep",
                "display_name": "Beta Deep",
            },
        ]
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Ext",
            normalized_name="ext",
            base_url="https://c.zm.is",
            username="u",
            password="p",
        )
        session = OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Research",
            remote_session_id="ses-1",
        )
        self._dispatch(".create manual text")
        definition = DataEntryDefinition.objects.get(
            user=self.user, normalized_name="manual"
        )
        definition.opencode_session = session
        definition.save(update_fields=["opencode_session", "updated_at"])
        self._dispatch(".start manual")

        run = DataEntryRun.objects.get(
            user=self.user, definition=definition, status=DataEntryRun.Status.COLLECTING
        )
        run.definition = definition
        rows, active = async_to_sync(data_entry._numbered_opencode_models)(run)

        self.assertEqual(("", ""), active)
        self.assertEqual(2, len(rows))
        self.assertEqual("Alpha Fast", rows[0]["display_name"])
        self.assertEqual("alpha-fast", rows[0]["model_id"])
        self.assertEqual("blaze", rows[0]["provider_id"])
        self.assertEqual(2, rows[1]["number"])

    def test_output_command_sets_short_mode_for_active_opencode_gather(self):
        definition = self._live_definition()
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
            channel_identifier="tester@example.com",
        )

        rows = self._dispatch(".output")

        self.assertEqual("OpenCode output mode set to short.", rows[0])
        run.refresh_from_db()
        self.assertEqual(
            {
                "output": True,
                "thinking": False,
                "tools": False,
                "accounting": False,
                "permissions": False,
                "progress": False,
                "stream": False,
                "output_max_lines": 0,
                "tool_output_max_lines": 3,
            },
            run.settings["opencode_output_settings"],
        )

    def test_help_for_active_opencode_gather_mentions_output_command(self):
        definition = self._live_definition()
        DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
            channel_identifier="tester@example.com",
        )

        rows = self._dispatch(".help")

        rendered = "\n".join(rows)
        self.assertIn(".output [short|xshort|normal|all]", rendered)
        self.assertIn(
            "Use .output to control XMPP OpenCode verbosity for this gather.",
            rendered,
        )

    def test_every_registered_command_has_detailed_help(self):
        missing = [
            spec.name
            for spec in command_definitions()
            if help_lines_for_command(spec.name) is None
        ]
        self.assertEqual([], missing)

    def test_help_resolves_alias_and_unique_prefix_targets(self):
        rows = self._dispatch(".help lg")
        self.assertIn("Usage: .list", "\n".join(rows))

        rows = self._dispatch(".help out")
        rendered = "\n".join(rows)
        self.assertIn("Usage: .output [short|xshort|normal|all] [flags]", rendered)
        self.assertIn(
            "Controls XMPP verbosity for the active OpenCode-linked gather.", rendered
        )

    def test_help_reports_ambiguous_command_topics(self):
        rows = self._dispatch(".help m")
        self.assertEqual(["Ambiguous command help: .max, .min, .model."], rows)

    def test_help_provider_and_model_topics_exist(self):
        provider_rows = self._dispatch(".help provider")
        self.assertIn("Usage: .providers [list|set <number>]", "\n".join(provider_rows))

        model_rows = self._dispatch(".help model")
        self.assertIn(
            "Usage: .models [list|ls|l|fetch|set <number>|add <name> [provider_model]|del <number>]",
            "\n".join(model_rows),
        )

    @patch("core.gateway.data_entry._send_run_xmpp_message", new_callable=AsyncMock)
    def test_output_xshort_suppresses_reasoning_and_truncates_output(
        self, mocked_send_run_xmpp_message
    ):
        definition = self._live_definition()
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
            channel_identifier="tester@example.com",
            settings={
                "opencode_output_settings": {
                    "output": True,
                    "thinking": False,
                    "tools": False,
                    "accounting": False,
                    "permissions": False,
                    "progress": False,
                    "stream": False,
                    "output_max_lines": 3,
                    "tool_output_max_lines": 3,
                }
            },
        )

        parts = [
            {"type": "reasoning", "text": "hidden chain"},
            {"type": "text", "text": "line 1\nline 2\nline 3\nline 4"},
        ]

        texts = async_to_sync(data_entry._relay_assistant_parts)(run, parts)

        self.assertEqual(["line 1\nline 2\nline 3\nline 4"], texts)
        self.assertEqual([], mocked_send_run_xmpp_message.await_args_list)
        self.assertEqual(
            "line 1\nline 2\nline 3\n... (1 more lines, react ➕ to expand)",
            data_entry._format_run_output_text(run, texts[0]),
        )

    @patch(
        "core.gateway.data_entry.opencode_adapter.fetch_session_detail",
        new_callable=AsyncMock,
    )
    @patch(
        "core.gateway.data_entry.opencode_adapter.create_session",
        new_callable=AsyncMock,
    )
    def test_clear_definition_opencode_context_detaches_from_group_session(
        self, mocked_create_session, mocked_fetch_session_detail
    ):
        mocked_create_session.return_value = {"id": "ses-2", "name": "Fresh context"}
        mocked_fetch_session_detail.return_value = {
            "id": "ses-2",
            "name": "Fresh context",
        }
        server = OpenCodeServer.objects.create(
            user=self.user,
            name="Ext",
            normalized_name="ext",
            base_url="https://c.zm.is",
            username="u",
            password="p",
        )
        group_session = OpenCodeSessionLink.objects.create(
            user=self.user,
            server=server,
            name="Shared",
            remote_session_id="ses-1",
        )
        from core.models import DataEntryGroup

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

        session_link, session_id = async_to_sync(
            data_entry.clear_definition_opencode_context
        )(definition)

        definition.refresh_from_db()
        group.refresh_from_db()
        self.assertEqual("ses-2", session_id)
        self.assertIsNotNone(session_link)
        self.assertEqual(session_link.id, definition.opencode_session_id)
        self.assertEqual(group_session.id, group.opencode_session_id)
        self.assertNotEqual(group_session.id, definition.opencode_session_id)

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

    @patch("core.gateway.data_entry.transport.send_message_raw", new_callable=AsyncMock)
    def test_feedback_mode_queues_current_run_output_instead_of_sending(
        self, mocked_send_message_raw
    ):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")
        self._dispatch(".f")
        run = DataEntryRun.objects.get(
            user=self.user, status=DataEntryRun.Status.COLLECTING
        )

        message_id = async_to_sync(data_entry._send_run_xmpp_message)(
            run, "OpenCode addressing"
        )

        self.assertEqual("", message_id)
        mocked_send_message_raw.assert_not_awaited()
        queued = async_to_sync(data_entry.drain_pending_output_items)(
            self.user,
            current_run=run,
            include_current=True,
        )
        self.assertEqual(
            [{"run_name": "journal", "text": "OpenCode addressing", "quoted": False}],
            queued,
        )

    def test_feedback_mode_absorbs_queued_current_run_output_on_append(self):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")
        self._dispatch(".f")
        run = DataEntryRun.objects.get(
            user=self.user, status=DataEntryRun.Status.COLLECTING
        )
        async_to_sync(data_entry._send_run_xmpp_message)(run, "OpenCode addressing")

        rows = self._dispatch("this breaks")

        self.assertEqual(["[+>] Feedback noted (2 lines)."], rows)
        feedback = GatewayFeedback.objects.get(user=self.user)
        self.assertEqual("OpenCode addressing\nthis breaks", feedback.body)

    def test_feedback_mode_absorbs_queued_current_run_output_on_save(self):
        self._dispatch(".create journal text")
        self._dispatch(".start journal")
        self._dispatch(".f")
        run = DataEntryRun.objects.get(
            user=self.user, status=DataEntryRun.Status.COLLECTING
        )
        async_to_sync(data_entry._send_run_xmpp_message)(run, "OpenCode addressing")

        rows = self._dispatch(".save")

        self.assertTrue(any("Submitted feedback #" in row for row in rows))
        feedback = GatewayFeedback.objects.get(user=self.user)
        self.assertEqual(GatewayFeedback.Status.SUBMITTED, feedback.status)
        self.assertEqual("OpenCode addressing", feedback.body)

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

    def test_help_level_progression_and_help_reset(self):
        from core.models import UserGatewayProfile

        DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
        )
        profile, _ = UserGatewayProfile.objects.get_or_create(user=self.user)

        profile.expertise_score = HELP_SCORE_COMPACT
        profile.help_boost_until = None
        profile.save(
            update_fields=["expertise_score", "help_boost_until", "updated_at"]
        )
        rows = self._dispatch(".start journal")
        rendered = "\n".join(rows)
        self.assertIn(".save to finish, .cancel to stop.", rendered)
        self.assertNotIn("context-aware help", rendered)
        self._dispatch(".cancel")

        profile.refresh_from_db()
        profile.expertise_score = HELP_SCORE_MINIMAL
        profile.help_boost_until = None
        profile.save(
            update_fields=["expertise_score", "help_boost_until", "updated_at"]
        )
        rows = self._dispatch(".start journal")
        rendered = "\n".join(rows)
        self.assertIn("Started 'journal' (Manual Text).", rendered)
        self.assertNotIn(".save to finish", rendered)
        self._dispatch(".cancel")

        rows = self._dispatch(".he")
        self.assertIn("Commands:", "\n".join(rows))
        profile.refresh_from_db()
        self.assertIsNotNone(profile.help_boost_until)

        rows = self._dispatch(".start journal")
        rendered = "\n".join(rows)
        self.assertIn(
            "Use .save to finish, .cancel to stop, .undo to remove the previous fragment, and .help for context-aware help.",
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

    def test_start_prompt_reports_last_entry_in_user_timezone(self):
        self.user.timezone = "America/New_York"
        self.user.save(update_fields=["timezone"])
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="morning walk",
            normalized_name="morning walk",
            entry_type=DataEntryDefinition.EntryType.BOOLEAN,
        )
        previous_run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        previous_entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=previous_run,
            original_text="yes",
            structured_payload={"value": True},
        )
        last_entry_at = datetime(2026, 4, 11, 12, 30, tzinfo=dt_timezone.utc)
        DataEntryEntry.objects.filter(id=previous_entry.id).update(
            created_at=last_entry_at,
            updated_at=last_entry_at,
        )

        rows = self._dispatch(".start morning walk")

        rendered = "\n".join(rows)
        self.assertIn(
            "Last entry: 2026-04-11 08:30 EDT (timezone: America/New_York).",
            rendered,
        )

    def test_start_prompt_reports_missing_last_entry_with_timezone(self):
        self.user.timezone = "Europe/London"
        self.user.save(update_fields=["timezone"])
        DataEntryDefinition.objects.create(
            user=self.user,
            name="morning walk",
            normalized_name="morning walk",
            entry_type=DataEntryDefinition.EntryType.BOOLEAN,
        )

        rows = self._dispatch(".start morning walk")

        rendered = "\n".join(rows)
        self.assertIn(
            "Last entry: none yet (timezone: Europe/London).",
            rendered,
        )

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

    def test_daily_schedule_uses_user_timezone(self):
        self.user.timezone = "America/New_York"
        self.user.save(update_fields=["timezone"])
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            schedule_expression="daily@09:00:00",
        )
        definition.created_at = datetime(2026, 4, 8, 12, 0, tzinfo=dt_timezone.utc)
        definition.save(update_fields=["created_at", "updated_at"])

        due_at = data_entry.next_due_at_for_definition(definition)

        self.assertEqual(
            datetime(2026, 4, 8, 13, 0, tzinfo=dt_timezone.utc),
            due_at.astimezone(dt_timezone.utc),
        )

    def test_schedule_window_uses_user_timezone(self):
        self.user.timezone = "America/New_York"
        self.user.save(update_fields=["timezone"])
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="journal",
            normalized_name="journal",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            schedule_expression="daily@09:00:00",
            schedule_window_start=9,
            schedule_window_end=10,
        )
        definition.created_at = datetime(2026, 4, 7, 12, 0, tzinfo=dt_timezone.utc)
        definition.save(update_fields=["created_at", "updated_at"])

        summary = data_entry.enqueue_due_runs(
            now=datetime(2026, 4, 8, 13, 5, tzinfo=dt_timezone.utc)
        )

        self.assertEqual(1, summary["created"])
        self.assertTrue(
            DataEntryRun.objects.filter(
                user=self.user,
                definition=definition,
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

    def test_scheduler_tick_notifies_start_prompt_with_last_entry_line(self):
        self.user.timezone = "America/New_York"
        self.user.save(update_fields=["timezone"])
        definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="special teas",
            normalized_name="special teas",
            entry_type=DataEntryDefinition.EntryType.BOOLEAN,
            description="Ayurvedic teas",
            schedule_expression="daily@09:00:00",
        )
        previous_run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.SUBMITTED,
        )
        previous_entry = DataEntryEntry.objects.create(
            user=self.user,
            definition=definition,
            run=previous_run,
            original_text="yes",
            structured_payload={"value": True},
        )
        last_entry_at = datetime(2026, 4, 11, 12, 10, tzinfo=dt_timezone.utc)
        DataEntryEntry.objects.filter(id=previous_entry.id).update(
            created_at=last_entry_at,
            updated_at=last_entry_at,
        )

        with patch(
            "core.gateway.data_entry.notify_xmpp_user",
            new=AsyncMock(),
        ) as mocked_notify:
            summary = async_to_sync(data_entry.process_scheduler_tick)(
                now=datetime(2026, 4, 12, 13, 0, tzinfo=dt_timezone.utc),
                service="xmpp",
            )

        self.assertEqual(1, summary["created"])
        self.assertEqual(1, summary["promoted"])
        mocked_notify.assert_awaited()
        scheduled_messages = mocked_notify.await_args_list[-1].args[1]
        rendered = "\n".join(scheduled_messages)
        self.assertIn("Started 'special teas' (Boolean).", rendered)
        self.assertIn(
            "Last entry: 2026-04-11 08:10 EDT (timezone: America/New_York).",
            rendered,
        )
        self.assertIn("Ayurvedic teas", rendered)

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

    def test_scheduler_supersedes_unanswered_scheduled_run_when_backlog_is_due(self):
        current_definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="special teas",
            normalized_name="special teas",
            entry_type=DataEntryDefinition.EntryType.BOOLEAN,
            schedule_expression="daily@21:32:00",
        )
        next_definition = DataEntryDefinition.objects.create(
            user=self.user,
            name="morning walk",
            normalized_name="morning walk",
            entry_type=DataEntryDefinition.EntryType.BOOLEAN,
            schedule_expression="daily@07:30:00",
        )
        active_run = DataEntryRun.objects.create(
            user=self.user,
            definition=current_definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
            channel_identifier="data-entry-user@example.test",
            sender_identifier="data-entry-user@example.test",
            scheduled_for=datetime(2026, 4, 11, 21, 32, tzinfo=dt_timezone.utc),
        )
        due_run = DataEntryRun.objects.create(
            user=self.user,
            definition=next_definition,
            status=DataEntryRun.Status.SCHEDULED,
            service="xmpp",
            scheduled_for=datetime(2026, 4, 12, 7, 30, tzinfo=dt_timezone.utc),
        )

        with patch(
            "core.gateway.data_entry.notify_xmpp_user",
            new=AsyncMock(),
        ) as mocked_notify:
            summary = async_to_sync(data_entry.process_scheduler_tick)(
                now=datetime(2026, 4, 12, 7, 30, 53, tzinfo=dt_timezone.utc),
                service="xmpp",
            )

        self.assertEqual(1, summary["timed_out"])
        self.assertEqual(1, summary["promoted"])
        active_run.refresh_from_db()
        due_run.refresh_from_db()
        self.assertEqual(DataEntryRun.Status.TIMED_OUT, active_run.status)
        self.assertEqual(DataEntryRun.Status.COLLECTING, due_run.status)
        self.assertGreaterEqual(mocked_notify.await_count, 2)
        self.assertIn(
            "Timed out 'special teas'.",
            mocked_notify.await_args_list[0].args[1],
        )
        rendered = "\n".join(mocked_notify.await_args_list[-1].args[1])
        self.assertIn("Started 'morning walk' (Boolean).", rendered)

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
                ["no"],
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
        data_entry._OPENCODE_RELAY_STATE.clear()

    def _opencode_message(
        self,
        *,
        role: str,
        message_id: str,
        text: str = "",
        created: int = 0,
        parts: list[dict] | None = None,
    ) -> dict:
        payload_parts = list(parts or [])
        if text:
            payload_parts.insert(
                0,
                {
                    "id": f"{message_id}-text",
                    "sessionID": "sess-1",
                    "messageID": message_id,
                    "type": "text",
                    "text": text,
                    "time": {"start": created, "end": created},
                    "metadata": {},
                },
            )
        return {
            "info": {
                "role": role,
                "time": {"created": created},
                "parentID": "",
                "modelID": "model-1",
                "providerID": "provider-1",
                "mode": "live",
                "agent": "",
                "path": "/code/xf",
                "cost": {},
                "tokens": {
                    "total": 0,
                    "input": 0,
                    "output": 0,
                    "reasoning": 0,
                    "cache": {"read": 0, "write": 0},
                },
                "finish": {},
                "id": message_id,
                "sessionID": "sess-1",
            },
            "parts": payload_parts,
        }

    def _live_definition(self) -> DataEntryDefinition:
        return DataEntryDefinition.objects.create(
            user=self.user,
            name="live relay",
            normalized_name="live relay",
            entry_type=DataEntryDefinition.EntryType.MANUAL_TEXT,
            settings={
                "adapter_kind": "opencode",
                "adapter_opencode_base_url": "https://c.zm.is",
                "adapter_opencode_session_id": "sess-1",
                "adapter_opencode_mode": "live",
            },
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
        self.assertIn("Gather Gateway Manual", "\n".join(rows))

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

    def test_d_prefix_resolves_to_done_without_alias_noise(self):
        from core.gateway.definitions import (
            ambiguous_command_candidates,
            resolve_command,
        )

        self.assertIsNone(ambiguous_command_candidates(".d"))
        resolution = resolve_command(".d")
        self.assertIsNotNone(resolution)
        self.assertEqual("done", resolution.spec.name)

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

    @patch("core.gateway.data_entry._send_run_xmpp_message", new_callable=AsyncMock)
    @patch("core.gateway.data_entry.opencode_adapter.list_session_messages")
    def test_relay_polls_revisions_for_same_assistant_message(
        self, mocked_list_session_messages, mocked_send_run_xmpp_message
    ):
        definition = self._live_definition()
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
            channel_identifier="m@zm.is/test",
        )
        started_ms = int(run.updated_at.timestamp() * 1000)
        mocked_list_session_messages.side_effect = [
            [
                self._opencode_message(
                    role="assistant",
                    message_id="assistant-1",
                    text="Before start",
                    created=started_ms - 1000,
                )
            ],
            [
                self._opencode_message(
                    role="assistant",
                    message_id="assistant-2",
                    text="First sentence.",
                    created=started_ms + 1000,
                )
            ],
            [
                self._opencode_message(
                    role="assistant",
                    message_id="assistant-2",
                    text="First sentence. Second sentence.",
                    created=started_ms + 1000,
                )
            ],
        ]

        async_to_sync(data_entry._relay_opencode_session_messages_once)()
        async_to_sync(data_entry._relay_opencode_session_messages_once)()
        async_to_sync(data_entry._relay_opencode_session_messages_once)()

        sent_bodies = [
            call.args[1] for call in mocked_send_run_xmpp_message.await_args_list
        ]
        self.assertEqual(["First sentence.", " Second sentence."], sent_bodies)

    @patch("core.gateway.data_entry._send_run_xmpp_message", new_callable=AsyncMock)
    @patch("core.gateway.data_entry.opencode_adapter.list_session_messages")
    def test_relay_restart_uses_started_at_not_updated_at_for_initial_skip_window(
        self, mocked_list_session_messages, mocked_send_run_xmpp_message
    ):
        definition = self._live_definition()
        run = DataEntryRun.objects.create(
            user=self.user,
            definition=definition,
            status=DataEntryRun.Status.COLLECTING,
            service="xmpp",
            channel_identifier="m@zm.is/test",
        )
        started_ms = int(run.started_at.timestamp() * 1000)
        DataEntryRun.objects.filter(id=run.id).update(updated_at=timezone.now())
        mocked_list_session_messages.side_effect = [
            [
                self._opencode_message(
                    role="assistant",
                    message_id="assistant-restart-1",
                    text="After restart.",
                    created=started_ms + 5000,
                )
            ],
            [
                self._opencode_message(
                    role="assistant",
                    message_id="assistant-restart-1",
                    text="After restart.",
                    created=started_ms + 5000,
                )
            ],
        ]

        async_to_sync(data_entry._relay_opencode_session_messages_once)()
        async_to_sync(data_entry._relay_opencode_session_messages_once)()

        sent_bodies = [
            call.args[1] for call in mocked_send_run_xmpp_message.await_args_list
        ]
        self.assertEqual(["After restart."], sent_bodies)

    @patch(
        "core.gateway.opencode_adapter.submit_message_detail", new_callable=AsyncMock
    )
    @patch(
        "core.gateway.opencode_adapter.list_session_messages", new_callable=AsyncMock
    )
    def test_stream_message_polls_session_messages_for_deltas(
        self, mocked_list_session_messages, mocked_submit_message_detail
    ):
        snapshots = count()
        partial = self._opencode_message(
            role="assistant",
            message_id="assistant-3",
            text="Alpha",
            created=1000,
        )
        expanded = self._opencode_message(
            role="assistant",
            message_id="assistant-3",
            text="Alpha Beta",
            created=1000,
        )

        async def _list_messages(*args, **kwargs):
            step = next(snapshots)
            if step == 0:
                return []
            if step == 1:
                return [partial]
            return [expanded]

        mocked_list_session_messages.side_effect = _list_messages
        mocked_submit_message_detail.return_value = {
            "body": expanded,
            "texts": ["Alpha Beta"],
            "parts": list(expanded["parts"]),
        }

        async def _collect():
            rows = []
            async for item in data_entry.opencode_adapter.stream_message(
                config={
                    "base_url": "https://c.zm.is",
                    "session_id": "sess-1",
                },
                prompt="test",
            ):
                rows.append(item)
            return rows

        rows = async_to_sync(_collect)()

        self.assertEqual("status", rows[0]["type"])
        self.assertEqual(
            ["Alpha", " Beta"],
            [row["text"] for row in rows if row.get("type") == "delta"],
        )
        self.assertEqual("final", rows[-1]["type"])
        self.assertEqual(["Alpha Beta"], rows[-1]["texts"])
