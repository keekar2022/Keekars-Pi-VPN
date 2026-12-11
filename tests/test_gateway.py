# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def gateway():
    assert (Path(__file__).parents[1] / "deploy/pi_gateway.py").exists(), "gateway implementation missing"
    return importlib.import_module("deploy.pi_gateway")


def facts(**changes):
    data = {
        "machine": "aarch64", "architecture": "arm64", "os_id": "debian",
        "codename": "bookworm", "tun": True, "backend": "docker",
        "container_supported": True, "tailscale_image_supported": True,
        "adguard_image_supported": True, "native_supported": True,
        "lan_interface": "eth0", "routes": ["192.168.8.0/24"],
    }
    return data | changes


@pytest.mark.parametrize("machine,architecture,expected", [
    ("armv6l", "armhf", "native"), ("armv7l", "armhf", "docker"),
    ("aarch64", "arm64", "docker"),
])
def test_backend_uses_cpu_not_just_package_architecture(gateway, machine, architecture, expected):
    plan = gateway.build_plan(facts(machine=machine, architecture=architecture))
    assert plan.backend == expected
    assert plan.adguard_supported == (expected != "native")
    assert plan.routes == ["192.168.8.0/24"]


def test_rootful_podman_is_reused(gateway):
    assert gateway.build_plan(facts(backend="podman")).backend == "podman"


def test_missing_image_falls_back_without_claiming_adguard_installed(gateway):
    plan = gateway.build_plan(facts(adguard_image_supported=False))
    assert plan.backend == "native"
    assert not plan.adguard_supported
    assert plan.unsupported_reason


def test_no_native_or_container_support_is_an_error(gateway):
    with pytest.raises(gateway.GatewayError, match="Tailscale"):
        gateway.build_plan(facts(machine="armv6l", native_supported=False))


def test_missing_tun_is_an_error(gateway):
    with pytest.raises(gateway.GatewayError, match="TUN"):
        gateway.build_plan(facts(tun=False))


def test_registry_failure_is_not_hardware_unsupported(gateway):
    with pytest.raises(gateway.GatewayError, match="manifest"):
        gateway.supports_platform({"error": "registry unavailable"}, "arm64")


def test_manifest_platforms_are_checked_exactly(gateway):
    manifest = {"manifests": [
        {"platform": {"os": "linux", "architecture": "arm", "variant": "v7"}},
        {"platform": {"os": "linux", "architecture": "arm64"}},
    ]}
    assert gateway.supports_platform(manifest, "arm/v7")
    assert gateway.supports_platform(manifest, "arm64")
    assert not gateway.supports_platform(manifest, "arm/v6")


def network():
    links = [{"ifname": "eth0", "link_type": "ether"},
             {"ifname": "tailscale0", "link_type": "none"},
             {"ifname": "docker0", "link_type": "ether", "linkinfo": {"info_kind": "bridge"}}]
    addresses = [
        {"ifname": "eth0", "addr_info": [
            {"local": "192.168.8.20", "prefixlen": 24, "scope": "global"},
            {"local": "fd42:abcd::20", "prefixlen": 64, "scope": "global"},
            {"local": "fe80::20", "prefixlen": 64, "scope": "link"}]},
        {"ifname": "tailscale0", "addr_info": [{"local": "100.80.0.1", "prefixlen": 32, "scope": "global"}]},
        {"ifname": "docker0", "addr_info": [{"local": "172.17.0.1", "prefixlen": 16, "scope": "global"}]},
    ]
    routes = [{"dst": "default", "dev": "eth0", "gateway": "192.168.8.1", "metric": 100}]
    return links, addresses, routes


def test_only_physical_uplink_lan_is_advertised(gateway):
    interface, routes = gateway.select_lan_routes(*network())
    assert interface == "eth0"
    assert routes == ["192.168.8.0/24", "fd42:abcd::/64"]


def test_ambiguous_uplinks_require_override(gateway):
    links, addresses, routes = network()
    links.append({"ifname": "wlan0", "link_type": "ether"})
    routes.append({"dst": "default", "dev": "wlan0", "metric": 100})
    with pytest.raises(gateway.GatewayError, match="uplink"):
        gateway.select_lan_routes(links, addresses, routes)
    assert gateway.select_lan_routes(links, addresses, routes, "eth0")[0] == "eth0"


@pytest.mark.parametrize("route", ["0.0.0.0/0", "::/0", "127.0.0.0/8", "fe80::/64", "224.0.0.0/4"])
def test_unsafe_route_overrides_are_rejected(gateway, route):
    with pytest.raises(gateway.GatewayError, match="route"):
        gateway.select_lan_routes(*network(), route_override=[route])


def test_vpn_default_route_is_not_selected_as_physical_lan(gateway):
    links, addresses, routes = network()
    routes.insert(0, {"dst": "default", "dev": "tailscale0", "metric": 0})
    assert gateway.select_lan_routes(links, addresses, routes)[0] == "eth0"


def test_tailscale_is_never_containerised_so_ssh_reaches_the_host(gateway):
    with pytest.raises(gateway.GatewayError):
        gateway.container_command("docker", "tailscale")


def test_adguard_container_persists_config_without_extra_ports_or_privileges(gateway):
    argv = gateway.container_command("podman", "adguard")
    assert "--network=host" in argv
    assert "--cap-add=NET_ADMIN" not in argv
    assert "--privileged" not in argv
    assert "-p" not in argv
    assert any("/opt/adguardhome/conf" in arg for arg in argv)


def test_runtime_failure_is_explicit_and_does_not_echo_input(gateway, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "tskey-secret"))
    with pytest.raises(gateway.GatewayError) as error:
        gateway.run(["docker", "info"], input="tskey-secret")
    assert "tskey-secret" not in str(error.value)


def adguard_config():
    return {
        "http": {"address": "0.0.0.0:30005"},
        "dns": {"port": 53, "bind_hosts": ["0.0.0.0"], "upstream_dns": ["https://dns.example/dns-query"],
                "bootstrap_dns": ["9.9.9.9"]},
        "users": [{"name": "synthetic", "password": "$2a$test-not-a-real-hash"}],
        "filters": [{"enabled": True, "url": "https://example.net/list.txt"}],
        "whitelist_filters": [], "user_rules": ["||ads.example^"],
        "filtering": {"rewrites": [{"domain": "printer.example", "answer": "192.168.8.25"}]},
        "dhcp": {"enabled": False}, "tls": {"enabled": False}, "schema_version": 32,
    }


def test_adguard_import_preserves_logins_rules_and_upstreams(gateway):
    source = adguard_config()
    result = gateway.prepare_adguard_config(source, ["127.0.0.1", "192.168.8.20", "100.80.0.1"])
    for key in ("users", "filters", "whitelist_filters", "user_rules", "filtering"):
        assert result[key] == source[key]
    assert result["dns"]["upstream_dns"] == ["https://dns.example/dns-query"]
    assert result["dns"]["bind_hosts"] == ["127.0.0.1", "192.168.8.20", "100.80.0.1"]
    assert result["http"]["address"] == "0.0.0.0:30005"
    assert source["dns"]["bind_hosts"] == ["0.0.0.0"]
    assert result["dhcp"]["enabled"] is False


def test_import_rejects_dns_loop_without_printing_private_config(gateway):
    source = adguard_config()
    source["dns"]["upstream_dns"] = ["127.0.0.1"]
    with pytest.raises(gateway.GatewayError, match="loop") as error:
        gateway.prepare_adguard_config(source, ["127.0.0.1"])
    assert "synthetic" not in str(error.value)


def test_import_does_not_silently_discard_incompatible_access_restrictions(gateway):
    source = adguard_config()
    source["dns"]["allowed_clients"] = ["192.168.100.0/24"]
    with pytest.raises(gateway.GatewayError, match="client"):
        gateway.prepare_adguard_config(source, ["127.0.0.1", "192.168.8.20"])


def test_firewall_is_scoped_to_lan_tailscale_and_loopback(gateway):
    rules = gateway.input_rules("iptables", "eth0", ["192.168.8.0/24"])
    assert all("-F" not in rule and "--flush" not in rule for rule in rules)
    assert any("tailscale0" in rule and "ACCEPT" in rule for rule in rules)
    assert any("eth0" in rule and "192.168.8.0/24" in rule and "ACCEPT" in rule for rule in rules)
    assert rules[-1][-2:] == ["-j", "RETURN"]
    assert any("DROP" in rule and "30005" in rule for rule in rules)


def test_gateway_rules_do_not_bypass_firewall_for_unrelated_services(gateway):
    rules = gateway.input_rules("iptables", "eth0", ["192.168.8.0/24"])
    assert all("--dports" in rule for rule in rules if "ACCEPT" in rule)


def test_dns_health_never_touches_host_resolver(gateway, monkeypatch):
    # AdGuard serves LAN/tailnet clients only; the Pi keeps its fixed public resolvers.
    monkeypatch.setattr(gateway, "run", lambda *a, **k: pytest.fail("host DNS must not change"))
    monkeypatch.setattr(gateway, "dns_healthy", lambda: False)
    result = gateway.check_dns_health()
    assert result["state"] == "degraded"
    assert "restored" not in result["message"].lower()
    monkeypatch.setattr(gateway, "dns_healthy", lambda: True)
    assert gateway.check_dns_health()["state"] == "healthy"


def test_gateway_has_no_host_resolver_cutover(gateway):
    source = Path(gateway.__file__).read_text()
    for marker in ("set_resolver", "global-dns", "resolved.conf.d", "resolvectl", "nmcli"):
        assert marker not in source


@pytest.mark.parametrize("upstream", ["::1", "[::1]:53", "tcp://127.0.0.1:53", "[/example.net/]127.0.0.1"])
def test_ipv6_and_conditional_resolver_loops_are_rejected(gateway, upstream):
    source = adguard_config()
    source["dns"]["upstream_dns"] = [upstream]
    with pytest.raises(gateway.GatewayError, match="loop"):
        gateway.prepare_adguard_config(source, ["127.0.0.1", "::1"])


def test_seed_once_preserves_existing_yaml_without_source(gateway, monkeypatch, tmp_path):
    state = tmp_path / "state"
    target = state / "adguard/conf/AdGuardHome.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("unchanged private configuration")
    monkeypatch.setattr(gateway, "STATE_DIR", state)
    calls = []
    monkeypatch.setattr(gateway, "run", lambda argv, **kwargs: calls.append(argv))
    monkeypatch.setattr(gateway, "dns_healthy", lambda: True)
    gateway.configure_adguard({"adguard_supported": True, "backend": "docker"}, None)
    assert target.read_text() == "unchanged private configuration"
    assert ["systemctl", "enable", "--now", "pi-gateway-adguard"] in calls


def test_valid_conditional_upstream_is_preserved(gateway):
    source = adguard_config()
    source["dns"]["upstream_dns"] = ["[/internal.example/]192.168.8.2", "https://dns.example/dns-query"]
    result = gateway.prepare_adguard_config(source, ["127.0.0.1"])
    assert result["dns"]["upstream_dns"] == source["dns"]["upstream_dns"]


def test_native_fallback_warning_survives_pending_route_approval(gateway, monkeypatch, tmp_path):
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(gateway, "tailscale_status", lambda settings: {"enrolled": True, "status": {"Self": {}}})
    monkeypatch.setattr(gateway, "configure_forwarding", lambda settings: None)
    result = gateway.health({
        "backend": "native", "adguard_supported": False, "routes": ["192.168.8.0/24"],
        "unsupported_reason": "Container/Docker Run is not supported on this Pi; AdGuard was not installed.",
    })
    assert "AdGuard was not installed" in result["message"]
    assert "natively" in result["message"]


def test_daemon_failure_does_not_trigger_new_enrollment(gateway, monkeypatch):
    import subprocess
    monkeypatch.setattr(gateway, "tailscale_command", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "daemon unavailable"))
    with pytest.raises(gateway.GatewayError, match="daemon"):
        gateway.tailscale_status({"backend": "native"})


def test_hostname_upstream_requires_independent_bootstrap(gateway):
    source = adguard_config()
    source["dns"]["bootstrap_dns"] = []
    with pytest.raises(gateway.GatewayError, match="bootstrap"):
        gateway.prepare_adguard_config(source, ["127.0.0.1"])


@pytest.mark.parametrize("section", ["tls", "pprof"])
def test_import_rejects_unmanaged_extra_listeners(gateway, section):
    source = adguard_config()
    if section == "tls":
        source["tls"]["enabled"] = True
    else:
        source["http"]["pprof"] = {"enabled": True, "port": 6060}
    with pytest.raises(gateway.GatewayError, match="listener"):
        gateway.prepare_adguard_config(source, ["127.0.0.1"])


def test_new_config_port_conflict_is_reported_without_stopping_other_service(gateway, monkeypatch):
    import subprocess
    monkeypatch.setattr(gateway, "run", lambda *a, **k: subprocess.CompletedProcess([], 0,
        "udp UNCONN 0 0 0.0.0.0:53 0.0.0.0:*\n", ""))
    with pytest.raises(gateway.GatewayError, match="port"):
        gateway.check_listener_conflicts(["127.0.0.1", "192.168.8.20"])


def test_resolved_stub_is_not_a_conflict_with_explicit_adguard_listeners(gateway, monkeypatch):
    import subprocess
    monkeypatch.setattr(gateway, "run", lambda *a, **k: subprocess.CompletedProcess([], 0,
        "udp UNCONN 0 0 127.0.0.53:53 0.0.0.0:*\n", ""))
    gateway.check_listener_conflicts(["127.0.0.1", "192.168.8.20"])


@pytest.mark.parametrize("backend,machine", [("docker", "aarch64"), ("native", "armv6l")])
def test_prepare_uses_real_plan_and_persists_expected_backend(gateway, monkeypatch, tmp_path, capsys, backend, machine):
    import json
    import subprocess
    from types import SimpleNamespace
    root = tmp_path / "config"
    root.mkdir()
    (root / "config.json").write_text(json.dumps({"backend": backend}))
    machine_id = tmp_path / "machine-id"
    machine_id.write_text("a" * 32)
    monkeypatch.setattr(gateway, "CONFIG_DIR", root)
    monkeypatch.setattr(gateway, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(gateway, "AUTH_DIR", tmp_path / "run")
    monkeypatch.setattr(gateway, "MACHINE_ID_PATH", machine_id)
    monkeypatch.setattr(gateway, "probe", lambda *args: facts(
        machine=machine, container_supported=backend != "native",
        tailscale_image_supported=False, adguard_image_supported=False))
    monkeypatch.setattr(gateway.shutil, "which", lambda binary: "/usr/bin/" + binary)
    copied = []
    monkeypatch.setattr(gateway.shutil, "copyfile", lambda a, b: copied.append(str(b)))
    calls = []
    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ["docker", "info"]:
            output = "{}"
        elif argv[:3] == ["docker", "manifest", "inspect"]:
            output = json.dumps({"manifests": [{"platform": {"os": "linux", "architecture": "arm64"}}]})
        elif "status" in argv and "--json" in argv:
            output = '{"BackendState":"NeedsLogin"}'
        elif argv[0] in {"docker", "iptables", "ip6tables", "systemctl", "wg"}:
            output = ""
        else:
            pytest.fail(f"unexpected boundary command {argv}")
        return subprocess.CompletedProcess(argv, 0, output, "")
    monkeypatch.setattr(gateway, "run", fake_run)
    gateway.prepare(SimpleNamespace(lan_interface=None, routes=None, skip_deps=True))
    stored = json.loads((root / "config.json").read_text())
    assert stored["backend"] == backend
    assert stored["adguard_supported"] == (backend == "docker")
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["device_id"] == "a" * 32
    assert not any(argv[0] == "apt-get" for argv in calls)
    assert all("wg-quick" not in " ".join(argv) for argv in calls)


def test_failed_explicit_adguard_replacement_restores_original(gateway, monkeypatch, tmp_path):
    import yaml
    state = tmp_path / "state"
    target = state / "adguard/conf/AdGuardHome.yaml"
    target.parent.mkdir(parents=True)
    original = yaml.safe_dump(adguard_config())
    target.write_text(original)
    source = tmp_path / "new.yaml"
    changed = adguard_config()
    changed["user_rules"].append("||more.example^")
    source.write_text(yaml.safe_dump(changed))
    monkeypatch.setattr(gateway, "STATE_DIR", state)
    monkeypatch.setattr(gateway, "local_bind_hosts", lambda s: ["127.0.0.1", "192.168.8.20"])
    monkeypatch.setattr(gateway, "check_listener_conflicts", lambda hosts: None)
    def fail_check(argv, **kwargs):
        if "--check-config" in argv:
            raise gateway.GatewayError("invalid replacement")
    monkeypatch.setattr(gateway, "run", fail_check)
    with pytest.raises(gateway.GatewayError, match="replacement"):
        gateway.configure_adguard({"adguard_supported": True, "backend": "docker"}, source, True)
    assert target.read_text() == original
    assert next(target.parent.glob("*.backup-*")).read_text() == original


@pytest.mark.parametrize("backend", ["native", "docker"])
@pytest.mark.parametrize("failure", [False, True])
def test_remote_enrollment_uses_temporary_file_and_always_removes_key(gateway, monkeypatch, tmp_path, backend, failure):
    monkeypatch.setattr(gateway, "AUTH_DIR", tmp_path)
    calls = []
    def cli(settings, *args, **kwargs):
        assert (tmp_path / "enrollment.key").read_text() == "tskey-auth-synthetic"
        calls.append(args)
        if failure:
            raise gateway.GatewayError("enrollment failed")
    monkeypatch.setattr(gateway, "tailscale_command", cli)
    monkeypatch.setattr(gateway, "tailscale_status", lambda settings: {"enrolled": True})
    if failure:
        with pytest.raises(gateway.GatewayError, match="enrollment"):
            gateway.enroll_device({"backend": backend}, "tskey-auth-synthetic")
    else:
        gateway.enroll_device({"backend": backend}, "tskey-auth-synthetic")
    assert not (tmp_path / "enrollment.key").exists()
    assert "tskey-auth-synthetic" not in repr(calls)
    assert any(arg.startswith("--auth-key=file:") for arg in calls[0])


def test_ipv6_forwarding_preserves_router_advertisements(gateway, monkeypatch):
    import subprocess
    written = {}
    original_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: True if str(path) == "/proc/net/if_inet6" else original_exists(path))
    monkeypatch.setattr(gateway, "atomic_write", lambda path, text, *a: written.update({str(path): text}))
    commands = []
    monkeypatch.setattr(gateway, "tailscale_command", lambda *a, **k: None)
    def fake_run(argv, **kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(gateway, "run", fake_run)
    gateway.configure_forwarding({"backend": "docker", "lan_interface": "eth0", "routes": ["192.168.8.0/24"]})
    sysctl = written["/etc/sysctl.d/91-pi-gateway.conf"]
    assert "net.ipv6.conf.eth0.accept_ra=2" in sysctl
    assert "net.ipv6.conf.all.forwarding=1" in sysctl
    assert any(argv[0] == "ip6tables" for argv in commands)
    assert not any("-F" in argv or "wg-quick" in argv for argv in commands)

def test_forwarding_preserves_acceptance_owned_by_scoped_routing_service(gateway, monkeypatch, tmp_path):
    import subprocess
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(gateway, "atomic_write", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    calls = []
    monkeypatch.setattr(gateway, "tailscale_command", lambda settings, *a, **kw: calls.append(a))
    settings = {"lan_interface": "eth0", "routes": ["192.168.8.0/24"]}
    gateway.configure_forwarding(settings)
    assert "--accept-routes=false" in calls[-1]
    (tmp_path / "remote-routing.json").write_text('{"prefixes":["192.168.2.0/24"]}')
    gateway.configure_forwarding(settings)
    assert not any(arg.startswith("--accept-routes=") for arg in calls[-1])


def test_health_failure_reports_without_touching_host_dns(gateway, monkeypatch, tmp_path):
    import json
    (tmp_path / "config.json").write_text('{"backend":"docker"}')
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(gateway.sys, "argv", ["pi_gateway.py", "health"])
    monkeypatch.setattr(gateway.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gateway, "run", lambda *a, **k: pytest.fail("host DNS must not change"))
    def broken(settings):
        raise gateway.GatewayError("Tailscale daemon unavailable")
    monkeypatch.setattr(gateway, "health", broken)
    assert gateway.main() == 1
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["dns"] == "unchanged" and "restored" not in status["message"]


def test_runtime_reordering_cannot_leave_tailscale_behind_forward_drop(gateway, monkeypatch):
    import subprocess
    monkeypatch.setattr(gateway, "atomic_write", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "tailscale_command", lambda *a, **k: None)
    commands = []
    def fake_run(argv, **kwargs):
        commands.append(argv)
        output = ("-P FORWARD DROP\n-A FORWARD -j DOCKER-USER\n"
                  "-A FORWARD -m comment --comment pi-gateway-forward -j ts-forward\n") if argv[1:] == ["-S", "FORWARD"] else ""
        return subprocess.CompletedProcess(argv, 0, output, "")
    monkeypatch.setattr(gateway, "run", fake_run)
    gateway.configure_forwarding({"backend": "docker", "lan_interface": "eth0", "routes": ["192.168.8.0/24"]})
    assert any(argv[1:4] == ["-I", "FORWARD", "1"] for argv in commands)


def test_startup_waits_for_all_tailscale_listener_addresses(gateway, monkeypatch):
    import json
    import subprocess
    snapshots = [
        [{"ifname": "eth0", "addr_info": [{"local": "192.168.8.20", "scope": "global"}]}],
        [{"ifname": "eth0", "addr_info": [{"local": "192.168.8.20", "scope": "global"}]},
         {"ifname": "tailscale0", "addr_info": [{"local": "100.80.0.1", "scope": "global"},
                                               {"local": "fd7a:115c:a1e0::1", "scope": "global"}]}],
    ]
    monkeypatch.setattr(gateway, "tailscale_status", lambda settings: {
        "enrolled": True, "status": {"Self": {"TailscaleIPs": ["100.80.0.1", "fd7a:115c:a1e0::1"]}}})
    def boundary(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, json.dumps(snapshots.pop(0)), "")
    monkeypatch.setattr(gateway, "run", boundary)
    monkeypatch.setattr(gateway.time, "sleep", lambda seconds: None)
    hosts = gateway.local_bind_hosts({"backend": "docker", "lan_interface": "eth0"})
    assert hosts == ["127.0.0.1", "192.168.8.20", "100.80.0.1", "fd7a:115c:a1e0::1"]


def test_recovery_reconciles_missing_tailscale_bindings_without_losing_rules(gateway, monkeypatch, tmp_path):
    import subprocess
    import yaml
    state = tmp_path / "state"
    target = state / "adguard/conf/AdGuardHome.yaml"
    target.parent.mkdir(parents=True)
    source = adguard_config()
    source["dns"]["bind_hosts"] = ["127.0.0.1", "192.168.8.20"]
    target.write_text(yaml.safe_dump(source))
    monkeypatch.setattr(gateway, "STATE_DIR", state)
    monkeypatch.setattr(gateway, "local_bind_hosts", lambda settings: ["127.0.0.1", "192.168.8.20", "100.80.0.1"])
    monkeypatch.setattr(gateway, "check_listener_conflicts", lambda hosts: None)
    monkeypatch.setattr(gateway, "dns_healthy", lambda: True)
    monkeypatch.setattr(gateway, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "", ""))
    gateway.reconcile_adguard_listeners({"backend": "docker", "adguard_supported": True})
    result = yaml.safe_load(target.read_text())
    assert result["dns"]["bind_hosts"] == ["127.0.0.1", "192.168.8.20", "100.80.0.1"]
    assert result["users"] == source["users"]
    assert result["user_rules"] == source["user_rules"]



def test_tailscale_image_support_no_longer_limits_the_plan(gateway):
    plan = gateway.build_plan(facts(tailscale_image_supported=False, adguard_image_supported=True))
    assert plan.backend == "docker"
    assert plan.adguard_supported


@pytest.mark.parametrize("backend", ["docker", "podman", "native"])
def test_tailscale_cli_is_always_the_host_binary(gateway, monkeypatch, backend):
    import subprocess
    calls = []
    monkeypatch.setattr(gateway, "run", lambda argv, **k: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    gateway.tailscale_command({"backend": backend}, "status")
    assert calls == [["tailscale", "status"]]


def _forwarding_run(commands, chain_missing_attempts=0):
    import subprocess
    seen = []

    def fake_run(argv, **kwargs):
        commands.append(argv)
        if argv[1:] == ["-S", "ts-forward"]:
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 1 if len(seen) <= chain_missing_attempts else 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")
    return fake_run


def test_forwarding_enables_tailscale_ssh_with_roles(gateway, monkeypatch):
    monkeypatch.setattr(gateway, "atomic_write", lambda *a, **k: None)
    sets = []
    monkeypatch.setattr(gateway, "tailscale_command", lambda settings, *args, **k: sets.append(args))
    monkeypatch.setattr(gateway, "run", _forwarding_run([]))
    gateway.configure_forwarding({"backend": "docker", "lan_interface": "eth0", "routes": ["192.168.8.0/24"]})
    assert "--ssh" in sets[0]
    assert "--advertise-exit-node=true" in sets[0]


def test_forwarding_waits_briefly_for_tailscale_chain_after_restart(gateway, monkeypatch):
    monkeypatch.setattr(gateway, "atomic_write", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "tailscale_command", lambda *a, **k: None)
    monkeypatch.setattr(gateway.time, "sleep", lambda seconds: None)
    commands = []
    monkeypatch.setattr(gateway, "run", _forwarding_run(commands, chain_missing_attempts=2))
    gateway.configure_forwarding({"backend": "docker", "lan_interface": "eth0", "routes": ["192.168.8.0/24"]})
    assert sum(argv[1:] == ["-S", "ts-forward"] for argv in commands) >= 3
    assert not any(argv[0] == "nft" for argv in commands)


def test_container_identity_moves_to_native_tailscale_once(gateway, monkeypatch, tmp_path):
    import subprocess
    source = tmp_path / "state/tailscale/tailscaled.state"
    source.parent.mkdir(parents=True)
    source.write_text('{"node":"identity"}')
    native = tmp_path / "native/tailscaled.state"
    unit = tmp_path / "pi-gateway-tailscale.service"
    unit.write_text("[Unit]")
    monkeypatch.setattr(gateway, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(gateway, "NATIVE_STATE", native)
    monkeypatch.setattr(gateway, "LEGACY_TAILSCALE_UNIT", unit)
    calls = []
    monkeypatch.setattr(gateway, "run", lambda argv, **k: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    assert gateway.migrate_container_identity() is True
    assert native.read_text() == '{"node":"identity"}'
    assert native.stat().st_mode & 0o777 == 0o600
    assert not source.exists() and source.with_name("tailscaled.state.migrated").exists()
    assert not unit.exists()
    assert calls.index(["systemctl", "disable", "--now", "pi-gateway-tailscale"]) < calls.index(["systemctl", "stop", "tailscaled"])
    assert gateway.migrate_container_identity() is False


def test_policy_sync_marker_tracks_routes(gateway, monkeypatch, tmp_path):
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    settings = {"routes": ["192.168.8.0/24"]}
    assert gateway.policy_synced(settings) is False
    gateway.mark_policy_synced(settings)
    assert gateway.policy_synced(settings) is True
    assert gateway.policy_synced({"routes": ["192.168.9.0/24"]}) is False


def test_readvertise_withdraws_then_reapplies_roles(gateway, monkeypatch):
    events = []
    monkeypatch.setattr(gateway, "tailscale_command", lambda settings, *args, **k: events.append(args))
    monkeypatch.setattr(gateway, "configure_forwarding", lambda settings: events.append("forwarding"))
    gateway.readvertise({"backend": "docker", "routes": ["192.168.8.0/24"]})
    assert events == [("set", "--advertise-routes=", "--advertise-exit-node=false"), "forwarding"]


def test_self_referencing_fallback_and_bootstrap_entries_are_dropped(gateway, capsys):
    source = adguard_config()
    source["dns"]["fallback_dns"] = ["192.168.1.1", "192.168.8.20", "1.1.1.1"]
    source["dns"]["bootstrap_dns"] = ["9.9.9.10", "127.0.0.1"]
    result = gateway.prepare_adguard_config(source, ["127.0.0.1", "192.168.8.20"])
    assert result["dns"]["fallback_dns"] == ["192.168.1.1", "1.1.1.1"]
    assert result["dns"]["bootstrap_dns"] == ["9.9.9.10"]
    assert source["dns"]["fallback_dns"] == ["192.168.1.1", "192.168.8.20", "1.1.1.1"]
    assert "192.168.8.20" in capsys.readouterr().err


def test_bootstrap_of_only_self_addresses_still_fails(gateway):
    source = adguard_config()
    source["dns"]["bootstrap_dns"] = ["192.168.8.20"]
    with pytest.raises(gateway.GatewayError, match="bootstrap"):
        gateway.prepare_adguard_config(source, ["127.0.0.1", "192.168.8.20"])


def test_system_path_includes_sbin_for_cron_callers(gateway, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    gateway.ensure_system_path()
    assert "/usr/sbin" in gateway.os.environ["PATH"].split(":")


def test_exit_node_preference_persists_and_is_applied(gateway, monkeypatch, tmp_path):
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    assert gateway.exit_node_enabled() is True
    sets = []
    monkeypatch.setattr(gateway, "tailscale_command", lambda settings, *args, **k: sets.append(args))
    gateway.set_exit_node({"routes": []}, False)
    assert gateway.exit_node_enabled() is False
    assert sets == [("set", "--advertise-exit-node=false")]


def test_forwarding_respects_disabled_exit_node(gateway, monkeypatch, tmp_path):
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    (tmp_path / "preferences.json").write_text('{"exit_node": false}')
    monkeypatch.setattr(gateway, "atomic_write", lambda *a, **k: None)
    sets = []
    monkeypatch.setattr(gateway, "tailscale_command", lambda settings, *args, **k: sets.append(args))
    monkeypatch.setattr(gateway, "run", _forwarding_run([]))
    gateway.configure_forwarding({"backend": "docker", "lan_interface": "eth0", "routes": ["192.168.8.0/24"]})
    assert "--advertise-exit-node=false" in sets[0]


def _ts_status():
    return {
        "BackendState": "Running", "Version": "1.106.4-t",
        "Self": {"HostName": "pi", "DNSName": "pi.tail.ts.net.", "TailscaleIPs": ["100.1.1.1"],
                 "Online": True, "Relay": "syd", "Tags": ["tag:pi-gateway"], "PublicKey": "nodekey:secret",
                 "PrimaryRoutes": ["2001:db8::/64"],
                 "AllowedIPs": ["100.1.1.1/32", "192.168.8.0/24", "2001:db8::/64", "0.0.0.0/0", "::/0"]},
        "Peer": {"nodekey:a": {"HostName": "localhost", "DNSName": "phone.tail.ts.net.", "OS": "iOS",
                               "TailscaleIPs": ["100.2.2.2"], "Online": True, "CurAddr": "", "Relay": "syd",
                               "PublicKey": "nodekey:a"},
                 "nodekey:b": {"HostName": "mac", "DNSName": "mac.tail.ts.net.", "OS": "macOS",
                               "TailscaleIPs": ["100.3.3.3"], "Online": False, "CurAddr": "203.0.113.9:41641",
                               "Relay": "syd", "KeyExpiry": "2027-01-01T00:00:00Z"}},
    }


def _ts_run(status, prefs, ping_rc=0):
    import subprocess
    calls = []

    def fake(argv, **kwargs):
        calls.append(list(argv))
        if argv[:3] == ["tailscale", "status", "--json"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(status), "")
        if argv[:3] == ["tailscale", "debug", "prefs"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(prefs), "")
        if argv[:2] == ["tailscale", "ping"]:
            return subprocess.CompletedProcess(argv, ping_rc, "pong from phone (100.2.2.2) via DERP(syd) in 30ms\n", "")
        if argv[:2] == ["tailscale", "netcheck"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "UDP": True, "IPv4": True, "IPv6": False, "MappingVariesByDestIP": True, "UPnP": False,
                "PMP": False, "PCP": True, "PreferredDERP": 5, "GlobalV4": "203.0.113.5:1",
                "RegionLatency": {"5": 15714227, "1": 200000000}}), "")
        pytest.fail(f"unexpected {argv}")
    return fake, calls


def test_tailscale_info_reports_roles_peers_and_no_secrets(gateway, monkeypatch, tmp_path):
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    prefs = {"AdvertiseRoutes": ["0.0.0.0/0", "::/0", "192.168.8.0/24", "2001:db8::/64", "10.9.0.0/24"], "RunSSH": True}
    fake, _ = _ts_run(_ts_status(), prefs)
    monkeypatch.setattr(gateway, "run", fake)
    info = gateway.tailscale_info({"routes": ["192.168.8.0/24", "2001:db8::/64"]})
    assert info["ips"] == ["100.1.1.1"] and info["ssh"] is True and info["key_expiry"] is None
    assert info["exit_node"] == {"preference": True, "advertised": True, "approved": True}
    routes = {r["route"]: r for r in info["routes"]}
    assert routes["192.168.8.0/24"] == {"route": "192.168.8.0/24", "approved": True, "primary": False}
    assert routes["2001:db8::/64"]["primary"] is True
    assert routes["10.9.0.0/24"]["approved"] is False
    peers = {p["name"]: p for p in info["peers"]}
    assert peers["phone"]["connection"] == "relay (syd)"
    assert peers["mac"]["connection"] == "direct" and peers["mac"]["online"] is False
    assert "nodekey" not in json.dumps(info) and "203.0.113.9" not in json.dumps(info)


def test_ping_only_accepts_current_tailnet_peers(gateway, monkeypatch):
    fake, calls = _ts_run(_ts_status(), {})
    monkeypatch.setattr(gateway, "run", fake)
    result = gateway.ping_peer({}, "100.2.2.2")
    assert result["ok"] is True and "pong" in result["output"][0]
    assert ["tailscale", "ping", "-c", "3", "--timeout=5s", "100.2.2.2"] in calls
    for bad in ("100.9.9.9", "8.8.8.8", "-c", "100.2.2.2; reboot"):
        with pytest.raises(gateway.GatewayError):
            gateway.ping_peer({}, bad)


def test_netcheck_summary_converts_latency_and_keeps_known_fields(gateway, monkeypatch):
    fake, _ = _ts_run(_ts_status(), {})
    monkeypatch.setattr(gateway, "run", fake)
    result = gateway.netcheck()
    assert result["preferred_derp_ms"] == 15.7
    assert result["hard_nat"] is True and result["ipv6"] is False
    assert "RegionLatency" not in result


def test_health_does_not_require_exit_node_approval_when_disabled(gateway, monkeypatch, tmp_path):
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    (tmp_path / "preferences.json").write_text('{"exit_node": false}')
    monkeypatch.setattr(gateway, "configure_forwarding", lambda s: None)
    status = {"BackendState": "Running", "Self": {"AllowedIPs": ["192.168.8.0/24"]}}
    monkeypatch.setattr(gateway, "tailscale_status", lambda s: {"enrolled": True, "status": status})
    result = gateway.health({"adguard_supported": False, "backend": "native", "routes": ["192.168.8.0/24"],
                             "unsupported_reason": "No containers."})
    assert result["state"] == "unsupported"


OLD_DIGEST = "adguard/adguardhome@sha256:" + "a" * 64
NEW_DIGEST = "adguard/adguardhome@sha256:" + "b" * 64


def test_adguard_image_pin_defaults_and_rejects_tampering(gateway, monkeypatch, tmp_path):
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path)
    assert gateway.adguard_image() == gateway.ADGUARD_IMAGE
    (tmp_path / "adguard-image").write_text(NEW_DIGEST + "\n")
    assert gateway.adguard_image() == NEW_DIGEST
    assert gateway.container_command("docker", "adguard")[-1] == NEW_DIGEST
    (tmp_path / "adguard-image").write_text("evil/image:latest --privileged")
    assert gateway.adguard_image() == gateway.ADGUARD_IMAGE


def _update_env(gateway, monkeypatch, tmp_path, latest, dns_ok=True):
    import subprocess
    monkeypatch.setattr(gateway, "CONFIG_DIR", tmp_path / "etc")
    monkeypatch.setattr(gateway, "STATE_DIR", tmp_path / "state")
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/adguard-image").write_text(OLD_DIGEST)
    conf = tmp_path / "state/adguard/conf/AdGuardHome.yaml"
    conf.parent.mkdir(parents=True)
    conf.write_text("schema_version: 1\n")
    calls = []

    def fake(argv, **kwargs):
        calls.append(list(argv))
        if argv[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(["docker.io/" + latest]), "")
        if argv[:3] == ["systemctl", "restart", "pi-gateway-adguard"] and not dns_ok \
                and gateway.adguard_image() == NEW_DIGEST:
            conf.write_text("schema_version: 99\n")  # new AdGuard migrated the file
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(gateway, "run", fake)

    def wait():
        if not dns_ok and gateway.adguard_image() == NEW_DIGEST:
            raise gateway.GatewayError("AdGuard DNS health check failed")
    monkeypatch.setattr(gateway, "wait_for_dns", wait)
    settings = {"adguard_supported": True, "backend": "docker", "routes": []}
    return settings, calls, conf


def test_adguard_update_is_noop_when_already_latest(gateway, monkeypatch, tmp_path):
    settings, calls, _ = _update_env(gateway, monkeypatch, tmp_path, OLD_DIGEST)
    assert gateway.update_adguard(settings) is False
    assert ["docker", "pull", "adguard/adguardhome:latest"] in calls
    assert not any(c[:2] == ["systemctl", "restart"] for c in calls)


def test_adguard_update_validates_then_pins_and_restarts(gateway, monkeypatch, tmp_path):
    settings, calls, _ = _update_env(gateway, monkeypatch, tmp_path, NEW_DIGEST)
    assert gateway.update_adguard(settings) is True
    assert gateway.adguard_image() == NEW_DIGEST
    check = next(c for c in calls if "--check-config" in c)
    assert NEW_DIGEST in check
    assert calls.index(check) < calls.index(["systemctl", "restart", "pi-gateway-adguard"])
    assert ["docker", "rmi", OLD_DIGEST] in calls


def test_adguard_update_rolls_back_image_and_config_on_failure(gateway, monkeypatch, tmp_path):
    settings, calls, conf = _update_env(gateway, monkeypatch, tmp_path, NEW_DIGEST, dns_ok=False)
    with pytest.raises(gateway.GatewayError, match="rolled back"):
        gateway.update_adguard(settings)
    assert gateway.adguard_image() == OLD_DIGEST
    assert conf.read_text() == "schema_version: 1\n"
    assert calls.count(["systemctl", "restart", "pi-gateway-adguard"]) == 2
    assert ["docker", "rmi", OLD_DIGEST] not in calls


def test_adguard_update_skips_unsupported_devices(gateway, monkeypatch):
    monkeypatch.setattr(gateway, "run", lambda *a, **k: pytest.fail("must not run"))
    assert gateway.update_adguard({"adguard_supported": False}) is False
