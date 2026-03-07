from django.test import SimpleTestCase

from core.management.commands.codex_worker import Command as LegacyWorkerCommand
from core.management.commands.task_sync_worker import Command as TaskSyncWorkerCommand


class TaskSyncWorkerCommandAliasTests(SimpleTestCase):
    def test_task_sync_worker_is_legacy_worker_alias(self):
        self.assertTrue(issubclass(TaskSyncWorkerCommand, LegacyWorkerCommand))
