# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[1] / "deploy/pi_remote_routing.py"


class RemoteRoutingTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("remote_routing", MODULE)
        self.routing = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.routing)
        self.config = {
            "prefixes": ["192.168.2.0/24", "192.168.3.0/24"],
            "peer": "100.100.19.107", "backup": "Syd-Home",
        }

    def test_only_explicit_nonlocal_private_ipv4_prefixes_are_accepted(self):
        self.assertEqual(self.routing.validate_config(self.config, ["192.168.1.0/24"]), self.config)
        for prefix in ("0.0.0.0/0", "192.168.1.0/24", "192.168.0.0/16",
                       "8.8.8.0/24", "::/0", "192.168.2.1/24"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                self.routing.validate_config(self.config | {"prefixes": [prefix]}, ["192.168.1.0/24"])
        for changes in ({"peer": "8.8.8.8"}, {"backup": "eth0; reboot"},
                        {"prefixes": []}, {"prefixes": ["192.168.2.0/24", "192.168.2.128/25"]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.routing.validate_config(self.config | changes, ["192.168.1.0/24"])

    def test_three_failures_and_three_recoveries_prevent_route_flapping(self):
        state = self.routing.HealthState()
        self.assertFalse(state.primary)
        for healthy in (True, True):
            self.assertFalse(state.update(healthy))
        self.assertTrue(state.update(True))
        self.assertTrue(state.update(False))
        self.assertTrue(state.update(False))
        self.assertTrue(state.update(True))
        for _ in range(3):
            state.update(False)
        self.assertFalse(state.primary)
        state.update(True)
        self.assertFalse(state.update(False))

    def test_primary_requires_selected_peer_approval_for_both_remote_routes(self):
        peer = {"Online": True, "TailscaleIPs": ["100.100.19.107"],
                "PrimaryRoutes": ["192.168.2.0/24", "192.168.3.0/24"]}
        status = {"BackendState": "Running", "Peer": {"key": peer}}
        self.assertTrue(self.routing.peer_eligible(self.config, status))
        self.assertFalse(self.routing.peer_eligible(self.config, status | {"BackendState": "Stopped"}))
        for changes in ({"Online": False}, {"PrimaryRoutes": ["192.168.2.0/24"]},
                        {"TailscaleIPs": ["100.100.19.108"]}):
            self.assertFalse(self.routing.peer_eligible(self.config, status | {"Peer": {"key": peer | changes}}))

    def test_route_updates_touch_only_owned_table_and_explicit_prefixes(self):
        calls = []
        with patch.object(self.routing, "command", side_effect=lambda argv, **kw: calls.append(argv)):
            self.routing.select_path(self.config, "tailscale0")
            self.routing.select_path(self.config, "Syd-Home")
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(call[:5] == ["ip", "-4", "route", "replace", "table"] for call in calls))
        self.assertTrue(all(call[5] == "2052" for call in calls))
        self.assertEqual({call[6] for call in calls}, {"192.168.2.0/24", "192.168.3.0/24"})
        self.assertTrue(all("default" not in call and "main" not in call for call in calls))

    def test_fallback_requires_real_wireguard_routes_not_the_default_gateway(self):
        routes = [{"dst": prefix, "dev": "Syd-Home"} for prefix in self.config["prefixes"]]
        self.routing.check_backup(self.config, routes)
        for bad in ([], [{"dst": "default", "dev": "wlan0"}],
                    [{"dst": prefix, "dev": "tailscale0"} for prefix in self.config["prefixes"]]):
            with self.assertRaises(ValueError):
                self.routing.check_backup(self.config, bad)

    def test_probe_uses_tailscale_peer_not_regular_routes_or_direct_only(self):
        result = subprocess.CompletedProcess([], 0, "pong via DERP", "")
        with patch.object(self.routing, "command", return_value=result) as run:
            self.assertTrue(self.routing.probe(self.config))
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["tailscale", "ping", "--tsmp", "--c=1",
                                "--timeout=3s", "100.100.19.107"])
        with patch.object(self.routing, "command",
                          return_value=subprocess.CompletedProcess([], 1, "", "timeout")):
            self.assertFalse(self.routing.probe(self.config))

    def test_guard_and_backup_exist_before_route_acceptance_is_enabled(self):
        events = []
        def execute(argv, **kwargs):
            events.append(argv)
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(self.routing, "RUNTIME", Path(tmp)), \
                patch.object(self.routing, "command", side_effect=execute):
            self.routing.install_policy(self.config)
        accept = events.index(["tailscale", "set", "--accept-routes=true"])
        self.assertIn(["ip", "-4", "rule", "add", "priority", "5261", "not",
                       "to", "100.64.0.0/10", "lookup", "main"], events[:accept])
        self.assertEqual(len([c for c in events[:accept] if c[:4] == ["ip", "-4", "route", "replace"]]), 2)

    def test_existing_unowned_policy_is_never_overwritten(self):
        for data in ([{"priority": 5260, "table": "other"}], [{"table": 2052}]):
            def execute(argv, **kwargs):
                return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")
            with tempfile.TemporaryDirectory() as tmp, \
                    patch.object(self.routing, "RUNTIME", Path(tmp)), \
                    patch.object(self.routing, "command", side_effect=execute) as run, \
                    self.assertRaises(ValueError):
                self.routing.install_policy(self.config)
            self.assertFalse(any("add" in c.args[0] or "replace" in c.args[0] for c in run.call_args_list))

    def test_stop_disables_acceptance_before_removing_overlap_protection(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "owner.json").write_text(json.dumps(self.config))
            def execute(argv, **kwargs):
                events.append(argv)
                return subprocess.CompletedProcess(argv, 0,
                    '[{"priority":5260},{"priority":5261}]', "")
            with patch.object(self.routing, "RUNTIME", Path(tmp)), \
                    patch.object(self.routing, "command", side_effect=execute):
                self.routing.stop()
            self.assertEqual(events[0], ["tailscale", "set", "--accept-routes=false"])
            self.assertFalse((Path(tmp) / "owner.json").exists())

    def test_boot_guard_does_not_require_tailscale_or_wireguard_to_be_running(self):
        events = []
        def execute(argv, **kwargs):
            events.append(argv)
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(self.routing, "RUNTIME", Path(tmp)), \
                patch.object(self.routing, "command", side_effect=execute):
            self.routing.ensure_guard(self.config)
        self.assertTrue(any("add" in call for call in events))
        self.assertFalse(any(call[0] in ("tailscale", "wg") or "replace" in call for call in events))

    def test_watch_switches_after_three_failed_probes_and_recovers_after_three_successes(self):
        routes = [{"dst": prefix, "dev": "Syd-Home"} for prefix in self.config["prefixes"]]
        status = {"BackendState": "Running", "Peer": {"key": {
            "Online": True, "TailscaleIPs": [self.config["peer"]],
            "PrimaryRoutes": self.config["prefixes"]}}}
        selected = []
        def execute(argv, **kwargs):
            output = "Syd-Home\n" if argv[0] == "wg" else json.dumps(status)
            return subprocess.CompletedProcess(argv, 0, output, "")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(self.routing, "RUNTIME", Path(tmp)), \
                patch.object(self.routing, "main_routes", return_value=routes), \
                patch.object(self.routing, "command", side_effect=execute), \
                patch.object(self.routing, "install_policy"), \
                patch.object(self.routing, "probe", side_effect=[True] * 3 + [False] * 3 + [True] * 3), \
                patch.object(self.routing, "select_path", side_effect=lambda c, dev: selected.append(dev)), \
                patch.object(self.routing.time, "sleep", side_effect=[None] * 8 + [InterruptedError]), \
                self.assertRaises(InterruptedError):
            self.routing.watch(self.config)
        self.assertEqual(selected, ["Syd-Home", "Syd-Home", "tailscale0",
                                    "tailscale0", "tailscale0", "Syd-Home",
                                    "Syd-Home", "Syd-Home", "tailscale0"])


if __name__ == "__main__":
    unittest.main()
