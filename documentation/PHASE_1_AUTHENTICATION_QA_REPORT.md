# Phase 1 — Authentication & Login End-to-End QA Report

**Project:** NetSim / NETLAB Examination Portal  
**Phase:** 1 (Authentication and Login End-to-End Verification)  
**Date:** 2026-12-21  
**Scope:** Authentication, session, RBAC, bootstrap admin, forced password change, browser/API verification. No Phase 2 work performed.

## 1. Files Inspected

- `portal/api.py` — auth routes, session/password/reset endpoints, page guards, RBAC dependencies, admin/faculty/student route protection.
- `portal/security.py` — PBKDF2-HMAC-SHA256 hashing/verification, session issuance/revocation, cookie settings, `current_user`, role dependencies, bootstrap admin.
- `portal/models.py` — request/response model shapes (reviewed for auth-relevant fields).
- `portal/store.py` — user/auth-session/reset-token storage and lookup behavior (reviewed for auth/session persistence).
- `portal/static/login.html` — login form submission, `/auth/me` bootstrap check, forced-password-change modal flow.
- `portal/static/js/portal.js` — shared `api()` wrapper (401 redirect behavior), `me()`, `requireRole()`, shell/logout.
- `portal/static/js/admin.js` — admin page role guard and authenticated API usage (reviewed).
- `app/main.py` — portal router mount, static mount, bootstrap admin invocation.
- `shared/config.py` — cookie/session/bootstrap env configuration.

## 2. Issues Discovered

| ID | Severity | Issue | Status |
|---|---|---|---|
| AUTH-01 | High (confirmed) | Login form used `api()` for `POST /portal/api/auth/login`; `api()` redirects to `/portal/login` on any HTTP 401. Invalid credentials (or any 401 response) triggered a page reload/redirect before the error could be rendered, breaking login error handling and creating a reload loop symptom. | Fixed |
| AUTH-02 | High (confirmed) | Forced-password-change flow could be bypassed. A logged-in user with `mustChangePassword=true` could be auto-redirected by the login page's `/auth/me` check to a role dashboard, and backend role guards did not block `mustChangePassword` sessions from protected pages/APIs. | Fixed |
| AUTH-03 | Medium (confirmed) | Forced-password-change modal could be dismissed by clicking the backdrop (modal close handler), leaving the user authenticated but stuck on login with password unchanged. | Fixed |

## 3. Root Causes

- **AUTH-01:** `portal/static/js/portal.js` intentionally centralizes 401 handling by redirecting to `/portal/login`. The login page already avoided `api()` for `/api/auth/me` for this reason, but still used `api()` for the login POST. A 401 login response therefore hit the global redirect path.
- **AUTH-02:** Login page auto-redirect only checked "authenticated" (`/auth/me` returned 200) and role; it did not check `mustChangePassword`. Backend `require_roles()` checked only role, not `mustChangePassword`. The password-change endpoint correctly uses `current_user` (not role guard), so adding a must-change gate to role guards does not block password updates.
- **AUTH-03:** `modal()` registers backdrop-click close for all modals; the forced-password modal hid the header close button but did not suppress backdrop dismissal.

## 4. Files Modified

- `portal/static/login.html`
  - Login POST now uses direct `fetch()` (same-origin, JSON) instead of `api()`; 401/invalid-credential responses are surfaced as form errors without redirect/reload.
  - Login page auto-redirect on existing session now skips redirect when `mustChangePassword` is true.
  - Forced-password modal clears the "Authenticating…" status, prevents backdrop-click dismissal, and keeps the existing password-change API flow.
- `portal/security.py`
  - `require_roles()` now rejects authenticated sessions with `mustChangePassword=true` (`403 password change required`) before role checks. `/auth/me`, `/auth/logout`, and `/auth/password` remain available because they depend on `current_user`, not `require_roles`.

No changes were made to `app/engine/`, exam evidence (`netlab:exam:*`), portal data structures, or unrelated tests.

## 5. Fixes Implemented

- **AUTH-01 fix (minimal):** Replaced login-form `api()` call with direct `fetch()` + explicit JSON/error handling in `portal/static/login.html`.
- **AUTH-02 fix (minimal):** Added `mustChangePassword` gate in `require_roles()` (`portal/security.py`) and prevented login-page auto-redirect for must-change sessions (`portal/static/login.html`).
- **AUTH-03 fix (minimal):** Suppressed backdrop-click dismissal for the forced-password modal (`portal/static/login.html`).

## 6. Authentication Test Results

| Check | Result | Evidence |
|---|---|---|
| Backend login success returns expected payload | PASS | Isolated TestClient check: `POST /portal/api/auth/login` returned 200 with `role=ADMIN`, `mustChangePassword=true`, user payload, and session cookie set. |
| Backend invalid password rejected | PASS | Isolated TestClient check returned 401 `invalid username or password`; running-app API check also returned 401 for invalid password. |
| Backend non-existent user rejected (no disclosure difference) | PASS | Running-app API check returned 401 for non-existent username. |
| Bootstrap admin created only when user store empty | PASS (code + observed behavior) | `security.bootstrap_admin()` returns when `repo.list_users()` is non-empty; fresh isolated QA state bootstrapped admin on startup and login succeeded. Existing application data was not reset. |
| Forced password change required on first login | PASS | Browser login with bootstrap admin displayed "Set a new password" modal. |
| Password update API | PASS | Browser-driven forced change triggered `POST /portal/api/auth/password` → 200 (server log). |
| Session persistence after password change | PASS | After password change, browser navigated to `/portal/admin`; authenticated admin API calls (`/portal/api/auth/me`, `/portal/api/admin/summary`, etc.) returned 200. Subsequent login with changed password returned 200 and `/auth/me` returned 200. |
| Logout invalidates session | PASS | API: login 200, `/auth/me` 200, logout 200, `/auth/me` after logout 401. Browser: logout click navigated to `/portal/login` and `/auth/me` returned 401 (server log). |
| Session history endpoint | PASS (code review) | `/api/auth/sessions` returns session records without token field (`api.py`). Not separately browser-asserted. |
| Password reset request/confirm flow | NOT VERIFIED (browser) / PASS (existing automated coverage) | Not exercised in browser during Phase 1; existing portal tests cover auth/session/password flows and passed. |

## 7. Browser Verification Results

Browser automation was used (Playwright/Chromium via OpenCode browser tools) against a local running app.

| Check | Result | Evidence |
|---|---|---|
| `/portal/login` loads | PASS | Browser opened `http://127.0.0.1:8000/portal/login`; page rendered sign-in form. |
| `/portal/api/auth/me` unauthenticated returns 401 | PASS | Browser console/network showed 401 for `/portal/api/auth/me` on login page load (expected). |
| Login submission reaches backend | PASS | Server log shows `POST /portal/api/auth/login` 200 for valid login; 401 for invalid login attempt. |
| Forced password change modal appears | PASS | After valid bootstrap login, modal "Set a new password" appeared. |
| Password change completes and redirects to `/portal/admin` | PASS | Server log: `POST /portal/api/auth/password` 200, `GET /portal/admin` 200, `GET /portal-static/js/admin.js` 200, `GET /portal/api/auth/me` 200, `GET /portal/api/admin/summary` 200. |
| Admin dashboard loads authenticated data | PASS | Browser network showed 200 responses for `/portal/api/auth/me`, `/portal/api/admin/summary`, `/portal/api/admin/users?role=FACULTY`, `/portal/api/admin/users?role=STUDENT`, `/portal/api/admin/departments`, `/portal/api/admin/courses`, `/portal/api/admin/exams`, `/portal/api/admin/audit?limit=500`, `/portal/api/admin/settings`. |
| Logout redirects to login and invalidates session | PASS | Browser logout produced server log: `POST /portal/api/auth/logout` 200, `GET /portal/login` 200, `GET /portal/api/auth/me` 401. |
| `/portal/api/auth/login` endpoint browser-observed | PASS | Successful and failed login POSTs observed in server logs during browser interaction. |

**Browser verification note:** The running server used the exact app command requested (`python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`) but was executed with the project's venv Python and an isolated QA `NETLAB_STATE_DIR` to avoid mutating existing application data. This is documented as a controlled QA deviation.

## 8. Security Verification Results

| Check | Result | Evidence |
|---|---|---|
| Unauthenticated access rejected (pages/APIs) | PASS | API/browser HTTP checks: `/portal/admin`, `/portal/faculty`, `/portal/student`, `/portal/command-center`, `/portal/api/admin/summary`, `/portal/api/faculty/summary`, `/portal/api/student/summary`, `/portal/api/auth/me` all returned 401 unauthenticated. |
| Invalid passwords rejected | PASS | Invalid password returned 401; wrong post-change password returned 401. |
| Session cookie settings | PASS (dev) / NOTE (prod) | Login Set-Cookie observed: `HttpOnly; Max-Age=28800; Path=/; SameSite=lax`. `Secure` was not set because `NETLAB_PORTAL_SECURE_COOKIES` was off in local HTTP QA; config supports enabling Secure via env. |
| Protected pages enforce authentication | PASS | Direct unauthenticated requests returned 401. |
| Student cannot access admin-only routes | PASS | Student session received 403 for `/portal/admin`, `/portal/api/admin/summary`, `/portal/faculty`, `/portal/api/faculty/summary`. |
| Faculty cannot access admin-only operations | PASS | Faculty session received 403 for `/portal/admin`, `/portal/api/admin/summary`, `/portal/api/admin/users`. |
| Faculty cannot access student-only routes | PASS | Faculty session received 403 for `/portal/student`, `/portal/api/student/summary`. |
| Logout invalidates session | PASS | Post-logout `/auth/me` returned 401. |
| Passwords never stored in plaintext | PASS | QA-state user record contained `passwordHash` starting with `pbkdf2_sha256$`; no `password` field; stored record did not contain the plaintext passwords used during QA. |
| Forced password change cannot be bypassed via protected routes | PASS (after fix) | Backend role guards now reject `mustChangePassword` sessions; login page no longer auto-redirects must-change sessions. |
| Account lockout on repeated failed logins | PASS (observed) | During QA, repeated invalid admin login attempts produced 423 lockout response; confirms lockout control exists. (Lockout counter was cleared only in the isolated QA state to continue verification; no existing application data was modified.) |

## 9. Regression Test Results

| Command | Result |
|---|---|
| `python -m compileall -q portal shared app` | PASS (exit code 0, no output) |
| `pytest tests/test_portal.py -q` | PASS (`9 passed, 1 warning in 50.18s`) |
| `pytest tests/test_exam_evidence.py -q` | PASS (`5 passed, 1 warning in 30.13s`) |

Warnings were existing dependency deprecation warnings (`starlette.testclient` / `anyio`), not test failures.

## 10. Remaining Issues

| Issue | Status | Notes |
|---|---|---|
| Full Phase 2+ flows (faculty/student dashboards, exam wizard, command center, simulator exam flow) not re-verified in this phase | NOT VERIFIED | Outside Phase 1 scope; prior session reported partial smoke only. |
| Login page emits expected browser console 401 for `/portal/api/auth/me` when unauthenticated | PASS (expected) / cosmetic noise | Not a functional defect; could be reduced with a quieter client-side check if desired. |
| `Secure` cookie flag not enabled in local HTTP QA | NOTE | By design/config (`NETLAB_PORTAL_SECURE_COOKIES`); must be enabled for HTTPS production deployments. |
| Existing application/default-state bootstrap admin credentials were not exercised against default state | NOT VERIFIED | To avoid mutating existing application data, QA used an isolated state dir. The bootstrap/login/password-change flow was verified against a fresh isolated state using the same bootstrap configuration. |

## Overall Phase 1 Status

**PASS (with documented notes).**

Authentication/login critical path is verified: bootstrap admin login, forced password change, password update, session persistence, protected-route enforcement, RBAC rejection, logout invalidation, and browser-observed admin redirect all passed. The login submission 401-redirect defect was confirmed and fixed with a minimal targeted change.
