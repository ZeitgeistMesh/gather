from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from core.views.compose import _resolve_reaction_target


class WhatsAppReactionTargetResolutionTests(SimpleTestCase):
    def test_inbound_whatsapp_reaction_target_uses_message_sender(self):
        message = SimpleNamespace(
            source_service="whatsapp",
            source_message_id="wamid.ABC123",
            sender_uuid="15551234567@s.whatsapp.net",
            source_chat_id="15551234567@s.whatsapp.net",
            delivered_ts=1770000000123,
            ts=1770000000123,
            custom_author=None,
            receipt_payload={},
        )

        resolved = _resolve_reaction_target(
            message,
            service="whatsapp",
            channel_identifier="15551234567@s.whatsapp.net",
        )

        self.assertEqual("wamid.ABC123", resolved["target_message_id"])
        self.assertEqual("15551234567@s.whatsapp.net", resolved["target_author"])

    def test_outbound_whatsapp_reaction_target_uses_runtime_account(self):
        message = SimpleNamespace(
            source_service="whatsapp",
            source_message_id="wamid.OWN123",
            sender_uuid="",
            source_chat_id="15551230000@s.whatsapp.net",
            delivered_ts=1770000000456,
            ts=1770000000456,
            custom_author="USER",
            receipt_payload={},
        )

        with patch(
            "core.views.compose.transport.get_runtime_state",
            return_value={"accounts": ["19998887777@s.whatsapp.net"]},
        ):
            resolved = _resolve_reaction_target(
                message,
                service="whatsapp",
                channel_identifier="15551230000@s.whatsapp.net",
            )

        self.assertEqual("wamid.OWN123", resolved["target_message_id"])
        self.assertEqual("19998887777@s.whatsapp.net", resolved["target_author"])
