"""End-to-end tests for the .ai command in MANUAL_TEXT (str) gather mode.

Exercises the full path:
  dispatch_builtin_gateway_command
    → data_entry.preview_ai
      → _summarise_text_for_user
        → ai_runner.run_prompt
          → _get_http_client  (mocked — no real network)

The module-level _http_clients pool in core.messaging.ai is cleared in tearDown
so no test can leak a real or fake client into a subsequent test.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import TransactionTestCase

import core.messaging.ai as ai_module
from core.gateway.builtin import dispatch_builtin_gateway_command
from core.models import AI, AIRunLog, DataEntryDefinition, DataEntryRun, User


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _make_http_response(content: str, status_code: int = 200) -> MagicMock:
    body = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = body
    resp.raise_for_status.return_value = None
    return resp


def _make_fake_http_client(ai_reply: str) -> MagicMock:
    client = MagicMock()
    client.post = AsyncMock(return_value=_make_http_response(ai_reply))
    return client


# ---------------------------------------------------------------------------
# Test class
# ---------------------------------------------------------------------------


class AiStrGatherE2ETests(TransactionTestCase):
    """Full dispatch-to-response tests for .ai in MANUAL_TEXT gather mode."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="ai-str-user",
            email="ai-str@example.com",
            password="x",
        )
        # base_url set → direct-HTTP path; we mock _get_http_client below.
        self.ai = AI.objects.create(
            user=self.user,
            base_url="https://ai.example.invalid",
            api_key="fake-key",
            model="gpt-4o-mini",
        )

    def tearDown(self):
        # Prevent the module-level pool from leaking across tests.
        ai_module._http_clients.clear()

    # ------------------------------------------------------------------
    # Dispatch helpers
    # ------------------------------------------------------------------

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
        self.assertTrue(handled, f"command '{text}' was not handled")
        return rows

    def _dispatch_ai(self, ai_reply: str) -> list[str]:
        """Dispatch '.ai' with the provider faked to return *ai_reply*."""
        fake_client = _make_fake_http_client(ai_reply)
        with patch.object(ai_module, "_get_http_client", return_value=fake_client):
            return self._dispatch(".ai")

    # ------------------------------------------------------------------
    # Tests
    # ------------------------------------------------------------------

    def test_ai_preview_returns_summary_for_manual_text_gather(self):
        """Happy path: captured text → .ai → provider summary delivered to user."""
        self._dispatch(".create notes text")
        self._dispatch(".start notes")
        self._dispatch("Today I visited the market and bought apples.")

        rows = self._dispatch_ai("Visited the market, bought apples.")

        self.assertEqual(1, len(rows), f"Expected exactly 1 response, got: {rows}")
        self.assertEqual("Visited the market, bought apples.", rows[0])

    def test_ai_preview_marks_run_as_ai_previewed(self):
        """After .ai succeeds the run status transitions to AI_PREVIEWED."""
        self._dispatch(".create journal text")
        self._dispatch(".start journal")
        self._dispatch("Some journal entry text.")

        self._dispatch_ai("Summary of journal entry.")

        run = DataEntryRun.objects.get(
            user=self.user,
            definition__normalized_name="journal",
        )
        self.assertEqual(DataEntryRun.Status.AI_PREVIEWED, run.status)

    def test_ai_preview_creates_run_log_with_correct_operation(self):
        """run_prompt must persist an AIRunLog with operation='data_entry_summary'."""
        self._dispatch(".create notes text")
        self._dispatch(".start notes")
        self._dispatch("Some content.")

        self._dispatch_ai("Summary.")

        log = AIRunLog.objects.filter(user=self.user).order_by("-id").first()
        self.assertIsNotNone(log)
        self.assertEqual("ok", log.status)
        self.assertEqual("data_entry_summary", log.operation)

    def test_ai_preview_sends_fragment_text_to_provider(self):
        """The captured fragment text must appear in the AI provider request body."""
        self._dispatch(".create notes text")
        self._dispatch(".start notes")
        self._dispatch("My specific captured text.")

        fake_client = _make_fake_http_client("irrelevant")
        with patch.object(ai_module, "_get_http_client", return_value=fake_client):
            self._dispatch(".ai")

        fake_client.post.assert_called_once()
        body = fake_client.post.call_args.kwargs.get("json") or {}
        messages = body.get("messages", [])
        user_messages = [m for m in messages if m.get("role") == "user"]
        self.assertTrue(
            any(
                "My specific captured text." in m.get("content", "")
                for m in user_messages
            ),
            f"Fragment not found in provider request. messages={messages}",
        )

    def test_ai_preview_with_no_content_returns_nothing_entered(self):
        """If the gather has no fragments .ai reports 'Nothing entered' (no AI call)."""
        self._dispatch(".create notes text")
        self._dispatch(".start notes")
        # No text fragments — provider must never be called.

        fake_client = _make_fake_http_client("should not be called")
        with patch.object(ai_module, "_get_http_client", return_value=fake_client):
            rows = self._dispatch(".ai")

        fake_client.post.assert_not_called()
        self.assertTrue(
            any("Nothing has been entered" in r for r in rows),
            f"Expected 'Nothing has been entered', got: {rows}",
        )

    def test_ai_preview_without_ai_config_returns_unavailable(self):
        """If the user has no AI row, .ai reports unavailable without crashing."""
        self.ai.delete()

        self._dispatch(".create notes text")
        self._dispatch(".start notes")
        self._dispatch("Some text.")

        rows = self._dispatch(".ai")

        self.assertTrue(
            any("unavailable" in r.lower() or "configure" in r.lower() for r in rows),
            f"Expected unavailable message, got: {rows}",
        )

    def test_ai_preview_without_active_gather_returns_inactive_feedback(self):
        """Calling .ai when no gather is active returns the inactive-gather feedback."""
        rows = self._dispatch(".ai")

        self.assertTrue(rows, "Expected at least one response")
        # Must not crash and must not return any AI output.
        self.assertFalse(
            any("Visited" in r for r in rows),
            f"Unexpected AI output when no gather is active: {rows}",
        )

    def test_http_client_is_reused_across_consecutive_ai_calls(self):
        """_get_http_client must be called exactly once per .ai invocation so that
        the module-level pool provides connection reuse (no per-call TCP handshake)."""
        self._dispatch(".create notes text")
        self._dispatch(".start notes")
        self._dispatch("First capture.")

        get_client_calls: list[tuple[str, str]] = []
        fake_client = _make_fake_http_client("summary")

        def _tracking(base_url: str, api_key: str) -> MagicMock:
            get_client_calls.append((base_url, api_key))
            return fake_client

        with patch.object(ai_module, "_get_http_client", side_effect=_tracking):
            self._dispatch(".ai")

        self.assertEqual(1, len(get_client_calls))
        base_url, api_key = get_client_calls[0]
        self.assertEqual("https://ai.example.invalid", base_url)
        self.assertEqual("fake-key", api_key)
