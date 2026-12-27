import { api, me, requireRole, esc, fmt, toast, $ } from './portal.js?v=qa2';

const I = window.NETLAB_ICON;
const examId = new URLSearchParams(location.search).get('exam') || '';
const state = {
  user: null,
  exam: null,
  students: [],
  sessions: [],
  roster: [],
  selected: '',
  monitors: new Map(),
  events: [],
  alerts: [],
  seenEvents: new Set(),
  since: 0,
  device: '',
  showAllCommands: false,
  eventFilter: 'all',
  view: 'list',
  page: 0,
  search: '',
  zoom: 1,
  pan: { x: 0, y: 0 },
  bottomOpen: true,
  ws: null,
  pollTimer: null,
  retryTimer: null,
  live: false,
  lastEventAt: '',
  dragging: false,
  dragStart: null,
};

export async function initCommandCenter() {
  state.user = requireRole(await me(), 'FACULTY');
  if (!examId) {
    document.body.innerHTML = `<div class="cc-shell"><div class="empty">Open this page with an examination ID.</div></div>`;
    return;
  }
  try {
    state.exam = await api(`/portal/api/faculty/exams/${encodeURIComponent(examId)}`);
    const [studentsPayload, alertsPayload] = await Promise.all([
      api('/portal/api/faculty/students'),
      api(`/portal/api/faculty/exams/${encodeURIComponent(examId)}/alerts`),
    ]);
    state.students = studentsPayload.students || [];
    state.alerts = alertsPayload.alerts || [];
    state.roster = deriveRoster();
    buildShell();
    await refreshSessions();
    const first = state.sessions.find((s) => s.status === 'active') || state.sessions[0];
    if (first) await selectStudent(first.studentId);
    await refreshFeed();
    startStream();
  } catch (err) {
    document.body.innerHTML = `<div class="cc-shell"><div class="empty">${esc(err.message)}</div></div>`;
  }
}

function deriveRoster() {
  const assignment = state.exam.assignment || {};
  const explicit = new Set((assignment.studentIds || []).map(String));
  const courses = new Set((assignment.courseIds || []).map(String));
  const batches = new Set((assignment.batches || []).map(String));
  const mode = assignment.mode || 'course';
  const eligible = state.students.filter((s) => {
    if (explicit.has(String(s.userId))) return true;
    if (mode === 'all') return true;
    if (courses.size && courses.has(String(s.courseId || ''))) return true;
    if (courses.size && (s.courses || []).some((c) => courses.has(String(c)))) return true;
    return batches.size && batches.has(String(s.batch || ''));
  });
  const seen = new Set();
  return eligible.filter((s) => {
    if (seen.has(String(s.userId))) return false;
    seen.add(String(s.userId));
    return true;
  }).map((s) => ({ studentId: String(s.userId), name: s.displayName || s.username || s.userId }));
}

function buildShell() {
  document.body.innerHTML = `
    <div class="cc-shell">
      <header class="cc-header">
        <div class="brand" style="padding:0"><div class="brand-mark">NL</div>
          <div><div class="brand-name">NETLAB</div><div class="brand-sub">Command Center</div></div></div>
        <div class="cc-meta">
          <div><b>${esc(state.exam.title)}</b>${esc(state.exam.examId)}</div>
          <div>Course<b>${esc(state.exam.courseId || 'â€”')}</b></div>
          <div>Faculty<b>${esc(state.exam.facultyName || 'â€”')}</b></div>
          <div>Total students<b id="ccTotal">0</b></div>
          <div>Active sessions<b id="ccActive">0</b></div>
          <div>Submitted<b id="ccSubmitted">0</b></div>
          <div>Remaining<b id="ccRemaining">â€”</b></div>
        </div>
        <div class="cc-live"><span class="dot" id="ccDot"></span><span id="ccConn">connectingâ€¦</span></div>
        <button class="icon-btn" id="ccLogout" title="Sign out">${I('logout', 16)}</button>
      </header>
      <div class="cc-main">
        <aside class="cc-panel">
          <div class="cc-panel-head"><span>Students</span><span id="ccViewToggle">
            <button class="icon-btn" data-view="list" style="padding:4px">${I('log', 13)}</button>
            <button class="icon-btn" data-view="grid" style="padding:4px">${I('grid', 13)}</button>
          </span></div>
          <div style="padding:8px 9px 0"><input id="ccSearch" placeholder="Find studentâ€¦"></div>
          <div class="cc-scroll" id="ccStudents"></div>
          <div class="cc-panel-head" style="border-top:1px solid #1d2b42;border-bottom:0"><span id="ccPageInfo"></span><span>
            <button class="icon-btn" id="ccPrev" style="padding:4px">${I('arrowLeft', 13)}</button>
            <button class="icon-btn" id="ccNext" style="padding:4px">${I('arrowRight', 13)}</button>
          </span></div>
        </aside>
        <section class="cc-canvas" id="ccCanvas">
          <div class="cc-tools">
            <button id="ccZoomIn">+</button><button id="ccZoomOut">âˆ’</button><button id="ccFit">Fit</button>
          </div>
          <div id="ccTopology"></div>
          <div id="ccDeviceDetail" class="cc-node hidden" style="left:14px;bottom:14px;transform:none;max-width:320px"></div>
        </section>
        <aside class="cc-panel">
          <div class="cc-panel-head"><span>Terminal monitor Â· read only</span><span id="ccTerminalMeta"></span></div>
          <div id="ccStudentInfo" style="padding:10px 12px;border-bottom:1px solid #1d2b42;color:#8ea4c0;font-size:10.5px"></div>
          <div class="terminal"><div class="device-tabs" id="ccTabs"></div><div class="term-body" id="ccTerm"></div></div>
        </aside>
      </div>
      <div class="cc-bottom" id="ccBottom">
        <div><h3>Activity timeline <span id="ccEventCount" class="muted"></span></h3>
          <div class="toolbar" style="margin-bottom:8px" id="ccFilters">
            ${['all', 'cli', 'topology', 'session', 'submission'].map((f) =>
              `<button class="btn btn-sm" data-filter="${f}">${f}</button>`).join('')}
          </div>
          <div id="ccTimeline"></div>
        </div>
        <div><h3>Security alerts <span id="ccAlertCount" class="muted"></span></h3><div id="ccAlerts"></div></div>
      </div>
    </div>`;
  $('#ccLogout').onclick = async () => {
    await api('/portal/api/auth/logout', { method: 'POST' }).catch(() => null);
    location.href = '/portal/login';
  };
  $$('[data-view]').forEach((b) => b.onclick = () => { state.view = b.dataset.view; state.page = 0; renderStudentList(); });
  $$('[data-filter]').forEach((b) => b.onclick = () => { state.eventFilter = b.dataset.filter; renderBottom(); });
  $('#ccSearch').oninput = (e) => { state.search = e.target.value.trim().toLowerCase(); state.page = 0; renderStudentList(); };
  $('#ccPrev').onclick = () => { state.page = Math.max(0, state.page - 1); renderStudentList(); };
  $('#ccNext').onclick = () => { state.page += 1; renderStudentList(); };
  $('#ccZoomIn').onclick = () => { state.zoom = Math.min(3, state.zoom * 1.2); renderTopology(); };
  $('#ccZoomOut').onclick = () => { state.zoom = Math.max(0.3, state.zoom / 1.2); renderTopology(); };
  $('#ccFit').onclick = () => { state.zoom = 1; state.pan = { x: 0, y: 0 }; renderTopology(); };
  const canvas = $('#ccCanvas');
  canvas.addEventListener('pointerdown', (e) => {
    if (e.target.closest('button')) return;
    state.dragging = true;
    state.dragStart = { x: e.clientX, y: e.clientY, pan: { ...state.pan } };
    canvas.setPointerCapture(e.pointerId);
  });
  canvas.addEventListener('pointermove', (e) => {
    if (!state.dragging || !state.dragStart) return;
    const rect = canvas.getBoundingClientRect();
    state.pan = {
      x: state.dragStart.pan.x + (e.clientX - state.dragStart.x) * 1000 / rect.width,
      y: state.dragStart.pan.y + (e.clientY - state.dragStart.y) * 600 / rect.height,
    };
    renderTopology();
  });
  canvas.addEventListener('pointerup', () => { state.dragging = false; state.dragStart = null; });
  canvas.addEventListener('click', (e) => {
    const node = e.target.closest('[data-device]');
    if (node) selectDevice(node.dataset.device);
  });
}

function $$(sel, root = document) { return Array.from(root.querySelectorAll(sel)); }

async function refreshSessions() {
  const data = await api(`/portal/api/faculty/exams/${encodeURIComponent(examId)}/sessions`);
  state.sessions = data.sessions || [];
  renderHeader();
  renderStudentList();
}

function sessionFor(studentId) {
  return state.sessions.find((s) => String(s.studentId) === String(studentId));
}

function statusOf(row) {
  const s = sessionFor(row.studentId);
  if (!s) return 'Not Started';
  if (s.status === 'submitted' || s.status === 'expired') return 'Submitted';
  if (s.status === 'disconnected') return 'Disconnected';
  if (state.alerts.some((a) => a.studentId === row.studentId && a.severity === 'CRITICAL' && a.status === 'escalated')) return 'Under Review';
  const idleFor = Date.now() - new Date(s.lastActivityAt || s.startedAt || 0).getTime();
  if (idleFor > 10 * 60 * 1000) return 'Idle';
  if ((state.events || []).some((e) => e.studentId === row.studentId)) return 'Working';
  return 'Active';
}

function toneFor(status) {
  if (status === 'Active' || status === 'Working') return 'success';
  if (status === 'Idle' || status === 'Disconnected') return 'warning';
  if (status === 'Submitted') return 'teal';
  if (status === 'Under Review') return 'danger';
  return '';
}

function renderHeader() {
  const active = state.sessions.filter((s) => s.status === 'active').length;
  const submitted = state.sessions.filter((s) => s.status === 'submitted').length;
  $('#ccTotal').textContent = state.roster.length || state.sessions.length;
  $('#ccActive').textContent = active;
  $('#ccSubmitted').textContent = submitted;
  const expiries = state.sessions.filter((s) => s.status === 'active' && s.expiresAt)
    .map((s) => new Date(s.expiresAt).getTime()).filter((n) => !Number.isNaN(n));
  if (expiries.length) {
    const left = Math.max(0, Math.floor((Math.min(...expiries) - Date.now()) / 1000));
    $('#ccRemaining').textContent = `${String(Math.floor(left / 60)).padStart(2, '0')}:${String(left % 60).padStart(2, '0')}`;
  } else {
    $('#ccRemaining').textContent = 'â€”';
  }
  if (state.lastEventAt) $('#ccConn').textContent = `live Â· ${fmt.time(state.lastEventAt)}`;
}

function renderStudentList() {
  const root = $('#ccStudents');
  if (!root) return;
  const rows = state.roster.map((r) => {
    const s = sessionFor(r.studentId);
    const monitor = state.monitors.get(r.studentId);
    const events = (monitor?.events || []).length;
    const alerts = state.alerts.filter((a) => a.studentId === r.studentId).length;
    const commands = s ? Object.values(monitor?.commandHistories || {})
      .reduce((n, h) => n + (h.commands || []).length, 0) : 0;
    return {
      ...r, session: s, status: statusOf(r), events, alerts, commands,
      devices: (monitor?.topology?.devices || []).length,
      submitted: (monitor?.progress?.submittedQuestions || []).length,
      lastActivityAt: s?.lastActivityAt || '',
      currentQuestionIndex: s?.currentQuestionIndex ?? 0,
    };
  }).filter((r) => !state.search || `${r.name} ${r.studentId}`.toLowerCase().includes(state.search));
  const perPage = state.view === 'grid' ? 12 : 40;
  const pages = Math.max(1, Math.ceil(rows.length / perPage));
  state.page = Math.min(state.page, pages - 1);
  const visible = rows.slice(state.page * perPage, (state.page + 1) * perPage);
  $('#ccPageInfo').textContent = `${rows.length} students Â· page ${state.page + 1}/${pages}`;
  if (!visible.length) { root.innerHTML = '<div class="empty">No matching students.</div>'; return; }
  if (state.view === 'grid') {
    root.innerHTML = `<div style="display:grid;grid-template-columns:1fr 1fr;gap:7px">${visible.map((r) => `
      <div class="student-row ${state.selected === r.studentId ? 'selected' : ''}" data-student="${esc(r.studentId)}">
        <div class="name">${esc(r.name)}</div>
        <div class="meta"><span>${esc(r.studentId.slice(0, 12))}</span><span class="sev-${r.status === 'Under Review' ? 'CRITICAL' : 'INFO'}">${esc(r.status)}</span></div>
        <div class="meta"><span>${r.devices} devices</span><span>${r.commands} cmds</span></div>
      </div>`).join('')}</div>`;
  } else {
    root.innerHTML = visible.map((r) => `
      <div class="student-row ${state.selected === r.studentId ? 'selected' : ''}" data-student="${esc(r.studentId)}">
        <div style="display:flex;justify-content:space-between;gap:8px"><span class="name">${esc(r.name)}</span>
          <span class="badge ${toneFor(r.status)}">${esc(r.status)}</span></div>
        <div class="meta"><span class="mono">${esc(r.studentId.slice(0, 14))}</span><span>Q${r.currentQuestionIndex + 1}</span></div>
        <div class="meta"><span>${r.devices} devices Â· ${r.commands} commands</span><span>${r.alerts} alerts</span></div>
        <div class="meta"><span>${r.submitted}/${state.exam.questions.length || 0} submitted</span><span>${fmt.time(r.lastActivityAt)}</span></div>
      </div>`).join('');
  }
  $$('[data-student]', root).forEach((el) => el.onclick = () => selectStudent(el.dataset.student));
}

async function selectStudent(studentId) {
  state.selected = String(studentId);
  state.device = '';
  renderStudentList();
  const session = sessionFor(state.selected);
  if (!session) {
    state.monitors.delete(state.selected);
    $('#ccTopology').innerHTML = '<div class="empty">This student has not started the examination.</div>';
    $('#ccTerm').innerHTML = '<div class="empty">No command history. Student has not started.</div>';
    $('#ccTabs').innerHTML = '';
    $('#ccStudentInfo').textContent = 'No active examination session.';
    $('#ccDeviceDetail').classList.add('hidden');
    renderBottom();
    return;
  }
  try {
    const monitor = await api(`/portal/api/faculty/exams/${encodeURIComponent(examId)}/student/${encodeURIComponent(state.selected)}/monitor`);
    state.monitors.set(state.selected, monitor);
    mergeEvents(monitor.events || []);
    for (const a of monitor.alerts || []) upsertAlert(a);
    renderTopology();
    renderTerminal();
    renderBottom();
  } catch (err) {
    $('#ccTopology').innerHTML = `<div class="empty">${esc(err.message)}</div>`;
    toast(err.message, true);
  }
}

function mergeEvents(rows) {
  for (const e of rows || []) {
    const id = e.eventId || `${e.sequence}-${e.eventType}`;
    if (state.seenEvents.has(id)) continue;
    state.seenEvents.add(id);
    state.events.push(e);
    state.lastEventAt = e.serverTimestamp || state.lastEventAt;
  }
  state.events.sort((a, b) => Number(a.sequence || 0) - Number(b.sequence || 0));
  state.events = state.events.slice(-3000);
  state.since = Math.max(state.since, ...state.events.map((e) => Number(e.sequence || 0)), 0);
}

function upsertAlert(alert) {
  const i = state.alerts.findIndex((a) => a.alertId === alert.alertId);
  if (i >= 0) state.alerts[i] = alert; else state.alerts.push(alert);
  state.alerts.sort((a, b) => String(a.createdAt).localeCompare(String(b.createdAt)));
}

function renderTopology() {
  const root = $('#ccTopology');
  const monitor = state.monitors.get(state.selected);
  const topology = monitor?.topology || {};
  const devices = Array.isArray(topology.devices) ? topology.devices : [];
  const links = Array.isArray(topology.links) ? topology.links : [];
  if (!devices.length) {
    root.innerHTML = '<div class="empty">No topology has been captured for this student yet.</div>';
    return;
  }
  const xs = devices.map((d) => Number(d.position?.x || 0));
  const ys = devices.map((d) => Number(d.position?.y || 0));
  const minX = Math.min(...xs), maxX = Math.max(...xs);
  const minY = Math.min(...ys), maxY = Math.max(...ys);
  const point = (name) => {
    const d = devices.find((x) => x.name === name);
    if (!d) return null;
    return {
      x: 110 + ((Number(d.position?.x || 0) - minX) / (maxX - minX || 1)) * 780,
      y: 80 + ((Number(d.position?.y || 0) - minY) / (maxY - minY || 1)) * 430,
    };
  };
  const linkLines = links.map((l) => {
    const a = point(l.source?.deviceId || l.a?.device || '');
    const b = point(l.destination?.deviceId || l.b?.device || '');
    if (!a || !b) return '';
    const color = l.up ? '#8bf45a' : '#f59e0b';
    const label = `${esc(l.source?.interfaceId || l.a?.interface || '')} â†’ ${esc(l.destination?.interfaceId || l.b?.interface || '')}`;
    return `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="${color}" stroke-width="2" stroke-opacity=".75"/>
      <text x="${(a.x + b.x) / 2}" y="${(a.y + b.y) / 2 - 5}" fill="#7f96b4" font-size="9" text-anchor="middle">${label}</text>`;
  }).join('');
  const nodes = devices.map((d) => {
    const p = point(d.name);
    const interfaces = Array.isArray(d.interfaces) ? d.interfaces : [];
    const detail = interfaces.slice(0, 2).map((i) =>
      `${esc(i.name)}${i.ip ? ` ${esc(i.ip)}` : ''}${i.vlan ? ` VLAN${esc(i.vlan)}` : ''}`).join(' Â· ');
    const up = interfaces.some((i) => i.up);
    const kind = String(d.kind || 'device').toUpperCase();
    return `<g data-device="${esc(d.name)}" transform="translate(${p.x},${p.y})" style="cursor:pointer">
      <rect x="-64" y="-30" width="128" height="60" rx="9" fill="#101d31" stroke="${state.device === d.name ? '#2563eb' : '#29405f'}" stroke-width="${state.device === d.name ? 2 : 1}"/>
      <circle cx="50" cy="-18" r="4" fill="${d.powered_on === false ? '#dc2626' : up ? '#8bf45a' : '#718096'}"/>
      <text x="-54" y="-10" fill="#eaf3ff" font-family="monospace" font-size="11" font-weight="700">${esc(d.name)}</text>
      <text x="-54" y="5" fill="#8ea4c0" font-size="9" letter-spacing="1">${kind} ${esc(d.model || '')}</text>
      <text x="-54" y="18" fill="#5f7796" font-size="8">${detail || 'no interface data'}</text>
    </g>`;
  }).join('');
  root.innerHTML = `<svg viewBox="0 0 1000 600" aria-label="Live student topology">
    <g transform="translate(${state.pan.x},${state.pan.y}) scale(${state.zoom})">${linkLines}${nodes}</g>
  </svg>`;
  renderDeviceDetail();
}

function renderDeviceDetail() {
  const monitor = state.monitors.get(state.selected);
  const device = (monitor?.topology?.devices || []).find((d) => d.name === state.device);
  const box = $('#ccDeviceDetail');
  if (!device) { box.classList.add('hidden'); return; }
  box.classList.remove('hidden');
  const ifaces = (device.interfaces || []).map((i) =>
    `<div><span class="mono">${esc(i.name)}</span> Â· ${esc(i.ip || 'no IP')}${i.vlan ? ` Â· VLAN ${esc(i.vlan)}` : ''} Â· ${i.up ? 'up' : 'down'}</div>`).join('');
  box.innerHTML = `<div class="n-name">${esc(device.name)}</div><div class="n-kind">${esc(device.kind || '')} ${esc(device.model || '')}</div>
    <div style="margin-top:6px;color:#91a8c4">${ifaces || 'No interface information.'}</div>`;
}

function renderTerminal() {
  const monitor = state.monitors.get(state.selected);
  const histories = monitor?.commandHistories || {};
  for (const sub of monitor?.submissions || []) {
    for (const [name, hist] of Object.entries(sub.commandHistories || {})) {
      if (!histories[name]) histories[name] = { ...hist, commands: [...(hist.commands || [])] };
    }
  }
  const names = Object.keys(histories).sort();
  if (!names.includes(state.device)) state.device = names[0] || '';
  $('#ccTabs').innerHTML = names.map((name) =>
    `<button class="${state.device === name ? 'active' : ''}" data-device-tab="${esc(name)}">${esc(name)}</button>`).join('');
  $$('[data-device-tab]').forEach((b) => b.onclick = () => { state.device = b.dataset.deviceTab; renderTerminal(); renderTopology(); });
  const session = sessionFor(state.selected);
  $('#ccStudentInfo').innerHTML = session ? `
    <b style="color:#e4eefb">${esc(monitor?.student?.studentName || state.selected)}</b> Â· ${esc(state.selected)}<br>
    Course ${esc(state.exam.courseId || 'â€”')} Â· Q${Number(session.currentQuestionIndex || 0) + 1}
    Â· login ${fmt.time(session.startedAt)} Â· ${esc(session.ip || 'IP withheld')}` : 'No session.';
  const commands = histories[state.device]?.commands || [];
  if (!commands.length) {
    $('#ccTerm').innerHTML = '<div class="empty">No executed commands are recorded for this device.</div>';
    $('#ccTerminalMeta').textContent = '';
    return;
  }
  const shown = state.showAllCommands ? commands : commands.slice(-400);
  $('#ccTerm').innerHTML = `${!state.showAllCommands && commands.length > shown.length
    ? `<div class="term-meta">Showing latest ${shown.length} of ${commands.length}. <button class="btn btn-sm" id="ccShowAll">show all</button></div>` : ''}
    ${shown.map((c) => `
      <div class="term-line"><span class="term-meta">[${fmt.time(c.timestamp)}]</span>
        <span class="term-cmd">${esc(c.prompt || '>')} ${esc(c.command)}</span>
        <span class="badge ${c.success === false ? 'danger' : 'success'}">${c.success === false ? 'failed' : 'executed'}</span></div>
      ${c.output ? `<div class="term-out">${esc(String(c.output).slice(0, 6000))}</div>` : ''}`).join('')}`;
  $('#ccTerminalMeta').textContent = `${commands.length} commands`;
  const showAll = $('#ccShowAll');
  if (showAll) showAll.onclick = () => { state.showAllCommands = true; renderTerminal(); };
}

function eventMatches(e) {
  const type = String(e.eventType || '');
  if (state.eventFilter === 'all') return true;
  if (state.eventFilter === 'cli') return type.includes('COMMAND') || type.includes('CLI');
  if (state.eventFilter === 'topology') return type.includes('TOPOLOGY') || type.includes('DEVICE') || type.includes('CONNECTION');
  if (state.eventFilter === 'session') return type.includes('SESSION') || type.includes('FULLSCREEN') || type.includes('TAB') || type.includes('LOGIN');
  return type.includes('SUBMITTED');
}

function renderBottom() {
  const events = state.events.filter(eventMatches);
  $('#ccEventCount').textContent = `${events.length} recorded events`;
  $('#ccTimeline').innerHTML = events.slice(-120).reverse().map((e) => {
    const payload = e.payload || {};
    const detail = payload.command || payload.trigger || payload.questionId || payload.deviceId || '';
    return `<div class="cc-event"><span class="t">${fmt.time(e.serverTimestamp)}</span>
      <b>${esc(e.eventType)}</b> Â· ${esc(e.studentId || 'system')}${e.deviceId ? ` Â· ${esc(e.deviceId)}` : ''}
      ${detail ? `<div class="term-out">${esc(detail)}</div>` : ''}</div>`;
  }).join('') || '<div class="empty">No recorded events for this filter.</div>';
  const alerts = state.alerts.filter((a) => !state.selected || a.studentId === state.selected);
  $('#ccAlertCount').textContent = `${alerts.length} alerts`;
  $('#ccAlerts').innerHTML = alerts.slice(-80).reverse().map((a) => `
    <div class="cc-event"><div class="sev-${esc(a.severity)}"><b>${esc(a.severity)}</b> Â· ${esc(a.title)}</div>
      <div class="term-out">${esc(a.detail)}</div>
      <div class="t">${fmt.time(a.createdAt)} Â· ${esc(a.status)} Â· ${esc(a.studentId)}</div>
      <div class="toolbar" style="margin-top:4px">
        <button class="btn btn-sm" data-alert="${esc(a.alertId)}" data-action="acknowledge">Acknowledge</button>
        <button class="btn btn-sm" data-alert="${esc(a.alertId)}" data-action="false_positive">False positive</button>
        <button class="btn btn-sm" data-alert="${esc(a.alertId)}" data-action="escalate">Escalate</button>
      </div>
      ${(a.notes || []).map((n) => `<div class="term-meta">${esc(n.actor)}: ${esc(n.note)}</div>`).join('')}
    </div>`).join('') || '<div class="empty">No alerts recorded.</div>';
  $$('[data-alert]').forEach((b) => b.onclick = async () => {
    try {
      const updated = await api(`/portal/api/faculty/alerts/${b.dataset.alert}/review`, {
        method: 'POST', body: { action: b.dataset.action, note: 'Reviewed from command center' },
      });
      upsertAlert(updated); renderBottom(); renderStudentList(); toast('Alert status updated');
    } catch (err) { toast(err.message, true); }
  });
}

async function refreshFeed() {
  try {
    const data = await api(`/portal/api/faculty/exams/${encodeURIComponent(examId)}/events?since=${state.since}`);
    mergeEvents(data.events || []);
    renderBottom();
    renderHeader();
    setLive(true);
  } catch (_) { setLive(false); }
  try {
    const data = await api(`/portal/api/faculty/exams/${encodeURIComponent(examId)}/alerts`);
    let changed = false;
    for (const a of data.alerts || []) {
      const old = state.alerts.find((x) => x.alertId === a.alertId);
      if (!old || old.status !== a.status || old.updatedAt !== a.updatedAt) changed = true;
      upsertAlert(a);
    }
    if (changed) { renderBottom(); renderStudentList(); }
  } catch (_) { /* polling keeps stale indicators visible */ }
}

function setLive(live) {
  state.live = live;
  const dot = $('#ccDot');
  if (!dot) return;
  dot.style.background = live ? '#8bf45a' : '#f59e0b';
  dot.style.boxShadow = live ? '0 0 10px #8bf45a' : 'none';
  $('#ccConn').textContent = live ? `live Â· ${state.lastEventAt ? fmt.time(state.lastEventAt) : 'connected'}` : 'stale Â· reconnecting';
}

function startStream() {
  clearInterval(state.pollTimer);
  clearTimeout(state.retryTimer);
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${scheme}://${location.host}/portal/ws/exam/${encodeURIComponent(examId)}`);
  state.ws = ws;
  ws.onopen = () => {
    setLive(true);
    state.since = 0; // replay from the beginning; dedupe suppresses repeats
    state.seenEvents.clear();
    state.events = [];
  };
  ws.onmessage = async (msg) => {
    try {
      const packet = JSON.parse(msg.data);
      if (packet.type === 'event') {
        mergeEvents([packet.data]);
        renderBottom(); renderHeader();
        if (packet.data.studentId === state.selected) await selectStudent(state.selected);
      } else if (packet.type === 'alert') {
        upsertAlert(packet.data); renderBottom(); renderStudentList();
      }
    } catch (_) { /* malformed frames are ignored */ }
  };
  ws.onclose = () => {
    setLive(false);
    state.retryTimer = setTimeout(startStream, 3000);
  };
  ws.onerror = () => ws.close();
  state.pollTimer = setInterval(async () => {
    await refreshSessions();
    await refreshFeed();
    if (state.selected && sessionFor(state.selected)) await selectStudent(state.selected);
  }, 6000);
}

