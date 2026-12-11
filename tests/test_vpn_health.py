# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


class VpnHealthTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("vpn_health", DEPLOY / "pi_vpn_health.py")
        self.health = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(DEPLOY), *sys.path]):
            spec.loader.exec_module(self.health)
        self.config = {
            "prefixes": ["192.168.2.0/24", "192.168.3.0/24"],
            "peer": "100.100.19.107",
            "backup": "Syd-Home",
        }
        self.routing = {"checked_at": 9995, "path": "tailscale0", "peer_healthy": True,
                        "peer": "100.100.19.107", "prefixes": self.config["prefixes"]}
        self.commands = []

    def run_command(self, args, **kwargs):
        self.commands.append(args)
        output = json.dumps({"BackendState": "Running"}) if args[1:3] == ["status", "--json"] else ""
        if args[:3] == ["wg", "show", "interfaces"]:
            output = "Syd-Home Bpl-Home\n"
        return subprocess.CompletedProcess(args, 0, output, "")

    def collect(self, **kwargs):
        with patch.object(self.health.subprocess, "run", side_effect=self.run_command):
            return self.health.collect(self.config, self.routing, "192.168.2.1",
                                       kwargs.pop("previous", {}), now=10000, **kwargs)

    def test_independent_probes_report_both_paths_without_route_mutations(self):
        result = self.collect()
        self.assertEqual(result["tailscale_state"], "Running")
        self.assertTrue(result["tailscale_peer_reachable"])
        self.assertTrue(result["vpn_monitor_fresh"])
        self.assertEqual(result["vpn_active_path"], "tailscale0")
        self.assertTrue(result["wireguard_up"])
        self.assertTrue(result["tailscale_remote_reachable"])
        self.assertTrue(result["wireguard_remote_reachable"])
        self.assertIn(["tailscale", "ping", "--icmp", "--c=1", "--timeout=3s", "192.168.2.1"], self.commands)
        self.assertIn(["ping", "-n", "-c", "1", "-W", "3", "-m", "524288", "-I", "Syd-Home", "192.168.2.1"], self.commands)
        self.assertTrue(all(c[0] in ("tailscale", "wg", "ping") for c in self.commands))
        self.assertEqual(result["vpn_checked_at"], "1970-01-01T02:46:40+00:00")
        self.assertEqual(result["vpn_last_success"], result["vpn_checked_at"])

    def test_stale_monitor_does_not_report_old_primary_path_as_healthy(self):
        self.routing["checked_at"] = 9900
        result = self.collect()
        self.assertFalse(result["vpn_monitor_fresh"])
        self.assertIsNone(result["vpn_active_path"])
        self.assertIsNone(result["tailscale_peer_reachable"])

    def test_different_peer_or_prefixes_invalidates_routing_snapshot(self):
        for field, value in (("peer", "100.64.0.2"), ("prefixes", ["192.168.3.0/24"])):
            with self.subTest(field=field):
                original = self.routing[field]
                self.routing[field] = value
                self.assertFalse(self.collect()["vpn_monitor_fresh"])
                self.routing[field] = original

    def test_unreachable_and_failed_tools_are_not_confused(self):
        for failure, expected in ((1, False), (2, None)):
            with self.subTest(code=failure):
                def run(args, **kwargs):
                    if args[0] == "ping":
                        return subprocess.CompletedProcess(args, failure, "", "diagnostic")
                    return self.run_command(args, **kwargs)
                with patch.object(self.health.subprocess, "run", side_effect=run):
                    result = self.health.collect(self.config, self.routing, "192.168.2.1", {}, now=10000)
                self.assertIs(result["wireguard_remote_reachable"], expected)

    def test_unconfigured_target_is_unknown_not_healthy(self):
        with patch.object(self.health.subprocess, "run", side_effect=self.run_command):
            result = self.health.collect(self.config, self.routing, "", {}, now=10000)
        self.assertIsNone(result["tailscale_remote_reachable"])
        self.assertIsNone(result["wireguard_remote_reachable"])
        self.assertFalse(any(c[0] == "ping" for c in self.commands))

    def test_target_must_be_inside_explicit_remote_prefixes(self):
        for target in ("192.168.1.1", "8.8.8.8", "::1", "192.168.2.1;reboot"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.health.collect(self.config, self.routing, target, {}, now=10000)
        self.assertEqual(self.commands, [])

    def test_tool_timeout_is_unknown_and_preserves_last_success(self):
        with patch.object(self.health.subprocess, "run", side_effect=subprocess.TimeoutExpired("probe", 5)):
            result = self.health.collect(self.config, self.routing, "192.168.2.1",
                                         {"vpn_last_success": "1970-01-01T00:00:01+00:00"}, now=10000)
        self.assertIsNone(result["tailscale_remote_reachable"])
        self.assertIsNone(result["wireguard_remote_reachable"])
        self.assertEqual(result["vpn_last_success"], "1970-01-01T00:00:01+00:00")

    def test_change_timestamp_survives_unchanged_samples_and_changes_on_failover(self):
        first = self.collect()
        first["vpn_last_change"] = "1970-01-01T00:00:01+00:00"
        unchanged = self.collect(previous=first)
        self.assertEqual(unchanged["vpn_last_change"], "1970-01-01T00:00:01+00:00")
        self.routing["path"] = "Syd-Home"
        changed = self.collect(previous=unchanged)
        self.assertEqual(changed["vpn_last_change"], changed["vpn_checked_at"])

    def test_atomic_snapshot_is_readable_without_exposing_other_runtime_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            self.health.write_snapshot(path, self.collect())
            self.assertTrue(json.loads(path.read_text())["tailscale_peer_reachable"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertFalse(path.with_suffix(".tmp").exists())

    def test_configuring_target_validates_before_replacing_existing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "vpn-health.json"
            routing = Path(tmp) / "routing.json"
            config.write_text('{"target":"192.168.3.1"}')
            routing.write_text(json.dumps(self.config))
            with patch.object(self.health, "run", side_effect=AssertionError("Configuration must not probe")), patch.object(self.health, "CONFIG", config), patch.object(
                self.health, "ROUTING_CONFIG", routing
            ), patch.object(sys, "argv", ["health", "--target", "192.168.1.1"]):
                self.assertEqual(self.health.main(), 1)
            self.assertEqual(json.loads(config.read_text())["target"], "192.168.3.1")
            with patch.object(self.health, "run", side_effect=AssertionError("Configuration must not probe")), patch.object(self.health, "CONFIG", config), patch.object(
                self.health, "ROUTING_CONFIG", routing
            ), patch.object(sys, "argv", ["health", "--target", "192.168.2.1"]):
                self.assertEqual(self.health.main(), 0)
            self.assertEqual(json.loads(config.read_text())["target"], "192.168.2.1")
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)


class TelemetryDeploymentTests(unittest.TestCase):
    def test_deploy_enforces_ten_minutes_without_changing_credentials(self):
        source = (DEPLOY / "deploy.sh").read_text()
        function = re.search(r"^configure_telemetry\(\) \{.*?^\}", source, re.M | re.S).group()
        for interval in ("", "TELEMETRY_INTERVAL_S=60\n", "TELEMETRY_INTERVAL_S=300\n",
                         "TELEMETRY_INTERVAL_S=900\n", 'TELEMETRY_INTERVAL_S="300"\n'):
            with self.subTest(interval=interval), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = root / "telemetry.env"
                credentials = "TELEMETRY_MQTT_USERNAME=test\nTELEMETRY_MQTT_PASSWORD=not-a-secret\n"
                config.write_text(credentials + interval)
                script = function.replace("/etc/pi-config-ui", tmp)
                result = subprocess.run(
                    ["bash", "-c", 'set -eu\nlog() { :; }\nremote() { bash -s; }\n'
                     + script + "\nconfigure_telemetry"],
                    env={"PATH": os.environ["PATH"], "VPN_HEALTH_TARGET": ""},
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                content = config.read_text()
                self.assertIn(credentials, content)
                self.assertEqual(re.findall(r"^TELEMETRY_INTERVAL_S=.*$", content, re.M),
                                 ["TELEMETRY_INTERVAL_S=600"])
