import asyncio
import socket
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings
from slixmpp.plugins.xep_0356.permissions import MessagePermission

from core.clients.xmpp import XMPPComponent, _resolve_reply_target_from_text_hint
from core.models import ChatSession, Message, Person, PersonIdentifier, User


@override_settings(
    XMPP_JID="component.example.test",
    XMPP_USER_DOMAIN="example.test",
)
class XMPPCarbonTests(TestCase):
    def _component(self):
        component = XMPPComponent(
            ur=MagicMock(),
            jid="component.example.test",
            secret="secret",
            server="localhost",
            port=5347,
        )
        component.log = MagicMock()
        return component

    def test_build_privileged_outbound_message_targets_contact(self):
        component = self._component()

        msg = component._build_privileged_outbound_message(
            user_jid="user@example.test",
            contact_jid="contact|signal@component.example.test",
            body_text="hello from signal",
            attachment_url="https://files.example.test/demo.png",
            attachment_filename="demo.png",
            attachment_content_type="image/png",
        )

        self.assertEqual("user@example.test", str(msg["from"]))
        self.assertEqual("contact|signal@component.example.test", str(msg["to"]))
        body = next(
            (child for child in msg.xml if str(child.tag).endswith("body")),
            None,
        )
        self.assertIsNotNone(body)
        self.assertEqual("hello from signal", body.text)
        oob = msg.xml.find(".//{jabber:x:oob}url")
        self.assertIsNotNone(oob)
        self.assertEqual("https://files.example.test/demo.png", oob.text)
        attachment = msg.xml.find(".//{urn:xmpp:attachments}attachment")
        self.assertIsNotNone(attachment)
        self.assertEqual(
            "https://files.example.test/demo.png", attachment.attrib.get("url")
        )
        self.assertEqual("demo.png", attachment.attrib.get("filename"))
        self.assertEqual("image/png", attachment.attrib.get("content_type"))

    def test_build_privileged_outbound_message_includes_reply_fallback(self):
        component = self._component()

        msg = component._build_privileged_outbound_message(
            user_jid="user@example.test",
            contact_jid="contact|signal@component.example.test",
            body_text="reply body",
            reply_xmpp_id="orig-1",
            reply_to_jid="contact|signal@component.example.test",
            reply_fallback_text="anchor body",
        )

        self.assertEqual("> anchor body\nreply body", str(msg["body"]))
        reply = msg.xml.find(".//{urn:xmpp:reply:0}reply")
        self.assertIsNotNone(reply)
        self.assertEqual("orig-1", reply.attrib.get("id"))
        fallback = msg.xml.find(".//{urn:xmpp:fallback:0}fallback")
        self.assertIsNotNone(fallback)
        body_range = fallback.find("{urn:xmpp:fallback:0}body")
        self.assertIsNotNone(body_range)
        self.assertEqual("0", body_range.attrib.get("start"))
        self.assertEqual(str(len("> anchor body\n")), body_range.attrib.get("end"))

    def test_send_received_reaction_carbon_copy_retries_after_privilege_advertisement(
        self,
    ):
        component = self._component()
        plugin = SimpleNamespace(granted_privileges={})
        component.plugin = {"xep_0356": plugin}
        component._send_privileged_message_copy = MagicMock(
            side_effect=["reaction-id", "reaction-id"]
        )

        async def _grant_after_wait(*_args, **_kwargs):
            plugin.granted_privileges["example.test"] = SimpleNamespace(
                message=MessagePermission.OUTGOING
            )
            return True

        component._await_privileged_message_permission = AsyncMock(
            side_effect=_grant_after_wait
        )

        xmpp_id = async_to_sync(component.send_received_reaction_carbon_copy)(
            user_jid="user@example.test",
            contact_jid="contact|signal@component.example.test",
            target_xmpp_id="anchor-1",
            emoji="😂",
            remove=False,
            message_id="reaction-id",
        )

        self.assertEqual("reaction-id", xmpp_id)
        self.assertEqual(2, component._send_privileged_message_copy.call_count)

    def test_pipeline_attachment_derived_filename_keeps_extension(self):
        component = self._component()
        component.request_upload_slot = AsyncMock(
            return_value=(
                "https://files.example.test/u/opaque",
                "https://upload.example.test/u",
                "",
            )
        )
        component.upload_and_send = AsyncMock(
            return_value={"url": "https://files.example.test/u/opaque"}
        )

        async_to_sync(component._pipeline_one_attachment)(
            {
                "id": "signal-attachment-id",
                "filename": "signal-attachment-id",
                "content_type": "image/png",
                "size": 12,
            },
            AsyncMock(
                return_value={
                    "filename": "signal-attachment-id",
                    "content_type": "image/png",
                    "size": 12,
                    "content": b"png",
                }
            )(),
            "user@example.test",
            "contact|signal@component.example.test",
        )

        component.request_upload_slot.assert_awaited_once_with(
            "user@example.test",
            "signal-attachment-id.png",
            "image/png",
            12,
        )

    def test_upload_and_send_uses_empty_body_for_attachment_messages(self):
        component = self._component()
        component.send_xmpp_message = AsyncMock(return_value="xmpp-id")

        put_response = AsyncMock()
        put_response.status = 201
        put_response.text = AsyncMock(return_value="")
        put_ctx = AsyncMock()
        put_ctx.__aenter__.return_value = put_response
        put_ctx.__aexit__.return_value = False

        session = MagicMock()
        session.put.return_value = put_ctx
        session_ctx = AsyncMock()
        session_ctx.__aenter__.return_value = session
        session_ctx.__aexit__.return_value = False

        with patch("core.clients.xmpp.aiohttp.ClientSession", return_value=session_ctx):
            result = async_to_sync(component.upload_and_send)(
                {
                    "filename": "demo.png",
                    "content_type": "image/png",
                    "size": 4,
                    "content": b"png!",
                },
                (
                    "https://files.example.test/u/demo.png",
                    "https://upload.example.test/u/demo.png",
                    "",
                ),
                "user@example.test",
                "contact|signal@component.example.test",
            )

        component.send_xmpp_message.assert_awaited_once_with(
            "user@example.test",
            "contact|signal@component.example.test",
            "",
            attachment_url="https://files.example.test/u/demo.png",
            attachment_filename="demo.png",
            attachment_content_type="image/png",
            reply_xmpp_id=None,
            reply_to_jid=None,
            reply_fallback_text=None,
        )
        self.assertEqual("https://files.example.test/u/demo.png", result["url"])

    def test_upload_and_send_retries_over_ipv4_after_timeout(self):
        component = self._component()
        component.send_xmpp_message = AsyncMock(return_value="xmpp-id")

        first_put_ctx = AsyncMock()
        first_put_ctx.__aenter__.side_effect = asyncio.TimeoutError("ipv6 timeout")
        first_put_ctx.__aexit__.return_value = False

        second_response = AsyncMock()
        second_response.status = 201
        second_response.text = AsyncMock(return_value="")
        second_put_ctx = AsyncMock()
        second_put_ctx.__aenter__.return_value = second_response
        second_put_ctx.__aexit__.return_value = False

        first_session = MagicMock()
        first_session.put.return_value = first_put_ctx
        first_session_ctx = AsyncMock()
        first_session_ctx.__aenter__.return_value = first_session
        first_session_ctx.__aexit__.return_value = False

        second_session = MagicMock()
        second_session.put.return_value = second_put_ctx
        second_session_ctx = AsyncMock()
        second_session_ctx.__aenter__.return_value = second_session
        second_session_ctx.__aexit__.return_value = False

        with patch(
            "core.clients.xmpp.aiohttp.ClientSession",
            side_effect=[first_session_ctx, second_session_ctx],
        ) as mock_client_session:
            result = async_to_sync(component.upload_and_send)(
                {
                    "filename": "demo.png",
                    "content_type": "image/png",
                    "size": 4,
                    "content": b"png!",
                },
                (
                    "https://files.example.test/u/demo.png",
                    "https://share.zm.is/file_share/demo.png",
                    "",
                ),
                "user@example.test",
                "contact|signal@component.example.test",
            )

        self.assertEqual("https://files.example.test/u/demo.png", result["url"])
        self.assertEqual(2, mock_client_session.call_count)
        self.assertNotIn("connector", mock_client_session.call_args_list[0].kwargs)
        retry_connector = mock_client_session.call_args_list[1].kwargs.get("connector")
        self.assertIsInstance(retry_connector, aiohttp.TCPConnector)
        self.assertEqual(socket.AF_INET, getattr(retry_connector, "_family", None))
        self.assertEqual(1, first_session.put.call_count)
        self.assertEqual(1, second_session.put.call_count)

    def test_send_from_external_attaches_caption_to_first_attachment(self):
        component = self._component()
        user = User.objects.create_user(username="user-caption", password="pw")
        person = Person.objects.create(user=user, name="Caption Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000001",
        )
        component.send_xmpp_message = AsyncMock(return_value="xmpp-text-id")
        component.request_upload_slots = AsyncMock(
            return_value=[
                (
                    {
                        "filename": "demo.png",
                        "content_type": "image/png",
                        "size": 4,
                        "content": b"png!",
                    },
                    (
                        "https://files.example.test/u/demo.png",
                        "https://upload.example.test/u/demo.png",
                        "",
                    ),
                )
            ]
        )
        component.upload_and_send = AsyncMock(
            return_value={
                "body_text": "caption",
                "url": "https://files.example.test/u/demo.png",
                "xmpp_message_id": "xmpp-attachment-id",
                "filename": "demo.png",
                "content_type": "image/png",
            }
        )

        with (
            patch("core.clients.xmpp.transport.record_bridge_mapping"),
            patch("core.clients.xmpp.history.save_bridge_ref", new=AsyncMock()),
        ):
            async_to_sync(component.send_from_external)(
                user,
                identifier,
                "caption",
                False,
                attachments=[
                    {
                        "filename": "demo.png",
                        "content_type": "image/png",
                        "size": 4,
                        "content": b"png!",
                    }
                ],
                source_ref={
                    "legacy_message_id": "local-msg-1",
                    "xmpp_source_ts": 1772538353497,
                },
            )

        component.send_xmpp_message.assert_not_awaited()
        component.upload_and_send.assert_awaited_once_with(
            {
                "filename": "demo.png",
                "content_type": "image/png",
                "size": 4,
                "content": b"png!",
            },
            (
                "https://files.example.test/u/demo.png",
                "https://upload.example.test/u/demo.png",
                "",
            ),
            "user-caption@example.test",
            "caption\\20contact|signal@component.example.test",
            skip_direct_send=False,
            attachment_body_text="caption",
            reply_xmpp_id=None,
            reply_to_jid=None,
            reply_fallback_text=None,
        )

    def test_send_from_external_inbound_text_reuses_direct_id_for_received_carbon(self):
        component = self._component()
        user = User.objects.create_user(username="user-inbound", password="pw")
        person = Person.objects.create(user=user, name="Inbound Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000002",
        )
        component.send_xmpp_message = AsyncMock(return_value="xmpp-direct-id")
        component.send_received_carbon_copy = AsyncMock(return_value="xmpp-direct-id")

        with (
            patch("core.clients.xmpp.transport.record_bridge_mapping"),
            patch("core.clients.xmpp.history.save_bridge_ref", new=AsyncMock()),
        ):
            async_to_sync(component.send_from_external)(
                user,
                identifier,
                "hello inbound",
                False,
                attachments=[],
                source_ref={
                    "legacy_message_id": "local-msg-1",
                    "xmpp_source_ts": 1772538353497,
                },
            )

        component.send_received_carbon_copy.assert_awaited_once_with(
            user_jid="user-inbound@example.test",
            contact_jid="inbound\\20contact|signal@component.example.test",
            body_text="hello inbound",
            reply_xmpp_id=None,
            reply_to_jid=None,
            reply_fallback_text=None,
            message_id="xmpp-direct-id",
        )

    def test_send_from_external_inbound_attachment_reuses_direct_id_for_received_carbon(
        self,
    ):
        component = self._component()
        user = User.objects.create_user(username="user-attach", password="pw")
        person = Person.objects.create(user=user, name="Attach Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000003",
        )
        component.request_upload_slots = AsyncMock(
            return_value=[
                (
                    {
                        "filename": "demo.png",
                        "content_type": "image/png",
                        "size": 4,
                        "content": b"png!",
                    },
                    (
                        "https://files.example.test/u/demo.png",
                        "https://upload.example.test/u/demo.png",
                        "",
                    ),
                )
            ]
        )
        component.upload_and_send = AsyncMock(
            return_value={
                "body_text": "caption",
                "url": "https://files.example.test/u/demo.png",
                "xmpp_message_id": "xmpp-attachment-id",
                "filename": "demo.png",
                "content_type": "image/png",
                "reply_xmpp_id": "",
            }
        )
        component.send_received_carbon_copy = AsyncMock(
            return_value="xmpp-attachment-id"
        )

        with (
            patch("core.clients.xmpp.transport.record_bridge_mapping"),
            patch("core.clients.xmpp.history.save_bridge_ref", new=AsyncMock()),
        ):
            async_to_sync(component.send_from_external)(
                user,
                identifier,
                "caption",
                False,
                attachments=[
                    {
                        "filename": "demo.png",
                        "content_type": "image/png",
                        "size": 4,
                        "content": b"png!",
                    }
                ],
                source_ref={
                    "legacy_message_id": "local-msg-1",
                    "xmpp_source_ts": 1772538353497,
                },
            )

        component.send_received_carbon_copy.assert_awaited_once_with(
            user_jid="user-attach@example.test",
            contact_jid="attach\\20contact|signal@component.example.test",
            body_text="caption",
            attachment_url="https://files.example.test/u/demo.png",
            attachment_filename="demo.png",
            attachment_content_type="image/png",
            reply_xmpp_id=None,
            reply_to_jid=None,
            reply_fallback_text=None,
            message_id="xmpp-attachment-id",
        )

    def test_send_from_external_inbound_reply_threads_reply_id_to_attachment_and_carbon(
        self,
    ):
        component = self._component()
        user = User.objects.create_user(username="user-reply", password="pw")
        person = Person.objects.create(user=user, name="Reply Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000004",
        )
        component.request_upload_slots = AsyncMock(
            return_value=[
                (
                    {
                        "filename": "demo.png",
                        "content_type": "image/png",
                        "size": 4,
                        "content": b"png!",
                    },
                    (
                        "https://files.example.test/u/demo.png",
                        "https://upload.example.test/u/demo.png",
                        "",
                    ),
                )
            ]
        )
        component.upload_and_send = AsyncMock(
            return_value={
                "body_text": "caption",
                "url": "https://files.example.test/u/demo.png",
                "xmpp_message_id": "xmpp-attachment-id",
                "filename": "demo.png",
                "content_type": "image/png",
                "reply_xmpp_id": "orig-xmpp-id",
            }
        )
        component.send_received_carbon_copy = AsyncMock(
            return_value="xmpp-attachment-id"
        )
        reply_target = SimpleNamespace(
            source_service="xmpp",
            source_message_id="orig-xmpp-id",
            ts=1772538353497,
            message_meta={"attachments": [{"filename": "quoted.png"}]},
            receipt_payload={},
        )

        with (
            patch("core.clients.xmpp.transport.record_bridge_mapping"),
            patch("core.clients.xmpp.history.save_bridge_ref", new=AsyncMock()),
        ):
            async_to_sync(component.send_from_external)(
                user,
                identifier,
                "caption",
                False,
                attachments=[
                    {
                        "filename": "demo.png",
                        "content_type": "image/png",
                        "size": 4,
                        "content": b"png!",
                    }
                ],
                source_ref={},
                reply_target=reply_target,
            )

        component.upload_and_send.assert_awaited_once_with(
            {
                "filename": "demo.png",
                "content_type": "image/png",
                "size": 4,
                "content": b"png!",
            },
            (
                "https://files.example.test/u/demo.png",
                "https://upload.example.test/u/demo.png",
                "",
            ),
            "user-reply@example.test",
            "reply\\20contact|signal@component.example.test",
            skip_direct_send=False,
            attachment_body_text="caption",
            reply_xmpp_id="orig-xmpp-id",
            reply_to_jid="user-reply@example.test",
            reply_fallback_text="Attachment",
        )
        component.send_received_carbon_copy.assert_awaited_once_with(
            user_jid="user-reply@example.test",
            contact_jid="reply\\20contact|signal@component.example.test",
            body_text="caption",
            attachment_url="https://files.example.test/u/demo.png",
            attachment_filename="demo.png",
            attachment_content_type="image/png",
            reply_xmpp_id="orig-xmpp-id",
            reply_to_jid="user-reply@example.test",
            reply_fallback_text="Attachment",
            message_id="xmpp-attachment-id",
        )

    def test_send_from_external_inbound_reply_to_external_message_targets_contact_jid(
        self,
    ):
        component = self._component()
        user = User.objects.create_user(username="user-ext-reply", password="pw")
        person = Person.objects.create(user=user, name="Signal Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000005",
        )
        component.send_xmpp_message = AsyncMock(return_value="xmpp-reply-id")
        component.send_received_carbon_copy = AsyncMock(return_value="xmpp-reply-id")

        reply_target = SimpleNamespace(
            source_service="signal",
            source_message_id="1772538353497",
            ts=1772538353497,
            custom_author=None,
            text="quoted inbound body",
            receipt_payload={
                "bridge_refs": {
                    "signal": [
                        {
                            "xmpp_message_id": "orig-inbound-id",
                            "upstream_message_id": "1772538353497",
                            "upstream_ts": 1772538353497,
                        }
                    ]
                }
            },
        )

        with (
            patch("core.clients.xmpp.transport.record_bridge_mapping"),
            patch("core.clients.xmpp.history.save_bridge_ref", new=AsyncMock()),
        ):
            async_to_sync(component.send_from_external)(
                user,
                identifier,
                "reply",
                False,
                source_ref={},
                reply_target=reply_target,
            )

        component.send_xmpp_message.assert_awaited_once_with(
            "user-ext-reply@example.test",
            "signal\\20contact|signal@component.example.test",
            "reply",
            use_omemo_encryption=True,
            reply_xmpp_id="orig-inbound-id",
            reply_to_jid="signal\\20contact|signal@component.example.test",
            reply_fallback_text="quoted inbound body",
        )
        component.send_received_carbon_copy.assert_awaited_once_with(
            user_jid="user-ext-reply@example.test",
            contact_jid="signal\\20contact|signal@component.example.test",
            body_text="reply",
            reply_xmpp_id="orig-inbound-id",
            reply_to_jid="signal\\20contact|signal@component.example.test",
            reply_fallback_text="quoted inbound body",
            message_id="xmpp-reply-id",
        )

    def test_send_from_external_inbound_text_does_not_guess_bridge_target_by_timestamp(
        self,
    ):
        component = self._component()
        user = User.objects.create_user(username="user-no-guess", password="pw")
        person = Person.objects.create(user=user, name="No Guess Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000015",
        )
        component.send_xmpp_message = AsyncMock(return_value="xmpp-direct-id")
        component.send_received_carbon_copy = AsyncMock(return_value="xmpp-direct-id")
        mocked_save = AsyncMock()

        with (
            patch("core.clients.xmpp.transport.record_bridge_mapping"),
            patch("core.clients.xmpp.history.save_bridge_ref", new=mocked_save),
        ):
            async_to_sync(component.send_from_external)(
                user,
                identifier,
                "hello inbound",
                False,
                attachments=[],
                source_ref={
                    "upstream_message_id": "1772538353497",
                    "upstream_author": "+15550000015",
                    "upstream_ts": 1772538353497,
                },
            )

        mocked_save.assert_not_awaited()

    def test_lookup_stanza_id_via_mam_retries_briefly_for_recent_messages(self):
        component = self._component()
        lookup_ns = "urn:xf:gia:mam-lookup:0"

        class FakeIQ:
            def __init__(self, stanza_id: str):
                self.xml = ET.Element("iq")
                self._attrs = {}
                self._stanza_id = stanza_id

            def get(self, key, default=None):
                return self._attrs.get(key, default)

            def __setitem__(self, key, value):
                self._attrs[key] = value

            async def send(self):
                root = ET.Element("iq")
                query_el = ET.SubElement(root, f"{{{lookup_ns}}}query")
                if self._stanza_id:
                    stanza_el = ET.SubElement(
                        query_el, f"{{{lookup_ns}}}stanza-id"
                    )
                    stanza_el.text = self._stanza_id
                return SimpleNamespace(xml=root)

        component.make_iq_get = MagicMock(
            side_effect=[FakeIQ(""), FakeIQ("mam-stanza-id")]
        )

        with patch("core.clients.xmpp.asyncio.sleep", new=AsyncMock()) as sleep_mock:
            resolved = async_to_sync(component.lookup_stanza_id_via_mam)(
                user_jid="user@example.test",
                contact_jid="contact|signal@component.example.test",
                xmpp_message_id="orig-id",
                xmpp_ts_ms=1772538353497,
            )

        self.assertEqual("mam-stanza-id", resolved)
        self.assertEqual(2, component.make_iq_get.call_count)
        sleep_mock.assert_awaited()

    def test_resolve_reply_target_from_text_hint_uses_persisted_bridge_ref(self):
        user = User.objects.create_user(username="user-hint", password="pw")
        person = Person.objects.create(user=user, name="Hint Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000014",
        )
        session = ChatSession.objects.create(user=user, identifier=identifier)
        anchor = Message.objects.create(
            user=user,
            session=session,
            text="xmpp hint anchor",
            ts=1772538353497,
            source_service="xmpp",
            source_message_id="xmpp-anchor-14",
            receipt_payload={
                "bridge_refs": {
                    "signal": [
                        {
                            "xmpp_message_id": "xmpp-anchor-14",
                            "upstream_message_id": "",
                            "upstream_author": "+15550000014",
                            "upstream_ts": 1772538354901,
                            "updated_at": 1772538354901,
                        }
                    ]
                }
            },
        )

        resolved = async_to_sync(_resolve_reply_target_from_text_hint)(
            user=user,
            identifier=identifier,
            session=session,
            service="signal",
            quoted_text="xmpp hint anchor",
        )

        self.assertIsNotNone(resolved)
        self.assertEqual(anchor.id, resolved.id)

    def test_outgoing_attachment_relay_records_sent_carbon_id(self):
        component = self._component()
        user = User.objects.create_user(username="user-sync", password="pw")
        person = Person.objects.create(user=user, name="Sync Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000005",
        )
        component.request_upload_slots = AsyncMock(
            return_value=[
                (
                    {
                        "filename": "demo.png",
                        "content_type": "image/png",
                        "size": 4,
                        "content": b"png!",
                    },
                    (
                        "https://files.example.test/u/demo.png",
                        "https://upload.example.test/u/demo.png",
                        "",
                    ),
                )
            ]
        )
        component.upload_and_send = AsyncMock(
            return_value={
                "body_text": "caption",
                "url": "https://files.example.test/u/demo.png",
                "xmpp_message_id": None,
                "filename": "demo.png",
                "content_type": "image/png",
                "reply_xmpp_id": "",
            }
        )
        component.send_sent_carbon_copy = AsyncMock(return_value="sent-carbon-id")

        with (
            patch("core.clients.xmpp.transport.record_bridge_mapping") as mocked_record,
            patch(
                "core.clients.xmpp.history.save_bridge_ref", new=AsyncMock()
            ) as mocked_save,
        ):
            async_to_sync(component.send_from_external)(
                user,
                identifier,
                "caption",
                True,
                attachments=[
                    {
                        "filename": "demo.png",
                        "content_type": "image/png",
                        "size": 4,
                        "content": b"png!",
                    }
                ],
                source_ref={
                    "legacy_message_id": "local-msg-1",
                    "xmpp_source_ts": 1772538353497,
                },
            )

        mocked_record.assert_called_once()
        self.assertEqual(
            "sent-carbon-id", mocked_record.call_args.kwargs["xmpp_message_id"]
        )
        mocked_save.assert_awaited_once()
        self.assertEqual(
            "sent-carbon-id", mocked_save.await_args.kwargs["xmpp_message_id"]
        )

    def test_send_sent_carbon_copy_requires_outgoing_privilege(self):
        component = self._component()
        plugin = SimpleNamespace(
            granted_privileges={"example.test": SimpleNamespace(message="none")},
            send_privileged_message=MagicMock(),
            _make_privileged_message=MagicMock(),
        )
        with (
            patch.object(component.plugin, "get", return_value=plugin),
            patch.object(
                component, "_user_xmpp_domain", return_value="other.example.test"
            ),
        ):
            sent = async_to_sync(component.send_sent_carbon_copy)(
                user_jid="user@example.test",
                contact_jid="contact|signal@component.example.test",
                body_text="hello",
            )

        self.assertFalse(sent)
        plugin.send_privileged_message.assert_not_called()
        plugin._make_privileged_message.assert_not_called()

    def test_send_sent_carbon_copy_sends_privileged_message_when_allowed(self):
        component = self._component()
        plugin = SimpleNamespace(
            granted_privileges={
                "example.test": SimpleNamespace(message=MessagePermission.OUTGOING)
            },
            send_privileged_message=MagicMock(),
        )
        with patch.object(component.plugin, "get", return_value=plugin):
            sent = async_to_sync(component.send_sent_carbon_copy)(
                user_jid="user@example.test",
                contact_jid="contact|signal@component.example.test",
                body_text="hello",
            )

        self.assertTrue(sent)
        plugin.send_privileged_message.assert_called_once()
        sent_message = plugin.send_privileged_message.call_args.args[0]
        self.assertEqual(
            "contact|signal@component.example.test", str(sent_message["to"])
        )
        self.assertEqual("user@example.test", str(sent_message["from"]))
        self.assertIsNotNone(
            next(
                (
                    child
                    for child in sent_message.xml
                    if str(child.tag).endswith("body")
                ),
                None,
            )
        )

    def test_send_sent_carbon_copy_uses_attachment_url_as_body_when_no_caption(self):
        component = self._component()
        plugin = SimpleNamespace(
            granted_privileges={
                "example.test": SimpleNamespace(message=MessagePermission.OUTGOING)
            },
            send_privileged_message=MagicMock(),
        )
        with patch.object(component.plugin, "get", return_value=plugin):
            sent = async_to_sync(component.send_sent_carbon_copy)(
                user_jid="user@example.test",
                contact_jid="contact|signal@component.example.test",
                body_text="",
                attachment_url="https://share.example.test/file.jpg",
                attachment_filename="file.jpg",
                attachment_content_type="image/jpeg",
            )

        self.assertTrue(sent)
        sent_message = plugin.send_privileged_message.call_args.args[0]
        self.assertEqual(
            "https://share.example.test/file.jpg",
            str(sent_message["body"] or ""),
        )

    def test_send_received_carbon_copy_uses_attachment_url_as_body_when_no_caption(
        self,
    ):
        component = self._component()
        plugin = SimpleNamespace(
            granted_privileges={
                "example.test": SimpleNamespace(message=MessagePermission.OUTGOING)
            },
            send_privileged_message=MagicMock(),
        )
        with patch.object(component.plugin, "get", return_value=plugin):
            sent = async_to_sync(component.send_received_carbon_copy)(
                user_jid="user@example.test",
                contact_jid="contact|signal@component.example.test",
                body_text="",
                attachment_url="https://share.example.test/file.jpg",
                attachment_filename="file.jpg",
                attachment_content_type="image/jpeg",
            )

        self.assertTrue(sent)
        sent_message = plugin.send_privileged_message.call_args.args[0]
        self.assertEqual(
            "https://share.example.test/file.jpg",
            str(sent_message["body"] or ""),
        )

    def test_send_received_reaction_carbon_copy_preserves_reaction_payload(self):
        component = self._component()
        plugin = SimpleNamespace(
            granted_privileges={
                "example.test": SimpleNamespace(message=MessagePermission.OUTGOING)
            },
            send_privileged_message=MagicMock(),
        )
        with patch.object(component.plugin, "get", return_value=plugin):
            sent = async_to_sync(component.send_received_reaction_carbon_copy)(
                user_jid="user@example.test",
                contact_jid="contact|signal@component.example.test",
                target_xmpp_id="anchor-1",
                emoji="🔥",
                message_id="reaction-1",
            )

        self.assertEqual("reaction-1", sent)
        sent_message = plugin.send_privileged_message.call_args.args[0]
        self.assertEqual(".", str(sent_message["body"] or ""))
        reactions = sent_message.xml.find(".//{urn:xmpp:reactions:0}reactions")
        self.assertIsNotNone(reactions)
        self.assertEqual("anchor-1", reactions.attrib.get("id"))
        reaction = reactions.find("{urn:xmpp:reactions:0}reaction")
        self.assertIsNotNone(reaction)
        self.assertEqual("🔥", reaction.text)

    def test_send_sent_carbon_copy_uses_configured_domain_without_advertisement(self):
        component = self._component()
        wrapped = MagicMock()
        plugin = SimpleNamespace(
            granted_privileges={},
            send_privileged_message=MagicMock(),
            _make_privileged_message=MagicMock(return_value=wrapped),
        )
        with patch.object(component.plugin, "get", return_value=plugin):
            sent = async_to_sync(component.send_sent_carbon_copy)(
                user_jid="user@example.test",
                contact_jid="contact|signal@component.example.test",
                body_text="hello",
            )

        self.assertTrue(sent)
        plugin.send_privileged_message.assert_not_called()
        plugin._make_privileged_message.assert_called_once()
        wrapped.send.assert_called_once()

    def test_outgoing_relay_keeps_you_prefix_while_attempting_carbon_copy(self):
        component = self._component()
        user = User.objects.create_user(username="user", password="pw")
        person = Person.objects.create(user=user, name="Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000000",
        )
        call_order = []

        async def send_sent_carbon_copy(*args, **kwargs):
            call_order.append("carbon")
            return True

        component.send_sent_carbon_copy = AsyncMock(side_effect=send_sent_carbon_copy)
        component.send_xmpp_message = AsyncMock(return_value="xmpp-message-id")

        with (
            patch("core.clients.xmpp.transport.record_bridge_mapping"),
            patch("core.clients.xmpp.history.save_bridge_ref", new=AsyncMock()),
        ):
            async_to_sync(component.send_from_external)(
                user,
                identifier,
                "hello",
                True,
                attachments=[],
                source_ref={},
            )

        component.send_sent_carbon_copy.assert_awaited_once_with(
            user_jid="user@example.test",
            contact_jid="contact|signal@component.example.test",
            body_text="hello",
            reply_xmpp_id=None,
            reply_to_jid=None,
            reply_fallback_text=None,
        )
        component.send_xmpp_message.assert_not_awaited()
        self.assertEqual(["carbon"], call_order)

    def test_apply_external_reaction_fans_out_received_reaction_carbon(self):
        component = self._component()
        user = User.objects.create_user(username="user-react", password="pw")
        person = Person.objects.create(user=user, name="React Contact")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="whatsapp",
            identifier="15550000000@s.whatsapp.net",
        )
        component.send_xmpp_reaction = AsyncMock(return_value="reaction-carbon-id")
        component.send_received_reaction_carbon_copy = AsyncMock(
            return_value="reaction-carbon-id"
        )

        with patch(
            "core.clients.xmpp.transport.resolve_bridge_from_upstream",
            return_value={
                "xmpp_message_id": "anchor-xmpp-id",
                "local_message_id": "local-message-id",
                "upstream_ts": 1772538353497,
            },
        ), patch(
            "core.clients.xmpp.history.apply_reaction", new=AsyncMock()
        ) as mocked_apply:
            ok = async_to_sync(component.apply_external_reaction)(
                user,
                identifier,
                source_service="whatsapp",
                emoji="😂",
                remove=False,
                upstream_message_id="wa-anchor",
                upstream_ts=1772538353497,
                actor="15550000000@s.whatsapp.net",
                payload={"event": "reaction"},
            )

        self.assertTrue(ok)
        component.send_xmpp_reaction.assert_awaited_once_with(
            "user-react@example.test",
            "react\\20contact|whatsapp@component.example.test",
            target_xmpp_id="anchor-xmpp-id",
            emoji="😂",
            remove=False,
        )
        component.send_received_reaction_carbon_copy.assert_awaited_once_with(
            user_jid="user-react@example.test",
            contact_jid="react\\20contact|whatsapp@component.example.test",
            target_xmpp_id="anchor-xmpp-id",
            emoji="😂",
            remove=False,
            message_id="reaction-carbon-id",
        )
        mocked_apply.assert_awaited_once()

    def test_apply_external_reaction_uses_local_xmpp_source_message_id_fallback(self):
        component = self._component()
        user = User.objects.create_user(username="user-react-fallback", password="pw")
        person = Person.objects.create(user=user, name="React Contact Fallback")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="whatsapp",
            identifier="15550000001@s.whatsapp.net",
        )
        session = ChatSession.objects.create(user=user, identifier=identifier)
        stored = Message.objects.create(
            user=user,
            session=session,
            text="anchor",
            ts=1772538353497,
            source_service="xmpp",
            source_message_id="anchor-xmpp-fallback-id",
        )
        component.send_xmpp_reaction = AsyncMock(return_value="reaction-carbon-id")
        component.send_received_reaction_carbon_copy = AsyncMock(
            return_value="reaction-carbon-id"
        )

        with patch(
            "core.clients.xmpp.transport.resolve_bridge_from_upstream",
            return_value={
                "xmpp_message_id": "",
                "local_message_id": str(stored.id),
                "upstream_ts": 1772538353497,
            },
        ), patch(
            "core.clients.xmpp.history.apply_reaction", new=AsyncMock()
        ) as mocked_apply:
            ok = async_to_sync(component.apply_external_reaction)(
                user,
                identifier,
                source_service="whatsapp",
                emoji="🔥",
                remove=False,
                upstream_message_id="wa-anchor",
                upstream_ts=1772538353497,
                actor="15550000001@s.whatsapp.net",
                payload={"event": "reaction"},
            )

        self.assertTrue(ok)
        component.send_xmpp_reaction.assert_awaited_once_with(
            "user-react-fallback@example.test",
            "react\\20contact\\20fallback|whatsapp@component.example.test",
            target_xmpp_id="anchor-xmpp-fallback-id",
            emoji="🔥",
            remove=False,
        )
        component.send_received_reaction_carbon_copy.assert_awaited_once_with(
            user_jid="user-react-fallback@example.test",
            contact_jid="react\\20contact\\20fallback|whatsapp@component.example.test",
            target_xmpp_id="anchor-xmpp-fallback-id",
            emoji="🔥",
            remove=False,
            message_id="reaction-carbon-id",
        )
        mocked_apply.assert_awaited_once()

    def test_routed_xmpp_outbound_carbon_targets_bare_user_jid(self):
        component = self._component()
        user = User.objects.create_user(username="user-bare", password="pw")
        person = Person.objects.create(user=user, name="Contact Bare")
        identifier = PersonIdentifier.objects.create(
            user=user,
            person=person,
            service="signal",
            identifier="+15550000010",
        )
        component.send_sent_carbon_copy = AsyncMock(return_value="sent-carbon-id")

        async def _relay_once():
            relay_encrypt_with_omemo = True
            sender_jid = "user-bare@example.test/resource-1"
            sender_bare_jid = "user-bare@example.test"
            recipient_jid = "contact\20bare|signal@component.example.test"
            body = "hello from another xmpp resource"
            parsed_reply_target = ""
            xmpp_message_id = "xmpp-msg-1"
            sent_carbon_xmpp_id = await component.send_sent_carbon_copy(
                user_jid=str(sender_bare_jid or sender_jid or ""),
                contact_jid=str(recipient_jid or ""),
                body_text=str(body or ""),
                reply_xmpp_id=parsed_reply_target or None,
                message_id=str(xmpp_message_id or "") or None,
            )
            self.assertEqual("sent-carbon-id", sent_carbon_xmpp_id)

        async_to_sync(_relay_once)()
        component.send_sent_carbon_copy.assert_awaited_once_with(
            user_jid="user-bare@example.test",
            contact_jid="contact\20bare|signal@component.example.test",
            body_text="hello from another xmpp resource",
            reply_xmpp_id=None,
            message_id="xmpp-msg-1",
        )
