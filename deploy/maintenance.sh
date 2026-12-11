#!/usr/bin/env bash
# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com
#
# Scheduled maintenance for this Pi, installed by deploy/deploy.sh into
# /etc/cron.d/pi-config-ui-maintenance. Runs as root (cron.d specifies the
# user directly). Manual invocation:
#   sudo /opt/pi-config-ui/maintenance.sh {health|cert-renew|cleanup|os-update|adguard-update|ddns-update|wg-guard|reboot|boot-check|wifi-recovery-check|wifi-recovery-console|net-watchdog|kernel-blackbox}
#
# SAFETY: must never touch a WireGuard CLIENT-role tunnel (e.g. Syd-Home)
# — see docs/PROJECT_NOTES.md Part 3 for why (a client tunnel with
# AllowedIPs overlapping the current LAN has already caused a full SSH
# lockout once on this project). Only the app, pi-wg-helperd, and
# server-role tunnels this project's own WireGuard tab created are ever
# restarted here.

set -euo pipefail

# Extend only with tunnel names this project's own "Create tunnel" (server
# mode) feature created — never a client-role tunnel.
SERVER_TUNNELS=("Bpl-Home")

# Cloudflare zone for cmd_ddns_update, below. This zone ID is specific to
# this deployment's DNS zone (keekar.au). Record names are per device and
# come only from /etc/pi-config-ui/device.env (written by deploy.sh) —
# never defaulted here, so one device can't overwrite another's records.
# DDNS_RECORD_NAME is the WireGuard tunnel's public endpoint (WAN IP);
# CERT_CN is the admin UI, which intentionally resolves to this Pi's
# private LAN IP, see docs/RUNBOOK.md §5b/§5c.
CF_ZONE_ID="447c0f403d88c4810bfcb945d4466748"
DEVICE_ENV=/etc/pi-config-ui/device.env

log() {
  logger -t pi-config-ui-maintenance "$1" 2>/dev/null || true
  echo "$(date -Is) $1"
}

# Shared with app/monitor.py's own _load_state/_save_state (same file,
# same tmp-then-atomic-rename pattern) — this script only ever adds/removes
# its own keys (pending_update_backup, rollback_attempted), never touches
# the downtime-tracking fields the app itself owns.
_STATE_FILE=/etc/pi-config-ui/monitor/state.json
_SYSTEM_LOCK_FILE=/run/lock/pi-config-ui-system-maintenance.lock

# Prevent service recovery, package maintenance, boot rollback, and reboot
# from changing system state at the same time. Frequent health checks skip
# while a longer task owns the lock; reboot waits for an in-flight update so
# it can never interrupt dpkg halfway through a transaction.
run_system_locked() {
  local wait_seconds="$1" operation="$2"
  shift 2

  local lock_fd
  exec {lock_fd}>"$_SYSTEM_LOCK_FILE"
  if [ "$wait_seconds" -eq 0 ]; then
    if ! flock -n "$lock_fd"; then
      log "INFO: $operation: another system-maintenance task is active, skipping this run"
      exec {lock_fd}>&-
      return 75
    fi
  elif ! flock -w "$wait_seconds" "$lock_fd"; then
    log "ERROR: $operation: timed out waiting ${wait_seconds}s for the system-maintenance lock"
    exec {lock_fd}>&-
    return 75
  fi

  # This script dispatches exactly one operation and then exits, so leaving
  # the descriptor open here intentionally holds the lock through the whole
  # operation. Calling the function directly also preserves `set -e` inside
  # the operation; wrapping it in an `if`/`||` status capture would disable
  # Bash errexit semantics throughout a called shell function.
  "$@"
}

state_get() {
  python3 -c "
import json
try:
    d = json.load(open('$_STATE_FILE'))
    v = d.get('$1')
    print(v if v is not None else '')
except Exception:
    print('')
"
}

state_set() {
  python3 -c "
import json, os
path = '$_STATE_FILE'
try:
    d = json.load(open(path))
except Exception:
    d = {}
d['$1'] = '$2'
tmp = path + '.tmp'
with open(tmp, 'w') as f:
    json.dump(d, f)
os.replace(tmp, path)
"
}

state_unset() {
  python3 -c "
import json, os
path = '$_STATE_FILE'
try:
    d = json.load(open(path))
except Exception:
    d = {}
d.pop('$1', None)
tmp = path + '.tmp'
with open(tmp, 'w') as f:
    json.dump(d, f)
os.replace(tmp, path)
" 2>/dev/null || true
}

write_rollback_alert() {
  local reason="$1" reverted="$2" unavailable="$3"
  python3 -c "
import json, os, sys
path = '/etc/pi-config-ui/monitor/rollback_alert.json'
data = {
    'timestamp': sys.argv[1],
    'reason': sys.argv[2],
    'packages_reverted': [p for p in sys.argv[3].split('|') if p],
    'packages_unavailable': [p for p in sys.argv[4].split('|') if p],
}
tmp = path + '.tmp'
with open(tmp, 'w') as f:
    json.dump(data, f)
os.replace(tmp, path)
" "$(date -Is)" "$reason" "$reverted" "$unavailable"
  log "ALERT: $reason"
}

cmd_health() {
  if [ -f /etc/pi-config-ui/gateway/config.json ]; then
    python3 /opt/pi-gateway/pi_gateway.py health \
      || log "ERROR: gateway health failed; inspect /etc/pi-config-ui/gateway/status.json"
  fi
  for unit in pi-config-ui pi-wg-helperd; do
    if ! systemctl is-active --quiet "$unit"; then
      log "WARNING: $unit is not active, restarting"
      systemctl restart "$unit" || log "ERROR: failed to restart $unit"
    fi
  done

  for tunnel in "${SERVER_TUNNELS[@]}"; do
    unit="wg-quick@${tunnel}"
    if systemctl is-enabled --quiet "$unit" 2>/dev/null && ! systemctl is-active --quiet "$unit"; then
      log "WARNING: $unit is enabled but not active, restarting"
      systemctl restart "$unit" || log "ERROR: failed to restart $unit"
    fi
  done

  local issuer_host
  # Only the issuer URL's host is read from sso.env; the rest holds secrets.
  issuer_host=$(sed -n 's#^SSO_ISSUER=["'\'']*https*://\([^/:"'\'']*\).*#\1#p' /etc/pi-config-ui/sso.env 2>/dev/null | head -1) || true
  issuer_host="${issuer_host:-sso.keekar.au}"
  if ! getent hosts "$issuer_host" >/dev/null; then
    # resolved can fail over to a DNS server without the split-horizon record,
    # which makes /auth/login unusable until it switches back.
    if systemctl is-active --quiet systemd-resolved; then
      log "WARNING: health: $issuer_host doesn't resolve, restarting systemd-resolved"
      systemctl restart systemd-resolved || true
      sleep 2
    fi
    getent hosts "$issuer_host" >/dev/null \
      || log "ERROR: health: $issuer_host still doesn't resolve; SSO login unavailable (check host DNS: resolvectl dns)"
  fi

  local port code
  port=$(ss -tlnp 2>/dev/null | grep uvicorn | grep -oE ':[0-9]+' | head -1 | tr -d ':') || true
  port="${port:-443}"
  # See deploy.sh's restart_services for why this must not be
  # `|| echo "000"` (curl already prints "000" itself on failure; doing
  # both produces "000000", which false-positives the check below).
  code=$(curl -sk -o /dev/null -w "%{http_code}" --max-time 10 "https://localhost:${port}/" 2>/dev/null || true)
  code="${code:-000}"
  if [ "$code" != "303" ] && [ "$code" != "200" ]; then
    log "WARNING: app health check returned HTTP $code, restarting pi-config-ui"
    systemctl restart pi-config-ui || log "ERROR: failed to restart pi-config-ui"
  fi
}

cmd_wg_guard() {
  # Runbook §9.4: a client tunnel claiming a directly connected subnet steals
  # the LAN route (SSH lockout), e.g. after a Pi moves to a site whose LAN
  # matches a home subnet. Trims only the live allowed-ips; the .conf stays
  # as-is, so the range returns on a network where it's safe.
  command -v wg >/dev/null || return 0
  local ifs local_nets tun
  ifs=$(wg show interfaces 2>/dev/null) || return 0
  [ -n "$ifs" ] || return 0
  local_nets=$(ip -4 route show scope link | awk -v w=" $ifs " '{for (i = 1; i < NF; i++) if ($i == "dev" && index(w, " " $(i + 1) " ") == 0) { print $1; break }}')

  for tun in $ifs; do
    # Client = has an Endpoint (same test as pi-wg-helperd); server tunnels are never touched.
    grep -qE '^[[:space:]]*Endpoint[[:space:]]*=' "/etc/wireguard/${tun}.conf" 2>/dev/null || continue
    wg show "$tun" allowed-ips | while read -r pub allowed; do
      local split keep drop net
      split=$(python3 - "$local_nets" $allowed <<'PY'
import ipaddress, sys
local = [ipaddress.ip_network(n, strict=False) for n in sys.argv[1].split()]
keep, drop = [], []
for arg in sys.argv[2:]:
    try:
        net = ipaddress.ip_network(arg, strict=False)
    except ValueError:
        continue
    clash = any(l.version == net.version and net.overlaps(l) for l in local)
    (drop if clash else keep).append(arg)
print(",".join(keep))
print(" ".join(drop))
PY
) || continue
      keep=$(printf '%s\n' "$split" | sed -n 1p)
      drop=$(printf '%s\n' "$split" | sed -n 2p)
      [ -n "$drop" ] || continue
      wg set "$tun" peer "$pub" allowed-ips "$keep"
      for net in $drop; do
        ip route del "$net" dev "$tun" 2>/dev/null || true
      done
      log "WARNING: wg-guard: $tun no longer routes $drop (overlaps local LAN: $(echo $local_nets)); fix AllowedIPs in /etc/wireguard/${tun}.conf"
    done
  done
}

cmd_cert_renew() {
  # Real renewal is handled by acme.sh's own root crontab entry and its
  # --reloadcmd (installed by deploy.sh's provision_tls_cert, see
  # docs/RUNBOOK.md §5b) — that fires only when a renewal actually
  # happens, which is more reliable than reimplementing "did it renew"
  # detection here. This is just a health check to catch a silently-failed
  # acme.sh renewal before the cert actually expires.
  local cert=/etc/pi-config-ui/tls/cert.pem
  if [ ! -f "$cert" ]; then
    log "cert-renew: no cert found at $cert"
    return 0
  fi

  local issuer subject
  issuer=$(openssl x509 -in "$cert" -noout -issuer 2>/dev/null)
  subject=$(openssl x509 -in "$cert" -noout -subject 2>/dev/null)
  if [ "$issuer" = "$subject" ]; then
    log "cert-renew: still on a self-signed cert ($subject) — see docs/RUNBOOK.md §5b to provision a real one"
    return 0
  fi

  if ! openssl x509 -in "$cert" -noout -checkend $((14 * 86400)) >/dev/null 2>&1; then
    log "WARNING: cert-renew: $cert expires within 14 days and acme.sh has not renewed it — check 'acme.sh --list' and 'systemctl status pi-config-ui' on the Pi"
  fi
}

cmd_cleanup() {
  journalctl --vacuum-time=7d >/dev/null 2>&1 || true
  apt-get clean || true
  log "cleanup: journald vacuumed to 7d, apt cache cleaned"
}

cmd_os_update() {
  # `full-upgrade --no-remove` permits versioned kernel packages and other
  # required new dependencies, while aborting rather than removing an
  # installed package. Plain `apt-get upgrade` permanently kept those kernel
  # updates back on this device. ForceIPv4 matches deploy.sh's dependency
  # install; the lock timeout tolerates overlap with the OS apt timers.
  # --force-confdef/--force-confold resolve conffile prompts non-interactively.
  export DEBIAN_FRONTEND=noninteractive
  local apt_opts=(-o Acquire::ForceIPv4=true -o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

  if ! apt-get "${apt_opts[@]}" update -qq; then
    log "ERROR: os-update: apt-get update failed — check /var/log/pi-config-ui-maintenance.log"
    return 1
  fi

  # Best-effort pre-upgrade snapshot for cmd_boot_check's rollback path
  # (docs/RUNBOOK.md) — records what's about to change and preserves each
  # package's CURRENT .deb if it's still sitting in the apt cache. Not
  # guaranteed: Raspbian's mirrors don't keep old versions downloadable
  # once superseded, so a package whose .deb was already evicted from the
  # cache simply has nothing to revert to later — this only ever improves
  # the odds, never blocks the upgrade itself on any failure here.
  local backup_dir
  backup_dir="/etc/pi-config-ui/monitor/pkg-backups/$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$backup_dir"
  if ! apt-get "${apt_opts[@]}" full-upgrade --no-remove -y -qq --simulate \
      > "$backup_dir/apt-plan.txt" 2>&1; then
    log "ERROR: os-update: safe full-upgrade simulation failed or requires package removal"
    cat "$backup_dir/apt-plan.txt"
    rm -rf "$backup_dir"
    return 1
  fi
  awk '/^Inst/ {print $2}' "$backup_dir/apt-plan.txt" > "$backup_dir/pkgnames.txt"
  rm -f "$backup_dir/apt-plan.txt"
  if [ -s "$backup_dir/pkgnames.txt" ]; then
    : > "$backup_dir/packages.txt"
    while read -r pkg; do
      ver=$(dpkg-query -W -f='${Version}' "$pkg" 2>/dev/null) || continue
      echo "${pkg}=${ver}" >> "$backup_dir/packages.txt"
      find /var/cache/apt/archives -maxdepth 1 -name "${pkg%%:*}_*.deb" -exec cp {} "$backup_dir/" \; 2>/dev/null || true
    done < "$backup_dir/pkgnames.txt"
    rm -f "$backup_dir/pkgnames.txt"
    state_set pending_update_backup "$backup_dir"
    state_set rollback_attempted "0"
    log "os-update: snapshotted $(wc -l < "$backup_dir/packages.txt" | tr -d ' ') package(s) to $backup_dir before upgrading"
  else
    rmdir "$backup_dir" 2>/dev/null || true
  fi
  # Keep only the 2 most recent snapshots — bounded disk use.
  ls -1dt /etc/pi-config-ui/monitor/pkg-backups/*/ 2>/dev/null | tail -n +3 | xargs -r rm -rf

  if apt-get "${apt_opts[@]}" full-upgrade --no-remove -y -qq; then
    log "os-update: apt update/upgrade completed"
  else
    log "ERROR: os-update: safe full-upgrade failed — check /var/log/pi-config-ui-maintenance.log"
    return 1
  fi
  # Deliberately does not reboot itself — a kernel/library upgrade needing
  # a reboot to take effect is far less risky than an unattended reboot of
  # a remote VPN box silently failing to come back up. Surface it and let
  # a human decide when (cmd_reboot below picks it up on its own schedule
  # regardless).
  if [ -f /var/run/reboot-required ]; then
    log "WARNING: os-update: a reboot is required to complete this update (/var/run/reboot-required present) — reboot manually when convenient; this script does not auto-reboot"
  fi

  # requirements.txt exact-pins every package (see the file itself) — this
  # only re-syncs the venv to those pinned versions (self-heals drift if
  # the venv was ever created before a pin changed), it never fetches
  # anything newer than what's already committed there. Bumping the pins
  # themselves to newer upstream releases is a deliberate, reviewed repo
  # change (edit requirements.txt, test, redeploy) — not something an
  # unattended cron job on a remote device with no rollback should do,
  # same conservative philosophy as `upgrade` vs `dist-upgrade` above.
  # `pip list --outdated` is read-only: it only logs what's newer
  # upstream for a human to decide on, mirroring cert-renew's expiry
  # warning and the reboot-required warning above.
  local venv=/opt/pi-config-ui/venv
  local pip_status=0
  # ARMv6 uses piwheels with PyPI fallback for missing releases/sources.
  local pip_index=()
  case "$(dpkg --print-architecture)" in
    armhf|armel) pip_index=(--index-url https://www.piwheels.org/simple --extra-index-url https://pypi.org/simple) ;;
  esac
  if [ -x "$venv/bin/pip" ]; then
    if sudo -u pi-config-ui env PIP_NO_CACHE_DIR=1 "$venv/bin/pip" install -q --timeout 60 \
        "${pip_index[@]}" \
        -r /opt/pi-config-ui/requirements.txt; then
      log "os-update: pip deps re-synced to requirements.txt pins"
    else
      log "ERROR: os-update: pip sync failed — check the output above in /var/log/pi-config-ui-maintenance.log"
      pip_status=1
    fi

    # piwheels can lag behind PyPI for brand-new releases — informational
    # only, not a reason to fail this step.
    local outdated
    outdated=$(sudo -u pi-config-ui env PIP_NO_CACHE_DIR=1 "$venv/bin/pip" list --outdated --timeout 60 \
      "${pip_index[@]}" 2>/dev/null | tail -n +3) || true
    if [ -n "$outdated" ]; then
      log "WARNING: os-update: newer versions available upstream (requirements.txt pins left untouched — review and bump manually): $(echo "$outdated" | tr '\n' ';' | sed 's/;$//')"
    fi
  else
    log "os-update: no venv at $venv, skipping pip sync"
  fi
  cmd_adguard_update || pip_status=1
  return "$pip_status"
}

# AdGuard ships as a container, so apt never upgrades it. Pull the newest
# published image, validate the existing config with it, restart, and roll
# back to the previous image/config automatically if DNS is not healthy.
cmd_adguard_update() {
  if [ ! -f /opt/pi-gateway/pi_gateway.py ] || [ ! -f /etc/pi-config-ui/gateway/config.json ]; then
    log "adguard-update: gateway not deployed, skipping"
    return 0
  fi
  if python3 /opt/pi-gateway/pi_gateway.py update-adguard; then
    log "adguard-update: completed"
  else
    log "ERROR: adguard-update: failed or rolled back — see output above"
    return 1
  fi
}

cmd_ddns_update() {
  # Keeps this device's own records current: DDNS_RECORD_NAME (WireGuard's
  # public endpoint) -> public IP, so a move to a different network doesn't
  # leave clients dialing a stale address, and CERT_CN (admin UI) -> LAN IP,
  # or the public IP when ADMIN_RECORD_TARGET=public (remote site). No-ops
  # quietly until deploy.sh has written device.env and the Cloudflare token exists.
  local token_file=/root/.cf-dns-token

  if [ ! -f "$DEVICE_ENV" ]; then
    log "ddns-update: no $DEVICE_ENV — skipping (redeploy with CERT_CN set)"
    return 0
  fi
  if [ ! -f "$token_file" ]; then
    log "ddns-update: no $token_file — skipping (see docs/RUNBOOK.md §5c)"
    return 0
  fi

  local CERT_CN="" DDNS_RECORD_NAME="" ADMIN_RECORD_TARGET="" CF_Token="" current_ip lan_ip admin_ip
  # shellcheck disable=SC1090
  . "$DEVICE_ENV"
  # shellcheck disable=SC1090
  . "$token_file"
  if [ -z "$CF_Token" ] || [ -z "$CERT_CN" ] || [ -z "$DDNS_RECORD_NAME" ]; then
    log "ERROR: ddns-update: CF_Token, CERT_CN or DDNS_RECORD_NAME is empty"
    return 0
  fi

  # -4: on dual-stack links (e.g. Bhopal) ifconfig.me otherwise answers with IPv6.
  current_ip=$(curl -4 -s --max-time 20 https://ifconfig.me) || true
  if [[ "$current_ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    _cf_upsert A "$CF_Token" "$DDNS_RECORD_NAME" "$current_ip"
  else
    log "WARNING: ddns-update: couldn't determine current public IP (got '$current_ip'), skipping $DDNS_RECORD_NAME"
  fi

  # IPv6 has no NAT, so the interface's stable (non-temporary) global address
  # is the public one; ULA (fc00::/7) isn't routable. None -> stale AAAA removed.
  local ipv6
  ipv6=$(ip -6 -o addr show scope global 2>/dev/null | grep -v -e temporary -e deprecated \
    | awk '{sub(/\/.*/, "", $4); print $4}' | grep -iv '^f[cd]' | head -1) || true
  _cf_upsert AAAA "$CF_Token" "$DDNS_RECORD_NAME" "$ipv6"

  lan_ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") { print $(i + 1); exit }}')
  case "${ADMIN_RECORD_TARGET:-lan}" in
    public) [[ "$current_ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] && admin_ip="$current_ip" || admin_ip="" ;;
    *) admin_ip="$lan_ip" ;;
  esac
  if [ -n "$admin_ip" ]; then
    _cf_upsert A "$CF_Token" "$CERT_CN" "$admin_ip"
  else
    log "WARNING: ddns-update: no ${ADMIN_RECORD_TARGET:-lan} IP found, skipping $CERT_CN"
  fi
}

# Creates the record if missing, updates it when the IP changed, and deletes
# it when ip is empty (e.g. the device moved to a network without IPv6).
_cf_upsert() {
  local type="$1" token="$2" name="$3" ip="$4" api lookup found record_id existing_ip="" resp
  api="https://api.cloudflare.com/client/v4/zones/${CF_ZONE_ID}/dns_records"
  lookup=$(curl -s --max-time 20 -H "Authorization: Bearer $token" \
    "${api}?type=${type}&name=${name}") || true
  found=$(python3 -c "
import json, sys
try:
    j = json.loads(sys.argv[1])
    r = j['result'] if j.get('success') else None
    print('ERR' if r is None else (r[0]['id'] + ' ' + r[0]['content'] if r else 'NEW'))
except Exception:
    print('ERR')
" "$lookup")
  read -r record_id existing_ip <<<"$found"

  case "$record_id" in
    ERR)
      log "ERROR: ddns-update: Cloudflare lookup failed for $name ($type)"
      return 0 ;;
    NEW)
      [ -n "$ip" ] || return 0
      resp=$(curl -s --max-time 20 -X POST \
        -H "Authorization: Bearer $token" -H "Content-Type: application/json" \
        --data "{\"type\":\"${type}\",\"name\":\"${name}\",\"content\":\"${ip}\",\"ttl\":300,\"proxied\":false}" \
        "$api") || true ;;
    *)
      [ "$existing_ip" = "$ip" ] && return 0
      if [ -z "$ip" ]; then
        resp=$(curl -s --max-time 20 -X DELETE \
          -H "Authorization: Bearer $token" "${api}/${record_id}") || true
      else
        resp=$(curl -s --max-time 20 -X PATCH \
          -H "Authorization: Bearer $token" -H "Content-Type: application/json" \
          --data "{\"content\":\"${ip}\"}" \
          "${api}/${record_id}") || true
      fi ;;
  esac

  if echo "$resp" | grep -q '"success":true'; then
    log "ddns-update: $name $type -> ${ip:-deleted} (was ${existing_ip:-no record})"
  else
    log "ERROR: ddns-update: Cloudflare update failed for $name ($type): $resp"
  fi
}

cmd_reboot() {
  # Unconditional weekly reboot for general hygiene (clears any slow memory
  # creep, applies a kernel update if os-update flagged reboot-required
  # earlier in the week — see cmd_os_update). Scheduled for a low-traffic
  # window (docs/RUNBOOK.md); logged before rebooting since that write must
  # land before the box actually goes down.
  log "reboot: scheduled weekly reboot starting now"
  systemctl reboot
}

# Network watchdog (docs/RUNBOOK.md §1c). A headless Pi that silently drops
# off Wi-Fi is unreachable until someone power-cycles it (2026-10-28: the
# out-of-tree sprdwl_ng Wi-Fi driver wedged after a kernel Oops and the box
# sat offline for ~37h). Runs from cron every 5 minutes; escalates while the
# LAN gateway stays unreachable: reconnect Wi-Fi, then restart
# NetworkManager/wpa_supplicant, then reboot. The offline clock lives on
# tmpfs so every boot gets a fresh window; the reboot history lives on disk
# so a dead router can't cause an endless reboot loop.
NET_WATCHDOG_RUN_DIR=${NET_WATCHDOG_RUN_DIR:-/run/pi-config-ui-net-watchdog}
NET_WATCHDOG_STATE_DIR=${NET_WATCHDOG_STATE_DIR:-/var/lib/pi-config-ui}
NET_WATCHDOG_IFACE=${NET_WATCHDOG_IFACE:-wlan0}
NET_WATCHDOG_RECONNECT_AFTER=${NET_WATCHDOG_RECONNECT_AFTER:-600}
NET_WATCHDOG_RESTART_AFTER=${NET_WATCHDOG_RESTART_AFTER:-1800}
NET_WATCHDOG_REBOOT_AFTER=${NET_WATCHDOG_REBOOT_AFTER:-5400}
NET_WATCHDOG_MAX_REBOOTS_PER_DAY=${NET_WATCHDOG_MAX_REBOOTS_PER_DAY:-3}

net_watchdog_online() {
  local gw state
  gw=$(ip -4 route show default dev "$NET_WATCHDOG_IFACE" 2>/dev/null | awk '{print $3; exit}')
  [ -n "$gw" ] || return 1
  ping -c 2 -W 3 -I "$NET_WATCHDOG_IFACE" "$gw" >/dev/null 2>&1 && return 0
  # Some routers drop ICMP; fall back to NetworkManager's own verdict.
  state=$(nmcli networking connectivity check 2>/dev/null) || true
  [ "$state" = "full" ] || [ "$state" = "limited" ]
}

# /var/log is Armbian's zram ramlog, synced to the SD card only daily, so a
# hard reset loses every log since midnight. These two files live on the SD
# card and are fsync'd per write; they are how the next outage gets diagnosed.
BLACKBOX_MAX_BYTES=${BLACKBOX_MAX_BYTES:-1048576}

blackbox_append() {
  local file="$1" line="$2"
  if [ -f "$file" ] && [ "$(stat -c %s "$file" 2>/dev/null || echo 0)" -ge "$BLACKBOX_MAX_BYTES" ]; then
    mv -f "$file" "$file.1"
  fi
  printf '%s\n' "$line" >>"$file"
  sync "$file" 2>/dev/null || true
}

net_watchdog_snapshot() {
  local temp wifi
  temp=$(awk '{printf "%d", $1/1000}' /sys/class/thermal/thermal_zone0/temp 2>/dev/null) || true
  wifi=$(timeout 10 iw dev "$NET_WATCHDOG_IFACE" link 2>/dev/null | awk '/^Connected to/{b=$3} /SSID:/{s=$2} /signal:/{g=$2} END{if (b) print s "/" b "/" g "dBm"}') || true
  printf 'up=%ss temp=%sC load=%s memavail=%sMB wifi=%s' \
    "$(cut -d. -f1 /proc/uptime 2>/dev/null)" "${temp:-?}" \
    "$(cut -d' ' -f1 /proc/loadavg 2>/dev/null)" \
    "$(awk '/^MemAvailable:/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null)" "${wifi:-none}"
}

cmd_net_watchdog() {
  local now since offline step history recent online=offline
  now=${NET_WATCHDOG_NOW:-$(date +%s)}
  mkdir -p "$NET_WATCHDOG_RUN_DIR" "$NET_WATCHDOG_STATE_DIR"
  since="$NET_WATCHDOG_RUN_DIR/offline_since"
  step="$NET_WATCHDOG_RUN_DIR/last_step"
  history="$NET_WATCHDOG_STATE_DIR/net-watchdog-reboots"

  net_watchdog_online && online=online
  blackbox_append "$NET_WATCHDOG_STATE_DIR/blackbox.log" \
    "$(date -Is) $online step=$(cat "$step" 2>/dev/null || echo -) $(net_watchdog_snapshot)"

  if [ "$online" = online ]; then
    if [ -f "$since" ]; then
      log "net-watchdog: network restored after $(( now - $(cat "$since") ))s offline"
      rm -f "$since" "$step"
    fi
    return 0
  fi

  [ -f "$since" ] || { echo "$now" >"$since"; log "WARNING: net-watchdog: $NET_WATCHDOG_IFACE has no reachable gateway, starting offline clock"; }
  offline=$(( now - $(cat "$since") ))

  if [ "$offline" -ge "$NET_WATCHDOG_REBOOT_AFTER" ]; then
    recent=0
    if [ -f "$history" ]; then
      recent=$(awk -v cutoff=$(( now - 86400 )) '$1 >= cutoff' "$history" | wc -l | tr -d ' ')
    fi
    if [ "$recent" -ge "$NET_WATCHDOG_MAX_REBOOTS_PER_DAY" ]; then
      [ "$(cat "$step" 2>/dev/null)" = "reboot-capped" ] || log "ERROR: net-watchdog: offline ${offline}s but already rebooted $recent time(s) in 24h, not rebooting again until the window clears"
      echo reboot-capped >"$step"
    else
      echo "$now" >>"$history"
      log "ERROR: net-watchdog: offline ${offline}s (>= ${NET_WATCHDOG_REBOOT_AFTER}s), rebooting"
      sync
      # Not run_system_locked: on 2026-10-28 os-update itself hung behind the
      # same fault, and waiting on its lock would have blocked recovery forever.
      systemctl --no-block reboot
      return 0
    fi
  fi

  if [ "$offline" -ge "$NET_WATCHDOG_RESTART_AFTER" ] && [ "$(cat "$step" 2>/dev/null)" != "restart" ] && [ "$(cat "$step" 2>/dev/null)" != "reboot-capped" ]; then
    log "WARNING: net-watchdog: offline ${offline}s, restarting NetworkManager and wpa_supplicant"
    echo restart >"$step"
    # Bounded: a wedged sprdwl_ng driver can leave these blocked in the kernel.
    timeout 120 systemctl restart wpa_supplicant NetworkManager 2>&1 || log "ERROR: net-watchdog: network service restart failed"
  elif [ "$offline" -ge "$NET_WATCHDOG_RECONNECT_AFTER" ] && [ ! -s "$step" ]; then
    log "WARNING: net-watchdog: offline ${offline}s, asking NetworkManager to reconnect $NET_WATCHDOG_IFACE"
    echo reconnect >"$step"
    timeout 60 nmcli device connect "$NET_WATCHDOG_IFACE" 2>&1 || log "ERROR: net-watchdog: reconnect of $NET_WATCHDOG_IFACE failed"
  fi
  return 0
}

# Long-running (pi-config-ui-kernel-blackbox.service): copies kernel
# warnings/errors (Oops, hung task, driver errors) to the SD card as they
# happen, so the lead-up to a freeze survives the power-pull that ends it.
cmd_kernel_blackbox() {
  local file="${NET_WATCHDOG_STATE_DIR}/kernel.log" line
  mkdir -p "$NET_WATCHDOG_STATE_DIR"
  blackbox_append "$file" "$(date -Is) --- kernel-blackbox started, boot $(cat /proc/sys/kernel/random/boot_id 2>/dev/null)"
  journalctl -k -f -n 0 -p warning -o short-iso --no-pager | while IFS= read -r line; do
    blackbox_append "$file" "$line"
  done
}

cmd_boot_check() {
  # Runs once per boot via pi-config-ui-boot-check.service. Covers "the
  # system boots fine but pi-config-ui/a package it needs is broken" — NOT
  # a kernel/bootloader that fails to boot at all, which this Pi Zero W's
  # hardware has no A/B/tryboot scheme to recover from automatically (see
  # docs/RUNBOOK.md). Rollback is best-effort: only packages whose
  # pre-upgrade .deb was preserved by cmd_os_update's snapshot step can
  # actually be reverted.
  local port code healthy=0 attempt
  port=$(ss -tlnp 2>/dev/null | grep uvicorn | grep -oE ':[0-9]+' | head -1 | tr -d ':') || true
  port="${port:-443}"

  for attempt in $(seq 1 18); do
    code=$(curl -sk -o /dev/null -w "%{http_code}" --max-time 5 "https://localhost:${port}/" 2>/dev/null || true)
    code="${code:-000}"
    if [ "$code" = "303" ] || [ "$code" = "200" ]; then
      healthy=1
      break
    fi
    sleep 10
  done

  local pending
  pending=$(state_get pending_update_backup)

  if [ "$healthy" = "1" ]; then
    if [ -n "$pending" ]; then
      state_unset pending_update_backup
      state_unset rollback_attempted
      log "boot-check: healthy — confirming last update as good"
    fi
    return 0
  fi

  log "WARNING: boot-check: pi-config-ui not healthy after boot, attempting restart"
  systemctl restart pi-config-ui || true
  # Poll, don't guess a fixed sleep: uvicorn's own import/startup on this
  # CPU has consistently taken ~20s in practice (single ARMv6 core, no
  # JIT — same observation as deploy.sh's restart_services) — a single
  # fixed sleep shorter than that produces a false "still unhealthy" alert
  # for a restart that actually would have succeeded a few seconds later.
  local restart_healthy=0
  for attempt in $(seq 1 9); do
    sleep 10
    code=$(curl -sk -o /dev/null -w "%{http_code}" --max-time 5 "https://localhost:${port}/" 2>/dev/null || true)
    code="${code:-000}"
    if [ "$code" = "303" ] || [ "$code" = "200" ]; then
      restart_healthy=1
      break
    fi
  done
  if [ "$restart_healthy" = "1" ]; then
    log "boot-check: recovered after restart"
    if [ -n "$pending" ]; then
      state_unset pending_update_backup
      state_unset rollback_attempted
    fi
    return 0
  fi

  local already_attempted
  already_attempted=$(state_get rollback_attempted)
  local reverted=() unavailable=()

  if [ -n "$pending" ] && [ "$already_attempted" != "1" ] && [ -f "$pending/packages.txt" ]; then
    log "WARNING: boot-check: still unhealthy — attempting package rollback from $pending"
    while read -r pkgver; do
      [ -z "$pkgver" ] && continue
      local pkg="${pkgver%%=*}"
      local deb
      deb=$(find "$pending" -maxdepth 1 -name "${pkg%%:*}_*.deb" 2>/dev/null | head -1)
      if [ -n "$deb" ]; then
        if apt-get install -y --allow-downgrades "$deb" >/dev/null 2>&1; then
          reverted+=("$pkgver")
        else
          unavailable+=("$pkgver (found .deb but install failed)")
        fi
      else
        unavailable+=("$pkgver (no cached .deb to revert to)")
      fi
    done < "$pending/packages.txt"

    state_set rollback_attempted "1"
    local reverted_str unavailable_str
    reverted_str=$(IFS='|'; echo "${reverted[*]:-}")
    unavailable_str=$(IFS='|'; echo "${unavailable[*]:-}")
    write_rollback_alert "pi-config-ui failed its post-update health check; attempted package rollback" "$reverted_str" "$unavailable_str"

    if [ "${#reverted[@]}" -gt 0 ]; then
      log "boot-check: reverted ${#reverted[@]} package(s), rebooting to apply"
      systemctl reboot
      return 0
    fi
  else
    write_rollback_alert "pi-config-ui failed its post-boot health check; no safe automatic rollback available (no pending update to blame, or already attempted once)" "" ""
  fi

  log "ERROR: boot-check: pi-config-ui still unhealthy and no further automatic action will be taken — manual intervention required"
}

# --- Wi-Fi recovery: gate --------------------------------------------------
#
# HDMI+keyboard fallback for when this Pi has no working network at all (so
# the web GUI is unreachable too) — see docs/RUNBOOK.md §1b. Triggered by
# wifi-recovery-check.service (boot) and 99-wifi-recovery.rules (HDMI
# hotplug, via `systemctl start --no-block`). Safe to invoke unconditionally
# and repeatedly — a no-op unless a monitor is attached AND there's no
# working network.

_WIFI_HDMI_STATUS_GLOB="/sys/class/drm/card*-HDMI-A-1/status"

wifi_hdmi_connected() {
  local f
  for f in $_WIFI_HDMI_STATUS_GLOB; do
    [ -f "$f" ] || continue
    if [ "$(cat "$f" 2>/dev/null)" = "connected" ]; then
      return 0
    fi
  done
  return 1
}

wifi_network_connected() {
  local state
  state=$(nmcli networking connectivity check 2>/dev/null) || true
  [ "$state" = "full" ] || [ "$state" = "limited" ]
}

cmd_wifi_recovery_check() {
  if ! wifi_hdmi_connected; then
    log "wifi-recovery-check: no HDMI monitor attached — nothing to do"
    return 0
  fi

  if wifi_network_connected; then
    log "wifi-recovery-check: HDMI attached but already connected — nothing to do"
    return 0
  fi

  log "wifi-recovery-check: HDMI attached and no working network — launching recovery console on tty1"

  # getty@tty1 would otherwise also be reading/writing tty1 concurrently,
  # producing garbled interleaved output with whiptail. `systemctl stop`
  # blocks until getty@tty1 has actually exited, so by the time the
  # `systemctl start` below runs, tty1 is guaranteed free — this ordering
  # (stop fully, THEN start the console unit) avoids a race where the
  # console unit's own TTYPath session setup could otherwise briefly
  # overlap with getty still holding the same tty as its controlling
  # terminal (see wifi-recovery-console.service). Always restore getty
  # afterward, even on error/interruption — leaving the Pi without a login
  # prompt on tty1 would be worse than the problem this exists to fix.
  systemctl stop getty@tty1.service || true
  trap 'systemctl start getty@tty1.service || true' EXIT

  # A separate unit owns TTYPath=/dev/tty1 — `systemctl start` blocks until
  # that oneshot unit's ExecStart (cmd_wifi_recovery_console, below) fully
  # exits, with systemd (not this function) responsible for the TTY
  # session/ncurses-input setup whiptail needs.
  systemctl start wifi-recovery-console.service || true

  log "wifi-recovery-check: recovery console exited"
}

# --- Wi-Fi recovery: interactive console ------------------------------------
#
# Runs on the physical HDMI console only (invoked by
# wifi-recovery-console.service, never over SSH/network — the whole point
# is to work when there is no network). Uses exactly the same nmcli verbs
# as app/network.py's GUI Wi-Fi feature (device wifi list, device wifi
# connect <ssid> password <psk>, connection show) — both are just clients
# of NetworkManager's own /etc/NetworkManager/system-connections profile
# store, so a network added here shows up in the GUI's known-networks list
# and vice versa, with no sync logic needed.
#
# Field-splitting below is a naive split on colons — the same tradeoff
# app/network.py's _parse_nmcli_terse acknowledges (an SSID containing a
# literal colon would need its escape-aware regex instead). Fine for an
# interactively-operated recovery console.
#
# Unlike every other cmd_* here, this runs interactively — nmcli/whiptail
# non-zero exits (Cancel/Escape, a failed connect attempt) are normal
# control flow, not fatal script errors. Every one is explicitly guarded
# (`|| true`) below: under maintenance.sh's own `set -euo pipefail`, an
# unguarded failing command aborts the ENTIRE script immediately at that
# line — before even reaching a `return` on the next line — so e.g.
# pressing Escape on a plain informational msgbox would otherwise kill the
# whole recovery console instead of just dismissing the dialog.

_WIFI_TITLE="Keekar's Pi VPN — Wi-Fi Recovery"

wifi_scan_networks() {
  nmcli -t -f SSID,SIGNAL,SECURITY device wifi list --rescan yes 2>/dev/null
}

wifi_known_networks() {
  nmcli -t -f NAME,TYPE connection show 2>/dev/null | awk -F: '$2 == "802-11-wireless" || $2 == "wifi" { print $1 }'
}

wifi_current_status() {
  local dev_line ssid ip
  dev_line=$(nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device status 2>/dev/null | awk -F: '$2 == "wifi" { print }' | head -1) || true
  ssid=$(echo "$dev_line" | cut -d: -f4)
  ip=$(nmcli -t -f IP4.ADDRESS device show "$(echo "$dev_line" | cut -d: -f1)" 2>/dev/null | head -1 | cut -d: -f2) || true
  if [ -n "$ssid" ] && [ "$ssid" != "--" ]; then
    printf 'Connected to: %s\nIP address: %s\n' "$ssid" "${ip:-none yet}"
  else
    echo "Not connected to any Wi-Fi network."
  fi
}

wifi_menu_scan_and_connect() {
  local raw menu_items=() ssid signal security count=0
  raw=$(wifi_scan_networks) || true
  if [ -z "$raw" ]; then
    whiptail --title "$_WIFI_TITLE" --msgbox "No networks found in range. Try again, or check the Pi is near the router." 10 60 || true
    return 0
  fi
  # Dedup by SSID, keep the strongest signal seen (same intent as
  # app/network.py's scan_wifi, simplified for a bash menu).
  declare -A best_signal best_security
  while IFS=: read -r ssid signal security; do
    [ -z "$ssid" ] && continue
    local prev="${best_signal[$ssid]:-}"
    if [ -z "$prev" ] || [ "${signal:-0}" -gt "$prev" ]; then
      best_signal["$ssid"]="${signal:-0}"
      best_security["$ssid"]="${security:-open}"
    fi
  done <<< "$raw"

  for ssid in "${!best_signal[@]}"; do
    menu_items+=("$ssid" "signal ${best_signal[$ssid]}% • ${best_security[$ssid]}")
    count=$((count + 1))
  done
  if [ "$count" -eq 0 ]; then
    whiptail --title "$_WIFI_TITLE" --msgbox "No networks found in range." 10 60 || true
    return 0
  fi

  local chosen
  chosen=$(whiptail --title "$_WIFI_TITLE" --menu "Select a network to connect to:" 20 70 10 "${menu_items[@]}" 3>&1 1>&2 2>&3) || return 0
  wifi_connect_with_password "$chosen" || true
}

wifi_menu_known_networks() {
  local names menu_items=() name count=0
  names=$(wifi_known_networks) || true
  if [ -z "$names" ]; then
    whiptail --title "$_WIFI_TITLE" --msgbox "No previously-saved Wi-Fi networks found." 10 60 || true
    return 0
  fi
  while IFS= read -r name; do
    [ -z "$name" ] && continue
    menu_items+=("$name" "")
    count=$((count + 1))
  done <<< "$names"
  if [ "$count" -eq 0 ]; then
    whiptail --title "$_WIFI_TITLE" --msgbox "No previously-saved Wi-Fi networks found." 10 60 || true
    return 0
  fi

  local chosen
  chosen=$(whiptail --title "$_WIFI_TITLE" --menu "Reconnect to a known network:" 20 70 10 "${menu_items[@]}" 3>&1 1>&2 2>&3) || return 0
  if nmcli connection up "$chosen" >/tmp/wifi-recovery-result 2>&1; then
    whiptail --title "$_WIFI_TITLE" --msgbox "Connected to $chosen." 10 60 || true
  else
    whiptail --title "$_WIFI_TITLE" --msgbox "Failed to connect:"$'\n'"$(cat /tmp/wifi-recovery-result)" 15 70 || true
  fi
}

wifi_menu_manual_entry() {
  local ssid
  ssid=$(whiptail --title "$_WIFI_TITLE" --inputbox "Enter the network name (SSID):" 10 60 3>&1 1>&2 2>&3) || return 0
  [ -z "$ssid" ] && return 0
  wifi_connect_with_password "$ssid" || true
}

wifi_connect_with_password() {
  local ssid="$1" psk=""
  if whiptail --title "$_WIFI_TITLE" --yesno "Does '$ssid' require a password?" 10 60; then
    psk=$(whiptail --title "$_WIFI_TITLE" --passwordbox "Enter the password for '$ssid':" 10 60 3>&1 1>&2 2>&3) || return 0
  fi

  whiptail --title "$_WIFI_TITLE" --infobox "Connecting to $ssid ..." 8 60 || true
  local connect_ok=0
  if [ -n "${psk:-}" ]; then
    # Same command app/network.py's wifi_connect runs for a new SSID+PSK —
    # this both saves the profile AND connects, identical to the GUI.
    nmcli device wifi connect "$ssid" password "$psk" >/tmp/wifi-recovery-result 2>&1 || connect_ok=1
  else
    nmcli device wifi connect "$ssid" >/tmp/wifi-recovery-result 2>&1 || connect_ok=1
  fi

  if [ "$connect_ok" -eq 0 ]; then
    whiptail --title "$_WIFI_TITLE" --msgbox "Connected to $ssid." 10 60 || true
  else
    whiptail --title "$_WIFI_TITLE" --msgbox "Failed to connect:"$'\n'"$(cat /tmp/wifi-recovery-result)" 15 70 || true
  fi
}

wifi_main_menu() {
  while true; do
    local choice status
    if choice=$(whiptail --title "$_WIFI_TITLE" --menu "$(wifi_current_status)"$'\n\nWhat would you like to do?' 20 70 6 \
      "1" "Scan for networks and connect" \
      "2" "Connect to a previously-saved network" \
      "3" "Enter a network name manually (hidden SSID)" \
      "4" "Refresh status" \
      "5" "Exit to login prompt" \
      3>&1 1>&2 2>&3); then
      status=0
    else
      status=$?
    fi
    if [ "$status" -ne 0 ]; then
      break
    fi
    case "$choice" in
      1) wifi_menu_scan_and_connect ;;
      2) wifi_menu_known_networks ;;
      3) wifi_menu_manual_entry ;;
      4) ;;
      5) break ;;
    esac
  done
}

cmd_wifi_recovery_console() {
  wifi_main_menu
}

case "${1:-}" in
  health) run_system_locked 0 health cmd_health ;;
  cert-renew) cmd_cert_renew ;;
  cleanup) run_system_locked 0 cleanup cmd_cleanup ;;
  os-update) run_system_locked 0 os-update cmd_os_update ;;
  adguard-update) run_system_locked 0 adguard-update cmd_adguard_update ;;
  ddns-update) cmd_ddns_update ;;
  wg-guard) cmd_wg_guard ;;
  reboot) run_system_locked 7200 reboot cmd_reboot ;;
  boot-check) run_system_locked 0 boot-check cmd_boot_check ;;
  wifi-recovery-check) cmd_wifi_recovery_check ;;
  wifi-recovery-console) cmd_wifi_recovery_console ;;
  net-watchdog) cmd_net_watchdog ;;
  kernel-blackbox) cmd_kernel_blackbox ;;
  *) echo "Usage: $0 {health|cert-renew|cleanup|os-update|adguard-update|ddns-update|wg-guard|reboot|boot-check|wifi-recovery-check|wifi-recovery-console|net-watchdog|kernel-blackbox}" >&2; exit 1 ;;
esac
