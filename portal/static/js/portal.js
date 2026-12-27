// Shared NETLAB portal helpers. Every request is same-origin and cookie-authenticated.
const I = window.NETLAB_ICON;

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
export const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

export async function api(path, options = {}) {
  const opts = { credentials: "same-origin", ...options };
  opts.headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
  const res = await fetch(path.startsWith("/") ? path : `/portal/api/${path}`, opts);
  if (res.status === 401) {
    location.href = "/portal/login";
    throw new Error("Authentication required");
  }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
  if (!res.ok) {
    const detail = typeof data?.detail === "string" ? data.detail : JSON.stringify(data);
    throw new Error(detail || `Request failed (${res.status})`);
  }
  return data;
}

export async function me() {
  return (await api("/portal/api/auth/me")).user;
}

export function requireRole(user, role) {
  if (!user || user.mustChangePassword ||
      (role && user.role !== role && !(role === "FACULTY" && user.role === "ADMIN"))) {
    location.href = "/portal/login";
    throw new Error("Access denied");
  }
  return user;
}

export const fmt = {
  time: (value) => value ? new Date(value).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "—",
  date: (value) => value ? new Date(value).toLocaleDateString() : "—",
  num: (value) => Number(value || 0).toLocaleString(),
  pct: (value) => `${Number(value || 0).toFixed(1)}%`,
};

export function toast(message, bad = false) {
  document.querySelector(".toast")?.remove();
  const el = document.createElement("div");
  el.className = `toast${bad ? " bad" : ""}`;
  el.textContent = message;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

export function modal(title, bodyHtml, onMount) {
  const wrap = document.createElement("div");
  wrap.className = "modal-backdrop";
  wrap.innerHTML = `<div class="modal">
    <div class="card-head"><h2>${esc(title)}</h2><button class="icon-btn" data-close>${I("chevron", 16)}</button></div>
    <div class="card-body">${bodyHtml}</div>
  </div>`;
  document.body.appendChild(wrap);
  const close = () => wrap.remove();
  wrap.querySelector("[data-close]").onclick = close;
  wrap.addEventListener("click", (e) => { if (e.target === wrap) close(); });
  onMount?.(wrap, close);
  return wrap;
}

export function confirmBox(title, message, onYes) {
  modal(title, `<p class="muted">${esc(message)}</p>
    <div class="toolbar" style="margin-top:18px;justify-content:flex-end">
      <button class="btn" data-no>Cancel</button><button class="btn btn-primary" data-yes>Confirm</button>
    </div>`, (wrap, close) => {
    wrap.querySelector("[data-no]").onclick = close;
    wrap.querySelector("[data-yes]").onclick = async () => { close(); await onYes(); };
  });
}

export function shell({ user, role, title, subtitle, nav, contentId = "view", actions = "" }) {
  const navItems = nav.map((n) => `
    <button class="nav-item ${n.active ? "active" : ""}" data-section="${esc(n.id)}">
      ${I(n.icon, 17)}<span>${esc(n.label)}</span>
    </button>`).join("");
  document.body.innerHTML = `<div class="portal-shell">
    <aside class="sidebar">
      <div class="brand"><div class="brand-mark">NL</div><div><div class="brand-name">NETLAB</div><div class="brand-sub">${esc(role)} Portal</div></div></div>
      <div class="nav-group">${navItems}</div>
      <div class="sidebar-foot"><div class="muted">Secure institutional session</div></div>
    </aside>
    <div class="main">
      <header class="topbar">
        <div><div class="crumb">NETLAB / ${esc(role)}</div><div id="topTitle" style="font-weight:650">${esc(title)}</div></div>
        <div class="top-actions">${actions}
          <div class="user-chip"><div class="avatar">${esc((user.displayName || user.username || "U").slice(0, 2).toUpperCase())}</div>
            <div><div style="font-size:12px;font-weight:600">${esc(user.displayName || user.username)}</div><div class="muted" style="font-size:10px">${esc(role)}</div></div></div>
          <button class="icon-btn" id="logout" title="Sign out">${I("logout", 16)}</button>
        </div>
      </header>
      <main class="content"><div class="page-head"><div><h1>${esc(title)}</h1><p>${esc(subtitle || "")}</p></div></div>
        <div id="${contentId}"></div>
      </main>
    </div>
  </div>`;
  $("#logout").onclick = async () => {
    await api("/portal/api/auth/logout", { method: "POST" }).catch(() => null);
    location.href = "/portal/login";
  };
  $$("[data-section]").forEach((b) => b.onclick = () => {
    location.hash = b.dataset.section;
  });
  return $(`#${contentId}`);
}

export function activeSection(fallback, allowed) {
  const raw = location.hash.replace("#", "");
  const hash = raw.split("?")[0];
  return allowed.includes(hash) ? hash : fallback;
}

export function kpis(items) {
  return `<div class="grid kpis">${items.map((k) => `
    <div class="card kpi"><div class="label">${esc(k.label)}</div><div class="value">${esc(k.value)}</div>
      ${k.note ? `<div class="trend">${esc(k.note)}</div>` : ""}</div>`).join("")}</div>`;
}

export function table(headers, rows, empty = "No records found.") {
  if (!rows.length) return `<div class="empty">${esc(empty)}</div>`;
  return `<div style="overflow:auto"><table><thead><tr>${headers.map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}

export function badge(text, tone = "") {
  return `<span class="badge ${tone}">${esc(text)}</span>`;
}

export function section(title, body, headRight = "") {
  return `<section class="card" style="margin-bottom:16px"><div class="card-head"><h2>${esc(title)}</h2>${headRight}</div><div class="card-body">${body}</div></section>`;
}

export function barChart(data) {
  const entries = Object.entries(data || {});
  const max = Math.max(1, ...entries.map(([, v]) => Number(v)));
  if (!entries.length) return `<div class="empty">No data yet.</div>`;
  return `<div class="bars">${entries.map(([k, v]) => `
    <div class="bar" style="height:${Math.max(3, Number(v) / max * 100)}%" title="${esc(k)}: ${esc(v)}"><span>${esc(k.slice(0, 8))}</span></div>`).join("")}</div>`;
}

export async function download(path, filename) {
  const res = await fetch(path, { credentials: "same-origin" });
  if (!res.ok) throw new Error("Download failed");
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url; a.download = filename; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
