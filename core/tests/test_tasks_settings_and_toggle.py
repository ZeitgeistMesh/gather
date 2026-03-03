from __future__ import annotations

from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.urls import reverse
from django.test import TestCase, override_settings

from core.models import (
    ChatSession,
    ChatTaskSource,
    DerivedTask,
    ExternalChatLink,
    Message,
    Person,
    PersonIdentifier,
    TaskCompletionPattern,
    TaskProject,
    User,
)
from core.tasks.engine import process_inbound_task_intelligence
from core.views.compose import _command_options_for_channel, _toggle_task_announce_for_channel
from core.views.tasks import _apply_safe_defaults_for_user, _ensure_default_completion_patterns


class TaskSettingsBackfillTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("defaults-user", "defaults@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="Defaults Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="120363402761690215@g.us",
        )
        self.project = TaskProject.objects.create(
            user=self.user,
            name="Legacy Project",
            settings={
                "match_mode": "balanced",
                "require_prefix": False,
                "allowed_prefixes": ["task:", "todo:", "action:"],
                "min_chars": 8,
            },
        )
        self.source = ChatTaskSource.objects.create(
            user=self.user,
            service="whatsapp",
            channel_identifier="120363402761690215@g.us",
            project=self.project,
            settings={
                "match_mode": "balanced",
                "require_prefix": False,
                "allowed_prefixes": ["task:", "todo:", "action:"],
                "min_chars": 8,
            },
            enabled=True,
        )

    def test_backfill_applies_safe_defaults_for_legacy_rows(self):
        _apply_safe_defaults_for_user(self.user)
        self.project.refresh_from_db()
        self.source.refresh_from_db()
        self.assertEqual("strict", self.project.settings.get("match_mode"))
        self.assertTrue(bool(self.project.settings.get("require_prefix")))
        self.assertEqual(["task:", "todo:"], self.project.settings.get("allowed_prefixes"))
        self.assertFalse(bool(self.project.settings.get("announce_task_id")))
        self.assertEqual("strict", self.source.settings.get("match_mode"))
        self.assertTrue(bool(self.source.settings.get("require_prefix")))

    def test_default_completion_phrases_seeded(self):
        _ensure_default_completion_patterns(self.user)
        phrases = set(
            TaskCompletionPattern.objects.filter(user=self.user).values_list("phrase", flat=True)
        )
        self.assertTrue({"done", "completed", "fixed"}.issubset(phrases))


class TaskAnnounceToggleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("toggle-user", "toggle@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="Toggle Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="120363402761690215@g.us",
        )
        self.project = TaskProject.objects.create(user=self.user, name="Toggle Project")
        self.source = ChatTaskSource.objects.create(
            user=self.user,
            service="whatsapp",
            channel_identifier="120363402761690215@g.us",
            project=self.project,
            settings={"announce_task_id": False},
            enabled=True,
        )

    def test_toggle_task_announce_updates_source_settings(self):
        ok, err = _toggle_task_announce_for_channel(
            user=self.user,
            service="whatsapp",
            identifier="120363402761690215",
            enabled=True,
        )
        self.assertTrue(ok)
        self.assertEqual("", err)
        self.source.refresh_from_db()
        self.assertTrue(bool(self.source.settings.get("announce_task_id")))

    def test_command_options_include_bp_subcommands(self):
        options = _command_options_for_channel(
            self.user,
            "whatsapp",
            "120363402761690215",
        )
        names = [str(row.get("name") or "").strip().lower() for row in options]
        self.assertIn("bp", names)
        self.assertIn("bp set", names)
        self.assertIn("bp set range", names)


@override_settings(TASK_DERIVATION_USE_AI=False)
class TaskAnnounceRuntimeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("runtime-user", "runtime@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="Runtime Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="120363402761690215@g.us",
        )
        self.session = ChatSession.objects.create(user=self.user, identifier=self.identifier)
        self.project = TaskProject.objects.create(user=self.user, name="Runtime Project")

    def _seed_source(self, announce_enabled: bool):
        return ChatTaskSource.objects.create(
            user=self.user,
            service="whatsapp",
            channel_identifier="120363402761690215@g.us",
            project=self.project,
            settings={
                "match_mode": "strict",
                "require_prefix": True,
                "allowed_prefixes": ["task:", "todo:"],
                "announce_task_id": announce_enabled,
            },
            enabled=True,
        )

    def _msg(self, text: str, ts: int = 1000):
        return Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="peer",
            text=text,
            ts=ts,
            source_service="whatsapp",
            source_chat_id="120363402761690215@g.us",
        )

    def test_no_announce_send_when_disabled(self):
        self._seed_source(False)
        with patch("core.tasks.engine.send_message_raw", new=AsyncMock()) as mocked_send:
            async_to_sync(process_inbound_task_intelligence)(self._msg("task: rotate secrets"))
        self.assertTrue(DerivedTask.objects.exists())
        mocked_send.assert_not_awaited()

    def test_announce_send_when_enabled(self):
        self._seed_source(True)
        with patch("core.tasks.engine.send_message_raw", new=AsyncMock(return_value=True)) as mocked_send:
            async_to_sync(process_inbound_task_intelligence)(self._msg("task: rotate secrets"))
        self.assertTrue(DerivedTask.objects.exists())
        mocked_send.assert_awaited()


class TaskSettingsViewActionsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("task-settings-user", "ts@example.com", "x")
        self.client.force_login(self.user)
        self.project = TaskProject.objects.create(user=self.user, name="Project A")
        self.source = ChatTaskSource.objects.create(
            user=self.user,
            service="whatsapp",
            channel_identifier="120363402761690215@g.us",
            project=self.project,
            settings={"match_mode": "strict"},
            enabled=True,
        )

    def test_source_delete_removes_mapping(self):
        response = self.client.post(
            reverse("tasks_settings"),
            {
                "action": "source_delete",
                "source_id": str(self.source.id),
                "prefill_service": "whatsapp",
                "prefill_identifier": "120363402761690215@g.us",
            },
            follow=True,
        )
        self.assertEqual(200, response.status_code)
        self.assertFalse(
            ChatTaskSource.objects.filter(id=self.source.id, user=self.user).exists()
        )


class TaskSettingsExternalChatLinkScopeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("task-link-user", "task-link@example.com", "x")
        self.client.force_login(self.user)
        self.group_person = Person.objects.create(user=self.user, name="Scoped Group")
        self.group_identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.group_person,
            service="whatsapp",
            identifier="120363402761690215@g.us",
        )
        self.group_identifier_bare = PersonIdentifier.objects.create(
            user=self.user,
            person=self.group_person,
            service="whatsapp",
            identifier="120363402761690215",
        )
        self.other_person = Person.objects.create(user=self.user, name="Other Group")
        self.other_identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.other_person,
            service="whatsapp",
            identifier="120399999999999999@g.us",
        )

    def test_scoped_settings_limits_contact_identifier_options(self):
        response = self.client.get(
            reverse("tasks_settings"),
            {
                "service": "whatsapp",
                "identifier": "120363402761690215@g.us",
            },
        )
        self.assertEqual(200, response.status_code)
        options = list(response.context["external_link_person_identifiers"])
        self.assertTrue(any(row.id == self.group_identifier.id for row in options))
        self.assertTrue(any(row.id == self.group_identifier_bare.id for row in options))
        self.assertFalse(any(row.id == self.other_identifier.id for row in options))
        self.assertTrue(bool(response.context["external_link_scoped"]))

    def test_scoped_upsert_rejects_out_of_scope_identifier(self):
        response = self.client.post(
            reverse("tasks_settings"),
            {
                "action": "external_chat_link_upsert",
                "provider": "codex_cli",
                "person_identifier_id": str(self.other_identifier.id),
                "external_chat_id": "codex-chat-abc",
                "enabled": "1",
                "prefill_service": "whatsapp",
                "prefill_identifier": "120363402761690215@g.us",
            },
            follow=True,
        )
        self.assertEqual(200, response.status_code)
        self.assertFalse(
            ExternalChatLink.objects.filter(
                user=self.user,
                provider="codex_cli",
                external_chat_id="codex-chat-abc",
            ).exists()
        )
