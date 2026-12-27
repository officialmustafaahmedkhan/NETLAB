"""FastAPI router for the NETLAB institutional portal."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import (APIRouter, Body, Depends, HTTPException, Query, Request,
                     Response, WebSocket, WebSocketDisconnect)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.exam import api as exam_api
from app.exam.evidence import verify_submission as verify_evidence
from shared import config

from . import alerts, events, exams, grading, security
from .store import repo, utc_now

router = APIRouter(prefix="/portal", tags=["NETLAB portal"])


# ----------------------------------------------------------------- request models
class LoginIn(BaseModel):
    username: str
    password: str


class PasswordChangeIn(BaseModel):
    currentPassword: str
    newPassword: str


class ResetRequestIn(BaseModel):
    username: str = ""
    email: str = ""


class ResetConfirmIn(BaseModel):
    token: str
    newPassword: str


class UserIn(BaseModel):
    username: str = ""
    displayName: str = ""
    email: str = ""
    role: str
    password: str = ""
    departments: list[str] = Field(default_factory=list)
    courses: list[str] = Field(default_factory=list)
    batch: str = ""
    permissions: list[str] = Field(default_factory=list)


class UserUpdateIn(BaseModel):
    displayName: str | None = None
    email: str | None = None
    status: str | None = None
    departments: list[str] | None = None
    courses: list[str] | None = None
    batch: str | None = None
    permissions: list[str] | None = None


class BulkStudentIn(BaseModel):
    students: list[dict[str, Any]]


class NamedRecordIn(BaseModel):
    name: str
    code: str = ""
    description: str = ""
    departmentId: str = ""
    active: bool = True


class ExamIn(BaseModel):
    examId: str
    title: str = ""
    courseId: str = ""
    subject: str = ""
    description: str = ""
    totalMarks: int = 0
    examDate: str = ""
    startTime: str = ""
    endTime: str = ""
    startsAt: str = ""
    endsAt: str = ""
    durationMinutes: int = 60
    instructions: str = ""
    status: str = "draft"
    departmentId: str = ""
    assignment: dict[str, Any] = Field(default_factory=dict)
    questions: list[dict[str, Any]] = Field(default_factory=list)
    simulator: dict[str, Any] = Field(default_factory=dict)
    security: dict[str, Any] = Field(default_factory=dict)
    allowUpdate: bool = False


class EventIn(BaseModel):
    examId: str
    eventType: str
    questionId: str = ""
    deviceId: str = ""
    eventId: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)


class AlertReviewIn(BaseModel):
    action: str
    note: str = ""


class EvaluationIn(BaseModel):
    marksAwarded: float = 0
    comments: str = ""
    rubricScores: dict[str, float] = Field(default_factory=dict)
    published: bool = False


# ----------------------------------------------------------------------- helpers
def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in user.items() if k not in ("passwordHash",)}


def _exam_or_404(exam_id: str) -> dict[str, Any]:
    exam = repo.get("exam", exam_id)
    if not exam:
        raise HTTPException(404, "examination not found")
    return exam


def _faculty_exam(exam_id: str, user: dict[str, Any]) -> dict[str, Any]:
    exam = _exam_or_404(exam_id)
    security.assert_faculty_scope(user, exam)
    return exam


def _student_session(exam_id: str, user: dict[str, Any]) -> dict[str, Any]:
    session = exams.get_session(exam_id, str(user["userId"]))
    if not session:
        raise HTTPException(404, "examination session not started")
    security.assert_student_scope(user, str(user["userId"]))
    return session


def _count_by(rows: list[dict[str, Any]], field: str) -> dict[str, int]:
    return dict(Counter(str(r.get(field, "unknown")) for r in rows))


def _page(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    return rows[:max(1, min(limit, 1000))]


# ----------------------------------------------------------------------- pages
@router.get("/login")
def login_page():
    return FileResponse(config.PORTAL_STATIC_DIR / "login.html")


@router.get("/admin")
def admin_page(user=Depends(security.require_admin)):
    return FileResponse(config.PORTAL_STATIC_DIR / "admin.html")


@router.get("/faculty")
def faculty_page(user=Depends(security.require_faculty)):
    return FileResponse(config.PORTAL_STATIC_DIR / "faculty.html")


@router.get("/student")
def student_page(user=Depends(security.require_student)):
    return FileResponse(config.PORTAL_STATIC_DIR / "student.html")


@router.get("/command-center")
def command_center_page(user=Depends(security.require_faculty)):
    return FileResponse(config.PORTAL_STATIC_DIR / "command-center.html")


# ------------------------------------------------------------------ auth routes
@router.post("/api/auth/login")
def login(body: LoginIn, request: Request, response: Response):
    user = repo.find_user_by_username(body.username)
    failed = 0
    if user and user.get("status") != "active":
        raise HTTPException(403, "account is inactive")
    if user and user.get("lockedUntil"):
        try:
            remaining = datetime.fromisoformat(user["lockedUntil"]) - datetime.now(timezone.utc)
            if remaining.total_seconds() > 0:
                minutes = max(1, int(remaining.total_seconds() // 60) + 1)
                raise HTTPException(
                    423,
                    f"account temporarily locked after 5 failed attempts; try again in {minutes} minute(s) "
                    "or ask your administrator to reset your password",
                )
            user["lockedUntil"] = None
            user["failedLogins"] = 0
            repo.save_user(user)
        except ValueError:
            pass
    if not user or not security.verify_password(body.password, user.get("passwordHash", "")):
        if user:
            user["failedLogins"] = int(user.get("failedLogins", 0)) + 1
            if user["failedLogins"] >= 5:
                user["lockedUntil"] = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(timespec="seconds")
            repo.save_user(user)
        repo.audit("", "anonymous", "LOGIN_FAILED", body.username, ip=security.client_ip(request))
        raise HTTPException(401, "invalid username or password")
    user["failedLogins"] = 0
    user["lockedUntil"] = None
    session = security.issue_session(user, request, response)
    repo.audit(user["userId"], user["role"], "LOGIN", user["userId"],
               {"session": session["token"][:8] + "…"}, security.client_ip(request))
    events.record_event("STUDENT_LOGIN", exam_id="portal", student_id=user["userId"],
                        payload={"role": user["role"]}, source="portal")
    return {
        "user": public_user(user),
        "role": user["role"],
        "mustChangePassword": bool(user.get("mustChangePassword")),
        "expiresAt": session["expiresAt"],
    }


@router.post("/api/auth/logout")
def logout(request: Request, response: Response, user=Depends(security.current_user)):
    security.revoke_session(request, response)
    repo.audit(user["userId"], user["role"], "LOGOUT", user["userId"], ip=security.client_ip(request))
    return {"ok": True}


@router.get("/api/auth/me")
def me(user=Depends(security.current_user)):
    return {"user": public_user(user)}


@router.post("/api/auth/password")
def change_password(body: PasswordChangeIn, user=Depends(security.current_user)):
    if not security.verify_password(body.currentPassword, user.get("passwordHash", "")):
        raise HTTPException(400, "current password is incorrect")
    if len(body.newPassword) < 10:
        raise HTTPException(400, "new password must be at least 10 characters")
    user["passwordHash"] = security.hash_password(body.newPassword)
    user["mustChangePassword"] = False
    user["updatedAt"] = utc_now()
    repo.save_user(user)
    repo.audit(user["userId"], user["role"], "PASSWORD_CHANGED", user["userId"])
    return {"ok": True}


@router.post("/api/auth/password-reset/request")
def reset_request(body: ResetRequestIn):
    user = (repo.find_user_by_username(body.username) if body.username else None) \
        or (repo.find_user_by_email(body.email) if body.email else None)
    if not user:
        return {"accepted": True}  # do not disclose account existence
    token = secrets.token_urlsafe(32)
    repo.put("reset-token", token, {
        "token": token, "userId": user["userId"], "expiresAt":
        (datetime.now(timezone.utc) + timedelta(seconds=config.PORTAL_RESET_TTL_SECONDS)).isoformat(timespec="seconds"),
        "used": False,
    })
    repo.audit(user["userId"], user["role"], "PASSWORD_RESET_REQUESTED", user["userId"])
    out = {"accepted": True}
    if config.PORTAL_ALLOW_DEV_RESET_TOKEN:
        out["devResetToken"] = token  # clearly labelled local/dev convenience only
    return out


@router.post("/api/auth/password-reset/confirm")
def reset_confirm(body: ResetConfirmIn):
    record = repo.get("reset-token", body.token)
    if not record or record.get("used"):
        raise HTTPException(400, "invalid reset token")
    try:
        if datetime.fromisoformat(record["expiresAt"]) <= datetime.now(timezone.utc):
            raise HTTPException(400, "reset token expired")
    except ValueError:
        raise HTTPException(400, "invalid reset token")
    if len(body.newPassword) < 10:
        raise HTTPException(400, "new password must be at least 10 characters")
    user = repo.get("user", str(record["userId"]))
    if not user:
        raise HTTPException(400, "invalid reset token")
    user["passwordHash"] = security.hash_password(body.newPassword)
    user["mustChangePassword"] = False
    user["updatedAt"] = utc_now()
    repo.save_user(user)
    record["used"] = True
    repo.put("reset-token", body.token, record)
    repo.audit(user["userId"], user["role"], "PASSWORD_RESET_COMPLETED", user["userId"])
    return {"ok": True}


@router.get("/api/auth/sessions")
def auth_sessions(user=Depends(security.current_user)):
    rows = repo.list_auth_sessions(str(user["userId"]))
    return {"sessions": [{k: v for k, v in s.items() if k != "token"} for s in rows]}


# ------------------------------------------------------------------ admin APIs
@router.post("/api/admin/users/faculty")
def create_faculty(body: UserIn, actor=Depends(security.require_admin)):
    return _create_user(body, "FACULTY", actor)


@router.post("/api/admin/users/students")
def create_student(body: UserIn, actor=Depends(security.require_admin)):
    return _create_user(body, "STUDENT", actor)


@router.post("/api/admin/users/admins")
def create_admin(body: UserIn, actor=Depends(security.require_admin)):
    return _create_user(body, "ADMIN", actor)


def _create_user(body: UserIn, role: str, actor: dict[str, Any]) -> dict[str, Any]:
    username = body.username.strip() or f"{role.lower()}{secrets.token_hex(2)}"
    if repo.find_user_by_username(username):
        raise HTTPException(409, "username already exists")
    prefix = {"ADMIN": "ADM-", "FACULTY": "FAC-", "STUDENT": "STU-"}[role]
    user_id = repo.new_id(prefix)
    temp_password = body.password or secrets.token_urlsafe(10)
    user = {
        "userId": user_id,
        "username": username,
        "displayName": body.displayName or username,
        "email": body.email,
        "role": role,
        "status": "active",
        "passwordHash": security.hash_password(temp_password),
        "mustChangePassword": not bool(body.password),
        "departments": body.departments,
        "courses": body.courses,
        "batch": body.batch,
        "permissions": body.permissions or (["*"] if role == "ADMIN" else []),
        "createdAt": utc_now(),
        "updatedAt": utc_now(),
        "lastLoginAt": None,
        "failedLogins": 0,
        "lockedUntil": None,
    }
    repo.save_user(user)
    repo.audit(actor["userId"], actor["role"], "USER_CREATED", user_id,
               {"role": role, "username": username})
    return {"user": public_user(user), "temporaryPassword": temp_password}


@router.get("/api/admin/users")
def list_users(role: str = "", actor=Depends(security.require_admin)):
    return {"users": [public_user(u) for u in repo.list_users(role or None)]}


# Static path must be registered before "/{user_id}", which otherwise matches it.
@router.post("/api/admin/users/bulk-import")
def bulk_import(body: BulkStudentIn, actor=Depends(security.require_admin)):
    created = []
    errors = []
    for index, row in enumerate(body.students[:1000]):
        payload = UserIn(role="STUDENT", **{
            k: v for k, v in row.items() if k in UserIn.model_fields and k != "role"
        })
        try:
            created.append(_create_user(payload, "STUDENT", actor))
        except HTTPException as exc:
            errors.append({"row": index + 1, "username": payload.username, "detail": exc.detail})
    return {"created": created, "errors": errors}


@router.post("/api/admin/users/{user_id}")
def update_user(user_id: str, body: UserUpdateIn, actor=Depends(security.require_admin)):
    user = repo.get("user", user_id)
    if not user:
        raise HTTPException(404, "user not found")
    for key, value in body.model_dump(exclude_none=True).items():
        user[key] = value
    user["updatedAt"] = utc_now()
    repo.save_user(user)
    repo.audit(actor["userId"], actor["role"], "USER_UPDATED", user_id, body.model_dump(exclude_none=True))
    return {"user": public_user(user)}


@router.post("/api/admin/users/{user_id}/password-reset")
def admin_reset_password(user_id: str, actor=Depends(security.require_admin)):
    user = repo.get("user", user_id)
    if not user:
        raise HTTPException(404, "user not found")
    temporary = secrets.token_urlsafe(10)
    user["passwordHash"] = security.hash_password(temporary)
    user["mustChangePassword"] = True
    user["failedLogins"] = 0
    user["lockedUntil"] = None
    repo.save_user(user)
    repo.audit(actor["userId"], actor["role"], "PASSWORD_RESET_BY_ADMIN", user_id)
    return {"temporaryPassword": temporary}


@router.post("/api/admin/departments")
def create_department(body: NamedRecordIn, actor=Depends(security.require_admin)):
    record = {"departmentId": repo.new_id("dep_"), **body.model_dump(), "active": body.active,
              "createdAt": utc_now()}
    repo.put("department", record["departmentId"], record)
    repo.audit(actor["userId"], actor["role"], "DEPARTMENT_CREATED", record["departmentId"])
    return record


@router.get("/api/admin/departments")
def list_departments(actor=Depends(security.require_admin)):
    return {"departments": repo.all("department")}


@router.post("/api/admin/courses")
def create_course(body: NamedRecordIn, actor=Depends(security.require_admin)):
    record = {"courseId": repo.new_id("crs_"), **body.model_dump(), "active": body.active,
              "createdAt": utc_now()}
    repo.put("course", record["courseId"], record)
    repo.audit(actor["userId"], actor["role"], "COURSE_CREATED", record["courseId"])
    return record


@router.get("/api/admin/courses")
def list_courses(actor=Depends(security.require_admin)):
    return {"courses": repo.all("course")}


@router.get("/api/admin/summary")
def admin_summary(actor=Depends(security.require_admin)):
    users = repo.list_users()
    exams = repo.all("exam")
    sessions = repo.all("exam-session")
    evals = repo.all("evaluation")
    audit = _page(sorted(repo.all("audit"), key=lambda a: a.get("timestamp", ""), reverse=True), 20)
    return {
        "kpis": {
            "totalStudents": len([u for u in users if u.get("role") == "STUDENT"]),
            "registeredFaculty": len([u for u in users if u.get("role") == "FACULTY"]),
            "activeDepartments": len([d for d in repo.all("department") if d.get("active")]),
            "activeCourses": len([c for c in repo.all("course") if c.get("active")]),
            "totalExaminations": len(exams),
            "activeExaminations": len([e for e in exams if e.get("status") == "active"]),
            "completedExaminations": len([e for e in exams if e.get("status") == "completed"]),
            "pendingEvaluations": len([s for s in sessions if s.get("status") == "submitted"]) - len(evals),
        },
        "analytics": {
            "examStatus": _count_by(exams, "status"),
            "sessionStatus": _count_by(sessions, "status"),
            "passFail": {
                "pass": len([e for e in evals if e.get("published") and e.get("marksAwarded", 0) >= 0.5 * e.get("maximumMarks", 1)]),
                "fail": len([e for e in evals if e.get("published") and e.get("marksAwarded", 0) < 0.5 * e.get("maximumMarks", 1)]),
            },
            "departmentPerformance": {
                d.get("name", d["departmentId"]): round(
                    sum(float(e.get("marksAwarded", 0)) for e in evals
                        if _exam_department(e.get("examId")) == d["departmentId"])
                    / max(1, sum(int(e.get("maximumMarks", 0)) for e in evals
                                 if _exam_department(e.get("examId")) == d["departmentId"])) * 100, 2)
                for d in repo.all("department")
            },
        },
        "recentActivity": audit,
    }


def _exam_department(exam_id: str) -> str:
    return str((repo.get("exam", exam_id) or {}).get("departmentId") or "")


@router.get("/api/admin/audit")
def audit_logs(limit: int = 200, actor=Depends(security.require_admin)):
    rows = sorted(repo.all("audit"), key=lambda a: a.get("timestamp", ""), reverse=True)
    return {"audit": _page(rows, limit)}


@router.get("/api/admin/settings")
def get_settings(actor=Depends(security.require_admin)):
    return repo.get("settings", "global") or {
        "productName": config.PRODUCT_NAME,
        "sessionTimeoutMinutes": config.PORTAL_SESSION_TTL_SECONDS // 60,
        "defaultAutosaveSeconds": 30,
        "maintenanceMode": False,
    }


@router.post("/api/admin/settings")
def save_settings(body: dict[str, Any] = Body(...), actor=Depends(security.require_admin)):
    record = {"settingsId": "global", **body, "updatedAt": utc_now(), "updatedBy": actor["userId"]}
    repo.put("settings", "global", record)
    repo.audit(actor["userId"], actor["role"], "SYSTEM_SETTINGS_UPDATED", "global", body)
    return record


@router.get("/api/admin/exams")
def admin_exams(actor=Depends(security.require_admin)):
    return {"exams": [exams.public_exam(e) for e in repo.all("exam")]}


# ---------------------------------------------------------------- faculty APIs
@router.get("/api/faculty/summary")
def faculty_summary(user=Depends(security.require_faculty)):
    mine = [
        e for e in repo.all("exam")
        if user.get("role") == "ADMIN" or e.get("facultyId") == user["userId"]
    ]
    ids = {e["examId"] for e in mine}
    sessions = [s for s in repo.all("exam-session") if s.get("examId") in ids]
    submissions = []
    for eid in ids:
        submissions.extend(exam_api.repo.all_submissions(eid))
    return {
        "kpis": {
            "myStudents": len({s.get("studentId") for s in sessions}),
            "myCourses": len({e.get("courseId") for e in mine if e.get("courseId")}),
            "scheduledExaminations": len([e for e in mine if e.get("status") == "scheduled"]),
            "activeExaminations": len([e for e in mine if e.get("status") == "active"]),
            "pendingSubmissions": len(sessions),
            "pendingEvaluations": len([s for s in sessions if s.get("status") == "submitted"])
                                  - len(repo.all("evaluation")),
        },
        "upcoming": [exams.public_exam(e) for e in mine if e.get("status") in {"scheduled", "published"}][:10],
        "running": [exams.public_exam(e) for e in mine if e.get("status") == "active"],
        "recentSubmissions": submissions[:10],
    }


@router.get("/api/faculty/courses")
def faculty_courses(user=Depends(security.require_faculty)):
    assigned = {str(c) for c in (user.get("courses") or [])}
    rows = repo.all("course")
    if assigned:
        rows = [c for c in rows if str(c.get("courseId")) in assigned]
    return {"courses": rows}


@router.get("/api/faculty/students")
def faculty_students(user=Depends(security.require_faculty)):
    assigned = {str(c) for c in (user.get("courses") or [])}
    rows = [u for u in repo.list_users("STUDENT")
            if not assigned or assigned & {str(c) for c in (u.get("courses") or [])}]
    return {"students": [public_user(u) for u in rows]}


@router.get("/api/faculty/exams")
def faculty_exams(user=Depends(security.require_faculty)):
    rows = repo.all("exam")
    if user.get("role") != "ADMIN":
        rows = [e for e in rows if e.get("facultyId") == user["userId"]
                or str(e.get("courseId")) in [str(c) for c in user.get("courses", [])]]
    return {"exams": [exams.public_exam(e) for e in rows]}


@router.post("/api/faculty/exams")
def create_exam(body: ExamIn, user=Depends(security.require_faculty)):
    try:
        return exams.create_exam(body.model_dump(), user)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/faculty/exams/{exam_id}")
def get_exam(exam_id: str, user=Depends(security.require_faculty)):
    return exams.public_exam(_faculty_exam(exam_id, user))


@router.post("/api/faculty/exams/{exam_id}/publish")
def publish_exam(exam_id: str, status: str = "published", user=Depends(security.require_faculty)):
    _faculty_exam(exam_id, user)
    try:
        return exams.publish(exam_id, user, status)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/faculty/exams/{exam_id}/sessions")
def exam_sessions(exam_id: str, user=Depends(security.require_faculty)):
    _faculty_exam(exam_id, user)
    rows = exams.sessions(exam_id)
    out = []
    for session in rows:
        out.append({
            **{k: v for k, v in session.items() if k != "legacyToken"},
            "legacyTokenPresent": bool(session.get("legacyToken")),
            "alertCount": len(alerts.list_alerts(exam_id, session["studentId"])),
        })
    return {"sessions": out}


@router.get("/api/faculty/exams/{exam_id}/events")
def exam_events(exam_id: str, since: int = 0, student_id: str = "",
                user=Depends(security.require_faculty)):
    _faculty_exam(exam_id, user)
    return {
        "events": events.list_events(exam_id, since=since, student_id=student_id, limit=1000),
        "latest": events.summary(exam_id, student_id)["lastSequence"],
    }


@router.get("/api/faculty/exams/{exam_id}/alerts")
def exam_alerts(exam_id: str, student_id: str = "", status: str = "",
                user=Depends(security.require_faculty)):
    _faculty_exam(exam_id, user)
    return {"alerts": alerts.list_alerts(exam_id, student_id, status)}


@router.post("/api/faculty/alerts/{alert_id}/review")
def review_alert(alert_id: str, body: AlertReviewIn, user=Depends(security.require_faculty)):
    alert = repo.get("alert", alert_id)
    if not alert:
        raise HTTPException(404, "alert not found")
    _faculty_exam(str(alert.get("examId")), user)
    try:
        return alerts.review(alert_id, body.action, user, body.note)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/faculty/exams/{exam_id}/student/{student_id}/monitor")
def monitor_student(exam_id: str, student_id: str, user=Depends(security.require_faculty)):
    exam = _faculty_exam(exam_id, user)
    session = exams.get_session(exam_id, student_id)
    if not session:
        raise HTTPException(404, "student session not found")
    token = session.get("legacyToken")
    legacy_session = exam_api.repo.get_session(token) if token else None
    topology = {}
    draft = {}
    if legacy_session:
        try:
            from app.main import store as workspace_store

            topology = workspace_store.get(legacy_session["workspaceId"]).topology()
        except Exception:
            topology = {}
        question_id = exams.exam_question_id(exam, session.get("currentQuestionIndex", 0))
        if question_id:
            draft = exam_api.repo.get_draft(legacy_session, question_id)
    submissions = []
    for q in exam.get("questions") or []:
        submissions.extend(exam_api.repo.submissions(exam_id, student_id, q["questionId"]))
    return {
        "student": {"studentId": student_id, "studentName": session.get("studentName", student_id)},
        "session": {k: v for k, v in session.items() if k != "legacyToken"},
        "topology": topology,
        "commandHistories": draft.get("commandHistories") or {},
        "snapshots": draft.get("snapshots") or [],
        "submissions": submissions,
        "progress": {
            "currentQuestionIndex": session.get("currentQuestionIndex", 0),
            "submittedQuestions": session.get("submittedQuestions", []),
            "totalQuestions": len(exam.get("questions") or []),
        },
        "events": events.list_events(exam_id, student_id=student_id, limit=1000),
        "alerts": alerts.list_alerts(exam_id, student_id),
    }


@router.get("/api/faculty/exams/{exam_id}/submissions")
def faculty_submissions(exam_id: str, user=Depends(security.require_faculty)):
    exam = _faculty_exam(exam_id, user)
    pending = exams.close_expired_sessions(exam)
    rows = exam_api.repo.all_submissions(exam_id)
    return {
        "submissions": [{k: v for k, v in r.items()
                         if k not in ("pdfBase64", "snapshots", "commandHistories")}
                        for r in rows],
        "pendingFinalization": pending,
        "facultyKey": exam.get("legacyFacultyKey", "") if user.get("role") == "ADMIN" else None,
    }


@router.get("/api/faculty/exams/{exam_id}/evidence/{student_id}/{question_id}/{kind}")
def evidence_proxy(exam_id: str, student_id: str, question_id: str, kind: str,
                   user=Depends(security.require_faculty)):
    _faculty_exam(exam_id, user)
    record = exam_api.repo.find_submission(exam_id, student_id, question_id)
    if not record:
        raise HTTPException(404, "submission not found")
    if kind == "detail":
        return {k: v for k, v in record.items() if k != "pdfBase64"}
    if kind == "commands":
        return {"commandHistories": record.get("commandHistories") or {}}
    if kind == "verify":
        return verify_evidence(record)
    if kind == "pdf":
        from app.exam.store import unb64

        return Response(unb64(record.get("pdfBase64")), media_type="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="{student_id}_{question_id}.pdf"'})
    if kind == "screenshot":
        from app.exam.render import decode_png_base64

        snap = (record.get("snapshots") or [{}])[-1]
        return Response(decode_png_base64(snap.get("pngBase64")) or b"", media_type="image/png")
    if kind == "topology":
        snap = (record.get("snapshots") or [{}])[-1]
        return Response(json.dumps(snap.get("project") or {}, indent=2),
                        media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{student_id}_{question_id}.netlab.json"'})
    raise HTTPException(400, "unknown evidence kind")


@router.get("/api/faculty/exams/{exam_id}/package")
def faculty_package_proxy(exam_id: str, student_id: str = "",
                          user=Depends(security.require_faculty)):
    exam = _faculty_exam(exam_id, user)
    sid = student_id or next(iter(exam_api.repo.submission_index(exam_id) or {}), "")
    if not sid:
        raise HTTPException(404, "no submissions to package")
    session = {
        "examId": exam_id, "studentId": sid,
        "studentName": next((s.get("name") for s in exams.roster(exam)
                             if s.get("studentId") == sid), sid),
        "courseId": exam.get("courseId", ""),
        "questionIds": [q.get("questionId") for q in exam.get("questions", [])],
    }
    from app.exam.evidence import build_package

    zipped, _, _ = build_package(exam_api.repo, exam, session)
    return Response(zipped, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="netlab_{exam_id}_{sid}.zip"'})


@router.get("/api/faculty/exams/{exam_id}/evaluations")
def list_evaluations(exam_id: str, user=Depends(security.require_faculty)):
    _faculty_exam(exam_id, user)
    return {"evaluations": [e for e in repo.all("evaluation") if e.get("examId") == exam_id]}


@router.post("/api/faculty/exams/{exam_id}/student/{student_id}/questions/{question_id}/evaluate")
def evaluate(exam_id: str, student_id: str, question_id: str, body: EvaluationIn,
             runAutomated: bool = False, user=Depends(security.require_faculty)):
    exam = _faculty_exam(exam_id, user)
    question = next((q for q in exam.get("questions", []) if q.get("questionId") == question_id), None)
    if not question:
        raise HTTPException(404, "question not found")
    automated = {}
    if runAutomated:
        session = exams.get_session(exam_id, student_id) or {}
        automated = grading.automated_checks(exam, session, question)
    record = grading.save_evaluation(exam_id, student_id, question_id, body.model_dump(), user,
                                     int(question.get("marks") or 0), automated)
    repo.audit(user["userId"], user["role"], "EVALUATION_SAVED",
               repo.composite(exam_id, student_id, question_id),
               {"marks": record["marksAwarded"], "published": record["published"]})
    return record


@router.post("/api/faculty/exams/{exam_id}/student/{student_id}/publish-results")
def publish_results(exam_id: str, student_id: str, user=Depends(security.require_faculty)):
    _faculty_exam(exam_id, user)
    rows = [e for e in repo.all("evaluation")
            if e.get("examId") == exam_id and e.get("studentId") == student_id]
    if not rows:
        raise HTTPException(404, "no evaluations to publish")
    for row in rows:
        row["published"] = True
        repo.put("evaluation", repo.composite(exam_id, student_id, row["questionId"]), row)
    repo.audit(user["userId"], user["role"], "RESULTS_PUBLISHED", repo.composite(exam_id, student_id))
    return grading.summary(exam_id, student_id)


@router.get("/api/faculty/exams/{exam_id}/analytics")
def faculty_analytics(exam_id: str, user=Depends(security.require_faculty)):
    exam = _faculty_exam(exam_id, user)
    sessions = exams.sessions(exam_id)
    evaluations = [e for e in repo.all("evaluation") if e.get("examId") == exam_id]
    submissions = exam_api.repo.all_submissions(exam_id)
    alert_rows = alerts.list_alerts(exam_id)
    return {
        "questions": len(exam.get("questions") or []),
        "registeredStudents": len(exams.roster(exam)),
        "activeSessions": len([s for s in sessions if s.get("status") == "active"]),
        "submittedStudents": len({r.get("studentId") for r in submissions}),
        "gradedQuestions": len(evaluations),
        "averageScore": round(
            sum(float(e.get("marksAwarded", 0)) for e in evaluations)
            / max(1, sum(int(e.get("maximumMarks", 0)) for e in evaluations)) * 100, 2
        ),
        "alertsBySeverity": _count_by(alert_rows, "severity"),
    }


# ---------------------------------------------------------------- student APIs
def _my_sessions(user: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The student's own sessions, updated with what the simulator recorded."""
    return [exams.refresh_session(by_id[s["examId"]], s) if s.get("examId") in by_id else s
            for s in repo.all("exam-session") if s.get("studentId") == user["userId"]]


def _exam_cards(user: dict[str, Any], all_exams: list[dict[str, Any]],
                sessions: list[dict[str, Any]], results: dict[str, Any]) -> list[dict[str, Any]]:
    """Assigned exams with course, attempt status and the allowed actions."""
    courses = {str(c.get("courseId")): c for c in repo.all("course")}
    mine = {s["examId"]: s for s in sessions}
    cards = []
    for e in all_exams:
        if e.get("status") not in {"published", "active", "completed"} \
                or not exams.is_assigned(e, user):
            continue
        course = courses.get(str(e.get("courseId"))) or {}
        cards.append({**exams.student_exam(e),
                      "courseName": course.get("name", ""), "courseCode": course.get("code", ""),
                      **exams.attempt_state(e, mine.get(e["examId"]), e["examId"] in results)})
    return cards


@router.get("/api/student/summary")
def student_summary(user=Depends(security.require_student)):
    enrolled = [c for course_id in (user.get("courses") or [])
                if (c := repo.get("course", str(course_id)))]
    all_exams = repo.all("exam")
    sessions = _my_sessions(user, {e["examId"]: e for e in all_exams})
    results = grading.published_results(str(user["userId"]))
    exams_rows = _exam_cards(user, all_exams, sessions, results)
    awarded = sum(r["marksAwarded"] for r in results.values())
    maximum = sum(r["maximumMarks"] for r in results.values())
    return {
        "kpis": {
            "enrolledCourses": len(user.get("courses") or []),
            "upcomingExaminations": len([e for e in exams_rows if e["attemptStatus"] in {"upcoming", "available"}]),
            "completedExaminations": len([e for e in exams_rows if e["attemptStatus"] in
                                          {"submitted", "results_published"}]),
            "averagePerformance": round(100 * awarded / maximum, 2) if maximum else 0,
            "pendingSubmissions": len([s for s in sessions if s.get("status") == "active"]),
        },
        "courses": enrolled,
        "exams": exams_rows,
        "serverTime": utc_now(),
    }


@router.get("/api/student/exams")
def student_exams(user=Depends(security.require_student)):
    all_exams = repo.all("exam")
    sessions = _my_sessions(user, {e["examId"]: e for e in all_exams})
    results = grading.published_results(str(user["userId"]))
    return {"exams": _exam_cards(user, all_exams, sessions, results), "serverTime": utc_now()}


@router.post("/api/student/exams/{exam_id}/start")
def start_exam(exam_id: str, request: Request, user=Depends(security.require_student)):
    exam = _exam_or_404(exam_id)
    if exam.get("status") not in {"published", "active"}:
        raise HTTPException(403, "examination is not open")
    try:
        session = exams.start_session(exam, user, security.client_ip(request))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    return {
        "session": {k: v for k, v in session.items() if k != "legacyToken"},
        "exam": exams.student_exam(exam, with_questions=True),
        "serverTime": utc_now(),
        # Delivered only to the authenticated student. The dashboard hands it to
        # the simulator in the same browser tab, never through a URL.
        "simulator": {
            "token": session["legacyToken"],
            "workspaceId": session["workspaceId"],
        },
    }


@router.get("/api/student/exams/{exam_id}/session")
def student_session(exam_id: str, user=Depends(security.require_student)):
    session = _student_session(exam_id, user)
    return {k: v for k, v in session.items() if k != "legacyToken"}


@router.post("/api/student/exams/{exam_id}/events")
def student_event(exam_id: str, body: EventIn, user=Depends(security.require_student)):
    session = _student_session(exam_id, user)
    saved = events.record_event(
        body.eventType, exam_id=exam_id, student_id=str(user["userId"]),
        question_id=body.questionId, device_id=body.deviceId,
        payload=body.payload, event_id=body.eventId, source="browser"
    )
    exams.touch_session(session, body.questionId)
    if saved:
        submitted = list(session.get("submittedQuestions") or [])
        if body.eventType == "QUESTION_SUBMITTED":
            qid = str(body.payload.get("questionId") or body.questionId)
            if qid and qid not in submitted:
                submitted.append(qid)
        if body.eventType == "EXAM_SUBMITTED":
            session["status"] = "submitted"
        if submitted != session.get("submittedQuestions"):
            session["submittedQuestions"] = submitted
        if body.eventType in {"QUESTION_SUBMITTED", "EXAM_SUBMITTED"}:
            total = len((repo.get("exam", exam_id) or {}).get("questions") or [])
            if total and len(submitted) >= total:
                session["status"] = "submitted"
            repo.put("exam-session", repo.composite(exam_id, str(user["userId"])), session)
    return {"recorded": bool(saved), "event": saved}


@router.get("/api/student/exams/{exam_id}/results")
def student_results(exam_id: str, user=Depends(security.require_student)):
    security.assert_student_scope(user, str(user["userId"]))
    return grading.student_summary(exam_id, str(user["userId"]))


@router.get("/api/student/profile")
def student_profile(user=Depends(security.require_student)):
    courses = [repo.get("course", str(c)) for c in user.get("courses", [])]
    titles = {e["examId"]: e for e in repo.all("exam")}
    history = [{**{k: v for k, v in s.items() if k != "legacyToken"},
                "examTitle": titles.get(s.get("examId"), {}).get("title", s.get("examId"))}
               for s in _my_sessions(user, titles)]
    return {
        "user": public_user(user),
        "courses": [c for c in courses if c],
        "examinationHistory": history,
    }


# ---------------------------------------------------------------------- stream
@router.websocket("/ws/exam/{exam_id}")
async def exam_stream(websocket: WebSocket, exam_id: str):
    token = websocket.cookies.get(config.PORTAL_COOKIE_NAME)
    session = repo.get_auth_session(token) if token else None
    if not session or not session.get("active"):
        await websocket.close(code=4401)
        return
    user = repo.get("user", str(session["userId"]))
    if not user or user.get("role") not in {"FACULTY", "ADMIN"}:
        await websocket.close(code=4403)
        return
    exam = repo.get("exam", exam_id)
    if not exam or (user.get("role") != "ADMIN" and exam.get("facultyId") != user["userId"]):
        await websocket.close(code=4403)
        return
    await websocket.accept()
    since = 0
    try:
        while True:
            rows = events.list_events(exam_id, since=since, limit=200)
            for event in rows:
                await websocket.send_json({"type": "event", "data": event})
                since = max(since, int(event["sequence"]))
            last_alerts = getattr(websocket.state, "last_alerts", "")
            alerts_rows = [a for a in alerts.list_alerts(exam_id)
                           if a.get("updatedAt", "") > last_alerts]
            for alert in alerts_rows:
                await websocket.send_json({"type": "alert", "data": alert})
            websocket.state.last_alerts = utc_now()
            await asyncio.sleep(2)
    except WebSocketDisconnect:
        return
