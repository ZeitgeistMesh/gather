import os
import tempfile
from unittest.mock import MagicMock
from unittest.mock import Mock, patch

from django.test import TestCase

from core.clients import transport


class SignalUnlinkFallbackTests(TestCase):
    def test_signal_wipe_uses_project_signal_cli_config_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            signal_root = os.path.join(tmpdir, "signal-cli-config")
            os.makedirs(signal_root, exist_ok=True)
            account_dir = os.path.join(signal_root, "account-data")
            os.makedirs(account_dir, exist_ok=True)
            keep_file = os.path.join(signal_root, "jsonrpc2.yml")
            with open(keep_file, "w", encoding="utf-8") as handle:
                handle.write("jsonrpc")
            data_file = os.path.join(account_dir, "state.db")
            with open(data_file, "w", encoding="utf-8") as handle:
                handle.write("state")

            with patch.object(transport.settings, "BASE_DIR", tmpdir):
                result = transport._wipe_signal_cli_local_state()

            self.assertTrue(result)
            self.assertTrue(os.path.exists(keep_file))
            self.assertFalse(os.path.exists(account_dir))

    @patch("requests.get")
    def test_signal_list_accounts_prefers_live_accounts_endpoint(self, mock_get):
        response = MagicMock()
        response.json.return_value = ["+447700900001"]
        response.raise_for_status.return_value = None
        mock_get.return_value = response

        result = transport.list_accounts("signal")

        self.assertEqual(["+447700900001"], result)

    @patch("requests.get")
    def test_signal_list_accounts_falls_back_to_runtime_state_on_probe_error(
        self,
        mock_get,
    ):
        transport.update_runtime_state("signal", accounts=["+447700900000"])
        mock_get.side_effect = RuntimeError("boom")

        result = transport.list_accounts("signal")

        self.assertEqual(["+447700900000"], result)

    @patch("core.clients.transport.probe_signal_accounts")
    @patch("requests.request")
    def test_signal_unlink_uses_current_rest_cleanup_when_available(
        self,
        mock_request,
        mock_probe_accounts,
    ):
        ok_response = Mock()
        ok_response.ok = True
        mock_request.return_value = ok_response
        mock_probe_accounts.return_value = []

        result = transport.unlink_account("signal", "+447700900000")

        self.assertTrue(result)
        mock_request.assert_called_once()
        self.assertEqual("DELETE", mock_request.call_args.args[0])
        self.assertIn("/v1/devices/%2B447700900000/local-data", mock_request.call_args.args[1])

    @patch("core.clients.transport.probe_signal_accounts")
    @patch("core.clients.transport._wipe_signal_cli_local_state")
    @patch("requests.request")
    def test_signal_unlink_falls_back_to_local_wipe(
        self,
        mock_request,
        mock_wipe,
        mock_probe_accounts,
    ):
        bad_response = Mock()
        bad_response.ok = False
        mock_request.return_value = bad_response
        mock_wipe.return_value = True
        mock_probe_accounts.return_value = []

        result = transport.unlink_account("signal", "+447700900000")

        self.assertTrue(result)
        self.assertEqual(4, mock_request.call_count)
        mock_wipe.assert_called_once()
        mock_probe_accounts.assert_called_once_with(
            refresh_runtime=True,
            fallback_to_runtime=True,
        )

    @patch("core.clients.transport.probe_signal_accounts")
    @patch("core.clients.transport._wipe_signal_cli_local_state")
    @patch("requests.request")
    def test_signal_unlink_returns_false_when_account_still_listed_after_wipe(
        self,
        mock_request,
        mock_wipe,
        mock_probe_accounts,
    ):
        bad_response = Mock()
        bad_response.ok = False
        mock_request.return_value = bad_response
        mock_wipe.return_value = True
        mock_probe_accounts.return_value = ["+447700900000"]

        result = transport.unlink_account("signal", "+447700900000")

        self.assertFalse(result)
        self.assertEqual(4, mock_request.call_count)
        mock_wipe.assert_called_once()
        mock_probe_accounts.assert_called_once_with(
            refresh_runtime=True,
            fallback_to_runtime=True,
        )

    @patch("core.clients.transport.get_signal_link_state")
    def test_signal_service_warning_uses_live_link_state_message(self, mock_link_state):
        mock_link_state.return_value = {
            "linked": False,
            "message": "Waiting for Signal to finish linking this runtime.",
        }

        result = transport.get_service_warning("signal")

        self.assertEqual("Waiting for Signal to finish linking this runtime.", result)
