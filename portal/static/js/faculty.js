import {
  api, me, requireRole, shell, activeSection, kpis, table, badge, section,
  toast, modal, confirmBox, $, $$, esc, fmt, barChart,
} from './portal.js?v=qa2';

const NAV = [
  { id: 'overview', label: 'Overview', icon: 'grid' },
  { id: 'courses', label: 'My Courses', icon: 'book' },
  { id: 'enrollments', label: 'Student Enrollments', icon: 'users' },
  { id: 'create', label: 'Create Examination', icon: 'plus' },
  { id: 'schedule', label: 'Examination Schedule', icon: 'calendar' },
  { id: 'monitor', label: 'Live Monitoring', icon: 'monitor' },
  { id: 'submissions', label: 'Submissions', icon: 'file' },
  { id: 'evaluation', label: 'Evaluation & Grading', icon: 'clipboard' },
  { id: 'analytics', label: 'Results & Analytics', icon: 'bar' },
];
const ALLOWED = NAV.map((n) => n.id);
let root, user;

const newDraft = () => ({
  examId: `EX-${Date.now().toString(36).toUpperCase()}`,
  title: '', courseId: '', subject: '', description: '', totalMarks: 0,
  examDate: '', startTime: '', endTime: '', durationMinutes: 60, instructions: '',
  status: 'draft', departmentId: '',
  assignment: { mode: 'course', studentIds: [], batches: [], courseIds: [], maxAttempts: 1, variants: {} },
  questions: [],
  simulator: {
    routerModels: ['Cisco 1941'], switchModels: ['Cisco 2960'], endDevices: ['PC', 'Server'],
    deviceQuantities: {}, initialTopology: { devices: [], links: [] },
    initialConfigurations: {}, availableInterfaces: ['FastEthernet0/0', 'GigabitEthernet0/0'],
    requiredConnections: [], permittedFeatures: ['cli', 'topology', 'ping'],
  },
  security: {
    allowedIps: [], allowedCidrs: [], startRestrictions: {}, maxAttempts: 1,
    oneActiveSession: true, deviceRegistration: false, fullscreenMonitoring: true,
    tabVisibilityMonitoring: true, reconnectPolicy: 'reconnect',
    autoSubmitOnExpiry: true, autosaveSeconds: 30, activityLogging: true,
  },
});
let wizard = { step: 1, draft: newDraft() };

export async function initFaculty() {
  user = requireRole(await me(), 'FACULTY');
  root = shell({
    user, role: 'FACULTY', title: 'Faculty Workspace',
    subtitle: 'Examination design, live monitoring, evidence review and grading',
    nav: NAV,
    actions: `<button class="btn btn-primary btn-sm" id="quickCreate">${window.NETLAB_ICON('plus', 15)} Create Practical Examination</button>`,
  });
  $('#quickCreate').onclick = () => { location.hash = 'create'; };
  window.addEventListener('hashchange', render);
  await render();
}

async function render() {
  const id = activeSection('overview', ALLOWED);
  $$('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.section === id));
  const titles = {
    overview: ['Faculty Overview', 'Your courses, examinations and recent submissions'],
    courses: ['My Courses', 'Courses assigned to your faculty account'],
    enrollments: ['Student Enrollments', 'Students eligible for your courses'],
    create: ['Create Practical Examination', 'Six-step examination builder integrated with the NETLAB simulator'],
    schedule: ['Examination Schedule', 'Scheduled and published practical examinations'],
    monitor: ['Live Examination Monitoring', 'Open the command center for real-time student monitoring'],
    submissions: ['Submissions', 'Immutable question-wise evidence records'],
    evaluation: ['Evaluation & Grading', 'Rubric-based manual and automated assessment'],
    analytics: ['Results & Analytics', 'Examination performance and alert analytics'],
  };
  document.getElementById('topTitle').textContent = titles[id][0];
  document.querySelector('.page-head h1').textContent = titles[id][0];
  document.querySelector('.page-head p').textContent = titles[id][1];
  root.innerHTML = '<div class="muted">Loading…</div>';
  try {
    await ({ overview: renderOverview, courses: renderCourses, enrollments: renderEnrollments,
      create: renderWizard, schedule: renderSchedule, monitor: renderMonitor,
      submissions: renderSubmissions, evaluation: renderEvaluation,
      analytics: renderAnalytics }[id])();
  } catch (err) { root.innerHTML = `<div class="card"><div class="empty">${esc(err.message)}</div></div>`; }
}

async function renderOverview() {
  const d = await api('/portal/api/faculty/summary');
  const k = d.kpis;
  root.innerHTML = kpis([
    { label: 'My Students', value: fmt.num(k.myStudents) },
    { label: 'My Courses', value: fmt.num(k.myCourses) },
    { label: 'Scheduled', value: fmt.num(k.scheduledExaminations) },
    { label: 'Currently Active', value: fmt.num(k.activeExaminations), note: 'live' },
    { label: 'Pending Submissions', value: fmt.num(k.pendingSubmissions) },
    { label: 'Pending Evaluations', value: fmt.num(k.pendingEvaluations) },
  ]) + `<div class="grid cols-2" style="margin-top:16px">
    ${section('Upcoming examinations', table(['Exam', 'Date', 'Time', 'Status'],
      d.upcoming.map((e) => [esc(e.title), fmt.date(e.examDate), esc(e.startTime), badge(e.status, 'info')]),
      'No upcoming examinations.'))}
    ${section('Currently running', table(['Exam', 'ID', 'Duration', 'Action'],
      d.running.map((e) => [esc(e.title), esc(e.examId), `${e.durationMinutes}m`,
        `<a href="#monitor" class="btn btn-sm btn-teal">Monitor</a>`]),
      'Nothing is running right now.'))}
  </div>
  ${section('Recent submissions', table(['Student', 'Exam', 'Question', 'Submitted'],
    d.recentSubmissions.map((s) => [esc(s.studentName || s.studentId), esc(s.examId),
      esc(s.questionId), fmt.time(s.submittedAt)]), 'No finalized submissions yet.'))}`;
}

async function renderCourses() {
  const { courses } = await api('/portal/api/faculty/courses');
  root.innerHTML = section('Assigned courses', table(['Code', 'Name', 'Department', 'Description'],
    courses.map((c) => [esc(c.code), esc(c.name), esc(c.departmentId), esc(c.description)]),
    'No courses assigned.'));
}

async function renderEnrollments() {
  const { students } = await api('/portal/api/faculty/students');
  root.innerHTML = section('Eligible students', table(['Student ID', 'Name', 'Username', 'Batch', 'Courses'],
    students.map((s) => [esc(s.userId), esc(s.displayName), esc(s.username), esc(s.batch || '—'),
      esc((s.courses || []).length)]), 'No students enrolled.'));
}

async function renderSchedule() {
  const { exams: rows } = await api('/portal/api/faculty/exams');
  root.innerHTML = section('Examination schedule', table(['ID', 'Title', 'Date', 'Time', 'Duration', 'Status', 'Publish'],
    rows.map((e) => [esc(e.examId), esc(e.title), fmt.date(e.examDate), esc(e.startTime),
      `${e.durationMinutes}m`, badge(e.status, e.status === 'active' ? 'teal' : ''),
      e.status !== 'published' ? `<button class="btn btn-sm btn-primary" data-pub="${e.examId}">Publish</button>` : 'Published'])),
    'Create and publish an examination to see it here.');
  $$('[data-pub]').forEach((b) => b.onclick = () => confirmBox('Publish examination',
    'Publishing versions the definition and opens it to assigned students.', async () => {
      await api(`/portal/api/faculty/exams/${b.dataset.pub}/publish`, { method: 'POST', body: {} });
      toast('Examination published'); renderSchedule();
    }));
}

async function renderMonitor() {
  const { exams: rows } = await api('/portal/api/faculty/exams');
  const live = rows.filter((e) => ['published', 'active', 'scheduled'].includes(e.status));
  root.innerHTML = section('Open live command center', `
    <p class="muted">Select an examination to open the topology-first monitoring workspace. Faculty access is read-only.</p>
    <div class="row" style="margin-top:14px">${live.map((e) => `
      <a class="btn" href="/portal/command-center?exam=${encodeURIComponent(e.examId)}" target="_blank">
        ${window.NETLAB_ICON('monitor', 15)} ${esc(e.title)}
      </a>`).join('') || 'No examinations available.'}</div>`);
}

async function renderSubmissions() {
  const { exams: rows } = await api('/portal/api/faculty/exams');
  let all = [], pending = 0;
  for (const e of rows) {
    try {
      const d = await api(`/portal/api/faculty/exams/${e.examId}/submissions`);
      all.push(...d.submissions.map((s) => ({ ...s, examTitle: e.title })));
      pending += d.pendingFinalization || 0;
    } catch (_) { /* unpublished exams have no evidence */ }
  }
  root.innerHTML = section('Finalized question submissions', table(['Student', 'Exam', 'Question', 'Version', 'Submitted', 'Evidence'],
    all.map((s) => [esc(s.studentName || s.studentId), esc(s.examTitle), esc(s.questionTitle || s.questionId),
      `v${esc(s.version)}`, fmt.time(s.submittedAt),
      `<button class="btn btn-sm" data-evidence="${esc(s.examId)}|${esc(s.studentId)}|${esc(s.questionId)}">Inspect</button>`]),
    'No finalized submissions yet.'));
  if (pending) toast(`${pending} expired session(s) are still being submitted. Open this page again to load them.`);
  $$('[data-evidence]').forEach((b) => b.onclick = () => {
    const [examId, studentId, questionId] = b.dataset.evidence.split('|');
    modal('Evidence record', `<div id="evBody" class="muted">Loading…</div>
      <div class="toolbar" style="margin-top:14px">
        <button class="btn btn-sm" data-kind="pdf">PDF</button>
        <button class="btn btn-sm" data-kind="screenshot">Screenshot</button>
        <button class="btn btn-sm" data-kind="commands">Commands</button>
        <button class="btn btn-sm" data-kind="verify">Verify integrity</button>
      </div>`, (w) => {
      const base = `/portal/api/faculty/exams/${examId}/evidence/${studentId}/${questionId}`;
      w.querySelectorAll('[data-kind]').forEach((btn) => btn.onclick = async () => {
        const kind = btn.dataset.kind;
        if (kind === 'pdf' || kind === 'screenshot') {
          const res = await fetch(`${base}/${kind}`, { credentials: 'same-origin' });
          if (!res.ok) return toast('Evidence not available', true);
          const url = URL.createObjectURL(await res.blob());
          window.open(url, '_blank');
        } else {
          const d = await api(`${base}/${kind}`);
          w.querySelector('#evBody').innerHTML = kind === 'commands'
            ? `<pre class="mono" style="white-space:pre-wrap">${esc(JSON.stringify(d.commandHistories, null, 2))}</pre>`
            : `<pre class="mono">${esc(JSON.stringify(d, null, 2))}</pre>`;
        }
      });
    });
  });
}

async function renderEvaluation() {
  const { exams: rows } = await api('/portal/api/faculty/exams');
  if (!rows.length) { root.innerHTML = section('Evaluation', '<div class="empty">Create an examination first.</div>'); return; }
  root.innerHTML = section('Evaluation & grading', `
    <div class="field" style="max-width:420px"><label>Examination</label><select id="evExam">${rows.map((e) => `<option value="${esc(e.examId)}">${esc(e.title)}</option>`).join('')}</select></div>
    <div id="evRows" class="muted">Select an examination to grade its finalized questions.</div>`);
  const load = async () => {
    const examId = $('#evExam').value;
    const [subs, evals] = await Promise.all([
      api(`/portal/api/faculty/exams/${examId}/submissions`),
      api(`/portal/api/faculty/exams/${examId}/evaluations`)]);
    const byKey = Object.fromEntries(evals.evaluations.map((e) => [`${e.studentId}|${e.questionId}`, e]));
    $('#evRows').innerHTML = table(['Student', 'Question', 'Marks', 'Comments', 'Published', 'Grade'],
      subs.submissions.map((s) => {
        const key = `${s.studentId}|${s.questionId}`;
        const ev = byKey[key] || {};
        return [esc(s.studentName || s.studentId), esc(s.questionTitle || s.questionId),
          `${esc(ev.marksAwarded ?? 0)} / ${esc(s.points ?? '—')}`, esc(ev.comments || ''),
          badge(ev.published ? 'Published' : 'Draft', ev.published ? 'success' : ''),
          `<button class="btn btn-sm btn-primary" data-grade="${key}">Grade</button>`];
      }), 'No finalized submissions to grade.');
    $$('[data-grade]').forEach((b) => b.onclick = () => {
      const [studentId, questionId] = b.dataset.grade.split('|');
      const ev = byKey[b.dataset.grade] || {};
      modal('Grade question', `
        <div class="field"><label>Marks awarded</label><input id="g_marks" type="number" step="0.5" value="${esc(ev.marksAwarded || 0)}"></div>
        <div class="field"><label>Faculty comments</label><textarea id="g_comments">${esc(ev.comments || '')}</textarea></div>
        <label style="display:flex;gap:8px;align-items:center"><input id="g_pub" type="checkbox" style="width:auto" ${ev.published ? 'checked' : ''}> Publish result</label>
        <div class="toolbar" style="margin-top:14px"><button class="btn btn-primary" id="g_save">Save evaluation</button></div>`, (w, close) => {
        w.querySelector('#g_save').onclick = async () => {
          try {
            await api(`/portal/api/faculty/exams/${examId}/student/${studentId}/questions/${questionId}/evaluate?runAutomated=true`,
              { method: 'POST', body: { marksAwarded: Number(w.querySelector('#g_marks').value),
                comments: w.querySelector('#g_comments').value,
                published: w.querySelector('#g_pub').checked, rubricScores: {} } });
            close(); toast('Evaluation saved'); load();
          } catch (err) { toast(err.message, true); }
        };
      });
    });
  };
  $('#evExam').onchange = load;
  await load();
}

async function renderAnalytics() {
  const { exams: rows } = await api('/portal/api/faculty/exams');
  if (!rows.length) { root.innerHTML = section('Analytics', '<div class="empty">No examinations yet.</div>'); return; }
  root.innerHTML = `<div class="field" style="max-width:420px"><label>Examination</label><select id="anExam">${rows.map((e) => `<option value="${esc(e.examId)}">${esc(e.title)}</option>`).join('')}</select></div><div id="anBody"></div>`;
  const load = async () => {
    const d = await api(`/portal/api/faculty/exams/${$('#anExam').value}/analytics`);
    $('#anBody').innerHTML = kpis([
      { label: 'Questions', value: d.questions },
      { label: 'Registered Students', value: d.registeredStudents },
      { label: 'Active Sessions', value: d.activeSessions },
      { label: 'Submitted Students', value: d.submittedStudents },
      { label: 'Graded Questions', value: d.gradedQuestions },
      { label: 'Average Score', value: fmt.pct(d.averageScore) },
    ]) + section('Alerts by severity', barChart(d.alertsBySeverity));
  };
  $('#anExam').onchange = load; await load();
}

/* ------------------------------- exam wizard ------------------------------- */
async function renderWizard() {
  const stepNames = ['General', 'Assignment', 'Questions', 'Simulator', 'Security', 'Review'];
  root.innerHTML = `<div class="wizard">
    <div class="steps">${stepNames.map((s, i) => `<div class="step ${wizard.step === i + 1 ? 'active' : ''} ${wizard.step > i + 1 ? 'done' : ''}">
      <span class="num">${wizard.step > i + 1 ? '✓' : i + 1}</span><span>${s}</span></div>`).join('')}</div>
    <div class="card"><div class="card-head"><h2>Step ${wizard.step} of 6 · ${stepNames[wizard.step - 1]}</h2>
      <span class="muted mono">${esc(wizard.draft.examId)}</span></div>
      <div class="card-body" id="wizBody"></div></div>
  </div>`;
  await ({ 1: stepGeneral, 2: stepAssignment, 3: stepQuestions, 4: stepSimulator,
    5: stepSecurity, 6: stepReview }[wizard.step])();
}

function wizardActions(capture, back = true) {
  const body = $('#wizBody');
  body.insertAdjacentHTML('beforeend', `<div class="wizard-actions">
    ${back ? '<button class="btn" id="wBack">Back</button>' : ''}
    <button class="btn btn-primary" id="wNext">${wizard.step === 6 ? 'Finish' : 'Continue'}</button>
  </div>`);
  const backBtn = $('#wBack'); if (backBtn) backBtn.onclick = () => { capture(); wizard.step--; renderWizard(); };
  $('#wNext').onclick = async () => {
    capture();
    if (wizard.step < 6) { wizard.step++; renderWizard(); }
    else { location.hash = 'schedule'; }
  };
}

function stepGeneral() {
  const d = wizard.draft;
  $('#wizBody').innerHTML = `
    <div class="row"><div class="field"><label>Examination title</label><input id="g_title" value="${esc(d.title)}"></div>
      <div class="field"><label>Examination ID</label><input id="g_id" value="${esc(d.examId)}"></div></div>
    <div class="row"><div class="field"><label>Course ID</label><input id="g_course" value="${esc(d.courseId)}" placeholder="crs_..."></div>
      <div class="field"><label>Subject</label><input id="g_subject" value="${esc(d.subject)}"></div></div>
    <div class="field"><label>Description</label><textarea id="g_desc">${esc(d.description)}</textarea></div>
    <div class="row"><div class="field"><label>Total marks</label><input id="g_marks" type="number" value="${esc(d.totalMarks)}"></div>
      <div class="field"><label>Duration (minutes)</label><input id="g_duration" type="number" value="${esc(d.durationMinutes)}"></div>
      <div class="field"><label>Date</label><input id="g_date" type="date" value="${esc(d.examDate)}"></div></div>
    <div class="row"><div class="field"><label>Start time</label><input id="g_start" type="time" value="${esc(d.startTime)}"></div>
      <div class="field"><label>End time</label><input id="g_end" type="time" value="${esc(d.endTime)}"></div></div>
    <div class="field"><label>Instructions</label><textarea id="g_instructions">${esc(d.instructions)}</textarea></div>`;
  wizardActions(() => Object.assign(d, {
    examId: $('#g_id').value.trim() || d.examId, title: $('#g_title').value,
    courseId: $('#g_course').value, subject: $('#g_subject').value,
    description: $('#g_desc').value, totalMarks: Number($('#g_marks').value),
    durationMinutes: Number($('#g_duration').value), examDate: $('#g_date').value,
    startTime: $('#g_start').value, endTime: $('#g_end').value,
    instructions: $('#g_instructions').value,
  }), false);
}

// The form has no time zone, so send the exact instants in the faculty member's own.
function examWindow(d) {
  if (!d.examDate) return { startsAt: '', endsAt: '' };
  const at = (time) => new Date(`${d.examDate}T${time}`);
  const start = at(d.startTime || '00:00');
  const end = at(d.endTime || '23:59');
  if (end <= start) end.setDate(end.getDate() + 1);
  return { startsAt: start.toISOString(), endsAt: end.toISOString() };
}

async function stepAssignment() {
  const [courses, students] = await Promise.all([
    api('/portal/api/faculty/courses'), api('/portal/api/faculty/students')]);
  const d = wizard.draft;
  $('#wizBody').innerHTML = `
    <div class="field"><label>Assignment mode</label><select id="a_mode">
      ${['course', 'individual', 'batch', 'all'].map((m) => `<option value="${m}" ${d.assignment.mode === m ? 'selected' : ''}>${m}</option>`).join('')}
    </select></div>
    <div class="field"><label>Courses</label><select id="a_courses" multiple size="5">${courses.courses.map((c) =>
      `<option value="${esc(c.courseId)}" ${(d.assignment.courseIds || []).includes(c.courseId) ? 'selected' : ''}>${esc(c.code)} · ${esc(c.name)}</option>`).join('')}</select></div>
    <div class="field"><label>Individual students</label><select id="a_students" multiple size="6">${students.students.map((s) =>
      `<option value="${esc(s.userId)}" ${(d.assignment.studentIds || []).includes(s.userId) ? 'selected' : ''}>${esc(s.displayName)} · ${esc(s.userId)}</option>`).join('')}</select></div>
    <div class="row"><div class="field"><label>Batches (comma separated)</label><input id="a_batches" value="${esc((d.assignment.batches || []).join(', '))}"></div>
      <div class="field"><label>Maximum attempts</label><input id="a_attempts" type="number" min="1" value="${esc(d.assignment.maxAttempts || 1)}"></div></div>
    <p class="muted">Student-specific variants can be added after publishing by editing the exam definition through the API; each variant keeps its own immutable evidence.</p>`;
  wizardActions(() => {
    d.assignment = {
      mode: $('#a_mode').value,
      courseIds: Array.from($('#a_courses').selectedOptions).map((o) => o.value),
      studentIds: Array.from($('#a_students').selectedOptions).map((o) => o.value),
      batches: $('#a_batches').value.split(',').map((s) => s.trim()).filter(Boolean),
      maxAttempts: Number($('#a_attempts').value) || 1,
      variants: d.assignment.variants || {},
    };
  });
}

function stepQuestions() {
  const d = wizard.draft;
  const renderRows = () => {
    $('#qRows').innerHTML = d.questions.map((q, i) => `
      <div class="question-row" data-q="${i}">
        <div class="row"><div class="field"><label>Question number</label><input data-f="number" type="number" value="${esc(q.number || i + 1)}"></div>
          <div class="field"><label>Title</label><input data-f="title" value="${esc(q.title || '')}"></div>
          <div class="field"><label>Marks</label><input data-f="marks" type="number" value="${esc(q.marks || 0)}"></div>
          <div class="field"><label>Category</label><input data-f="category" value="${esc(q.category || '')}"></div></div>
        <div class="field"><label>Description</label><textarea data-f="description">${esc(q.description || '')}</textarea></div>
        <div class="field"><label>Instructions</label><textarea data-f="instructions">${esc(q.instructions || '')}</textarea></div>
        <details><summary class="muted" style="cursor:pointer">Advanced topology, rubric and checks (JSON)</summary>
          <textarea data-f="advanced" style="min-height:150px">${esc(JSON.stringify({
            expectedTopology: q.expectedTopology || { name: `topology-${i + 1}`, devices: [] },
            requiredDevices: q.requiredDevices || [], expectedConfigurations: q.expectedConfigurations || [],
            markingRubric: q.markingRubric || [], automatedChecks: q.automatedChecks || [],
            referenceImages: q.referenceImages || [], supportingDocuments: q.supportingDocuments || [],
            timeAllocationMinutes: q.timeAllocationMinutes || null,
          }, null, 2))}</textarea></details>
        <button class="btn btn-sm btn-danger" data-del="${i}">Remove question</button>
      </div>`).join('') || '<div class="empty">No questions yet. Add at least one practical question.</div>';
    $$('[data-del]').forEach((b) => b.onclick = () => { capture(); d.questions.splice(Number(b.dataset.del), 1); renderRows(); });
  };
  const capture = () => {
    $$('[data-q]').forEach((row) => {
      const i = Number(row.dataset.q);
      const q = d.questions[i];
      q.number = Number(row.querySelector('[data-f="number"]').value);
      q.title = row.querySelector('[data-f="title"]').value;
      q.marks = Number(row.querySelector('[data-f="marks"]').value);
      q.category = row.querySelector('[data-f="category"]').value;
      q.description = row.querySelector('[data-f="description"]').value;
      q.instructions = row.querySelector('[data-f="instructions"]').value;
      try { Object.assign(q, JSON.parse(row.querySelector('[data-f="advanced"]').value)); } catch (_) { /* keep previous */ }
      q.questionId = q.questionId || `Q${i + 1}`;
    });
  };
  $('#wizBody').innerHTML = `<div id="qRows"></div><button class="btn btn-sm" id="addQ">+ Add question</button>`;
  $('#addQ').onclick = () => { capture(); d.questions.push({ questionId: `Q${d.questions.length + 1}`, number: d.questions.length + 1, title: '', marks: 0 }); renderRows(); };
  renderRows();
  wizardActions(capture);
}

function stepSimulator() {
  const s = wizard.draft.simulator;
  $('#wizBody').innerHTML = `
    <div class="row"><div class="field"><label>Router models (comma separated)</label><input id="s_routers" value="${esc((s.routerModels || []).join(', '))}"></div>
      <div class="field"><label>Switch models</label><input id="s_switches" value="${esc((s.switchModels || []).join(', '))}"></div></div>
    <div class="row"><div class="field"><label>End devices</label><input id="s_end" value="${esc((s.endDevices || []).join(', '))}"></div>
      <div class="field"><label>Available interfaces</label><input id="s_ifaces" value="${esc((s.availableInterfaces || []).join(', '))}"></div></div>
    <div class="field"><label>Permitted simulator features</label><input id="s_features" value="${esc((s.permittedFeatures || []).join(', '))}"></div>
    <div class="field"><label>Initial topology / device quantities / configurations (JSON)</label>
      <textarea id="s_json" style="min-height:220px">${esc(JSON.stringify({
        initialTopology: s.initialTopology || {}, deviceQuantities: s.deviceQuantities || {},
        initialConfigurations: s.initialConfigurations || {}, requiredConnections: s.requiredConnections || [],
      }, null, 2))}</textarea></div>
    <p class="muted">These settings are stored with the examination and loaded into the existing simulator engine; the engine itself is never replaced.</p>`;
  wizardActions(() => {
    const csv = (id) => $(id).value.split(',').map((x) => x.trim()).filter(Boolean);
    Object.assign(s, { routerModels: csv('#s_routers'), switchModels: csv('#s_switches'),
      endDevices: csv('#s_end'), availableInterfaces: csv('#s_ifaces'), permittedFeatures: csv('#s_features') });
    try { Object.assign(s, JSON.parse($('#s_json').value)); } catch (_) { /* keep previous */ }
  });
}

function stepSecurity() {
  const s = wizard.draft.security;
  const toggle = (id, label, checked) => `<label style="display:flex;gap:9px;align-items:center;margin-bottom:10px">
    <input id="${id}" type="checkbox" style="width:auto" ${checked ? 'checked' : ''}> ${label}</label>`;
  $('#wizBody').innerHTML = `
    <div class="row"><div class="field"><label>Authorized IPs (comma separated)</label><input id="sec_ips" value="${esc((s.allowedIps || []).join(', '))}"></div>
      <div class="field"><label>Authorized CIDR ranges</label><input id="sec_cidrs" value="${esc((s.allowedCidrs || []).join(', '))}"></div></div>
    <div class="row"><div class="field"><label>Maximum attempts</label><input id="sec_attempts" type="number" min="1" value="${esc(s.maxAttempts || 1)}"></div>
      <div class="field"><label>Autosave interval (seconds)</label><input id="sec_auto" type="number" min="5" value="${esc(s.autosaveSeconds || 30)}"></div>
      <div class="field"><label>Reconnect policy</label><select id="sec_reconnect">
        ${['reconnect', 'require-faculty', 'lock'].map((v) => `<option ${s.reconnectPolicy === v ? 'selected' : ''}>${v}</option>`).join('')}</select></div></div>
    ${toggle('sec_one', 'One active session per student', s.oneActiveSession)}
    ${toggle('sec_device', 'Device registration required', s.deviceRegistration)}
    ${toggle('sec_full', 'Full-screen exit monitoring (advisory)', s.fullscreenMonitoring)}
    ${toggle('sec_tab', 'Tab visibility monitoring (advisory)', s.tabVisibilityMonitoring)}
    ${toggle('sec_expiry', 'Automatic submission on expiry', s.autoSubmitOnExpiry)}
    ${toggle('sec_log', 'Examination activity logging', s.activityLogging)}
    <p class="muted">Browser monitoring is advisory telemetry for faculty review. It is not absolute cheat prevention and never automatically penalizes a student.</p>`;
  wizardActions(() => {
    const csv = (id) => $(id).value.split(',').map((x) => x.trim()).filter(Boolean);
    Object.assign(s, { allowedIps: csv('#sec_ips'), allowedCidrs: csv('#sec_cidrs'),
      maxAttempts: Number($('#sec_attempts').value) || 1,
      autosaveSeconds: Number($('#sec_auto').value) || 30,
      reconnectPolicy: $('#sec_reconnect').value,
      oneActiveSession: $('#sec_one').checked, deviceRegistration: $('#sec_device').checked,
      fullscreenMonitoring: $('#sec_full').checked, tabVisibilityMonitoring: $('#sec_tab').checked,
      autoSubmitOnExpiry: $('#sec_expiry').checked, activityLogging: $('#sec_log').checked });
  });
}

function stepReview() {
  const d = wizard.draft;
  $('#wizBody').innerHTML = `
    <div class="grid cols-3">
      ${section('General', `<p><b>${esc(d.title)}</b></p><p class="muted">${esc(d.description)}</p>
        <p>${fmt.date(d.examDate)} · ${esc(d.startTime)}–${esc(d.endTime)} · ${d.durationMinutes} min</p>`)}
      ${section('Assignment', `<p>${esc(d.assignment.mode)}</p><p class="muted">${d.assignment.studentIds.length} students · ${d.assignment.courseIds.length} courses</p>`)}
      ${section('Questions', `<p><b>${d.questions.length}</b> practical questions</p>
        <p class="muted">${d.questions.map((q) => esc(q.title)).join(', ')}</p>`)}
    </div>
    ${section('Security summary', `<p class="mono" style="white-space:pre-wrap">${esc(JSON.stringify({
      allowedIps: d.security.allowedIps, allowedCidrs: d.security.allowedCidrs,
      oneActiveSession: d.security.oneActiveSession, maxAttempts: d.security.maxAttempts,
      autosaveSeconds: d.security.autosaveSeconds, browserMonitoring: {
        fullscreen: d.security.fullscreenMonitoring, tabVisibility: d.security.tabVisibilityMonitoring },
    }, null, 2))}</p>`)}
    ${section('Complete definition', `<pre class="mono" style="white-space:pre-wrap;max-height:260px;overflow:auto">${esc(JSON.stringify(d, null, 2))}</pre>`)}
    <div class="wizard-actions"><button class="btn" id="wBack">Back</button>
      <button class="btn" id="saveDraft">Save draft</button>
      <button class="btn" id="scheduleExam">Schedule</button>
      <button class="btn btn-primary" id="publishExam">Review &amp; Publish</button></div>`;
  $('#wBack').onclick = () => { wizard.step--; renderWizard(); };
  const save = async (status) => {
    try {
      await api('/portal/api/faculty/exams', { method: 'POST',
        body: { ...d, ...examWindow(d), status, allowUpdate: true } });
      toast(`Examination ${status}`); location.hash = 'schedule';
    } catch (err) { toast(err.message, true); }
  };
  $('#saveDraft').onclick = () => save('draft');
  $('#scheduleExam').onclick = () => save('scheduled');
  $('#publishExam').onclick = () => confirmBox('Publish examination',
    'Publishing creates a versioned, auditable definition and opens it to assigned students.', () => save('published'));
}

