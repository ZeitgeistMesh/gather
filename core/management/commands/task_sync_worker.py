from __future__ import annotations

from core.management.commands.codex_worker import Command as LegacyCodexWorkerCommand


class Command(LegacyCodexWorkerCommand):
    help = (
        "Process queued task-sync events for worker-backed providers (Codex + Claude)."
    )
