from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase

from core.management.commands.codex_worker import Command as CodexWorkerCommand
from core.models import (
    CodexPermissionRequest,
    CodexRun,
    ExternalSyncEvent,
    TaskProject,
    TaskProviderConfig,
    User,
)
from core.tasks.providers.base import ProviderResult


class CodexWorkerPhase1Tests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "codex-worker-user", "codex-worker@example.com", "x"
        )
        self.project = TaskProject.objects.create(user=self.user, name="Worker Project")
        self.cfg = TaskProviderConfig.objects.create(
            user=self.user,
            provider="codex_cli",
            enabled=True,
            settings={
                "command": "codex",
                "workspace_root": "",
                "default_profile": "",
                "timeout_seconds": 60,
                "chat_link_mode": "task-sync",
                "instance_label": "default",
                "approver_mode": "channel",
                "approver_service": "",
                "approver_identifier": "",
            },
        )

    @patch("core.management.commands.codex_worker.get_provider")
    def test_pending_to_ok_updates_run(self, get_provider_mock):
        run = CodexRun.objects.create(
            user=self.user,
            project=self.project,
            source_service="web",
            source_channel="web-chan-1",
            status="queued",
            request_payload={},
            result_payload={},
        )
        event = ExternalSyncEvent.objects.create(
            user=self.user,
            provider="codex_cli",
            status="pending",
            payload={
                "action": "append_update",
                "provider_payload": {
                    "codex_run_id": str(run.id),
                },
            },
        )

        class _Provider:
            run_in_worker = True

            def append_update(self, config, payload):
                return ProviderResult(
                    ok=True, payload={"status": "ok", "summary": "done"}
                )

            create_task = mark_complete = link_task = append_update

        get_provider_mock.return_value = _Provider()
        CodexWorkerCommand()._run_event(event)

        event.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual("ok", event.status)
        self.assertEqual("ok", run.status)
        self.assertEqual("done", str(run.result_payload.get("summary") or ""))

    @patch("core.management.commands.codex_worker.get_provider")
    def test_requires_approval_moves_to_waiting_and_creates_permission_request(
        self, get_provider_mock
    ):
        run = CodexRun.objects.create(
            user=self.user,
            project=self.project,
            source_service="web",
            source_channel="web-chan-1",
            status="queued",
            request_payload={},
            result_payload={},
        )
        event = ExternalSyncEvent.objects.create(
            user=self.user,
            provider="codex_cli",
            status="pending",
            payload={
                "action": "append_update",
                "provider_payload": {
                    "codex_run_id": str(run.id),
                },
            },
        )

        class _Provider:
            run_in_worker = True

            def append_update(self, config, payload):
                return ProviderResult(
                    ok=True,
                    payload={
                        "status": "requires_approval",
                        "requires_approval": True,
                        "approval_key": "ak-worker-1",
                        "summary": "needs permissions",
                        "permission_request": {"requested_permissions": ["write"]},
                        "resume_payload": {"resume": True},
                    },
                )

            create_task = mark_complete = link_task = append_update

        get_provider_mock.return_value = _Provider()
        CodexWorkerCommand()._run_event(event)

        event.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual("waiting_approval", event.status)
        self.assertEqual("waiting_approval", run.status)
        request = CodexPermissionRequest.objects.get(approval_key="ak-worker-1")
        self.assertEqual("pending", request.status)
        self.assertEqual(str(run.id), str(request.codex_run_id))

    @patch("core.management.commands.codex_worker.get_provider")
    def test_approval_response_marks_original_waiting_event_ok(self, get_provider_mock):
        waiting_event = ExternalSyncEvent.objects.create(
            user=self.user,
            provider="codex_cli",
            status="waiting_approval",
            payload={
                "action": "append_update",
                "provider_payload": {"mode": "default"},
            },
            error="",
        )
        run = CodexRun.objects.create(
            user=self.user,
            project=self.project,
            source_service="web",
            source_channel="web-chan-1",
            status="approved_waiting_resume",
            request_payload={},
            result_payload={},
        )
        CodexPermissionRequest.objects.create(
            user=self.user,
            codex_run=run,
            external_sync_event=waiting_event,
            approval_key="ak-worker-ok",
            summary="needs permissions",
            requested_permissions={"items": ["write"]},
            resume_payload={"resume": True},
            status="approved",
        )
        resume_event = ExternalSyncEvent.objects.create(
            user=self.user,
            provider="codex_cli",
            status="pending",
            payload={
                "action": "append_update",
                "provider_payload": {
                    "mode": "approval_response",
                    "approval_key": "ak-worker-ok",
                    "codex_run_id": str(run.id),
                },
            },
            error="",
        )

        class _Provider:
            run_in_worker = True

            def append_update(self, config, payload):
                return ProviderResult(
                    ok=True, payload={"status": "ok", "summary": "resumed"}
                )

            create_task = mark_complete = link_task = append_update

        get_provider_mock.return_value = _Provider()
        CodexWorkerCommand()._run_event(resume_event)

        waiting_event.refresh_from_db()
        resume_event.refresh_from_db()
        self.assertEqual("ok", resume_event.status)
        self.assertEqual("ok", waiting_event.status)
