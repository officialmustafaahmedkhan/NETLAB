"""Examination definitions, assignment and bridge to the existing evidence API."""

from __future__ import annotations

import ipaddress
import secrets
from datetime import datetime, timezone
from typing import Any

from app.exam import api as exam_api
from app.exam.store import ExamError

from . import events
from .store import repo, utc_now


def public_exam(exam: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in exam.items()
            if k not in ("legacyFacultyKey", "legacyAccessCode")}


def roster(exam: dict[str, Any]) -> list[dict[str, str]]:
    assignment = exam.get("assignment") or {}
    students: list[dict[str, str]] = []
    explicit = assignment.get("studentIds") or []
    for sid in explicit:
        user = repo.get("user", str(sid))
        students.append({"studentId": str(sid),
                         "name": (user or {}).get("displayName", str(sid))})
    course_ids = {str(c) for c in (assignment.get("courseIds") or [])}
    batches = {str(b) for b in (assignment.get("batches") or [])}
    if course_ids or batches or assignment.get("mode") == "course":
        for user in repo.list_users("STUDENT"):
            courses = {str(c) for c in (user.get("courses") or [])}
            batch = str(user.get("batch") or "")
            if (course_ids and courses & course_ids) or (batches and batch in batches) \
                    or (assignment.get("mode") == "course" and courses):
                if not any(s["studentId"] == user["userId"] for s in students):
                    students.append({"studentId": str(user["userId"]),
                                     "name": user.get("displayName", user["username"])})
    return students


def _legacy_questions(exam: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for i, q in enumerate(exam.get("questions") or [], 1):
        out.append({
            "questionId": q.get("questionId") or f"Q{i}",
            "title": q.get("title") or f"Question {i}",
            "instructions": q.get("instructions") or q.get("description") or "",
            "assignedTopology": q.get("expectedTopology") or {},
            "points": int(q.get("marks") or 0),
        })
    return out


def sync_legacy(exam: dict[str, Any]) -> dict[str, Any]:
    """Create/update the matching legacy exam used by the evidence subsystem."""
    body = {
        "examId": exam["examId"],
        "title": exam.get("title") or exam["examId"],
        "courseId": exam.get("courseId", ""),
        "accessCode": exam.get("legacyAccessCode"),
        "questions": _legacy_questions(exam),
        "students": roster(exam),
    }
    try:
        return exam_api.repo.create_exam(body, exam.get("legacyFacultyKey") or "")
    except ExamError as exc:
        if exc.status == 409:
            # Published exams with submissions are immutable: keep the legacy
            # definition exactly as it was when the first evidence was captured.
            return exam_api.repo.get_exam(exam["examId"]) or {}
        raise


def create_exam(payload: dict[str, Any], faculty: dict[str, Any]) -> dict[str, Any]:
    exam_id = str(payload.get("examId") or "").strip()
    if not exam_id:
        raise ValueError("examId is required")
    existing = repo.get("exam", exam_id)
    if existing and not payload.get("allowUpdate"):
        raise ValueError("examId already exists")
    now = utc_now()
    exam = dict(existing or {})
    exam.update({
        "examId": exam_id,
        "title": str(payload.get("title") or exam_id),
        "courseId": str(payload.get("courseId") or ""),
        "subject": str(payload.get("subject") or ""),
        "description": str(payload.get("description") or ""),
        "totalMarks": int(payload.get("totalMarks") or 0),
        "examDate": str(payload.get("examDate") or ""),
        "startTime": str(payload.get("startTime") or ""),
        "endTime": str(payload.get("endTime") or ""),
        "durationMinutes": int(payload.get("durationMinutes") or 60),
        "instructions": str(payload.get("instructions") or ""),
        "facultyId": str(faculty.get("userId") or ""),
        "facultyName": faculty.get("displayName", faculty.get("username", "")),
        "departmentId": str(payload.get("departmentId") or (faculty.get("departments") or [""])[0:1][0] or ""),
        "status": payload.get("status") or exam.get("status") or "draft",
        "version": int(exam.get("version") or 0) + 1,
        "assignment": payload.get("assignment") or exam.get("assignment") or {},
        "questions": payload.get("questions") or exam.get("questions") or [],
        "simulator": payload.get("simulator") or exam.get("simulator") or {},
        "security": payload.get("security") or exam.get("security") or {},
        "updatedAt": now,
    })
    if not exam.get("createdAt"):
        exam["createdAt"] = now
    if not exam.get("legacyFacultyKey"):
        exam["legacyFacultyKey"] = secrets.token_urlsafe(24)
    if not exam.get("legacyAccessCode"):
        exam["legacyAccessCode"] = secrets.token_urlsafe(9)
    if exam.get("status") == "published" and not exam.get("publishedAt"):
        exam["publishedAt"] = now
    repo.put("exam", exam_id, exam)
    if exam["status"] in {"scheduled", "published", "active", "completed"}:
        sync_legacy(exam)
    repo.audit(faculty.get("userId", ""), faculty.get("role", ""),
               "EXAM_CREATED" if not existing else "EXAM_UPDATED", exam_id,
               {"version": exam["version"], "status": exam["status"]})
    if exam["status"] == "published":
        events.record_event("EXAM_PUBLISHED", exam_id=exam_id, student_id="",
                            payload={"version": exam["version"]}, source="faculty")
    return public_exam(exam)


def publish(exam_id: str, faculty: dict[str, Any], status: str = "published") -> dict[str, Any]:
    exam = repo.get("exam", exam_id)
    if not exam:
        raise ValueError("examination not found")
    exam["status"] = status
    exam["version"] = int(exam.get("version") or 0) + 1
    exam["updatedAt"] = utc_now()
    if status == "published":
        exam["publishedAt"] = utc_now()
    repo.put("exam", exam_id, exam)
    sync_legacy(exam)
    repo.audit(faculty.get("userId", ""), faculty.get("role", ""),
               "EXAM_PUBLISHED", exam_id, {"version": exam["version"], "status": status})
    if status == "published":
        events.record_event("EXAM_PUBLISHED", exam_id=exam_id, student_id="",
                            payload={"version": exam["version"]}, source="faculty")
    return public_exam(exam)


def _ip_allowed(exam: dict[str, Any], ip: str) -> bool:
    security = exam.get("security") or {}
    allowed = list(security.get("allowedIps") or []) + list(security.get("allowedCidrs") or [])
    if not allowed:
        return True
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in allowed:
        try:
            if "/" in entry:
                if address in ipaddress.ip_network(entry, strict=False):
                    return True
            elif address == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def start_session(exam: dict[str, Any], user: dict[str, Any], ip: str = "") -> dict[str, Any]:
    student_id = str(user["userId"])
    if not _ip_allowed(exam, ip):
        repo.audit(student_id, "STUDENT", "IP_ACCESS_REJECTED", exam["examId"], {"ip": ip}, ip)
        raise PermissionError("your IP address is not authorized for this examination")
    allowed_ids = {s["studentId"] for s in roster(exam)}
    if allowed_ids and student_id not in allowed_ids:
        raise PermissionError("you are not assigned to this examination")
    session_id = repo.composite(exam["examId"], student_id)
    existing = repo.get("exam-session", session_id)
    security = exam.get("security") or {}
    max_attempts = max(1, int(security.get("maxAttempts") or 1))
    if existing:
        if existing.get("status") in {"submitted", "expired"}:
            if int(existing.get("attempt", 1)) >= max_attempts:
                raise PermissionError("maximum attempts reached")
            existing["attempt"] = int(existing.get("attempt", 1)) + 1
            existing["status"] = "active"
            existing["submittedQuestions"] = []
            existing["currentQuestionIndex"] = 0
        elif security.get("oneActiveSession", True) and existing.get("legacyToken"):
            # Reconnect: reuse the same server-issued token and workspace.
            events.record_event("SESSION_RECONNECTED", exam_id=exam["examId"],
                                student_id=student_id, payload={"ip": ip})
            return existing

    legacy = exam_api.repo.get_exam(exam["examId"]) or sync_legacy(exam)
    legacy_session = exam_api.repo.create_session(
        legacy, student_id, user.get("displayName", user.get("username", "")),
        exam.get("legacyAccessCode", ""), f"portal-{student_id}"
    )
    session = {
        "examId": exam["examId"],
        "studentId": student_id,
        "studentName": legacy_session["studentName"],
        "userId": user["userId"],
        "status": "active",
        "currentQuestionIndex": 0,
        "submittedQuestions": [],
        "startedAt": utc_now(),
        "lastActivityAt": utc_now(),
        "expiresAt": legacy_session["joinedAt"],  # replaced by controlled expiry below
        "attempt": int((existing or {}).get("attempt", 0)) + 1,
        "ip": ip,
        "legacyToken": legacy_session["token"],
        "workspaceId": legacy_session["workspaceId"],
    }
    from datetime import timedelta
    from shared import config
    duration = min(max(1, int(exam.get("durationMinutes") or 60)) * 60,
                   max(60, config.PORTAL_EXAM_SESSION_TTL_SECONDS))
    session["expiresAt"] = (datetime.now(timezone.utc) + timedelta(seconds=duration)).isoformat(timespec="seconds")
    repo.put("exam-session", session_id, session)
    events.record_event("STUDENT_LOGIN", exam_id=exam["examId"], student_id=student_id,
                        payload={"attempt": session["attempt"], "ip": ip})
    return session


def get_session(exam_id: str, student_id: str) -> dict[str, Any] | None:
    return repo.get("exam-session", repo.composite(exam_id, student_id))


def touch_session(session: dict[str, Any], question_id: str = "") -> None:
    session["lastActivityAt"] = utc_now()
    if question_id:
        session["currentQuestionIndex"] = next(
            (i for i, q in enumerate(exam_questions(session["examId"]))
             if q.get("questionId") == question_id),
            session.get("currentQuestionIndex", 0)
        )
    repo.put("exam-session", repo.composite(session["examId"], session["studentId"]), session)


def exam_questions(exam_id: str) -> list[dict[str, Any]]:
    exam = repo.get("exam", exam_id) or {}
    return list(exam.get("questions") or [])


def exam_question_id(exam: dict[str, Any], index: int) -> str:
    questions = exam.get("questions") or []
    return str(questions[index].get("questionId")) if 0 <= index < len(questions) else ""


def sessions(exam_id: str) -> list[dict[str, Any]]:
    return [s for s in repo.all("exam-session") if s.get("examId") == exam_id]
