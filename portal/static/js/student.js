import {
  api, me, requireRole, shell, activeSection, kpis, table, badge, section,
  toast, modal, confirmBox, $, $$, esc, fmt,
} from './portal.js?v=qa2';

const NAV = [
  { id: 'overview', label: 'My Dashboard', icon: 'grid' },
  { id: 'courses', label: 'My Courses', icon: 'book' },
  { id: 'upcoming', label: 'Upcoming Examinations', icon: 'calendar' },
  { id: 'active', label: 'Active Examination', icon: 'play' },
  { id: 'history', label: 'Examination History', icon: 'clock' },
  { id: 'results', label: 'Results', icon: 'bar' },
  { id: 'profile', label: 'My Profile', icon: 'user' },
];
const ALLOWED = NAV.map((n) => n.id);
let root, user, activeSession = null, activeExam = null, timer = null, evidenceTimer = null;

export async function initStudent() {
  user = requireRole(await me(), 'STUDENT');
  root = shell({ user, role: 'STUDENT', title: 'Student Workspace',
    subtitle: 'Your examinations, practical simulator and evidence' , nav: NAV });
  window.addEventListener('hashchange', render);
  window.addEventListener('message', onSimulatorMessage);
  await render();
}

async function render() {
  const id = activeSection('overview', ALLOWED);
  $$('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.section === id));
  const titles = {
    overview: ['My Dashboard', 'Your courses, examinations and performance'],
    courses: ['My Courses', 'Institutional courses in which you are enrolled'],
    upcoming: ['Upcoming Examinations', 'Practical examinations available to you'],
    active: ['Active Examination', 'Distraction-free workspace with the NETLAB simulator'],
    history: ['Examination History', 'Your examination sessions'],
    results: ['Results', 'Published marks and faculty feedback'],
    profile: ['My Profile', 'Your institutional identity and enrollment'],
  };
  document.getElementById('topTitle').textContent = titles[id][0];
  document.querySelector('.page-head h1').textContent = titles[id][0];
  document.querySelector('.page-head p').textContent = titles[id][1];
  clearInterval(timer); clearInterval(evidenceTimer);
  root.innerHTML = '<div class="muted">Loading…</div>';
  try {
    await ({ overview: renderOverview, courses: renderCourses, upcoming: renderUpcoming,
      active: renderActive, history: renderHistory, results: renderResults,
      profile: renderProfile }[id])();
  } catch (err) { root.innerHTML = `<div class="card"><div class="empty">${esc(err.message)}</div></div>`; }
}

async function renderOverview() {
  const d = await api('/portal/api/student/summary');
  root.innerHTML = kpis([
    { label: 'Enrolled Courses', value: d.kpis.enrolledCourses },
    { label: 'Upcoming Examinations', value: d.kpis.upcomingExaminations },
    { label: 'Completed', value: d.kpis.completedExaminations },
    { label: 'Average Performance', value: fmt.pct(d.kpis.averagePerformance) },
    { label: 'Pending Submissions', value: d.kpis.pendingSubmissions },
  ]) + section('Examinations', table(['Title', 'Course', 'Date', 'Duration', 'Status', 'Action'],
    d.exams.map((e) => [esc(e.title), esc(e.courseId), fmt.date(e.examDate), `${e.durationMinutes}m`,
      badge(e.status, e.status === 'active' ? 'teal' : ''),
      `<button class="btn btn-sm btn-primary" data-open="${esc(e.examId)}" ${canOpen(e) ? '' : 'disabled'}>${openLabel(e, 'Open')}</button>`]),
    'No examinations have been published to you yet.'));
  $$('[data-open]').forEach((b) => b.onclick = () => {
    if (b.disabled) return;
    location.href = `/portal/student#active?exam=${encodeURIComponent(b.dataset.open)}`;
  });
}

async function renderCourses() {
  const d = await api('/portal/api/student/summary');
  root.innerHTML = section('Enrolled courses', table(['Code', 'Name', 'Department', 'Description'],
    d.courses.map((c) => [esc(c.code), esc(c.name), esc(c.departmentId), esc(c.description)]),
    'No course enrollment is recorded for your account.'));
}

// The server decides; this only keeps the button honest.
function canOpen(e) {
  return (e.status === 'published' || e.status === 'active') && e.availability === 'open';
}

function openLabel(e, label) {
  return { upcoming: 'Not started yet', closed: 'Closed' }[e.availability] || label;
}

function queryExam() {
  const raw = location.hash.split('?')[1] || '';
  return new URLSearchParams(raw).get('exam') || '';
}

async function renderUpcoming() {
  const { exams: rows } = await api('/portal/api/student/exams');
  root.innerHTML = `<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(280px,1fr))">${rows.map((e) => `
    <div class="card"><div class="card-head"><h3>${esc(e.title)}</h3>${badge(e.status, e.status === 'active' ? 'teal' : 'info')}</div>
      <div class="card-body"><p class="muted">${esc(e.description || 'Practical network examination')}</p>
        <p><b>${esc(e.courseId)}</b> · ${fmt.date(e.examDate)}</p>
        <p class="muted">${e.durationMinutes} min · ${e.totalMarks} marks · ${e.questionCount || 0} questions</p>
        <button class="btn btn-primary btn-sm" data-start="${esc(e.examId)}" ${canOpen(e) ? '' : 'disabled'}>${openLabel(e, 'Start Examination')}</button>
      </div></div>`).join('') || '<div class="card"><div class="empty">No examinations assigned.</div></div>'}</div>`;
  $$('[data-start]').forEach((b) => b.onclick = () => {
    if (b.disabled) return;
    location.href = `/portal/student#active?exam=${encodeURIComponent(b.dataset.start)}`;
  });
}

async function renderActive() {
  const examId = queryExam();
  if (!examId) {
    const { exams: rows } = await api('/portal/api/student/exams');
    const open = rows.find(canOpen);
    if (!open) { root.innerHTML = section('Active examination', '<div class="empty">No examination is currently open.</div>'); return; }
    location.href = `/portal/student#active?exam=${encodeURIComponent(open.examId)}`;
    return;
  }
  const started = await api(`/portal/api/student/exams/${examId}/start`, { method: 'POST', body: {} });
  activeSession = started.session;
  activeExam = started.exam;
  const token = started.simulator.token;
  const workspaceId = started.simulator.workspaceId;
  const question = activeExam.questions[activeSession.currentQuestionIndex] || activeExam.questions[0];
  root.innerHTML = `<div class="exam-workspace">
    <section class="card ws-pane"><div class="card-head"><h2>Question</h2>${badge(`Q${(activeSession.currentQuestionIndex || 0) + 1}`, 'info')}</div>
      <div class="card-body"><h3>${esc(question?.title || 'Question')}</h3>
        <p class="muted">${esc(question?.description || question?.instructions || '')}</p>
        <p><b>${esc(question?.marks || 0)} marks</b></p>
        <div class="field"><label>Required devices</label><pre class="mono" style="white-space:pre-wrap">${esc(JSON.stringify(question?.requiredDevices || [], null, 2))}</pre></div>
        <div id="countdown" class="mono" style="font-size:20px;font-weight:700;margin-top:12px"></div>
        <div id="conn" class="muted">Connection: online</div>
      </div></section>
    <div><div class="ws-frame-wrap"><iframe id="simFrame" src="/?portal=1" title="NETLAB simulator"></iframe></div>
      <div class="action-bar">
        <button class="btn btn-sm" id="evSave">Save</button>
        <button class="btn btn-sm" id="evPreview">Preview PDF</button>
        <button class="btn btn-sm btn-primary" id="evSubmit">Submit &amp; Next</button>
        <button class="btn btn-sm btn-teal" id="evFinal">Final Submit</button>
      </div></div>
    <section class="card ws-pane evidence-pane"><div class="card-head"><h2>Evidence</h2><span id="autoState" class="badge success">Autosave on</span></div>
      <div class="card-body" id="evidenceBody">Loading evidence…</div></section>
  </div>`;
  const frame = $('#simFrame');
  frame.onload = () => frame.contentWindow.postMessage({
    type: 'netlab:portal-context', token, workspaceId,
  }, location.origin);
  startCountdown(activeSession.expiresAt, started.serverTime, () => submitExpired(token, examId));
  await refreshEvidence(token);
  evidenceTimer = setInterval(() => refreshEvidence(token), 15000);
  wireEvidenceButtons(token, examId);
  wireTelemetry(examId, question?.questionId || '');
}

async function submitExpired(token, examId) {
  toast('Time is over. Submitting your work…');
  try {
    await legacy('/session/final', token, { method: 'POST', body: { trigger: 'time_expired' } });
    await api(`/portal/api/student/exams/${examId}/events`, { method: 'POST', body: {
      examId, eventType: 'EXAM_SUBMITTED', payload: { reason: 'time_expired' } } });
    toast('Examination submitted');
  } catch (err) { toast(err.message, true); }
  location.hash = 'history';
}

function startCountdown(expiresAt, serverTime, onEnd) {
  // Count on the server's clock: a wrong computer clock must not end the exam early.
  const skew = serverTime ? new Date(serverTime) - Date.now() : 0;
  const tick = () => {
    const end = new Date(expiresAt);
    const left = Math.max(0, Math.ceil((end - Date.now() - skew) / 1000));
    const el = $('#countdown');
    if (!el) { clearInterval(timer); return; }
    el.textContent = `${String(Math.floor(left / 60)).padStart(2, '0')}:${String(left % 60).padStart(2, '0')}`;
    el.style.color = left < 300 ? '#dc2626' : '';
    if (!left) { clearInterval(timer); onEnd?.(); }
  };
  timer = setInterval(tick, 1000); tick();
}

async function legacy(path, token, options = {}) {
  const res = await fetch(`/api/exam${path}`, {
    credentials: 'same-origin',
    method: options.method || 'GET',
    headers: { 'Content-Type': 'application/json', 'X-Netlab-Exam-Token': token },
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  const text = await res.text();
  let data; try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) throw new Error(data?.detail || `Request failed (${res.status})`);
  return { res, data };
}

async function refreshEvidence(token) {
  try {
    const { data } = await legacy('/session/evidence', token);
    const hist = data.commandHistories || {};
    const commands = Object.values(hist).reduce((n, h) => n + (h.commandCount || 0), 0);
    const body = $('#evidenceBody');
    if (!body) return;
    body.innerHTML = `<p><b>${esc(data.questionId || 'Completed')}</b></p>
      <p class="muted">Snapshots: ${data.snapshotCount || 0} · Commands: ${commands}</p>
      <p class="muted">Last saved: ${fmt.time(data.savedAt)}</p>
      <h3 style="margin-top:14px">Device histories</h3>
      ${Object.entries(hist).map(([name, h]) => `<div style="padding:8px 0;border-bottom:1px solid var(--border)">
        <div class="mono">${esc(h.historyName || name)}</div><div class="muted">${h.commandCount} command(s)</div></div>`).join('') || '<div class="muted">No commands recorded yet.</div>'}`;
    $('#autoState').textContent = data.status || 'Draft';
  } catch (err) { $('#autoState').textContent = 'Reconnecting'; $('#autoState').className = 'badge warning'; }
}

function wireEvidenceButtons(token, examId) {
  $('#evSave').onclick = async () => {
    try { await legacy('/session/save', token, { method: 'POST', body: { trigger: 'manual-save' } });
      toast('Evidence saved'); refreshEvidence(token);
      await api(`/portal/api/student/exams/${examId}/events`, { method: 'POST', body: {
        examId, eventType: 'TOPOLOGY_SAVED', payload: { trigger: 'manual' } } });
    } catch (err) { toast(err.message, true); }
  };
  $('#evPreview').onclick = async () => {
    try {
      const { res } = await legacy('/session/preview-pdf', token, { method: 'POST', body: {} });
      const blob = await res.blob(); window.open(URL.createObjectURL(blob), '_blank');
    } catch (err) { toast(err.message, true); }
  };
  $('#evSubmit').onclick = () => confirmBox('Submit question',
    'This finalizes the current question evidence. Its version becomes immutable.', async () => {
      try {
        const r = await legacy('/session/submit', token, { method: 'POST', body: { trigger: 'submit_next' } });
        toast(`Question ${r.data.questionId} submitted (v${r.data.version})`);
        await api(`/portal/api/student/exams/${examId}/events`, { method: 'POST', body: {
          examId, eventType: 'QUESTION_SUBMITTED', payload: { questionId: r.data.questionId } } });
        render();
      } catch (err) { toast(err.message, true); }
    });
  $('#evFinal').onclick = () => confirmBox('Final submission',
    'All remaining questions will be finalized and the complete ZIP will be generated.', async () => {
      try {
        const r = await legacy('/session/final', token, { method: 'POST', body: { trigger: 'final' } });
        toast('Examination submitted');
        await api(`/portal/api/student/exams/${examId}/events`, { method: 'POST', body: {
          examId, eventType: 'EXAM_SUBMITTED', payload: { package: bool(r.data?.package) } } });
        location.hash = 'results';
      } catch (err) { toast(err.message, true); }
    });
}

function bool(v) { return Boolean(v); }

function wireTelemetry(examId, questionId) {
  const send = async (eventType, payload = {}) => {
    try {
      await api(`/portal/api/student/exams/${examId}/events`, { method: 'POST', body: {
        examId, eventType, questionId, eventId: crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`,
        payload,
      } });
    } catch (_) { /* advisory telemetry only */ }
  };
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) send('TAB_VISIBILITY_CHANGED', { hidden: true });
  });
  document.addEventListener('fullscreenchange', () => {
    if (!document.fullscreenElement) send('FULLSCREEN_EXITED', {});
  });
  window.addEventListener('online', () => send('SESSION_RECONNECTED', {}));
  window.addEventListener('offline', () => send('SESSION_DISCONNECTED', {}));
}

function onSimulatorMessage(event) {
  if (event.origin !== location.origin || !event.data) return;
  if (event.data.type === 'netlab:portal-event' && activeExam && activeSession) {
    api(`/portal/api/student/exams/${activeExam.examId}/events`, { method: 'POST', body: {
      examId: activeExam.examId,
      eventType: event.data.eventType,
      eventId: crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`,
      questionId: activeExam.questions[activeSession.currentQuestionIndex]?.questionId || '',
      payload: event.data.payload || {},
    } }).catch(() => null);
  }
}

async function renderHistory() {
  const d = await api('/portal/api/student/profile');
  root.innerHTML = section('Examination history', table(['Exam', 'Attempt', 'Started', 'Status', 'Last activity'],
    d.examinationHistory.map((s) => [esc(s.examId), esc(s.attempt), fmt.date(s.startedAt),
      badge(s.status, s.status === 'submitted' ? 'success' : ''), fmt.time(s.lastActivityAt)]),
    'You have not started an examination yet.'));
}

async function renderResults() {
  const { exams } = await api('/portal/api/student/exams');
  if (!exams.length) { root.innerHTML = section('Results', '<div class="empty">No results yet.</div>'); return; }
  root.innerHTML = `<div class="field" style="max-width:420px"><label>Examination</label><select id="rExam">${exams.map((e) => `<option value="${esc(e.examId)}">${esc(e.title)}</option>`).join('')}</select></div><div id="rBody"></div>`;
  const load = async () => {
    const d = await api(`/portal/api/student/exams/${$('#rExam').value}/results`);
    $('#rBody').innerHTML = kpis([
      { label: 'Marks Awarded', value: d.marksAwarded },
      { label: 'Maximum Marks', value: d.maximumMarks },
      { label: 'Percentage', value: fmt.pct(d.percentage) },
      { label: 'Published', value: d.published ? 'Yes' : 'Pending', note: d.published ? 'released by faculty' : '' },
    ]) + section('Question-wise feedback', table(['Question', 'Marks', 'Comments', 'Published'],
      d.evaluations.map((e) => [esc(e.questionId), `${esc(e.marksAwarded)} / ${esc(e.maximumMarks)}`,
        esc(e.comments || ''), badge(e.published ? 'Published' : 'Draft', e.published ? 'success' : '')]),
      'No evaluations recorded yet.'));
  };
  $('#rExam').onchange = load; await load();
}

async function renderProfile() {
  const d = await api('/portal/api/student/profile');
  root.innerHTML = section('Student profile', `
    <div class="row"><div class="field"><label>Student name</label><input readonly value="${esc(d.user.displayName)}"></div>
      <div class="field"><label>Student ID</label><input readonly class="mono" value="${esc(d.user.userId)}"></div></div>
    <div class="row"><div class="field"><label>Department</label><input readonly value="${esc((d.user.departments || []).join(', '))}"></div>
      <div class="field"><label>Batch</label><input readonly value="${esc(d.user.batch || '—')}"></div></div>
    <div class="field"><label>Enrolled courses</label><input readonly value="${esc(d.courses.map((c) => c.name || c.courseId).join(', '))}"></div>
    <p class="muted">Students can access only their own profile, examinations, sessions, results and submissions.</p>`);
}


