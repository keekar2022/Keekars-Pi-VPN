#!/usr/bin/env python3
# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

"""Root-owned Pi gateway provisioning. Importing this module has no side effects."""

import argparse
import copy
import hashlib
import ipaddress
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence


# Baseline for first install; update-adguard later pins newer digests in CONFIG_DIR/adguard-image.
ADGUARD_IMAGE = "adguard/adguardhome@sha256:bf07bd1fcdc47c4b5878897442d77ff8ed103de9cbe65c6b1d868829bf86d152"
ADGUARD_REPO = "adguard/adguardhome"
ADGUARD_LATEST = ADGUARD_REPO + ":latest"
CONFIG_DIR = Path("/etc/pi-config-ui/gateway")
STATE_DIR = Path("/var/lib/pi-config-ui/gateway")
AUTH_DIR = Path("/run/pi-config-ui-gateway")
MACHINE_ID_PATH = Path("/etc/machine-id")
NATIVE_STATE = Path("/var/lib/tailscale/tailscaled.state")
LEGACY_TAILSCALE_UNIT = Path("/etc/systemd/system/pi-gateway-tailscale.service")


SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class GatewayError(RuntimeError):
    pass


@dataclass
class GatewayPlan:
    backend: str
    lan_interface: str
    routes: list[str]
    adguard_supported: bool
    unsupported_reason: str | None = None


def run(argv: Sequence[str], *, input: str | None = None, check: bool = True,
        timeout: int = 60) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(argv, input=input, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GatewayError(f"Unable to execute {argv[0]}; check installation and connectivity") from exc
    if check and result.returncode:
        raise GatewayError(f"{argv[0]} failed (exit {result.returncode}); check its service journal")
    return result


def supports_platform(manifest: dict, platform: str) -> bool:
    entries = manifest.get("manifests")
    if not isinstance(entries, list) or not entries:
        raise GatewayError("Invalid image manifest; cannot determine platform support")
    architecture, _, variant = platform.partition("/")
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("platform"), dict):
            raise GatewayError("Invalid image manifest platform")
        candidate = entry["platform"]
        if (candidate.get("os") == "linux"
                and candidate.get("architecture") == architecture
                and (not variant or candidate.get("variant") == variant)):
            return True
    return False


def build_plan(facts: dict) -> GatewayPlan:
    if not facts["tun"]:
        raise GatewayError("TUN device /dev/net/tun is required for gateway routing")
    # Tailscale always runs natively; the backend only selects the AdGuard container runtime.
    adguard_ok = (facts["machine"] != "armv6l" and facts["container_supported"]
                  and facts["adguard_image_supported"])
    backend = facts["backend"] if adguard_ok else "native"
    if backend not in ("docker", "podman", "native"):
        raise GatewayError("Unsupported container backend")
    if not facts["native_supported"]:
        raise GatewayError("No supported Tailscale installation is available for this CPU/OS")
    return GatewayPlan(
        backend, facts["lan_interface"], facts["routes"], adguard_ok,
        None if adguard_ok else "Container/Docker Run is not supported on this Pi; AdGuard was not installed.",
    )


def _safe_network(value: str):
    try:
        network = ipaddress.ip_network(value, strict=True)
    except ValueError as exc:
        raise GatewayError("Invalid LAN route") from exc
    if (network.prefixlen == 0 or network.is_loopback or network.is_link_local
            or network.is_multicast or network.is_unspecified):
        raise GatewayError("Unsafe LAN route")
    return network


def select_lan_routes(links: list[dict], addresses: list[dict], routes: list[dict],
                      interface_override: str | None = None,
                      route_override: list[str] | None = None) -> tuple[str, list[str]]:
    physical = {
        link["ifname"] for link in links
        if link.get("link_type") == "ether"
        and not link.get("linkinfo", {}).get("info_kind")
        and not link.get("ifname", "").startswith(("veth", "docker", "virbr", "podman"))
    }
    if interface_override:
        if interface_override not in physical:
            raise GatewayError("LAN interface override is not a physical uplink")
        interface = interface_override
    else:
        uplinks = {route["dev"] for route in routes
                   if route.get("dst", "default") == "default" and route.get("dev") in physical}
        if len(uplinks) != 1:
            raise GatewayError("Ambiguous or missing physical uplink; set GATEWAY_LAN_INTERFACE")
        interface = uplinks.pop()
    connected = set()
    for address in addresses:
        if address.get("ifname") != interface:
            continue
        for item in address.get("addr_info", []):
            if item.get("scope") != "global" or item.get("tentative"):
                continue
            network = ipaddress.ip_network(f'{item["local"]}/{item["prefixlen"]}', strict=False)
            connected.add(str(_safe_network(str(network))))
    selected = route_override if route_override is not None else sorted(connected)
    if not selected:
        raise GatewayError("No connected LAN routes found")
    for value in selected:
        network = _safe_network(value)
        if not any(network.subnet_of(ipaddress.ip_network(parent))
                   for parent in connected if ipaddress.ip_network(parent).version == network.version):
            raise GatewayError("LAN route override is not connected to the selected uplink")
    return interface, list(dict.fromkeys(selected))


def container_command(backend: str, service: str) -> list[str]:
    if backend not in ("docker", "podman") or service != "adguard":
        raise GatewayError("Invalid managed container")
    return [backend, "run", "--rm", "--name=pi-gateway-" + service,
            "--network=host", "--log-driver=journald", "--cap-drop=ALL",
            "--label=au.keekar.pi-gateway=managed",
            "--cap-add=NET_BIND_SERVICE", "--cap-add=CHOWN", "--cap-add=SETUID",
            "--cap-add=SETGID", "--security-opt=no-new-privileges",
            "--volume=" + str(STATE_DIR / "adguard/conf") + ":/opt/adguardhome/conf",
            "--volume=" + str(STATE_DIR / "adguard/work") + ":/opt/adguardhome/work",
            adguard_image()]


def adguard_image() -> str:
    try:
        pinned = (CONFIG_DIR / "adguard-image").read_text().strip()
    except OSError:
        return ADGUARD_IMAGE
    return pinned if re.fullmatch(re.escape(ADGUARD_REPO) + r"@sha256:[0-9a-f]{64}", pinned) else ADGUARD_IMAGE


def migrate_container_identity() -> bool:
    """Move an earlier containerised Tailscale identity to native tailscaled (once)."""
    source = STATE_DIR / "tailscale/tailscaled.state"
    if not source.exists():
        return False
    if NATIVE_STATE.exists():
        raise GatewayError("Both container and native Tailscale identities exist; resolve manually")
    # Graceful stop lets the old daemon remove its firewall rules and frees tailscale0.
    run(["systemctl", "disable", "--now", "pi-gateway-tailscale"], check=False)
    run(["systemctl", "stop", "tailscaled"], check=False)
    NATIVE_STATE.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    atomic_write(NATIVE_STATE, source.read_text())
    source.rename(source.with_name("tailscaled.state.migrated"))
    LEGACY_TAILSCALE_UNIT.unlink(missing_ok=True)
    run(["systemctl", "daemon-reload"])
    return True


def ensure_system_path() -> None:
    # cron runs with PATH=/usr/bin:/bin, which hides sysctl/iptables in /usr/sbin.
    os.environ["PATH"] = SYSTEM_PATH


def exit_node_enabled() -> bool:
    try:
        return json.loads((CONFIG_DIR / "preferences.json").read_text()).get("exit_node") is not False
    except (OSError, ValueError, AttributeError):
        return True


def set_exit_node(settings: dict, enabled: bool) -> None:
    atomic_write(CONFIG_DIR / "preferences.json", json.dumps({"exit_node": bool(enabled)}), 0o644)
    tailscale_command(settings, "set", "--advertise-exit-node=" + str(bool(enabled)).lower())


def _text(value, limit: int = 253) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _tailscale_json(settings: dict, *args: str) -> dict:
    try:
        data = json.loads(tailscale_command(settings, *args, timeout=15).stdout)
    except json.JSONDecodeError as exc:
        raise GatewayError("Tailscale returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise GatewayError("Tailscale returned an unexpected response")
    return data


def tailscale_info(settings: dict) -> dict:
    """Display-safe status: no node keys, endpoints or auth URLs."""
    status = _tailscale_json(settings, "status", "--json")
    prefs = _tailscale_json(settings, "debug", "prefs")
    me = status.get("Self") or {}
    approved = set(me.get("AllowedIPs") or [])
    primary = set(me.get("PrimaryRoutes") or [])
    advertised = [r for r in prefs.get("AdvertiseRoutes") or [] if isinstance(r, str)]
    exits = {"0.0.0.0/0", "::/0"}
    peers = []
    for peer in list((status.get("Peer") or {}).values())[:200]:
        if not isinstance(peer, dict):
            continue
        name = _text(peer.get("DNSName")).split(".")[0] or _text(peer.get("HostName"))
        relay = _text(peer.get("Relay"), 16)
        connection = "direct" if peer.get("CurAddr") else f"relay ({relay})" if relay else "unknown"
        peers.append({"name": name, "os": _text(peer.get("OS"), 32), "online": peer.get("Online") is True,
                      "ips": [ip for ip in peer.get("TailscaleIPs") or [] if isinstance(ip, str)][:4],
                      "connection": connection, "exit_node_option": peer.get("ExitNodeOption") is True})
    return {
        "backend_state": _text(status.get("BackendState"), 32), "version": _text(status.get("Version"), 64),
        "hostname": _text(me.get("HostName")), "dns_name": _text(me.get("DNSName")).rstrip("."),
        "ips": [ip for ip in me.get("TailscaleIPs") or [] if isinstance(ip, str)][:4],
        "online": me.get("Online") is True, "relay": _text(me.get("Relay"), 16),
        "tags": [t for t in me.get("Tags") or [] if isinstance(t, str)][:10],
        "key_expiry": _text(me.get("KeyExpiry"), 64) or None, "ssh": prefs.get("RunSSH") is True,
        "exit_node": {"preference": exit_node_enabled(), "advertised": exits <= set(advertised),
                      "approved": exits <= approved},
        "routes": [{"route": r, "approved": r in approved, "primary": r in primary}
                   for r in advertised if r not in exits],
        "peers": sorted(peers, key=lambda p: (not p["online"], p["name"])),
    }


def ping_peer(settings: dict, address: str) -> dict:
    try:
        target = str(ipaddress.ip_address(address))
    except ValueError:
        raise GatewayError("Ping target must be a tailnet peer address") from None
    status = _tailscale_json(settings, "status", "--json")
    known = {ip for peer in (status.get("Peer") or {}).values() if isinstance(peer, dict)
             for ip in peer.get("TailscaleIPs") or []}
    if target not in known:
        raise GatewayError("Ping target must be a tailnet peer address")
    result = tailscale_command(settings, "ping", "-c", "3", "--timeout=5s", target, check=False, timeout=30)
    lines = [line[:200] for line in (result.stdout + result.stderr).splitlines() if line.strip()][:10]
    return {"ok": result.returncode == 0, "output": lines}


def netcheck() -> dict:
    result = run(["tailscale", "netcheck", "--format=json"], timeout=40)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GatewayError("netcheck returned invalid JSON") from exc
    region = data.get("PreferredDERP")
    latency = (data.get("RegionLatency") or {}).get(str(region))
    return {
        "udp": data.get("UDP") is True, "ipv4": data.get("IPv4") is True, "ipv6": data.get("IPv6") is True,
        "hard_nat": data.get("MappingVariesByDestIP") is True,
        "port_mapping": [n for n in ("UPnP", "PMP", "PCP") if data.get(n) is True],
        "public_ipv4": _text(data.get("GlobalV4"), 64).rsplit(":", 1)[0],
        "preferred_derp": region if isinstance(region, int) else None,
        "preferred_derp_ms": round(latency / 1e6, 1) if isinstance(latency, (int, float)) else None,
    }


def policy_synced(settings: dict) -> bool:
    marker = CONFIG_DIR / "policy.json"
    if not marker.exists():
        return False
    try:
        data = json.loads(marker.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return data == {"version": 1, "routes": sorted(settings["routes"])}


def mark_policy_synced(settings: dict) -> None:
    atomic_write(CONFIG_DIR / "policy.json",
                 json.dumps({"version": 1, "routes": sorted(settings["routes"])}), 0o644)


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".gateway-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_json(path: Path) -> dict:
    if path.stat().st_size > 65536:
        raise GatewayError("Gateway state exceeds its size limit")
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise GatewayError("Invalid gateway state")
    return data


def config() -> dict:
    return read_json(CONFIG_DIR / "config.json")


def write_status(state: str, message: str, *, dns: str = "unchanged") -> dict:
    status = {"state": state, "message": message, "dns": dns,
              "checked_at": datetime.now(timezone.utc).isoformat()}
    atomic_write(CONFIG_DIR / "status.json", json.dumps(status), 0o644)
    return status


def prepare_adguard_config(source: dict, bind_hosts: list[str]) -> dict:
    if not isinstance(source, dict) or not source.get("users"):
        raise GatewayError("AdGuard input must contain an existing configuration with user records")
    result = copy.deepcopy(source)
    for section in ("dns", "http", "dhcp"):
        if section in result and not isinstance(result[section], dict):
            raise GatewayError("Invalid AdGuard configuration section: " + section)
        result.setdefault(section, {})
    dns = result["dns"]
    if (result.get("tls", {}).get("enabled")
            or result["http"].get("pprof", {}).get("enabled")
            or dns.get("dnscrypt_config", {}).get("enabled")):
        raise GatewayError("Additional AdGuard listeners need explicit portability/firewall review")
    allowed = dns.get("allowed_clients") or []
    disallowed = dns.get("disallowed_clients") or []
    try:
        if allowed and any(not any(ipaddress.ip_address(host) in ipaddress.ip_network(rule, strict=False)
                                   for rule in allowed) for host in bind_hosts):
            raise GatewayError("AdGuard allowed client restrictions need review for this site and Tailscale")
        if any(ipaddress.ip_address(host) in ipaddress.ip_network(rule, strict=False)
               for host in bind_hosts for rule in disallowed):
            raise GatewayError("AdGuard disallowed client restrictions prevent gateway DNS")
    except (ValueError, TypeError) as exc:
        raise GatewayError("AdGuard client restrictions require manual portability review") from exc
    # Configs imported from another resolver may list this Pi as a fallback; that would only loop here.
    own = set(bind_hosts) | {"127.0.0.1", "::1", "localhost"}
    for key in ("bootstrap_dns", "fallback_dns"):
        entries = dns.get(key)
        if isinstance(entries, list):
            dropped = [entry for entry in entries if isinstance(entry, str) and entry.strip("[]") in own]
            if dropped:
                dns[key] = [entry for entry in entries if entry not in dropped]
                print(f"AdGuard {key}: dropped this Pi's own address(es) {', '.join(dropped)}", file=sys.stderr)
    hostname_upstream = False
    for key in ("upstream_dns", "bootstrap_dns", "fallback_dns"):
        for upstream in dns.get(key) or []:
            if not isinstance(upstream, str):
                raise GatewayError("Invalid AdGuard upstream setting")
            destination = upstream.split("]", 1)[-1] if upstream.startswith("[/") else upstream
            try:
                try:
                    host = str(ipaddress.ip_address(destination))
                except ValueError:
                    host = urllib.parse.urlsplit(destination if "://" in destination else "//" + destination).hostname
            except ValueError as exc:
                raise GatewayError("Invalid AdGuard upstream endpoint") from exc
            if host in ("127.0.0.1", "::1", "localhost", "", None) or host in bind_hosts:
                raise GatewayError("AdGuard upstream/bootstrap resolver loop; review upstream settings")
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if key == "bootstrap_dns":
                    raise GatewayError("AdGuard bootstrap DNS must use independent IP addresses") from None
                hostname_upstream = True
    if hostname_upstream and not dns.get("bootstrap_dns"):
        raise GatewayError("Hostname upstreams require independent bootstrap DNS before host DNS cutover")
    dns["bind_hosts"] = list(dict.fromkeys(bind_hosts))
    dns["port"] = 53
    result["http"]["address"] = "0.0.0.0:30005"
    result["dhcp"]["enabled"] = False
    return result


def input_rules(binary: str, interface: str, routes: list[str]) -> list[list[str]]:
    rules = []
    for protocol, ports in (("udp", "53"), ("tcp", "53,30005")):
        match = ["-p", protocol, "-m", "multiport", "--dports", ports]
        for device in ("lo", "tailscale0"):
            rules.append([binary, "-A", "CHAIN", "-i", device] + match + ["-j", "ACCEPT"])
        for route in routes:
            rules.append([binary, "-A", "CHAIN", "-i", interface, "-s", route] + match + ["-j", "ACCEPT"])
    for protocol, port in (("udp", "53"), ("tcp", "53"), ("tcp", "30005")):
        rules.append([binary, "-A", "CHAIN", "-p", protocol, "--dport", port, "-j", "DROP"])
    rules.append([binary, "-A", "CHAIN", "-j", "RETURN"])
    return rules


def protect_listeners(settings: dict) -> None:
    for binary, version in (("iptables", 4), ("ip6tables", 6)):
        if version == 6 and not Path("/proc/net/if_inet6").exists():
            continue
        routes = [r for r in settings["routes"] if ipaddress.ip_network(r).version == version]
        rules = input_rules(binary, settings["lan_interface"], routes)
        chain = "PGI_" + hashlib.sha256(json.dumps(rules).encode()).hexdigest()[:12]
        if run([binary, "-S", chain], check=False).returncode:
            run([binary, "-N", chain])
            for rule in rules:
                run([chain if arg == "CHAIN" else arg for arg in rule])
        jump = ["-m", "comment", "--comment", "pi-gateway-input", "-j", chain]
        prioritize_jump(binary, "INPUT", jump)
        for line in run([binary, "-S", "INPUT"]).stdout.splitlines():
            parts = shlex.split(line)
            if "pi-gateway-input" in parts and parts[-1] != chain:
                run([binary, "-D"] + parts[1:])
                old = parts[-1]
                if re.fullmatch(r"PGI_[a-f0-9]{12}", old):
                    for old_line in run([binary, "-S", old]).stdout.splitlines():
                        old_parts = shlex.split(old_line)
                        if old_parts[:2] == ["-A", old]:
                            run([binary, "-D"] + old_parts[1:])
                    run([binary, "-X", old])


def prioritize_jump(binary: str, parent: str, jump: list[str]) -> None:
    rules = [shlex.split(line)[2:] for line in run([binary, "-S", parent]).stdout.splitlines()
             if line.startswith("-A " + parent + " ")]
    if rules and rules[0] == jump:
        return
    if not run([binary, "-C", parent] + jump, check=False).returncode:
        run([binary, "-D", parent] + jump)
    run([binary, "-I", parent, "1"] + jump)


def dns_healthy() -> bool:
    for transport in ("+notcp", "+tcp"):
        response = run(["dig", "@127.0.0.1", "example.com", "A", transport,
                        "+time=3", "+tries=1", "+noall", "+comments", "+answer"], check=False)
        if response.returncode or "status: NOERROR" not in response.stdout or not re.search(
                r"\sIN\s+A\s+(?!0\.0\.0\.0\b)\d", response.stdout):
            return False
    return True


def check_dns_health() -> dict:
    # AdGuard serves LAN/tailnet clients only; the Pi's own resolvers are fixed by deploy.sh.
    if not dns_healthy():
        return {"state": "degraded", "message": "AdGuard is not answering DNS for clients; this Pi's own DNS is unaffected."}
    return {"state": "healthy", "message": "AdGuard DNS is answering for clients."}


def tailscale_command(settings: dict, *args: str, check: bool = True, timeout: int = 60):
    return run(["tailscale", *args], check=check, timeout=timeout)


def tailscale_status(settings: dict) -> dict:
    response = tailscale_command(settings, "status", "--json", check=False, timeout=5)
    if not response.stdout:
        raise GatewayError("Tailscale daemon is unavailable; refusing unnecessary re-enrollment")
    try:
        status = json.loads(response.stdout)
    except json.JSONDecodeError as exc:
        raise GatewayError("Tailscale returned invalid status") from exc
    if not isinstance(status, dict) or status.get("BackendState") not in {"Running", "NeedsLogin", "NeedsMachineAuth", "Starting", "Stopped", "NoState"}:
        raise GatewayError("Tailscale daemon returned an unknown state")
    if status["BackendState"] not in {"Running", "NeedsLogin", "NoState"}:
        raise GatewayError("Tailscale daemon needs approval/startup recovery; refusing re-enrollment")
    return {"enrolled": status["BackendState"] == "Running",
            "device_id": MACHINE_ID_PATH.read_text().strip(), "status": status,
            "policy_synced": policy_synced(settings), "routes": settings["routes"]}


def wait_for_tailscale(settings: dict) -> None:
    for _ in range(60):
        if tailscale_command(settings, "status", "--json", check=False).stdout:
            return
        time.sleep(2)
    raise GatewayError("Tailscale daemon did not become ready; inspect the gateway service journal")


def enroll_device(settings: dict, key: str) -> None:
    if not re.fullmatch(r"tskey-auth-[A-Za-z0-9-]+", key):
        raise GatewayError("Invalid enrollment key input")
    AUTH_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = AUTH_DIR / "enrollment.key"
    atomic_write(path, key)
    try:
        tailscale_command(settings, "up", "--auth-key=file:" + str(path),
                          "--accept-dns=false", *route_acceptance_flags(), "--advertise-tags=tag:pi-gateway")
        if not tailscale_status(settings)["enrolled"]:
            raise GatewayError("Tailscale enrollment is pending or failed; check device approval")
    finally:
        path.unlink(missing_ok=True)


def route_acceptance_flags() -> list[str]:
    # The opt-in routing service owns acceptance and installs overlap guards first.
    return [] if (CONFIG_DIR / "remote-routing.json").exists() else ["--accept-routes=false"]


def configure_forwarding(settings: dict) -> None:
    interface = settings["lan_interface"]
    # Tailscale's connmark-based reverse-path workaround needs this host setting.
    forwarding = "net.ipv4.ip_forward=1\nnet.ipv4.conf.all.src_valid_mark=1\n"
    if Path("/proc/net/if_inet6").exists():
        forwarding += f"net.ipv6.conf.{interface}.accept_ra=2\nnet.ipv6.conf.all.forwarding=1\n"
    atomic_write(Path("/etc/sysctl.d/91-pi-gateway.conf"), forwarding, 0o644)
    run(["sysctl", "-p", "/etc/sysctl.d/91-pi-gateway.conf"])
    tailscale_command(settings, "set", "--accept-dns=false", *route_acceptance_flags(),
                      "--advertise-exit-node=" + str(exit_node_enabled()).lower(),
                      "--advertise-routes=" + ",".join(settings["routes"]),
                      "--snat-subnet-routes=true", "--exit-node=", "--ssh")
    # Keep Tailscale's own marking/SNAT chain ahead of a runtime's FORWARD drop.
    for binary in ("iptables", "ip6tables"):
        if binary == "ip6tables" and not Path("/proc/net/if_inet6").exists():
            continue
        for _ in range(15):
            if not run([binary, "-S", "ts-forward"], check=False).returncode:
                break
            time.sleep(2)
        else:
            raise GatewayError("Tailscale forwarding chain missing; check kernel/network configuration")
        jump = ["-m", "comment", "--comment", "pi-gateway-forward", "-j", "ts-forward"]
        prioritize_jump(binary, "FORWARD", jump)


def readvertise(settings: dict) -> None:
    # Auto-approvers are not retroactive: withdraw pending routes so the re-advertisement is approved.
    tailscale_command(settings, "set", "--advertise-routes=", "--advertise-exit-node=false")
    configure_forwarding(settings)


def local_bind_hosts(settings: dict) -> list[str]:
    deadline = time.monotonic() + 60
    for _ in range(30):
        if time.monotonic() >= deadline:
            break
        try:
            identity = tailscale_status(settings)
        except GatewayError:
            time.sleep(2)
            continue
        expected = set(identity.get("status", {}).get("Self", {}).get("TailscaleIPs") or [])
        addresses = json.loads(run(["ip", "-j", "address", "show"], timeout=5).stdout)
        lan, tail = [], []
        for item in addresses:
            hosts = [address["local"] for address in item.get("addr_info", [])
                     if address.get("scope") == "global" and not address.get("tentative")
                     and "tentative" not in address.get("flags", [])]
            if item.get("ifname") == settings["lan_interface"]:
                lan.extend(hosts)
            elif item.get("ifname") == "tailscale0":
                tail.extend(hosts)
        if identity["enrolled"] and lan and expected and expected.issubset(tail):
            return list(dict.fromkeys(["127.0.0.1"] + lan + tail))
        time.sleep(2)
    raise GatewayError("LAN/Tailscale DNS listener addresses did not become ready; service will retry")


def load_yaml(path: Path) -> dict:
    import yaml
    if path.stat().st_size > 2 * 1024 * 1024:
        raise GatewayError("Private AdGuard input exceeds 2 MiB")
    try:
        result = yaml.safe_load(path.read_text())
    except (yaml.YAMLError, UnicodeError) as exc:
        raise GatewayError("Invalid private AdGuard YAML; contents withheld") from None
    if not isinstance(result, dict):
        raise GatewayError("AdGuard YAML must be a mapping")
    return result


def save_yaml(path: Path, data: dict) -> None:
    import yaml
    atomic_write(path, yaml.safe_dump(data, sort_keys=False))


def check_listener_conflicts(bind_hosts: list[str]) -> None:
    for line in run(["ss", "-H", "-lnut"]).stdout.splitlines():
        parts = line.split()
        if len(parts) < 5 or ":" not in parts[4]:
            continue
        host, port = parts[4].rsplit(":", 1)
        host = host.strip("[]").split("%", 1)[0]
        if port == "30005" or (port == "53" and host in {"*", "0.0.0.0", "::", *bind_hosts}):
            raise GatewayError("DNS/admin port conflict; existing DNS services were not changed")


def wait_for_dns() -> None:
    for _ in range(30):
        if dns_healthy():
            return
        time.sleep(2)
    raise GatewayError("AdGuard DNS health check failed; review site-specific upstreams and client restrictions")


def configure_adguard(settings: dict, source: Path | None, replace: bool = False) -> None:
    if not settings["adguard_supported"]:
        suffix = " Tailscale is running natively."
        write_status("unsupported", settings["unsupported_reason"] + suffix)
        print(settings["unsupported_reason"])
        return
    target = STATE_DIR / "adguard/conf/AdGuardHome.yaml"
    if target.exists() and not replace:
        print("Existing AdGuard configuration and data preserved.")
        run(["systemctl", "enable", "--now", "pi-gateway-adguard"])
        wait_for_dns()
        return
    if source is None or not source.is_file():
        raise GatewayError("Provide ADGUARD_CONFIG pointing to the private YAML for first installation")
    data = prepare_adguard_config(load_yaml(source), local_bind_hosts(settings))
    backup = target.with_name("AdGuardHome.yaml.backup-" + str(time.time_ns())) if target.exists() else None
    run(["systemctl", "stop", "pi-gateway-adguard"])
    if backup:
        shutil.copy2(target, backup)
    try:
        check_listener_conflicts(local_bind_hosts(settings))
        save_yaml(target, data)
        check_adguard_config(settings, adguard_image())
        run(["systemctl", "enable", "--now", "pi-gateway-adguard"])
        wait_for_dns()
    except GatewayError:
        run(["systemctl", "stop", "pi-gateway-adguard"])
        if backup:
            shutil.copy2(backup, target)
            run(["systemctl", "start", "pi-gateway-adguard"])
        else:
            target.unlink(missing_ok=True)
        raise


def check_adguard_config(settings: dict, image: str) -> None:
    check = container_command(settings["backend"], "adguard")[:-1]
    check += ["--entrypoint=/opt/adguardhome/AdGuardHome", image, "--check-config",
              "--config", "/opt/adguardhome/conf/AdGuardHome.yaml",
              "--work-dir", "/opt/adguardhome/work"]
    run(check)


def update_adguard(settings: dict) -> bool:
    """Move AdGuard to the newest published image; roll back image and config if it is unhealthy."""
    if not settings.get("adguard_supported"):
        return False
    backend, current = settings["backend"], adguard_image()
    run([backend, "pull", ADGUARD_LATEST], timeout=900)
    digests = json.loads(run([backend, "image", "inspect", "--format", "{{json .RepoDigests}}",
                              ADGUARD_LATEST]).stdout or "[]")
    pattern = re.escape(ADGUARD_REPO) + r"@sha256:[0-9a-f]{64}"
    latest = next((m.group(0) for d in digests or [] if (m := re.search(pattern, d))), None)
    if latest is None:
        raise GatewayError("Could not resolve the latest AdGuard image digest")
    if latest == current:
        print(f"AdGuard already on the latest image ({current.rsplit(':', 1)[1][:12]}).")
        return False
    target = STATE_DIR / "adguard/conf/AdGuardHome.yaml"
    backup = target.with_name("AdGuardHome.yaml.pre-update")
    shutil.copy2(target, backup)
    check_adguard_config(settings, latest)
    atomic_write(CONFIG_DIR / "adguard-image", latest + "\n", 0o644)
    try:
        run(["systemctl", "restart", "pi-gateway-adguard"])
        wait_for_dns()
    except GatewayError as exc:
        atomic_write(CONFIG_DIR / "adguard-image", current + "\n", 0o644)
        run(["systemctl", "stop", "pi-gateway-adguard"], check=False)
        shutil.copy2(backup, target)
        run(["systemctl", "restart", "pi-gateway-adguard"])
        wait_for_dns()
        raise GatewayError("AdGuard update failed health checks; rolled back to the previous image") from exc
    run([backend, "rmi", current], check=False)
    print(f"AdGuard updated to {latest.rsplit(':', 1)[1][:12]}; previous configuration kept at {backup.name}.")
    return True


def reconcile_adguard_listeners(settings: dict) -> None:
    target = STATE_DIR / "adguard/conf/AdGuardHome.yaml"
    desired = local_bind_hosts(settings)
    current = load_yaml(target)
    if set(current.get("dns", {}).get("bind_hosts") or []) != set(desired):
        configure_adguard(settings, target, replace=True)


def probe(interface: str | None = None, routes: list[str] | None = None) -> dict:
    links = json.loads(run(["ip", "-j", "-d", "link", "show"]).stdout)
    addresses = json.loads(run(["ip", "-j", "address", "show"]).stdout)
    route_data = json.loads(run(["ip", "-j", "route", "show", "default"]).stdout)
    route_data += json.loads(run(["ip", "-j", "-6", "route", "show", "default"]).stdout)
    interface, selected = select_lan_routes(links, addresses, route_data, interface, routes)
    os_release = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            os_release[key] = value.strip('"')
    machine = platform.machine()
    if os_release.get("ID") not in ("debian", "raspbian", "ubuntu", "armbian"):
        raise GatewayError("Unsupported base OS; Debian/Raspberry Pi OS/Armbian required")
    codename = os_release.get("VERSION_CODENAME", "")
    if not re.fullmatch("[a-z]+", codename):
        raise GatewayError("OS release has no supported repository codename")
    if not re.fullmatch("[a-zA-Z0-9_-]+", interface):
        raise GatewayError("Unsafe physical interface name")
    backend = "docker" if shutil.which("docker") else "podman" if shutil.which("podman") else "docker"
    return {"machine": machine, "architecture": run(["dpkg", "--print-architecture"]).stdout.strip(),
            "os_id": os_release["ID"], "codename": codename, "tun": Path("/dev/net/tun").exists(),
            "backend": backend, "container_supported": machine in ("aarch64", "armv7l", "x86_64"),
            "native_supported": machine in ("armv6l", "armv7l", "aarch64", "x86_64"),
            "adguard_image_supported": False,
            "lan_interface": interface, "routes": selected}


def prepare(args) -> None:
    CONFIG_DIR.mkdir(parents=True, mode=0o755, exist_ok=True)
    STATE_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    AUTH_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    existing = config() if (CONFIG_DIR / "config.json").exists() else None
    if not existing and (shutil.which("tailscale") or Path("/var/lib/tailscale/tailscaled.state").exists()):
        raise GatewayError("Unmanaged native Tailscale exists; explicit migration is required")
    facts = probe(args.lan_interface, args.routes.split(",") if args.routes else None)
    if not facts["tun"]:
        run(["modprobe", "tun"], check=False)
        facts["tun"] = Path("/dev/net/tun").exists()
    if facts["container_supported"]:
        backend = facts["backend"]
        if not shutil.which(backend):
            if args.skip_deps:
                raise GatewayError("--skip-deps: install a supported container runtime first")
            run(["apt-get", "update"], timeout=300)
            package = "docker.io"
            candidate = run(["apt-cache", "policy", package]).stdout
            if not re.search(r"Candidate:\s+(?!\(none\))\S+", candidate):
                facts["container_supported"] = False
            else:
                run(["apt-get", "install", "-y", "--no-install-recommends", package], timeout=600)
        if facts["container_supported"]:
            if backend == "docker":
                run(["systemctl", "enable", "--now", "docker"])
            info = json.loads(run([backend, "info", "--format", "{{json .}}"]).stdout)
            if backend == "podman" and info.get("host", {}).get("security", {}).get("rootless"):
                raise GatewayError("Rootless Podman cannot provide the requested host gateway")
            image_platform = {"aarch64": "arm64", "armv7l": "arm/v7", "x86_64": "amd64"}[facts["machine"]]
            manifest = json.loads(run([backend, "manifest", "inspect", adguard_image()], timeout=180).stdout)
            facts["adguard_image_supported"] = supports_platform(manifest, image_platform)
    plan = build_plan(facts)
    if existing and existing["backend"] != plan.backend:
        raise GatewayError("Gateway backend changed; explicit identity migration is required")
    # Reject existing tunnel routes that could take traffic away from this LAN.
    allowed = run(["wg", "show", "all", "allowed-ips"]).stdout
    for value in re.findall(r"[0-9a-fA-F:.]+/\d+", allowed):
        candidate = ipaddress.ip_network(value, strict=False)
        if any(candidate.version == ipaddress.ip_network(route).version
               and candidate.overlaps(ipaddress.ip_network(route)) for route in plan.routes):
            raise GatewayError("Existing WireGuard AllowedIPs overlap the LAN; resolve without changing client tunnels")
    migrate_container_identity()
    if not shutil.which("tailscale"):
        if args.skip_deps:
            raise GatewayError("--skip-deps: native Tailscale is required")
        distro = "raspbian" if facts["os_id"] == "raspbian" else "debian"
        base = f'https://pkgs.tailscale.com/stable/{distro}/{facts["codename"]}'
        key_path = Path("/usr/share/keyrings/tailscale-archive-keyring.gpg")
        try:
            with urllib.request.urlopen(base + ".noarmor.gpg", timeout=30) as response:
                key = response.read(65536)
        except (urllib.error.URLError, TimeoutError) as exc:
            raise GatewayError("Unable to fetch the official Tailscale package signing key") from exc
        key_path.write_bytes(key)
        key_path.chmod(0o644)
        atomic_write(Path("/etc/apt/sources.list.d/tailscale.list"),
                     f"deb [signed-by={key_path}] https://pkgs.tailscale.com/stable/{distro} {facts['codename']} main\n", 0o644)
        run(["apt-get", "update"], timeout=300)
        run(["apt-get", "install", "-y", "--no-install-recommends", "tailscale"], timeout=600)
    if plan.adguard_supported:
        try:
            __import__("yaml")
        except ImportError:
            if args.skip_deps:
                raise GatewayError("--skip-deps: install python3-yaml first") from None
            run(["apt-get", "install", "-y", "--no-install-recommends", "python3-yaml"], timeout=300)
    for service in ("adguard/conf", "adguard/work"):
        (STATE_DIR / service).mkdir(parents=True, mode=0o700, exist_ok=True)
    settings = asdict(plan)
    atomic_write(CONFIG_DIR / "config.json", json.dumps(settings))
    shutil.copyfile(Path(__file__).with_name("pi-gateway-adguard.service"),
                    Path("/etc/systemd/system/pi-gateway-adguard.service"))
    run(["systemctl", "daemon-reload"])
    if plan.adguard_supported:
        run([plan.backend, "pull", adguard_image()], timeout=600)
    protect_listeners(settings) if plan.adguard_supported else None
    run(["systemctl", "enable", "--now", "tailscaled"])
    wait_for_tailscale(settings)
    write_status("pending-approval", "Gateway prepared; enrollment and route approval must be verified.")
    print(json.dumps({"device_id": MACHINE_ID_PATH.read_text().strip(),
                      "adguard_supported": plan.adguard_supported, "backend": plan.backend}))


def health(settings: dict) -> dict:
    if not tailscale_status(settings)["enrolled"]:
        return write_status("degraded", "Tailscale is not connected; inspect enrollment and connectivity.")
    configure_forwarding(settings)
    if settings["adguard_supported"]:
        protect_listeners(settings)
        reconcile_adguard_listeners(settings)
        dns = check_dns_health()
        if dns["state"] != "healthy":
            return write_status(dns["state"], dns["message"], dns="unfiltered")
    status = tailscale_status(settings)["status"]
    approved = set(status.get("Self", {}).get("AllowedIPs") or [])
    wanted = set(settings["routes"]) | ({"0.0.0.0/0", "::/0"} if exit_node_enabled() else set())
    unsupported = ""
    if not settings["adguard_supported"]:
        suffix = " Tailscale is running natively."
        unsupported = settings["unsupported_reason"] + suffix + " "
    if not wanted.issubset(approved):
        return write_status("pending-approval", unsupported + "Tailscale connected; confirm subnet/exit-node approval and client selection.",
                            dns="filtered" if settings["adguard_supported"] else "unchanged")
    if not settings["adguard_supported"]:
        return write_status("unsupported", unsupported.strip())
    return write_status("healthy", "Gateway services and DNS checks passed; remote client checks are still required.", dns="filtered")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["probe", "prepare", "tailscale-status", "enroll",
                                         "configure-adguard", "stage-config", "health", "verify",
                                         "run-container", "stop-container", "readvertise",
                                         "policy-synced", "tailscale-info", "exit-node", "ping",
                                         "netcheck", "update-adguard"])
    parser.add_argument("service", nargs="?", choices=["adguard"])
    parser.add_argument("--lan-interface")
    parser.add_argument("--routes")
    parser.add_argument("--skip-deps", action="store_true")
    parser.add_argument("--replace-config", action="store_true")
    parser.add_argument("--config-file", type=Path)
    parser.add_argument("--state", choices=["on", "off"])
    parser.add_argument("--peer", default="")
    args = parser.parse_args()
    ensure_system_path()
    if os.geteuid() != 0:
        parser.error("this helper must run as root")
    try:
        if args.action == "probe":
            print(json.dumps(probe(args.lan_interface, args.routes.split(",") if args.routes else None)))
        elif args.action == "prepare":
            prepare(args)
        elif args.action == "stage-config":
            AUTH_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
            contents = sys.stdin.read(2 * 1024 * 1024 + 1)
            if len(contents) > 2 * 1024 * 1024:
                raise GatewayError("Private configuration exceeds 2 MiB")
            atomic_write(AUTH_DIR / "AdGuardHome.yaml", contents)
        else:
            settings = config()
            if args.action == "tailscale-status":
                print(json.dumps(tailscale_status(settings)))
            elif args.action == "enroll":
                enroll_device(settings, sys.stdin.read(1024).strip())
            elif args.action == "readvertise":
                readvertise(settings)
            elif args.action == "policy-synced":
                mark_policy_synced(settings)
            elif args.action == "tailscale-info":
                print(json.dumps(tailscale_info(settings)))
            elif args.action == "exit-node":
                if args.state is None:
                    raise GatewayError("--state on|off is required")
                set_exit_node(settings, args.state == "on")
            elif args.action == "ping":
                print(json.dumps(ping_peer(settings, args.peer)))
            elif args.action == "netcheck":
                print(json.dumps(netcheck()))
            elif args.action == "update-adguard":
                update_adguard(settings)
            elif args.action == "configure-adguard":
                try:
                    configure_forwarding(settings)
                    configure_adguard(settings, args.config_file, args.replace_config)
                finally:
                    (AUTH_DIR / "AdGuardHome.yaml").unlink(missing_ok=True)
            elif args.action in ("health", "verify"):
                status = health(settings)
                print(json.dumps(status))
                if status["state"] == "degraded":
                    return 1
            elif args.action == "run-container":
                if args.service != "adguard" or settings["backend"] == "native":
                    raise GatewayError("Invalid managed container service/backend")
                target = STATE_DIR / "adguard/conf/AdGuardHome.yaml"
                save_yaml(target, prepare_adguard_config(load_yaml(target), local_bind_hosts(settings)))
                protect_listeners(settings)
                argv = container_command(settings["backend"], args.service)
                os.execvp(argv[0], argv)
            elif args.action == "stop-container":
                if args.service != "adguard" or settings["backend"] == "native":
                    raise GatewayError("Invalid managed container service/backend")
                run([settings["backend"], "stop", "--time=15", "pi-gateway-" + args.service])
    except (GatewayError, OSError, ValueError, ImportError) as exc:
        message = str(exc) if isinstance(exc, GatewayError) else "Gateway operation failed; check dependencies and root-owned configuration"
        if args.action in ("stage-config", "configure-adguard"):
            (AUTH_DIR / "AdGuardHome.yaml").unlink(missing_ok=True)
        print("ERROR: " + message, file=sys.stderr)
        if CONFIG_DIR.exists():
            write_status("failed", message)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
