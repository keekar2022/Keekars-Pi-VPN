# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com
#
# app/telemetry.py is imported directly here (not via app.main): it must
# stay free of the SSO settings that app.config demands at import time, so
# the agent can run on a device that has never been given SSO credentials.

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from app import __version__, metrics, telemetry


def _settings(**overrides):
    base = {
        "mqtt_host": "192.168.2.201",
        "mqtt_username": "test-device",
        "mqtt_password": "test-password",
        "device_id": "test-pi",
    }
    base.update(overrides)
    return telemetry.TelemetrySettings(**base)


class CpuTempTests(unittest.TestCase):
    def _zones(self, tmp, zones):
        for name, (zone_type, temp) in zones.items():
            zone = tmp / name
            zone.mkdir()
            (zone / "type").write_text(zone_type)
            (zone / "temp").write_text(temp)

    def test_prefers_the_cpu_zone_not_zone0(self):
        # The Walnut Pi's zone0 is the GPU; picking by index reports the
        # wrong die temperature, which is the bug this ordering prevents.
        with mock.patch.object(metrics, "_THERMAL_ROOT", Path(self.tmp)):
            self._zones(
                Path(self.tmp),
                {
                    "thermal_zone0": ("gpu-thermal", "62351"),
                    "thermal_zone2": ("cpu-thermal", "63809"),
                },
            )
            self.assertEqual(metrics.cpu_temp_c(), 63.809)

    def test_returns_none_when_no_thermal_zones_exist(self):
        with mock.patch.object(metrics, "_THERMAL_ROOT", Path(self.tmp)):
            self.assertIsNone(metrics.cpu_temp_c())

    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)


class NetRatesTests(unittest.TestCase):
    def test_rate_is_never_negative_after_a_counter_reset(self):
        counters = {"wlan0": mock.Mock(bytes_sent=1000, bytes_recv=2000)}
        with mock.patch("psutil.net_io_counters", return_value=counters):
            rates = metrics.NetRates()
        # Interface recreated: counters restart from zero.
        reset = {"wlan0": mock.Mock(bytes_sent=10, bytes_recv=20)}
        with mock.patch("psutil.net_io_counters", return_value=reset):
            sample = rates.sample()
        self.assertEqual(sample["wlan0"]["bytes_sent_per_sec"], 0)
        self.assertEqual(sample["wlan0"]["bytes_recv_per_sec"], 0)
        self.assertEqual(sample["wlan0"]["bytes_sent"], 10)


class InterfaceSelectionTests(unittest.TestCase):
    available = ["lo", "wlan0", "Syd-Home", "docker0", "br-882c52a8ca63", "hassio"]

    def test_default_drops_loopback_and_container_bridges(self):
        self.assertEqual(
            telemetry._select_interfaces(_settings(), self.available),
            ["wlan0", "Syd-Home"],
        )

    def test_explicit_list_ignores_interfaces_that_are_absent(self):
        settings = _settings(interfaces="wlan0, Bpl-Home ,Syd-Home")
        self.assertEqual(
            telemetry._select_interfaces(settings, self.available),
            ["wlan0", "Syd-Home"],
        )

    def test_slug_makes_interface_names_safe_for_object_ids(self):
        self.assertEqual(telemetry._slug("Syd-Home"), "syd_home")


class DiscoveryPayloadTests(unittest.TestCase):
    def setUp(self):
        self.payload = telemetry._discovery_payload(_settings(), ["wlan0", "Syd-Home"])

    def test_discovery_uses_current_release(self):
        self.assertIn(f"pi-config-ui {__version__}", self.payload["device"]["sw_version"])
        self.assertEqual(self.payload["origin"]["sw_version"], __version__)

    def test_every_component_has_a_unique_id_and_availability_topic(self):
        ids = [c["unique_id"] for c in self.payload["components"].values()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(i.startswith("test-pi_") for i in ids))
        self.assertTrue(
            all(c["availability"][0]["topic"] == "pi-telemetry/test-pi/availability"
                for c in self.payload["components"].values())
        )

    def test_inherited_discovery_options_do_not_conflict_with_component_availability(self):
        for component in self.payload["components"].values():
            inherited = self.payload | component
            self.assertFalse("availability" in inherited and "availability_topic" in inherited)

    def test_byte_counters_are_total_increasing_so_reboots_dont_spike(self):
        self.assertEqual(
            self.payload["components"]["syd_home_bytes_sent"]["state_class"], "total_increasing"
        )

    def test_timestamp_sensor_carries_no_state_class(self):
        self.assertNotIn("state_class", self.payload["components"]["last_boot"])

    def test_is_json_serialisable(self):
        json.loads(json.dumps(self.payload))

    def test_all_entities_expire_after_two_missed_ten_minute_reports_plus_grace(self):
        self.assertEqual(_settings().interval_s, 600)
        self.assertTrue(all(c["expire_after"] == 1500 for c in self.payload["components"].values()))
        self.assertIn("tailscale_peer_reachable", self.payload["components"])
        self.assertEqual(self.payload["components"]["wireguard_remote_reachable"]["platform"], "binary_sensor")

    def test_every_component_template_maps_to_a_collected_key(self):
        with mock.patch.object(telemetry, "load_state", return_value={}), mock.patch.object(
            telemetry, "cpu_temp_c", return_value=48.0
        ), mock.patch.object(telemetry, "uptime_seconds", return_value=123.0), mock.patch.object(
            telemetry, "boot_time_utc", return_value=datetime.now(timezone.utc)
        ), mock.patch(
            "psutil.net_io_counters",
            return_value={
                "wlan0": mock.Mock(bytes_sent=1, bytes_recv=2),
                "Syd-Home": mock.Mock(bytes_sent=3, bytes_recv=4),
            },
        ):
            collected = telemetry.collect(["wlan0", "Syd-Home"], metrics.NetRates())
        self.assertEqual(set(self.payload["components"]), set(collected))


class CollectTests(unittest.TestCase):
    def test_unsynced_clock_reports_null_boot_time_rather_than_a_wrong_one(self):
        with mock.patch.object(telemetry, "boot_time_utc", return_value=None), mock.patch.object(
            telemetry, "load_state", return_value={}
        ), mock.patch.object(telemetry, "cpu_temp_c", return_value=None), mock.patch.object(
            telemetry, "uptime_seconds", return_value=60.0
        ), mock.patch("psutil.net_io_counters", return_value={}):
            payload = telemetry.collect([], metrics.NetRates())
        self.assertIsNone(payload["last_boot"])
        self.assertIsNone(payload["cpu_temp_c"])
        self.assertEqual(payload["uptime_seconds"], 60)

    def test_configured_but_missing_interface_publishes_null_not_a_crash(self):
        with mock.patch.object(telemetry, "load_state", return_value={}), mock.patch.object(
            telemetry, "cpu_temp_c", return_value=48.0
        ), mock.patch.object(telemetry, "uptime_seconds", return_value=1.0), mock.patch.object(
            telemetry, "boot_time_utc", return_value=None
        ), mock.patch("psutil.net_io_counters", return_value={}):
            payload = telemetry.collect(["wlan0"], metrics.NetRates())
        self.assertIsNone(payload["wlan0_bytes_sent"])
        self.assertIsNone(payload["wlan0_sent_rate"])


class StateFileTests(unittest.TestCase):
    def test_unreadable_state_file_degrades_to_empty_not_an_exception(self):
        with mock.patch.object(metrics.STATE_PATH.__class__, "exists", return_value=True), mock.patch.object(
            metrics.STATE_PATH.__class__, "read_text", side_effect=OSError("boom")
        ):
            self.assertEqual(metrics.load_state(), {})


class VpnSnapshotTests(unittest.TestCase):
    def test_scheduled_report_waits_for_a_new_collector_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            path.write_text(json.dumps({"sampled_at": 1000, "vpn_checked_at": "old",
                                        "tailscale_remote_reachable": True}))
            def refresh(_seconds):
                path.write_text(json.dumps({"sampled_at": 1001, "vpn_checked_at": "new",
                                            "tailscale_remote_reachable": False}))
            with mock.patch.object(telemetry.time, "sleep", side_effect=refresh):
                result = telemetry.vpn_snapshot(path, now=1001, after="old")
        self.assertEqual(result["vpn_checked_at"], "new")
        self.assertFalse(result["tailscale_remote_reachable"])

    def test_collector_that_does_not_refresh_is_unavailable_not_republished_as_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            path.write_text(json.dumps({"sampled_at": 1000, "vpn_checked_at": "old",
                                        "tailscale_remote_reachable": True}))
            with mock.patch.object(telemetry.time, "monotonic", side_effect=[0, 30]):
                result = telemetry.vpn_snapshot(path, now=1001, after="old")
        self.assertFalse(result["vpn_collector_fresh"])
        self.assertIsNone(result["tailscale_remote_reachable"])

    def test_fresh_snapshot_exports_health_and_hides_internal_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            path.write_text(json.dumps({"sampled_at": 1000, "tailscale_state": "Running",
                                        "tailscale_peer_reachable": False, "internal": "not exported"}))
            result = telemetry.vpn_snapshot(path, now=1100)
        self.assertEqual(result["tailscale_state"], "Running")
        self.assertFalse(result["tailscale_peer_reachable"])
        self.assertTrue(result["vpn_collector_fresh"])
        self.assertNotIn("internal", result)

    def test_missing_stale_future_or_malformed_snapshots_never_report_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            for value in (None, "not json", "[]",
                          '{"sampled_at":1,"tailscale_peer_reachable":true}',
                          '{"sampled_at":3000,"tailscale_peer_reachable":true}'):
                with self.subTest(value=value):
                    if value is not None:
                        path.write_text(value)
                    result = telemetry.vpn_snapshot(path, now=2000)
                    self.assertFalse(result["vpn_collector_fresh"])
                    self.assertIsNone(result["tailscale_peer_reachable"])

    def test_availability_uses_state_for_nulls_and_lwt_for_agent_status(self):
        payload = telemetry._discovery_payload(_settings(), [])
        sensor = payload["components"]["tailscale_peer_reachable"]
        self.assertEqual(sensor["availability_mode"], "all")
        self.assertEqual(sensor["availability"][0]["topic"], "pi-telemetry/test-pi/availability")
        self.assertEqual(sensor["availability"][1]["topic"], "pi-telemetry/test-pi/state")
        self.assertIn("tailscale_peer_reachable", sensor["availability"][1]["value_template"])
        self.assertNotIn("availability_template", sensor)
        self.assertNotIn("availability_topic", sensor)


class PublishPolicyTests(unittest.TestCase):
    def test_scheduled_publish_requests_a_new_snapshot_but_connect_publishes_immediately(self):
        client = mock.Mock()
        client.is_connected.return_value = True
        client.loop_start.side_effect = lambda: client.on_connect(client, None, None, 0)
        stop = mock.Mock()
        stop.wait.side_effect = [False, True]
        def collect(_interfaces, _rates, *, vpn_after=None):
            return {"vpn_checked_at": "new" if vpn_after == "old" else "old"}
        with mock.patch.object(telemetry, "TelemetrySettings", return_value=_settings()), mock.patch.object(
            telemetry.mqtt, "Client", return_value=client
        ), mock.patch.object(telemetry, "collect", side_effect=collect), mock.patch.object(
            telemetry.threading, "Event", return_value=stop
        ), mock.patch.object(telemetry.signal, "signal"), mock.patch.object(telemetry.time, "sleep"):
            self.assertEqual(telemetry.main(), 0)
        readings = [json.loads(c.args[1]) for c in client.publish.call_args_list
                    if c.args[0].endswith("/state") and c.args[1]]
        self.assertEqual(readings, [{"vpn_checked_at": "old"}, {"vpn_checked_at": "new"}])

    def test_periodic_state_is_not_retained_and_keepalive_is_independent_of_cadence(self):
        settings = _settings()
        published = []
        client = mock.Mock()
        client.is_connected.return_value = True
        client.publish.side_effect = lambda *a, **kw: published.append((a, kw))
        stop = mock.Mock()
        stop.wait.side_effect = [False, True]
        with mock.patch.object(telemetry, "TelemetrySettings", return_value=settings), mock.patch.object(
            telemetry, "_build_client", return_value=client
        ), mock.patch.object(telemetry, "collect", return_value={"telemetry_checked_at": "now"}), mock.patch.object(
            telemetry.threading, "Event", return_value=stop
        ), mock.patch.object(telemetry.signal, "signal"), mock.patch.object(telemetry.time, "sleep"):
            self.assertEqual(telemetry.main(), 0)
        states = [(a, kw) for a, kw in published if a[0].endswith("/state")]
        self.assertEqual(len(states), 1)
        self.assertFalse(states[0][1]["retain"])
        self.assertEqual(stop.wait.call_args.args, (600,))
        self.assertEqual(client.connect_async.call_args.kwargs["keepalive"], 60)

    def test_connect_clears_legacy_retained_state_before_publishing_new_sample(self):
        client = mock.Mock()
        with mock.patch.object(telemetry.mqtt, "Client", return_value=client):
            telemetry._build_client(_settings(), [], lambda c: c.publish("sample", "fresh"))
        client.on_connect(client, None, None, 0)
        calls = client.publish.call_args_list
        cleared = next(i for i, c in enumerate(calls) if c.args[0].endswith("/state"))
        fresh = next(i for i, c in enumerate(calls) if c.args[0] == "sample")
        self.assertLess(cleared, fresh)
        self.assertEqual(calls[cleared].args[1], b"")
        self.assertTrue(calls[cleared].kwargs["retain"])


if __name__ == "__main__":
    unittest.main()
