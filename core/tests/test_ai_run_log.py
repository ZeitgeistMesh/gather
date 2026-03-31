from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase
from django.urls import reverse
from django.test import TransactionTestCase

import core.messaging.ai as ai_module
from core.messaging.ai import run_prompt
from core.lib.hub_billing import BillingFeatureGate
from core.models import AI, AIRunLog, User


def _make_http_response(content: str, status_code: int = 200) -> MagicMock:
    body = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = body
    resp.raise_for_status.return_value = None
    return resp


def _make_fake_http_client(content: str) -> MagicMock:
    client = MagicMock()
    client.post = AsyncMock(return_value=_make_http_response(content))
    return client


class AIRunLogTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="ai-log-user",
            email="ai-log@example.com",
            password="x",
        )
        # base_url is set → direct-HTTP path is used; mock at the pool level.
        self.ai = AI.objects.create(
            user=self.user,
            base_url="https://example.invalid",
            api_key="test-key",
            model="gpt-4o-mini",
        )
        self.prompt = [{"role": "user", "content": "Hello world"}]

    def tearDown(self):
        # Clear the module-level connection pool so tests never share state.
        ai_module._http_clients.clear()

    def test_run_prompt_logs_success(self):
        fake_client = _make_fake_http_client("ok-output")
        with patch.object(ai_module, "_get_http_client", return_value=fake_client):
            out = async_to_sync(run_prompt)(self.prompt, self.ai, operation="test_ok")
        self.assertEqual("ok-output", out)
        row = AIRunLog.objects.order_by("-id").first()
        self.assertIsNotNone(row)
        self.assertEqual("ok", row.status)
        self.assertEqual("test_ok", row.operation)
        self.assertEqual(1, row.message_count)
        self.assertEqual(len("Hello world"), row.prompt_chars)
        self.assertEqual(len("ok-output"), row.response_chars)
        self.assertGreaterEqual(row.duration_ms or 0, 0)

    def test_run_prompt_logs_failure(self):
        fake_client = MagicMock()
        fake_client.post = AsyncMock(side_effect=RuntimeError("provider boom"))
        with patch.object(ai_module, "_get_http_client", return_value=fake_client):
            with self.assertRaises(RuntimeError):
                async_to_sync(run_prompt)(self.prompt, self.ai, operation="test_fail")
        row = AIRunLog.objects.order_by("-id").first()
        self.assertIsNotNone(row)
        self.assertEqual("failed", row.status)
        self.assertEqual("test_fail", row.operation)
        self.assertIn("provider boom", row.error)


class AIExecutionLogViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="ai-traces-user",
            email="ai-traces@example.com",
            password="x",
        )
        self.client.force_login(self.user)

    @patch("core.views.automation.feature_gate_for_user")
    def test_traces_page_shows_api_breakdown(self, mocked_gate):
        mocked_gate.return_value = BillingFeatureGate(
            feature="ai-traces",
            required_plan="Command",
            available=True,
            entitled=True,
            reason="",
            plan_code="command",
            plan_name="Command",
            manage_url="https://hub.zm.is/settings/billing/",
            trial_active=False,
            trial_ends_at="",
            features=[],
            feature_source={},
            available_addon={},
        )
        AIRunLog.objects.create(
            user=self.user,
            operation="summary",
            model="gpt-oss-20b",
            base_url="https://api.llm7.io/v1",
            status="ok",
            message_count=1,
            prompt_chars=120,
            response_chars=80,
        )
        AIRunLog.objects.create(
            user=self.user,
            operation="summary",
            model="gpt-4o-mini",
            base_url="",
            status="failed",
            message_count=1,
            prompt_chars=30,
            response_chars=0,
        )

        response = self.client.get(reverse("ai_execution_log"))

        self.assertEqual(200, response.status_code)
        self.assertContains(response, "By API")
        self.assertContains(response, "https://api.llm7.io/v1")
        self.assertContains(response, "(default OpenAI)")
        self.assertContains(response, "120")
        self.assertContains(response, "80")
