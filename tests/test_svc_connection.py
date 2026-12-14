"""Settings → Test connection speed reports a manual test and can clear a learned limit."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resources/lib"))

from silo import bandwidth_probe as probe
from silo import svc_connection

CAPABILITIES = {"features": ["connection_speed_v1"],
                "bandwidth_probe_url": "/api/v2/playback/bandwidth-probe?media_path=true"}


class Client:
    server_url = "https://silo.invalid"
    user_agent = "FoundersTheater"

    def __init__(self, capabilities=CAPABILITIES, connection=None):
        self.calls = []
        self.capabilities, self.connection = capabilities, connection or {"learned_limit": None}

    def headers(self):
        return {"Authorization": "Bearer token"}

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/playback/capabilities":
            return self.capabilities
        if path == probe.CONNECTION_PATH and method == "GET":
            return self.connection
        return None


class SpeedTestTests(unittest.TestCase):
    def setUp(self):
        self.progress = MagicMock()
        self.progress.iscanceled.return_value = False
        modules = patch.dict(sys.modules, {"xbmcgui": SimpleNamespace(DialogProgress=lambda: self.progress)})
        modules.start()
        self.addCleanup(modules.stop)

    def run_test(self, client, outcome, yes=False):
        application = SimpleNamespace(client=client, dialog=MagicMock())
        application.dialog.yesno.return_value = yes
        with patch.object(svc_connection.probe, "BandwidthProbe") as meter:
            meter.return_value.measure.return_value = outcome
            svc_connection.test_connection_speed(application)
        return application.dialog, meter

    def measured(self, kbps=48000, lower_bound=False):
        return probe.ProbeOutcome(probe.MEASURED, probe.SpeedTestResult(kbps, lower_bound, 60000000, 10000),
                                  None, None, None)

    def test_a_measurement_is_reported_as_manual_and_shown(self):
        client = Client()
        dialog, meter = self.run_test(client, self.measured())
        mode, _target, _open, url = meter.return_value.measure.call_args.args[:4]
        self.assertEqual(mode, probe.ACCURATE)
        self.assertIn("size=1000000000", url)
        posted = [body for method, path, body in client.calls if path == probe.RESULTS_PATH]
        self.assertEqual(posted[0]["manual"], True)
        self.assertEqual(posted[0]["transport"], "other")
        dialog.ok.assert_called_with("Test connection speed", "Your connection to Silo: 48 Mbps.")

    def test_a_learned_limit_can_be_cleared(self):
        client = Client(connection={"learned_limit": {"kbps": 12000, "expires_at": "2026-10-28T00:00:00Z"}})
        dialog, _meter = self.run_test(client, self.measured(), yes=True)
        self.assertIn("limited quality to 12 Mbps", dialog.yesno.call_args.args[1])
        self.assertIn(("DELETE", probe.LEARNED_LIMIT_PATH, None), client.calls)

    def test_no_speed_test_or_a_busy_server_is_explained(self):
        dialog, meter = self.run_test(Client(capabilities={"features": []}), self.measured())
        meter.return_value.measure.assert_not_called()
        dialog.ok.assert_called_with("Test connection speed", "This Silo server does not offer a speed test.")
        busy = probe.ProbeOutcome(probe.RATE_LIMITED, None, 45, 429, None)
        dialog, _meter = self.run_test(Client(), busy)
        dialog.ok.assert_called_with("Test connection speed", "Silo is busy. Try again in 45 seconds.")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock(server_url="https://silo.invalid")
        self.client.background_client.return_value = self.client
        self.client.scope_current.return_value = True
        self.caps = dict(CAPABILITIES, installation_id="install", allowed=True, bandwidth_probe_target_kbps=40000,
                         features=["connection_speed_v1", "connection_recovery_v1", "buffering_quality_v1"])
        self.client.playback_capability.return_value = self.caps
        self.data = {"connection": "remote"}
        self.client.request.return_value = self.data
        self.now, self.mono = 1000, 100
        self.busy, self.metered = False, False
        self.recovery = svc_connection.ConnectionRecovery(self.client, lambda: self.busy, lambda: self.metered,
                                                          lambda: self.now, lambda: self.mono)
        self.recovery._schedule = MagicMock()
        self.result = probe.ProbeOutcome(probe.MEASURED, probe.SpeedTestResult(50000, True, 6250000, 1000),
                                         None, None, None)

    def test_scheduled_retest_overrides_slow_reading_once_and_returns_receipt(self):
        self.data.update(learned_limit={"kbps": 8000}, retest_after="1970-01-01T00:18:20Z",
                         probe={"kbps": 7000, "measured_at": "1970-01-01T00:15:00Z"})
        self.recovery._read(0)
        self.recovery._schedule.assert_called_once_with(0, 100, self.recovery._read)
        self.now += 100
        self.recovery._read(0)
        _, delay, measure, target, due = self.recovery._schedule.call_args.args
        self.assertEqual(delay, 5)
        with patch.object(probe, "BandwidthProbe") as meter, patch.object(svc_connection, "_opener") as opener:
            opener.return_value.receipt = "route-proof"
            meter.return_value.measure.return_value = self.result
            measure(0, target, due)
            self.assertEqual(meter.return_value.measure.call_args.args[0], probe.QUICK)
        call = self.client.request.call_args.args
        self.assertEqual(call[:2], ("POST", probe.RESULTS_PATH))
        self.assertNotIn("manual", call[2])
        self.assertEqual(call[2]["connection_receipt"], "route-proof")
        self.recovery._schedule.reset_mock()
        self.recovery._read(0)
        self.recovery._schedule.assert_not_called()
        self.assertFalse(any(c.args[0] == "DELETE" for c in self.client.request.call_args_list))

    def test_automatic_off_or_escalated_limits_prevent_a_test(self):
        self.caps["bandwidth_probe_automatic"] = False
        self.recovery._read(0)
        self.caps["bandwidth_probe_automatic"] = True
        self.data["learned_limit"] = {"kbps": 5500}
        self.recovery._read(0)
        self.recovery._schedule.assert_not_called()

    def test_metered_connections_skip_measurements_and_estimates(self):
        self.metered = True
        self.recovery._read(0)
        self.client.request.assert_not_called()
        self.assertIsNone(self.recovery.playback_starting())

    def test_only_the_highest_current_reading_reaches_a_start_on_this_profile(self):
        self.caps["bandwidth_probe_max_age_seconds"] = 120
        self.data.update(probe={"kbps": 15000, "measured_at": "1970-01-01T00:15:00Z"},
                         playback_sample={"kbps": 30000, "measured_at": "1970-01-01T00:16:00Z"})
        self.recovery._read(0)
        self.assertEqual(self.recovery.playback_starting(), ("install", 30000))
        self.client.scope_current.return_value = False
        self.assertIsNone(self.recovery.playback_starting())
        self.client.scope_current.return_value = True
        self.now += 90
        self.assertIsNone(self.recovery.playback_starting())

    def test_start_cancels_the_sample_before_reporting_and_applies_quiet_period(self):
        self.recovery._read(0)
        _, _, measure, target, due = self.recovery._schedule.call_args.args

        def start_playing(*args, cancelled):
            self.recovery.playback_starting()
            self.assertTrue(cancelled())
            return self.result

        with patch.object(probe, "BandwidthProbe") as meter:
            meter.return_value.measure.side_effect = start_playing
            measure(0, target, due)
        self.client.request.assert_called_once_with("GET", probe.CONNECTION_PATH)
        self.recovery._read(1)
        self.assertEqual(self.recovery._schedule.call_args.args[1], 60)

    def test_an_active_player_defers_the_probe_and_retry_after_is_honored(self):
        self.recovery._read(0)
        _, _, measure, target, due = self.recovery._schedule.call_args.args
        with patch.object(probe, "BandwidthProbe") as meter:
            self.busy = True
            measure(0, target, due)
            meter.assert_not_called()
            self.busy = False
            meter.return_value.measure.return_value = probe.ProbeOutcome(probe.RATE_LIMITED, None, 45, 429, None)
            measure(0, target, due)
        self.recovery._schedule.reset_mock()
        self.recovery._read(0)
        self.recovery._schedule.assert_not_called()
        self.mono += 46
        self.recovery._read(0)
        self.recovery._schedule.assert_called_once()

    def test_a_rejected_report_never_becomes_a_playback_estimate(self):
        self.recovery._read(0)
        _, _, measure, target, due = self.recovery._schedule.call_args.args
        self.client.request.side_effect = svc_connection.ApiError(422, "refused")
        with patch.object(probe, "BandwidthProbe") as meter:
            meter.return_value.measure.return_value = self.result
            measure(0, target, due)
        self.assertIsNone(self.recovery.playback_starting())


if __name__ == "__main__":
    unittest.main()
