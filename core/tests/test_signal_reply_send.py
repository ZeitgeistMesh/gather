from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.test import TestCase, TransactionTestCase

from core.clients import signalapi, transport
from core.clients.signal import SignalClient
from core.clients.xmpp import _build_signal_reply_metadata as _build_xmpp_signal_reply_metadata
from core.messaging import history
from core.models import Chat, ChatSession, Message, Person, PersonIdentifier, User
from core.views.compose import _build_signal_reply_metadata


class SignalReplyMetadataTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="signal-reply-meta-user",
            email="signal-reply-meta@example.com",
            password="x",
        )
        self.person = Person.objects.create(user=self.user, name="Signal Reply")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="signal",
            identifier="+15550001000",
        )
        self.session = ChatSession.objects.create(
            user=self.user,
            identifier=self.identifier,
        )

    def test_build_signal_reply_metadata_uses_signal_source(self):
        incoming = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="+15550001000",
            text="quoted body",
            ts=1772538353497,
            source_service="signal",
            source_message_id="1772538353497",
            source_chat_id="+15550001000",
        )
        payload = _build_signal_reply_metadata(incoming, "+15550001000")
        self.assertEqual(1772538353497, payload.get("quote_timestamp"))
        self.assertEqual("+15550001000", payload.get("quote_author"))
        self.assertEqual("quoted body", payload.get("quote_text"))

    def test_build_signal_reply_metadata_uses_chat_number_when_sender_is_uuid(self):
        incoming = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="756078fd-d447-426d-a620-581a86d64f51",
            text="quoted body",
            ts=1772538353497,
            source_service="signal",
            source_message_id="1772538353497",
            source_chat_id="+15550001000",
        )
        payload = _build_signal_reply_metadata(incoming, "+15550001000")
        self.assertEqual("+15550001000", payload.get("quote_author"))

    def test_build_signal_reply_metadata_uses_local_sender_for_own_messages(self):
        outgoing = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="",
            custom_author="USER",
            text="my previous message",
            ts=1772538353900,
            source_service="web",
            source_message_id="1772538353900",
            source_chat_id="+15550001000",
        )
        payload = _build_signal_reply_metadata(outgoing, "+15550001000")
        expected_author = str(getattr(settings, "SIGNAL_NUMBER", "") or "").strip()
        if expected_author:
            self.assertEqual(expected_author, payload.get("quote_author"))
        else:
            self.assertEqual("+15550001000", payload.get("quote_author"))

    def test_xmpp_signal_reply_metadata_uses_bridge_ref_for_xmpp_anchor(self):
        outgoing = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="",
            custom_author="USER",
            text="my bridged xmpp anchor",
            ts=1772538353900,
            source_service="xmpp",
            source_message_id="xmpp-anchor-1",
            source_chat_id="+15550001000",
            receipt_payload={
                "bridge_refs": {
                    "signal": [
                        {
                            "xmpp_message_id": "xmpp-anchor-1",
                            "upstream_message_id": "",
                            "upstream_author": "+15550001000",
                            "upstream_ts": 1772538354901,
                            "updated_at": 1772538354901,
                        }
                    ]
                }
            },
        )
        payload = _build_xmpp_signal_reply_metadata(outgoing, "+15550001000")
        self.assertEqual(1772538354901, payload.get("quote_timestamp"))
        self.assertTrue(str(payload.get("quote_author") or "").strip())


class SignalAccountProbeCacheTests(TestCase):
    def test_get_live_signal_accounts_uses_cached_value_within_ttl(self):
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client._live_signal_accounts_cache = []
        client._live_signal_accounts_cache_ts = 0.0

        with patch(
            "core.clients.transport.list_accounts",
            side_effect=[["+15550001000"], ["+15550002000"]],
        ) as mock_list_accounts:
            first = async_to_sync(client._get_live_signal_accounts)()
            second = async_to_sync(client._get_live_signal_accounts)()
            client._live_signal_accounts_cache_ts = time.monotonic() - 60
            third = async_to_sync(client._get_live_signal_accounts)()

        self.assertEqual(["+15550001000"], first)
        self.assertEqual(["+15550001000"], second)
        self.assertEqual(["+15550002000"], third)
        self.assertEqual(2, mock_list_accounts.call_count)

    def test_signal_account_cache_ttl_has_default_floor(self):
        client = SignalClient.__new__(SignalClient)
        self.assertEqual(60.0, client._signal_account_cache_ttl())

    def test_resolve_signal_sender_number_prefers_runtime_accounts(self):
        with patch.object(settings, "SIGNAL_NUMBER", ""), patch(
            "core.clients.transport.get_runtime_state",
            return_value={"accounts": ["+447490296227"]},
        ), patch("aiohttp.ClientSession.get") as mock_get:
            resolved = async_to_sync(signalapi._resolve_signal_sender_number)()
        self.assertEqual("+447490296227", resolved)
        mock_get.assert_not_called()

    def test_resolve_signal_sender_number_prefers_configured_number_without_http(self):
        with patch.object(settings, "SIGNAL_NUMBER", "+447490296227"), patch(
            "core.clients.transport.get_runtime_state",
            return_value={"accounts": []},
        ), patch("aiohttp.ClientSession.get") as mock_get:
            resolved = async_to_sync(signalapi._resolve_signal_sender_number)()
        self.assertEqual("+447490296227", resolved)
        mock_get.assert_not_called()

    def test_resolve_signal_sender_number_prefers_configured_runtime_match(self):
        with patch.object(settings, "SIGNAL_NUMBER", "+447490296227"), patch(
            "core.clients.transport.get_runtime_state",
            return_value={"accounts": ["+15550001000", "+447490296227"]},
        ):
            resolved = async_to_sync(signalapi._resolve_signal_sender_number)()
        self.assertEqual("+447490296227", resolved)


class SignalReceiveWebhookTests(TestCase):
    def test_signal_receive_webhook_enabled_only_for_json_rpc(self):
        client = SignalClient.__new__(SignalClient)
        with patch.object(
            settings,
            "SIGNAL_RECEIVE_WEBHOOK_URL",
            "http://127.0.0.1:8766/signal/webhook",
        ), patch.object(settings, "SIGNAL_MODE", "json-rpc"):
            self.assertTrue(client._signal_receive_webhook_enabled())
        with patch.object(
            settings,
            "SIGNAL_RECEIVE_WEBHOOK_URL",
            "http://127.0.0.1:8766/signal/webhook",
        ), patch.object(settings, "SIGNAL_MODE", "native"):
            self.assertFalse(client._signal_receive_webhook_enabled())

    def test_signal_receive_webhook_binding_uses_url_parts(self):
        client = SignalClient.__new__(SignalClient)
        with patch.object(
            settings,
            "SIGNAL_RECEIVE_WEBHOOK_URL",
            "http://127.0.0.1:8766/signal/webhook",
        ):
            self.assertEqual(
                ("127.0.0.1", 8766, "/signal/webhook"),
                client._signal_receive_webhook_binding(),
            )

    def test_signal_receive_webhook_payloads_normalize_dicts_and_lists(self):
        client = SignalClient.__new__(SignalClient)
        rows = client._iter_receive_webhook_event_payloads(
            [{"envelope": {"timestamp": 1}}, {"envelope": {"timestamp": 2}}]
        )
        self.assertEqual(
            [
                json.dumps({"envelope": {"timestamp": 1}}),
                json.dumps({"envelope": {"timestamp": 2}}),
            ],
            rows,
        )


class SignalTransportSendTests(TestCase):
    def test_transport_passes_reply_metadata_to_signal_api(self):
        with patch(
            "core.clients.transport.prepare_outbound_attachments",
            new=AsyncMock(return_value=[]),
        ), patch(
            "core.clients.transport.signalapi.send_message_raw",
            new=AsyncMock(return_value=1772538354000),
        ) as mocked_send:
            result = async_to_sync(transport.send_message_raw)(
                "signal",
                "+15550001000",
                text="reply payload",
                attachments=[],
                metadata={
                    "quote_timestamp": 1772538353497,
                    "quote_author": "+15550001000",
                    "quote_text": "quoted body",
                },
            )

        self.assertEqual(1772538354000, result)
        mocked_send.assert_awaited_once_with(
            "+15550001000",
            "reply payload",
            [],
            metadata={
                "quote_timestamp": 1772538353497,
                "quote_author": "+15550001000",
                "quote_text": "quoted body",
            },
        )

    def test_transport_records_signal_bridge_ref_for_xmpp_originated_send(self):
        user = User.objects.create_user(
            username="signal-transport-bridge-user",
            email="signal-transport-bridge@example.com",
            password="x",
        )
        person = Person.objects.create(user=user, name="Signal Bridge")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="group.test-lonely",
        )
        session = ChatSession.objects.create(
            user=user,
            identifier=identifier,
        )
        other_user = User.objects.create_user(
            username="signal-transport-bridge-other",
            email="signal-transport-bridge-other@example.com",
            password="x",
        )
        other_person = Person.objects.create(user=other_user, name="Other Signal Bridge")
        PersonIdentifier.objects.create(
            user=other_user,
            person=other_person,
            service="signal",
            identifier="group.test-lonely",
        )
        local_message = Message.objects.create(
            user=user,
            session=session,
            sender_uuid="",
            custom_author="USER",
            text="matrix signal group outbound",
            ts=1772538353900,
            source_service="xmpp",
            source_message_id="xmpp-anchor-transport-1",
            source_chat_id="m@zm.is/lonely",
        )

        with patch(
            "core.clients.transport.prepare_outbound_attachments",
            new=AsyncMock(return_value=[]),
        ), patch(
            "core.clients.transport.signalapi.send_message_raw",
            new=AsyncMock(return_value=1772538354000),
        ), patch(
            "core.clients.transport.signalapi._resolve_signal_sender_number",
            new=AsyncMock(return_value="+447490296227"),
        ):
            result = async_to_sync(transport.send_message_raw)(
                "signal",
                "group.test-lonely",
                text="matrix signal group outbound",
                attachments=[],
                metadata={
                    "xmpp_source_id": "xmpp-anchor-transport-1",
                    "xmpp_source_ts": 1772538353900,
                    "legacy_message_id": str(local_message.id),
                    "xmpp_body": "matrix signal group outbound",
                },
            )

        self.assertEqual(1772538354000, result)
        local_message.refresh_from_db()
        refs = (
            ((local_message.receipt_payload or {}).get("bridge_refs") or {}).get(
                "signal"
            )
            or []
        )
        self.assertEqual(1, len(refs))
        self.assertEqual("xmpp-anchor-transport-1", refs[0].get("xmpp_message_id"))
        self.assertEqual("1772538354000", refs[0].get("upstream_message_id"))
        self.assertEqual("+447490296227", refs[0].get("upstream_author"))
        self.assertEqual(1772538354000, refs[0].get("upstream_ts"))


class SignalInboundReplyLinkTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="signal-inbound-user",
            email="signal-inbound@example.com",
            password="x",
        )
        self.person = Person.objects.create(user=self.user, name="Signal Inbound")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="signal",
            identifier="+15550002000",
        )
        self.session = ChatSession.objects.create(
            user=self.user,
            identifier=self.identifier,
        )
        self.anchor = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="+15550002000",
            text="anchor inbound",
            ts=1772545458187,
            source_service="signal",
            source_message_id="1772545458187",
            source_chat_id="+15550002000",
        )

    def test_process_raw_inbound_event_links_signal_reply(self):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.send_from_external = AsyncMock(return_value=[])
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = ""
        client.client.phone_number = ""
        client._resolve_signal_identifiers = AsyncMock(return_value=[self.identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550002000",
                "sourceUuid": "756078fd-d447-426d-a620-581a86d64f51",
                "timestamp": 1772545462051,
                "dataMessage": {
                    "message": "reply inbound s3",
                    "quote": {
                        "targetSentTimestamp": 1772545458187,
                        "authorNumber": "+15550002000",
                    },
                },
            }
        }
        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        created = (
            Message.objects.filter(
                user=self.user,
                session=self.session,
                text="reply inbound s3",
            )
            .order_by("-ts")
            .first()
        )
        self.assertIsNotNone(created)
        self.assertEqual(self.anchor.id, created.reply_to_id)
        self.assertEqual("1772545458187", created.reply_source_message_id)

    def test_process_raw_inbound_event_relays_source_message_id_to_xmpp_bridge(self):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.send_from_external = AsyncMock(return_value=[])
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = ""
        client.client.phone_number = ""
        client._resolve_signal_identifiers = AsyncMock(return_value=[self.identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550002000",
                "sourceUuid": "756078fd-d447-426d-a620-581a86d64f51",
                "timestamp": 1772545462051,
                "dataMessage": {
                    "message": "anchor inbound",
                },
            }
        }
        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        kwargs = fake_ur.xmpp.client.send_from_external.await_args.kwargs
        source_ref = dict(kwargs.get("source_ref") or {})
        self.assertEqual("1772545462051", str(source_ref.get("upstream_message_id") or ""))

    def test_process_raw_inbound_event_applies_reaction(self):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.apply_external_reaction = AsyncMock(return_value=None)
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = ""
        client.client.phone_number = ""
        client._resolve_signal_identifiers = AsyncMock(return_value=[self.identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550002000",
                "sourceUuid": "756078fd-d447-426d-a620-581a86d64f51",
                "timestamp": 1772545463000,
                "dataMessage": {
                    "reaction": {
                        "emoji": "❤️",
                        "targetSentTimestamp": 1772545458187,
                    }
                },
            }
        }
        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        self.anchor.refresh_from_db()
        reactions = list((self.anchor.receipt_payload or {}).get("reactions") or [])
        self.assertTrue(
            any(str(row.get("emoji") or "") == "❤️" for row in reactions),
            "Expected Signal heart reaction to be applied to anchor receipt payload.",
        )

    def test_process_raw_inbound_event_applies_sync_reaction_using_destination_fallback(
        self,
    ):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.apply_external_reaction = AsyncMock(return_value=None)
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        # Emulate sync event from our own linked device.
        client.client.bot_uuid = "f5f53a90-8b8c-4f0c-9520-8f13aab0b219"
        client.client.phone_number = "+15550009999"
        client._resolve_signal_identifiers = AsyncMock(return_value=[self.identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550009999",
                "sourceUuid": "f5f53a90-8b8c-4f0c-9520-8f13aab0b219",
                "destinationNumber": "+15550002000",
                "timestamp": 1772545465000,
                "syncMessage": {
                    "sentMessage": {
                        "destinationNumber": "+15550002000",
                        "message": {
                            "reaction": {
                                "emoji": "🔥",
                                "targetSentTimestamp": 1772545458187,
                            }
                        },
                    }
                },
            }
        }
        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        self.anchor.refresh_from_db()
        reactions = list((self.anchor.receipt_payload or {}).get("reactions") or [])
        self.assertTrue(
            any(str(row.get("emoji") or "") == "🔥" for row in reactions),
            "Expected sync reaction to be applied via destination-number fallback resolution.",
        )

    def test_process_raw_inbound_event_relays_sync_sent_message_via_destination_service_id(
        self,
    ):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.send_from_external = AsyncMock(return_value=[])
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = "f5f53a90-8b8c-4f0c-9520-8f13aab0b219"
        client.client.phone_number = "+15550009999"
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        Chat.objects.create(
            source_uuid="756078fd-d447-426d-a620-581a86d64f51",
            source_number="+15550002000",
        )

        payload = {
            "envelope": {
                "sourceNumber": "+15550009999",
                "sourceUuid": "f5f53a90-8b8c-4f0c-9520-8f13aab0b219",
                "timestamp": 1772545464000,
                "syncMessage": {
                    "sentMessage": {
                        "destinationServiceId": "756078fd-d447-426d-a620-581a86d64f51",
                        "message": "gg",
                    }
                },
            }
        }

        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        created = (
            Message.objects.filter(
                user=self.user,
                session=self.session,
                text="gg",
            )
            .order_by("-ts")
            .first()
        )
        self.assertIsNotNone(created)
        fake_ur.xmpp.client.send_from_external.assert_awaited_once()
        kwargs = fake_ur.xmpp.client.send_from_external.await_args.kwargs
        self.assertEqual([], kwargs.get("attachments"))
        self.assertIsNone(kwargs.get("reply_target"))
        self.assertEqual(
            {
                "upstream_message_id": "1772545464000",
                "upstream_author": "f5f53a90-8b8c-4f0c-9520-8f13aab0b219",
                "upstream_ts": 1772545464000,
                "legacy_message_id": str(created.id),
                "xmpp_source_ts": int(created.ts),
            },
            kwargs.get("source_ref"),
        )

    def test_process_raw_inbound_event_stores_signal_attachment_refs_for_compose(self):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.send_from_external = AsyncMock(return_value=[])
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = ""
        client.client.phone_number = ""
        client._resolve_signal_identifiers = AsyncMock(return_value=[self.identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550002000",
                "sourceUuid": "756078fd-d447-426d-a620-581a86d64f51",
                "timestamp": 1772545464500,
                "dataMessage": {
                    "message": "caption",
                    "attachments": [
                        {
                            "id": "att-1",
                            "contentType": "image/jpeg",
                            "filename": "photo.jpg",
                            "size": 4,
                        }
                    ],
                },
            }
        }

        with patch(
            "core.clients.signal.signalapi.fetch_signal_attachment",
            new=AsyncMock(
                return_value={
                    "content": b"jpeg",
                    "content_type": "image/jpeg",
                    "filename": "photo.jpg",
                    "size": 4,
                }
            ),
        ):
            async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        created = (
            Message.objects.filter(
                user=self.user,
                session=self.session,
                text="caption",
            )
            .order_by("-ts")
            .first()
        )
        self.assertIsNotNone(created)
        attachments = list((created.message_meta or {}).get("attachments") or [])
        self.assertEqual(1, len(attachments))
        self.assertEqual("photo.jpg", attachments[0].get("filename"))
        self.assertEqual("image/jpeg", attachments[0].get("content_type"))
        self.assertTrue(str(attachments[0].get("blob_key") or "").strip())

    def test_process_raw_inbound_event_persists_runtime_bridge_ref_for_attachment_message(
        self,
    ):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()

        async def _fake_send_from_external(user, identifier, text, is_outgoing_message, **kwargs):
            source_ref = dict(kwargs.get("source_ref") or {})
            transport.record_bridge_mapping(
                user_id=user.id,
                person_id=identifier.person_id,
                service="signal",
                xmpp_message_id="xmpp-signal-attachment-1",
                xmpp_ts=1772545464501,
                upstream_message_id=str(source_ref.get("upstream_message_id") or ""),
                upstream_author=str(source_ref.get("upstream_author") or ""),
                upstream_ts=int(source_ref.get("upstream_ts") or 0),
                text_preview=str(text or ""),
            )
            return []

        fake_ur.xmpp.client.send_from_external = AsyncMock(side_effect=_fake_send_from_external)
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = ""
        client.client.phone_number = ""
        client._resolve_signal_identifiers = AsyncMock(return_value=[self.identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550002000",
                "sourceUuid": "756078fd-d447-426d-a620-581a86d64f51",
                "timestamp": 1772545464500,
                "dataMessage": {
                    "message": "caption bridge",
                    "attachments": [
                        {
                            "id": "att-bridge-1",
                            "contentType": "image/jpeg",
                            "filename": "bridge-photo.jpg",
                            "size": 4,
                        }
                    ],
                },
            }
        }

        with patch(
            "core.clients.signal.signalapi.fetch_signal_attachment",
            new=AsyncMock(
                return_value={
                    "content": b"jpeg",
                    "content_type": "image/jpeg",
                    "filename": "bridge-photo.jpg",
                    "size": 4,
                }
            ),
        ):
            async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        created = (
            Message.objects.filter(
                user=self.user,
                session=self.session,
                text="caption bridge",
            )
            .order_by("-ts")
            .first()
        )
        self.assertIsNotNone(created)
        refs = list((created.receipt_payload or {}).get("bridge_refs", {}).get("signal") or [])
        self.assertEqual(1, len(refs))
        self.assertEqual("xmpp-signal-attachment-1", refs[0].get("xmpp_message_id"))
        self.assertEqual("1772545464500", refs[0].get("upstream_message_id"))
        cached = transport.resolve_bridge_from_upstream(
            user_id=self.user.id,
            person_id=self.identifier.person_id,
            service="signal",
            upstream_message_id="1772545464500",
        )
        self.assertIsNotNone(cached)
        self.assertEqual("xmpp-signal-attachment-1", cached.get("xmpp_message_id"))
        self.assertEqual(str(created.id), cached.get("local_message_id"))

    def test_process_raw_inbound_event_applies_edit(self):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.apply_external_reaction = AsyncMock(return_value=None)
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = ""
        client.client.phone_number = ""
        client._resolve_signal_identifiers = AsyncMock(return_value=[self.identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550002000",
                "sourceUuid": "756078fd-d447-426d-a620-581a86d64f51",
                "timestamp": 1772545466000,
                "dataMessage": {
                    "editMessage": {
                        "targetSentTimestamp": 1772545458187,
                        "dataMessage": {"message": "anchor edited"},
                    }
                },
            }
        }
        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        self.anchor.refresh_from_db()
        self.assertEqual("anchor edited", str(self.anchor.text or ""))
        edits = list((self.anchor.receipt_payload or {}).get("edit_history") or [])
        self.assertEqual(1, len(edits))

    def test_process_raw_inbound_event_applies_delete_tombstone_flag(self):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.apply_external_reaction = AsyncMock(return_value=None)
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = ""
        client.client.phone_number = ""
        client._resolve_signal_identifiers = AsyncMock(return_value=[self.identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550002000",
                "sourceUuid": "756078fd-d447-426d-a620-581a86d64f51",
                "timestamp": 1772545467000,
                "dataMessage": {
                    "delete": {
                        "targetSentTimestamp": 1772545458187,
                    }
                },
            }
        }
        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        self.anchor.refresh_from_db()
        self.assertTrue(bool((self.anchor.receipt_payload or {}).get("is_deleted")))
        self.assertTrue(bool((self.anchor.receipt_payload or {}).get("deleted") or {}))

    def test_process_raw_inbound_event_treats_self_authored_datamessage_as_sync_sent(
        self,
    ):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.send_from_external = AsyncMock(return_value=[])
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = "f5f53a90-8b8c-4f0c-9520-8f13aab0b219"
        client.client.phone_number = "+15550009999"
        self_person = Person.objects.create(user=self.user, name="Signal Self")
        self_identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self_person,
            service="signal",
            identifier="+15550009999",
        )
        client._resolve_signal_identifiers = AsyncMock(return_value=[self_identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550009999",
                "sourceUuid": "f5f53a90-8b8c-4f0c-9520-8f13aab0b219",
                "destinationNumber": "+15550009999",
                "timestamp": 1772545466000,
                "dataMessage": {
                    "message": "self direct text",
                },
            }
        }

        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        created = (
            Message.objects.filter(
                user=self.user,
                session__identifier=self_identifier,
                text="self direct text",
            )
            .order_by("-ts")
            .first()
        )
        self.assertIsNotNone(created)
        self.assertEqual("+15550009999", created.source_chat_id)
        args = fake_ur.xmpp.client.send_from_external.await_args.args
        self.assertEqual(True, args[3])

    def test_process_raw_inbound_event_treats_self_authored_group_datamessage_as_sync_sent(
        self,
    ):
        fake_ur = Mock()
        fake_ur.message_received = AsyncMock(return_value=None)
        fake_ur.xmpp = Mock()
        fake_ur.xmpp.client = Mock()
        fake_ur.xmpp.client.send_from_external = AsyncMock(return_value=[])
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.ur = fake_ur
        client.log = Mock()
        client.client = Mock()
        client.client.bot_uuid = "f5f53a90-8b8c-4f0c-9520-8f13aab0b219"
        client.client.phone_number = "+15550009999"
        group_person = Person.objects.create(user=self.user, name="Lonely")
        group_identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=group_person,
            service="signal",
            identifier="group.lonely-test",
        )
        client._resolve_signal_identifiers = AsyncMock(return_value=[group_identifier])
        client._auto_link_single_user_signal_identifier = AsyncMock(return_value=[])

        payload = {
            "envelope": {
                "sourceNumber": "+15550009999",
                "sourceUuid": "f5f53a90-8b8c-4f0c-9520-8f13aab0b219",
                "timestamp": 1772545467000,
                "dataMessage": {
                    "message": "self group text",
                    "groupInfo": {"id": "group.lonely-test"},
                },
            }
        }

        async_to_sync(client._process_raw_inbound_event)(json.dumps(payload))

        created = (
            Message.objects.filter(
                user=self.user,
                session__identifier=group_identifier,
                text="self group text",
            )
            .order_by("-ts")
            .first()
        )
        self.assertIsNotNone(created)
        self.assertEqual("group.lonely-test", created.source_chat_id)
        args = fake_ur.xmpp.client.send_from_external.await_args.args
        self.assertEqual(True, args[3])


class SignalRuntimeCommandWritebackTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="signal-runtime-writeback-user",
            email="signal-runtime-writeback@example.com",
            password="x",
        )
        self.person = Person.objects.create(user=self.user, name="Signal Runtime")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="signal",
            identifier="+15550003000",
        )
        self.session = ChatSession.objects.create(
            user=self.user, identifier=self.identifier
        )
        self.message = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="",
            custom_author="USER",
            text="queued signal send",
            ts=1772545467000,
            delivered_ts=None,
            source_service="web",
            source_message_id="1772545467000",
            source_chat_id="+15550003000",
        )

    def test_execute_runtime_send_updates_legacy_message_ids(self):
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.log = Mock()
        command = {
            "id": "cmd-1",
            "action": "send_message_raw",
            "payload": {
                "recipient": "+15550003000",
                "text": "queued signal send",
                "attachments": [],
                "metadata": {"legacy_message_id": str(self.message.id)},
            },
        }
        with patch(
            "core.clients.signal.signalapi.send_message_raw",
            new=AsyncMock(return_value=1772545467999),
        ):
            async_to_sync(client._execute_runtime_command)(command)

        self.message.refresh_from_db()
        self.assertEqual(1772545467999, int(self.message.delivered_ts or 0))
        self.assertEqual("1772545467999", str(self.message.source_message_id or ""))
        bridge = async_to_sync(history.resolve_bridge_ref)(
            user=self.user,
            identifier=self.identifier,
            source_service="signal",
            upstream_message_id="1772545467999",
        )
        self.assertEqual(str(self.message.id), str((bridge or {}).get("local_message_id") or ""))
        self.assertEqual(1772545467999, int((bridge or {}).get("upstream_ts") or 0))

    def test_execute_runtime_send_retries_legacy_row_lookup(self):
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.log = Mock()
        command = {
            "id": "cmd-2",
            "action": "send_message_raw",
            "payload": {
                "recipient": "+15550003000",
                "text": "queued signal send",
                "attachments": [],
                "metadata": {"legacy_message_id": str(self.message.id)},
            },
        }
        delayed_lookup = Mock()
        delayed_lookup.first = Mock(side_effect=[None, self.message])
        with (
            patch(
                "core.clients.signal.signalapi.send_message_raw",
                new=AsyncMock(return_value=1772545468999),
            ),
            patch(
                "core.clients.signal.Message.objects.filter",
                return_value=delayed_lookup,
            ),
            patch("core.clients.signal.asyncio.sleep", new=AsyncMock()) as mocked_sleep,
        ):
            async_to_sync(client._execute_runtime_command)(command)

        self.message.refresh_from_db()
        self.assertEqual(1772545468999, int(self.message.delivered_ts or 0))
        self.assertEqual("1772545468999", str(self.message.source_message_id or ""))
        self.assertEqual(2, delayed_lookup.first.call_count)
        mocked_sleep.assert_awaited_once_with(0.2)


class SignalRuntimeAccountStateTests(TestCase):
    def test_refresh_runtime_catalog_skips_when_no_live_account(self):
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.log = Mock()

        with (
            patch.object(
                client, "_get_active_signal_account", new=AsyncMock(return_value=("", []))
            ),
            patch("core.clients.signal.transport.update_runtime_state") as mocked_update,
            patch.object(client, "_signal_api_get_list", new=AsyncMock()) as mocked_fetch,
        ):
            async_to_sync(client._refresh_runtime_catalog)()

        mocked_update.assert_called_once_with("signal", accounts=[])
        mocked_fetch.assert_not_called()

    def test_raw_receive_loop_idles_until_live_account_exists(self):
        client = SignalClient.__new__(SignalClient)
        client.service = "signal"
        client.log = Mock()
        client._stopping = False

        async def _fake_sleep(_seconds):
            client._stopping = True

        with (
            self.settings(SIGNAL_NUMBER="+15550009999"),
            patch.object(
                client, "_get_active_signal_account", new=AsyncMock(return_value=("", []))
            ),
            patch("core.clients.signal.transport.update_runtime_state") as mocked_update,
            patch(
                "core.clients.signal.asyncio.sleep",
                new=AsyncMock(side_effect=_fake_sleep),
            ) as mocked_sleep,
            patch("core.clients.signal.websockets.connect") as mocked_ws,
            patch("core.clients.signal.aiohttp.ClientSession") as mocked_session,
        ):
            async_to_sync(client._raw_receive_loop)()

        mocked_update.assert_called_with("signal", accounts=[])
        mocked_sleep.assert_awaited_once_with(2)
        mocked_ws.assert_not_called()
        mocked_session.assert_not_called()
