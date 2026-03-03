from __future__ import annotations

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings

from core.assist.repeat_answer import find_repeat_answer, learn_from_message
from core.models import (
    AnswerSuggestionEvent,
    ChatSession,
    ChatTaskSource,
    DerivedTask,
    DerivedTaskEvent,
    Person,
    PersonIdentifier,
    TaskCompletionPattern,
    TaskProject,
    User,
    Message,
    Chat,
)
from core.tasks.engine import process_inbound_task_intelligence


class RepeatAnswerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("repeat-user", "repeat@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="Repeat Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="120363402761690215@g.us",
        )
        self.session = ChatSession.objects.create(user=self.user, identifier=self.identifier)

    def test_suggest_only_for_repeated_group_question(self):
        q1 = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="peer",
            text="What is the deploy command?",
            ts=1000,
            source_service="whatsapp",
            source_chat_id="120363402761690215@g.us",
        )
        a1 = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="me",
            text="Use make deploy-prod.",
            ts=1200,
            source_service="whatsapp",
            source_chat_id="120363402761690215@g.us",
            reply_to=q1,
        )
        async_to_sync(learn_from_message)(a1)

        q2 = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="peer",
            text="What is the deploy command?",
            ts=2000,
            source_service="whatsapp",
            source_chat_id="120363402761690215@g.us",
        )
        suggestion = async_to_sync(find_repeat_answer)(self.user, q2)
        self.assertIsNotNone(suggestion)
        self.assertIn("deploy", suggestion.answer_text.lower())
        self.assertTrue(
            AnswerSuggestionEvent.objects.filter(message=q2, status="suggested").exists()
        )


@override_settings(TASK_DERIVATION_USE_AI=False)
class TaskEngineTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("task-user", "task@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="Task Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="120363402761690215@g.us",
        )
        self.session = ChatSession.objects.create(user=self.user, identifier=self.identifier)
        self.project = TaskProject.objects.create(user=self.user, name="Ops")
        ChatTaskSource.objects.create(
            user=self.user,
            service="whatsapp",
            channel_identifier="120363402761690215@g.us",
            project=self.project,
            enabled=True,
        )
        TaskCompletionPattern.objects.create(user=self.user, phrase="done", enabled=True)

    def test_creates_derived_task_on_task_like_message(self):
        m = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="peer",
            text="Task: rotate credentials tonight",
            ts=1000,
            source_service="whatsapp",
            source_chat_id="120363402761690215@g.us",
        )
        async_to_sync(process_inbound_task_intelligence)(m)
        task = DerivedTask.objects.get(origin_message=m)
        self.assertEqual("open", task.status_snapshot)
        self.assertTrue(task.reference_code)
        self.assertTrue(DerivedTaskEvent.objects.filter(task=task, event_type="created").exists())

    def test_marks_completion_from_regex_marker(self):
        seed = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="peer",
            text="task: patch kernel",
            ts=1000,
            source_service="whatsapp",
            source_chat_id="120363402761690215@g.us",
        )
        async_to_sync(process_inbound_task_intelligence)(seed)
        task = DerivedTask.objects.get(origin_message=seed)
        marker = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="peer",
            text=f"done #{task.reference_code}",
            ts=1100,
            source_service="whatsapp",
            source_chat_id="120363402761690215@g.us",
        )
        async_to_sync(process_inbound_task_intelligence)(marker)
        task.refresh_from_db()
        self.assertEqual("completed", task.status_snapshot)
        self.assertTrue(
            DerivedTaskEvent.objects.filter(task=task, event_type="completion_marked").exists()
        )

    def test_matches_whatsapp_private_channel_variants(self):
        ChatTaskSource.objects.create(
            user=self.user,
            service="whatsapp",
            channel_identifier="447700900123@s.whatsapp.net",
            project=self.project,
            enabled=True,
        )
        m = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="peer",
            text="task: update private chat mapping",
            ts=1200,
            source_service="whatsapp",
            source_chat_id="447700900123",
        )
        async_to_sync(process_inbound_task_intelligence)(m)
        self.assertTrue(
            DerivedTask.objects.filter(origin_message=m).exists(),
            "Expected private WhatsApp bare identifier to match @s.whatsapp.net mapping.",
        )

    def test_matches_signal_uuid_to_number_companion_mapping(self):
        signal_person = Person.objects.create(user=self.user, name="Signal Task Person")
        signal_identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=signal_person,
            service="signal",
            identifier="+447700900555",
        )
        signal_session = ChatSession.objects.create(user=self.user, identifier=signal_identifier)
        ChatTaskSource.objects.create(
            user=self.user,
            service="signal",
            channel_identifier="+447700900555",
            project=self.project,
            enabled=True,
        )
        Chat.objects.create(
            source_uuid="54cb8dbe-4c5f-4ef9-9f3d-4a9b37fd15d9",
            source_number="+447700900555",
            source_name="Signal Peer",
            account="+447700900000",
        )
        m = Message.objects.create(
            user=self.user,
            session=signal_session,
            sender_uuid="peer",
            text="task: check signal private mapping",
            ts=1300,
            source_service="signal",
            source_chat_id="54cb8dbe-4c5f-4ef9-9f3d-4a9b37fd15d9",
        )
        async_to_sync(process_inbound_task_intelligence)(m)
        self.assertTrue(
            DerivedTask.objects.filter(origin_message=m).exists(),
            "Expected Signal UUID source chat to match source mapping by companion number.",
        )
