import os
import tempfile
from unittest.mock import patch

from django.test import TestCase

from core.clients import transport


class WhatsAppUnlinkTests(TestCase):
    def test_whatsapp_wipe_uses_default_session_db_path_and_sidecars(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "gia_whatsapp_neonize_v2.db")
            for suffix in ("", "-shm", "-wal", "-journal"):
                with open(f"{db_path}{suffix}", "w", encoding="utf-8") as handle:
                    handle.write("state")

            with patch.object(
                transport.settings,
                "WHATSAPP_DATABASE_URL",
                "",
                create=True,
            ), patch.object(
                transport.settings,
                "WHATSAPP_DB_DIR",
                tmpdir,
                create=True,
            ), patch.object(
                transport.settings,
                "WHATSAPP_CLIENT_NAME",
                "gia_whatsapp",
                create=True,
            ):
                result = transport._wipe_whatsapp_local_state()

            self.assertTrue(result)
            for suffix in ("", "-shm", "-wal", "-journal"):
                self.assertFalse(os.path.exists(f"{db_path}{suffix}"))

    @patch("core.clients.transport._wipe_whatsapp_local_state")
    def test_whatsapp_unlink_clears_runtime_state_after_local_wipe(self, mock_wipe):
        mock_wipe.return_value = True
        transport.update_runtime_state(
            "whatsapp",
            accounts=["gia_whatsapp"],
            contacts=[{"identifier": "447490296227"}],
            connected=True,
            pair_status="connected",
            pair_qr="abc",
            history_anchors={"foo": {"bar": 1}},
            groups=[{"identifier": "group-1"}],
            warning="old warning",
            last_event="connected",
            last_error="old error",
        )

        result = transport.unlink_account("whatsapp", "gia_whatsapp")

        self.assertTrue(result)
        state = transport.get_runtime_state("whatsapp")
        self.assertEqual([], state.get("accounts"))
        self.assertEqual([], state.get("contacts"))
        self.assertFalse(bool(state.get("connected")))
        self.assertEqual("", state.get("pair_status"))
        self.assertEqual("", state.get("pair_qr"))
        self.assertEqual({}, state.get("history_anchors"))
        self.assertEqual([], state.get("groups"))
        self.assertEqual(
            "Account unlinked. Add account to link again.",
            state.get("warning"),
        )
        self.assertEqual("account_unlinked", state.get("last_event"))
        self.assertEqual("", state.get("last_error"))
        mock_wipe.assert_called_once()

    @patch("core.clients.transport._wipe_whatsapp_local_state")
    def test_whatsapp_unlink_returns_false_when_local_state_persists(self, mock_wipe):
        mock_wipe.return_value = False
        transport.update_runtime_state(
            "whatsapp",
            accounts=["gia_whatsapp"],
            contacts=[],
            connected=True,
        )

        result = transport.unlink_account("whatsapp", "gia_whatsapp")

        self.assertFalse(result)

    def test_whatsapp_connected_state_suppresses_stale_unlinked_warning(self):
        transport.update_runtime_state(
            "whatsapp",
            accounts=["gia_whatsapp"],
            connected=True,
            pair_status="connected",
            warning="Account unlinked. Add account to link again.",
        )

        self.assertEqual("", transport.get_service_warning("whatsapp"))

    def test_whatsapp_request_pairing_rejects_when_account_already_present(self):
        transport.update_runtime_state(
            "whatsapp",
            accounts=["gia_whatsapp"],
            connected=False,
            pair_status="pending",
            pair_qr="stale",
            warning="old warning",
        )

        transport.request_pairing("whatsapp", "Main")

        state = transport.get_runtime_state("whatsapp")
        self.assertEqual(
            "Account already linked. Unlink the current device to relink.",
            state.get("warning"),
        )
        self.assertEqual("", state.get("pair_qr"))
        self.assertEqual(
            "pair_request_rejected_already_linked",
            state.get("last_event"),
        )

    def test_whatsapp_request_pairing_resets_stale_qr_timestamps(self):
        transport.update_runtime_state(
            "whatsapp",
            accounts=[],
            connected=False,
            pair_status="qr_ready",
            pair_qr="stale-qr",
            qr_received_at=123,
            qr_probe_result="event",
        )

        transport.request_pairing("whatsapp", "Main")

        state = transport.get_runtime_state("whatsapp")
        self.assertEqual("pending", state.get("pair_status"))
        self.assertEqual("", state.get("pair_qr"))
        self.assertEqual(0, int(state.get("qr_received_at") or 0))
        self.assertEqual("", str(state.get("qr_probe_result") or ""))
