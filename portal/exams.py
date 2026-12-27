"""Examination definitions, assignment and bridge to the existing evidence API."""

from __future__ import annotations

import ipaddress
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from app.exam import api as exam_api
from app.exam.evidence import finalize_exam
from app.exam.store import ExamError, session_expired
from shared import config

from . import events
from .store import repo, utc_now


def public_exam(exam: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in exam.items()
            if k not in ("legacyFacultyKey", "legacyAccessCode")}


# Only these fields ever reach a student. Anything new stays private until it is
# added here on purpose (rubrics, checks and expected answers must never leak).
_STUDENT_EXAM_FIELDS = (
    "examId", "title", "courseId", "subject", "description", "totalMarks", "examDate",
    "startTime", "endTime", "startsAt", "endsAt", "durationMinutes", "instructions",
    "facultyName", "departmentId", "status", "version",
)
_STUDENT_QUESTION_FIELDS = (
    "questionId", "number", "title", "description", "instructions", "marks",
    "timeAllocationMinutes", "category", "referenceImages", "supportingDocuments",
    "requiredDevices",
)


def student_exam(exam: dict[str, Any], *, with_questions: bool = False) -> dict[str, Any]:
    """Student view of an exam; questions are included only after it is started."""
    out = {k: exam[k] for k in _STUDENT_EXAM_FIELDS if k in exam}
    questions = exam.get("questions") or []
    out["questionCount"] = len(questions)
    out["availability"] = availability(exam)
    if with_questions:
        out["questions"] = [{k: q[k] for k in _STUDENT_QUESTION_FIELDS if k in q}
                            for q in questions]
    return out


def is_assigned(exam: dict[str, Any], user: dict[str, Any]) -> bool:
    """Whether the exam is assigned to this student. No assignment means nobody."""
    assignment = exam.get("assignment") or {}
    if assignment.get("mode") == "all":
        return True
    if str(user["userId"]) in {str(s) for s in (assignment.get("studentIds") or [])}:
        return True
    batch = str(user.get("batch") or "")
    if batch and batch in {str(b) for b in (assignment.get("batches") or [])}:
        return True
    course_ids = {str(c) for c in (assignment.get("courseIds") or []) if c}
    if not course_ids and assignment.get("mode") == "course" and exam.get("courseId"):
        course_ids = {str(exam["courseId"])}
    return bool(course_ids & {str(c) for c in (user.get("courses") or [])})


def roster(exam: dict[str, Any]) -> list[dict[str, str]]:
    students: list[dict[str, str]] = []
    for sid in (exam.get("assignment") or {}).get("studentIds") or []:
        user = repo.get("user", str(sid))
        students.append({"studentId": str(sid),
                         "name": (user or {}).get("displayName", str(sid))})
    listed = {s["studentId"] for s in students}
    for user in repo.list_users("STUDENT"):
        if str(user["userId"]) not in listed and is_assigned(exam, user):
            students.append({"studentId": str(user["userId"]),
                             "name": user.get("displayName", user["username"])})
    return students


def _instant(value: Any, field: str) -> datetime | None:
    """Parse an absolute time (with UTC offset) sent by the exam builder."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field} is not a valid date and time") from None
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a time zone")
    return parsed.astimezone(timezone.utc)


def window(exam: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    """Absolute opening and closing time of the exam."""
    start = _instant(exam.get("startsAt"), "startsAt")
    end = _instant(exam.get("endsAt"), "endsAt")
    if start or end or not exam.get("examDate"):
        return start, end
    # Exams saved before absolute times were stored have no time zone. Refuse
    # only when the exam is not open in any time zone (UTC+14 to UTC-12).
    try:
        day = datetime.fromisoformat(str(exam["examDate"])[:10]).replace(tzinfo=timezone.utc)
        opens = datetime.strptime(str(exam.get("startTime") or "00:00")[:5], "%H:%M")
        closes = datetime.strptime(str(exam.get("endTime") or "23:59")[:5], "%H:%M")
    except ValueError:
        return None, None
    start = day + timedelta(hours=opens.hour, minutes=opens.minute)
    end = day + timedelta(hours=closes.hour, minutes=closes.minute)
    if end <= start:
        end += timedelta(days=1)
    return start - timedelta(hours=14), end + timedelta(hours=12)


def availability(exam: dict[str, Any]) -> str:
    start, end = window(exam)
    now = datetime.now(timezone.utc)
    if end and now >= end:
        return "closed"
    if start and now < start:
        return "upcoming"
    return "open"


def _legacy_questions(exam: dict[str, Any]) -> list[dict[str, Any]]:
    # ``expectedTopology`` is the model answer. Students receive the assigned
    # topology, so it must only come from the starting topology.
    initial = (exam.get("simulator") or {}).get("initialTopology") or {}
    out = []
    for i, q in enumerate(exam.get("questions") or [], 1):
        out.append({
            "questionId": q.get("questionId") or f"Q{i}",
            "title": q.get("title") or f"Question {i}",
            "instructions": q.get("instructions") or q.get("description") or "",
            "assignedTopology": q.get("assignedTopology") or initial,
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
    starts, ends = _instant(payload.get("startsAt"), "startsAt"), _instant(payload.get("endsAt"), "endsAt")
    if starts and ends and ends <= starts:
        raise ValueError("the exam must end after it starts")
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
        "startsAt": starts.isoformat(timespec="seconds") if starts else "",
        "endsAt": ends.isoformat(timespec="seconds") if ends else "",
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


def close_if_expired(exam: dict[str, Any], session: dict[str, Any]) -> bool:
    """Close a session whose time is over, submitting the work done in time.

    The workspace is locked from the deadline, so finalizing later still
    packages exactly what the student had when the time ran out.
    """
    if session.get("status") != "active" or not session_expired(session):
        return False
    status, finalized = "expired", False
    try:
        legacy = exam_api.repo.get_session(session.get("legacyToken"))
        if legacy.get("status") == "completed":
            status = "submitted"
            finalized = True
        elif (exam.get("security") or {}).get("autoSubmitOnExpiry", True):
            from app.main import store as workspace_store

            legacy_exam = exam_api.repo.get_exam(exam["examId"]) or {}
            finalize_exam(exam_api.repo, legacy_exam, legacy,
                          workspace_store.get(legacy["workspaceId"]), trigger="time_expired")
            finalized = True
        session["submittedQuestions"] = list(legacy.get("submittedQuestions") or [])
    except ExamError:
        # Another request finalized it first, or the evidence session is gone.
        pass
    session["status"] = status
    repo.put("exam-session", repo.composite(session["examId"], session["studentId"]), session)
    events.record_event("EXAM_SUBMITTED" if finalized else "SESSION_TERMINATED",
                        exam_id=session["examId"],
                        student_id=session["studentId"],
                        payload={"reason": "time_expired", "status": status})
    return True


def close_expired_sessions(exam: dict[str, Any], limit: int = 5) -> int:
    """Close up to ``limit`` overdue sessions; return how many are still waiting.

    Building the reports is slow, so one request never handles a whole class.
    """
    overdue = [s for s in sessions(exam["examId"])
               if s.get("status") == "active" and session_expired(s)]
    for session in overdue[:limit]:
        close_if_expired(exam, session)
    return max(0, len(overdue) - limit)


def refresh_session(exam: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
    """Bring the portal record in line with the evidence session.

    The student submits inside the simulator, so the evidence session is the
    authority on what has been handed in, even if the browser closed before it
    could tell the portal.
    """
    if session.get("status") != "active" or close_if_expired(exam, session):
        return session
    try:
        legacy = exam_api.repo.get_session(session.get("legacyToken"))
    except ExamError:
        return session
    submitted = list(legacy.get("submittedQuestions") or [])
    completed = legacy.get("status") == "completed"
    if completed or submitted != list(session.get("submittedQuestions") or []):
        session["submittedQuestions"] = submitted
        if completed:
            session["status"] = "submitted"
        repo.put("exam-session", repo.composite(session["examId"], session["studentId"]), session)
        if completed:
            events.record_event("EXAM_SUBMITTED", exam_id=session["examId"],
                                student_id=session["studentId"],
                                payload={"reason": "final_submit"})
    return session


def attempt_state(exam: dict[str, Any], session: dict[str, Any] | None,
                  results_published: bool = False) -> dict[str, Any]:
    """What the student may do with this exam now. ``start_session`` enforces it."""
    limit = max(1, int((exam.get("security") or {}).get("maxAttempts") or 1))
    used = int((session or {}).get("attempt") or (1 if session else 0))
    status = (session or {}).get("status")
    opened = availability(exam) if exam.get("status") in {"published", "active"} else "closed"
    can_resume = status == "active" and exam.get("status") in {"published", "active"}
    can_start = status != "active" and opened == "open" and used < limit
    if results_published:
        state = "results_published"
    elif status == "active":
        state = "in_progress"
    elif status in {"submitted", "expired"}:
        state = status
    else:
        state = {"open": "available", "upcoming": "upcoming"}.get(opened, "expired")
    return {"attemptStatus": state, "canStart": can_start, "canResume": can_resume,
            "attemptsUsed": used, "maxAttempts": limit,
            "sessionExpiresAt": session.get("expiresAt") if can_resume else None}


def start_session(exam: dict[str, Any], user: dict[str, Any], ip: str = "") -> dict[str, Any]:
    student_id = str(user["userId"])
    if not _ip_allowed(exam, ip):
        repo.audit(student_id, "STUDENT", "IP_ACCESS_REJECTED", exam["examId"], {"ip": ip}, ip)
        raise PermissionError("your IP address is not authorized for this examination")
    if not is_assigned(exam, user):
        raise PermissionError("you are not assigned to this examination")
    session_id = repo.composite(exam["examId"], student_id)
    existing = repo.get("exam-session", session_id)
    security = exam.get("security") or {}
    max_attempts = max(1, int(security.get("maxAttempts") or 1))
    if existing:
        just_closed = close_if_expired(exam, existing)
        if existing.get("status") in {"submitted", "expired"}:
            if int(existing.get("attempt", 1)) >= max_attempts:
                raise PermissionError("examination time is over; your saved work has been submitted"
                                      if just_closed else "maximum attempts reached")
        elif security.get("oneActiveSession", True) and existing.get("legacyToken"):
            # Reconnect: reuse the same server-issued token and workspace.
            legacy_session = exam_api.repo.get_session(existing["legacyToken"])
            if not legacy_session.get("expiresAt"):
                legacy_session["expiresAt"] = existing["expiresAt"]
                exam_api.repo.save_session(legacy_session)
            events.record_event("SESSION_RECONNECTED", exam_id=exam["examId"],
                                student_id=student_id, payload={"ip": ip})
            return existing

    # Only a new attempt needs the exam to be open; a running one already ends
    # no later than the closing time.
    state = availability(exam)
    if state == "upcoming":
        raise PermissionError("this examination has not started yet")
    if state == "closed":
        raise PermissionError("this examination has closed")
    duration = min(max(1, int(exam.get("durationMinutes") or 60)) * 60,
                   max(60, config.PORTAL_EXAM_SESSION_TTL_SECONDS))
    expires = datetime.now(timezone.utc) + timedelta(seconds=duration)
    closes = window(exam)[1]
    if closes:
        expires = min(expires, closes)

    legacy = exam_api.repo.get_exam(exam["examId"]) or sync_legacy(exam)
    # A random workspace per attempt: it cannot be guessed from the student ID
    # and never carries work over from another examination.
    # The assignment was checked above, so the evidence layer's own roster (a
    # copy from publish time) must not lock out students enrolled later.
    legacy_session = exam_api.repo.create_session(
        {**legacy, "students": []}, student_id, user.get("displayName", user.get("username", "")),
        exam.get("legacyAccessCode", ""), f"portal-{secrets.token_hex(16)}"
    )
    legacy_session["expiresAt"] = expires.isoformat(timespec="seconds")
    exam_api.repo.save_session(legacy_session)
    repo.put("exam-workspace", legacy_session["workspaceId"],
             {"workspaceId": legacy_session["workspaceId"],
              "examId": exam["examId"], "studentId": student_id})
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
        "expiresAt": legacy_session["expiresAt"],
        "attempt": int((existing or {}).get("attempt", 0)) + 1,
        "ip": ip,
        "legacyToken": legacy_session["token"],
        "workspaceId": legacy_session["workspaceId"],
    }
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
