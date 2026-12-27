"use strict";

// MAK-NetworkLab frontend controller. Talks to the existing FastAPI engine;
// all simulation, CLI, capture and persistence data comes from the server
// (or the browser-local topology library). No mock packets or devices here.

(() => {
  let WID = (() => {
    // One workspace per browser tab/session. This avoids stale cross-session device IDs on serverless.
    try {
      let id = sessionStorage.getItem("netsim-wid");
      // An examination workspace belongs to the portal frame only. Opening the
      // simulator on its own in the same tab must start a normal lab.
      if (id && id.startsWith("portal-") && !new URLSearchParams(location.search).has("portal")) {
        id = "";
        sessionStorage.removeItem("netlab-exam-token");
      }
      if (!id) {
        id = "w-" + Math.random().toString(36).slice(2, 10);
        sessionStorage.setItem("netsim-wid", id);
      }
      return id;
    } catch {
      return "w-" + Math.random().toString(36).slice(2, 10);
    }
  })();

  const AUTOSAVE_KEY = "netsim-autosave:" + WID;

  /**
   * @typedef {Object} ExamCommandEntry
   * @property {number} sequence
   * @property {string} deviceId
   * @property {string} command
   * @property {string} output
   * @property {string} timestamp
   * @property {boolean} success
   * @typedef {Object} ExamSessionView
   * @property {string} token
   * @property {string} examId
   * @property {string} studentId
   * @property {string} studentName
   * @property {number} currentIndex
   * @property {string[]} questionIds
   * @property {Object[]} questions
   * @property {string[]} submittedQuestions
   * @property {string} status
   */

  /** @type {ExamSessionView|null} */
  let exam = null;
  let examToken = (() => { try { return sessionStorage.getItem("netlab-exam-token") || ""; } catch { return ""; } })();
  let examSaveTimer = null;
  let examBusy = false;
  let requestCounter = 0;

  // The authenticated student portal delivers the server-issued exam token and
  // workspace ID through postMessage (never a URL). This keeps the simulator's
  // evidence pipeline bound to the correct student without weakening auth.
  window.addEventListener("message", (event) => {
    if (event.origin !== location.origin || !event.data) return;
    if (event.data.type !== "netlab:portal-context") return;
    try {
      if (event.data.workspaceId) {
        WID = event.data.workspaceId;
        sessionStorage.setItem("netsim-wid", WID);
      }
      if (event.data.token) {
        examToken = event.data.token;
        sessionStorage.setItem("netlab-exam-token", examToken);
      }
      // Load the exam session (questions, timer, assigned topology) when the
      // portal hands over the token; plain topology reload would skip it.
      if (typeof loadExamState === "function") loadExamState();
      else if (typeof reloadTopology === "function") reloadTopology();
      event.source?.postMessage({ type: "netlab:portal-context-ack" }, event.origin);
    } catch { /* a malformed message must never break the simulator */ }
  });

  function readAutosave() {
    try {
      const raw = localStorage.getItem(AUTOSAVE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (parsed && parsed.spec && Array.isArray(parsed.spec.devices)) return parsed;
      return null;
    } catch {
      return null;
    }
  }

  function writeAutosave(spec, { allowEmpty = false } = {}) {
    try {
      if (!spec || !Array.isArray(spec.devices)) return;
      const isEmpty = spec.devices.length === 0;
      if (isEmpty && !allowEmpty) {
        const existing = readAutosave();
        if (existing?.spec?.devices?.length) return; // don't clobber a real autosave with empty server state
      }
      if (isEmpty && allowEmpty) {
        snapshotSpec({allowEmpty:true}).catch(()=>{ localStorage.removeItem(AUTOSAVE_KEY); });
        return;
      }
      localStorage.setItem(AUTOSAVE_KEY, JSON.stringify({ savedAt: Date.now(), spec }));
    } catch {}
  }

  async function snapshotSpec(opts = {}) {
    try {
      const spec = await api("GET", "/lab/export", undefined, false, true);
      if (spec && Array.isArray(spec.devices)) {
        writeAutosave(spec, opts);
        return spec;
      }
    } catch {}
    return null;
  }

  // Config commands often arrive in bursts. Debounce the local autosave so a
  // run of CLI lines costs one GET /lab/export instead of one per keystroke.
  let snapshotTimer = null;
  function scheduleSnapshot(opts = {}) {
    if (snapshotTimer) clearTimeout(snapshotTimer);
    snapshotTimer = setTimeout(() => {
      snapshotTimer = null;
      snapshotSpec(opts).catch(() => {});
      // Topology edits are evidence: debounce one exam snapshot for the burst.
      if (exam && exam.status === "active") scheduleExamSnapshot("topology_change");
      // Forward a real topology-change signal to the authenticated portal so
      // the live command center can show it without fabricating events.
      if (window.parent !== window) {
        window.parent.postMessage({
          type: "netlab:portal-event", eventType: "TOPOLOGY_UPDATED",
          payload: { trigger: opts?.trigger || "autosave", source: "simulator" },
        }, location.origin);
      }
    }, 900);
  }

  async function restoreAutosaveIfNeeded(serverTopo) {
    const serverEmpty = !serverTopo || !Array.isArray(serverTopo.devices) || serverTopo.devices.length === 0;
    const localEmpty = !topo || !Array.isArray(topo.devices) || topo.devices.length === 0;
    if (!serverEmpty) return false;
    const snap = readAutosave();
    if (!snap || !snap.spec || !Array.isArray(snap.spec.devices) || snap.spec.devices.length === 0) return false;
    // Don't restore if we intentionally have an empty local topology and no prior devices.
    // (localEmpty means either first load or intentionally cleared; autosave only exists when saved.)
    try {
      const res = await api("POST", "/lab/apply", { spec: snap.spec }, false, true);
      topo = res.topology || topo;
      ensurePositions();
      return true;
    } catch (e) {
      console.warn("autosave restore failed", e);
      return false;
    }
  }

  const $ = (id) => document.getElementById(id);
  const SVGNS = "http://www.w3.org/2000/svg";

  async function api(method, path, body, retried=false, silent=false, opts={}) {
    const m = (method || "GET").toUpperCase();
    // One ID per logical action, reused on retry: the CLI endpoint deduplicates
    // it so a dropped response never executes a command twice.
    const requestId = opts.requestId || (m === "GET" ? "" : `req-${Date.now().toString(36)}-${++requestCounter}`);
    const headers = { "Content-Type": "application/json", "X-Workspace": WID };
    if (requestId) headers["X-Request-ID"] = requestId;
    if (examToken) headers["X-Netlab-Exam-Token"] = examToken;
    const doFetch = () => fetch("/api" + path, {
      method: m,
      headers,
      body: body ? JSON.stringify(body) : undefined,
    });
    // Reads and CLI calls are safe to retry. Exam finalization/save calls are
    // not retried automatically: a 409 on retry means the first call succeeded.
    const retryable = m === "GET" || path.startsWith("/cli");
    const attempts = retryable ? 3 : 1;
    let res = null;
    let lastErr = null;
    for (let i = 0; i < attempts; i++) {
      try {
        res = await doFetch();
        if (res.ok || res.status < 500) break;
      } catch (e) {
        lastErr = e;
      }
      if (i + 1 < attempts) await new Promise((r) => setTimeout(r, 250 * (i + 1)));
    }
    if (!res) throw lastErr || new Error("network unavailable");
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      const detail = typeof err.detail === "string" ? err.detail : JSON.stringify(err.detail || err);
      // On serverless cold start/state reset, selected device IDs may no longer exist.
      // Re-sync topology once automatically for device-specific 404s.
      if (!retried && res.status === 404 && /no such device/i.test(detail) && !silent) {
        try { await fetchTopology(); renderAll(); } catch {}
        if (/^\/(devices|cli)\//.test(path)) {
          const restored = await restoreAutosaveIfNeeded(topo).catch(() => false);
          if (restored) {
            renderAll();
            toast("Recovered workspace after server restart. Please retry the action.", "ok");
          }
          throw new Error("Workspace state was reset on server. Please reselect device (or rebuild topology if empty).");
        }
      }
      throw new Error(detail || "request failed");
    }
    const data = await res.json();
    // Auto-persist a local snapshot after mutating topology/config actions so Vercel restarts don't lose work.
    try {
      const m = (method || "GET").toUpperCase();
      const mutating = m !== "GET" && m !== "HEAD";
      const skip = path.startsWith("/capture/") || path.startsWith("/ping") || path.startsWith("/links/compatible") || path.startsWith("/tutor");
      if (mutating && !skip) {
        if (path === "/reset") snapshotSpec({ allowEmpty: true }).catch(() => {});
        else if (path.startsWith("/cli") || path.startsWith("/positions")) scheduleSnapshot();
        else snapshotSpec().catch(() => {});
      }
    } catch {}
    return data;
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // ---------------------------------------------------------------- icons
  const GLYPH = {
    host: '<rect x="3" y="4" width="18" height="12" rx="1.5"/><path d="M8 20h8M12 16v4"/>',
    switch: '<rect x="2.5" y="8" width="19" height="8" rx="1.5"/><path d="M6 8V5l3 2M18 8V5l-3 2M6 16v3l3-2M18 16v3l-3-2"/>',
    router: '<circle cx="12" cy="12" r="8"/><path d="M12 8V5l-2 1.5M12 8l2-1.5M12 16v3l2-1.5M12 16l-2 1.5M8 12H5l1.5-2M8 12l-1.5 2M16 12h3l-1.5-2M16 12l1.5 2"/>',
    ap: '<rect x="6" y="13" width="12" height="6" rx="1.5"/><circle cx="12" cy="16" r="1"/><path d="M8.5 9.5a5 5 0 0 1 7 0M6.5 7a8 8 0 0 1 11 0"/>',
    "wifi-client": '<rect x="7" y="3" width="10" height="18" rx="2"/><path d="M11 18h2"/><path d="M10 8.5a3 3 0 0 1 4 0M8.5 6.5a6 6 0 0 1 7 0"/>',
    wlc: '<rect x="3" y="9" width="18" height="6" rx="1.5"/><path d="M6.5 12h.01M9 12h.01"/><path d="M14 11.5a3 3 0 0 1 4 0M12.5 9.8a6 6 0 0 1 7 0"/>',
    server: '<rect x="4" y="3" width="16" height="18" rx="1.5"/><path d="M7 7h6M7 11h6M7 15h2"/>',
    'server-tower': '<rect x="6" y="2.5" width="12" height="19" rx="1.5"/><path d="M9 6h4M9 9h4M9 12h2"/><circle cx="14.5" cy="16.5" r="1"/>',
    'server-rack': '<rect x="3" y="4" width="18" height="16" rx="1.2"/><path d="M3 8h18M3 12h18M3 16h18"/><path d="M6.5 6h2M6.5 10h2M6.5 14h2M6.5 18h2"/>',
    'server-blade': '<rect x="3" y="5" width="18" height="14" rx="1.2"/><path d="M7 5v14M11 5v14M15 5v14M18 5v14"/><path d="M4.5 8h1M8.5 8h1M12.5 8h1"/>',
    'server-database': '<ellipse cx="12" cy="6" rx="6" ry="2.5"/><path d="M6 6v6c0 1.4 2.7 2.5 6 2.5s6-1.1 6-2.5V6"/><path d="M6 12v4c0 1.4 2.7 2.5 6 2.5s6-1.1 6-2.5v-4"/>',
    'server-file': '<path d="M5 4h10l4 4v12H5z"/><path d="M15 4v4h4"/><path d="M8 12h8M8 16h6"/>',
    'server-web': '<circle cx="12" cy="12" r="7"/><path d="M5 12h14M12 5c2.5 2 3.8 4.5 3.8 7S14.5 17 12 19c-2.5-2-3.8-4.5-3.8-7S9.5 7 12 5z"/>',
    'server-dns': '<rect x="4" y="3" width="16" height="18" rx="1.5"/><path d="M7 7h6M7 11h6"/><path d="M16 15l2 2 3-4"/>',
    'server-dhcp': '<rect x="4" y="3" width="16" height="18" rx="1.5"/><path d="M7 7h6M7 11h6"/><path d="M14 15h5M16.5 13v4"/>',
    'server-mail': '<path d="M3 7h18v10H3z"/><path d="M3 8l9 6 9-6"/>',
    'server-cloud': '<path d="M7 17h9a3.5 3.5 0 0 0 0-7 4.5 4.5 0 0 0-8.6.8A3 3 0 0 0 7 17z"/><path d="M9 20h6"/>',
    firewall: '<path d="M4 5h16v14H4z"/><path d="M12 5v14M4 10h16M4 14h16"/>',
    cloud: '<path d="M7 18h10a4 4 0 0 0 0-8 5 5 0 0 0-9.7 1A3.5 3.5 0 0 0 7 18z"/>',
    'wan-router': '<circle cx="12" cy="12" r="7"/><path d="M5 12h14M12 5v14"/><path d="M8 8l8 8M16 8l-8 8"/>',
    'isp-router': '<circle cx="12" cy="12" r="7"/><path d="M9 9l6 6M15 9l-6 6"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>',
    'cellular': '<path d="M7 20V10M12 20V6M17 20V2"/><path d="M4 20h16"/>',
    'satellite': '<path d="M6 7a7 7 0 0 0 10 10"/><path d="M9 4l3 3-4 4-3-3z"/><path d="M14 14l3 3"/><circle cx="17.5" cy="17.5" r="1.5"/>',
    'wan-cloud': '<path d="M7 18h10a4 4 0 0 0 0-8 5 5 0 0 0-9.7 1A3.5 3.5 0 0 0 7 18z"/><path d="M10 10l4 4M14 10l-4 4"/>',
    phone: '<path d="M8 3h8v18H8z"/><path d="M10 17h4"/>',
    printer: '<path d="M7 8V4h10v4M6 17h12v3H6z"/><rect x="4" y="8" width="16" height="9" rx="1.5"/>',
    tv: '<rect x="3" y="5" width="18" height="12" rx="1.5"/><path d="M8 20h8"/>',
    iot: '<circle cx="12" cy="12" r="3"/><path d="M12 5V3M12 21v-2M5 12H3M21 12h-2M7 7 5.5 5.5M18.5 18.5 17 17M17 7l1.5-1.5M5.5 18.5 7 17"/>',
    'iot-sensor': '<circle cx="12" cy="10" r="4"/><path d="M9 14v4h6v-4"/><path d="M10.5 10.5 12 12l2-2"/>',
    'iot-camera': '<rect x="4" y="7" width="11" height="10" rx="2"/><path d="M15 10l5-2v8l-5-2z"/><circle cx="9.5" cy="12" r="2"/>',
    'iot-plc': '<rect x="3" y="4" width="18" height="16" rx="1.5"/><path d="M7 8h2v2H7zM11 8h2v2h-2zM15 8h2v2h-2zM7 13h10"/>',
    'iot-pi': '<rect x="5" y="5" width="14" height="14" rx="1.5"/><circle cx="8.5" cy="8.5" r="1"/><circle cx="15.5" cy="8.5" r="1"/><circle cx="8.5" cy="15.5" r="1"/><circle cx="15.5" cy="15.5" r="1"/><rect x="10" y="10" width="4" height="4" rx=".5"/>',
    'iot-mcu': '<rect x="6" y="6" width="12" height="12" rx="1"/><path d="M9 6V3M12 6V3M15 6V3M9 21v-3M12 21v-3M15 21v-3M6 9H3M6 12H3M6 15H3M21 9h-3M21 12h-3M21 15h-3"/>',
    'iot-gateway': '<rect x="4" y="8" width="16" height="10" rx="1.5"/><path d="M8 8V5M16 8V5M12 5v3"/><circle cx="9" cy="13" r="1"/><path d="M13 13h4"/>',
    'iot-hvac': '<circle cx="12" cy="12" r="7"/><path d="M12 5v14M5 12h14M7.5 7.5l9 9M16.5 7.5l-9 9"/>',
    'iot-meter': '<circle cx="12" cy="12" r="7"/><path d="M12 8v4l3 2"/><path d="M7 18l-1 2M17 18l1 2"/>',
    'iot-appliance': '<rect x="5" y="4" width="14" height="16" rx="1.5"/><circle cx="12" cy="13" r="3.5"/><path d="M8 7h2M12 7h4"/>',
    modem: '<rect x="3" y="8" width="18" height="8" rx="1.5"/><path d="M7 16v2M17 16v2M8 12h.01M11 12h.01"/>',
    'dsl-modem': '<rect x="3" y="8" width="18" height="8" rx="1.5"/><path d="M7 16v2M17 16v2M7 11h2M7 13h2M12 11h.01M15 11h.01M18 11h.01"/>',
    'cable-modem': '<rect x="2.5" y="9" width="19" height="7" rx="3.5"/><path d="M7 12h.01M10 12h.01M13 12h.01M17 12h1"/>',
    hub: '<rect x="2.5" y="7" width="19" height="10" rx="1.5"/><path d="M7 11h.01M10 11h.01M13 11h.01M16 11h.01"/>',
    splitter: '<circle cx="7" cy="12" r="2"/><circle cx="17" cy="7" r="2"/><circle cx="17" cy="17" r="2"/><path d="M9 12h4l2-4M13 12l2 4"/>',
    bridge: '<path d="M3 16h18M5 16V9l7-4 7 4v7M9 16v-3h6v3"/>',
    repeater: '<circle cx="7" cy="12" r="3"/><circle cx="17" cy="12" r="3"/><path d="M10 12h4"/>',
    "wireless-bridge": '<path d="M4 16h6v-5H4zM14 13h6V8h-6z"/><path d="M10 13.5c1.5-1.5 2.5-1.5 4 0M10 10.5c2.5-2.5 4.5-2.5 7 0"/>',
    "wireless-router": '<circle cx="12" cy="13" r="4"/><path d="M12 9V5M9 6l1.5 2M15 6l-1.5 2M6 17h12"/>',
    laptop: '<rect x="4" y="5" width="16" height="10" rx="1.5"/><path d="M2 18h20"/>',
    tablet: '<rect x="6" y="3" width="12" height="18" rx="2"/><path d="M11 18h2"/>',
    smartphone: '<rect x="7" y="3" width="10" height="18" rx="2"/><path d="M10 17h4"/>',
    generic: '<rect x="4" y="4" width="16" height="16" rx="2"/><path d="M8 12h8M12 8v8"/>',
  };
  const PREFIX = {
    host: "PC", switch: "SW", router: "R", ap: "AP", "wifi-client": "WC", wlc: "WLC",
    server: "SRV", firewall: "FW", cloud: "CLD", phone: "PH", printer: "PRN", tv: "TV",
    iot: "IOT", modem: "MDM", hub: "HUB", splitter: "SPL", bridge: "BR", repeater: "RPT",
    "wireless-bridge": "WBR", "wireless-router": "WR", laptop: "LAP", tablet: "TAB",
    smartphone: "PHN", generic: "DEV",
  };
  const ROLE = {
    host: "Host", switch: "Switch", router: "Router", ap: "Access Point",
    "wifi-client": "Wireless Client", wlc: "Wireless Controller", server: "Server",
    firewall: "Firewall", cloud: "WAN Cloud", generic: "Device",
  };

  function glyph(kind) {
    const body = GLYPH[kind] || GLYPH.generic;
    return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;
  }

  function iconForProfile(profile) {
    // Prefer explicit profile icon (distinct device art), then engine kind.
    if (profile.icon && GLYPH[profile.icon]) return profile.icon;
    const kind = profile.engine_kind || profile.device_type || "generic";
    if (GLYPH[kind]) return kind;
    const cat = String(profile.category || "");
    if (cat.startsWith("End")) return "host";
    if (cat.startsWith("Server")) return "server";
    if (cat.startsWith("Router")) return "router";
    if (cat.startsWith("Switch")) return "switch";
    if (cat.startsWith("Wireless")) return "ap";
    if (cat.startsWith("Security")) return "firewall";
    if (cat.startsWith("WAN")) return "cloud";
    if (cat.startsWith("IoT")) return "iot";
    return "generic";
  }

  function glyphForDevice(d) {
    const profile = catalog.devices.find((p) => p.id === d.profile_id);
    if (profile) return glyph(iconForProfile(profile));
    return glyph(GLYPH[d.kind] ? d.kind : "generic");
  }

  function roleForDevice(d) {
    return d.model || ROLE[d.kind] || d.kind || "Device";
  }

  function shortIf(name) {
    return String(name || "")
      .replace("GigabitEthernet", "Gi").replace("FastEthernet", "Fa")
      .replace("TenGigabitEthernet", "Te").replace("Ethernet", "e");
  }

  // --------------------------------------------------------------- state
  let catalog = { categories: [], devices: [] };
  let cableTypes = [];
  let topo = { devices: [], links: [] };

  let selected = null;
  let selectedLinkId = null;
  let mode = "select"; // select | link | delete
  let linkFirst = null;
  let linkFirstIface = null;
  let selectedCableType = "auto";
  let activeCatalogId = null;
  const openCats = new Set(["Routers", "Switches", "End Devices"]);

  const view = { x: 0, y: 0, k: 1 };
  const MIN_K = 0.32, MAX_K = 2.3;

  let dragNode = null;
  let panState = null;
  let justDragged = 0;

  let consoleOpen = [];
  let activeConsole = null;
  const cliHistory = {};
  const cmdHist = {};
  const histPos = {};
  const prompts = {};
  const pendingPrompts = new Set();

  let inspectorTab = "physical";
  let inspectorSeq = 0;
  let hwCache = null; // { name, hw, modules }

  let lastCapture = []; // real engine frames from the most recent run
  let cap = { log: [], rows: [], sel: -1, expr: "" };
  const sim = { state: "ready", timer: null, frames: [], idx: 0 };
  let liveES = null;
  let feedBusy = false;
  let feedFrames = [];
  let toastTimer = null;
  let templatesCache = null;

  const canvasWrap = $("canvasWrap");
  const world = $("world");
  const linksEl = $("links");
  const nodesEl = $("nodes");

  // ----------------------------------------------------------- topology
  function deviceByName(name) {
    return topo.devices.find((d) => d.name === name);
  }

  function ensurePositions() {
    for (const d of topo.devices) {
      if (!d.position || typeof d.position.x !== "number") d.position = { x: 0, y: 0 };
    }
  }

  function linkKey(ln) {
    return ln.id || `${ln.a.device}|${ln.a.interface}|${ln.b.device}|${ln.b.interface}`;
  }

  function firstFreeInterface(name) {
    const d = deviceByName(name);
    if (!d) return null;
    const free = (d.interfaces || []).find((i) => !i.connected && !i.parent);
    return free ? free.name : null;
  }

  function cableClass(cableType) {
    const m = {
      auto: "cable-auto",
      "copper-straight": "cable-straight",
      "copper-cross": "cable-dashed",
      fiber: "cable-fiber",
      "serial-dce": "cable-serial",
      "serial-dte": "cable-serial",
      console: "cable-console",
      wireless: "cable-wireless",
      coaxial: "cable-coax",
      phone: "cable-phone",
      usb: "cable-usb",
    };
    return m[cableType] || "cable-straight";
  }

  async function fetchTopology(inspectorName = null) {
    const q = inspectorName ? `?inspector=${encodeURIComponent(inspectorName)}` : "";
    topo = await api("GET", "/topology" + q);
    ensurePositions();
    // Serverless instances can lose in-memory state. If server came back empty but we have
    // a local autosave for this workspace tab, restore it automatically.
    if ((!topo.devices || topo.devices.length === 0)) {
      const restored = await restoreAutosaveIfNeeded(topo);
      if (restored) {
        // restoreAutosaveIfNeeded already set topo from apply response
        ensurePositions();
      }
    }
  }

  async function reloadTopology({ inspector = true, fit = false } = {}) {
    await fetchTopology(inspector ? selected : null);
    hwCache = null;
    renderAll();
    if (selected && !deviceByName(selected)) {
      selected = null;
      selectedLinkId = null;
      hideConnectionPanel();
    }
    if (fit) scheduleFit();
    if (selected) {
      renderDeviceSummary(selected);
      if (inspector) await refreshInspector(topo.inspector || null);
    } else {
      showInspectorEmpty();
    }
  }

  // ------------------------------------------------------------ rendering
  function renderAll() {
    renderCanvas();
    updateChrome();
    updateConsoleTabs();
  }

  function renderCanvas() {
    ensurePositions();
    renderLinks();
    renderNodes();
    updateHint();
  }

  function renderLinks() {
    linksEl.innerHTML = "";
    for (const ln of topo.links) {
      const a = deviceByName(ln.a.device);
      const b = deviceByName(ln.b.device);
      if (!a || !b) continue;
      const key = linkKey(ln);
      const line = document.createElementNS(SVGNS, "line");
      line.setAttribute("x1", a.position.x);
      line.setAttribute("y1", a.position.y);
      line.setAttribute("x2", b.position.x);
      line.setAttribute("y2", b.position.y);
      line.classList.add("link-line");
      if (!ln.up) line.classList.add("down");
      line.classList.add(cableClass(ln.cable_type || "copper-straight"));
      if (selectedLinkId && key === selectedLinkId) line.classList.add("selected");
      line.dataset.key = key;
      line.dataset.linkId = ln.id || "";
      const title = document.createElementNS(SVGNS, "title");
      title.textContent = `${ln.a.device} ${ln.a.interface} ↔ ${ln.b.device} ${ln.b.interface} (${ln.cable_type || "copper-straight"})`;
      line.appendChild(title);
      line.addEventListener("click", (e) => {
        e.stopPropagation();
        if (mode === "delete" || mode === "wire-delete") {
          deleteLink(ln);
          return;
        }
        showConnectionDetails(ln);
        renderLinks();
      });
      linksEl.appendChild(line);

      for (const p of [a.position, b.position]) {
        const dot = document.createElementNS(SVGNS, "circle");
        dot.setAttribute("cx", p.x);
        dot.setAttribute("cy", p.y);
        dot.setAttribute("r", "2.4");
        dot.setAttribute("class", "link-end" + (ln.up ? "" : " down"));
        linksEl.appendChild(dot);
      }
      addIfLabel(a.position, b.position, ln.a.interface);
      addIfLabel(b.position, a.position, ln.b.interface);
    }
  }

  function addIfLabel(from, to, ifName) {
    const dx = to.x - from.x, dy = to.y - from.y;
    const len = Math.hypot(dx, dy) || 1;
    const off = Math.min(len * 0.34, Math.max(46, len / 2 - 20));
    const t = document.createElementNS(SVGNS, "text");
    t.setAttribute("x", from.x + (dx / len) * off);
    t.setAttribute("y", from.y + (dy / len) * off);
    t.setAttribute("text-anchor", "middle");
    t.setAttribute("class", "if-label");
    t.textContent = shortIf(ifName);
    linksEl.appendChild(t);
  }

  function renderNodes() {
    nodesEl.innerHTML = "";
    for (const d of topo.devices) {
      const el = document.createElement("div");
      el.className = `node kind-${d.kind || "generic"}`;
      el.dataset.name = d.name;
      if (selected === d.name) el.classList.add("selected");
      if (linkFirst === d.name) el.classList.add("linking");
      if (d.powered_on !== false && (d.interfaces || []).some((i) => i.up)) el.classList.add("lit");
      el.style.left = d.position.x + "px";
      el.style.top = d.position.y + "px";
      const ip = (d.interfaces || []).find((i) => i.ip)?.ip || "";
      el.innerHTML =
        `<div class="tile">${glyphForDevice(d)}<span class="led"></span></div>` +
        `<div class="label">${esc(d.hostname || d.name)}</div>` +
        `<div class="model">${esc(roleForDevice(d))}</div>` +
        (ip ? `<div class="ip">${esc(ip)}</div>` : "");
      el.title = `${d.hostname || d.name}${d.model ? " (" + d.model + ")" : ""} — ${roleForDevice(d)}`;
      el.addEventListener("mousedown", (e) => {
        e.stopPropagation();
        startNodeDrag(e, d, el);
      });
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        if (performance.now() - justDragged < 250) return;
        onNodeClick(d, e);
      });
      el.addEventListener("dblclick", (e) => {
        e.stopPropagation();
        if (mode === "select") {
          selectDevice(d.name);
          openConsoleFor(d.name);
        }
      });
      nodesEl.appendChild(el);
    }
  }

  function updateChrome() {
    const n = topo.devices.length, l = topo.links.length;
    $("statusDevices").textContent = `${n} Device${n === 1 ? "" : "s"}`;
    $("statusLinks").textContent = `${l} Link${l === 1 ? "" : "s"}`;
    $("empty").classList.toggle("hidden", n > 0);
    refreshPingSources();
  }

  function updateHint() {
    const hint = $("hint");
    if (!hint) return;
    if (mode === "link") {
      hint.classList.remove("hidden");
      hint.innerHTML = linkFirst
        ? `Source: <b>${esc(linkFirst)}</b>${linkFirstIface ? " / " + esc(shortIf(linkFirstIface)) : ""} — click the destination device.`
        : `Connection mode: <b>${esc(selectedCableLabel())}</b>. Click the source device.`;
    } else if (mode === "wire-delete") {
      hint.classList.remove("hidden");
      hint.textContent = "Remove wire mode: click a cable/wire to remove it (devices stay intact).";
    } else if (mode === "delete") {
      hint.classList.remove("hidden");
      hint.textContent = "Delete mode: click a device or a cable to remove it.";
    } else {
      hint.classList.add("hidden");
    }
  }

  // ------------------------------------------------------------- viewport
  function applyView() {
    world.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.k})`;
    const minor = 24 * view.k;
    const major = 120 * view.k;
    canvasWrap.style.backgroundSize = `${major}px ${major}px, ${major}px ${major}px, ${minor}px ${minor}px, ${minor}px ${minor}px`;
    canvasWrap.style.backgroundPosition =
      `${view.x}px ${view.y}px, ${view.x}px ${view.y}px, ${view.x}px ${view.y}px, ${view.x}px ${view.y}px`;
  }

  function clampZoom(k) {
    return Math.max(MIN_K, Math.min(MAX_K, k));
  }

  function zoomAt(cx, cy, factor) {
    const k2 = clampZoom(view.k * factor);
    if (Math.abs(k2 - view.k) < 0.0001) return;
    const wx = (cx - view.x) / view.k;
    const wy = (cy - view.y) / view.k;
    view.k = k2;
    view.x = cx - wx * k2;
    view.y = cy - wy * k2;
    applyView();
  }

  function scheduleFit() {
    requestAnimationFrame(() => requestAnimationFrame(fitView));
  }

  function fitView() {
    const rect = canvasWrap.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    if (!topo.devices.length) {
      view.x = 0; view.y = 0; view.k = 1;
      applyView();
      return;
    }
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const d of topo.devices) {
      minX = Math.min(minX, d.position.x);
      minY = Math.min(minY, d.position.y);
      maxX = Math.max(maxX, d.position.x);
      maxY = Math.max(maxY, d.position.y);
    }
    const pad = 90;
    minX -= pad; minY -= pad; maxX += pad; maxY += pad;
    const w = Math.max(1, maxX - minX);
    const h = Math.max(1, maxY - minY);
    const k = clampZoom(Math.min((rect.width - 40) / w, (rect.height - 40) / h));
    view.k = k;
    view.x = rect.width / 2 - ((minX + maxX) / 2) * k;
    view.y = rect.height / 2 - ((minY + maxY) / 2) * k;
    applyView();
  }

  // ---------------------------------------------------------- mouse input
  // Coalesce the expensive link SVG rebuilds to one per
  // animation frame. Pointer events can fire faster than the screen refreshes;
  // rebuilding on every event made dragging/panning feel laggy.
  let dragVisualsFrame = 0;
  let panVisualsFrame = 0;
  function scheduleDragVisuals() {
    if (dragVisualsFrame) return;
    dragVisualsFrame = requestAnimationFrame(() => {
      dragVisualsFrame = 0;
      renderLinks();
    });
  }
  function schedulePanVisuals() {
    if (panVisualsFrame) return;
    panVisualsFrame = requestAnimationFrame(() => {
      panVisualsFrame = 0;
      applyView();
    });
  }

  function startNodeDrag(e, d, el) {
    if (e.button !== 0 || mode !== "select") return;
    e.preventDefault();
    dragNode = {
      d, el, moved: false,
      start: { x: e.clientX, y: e.clientY, ox: d.position.x, oy: d.position.y },
    };
  }

  function beginPan(e) {
    if (e.button !== 0) return;
    const target = e.target;
    if (target.closest(".node, #connPanel, #legend, #hint, #empty, .iface-picker, #links")) return;
    e.preventDefault();
    panState = { sx: e.clientX, sy: e.clientY, vx: view.x, vy: view.y, moved: false };
    canvasWrap.classList.add("panning");
  }

  function onWindowMouseMove(e) {
    if (dragNode) {
      const dx = (e.clientX - dragNode.start.x) / view.k;
      const dy = (e.clientY - dragNode.start.y) / view.k;
      if (Math.abs(e.clientX - dragNode.start.x) + Math.abs(e.clientY - dragNode.start.y) > 3) {
        dragNode.moved = true;
      }
      dragNode.d.position.x = Math.max(10, dragNode.start.ox + dx);
      dragNode.d.position.y = Math.max(10, dragNode.start.oy + dy);
      dragNode.el.style.left = dragNode.d.position.x + "px";
      dragNode.el.style.top = dragNode.d.position.y + "px";
      scheduleDragVisuals();
      return;
    }
    if (panState) {
      const dx = e.clientX - panState.sx;
      const dy = e.clientY - panState.sy;
      if (Math.abs(dx) + Math.abs(dy) > 3) panState.moved = true;
      view.x = panState.vx + dx;
      view.y = panState.vy + dy;
      schedulePanVisuals();
    }
  }

  async function onWindowMouseUp() {
    if (dragNode) {
      const node = dragNode;
      dragNode = null;
      if (node.moved) {
        justDragged = performance.now();
        try {
          await api("PATCH", "/positions", {
            name: node.d.name, x: node.d.position.x, y: node.d.position.y,
          });
        } catch (e) {
          alert(e.message);
        }
        await selectDevice(node.d.name);
      }
    }
    if (panState) {
      const p = panState;
      panState = null;
      canvasWrap.classList.remove("panning");
      if (!p.moved) clearSelection();
    }
  }

  canvasWrap.addEventListener("mousedown", beginPan);
  window.addEventListener("mousemove", onWindowMouseMove);
  window.addEventListener("mouseup", () => { onWindowMouseUp().catch((e) => toast(e.message, "err")); });

  canvasWrap.addEventListener("wheel", (e) => {
    e.preventDefault();
    const r = canvasWrap.getBoundingClientRect();
    zoomAt(e.clientX - r.left, e.clientY - r.top, e.deltaY < 0 ? 1.12 : 1 / 1.12);
  }, { passive: false });

  // --------------------------------------------------------- device import
  function nextName(kind) {
    const p = PREFIX[kind] || "DEV";
    const names = new Set(topo.devices.map((d) => d.name));
    let n = 1;
    while (names.has(p + n)) n++;
    return p + n;
  }

  function worldCenterForNew() {
    const r = canvasWrap.getBoundingClientRect();
    const baseX = (r.width / 2 - view.x) / view.k;
    const baseY = (r.height / 2 - view.y) / view.k;
    const spots = [[0, 0], [-160, -90], [160, -90], [-160, 90], [160, 90],
      [0, -180], [0, 180], [-300, 0], [300, 0], [-300, -180], [300, 180]];
    for (const [dx, dy] of spots) {
      const x = Math.max(60, baseX - 120 + dx);
      const y = Math.max(60, baseY - 40 + dy);
      const free = !(topo.devices || []).some((d) =>
        Math.hypot(d.position.x - x, d.position.y - y) < 120);
      if (free) return { x, y };
    }
    return { x: Math.max(60, baseX - 120), y: Math.max(60, baseY - 40) };
  }

  async function addDeviceFromProfile(profileId, kind, x, y) {
    const prof = catalog.devices.find((d) => d.id === profileId);
    if (!prof) {
      toast("That device profile is not in the catalogue.", "err");
      return;
    }
    const kindFinal = prof.engine_kind || kind || "generic";
    const name = nextName(kindFinal);
    const pos = typeof x === "number" && typeof y === "number" ? { x, y } : worldCenterForNew();
    try {
      topo = await api("POST", "/devices", { profile_id: profileId, name, x: pos.x, y: pos.y });
      // positions already in topo
      hwCache = null;
      selected = name;
      selectedLinkId = null;
      hideConnectionPanel();
      renderAll();
      renderDeviceSummary(name);
      setInspectorTab("physical");
      await refreshInspector();
      ensurePrompt(name);
      toast(`${name} (${prof.model}) added to the canvas.`, "ok");
    } catch (e) {
      alert(e.message);
    }
  }

  // ------------------------------------------------------------ catalogue
  async function loadCatalog() {
    try {
      catalog = await api("GET", "/catalog/devices");
      if ((!catalog.categories || !catalog.categories.length) && Array.isArray(catalog.devices)) {
        const by = {};
        for (const d of catalog.devices) (by[d.category] ||= []).push(d);
        catalog.categories = Object.keys(by).map((name) => ({ name, devices: by[name] }));
      }
    } catch (e) {
      catalog = { categories: [], devices: [] };
      toast("Catalogue failed to load: " + e.message, "err");
    }
    renderCatalog();
  }

  function renderCatalog() {
    const list = $("catalogList");
    const q = ($("catalogSearch").value || "").trim().toLowerCase();
    list.innerHTML = "";
    let shown = 0;

    for (const cat of catalog.categories || []) {
      const devices = (cat.devices || []).filter((d) => {
        if (!q) return true;
        return `${d.model} ${d.display_name} ${d.id} ${d.device_type} ${d.category}`.toLowerCase().includes(q);
      });
      if (!devices.length) continue;
      shown += devices.length;

      const section = document.createElement("div");
      section.className = "catalog-cat";
      if (!q && !openCats.has(cat.name)) section.classList.add("collapsed");

      const head = document.createElement("button");
      head.type = "button";
      head.className = "cat-head";
      head.innerHTML =
        `<svg class="chev" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 9l6 6 6-6"/></svg>` +
        `<span class="cat-name">${esc(cat.name)}</span><span class="count">${devices.length}</span>`;
      head.addEventListener("click", () => {
        const collapsed = section.classList.toggle("collapsed");
        if (collapsed) openCats.delete(cat.name);
        else openCats.add(cat.name);
      });
      section.appendChild(head);

      const grid = document.createElement("div");
      grid.className = "cat-grid";
      for (const d of devices) {
        const item = document.createElement("div");
        item.className = "catalog-item" + (activeCatalogId === d.id ? " selected" : "");
        item.draggable = true;
        item.tabIndex = 0;
        item.dataset.profileId = d.id;
        item.title = `${d.display_name} (${d.model})\n${d.category} · ${d.device_type}\nDrag onto the canvas or double-click to add.`;
        item.innerHTML =
          `<div class="catalog-icon">${glyph(iconForProfile(d))}</div>` +
          `<div class="catalog-name">${esc(d.model)}</div>`;
        item.addEventListener("click", () => {
          activeCatalogId = d.id;
          list.querySelectorAll(".catalog-item.selected").forEach((n) => n.classList.remove("selected"));
          item.classList.add("selected");
          toast(`${d.model} selected — drag it onto the canvas or double-click to add.`);
        });
        item.addEventListener("dblclick", () => addDeviceFromProfile(d.id, d.engine_kind || "host"));
        item.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            addDeviceFromProfile(d.id, d.engine_kind || "host");
          }
        });
        item.addEventListener("dragstart", (e) => {
          if (!e.dataTransfer) return;
          e.dataTransfer.setData("text/plain", JSON.stringify({ profile_id: d.id, kind: d.engine_kind || "host" }));
          e.dataTransfer.setData("application/x-netsim-device", d.id);
          e.dataTransfer.effectAllowed = "copy";
          closeMenus();
        });
        grid.appendChild(item);
      }
      section.appendChild(grid);
      list.appendChild(section);
    }

    if (!shown) {
      list.innerHTML = `<div class="catalog-loading">No devices match ${q ? `“${esc(q)}”` : "the catalogue filter"}.</div>`;
    }
  }

  $("catalogSearch").addEventListener("input", renderCatalog);

  function buildAddDeviceMenu() {
    const menu = $("addDeviceMenu");
    menu.innerHTML = "";
    const wanted = ["cisco-2911", "cisco-2960-24tt", "pc-pt", "server-pt", "accesspoint-pt", "cisco-3560-24ps"];
    let picks = wanted.map((id) => catalog.devices.find((d) => d.id === id)).filter(Boolean);
    if (!picks.length) picks = catalog.devices.slice(0, 6);
    const label = document.createElement("div");
    label.className = "menu-label";
    label.textContent = "Popular devices";
    menu.appendChild(label);
    for (const prof of picks) {
      const b = document.createElement("button");
      b.type = "button";
      b.innerHTML = `<span class="menu-ic">${glyph(iconForProfile(prof))}</span>` +
        `<span>${esc(prof.model)}<br><small style="color:var(--text-3);font-size:9px">${esc(prof.category)}</small></span>`;
      b.addEventListener("click", () => {
        menu.classList.add("hidden");
        addDeviceFromProfile(prof.id, prof.engine_kind || "host");
      });
      menu.appendChild(b);
    }
    const sep = document.createElement("div");
    sep.className = "menu-sep";
    menu.appendChild(sep);
    const browse = document.createElement("button");
    browse.type = "button";
    browse.textContent = "Browse full catalogue…";
    browse.addEventListener("click", () => {
      menu.classList.add("hidden");
      $("catalogSearch").focus();
    });
    menu.appendChild(browse);
  }

  $("addDeviceBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    const menu = $("addDeviceMenu");
    if (menu.classList.contains("hidden")) buildAddDeviceMenu();
    menu.classList.toggle("hidden");
    closeMenus(menu);
  });

  // ------------------------------------------------ drag from catalogue
  canvasWrap.addEventListener("dragover", (e) => {
    if (e.dataTransfer?.types?.includes("application/x-netsim-device") || e.dataTransfer?.types?.includes("text/plain")) {
      e.preventDefault();
      canvasWrap.classList.add("drop-target");
    }
  });
  canvasWrap.addEventListener("dragleave", () => canvasWrap.classList.remove("drop-target"));
  canvasWrap.addEventListener("drop", (e) => {
    e.preventDefault();
    canvasWrap.classList.remove("drop-target");
    let profileId = e.dataTransfer?.getData("application/x-netsim-device") || "";
    let kind = "host";
    const raw = e.dataTransfer?.getData("text/plain") || "";
    try {
      const obj = JSON.parse(raw);
      if (obj && obj.profile_id) {
        profileId = obj.profile_id;
        kind = obj.kind || "host";
      }
    } catch { /* plain id */ }
    if (!profileId) profileId = raw;
    if (!profileId) return;
    const prof = catalog.devices.find((d) => d.id === profileId);
    if (!prof) {
      toast("Unknown device profile.", "err");
      return;
    }
    const r = canvasWrap.getBoundingClientRect();
    const x = Math.max(40, (e.clientX - r.left - view.x) / view.k);
    const y = Math.max(40, (e.clientY - r.top - view.y) / view.k);
    addDeviceFromProfile(profileId, prof.engine_kind || kind, x, y);
  });

  // --------------------------------------------------------- selection
  async function selectDevice(name) {
    const d = deviceByName(name);
    if (!d) return;
    selected = name;
    selectedLinkId = null;
    hideConnectionPanel();
    renderAll();
    renderDeviceSummary(name);
    showInspectorPane();
    await refreshInspector();
    ensurePrompt(name);
  }

  function clearSelection() {
    if (!selected && selectedLinkId === null) return;
    selected = null;
    selectedLinkId = null;
    hideConnectionPanel();
    renderAll();
    showInspectorEmpty();
  }

  function onNodeClick(d, evt) {
    if (mode === "wire-delete") {
      toast("Remove wire mode: click a cable/wire, not a device.");
      return;
    }
    if (mode === "delete") {
      deleteDevice(d.name);
      return;
    }
    if (mode === "link") {
      handleLinkClick(d, evt).catch((e) => toast(e.message, "err"));
      return;
    }
    selectDevice(d.name);
  }

  // --------------------------------------------------------- connections
  async function handleLinkClick(d, evt) {
    const dev = deviceByName(d.name);
    if (!dev) return;
    if (!linkFirst) {
      const free = (dev.interfaces || []).filter((i) => !i.connected && !i.parent);
      if (!free.length) {
        toast(`${d.name} has no free interfaces.`, "err");
        return;
      }
      if (selectedCableType === "auto") {
        linkFirst = d.name;
        linkFirstIface = null;
        renderAll();
        return;
      }
      const choice = await pickInterface(
        free.map((i) => ({ interface: i.name, meta: i.port_kind || "free" })),
        `${d.name}: select source interface`, evt
      );
      if (!choice) return;
      linkFirst = d.name;
      linkFirstIface = choice.interface;
      renderAll();
      return;
    }
    if (linkFirst === d.name) {
      linkFirst = null;
      linkFirstIface = null;
      renderAll();
      return;
    }
    try {
      let res;
      if (selectedCableType === "auto") {
        res = await api("POST", "/links/auto", { dev_a: linkFirst, dev_b: d.name, cable_type: "auto" });
      } else {
        const srcIf = linkFirstIface || firstFreeInterface(linkFirst);
        if (!srcIf) {
          alert("No free source interface.");
          return;
        }
        const compat = await api("POST", "/links/compatible", {
          dev_a: linkFirst, if_a: srcIf, dev_b: d.name, cable_type: selectedCableType,
        });
        const options = (compat.options || []).map((o) => ({
          interface: o.interface, meta: o.cable_type || selectedCableType,
        }));
        if (!options.length) {
          alert(`No compatible interface on ${d.name} for selected cable.`);
          return;
        }
        const choice = await pickInterface(options, `${d.name}: select destination interface`, evt);
        if (!choice) return;
        res = await api("POST", "/links", {
          dev_a: linkFirst, if_a: srcIf, dev_b: d.name, if_b: choice.interface, cable_type: selectedCableType,
        });
      }
      topo = res.topology || topo;
      // positions already in topo
      selectedLinkId = res.link?.id || null;
      const src = linkFirst, dst = d.name;
      linkFirst = null;
      linkFirstIface = null;
      setMode("none");
      renderAll();
      showConnectionDetailsByKey(selectedLinkId);
      toast(`Connected ${src} -> ${dst}.`, "ok");
      if (selected) await refreshInspector();
    } catch (e) {
      alert(e.message);
      linkFirst = null;
      linkFirstIface = null;
      setMode("none");
    }
  }

  function showConnectionDetailsByKey(key) {
    const ln = topo.links.find((l) => linkKey(l) === key || l.id === key);
    if (ln) showConnectionDetails(ln);
  }

  function showConnectionDetails(ln) {
    selectedLinkId = linkKey(ln);
    const a = deviceByName(ln.a.device), b = deviceByName(ln.b.device);
    const aIf = a?.interfaces?.find((i) => i.name === ln.a.interface);
    const bIf = b?.interfaces?.find((i) => i.name === ln.b.interface);
    document.getElementById("connPanelBody").textContent =
      `Cable: ${ln.cable_type || "copper-straight"}\n` +
      `A: ${ln.a.device} / ${ln.a.interface}  (${aIf?.up ? "up" : "down"}${aIf?.enabled === false ? ", admin down" : ""})\n` +
      `B: ${ln.b.device} / ${ln.b.interface}  (${bIf?.up ? "up" : "down"}${bIf?.enabled === false ? ", admin down" : ""})\n` +
      `Link: ${ln.up ? "UP" : "DOWN"}\n` +
      `ID: ${ln.id || "(legacy link)"}`;
    $("connDeleteBtn").disabled = false;
    $("connDeleteBtn").onclick = () => deleteLink(ln);
    $("connPanel").classList.remove("hidden");
    renderLinks();
  }

  function hideConnectionPanel() {
    const p = $("connPanel");
    if (p) p.classList.add("hidden");
  }

  $("connPanelClose").addEventListener("click", () => {
    selectedLinkId = null;
    hideConnectionPanel();
    renderLinks();
  });

  async function deleteLink(ln) {
    try {
      const res = await api("POST", "/links/delete", ln.id
        ? { link_id: ln.id }
        : { dev_a: ln.a.device, if_a: ln.a.interface, dev_b: ln.b.device, if_b: ln.b.interface });
      topo = res.topology || await api("GET", "/topology");
      // positions already in topo
      selectedLinkId = null;
      hideConnectionPanel();
      hwCache = null;
      setMode("none");
      renderAll();
      toast("Connection removed.", "ok");
      if (selected) await refreshInspector();
    } catch (e) {
      alert(e.message);
    }
  }

  async function deleteDevice(name) {
    if (!confirm(`Delete ${name} and its connections?`)) return;
    try {
      topo = await api("DELETE", "/devices/" + encodeURIComponent(name));
      // positions already in topo
      hwCache = null;
      if (selected === name) {
        selected = null;
        showInspectorEmpty();
      }
      const idx = consoleOpen.indexOf(name);
      if (idx >= 0) consoleOpen.splice(idx, 1);
      if (activeConsole === name) activeConsole = consoleOpen[0] || null;
      delete cliHistory[name];
      delete cmdHist[name];
      delete prompts[name];
      selectedLinkId = null;
      hideConnectionPanel();
      setMode("none");
      renderAll();
      toast(`${name} deleted.`, "ok");
    } catch (e) {
      alert(e.message);
    }
  }

  // ------------------------------------------------------ interface picker
  let ifacePickerDone = null;

  function hideIfacePicker(value = null) {
    const el = $("ifacePicker");
    if (el) el.remove();
    if (ifacePickerDone) {
      const done = ifacePickerDone;
      ifacePickerDone = null;
      done(value);
    }
  }

  function pickInterface(options, title, anchorEvt) {
    hideIfacePicker(null);
    return new Promise((resolve) => {
      const picker = document.createElement("div");
      picker.id = "ifacePicker";
      picker.className = "iface-picker";
      const rect = canvasWrap.getBoundingClientRect();
      const left = Math.max(8, Math.min(rect.width - 260, (anchorEvt?.clientX || rect.left + 120) - rect.left));
      const top = Math.max(8, Math.min(rect.height - 140, (anchorEvt?.clientY || rect.top + 120) - rect.top));
      picker.style.left = left + "px";
      picker.style.top = top + "px";
      picker.innerHTML = `<div class="iface-picker-title">${esc(title)}</div>`;
      if (!options.length) {
        const empty = document.createElement("div");
        empty.className = "muted";
        empty.textContent = "No compatible available interfaces.";
        picker.appendChild(empty);
      }
      for (const opt of options) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.innerHTML = `<span>${esc(opt.interface)}</span><span class="meta">${esc(opt.meta || "")}</span>`;
        btn.addEventListener("click", () => hideIfacePicker(opt));
        picker.appendChild(btn);
      }
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "ghost";
      cancel.style.marginTop = "6px";
      cancel.textContent = "Cancel";
      cancel.addEventListener("click", () => hideIfacePicker(null));
      picker.appendChild(cancel);
      ifacePickerDone = resolve;
      canvasWrap.appendChild(picker);
    });
  }

  function selectedCableLabel() {
    const sel = $("cableTypeSelect");
    return sel?.options?.[sel.selectedIndex]?.textContent || selectedCableType || "Auto";
  }

  // ---------------------------------------------------------------- modes
  function setMode(next) {
    mode = next === 'select' ? 'none' : next;
    linkFirst = null;
    linkFirstIface = null;
    hideIfacePicker(null);
    if (typeof closeMenus === 'function') closeMenus();
    document.getElementById("linkBtn")?.classList.toggle("active", mode === "link");
    document.getElementById("removeWireBtn")?.classList.toggle("active", mode === "wire-delete");
    document.getElementById("deleteBtn")?.classList.toggle("active", mode === "delete");
    const hint = document.getElementById('hint');
    if (hint) {
      if (mode === 'link') hint.innerHTML = `Connection mode: <b>${esc(selectedCableLabel())}</b>. Click source device, pick interface, then destination device/interface.`;
      else if (mode === 'wire-delete') hint.innerHTML = `Remove wire mode: click any cable/wire to remove it (devices stay intact).`;
      else if (mode === 'delete') hint.innerHTML = `Delete mode: click a device or a connection to remove it.`;
      else hint.innerHTML = `Choose a cable type, click <b>Connect</b>, then pick source device/interface and destination device/interface. Auto mode picks compatible interfaces.`;
    }
    renderAll();
  }

  function closeMenus(except = null) {
    for (const id of ["addDeviceMenu", "filtersMenu"]) {
      const menu = $(id);
      if (menu && menu !== except) menu.classList.add("hidden");
    }
    const picker = $("consolePicker");
    if (picker && picker !== except) picker.remove();
  }

  document.getElementById("selectBtn")?.addEventListener("click", () => setMode("none"));
  document.getElementById("linkBtn")?.addEventListener("click", () => setMode(mode === "link" ? "none" : "link"));
  $("removeWireBtn").addEventListener("click", () => setMode(mode === "wire-delete" ? "none" : "wire-delete"));
  $("deleteBtn").addEventListener("click", () => setMode(mode === "delete" ? "select" : "delete"));
  $("cableTypeSelect").addEventListener("change", (e) => {
    selectedCableType = e.target.value || "auto";
    if (mode === "link") setMode("link");
  });

  $("zoomInBtn").addEventListener("click", () => {
    const r = canvasWrap.getBoundingClientRect();
    zoomAt(r.width / 2, r.height / 2, 1.2);
  });
  $("zoomOutBtn").addEventListener("click", () => {
    const r = canvasWrap.getBoundingClientRect();
    zoomAt(r.width / 2, r.height / 2, 1 / 1.2);
  });
  $("fitBtn").addEventListener("click", fitView);
  $("clearBtn").addEventListener("click", clearCanvas);

  async function clearCanvas() {
    if (!confirm("Clear the entire topology?")) return;
    try {
      const t = await api("POST", "/reset");
      resetRuntimeForWorkspace(t);
      scheduleFit();
      toast("Canvas cleared.", "ok");
    } catch (e) {
      alert(e.message);
    }
  }

  // ------------------------------------------------------------- inspector
  function showInspectorPane() {
    $("inspectorEmpty").classList.add("hidden");
    $("inspector").classList.remove("hidden");
  }

  function showInspectorEmpty() {
    inspectorSeq++;
    hwCache = null;
    $("inspector").classList.add("hidden");
    $("inspectorEmpty").classList.remove("hidden");
  }

  function renderDeviceSummary(name) {
    const d = deviceByName(name);
    if (!d) return;
    const profile = catalog.devices.find((p) => p.id === d.profile_id);
    $("devIcon").innerHTML = glyphForDevice(d);
    $("devName").textContent = d.hostname || d.name;
    $("devModel").textContent = `${d.model || (profile?.model) || ROLE[d.kind] || "Device"}${profile?.display_name && profile.display_name !== d.model ? " · " + profile.display_name : ""}`;
    const up = (d.interfaces || []).filter((i) => i.up).length;
    const total = (d.interfaces || []).length;
    const st = $("devStatus");
    const off = d.powered_on === false;
    st.classList.toggle("down", off || up === 0);
    st.innerHTML = `<span class="led"></span><span>${off ? "Powered off" : `${up}/${total} interfaces up`}</span>`;
  }

  function updateSummaryFromHardware(hw) {
    const d = hw.device || {};
    const off = !hw.power_on;
    const up = (hw.interfaces || []).filter((i) => i.up).length;
    const total = (hw.interfaces || []).length;
    const st = $("devStatus");
    st.classList.toggle("down", off || up === 0);
    st.innerHTML = `<span class="led"></span><span>${off ? "Powered off" : `${up}/${total} interfaces up`}</span>`;
    if (d.hostname) $("devName").textContent = d.hostname;
  }

  async function renderServicesTab() {
    const host = $("servicesBody");
    if (!host) return;
    const d = deviceByName(selected);
    if (!d) { host.innerHTML = '<div class="muted">Select a device.</div>'; return; }
    if (d.kind !== "host") { host.innerHTML = '<div class="muted">Services are available for host/server devices.</div>'; return; }
    try {
      const data = await api("GET", `/devices/${encodeURIComponent(selected)}/services`);
      const svc = data.services || {};
      const dns = svc.dns || {enabled:false, records:[]};
      const dhcp = svc.dhcp || {enabled:false, pools:[]};
      const http = svc.http || {enabled:false, pages:[{path:'/', content:'<h1>NetLab Server</h1>'}]};
      const recs = (dns.records||[]).map(r=>`${r.name||''} ${r.ip||''}`).join('\n');
      const pool = (dhcp.pools||[])[0] || {name:'LAN',network:'192.168.1.0',mask:'255.255.255.0',gateway:'192.168.1.1',dns:'8.8.8.8',start:'192.168.1.100',end:'192.168.1.200'};
      const page = (http.pages||[])[0] || {path:'/', content:'<h1>NetLab Server</h1>'};
      const recs2 = (dns.records||[]).map(r=>`${r.name||''} ${(r.type||'A')} ${(r.ip||r.value||'')}`).join('\n');
      host.innerHTML = `
        <div class="svc-card">
          <label><input type="checkbox" id="svcDhcpOn" ${dhcp.enabled?'checked':''}/> DHCP Service</label>
          <div class="field-grid">
            <label class="field">Pool name<input id="svcDhcpName" value="${esc(pool.name||'LAN')}"/></label>
            <label class="field">Network<input id="svcDhcpNet" value="${esc(pool.network||'')}"/></label>
            <label class="field">Mask<input id="svcDhcpMask" value="${esc(pool.mask||'255.255.255.0')}"/></label>
            <label class="field">Gateway<input id="svcDhcpGw" value="${esc(pool.gateway||'')}"/></label>
            <label class="field">DNS<input id="svcDhcpDns" value="${esc(pool.dns||'')}"/></label>
            <label class="field">Start IP<input id="svcDhcpStart" value="${esc(pool.start||'')}"/></label>
            <label class="field">End IP<input id="svcDhcpEnd" value="${esc(pool.end||'')}"/></label>
          </div>
        </div>
        <div class="svc-card" style="margin-top:10px;">
          <label><input type="checkbox" id="svcDnsOn" ${dns.enabled?'checked':''}/> DNS Service</label>
          <label class="field">Records (one per line: name type value) <small>A/AAAA/CNAME</small><textarea id="svcDnsRecs" rows="5" style="width:100%">${esc(recs2)}</textarea></label>
        </div>
        <div class="svc-card" style="margin-top:10px;">
          <label><input type="checkbox" id="svcHttpOn" ${http.enabled?'checked':''}/> HTTP Service</label>
          <label class="field">Page path<input id="svcHttpPath" value="${esc(page.path||'/')}"/></label>
          <label class="field">HTML content<textarea id="svcHttpBody" rows="5" style="width:100%">${esc(page.content||'')}</textarea></label>
        </div>
        <div class="svc-card" style="margin-top:10px;">
          <label><input type="checkbox" id="svcFtpOn" ${(svc.ftp||{}).enabled?'checked':''}/> FTP</label>
          <label><input type="checkbox" id="svcTftpOn" ${(svc.tftp||{}).enabled?'checked':''}/> TFTP</label>
          <label><input type="checkbox" id="svcNtpOn" ${(svc.ntp||{}).enabled?'checked':''}/> NTP</label>
          <label><input type="checkbox" id="svcSyslogOn" ${(svc.syslog||{}).enabled?'checked':''}/> Syslog</label>
          <label><input type="checkbox" id="svcSmtpOn" ${(svc.smtp||{}).enabled?'checked':''}/> SMTP</label>
          <label><input type="checkbox" id="svcPop3On" ${(svc.pop3||{}).enabled?'checked':''}/> POP3</label>
          <label><input type="checkbox" id="svcAaaOn" ${(svc.aaa||{}).enabled?'checked':''}/> AAA</label>
          <label><input type="checkbox" id="svcSshOn" ${(svc.ssh||{}).enabled?'checked':''}/> SSH</label>
          <div class="row" style="gap:6px;margin-top:8px;flex-wrap:wrap;">
            <button class="btn" type="button" id="svcNtpTestBtn">Test NTP</button>
            <button class="btn" type="button" id="svcSyslogTestBtn">Test Syslog</button>
          </div>
        </div>
        <button class="btn btn-primary block" type="button" id="svcSaveBtn" style="margin-top:10px;">Save services</button>
        <pre id="svcResult" class="cfg-result" style="margin-top:8px;"></pre>`;
      $("svcSaveBtn").onclick = async () => {
        const records = $("svcDnsRecs").value.split(/\n+/).map(l=>l.trim()).filter(Boolean).map(l=>{ const parts=l.split(/\s+/); if(parts.length===2) return {name:parts[0],type:'A',ip:parts[1]}; return {name:parts[0],type:(parts[1]||'A').toUpperCase(),ip:parts[2]||'',value:parts[2]||''}; }).filter(r=>r.name&&(r.ip||r.value));
        const body = { services: {
          dhcp: { enabled: $("svcDhcpOn").checked, pools: [{name:$("svcDhcpName").value.trim()||'LAN', network:$("svcDhcpNet").value.trim(), mask:$("svcDhcpMask").value.trim()||'255.255.255.0', gateway:$("svcDhcpGw").value.trim(), dns:$("svcDhcpDns").value.trim(), start:$("svcDhcpStart").value.trim(), end:$("svcDhcpEnd").value.trim()}]},
          dns: { enabled: $("svcDnsOn").checked, records },
          http: { enabled: $("svcHttpOn").checked, pages: [{path:$("svcHttpPath").value.trim()||'/', content:$("svcHttpBody").value}] },
          ftp: { enabled: $("svcFtpOn").checked, files: (svc.ftp&&svc.ftp.files)||['readme.txt'] },
          tftp: { enabled: $("svcTftpOn").checked, files: (svc.tftp&&svc.tftp.files)||['config.txt'] },
          ntp: { enabled: $("svcNtpOn").checked, stratum: (svc.ntp&&svc.ntp.stratum)||8 },
          syslog: { enabled: $("svcSyslogOn").checked, logs: (svc.syslog&&svc.syslog.logs)||[] },
          smtp: { enabled: $("svcSmtpOn").checked, domain: (svc.smtp&&svc.smtp.domain)||'lab.local', users: (svc.smtp&&svc.smtp.users)||[] },
          pop3: { enabled: $("svcPop3On").checked },
          aaa: { enabled: $("svcAaaOn").checked, users: (svc.aaa&&svc.aaa.users)||[] },
          ssh: { enabled: $("svcSshOn").checked },
        }};
        try {
          await api("POST", `/devices/${encodeURIComponent(selected)}/services`, body);
          $("svcResult").textContent = "Saved. Services updated.";
          toast("Services saved.", "ok");
        } catch(e) { $("svcResult").textContent = "Error: " + e.message; toast(e.message, "err"); }
      };
      $("svcNtpTestBtn").onclick = async () => { try { const r=await api('POST','/services/action',{device:selected,action:'ntp'}); $("svcResult").textContent=JSON.stringify(r,null,2);} catch(e){$("svcResult").textContent=e.message;} };
      $("svcSyslogTestBtn").onclick = async () => { try { const r=await api('POST','/services/action',{device:selected,action:'syslog',message:'Test syslog from desktop'}); $("svcResult").textContent=JSON.stringify(r,null,2);} catch(e){$("svcResult").textContent=e.message;} };
    } catch (e) {
      host.innerHTML = `<div class="muted">Failed to load services: ${esc(e.message)}</div>`;
    }
  }

  async function renderDesktopTab() {
    const out = $("deskOut");
    const d = deviceByName(selected);
    if (!d) { if (out) out.textContent = "Select a device."; return; }
    let extra = '';
    if (d.kind === 'host') {
      try {
        const s = await api('GET', `/devices/${encodeURIComponent(selected)}/services`);
        const svc = s.services || {};
        const on = Object.entries(svc).filter(([k,v])=>v && v.enabled).map(([k])=>k.toUpperCase());
        extra = `\nServices ON: ${on.join(', ') || 'none'}`;
      } catch {}
    }
    if (out) out.textContent = `Desktop for ${d.hostname || d.name} (${d.kind}).${extra}\nUse apps below.`;
  }

  async function refreshInspector(embedded = null) {
    if (!selected) {
      showInspectorEmpty();
      return;
    }
    const name = selected;
    const seq = ++inspectorSeq;
    showInspectorPane();
    renderDeviceSummary(name);
    try {
      let hw, modules, prompt;
      try {
        // Reuse the payload that came with the topology fetch when available;
        // otherwise one round-trip for hardware + modules + CLI prompt.
        const data = embedded || await api("GET", `/devices/${encodeURIComponent(name)}/inspector`);
        hw = data.hardware;
        modules = data.modules || [];
        prompt = data.prompt;
      } catch (e) {
        // Fallback for an older backend that lacks the consolidated endpoint.
        if (!/not found/i.test(String(e?.message || e))) throw e;
        const [hwRes, mods] = await Promise.all([
          api("GET", `/devices/${encodeURIComponent(name)}/hardware`),
          api("GET", `/devices/${encodeURIComponent(name)}/modules/compatible`).catch(() => ({ modules: [] })),
        ]);
        hw = hwRes;
        modules = mods.modules || [];
      }
      if (seq !== inspectorSeq || selected !== name) return;
      hwCache = { name, hw, modules };
      if (prompt !== undefined) prompts[name] = prompt;
      updateSummaryFromHardware(hw);
      renderPhysical();
      populateConfigForm();
      renderInfoTab();
      renderSideTerminal();
      if (prompt !== undefined) updatePromptUI(name);
      else ensurePrompt(name);
    } catch (e) {
      if (seq !== inspectorSeq) return;
      const msg = String(e?.message || e || "");
      if (msg.toLowerCase().includes("no such device")) {
        // stale local UI selection after serverless workspace reset/cold start
        try { await fetchTopology(); } catch {}
        if (!deviceByName(name)) {
          selected = null;
          hwCache = null;
          showInspectorEmpty();
          renderAll();
          toast("Workspace was reset on server. Select a device again.", "err");
          return;
        }
      }
      console.warn("inspector", e);
    }
  }

  // ------------------------------------------------------------- physical
  function chassisSvg(hw) {
    const d = hw.device || {};
    const p = hw.profile || {};
    const ifs = hw.interfaces || [];
    const built = ifs.filter((i) => !i.slot_name);
    const slots = hw.slots || [];
    const on = !!hw.power_on;
    const W = 306;
    const shown = built.slice(0, 24);
    const perRow = Math.min(8, Math.max(1, shown.length));
    const withLabels = shown.length <= 8;
    const portW = 22, portH = 13, stepX = 34, gridTop = 62;
    const stepY = withLabels ? 26 : 19;
    const rows = Math.ceil(shown.length / perRow);
    let ports = "";
    shown.forEach((i, idx) => {
      const row = Math.floor(idx / perRow);
      const col = idx % perRow;
      const x = 20 + col * stepX;
      const y = gridTop + row * stepY;
      const fill = !on ? "#253B4E" : i.up ? "#17A86A" : i.enabled ? "#1D5C86" : "#33506A";
      ports += `<rect class="hw-port" data-iface="${esc(i.name)}" x="${x}" y="${y}" width="${portW}" height="${portH}" rx="2" fill="${fill}" stroke="#2C6E9E" stroke-width=".8">` +
        `<title>${esc(i.name)} — ${i.up ? "up" : "down"}${i.connected ? " · cabled" : ""}${i.ip ? " · " + esc(i.ip) : ""}</title></rect>`;
      if (withLabels) {
        ports += `<text x="${x + portW / 2}" y="${y + portH + 10}" text-anchor="middle" fill="#7FA7C4" font-size="8.5">${esc(shortIf(i.name))}</text>`;
      }
    });
    if (!built.length) {
      ports = `<text x="20" y="${gridTop + 12}" fill="#7FA7C4" font-size="9">No built-in ports</text>`;
    }

    const dividerY = gridTop + Math.max(1, rows) * stepY + (withLabels ? 4 : 0);
    const slotShown = slots.slice(0, 4);
    let slotSvg = "";
    if (slotShown.length) {
      const boxW = 126, boxH = 30;
      slotShown.forEach((s, idx) => {
        const x = 20 + (idx % 2) * 134;
        const y = dividerY + 16 + Math.floor(idx / 2) * 34;
        const occ = !!s.installed_module;
        const label = occ ? String(s.installed_module).slice(0, 20) : "empty";
        slotSvg += `<rect x="${x}" y="${y}" width="${boxW}" height="${boxH}" rx="3" fill="${occ ? "#14507E" : "#0A243C"}" stroke="#2C6E9E" stroke-width=".8"/>`;
        slotSvg += `<text x="${x + 7}" y="${y + 12}" fill="#A8C2DC" font-size="8.5">${esc(s.name)}</text>`;
        slotSvg += `<text x="${x + 7}" y="${y + 24}" fill="${occ ? "#7FE0B0" : "#5F7F9C"}" font-size="8">${esc(label)}</text>`;
      });
      if (slots.length > slotShown.length) {
        slotSvg += `<text x="282" y="${dividerY + 26}" text-anchor="end" fill="#7FA7C4" font-size="8">+${slots.length - slotShown.length}</text>`;
      }
    } else {
      slotSvg = `<text x="20" y="${dividerY + 22}" fill="#5F7F9C" font-size="8.5">No expansion slots on this model</text>`;
    }
    const slotRows = Math.max(1, Math.ceil(slotShown.length / 2));
    const H = slotShown.length ? dividerY + 16 + slotRows * 34 + 6 : dividerY + 30;

    const pwr = on ? "#00D878" : "#48627A";
    const pwrText = on ? "#BFE6D4" : "#7FA7C4";
    const kindLabel = { router: "Router", switch: "Switch", host: "Host", ap: "Access Point",
      wlc: "Wireless LAN Controller", "wifi-client": "Wireless Client" }[d.kind] || "";
    const cat = p.category && p.category !== "Unknown" ? p.category : kindLabel;
    const modelSub = p.display_name && p.display_name !== (d.model || d.name) ? p.display_name : "";
    const subtitle = [cat, modelSub].filter(Boolean).join(" · ") || "Device";
    return `<svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="${esc(d.model || d.name || "Device")} front panel">
      <defs>
        <linearGradient id="hwBody" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stop-color="#0D3255"/><stop offset="1" stop-color="#071C33"/>
        </linearGradient>
      </defs>
      <rect x="2" y="2" width="${W - 4}" height="${H - 4}" rx="7" fill="url(#hwBody)" stroke="#2B638F"/>
      <text x="18" y="21" fill="#F1F6FC" font-size="12.5" font-weight="700">${esc(d.model || d.name || "Device")}</text>
      <text x="18" y="34" fill="#7FA7C4" font-size="8">${esc(subtitle)}</text>
      <circle cx="${W - 17}" cy="17" r="3.6" fill="${pwr}" stroke="#BFE6D4" stroke-width=".8"/>
      <text x="${W - 25}" y="20" text-anchor="end" fill="${pwrText}" font-size="7.5">${on ? "PWR" : "OFF"}</text>
      <text x="18" y="50" fill="#7FA7C4" font-size="8">${built.length} built-in port${built.length === 1 ? "" : "s"}${built.length > shown.length ? ` (showing ${shown.length})` : ""}</text>
      ${ports}
      <line x1="18" y1="${dividerY}" x2="${W - 18}" y2="${dividerY}" stroke="#1B4A71"/>
      <text x="18" y="${dividerY + 12}" fill="#7FA7C4" font-size="7.5">EXPANSION SLOTS</text>
      ${slotSvg}
    </svg>`;
  }

  function moduleLabel(id) {
    const m = (hwCache?.modules || []).find((x) => x.id === id);
    return m ? m.name || m.id : id;
  }

  function renderPhysical() {
    if (!hwCache) return;
    const hw = hwCache.hw;
    const name = hwCache.name;
    const on = !!hw.power_on;
    const slots = hw.slots || [];
    const freeSlots = slots.filter((s) => !s.installed_module);

    $("hwChassis").innerHTML = chassisSvg(hw);
    $("hwChassis").querySelectorAll(".hw-port").forEach((el) => {
      el.addEventListener("click", () => {
        const iface = el.dataset.iface;
        setInspectorTab("config");
        const sel = $("cfgIface");
        if ([...sel.options].some((o) => o.value === iface)) {
          sel.value = iface;
          fillIfaceFields();
        }
        toast(`Interface ${iface} selected for configuration.`);
      });
    });

    $("hwPower").textContent = on ? "Power off" : "Power on";
    $("hwPower").title = on ? "Power the device off to change modules" : "Power the device on";
    $("hwPower").onclick = togglePower;

    const slotBox = $("hwSlots");
    slotBox.innerHTML = "";
    if (!slots.length) {
      slotBox.innerHTML = `<div class="muted">This model has no expansion slots.</div>`;
    }
    for (const s of slots) {
      const row = document.createElement("div");
      row.className = "hw-slot";
      const mod = s.installed_module;
      row.innerHTML =
        `<span class="slot-state${mod ? "" : " empty"}"></span>` +
        `<span class="slot-name">${esc(s.name)}</span>` +
        `<span class="slot-mod${mod ? "" : " empty"}" title="${esc(mod ? moduleLabel(mod) : s.slot_kind || "module")}">${esc(mod ? moduleLabel(mod) : "empty · " + (s.slot_kind || "module"))}</span>` +
        (mod ? `<button class="tiny-btn" type="button"${on ? " disabled" : ""} title="${on ? "Power off to remove modules" : "Remove module"}">Remove</button>` : "");
      const btn = row.querySelector("button");
      if (btn) {
        btn.addEventListener("click", () => removeModule(name, s.name).catch((e) => toast(e.message, "err")));
      }
      slotBox.appendChild(row);
    }

    const modBox = $("hwModules");
    modBox.innerHTML = "";
    if (!slots.length) {
      modBox.innerHTML = `<div class="muted">No expansion modules are defined for this model.</div>`;
    } else if (!hwCache.modules.length) {
      modBox.innerHTML = `<div class="muted">No compatible modules in the catalogue.</div>`;
    } else {
      for (const m of hwCache.modules) {
        const card = document.createElement("div");
        card.className = "hw-module";
        const count = (m.interfaces || []).reduce((a, i) => a + (i.count || 1), 0);
        const opts = freeSlots.map((s) => `<option value="${esc(s.name)}">${esc(s.name)}</option>`).join("");
        card.innerHTML =
          `<div class="mod-title"><b>${esc(m.name || m.id)}</b><span>${esc(m.family || "")}</span></div>` +
          `<div class="mod-desc">${esc(m.description || "")}${count ? ` · ${count} interface${count === 1 ? "" : "s"}` : ""}</div>` +
          `<div class="mod-actions">` +
          `<select ${freeSlots.length ? "" : "disabled"}>${opts || `<option>no free slot</option>`}</select>` +
          `<button class="tiny-btn" type="button"${on || !freeSlots.length ? " disabled" : ""} title="${on ? "Power off to install modules" : "Install into the selected slot"}">Install</button>` +
          `</div>`;
        const btn = card.querySelector("button");
        const sel = card.querySelector("select");
        btn.addEventListener("click", () => {
          installModule(name, m.id, sel.value).catch((e) => toast(e.message, "err"));
        });
        modBox.appendChild(card);
      }
    }

    const profile = catalog.devices.find((p) => p.id === hw.profile?.id);
    const used = slots.filter((s) => s.installed_module).length;
    const meta = [];
    meta.push(`<div><b>Name:</b> ${esc(hw.device?.name || name)}</div>`);
    meta.push(`<div><b>Profile:</b> ${esc(hw.profile?.id || "generic")}</div>`);
    const catLabel = hw.profile?.category && hw.profile.category !== "Unknown"
      ? hw.profile.category
      : (ROLE[hw.device?.kind] || "Device");
    meta.push(`<div><b>Category:</b> ${esc(catLabel)}</div>`);
    meta.push(`<div><b>Slots:</b> ${used}/${slots.length} occupied</div>`);
    meta.push(`<div><b>Interfaces:</b> ${(hw.interfaces || []).length}</div>`);
    if (!on) meta.push(`<div>Power off required to install or remove modules.</div>`);
    if (profile) meta.push(`<div>${profile.verified ? "Verified profile" : "Representative hardware profile"}${profile.notes ? " — " + esc(profile.notes) : ""}</div>`);
    $("hwMeta").innerHTML = meta.join("");
  }

  async function togglePower() {
    if (!hwCache) return;
    const name = hwCache.name;
    try {
      const res = await api("POST", `/devices/${encodeURIComponent(name)}/power`, {
        powered_on: !hwCache.hw.power_on,
      });
      topo = res.topology || topo;
      // positions already in topo
      hwCache = null;
      renderAll();
      await refreshInspector();
      toast(`${name} powered ${res.powered_on ? "on" : "off"}.`, "ok");
    } catch (e) {
      alert(e.message);
    }
  }

  async function installModule(deviceName, moduleId, slotName) {
    if (!slotName) {
      toast("Select a free slot first.", "err");
      return;
    }
    try {
      const res = await api("POST", `/devices/${encodeURIComponent(deviceName)}/modules/install`, {
        module_id: moduleId, slot_name: slotName,
      });
      topo = res.topology || topo;
      // positions already in topo
      hwCache = null;
      renderAll();
      await refreshInspector();
      toast(`Module ${moduleId} installed in ${slotName}.`, "ok");
    } catch (e) {
      alert(e.message);
    }
  }

  async function removeModule(deviceName, slotName) {
    try {
      const res = await api("POST", `/devices/${encodeURIComponent(deviceName)}/modules/remove`, {
        slot_name: slotName,
      });
      topo = res.topology || topo;
      // positions already in topo
      hwCache = null;
      renderAll();
      await refreshInspector();
      toast(`Module removed from ${slotName}.`, "ok");
    } catch (e) {
      alert(e.message);
    }
  }

  // --------------------------------------------------------------- config
  function prefixToMask(prefix) {
    if (prefix == null || prefix === "" || Number.isNaN(Number(prefix))) return "";
    const p = Math.max(0, Math.min(32, Number(prefix)));
    return [p === 0 ? 0 : (0xFFFFFFFF << (32 - p)) >>> 24,
      p <= 8 ? 0 : (0xFFFFFFFF << (32 - p)) >>> 16 & 255,
      p <= 16 ? 0 : (0xFFFFFFFF << (32 - p)) >>> 8 & 255,
      p <= 24 ? 0 : (0xFFFFFFFF << (32 - p)) & 255].join(".");
  }

  function fillIfaceFields() {
    const d = deviceByName(selected);
    if (!d) return;
    const name = $("cfgIface").value;
    const iface = (d.interfaces || []).find((i) => i.name === name);
    const has = !!iface;
    $("cfgIp").disabled = !has;
    $("cfgMask").disabled = !has;
    $("cfgIpv6").disabled = !has;
    $("cfgIpv6Prefix").disabled = !has;
    $("cfgShutdown").disabled = !has;
    $("cfgVlan").disabled = !has;
    if (!has) {
      $("cfgIp").value = "";
      $("cfgMask").value = "";
      $("cfgIpv6").value = "";
      $("cfgIpv6Prefix").value = "";
      $("cfgShutdown").checked = false;
      return;
    }
    $("cfgIp").value = iface.ip || "";
    $("cfgMask").value = iface.ip ? prefixToMask(iface.prefix) : "";
    $("cfgIpv6").value = iface.ipv6 || "";
    $("cfgIpv6Prefix").value = iface.ipv6 ? (iface.ipv6_prefix ?? 64) : "";
    $("cfgShutdown").checked = !iface.enabled;
    $("cfgVlan").value = iface.vlan || 1;
  }

  function populateConfigForm() {
    const d = deviceByName(selected);
    if (!d) return;
    $("cfgHostname").value = d.hostname || d.name;
    const sel = $("cfgIface");
    const prev = sel.value;
    const ifs = d.interfaces || [];
    sel.innerHTML = ifs.map((i) =>
      `<option value="${esc(i.name)}">${esc(i.name)} — ${esc(i.ip || "unassigned")} (${i.up ? "up" : "down"})</option>`
    ).join("");
    if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
    else if (ifs.length) {
      const best = ifs.find((i) => i.connected) || ifs.find((i) => i.ip) || ifs[0];
      sel.value = best.name;
    }
    $("cfgGatewayRow").classList.toggle("hidden", d.kind !== "host");
    $("cfgModeRow").classList.toggle("hidden", d.kind !== "host");
    if (d.kind === "host") $("cfgMode").value = d.dhcp_enabled ? "dhcp" : "static";
    $("cfgVlanRow").classList.toggle("hidden", d.kind !== "switch");
    $("cfgGateway").value = d.gateway || "";
    $("cfgResult").hidden = true;
    $("cfgResult").innerHTML = "";
    fillIfaceFields();
  }

  $("cfgIface").addEventListener("change", fillIfaceFields);

  async function applyConfig() {
    const d = deviceByName(selected);
    if (!d) {
      toast("Select a device first.");
      return;
    }
    const hostname = $("cfgHostname").value.trim();
    const ifaceName = $("cfgIface").value;
    const iface = (d.interfaces || []).find((i) => i.name === ifaceName);
    const lines = [];

    if (!hostname) {
      toast("Hostname cannot be empty.", "err");
      return;
    }
    if (hostname !== d.hostname) lines.push(`hostname ${hostname}`);

    if (iface) {
      const ip = $("cfgIp").value.trim();
      const mask = $("cfgMask").value.trim() || "255.255.255.0";
      const v6 = $("cfgIpv6").value.trim();
      const v6p = $("cfgIpv6Prefix").value.trim() || "64";
      const vlan = $("cfgVlan").value.trim();
      const shutdown = $("cfgShutdown").checked;
      const hostDhcp = d.kind === "host" && $("cfgMode")?.value === "dhcp";
      lines.push(`interface ${iface.name}`);
      if (hostDhcp) lines.push("ip address dhcp");
      else if (ip) lines.push(`ip address ${ip} ${mask}`);
      if (v6) lines.push(`ipv6 address ${v6}/${v6p}`);
      if (d.kind === "switch" && vlan) {
        lines.push("switchport mode access");
        lines.push(`switchport access vlan ${vlan}`);
      }
      lines.push(shutdown ? "shutdown" : "no shutdown");
      lines.push("exit");
    }

    if (d.kind === "host") {
      const gw = $("cfgGateway").value.trim();
      const hostDhcp = $("cfgMode")?.value === "dhcp";
      if (gw) lines.push(`ip default-gateway ${gw}`);
      else if (d.gateway && !hostDhcp) lines.push("no ip default-gateway");
    }

    if (!lines.length) {
      toast("No configuration changes to apply.");
      return;
    }

    const btn = $("cfgApply");
    btn.disabled = true;
    btn.textContent = "Applying…";
    const out = $("cfgResult");
    out.hidden = false;
    out.innerHTML = lines.map((l) => `<div>${esc(l)}</div>`).join("");
    try {
      const res = await api("POST", "/automation/push", { device: d.name, config: lines });
      const errors = res.errors || [];
      await reloadTopology();
      await refreshInspector();
      out.hidden = false;
      out.innerHTML =
        lines.map((l) => `<div>${esc(l)}</div>`).join("") +
        (errors.length
          ? `<div class="err">${errors.map((x) => "! " + esc(x)).join("<br>")}</div>`
          : `<div style="color:#7FE0B0">✓ applied — running-config updated</div>`);
      toast(errors.length ? "Configuration applied with errors." : "Configuration applied.", errors.length ? "err" : "ok");
    } catch (e) {
      out.innerHTML += `<div class="err">! ${esc(e.message)}</div>`;
      alert(e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "Apply configuration";
    }
  }

  $("cfgApply").addEventListener("click", applyConfig);

  // ----------------------------------------------------------------- info
  function renderInfoTab() {
    if (!hwCache) return;
    const hw = hwCache.hw;
    const d = deviceByName(selected) || hw.device;
    const profile = catalog.devices.find((p) => p.id === hw.profile?.id) || hw.profile || {};
    const caps = profile.capabilities || {};
    const capLabels = {
      can_route: "Routing", can_switch: "Switching", can_host: "Host stack",
      can_wireless: "Wireless", can_firewall: "Firewall", can_wan: "WAN",
      can_iot: "IoT", cli: "IOS CLI", dhcp_server: "DHCP server", dhcp_client: "DHCP client",
      nat: "NAT", acl: "ACLs", ospf: "OSPF", bgp: "BGP", vlan: "VLANs", stp: "STP", ipv6: "IPv6",
    };
    const capsOn = Object.keys(capLabels).filter((k) => caps[k]);
    const ifaces = hw.interfaces || [];
    const portKinds = {};
    for (const p of profile.ports || []) {
      portKinds[p.kind || "ethernet"] = (portKinds[p.kind || "ethernet"] || 0) + 1;
    }

    let html = "";
    html += `<div class="info-block"><h5>Device</h5>`;
    for (const [k, v] of [
      ["Name", hw.device?.name || d?.name || "—"],
      ["Hostname", d?.hostname || "—"],
      ["Model", hw.device?.model || d?.model || "—"],
      ["Category", profile.category || "—"],
      ["Manufacturer", profile.manufacturer || "—"],
      ["Profile", profile.id || "—"],
      ["Power", hw.power_on ? "On" : "Off"],
      ["Hardware profile", profile.verified ? "Verified" : "Representative"],
    ]) {
      html += `<div class="info-row"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`;
    }
    html += `</div>`;

    html += `<div class="info-block"><h5>Interfaces (${ifaces.length})</h5><div class="info-ifaces">`;
    for (const i of ifaces) {
      html += `<div class="info-iface"><span>${esc(i.name)}${i.slot_name ? " · " + esc(i.slot_name) : ""}</span>` +
        `<span class="${i.up ? "up" : "down"}">${i.up ? "up" : (i.enabled ? "down" : "admin down")}${i.ip ? " · " + esc(i.ip) : ""}</span></div>`;
    }
    if (!ifaces.length) html += `<div class="muted">No interfaces.</div>`;
    html += `</div></div>`;

    if (Object.keys(portKinds).length) {
      html += `<div class="info-block"><h5>Port layout</h5><div class="chip-row">`;
      for (const [k, n] of Object.entries(portKinds)) {
        html += `<span class="chip">${n}× ${esc(k)}</span>`;
      }
      html += `</div></div>`;
    }

    if (capsOn.length) {
      html += `<div class="info-block"><h5>Capabilities</h5><div class="chip-row">`;
      for (const k of capsOn) html += `<span class="chip">${esc(capLabels[k])}</span>`;
      html += `</div></div>`;
    }

    const phys = profile.physical || {};
    if (Object.keys(phys).length) {
      html += `<div class="info-block"><h5>Chassis data</h5>`;
      for (const [k, v] of Object.entries(phys)) {
        if (v == null || typeof v === "object") continue;
        html += `<div class="info-row"><span class="k">${esc(k.replace(/_/g, " "))}</span><span class="v">${esc(v)}</span></div>`;
      }
      html += `</div>`;
    }

    if (profile.notes) {
      html += `<div class="info-block"><h5>Notes</h5><div>${esc(profile.notes)}</div></div>`;
    }
    $("infoBody").innerHTML = html;
  }

  // --------------------------------------------------------------- tabs
  function setInspectorTab(tab) {
    inspectorTab = tab;
    document.querySelectorAll(".itab").forEach((b) => b.classList.toggle("active", b.dataset.itab === tab));
    document.querySelectorAll(".itab-body").forEach((b) => b.classList.toggle("hidden", b.id !== "itab-" + tab));
    if (tab === "cli" && selected) {
      $("devCliCmd").disabled = false;
      setTimeout(() => $("devCliCmd").focus(), 0);
    }
    if (tab === "services") renderServicesTab().catch(() => {});
    if (tab === "desktop") renderDesktopTab().catch(() => {});
  }

  document.querySelectorAll(".itab").forEach((btn) => {
    btn.addEventListener("click", () => setInspectorTab(btn.dataset.itab));
  });

  // -------------------------------------------------------------- terminal
  function welcome(name) {
    return `Connected to ${name}. Type ? for context help, Tab to complete, ↑/↓ for history.\n`;
  }

  function historyFor(name) {
    if (cliHistory[name] === undefined) cliHistory[name] = welcome(name);
    return cliHistory[name];
  }

  function guessPrompt(name) {
    const d = deviceByName(name);
    return `${d?.hostname || name}>`;
  }

  function updatePromptUI(name) {
    const prompt = prompts[name] || guessPrompt(name);
    if (selected === name) $("devCliPrompt").textContent = prompt;
    if (activeConsole === name) $("cliPrompt").textContent = prompt;
  }

  async function ensurePrompt(name) {
    if (!name || prompts[name] !== undefined || pendingPrompts.has(name)) return;
    pendingPrompts.add(name);
    try {
      const res = await api("GET", `/cli/${encodeURIComponent(name)}/prompt`);
      prompts[name] = res.prompt;
      updatePromptUI(name);
    } catch (e) {
      const msg = String(e?.message || e || "").toLowerCase();
      if (msg.includes("no such device")) {
        try { await fetchTopology(); } catch {}
        if (selected === name && !deviceByName(name)) {
          selected = null;
          hwCache = null;
          showInspectorEmpty();
          renderAll();
        }
      }
      /* prompt falls back to hostname> */
    } finally {
      pendingPrompts.delete(name);
    }
  }

  function renderSideTerminal() {
    if (!selected) return;
    const name = selected;
    $("devCliTarget").textContent = `${name} console`;
    const out = $("devCliOut");
    out.textContent = historyFor(name);
    out.scrollTop = out.scrollHeight;
    $("devCliPrompt").textContent = prompts[name] || guessPrompt(name);
    $("devCliCmd").disabled = false;
  }

  function renderConsoleBody() {
    const out = $("cliOut");
    const input = $("cliCmd");
    const run = $("cliRunBtn");
    if (!activeConsole || !deviceByName(activeConsole)) {
      $("cliPrompt").textContent = "";
      out.textContent = "No terminal open.\nDouble-click a device on the canvas, or click + in the tab bar to open a console.";
      input.value = "";
      input.disabled = true;
      input.placeholder = "Open a terminal to start";
      run.disabled = true;
      return;
    }
    const name = activeConsole;
    $("cliPrompt").textContent = prompts[name] || guessPrompt(name);
    out.textContent = historyFor(name);
    out.scrollTop = out.scrollHeight;
    input.disabled = false;
    input.placeholder = "Type a command — ? for help, Tab completes, ↑/↓ history";
    run.disabled = false;
    ensurePrompt(name);
  }

  function updateConsoleTabs() {
    consoleOpen = consoleOpen.filter((n) => !!deviceByName(n));
    if (activeConsole && !consoleOpen.includes(activeConsole)) activeConsole = consoleOpen[0] || null;
    if (!activeConsole && consoleOpen.length) activeConsole = consoleOpen[0];

    const bar = $("consoleTabs");
    bar.innerHTML = "";
    for (const name of consoleOpen) {
      const tab = document.createElement("button");
      tab.type = "button";
      tab.className = "term-tab" + (activeConsole === name ? " active" : "");
      tab.innerHTML = `<span class="tab-dot"></span><span>${esc(name)}</span><span class="tab-x" title="Close terminal">✕</span>`;
      tab.addEventListener("click", () => {
        if (activeConsole !== name) {
          activeConsole = name;
          $("cliCmd").value = "";
        }
        updateConsoleTabs();
        showConsolePanel();
        $("cliCmd").focus();
      });
      tab.querySelector(".tab-x").addEventListener("click", (e) => {
        e.stopPropagation();
        closeConsoleTab(name);
      });
      bar.appendChild(tab);
    }
    const add = document.createElement("button");
    add.type = "button";
    add.className = "term-add";
    add.textContent = "+";
    add.title = "Open a device console";
    add.addEventListener("click", (e) => {
      e.stopPropagation();
      openConsolePicker();
    });
    bar.appendChild(add);
    $("consoleCount").textContent = `${consoleOpen.length} terminal${consoleOpen.length === 1 ? "" : "s"}`;
    renderConsoleBody();
  }

  function openConsoleFor(name) {
    if (!deviceByName(name)) return;
    if (!consoleOpen.includes(name)) consoleOpen.push(name);
    const switched = activeConsole !== name;
    activeConsole = name;
    if (switched) $("cliCmd").value = "";
    showConsolePanel();
    updateConsoleTabs();
    ensurePrompt(name);
    setTimeout(() => $("cliCmd").focus(), 0);
  }

  function closeConsoleTab(name) {
    const idx = consoleOpen.indexOf(name);
    if (idx >= 0) consoleOpen.splice(idx, 1);
    if (activeConsole === name) activeConsole = consoleOpen[Math.min(idx, consoleOpen.length - 1)] || null;
    updateConsoleTabs();
  }

  function openConsolePicker() {
    const old = $("consolePicker");
    if (old) old.remove();
    const available = topo.devices.filter((d) => !consoleOpen.includes(d.name));
    const menu = document.createElement("div");
    menu.id = "consolePicker";
    menu.className = "menu";
    menu.style.position = "fixed";
    menu.style.zIndex = "70";
    const rect = $("consoleTabs").getBoundingClientRect();
    menu.style.left = Math.max(8, Math.min(window.innerWidth - 230, rect.left + 8)) + "px";
    menu.style.top = Math.max(8, rect.top - 8) + "px";
    menu.style.maxHeight = "260px";
    menu.style.overflow = "auto";
    const label = document.createElement("div");
    label.className = "menu-label";
    label.textContent = "Open console";
    menu.appendChild(label);
    if (!available.length) {
      const empty = document.createElement("button");
      empty.type = "button";
      empty.disabled = true;
      empty.textContent = topo.devices.length ? "All device consoles are open" : "No devices on the canvas";
      menu.appendChild(empty);
    }
    for (const d of available) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = d.hostname || d.name;
      b.addEventListener("click", () => {
        menu.remove();
        openConsoleFor(d.name);
      });
      menu.appendChild(b);
    }
    document.body.appendChild(menu);
    setTimeout(() => {
      const close = (ev) => {
        if (!menu.contains(ev.target)) {
          menu.remove();
          document.removeEventListener("mousedown", close);
        }
      };
      document.addEventListener("mousedown", close);
    }, 0);
  }

  // ------------------------------------------------ floating window manager
  // Both tools keep their original DOM and event listeners; only the shell
  // around them changed from a docked bottom panel to a movable window.
  const WIN_DEFAULTS = {
    consolePanel: { width: 620, height: 400 },
    analyzer: { width: 760, height: 440 },
    examPanel: { width: 540, height: 520 },
  };
  const WIN_KEY = (id) => `netsim-win:${id}`;
  let winZ = 70;

  function windowBounds(id) {
    const header = $("appHeader").getBoundingClientRect();
    const status = $("statusbar").getBoundingClientRect();
    const bar = document.querySelector(".canvas-toolbar");
    const barBottom = bar ? bar.getBoundingClientRect().bottom : header.bottom;
    // Keep windows below both the app header and the canvas toolbar.
    const topMin = Math.max(header.bottom + 6, barBottom + 6);
    const bottom = Math.max(topMin + 160, Math.min(window.innerHeight - 36, status.top - 6));
    return { topMin, bottom };
  }

  function currentGeom(el) {
    const r = el.getBoundingClientRect();
    return {
      left: r.left, top: r.top, width: r.width, height: r.height,
      maximized: el.classList.contains("maximized"),
    };
  }

  function clampGeom(g, id) {
    const b = windowBounds(id);
    const def = WIN_DEFAULTS[id] || { width: 520, height: 360 };
    const maxW = Math.max(300, window.innerWidth - 16);
    const maxH = Math.max(200, b.bottom - b.topMin);
    const width = Math.max(Math.min(320, maxW), Math.min(g.width || def.width, maxW));
    const height = Math.max(Math.min(220, maxH), Math.min(g.height || def.height, maxH));
    const left = Math.max(8, Math.min(g.left ?? 16, Math.max(8, window.innerWidth - width - 8)));
    const topMax = Math.max(b.topMin, b.bottom - height);
    const top = Math.max(b.topMin, Math.min(g.top ?? (b.topMin + 16), topMax));
    return { left, top, width, height, maximized: !!g.maximized };
  }

  function maximizedGeom(id) {
    const b = windowBounds(id);
    return {
      left: 8, top: b.topMin,
      width: Math.max(300, window.innerWidth - 16),
      height: Math.max(200, b.bottom - b.topMin),
      maximized: true,
    };
  }

  function defaultGeom(id) {
    const b = windowBounds(id);
    const def = WIN_DEFAULTS[id] || { width: 520, height: 360 };
    const width = Math.min(def.width, Math.max(300, window.innerWidth - 16));
    const height = Math.min(def.height, Math.max(200, b.bottom - b.topMin));
    const base = { width, height, maximized: false };
    if (id === "analyzer") {
      return clampGeom({ ...base, left: Math.max(8, window.innerWidth - width - 16), top: b.topMin + 54 }, id);
    }
    return clampGeom({ ...base, left: 16, top: b.topMin + 16 }, id);
  }

  function applyGeom(el, g) {
    el.style.left = `${Math.round(g.left)}px`;
    el.style.top = `${Math.round(g.top)}px`;
    el.style.width = `${Math.round(g.width)}px`;
    el.style.height = `${Math.round(g.height)}px`;
    el.classList.toggle("maximized", !!g.maximized);
  }

  function readGeom(id) {
    try {
      const raw = sessionStorage.getItem(WIN_KEY(id));
      if (!raw) return null;
      const g = JSON.parse(raw);
      return g && Number.isFinite(g.left) && Number.isFinite(g.top) ? g : null;
    } catch {
      return null;
    }
  }

  function saveGeom(el) {
    try {
      const g = currentGeom(el);
      if (g.maximized && el._restoreGeom) g.restore = el._restoreGeom;
      sessionStorage.setItem(WIN_KEY(el.id), JSON.stringify(g));
    } catch {}
  }

  function focusWindow(el) {
    el.style.zIndex = String(++winZ);
  }

  function syncWindowTools() {
    $("consoleToolBtn")?.classList.toggle("window-open", !$("consolePanel").classList.contains("hidden"));
    $("analyzerToolBtn")?.classList.toggle("window-open", !$("analyzer").classList.contains("hidden"));
    $("examBtn")?.classList.toggle("window-open", !$("examPanel").classList.contains("hidden"));
  }

  function openWindow(id) {
    const el = $(id);
    if (!el) return;
    if (el.classList.contains("hidden")) {
      const saved = readGeom(id);
      const g = saved ? clampGeom(saved, id) : defaultGeom(id);
      if (saved?.restore) el._restoreGeom = saved.restore;
      applyGeom(el, g);
      el.classList.remove("hidden");
      el.setAttribute("aria-hidden", "false");
    }
    focusWindow(el);
    syncWindowTools();
  }

  function closeWindow(id) {
    const el = $(id);
    if (!el || el.classList.contains("hidden")) return;
    saveGeom(el);
    el.classList.add("hidden");
    el.setAttribute("aria-hidden", "true");
    syncWindowTools();
  }

  function toggleWindow(id) {
    const el = $(id);
    if (!el) return;
    if (el.classList.contains("hidden")) openWindow(id);
    else { focusWindow(el); closeWindow(id); }
  }

  function maximizeWindow(el) {
    if (!el) return;
    if (el.classList.contains("maximized")) {
      const g = el._restoreGeom || defaultGeom(el.id);
      applyGeom(el, clampGeom(g, el.id));
    } else {
      el._restoreGeom = currentGeom(el);
      applyGeom(el, maximizedGeom(el.id));
    }
    focusWindow(el);
    saveGeom(el);
  }

  function showConsolePanel() { openWindow("consolePanel"); }
  function hideConsolePanel() { closeWindow("consolePanel"); }
  function showAnalyzerPanel() { openWindow("analyzer"); refreshCapView(); }
  function hideAnalyzerPanel() { closeWindow("analyzer"); }

  $("consoleToolBtn").addEventListener("click", () => toggleWindow("consolePanel"));
  $("analyzerToolBtn").addEventListener("click", () => toggleWindow("analyzer"));
  $("consoleClearBtn").addEventListener("click", () => {
    if (!activeConsole) return;
    cliHistory[activeConsole] = welcome(activeConsole);
    renderConsoleBody();
  });

  document.querySelectorAll(".float-window").forEach((el) => {
    el.addEventListener("mousedown", () => focusWindow(el), true);
  });

  document.querySelectorAll(".win-drag").forEach((head) => {
    head.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || e.target.closest("button, input, select, .menu")) return;
      const el = head.closest(".float-window");
      if (!el || el.classList.contains("maximized")) return;
      e.preventDefault();
      focusWindow(el);
      const g = currentGeom(el);
      const sx = e.clientX, sy = e.clientY, sl = g.left, st = g.top;
      const move = (ev) => {
        const b = windowBounds(el.id);
        const maxLeft = Math.max(8, window.innerWidth - g.width - 8);
        const maxTop = Math.max(b.topMin, b.bottom - g.height);
        el.style.left = `${Math.round(Math.max(8, Math.min(sl + ev.clientX - sx, maxLeft)))}px`;
        el.style.top = `${Math.round(Math.max(b.topMin, Math.min(st + ev.clientY - sy, maxTop)))}px`;
      };
      const up = () => {
        window.removeEventListener("mousemove", move);
        window.removeEventListener("mouseup", up);
        saveGeom(el);
      };
      window.addEventListener("mousemove", move);
      window.addEventListener("mouseup", up);
    });
  });

  document.querySelectorAll(".win-resize").forEach((handle) => {
    handle.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const el = handle.closest(".float-window");
      if (!el || el.classList.contains("maximized")) return;
      focusWindow(el);
      const g = currentGeom(el);
      const sx = e.clientX, sy = e.clientY, sw = g.width, sh = g.height;
      const minW = Math.min(360, Math.max(300, window.innerWidth - 16));
      const move = (ev) => {
        const b = windowBounds(el.id);
        const maxW = Math.max(minW, window.innerWidth - g.left - 8);
        const maxH = Math.max(220, b.bottom - g.top);
        el.style.width = `${Math.round(Math.max(minW, Math.min(sw + ev.clientX - sx, maxW)))}px`;
        el.style.height = `${Math.round(Math.max(220, Math.min(sh + ev.clientY - sy, maxH)))}px`;
      };
      const up = () => {
        window.removeEventListener("mousemove", move);
        window.removeEventListener("mouseup", up);
        saveGeom(el);
      };
      window.addEventListener("mousemove", move);
      window.addEventListener("mouseup", up);
    });
  });

  document.querySelectorAll("[data-win][data-act]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const id = btn.dataset.win;
      if (btn.dataset.act === "max") maximizeWindow($(id));
      else closeWindow(id);
    });
  });

  window.addEventListener("resize", () => {
    document.querySelectorAll(".float-window:not(.hidden)").forEach((el) => {
      if (el.classList.contains("maximized")) applyGeom(el, maximizedGeom(el.id));
      else applyGeom(el, clampGeom(currentGeom(el), el.id));
    });
    syncWindowTools();
  });

  // -------------------------------------------------------- CLI execution
  function renderCliSurfaces() {
    renderConsoleBody();
    if (selected) renderSideTerminal();
  }

  function appendCliText(name, text) {
    const base = historyFor(name);
    cliHistory[name] = base + text;
  }

  async function cliHelp(name, query) {
    const res = await api("POST", "/cli", { device: name, command: query });
    return res.output || "";
  }

  function helpTokens(block) {
    return block.split("\n")
      .map((l) => l.trim().split(/\s+/)[0])
      .filter((t) => t && !t.startsWith("<") && t !== "%");
  }

  async function showContextHelp(name, buf) {
    const prompt = prompts[name] || guessPrompt(name);
    appendCliText(name, `${prompt} ${buf}?\n`);
    try {
      const help = await cliHelp(name, buf + (buf.endsWith(" ") || buf === "" ? "?" : " ?"));
      if (help) appendCliText(name, help + "\n");
    } catch (e) {
      appendCliText(name, `% ${e.message}\n`);
    }
    renderCliSurfaces();
  }

  async function completeTab(name, input) {
    const buf = input.value;
    if (!buf.trim()) return;
    const parts = buf.split(/\s+/);
    const last = parts[parts.length - 1];
    const block = await cliHelp(name, buf + "?");
    const opts = helpTokens(block).filter((t) => buf.endsWith(" ") || t.startsWith(last));
    if (opts.length === 1) {
      if (buf.endsWith(" ")) input.value = buf + opts[0] + " ";
      else {
        parts[parts.length - 1] = opts[0];
        input.value = parts.join(" ") + " ";
      }
    } else if (opts.length > 1) {
      const prompt = prompts[name] || guessPrompt(name);
      appendCliText(name, `${prompt} ${buf}\n${block}\n`);
      renderCliSurfaces();
    }
  }

  function handleCliKey(e, name, input) {
    if (!name) return;
    if (e.key === "?") {
      e.preventDefault();
      showContextHelp(name, input.value);
      return;
    }
    if (e.key === "Tab") {
      e.preventDefault();
      completeTab(name, input).catch((err) => toast(err.message, "err"));
      return;
    }
    if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      const h = cmdHist[name] || [];
      if (!h.length) return;
      e.preventDefault();
      let pos = histPos[name];
      if (pos === undefined) pos = h.length;
      pos += e.key === "ArrowUp" ? -1 : 1;
      pos = Math.max(0, Math.min(h.length, pos));
      histPos[name] = pos;
      input.value = pos === h.length ? "" : h[pos];
      return;
    }
    if (e.key !== "Enter") return;
    e.preventDefault();
    const cmd = input.value;
    input.value = "";
    if (!cmd.trim()) return;
    executeCli(name, cmd).catch((err) => {
      appendCliText(name, `% ${err.message}\n`);
      renderCliSurfaces();
      toast(err.message, "err");
    });
  }

  async function executeCli(name, cmd) {
    if (!deviceByName(name)) return;
    cmdHist[name] = cmdHist[name] || [];
    cmdHist[name].push(cmd);
    histPos[name] = undefined;
    const prompt = prompts[name] || guessPrompt(name);
    appendCliText(name, `${prompt} ${cmd}\n`);
    renderCliSurfaces();
    let res;
    try {
      res = await api("POST", "/cli", { device: name, command: cmd });
    } catch (e) {
      appendCliText(name, `% ${e.message}\n`);
      renderCliSurfaces();
      throw e;
    }
    if (res.output) appendCliText(name, res.output + "\n");
    prompts[name] = res.prompt;
    updatePromptUI(name);
    renderCliSurfaces();
    await reloadTopology();
    const m = cmd.trim().match(/^(ping|traceroute)\s+(\S+)/i);
    if (m && deviceByName(name)?.kind === "host" && !res.output.trim().startsWith("%") && !m[2].includes(":")) {
      startCaptureFeed();
    }
  }

  $("cliCmd").addEventListener("keydown", (e) => handleCliKey(e, activeConsole, e.target));
  $("cliRunBtn").addEventListener("click", () => {
    if (!activeConsole) return;
    const input = $("cliCmd");
    const cmd = input.value;
    input.value = "";
    if (cmd.trim()) executeCli(activeConsole, cmd).catch((err) => toast(err.message, "err"));
    input.focus();
  });
  $("devCliCmd").addEventListener("keydown", (e) => handleCliKey(e, selected, e.target));
  $("openConsoleBtn").addEventListener("click", () => {
    if (selected) openConsoleFor(selected);
  });

  // -------------------------------------------------- examination evidence
  function examMsg(text, kind = "") {
    const el = $("examMsg");
    if (!el) return;
    el.textContent = text || "";
    el.className = "exam-msg" + (kind ? " " + kind : "");
  }

  /** Rasterize the live SVG/DOM topology into a standalone PNG data URL. */
  function captureTopologyPng() {
    try {
      if (!topo.devices.length) return Promise.resolve(null);
      const pts = topo.devices.map((d) => ({ x: d.position?.x || 0, y: d.position?.y || 0 }));
      const minX = Math.min(...pts.map((p) => p.x)) - 100;
      const minY = Math.min(...pts.map((p) => p.y)) - 100;
      const maxX = Math.max(...pts.map((p) => p.x)) + 100;
      const maxY = Math.max(...pts.map((p) => p.y)) + 100;
      const W = Math.max(900, Math.ceil(maxX - minX));
      const H = Math.max(540, Math.ceil(maxY - minY));
      const p = [`<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">`,
        `<defs><pattern id="g" width="24" height="24" patternUnits="userSpaceOnUse"><path d="M24 0H0V24" fill="none" stroke="#e6ecf3" stroke-width="1"/></pattern></defs>`,
        `<rect width="100%" height="100%" fill="#f7f9fc"/><rect width="100%" height="100%" fill="url(#g)" opacity=".7"/>`,
        `<text x="22" y="34" font-family="Segoe UI,Arial" font-size="22" font-weight="700" fill="#132238">NETLAB — Topology Evidence</text>`,
        `<text x="22" y="55" font-family="Segoe UI,Arial" font-size="12" fill="#63748f">${esc(new Date().toISOString())} · ${topo.devices.length} devices · ${topo.links.length} links</text>`];
      for (const ln of topo.links) {
        const a = deviceByName(ln.a.device), b = deviceByName(ln.b.device);
        if (!a || !b) continue;
        const x1 = a.position.x - minX, y1 = a.position.y - minY + 70;
        const x2 = b.position.x - minX, y2 = b.position.y - minY + 70;
        const color = ln.up ? "#00b763" : "#d05b5b";
        p.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${color}" stroke-width="2.5"/>`);
        for (const [from, to, iface] of [[a, b, ln.a.interface], [b, a, ln.b.interface]]) {
          const dx = (to.position.x - from.position.x), dy = (to.position.y - from.position.y);
          const len = Math.hypot(dx, dy) || 1;
          const off = Math.min(len * 0.34, Math.max(46, len / 2 - 20));
          const tx = from.position.x - minX + (dx / len) * off;
          const ty = from.position.y - minY + 70 + (dy / len) * off;
          p.push(`<text x="${tx}" y="${ty}" text-anchor="middle" font-family="Segoe UI,Arial" font-size="11" fill="#63748f">${esc(shortIf(iface))}</text>`);
        }
      }
      for (const d of topo.devices) {
        const cx = d.position.x - minX, cy = d.position.y - minY + 70;
        const glyphName = (() => {
          const prof = catalog.devices.find((x) => x.id === d.profile_id);
          return prof ? iconForProfile(prof) : (GLYPH[d.kind] ? d.kind : "generic");
        })();
        const ip = (d.interfaces || []).find((i) => i.ip)?.ip || "";
        p.push(`<g transform="translate(${cx},${cy})">` +
          `<rect x="-34" y="-44" width="68" height="60" rx="10" fill="#fff" stroke="#b9c8d6" stroke-width="1.5"/>` +
          `<svg x="-24" y="-36" width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="#0B6FC4" stroke-width="1.5">${GLYPH[glyphName] || GLYPH.generic}</svg>` +
          `<text y="30" text-anchor="middle" font-family="Segoe UI,Arial" font-size="12" font-weight="700" fill="#132238">${esc(d.hostname || d.name)}</text>` +
          `<text y="45" text-anchor="middle" font-family="Segoe UI,Arial" font-size="10" fill="#63748f">${esc(roleForDevice(d))}</text>` +
          (ip ? `<text y="59" text-anchor="middle" font-family="monospace" font-size="10" fill="#0A70D6">${esc(ip)}</text>` : "") +
          `</g>`);
      }
      p.push("</svg>");
      const svg = p.join("");
      const img = new Image();
      return new Promise((resolve) => {
        img.onload = () => {
          try {
            const canvas = document.createElement("canvas");
            canvas.width = W * 2; canvas.height = H * 2;
            const ctx = canvas.getContext("2d");
            ctx.scale(2, 2);
            ctx.drawImage(img, 0, 0, W, H);
            resolve(canvas.toDataURL("image/png"));
          } catch { resolve(null); }
        };
        img.onerror = () => resolve(null);
        img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
      });
    } catch {
      return Promise.resolve(null);
    }
  }

  async function evidencePayload() {
    return { pngBase64: await captureTopologyPng() || undefined };
  }

  function scheduleExamSnapshot(trigger) {
    if (examSaveTimer) clearTimeout(examSaveTimer);
    examSaveTimer = setTimeout(() => {
      examSaveTimer = null;
      examSnapshot(trigger).catch(() => {});
    }, 1800);
  }

  async function examSnapshot(trigger) {
    if (!exam || exam.status !== "active") return null;
    const payload = await evidencePayload();
    payload.trigger = trigger;
    const res = await api("POST", "/exam/session/snapshot", payload);
    exam.lastSnapshotAt = res.capturedAt;
    return res;
  }

  async function renderExamEvidence() {
    if (!exam) return;
    try {
      const ev = await api("GET", "/exam/session/evidence", undefined, false, true);
      const hist = Object.values(ev.commandHistories || {})
        .map((h) => `${esc(h.historyName || h.deviceId)}: ${h.commandCount}`).join(" · ") || "none";
      $("examEvidence").innerHTML =
        `<div>Snapshots: <code>${ev.snapshots || 0}</code> · Last save: <code>${esc(ev.savedAt || "never")}</code></div>` +
        `<div>Command histories: ${hist}</div>`;
    } catch { $("examEvidence").textContent = ""; }
  }

  function renderExam() {
    const joined = !!exam;
    $("examJoin").classList.toggle("hidden", joined);
    $("examWorkspace").classList.toggle("hidden", !joined);
    $("examLeaveBtn").classList.toggle("hidden", !joined);
    $("examStatusBadge").textContent = !joined ? "Not joined"
      : exam.status === "completed" ? "Completed"
        : `Q${exam.currentIndex + 1}/${exam.questions.length}`;
    if (!joined) return;
    $("examMeta").innerHTML =
      `<span><b>${esc(exam.studentName)}</b> (${esc(exam.studentId)})</span>` +
      `<span>Exam <b>${esc(exam.examTitle || exam.examId)}</b></span>` +
      `<span>Course <b>${esc(exam.courseId || "-")}</b></span>` +
      `<span>Last save <b>${esc(exam.lastSaveAt || "never")}</b></span>`;
    const q = exam.questions[exam.currentIndex];
    if (!q) {
      $("examQuestion").innerHTML = "<h3>Examination complete</h3><p>All questions have been submitted. Use Final Submit to package the evidence.</p>";
    } else {
      $("examQuestion").innerHTML = `<h3>${esc(q.title || q.questionId)}</h3><p>${esc(q.instructions || "No instructions supplied.")}</p>`;
    }
    const locked = new Set(exam.submittedQuestions || []);
    const active = exam.status === "active";
    ["examSaveBtn", "examPreviewBtn", "examSubmitBtn"].forEach((id) => {
      $(id).disabled = !active || !q;
    });
    $("examFinalBtn").disabled = !active;
    $("examSubmitBtn").textContent = exam.currentIndex + 1 >= exam.questions.length
      ? "Submit (last question)" : "Submit & Next";
    renderExamEvidence();
  }

  async function loadExamState() {
    if (!examToken) return;
    try {
      exam = await api("GET", "/exam/session", undefined, false, true);
      renderExam();
      if (exam.status === "active" && !topo.devices.length) {
        const q = exam.questions[exam.currentIndex];
        if (q) await applyAssignedTopology(q.questionId, true);
      }
    } catch {
      exam = null;
      examToken = "";
      try { sessionStorage.removeItem("netlab-exam-token"); } catch {}
      renderExam();
    }
  }

  async function applyAssignedTopology(questionId, quiet = false) {
    if (!exam) return false;
    const res = await api("GET", `/exam/session/topology/${encodeURIComponent(questionId)}`, undefined, false, true);
    const spec = res.assignedTopology || {};
    if (!Array.isArray(spec.devices) || !spec.devices.length) return false;
    if (!quiet && topo.devices.length && !confirm("Load the assigned topology for this question? This replaces the current canvas.")) return false;
    const applied = await api("POST", "/lab/apply", { spec });
    topo = applied.topology || topo;
    ensurePositions();
    renderAll();
    scheduleFit();
    return true;
  }

  async function joinExam() {
    const payload = {
      examId: $("examId").value.trim(),
      studentId: $("examStudentId").value.trim(),
      studentName: $("examStudentName").value.trim(),
      accessCode: $("examAccessCode").value,
    };
    if (!payload.examId || !payload.studentId) {
      examMsg("Exam ID and student ID are required.", "err");
      return;
    }
    examMsg("Joining examination…");
    try {
      exam = await api("POST", "/exam/sessions", payload, false, true);
      examToken = exam.token;
      sessionStorage.setItem("netlab-exam-token", examToken);
      renderExam();
      const q = exam.questions[exam.currentIndex];
      if (q && (!topo.devices.length || confirm("Load the assigned topology for this question?"))) {
        await applyAssignedTopology(q.questionId, true);
      }
      examMsg(`Joined ${exam.examTitle}. Evidence capture is active.`, "ok");
    } catch (e) {
      examMsg(e.message, "err");
    }
  }

  function leaveExam() {
    exam = null;
    examToken = "";
    try { sessionStorage.removeItem("netlab-exam-token"); } catch {}
    renderExam();
    examMsg("Left the examination session. Existing evidence is retained on the server.");
  }

  function validateCurrentQuestion() {
    const issues = [];
    if (!exam) issues.push("No examination session is active.");
    if (!topo.devices.length) issues.push("The topology is empty.");
    const q = exam && exam.questions[exam.currentIndex];
    if (!q) issues.push("There is no active question.");
    return issues;
  }

  async function examSave(trigger = "save") {
    if (!exam || exam.status !== "active" || examBusy) return false;
    examBusy = true;
    try {
      const payload = await evidencePayload();
      payload.trigger = trigger;
      const res = await api("POST", "/exam/session/save", payload, false, true);
      exam.lastSaveAt = res.capturedAt;
      renderExam();
      examMsg(`Saved topology version ${res.snapshotVersion} for ${res.evidence.questionId}.`, "ok");
      return true;
    } catch (e) {
      examMsg("Save failed: " + e.message + " (your work remains in the local autosave; it will retry).", "err");
      return false;
    } finally {
      examBusy = false;
    }
  }

  async function examPreview() {
    if (!exam || examBusy) return;
    examBusy = true;
    try {
      const payload = await evidencePayload();
      const res = await fetch("/api/exam/session/preview-pdf", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Workspace": WID,
                   "X-Netlab-Exam-Token": examToken },
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
      const url = URL.createObjectURL(await res.blob());
      window.open(url, "_blank", "noopener");
      setTimeout(() => URL.revokeObjectURL(url), 60_000);
      examMsg("Provisional PDF opened in a new tab.", "ok");
    } catch (e) {
      examMsg("Preview failed: " + e.message, "err");
    } finally {
      examBusy = false;
    }
  }

  async function examSubmit() {
    if (!exam || examBusy) return;
    const issues = validateCurrentQuestion();
    if (issues.length) { examMsg("Cannot submit: " + issues.join(" "), "err"); return; }
    const q = exam.questions[exam.currentIndex];
    const dev = await api("GET", "/exam/session/evidence", undefined, false, true).catch(() => ({}));
    const commandCount = Object.values(dev.commandHistories || {}).reduce((n, h) => n + (h.commandCount || 0), 0);
    if (!commandCount && !confirm("No commands have been recorded for this question. Submit anyway?")) return;
    if (!confirm(`Submit and lock question "${q.title || q.questionId}"? This cannot be undone.`)) return;
    examBusy = true;
    try {
      const payload = await evidencePayload();
      const res = await api("POST", "/exam/session/submit", payload, false, true);
      examMsg(`Submitted ${res.questionId} (v${res.version}); PDF SHA-256 ${res.pdfSha256.slice(0, 12)}…`, "ok");
      exam = await api("GET", "/exam/session", undefined, false, true);
      renderExam();
      const next = exam.questions[exam.currentIndex];
      if (next && next.questionId !== q.questionId) {
        await applyAssignedTopology(next.questionId, true);
        examMsg(`Submitted ${res.questionId}. Now working on ${next.title || next.questionId}.`, "ok");
      }
    } catch (e) {
      // A dropped response can mean the first submit succeeded. Refresh before
      // reporting an error so the student never submits the same question twice.
      try {
        const fresh = await api("GET", "/exam/session", undefined, false, true);
        if (fresh.submittedQuestions.includes(q.questionId)) {
          exam = fresh; renderExam();
          examMsg("Submission completed (the first request reached the server).", "ok");
        } else examMsg("Submit failed: " + e.message, "err");
      } catch { examMsg("Submit failed: " + e.message, "err"); }
    } finally {
      examBusy = false;
    }
  }

  function saveBase64(base64, filename, mime) {
    const bin = atob(base64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const url = URL.createObjectURL(new Blob([bytes], { type: mime }));
    const a = document.createElement("a");
    a.href = url; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }

  async function examFinal() {
    if (!exam || examBusy) return;
    if (!confirm("Final Submit locks every remaining question and generates the PDF/ZIP package. Continue?")) return;
    examBusy = true;
    try {
      const payload = await evidencePayload();
      const res = await api("POST", "/exam/session/final", payload, false, true);
      saveBase64(res.zipBase64, `netlab-${exam.examId}-${exam.studentId}.zip`, "application/zip");
      exam = await api("GET", "/exam/session", undefined, false, true);
      renderExam();
      examMsg(`Examination completed. ${res.questionsFinalized} final question report(s) packaged.`, "ok");
    } catch (e) {
      try {
        const fresh = await api("GET", "/exam/session", undefined, false, true);
        if (fresh.status === "completed") {
          exam = fresh; renderExam();
          const zip = await fetch("/api/exam/session/package", {
            headers: { "X-Netlab-Exam-Token": examToken, "X-Workspace": WID },
          });
          if (zip.ok) {
            const blob = await zip.blob();
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url; a.download = `netlab-${exam.examId}-${exam.studentId}.zip`;
            a.click(); setTimeout(() => URL.revokeObjectURL(url), 60_000);
          }
          examMsg("Examination was already completed; evidence package downloaded.", "ok");
        } else examMsg("Final submit failed: " + e.message, "err");
      } catch { examMsg("Final submit failed: " + e.message, "err"); }
    } finally {
      examBusy = false;
    }
  }

  $("examBtn").addEventListener("click", () => openWindow("examPanel"));
  $("examJoinBtn").addEventListener("click", joinExam);
  $("examLeaveBtn").addEventListener("click", leaveExam);
  $("examSaveBtn").addEventListener("click", () => examSave("save"));
  $("examPreviewBtn").addEventListener("click", examPreview);
  $("examSubmitBtn").addEventListener("click", examSubmit);
  $("examFinalBtn").addEventListener("click", examFinal);

  // Periodic evidence capture (45 s): bounded API rate, snapshots are versioned.
  setInterval(() => {
    if (exam && exam.status === "active" && navigator.onLine) {
      examSnapshot("periodic").catch(() => {});
    }
  }, 45_000);

  // Keep the serverless function warm while a lab tab is open. With 30+ active
  // tabs this removes the cold-start spike on the first topology fetch.
  setInterval(() => {
    fetch("/api/healthz", { cache: "no-store" }).catch(() => {});
  }, 60_000);

  // --------------------------------------------------------------- capture
  function stopCaptureFeed() {
    if (liveES) {
      liveES.close();
      liveES = null;
    }
    feedBusy = false;
  }

  function startCaptureFeed() {
    stopCaptureFeed();
    feedFrames = [];
    feedBusy = true;
    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      if (liveES) { liveES.close(); liveES = null; }
      feedBusy = false;
      lastCapture = feedFrames.slice();
      if (sim.state !== "running") setSimState("ready");
      if (feedFrames.length) toast(`${feedFrames.length} frames captured — Run replays them.`, "ok");
    };
    try {
      const es = new EventSource(`/api/capture/stream?workspace=${encodeURIComponent(WID)}&gap=0`);
      liveES = es;
      es.onmessage = (ev) => {
        try {
          const f = JSON.parse(ev.data);
          feedFrames.push(f);
          appendFrame(f);
          refreshCapView();
          if (!$("analyzer").classList.contains("hidden")) autoSelectLast();
          updateAnalyzerCount();
        } catch { /* ignore malformed frame */ }
      };
      es.addEventListener("end", () => { es.close(); if (liveES === es) liveES = null; finish(); });
      es.onerror = () => { es.close(); if (liveES === es) liveES = null; finish(); };
    } catch {
      feedBusy = false;
      toast("Could not open the capture stream.", "err");
    }
  }

  // -------------------------------------------------------------- analyzer
  function protoClass(c) {
    const p = String(c.protocol || "").toLowerCase();
    if (p.includes("arp")) return "r-arp";
    if (p.includes("dhcp")) return "r-dhcp";
    if (p.includes("dns")) return "r-dhcp";
    if (p.includes("icmp")) return "r-icmp";
    if (p.includes("tcp")) return "r-ip";
    if (p.includes("udp")) return "r-ip";
    return "r-ip";
  }

  function endpointIP(c, side) {
    for (const L of c.layers || []) {
      if (L.name && L.name.startsWith("Internet Protocol")) {
        for (const [k, v] of L.fields || []) {
          if (side === "src" && k === "Source Address") return v;
          if (side === "dst" && k === "Destination Address") return v;
        }
      }
      if (L.name && L.name.startsWith("Address Resolution")) {
        for (const [k, v] of L.fields || []) {
          if (side === "src" && k === "Sender IP address") return v;
          if (side === "dst" && k === "Target IP address") return v;
        }
      }
    }
    return side === "src" ? c.from?.device || "?" : c.to?.device || "?";
  }

  function frameInfo(c) {
    const layers = c.layers || [];
    const get = (name, key) => {
      const L = layers.find((x) => (x.name || "").startsWith(name));
      if (!L) return null;
      const f = (L.fields || []).find((p) => p[0] === key);
      return f ? f[1] : null;
    };
    const p = String(c.protocol || "").toUpperCase();
    if (p === "ARP") {
      const op = get("Address Resolution", "Opcode") || "";
      return op.startsWith("request")
        ? `Who has ${get("Address Resolution", "Target IP address")}? Tell ${get("Address Resolution", "Sender IP address")}`
        : `${get("Address Resolution", "Sender IP address")} is at ${get("Address Resolution", "Sender MAC address")}`;
    }
    if (p === "ICMP") {
      const t = get("Internet Control Message", "Type") || "";
      const id = get("Internet Control Message", "Identifier");
      const seq = get("Internet Control Message", "Sequence Number");
      const kind = t.includes("reply") ? "Echo (ping) reply" : t.includes("request") ? "Echo (ping) request" : t;
      return `${kind}   id=${id}, seq=${seq}, ttl=${get("Internet Protocol", "Time to Live")}`;
    }
    if (p === "DHCP") {
      const L = layers.find((x) => (x.name || "").startsWith("Dynamic Host"));
      return L && L.fields && L.fields.length ? L.fields[0][1] : c.summary;
    }
    if (p === "DNS") {
      const L = layers.find((x) => (x.name || "").startsWith("Domain Name System"));
      if (!L) return c.summary || "";
      const m = Object.fromEntries((L.fields || []).map((p) => [p[0], p[1]]));
      if ((m.Type || "").toLowerCase() === "query") return `Standard query ${m["Transaction ID"] || ""} ${m["Query Type"] || "A"} ${m.Name || ""}`.trim();
      if (m.Answer) return `Standard query response ${m["Transaction ID"] || ""} ${m["Query Type"] || "A"} ${m.Name || ""} ${m.Answer}`.trim();
      return `Standard query response ${m["Transaction ID"] || ""} ${m["Response Code"] || "NXDOMAIN"} ${m.Name || ""}`.trim();
    }
    if (p === "TCP") {
      const L = layers.find((x) => (x.name || "").startsWith("Transmission Control Protocol"));
      if (!L) return c.summary || "";
      const m = Object.fromEntries((L.fields || []).map((p) => [p[0], p[1]]));
      return `${m["Source Port"]} → ${m["Destination Port"]} [${m.Flags}] Seq=${m["Sequence Number"]} Ack=${m["Acknowledgment Number"]} Win=${m.Window}`;
    }
    return c.summary || (layers.length ? layers[layers.length - 1].name : "");
  }

  function matchFilter(c, expr) {
    if (!expr) return true;
    const clauses = expr.toLowerCase().split(/\s+(?:and|&&)\s+/).filter(Boolean);
    return clauses.every((cl) => matchClause(c, cl.trim()));
  }

  function matchClause(c, cl) {
    const proto = String(c.protocol || "").toLowerCase();
    const protos = (c.protocols || []).map((p) => String(p).toLowerCase());
    let m;
    if ((m = cl.match(/^ip\.addr\s*==\s*(.+)$/))) {
      const ip = m[1].trim();
      return endpointIP(c, "src") === ip || endpointIP(c, "dst") === ip;
    }
    if ((m = cl.match(/^ip\.src\s*==\s*(.+)$/))) return endpointIP(c, "src") === m[1].trim();
    if ((m = cl.match(/^ip\.dst\s*==\s*(.+)$/))) return endpointIP(c, "dst") === m[1].trim();
    if ((m = cl.match(/^vlan\s*==\s*(\d+)$/))) return String(c.vlan || "") === m[1];
    if (cl === "vlan") return !!c.vlan;
    if (["arp", "icmp", "dhcp", "dns", "tcp", "ip", "udp", "eth", "ipv4", "ipv6"].includes(cl)) {
      return proto === cl || protos.includes(cl) || (cl === "ip" && protos.includes("ip")) || (cl === "udp" && protos.includes("udp")) || (cl === "tcp" && protos.includes("tcp"));
    }
    return `${c.from?.device || ""} ${c.to?.device || ""} ${c.summary || ""}`.toLowerCase().includes(cl);
  }

  function appendFrame(c) {
    const f = Object.assign({}, c);
    f.no = cap.log.length + 1;
    cap.log.push(f);
    return f;
  }

  function frameByNo(no) {
    return cap.log.find((c) => c.no === no);
  }

  function updateAnalyzerCount() {
    $("anCount").textContent = `${cap.log.length} frame${cap.log.length === 1 ? "" : "s"}` +
      (cap.expr ? ` · ${cap.rows.length} shown` : "");
  }

  function refreshCapView() {
    cap.rows = cap.log.filter((c) => matchFilter(c, cap.expr));
    renderCapRows();
    updateAnalyzerCount();
    const sel = cap.sel >= 0 ? frameByNo(cap.sel) : null;
    if (!sel) {
      if (cap.sel >= 0) {
        cap.sel = -1;
        renderDetail(null);
        renderHex(null);
      }
    } else {
      renderDetail(sel);
      renderHex(sel);
    }
    if (!$("an-stats").classList.contains("hidden")) renderStats();
  }

  function renderCapRows() {
    const tb = $("capRows");
    tb.innerHTML = "";
    cap.rows.forEach((c) => {
      const tr = document.createElement("tr");
      tr.className = protoClass(c);
      tr.dataset.no = c.no;
      if (c.no === cap.sel) tr.classList.add("sel");
      tr.innerHTML =
        `<td class="c-no">${c.no}</td>` +
        `<td class="c-time">${Number(c.time || 0).toFixed(6)}</td>` +
        `<td class="c-src">${esc(endpointIP(c, "src"))}</td>` +
        `<td class="c-dst">${esc(endpointIP(c, "dst"))}</td>` +
        `<td class="c-proto"><span class="pf">${esc(c.protocol)}</span></td>` +
        `<td class="c-info">${esc(frameInfo(c))}</td>`;
      tr.addEventListener("click", () => selectCap(c.no, true));
      tr.addEventListener("dblclick", () => {
        selectCap(c.no, true);
        setAnalyzerTab("details");
      });
      tb.appendChild(tr);
    });
    const pane = $("capRows").closest(".an-listpane");
    if (pane) pane.classList.toggle("empty", cap.rows.length === 0);
    const emptySpan = $("capEmpty").querySelector("span:last-child");
    if (emptySpan) {
      emptySpan.textContent = cap.log.length
        ? "No frames match the current display filter."
        : "Run a ping from a host terminal to see traffic here.";
    }
  }

  function autoSelectLast() {
    if (!cap.rows.length) return;
    selectCap(cap.rows[cap.rows.length - 1].no, false);
  }

  function selectCap(no, scroll) {
    cap.sel = no;
    const c = frameByNo(no);
    $("capRows").querySelectorAll("tr").forEach((tr) =>
      tr.classList.toggle("sel", Number(tr.dataset.no) === no));
    if (scroll) {
      const row = $("capRows").querySelector(`tr[data-no="${no}"]`);
      if (row) row.scrollIntoView({ block: "nearest" });
    }
    renderDetail(c);
    renderHex(c);
    crossHighlight(c);
  }

  function renderDetail(c) {
    const box = $("capDetail");
    if (!c) {
      box.innerHTML = `<div class="placeholder">Select a packet to inspect its layers.</div>`;
      return;
    }
    box.innerHTML = "";
    (c.layers || []).forEach((L, li) => {
      const node = document.createElement("div");
      node.className = "tl" + (li === 0 ? " collapsed" : "");
      const fields = (L.fields || []).map(([k, v]) => {
        const gen = /^\[.*\]$/.test(k) || /^\[.*\]$/.test(String(v));
        const cls = k.includes("Source") || k.includes("Sender") ? " hl-src"
          : k.includes("Destination") || k.includes("Target") ? " hl-dst" : "";
        return `<div class="tf${gen ? " gen" : ""}${cls}"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`;
      }).join("");
      node.innerHTML =
        `<div class="tl-head"><span class="tl-tw">${li === 0 ? "▸" : "▾"}</span><span>${esc(L.name)}</span></div>` +
        `<div class="tl-fields">${fields}</div>`;
      const head = node.querySelector(".tl-head");
      head.addEventListener("click", () => {
        node.classList.toggle("collapsed");
        node.querySelector(".tl-tw").textContent = node.classList.contains("collapsed") ? "▸" : "▾";
        highlightBytes(L.range);
      });
      head.addEventListener("mouseenter", () => highlightBytes(L.range));
      box.appendChild(node);
    });
  }

  function renderHex(c) {
    const pre = $("capHex");
    if (!c || !c.bytes) {
      pre.textContent = "";
      return;
    }
    const b = c.bytes;
    let html = "";
    for (let off = 0; off < b.length; off += 16) {
      const hexCells = [];
      let asc = "";
      for (let i = 0; i < 16; i++) {
        if (off + i < b.length) {
          const v = b[off + i];
          hexCells.push(`<span class="hb" data-i="${off + i}">${v.toString(16).padStart(2, "0")}</span>`);
          asc += `<span class="hb" data-i="${off + i}">${v >= 32 && v < 127 ? esc(String.fromCharCode(v)) : "."}</span>`;
        } else {
          hexCells.push("  ");
          asc += " ";
        }
      }
      const left = hexCells.slice(0, 8).join(" ");
      const right = hexCells.slice(8).join(" ");
      html += `<span class="off">${off.toString(16).padStart(4, "0")}</span>  ${left}  ${right}   <span class="asc">${asc}</span>\n`;
    }
    pre.innerHTML = html;
  }

  function highlightBytes(range) {
    const pre = $("capHex");
    pre.querySelectorAll(".hl").forEach((e) => e.classList.remove("hl"));
    if (!range) return;
    const [lo, hi] = range;
    pre.querySelectorAll(".hb").forEach((e) => {
      const i = Number(e.dataset.i);
      if (i >= lo && i < hi) e.classList.add("hl");
    });
  }

  function linkKeyBetween(d1, d2) {
    for (const ln of topo.links) {
      if ((ln.a.device === d1 && ln.b.device === d2) || (ln.a.device === d2 && ln.b.device === d1)) {
        return linkKey(ln);
      }
    }
    return null;
  }

  function crossHighlight(c) {
    linksEl.querySelectorAll(".flash").forEach((l) => l.classList.remove("flash"));
    nodesEl.querySelectorAll(".node.xhl").forEach((n) => n.classList.remove("xhl"));
    if (!c || !c.from || !c.to) return;
    const key = linkKeyBetween(c.from.device, c.to.device);
    if (key) {
      const line = linksEl.querySelector(`line[data-key="${CSS.escape(key)}"]`);
      if (line) line.classList.add("flash");
    }
    for (const d of [c.from.device, c.to.device]) {
      nodesEl.querySelector(`.node[data-name="${CSS.escape(d)}"]`)?.classList.add("xhl");
    }
  }

  function renderStats() {
    const box = $("anStats");
    if (!cap.log.length) {
      box.innerHTML = `<div class="muted">No captured frames yet. Run a reachability test or a ping from a host console, then inspect the statistics here.</div>`;
      return;
    }
    const total = cap.log.length;
    const bytes = cap.log.reduce((a, c) => a + (Number(c.length) || 0), 0);
    const times = cap.log.map((c) => Number(c.time) || 0);
    const duration = Math.max(...times) - Math.min(...times);
    const protos = {};
    for (const c of cap.log) {
      const p = c.protocol || "Unknown";
      protos[p] = (protos[p] || 0) + 1;
    }
    const flows = {};
    for (const c of cap.log) {
      const k = `${c.from?.device || "?"} → ${c.to?.device || "?"}`;
      flows[k] = (flows[k] || 0) + 1;
    }
    const topProtos = Object.entries(protos).sort((a, b) => b[1] - a[1]);
    const topFlows = Object.entries(flows).sort((a, b) => b[1] - a[1]).slice(0, 8);
    const maxP = Math.max(...topProtos.map((x) => x[1]), 1);
    const maxF = Math.max(...topFlows.map((x) => x[1]), 1);

    let html = `<div class="stat-grid">
      <div class="stat-card"><div class="k">Frames</div><div class="v">${total}</div></div>
      <div class="stat-card"><div class="k">Bytes</div><div class="v">${fmtBytes(bytes)}</div></div>
      <div class="stat-card"><div class="k">Duration</div><div class="v">${duration.toFixed(4)}<small>s</small></div></div>
      <div class="stat-card"><div class="k">Protocols</div><div class="v">${topProtos.length}</div></div>
    </div>`;
    html += `<table class="stat-table"><thead><tr><th>Protocol</th><th>Frames</th><th style="width:45%">Share</th></tr></thead><tbody>`;
    for (const [p, n] of topProtos) {
      html += `<tr><td>${esc(p)}</td><td>${n}</td><td><div class="stat-bar"><i style="width:${Math.round((n / maxP) * 100)}%"></i></div></td></tr>`;
    }
    html += `</tbody></table>`;
    html += `<table class="stat-table" style="margin-top:12px"><thead><tr><th>Conversation</th><th>Frames</th><th style="width:45%">Share</th></tr></thead><tbody>`;
    for (const [f, n] of topFlows) {
      html += `<tr><td>${esc(f)}</td><td>${n}</td><td><div class="stat-bar"><i style="width:${Math.round((n / maxF) * 100)}%"></i></div></td></tr>`;
    }
    html += `</tbody></table>`;
    box.innerHTML = html;
  }

  function fmtBytes(n) {
    if (n < 1024) return `${n}<small>B</small>`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)}<small>KB</small>`;
    return `${(n / 1048576).toFixed(2)}<small>MB</small>`;
  }

  function setAnalyzerTab(tab) {
    document.querySelectorAll(".an-tab").forEach((b) => {
      const on = b.dataset.antab === tab;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    for (const t of ["packets", "stats", "details"]) {
      $("an-" + t).classList.toggle("hidden", t !== tab);
    }
    if (tab === "stats") renderStats();
    if (tab === "details") {
      const c = cap.sel >= 0 ? frameByNo(cap.sel) : null;
      renderDetail(c);
      renderHex(c);
    }
  }

  document.querySelectorAll(".an-tab").forEach((b) => {
    b.addEventListener("click", () => setAnalyzerTab(b.dataset.antab));
  });

  function stopReplay(quiet = false) {
    if (sim.timer) clearTimeout(sim.timer);
    sim.timer = null;
    if (!quiet && sim.state === "running") setSimState("paused");
  }

  function clearCaptureState() {
    stopCaptureFeed();
    stopReplay(true);
    cap = { log: [], rows: [], sel: -1, expr: "" };
    refreshCapView();
    renderDetail(null);
    renderHex(null);
    $("capFilter").value = "";
    $("capFilter").classList.remove("bad");
    lastCapture = [];
    if (!$("an-stats").classList.contains("hidden")) renderStats();
  }

  $("clearCapBtn").addEventListener("click", () => {
    clearCaptureState();
    setSimState("stopped");
    toast("Packet capture cleared.");
  });

  function applyFilter() {
    const inp = $("capFilter");
    cap.expr = inp.value.trim();
    refreshCapView();
    inp.classList.toggle("bad", !!cap.expr && cap.rows.length === 0 && cap.log.length > 0);
  }

  $("capFilterApply").addEventListener("click", applyFilter);
  $("capFilter").addEventListener("keydown", (e) => { if (e.key === "Enter") applyFilter(); });
  $("capFilterClear").addEventListener("click", () => {
    $("capFilter").value = "";
    cap.expr = "";
    $("capFilter").classList.remove("bad");
    refreshCapView();
  });

  function buildFiltersMenu() {
    const menu = $("filtersMenu");
    menu.querySelectorAll("button").forEach((b) => {
      b.addEventListener("click", () => {
        $("capFilter").value = b.dataset.filter || "";
        applyFilter();
        menu.classList.add("hidden");
      });
    });
  }
  buildFiltersMenu();
  $("filtersBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    const menu = $("filtersMenu");
    menu.classList.toggle("hidden");
    closeMenus(menu);
  });

  $("pcapBtn").addEventListener("click", async () => {
    if (!cap.log.length) {
      toast("No captured frames to export.", "err");
      return;
    }
    try {
      const res = await fetch("/api/capture.pcap", { headers: { "X-Workspace": WID } });
      if (!res.ok) throw new Error("export failed");
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "netsim-capture.pcap";
      a.click();
      URL.revokeObjectURL(url);
      toast("PCAP exported.", "ok");
    } catch (e) {
      alert(e.message);
    }
  });

  // ------------------------------------------------------------- simulation
  function setSimState(state) {
    sim.state = state;
    const ind = $("simIndicator");
    ind.classList.remove("is-running", "is-paused", "is-stopped");
    if (state === "running") ind.classList.add("is-running");
    else if (state === "paused") ind.classList.add("is-paused");
    else if (state === "stopped") ind.classList.add("is-stopped");
    const labels = { ready: "Ready", running: "Running", paused: "Paused", stopped: "Stopped" };
    $("simText").textContent = `Simulation: ${labels[state] || "Ready"}`;
    $("statusSimText").textContent = labels[state] || "Ready";
    $("statusDot").style.background = state === "paused" ? "var(--amber)"
      : state === "stopped" ? "var(--text-3)" : "var(--green)";
    $("statusDot").style.boxShadow = state === "stopped" ? "none" : "";
    $("runBtn").disabled = state === "running";
    $("pauseBtn").disabled = state !== "running" && state !== "paused";
    $("stopBtn").disabled = state !== "running" && state !== "paused";
    $("pauseBtn").title = state === "paused" ? "Resume the replay" : "Pause the replay";
    const pauseText = [...$("pauseBtn").childNodes].find((n) => n.nodeType === 3 && n.textContent.trim());
    if (pauseText) pauseText.textContent = state === "paused" ? " Resume" : " Pause";
  }

  function startReplay() {
    if (feedBusy) {
      toast("A capture is still streaming — try again in a moment.");
      return;
    }
    if (!lastCapture.length) {
      toast("No simulated traffic yet. Run Ping / Reachability Test first.", "err");
      return;
    }
    if (sim.timer) clearTimeout(sim.timer);
    sim.frames = lastCapture.slice();
    sim.idx = 0;
    cap = { log: [], rows: [], sel: -1, expr: cap.expr };
    refreshCapView();
    renderDetail(null);
    renderHex(null);
    showAnalyzerPanel();
    setAnalyzerTab("packets");
    setSimState("running");
    sim.timer = setTimeout(replayTick, 120);
  }

  function replayTick() {
    if (sim.state !== "running") return;
    if (sim.idx >= sim.frames.length) {
      sim.timer = null;
      setSimState("ready");
      toast(`Replay complete — ${sim.frames.length} frame${sim.frames.length === 1 ? "" : "s"}.`, "ok");
      return;
    }
    const src = sim.frames[sim.idx++];
    const f = appendFrame(src);
    refreshCapView();
    autoSelectLast();
    const a = deviceByName(f.from?.device);
    const b = deviceByName(f.to?.device);
    if (a && b) {
      flyPacket(a.position, b.position, protoClass(f).slice(2));
      const key = linkKeyBetween(a.name, b.name);
      if (key) {
        const line = linksEl.querySelector(`line[data-key="${CSS.escape(key)}"]`);
        if (line) {
          line.classList.add("flash");
          setTimeout(() => line.classList.remove("flash"), 420);
        }
      }
    }
    sim.timer = setTimeout(replayTick, 300);
  }

  $("runBtn").addEventListener("click", () => {
    if (sim.state === "paused") {
      if (!sim.frames.length) { startReplay(); return; }
      setSimState("running");
      replayTick();
      return;
    }
    startReplay();
  });
  $("pauseBtn").addEventListener("click", () => {
    if (sim.state === "running") {
      if (sim.timer) clearTimeout(sim.timer);
      sim.timer = null;
      setSimState("paused");
    } else if (sim.state === "paused") {
      setSimState("running");
      replayTick();
    }
  });
  $("stopBtn").addEventListener("click", () => {
    if (sim.timer) clearTimeout(sim.timer);
    sim.timer = null;
    sim.idx = 0;
    sim.frames = [];
    setSimState("stopped");
  });

  function flyPacket(from, to, proto) {
    const dot = document.createElementNS(SVGNS, "circle");
    dot.setAttribute("r", "4.5");
    dot.setAttribute("class", `packet ${proto}`);
    linksEl.appendChild(dot);
    const t0 = performance.now();
    const dur = 400;
    function step(now) {
      const k = Math.min(1, (now - t0) / dur);
      dot.setAttribute("cx", from.x + (to.x - from.x) * k);
      dot.setAttribute("cy", from.y + (to.y - from.y) * k);
      if (k < 1) requestAnimationFrame(step);
      else dot.remove();
    }
    requestAnimationFrame(step);
  }

  // ------------------------------------------------------------------ ping
  function refreshPingSources() {
    const sel = $("pingSrc");
    if (!sel) return;
    const cur = sel.value;
    const hosts = topo.devices.filter((d) =>
      d.kind === "host" && (d.interfaces || []).some((i) => i.ip));
    sel.innerHTML = "";
    if (!hosts.length) {
      const o = document.createElement("option");
      o.textContent = "No host with an IP address";
      o.disabled = true;
      sel.appendChild(o);
      $("pingRun").disabled = true;
      return;
    }
    for (const d of hosts) {
      const ip = (d.interfaces || []).find((i) => i.ip)?.ip || "";
      const o = document.createElement("option");
      o.value = d.name;
      o.textContent = `${d.hostname || d.name} — ${ip}`;
      sel.appendChild(o);
    }
    if (hosts.some((d) => d.name === cur)) sel.value = cur;
    $("pingRun").disabled = false;
  }

  $("pingBtn").addEventListener("click", openPingModal);

  function openPingModal() {
    refreshPingSources();
    const hosts = topo.devices.filter((d) =>
      d.kind === "host" && (d.interfaces || []).some((i) => i.ip));
    if (hosts.length >= 2 && !$("pingDst").value) {
      const src = $("pingSrc").value;
      const other = hosts.find((d) => d.name !== src);
      const ip = other ? (other.interfaces.find((i) => i.ip) || {}).ip : "";
      if (ip) $("pingDst").value = ip;
    }
    openModal("pingModal");
    setTimeout(() => $("pingDst").focus(), 0);
  }

  $("pingRun").addEventListener("click", async () => {
    const src = $("pingSrc").value;
    const dst = $("pingDst").value.trim();
    const out = $("pingOut");
    if (!src || !dst) {
      out.textContent = "Pick a source host and a destination IP.";
      return;
    }
    $("pingRun").disabled = true;
    $("pingRun").textContent = "Pinging…";
    out.textContent = `Pinging ${dst} from ${src}…`;
    try {
      const res = await api("POST", "/ping", { src, dst, count: 4 });
      if (!res.ok) {
        out.textContent = "% " + res.error;
        return;
      }
      const dots = (res.results || []).map((r) => (r.reply ? "Reply" : "Request timed out")).join("\n");
      out.textContent = `Pinging ${dst} from ${src}:\n${dots}\n\n` +
        `Packets: Sent = ${res.sent}, Received = ${res.received}, Lost = ${res.sent - res.received} (${res.loss_pct}% loss)`;
      const frames = res.capture || [];
      lastCapture = frames.slice();
      cap.log = [];
      cap.sel = -1;
      for (const f of frames) appendFrame(f);
      refreshCapView();
      showAnalyzerPanel();
      setAnalyzerTab("packets");
      autoSelectLast();
      if (sim.state !== "running") setSimState("ready");
      toast(`${res.received}/${res.sent} replies · ${frames.length} frames captured.`, res.received ? "ok" : "err");
      if (res.received) setTimeout(() => closeModal("pingModal"), 650);
    } catch (e) {
      out.textContent = "% " + e.message;
      alert(e.message);
    } finally {
      $("pingRun").disabled = false;
      $("pingRun").textContent = "Send 4 echoes";
    }
  });

  // ------------------------------------------------------------- templates
  async function loadTemplates() {
    if (templatesCache) return templatesCache;
    const res = await api("GET", "/templates");
    templatesCache = res.templates || [];
    return templatesCache;
  }

  async function openTemplates() {
    openModal("templatesModal");
    const list = $("templateList");
    if (!templatesCache) list.innerHTML = `<div class="muted">Loading templates…</div>`;
    try {
      const templates = await loadTemplates();
      const groups = {};
      for (const t of templates) (groups[t.category] ||= []).push(t);
      list.innerHTML = "";
      for (const [cat, items] of Object.entries(groups)) {
        const g = document.createElement("div");
        g.className = "tpl-group";
        const h = document.createElement("h5");
        h.textContent = cat;
        g.appendChild(h);
        const grid = document.createElement("div");
        grid.className = "tpl-grid";
        for (const t of items) {
          const card = document.createElement("div");
          card.className = "tpl-card";
          card.innerHTML =
            `<div class="tpl-title">${esc(t.name)}</div>` +
            `<div class="tpl-meta">${esc(t.level || "")} · ${t.devices} devices · ${t.links} links${t.checks ? " · " + t.checks + " checks" : ""}</div>` +
            `<div class="tpl-obj">${esc(t.objective || "")}</div>` +
            `<div class="tpl-foot"><span class="tpl-meta">${esc(t.id)}</span><button class="btn" type="button">Load lab</button></div>`;
          const btn = card.querySelector("button");
          btn.addEventListener("click", async () => {
            if (!confirm(`Load "${t.name}"? This replaces the current topology.`)) return;
            btn.disabled = true;
            btn.textContent = "Loading…";
            try {
              const res = await api("POST", "/templates/apply", { id: t.id });
              resetRuntimeForWorkspace(res.topology);
              closeModal("templatesModal");
              scheduleFit();
              toast(`Loaded "${res.name}"${res.errors?.length ? ` with ${res.errors.length} issue(s)` : ""}.`,
                res.errors?.length ? "err" : "ok");
              if (res.errors?.length) console.warn("template issues", res.errors);
            } catch (e) {
              alert(e.message);
              btn.disabled = false;
              btn.textContent = "Load lab";
            }
          });
          grid.appendChild(card);
        }
        g.appendChild(grid);
        list.appendChild(g);
      }
      if (!templates.length) list.innerHTML = `<div class="muted">No templates available.</div>`;
    } catch (e) {
      list.innerHTML = `<div class="muted">Failed to load templates: ${esc(e.message)}</div>`;
    }
  }

  // ---------------------------------------------------------- topology I/O
  const TOPO_KEY = "netsim-topologies";

  function topoStore() {
    try { return JSON.parse(localStorage.getItem(TOPO_KEY)) || {}; }
    catch { return {}; }
  }
  function topoStoreSave(store) {
    localStorage.setItem(TOPO_KEY, JSON.stringify(store));
  }
  function topoSorted() {
    return Object.values(topoStore()).sort((a, b) => (b.savedAt || 0) - (a.savedAt || 0));
  }
  function topoMsg(text, isErr = false) {
    const el = $("topoMsg");
    el.textContent = text || "";
    el.classList.toggle("err", !!isErr);
  }
  function validSpec(spec) {
    return spec && typeof spec === "object" && Array.isArray(spec.devices) && Array.isArray(spec.links);
  }

  function downloadSpec(name, spec) {
    const safe = String(name || "topology").replace(/[^\w.-]+/g, "_");
    const blob = new Blob([JSON.stringify(spec, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = safe + ".pkt";
    a.click();
    URL.revokeObjectURL(url);
  }

  async function applySpec(spec) {
    const res = await api("POST", "/lab/apply", { spec });
    resetRuntimeForWorkspace(res.topology);
    scheduleFit();
    return res;
  }

  function resetRuntimeForWorkspace(t) {
    topo = t;
    ensurePositions();
    selected = null;
    selectedLinkId = null;
    hwCache = null;
    inspectorSeq++;
    consoleOpen = [];
    activeConsole = null;
    for (const k of Object.keys(cliHistory)) delete cliHistory[k];
    for (const k of Object.keys(cmdHist)) delete cmdHist[k];
    for (const k of Object.keys(histPos)) delete histPos[k];
    for (const k of Object.keys(prompts)) delete prompts[k];
    clearCaptureState();
    setSimState("ready");
    hideConnectionPanel();
    showInspectorEmpty();
    setMode("none");
    showConsolePanel();
    renderAll();
  }

  function renderTopoList() {
    const ul = $("topoList");
    const items = topoSorted();
    ul.innerHTML = "";
    if (!items.length) {
      ul.innerHTML = `<li class="topo-empty">No saved topologies yet. Save one above for quick access.</li>`;
      return;
    }
    for (const it of items) {
      const count = (it.spec?.devices || []).length;
      const li = document.createElement("li");
      li.className = "topo-item";
      li.innerHTML =
        `<div class="topo-meta"><div class="topo-name"></div>` +
        `<div class="topo-sub">${count} device${count === 1 ? "" : "s"} · ${it.savedAt ? new Date(it.savedAt).toLocaleString() : ""}</div></div>` +
        `<div class="topo-actions">` +
        `<button data-act="load" type="button">Load</button>` +
        `<button data-act="rename" type="button">Rename</button>` +
        `<button data-act="download" type="button">Download</button>` +
        `<button data-act="delete" class="danger" type="button">Delete</button>` +
        `</div>`;
      li.querySelector(".topo-name").textContent = it.name;
      li.querySelector('[data-act="load"]').addEventListener("click", async () => {
        if (topo.devices.length && !confirm(`Load "${it.name}"? This replaces the current topology.`)) return;
        try {
          const res = await applySpec(it.spec);
          closeModal("libraryModal");
          topoMsg("");
          toast(`Loaded "${it.name}"${res.errors?.length ? ` with ${res.errors.length} issue(s)` : ""}.`,
            res.errors?.length ? "err" : "ok");
        } catch (e) {
          topoMsg("% " + e.message, true);
        }
      });
      li.querySelector('[data-act="rename"]').addEventListener("click", () => {
        const name = prompt("Rename topology:", it.name);
        if (!name || !name.trim()) return;
        const store = topoStore();
        store[it.id].name = name.trim();
        topoStoreSave(store);
        renderTopoList();
        topoMsg(`Renamed to "${name.trim()}".`);
      });
      li.querySelector('[data-act="download"]').addEventListener("click", () => {
        downloadSpec(it.name, it.spec);
      });
      li.querySelector('[data-act="delete"]').addEventListener("click", () => {
        if (!confirm(`Delete "${it.name}" from the library?`)) return;
        const store = topoStore();
        delete store[it.id];
        topoStoreSave(store);
        renderTopoList();
        topoMsg(`Deleted "${it.name}".`);
      });
      ul.appendChild(li);
    }
  }

  function openLibrary() {
    openModal("libraryModal");
    renderTopoList();
    topoMsg("");
    setTimeout(() => $("topoName").focus(), 0);
  }

  $("saveBtn").addEventListener("click", () => {
    openLibrary();
    // The existing "Save" button also captures examination evidence when a
    // session is active; the topology library itself is unchanged.
    if (exam && exam.status === "active") examSave("save");
  });
  $("openBtn").addEventListener("click", openLibrary);

  $("topoSaveBtn").addEventListener("click", async () => {
    const name = $("topoName").value.trim();
    if (!name) {
      topoMsg("Enter a name to save this topology.", true);
      $("topoName").focus();
      return;
    }
    try {
      const spec = await api("GET", "/lab/export");
      const store = topoStore();
      const existing = Object.values(store).find((t) => t.name.toLowerCase() === name.toLowerCase());
      if (existing && !confirm(`A topology named "${existing.name}" exists. Overwrite it?`)) return;
      const id = existing ? existing.id : "t-" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
      store[id] = { id, name, savedAt: Date.now(), spec };
      topoStoreSave(store);
      $("topoName").value = "";
      renderTopoList();
      topoMsg(`Saved "${name}" (${(spec.devices || []).length} devices).`);
      toast(`Topology "${name}" saved.`, "ok");
    } catch (e) {
      topoMsg("% " + e.message, true);
    }
  });

  $("topoDownloadBtn").addEventListener("click", async () => {
    try {
      const spec = await api("GET", "/lab/export");
      const name = $("topoName").value.trim() || "topology";
      downloadSpec(name, spec);
      topoMsg(`Exported "${name}.pkt".`);
    } catch (e) {
      topoMsg("% " + e.message, true);
    }
  });

  $("topoImportBtn").addEventListener("click", () => $("topoImportFile").click());
  $("topoImportFile").addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = async () => {
      let spec;
      try {
        spec = JSON.parse(reader.result);
      } catch (e) {
        topoMsg("% invalid .pkt file: " + e.message, true);
        return;
      }
      if (!validSpec(spec)) {
        topoMsg("% not a topology file (missing devices/links).", true);
        return;
      }
      const base = file.name.replace(/\.(pkt|json)$/i, "") || "Imported topology";
      const store = topoStore();
      let name = base, n = 2;
      while (Object.values(store).some((t) => t.name === name)) name = `${base} (${n++})`;
      const id = "t-" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
      store[id] = { id, name, savedAt: Date.now(), spec };
      topoStoreSave(store);
      renderTopoList();
      try {
        const res = await applySpec(spec);
        topoMsg(`Imported & loaded "${name}"${res.errors?.length ? ` with ${res.errors.length} issue(s)` : ""}.`,
          !!res.errors?.length);
      } catch (e) {
        topoMsg(`Imported "${name}" (load failed: ${e.message}).`, true);
      }
    };
    reader.readAsText(file);
    ev.target.value = "";
  });

  // ---------------------------------------------------------------- sample
  async function loadSample() {
    if (topo.devices.length && !confirm("Load the sample topology? This replaces the current canvas.")) return;
    try {
      const t = await api("POST", "/sample");
      resetRuntimeForWorkspace(t);
      scheduleFit();
      toast("Sample topology loaded.", "ok");
    } catch (e) {
      alert(e.message);
    }
  }

  $("deskCmdBtn")?.addEventListener("click", () => { if (selected) { setInspectorTab("cli"); openConsoleFor(selected); } });
  $("deskIpBtn")?.addEventListener("click", async () => {
    if (!selected) return;
    try { const r = await api("POST", "/cli", {device:selected, command:"ipconfig"}); $("deskOut").textContent = r.output || "(no output)"; }
    catch(e){ $("deskOut").textContent = e.message; }
  });
  $("deskPingBtn")?.addEventListener("click", () => { $("testModal").classList.remove("hidden"); });
  $("deskBrowseBtn")?.addEventListener("click", async () => {
    const url = $("deskUrl")?.value?.trim(); if (!url) return;
    try {
      const r = await api("POST", "/services/http", {url, source:selected});
      if (r.ok) $("deskOut").textContent = `HTTP ${r.status} ${r.host}${r.path}\n\n${r.content}`;
      else $("deskOut").textContent = `Error: ${r.error}`;
    } catch(e){ $("deskOut").textContent = e.message; }
  });
  $("sampleBtn").addEventListener("click", loadSample);
  $("emptySampleBtn").addEventListener("click", loadSample);
  $("emptyLabBtn").addEventListener("click", openTemplates);

  // ------------------------------------------------------------------ tutor
  const TUTOR_SYS =
    "You are NetSim Tutor, an expert Cisco networking instructor embedded in a " +
    "network simulator. Answer networking questions accurately and concisely. " +
    "When given topology facts, diagnose the root cause and give the exact IOS fix.";

  function setAIStatus(txt) { $("tutorAIStatus").textContent = txt || ""; }

  $("tutorLoadBtn").addEventListener("click", async () => {
    const ai = window.NetSimTutorAI;
    if (!ai) {
      setAIStatus("unavailable in this browser");
      return;
    }
    if (ai.state() === "ready") {
      $("tutorUseAI").checked = true;
      setAIStatus(`ready · ${ai.backend}`);
      return;
    }
    setAIStatus("loading… first use downloads the model, then it is cached");
    $("tutorLoadBtn").disabled = true;
    try {
      await ai.load((p) => {
        if (p && p.status === "progress" && p.total) {
          const pct = Math.round((p.loaded / p.total) * 100);
          setAIStatus(`downloading ${p.file || "model"}: ${pct}%`);
        } else if (p && p.status) {
          setAIStatus(p.status + (p.file ? ` ${p.file}` : ""));
        }
      });
      $("tutorUseAI").checked = true;
      setAIStatus(`ready · ${ai.backend}`);
    } catch (e) {
      setAIStatus("failed to load — rules engine will answer");
    } finally {
      $("tutorLoadBtn").disabled = false;
    }
  });

  function groundingFromTutor(res) {
    if (!res || !res.findings || !res.findings.length) {
      return "No specific misconfiguration was detected by the live topology scan.";
    }
    return "Live topology scan found:\n" + res.findings.map((f) => "- " + f).join("\n");
  }

  $("tutorBtn").addEventListener("click", async () => {
    const q = $("tutorQ").value.trim();
    const out = $("tutorOut");
    if (!q) {
      out.textContent = "% ask a question first";
      return;
    }
    out.textContent = "Analysing the live topology…";
    const btn = $("tutorBtn");
    btn.disabled = true;
    let res = null;
    try {
      res = await api("POST", "/tutor", { question: q });
    } catch {
      /* the scan is optional for general questions */
    }
    const ai = window.NetSimTutorAI;
    const useAI = $("tutorUseAI").checked && ai && ai.state() === "ready";
    if (useAI) {
      try {
        out.textContent = "Thinking (on-device)…";
        const ans = await ai.answer([
          { role: "system", content: TUTOR_SYS },
          { role: "user", content: `${groundingFromTutor(res)}\n\nQuestion: ${q}` },
        ]);
        if (ans) {
          out.textContent = ans + `\n\n— source: on-device model (${ai.backend}), grounded by the live scan`;
          btn.disabled = false;
          return;
        }
      } catch {
        setAIStatus("model error — used rules engine");
      }
    }
    out.textContent = res
      ? res.answer + `\n\n— source: ${res.source}`
      : "% tutor unavailable";
    btn.disabled = false;
  });

  // ----------------------------------------------------------------- about
  $("statusCapture").addEventListener("click", () => {
    showAnalyzerPanel();
    setAnalyzerTab("packets");
  });

  // ----------------------------------------------------------------- menus
  document.querySelectorAll(".nav-item.soon").forEach((b) => {
    b.addEventListener("click", () => toast(`${b.dataset.soon} is not available yet — coming soon.`));
  });

  $("catalogCollapse").addEventListener("click", () => {
    const p = $("catalogPanel");
    p.classList.toggle("collapsed");
    $("catalogCollapse").title = p.classList.contains("collapsed") ? "Expand catalogue" : "Collapse catalogue";
  });
  $("configCollapse").addEventListener("click", () => {
    const p = $("configPanel");
    p.classList.toggle("collapsed");
    $("configCollapse").title = p.classList.contains("collapsed") ? "Expand configuration" : "Collapse configuration";
  });

  // ---------------------------------------------------------------- modals
  function openModal(id) {
    const m = $(id);
    if (!m) return;
    m.classList.remove("hidden");
    m.setAttribute("aria-hidden", "false");
  }
  function closeModal(id) {
    const m = $(id);
    if (!m) return;
    m.classList.add("hidden");
    m.setAttribute("aria-hidden", "true");
  }
  document.querySelectorAll("[data-close]").forEach((b) => {
    b.addEventListener("click", () => closeModal(b.dataset.close));
  });
  document.querySelectorAll(".modal").forEach((m) => {
    m.addEventListener("click", (e) => {
      if (e.target === m) closeModal(m.id);
    });
  });

  document.addEventListener("click", (e) => {
    if (!e.target.closest("#addDeviceBtn") && !e.target.closest("#addDeviceMenu")) {
      $("addDeviceMenu").classList.add("hidden");
    }
    if (!e.target.closest("#filtersBtn") && !e.target.closest("#filtersMenu")) {
      $("filtersMenu").classList.add("hidden");
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    const open = [...document.querySelectorAll(".modal")].find((m) => !m.classList.contains("hidden"));
    if (open) {
      closeModal(open.id);
      return;
    }
    closeMenus();
    hideIfacePicker(null);
    if (mode !== "none") setMode("none");
  });

  // ----------------------------------------------------------------- toast
  function toast(msg, kind = "") {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast" + (kind ? " " + kind : "");
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3400);
  }

  // -------------------------------------------------------------- bootstrap
  async function loadCables() {
    try {
      const res = await api("GET", "/cables");
      cableTypes = res.cables || [];
      const sel = $("cableTypeSelect");
      sel.innerHTML = "";
      for (const c of cableTypes) {
        const o = document.createElement("option");
        o.value = c.id;
        o.textContent = c.name;
        o.title = c.description || c.name;
        sel.appendChild(o);
      }
      sel.value = "auto";
      selectedCableType = "auto";
    } catch (e) {
      console.warn("cables", e);
    }
  }

  async function boot() {
    setSimState("ready");
    setInspectorTab("physical");
    setAnalyzerTab("packets");
    syncWindowTools();
    renderConsoleBody();
    await Promise.all([loadCatalog(), loadCables()]);
    try {
      await fetchTopology();
      // Vercel serverless instances can lose in-memory state; restore last local autosave if server is empty.
      const restored = await restoreAutosaveIfNeeded(topo);
      if (restored) {
        toast("Recovered workspace after server restart.", "ok");
      }
      renderAll();
      if (topo.devices.length) scheduleFit();
      else applyView();
      renderTopoList();
      if (topo.devices.length) snapshotSpec().catch(() => {});
      await loadExamState();
    } catch (e) {
      toast("Failed to load topology: " + e.message, "err");
      $("catalogList").innerHTML =
        `<div class="catalog-loading">Could not reach the NetLab backend: ${esc(e.message)}</div>`;
    }
  }

  boot().catch((e) => {
    console.error(e);
    toast("Failed to initialise NetLab: " + e.message, "err");
  });
})();
