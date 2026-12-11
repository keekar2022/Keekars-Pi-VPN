#!/usr/bin/env python3
# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

"""Bounded, read-only VPN checks; export no credentials or peer inventories."""

import argparse
import ipaddress
import json
import logging
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from pi_remote_routing import validate_config


LOG = logging.getLogger("pi-vpn-health")
OUTPUT = Path("/run/pi-vpn-health/status.json")
CONFIG = Path("/etc/pi-config-ui/vpn-health.json")
ROUTING_CONFIG = Path("/etc/pi-config-ui/gateway/remote-routing.json")
ROUTING_STATUS = Path("/run/pi-remote-routing/status.json")


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def run(argv: list[str]) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("vpn_command_unavailable command=%s error_type=%s", argv[0], type(exc).__name__)
        return None


def probe(argv: list[str]) -> bool | None:
    result = run(argv)
    if result is None:
        return None
    if result.returncode:
        LOG.warning("vpn_probe_failed command=%s exit=%s", argv[0], result.returncode)
    return result.returncode == 0 if result.returncode in (0, 1) else None


def validate_target(config: dict, target: str) -> str:
    if target:
        address = ipaddress.IPv4Address(target)
        if not config or not any(address in ipaddress.ip_network(p) for p in config["prefixes"]):
            raise ValueError("VPN probe target must be inside a configured remote prefix")
        return str(address)
    return ""


def collect(config: dict, routing: dict, target: str, previous: dict, *, now: float) -> dict:
    if config:
        config = validate_config(config, [])
    target = validate_target(config, target)

    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
    result = {
        "sampled_at": now, "vpn_checked_at": stamp,
        "tailscale_state": None, "tailscale_peer_reachable": None,
        "vpn_monitor_fresh": None, "vpn_active_path": None,
        "wireguard_up": None, "vpn_target": target or None,
        "tailscale_remote_reachable": None, "wireguard_remote_reachable": None,
    }
    status = run(["tailscale", "status", "--json"])
    if status is not None and status.returncode == 0:
        backend = json.loads(status.stdout)
        if not isinstance(backend, dict):
            raise ValueError("Invalid Tailscale status object")
        result["tailscale_state"] = backend.get("BackendState")
    elif status is not None:
        LOG.warning("vpn_status_failed command=tailscale exit=%s", status.returncode)

    if config:
        checked_at = routing.get("checked_at")
        fresh = (
            isinstance(checked_at, (int, float)) and 0 <= now - checked_at <= 30
            and routing.get("peer") == config["peer"]
            and routing.get("prefixes") == config["prefixes"]
            and routing.get("path") in ("tailscale0", config["backup"])
            and isinstance(routing.get("peer_healthy"), bool)
        )
        result["vpn_monitor_fresh"] = fresh
        if fresh:
            result["vpn_active_path"] = routing["path"]
            result["tailscale_peer_reachable"] = routing["peer_healthy"]
        else:
            LOG.warning("vpn_routing_snapshot_stale_or_missing")
        interfaces = run(["wg", "show", "interfaces"])
        if interfaces is not None and interfaces.returncode == 0:
            result["wireguard_up"] = config["backup"] in interfaces.stdout.split()
        elif interfaces is not None:
            LOG.warning("vpn_status_failed command=wg exit=%s", interfaces.returncode)

        if target:
            # Daemon-side ICMP bypasses host policy, even while the selected path is WG.
            result["tailscale_remote_reachable"] = probe(
                ["tailscale", "ping", "--icmp", "--c=1", "--timeout=3s", target]
            )
            # Tailscale's transport bypass mark selects the unchanged main-table WG route.
            result["wireguard_remote_reachable"] = (
                probe(["ping", "-n", "-c", "1", "-W", "3", "-m", "524288",
                       "-I", config["backup"], target])
                if result["wireguard_up"] else (False if result["wireguard_up"] is False else None)
            )

    state_keys = ("tailscale_state", "tailscale_peer_reachable", "vpn_monitor_fresh",
                  "vpn_active_path", "wireguard_up", "vpn_target",
                  "tailscale_remote_reachable", "wireguard_remote_reachable")
    changed = any(result[k] != previous.get(k) for k in state_keys)
    result["vpn_last_change"] = stamp if changed else previous.get("vpn_last_change", stamp)
    reachable = result["tailscale_remote_reachable"] is True or result["wireguard_remote_reachable"] is True
    result["vpn_last_success"] = stamp if reachable else previous.get("vpn_last_success")
    return result


def write_snapshot(path: Path, data: dict, *, mode: int = 0o644) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data) + "\n")
    temporary.chmod(mode)
    temporary.replace(path)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="Configure an ICMP target inside the remote prefixes")
    args = parser.parse_args()
    try:
        if args.target is not None:
            config = validate_config(read_json(ROUTING_CONFIG), [])
            target = validate_target(config, args.target)
            write_snapshot(CONFIG, {"target": target}, mode=0o600)
            return 0
        data = collect(read_json(ROUTING_CONFIG), read_json(ROUTING_STATUS),
                       read_json(CONFIG).get("target", ""), read_json(OUTPUT), now=time.time())
        write_snapshot(OUTPUT, data)
        LOG.info("vpn_health_collected path=%s tailscale=%s wireguard=%s",
                 data["vpn_active_path"], data["tailscale_remote_reachable"],
                 data["wireguard_remote_reachable"])
        return 0
    except (OSError, ValueError, TypeError) as exc:
        LOG.error("vpn_collection_failed error_type=%s detail=%s", type(exc).__name__, exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
