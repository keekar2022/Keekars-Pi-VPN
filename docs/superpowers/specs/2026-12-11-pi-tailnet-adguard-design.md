<!-- Concept: Mukesh Kesharwani -->
<!-- Contact: mukesh.kesharwani@adobe.com -->

# Pi Tailscale gateway and AdGuard deployment design

Date: 2026-12-11
Status: Design and native implementation approved by the user on 2026-12-11.
Project changes have offline tests; live hardware/network acceptance remains required.

## Intent and scope

Extend the existing SSH-driven [deployment](../../../deploy/deploy.sh) so a
normal deployment provisions a persistent Tailscale node, subnet router,
and exit node, plus containerized AdGuard Home where supported. A remote
laptop can access the Pi, its local network, and the internet through the
Pi's location without a public or static ISP address.

Support both existing targets: Raspberry Pi Zero W on Raspberry Pi OS
and Walnut Pi Zero W on Armbian. This task updates and tests the project
only. Do not deploy to live devices, retrieve production credentials, modify
the tailnet, change the laptop, commit, or push during implementation.
Preserve unrelated worktree changes.

## Approaches and decisions

1. Native Tailscale plus containerized AdGuard: simpler gateway networking,
   but not the user's preferred packaging.
2. Both services containerized: selected wherever supported, accepting the
   necessary host-network and gateway capabilities.
3. Containers preferred with native Tailscale fallback: selected refinement
   for hardware without supported containers. Skip AdGuard with a terminal
   and dashboard warning; do not skip the VPN silently.

Official Docker packages no longer support the original ARMv6 Pi Zero W.
Do not install obsolete runtimes, use emulation, or confuse Debian's
`armhf` package label with the board's actual instruction set. Verify CPU,
OS, kernel, runtime, and each pinned image's platform support independently.
If native Tailscale is also unavailable, report an explicit failure.

## Deployment contract

- Keep the existing deploy-from-computer-over-SSH entry point and prerequisites.
  Add both services to the default full deployment, not an opt-in add-on.
- Reuse a compatible rootful Docker or Podman installation. Otherwise install
  a supported Docker package through an authenticated package source.
  Do not remove existing runtimes or containers to make installation work.
- Use the same small, systemd-managed service lifecycle for either runtime;
  do not require Compose or give the web application access to a runtime socket.
- Pin official images to reviewed release references/digests and verify their
  manifests against the target platform. Resolve actual releases during
  implementation; do not use floating `latest` tags or invent digests.
- Confirmed lack of support permits AdGuard to be skipped. Registry outages,
  permissions errors, malformed inputs, port conflicts, and installation
  failures are errors, not evidence that the hardware is unsupported.
- `--skip-deps` must not install missing packages. Missing required dependencies
  produce an actionable error. Preserve `--only` operation with documented
  prerequisites for the new stages.
- Fail before disruptive changes when prerequisites are missing. Repeated
  deployment preserves enrollment, application data, existing VPNs, and
  operator-edited configuration. Never claim full success with failed stages.

## Tailscale gateway

Use host networking, persistent root-only Tailscale state, kernel networking
with `/dev/net/tun`, and only the capabilities required by the verified image.
Do not use blanket privileged mode. Native fallback has equivalent preferences.
Avoid running a second daemon if a pre-existing, unmanaged Tailscale installation
is present; report the conflict rather than silently migrating its identity.

Advertise the selected LAN routes and exit-node capability. Keep subnet
SNAT enabled. Do not enable Tailscale SSH or Funnel, select another exit node
for the Pi, or accept other nodes' subnet routes by default. An explicitly
configured remote-routing service may accept routes after installing a
scoped IPv4 policy that preserves local LAN and default routing, preferring
Tailscale for its configured remote prefixes with existing WireGuard routes
as backup. Disable automatic Tailscale
DNS changes on the gateway so deployment controls its resolver deliberately.

Select connected LAN CIDRs on the physical default-route uplink after the
existing NetworkManager handover. Exclude tunnel/container interfaces, loopback,
link-local and multicast networks, and default routes. Validate IPv4/IPv6 CIDRs;
advertise usable connected LAN prefixes, not unrelated reachable networks.
Require an explicit route/interface override for an ambiguous uplink rather
than guessing. Persist the choice and recalculate at redeployment; automatic
location-change tracking between deployments is not in scope.

Check for overlap with existing Pi-side tunnel routes and warn/refuse unsafe
changes without starting or stopping existing WireGuard client tunnels.
The disconnected laptop's routes cannot be inspected from the Pi; document
client-side overlap detection and explicit resolution instead of promising
automatic detection of all overlaps.

Enable IPv4 and applicable IPv6 forwarding without losing IPv6 router
advertisement/default-route behavior. Make only scoped, identifiable firewall
changes and preserve SSH, existing WireGuard routing, and established traffic.
Check the chosen container runtime's forwarding/firewall interaction explicitly.
Never flush host rules or rely on container port publishing to enforce access.

## Unattended enrollment and tailnet policy

The deployment computer reads the API access token privately from the user's
specified `pass` entry. It never prints it, embeds it in command arguments,
copies it to the Pi, or saves it in Git or artifacts. Do not retrieve it while
developing or running tests. Credential parsing errors must not echo contents.

When enrollment is necessary, create a short-lived, single-use, non-ephemeral
device auth key through the documented Tailscale API. Tag new nodes with the
proposed `tag:pi-gateway`. Store the generated enrollment credential under
`Keekar/Tailscale/Enrollment/<stable-device-id>` in local `pass`. Fail before
enrollment if vault storage fails. Reuse an enrolled Pi on ordinary redeploys.

Send only the enrollment key over SSH into a root-only temporary file under
`/run`; authenticate using a supported file-based CLI mechanism. For a container,
make that temporary file available to the CLI without placing the credential
in container environment metadata, arguments, or the long-lived service unit.
Remove temporary credentials on success and failure. Persist node identity,
not the enrollment key, on the Pi. Failed or unused generated keys must be
revoked when possible; cleanup errors must be reported without masking the
original failure. API-token expiry or insufficient privileges is actionable.

Provide one-time instructions with placeholders for the user's tailnet and
account, tag ownership, LAN-route auto-approval, and exit-node auto-approval.
Access is intended for only that account initially. Explain that existing
broad allow policies must be narrowed: an extra restrictive grant cannot
override an existing permissive grant. Do not overwrite or automatically
change the live tailnet policy. Advertisement, approval, and client selection
are separate checks; show pending approval instead of reporting usable routes.

## AdGuard configuration, persistence, and exposure

Read the supplied YAML as an external private input, configurable by local
path. Do not copy it into the repository, fixtures, logs, or review artifacts.
On the first deployment requiring AdGuard, a missing or invalid input is an
explicit error. Existing supported installations do not require the original
input merely to rerun deployment.

Seed persistent configuration and working-data directories once. Preserve all
user records and password hashes, filter subscriptions, allowlists, custom
rules, rewrites, and other imported settings. Keep DHCP disabled. Preserve
DNS port 53 and HTTP administration port 30005. Adapt only listener/runtime
settings needed for this Pi. Identify nonportable client restrictions, upstreams,
rewrites, interface names, or other site-specific settings without exposing
private values; refuse incompatible settings rather than silently deleting them.

Run AdGuard with host networking, no blanket privileged mode, persistent
volumes, and the minimum verified capabilities. Permit DNS and administration
only from intended LAN/Tailscale interfaces and local health probes, using
scoped IPv4/IPv6 firewall rules. Do not intentionally expose an open DNS
resolver or the admin interface on a WAN/public path.

The user accepts plain HTTP administration on the LAN and over Tailscale.
Keep existing logins rather than introducing a new password. HTTP is not
encrypted on the LAN; document that risk. Tailscale encrypts the remote path.

On reruns preserve AdGuard UI edits and data. Configuration replacement is
explicit, backs up the old configuration first, stops AdGuard before editing,
validates the replacement, and restores the previous working configuration on
failure. Do not stop or replace existing native DNS services automatically.

## DNS integration and failure recovery

Integrate AdGuard into the Pi's resolver only after actual UDP/TCP DNS and
external-resolution health checks pass. Preserve existing split DNS needed
for SSO and other local services. Do not change router DHCP, tailnet-wide DNS,
or laptop settings automatically.

Avoid wildcard binding conflicts with systemd-resolved's loopback stub.
Keep that service where possible, using distinct AdGuard listener addresses.
For NetworkManager/resolvconf targets use their supported configuration
mechanisms, not a repeatedly overwritten unmanaged resolver file.
Never stop an unrelated DNS service simply to free port 53.

Keep AdGuard's upstream/bootstrap resolution independent of its own resolver
path to avoid loops. Site-specific upstreams that cannot work at a new site
require an actionable error, not silent replacement of imported settings.
Record and restore only project-owned resolver changes if setup fails.

Extend the existing root maintenance mechanism with a small health/recovery
check: if managed AdGuard becomes unavailable, restore the previous resolver
path and report degraded/unfiltered DNS; re-enable managed DNS only after
successful checks. Preserve recoverability of SSH, Tailscale, package access,
and SSO. Do not silently label fallback DNS as filtered. When AdGuard is
unsupported or skipped, leave the original resolver unchanged.

Ordinary exit-node client DNS should resolve through the Pi and AdGuard.
Browser/application DoH, other encrypted DNS, and client overrides can bypass
DNS filtering; enforcement against those is not requested.

## Status and user-visible behavior

Persist small, root-owned, non-secret deployment/health status in a dedicated
project configuration location readable by the unprivileged application.
Do not let the application mutate gateway settings or execute runtime commands.
Use bounded, validated status data and escaped text in the dashboard.

Reuse the dashboard's existing alert styling and authenticated monitoring
surface. Distinguish installed/healthy, native fallback, unsupported/skipped,
pending tailnet approval, and failed/degraded states. Deployment status must
not masquerade as real-time health. Keep unsupported/degraded warnings visible
across reboots; clear them only after a successful supported deployment/check.

Example unsupported message:

> Container/Docker Run is not supported on this Pi; AdGuard was not installed.
> Tailscale is running natively.

## Verification and documentation

Add focused offline tests with synthetic configurations and fake credentials:

- ARMv6 versus ARMv7/arm64 detection; runtime/image/kernel support;
  unsupported versus download/installation failure; skip-dependency semantics.
- Route detection, exclusions, ambiguous uplinks, IPv4/IPv6 forwarding,
  existing WireGuard protection, and scoped firewall behavior.
- API/key creation shape, token redaction, single-use enrollment, vault/SSH/API
  failures, key cleanup, identity persistence, and no secret-bearing arguments.
- YAML import preserving synthetic password hashes/rules, fresh versus repeat
  deployment, private-input exclusion, explicit replacement/backup/rollback,
  port conflicts, and existing unmanaged services.
- Healthy DNS cutover, resolver loop prevention, split DNS preservation,
  failed setup rollback, and degraded DNS recovery.
- Authenticated status rendering, unsupported banners, escaped messages,
  and malformed status error reporting.

Use shell syntax checks and the repository's focused pytest tests; add no
new testing framework. Extend deployment verification to check actual daemon/
container readiness, Tailscale preferences and approval state, advertised
routes, DNS behavior, and exposed listeners. Use bounded waits, not fixed
success assumptions.

Update the existing README and runbook with one-time vault/policy setup,
external YAML input, supported-hardware limitations, redeployment/recovery,
and laptop instructions for Windows/macOS/Linux without modifying the laptop.
Include remote acceptance checks for reaching a LAN service, AdGuard-filtered
DNS, and internet egress IP through the Pi.

Do not claim real hardware, reboot, CGNAT traversal, remote access, throughput,
or end-to-end DNS tests passed without running them. No live deployment is
authorized in this task. Internet egress follows the remote ISP; geolocation
databases and websites may not identify its city/country accurately.

## Builder discretion and evidence

The implementer may choose exact private directory names, status schema,
helper/unit layout, compatible package sources, verified release digests,
and narrowly scoped test structure. These choices must preserve the above
contracts and reuse existing deployment, monitoring, and maintenance patterns.
Unexpected incompatibility that changes the agreed behavior returns for review.

Repository evidence: deployment source and dashboard template were read
directly. The graph excludes the deployment subtree, so shell behavior is
source-backed rather than graph-verified. Graph coverage for the inspected
application paths reports no recorded gaps, which is not proof of completeness.

Official references:

- [Tailscale Docker parameters](https://tailscale.com/docs/features/containers/docker/docker-params)
- [Tailscale DNS and exit nodes](https://tailscale.com/docs/reference/dns-in-tailscale)
- [Docker Raspberry Pi OS support](https://docs.docker.com/engine/install/raspberry-pi-os/)
- [AdGuard Home container documentation](https://github.com/AdguardTeam/AdGuardHome/wiki/Docker)
- [Tailscale trust credentials](https://tailscale.com/docs/reference/trust-credentials)
