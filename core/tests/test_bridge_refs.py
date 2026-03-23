from __future__ import annotations

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from core.clients import transport
from core.messaging.history import resolve_bridge_ref, save_bridge_ref
from core.models import ChatSession, Message, Person, PersonIdentifier, User


class BridgeMappingCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_record_bridge_mapping_merges_complementary_partial_rows(self):
        transport.record_bridge_mapping(
            user_id=1,
            person_id=2,
            service="whatsapp",
            upstream_message_id="wa-upstream-1",
            upstream_author="447942352422",
            upstream_ts=1111,
            local_message_id="local-1",
        )
        transport.record_bridge_mapping(
            user_id=1,
            person_id=2,
            service="whatsapp",
            xmpp_message_id="xmpp-1",
            xmpp_ts=2222,
            local_message_id="local-1",
        )

        resolved = transport.resolve_bridge_from_upstream(
            user_id=1,
            person_id=2,
            service="whatsapp",
            upstream_message_id="wa-upstream-1",
        )

        self.assertIsNotNone(resolved)
        self.assertEqual("wa-upstream-1", resolved.get("upstream_message_id"))
        self.assertEqual("xmpp-1", resolved.get("xmpp_message_id"))
        self.assertEqual("local-1", resolved.get("local_message_id"))


class BridgeRefHistoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="bridge-ref-user",
            email="bridge-ref@example.com",
            password="x",
        )
        self.person = Person.objects.create(user=self.user, name="Bridge Ref Person")
        self.identifier = PersonIdentifier.objects.create(
            user=self.user,
            person=self.person,
            service="whatsapp",
            identifier="447942352422",
        )
        self.session = ChatSession.objects.create(
            user=self.user,
            identifier=self.identifier,
        )
        self.message = Message.objects.create(
            user=self.user,
            session=self.session,
            sender_uuid="USER",
            text="bridge smoke",
            ts=5000,
        )

    def test_save_bridge_ref_merges_complementary_partial_rows(self):
        async_to_sync(save_bridge_ref)(
            self.user,
            self.identifier,
            source_service="whatsapp",
            local_message_id=self.message.id,
            local_ts=self.message.ts,
            upstream_message_id="wa-upstream-1",
            upstream_author="447942352422",
            upstream_ts=5001,
        )
        async_to_sync(save_bridge_ref)(
            self.user,
            self.identifier,
            source_service="whatsapp",
            local_message_id=self.message.id,
            local_ts=self.message.ts,
            xmpp_message_id="xmpp-1",
        )

        self.message.refresh_from_db()
        refs = (self.message.receipt_payload or {}).get("bridge_refs", {}).get(
            "whatsapp", []
        )

        self.assertEqual(1, len(refs))
        self.assertEqual("wa-upstream-1", refs[0].get("upstream_message_id"))
        self.assertEqual("xmpp-1", refs[0].get("xmpp_message_id"))

    def test_resolve_bridge_ref_hydrates_existing_split_rows(self):
        self.message.receipt_payload = {
            "bridge_refs": {
                "whatsapp": [
                    {
                        "xmpp_message_id": "",
                        "upstream_message_id": "wa-upstream-1",
                        "upstream_author": "447942352422",
                        "upstream_ts": 5001,
                        "updated_at": 5001,
                    },
                    {
                        "xmpp_message_id": "xmpp-1",
                        "upstream_message_id": "",
                        "upstream_author": "",
                        "upstream_ts": 0,
                        "updated_at": 5002,
                    },
                ]
            }
        }
        self.message.save(update_fields=["receipt_payload"])

        resolved = async_to_sync(resolve_bridge_ref)(
            self.user,
            self.identifier,
            source_service="whatsapp",
            upstream_message_id="wa-upstream-1",
        )

        self.assertIsNotNone(resolved)
        self.assertEqual(str(self.message.id), resolved.get("local_message_id"))
        self.assertEqual("wa-upstream-1", resolved.get("upstream_message_id"))
        self.assertEqual("xmpp-1", resolved.get("xmpp_message_id"))
