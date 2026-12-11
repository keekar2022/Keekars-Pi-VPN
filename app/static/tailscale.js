// Concept: Mukesh Kesharwani
// Contact: mukesh.kesharwani@adobe.com
// All tailnet-supplied values are rendered with textContent, never innerHTML.

function setStatus(msg, ok) {
  const el = document.getElementById("ts-status");
  el.textContent = msg;
  el.className = ok ? "ok" : "error";
}

function cell(text, cls) {
  const td = document.createElement("td");
  td.textContent = text;
  if (cls) td.className = cls;
  return td;
}

function row(tbody, values) {
  const tr = document.createElement("tr");
  for (const v of values) tr.appendChild(v instanceof Node ? v : cell(v));
  tbody.appendChild(tr);
  return tr;
}

function yesNo(value) {
  return cell(value ? "yes" : "no", value ? "ok" : "error");
}

function button(label, onClick) {
  const td = document.createElement("td");
  const btn = document.createElement("button");
  btn.textContent = label;
  btn.addEventListener("click", () => onClick(btn));
  td.appendChild(btn);
  return td;
}

async function api(path, body) {
  const res = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || "Request failed");
  return data;
}

function renderSelf(info) {
  const tbody = document.querySelector("#ts-self tbody");
  tbody.innerHTML = "";
  row(tbody, ["Name", info.dns_name || info.hostname]);
  row(tbody, ["Tailscale IPs", info.ips.join(", ")]);
  row(tbody, ["State", info.backend_state + (info.online ? " (online)" : " (offline)")]);
  row(tbody, ["Tags", info.tags.join(", ") || "-"]);
  row(tbody, ["Home relay (DERP)", info.relay || "-"]);
  row(tbody, ["Tailscale SSH", info.ssh ? "enabled" : "disabled"]);
  row(tbody, ["Node key expiry", info.key_expiry ? new Date(info.key_expiry).toLocaleString() : "disabled (tagged device)"]);
  row(tbody, ["Version", info.version]);
}

function renderRoles(info) {
  const tbody = document.querySelector("#ts-roles tbody");
  tbody.innerHTML = "";
  row(tbody, ["Node", yesNo(info.backend_state === "Running"), yesNo(info.online), ""]);
  for (const r of info.routes) {
    row(tbody, ["Subnet " + r.route + (r.primary ? " (primary)" : ""), yesNo(true), yesNo(r.approved), ""]);
  }
  const exit = info.exit_node;
  const label = exit.preference ? "Turn exit node off" : "Turn exit node on";
  row(tbody, ["Exit node", yesNo(exit.advertised), yesNo(exit.approved), button(label, (btn) => toggleExit(btn, !exit.preference))]);
}

function renderPeers(info) {
  const tbody = document.querySelector("#ts-peers tbody");
  tbody.innerHTML = "";
  for (const p of info.peers) {
    const ip = p.ips.find((a) => !a.includes(":")) || p.ips[0] || "";
    row(tbody, [p.name, p.os, cell(p.online ? "online" : "offline", p.online ? "ok" : "error"), ip, p.connection,
      ip ? button("Ping", (btn) => pingPeer(btn, ip)) : ""]);
  }
}

async function load() {
  try {
    const info = await api("/api/tailscale/status");
    renderSelf(info);
    renderRoles(info);
    renderPeers(info);
  } catch (err) {
    setStatus("Could not read Tailscale status: " + err.message, false);
  }
}

async function toggleExit(btn, enabled) {
  btn.disabled = true;
  try {
    await api("/api/tailscale/exit-node", { enabled });
    setStatus("Exit node " + (enabled ? "enabled" : "disabled") + ".", true);
    await load();
  } catch (err) {
    setStatus("Exit node change failed: " + err.message, false);
    btn.disabled = false;
  }
}

async function pingPeer(btn, ip) {
  const out = document.getElementById("ts-ping-output");
  btn.disabled = true;
  out.classList.remove("hidden");
  out.textContent = "Pinging " + ip + " ...";
  try {
    const result = await api("/api/tailscale/ping", { peer: ip });
    out.textContent = result.output.join("\n") || (result.ok ? "pong" : "no reply");
  } catch (err) {
    out.textContent = "Ping failed: " + err.message;
  }
  btn.disabled = false;
}

async function runNetcheck(btn) {
  const table = document.getElementById("ts-netcheck-result");
  const tbody = table.querySelector("tbody");
  btn.disabled = true;
  btn.textContent = "Checking (up to 40s) ...";
  try {
    const r = await api("/api/tailscale/netcheck", {});
    tbody.innerHTML = "";
    row(tbody, ["UDP", yesNo(r.udp)]);
    row(tbody, ["IPv4 / IPv6", (r.ipv4 ? "yes" : "no") + " / " + (r.ipv6 ? "yes" : "no")]);
    row(tbody, ["Public IPv4", r.public_ipv4 || "-"]);
    row(tbody, ["Hard NAT (CGNAT-like)", r.hard_nat ? "yes - direct paths may need a relay" : "no"]);
    row(tbody, ["Port mapping", r.port_mapping.join(", ") || "none"]);
    row(tbody, ["Nearest relay", r.preferred_derp === null ? "-" : "region " + r.preferred_derp + " (" + r.preferred_derp_ms + " ms)"]);
    table.classList.remove("hidden");
  } catch (err) {
    setStatus("Network check failed: " + err.message, false);
  }
  btn.disabled = false;
  btn.textContent = "Run network check";
}

document.getElementById("ts-netcheck").addEventListener("click", (e) => runNetcheck(e.target));
load();
