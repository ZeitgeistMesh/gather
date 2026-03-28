from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings
from slixmpp.plugins.xep_0356.permissions import MessagePermission

from core.clients.xmpp import XMPPComponent
from core.models import Person, PersonIdentifier, User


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
        )
        self.assertEqual("https://files.example.test/u/demo.png", result["url"])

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
                source_ref={},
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
                source_ref={},
            )

        component.send_received_carbon_copy.assert_awaited_once_with(
            user_jid="user-inbound@example.test",
            contact_jid="inbound\\20contact|signal@component.example.test",
            body_text="hello inbound",
            reply_xmpp_id=None,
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
                source_ref={},
            )

        component.send_received_carbon_copy.assert_awaited_once_with(
            user_jid="user-attach@example.test",
            contact_jid="attach\\20contact|signal@component.example.test",
            body_text="caption",
            attachment_url="https://files.example.test/u/demo.png",
            attachment_filename="demo.png",
            attachment_content_type="image/png",
            reply_xmpp_id=None,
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
        component.lookup_stanza_id_via_mam = AsyncMock(return_value="mam-stanza-id")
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
                "reply_xmpp_id": "mam-stanza-id",
            }
        )
        component.send_received_carbon_copy = AsyncMock(
            return_value="xmpp-attachment-id"
        )
        reply_target = SimpleNamespace(
            source_service="xmpp",
            source_message_id="orig-xmpp-id",
            ts=1772538353497,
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
            reply_xmpp_id="mam-stanza-id",
        )
        component.send_received_carbon_copy.assert_awaited_once_with(
            user_jid="user-reply@example.test",
            contact_jid="reply\\20contact|signal@component.example.test",
            body_text="caption",
            attachment_url="https://files.example.test/u/demo.png",
            attachment_filename="demo.png",
            attachment_content_type="image/png",
            reply_xmpp_id="mam-stanza-id",
            message_id="xmpp-attachment-id",
        )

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
                source_ref={},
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
        )
        component.send_xmpp_message.assert_not_awaited()
        self.assertEqual(["carbon"], call_order)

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
