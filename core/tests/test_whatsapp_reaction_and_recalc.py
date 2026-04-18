from __future__ import annotations

import asyncio

from asgiref.sync import async_to_sync
from unittest.mock import AsyncMock, patch

from django.core.management import call_command
from django.test import TestCase, TransactionTestCase

from core.clients import transport
from core.clients.whatsapp import WhatsAppClient
from core.messaging import history, media_bridge
from core.models import (
    ChatSession,
    Message,
    Person,
    PersonIdentifier,
    User,
)
from core.presence.inference import now_ms


class _DummyXMPPClient:
    def _user_jid(self, username):
        return f"{username}@example.test"

    def _contact_component_jid(self, person_name, service):
        return f"{person_name}|{service}@component.example.test"

    async def apply_external_reaction(self, *args, **kwargs):
        return None

    async def send_from_external(self, *args, **kwargs):
        return []

    async def send_sent_carbon_copy(self, *args, **kwargs):
        return ""

    async def _resolve_reply_xmpp_id(self, *args, **kwargs):
        return ""


class _DummyDownloadClient:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.calls = []

    async def download_any(self, message):
        self.calls.append(message)
        return self.payload


class _ProbeClient:
    def __init__(self, connected=True):
        self._connected = connected

    async def is_connected(self):
        return self._connected

    async def get_contact_qr_link(self):
        return "stale-qr-should-not-win"


class _ReactionClient:
    def __init__(self):
        self.build_calls = []
        self.send_calls = []

    async def build_reaction(self, chat, sender, message_id, reaction):
        self.build_calls.append((chat, sender, message_id, reaction))
        return {
            "chat": chat,
            "sender": sender,
            "message_id": message_id,
            "reaction": reaction,
        }

    async def send_message(self, chat, message):
        self.send_calls.append((chat, message))
        return {"ID": "wa-rx-out-1", "Timestamp": 1775800000}


class _NoopUR:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.xmpp = type("X", (), {"client": _DummyXMPPClient()})()


class _DummyUR:
    def __init__(self, loop):
        self.loop = loop
        self.xmpp = type("X", (), {"client": _DummyXMPPClient()})()
        self.presence_calls = []
        self.stopped_typing_calls = []
        self.message_received = AsyncMock()

    async def presence_changed(self, protocol, *args, **kwargs):
        self.presence_calls.append((protocol, kwargs))

    async def stopped_typing(self, protocol, *args, **kwargs):
        self.stopped_typing_calls.append((protocol, kwargs))


class WhatsAppReactionHandlingTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user("wa-rx-user", "wa-rx@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="WA Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="15551234567@s.whatsapp.net",
        )
        self.session = ChatSession.objects.create(
            user=self.user, identifier=self.identifier
        )
        self.base_ts = now_ms()
        self.target = Message.objects.create(
            user=self.user,
            session=self.session,
            ts=self.base_ts,
            text="hello",
            source_service="whatsapp",
            source_message_id="wa-target-1",
            source_chat_id="120363402761690215@g.us",
            sender_uuid="15551234567@s.whatsapp.net",
        )
        self.loop = asyncio.new_event_loop()
        self.ur = _DummyUR(self.loop)
        self.client = WhatsAppClient(self.ur, self.loop, "whatsapp")
        self.ur.xmpp.client.send_from_external = AsyncMock(return_value=[])
        self.ur.xmpp.client.send_sent_carbon_copy = AsyncMock(return_value="")

    def test_after_connect_probe_keeps_connected_state_and_skips_qr_regression(self):
        self.client._client = _ProbeClient(connected=True)
        self.client._connected = False

        async_to_sync(self.client._after_connect_probe)()

        state = transport.get_runtime_state("whatsapp")
        self.assertTrue(bool(state.get("connected")))
        self.assertEqual("connected", state.get("pair_status"))
        self.assertEqual("", str(state.get("pair_qr") or ""))
        self.assertEqual("connected", state.get("qr_probe_result"))

    def test_get_link_qr_png_ignores_stale_cached_qr_after_new_request(self):
        client = WhatsAppClient(_NoopUR(), asyncio.new_event_loop(), "whatsapp")
        client._last_qr_payload = "stale-qr-payload"
        transport.update_runtime_state(
            "whatsapp",
            pair_requested_at=200,
            qr_received_at=150,
            pair_status="pending",
            pair_qr="",
        )

        self.assertIsNone(client.get_link_qr_png("Gather Device"))

    def tearDown(self):
        try:
            self.loop.close()
        except Exception:
            pass

    def test_reaction_event_extract_and_apply_by_source_message_id(self):
        message_obj = {
            "reactionMessage": {
                "text": "👍",
                "targetMessageKey": {
                    "id": "wa-target-1",
                    "messageTimestamp": int(self.base_ts / 1000),
                },
            }
        }
        parsed = self.client._extract_reaction_event(message_obj)
        self.assertIsNotNone(parsed)
        self.assertEqual("wa-target-1", str(parsed.get("target_message_id") or ""))
        before_count = Message.objects.filter(
            user=self.user, session=self.session
        ).count()
        async_to_sync(history.apply_reaction)(
            self.user,
            self.identifier,
            target_message_id="wa-target-1",
            target_ts=int(parsed.get("target_ts") or 0),
            emoji="👍",
            source_service="whatsapp",
            actor="15551234567@s.whatsapp.net",
            remove=False,
            payload={"event": "reaction"},
        )
        after_count = Message.objects.filter(
            user=self.user, session=self.session
        ).count()
        self.assertEqual(before_count, after_count)

        self.target.refresh_from_db()
        reactions = list((self.target.receipt_payload or {}).get("reactions") or [])
        self.assertEqual(1, len(reactions))
        self.assertEqual("👍", str(reactions[0].get("emoji") or ""))

    def test_presence_event_emits_native_presence_with_last_seen(self):
        event = {
            "From": {"User": "15551234567@s.whatsapp.net"},
            "Unavailable": True,
            "LastSeen": int(self.base_ts / 1000),
        }
        async_to_sync(self.client._handle_presence_event)(event)
        self.assertTrue(self.ur.presence_calls)
        payload = self.ur.presence_calls[-1][1].get("payload") or {}
        self.assertEqual("offline", payload.get("presence"))
        self.assertTrue(int(payload.get("last_seen_ts") or 0) > 0)

    def test_send_reaction_uses_build_reaction_with_target_author(self):
        runtime_client = _ReactionClient()
        self.client._client = runtime_client
        self.client._connected = True
        self.client._build_jid = None

        ok = async_to_sync(self.client.send_reaction)(
            self.identifier.identifier,
            emoji="👍",
            target_message_id="wa-target-1",
            target_author="15551234567@s.whatsapp.net",
        )

        self.assertTrue(ok)
        self.assertEqual(1, len(runtime_client.build_calls))
        self.assertEqual(
            (
                "15551234567@s.whatsapp.net",
                "15551234567@s.whatsapp.net",
                "wa-target-1",
                "👍",
            ),
            runtime_client.build_calls[0],
        )
        self.assertEqual(1, len(runtime_client.send_calls))

    def test_download_event_media_unwraps_device_sent_image(self):
        downloader = _DummyDownloadClient(b"png-bytes")
        self.client._client = downloader
        event = {
            "message": {
                "deviceSentMessage": {
                    "message": {
                        "imageMessage": {
                            "caption": "wrapped image",
                            "mimetype": "image/png",
                        }
                    }
                }
            }
        }

        attachments = async_to_sync(self.client._download_event_media)(event)

        self.assertEqual(1, len(attachments))
        self.assertEqual(1, len(downloader.calls))
        self.assertEqual(
            {"imageMessage": {"caption": "wrapped image", "mimetype": "image/png"}},
            downloader.calls[0],
        )
        blob = media_bridge.get_blob(attachments[0]["blob_key"])
        self.assertIsNotNone(blob)
        self.assertEqual(b"png-bytes", blob["content"])
        self.assertEqual("image/png", blob["content_type"])

    def test_message_text_unwraps_device_sent_caption(self):
        text = self.client._message_text(
            {
                "deviceSentMessage": {
                    "message": {
                        "imageMessage": {
                            "caption": "caption from wrapper",
                        }
                    }
                }
            }
        )
        self.assertEqual("caption from wrapper", text)

    def test_message_identifier_candidates_use_chat_for_direct_outbound(self):
        values = self.client._message_identifier_candidates(
            sender="441234567890@s.whatsapp.net",
            chat="447356114729@s.whatsapp.net",
            is_from_me=True,
        )
        self.assertIn("447356114729@s.whatsapp.net", values)
        self.assertIn("447356114729", values)
        self.assertNotIn("441234567890@s.whatsapp.net", values)

    def test_message_identifier_candidates_use_sender_for_direct_inbound(self):
        values = self.client._message_identifier_candidates(
            sender="447356114729@s.whatsapp.net",
            chat="441234567890@s.whatsapp.net",
            is_from_me=False,
        )
        self.assertIn("447356114729@s.whatsapp.net", values)
        self.assertIn("447356114729", values)
        self.assertNotIn("441234567890@s.whatsapp.net", values)

    def test_message_identifier_candidates_use_group_chat_for_group_events(self):
        values = self.client._message_identifier_candidates(
            sender="447356114729@s.whatsapp.net",
            chat="120363402761690215@g.us",
            is_from_me=True,
        )
        self.assertIn("120363402761690215@g.us", values)
        self.assertIn("120363402761690215", values)
        self.assertNotIn("447356114729@s.whatsapp.net", values)

    def test_self_chat_reply_sync_passes_resolved_reply_target_to_xmpp(self):
        anchor = Message.objects.create(
            user=self.user,
            session=self.session,
            ts=self.base_ts + 10,
            text="xmpp anchor",
            source_service="web",
            source_message_id=str(self.base_ts + 10),
            source_chat_id=self.identifier.identifier,
            custom_author="USER",
        )
        async_to_sync(history.save_bridge_ref)(
            self.user,
            self.identifier,
            source_service="whatsapp",
            local_message_id=str(anchor.id),
            local_ts=int(anchor.ts),
            xmpp_message_id="xmpp-anchor-1",
            upstream_message_id="wa-anchor-1",
            upstream_author=self.identifier.identifier,
            upstream_ts=int(anchor.ts),
        )
        self.ur.xmpp.client.send_from_external = AsyncMock(return_value=[])

        event = {
            "Info": {
                "ID": "wa-reply-1",
                "Timestamp": int((self.base_ts + 50) / 1000),
                "MessageSource": {
                    "IsFromMe": True,
                    "Sender": self.identifier.identifier,
                    "Chat": self.identifier.identifier,
                },
            },
            "Message": {
                "extendedTextMessage": {
                    "text": "reply from whatsapp",
                    "contextInfo": {
                        "stanzaId": "wa-anchor-1",
                        "participant": self.identifier.identifier,
                    },
                }
            },
        }

        async_to_sync(self.client._handle_message_event)(event)

        self.ur.xmpp.client.send_from_external.assert_awaited_once()
        reply_target = self.ur.xmpp.client.send_from_external.await_args.kwargs.get(
            "reply_target"
        )
        self.assertIsNotNone(reply_target)
        self.assertEqual(anchor.id, reply_target.id)

    def test_inbound_message_backfills_whatsapp_bridge_ref_after_store(self):
        inbound_ts = self.base_ts + 120

        async def _fake_send_from_external(user, identifier, text, is_outgoing_message, **kwargs):
            source_ref = dict(kwargs.get("source_ref") or {})
            transport.record_bridge_mapping(
                user_id=user.id,
                person_id=identifier.person_id,
                service="whatsapp",
                xmpp_message_id="xmpp-wa-in-1",
                xmpp_ts=inbound_ts,
                upstream_message_id=str(source_ref.get("upstream_message_id") or ""),
                upstream_author=str(source_ref.get("upstream_author") or ""),
                upstream_ts=int(source_ref.get("upstream_ts") or 0),
                text_preview=str(text or ""),
            )
            return []

        self.ur.xmpp.client.send_from_external = AsyncMock(side_effect=_fake_send_from_external)

        event = {
            "Info": {
                "ID": "wa-in-1",
                "Timestamp": int(inbound_ts / 1000),
                "MessageSource": {
                    "IsFromMe": False,
                    "Sender": self.identifier.identifier,
                    "Chat": self.identifier.identifier,
                },
            },
            "Message": {
                "conversation": "wa inbound anchor",
            },
        }

        async_to_sync(self.client._handle_message_event)(event)

        created = (
            Message.objects.filter(
                user=self.user,
                session=self.session,
                source_message_id="wa-in-1",
            )
            .order_by("-ts")
            .first()
        )
        self.assertIsNotNone(created)
        refs = list((created.receipt_payload or {}).get("bridge_refs", {}).get("whatsapp") or [])
        self.assertEqual(1, len(refs))
        self.assertEqual("xmpp-wa-in-1", refs[0].get("xmpp_message_id"))
        self.assertEqual("wa-in-1", refs[0].get("upstream_message_id"))

    def test_outgoing_attachment_replay_skips_xmpp_relay_when_compose_url_duplicate_exists(
        self,
    ):
        image_ts = self.client._normalize_timestamp(int((self.base_ts + 240) / 1000))
        compose_url = self.client._blob_key_to_compose_url("blob-existing")
        Message.objects.create(
            user=self.user,
            session=self.session,
            ts=image_ts,
            text=compose_url,
            source_service="whatsapp",
            source_chat_id=self.identifier.identifier,
            sender_uuid=self.identifier.identifier,
            custom_author="USER",
        )
        self.ur.xmpp.client.send_from_external = AsyncMock(
            return_value=["https://files.example.test/u/demo.jpg"]
        )

        event = {
            "Info": {
                "ID": "wa-image-replay-1",
                "Timestamp": int(image_ts / 1000),
                "MessageSource": {
                    "IsFromMe": True,
                    "Sender": self.identifier.identifier,
                    "Chat": self.identifier.identifier,
                },
            },
            "Message": {
                "imageMessage": {
                    "mimetype": "image/jpeg",
                },
            },
        }

        with patch.object(
            self.client,
            "_download_event_media",
            new=AsyncMock(return_value=[{"blob_key": "blob-existing"}]),
        ), patch(
            "core.clients.transport.fetch_attachment",
            new=AsyncMock(
                return_value={
                    "filename": "demo.jpg",
                    "content_type": "image/jpeg",
                    "size": 4,
                    "content": b"jpeg",
                }
            ),
        ):
            async_to_sync(self.client._handle_message_event)(event)

        self.ur.xmpp.client.send_from_external.assert_not_awaited()
        self.assertEqual(
            1,
            Message.objects.filter(
                user=self.user,
                session=self.session,
                ts=image_ts,
                sender_uuid=self.identifier.identifier,
            ).count(),
        )


class RecalculateContactAvailabilityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("recalc-user", "recalc@example.com", "x")
        self.person = Person.objects.create(user=self.user, name="Recalc Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="15557654321@s.whatsapp.net",
        )
        self.session = ChatSession.objects.create(
            user=self.user, identifier=self.identifier
        )
        self.base_ts = now_ms()

        Message.objects.create(
            user=self.user,
            session=self.session,
            ts=self.base_ts,
            text="task",
            source_service="whatsapp",
            source_message_id="m-1",
            source_chat_id="120363402761690215@g.us",
            sender_uuid="15557654321@s.whatsapp.net",
            custom_author="OTHER",
            read_ts=self.base_ts + 20_000,
            receipt_payload={
                "reactions": [
                    {
                        "emoji": "🔥",
                        "actor": "15557654321@s.whatsapp.net",
                        "source_service": "whatsapp",
                        "removed": False,
                        "updated_at": self.base_ts + 10_000,
                    }
                ]
            },
        )

    @patch(
        "core.management.commands.recalculate_contact_availability.append_event_sync"
    )
    def test_recalculate_replays_message_read_and_reaction_events(self, mocked_append):
        call_command(
            "recalculate_contact_availability", "--days", "36500", "--limit", "500"
        )
        event_types = [
            call.kwargs["event_type"] for call in mocked_append.call_args_list
        ]
        self.assertEqual(
            ["message_created", "read_receipt", "presence_available"],
            event_types,
        )

    @patch(
        "core.management.commands.recalculate_contact_availability.append_event_sync"
    )
    def test_recalculate_no_reset_remains_idempotent_at_command_interface(
        self, mocked_append
    ):
        call_command(
            "recalculate_contact_availability",
            "--days",
            "36500",
            "--limit",
            "500",
            "--no-reset",
        )
        self.assertEqual(3, mocked_append.call_count)


class WhatsAppReplayDedupTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "wa-replay-user", "wa-replay@example.com", "x"
        )
        self.person = Person.objects.create(user=self.user, name="WA Replay")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="15551234567@s.whatsapp.net",
        )
        self.session = ChatSession.objects.create(
            user=self.user, identifier=self.identifier
        )
        self.loop = asyncio.new_event_loop()
        self.ur = _DummyUR(self.loop)
        self.client = WhatsAppClient(self.ur, self.loop, "whatsapp")
        self.ur.xmpp.client.send_from_external = AsyncMock(return_value=[])
        self.ur.xmpp.client.send_sent_carbon_copy = AsyncMock(return_value="")

    def tearDown(self):
        try:
            self.loop.close()
        except Exception:
            pass

    def test_handle_message_event_skips_replayed_outbound_source_message_id(self):
        replay_ts = now_ms() + 1000
        Message.objects.create(
            user=self.user,
            session=self.session,
            ts=replay_ts,
            text=".bp set ai",
            custom_author="USER",
            delivered_ts=replay_ts,
            source_service="whatsapp",
            source_message_id="wa-replay-1",
            source_chat_id="15551234567@s.whatsapp.net",
            sender_uuid="19998887777@s.whatsapp.net",
        )

        event = {
            "Info": {
                "ID": "wa-replay-1",
                "Timestamp": int(replay_ts / 1000),
                "MessageSource": {
                    "IsFromMe": True,
                    "Sender": "19998887777@s.whatsapp.net",
                    "Chat": "15551234567@s.whatsapp.net",
                },
            },
            "Message": {
                "conversation": ".bp set ai",
            },
        }

        before_count = Message.objects.filter(
            user=self.user, session=self.session
        ).count()

        async_to_sync(self.client._handle_message_event)(event)

        after_count = Message.objects.filter(
            user=self.user, session=self.session
        ).count()
        self.assertEqual(before_count, after_count)
        self.assertEqual(0, self.ur.xmpp.client.send_from_external.call_count)
        self.assertEqual(0, self.ur.message_received.call_count)

    def test_handle_message_event_skips_empty_text_without_media(self):
        event = {
            "Info": {
                "ID": "wa-empty-1",
                "Timestamp": int(now_ms() / 1000),
                "MessageSource": {
                    "IsFromMe": False,
                    "Sender": "15551234567@s.whatsapp.net",
                    "Chat": "15551234567@s.whatsapp.net",
                },
            },
            "Message": {},
        }

        async_to_sync(self.client._handle_message_event)(event)

        self.assertFalse(
            Message.objects.filter(
                user=self.user,
                session=self.session,
                source_service="whatsapp",
                source_message_id="wa-empty-1",
            ).exists()
        )
        self.assertEqual(0, self.ur.xmpp.client.send_from_external.call_count)
        self.assertEqual(0, self.ur.message_received.call_count)
