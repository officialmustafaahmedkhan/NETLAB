import {
  api, me, requireRole, shell, activeSection, kpis, table, badge, section,
  barChart, toast, modal, confirmBox, $, $$, esc, fmt,
} from './portal.js?v=qa2';

const NAV = [
  { id: 'overview', label: 'Overview', icon: 'grid' },
  { id: 'faculty', label: 'Faculty Management', icon: 'users' },
  { id: 'students', label: 'Student Management', icon: 'user' },
  { id: 'academics', label: 'Departments & Courses', icon: 'book' },
  { id: 'exams', label: 'Examination Management', icon: 'clipboard' },
  { id: 'active', label: 'Active Examinations', icon: 'activity' },
  { id: 'access', label: 'IP Access Control', icon: 'shield' },
  { id: 'results', label: 'Results & Reports', icon: 'bar' },
  { id: 'audit', label: 'Audit Logs', icon: 'log' },
  { id: 'settings', label: 'System Settings', icon: 'settings' },
];
const ALLOWED = NAV.map((n) => n.id);
let root, user;

export async function initAdmin() {
  user = requireRole(await me(), 'ADMIN');
  root = shell({ user, role: 'ADMIN', title: 'Institutional Overview',
    subtitle: 'NETLAB administration, governance and platform health', nav: NAV });
  window.addEventListener('hashchange', render);
  await render();
}

async function render() {
  const id = activeSection('overview', ALLOWED);
  $$('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.section === id));
  const titles = {
    overview: ['Institutional Overview', 'Live institutional KPIs and recent activity'],
    faculty: ['Faculty Management', 'Create and manage faculty accounts, departments and course assignments'],
    students: ['Student Management', 'Student accounts, batches, course enrollment and examination history'],
    academics: ['Departments & Courses', 'Institutional structure used for assignment and analytics'],
    exams: ['Examination Management', 'All practical examinations across the institution'],
    active: ['Active Examinations', 'Currently running examinations and sessions'],
    access: ['IP Access Control', 'Authorized institutional LAN and CIDR ranges'],
    results: ['Results & Reports', 'Evaluation records and published results'],
    audit: ['Audit Logs', 'Account, examination and administrative actions'],
    settings: ['System Settings', 'Global platform policies'],
  };
  document.getElementById('topTitle').textContent = titles[id][0];
  document.querySelector('.page-head h1').textContent = titles[id][0];
  document.querySelector('.page-head p').textContent = titles[id][1];
  root.innerHTML = '<div class="muted">Loading…</div>';
  try {
    await ({
      overview: renderOverview, faculty: renderFaculty, students: renderStudents,
      academics: renderAcademics, exams: renderExams, active: renderActive,
      access: renderAccess, results: renderResults, audit: renderAudit,
      settings: renderSettings,
    }[id])();
  } catch (err) { root.innerHTML = `<div class="card"><div class="empty">${esc(err.message)}</div></div>`; }
}

async function renderOverview() {
  const d = await api('/portal/api/admin/summary');
  const k = d.kpis;
  root.innerHTML = kpis([
    { label: 'Total Students', value: fmt.num(k.totalStudents) },
    { label: 'Registered Faculty', value: fmt.num(k.registeredFaculty) },
    { label: 'Active Departments', value: fmt.num(k.activeDepartments) },
    { label: 'Active Courses', value: fmt.num(k.activeCourses) },
    { label: 'Total Examinations', value: fmt.num(k.totalExaminations) },
    { label: 'Active Examinations', value: fmt.num(k.activeExaminations), note: 'in progress' },
    { label: 'Completed', value: fmt.num(k.completedExaminations) },
    { label: 'Pending Evaluations', value: fmt.num(k.pendingEvaluations) },
  ]) + `<div class="grid cols-2" style="margin-top:16px">
    ${section('Examination participation', barChart(d.analytics.examStatus))}
    ${section('Pass / fail distribution', barChart(d.analytics.passFail))}
  </div>
  <div class="grid cols-2" style="margin-top:16px">
    ${section('Department performance', barChart(d.analytics.departmentPerformance))}
    ${section('Recent system activity', table(['Time', 'Action', 'Actor', 'Target'],
      d.recentActivity.slice(0, 8).map((a) => [
        fmt.time(a.timestamp), esc(a.action), esc(a.actorId.slice(0, 10)), esc(a.target.slice(0, 18))
      ])))}
  </div>`;
}

async function renderFaculty() {
  const { users } = await api('/portal/api/admin/users?role=FACULTY');
  root.innerHTML = section('Faculty accounts', table(['Faculty ID', 'Name', 'Username', 'Department', 'Courses', 'Status', 'Actions'],
    users.map((u) => [esc(u.userId), esc(u.displayName), esc(u.username),
      esc((u.departments || []).join(', ')), esc((u.courses || []).length),
      badge(u.status, u.status === 'active' ? 'success' : 'danger'),
      `<button class="btn btn-sm" data-reset="${u.userId}">Reset password</button>
       <button class="btn btn-sm" data-toggle="${u.userId}">${u.status === 'active' ? 'Deactivate' : 'Activate'}</button>`])),
    '<button class="btn btn-primary btn-sm" id="addFaculty">+ Create Faculty ID</button>');
  $('#addFaculty').onclick = () => userForm('FACULTY', renderFaculty);
  $$('[data-reset]').forEach((b) => b.onclick = () => confirmBox('Reset password',
    'Generate a new temporary password for this faculty account?', async () => {
      const r = await api(`/portal/api/admin/users/${b.dataset.reset}/password-reset`, { method: 'POST' });
      modal('Temporary password', `<p class="muted">Copy this password now. It will not be shown again.</p>
        <div class="field"><input class="mono" readonly value="${esc(r.temporaryPassword)}"></div>`);
    }));
  $$('[data-toggle]').forEach((b) => b.onclick = async () => {
    const u = users.find((x) => x.userId === b.dataset.toggle);
    await api(`/portal/api/admin/users/${u.userId}`, { method: 'POST',
      body: { status: u.status === 'active' ? 'inactive' : 'active' } });
    toast('Account status updated'); renderFaculty();
  });
}

async function renderStudents() {
  const { users } = await api('/portal/api/admin/users?role=STUDENT');
  root.innerHTML = section('Student accounts', table(['Student ID', 'Name', 'Username', 'Batch', 'Courses', 'Status', 'Actions'],
    users.map((u) => [esc(u.userId), esc(u.displayName), esc(u.username), esc(u.batch || '—'),
      esc((u.courses || []).length), badge(u.status, u.status === 'active' ? 'success' : 'danger'),
      `<button class="btn btn-sm" data-reset="${u.userId}">Reset</button>`])),
    `<div style="display:flex;gap:8px"><button class="btn btn-primary btn-sm" id="addStudent">+ Create Student</button>
     <button class="btn btn-sm" id="bulk">Bulk import</button></div>`);
  $('#addStudent').onclick = () => userForm('STUDENT', renderStudents);
  $('#bulk').onclick = () => {
    modal('Bulk import students', `<p class="muted">Paste one JSON array of student objects: displayName, username, batch, courses. Leave password blank to generate a temporary password for each student.</p>
      <div class="field"><textarea id="bulkJson" style="min-height:180px" placeholder='[{"displayName":"Alice","username":"alice","batch":"2026A","courses":[]}]'></textarea></div>
      <button class="btn btn-primary" id="doBulk">Import</button>`, (w, close) => {
      w.querySelector('#doBulk').onclick = async () => {
        try {
          const students = JSON.parse(w.querySelector('#bulkJson').value);
          const r = await api('/portal/api/admin/users/bulk-import', { method: 'POST', body: { students } });
          close(); toast(`${(r.created || []).length} students imported`); renderStudents();
          if (r.errors?.length) toast(`${r.errors.length} row(s) skipped: ${r.errors[0].detail}`, true);
          const lines = (r.created || []).map((c) => `${c.user.username}\t${c.temporaryPassword}`);
          modal('Student credentials', `<p class="muted">Share these usernames and temporary passwords with students. Each student will be asked to set a new password on first sign-in. This list will not be shown again.</p>
            <div class="field"><textarea id="bulkCreds" class="mono" readonly style="min-height:180px">${esc(lines.join('\n'))}</textarea></div>
            <button class="btn btn-primary" id="copyCreds">Copy credentials</button>`, (cw) => {
            cw.querySelector('#copyCreds').onclick = async () => {
              try { await navigator.clipboard.writeText(cw.querySelector('#bulkCreds').value); toast('Copied'); }
              catch { cw.querySelector('#bulkCreds').select(); }
            };
          });
        } catch (err) { toast(err.message, true); }
      };
    });
  };
  $$('[data-reset]').forEach((b) => b.onclick = async () => {
    const r = await api(`/portal/api/admin/users/${b.dataset.reset}/password-reset`, { method: 'POST' });
    modal('Temporary password', `<div class="field"><input class="mono" readonly value="${esc(r.temporaryPassword)}"></div>`);
  });
}

function userForm(role, refresh) {
  modal(`Create ${role === 'FACULTY' ? 'Faculty' : 'Student'} account`, `
    <div class="row"><div class="field"><label>Username</label><input id="u_username"></div>
      <div class="field"><label>Display name</label><input id="u_name"></div></div>
    <div class="row"><div class="field"><label>Email</label><input id="u_email"></div>
      <div class="field"><label>${role === 'STUDENT' ? 'Batch' : 'Department ID'}</label><input id="u_group"></div></div>
    <div class="field"><label>Course IDs (comma separated)</label><input id="u_courses" placeholder="crs_..."></div>
    <div class="field"><label>Temporary password (blank to generate)</label><input id="u_password"></div>
    <button class="btn btn-primary" id="createUser">Create account</button>`, async (w, close) => {
    w.querySelector('#createUser').onclick = async () => {
      try {
        const body = {
          role,
          username: w.querySelector('#u_username').value,
          displayName: w.querySelector('#u_name').value,
          email: w.querySelector('#u_email').value,
          password: w.querySelector('#u_password').value,
          courses: w.querySelector('#u_courses').value.split(',').map((s) => s.trim()).filter(Boolean),
        };
        if (role === 'STUDENT') body.batch = w.querySelector('#u_group').value;
        else body.departments = w.querySelector('#u_group').value.split(',').map((s) => s.trim()).filter(Boolean);
        const r = await api(`/portal/api/admin/users/${role === 'STUDENT' ? 'students' : 'faculty'}`,
          { method: 'POST', body });
        close(); toast('Account created');
        modal('Credentials', `<p class="muted">${esc(r.user.userId)} · temporary password:</p>
          <div class="field"><input class="mono" readonly value="${esc(r.temporaryPassword)}"></div>`);
        refresh();
      } catch (err) { toast(err.message, true); }
    };
  });
}

async function renderAcademics() {
  const [deps, courses] = await Promise.all([
    api('/portal/api/admin/departments'), api('/portal/api/admin/courses')]);
  root.innerHTML = `<div class="grid cols-2">
    ${section('Departments', table(['Code', 'Name', 'Description'],
      deps.departments.map((d) => [esc(d.code), esc(d.name), esc(d.description)]),
      'No departments yet.'), '<button class="btn btn-sm" id="addDep">+ Department</button>')}
    ${section('Courses', table(['Code', 'Name', 'Department'],
      courses.courses.map((c) => [esc(c.code), esc(c.name), esc(c.departmentId)]),
      'No courses yet.'), '<button class="btn btn-sm" id="addCourse">+ Course</button>')}
  </div>`;
  $('#addDep').onclick = () => namedForm('department');
  $('#addCourse').onclick = () => namedForm('course');
}

function namedForm(kind) {
  modal(`Create ${kind}`, `<div class="field"><label>Name</label><input id="n_name"></div>
    <div class="field"><label>Code</label><input id="n_code"></div>
    <div class="field"><label>Description</label><textarea id="n_desc"></textarea></div>
    ${kind === 'course' ? '<div class="field"><label>Department ID</label><input id="n_dep"></div>' : ''}
    <button class="btn btn-primary" id="n_save">Save</button>`, (w, close) => {
    w.querySelector('#n_save').onclick = async () => {
      try {
        await api(`/portal/api/admin/${kind === 'course' ? 'courses' : 'departments'}`, { method: 'POST', body: {
          name: w.querySelector('#n_name').value, code: w.querySelector('#n_code').value,
          description: w.querySelector('#n_desc').value,
          departmentId: kind === 'course' ? w.querySelector('#n_dep').value : '',
        } });
        close(); toast(`${kind} created`); renderAcademics();
      } catch (err) { toast(err.message, true); }
    };
  });
}

async function renderExams() {
  const { exams: rows } = await api('/portal/api/admin/exams');
  root.innerHTML = section('All examinations', table(['Exam ID', 'Title', 'Course', 'Faculty', 'Status', 'Version'],
    rows.map((e) => [esc(e.examId), esc(e.title), esc(e.courseId || '—'), esc(e.facultyName || '—'),
      badge(e.status, e.status === 'active' ? 'teal' : e.status === 'completed' ? 'success' : ''), esc(e.version)])));
}

async function renderActive() {
  const { exams: rows } = await api('/portal/api/admin/exams');
  const active = rows.filter((e) => e.status === 'active');
  root.innerHTML = section('Active examinations', table(['Exam ID', 'Title', 'Faculty', 'Started', 'End time'],
    active.map((e) => [esc(e.examId), esc(e.title), esc(e.facultyName), fmt.date(e.examDate), esc(e.endTime)]),
    'No examinations are currently active.'));
}

async function renderAccess() {
  const { exams: rows } = await api('/portal/api/admin/exams');
  root.innerHTML = section('Examination IP policies', table(['Exam ID', 'Allowed IPs', 'Allowed CIDRs', 'Policy source'],
    rows.map((e) => {
      const s = e.security || {};
      return [esc(e.examId), esc((s.allowedIps || []).join(', ') || 'Any'),
        esc((s.allowedCidrs || []).join(', ') || 'Any'), 'Faculty-defined'];
    })));
}

async function renderResults() {
  const { exams: rows } = await api('/portal/api/admin/exams');
  root.innerHTML = section('Published evaluation records',
    `<p class="muted">Detailed grading and publication are managed by faculty. Use examination analytics for institutional reports.</p>
     ${table(['Exam ID', 'Title', 'Status'], rows.map((e) => [esc(e.examId), esc(e.title), badge(e.status)]))}`);
}

async function renderAudit() {
  const { audit } = await api('/portal/api/admin/audit?limit=500');
  root.innerHTML = section('Audit trail', table(['Timestamp', 'Actor', 'Role', 'Action', 'Target', 'IP'],
    audit.map((a) => [esc(a.timestamp), esc(a.actorId.slice(0, 14)), esc(a.actorRole),
      esc(a.action), esc(a.target.slice(0, 30)), esc(a.ip || '—')])));
}

async function renderSettings() {
  const s = await api('/portal/api/admin/settings');
  root.innerHTML = section('Global settings', `
    <div class="row"><div class="field"><label>Product name</label><input id="s_name" value="${esc(s.productName || 'NETLAB')}"></div>
      <div class="field"><label>Session timeout (minutes)</label><input id="s_timeout" type="number" value="${esc(s.sessionTimeoutMinutes || 480)}"></div></div>
    <div class="field"><label>Default autosave interval (seconds)</label><input id="s_auto" type="number" value="${esc(s.defaultAutosaveSeconds || 30)}"></div>
    <label style="display:flex;gap:8px;align-items:center"><input id="s_maint" type="checkbox" style="width:auto" ${s.maintenanceMode ? 'checked' : ''}> Maintenance mode</label>
    <div class="toolbar" style="margin-top:16px"><button class="btn btn-primary" id="s_save">Save settings</button></div>`);
  $('#s_save').onclick = async () => {
    try {
      await api('/portal/api/admin/settings', { method: 'POST', body: {
        productName: $('#s_name').value, sessionTimeoutMinutes: Number($('#s_timeout').value),
        defaultAutosaveSeconds: Number($('#s_auto').value), maintenanceMode: $('#s_maint').checked,
      } });
      toast('Settings saved');
    } catch (err) { toast(err.message, true); }
  };
}

