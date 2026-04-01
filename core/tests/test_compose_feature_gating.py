from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from core.lib.hub_billing import BillingFeatureGate
from core.models import Person, PersonIdentifier, User
from core.views.compose import _manual_contact_rows


def _gate(*, feature: str, entitled: bool) -> BillingFeatureGate:
    return BillingFeatureGate(
        feature=feature,
        required_plan="Operator",
        available=True,
        entitled=entitled,
        reason="" if entitled else "feature_not_in_plan",
        plan_code="operator",
        plan_name="Operator",
        manage_url="https://hub.zm.is/settings/billing/?workspace=gia",
        trial_active=True,
        trial_ends_at="",
        features=[feature] if entitled else [],
        feature_source={},
        available_addon={},
    )


class ComposeFeatureGatingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("gated-user", "gated@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="Gate Person")
        PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="signal",
            identifier="+15551230000",
        )
        PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="447700900000@s.whatsapp.net",
        )
        self.client.force_login(self.user)

    def _gate_side_effect(self, user, *, feature: str, required_plan: str):
        if feature == "signal":
            return _gate(feature=feature, entitled=False)
        if feature == "whatsapp":
            return _gate(feature=feature, entitled=True)
        raise AssertionError(f"Unexpected gated feature: {feature}")

    @patch("core.views.compose.feature_gate_for_user")
    def test_manual_contact_rows_hide_disabled_signal_contacts(
        self, mocked_feature_gate
    ):
        mocked_feature_gate.side_effect = self._gate_side_effect

        rows = _manual_contact_rows(self.user)

        self.assertFalse(any(str(row.get("service") or "") == "signal" for row in rows))
        self.assertTrue(
            any(str(row.get("service") or "") == "whatsapp" for row in rows)
        )

    @patch("core.views.compose.feature_gate_for_user")
    def test_compose_page_renders_lock_when_signal_feature_missing(
        self, mocked_feature_gate
    ):
        mocked_feature_gate.side_effect = self._gate_side_effect

        response = self.client.get(
            reverse("compose_page"),
            {"service": "signal", "identifier": "+15551230000"},
        )

        self.assertEqual(403, response.status_code)
        self.assertContains(response, "Signal messaging", status_code=403)
        self.assertContains(response, "Open Hub Billing", status_code=403)

    @patch("core.views.compose.feature_gate_for_user")
    def test_compose_send_blocks_disabled_signal_transport(self, mocked_feature_gate):
        mocked_feature_gate.side_effect = self._gate_side_effect

        response = self.client.post(
            reverse("compose_send"),
            {
                "service": "signal",
                "identifier": "+15551230000",
                "text": "Hello",
                "failsafe_arm": "1",
                "failsafe_confirm": "1",
            },
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(200, response.status_code)
        self.assertContains(
            response,
            "This transport is not enabled for your workspace plan.",
        )
