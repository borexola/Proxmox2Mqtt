"use strict";
// Proxmox2Mqtt dashboard. Reads /api/state every few seconds and /api/history once a minute.
// Everything is built with DOM calls and textContent (never innerHTML), so names that come from the
// servers can't inject markup; styles are set through the CSSOM, which the page's CSP allows.

const REFRESH_MS = 5000;
const HISTORY_MS = 60000;
let S = null; // the last /api/state
let H = { nodes: {}, guests: {}, step: 60 }; // the last /api/history
let session = { user: null, logout: false, password: false, sso: false, setup: false };
let page = "overview"; // set from the address once PAGES exists (below)
const ui = loadUi();
const sorts = {};
const filters = { text: "", show: "all", eventSev: "all" };
let hover = null; // {id, frac}: the chart the pointer is over, kept across re-renders
let detail = null; // the vmid whose details are open (#guests/<vmid>)
let lastHistory = 0;

function loadUi() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("proxmox2mqtt-ui") || "{}") || {}; } catch { saved = {}; }
  return { range: 3600, guestView: "cards", theme: "auto", ...saved };
}
function saveUi() { try { localStorage.setItem("proxmox2mqtt-ui", JSON.stringify(ui)); } catch { /* private mode */ } }

// ---- helpers -------------------------------------------------------------------------------------

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  append(el, kids);
  return el;
}
function append(el, kids) {
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
function s(tag, attrs, ...kids) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined) el.setAttribute(k, v);
  for (const kid of kids) if (kid) el.append(kid);
  return el;
}
const ICONS = {
  overview: "M3 3h7v7H3z M14 3h7v7h-7z M14 14h7v7h-7z M3 14h7v7H3z",
  guests: "M3 4h18v12H3z M8 20h8 M12 16v4",
  storage: "M4 6c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3z M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6 M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3",
  backups: "M12 3 4 6v6c0 5 3.4 8.3 8 9 4.6-.7 8-4 8-9V6z M9 12l2 2 4-4",
  hardware: "M6 6h12v12H6z M9.5 9.5h5v5h-5z M9 2v4 M15 2v4 M9 18v4 M15 18v4 M2 9h4 M2 15h4 M18 9h4 M18 15h4",
  settings: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z",
  events: "M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9 M10.3 21a1.94 1.94 0 0 0 3.4 0",
  check: "M20 6 9 17l-5-5",
  alert: "M12 9v4 M12 17h.01 M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
  crit: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20z M15 9l-6 6 M9 9l6 6",
  gift: "M20 12v9H4v-9 M2 7h20v5H2z M12 21V7 M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7z M12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z",
  x: "M18 6 6 18 M6 6l12 12",
  info: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20z M12 16v-4 M12 8h.01",
  server: "M3 4h18v6H3z M3 14h18v6H3z M7 7h.01 M7 17h.01",
  sun: "M12 3V1 M12 23v-2 M4.2 4.2 2.8 2.8 M21.2 21.2l-1.4-1.4 M1 12h2 M21 12h2 M4.2 19.8l-1.4 1.4 M21.2 2.8l-1.4 1.4 M12 7a5 5 0 1 0 0 10 5 5 0 0 0 0-10z",
  moon: "M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z",
  auto: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z M12 3v18",
  logout: "M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4 M16 17l5-5-5-5 M21 12H9",
  disk: "M22 12H2 M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z M6 16h.01 M10 16h.01",
  chip: "M6 6h12v12H6z M9.5 9.5h5v5h-5z M9 2v4 M15 2v4 M9 18v4 M15 18v4 M2 9h4 M2 15h4 M18 9h4 M18 15h4",
  net: "M5 12.6a10 10 0 0 1 14 0 M8.5 16.4a5 5 0 0 1 7 0 M2 8.8a15 15 0 0 1 20 0 M12 20h.01",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14z M21 21l-4.3-4.3",
  list: "M8 6h13 M8 12h13 M8 18h13 M3 6h.01 M3 12h.01 M3 18h.01",
  grid: "M3 3h7v7H3z M14 3h7v7h-7z M14 14h7v7h-7z M3 14h7v7H3z",
  clock: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20z M12 6v6l4 2",
  camera: "M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3z M12 10a3 3 0 1 0 0 6 3 3 0 0 0 0-6z",
  power: "M12 2v10 M18.4 6.6a9 9 0 1 1-12.8 0",
  link: "M9 17H7A5 5 0 0 1 7 7h2 M15 7h2a5 5 0 1 1 0 10h-2 M8 12h8",
  therm: "M14 14.8V4a2 2 0 0 0-4 0v10.8a4 4 0 1 0 4 0z",
  bolt: "M13 2 3 14h9l-1 8 10-12h-9z",
  fan: "M12 12m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0 M12 10c-1-4 0-7 3-7s3 3-1 6 M14 12c4-1 7 0 7 3s-3 3-6-1 M12 14c1 4 0 7-3 7s-3-3 1-6 M10 12c-4 1-7 0-7-3s3-3 6 1",
  archive: "M3 4h18v4H3z M5 8v11a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8 M10 12h4",
  arrow: "M5 12h14 M13 6l6 6-6 6",
  agent: "M12 2a4 4 0 0 1 4 4v1h1a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3v-8a3 3 0 0 1 3-3h1V6a4 4 0 0 1 4-4z M9 13h.01 M15 13h.01",
};
const icon = (name, cls = "") => s("svg", { class: `icon ${cls}`, viewBox: "0 0 24 24", "aria-hidden": "true" }, s("path", { d: ICONS[name] || ICONS.info }));

const num = (v) => typeof v === "number" && isFinite(v);
const clamp = (v, lo = 0, hi = 1) => Math.max(lo, Math.min(hi, v));
const ratio = (a, b) => (num(a) && num(b) && b > 0 ? (100 * a) / b : null);
function bytes(v, digits = 1) {
  if (!num(v)) return "–";
  const u = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  let i = 0;
  while (Math.abs(v) >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(i && v < 100 ? digits : 0)} ${u[i]}`;
}
function rate(v) {
  if (!num(v)) return "–";
  const u = ["B/s", "kB/s", "MB/s", "GB/s"];
  let i = 0;
  while (v >= 1000 && i < u.length - 1) { v /= 1000; i++; }
  return `${v.toFixed(i && v < 100 ? 1 : 0)} ${u[i]}`;
}
function rateAxis(v) { // short labels for a chart's axis: 2.5M, 750k
  if (!num(v)) return "";
  if (v >= 1e9) return `${Number((v / 1e9).toFixed(1))}G`;
  if (v >= 1e6) return `${Number((v / 1e6).toFixed(1))}M`;
  if (v >= 1e3) return `${Math.round(v / 1e3)}k`;
  return String(Math.round(v));
}
const pct = (v, d = 0) => (num(v) ? `${v.toFixed(d)}%` : "–");
const fix = (v, d = 1, unit = "") => (num(v) ? `${Number(v.toFixed(d))}${unit}` : "–");
function duration(sec) {
  if (!num(sec) || sec <= 0) return "–";
  const d = Math.floor(sec / 86400), hh = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d >= 365) return `${(d / 365).toFixed(1)} y`;
  return d ? `${d}d ${hh}h` : hh ? `${hh}h ${m}m` : `${Math.max(m, 1)}m`;
}
function ago(epoch) {
  if (!num(epoch) || !S) return "–";
  const sec = S.now - epoch;
  if (sec < 0) return "in " + duration(-sec);
  if (sec < 60) return "just now";
  return duration(sec) + " ago";
}
function when(epoch, withYear = false) {
  if (!num(epoch)) return "–";
  return new Date(epoch * 1000).toLocaleString([], { year: withYear ? "numeric" : undefined, month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}
const clock = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
function level(v, warn, crit) {
  if (!num(v)) return "";
  if (num(crit) && v >= crit) return "crit";
  if (num(warn) && v >= warn) return "warn";
  return "ok";
}
const dot = (cls) => h("span", { class: `dot ${cls || ""}` });
const tag = (cls, ...kids) => h("span", { class: `tag ${cls || ""}` }, ...kids);
function bar(value, warn, crit, cls = "") {
  const w = num(value) ? clamp(value / 100) * 100 : 0;
  const lv = level(value, warn, crit);
  return h("div", { class: `bar ${lv === "ok" ? "" : lv} ${cls}` }, h("span", { style: `width:${w}%` }));
}
const cellbar = (value, warn, crit, text) => h("div", { class: "cellbar" }, bar(value, warn, crit), h("span", {}, text ?? pct(value)));
const meter = (k, value, warn, crit, text) => h("div", { class: "meter" }, h("span", { class: "k" }, k), bar(value, warn, crit), h("span", { class: "v" }, text ?? pct(value)));
const kv = (rows) => h("div", { class: "kv" }, rows.filter(Boolean).map(([k, v]) => [h("div", { class: "k" }, k), h("div", { class: "v" }, v)]));
const card = (cls, ...kids) => h("div", { class: `card ${cls || ""}` }, ...kids);
const cardHead = (title, right, iconName) => h("div", { class: "card-head" }, h("h3", {}, iconName ? icon(iconName, "sm") : null, title), right || null);
const L = () => S.limits;
// SSDs and NVMe drives run warmer than hard drives: each has its own limit.
const diskHot = (d) => (["ssd", "nvme"].includes((d.kind || "").toLowerCase()) ? S.limits.ssd_temp_warn ?? 70 : S.limits.disk_temp_warn);
const go = (p) => () => { page = p; detail = null; history.replaceState(null, "", "#" + p); window.scrollTo(0, 0); render(); };
const CPU_KEYS = ["cpu_package", "cpu_tctl"];
const cpuTemp = (n) => (n.sensors || []).find((r) => CPU_KEYS.includes(r.key)) || (n.sensors || []).find((r) => r.kind === "temperature" && r.key.startsWith("cpu"));
const BAD_QMP = ["io-error", "internal-error", "guest-panicked"];
const guestDisk = (g) => (g.fs_fullest ? g.fs_fullest.used_percent : g.kind === "lxc" ? ratio(g.disk_used, g.disk_total) : null);

// ---- what is wrong right now ---------------------------------------------------------------------

function problems() {
  const out = [];
  const add = (sev, text, what, where) => out.push({ sev, text, what, where });
  if (!S.api_ok) add("crit", "Proxmox API unreachable: the values shown are from the last good read", "monitor", "overview");
  if (num(S.updated) && S.now - S.updated > Math.max(3 * S.poll, 120)) add("warn", `No new data for ${duration(S.now - S.updated)}`, "monitor", "overview");
  const snap = S.snapshot;
  if (!snap) return out;
  const lim = L();
  for (const n of snap.nodes) {
    if (n.status !== "online") add("crit", `Node ${n.name} is ${n.status}`, n.name, "overview");
    for (const sv of Object.values(n.services || {})) if (sv.active === "failed") add("crit", `Service ${sv.name} has failed`, n.name, "overview");
    for (const i of Object.values(n.interfaces || {})) if (i.active === false) add("crit", `Network ${i.name} is down`, n.name, "overview");
    for (const r of n.sensors || []) {
      if (CPU_KEYS.includes(r.key)) {
        if (r.value >= lim.cpu_temp_warn) add(r.value >= lim.cpu_temp_warn + 10 ? "crit" : "warn", `CPU at ${fix(r.value, 0)} °C`, n.name, "hardware");
      } else if (r.kind === "temperature" && num(r.limit) && r.value >= r.limit - 10) add(r.value >= r.limit ? "crit" : "warn", `${r.name} at ${fix(r.value, 0)} °C (limit ${r.limit} °C)`, n.name, "hardware");
      if (r.kind === "fan" && r.value === 0 && lim.fan_stop_warn !== false) add("warn", `${r.name} is not turning`, n.name, "hardware");
      if (r.key === "mem_errors_uncorrected" && r.value > 0) add("crit", `${r.value} uncorrected memory errors`, n.name, "hardware");
    }
    if (num(n.cert_expires) && n.cert_expires - S.now < lim.cert_warn_days * 86400) add(n.cert_expires < S.now ? "crit" : "warn", `Certificate ${n.cert_expires < S.now ? "expired" : "expires"} ${ago(n.cert_expires)}`, n.name, "overview");
    const root = ratio(n.rootfs_used, n.rootfs_total);
    if (num(root) && root >= lim.storage_warn_percent) add("warn", `Root disk ${pct(root)} full`, n.name, "storage");
    if (num(n.pressure_io) && n.pressure_io >= lim.pressure_warn) add("warn", `Waiting on IO ${pct(n.pressure_io)} of the time`, n.name, "overview");
    if (num(n.pressure_mem) && n.pressure_mem >= lim.pressure_warn) add("warn", `Waiting on memory ${pct(n.pressure_mem)} of the time`, n.name, "overview");
  }
  if (snap.quorate === false) add("crit", "Cluster has no quorum", "cluster", "overview");
  for (const [job, err] of Object.entries(snap.replication_failures || {})) add("crit", `Replication ${job} failing${err ? ": " + err : ""}`, "cluster", "overview");
  for (const g of snap.guests) {
    if (BAD_QMP.includes(g.qmp_status)) add("crit", `${g.label}: ${g.qmp_status}`, "guest", "guests");
    if (g.onboot && g.status !== "running") add("warn", `${g.label} is ${g.status} but starts at boot`, "guest", "guests");
    if (g.fs_fullest && g.fs_fullest.used_percent >= lim.storage_warn_percent) add("warn", `${g.label}: ${g.fs_fullest.mountpoint} ${pct(g.fs_fullest.used_percent)} full`, "guest", "guests");
    const ct = g.kind === "lxc" ? ratio(g.disk_used, g.disk_total) : null;
    if (num(ct) && ct >= lim.storage_warn_percent) add("warn", `${g.label}: root disk ${pct(ct)} full`, "guest", "guests");
    if (g.backed_up && num(g.last_backup) && (S.now - g.last_backup) / 3600 > lim.backup_max_age_hours) add("warn", `${g.label}: last backup ${ago(g.last_backup)}`, "backup", "backups");
    if (g.backed_up && !num(g.last_backup)) add("warn", `${g.label}: no backup found`, "backup", "backups");
    if (g.last_backup_verified === "failed") add("crit", `${g.label}: newest backup failed verification`, "backup", "backups");
  }
  if (snap.not_backed_up && snap.not_backed_up.length) add("warn", `No backup job covers ${snap.not_backed_up.join(", ")}`, "backup", "backups");
  for (const st of snap.storages) {
    if (st.status !== "available") add("crit", `Storage ${st.name} is ${st.status}`, st.node, "storage");
    else if (num(st.used_percent) && st.used_percent >= lim.storage_warn_percent) add(st.used_percent >= 98 ? "crit" : "warn", `Storage ${st.name} ${pct(st.used_percent)} full`, st.node, "storage");
  }
  for (const t of snap.thinpools) {
    if (num(t.used_percent) && t.used_percent >= lim.storage_warn_percent) add("warn", `Thin pool ${t.vg}/${t.name} ${pct(t.used_percent)} full`, t.node, "storage");
    if (num(t.meta_percent) && t.meta_percent >= Math.min(80, lim.storage_warn_percent)) add("warn", `Thin pool ${t.vg}/${t.name} metadata ${pct(t.meta_percent)}`, t.node, "storage");
  }
  for (const z of snap.zfs) {
    if ((z.health || "").toUpperCase() !== "ONLINE") add("crit", `ZFS ${z.name} is ${z.health}`, z.node, "storage");
    if (z.device_errors) add("warn", `ZFS ${z.name}: ${z.device_errors} device errors`, z.node, "storage");
  }
  for (const d of snap.disks) {
    const name = `${d.model || "Disk"} (${d.devpath})`;
    if (d.problem) add("crit", `${name}: SMART ${d.health}${d.critical_warning ? ", critical warning" : ""}`, "disk", "storage");
    if (num(d.temperature) && d.temperature >= diskHot(d)) add("warn", `${name} at ${fix(d.temperature, 0)} °C`, "disk", "storage");
    const bad = [["reallocated", d.reallocated], ["pending", d.pending], ["uncorrectable", d.uncorrectable], ["media errors", d.media_errors]].filter(([, v]) => v > 0);
    if (bad.length) add(bad.some(([k]) => k !== "reallocated") ? "crit" : "warn", `${name}: ${bad.map(([k, v]) => `${v} ${k}`).join(", ")}`, "disk", "storage");
    if (num(d.wearout) && 100 - d.wearout >= lim.disk_wear_warn) add("warn", `${name}: ${d.wearout}% life left`, "disk", "storage");
  }
  const p = snap.pbs;
  if (p) {
    if (!p.reachable) add("crit", `Backup server ${p.name} unreachable`, "pbs", "backups");
    for (const ds of Object.values(p.datastores || {})) {
      if (ds.problem) add("crit", `Datastore ${ds.name}: ${ds.problem}`, "pbs", "backups");
      else if (num(ds.used_percent) && ds.used_percent >= lim.storage_warn_percent) add("warn", `Datastore ${ds.name} ${pct(ds.used_percent)} full`, "pbs", "backups");
      if (num(ds.full_date) && ds.full_date - S.now < 30 * 86400) add("warn", `Datastore ${ds.name} full ${ago(ds.full_date)}`, "pbs", "backups");
    }
    for (const j of Object.values(p.jobs || {})) if (j.failed) add("crit", `${jobName(j)} failed: ${j.state}`, "pbs", "backups");
  }
  const rank = { crit: 0, warn: 1 };
  return out.sort((a, b) => rank[a.sev] - rank[b.sev]);
}
const JOB_KIND = { gc: "Garbage collection", verify: "Verify", prune: "Prune", sync: "Sync", tape: "Tape backup" };
const jobName = (j) => `${JOB_KIND[j.kind] || j.kind} ${j.kind === "gc" ? j.store || j.id : j.id}`;

// ---- gauges and charts ------------------------------------------------------------------------------

function ring(label, value, max, { text, unit = "", sub, warn, crit } = {}) {
  const r = 42, c = 2 * Math.PI * r, sweep = 0.75;
  const frac = num(value) ? clamp(value / max) : 0;
  const lv = level(value, warn, crit);
  return h("div", { class: `ring ${lv}` },
    h("div", { class: "ring-box" },
      s("svg", { viewBox: "0 0 100 100" },
        s("circle", { class: "track", cx: 50, cy: 50, r, "stroke-dasharray": `${c * sweep} ${c}`, transform: "rotate(135 50 50)" }),
        num(value) ? s("circle", { class: "val", cx: 50, cy: 50, r, "stroke-dasharray": `${Math.max(c * sweep * frac, 0.01)} ${c}`, transform: "rotate(135 50 50)" }) : null),
      h("div", { class: "ring-text" }, h("b", {}, num(value) ? text ?? String(Math.round(value)) : "–", num(value) && unit ? h("small", {}, unit) : null))),
    h("div", { class: "label" }, label),
    sub ? h("div", { class: "sub" }, sub) : null);
}

function halfGauge(value, max, cls) {
  const r = 50, c = Math.PI * r;
  const frac = num(value) ? clamp(value / max) : 0;
  return s("svg", { viewBox: "0 0 120 70" },
    s("path", { class: "track", d: "M10 62 A50 50 0 0 1 110 62" }),
    s("path", { class: "val", d: "M10 62 A50 50 0 0 1 110 62", "stroke-dasharray": `${Math.max(c * frac, 0.01)} ${c}` }));
}

function niceMax(v) {
  if (!num(v) || v <= 0) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

// A time chart. series: [{name, values: [[t, v], ...], cls}], drawn over the last `range` seconds.
function timeChart(id, title, series, { range, max, format, step = 60 }) {
  const t1 = S.now, t0 = t1 - range;
  const visible = series.map((sr) => ({ ...sr, pts: sr.values.filter(([t, v]) => t >= t0 - step && num(v)) }));
  const all = visible.flatMap((sr) => sr.pts.map((p) => p[1]));
  const top = max ?? niceMax(Math.max(...all, 0) * 1.15);
  const X = (t) => (1000 * (t - t0)) / range;
  const Y = (v) => 200 - (200 * clamp(v / top));
  const plot = h("div", { class: "plot" });
  const svgEl = s("svg", { viewBox: "0 0 1000 200", preserveAspectRatio: "none" });
  for (const f of [0, 0.25, 0.5, 0.75, 1]) {
    svgEl.append(s("line", { class: "grid-line", x1: 0, x2: 1000, y1: 200 * f, y2: 200 * f }));
    plot.append(h("span", { class: "ylab", style: `top:${f * 100}%` }, format(top * (1 - f), true)));
  }
  visible.forEach((sr, i) => {
    if (sr.pts.length < 2) return;
    let d = "", area = "", start = null, prev = null;
    const close = () => { if (start !== null) area += `L${X(prev[0]).toFixed(1)},200L${X(start[0]).toFixed(1)},200Z`; };
    for (const p of sr.pts) {
      const gap = !prev || p[0] - prev[0] > step * 3.5;
      const xy = `${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`;
      if (gap) { close(); d += `M${xy}`; area += `M${xy}`; start = p; } else { d += `L${xy}`; area += `L${xy}`; }
      prev = p;
    }
    close();
    if (i === 0 || sr.area) svgEl.append(s("path", { class: `area ${sr.cls}`, d: area }));
    svgEl.append(s("path", { class: `line ${sr.cls}`, d }));
  });
  plot.append(svgEl);
  if (!all.length) plot.append(h("div", { class: "nodata" }, "Collecting data — the chart fills in over the next minutes"));
  const ticks = range <= 3600 ? 4 : 6;
  for (let i = 1; i < ticks; i++) plot.append(h("span", { class: "xlab", style: `left:${(100 * i) / ticks}%` }, clock(t0 + (range * i) / ticks)));
  // hover: nearest point per series
  const vline = h("div", { class: "vline", hidden: true });
  const tip = h("div", { class: "tip", hidden: true });
  const show = (frac) => {
    const t = t0 + frac * range;
    let best = null;
    for (const sr of visible) for (const p of sr.pts) if (!best || Math.abs(p[0] - t) < Math.abs(best - t)) best = p[0];
    if (best === null || Math.abs(best - t) > Math.max(step * 3, range / 60)) { vline.hidden = tip.hidden = true; return; }
    const x = clamp((best - t0) / range);
    vline.hidden = tip.hidden = false;
    vline.style.left = `${x * 100}%`;
    tip.replaceChildren(h("div", { class: "t" }, when(best)), ...visible.map((sr) => {
      const p = sr.pts.find((q) => q[0] === best);
      return h("div", {}, h("i", { class: sr.cls }), `${sr.name} `, h("b", {}, p ? format(p[1]) : "–"));
    }));
    if (x > 0.6) { tip.style.left = ""; tip.style.right = `${(1 - x) * 100 + 1}%`; } else { tip.style.right = ""; tip.style.left = `${x * 100 + 1}%`; }
  };
  const overlay = h("div", { class: "hover",
    onmousemove: (e) => { const r = overlay.getBoundingClientRect(); hover = { id, frac: clamp((e.clientX - r.left) / r.width) }; show(hover.frac); },
    onmouseleave: () => { hover = null; vline.hidden = tip.hidden = true; } });
  plot.append(vline, tip, overlay);
  if (hover && hover.id === id) show(hover.frac);
  const legend = h("div", { class: "legend" }, visible.map((sr) => {
    const last = sr.live ?? (sr.pts.length ? sr.pts[sr.pts.length - 1][1] : null);
    return h("span", {}, h("i", { class: sr.cls }), sr.name, " ", h("b", {}, num(last) ? format(last) : "–"));
  }));
  return h("div", { class: "chart" }, h("div", { class: "chart-head" }, h("span", { class: "title" }, title), legend), plot);
}

// A small chart. With an id and a describe(point) function it shows a tooltip under the pointer.
function spark(values, cls = "", id = null, describe = null) {
  const el = s("svg", { class: `spark ${cls}`, viewBox: "0 0 300 40", preserveAspectRatio: "none" });
  const pts = values.filter((p) => num(p[1]));
  if (pts.length < 2) return el;
  if (describe) {
    const t0 = pts[0][0], span = Math.max(pts[pts.length - 1][0] - t0, 1);
    const vline = h("div", { class: "vline", hidden: true }), tip = h("div", { class: "tip", hidden: true });
    const show = (frac) => {
      const t = t0 + frac * span;
      const p = pts.reduce((a, b) => (Math.abs(b[0] - t) < Math.abs(a[0] - t) ? b : a));
      const x = (p[0] - t0) / span;
      vline.hidden = tip.hidden = false;
      vline.style.left = `${x * 100}%`;
      tip.replaceChildren(h("div", { class: "t" }, when(p[0])), ...describe(p));
      if (x > 0.55) { tip.style.left = ""; tip.style.right = `${(1 - x) * 100 + 2}%`; } else { tip.style.right = ""; tip.style.left = `${x * 100 + 2}%`; }
    };
    const wrap = h("div", { class: "sparkwrap",
      onmousemove: (e) => { const r = wrap.getBoundingClientRect(); hover = { id, frac: clamp((e.clientX - r.left) / r.width) }; show(hover.frac); },
      onmouseleave: () => { hover = null; vline.hidden = tip.hidden = true; } }, el, vline, tip);
    if (hover && hover.id === id) show(hover.frac);
    spark.draw(el, pts);
    return wrap;
  }
  spark.draw(el, pts);
  return el;
}
spark.draw = (el, pts) => {
  const t0 = pts[0][0], span = Math.max(pts[pts.length - 1][0] - t0, 1);
  const top = Math.max(niceMax(Math.max(...pts.map((p) => p[1])) * 1.2), 5);
  const xy = pts.map(([t, v]) => `${((300 * (t - t0)) / span).toFixed(1)},${(38 - (36 * clamp(v / top))).toFixed(1)}`);
  const line = "M" + xy.join("L");
  el.append(s("path", { class: "area", d: `${line}L300,40L0,40Z` }), s("path", { class: "line", d: line }));
};

// ---- sortable tables ---------------------------------------------------------------------------------

function table(id, columns, rows, defaultSort, defaultAsc = true) {
  const st = (sorts[id] ||= { key: defaultSort, asc: defaultAsc });
  const col = columns.find((c) => c.key === st.key) || columns[0];
  const val = col.sort || col.value;
  rows = [...rows].sort((a, b) => {
    const x = val(a), y = val(b);
    const r = x === y ? 0 : x === null || x === undefined ? 1 : y === null || y === undefined ? -1 : x < y ? -1 : 1;
    return st.asc ? r : -r;
  });
  const head = h("tr", {}, columns.map((c) => h("th", {
    class: (c.key === st.key ? "sorted" + (st.asc ? " asc" : "") : "") + (c.num ? " num" : ""),
    onclick: () => { st.asc = st.key === c.key ? !st.asc : true; st.key = c.key; render(); },
  }, c.label)));
  const body = rows.map((r) => h("tr", {}, columns.map((c) => h("td", { class: c.num ? "num" : "" }, (c.cell || c.value)(r)))));
  return h("div", { class: "card flush" }, h("div", { class: "tablewrap" }, h("table", {}, h("thead", {}, head), h("tbody", {}, body))));
}

function seg(options, current, onpick) {
  return h("div", { class: "seg" }, options.map(([value, label, ic]) => h("button", { type: "button", class: value === current ? "on" : "", onclick: () => onpick(value) }, ic ? icon(ic, "sm") : null, label)));
}

// ---- overview ------------------------------------------------------------------------------------------

function healthCard(probs) {
  const crit = probs.filter((p) => p.sev === "crit").length;
  const cls = crit ? "crit" : probs.length ? "warn" : "ok";
  const title = crit ? `${crit} critical problem${crit > 1 ? "s" : ""}${probs.length > crit ? `, ${probs.length - crit} warning${probs.length - crit > 1 ? "s" : ""}` : ""}`
    : probs.length ? `${probs.length} warning${probs.length > 1 ? "s" : ""}` : "All systems healthy";
  const snap = S.snapshot;
  const sub = probs.length ? "Click a line to see the details." : snap ? `${snap.nodes.length} node${snap.nodes.length > 1 ? "s" : ""}, ${snap.guests.length} guests, ${snap.storages.length} storages and ${snap.disks.length} disks checked${snap.pbs ? ", backup server included" : ""}.` : "";
  return h("div", { class: `health ${cls}` },
    h("div", { class: "ico" }, icon(cls === "ok" ? "check" : cls === "crit" ? "crit" : "alert", "lg")),
    h("div", { class: "body" }, h("h2", {}, title), h("div", { class: "muted small" }, sub),
      probs.length ? h("div", { class: "problems" }, probs.map((p) => h("div", { class: `problem ${p.sev}`, onclick: go(p.where) },
        icon(p.sev === "crit" ? "crit" : "alert", "sm"), h("span", {}, p.text), h("span", { class: "what" }, p.what)))) : null));
}

function miniStat(label, value, sub) {
  return h("div", { class: "mini-stat" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value, sub ? h("small", {}, " " + sub) : null));
}

function nodeHero(n) {
  const lim = L();
  const temp = cpuTemp(n);
  const mem = ratio(n.mem_used, n.mem_total);
  const root = ratio(n.rootfs_used, n.rootfs_total);
  const online = n.status === "online";
  const tempMax = temp && num(temp.limit) ? temp.limit : Math.max(lim.cpu_temp_warn + 10, 100);
  return card("hero",
    h("div", {},
      h("div", { class: "hero-title" }, dot(online ? "ok" : "crit"), h("h2", {}, n.name), tag(online ? "ok" : "crit", online ? "online" : n.status)),
      h("div", { class: "hero-meta" },
        h("span", {}, icon("server", "sm"), "Proxmox VE " + (n.pve_version || "–").replace(/^pve-manager\//, "").replace(/\/.*$/, "")),
        n.cpu_model ? h("span", {}, icon("chip", "sm"), n.cpu_model) : null,
        h("span", {}, icon("clock", "sm"), "up " + duration(n.uptime))),
      h("div", { class: "hero-stats" },
        miniStat("Load", fix(n.load1, 2), `${fix(n.load5, 2)} · ${fix(n.load15, 2)}`),
        miniStat("IO wait", pct(n.iowait, 1)),
        miniStat("Network", `↓ ${rate(n.net_in_rate)}`, `↑ ${rate(n.net_out_rate)}`),
        miniStat("Guests", `${n.guests_running}`, `of ${n.guests_total} running`),
        miniStat("Swap", n.swap_total ? pct(ratio(n.swap_used, n.swap_total)) : "none", n.swap_total ? `of ${bytes(n.swap_total, 0)}` : ""),
        num(n.pressure_io) ? miniStat("Pressure", pct(Math.max(n.pressure_cpu || 0, n.pressure_io || 0, n.pressure_mem || 0), 1), "max") : null)),
    h("div", { class: "rings" },
      ring("CPU", n.cpu, 100, { unit: "%", sub: `${n.cpus || "?"} threads`, warn: 80, crit: 95 }),
      ring("Memory", mem, 100, { unit: "%", sub: `${bytes(n.mem_used, 0)} / ${bytes(n.mem_total, 0)}`, warn: 85, crit: 95 }),
      ring("CPU temp", temp ? temp.value : null, tempMax, { unit: "°C", sub: temp ? "package" : "no sensor", warn: lim.cpu_temp_warn - 10, crit: lim.cpu_temp_warn }),
      ring("Root disk", root, 100, { unit: "%", sub: `${bytes(n.rootfs_used, 0)} / ${bytes(n.rootfs_total, 0)}`, warn: lim.storage_warn_percent, crit: 98 })));
}

function performance(n) {
  const hist = H.nodes[n.name] || [];
  const col = (i) => hist.map((p) => [p[0], p[i]]);
  const range = ui.range;
  const temp = cpuTemp(n);
  const right = seg([[3600, "1 h"], [21600, "6 h"], [86400, "24 h"]], range, (v) => { ui.range = v; saveUi(); render(); });
  return card("",
    cardHead("Performance", right, "overview"),
    h("div", { class: "charts" },
      timeChart(`cpu-${n.name}`, "CPU and IO wait", [
        { name: "CPU", values: col(1), cls: "c0", live: n.cpu },
        { name: "IO wait", values: col(3), cls: "c2", live: n.iowait },
      ], { range, max: null, format: (v, axis) => (axis ? `${Number(v.toFixed(1))}%` : pct(v, 1)), step: H.step }),
      timeChart(`mem-${n.name}`, "Memory", [{ name: "Used", values: col(2), cls: "c3", live: ratio(n.mem_used, n.mem_total) }],
        { range, max: 100, format: (v, axis) => (axis ? `${Number(v.toFixed(1))}%` : pct(v, 1)), step: H.step }),
      timeChart(`temp-${n.name}`, "CPU temperature", [{ name: "Package", values: col(4), cls: "c2", live: temp ? temp.value : null }],
        { range, max: null, format: (v) => fix(v, 0, " °C"), step: H.step }),
      timeChart(`net-${n.name}`, "Network", [
        { name: "In", values: col(5), cls: "c1", live: n.net_in_rate, area: true },
        { name: "Out", values: col(6), cls: "c0", live: n.net_out_rate },
      ], { range, max: null, format: (v, axis) => (axis ? rateAxis(v) : rate(v)), step: H.step })));
}

function systemCard(n) {
  const lim = L();
  const cert = num(n.cert_expires) ? n.cert_expires - S.now : null;
  return card("",
    cardHead("System", null, "server"),
    kv([
      ["Proxmox VE", (n.pve_version || "–").replace(/^pve-manager\//, "")],
      ["Kernel", n.kernel || "–"],
      ["CPU", n.cpu_model || "–"],
      ["Boot mode", n.boot_mode || "–"],
      ["Updates", num(n.updates) ? (n.updates ? tag("info", `${n.updates} available`) : tag("ok", "up to date")) : "–"],
      ["Failed tasks (24 h)", num(n.failed_tasks_24h) ? (n.failed_tasks_24h ? tag("warn", String(n.failed_tasks_24h)) : tag("ok", "none")) : "–"],
      ["Certificate", num(cert) ? tag(cert < 0 ? "crit" : cert < lim.cert_warn_days * 86400 ? "warn" : "ok", cert < 0 ? "expired" : `expires ${ago(n.cert_expires)}`) : "–"],
      num(n.pressure_cpu) ? ["Pressure CPU / IO / mem", `${pct(n.pressure_cpu, 1)} / ${pct(n.pressure_io, 1)} / ${pct(n.pressure_mem, 1)}`] : null,
    ]));
}

function servicesCard(n) {
  const services = Object.values(n.services || {}).sort((a, b) => a.name.localeCompare(b.name));
  const ifaces = Object.values(n.interfaces || {}).sort((a, b) => a.name.localeCompare(b.name));
  const svcCls = (sv) => (sv.active === "active" ? "ok" : sv.active === "failed" ? "crit" : sv.active === "inactive" ? "" : "warn");
  const down = services.filter((sv) => sv.active === "failed").length;
  return card("",
    cardHead("Services", h("span", { class: "sub" }, down ? `${down} failed` : `${services.filter((sv) => sv.active === "active").length} running`), "power"),
    services.length ? h("div", { class: "chips" }, services.map((sv) => h("span", { class: "chip", title: `${sv.active}${sv.sub ? " / " + sv.sub : ""}${sv.enabled ? " · " + sv.enabled : ""}` }, dot(svcCls(sv)), sv.name)))
      : h("div", { class: "muted small" }, "No service list."),
    h("div", { style: "height:16px" }),
    cardHead("Network", h("span", { class: "sub" }, `${ifaces.filter((i) => i.active).length} of ${ifaces.length} up`), "net"),
    h("div", { class: "chips" }, ifaces.map((i) => h("span", { class: "chip", title: `${i.kind}${i.address ? " · " + i.address : ""}` }, dot(i.active ? "ok" : "crit"), i.name, i.address ? h("span", { class: "muted small" }, i.address) : null))));
}

function guestsMini(snap) {
  const rows = [...snap.guests].sort((a, b) => (a.status === "running") === (b.status === "running") ? (b.cpu || 0) - (a.cpu || 0) || a.vmid - b.vmid : a.status === "running" ? -1 : 1);
  const running = snap.guests.filter((g) => g.status === "running").length;
  return card("",
    cardHead("VMs and containers", h("button", { class: "link", onclick: go("guests") }, `${running} of ${snap.guests.length} running`, icon("arrow", "sm")), "guests"),
    h("div", { class: "grow muted small" }, h("span", {}), h("span", {}, "Name"), h("span", {}, "CPU"), h("span", {}, "Memory"), h("span", { class: "st" }, "Up")),
    h("div", { class: "glist" }, rows.slice(0, 14).map((g) => {
      const on = g.status === "running";
      return h("div", { class: "grow" },
        dot(guestState(g)),
        h("span", { class: "nm", title: g.label }, h("small", {}, String(g.vmid)), g.name || "–"),
        on ? h("div", { class: "cellbar" }, bar(g.cpu, 80, 95), h("span", {}, pct(g.cpu))) : h("span", { class: "muted small" }, g.status),
        on ? h("div", { class: "cellbar" }, bar(ratio(g.mem_used, g.mem_total), 85, 95), h("span", {}, pct(ratio(g.mem_used, g.mem_total)))) : h("span", {}),
        h("span", { class: "st" }, on ? duration(g.uptime) : "–"));
    })),
    rows.length > 14 ? h("button", { class: "link", style: "margin-top:10px", onclick: go("guests") }, `and ${rows.length - 14} more`, icon("arrow", "sm")) : null);
}

function storageMini(snap) {
  const lim = L();
  const rows = snap.storages.map((st) => ({ name: st.name, used: st.used_percent, text: `${bytes(st.used, 0)} / ${bytes(st.total, 0)}`, bad: st.status !== "available" }));
  for (const ds of Object.values((snap.pbs && snap.pbs.datastores) || {})) rows.push({ name: `PBS ${ds.name}`, used: ds.used_percent, text: `${bytes(ds.used, 0)} / ${bytes(ds.total, 0)}`, bad: !!ds.problem });
  return card("",
    cardHead("Storage", h("button", { class: "link", onclick: go("storage") }, "details", icon("arrow", "sm")), "storage"),
    rows.length ? h("div", {}, rows.map((r) => h("div", { class: "list-row" },
      h("span", {}, r.bad ? tag("crit", "offline") : null, " ", r.name), bar(r.used, lim.storage_warn_percent, 98), h("span", { class: "v" }, `${pct(r.used)} · ${r.text}`))))
      : h("div", { class: "muted small" }, "No storages."));
}

function backupsMini(snap) {
  const lim = L();
  const inJobs = snap.guests.filter((g) => g.backed_up);
  const fresh = inJobs.filter((g) => num(g.last_backup) && (S.now - g.last_backup) / 3600 <= lim.backup_max_age_hours).length;
  const newest = Math.max(...snap.guests.map((g) => g.last_backup).filter(num), 0);
  const failedVerify = snap.guests.filter((g) => g.last_backup_verified === "failed").length;
  const p = snap.pbs;
  const failedJobs = p ? Object.values(p.jobs || {}).filter((j) => j.failed).length : 0;
  return card("",
    cardHead("Backups", h("button", { class: "link", onclick: go("backups") }, "details", icon("arrow", "sm")), "backups"),
    kv([
      ["Up to date", tag(fresh === inJobs.length ? "ok" : "warn", `${fresh} of ${inJobs.length} guests`)],
      ["Not in any job", (snap.not_backed_up || []).length ? tag("warn", String(snap.not_backed_up.length)) : tag("ok", "none")],
      ["Newest backup", newest ? ago(newest) : "–"],
      ["Failed verification", failedVerify ? tag("crit", String(failedVerify)) : tag("ok", "none")],
      p ? ["Backup server", tag(p.reachable ? "ok" : "crit", p.reachable ? `${p.name} reachable` : `${p.name} down`)] : null,
      p ? ["Server jobs", failedJobs ? tag("crit", `${failedJobs} failed`) : tag("ok", `${Object.keys(p.jobs || {}).length} ok`)] : null,
    ]));
}

function overview(snap, probs) {
  const out = [healthCard(probs)];
  for (const n of snap.nodes) {
    out.push(nodeHero(n), performance(n), h("div", { class: "grid2" }, systemCard(n), servicesCard(n)));
  }
  out.push(h("div", { class: "cols" }, guestsMini(snap), h("div", { class: "stack" }, storageMini(snap), backupsMini(snap))));
  return out;
}

// ---- guests -------------------------------------------------------------------------------------------------

function guestState(g) {
  if (BAD_QMP.includes(g.qmp_status)) return "crit";
  if (g.status === "running") return g.agent_enabled && g.agent_ok === false ? "warn" : "ok";
  return g.onboot ? "warn" : "";
}

function backupTag(g) {
  const lim = L();
  if (g.backed_up === false) return tag("warn", icon("backups", "sm"), "no backup job");
  if (!num(g.last_backup)) return g.backed_up ? tag("warn", icon("backups", "sm"), "no backup") : null;
  const old = (S.now - g.last_backup) / 3600 > lim.backup_max_age_hours;
  const cls = g.last_backup_verified === "failed" ? "crit" : old ? "warn" : "ok";
  return h("span", { class: `tag ${cls}`, title: `${when(g.last_backup, true)}${g.last_backup_verified ? " · verification " + g.last_backup_verified : ""}` },
    icon("backups", "sm"), ago(g.last_backup), g.last_backup_verified === "ok" ? " ✓" : g.last_backup_verified === "failed" ? " ✗" : "");
}

function guestCard(g) {
  const lim = L();
  const on = g.status === "running";
  const mem = ratio(g.mem_used, g.mem_total);
  const disk = guestDisk(g);
  const hist = (H.guests[String(g.vmid)] || []).filter((p) => p[0] >= S.now - Math.min(ui.range, 21600));
  const st = guestState(g);
  return h("div", { class: `card gcard clickable ${st} ${on ? "" : "off"}`, tabindex: "0", role: "button", title: "Show details",
    onclick: (e) => { if (!e.target.closest("a")) openDetail(g.vmid); },
    onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openDetail(g.vmid); } } },
    h("div", { class: "ghead" }, dot(st), h("span", { class: "id" }, String(g.vmid)), h("span", { class: "name", title: g.name || "" }, g.name || "–"),
      tag(g.kind === "qemu" ? "accent" : "info", g.kind === "qemu" ? "VM" : "CT")),
    h("div", { class: "muted small gline", title: (g.tags || []).join(", ") }, g.lock ? `${g.status} · locked (${g.lock})` : BAD_QMP.includes(g.qmp_status) ? h("span", { class: "crit-text" }, g.qmp_status) : on ? `running · up ${duration(g.uptime)}` : g.status,
      (g.tags || []).length ? " · " : "", (g.tags || []).join(", ")),
    on ? h("div", { class: "meters" },
      meter("CPU", g.cpu, 80, 95, `${pct(g.cpu)} of ${g.cpus || "?"}`),
      meter("Memory", mem, 85, 95, `${bytes(g.mem_used, 0)} / ${bytes(g.mem_total, 0)}`),
      // Always there (a "–" until the size is known), so the card keeps its height between refreshes.
      meter(g.fs_fullest ? g.fs_fullest.mountpoint : "Disk", num(disk) ? disk : null, lim.storage_warn_percent, 98, num(disk) ? pct(disk) : "–")) : null,
    // An empty chart of the same height until there is history.
    on ? spark(hist.map((p) => [p[0], p[1], p[2]]), "", `spark-${g.vmid}`, (p) => [
      h("div", {}, h("i", { class: "c0" }), "CPU ", h("b", {}, pct(p[1], 1))),
      h("div", {}, h("i", { class: "c3" }), "Memory ", h("b", {}, pct(p[2], 1)))]) : null,
    on ? h("div", { class: "muted small tnum grates" },
      h("span", {}, `net ↓ ${rate(g.net_in_rate)} ↑ ${rate(g.net_out_rate)}`),
      h("span", {}, `disk r ${rate(g.disk_read_rate)} w ${rate(g.disk_write_rate)}`)) : null,
    h("div", { class: "gfoot" },
      backupTag(g),
      num(g.snapshots) && g.snapshots ? tag("", icon("camera", "sm"), `${g.snapshots}${g.oldest_snapshot ? " · oldest " + ago(g.oldest_snapshot) : ""}`) : null,
      g.onboot ? tag("", icon("power", "sm"), "at boot") : null,
      (g.passthrough || []).length ? tag("info", icon("link", "sm"), g.passthrough.join(", ")) : null,
      g.agent_enabled ? tag(g.agent_ok === false ? "warn" : "", icon("agent", "sm"), g.agent_ok === false ? "agent silent" : "agent") : null,
      num(g.pressure_io) && Math.max(g.pressure_cpu || 0, g.pressure_io, g.pressure_mem || 0) >= lim.pressure_warn ? tag("warn", `pressure ${pct(Math.max(g.pressure_cpu || 0, g.pressure_io, g.pressure_mem || 0))}`) : null));
}

// ---- one guest's details (a panel over the page; #guests/<vmid>) ----------------------------------------------

function openDetail(vmid) { hover = null; location.hash = `guests/${vmid}`; }
function closeDetail() { hover = null; location.hash = "guests"; }

function guestDetail(g) {
  const lim = L();
  const on = g.status === "running";
  const st = guestState(g);
  const range = Math.min(ui.range, 21600); // guests keep 6 h
  const hist = H.guests[String(g.vmid)] || [];
  const col = (i) => hist.map((p) => [p[0], p[i]]);
  const pctFmt = (v, axis) => (axis ? `${Number(v.toFixed(1))}%` : pct(v, 1));
  const maxP = Math.max(g.pressure_cpu || 0, g.pressure_io || 0, g.pressure_mem || 0);
  const backup = num(g.last_backup)
    ? [when(g.last_backup), ` (${ago(g.last_backup)})`, g.last_backup_verified === "ok" ? " · verified" : g.last_backup_verified === "failed" ? h("span", { class: "crit-text" }, " · verify failed") : " · not verified"]
    : g.backed_up === false ? h("span", { class: "warn-text" }, "none, and no backup job covers it") : "none found";
  const section = (title, ...kids) => h("div", { class: "dsec" }, h("h4", {}, title), ...kids);
  const body = [
    h("div", { class: "muted small" }, [
      g.lock ? `${g.status} · locked (${g.lock})` : BAD_QMP.includes(g.qmp_status) ? h("span", { class: "crit-text" }, g.qmp_status) : on ? `running · up ${duration(g.uptime)}` : g.status,
      ` · node ${g.node}`, g.ha_state ? ` · HA ${g.ha_state}` : ""]),
    (g.tags || []).length ? h("div", { class: "chips" }, g.tags.map((t) => tag("", t))) : null,
    on ? h("div", { class: "charts one" },
      h("div", { class: "card-head" }, h("span", {}), seg([[3600, "1 h"], [21600, "6 h"]], range, (v) => { ui.range = v; saveUi(); render(); })),
      timeChart(`gcpu-${g.vmid}`, "CPU", [{ name: "CPU", values: col(1), cls: "c0", live: g.cpu }], { range, max: null, format: pctFmt, step: H.step }),
      timeChart(`gmem-${g.vmid}`, "Memory", [{ name: "Used", values: col(2), cls: "c3", live: ratio(g.mem_used, g.mem_total) }], { range, max: 100, format: pctFmt, step: H.step }))
      : null,
    section("Resources", kv([
      ["CPU", on ? `${pct(g.cpu, 1)} of ${g.cpus || "?"} core${g.cpus === 1 ? "" : "s"}` : `${g.cpus || "?"} core${g.cpus === 1 ? "" : "s"}`],
      ["Memory", on ? `${bytes(g.mem_used)} of ${bytes(g.mem_total)} (${pct(ratio(g.mem_used, g.mem_total))})` : bytes(g.mem_total)],
      on && num(g.mem_host) ? ["Host memory used", bytes(g.mem_host)] : null,
      num(g.swap_total) && g.swap_total ? ["Swap", `${bytes(g.swap_used)} of ${bytes(g.swap_total)}`] : null,
      num(g.disk_total) && g.disk_total && g.kind === "lxc" ? ["Root disk", `${bytes(g.disk_used)} of ${bytes(g.disk_total)} (${pct(ratio(g.disk_used, g.disk_total))})`] : null,
      on ? ["Network", `↓ ${rate(g.net_in_rate)}  ↑ ${rate(g.net_out_rate)}`] : null,
      on ? ["Disk activity", `read ${rate(g.disk_read_rate)}  write ${rate(g.disk_write_rate)}`] : null,
      on && num(g.pressure_io) ? ["Pressure (stalled)", h("span", { class: maxP >= lim.pressure_warn ? "warn-text" : "" }, `CPU ${pct(g.pressure_cpu, 1)} · IO ${pct(g.pressure_io, 1)} · memory ${pct(g.pressure_mem, 1)}`)] : null,
    ])),
    (g.filesystems || []).length ? section("Filesystems (guest agent)", h("div", { class: "meters" },
      g.filesystems.filter((f) => f.total).map((f) => meter(f.mountpoint, ratio(f.used, f.total), lim.storage_warn_percent, 98, `${bytes(f.used, 0)} / ${bytes(f.total, 0)}`)))) : null,
    section("Protection", kv([
      ["Last backup", backup],
      ["Backup job", g.backed_up === true ? "covered" : g.backed_up === false ? h("span", { class: "warn-text" }, "not covered") : "–"],
      ["Snapshots", num(g.snapshots) ? `${g.snapshots}${g.oldest_snapshot ? `, oldest ${ago(g.oldest_snapshot)}` : ""}` : "–"],
    ])),
    section("Configuration", kv([
      ["Type", g.kind === "qemu" ? "Virtual machine" : "Container"],
      ["Start at boot", g.onboot ? "yes" : g.onboot === false ? "no" : "–"],
      g.kind === "qemu" ? ["Guest agent", g.agent_enabled ? (g.agent_ok === false ? h("span", { class: "warn-text" }, "enabled, not answering") : g.agent_ok ? "answering" : "enabled") : "off"] : null,
      (g.passthrough || []).length ? ["Passthrough", g.passthrough.join(", ")] : null,
      g.qmp_status && g.qmp_status !== g.status ? ["QEMU state", g.qmp_status] : null,
    ])),
  ];
  return h("div", { class: "drawer-back", onclick: (e) => { if (e.target === e.currentTarget) closeDetail(); } },
    h("aside", { class: "drawer", role: "dialog", "aria-label": `${g.vmid} ${g.name || ""}` },
      h("div", { class: "drawer-head" }, dot(st), h("span", { class: "id" }, String(g.vmid)), h("b", { class: "name" }, g.name || "–"),
        tag(g.kind === "qemu" ? "accent" : "info", g.kind === "qemu" ? "VM" : "CT"), h("span", { class: "spacer" }),
        h("button", { class: "ghost icon-only", type: "button", title: "Close (Esc)", "aria-label": "Close", onclick: closeDetail }, icon("x", "sm"))),
      h("div", { class: "drawer-body" }, ...body)));
}

function guestTable(rows) {
  const lim = L();
  const memPct = (g) => ratio(g.mem_used, g.mem_total);
  const backupAge = (g) => (num(g.last_backup) ? S.now - g.last_backup : null);
  return table("guests", [
    { key: "status", label: "", value: (g) => g.status, cell: (g) => h("span", { title: g.qmp_status || g.status }, dot(guestState(g))) },
    { key: "vmid", label: "ID", value: (g) => g.vmid, num: true },
    { key: "name", label: "Name", value: (g) => g.name, cell: (g) => h("b", { title: (g.tags || []).join(", ") }, g.name || "–") },
    { key: "kind", label: "Type", value: (g) => g.kind, cell: (g) => tag(g.kind === "qemu" ? "accent" : "info", g.kind === "qemu" ? "VM" : "CT") },
    { key: "state", label: "Status", value: (g) => g.status, cell: (g) => (g.lock ? `${g.status} (${g.lock})` : g.status) },
    { key: "cpu", label: "CPU", value: (g) => g.cpu, cell: (g) => (g.status === "running" ? cellbar(g.cpu, 80, 95) : "–") },
    { key: "mem", label: "Memory", value: memPct, cell: (g) => (g.status === "running" ? cellbar(memPct(g), 85, 95, bytes(g.mem_used, 0)) : "–") },
    { key: "disk", label: "Disk", value: guestDisk, cell: (g) => (num(guestDisk(g)) ? cellbar(guestDisk(g), lim.storage_warn_percent, 98) : "–") },
    { key: "net", label: "Net ↓ / ↑", value: (g) => (g.net_in_rate || 0) + (g.net_out_rate || 0), cell: (g) => `${rate(g.net_in_rate)} / ${rate(g.net_out_rate)}`, num: true },
    { key: "io", label: "Disk r / w", value: (g) => (g.disk_read_rate || 0) + (g.disk_write_rate || 0), cell: (g) => `${rate(g.disk_read_rate)} / ${rate(g.disk_write_rate)}`, num: true },
    { key: "uptime", label: "Up", value: (g) => g.uptime, cell: (g) => duration(g.uptime), num: true },
    { key: "backup", label: "Last backup", value: backupAge, cell: (g) => backupTag(g) || "–" },
    { key: "snapshots", label: "Snaps", value: (g) => g.snapshots, cell: (g) => (num(g.snapshots) ? String(g.snapshots) : "–"), num: true },
    { key: "onboot", label: "Boot", value: (g) => (g.onboot ? 1 : 0), cell: (g) => (g.onboot ? "yes" : g.onboot === false ? "no" : "–") },
  ], rows, "vmid");
}

function guests(snap) {
  const q = filters.text.trim().toLowerCase();
  const rows = snap.guests.filter((g) => {
    if (filters.show === "running" && g.status !== "running") return false;
    if (filters.show === "stopped" && g.status === "running") return false;
    if (filters.show === "vm" && g.kind !== "qemu") return false;
    if (filters.show === "ct" && g.kind !== "lxc") return false;
    return !q || `${g.vmid} ${g.name} ${(g.tags || []).join(" ")} ${g.kind === "qemu" ? "vm" : "ct"}`.toLowerCase().includes(q);
  }).sort((a, b) => a.vmid - b.vmid);
  const count = (f) => snap.guests.filter(f).length;
  const toolbar = h("div", { class: "toolbar" },
    h("label", { class: "search" }, icon("search", "sm"), h("input", { type: "search", placeholder: "Search by name, ID or tag", value: filters.text, oninput: (e) => { filters.text = e.target.value; render(); } })),
    seg([["all", `All ${snap.guests.length}`], ["running", `Running ${count((g) => g.status === "running")}`], ["stopped", `Stopped ${count((g) => g.status !== "running")}`],
      ["vm", `VMs ${count((g) => g.kind === "qemu")}`], ["ct", `CTs ${count((g) => g.kind === "lxc")}`]], filters.show, (v) => { filters.show = v; render(); }),
    h("span", { class: "spacer" }),
    seg([["cards", "Cards", "grid"], ["table", "Table", "list"]], ui.guestView, (v) => { ui.guestView = v; saveUi(); render(); }));
  if (!rows.length) {
    const open = detail !== null && snap.guests.find((g) => String(g.vmid) === String(detail));
    return [toolbar, h("div", { class: "empty" }, "No guests match."), open ? guestDetail(open) : null];
  }
  // Running guests first; stopped (and paused) ones below, in their own section.
  const view = (list) => (ui.guestView === "table" ? guestTable(list) : h("div", { class: "grid" }, list.map(guestCard)));
  const on = rows.filter((g) => g.status === "running");
  const off = rows.filter((g) => g.status !== "running");
  const out = [toolbar];
  if (on.length) out.push(h("div", { class: "section-title" }, h("span", { class: "dot ok" }), ` Running · ${on.length}`), view(on));
  if (off.length) out.push(h("div", { class: "section-title" }, h("span", { class: "dot" }), ` Stopped · ${off.length}`), view(off));
  const open = detail !== null && snap.guests.find((g) => String(g.vmid) === String(detail));
  if (open) out.push(guestDetail(open));
  return out;
}

// ---- storage ------------------------------------------------------------------------------------------------

function capacity(used, total, pctUsed, warn, crit) {
  return h("div", { class: "cap" },
    h("div", { class: "cap-nums" }, h("span", {}, h("b", {}, pct(pctUsed)), " used"), h("span", {}, `${bytes(used)} of ${bytes(total)}`)),
    bar(pctUsed, warn, crit, "thick"),
    h("div", { class: "cap-nums" }, h("span", {}, `${bytes(num(total) && num(used) ? total - used : null)} free`)));
}

function storage(snap) {
  const lim = L();
  const out = [];
  out.push(h("div", { class: "section-title" }, "Storages"));
  out.push(h("div", { class: "grid" }, snap.storages.map((st) => card("dcard",
    h("div", { class: "dhead" }, h("div", { class: "ico" }, icon("storage")),
      h("div", { class: "t" }, h("b", {}, st.name), h("span", { class: "muted small" }, `${st.plugin || "?"} · ${st.node}${st.shared ? " · shared" : ""}`)),
      tag(st.status === "available" ? "ok" : "crit", st.status)),
    capacity(st.used, st.total, st.used_percent, lim.storage_warn_percent, 98),
    st.content ? h("div", { class: "chips" }, st.content.split(",").map((c) => tag("", c))) : null))));
  if (snap.thinpools.length || snap.zfs.length) {
    out.push(h("div", { class: "section-title" }, "Pools"));
    out.push(h("div", { class: "grid" },
      snap.thinpools.map((t) => card("dcard",
        h("div", { class: "dhead" }, h("div", { class: "ico" }, icon("storage")), h("div", { class: "t" }, h("b", {}, `${t.vg}/${t.name}`), h("span", { class: "muted small" }, `LVM thin pool · ${t.node}`))),
        h("div", { class: "meters" }, meter("Data", t.used_percent, lim.storage_warn_percent, 98, `${pct(t.used_percent, 1)} of ${bytes(t.size, 0)}`),
          meter("Metadata", t.meta_percent, Math.min(80, lim.storage_warn_percent), 95, `${pct(t.meta_percent, 1)} of ${bytes(t.meta_size, 0)}`)))),
      snap.zfs.map((z) => card("dcard",
        h("div", { class: "dhead" }, h("div", { class: "ico" }, icon("storage")), h("div", { class: "t" }, h("b", {}, z.name), h("span", { class: "muted small" }, `ZFS pool · ${z.node}`)),
          tag((z.health || "").toUpperCase() === "ONLINE" ? "ok" : "crit", z.health || "?")),
        h("div", { class: "meters" }, meter("Used", z.used_percent, 80, 95), num(z.frag) ? meter("Fragmented", z.frag, 50, 80) : null),
        kv([["Device errors", z.device_errors ? tag("warn", String(z.device_errors)) : tag("ok", "none")], ["Data errors", z.errors || "–"]])))));
  }
  out.push(h("div", { class: "section-title" }, "Physical disks"));
  out.push(h("div", { class: "grid wide" }, snap.disks.map((d) => {
    const bad = [["Reallocated", d.reallocated], ["Pending", d.pending], ["Uncorrectable", d.uncorrectable], ["Media errors", d.media_errors]].filter(([, v]) => num(v));
    const healthCls = d.problem ? "crit" : d.problem === false ? "ok" : "";
    return card("dcard",
      h("div", { class: "dhead" }, h("div", { class: "ico" }, icon("disk")),
        h("div", { class: "t" }, h("b", { title: d.serial || "" }, d.model || "Disk"), h("span", { class: "muted small" }, `${d.devpath} · ${(d.kind || "?").toUpperCase()} · ${bytes(d.size, 0)}${d.used ? " · " + d.used : ""}`)),
        tag(healthCls, d.health || "unknown")),
      h("div", { class: "dstats" },
        miniStat("Temperature", h("span", { class: num(d.temperature) && d.temperature >= diskHot(d) ? "warn-text" : "" }, fix(d.temperature, 0, " °C"))),
        miniStat("Life left", num(d.wearout) ? h("span", { class: 100 - d.wearout >= lim.disk_wear_warn ? "warn-text" : "" }, `${d.wearout}%`) : "–"),
        miniStat("Powered on", num(d.power_on_hours) ? duration(d.power_on_hours * 3600) : "–"),
        miniStat("Read", rate(d.read_rate)), miniStat("Write", rate(d.write_rate)), miniStat("Busy", pct(d.busy))),
      bad.length ? h("div", { class: "chips" }, bad.map(([k, v]) => tag(v > 0 ? (k === "Reallocated" ? "warn" : "crit") : "ok", `${k} ${v}`))) : null,
      d.critical_warning ? tag("crit", "NVMe critical warning") : null);
  })));
  return out;
}

// ---- backups -------------------------------------------------------------------------------------------------

function statTile(iconName, big, label, cls = "") {
  return card(`tile ${cls}`, h("div", { class: "ico" }, icon(iconName)), h("div", {}, h("div", { class: "big" }, big), h("div", { class: "label" }, label)));
}

function backups(snap) {
  const lim = L();
  const out = [];
  const inJobs = snap.guests.filter((g) => g.backed_up);
  const fresh = inJobs.filter((g) => num(g.last_backup) && (S.now - g.last_backup) / 3600 <= lim.backup_max_age_hours).length;
  const failedVerify = snap.guests.filter((g) => g.last_backup_verified === "failed").length;
  const newest = Math.max(...snap.guests.map((g) => g.last_backup).filter(num), 0);
  out.push(h("div", { class: "grid narrow" },
    statTile("backups", `${fresh} / ${inJobs.length}`, `guests backed up in the last ${lim.backup_max_age_hours} h`, fresh === inJobs.length ? "ok" : "warn"),
    statTile("alert", String((snap.not_backed_up || []).length), "guests in no backup job", (snap.not_backed_up || []).length ? "warn" : "ok"),
    statTile("check", String(failedVerify), "failed verifications", failedVerify ? "crit" : "ok"),
    statTile("clock", newest ? ago(newest) : "–", "newest backup"),
    statTile("archive", String(snap.backup_jobs ?? "?"), "backup jobs")));
  out.push(h("div", { class: "section-title" }, "Guests"));
  out.push(table("backups", [
    { key: "label", label: "Guest", value: (g) => g.vmid, cell: (g) => h("span", {}, dot(guestState(g)), " ", h("b", {}, g.label)) },
    { key: "job", label: "In a job", value: (g) => (g.backed_up ? 1 : 0), cell: (g) => (g.backed_up ? tag("ok", "yes") : g.backed_up === false ? tag("warn", "no") : "–") },
    { key: "last", label: "Last backup", value: (g) => g.last_backup, cell: (g) => when(g.last_backup, true) },
    { key: "age", label: "Age", value: (g) => (num(g.last_backup) ? S.now - g.last_backup : null), cell: (g) => backupTag(g) || h("span", { class: "muted" }, "none") },
    { key: "verified", label: "Verified", value: (g) => g.last_backup_verified, cell: (g) => (g.last_backup_verified === "ok" ? tag("ok", "ok")
      : g.last_backup_verified === "failed" ? tag("crit", "failed") : h("span", { class: "muted" }, "not yet")) },
    { key: "snaps", label: "Snapshots", value: (g) => g.snapshots, cell: (g) => (num(g.snapshots) ? `${g.snapshots}${g.oldest_snapshot ? `, oldest ${ago(g.oldest_snapshot)}` : ""}` : "–") },
  ], snap.guests, "label"));
  const p = snap.pbs;
  if (!p) return out;
  out.push(h("div", { class: "section-title" }, dot(p.reachable ? "ok" : "crit"), `Backup server ${p.name}`));
  if (!p.reachable) out.push(h("div", { class: "health crit" }, h("div", { class: "ico" }, icon("crit", "lg")), h("div", { class: "body" }, h("h2", {}, "Unreachable"), h("div", { class: "muted small" }, p.error || "unknown error"))));
  const services = p.services || [];
  out.push(h("div", { class: "grid" },
    card("",
      cardHead("Server", tag(p.reachable ? "ok" : "crit", p.reachable ? "reachable" : "down"), "server"),
      h("div", { class: "meters" },
        meter("CPU", p.cpu, 80, 95, pct(p.cpu, 1)),
        meter("Memory", ratio(p.mem_used, p.mem_total), 85, 95, `${bytes(p.mem_used, 0)} / ${bytes(p.mem_total, 0)}`),
        meter("Root disk", ratio(p.root_used, p.root_total), lim.storage_warn_percent, 98, `${bytes(p.root_used, 0)} / ${bytes(p.root_total, 0)}`)),
      h("div", { style: "height:12px" }),
      kv([["Version", p.version || "–"], ["IO wait", pct(p.iowait, 1)], ["Load", fix(p.load1, 2)], ["Up", duration(p.uptime)],
        ["Updates", num(p.updates) ? (p.updates ? tag("info", `${p.updates} available`) : tag("ok", "up to date")) : "–"],
        ["Failed tasks (24 h)", num(p.failed_tasks_24h) ? (p.failed_tasks_24h ? tag("warn", String(p.failed_tasks_24h)) : tag("ok", "none")) : "–"],
        services.length ? ["Services", h("div", { class: "chips", style: "justify-content:flex-end" }, services.map((sv) => h("span", { class: "chip", title: sv.active || "" }, dot(sv.active === "active" || sv.active === "running" ? "ok" : "crit"), sv.name)))] : null])),
    ...Object.values(p.datastores || {}).map((ds) => card("dcard",
      h("div", { class: "dhead" }, h("div", { class: "ico" }, icon("archive")), h("div", { class: "t" }, h("b", {}, ds.name), h("span", { class: "muted small" }, "datastore")),
        tag(ds.problem ? "crit" : "ok", ds.problem || "ok")),
      capacity(ds.used, ds.total, ds.used_percent, lim.storage_warn_percent, 98),
      kv([["Full by", num(ds.full_date) ? when(ds.full_date, true) : "not in sight"], ["Waiting for GC", bytes(ds.gc_pending)],
        ds.gc_still_bad ? ["Bad chunks", tag("crit", String(ds.gc_still_bad))] : null])))));
  const jobs = Object.values(p.jobs || {});
  if (jobs.length) {
    out.push(h("div", { class: "section-title" }, "Server jobs"));
    out.push(table("pbsjobs", [
      { key: "state", label: "", value: (j) => (j.failed ? 0 : 1), cell: (j) => dot(j.failed ? "crit" : j.state ? "ok" : "") },
      { key: "job", label: "Job", value: (j) => jobName(j), cell: (j) => h("b", {}, jobName(j)) },
      { key: "store", label: "Datastore", value: (j) => j.store || "–" },
      { key: "result", label: "Last result", value: (j) => j.state || "", cell: (j) => (j.state ? tag(j.failed ? "crit" : "ok", j.state) : h("span", { class: "muted" }, "never ran")) },
      { key: "last", label: "Last run", value: (j) => j.last_run, cell: (j) => (num(j.last_run) ? ago(j.last_run) : "–") },
      { key: "next", label: "Next run", value: (j) => j.next_run, cell: (j) => (num(j.next_run) ? `${when(j.next_run)} (${ago(j.next_run)})` : "–") },
    ], jobs, "job"));
  }
  const groups = Object.entries(p.last_backup || {});
  if (groups.length) {
    out.push(h("div", { class: "section-title" }, "Backup groups on the server"));
    out.push(table("pbsgroups", [
      { key: "group", label: "Group", value: (r) => r[0], cell: (r) => h("b", {}, r[0]) },
      { key: "last", label: "Newest backup", value: (r) => r[1], cell: (r) => when(r[1], true) },
      { key: "age", label: "Age", value: (r) => -r[1], cell: (r) => tag((S.now - r[1]) / 3600 > lim.backup_max_age_hours ? "warn" : "ok", ago(r[1])) },
    ], groups, "group"));
  }
  return out;
}

// ---- hardware ------------------------------------------------------------------------------------------------

const KIND = { temperature: ["Temperatures", "therm"], fan: ["Fans", "fan"], power: ["Power", "bolt"], current: ["Current", "bolt"], voltage: ["Voltages", "bolt"],
  frequency: ["CPU frequency", "chip"], percent: ["Graphics", "chip"], count: ["Counters", "info"], gauge: ["Other", "info"] };

function hardware(snap) {
  const lim = L();
  const out = [];
  for (const n of snap.nodes) {
    const sensors = n.sensors || [];
    out.push(h("div", { class: "section-title" }, `Node ${n.name}`, n.cpu_model ? h("span", { class: "muted", style: "text-transform:none;letter-spacing:0;font-weight:400" }, "· " + n.cpu_model) : null));
    if (!sensors.length) {
      out.push(h("div", { class: "empty" }, "No host sensors: the monitor does not run on this node, or /sys is not readable here."));
      continue;
    }
    const temps = sensors.filter((r) => r.kind === "temperature").sort((a, b) => (CPU_KEYS.includes(b.key) ? 1 : 0) - (CPU_KEYS.includes(a.key) ? 1 : 0) || b.value - a.value);
    if (temps.length) {
      out.push(h("div", { class: "grid narrow" }, temps.map((r) => {
        const isCpu = r.key.startsWith("cpu");
        const isDisk = r.key.startsWith("nvme") || r.key.startsWith("drive");
        const diskWarn = r.key.startsWith("nvme") ? lim.ssd_temp_warn ?? 70 : lim.disk_temp_warn;
        const crit = num(r.limit) ? r.limit : isCpu ? lim.cpu_temp_warn : isDisk ? diskWarn + 15 : 95;
        const warn = num(r.limit) ? r.limit - 10 : isCpu ? lim.cpu_temp_warn - 10 : isDisk ? diskWarn : 80;
        const cls = r.value >= crit ? "crit" : r.value >= warn ? "warn" : r.value < 35 ? "cool" : "";
        return card(`gauge ${cls}`, halfGauge(r.value, Math.max(crit + 10, 100)), h("div", { class: "reading" }, fix(r.value, 0, " °C")),
          h("div", { class: "name", title: r.key }, r.name.replace(/ temperature$/, "")));
      })));
    }
    const groups = {};
    for (const r of sensors) if (r.kind !== "temperature") (groups[r.kind] ||= []).push(r);
    const cards = Object.entries(groups).map(([kind, rs]) => {
      const [title, ic] = KIND[kind] || [kind, "info"];
      return card("", cardHead(title, h("span", { class: "sub" }, String(rs.length)), ic),
        h("div", { class: "reading-list" }, rs.map((r) => {
          const bad = (kind === "fan" && r.value === 0) || (kind === "count" && r.key.includes("uncorrected") && r.value > 0);
          return h("div", { class: "r" }, h("span", { class: "muted" }, r.name),
            h("span", { class: `v ${bad ? "crit-text" : ""}` }, `${fix(r.value, kind === "voltage" ? 2 : kind === "power" || kind === "current" ? 1 : 0)}${r.unit ? " " + r.unit : ""}`));
        })));
    });
    if (cards.length) out.push(h("div", { class: "grid" }, cards));
  }
  return out;
}

// ---- notifications ---------------------------------------------------------------------------------------------

function events() {
  const sev = filters.eventSev;
  const rows = S.events.filter((e) => sev === "all" || e.severity === sev || (sev === "problems" && e.severity !== "info"));
  const counts = (f) => S.events.filter(f).length;
  const toolbar = h("div", { class: "toolbar" },
    seg([["all", `All ${S.events.length}`], ["problems", `Problems ${counts((e) => e.severity !== "info")}`], ["critical", `Critical ${counts((e) => e.severity === "critical")}`],
      ["warning", `Warnings ${counts((e) => e.severity === "warning")}`], ["info", `Info ${counts((e) => e.severity === "info")}`]], sev, (v) => { filters.eventSev = v; render(); }),
    h("span", { class: "spacer" }), h("span", { class: "muted small" }, "Kept in memory since the monitor started"));
  if (!rows.length) return [toolbar, h("div", { class: "empty" }, "No notifications.")];
  const days = new Map();
  for (const e of rows) {
    const d = new Date(e.time * 1000).toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" });
    if (!days.has(d)) days.set(d, []);
    days.get(d).push(e);
  }
  const out = [toolbar];
  for (const [day, evs] of days) {
    out.push(h("div", { class: "day" }, day));
    out.push(card("flush", h("div", { class: "timeline" }, evs.map((e) => h("div", { class: `ev ${e.severity}` },
      h("div", { class: "ico" }, icon(e.severity === "critical" ? "crit" : e.severity === "warning" ? "alert" : "info", "sm")),
      h("div", {}, h("div", { class: "msg" }, e.message), h("div", { class: "obj" }, `${e.object} · ${e.event_type.replaceAll("_", " ")}`)),
      h("div", { class: "when", title: when(e.time, true) }, clock(e.time), h("br"), ago(e.time)))))));
  }
  return out;
}

// ---- sign-in, first start, settings ------------------------------------------------------------------------

async function post(path, body) {
  const r = await fetch(path, { method: "POST", credentials: "same-origin", cache: "no-store",
    headers: { "Content-Type": "application/json", "X-Requested-With": "proxmox2mqtt" }, body: JSON.stringify(body) });
  let data = {};
  try { data = await r.json(); } catch { data = {}; }
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

function field(label, input, help) {
  return h("label", { class: "field" }, h("span", { class: "flabel" }, label), input, help ? h("span", { class: "fhelp" }, help) : null);
}

function showAuth(mode) {
  const box = document.getElementById("auth");
  const err = h("div", { class: "form-error", hidden: true });
  const fail = (e) => { err.hidden = false; err.textContent = e.message; };
  let form;
  if (mode === "setup") {
    const code = h("input", { type: "text", autocomplete: "off", placeholder: "XXXX-XXXX", required: true });
    const pw = h("input", { type: "password", autocomplete: "new-password", minlength: 8, required: true });
    const pw2 = h("input", { type: "password", autocomplete: "new-password", minlength: 8, required: true });
    form = h("form", { class: "auth-card", onsubmit: async (e) => {
      e.preventDefault();
      if (pw.value !== pw2.value) return fail(new Error("The two passwords differ."));
      try { await post("api/setup", { code: code.value, password: pw.value }); location.reload(); } catch (x) { fail(x); }
    } },
    h("div", { class: "auth-logo" }, icon("server", "lg")),
    h("h2", {}, "Welcome to Proxmox2Mqtt"),
    h("p", { class: "muted" }, "Choose the password for this dashboard. The installer printed the setup code; it is also in the service log:"),
    h("code", { class: "cmd" }, "journalctl -u proxmox2mqtt | grep 'setup code'"),
    field("Setup code", code), field("New password", pw, "At least 8 characters. The user name is admin."), field("Repeat the password", pw2),
    err, h("button", { class: "primary", type: "submit" }, "Set password and continue"));
  } else {
    const pw = h("input", { type: "password", autocomplete: "current-password", required: true });
    form = h("form", { class: "auth-card", onsubmit: async (e) => {
      e.preventDefault();
      try { await post("api/login", { password: pw.value }); location.reload(); } catch (x) { fail(x); }
    } },
    h("div", { class: "auth-logo" }, icon("server", "lg")),
    h("h2", {}, "Sign in"),
    session.password ? [field("Password", pw), err, h("button", { class: "primary", type: "submit" }, "Sign in")] : null,
    session.sso ? h("a", { class: session.password ? "ghost wide" : "primary wide", href: "auth/login" }, "Sign in with single sign-on") : null);
  }
  box.replaceChildren(form);
  box.hidden = false;
  const first = form.querySelector("input");
  if (first) first.focus();
}

let settingsData = null;
let draft = {};

async function loadSettings() {
  settingsData = await (await getJson("api/settings")).json();
  draft = {};
}

function settingInput(st) {
  const set = (v) => { draft[st.name] = v; updateSaveBar(); };
  if (st.locked) return h("input", { type: "text", disabled: true, value: st.secret ? "(set by the environment)" : String(st.value ?? ""), title: `Set by PROXMOX2MQTT_${st.name.toUpperCase()}` });
  if (st.type === "bool") {
    const box = h("input", { type: "checkbox", onchange: (e) => set(e.target.checked) });
    box.checked = st.name in draft ? draft[st.name] : !!st.value;
    return h("span", { class: "switch" }, box, h("i"));
  }
  if (st.secret) {
    return h("input", { type: "password", autocomplete: "new-password", placeholder: st.set ? "•••••••• set (leave empty to keep)" : "not set",
      value: draft[st.name] || "", oninput: (e) => set(e.target.value) });
  }
  const numeric = st.type === "int" || st.type === "float";
  return h("input", { type: numeric ? "number" : "text", step: st.type === "float" ? "any" : null, spellcheck: "false",
    value: st.name in draft ? draft[st.name] : st.value ?? "", oninput: (e) => set(numeric && e.target.value !== "" ? Number(e.target.value) : e.target.value) });
}

function updateSaveBar() {
  const bar = document.getElementById("savebar");
  if (!bar) return;
  const n = Object.keys(draft).length;
  bar.hidden = !n;
  bar.querySelector(".count").textContent = `${n} unsaved change${n === 1 ? "" : "s"}`;
}

async function restartAndReload(message) {
  const box = document.getElementById("auth");
  box.replaceChildren(h("div", { class: "auth-card" }, h("div", { class: "auth-logo spin" }, icon("server", "lg")), h("h2", {}, message), h("p", { class: "muted" }, "The page reloads when the service is back.")));
  box.hidden = false;
  await new Promise((res) => setTimeout(res, 2500));
  for (let i = 0; i < 60; i++) {
    try { if ((await fetch("healthz", { cache: "no-store" })).ok) { location.reload(); return; } } catch { /* still restarting */ }
    await new Promise((res) => setTimeout(res, 1000));
  }
  location.reload();
}

function settingsPage() {
  if (!settingsData) return [h("div", { class: "empty" }, "Loading settings…")];
  const out = [];
  if (settingsData.not_configured) out.push(h("div", { class: "health warn" }, h("div", { class: "ico" }, icon("alert", "lg")),
    h("div", { class: "body" }, h("h2", {}, "Finish the settings to start monitoring"), h("div", { class: "muted small" }, settingsData.not_configured))));
  out.push(h("div", { class: "muted small" }, "Saved to ", h("code", {}, settingsData.file), ". Saving restarts the service. Settings set by environment variables are locked here."));
  for (const g of settingsData.groups) {
    out.push(card("", cardHead(g.title, null, g.title.startsWith("Proxmox") ? "server" : g.title.startsWith("MQTT") ? "net" : g.title === "Alerts" ? "alert" : g.title === "Web dashboard" ? "overview" : "clock"),
      h("div", { class: "fields" }, g.settings.map((st) => field(st.label, settingInput(st), st.help)))));
  }
  const err = h("div", { class: "form-error", hidden: true });
  const cur = h("input", { type: "password", autocomplete: "current-password" });
  const pw = h("input", { type: "password", autocomplete: "new-password", minlength: 8 });
  const pw2 = h("input", { type: "password", autocomplete: "new-password", minlength: 8 });
  const ok = h("div", { class: "ok-text small", hidden: true }, "Password changed.");
  if (session.password_locked) out.push(card("", cardHead("Dashboard password", h("span", { class: "sub" }, "user admin"), "power"),
    h("div", { class: "muted small" }, "Set by an environment variable: change it there.")));
  else out.push(card("", cardHead("Dashboard password", h("span", { class: "sub" }, "user admin"), "power"),
    h("form", { class: "fields", onsubmit: async (e) => {
      e.preventDefault();
      err.hidden = ok.hidden = true;
      if (pw.value !== pw2.value) { err.hidden = false; err.textContent = "The two passwords differ."; return; }
      try { await post("api/password", { current: cur.value, new: pw.value }); ok.hidden = false; cur.value = pw.value = pw2.value = ""; } catch (x) { err.hidden = false; err.textContent = x.message; }
    } }, field("Current password", cur), field("New password", pw, "At least 8 characters"), field("Repeat", pw2), err, ok,
    h("div", {}, h("button", { class: "primary", type: "submit" }, "Change password")))));
  const saveErr = h("div", { class: "form-error", hidden: true });
  out.push(h("div", { id: "savebar", class: "savebar", hidden: true },
    h("span", { class: "count" }), saveErr,
    h("button", { class: "ghost", type: "button", onclick: () => { draft = {}; render(true); } }, "Discard"),
    h("button", { class: "primary", type: "button", onclick: async () => {
      saveErr.hidden = true;
      try { await post("api/settings", { changes: draft }); draft = {}; restartAndReload("Saved. Restarting…"); } catch (x) { saveErr.hidden = false; saveErr.textContent = x.message; }
    } }, "Save and restart")));
  return out;
}

// ---- shell -------------------------------------------------------------------------------------------------------

const PAGES = [
  ["overview", "Overview", "overview", overview],
  ["guests", "VMs & containers", "guests", guests],
  ["storage", "Storage & disks", "storage", storage],
  ["backups", "Backups", "backups", backups],
  ["hardware", "Hardware", "hardware", hardware],
  ["events", "Notifications", "events", events],
  ["settings", "Settings", "settings", settingsPage],
];
function pageFromHash() {
  const [p, sub] = location.hash.slice(1).split("/");
  detail = p === "guests" && sub ? decodeURIComponent(sub) : null;
  return PAGES.some(([id]) => id === p) ? p : "overview";
}

function navCounts(probs) {
  const c = { overview: null, guests: null, storage: null, backups: null, hardware: null, events: null, settings: null };
  if (S.not_configured) c.settings = { n: 1, cls: "warn" };
  const snap = S.snapshot;
  for (const p of probs) if (p.where !== "overview") c[p.where] = { n: (c[p.where]?.n || 0) + 1, cls: p.sev === "crit" || c[p.where]?.cls === "crit" ? "crit" : "warn" };
  if (snap) c.guests = c.guests || { n: snap.guests.filter((g) => g.status === "running").length, cls: "" };
  const recent = S.events.filter((e) => e.severity !== "info" && S.now - e.time < 86400);
  if (recent.length) c.events = { n: recent.length, cls: recent.some((e) => e.severity === "critical") ? "crit" : "warn" };
  return c;
}

function renderShell(probs) {
  const counts = navCounts(probs);
  document.getElementById("nav").replaceChildren(...PAGES.map(([id, label, ic]) => h("button", { type: "button", class: id === page ? "active" : "", title: label, onclick: go(id) },
    icon(ic), h("span", { class: "label" }, label), counts[id] ? h("span", { class: `badge ${counts[id].cls}` }, String(counts[id].n)) : null)));
  const title = PAGES.find(([id]) => id === page)[1];
  document.getElementById("title").textContent = title;
  const snap = S.snapshot;
  const names = snap ? snap.nodes.map((n) => n.name).join(", ") : "";
  document.title = `${probs.length ? `(${probs.length}) ` : ""}${names || "Proxmox2Mqtt"} · Proxmox2Mqtt`;
  document.getElementById("brand-sub").textContent = names ? `Proxmox · ${names}` : "Proxmox";
  const crit = probs.some((p) => p.sev === "crit");
  const chip = document.getElementById("status");
  chip.className = `status-chip ${crit ? "crit" : probs.length ? "warn" : "ok"}`;
  chip.replaceChildren(icon(crit ? "crit" : probs.length ? "alert" : "check", "sm"), probs.length ? `${probs.length} problem${probs.length > 1 ? "s" : ""}` : "Healthy");
  const stale = num(S.updated) && S.now - S.updated > Math.max(3 * S.poll, 120);
  document.getElementById("live").className = `live ${!S.api_ok ? "down" : stale ? "stale" : ""}`;
  document.getElementById("updated").textContent = num(S.updated) ? `Updated ${ago(S.updated)} · ${S.live_poll ? `live every ${S.live_poll}s` : `every ${S.poll}s`}` : "Waiting for the first read";
  document.getElementById("version").textContent = `v${S.version} · read-only`;
  const banners = [];
  if (!S.api_ok && !S.not_configured) banners.push(h("div", { class: "banner" }, icon("crit"), "The Proxmox API is not answering. The values below are from the last good read."));
  const up = S.update;
  if (up && ui.dismissedUpdate !== up.version) {
    banners.push(h("div", { class: "banner update" }, icon("gift"),
      h("span", { class: "banner-text" }, h("b", {}, `Proxmox2Mqtt ${up.version} is available`), ` · you have ${S.version}`),
      h("a", { class: "ghost", href: up.url, target: "_blank", rel: "noopener noreferrer" }, "What's new"),
      h("a", { class: "ghost", href: up.howto, target: "_blank", rel: "noopener noreferrer" }, "How to update"),
      h("button", { class: "ghost icon-only", type: "button", title: "Hide until the next release", "aria-label": "Hide",
        onclick: () => { ui.dismissedUpdate = up.version; saveUi(); render(); } }, icon("x", "sm"))));
  }
  document.getElementById("banner").replaceChildren(...banners);
  const whoEl = document.getElementById("who");
  whoEl.replaceChildren(...(session.user ? [h("span", { class: "avatar" }, session.user.slice(0, 1).toUpperCase()), h("span", { class: "name", title: session.user }, session.user),
    session.logout ? h("a", { class: "ghost", href: "auth/logout", title: "Sign out" }, icon("logout", "sm")) : null] : []));
}

let shown = "";
function render(force = false) {
  if (!S) return;
  const probs = problems();
  renderShell(probs);
  const content = document.getElementById("content");
  const snap = S.snapshot;
  const [, , , build] = PAGES.find(([id]) => id === page);
  if (page === "settings") {
    // A form: built once (or on Discard), never rebuilt under someone's typing by the 5 s refresh.
    if (!force && shown === "settings" && settingsData) return;
    shown = "settings";
    if (!settingsData) loadSettings().then(() => render(true)).catch((e) => content.replaceChildren(h("div", { class: "empty big" }, `Settings unavailable (${e.message})`)));
    content.replaceChildren(...build());
    updateSaveBar();
    return;
  }
  if (shown === "settings") settingsData = null; // read them fresh next time
  shown = page;
  if (S.not_configured && !snap) {
    content.replaceChildren(h("div", { class: "health warn" }, h("div", { class: "ico" }, icon("alert", "lg")),
      h("div", { class: "body" }, h("h2", {}, "Not monitoring yet"), h("div", { class: "muted small" }, S.not_configured),
        h("div", { style: "margin-top:12px" }, h("button", { class: "primary", type: "button", onclick: go("settings") }, icon("settings", "sm"), "Open the settings")))));
    return;
  }
  const focus = document.activeElement && document.activeElement.type === "search" ? document.activeElement.selectionStart : null;
  const scrolls = [...content.querySelectorAll(".tablewrap")].map((el) => el.scrollLeft);
  const drawerScroll = content.querySelector(".drawer-body")?.scrollTop;
  if (!snap && page !== "events") content.replaceChildren(h("div", { class: "empty big" }, "Waiting for the first read of the server…"));
  else content.replaceChildren(...build(snap, probs));
  content.querySelectorAll(".tablewrap").forEach((el, i) => { if (scrolls[i]) el.scrollLeft = scrolls[i]; });
  if (drawerScroll) { const d = content.querySelector(".drawer-body"); if (d) d.scrollTop = drawerScroll; }
  if (focus !== null) { const el = content.querySelector("input[type=search]"); if (el) { el.focus(); el.setSelectionRange(focus, focus); } }
}

function applyTheme() {
  document.documentElement.dataset.theme = ui.theme;
  const next = { auto: "dark", dark: "light", light: "auto" };
  const btn = document.getElementById("theme");
  btn.replaceChildren(icon(ui.theme === "dark" ? "moon" : ui.theme === "light" ? "sun" : "auto", "sm"), ui.theme === "auto" ? "Auto" : ui.theme === "dark" ? "Dark" : "Light");
  btn.onclick = () => { ui.theme = next[ui.theme]; saveUi(); applyTheme(); };
}

async function getJson(path) {
  const r = await fetch(path, { cache: "no-store", credentials: "same-origin" });
  if (r.status === 401) {
    const mode = r.headers.get("X-Login");
    if (mode === "sso") location.assign("auth/login");
    else showAuth(mode);
    throw new Error("signed out");
  }
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r;
}

async function refresh() {
  try {
    if (Date.now() - lastHistory > HISTORY_MS) {
      try { H = await (await getJson("api/history")).json(); lastHistory = Date.now(); } catch (err) { if (err.message === "signed out") throw err; }
    }
    S = await (await getJson("api/state")).json();
    document.getElementById("auth").hidden = true;
    render();
  } catch (err) {
    if (err.message === "signed out") return; // the sign-in form is up; it reloads the page when done
    document.getElementById("live").className = "live down";
    document.getElementById("updated").textContent = `Dashboard offline (${err.message}) – retrying`;
  }
  // With live host values on, the page asks as often as the server reads them (at least every 1 s).
  setTimeout(refresh, S && S.live_poll ? Math.max(1000, S.live_poll * 1000) : REFRESH_MS);
}

async function start() {
  try { session = await (await fetch("api/session", { cache: "no-store", credentials: "same-origin" })).json(); } catch { /* refresh() reports it */ }
  refresh();
}

page = pageFromHash();
document.getElementById("logo").append(icon("server"));
applyTheme();
window.addEventListener("hashchange", () => { page = pageFromHash(); render(); });
window.addEventListener("keydown", (e) => { if (e.key === "Escape" && detail) closeDetail(); });
start();
