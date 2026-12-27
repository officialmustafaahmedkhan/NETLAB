"""REST API for examination evidence, submission workflow and faculty review.

Mounted from ``app.main``; it does not duplicate simulator routes.  Student
endpoints are always authorized by the server-issued session token, faculty
endpoints by the examination's faculty key.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from .evidence import (build_package, capture_snapshot, finalize_exam,
                       finalize_question, record_command, report_data,
                       verify_submission)
from .render import decode_png_base64
from .report import build_question_pdf
from .store import ExamError, ExamRepository, b64, session_expired

router = APIRouter(prefix="/api/exam", tags=["examination"])
repo = ExamRepository()


class ExamCreateIn(BaseModel):
    examId: str
    title: str = ""
    courseId: str = ""
    accessCode: str | None = None
    questions: list[dict] = Field(default_factory=list)
    students: list[dict] = Field(default_factory=list)


class SessionJoinIn(BaseModel):
    examId: str
    studentId: str
    studentName: str = ""
    accessCode: str = ""


class EvidenceIn(BaseModel):
    pngBase64: str | None = None
    trigger: str = "manual"


class SubmitIn(BaseModel):
    trigger: str = "submit_next"
    pngBase64: str | None = None


class CommandIn(BaseModel):
    device: str
    command: str
    output: str = ""
    prompt: str = ""
    requestId: str | None = None
    source: str = "cli"


def _err(exc: ExamError) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


def _workspace(session: dict):
    from ..main import store

    return store.get(session.get("workspaceId") or "default")


def _session(token: str | None) -> dict:
    try:
        return repo.get_session(token)
    except ExamError as exc:
        raise _err(exc) from exc


def _writable_session(token: str | None) -> dict:
    """Session for work that is only allowed while the examination is running."""
    session = _session(token)
    if session.get("status") == "completed":
        raise HTTPException(409, "examination has already been completed")
    if session_expired(session):
        raise HTTPException(403, "examination time is over")
    return session


def _exam(exam_id: str) -> dict:
    exam = repo.get_exam(exam_id)
    if exam is None:
        raise HTTPException(404, "examination not found")
    return exam


def _public_questions(exam: dict) -> list[dict]:
    return [
        {
            "questionId": q.get("questionId"),
            "title": q.get("title"),
            "instructions": q.get("instructions"),
            "points": q.get("points", 0),
        }
        for q in exam.get("questions", [])
    ]


def _session_view(session: dict, exam: dict) -> dict:
    return {
        "token": session["token"],
        "examId": session["examId"],
        "examTitle": exam.get("title"),
        "courseId": session.get("courseId"),
        "studentId": session["studentId"],
        "studentName": session["studentName"],
        "workspaceId": session.get("workspaceId"),
        "status": session.get("status"),
        "currentIndex": session.get("currentIndex", 0),
        "questionIds": session.get("questionIds", []),
        "questions": _public_questions(exam),
        "submittedQuestions": session.get("submittedQuestions", []),
        "joinedAt": session.get("joinedAt"),
        "lastSaveAt": session.get("lastSaveAt"),
        "lastSnapshotAt": session.get("lastSnapshotAt"),
        "completedAt": session.get("completedAt"),
        "expiresAt": session.get("expiresAt"),
    }


def _draft_view(draft: dict) -> dict:
    return {
        "questionId": draft.get("questionId"),
        "status": draft.get("status"),
        "savedAt": draft.get("savedAt"),
        "snapshotCount": len(draft.get("snapshots") or []),
        "devices": (draft.get("snapshots") or [{}])[-1].get("devices", []) if draft.get("snapshots") else [],
        "commandHistories": {
            name: {"deviceId": h.get("deviceId"), "deviceKind": h.get("deviceKind"),
                   "historyName": h.get("historyName"), "commandCount": len(h.get("commands", []))}
            for name, h in (draft.get("commandHistories") or {}).items()
        },
    }


# ----------------------------------------------------------------- faculty
@router.post("/definitions")
def create_exam(body: ExamCreateIn, x_faculty_key: str | None = Header(default=None)):
    try:
        exam = repo.create_exam(body.model_dump(), x_faculty_key or "")
    except ExamError as exc:
        raise _err(exc) from exc
    return exam


@router.get("/faculty/exams")
def faculty_exams(x_faculty_key: str | None = Header(default=None)):
    if not x_faculty_key:
        raise HTTPException(401, "faculty key is required")
    out = []
    for exam_id in repo.list_exam_ids():
        exam = repo.get_exam(exam_id)
        if exam and repo.verify_faculty(exam_id, x_faculty_key):
            out.append(repo.public_exam(exam))
    return {"exams": out}


@router.get("/faculty/exams/{exam_id}/submissions")
def faculty_submissions(exam_id: str, x_faculty_key: str | None = Header(default=None)):
    repo.require_faculty(exam_id, x_faculty_key)
    out = []
    for record in repo.all_submissions(exam_id):
        out.append({
            k: v for k, v in record.items()
            if k not in ("pdfBase64", "snapshots", "commandHistories", "assignedTopology")
        })
    return {"examId": exam_id, "submissions": out}


@router.get("/faculty/exams/{exam_id}/students/{student_id}/questions/{question_id}")
def faculty_submission(exam_id: str, student_id: str, question_id: str,
                       x_faculty_key: str | None = Header(default=None),
                       version: int | None = Query(default=None)):
    repo.require_faculty(exam_id, x_faculty_key)
    record = repo.find_submission(exam_id, student_id, question_id, version)
    if record is None:
        raise HTTPException(404, "submission not found")
    return {k: v for k, v in record.items() if k != "pdfBase64"}


@router.get("/faculty/exams/{exam_id}/students/{student_id}/questions/{question_id}/pdf")
def faculty_pdf(exam_id: str, student_id: str, question_id: str,
                x_faculty_key: str | None = Header(default=None)):
    repo.require_faculty(exam_id, x_faculty_key)
    record = repo.find_submission(exam_id, student_id, question_id)
    if record is None:
        raise HTTPException(404, "submission not found")
    from .store import unb64

    return Response(unb64(record.get("pdfBase64")), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{student_id}_{question_id}.pdf"'})


@router.get("/faculty/exams/{exam_id}/students/{student_id}/questions/{question_id}/topology")
def faculty_topology(exam_id: str, student_id: str, question_id: str,
                     x_faculty_key: str | None = Header(default=None)):
    repo.require_faculty(exam_id, x_faculty_key)
    record = repo.find_submission(exam_id, student_id, question_id)
    if record is None:
        raise HTTPException(404, "submission not found")
    snap = (record.get("snapshots") or [{}])[-1]
    return Response(json.dumps(snap.get("project") or {}, indent=2, ensure_ascii=False),
                    media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{student_id}_{question_id}.netlab.json"'})


@router.get("/faculty/exams/{exam_id}/students/{student_id}/questions/{question_id}/screenshot")
def faculty_screenshot(exam_id: str, student_id: str, question_id: str,
                       x_faculty_key: str | None = Header(default=None)):
    repo.require_faculty(exam_id, x_faculty_key)
    record = repo.find_submission(exam_id, student_id, question_id)
    if record is None:
        raise HTTPException(404, "submission not found")
    snap = (record.get("snapshots") or [{}])[-1]
    png = decode_png_base64(snap.get("pngBase64")) or b""
    return Response(png, media_type="image/png")


@router.get("/faculty/exams/{exam_id}/students/{student_id}/questions/{question_id}/commands")
def faculty_commands(exam_id: str, student_id: str, question_id: str,
                     x_faculty_key: str | None = Header(default=None)):
    repo.require_faculty(exam_id, x_faculty_key)
    record = repo.find_submission(exam_id, student_id, question_id)
    if record is None:
        raise HTTPException(404, "submission not found")
    return {"commandHistories": record.get("commandHistories") or {}}


@router.post("/faculty/exams/{exam_id}/students/{student_id}/questions/{question_id}/verify")
def faculty_verify(exam_id: str, student_id: str, question_id: str,
                   x_faculty_key: str | None = Header(default=None)):
    repo.require_faculty(exam_id, x_faculty_key)
    record = repo.find_submission(exam_id, student_id, question_id)
    if record is None:
        raise HTTPException(404, "submission not found")
    return verify_submission(record)


@router.get("/faculty/exams/{exam_id}/package")
def faculty_package(exam_id: str, x_faculty_key: str | None = Header(default=None),
                    student_id: str | None = Query(default=None)):
    exam = repo.require_faculty(exam_id, x_faculty_key)
    sid = student_id or ""
    if not sid:
        ids = sorted((repo.submission_index(exam_id) or {}).keys())
        if not ids:
            raise HTTPException(404, "no submissions to package")
        sid = ids[0]
    session = {
        "examId": exam_id, "studentId": sid,
        "studentName": next((s.get("name") for s in exam.get("students", [])
                             if s.get("studentId") == sid), sid),
        "courseId": exam.get("courseId", ""),
        "questionIds": [q.get("questionId") for q in exam.get("questions", [])],
    }
    zip_bytes, _, _ = build_package(repo, exam, session)
    return Response(zip_bytes, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="netlab_{exam_id}_{sid}.zip"'})


# ----------------------------------------------------------------- students
@router.post("/sessions")
def join_session(body: SessionJoinIn, x_workspace: str | None = Header(default=None)):
    exam = _exam(body.examId)
    try:
        session = repo.create_session(exam, body.studentId, body.studentName,
                                      body.accessCode or "", x_workspace or "default")
    except ExamError as exc:
        raise _err(exc) from exc
    return _session_view(session, exam)


@router.get("/session")
def get_session(x_netlab_exam_token: str | None = Header(default=None)):
    session = _session(x_netlab_exam_token)
    return _session_view(session, _exam(session["examId"]))


@router.get("/session/evidence")
def session_evidence(x_netlab_exam_token: str | None = Header(default=None)):
    session = _session(x_netlab_exam_token)
    try:
        question = repo.current_question(session)
    except ExamError:
        return {"questionId": None, "status": "completed", "snapshots": []}
    return _draft_view(repo.get_draft(session, question["questionId"]))


@router.get("/session/topology/{question_id}")
def question_topology(question_id: str,
                      x_netlab_exam_token: str | None = Header(default=None)):
    session = _session(x_netlab_exam_token)
    try:
        question = repo.require_question(session, question_id)
    except ExamError as exc:
        raise _err(exc) from exc
    return {"questionId": question_id, "assignedTopology": question.get("assignedTopology") or {}}


@router.post("/session/save")
def save(body: EvidenceIn, x_netlab_exam_token: str | None = Header(default=None)):
    session = _writable_session(x_netlab_exam_token)
    try:
        snapshot = capture_snapshot(repo, session, _workspace(session),
                                    trigger=body.trigger or "save",
                                    png_base64=body.pngBase64)
        qid = session["questionIds"][session["currentIndex"]]
        draft = repo.get_draft(session, qid)
    except ExamError as exc:
        raise _err(exc) from exc
    return {"ok": True, "snapshotVersion": snapshot["version"],
            "capturedAt": snapshot["capturedAt"], "evidence": _draft_view(draft)}


@router.post("/session/snapshot")
def snapshot(body: EvidenceIn, x_netlab_exam_token: str | None = Header(default=None)):
    session = _writable_session(x_netlab_exam_token)
    try:
        snap = capture_snapshot(repo, session, _workspace(session),
                                trigger=body.trigger or "periodic",
                                png_base64=body.pngBase64)
    except ExamError as exc:
        raise _err(exc) from exc
    return {"ok": True, "version": snap["version"], "capturedAt": snap["capturedAt"],
            "devices": len(snap["devices"]), "connections": len(snap["connections"])}


@router.post("/session/command")
def log_command(body: CommandIn, x_netlab_exam_token: str | None = Header(default=None)):
    """Fallback logger for callers that already executed a command.

    The primary path logs inside ``/api/cli``; this endpoint lets an offline
    queue replay evidence without re-running the command.
    """
    session = _writable_session(x_netlab_exam_token)
    w = _workspace(session)
    entry = record_command(repo, w, device_name=body.device, command=body.command,
                           output=body.output, prompt=body.prompt,
                           request_id=body.requestId, source=body.source,
                           session_token=session["token"])
    return {"ok": entry is not None, "entry": entry}


@router.post("/session/preview-pdf")
def preview_pdf(body: EvidenceIn, x_netlab_exam_token: str | None = Header(default=None)):
    session = _writable_session(x_netlab_exam_token)
    exam = _exam(session["examId"])
    try:
        capture_snapshot(repo, session, _workspace(session),
                         trigger="preview", png_base64=body.pngBase64)
        question = repo.current_question(session)
        draft = repo.get_draft(session, question["questionId"])
        data = report_data(repo, exam, session, question, draft)
        pdf = build_question_pdf(data, provisional=True)
    except ExamError as exc:
        raise _err(exc) from exc
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="netlab-preview.pdf"'})


@router.post("/session/submit")
def submit(body: SubmitIn, x_netlab_exam_token: str | None = Header(default=None)):
    session = _writable_session(x_netlab_exam_token)
    exam = _exam(session["examId"])
    try:
        question = repo.current_question(session)
        if session["currentIndex"] + 1 >= len(session["questionIds"]):
            raise ExamError(409, "this is the last question; use Final Submit")
        record = finalize_question(repo, exam, session, question, _workspace(session),
                                   trigger=body.trigger or "submit_next",
                                   png_base64=body.pngBase64)
    except ExamError as exc:
        raise _err(exc) from exc
    return {
        "ok": True,
        "questionId": record["questionId"],
        "submissionId": record["submissionId"],
        "version": record["version"],
        "submittedAt": record["submittedAt"],
        "pdfSha256": record["pdfSha256"],
        "nextIndex": session["currentIndex"],
        "manifest": record["manifest"],
    }


@router.post("/session/final")
def final(body: EvidenceIn, x_netlab_exam_token: str | None = Header(default=None)):
    session = _session(x_netlab_exam_token)
    exam = _exam(session["examId"])
    if session.get("status") == "completed":
        raise HTTPException(409, "examination has already been completed")
    # Still allowed after the deadline: the workspace is locked by then, so this
    # only packages work that was done in time.
    trigger = "time_expired" if session_expired(session) else "final_submit"
    try:
        result = finalize_exam(repo, exam, session, _workspace(session), trigger=trigger)
    except ExamError as exc:
        raise _err(exc) from exc
    return result


@router.get("/session/submissions/{question_id}/pdf")
def student_pdf(question_id: str, x_netlab_exam_token: str | None = Header(default=None)):
    session = _session(x_netlab_exam_token)
    try:
        repo.require_question(session, question_id)
    except ExamError as exc:
        raise _err(exc) from exc
    record = repo.find_submission(session["examId"], session["studentId"], question_id)
    if record is None:
        raise HTTPException(404, "submission not found")
    from .store import unb64

    return Response(unb64(record.get("pdfBase64")), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{question_id}.pdf"'})


@router.get("/session/package")
def student_package(x_netlab_exam_token: str | None = Header(default=None)):
    session = _session(x_netlab_exam_token)
    if session.get("status") != "completed":
        raise HTTPException(409, "examination has not been finally submitted")
    zip_bytes, _, records = build_package(repo, _exam(session["examId"]), session)
    return Response(zip_bytes, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="netlab-exam-evidence.zip"'})


@router.post("/session/offline")
def offline_event(body: dict, x_netlab_exam_token: str | None = Header(default=None)):
    """Record that an offline retry happened (used in recovery diagnostics)."""
    session = _session(x_netlab_exam_token)
    session["offlineEvents"] = int(session.get("offlineEvents") or 0) + 1
    repo.save_session(session)
    return {"ok": True, "offlineEvents": session["offlineEvents"]}
