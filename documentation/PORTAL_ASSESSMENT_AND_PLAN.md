# NETLAB Institutional Portal — Assessment & Implementation Plan

## 1. Repository assessment (completed)

### Existing stack
- **Backend:** Python 3.12, FastAPI, Uvicorn, Pydantic. Single app object in `app/main.py`.
- **Frontend:** Vanilla JavaScript IIFEs, HTML/CSS, SVG topology canvas. No React, TypeScript, Tailwind, Vite, Webpack, or `package.json`.
- **Persistence:** `app/storage.py` `StateStore` with file (`NETLAB_STATE_DIR`), Redis, or REST-KV modes. Values must be JSON objects; no SQL database, migrations, CAS, or TTL.
- **Simulator engine:** Pure-Python `app/engine/` (devices, links, CLI, packet forwarding, routing, capture). Must remain web-free.
- **Workspace layer:** `app/workspace.py` `Workspace` / `WorkspaceStore`; `topology()`, `export_lab()`, `apply_lab()`, `snapshot()`/`restore()`, `command_history`, `request_cache`.
- **CLI pipeline:** `POST /api/cli` in `app/main.py` → `CLISession.execute()` → `exam.evidence.record_command()`.
- **Evidence system:** `app/exam/` already captures topology PNGs, device-wise command histories, question drafts, immutable versions, PDFs, ZIP packages, and SHA-256 verification.
- **Frontend entry points:** `app/static/index.html` + `app.js`; standalone `faculty.html` + `faculty.js`.
- **Auth:** None for the application. `x-workspace`, `x-netlab-exam-token`, and `x-faculty-key` are capability headers, not user identities.
- **Tests:** `tests/` with 196+ tests. Known unrelated pre-existing failure: `tests/test_phase8.py::test_hsrp_failover_to_standby`.

### Decisions
1. **Preserve the simulator.** No engine rewrite. Portal code lives in a separate `portal/` package and new static assets under `portal/static/`.
2. **Reuse the existing stack.** No React/TypeScript/Tailwind duplication; portal uses vanilla ES modules, a shared design-system stylesheet, and FastAPI routers.
3. **Reuse evidence.** The portal delegates final evidence, PDF, and ZIP operations to `app/exam/` rather than re-implementing them.
4. **Real auth first.** Add PBKDF2 password hashing, server-side sessions, HttpOnly cookies, RBAC dependencies, audit logs, and ownership checks before exposing dashboards.
5. **Server-controlled identity.** Simulator workspaces are derived from authenticated portal sessions; client `x-workspace` is never trusted for exam ownership.
6. **No fake data.** All dashboards read persisted portal/exam records. Clearly labelled bootstrap accounts are the only seeded data.

## 2. Target structure

```text
NETLAB/
  app/                    existing simulator + exam evidence (preserved)
  portal/
    __init__.py
    models.py             typed portal records
    security.py           password hashing, sessions, RBAC dependencies
    store.py              StateStore-backed portal repository + indexes
    exams.py              exam definitions, assignment, sessions, legacy bridge
    events.py             persistent ordered event log + deduplication
    alerts.py             contextual alert engine
    grading.py            manual/automated evaluation records
    api.py                FastAPI router for all portal endpoints
    static/
      css/portal.css      NETLAB design system
      js/portal.js        shared API/session helpers
      js/icons.js         Lucide-style inline SVG icons
      js/admin.js
      js/faculty.js
      js/student.js
      js/command-center.js
      login.html
      admin.html
      faculty.html
      student.html
      command-center.html
  shared/
    __init__.py
    config.py             environment-driven portal settings
  documentation/
    PORTAL_ASSESSMENT_AND_PLAN.md
  tests/
    test_portal.py
```

`app/main.py` gets only additive changes: mount `portal.api.router`, mount `/portal-static`, and call portal event hooks from CLI/topology/session paths.

## 3. Data model (StateStore-backed)

Portal keys are namespaced `netlab:portal:*`:

- users, user-index, departments, courses, enrollments
- auth sessions, password-reset tokens, login attempts
- exam definitions, exam sessions, IP policies
- exam events (ordered, deduplicated by eventId)
- security alerts with review state
- evaluations, result publication flags
- audit logs, system settings

Existing exam evidence remains under `netlab:exam:*` and is linked by `examId`, `studentId`, and legacy session token.

## 4. Phased implementation

### Phase 1 — Foundation
- Repository assessment (this document).
- Create `portal/`, `shared/`, documentation, and router mount.
- Add typed models and repository indexes.

### Phase 2 — Branding, auth, RBAC
- NETLAB design system CSS (navy sidebar, light workspace, dark command-center theme, Inter stack, Lucide-style icons).
- Login/logout, password change/reset, session expiry, activity history.
- ADMIN / FACULTY / STUDENT guards enforced on the backend.
- Bootstrap admin account (credentials from env; safe local default requiring password change).

### Phase 3 — Admin dashboard
- KPI cards, analytics, recent activity.
- Faculty/student CRUD, departments, courses, enrollments, bulk student import.
- Exam oversight, IP access control, audit logs, system settings.

### Phase 4 — Faculty dashboard + exam wizard
- KPI cards, upcoming/running exams, recent submissions, quick actions.
- Six-step exam builder: general, assignment, questions, simulator config, security, review/publish.
- Versioned publish + audit entry; bridge to legacy `ExamRepository` for evidence.

### Phase 5 — Student dashboard + workspace
- Enrolled courses, upcoming/active/completed exams, results, profile.
- Exam cards with eligibility and server-controlled timer.
- Distraction-free workspace embedding the existing simulator; legacy exam token is delivered only to the authenticated student's iframe via `postMessage`.

### Phase 6 — Live Examination Command Center
- Topology-first dark workspace with read-only live topology, zoom/pan/fit, device selection.
- Device-tab terminal monitor showing actual command histories from the evidence store.
- Multi-student grid/list with rapid switching, status, progress, command counts, alert counts.

### Phase 7 — Individual monitoring
- Student information panel, live topology, CLI history, progress, timeline, security events with annotations.

### Phase 8 — Alert engine
- Contextual topology / CLI / session rules, severity levels, acknowledge / false-positive / escalate / notes.
- No automatic penalty or termination from a single alert.

### Phase 9 — Event integration
- Persistent event schema and ordered feed with dedupe and cursor retrieval.
- Server-side hooks for login, question open, CLI execution, snapshot, submission, and disconnects.
- WebSocket stream plus polling fallback with stale indicators.

### Phase 10 — Evidence/autosave
- Reuse `app/exam/` capture, command logging, autosave recovery, refresh recovery, and network-loss idempotency already tested by `tests/test_exam_evidence.py`.

### Phase 11 — Reports and packages
- Reuse existing question-wise PDFs, consolidated PDF, ZIP, and integrity verification.

### Phase 12 — Evaluation and results
- Rubric-backed manual grading, partial marks, comments, automated validation where supported, result publication.

### Phase 13 — Verification
- Run portal tests and full suite; verify existing simulator routes; report changed files and incomplete features.

## 5. Security notes
- Browser full-screen/tab-visibility signals are **advisory telemetry**, not absolute cheat prevention.
- HTTPS, secure cookies, rate limiting, and private evidence storage are enabled/configurable through deployment settings.
- Final submissions remain immutable and versioned; portal grading never rewrites them.
