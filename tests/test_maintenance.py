# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import os
import re
import select
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
MAINTENANCE_SCRIPT = REPO_ROOT / "deploy" / "maintenance.sh"
DEPLOY_SCRIPT = REPO_ROOT / "deploy" / "deploy.sh"


class MaintenancePolicyTests(unittest.TestCase):
    def test_shell_scripts_parse(self):
        for script in (MAINTENANCE_SCRIPT, DEPLOY_SCRIPT):
            subprocess.run(["bash", "-n", str(script)], check=True)

    def test_deploy_exits_without_reading_edits_made_during_main(self):
        source = DEPLOY_SCRIPT.read_text()
        match = re.search(r"^main\(\) \{.*?^\}\n(.*)\Z", source, re.M | re.S)
        self.assertIsNotNone(match)
        entrypoint = match.group(1)

        for status in (0, 7):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                script = Path(tmp) / "deploy.sh"
                script.write_text(
                    '#!/usr/bin/env bash\nset -eu\n'
                    'main() {\n'
                    '  printf "ready\\n"\n'
                    '  IFS= read -r resume\n'
                    '  printf "Done.\\n"\n'
                    '  return "$1"\n'
                    '}\n' + entrypoint
                )
                process = subprocess.Popen(
                    ["bash", str(script), str(status)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True,
                )
                try:
                    self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                    self.assertEqual(process.stdout.readline(), "ready\n")
                    with script.open("a") as changed:
                        changed.write("\nunexpected (\n")
                    stdout, stderr = process.communicate("\n", timeout=5)
                    self.assertEqual(process.returncode, status, stderr)
                    self.assertEqual(stdout, "Done.\n")
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate()

    def test_update_allows_new_packages_but_refuses_removals(self):
        source = MAINTENANCE_SCRIPT.read_text()
        safe_upgrade = 'full-upgrade --no-remove'

        self.assertGreaterEqual(source.count(safe_upgrade), 2)
        self.assertIn('DPkg::Lock::Timeout=600', source)
        self.assertIn('return 1', source)

    def test_system_changing_operations_share_a_lock(self):
        source = MAINTENANCE_SCRIPT.read_text()

        self.assertIn('run_system_locked 0 health cmd_health', source)
        self.assertIn('run_system_locked 0 cleanup cmd_cleanup', source)
        self.assertIn('run_system_locked 0 os-update cmd_os_update', source)
        self.assertIn('run_system_locked 7200 reboot cmd_reboot', source)
        self.assertIn('run_system_locked 0 boot-check cmd_boot_check', source)

    def test_weekly_update_also_upgrades_adguard_container(self):
        source = MAINTENANCE_SCRIPT.read_text()
        os_update = source[source.index("cmd_os_update() {"):source.index("\n}\n", source.index("cmd_os_update() {"))]
        self.assertIn("cmd_adguard_update", os_update)
        self.assertIn("pi_gateway.py update-adguard", source)
        self.assertIn("run_system_locked 0 adguard-update cmd_adguard_update", source)

    def test_cron_runs_updates_weekly_without_same_minute_collisions(self):
        source = DEPLOY_SCRIPT.read_text()
        cron_match = re.search(r"<<'CRON'\n(?P<body>.*?)\nCRON", source, re.DOTALL)
        self.assertIsNotNone(cron_match)
        cron = cron_match.group("body")

        self.assertIn('0 5 * * 3 root /opt/pi-config-ui/maintenance.sh os-update', cron)
        self.assertIn('35 5 * * 3 root /opt/pi-config-ui/maintenance.sh reboot', cron)
        self.assertIn('2,12,22,32,42,52 * * * * root /opt/pi-config-ui/maintenance.sh health', cron)
        self.assertIn('7,17,27,37,47,57 * * * * root /opt/pi-config-ui/maintenance.sh ddns-update', cron)
        self.assertIn('*/5 * * * * root /opt/pi-config-ui/maintenance.sh net-watchdog', cron)
        self.assertIn('kernel.panic_on_oops = 1', source)
        self.assertIn('RuntimeWatchdogSec=15s', source)

    def test_deploy_verification_does_not_print_session_cookie_value(self):
        source = DEPLOY_SCRIPT.read_text()

        self.assertNotIn('| grep -i set-cookie', source)
        self.assertIn('COOKIE_HEADER_LOWER=${COOKIE_HEADER,,}', source)
        self.assertIn('echo "$attribute=yes"', source)

    def test_deploy_is_safe_on_armbian_and_raspberry_pi_os(self):
        source = DEPLOY_SCRIPT.read_text()
        packages = re.search(r"PKGS=\((.*?)\)", source, re.S).group(1).split()

        # `wireguard` pulls a stock Debian kernel on Armbian; `dnsutils` is gone in trixie.
        self.assertNotIn("wireguard", packages)
        self.assertNotIn("dnsutils", packages)
        self.assertIn("systemctl is-active --quiet systemd-resolved || PKGS+=(resolvconf)", source)
        self.assertIn("armhf|armel) PIP_INDEX=(--index-url https://www.piwheels.org/simple --extra-index-url https://pypi.org/simple)", source)
        self.assertIn("armhf|armel) PKGS+=(build-essential python3-dev)", source)
        self.assertIn("echo rolled-back", source)
        self.assertLess(source.index("    install_dependencies\n"), source.index("    migrate_to_networkmanager\n"))

    def test_maintenance_uses_piwheels_only_on_32bit_arm(self):
        source = MAINTENANCE_SCRIPT.read_text()

        self.assertEqual(source.count("piwheels.org"), 1)
        self.assertIn("armhf|armel) pip_index=", source)
        self.assertIn("--extra-index-url https://pypi.org/simple", source)

    def test_each_device_uses_only_its_own_dns_names(self):
        deploy = DEPLOY_SCRIPT.read_text()
        maintenance = MAINTENANCE_SCRIPT.read_text()

        # A default name would let a new device overwrite a shipped device's records.
        self.assertIn('CERT_CN="${CERT_CN:-}"', deploy)
        self.assertNotIn("wg.bpl.keekar.au", maintenance)
        self.assertNotIn('DDNS_RECORD_NAME="wg', maintenance)
        self.assertIn('. "$DEVICE_ENV"', maintenance)
        self.assertIn("/etc/pi-config-ui/device.env", deploy)

    def test_ca_check_compares_distinguished_names_not_raw_output(self):
        source = DEPLOY_SCRIPT.read_text()

        self.assertNotIn('[ "$issuer" != "$subject" ]', source)
        self.assertIn("-checkhost", source)

    def test_cloudflare_token_comes_from_pass_and_acme_skips_doh_check(self):
        source = DEPLOY_SCRIPT.read_text()

        self.assertIn('CF_PASS_ENTRY="${CF_PASS_ENTRY-Keekar/Cloudflare}"', source)
        self.assertIn("s/^API_TOKEN=/CF_Token=/p; s/^Account_ID=/CF_Account_ID=/p", source)
        self.assertNotIn("CF_TOKEN_FILE", source)
        # The LAN resolver sinkholes DoH, so acme.sh's propagation check never passes.
        self.assertIn("--dns dns_cf --dnssleep", source)

    def test_acme_installer_uses_verified_pinned_source(self):
        source = DEPLOY_SCRIPT.read_text()
        body = re.search(
            r"provision_tls_cert\(\) \{(.*?)\n\}\n", source, re.S
        ).group(1)

        self.assertNotIn("https://get.acme.sh", body)
        self.assertRegex(body, r"ACME_COMMIT=[0-9a-f]{40}\n")
        self.assertRegex(body, r"ACME_SHA256=[0-9a-f]{64}\n")
        self.assertIn("curl --fail --show-error --location", body)
        self.assertLess(body.index("sha256sum --check"), body.index("tar -xzf"))
        self.assertIn('--install --home /root/.acme.sh', body)
        self.assertIn('--auto-upgrade 0', body)
        self.assertIn("trap ", body)

    def test_ddns_publishes_ipv4_a_and_stable_ipv6_aaaa(self):
        source = MAINTENANCE_SCRIPT.read_text()

        self.assertIn("curl -4 -s --max-time 20 https://ifconfig.me", source)
        self.assertIn('_cf_upsert AAAA "$CF_Token" "$DDNS_RECORD_NAME" "$ipv6"', source)
        # Temporary (privacy) addresses rotate and ULA isn't routable.
        self.assertIn("grep -v -e temporary -e deprecated", source)
        self.assertIn("grep -iv '^f[cd]'", source)
        self.assertIn("-X DELETE", source)

    def test_deploy_never_hands_whole_install_dir_to_app_user(self):
        source = DEPLOY_SCRIPT.read_text()

        # A recursive chown here gave site-local secrets and root-run code to the web-app user.
        self.assertNotRegex(source, r"chown -R pi-config-ui:pi-config-ui /opt/pi-config-ui(\s|$)")
        self.assertNotRegex(source, r"chown -R pi-config-ui:pi-config-ui [^\n]*/opt/pi-config-ui/deploy")
        self.assertIn("chown -R root:root /opt/pi-config-ui/deploy", source)
        self.assertIn("for p in app requirements.txt venv; do", source)

    def test_mdns_is_pinned_to_the_lan_interface_every_deploy(self):
        source = DEPLOY_SCRIPT.read_text()
        body = re.search(r"configure_mdns\(\) \{(.*?)\n\}\n", source, re.S).group(1)

        # Docker bridges echo mDNS back, so avahi renamed itself <hostname>-2.local.
        self.assertIn("allow-interfaces=$IFACE", body)
        self.assertIn("ip -4 route show default", body)
        self.assertIn('grep -qx "allow-interfaces=$IFACE"', body)
        self.assertIn(".pi-config-ui.bak", body)
        self.assertLess(source.index("    configure_wifi\n"), source.index("    configure_mdns\n"))
        self.assertLess(source.index("    configure_mdns\n"), source.index("    configure_sso\n"))

    def test_host_dns_is_pinned_to_fixed_public_and_tailscale_resolvers(self):
        source = DEPLOY_SCRIPT.read_text()
        body = re.search(r"configure_host_dns\(\) \{(.*?)\nREMOTE\n\}\n", source, re.S).group(1)

        # The Pi itself never resolves through AdGuard, the router or DHCP/RA-provided servers.
        self.assertIn('HOST_DNS="1.1.1.1 8.8.8.8 100.100.100.100"', body)
        self.assertIn(r"[main]\ndns=none\nsystemd-resolved=false", body)
        self.assertIn(r"[Resolve]\nDNS=%s\nDomains=~.\nFallbackDNS=", body)
        self.assertIn('resolvectl revert "$dev"', body)
        for legacy in ("resolved.conf.d/pi-config-ui-split.conf", "conf.d/91-pi-gateway-dns.conf",
                       "resolved.conf.d/zz-pi-gateway-adguard.conf"):
            self.assertIn(legacy, body)
        self.assertNotIn("SPLIT_DNS", source)
        self.assertLess(source.index("    migrate_to_networkmanager\n"), source.index("    configure_host_dns\n"))
        self.assertLess(source.index("    configure_host_dns\n"), source.index("    configure_gateway\n"))

    def test_health_restarts_resolver_once_when_sso_does_not_resolve(self):
        body = re.search(r"cmd_health\(\) \{(.*?)\n\}\n", MAINTENANCE_SCRIPT.read_text(), re.S).group(1)

        self.assertEqual(body.count("systemctl restart systemd-resolved"), 1)
        self.assertIn('getent hosts "$issuer_host"', body)

    def test_health_reads_only_the_issuer_host_from_sso_env(self):
        body = re.search(r"cmd_health\(\) \{(.*?)\n\}\n", MAINTENANCE_SCRIPT.read_text(), re.S).group(1)
        sed_expr = re.search(r"sed -n '(.*?)' /etc/pi-config-ui/sso.env", body).group(1).replace("'\\''", "'")
        sample = (
            "SSO_ISSUER=https://sso.example.test\n"
            "SSO_CLIENT_SECRET=do-not-print\n"
            "SESSION_SECRET=do-not-print\n"
        )

        out = subprocess.run(["sed", "-n", sed_expr], input=sample, capture_output=True, text=True, check=True).stdout

        self.assertEqual(out.strip(), "sso.example.test")

    def test_admin_record_can_point_at_public_ip_for_remote_sites(self):
        deploy = DEPLOY_SCRIPT.read_text()
        maintenance = MAINTENANCE_SCRIPT.read_text()

        self.assertIn("ADMIN_RECORD_TARGET=%s", deploy)
        self.assertIn('ADMIN_RECORD_TARGET="${ADMIN_RECORD_TARGET:-${saved_admin:-lan}}"', deploy)
        self.assertIn('admin_ip="$current_ip"', maintenance)
        self.assertIn('_cf_upsert A "$CF_Token" "$CERT_CN" "$admin_ip"', maintenance)

    def test_wg_guard_runs_after_tunnel_start_and_from_cron(self):
        deploy = DEPLOY_SCRIPT.read_text()
        maintenance = MAINTENANCE_SCRIPT.read_text()

        self.assertIn("  wg-guard) cmd_wg_guard ;;", maintenance)
        self.assertIn("ExecStartPost=-/opt/pi-config-ui/maintenance.sh wg-guard", deploy)
        self.assertIn("4,14,24,34,44,54 * * * * root /opt/pi-config-ui/maintenance.sh wg-guard", deploy)

    def test_wg_guard_trims_live_client_peers_only(self):
        body = re.search(r"cmd_wg_guard\(\) \{(.*?)\n\}\n", MAINTENANCE_SCRIPT.read_text(), re.S).group(1)

        self.assertIn("Endpoint", body)
        self.assertIn('wg set "$tun" peer "$pub" allowed-ips "$keep"', body)
        # Runtime only: rewriting the .conf would keep the range away after a move back home.
        self.assertNotIn("sed -i", body)

    def test_wg_guard_overlap_logic_drops_only_the_local_lan(self):
        body = re.search(r"cmd_wg_guard\(\) \{(.*?)\n\}\n", MAINTENANCE_SCRIPT.read_text(), re.S).group(1)
        program = re.search(r"<<'PY'\n(.*?)\nPY\n", body, re.S).group(1)
        wanted = ["10.6.0.0/24", "192.168.1.0/24", "192.168.2.0/24", "192.168.3.0/24", "fd00::/64"]

        result = subprocess.run(
            ["python3", "-c", program, "192.168.1.0/24 10.7.0.0/24", *wanted],
            check=True, capture_output=True, text=True,
        ).stdout.splitlines()

        self.assertEqual(result, ["10.6.0.0/24,192.168.2.0/24,192.168.3.0/24,fd00::/64", "192.168.1.0/24"])


class NetWatchdogTests(unittest.TestCase):
    """Runs cmd_net_watchdog with stubbed network/system commands."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls"
        self.online = self.tmp / "online"
        stubs = {
            "ip": f'[ -f "{self.online}" ] && echo "default via 192.168.1.1 dev wlan0"; exit 0',
            "ping": f'[ -f "{self.online}" ]',
            "nmcli": f'echo "nmcli $*" >>"{self.calls}"; [ "$2" = connectivity ] && echo none; exit 0',
            "systemctl": f'echo "systemctl $*" >>"{self.calls}"',
            "logger": "exit 0",
            "sync": "exit 0",
            "timeout": 'shift; exec "$@"',
            "iw": "exit 1",
            "date": 'if [ "$1" = -Is ]; then echo 2026-10-28T05:00:00+11:00; else exec /bin/date "$@"; fi',
        }
        for name, body in stubs.items():
            path = self.bin / name
            path.write_text(f"#!/bin/bash\n{body}\n")
            path.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_at(self, now):
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "NET_WATCHDOG_NOW": str(now),
            "NET_WATCHDOG_RUN_DIR": str(self.tmp / "run"),
            "NET_WATCHDOG_STATE_DIR": str(self.tmp / "state"),
        }
        subprocess.run(["bash", str(MAINTENANCE_SCRIPT), "net-watchdog"], env=env, check=True,
                       capture_output=True, text=True)
        return self.calls.read_text() if self.calls.exists() else ""

    def test_online_takes_no_action(self):
        self.online.touch()
        self.assertEqual(self.run_at(1000), "")
        self.assertFalse((self.tmp / "run" / "offline_since").exists())

    def test_escalates_reconnect_then_restart_then_reboot_after_90_minutes(self):
        t0 = 1_000_000
        self.assertNotIn("nmcli device connect", self.run_at(t0))
        self.assertIn("nmcli device connect wlan0", self.run_at(t0 + 600))
        self.assertIn("systemctl restart wpa_supplicant NetworkManager", self.run_at(t0 + 1800))
        self.assertNotIn("reboot", self.run_at(t0 + 5399))
        calls = self.run_at(t0 + 5400)
        self.assertIn("systemctl --no-block reboot", calls)
        self.assertEqual(calls.count("nmcli device connect"), 1)
        self.assertEqual(calls.count("systemctl restart"), 1)

    def test_recovery_clears_offline_clock(self):
        self.run_at(1000)
        self.online.touch()
        self.run_at(2000)
        self.assertFalse((self.tmp / "run" / "offline_since").exists())

    def test_reboots_are_capped_per_day(self):
        state = self.tmp / "state"
        state.mkdir()
        t0 = 2_000_000
        (state / "net-watchdog-reboots").write_text(f"{t0 - 100}\n{t0 - 50}\n{t0 - 10}\n")
        self.run_at(t0)
        self.assertNotIn("reboot", self.run_at(t0 + 6000))
        # Entries older than 24h no longer count.
        self.assertIn("--no-block reboot", self.run_at(t0 + 90_000))

    def test_every_run_writes_a_blackbox_line_to_persistent_state(self):
        self.run_at(1000)
        self.online.touch()
        self.run_at(1300)
        lines = (self.tmp / "state" / "blackbox.log").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn(" offline step=- up=", lines[0])
        self.assertIn(" online ", lines[1])
        self.assertIn("temp=", lines[1])

    def test_repairs_are_time_bounded(self):
        body = re.search(r"cmd_net_watchdog\(\) \{(.*?)\n\}\n", MAINTENANCE_SCRIPT.read_text(), re.S).group(1)
        self.assertIn("timeout 120 systemctl restart wpa_supplicant NetworkManager", body)
        self.assertIn('timeout 60 nmcli device connect', body)

    def test_kernel_blackbox_service_is_deployed(self):
        self.assertIn("kernel-blackbox) cmd_kernel_blackbox", MAINTENANCE_SCRIPT.read_text())
        self.assertIn("systemctl enable pi-config-ui-kernel-blackbox.service", DEPLOY_SCRIPT.read_text())
        unit = (REPO_ROOT / "deploy" / "pi-config-ui-kernel-blackbox.service").read_text()
        self.assertIn("ExecStart=/opt/pi-config-ui/maintenance.sh kernel-blackbox", unit)


if __name__ == "__main__":
    unittest.main()
