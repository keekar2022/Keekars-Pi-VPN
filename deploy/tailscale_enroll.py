#!/usr/bin/env python3
# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

"""Computer-side enrollment; the API credential never leaves this process."""

import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone


class EnrollmentError(RuntimeError):
    pass


def command(argv: list[str], *, input: str | None = None) -> str:
    try:
        result = subprocess.run(argv, input=input, text=True, capture_output=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EnrollmentError(f"{argv[0]} unavailable or timed out") from exc
    if result.returncode:
        raise EnrollmentError(f"{argv[0]} failed (exit {result.returncode}); check vault/SSH access")
    return result.stdout


def api(token: str, method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        "https://api.tailscale.com/api/v2/" + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read(1024 * 1024)
        return json.loads(data) if data else {}
    except urllib.error.HTTPError as exc:
        if method == "DELETE" and exc.code == 404:
            return {}
        raise EnrollmentError(f"Tailscale API HTTP {exc.code}; check token expiry and tailnet privileges") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise EnrollmentError("Tailscale API unavailable or returned invalid JSON") from exc


GATEWAY_TAG = "tag:pi-gateway"


def policy_get(token: str, tailnet: str) -> tuple[str, str]:
    request = urllib.request.Request(
        "https://api.tailscale.com/api/v2/tailnet/" + urllib.parse.quote(tailnet, safe="") + "/acl",
        headers={"Authorization": "Bearer " + token, "Accept": "application/hujson"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read(1024 * 1024).decode()
            etag = response.headers.get("ETag", "")
    except urllib.error.HTTPError as exc:
        raise EnrollmentError(f"Tailscale policy read HTTP {exc.code}; check token privileges") from None
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError) as exc:
        raise EnrollmentError("Tailscale policy read failed") from exc
    if not etag:
        raise EnrollmentError("Tailscale policy response had no ETag; refusing an unsafe update")
    return text, etag


def policy_post(token: str, tailnet: str, document: dict, etag: str) -> None:
    request = urllib.request.Request(
        "https://api.tailscale.com/api/v2/tailnet/" + urllib.parse.quote(tailnet, safe="") + "/acl",
        data=json.dumps(document, indent=2).encode(), method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "If-Match": etag})
    try:
        with urllib.request.urlopen(request, timeout=30):
            pass
    except urllib.error.HTTPError as exc:
        if exc.code == 412:
            raise EnrollmentError("Tailnet policy changed during update; re-run deploy") from None
        raise EnrollmentError(f"Tailscale policy update HTTP {exc.code}; policy left unchanged") from None
    except (urllib.error.URLError, TimeoutError) as exc:
        raise EnrollmentError("Tailscale policy update failed; verify the policy in the admin console") from exc


def parse_hujson(text: str) -> dict:
    """Strip HuJSON comments and trailing commas, leaving string contents untouched."""
    out, i, in_string = [], 0, False
    while i < len(text):
        char = text[i]
        if in_string:
            out.append(char)
            if char == "\\":
                out.append(text[i + 1:i + 2])
                i += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            out.append(char)
        elif text.startswith("//", i):
            i = text.find("\n", i)
            if i < 0:
                break
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise EnrollmentError("Unterminated comment in tailnet policy")
            i = end + 2
            continue
        else:
            out.append(char)
        i += 1
    cleaned = re.sub(r",(\s*[}\]])", r"\1", "".join(out))
    try:
        policy = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise EnrollmentError("Tailnet policy could not be parsed") from exc
    if not isinstance(policy, dict):
        raise EnrollmentError("Tailnet policy is not an object")
    return policy


def policy_with_gateway(policy: dict, login: str, routes: list[str]) -> tuple[dict, bool]:
    """Additively grant the admin gateway access, auto-approval and root Tailscale SSH."""
    merged = json.loads(json.dumps(policy))
    merged.setdefault("tagOwners", {}).setdefault(GATEWAY_TAG, [login])
    approvers = merged.setdefault("autoApprovers", {})
    for route in routes:
        owners = approvers.setdefault("routes", {}).setdefault(route, [])
        if GATEWAY_TAG not in owners:
            owners.append(GATEWAY_TAG)
    exit_owners = approvers.setdefault("exitNode", [])
    if GATEWAY_TAG not in exit_owners:
        exit_owners.append(GATEWAY_TAG)
    grant = {"src": [login], "dst": [GATEWAY_TAG, *routes, "autogroup:internet"], "ip": ["*"]}
    if grant not in merged.setdefault("grants", []):
        merged["grants"].append(grant)
    rule = {"action": "accept", "src": [login], "dst": [GATEWAY_TAG], "users": ["root"]}
    if rule not in merged.setdefault("ssh", []):
        merged["ssh"].append(rule)
    return merged, merged != policy


def sync_policy(token: str, tailnet: str, login: str, routes: list[str]) -> None:
    text, etag = policy_get(token, tailnet)
    merged, changed = policy_with_gateway(parse_hujson(text), login, routes)
    if not changed:
        return
    # Posting JSON drops HuJSON comments, so keep the exact original in the vault first.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    command(["pass", "insert", "-m", "-f", "Keekar/Tailscale/PolicyBackup/" + stamp], input=text)
    policy_post(token, tailnet, merged, etag)
    print("Tailnet policy updated (backup: Keekar/Tailscale/PolicyBackup/" + stamp + ").")


def admin_login_for(token: str, tailnet: str, override: str) -> str:
    if override:
        login = override
    else:
        users = api(token, "GET", "tailnet/" + urllib.parse.quote(tailnet, safe="") + "/users").get("users")
        owners = [u.get("loginName") for u in users or [] if isinstance(u, dict) and u.get("role") == "owner"]
        if len(owners) != 1:
            raise EnrollmentError("Set TAILSCALE_ADMIN_LOGIN; the tailnet owner login could not be determined")
        login = owners[0]
    if not isinstance(login, str) or not re.fullmatch(r"[^@\s\"]+@[^@\s\"]+", login):
        raise EnrollmentError("Invalid Tailscale admin login; expected an email-style login name")
    return login


def enroll(host: str, host_key_alias: str, device_id: str, tailnet: str, pass_entry: str,
           admin_login: str = "") -> None:
    if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:\[\]-]*", host)
            or not re.fullmatch(r"[A-Za-z0-9_.:\[\]-]+", host_key_alias)
            or not re.fullmatch(r"[a-f0-9]{32}", device_id)):
        raise EnrollmentError("Invalid SSH destination or stable device identifier")
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
           "-o", "HostKeyAlias=" + host_key_alias, host]
    root_cli = "sudo -n python3 /opt/pi-gateway/pi_gateway.py "
    try:
        status = json.loads(command(ssh + [root_cli + "tailscale-status"]))
    except json.JSONDecodeError as exc:
        raise EnrollmentError("Invalid gateway enrollment status") from exc
    if (not isinstance(status, dict) or status.get("device_id") != device_id
            or type(status.get("enrolled")) is not bool or type(status.get("policy_synced")) is not bool
            or not isinstance(status.get("routes"), list)
            or not all(isinstance(r, str) and re.fullmatch(r"[0-9a-fA-F:.]+/\d+", r) for r in status["routes"])):
        raise EnrollmentError("Gateway enrollment status does not match the target device")
    if status["enrolled"] and status["policy_synced"]:
        print("Tailscale identity and tailnet policy preserved; no API credential needed.")
        return
    if not tailnet or len(tailnet) > 253:
        raise EnrollmentError("Set TAILSCALE_TAILNET (use - for the token's own tailnet)")
    if not pass_entry or pass_entry.startswith("-") or "\n" in pass_entry:
        raise EnrollmentError("Invalid API vault entry name")
    raw = command(["pass", "show", pass_entry]).splitlines()
    token = raw[0].removeprefix("API_TOKEN=").strip() if raw else ""
    if not re.fullmatch(r"tskey-api-[A-Za-z0-9-]+", token):
        raise EnrollmentError("Expected a Tailscale API access token in the vault entry's first line")
    sync_policy(token, tailnet, admin_login_for(token, tailnet, admin_login), status["routes"])
    if status["enrolled"]:
        command(ssh + [root_cli + "readvertise"])
    else:
        create_and_enroll(ssh, root_cli, token, tailnet, device_id)
    command(ssh + [root_cli + "policy-synced"])
    print("Tailscale gateway ready: subnet routes and exit node auto-approved; Tailscale SSH allowed as root.")


def create_and_enroll(ssh: list[str], root_cli: str, token: str, tailnet: str, device_id: str) -> None:
    key_path = "tailnet/" + urllib.parse.quote(tailnet, safe="") + "/keys"
    response = api(token, "POST", key_path, {
        "capabilities": {"devices": {"create": {
            "reusable": False, "ephemeral": False, "preauthorized": True,
            "tags": ["tag:pi-gateway"],
        }}},
        "expirySeconds": 600,
        "description": "Pi gateway enrollment",
    })
    key_id, key = response.get("id"), response.get("key")
    if not isinstance(key_id, str) or not isinstance(key, str) or not re.fullmatch(r"tskey-auth-[A-Za-z0-9-]+", key):
        raise EnrollmentError("Tailscale returned an invalid enrollment credential")
    try:
        command(["pass", "insert", "-m", "-f", "Keekar/Tailscale/Enrollment/" + device_id],
                input=key + "\n")
        command(ssh + [root_cli + "enroll"], input=key + "\n")
    except EnrollmentError:
        try:
            api(token, "DELETE", key_path + "/" + urllib.parse.quote(key_id, safe=""))
        except EnrollmentError:
            print("ERROR: enrollment failed and key revocation failed; revoke the generated key in Tailscale.", file=sys.stderr)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--host-key-alias", required=True)
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--tailnet", default="-")
    parser.add_argument("--admin-login", default="")
    parser.add_argument("--pass-entry", default="Keekar/Tailscale/API_Token")
    args = parser.parse_args()
    try:
        enroll(args.host, args.host_key_alias, args.device_id, args.tailnet, args.pass_entry, args.admin_login)
    except EnrollmentError as exc:
        print("ERROR: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
