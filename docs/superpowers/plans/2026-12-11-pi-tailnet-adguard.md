<!-- Concept: Mukesh Kesharwani -->
<!-- Contact: mukesh.kesharwani@adobe.com -->

# Pi Tailscale Gateway and AdGuard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans for native execution or superpowers:subagent-driven-development if the user selects delegation. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the normal SSH deployment provision Tailscale node/subnet/exit-node roles and private-configured AdGuard, with safe hardware fallback and DNS recovery.

**Architecture:** Keep `deploy.sh` as the entry point. A root-only Python gateway helper on the Pi owns capability checks, container/native lifecycle, routing, AdGuard import, DNS integration, and status; a separate computer-side helper owns vault/API enrollment. Reuse existing maintenance and authenticated monitoring surfaces.

**Tech Stack:** Bash, Python 3.11+, systemd, Docker/Podman, Tailscale, AdGuard Home, PyYAML for structured private YAML updates, existing FastAPI/Jinja/pytest.

**Spec:** [Approved deployment design](../specs/2026-12-11-pi-tailnet-adguard-design.md)

**Execution status:** All five implementation tasks completed locally. Final
verification: 144 tests passed, two existing deprecation warnings, and two subtests
passed. Shell/JavaScript syntax, Python 3.11 syntax compatibility, and whitespace
checks passed. Tests ran on local Python 3.15, not on a Pi. The original checklist
below is retained as the approved plan, not a live execution tracker. Hardware,
reboot, routing, and end-to-end DNS acceptance remain pending; nothing was deployed,
committed, or pushed.

## Global Constraints

- Support both existing targets: Raspberry Pi Zero W on Raspberry Pi OS and Walnut Pi Zero W on Armbian.
- This task updates and tests the project only.
- Do not deploy to live devices, retrieve production credentials, modify the tailnet, change the laptop, commit, or push during implementation.
- Preserve unrelated worktree changes.
- Keep DHCP disabled.
- Preserve DNS port 53 and HTTP administration port 30005.
- Do not install obsolete runtimes, use emulation, or confuse Debian's `armhf` package label with the board's actual instruction set.
- Do not change router DHCP, tailnet-wide DNS, or laptop settings automatically.
- Never flush host rules or rely on container port publishing to enforce access.
- Do not claim real hardware, reboot, CGNAT traversal, remote access, throughput, or end-to-end DNS tests passed without running them.
- Do not create commits at individual task boundaries; the user's no-commit authorization overrides the normal plan template.

## Review Focus

1. A registry timeout or stopped daemon must not become an unsupported-hardware success; Task 1 tests explicit failure classification.
2. A reboot or rerun without the original YAML must preserve enrollment, logins, and UI edits; Tasks 2 and 3 test state reuse and seed-once behavior.
3. IPv6/public listeners and a container runtime changing forwarding policy must not expose DNS/admin or break existing VPN/SSH; Tasks 1 and 3 test scoped commands and route preservation.
4. AdGuard failure after DNS cutover must not strand the gateway without resolution or silently claim filtering; Task 3 tests resolver restoration and degraded status.
5. Account-only policy instructions must not imply a restrictive grant overrides an existing broad grant; Task 5 checks documentation and distinguishes advertised/approved/selected state.

## File map

- Create `deploy/pi_gateway.py`: Pi-side root CLI and testable gateway operations.
- Create `deploy/tailscale_enroll.py`: deployment-computer vault/API/SSH enrollment.
- Create `deploy/pi-gateway-tailscale.service` and `deploy/pi-gateway-adguard.service`: root-managed, restartable container units invoking the gateway helper.
- Modify `deploy/deploy.sh`: new prerequisites, secure external-input staging, orchestration, enrollment and verification.
- Modify `deploy/maintenance.sh`: invoke managed gateway DNS/health recovery under its existing lock.
- Modify `app/monitor.py`: read bounded validated status without gaining privileges.
- Modify `app/templates/dashboard.html` and `app/static/dashboard.js`: persistent gateway warnings, escaped with `textContent`.
- Modify `.gitignore`: exclude private AdGuard input and enrollment artifacts.
- Modify `requirements-dev.in` and regenerate `requirements-dev.txt` only if PyYAML is not already supplied by the resolved development environment; document the explicit test dependency. Do not add a YAML dependency to the web application's runtime.
- Create `tests/test_gateway.py`, `tests/test_gateway_enrollment.py`, and `tests/test_gateway_status.py`; extend `tests/test_maintenance.py` for shell orchestration.
- Modify `README.md` and `docs/RUNBOOK.md`: operator contract and remote acceptance checklist.

## Task 1: Gateway preflight, platform selection, and route planning

**Interfaces**

- `deploy/pi_gateway.py` defines `GatewayError`, `GatewayPlan`, and a checked subprocess runner accepting argv lists, never shell strings.
- `GatewayPlan` carries `backend` (`docker`, `podman`, or `native`), `lan_interface`, `routes`, `adguard_supported`, and `unsupported_reason`.
- `select_lan_routes(links: list[dict], addresses: list[dict], routes: list[dict], interface_override: str | None = None, route_override: list[str] | None = None) -> tuple[str, list[str]]`.
- `build_plan(facts: dict) -> GatewayPlan` consumes explicit probe results so tests need no host mutations.
- Root CLI `probe` emits bounded non-secret JSON; `prepare` validates support and installs only approved missing prerequisites unless `--skip-deps`.

- [ ] Write `tests/test_gateway.py` cases asserting ARMv6 selects native Tailscale plus unsupported AdGuard; supported arm64 selects a container backend; actual ARMv7 is not inferred solely from `armhf`.
- [ ] Add cases asserting a registry timeout, malformed manifest, unavailable Docker daemon, missing TUN, or missing native package does not become an unsupported success.
- [ ] Add route fixtures excluding `tailscale0`, WireGuard, container bridges, loopback, link-local, and default routes; assert ambiguous uplinks fail and existing tunnel overlaps are reported.
- [ ] Run `python3 -m pytest tests/test_gateway.py -q` and confirm new tests fail for missing behavior.
- [ ] Implement the interfaces, OS/runtime/package checks, `ip -j` parsing, overrides, and exact platform-manifest verification. Verify official release references/digests from public sources without credentials; pin them in the helper.
- [ ] Add runtime provisioning using supported authenticated packages, without replacing an existing runtime or installing obsolete ARMv6 Docker.
- [ ] Run `python3 -m pytest tests/test_gateway.py -q`; all Task 1 cases must pass with subprocess/network probes mocked.

## Task 2: Secure enrollment and persistent Tailscale lifecycle

**Interfaces**

- `deploy/tailscale_enroll.py` exposes `enroll(host: str, host_key_alias: str, device_id: str, tailnet: str, pass_entry: str) -> None`.
- It reads the API token from `Keekar/Tailscale/API_Token` by default, creates tagged single-use keys, and stores them under `Keekar/Tailscale/Enrollment/<stable-device-id>`.
- Root gateway CLI `tailscale-status`, `enroll`, and `run-container tailscale` supplies non-secret state, reads an enrollment key from stdin into a root-only `/run` file, and runs the persistent daemon respectively.
- Config and persistent state live in root-owned directories outside the app's writable paths. Pass only paths and non-secret settings to service units.

- [ ] Write `tests/test_gateway_enrollment.py` cases for already-enrolled no-op, documented API request body, short key lifetime, `reusable=false`, `ephemeral=false`, and `tag:pi-gateway`.
- [ ] Assert API token never leaves the computer, no token/key appears in argv/log output or container environment, vault failure prevents enrollment, and API/SSH/enrollment failures remove temporary files and attempt key revocation.
- [ ] Add lifecycle cases for persistent node state, no second unmanaged daemon, kernel networking/TUN/required capabilities without `--privileged`, `--accept-dns=false`, and no Tailscale SSH/Funnel/remote exit-node selection.
- [ ] Run `python3 -m pytest tests/test_gateway_enrollment.py tests/test_gateway.py -q`; confirm the new cases fail.
- [ ] Implement the host helper with standard-library HTTPS and subprocess calls; validate inputs and response shapes, redact diagnostics, and use existing SSH host-key alias semantics.
- [ ] Implement file-based enrollment for native/container execution and bounded readiness checks; create the Tailscale container service unit and native fallback lifecycle.
- [ ] Configure route/exit-node advertisement, IPv4/IPv6 forwarding, IPv6 RA preservation, and scoped forwarding rules. Test that existing WireGuard services are never activated or stopped.
- [ ] Run the same focused command; require all enrollment and gateway tests to pass offline.

## Task 3: Private AdGuard import and recoverable DNS integration

**Interfaces**

- `prepare_adguard_config(source: dict, bind_hosts: list[str]) -> dict` returns an adapted copy preserving users/hashes/rules and keeping DHCP disabled and ports 53/30005.
- Root gateway CLI `configure-adguard --config-file <private-path>` seeds once; `--replace-config` explicitly backs up and replaces stopped configuration.
- `health` performs bounded service/DNS checks, updates public status, and restores/reapplies only owned resolver overrides.
- Root state records resolver backups separately from readable, non-secret status.

- [ ] Add synthetic YAML tests proving exact equality of users, hashes, filters, allowlists, rewrites, and custom rules before/after adaptation; never use the supplied private YAML as a fixture.
- [ ] Assert seed-once behavior preserves edited configuration and works without the source file on rerun; explicit replacement backs up before editing and restores on validation/startup failure.
- [ ] Add conflict cases for existing DNS listeners/native AdGuard, unsupported image, missing config, incompatible client restrictions, and unreachable site-specific upstreams.
- [ ] Add resolver cases for systemd-resolved and NetworkManager/resolvconf, preserving split DNS and bootstrap resolution; assert failed health never enables cutover and later failure restores previous DNS with degraded/unfiltered status.
- [ ] Add IPv4/IPv6 firewall assertions restricting TCP/UDP 53 and TCP 30005 to intended interfaces/subnets without flushing rules, exposing WAN services, or publishing unrelated container ports.
- [ ] Run `python3 -m pytest tests/test_gateway.py -q` and confirm new cases fail.
- [ ] Implement structured YAML import with system `python3-yaml` on the Pi, persistent volumes, minimum container privileges, the AdGuard service unit, DNS cutover and recovery, and failure cleanup.
- [ ] Run `python3 -m pytest tests/test_gateway.py tests/test_gateway_enrollment.py -q`; require all cases to pass.

## Task 4: Default deployment and authenticated dashboard integration

**Interfaces**

- New shell stages `configure_gateway` and `verify_gateway` preserve `pi_ssh`/host-key alias use and operate after physical networking has settled.
- First-use configuration includes an external `ADGUARD_CONFIG` path, tailnet identifier, vault entry override, and optional explicit LAN override; validate them without printing secrets.
- Root status JSON distinguishes `healthy`, `native-fallback`, `unsupported`, `pending-approval`, `failed`, and `degraded`, with a timestamp and service-specific results.
- `app/monitor.py` adds `_load_gateway_status() -> dict | None` and a `gateway_status` field to the existing authenticated stats response; do not shell out from the application.
- JavaScript adds `renderGatewayStatus(status)` using `textContent`, with separate persistent banner elements from rollback alerts.

- [ ] Add shell integration tests asserting the full default path includes both stages, physical-network configuration precedes route detection, enrollment secrets bypass general rsync staging, and `--skip-deps`/`--only` semantics remain explicit.
- [ ] Add `tests/test_gateway_status.py` tests for no prior status, bounded valid data, unsupported/native fallback, approval pending, malformed/oversized status logging, authenticated access, and escaped messages.
- [ ] Test the exact unsupported copy: `Container/Docker Run is not supported on this Pi; AdGuard was not installed.` Do not label old deployment results as current health.
- [ ] Run `python3 -m pytest tests/test_gateway_status.py tests/test_maintenance.py -q`; confirm new cases fail.
- [ ] Wire secure external YAML transfer, host enrollment, service lifecycle, verification and status into deployment. Add private-input ignores without copying any private file into the checkout.
- [ ] Add the dashboard banner using existing alert styles; extend locked maintenance health to call the root helper only for a managed gateway.
- [ ] Run `bash -n deploy/deploy.sh deploy/maintenance.sh` and `python3 -m pytest tests/test_gateway.py tests/test_gateway_enrollment.py tests/test_gateway_status.py tests/test_maintenance.py -q`.

## Task 5: Operator documentation and final verification

**Interfaces**

- The README points to the expanded existing runbook, not a parallel installation workflow.
- Runbook instructions cover first-time setup followed by one normal deploy command, with placeholders rather than production identifiers/credentials.
- Local test results and live acceptance steps are reported separately.

- [ ] Document pass/token privileges and expiry, tailnet identifier/tag ownership, account-only grants, removal of conflicting broad allows, subnet/exit auto-approval, and pending-approval diagnostics.
- [ ] Document runtime support/native fallback, private YAML delivery, seed-once/replacement backup, LAN HTTP exposure, DNS fallback/unfiltered state, nonportable settings, and preservation of existing WireGuard.
- [ ] Document macOS/Windows/Linux exit-node selection, subnet-route acceptance as applicable, DNS preferences, laptop/local-LAN overlap checks, remote LAN-service access, filtering checks, and egress-IP verification.
- [ ] Document no public/static IP requirement, relay performance limits, app-level DoH bypass, and location/geolocation limitations without promising country-specific service access.
- [ ] Run `bash -n deploy/deploy.sh deploy/maintenance.sh` and all focused tests from Task 4 plus related auth/monitor tests discovered in the existing suite.
- [ ] If focused results expose a shared regression, fix the tightly coupled cause and rerun the affected selectors; do not fix unrelated baseline failures.
- [ ] Review the complete changes against the approved design, including credential boundaries and new service/network privileges. Use a single reviewer only if the total review requires separate substantial context; otherwise perform the review directly.
- [ ] Report exact verification results, remaining hardware/live-network acceptance checks, and any implementation limitations. Do not deploy, commit, push, read secrets, or generate unrelated BOM artifacts.
