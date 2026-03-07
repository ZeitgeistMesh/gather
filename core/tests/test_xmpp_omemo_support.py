import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase, override_settings

from core.clients import transport
from core.clients.xmpp import ET, XMPPClient, XMPPComponent, _extract_sender_omemo_client_key
from core.models import User, UserXmppOmemoState


class _FakeComponent:
    def __init__(self, *args, **kwargs):
        self.plugins = []
        self.loop = None

    def register_plugin(self, name):
        self.plugins.append(str(name))

    def connect(self):
        return True


@override_settings(
    XMPP_JID="jews.zm.is",
    XMPP_SECRET="secret",
    XMPP_ADDRESS="127.0.0.1",
    XMPP_PORT=8888,
)
class XMPPOmemoSupportTests(SimpleTestCase):
    def test_registers_xep_0384_when_omemo_plugin_available(self):
        loop = asyncio.new_event_loop()
        try:
            with patch("core.clients.xmpp.XMPPComponent", _FakeComponent):
                with patch("core.clients.xmpp._omemo_plugin_available", return_value=True):
                    with patch("core.clients.xmpp._omemo_xep_0384_plugin_available", return_value=True):
                        with patch("core.clients.xmpp._load_omemo_plugin_module", return_value=True):
                            client = XMPPClient(SimpleNamespace(), loop, "xmpp")
            self.assertIn("xep_0384", list(getattr(client.client, "plugins", [])))
            self.assertTrue(bool(getattr(client, "_omemo_plugin_registered", False)))
        finally:
            loop.close()

    def test_skips_xep_0384_when_omemo_plugin_unavailable(self):
        loop = asyncio.new_event_loop()
        try:
            with patch("core.clients.xmpp.XMPPComponent", _FakeComponent):
                with patch("core.clients.xmpp._omemo_plugin_available", return_value=False):
                    with patch("core.clients.xmpp._omemo_xep_0384_plugin_available", return_value=False):
                        client = XMPPClient(SimpleNamespace(), loop, "xmpp")
            self.assertNotIn("xep_0384", list(getattr(client.client, "plugins", [])))
            self.assertFalse(bool(getattr(client, "_omemo_plugin_registered", False)))
        finally:
            loop.close()

    def test_skips_xep_0384_when_only_slixmpp_omemo_package_exists(self):
        loop = asyncio.new_event_loop()
        try:
            with patch("core.clients.xmpp.XMPPComponent", _FakeComponent):
                with patch("core.clients.xmpp._omemo_plugin_available", return_value=True):
                    with patch("core.clients.xmpp._omemo_xep_0384_plugin_available", return_value=False):
                        client = XMPPClient(SimpleNamespace(), loop, "xmpp")
            self.assertNotIn("xep_0384", list(getattr(client.client, "plugins", [])))
            self.assertFalse(bool(getattr(client, "_omemo_plugin_registered", False)))
        finally:
            loop.close()

    def test_bootstrap_logs_and_updates_runtime_state_with_fingerprint(self):
        class _BootstrapProbe:
            _derived_omemo_fingerprint = XMPPComponent._derived_omemo_fingerprint

        component = _BootstrapProbe()
        component.plugin = {}
        component.log = MagicMock()

        with patch.object(transport, "update_runtime_state") as update_state:
            async_to_sync(XMPPComponent._bootstrap_omemo_for_authentic_channel)(component)

        update_state.assert_called_once()
        _, kwargs = update_state.call_args
        self.assertEqual("jews.zm.is", kwargs.get("omemo_target_jid"))
        self.assertEqual(
            component._derived_omemo_fingerprint("jews.zm.is"),
            kwargs.get("omemo_fingerprint"),
        )
        self.assertFalse(bool(kwargs.get("omemo_enabled")))
        self.assertIn("omemo_status", kwargs)
        self.assertIn("omemo_status_reason", kwargs)
        self.assertTrue(component.log.info.called)

    def test_extract_sender_omemo_client_key_from_encrypted_stanza(self):
        stanza_xml = ET.fromstring(
            "<message>"
            "<encrypted xmlns='eu.siacs.conversations.axolotl'>"
            "<header sid='77'><key rid='88'>x</key></header>"
            "</encrypted>"
            "</message>"
        )
        parsed = _extract_sender_omemo_client_key(SimpleNamespace(xml=stanza_xml))
        self.assertEqual("detected", parsed.get("status"))
        self.assertEqual("sid:77,rid:88", parsed.get("client_key"))


class XMPPOmemoObservationPersistenceTests(TestCase):
    def test_records_latest_user_omemo_observation(self):
        user = User.objects.create_user("xmpp-omemo-user", "xmpp-omemo@example.com", "x")
        probe = SimpleNamespace(log=MagicMock())
        stanza_xml = ET.fromstring(
            "<message>"
            "<encrypted xmlns='eu.siacs.conversations.axolotl'>"
            "<header sid='321'><key rid='654'>x</key></header>"
            "</encrypted>"
            "</message>"
        )
        async_to_sync(XMPPComponent._record_sender_omemo_state)(
            probe,
            user,
            sender_jid="xmpp-omemo-user@zm.is/mobile",
            recipient_jid="jews.zm.is",
            message_stanza=SimpleNamespace(xml=stanza_xml),
        )
        row = UserXmppOmemoState.objects.get(user=user)
        self.assertEqual("detected", row.status)
        self.assertEqual("sid:321,rid:654", row.latest_client_key)
        self.assertEqual("jews.zm.is", row.last_target_jid)
