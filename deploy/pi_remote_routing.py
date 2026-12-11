#!/usr/bin/env python3
# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

"""Opt-in IPv4 Tailscale subnet preference with an existing WireGuard backup."""

import argparse
import ipaddress
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path


CONFIG = Path("/etc/pi-config-ui/gateway/remote-routing.json")
RUNTIME = Path("/run/pi-remote-routing")
TABLE = "2052"
SELECTOR = "5260"
GUARD = "5261"
LOG = logging.getLogger("pi-remote-routing")


def command(argv, *, check=True):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    if check and result.returncode:
        raise RuntimeError(f"{argv[0]} {argv[1]} failed (exit {result.returncode}): {result.stderr.strip()}")
    return result


def main_routes():
    return json.loads(command(["ip", "-j", "-4", "route", "show", "table", "main"]).stdout)


def connected_lans(routes):
    return [r["dst"] for r in routes if r.get("scope") == "link"
            and r.get("protocol") in ("kernel", "dhcp")
            and r.get("dst") != "default"]


def validate_config(config, lans):
    prefixes = config.get("prefixes")
    if not isinstance(prefixes, list) or not prefixes or len(prefixes) > 16:
        raise ValueError("Specify 1 to 16 remote IPv4 prefixes")
    nets = [ipaddress.ip_network(p, strict=True) for p in prefixes]
    private = [ipaddress.ip_network(p) for p in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    for index, net in enumerate(nets):
        if net.version != 4 or not any(net.subnet_of(p) for p in private):
            raise ValueError("Remote prefixes must be RFC1918 IPv4 networks, never default routes")
        if any(net.overlaps(ipaddress.ip_network(p)) for p in lans):
            raise ValueError("Remote prefix overlaps a directly connected network")
        if any(net.overlaps(other) for other in nets[:index]):
            raise ValueError("Remote prefixes overlap each other")
    peer = ipaddress.ip_address(config.get("peer", ""))
    if peer not in ipaddress.ip_network("100.64.0.0/10"):
        raise ValueError("Peer must be a Tailscale IPv4 address")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", config.get("backup", "")):
        raise ValueError("Invalid backup interface")
    if config["backup"] in ("lo", "tailscale0"):
        raise ValueError("Backup must be a distinct WireGuard interface")
    return {"prefixes": [str(n) for n in nets], "peer": str(peer), "backup": config["backup"]}


def check_backup(config, routes):
    for prefix in config["prefixes"]:
        if not any(r.get("dst") == prefix and r.get("dev") == config["backup"]
                   and r.get("type", "unicast") == "unicast" for r in routes):
            raise ValueError(f"Missing existing {config['backup']} main-table route for {prefix}")


class HealthState:
    def __init__(self):
        self.primary = False
        self.successes = 0
        self.failures = 0

    def update(self, healthy):
        self.successes = self.successes + 1 if healthy else 0
        self.failures = 0 if healthy else self.failures + 1
        if self.successes >= 3:
            self.primary = True
        if self.failures >= 3:
            self.primary = False
        return self.primary


def peer_eligible(config, status):
    if status.get("BackendState") != "Running":
        return False
    for peer in (status.get("Peer") or {}).values():
        if config["peer"] in (peer.get("TailscaleIPs") or []):
            return bool(peer.get("Online")) and set(config["prefixes"]).issubset(peer.get("PrimaryRoutes") or [])
    return False


def probe(config):
    return command(["tailscale", "ping", "--tsmp", "--c=1",
                    "--timeout=3s", config["peer"]], check=False).returncode == 0


def select_path(config, interface):
    for prefix in config["prefixes"]:
        command(["ip", "-4", "route", "replace", "table", TABLE, prefix, "dev", interface])


def policy_rules():
    return json.loads(command(["ip", "-j", "-4", "rule", "show"]).stdout)


def owned_rules():
    return [
        ["priority", SELECTOR, "lookup", TABLE],
        ["priority", GUARD, "not", "to", "100.64.0.0/10", "lookup", "main"],
    ]


def ensure_guard(config):
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = RUNTIME / "owner.json"
    rules = policy_rules()
    existing = [r for r in rules if r.get("priority") in (int(SELECTOR), int(GUARD))]
    routes = json.loads(command(["ip", "-j", "-4", "route", "show", "table", "all"]).stdout)
    occupied = [r for r in routes if str(r.get("table")) == TABLE]
    if not marker.exists() and (existing or occupied):
        raise ValueError("Routing table 2052 or rule priorities 5260/5261 already occupied; refusing to overwrite")
    if marker.exists() and json.loads(marker.read_text()) != config:
        raise ValueError("Stop the routing service before changing its configuration")
    if not marker.exists():
        marker.write_text(json.dumps(config))
    # Guard all unlisted non-tailnet IPv4 destinations before accepting subnet routes.
    _, guard = owned_rules()
    if not any(r.get("priority") == int(GUARD) for r in existing):
        command(["ip", "-4", "rule", "add", *guard])


def install_policy(config):
    ensure_guard(config)
    selector, _ = owned_rules()
    select_path(config, config["backup"])
    if not any(r.get("priority") == int(SELECTOR) for r in policy_rules()):
        command(["ip", "-4", "rule", "add", *selector])
    command(["tailscale", "set", "--accept-routes=true"])


def stop():
    marker = RUNTIME / "owner.json"
    if not marker.exists():
        return
    # Do not expose accepted overlapping LAN routes while removing the guard.
    command(["tailscale", "set", "--accept-routes=false"])
    config = json.loads(marker.read_text())
    for rule in owned_rules():
        if any(r.get("priority") == int(rule[1]) for r in policy_rules()):
            command(["ip", "-4", "rule", "del", *rule])
    for prefix in config["prefixes"]:
        result = command(["ip", "-4", "route", "del", "table", TABLE, prefix], check=False)
        if result.returncode and "No such process" not in result.stderr:
            raise RuntimeError(f"Failed to remove owned route {prefix}: {result.stderr.strip()}")
    marker.unlink()
    (RUNTIME / "status.json").unlink(missing_ok=True)
    LOG.info("routing_stopped restored_existing_main_routes=true")


def watch(config):
    routes = main_routes()
    validate_config(config, connected_lans(routes))
    check_backup(config, routes)
    interfaces = command(["wg", "show", "interfaces"]).stdout.split()
    if config["backup"] not in interfaces:
        raise ValueError("Backup is not an active WireGuard interface")
    install_policy(config)
    state = HealthState()
    LOG.info("routing_started path=%s peer=%s", config["backup"], config["peer"])
    while True:
        status_result = command(["tailscale", "status", "--json"], check=False)
        status = json.loads(status_result.stdout) if status_result.returncode == 0 else {}
        eligible = peer_eligible(config, status)
        healthy = eligible and probe(config)
        state.update(healthy)
        # A missing interface/withdrawn approval cannot be used even during hysteresis.
        if not eligible:
            state.primary = False
        use_primary = state.primary and eligible
        interface = "tailscale0" if use_primary else config["backup"]
        check_backup(config, main_routes())
        select_path(config, interface)
        data = {"path": interface, "peer": config["peer"], "peer_healthy": healthy,
                "successes": state.successes, "failures": state.failures,
                "prefixes": config["prefixes"], "checked_at": int(time.time()),
                "health_scope": "pfSense peer only; downstream services not checked"}
        status_path = RUNTIME / "status.json"
        temporary = status_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data) + "\n")
        temporary.replace(status_path)
        if getattr(state, "last_interface", None) != interface:
            LOG.info("routing_path_changed path=%s peer_healthy=%s", interface, healthy)
            state.last_interface = interface
        time.sleep(5)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("configure", "guard", "watch", "stop", "status"))
    parser.add_argument("--prefixes")
    parser.add_argument("--peer")
    parser.add_argument("--backup", default="Syd-Home")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("must run as root")
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    try:
        if args.action == "guard":
            if CONFIG.exists():
                ensure_guard(validate_config(json.loads(CONFIG.read_text()), []))
        elif args.action == "stop":
            stop()
        elif args.action == "status":
            print((RUNTIME / "status.json").read_text())
        elif args.action == "configure":
            config = validate_config({"prefixes": (args.prefixes or "").split(","),
                                      "peer": args.peer, "backup": args.backup},
                                     connected_lans(main_routes()))
            check_backup(config, main_routes())
            if (RUNTIME / "owner.json").exists():
                raise ValueError("Stop pi-remote-routing before configuring it")
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            CONFIG.write_text(json.dumps(config) + "\n")
            CONFIG.chmod(0o600)
        else:
            watch(json.loads(CONFIG.read_text()))
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        LOG.error("routing_failed error=%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
