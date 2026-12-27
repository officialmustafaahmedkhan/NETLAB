"""Exam persistence on top of the existing ``StateStore``.

Drafts and finalized submissions live under different keys.  A submission is
only ever appended to an immutable version list; no endpoint rewrites or deletes
a finalized record.  Every read on the student side is scoped by a server-issued
session token, and every faculty read requires the exam's faculty key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from ..storage import StateStore


class ExamError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def session_expired(session: dict[str, Any]) -> bool:
    """True once a time-limited examination session has passed its deadline.

    Sessions without ``expiresAt`` (open labs) have no deadline.
    """
    value = session.get("expiresAt")
    if not value:
        return False
    try:
        return datetime.fromisoformat(str(value)) <= datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return True


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_bytes(canonical_json(value).encode("utf-8"))


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(value: str | None) -> bytes:
    if not value:
        return b""
    try:
        return base64.b64decode(value, validate=False)
    except Exception:
        return b""


def _key_hash(exam_id: str, secret: str) -> str:
    return hashlib.sha256(f"netlab:{exam_id}:{secret}".encode("utf-8")).hexdigest()


class ExamRepository:
    """Thin, typed repository; all mutations are serialized in-process."""

    def __init__(self, store: StateStore | None = None) -> None:
        self.store = store or StateStore()
        self.lock = threading.RLock()

    # ------------------------------------------------------------ raw keys
    def _k_exam(self, exam_id: str) -> str:
        return f"netlab:exam:{exam_id}"

    def _k_session(self, token: str) -> str:
        return f"netlab:exam-session:{token}"

    def _k_draft(self, exam_id: str, student_id: str, question_id: str) -> str:
        return f"netlab:exam-evidence:{exam_id}:{student_id}:{question_id}:draft"

    def _k_submissions(self, exam_id: str, student_id: str, question_id: str) -> str:
        return f"netlab:exam-submissions:{exam_id}:{student_id}:{question_id}"

    def _k_index(self, exam_id: str) -> str:
        return f"netlab:exam-submission-index:{exam_id}"

    def _k_exam_index(self) -> str:
        return "netlab:exam-index"

    def _get(self, key: str) -> Any:
        return self.store.get(key)

    def _set(self, key: str, value: Any) -> None:
        if not isinstance(value, dict):
            raise TypeError("StateStore values must be JSON objects")
        self.store.set(key, value)

    # ------------------------------------------------------------ exams
    def create_exam(self, body: dict[str, Any], faculty_key: str) -> dict:
        exam_id = str(body.get("examId") or "").strip()
        if not exam_id:
            raise ExamError(400, "examId is required")
        if not faculty_key:
            raise ExamError(400, "faculty key is required")
        questions = body.get("questions") or []
        if not isinstance(questions, list) or not questions:
            raise ExamError(400, "at least one question is required")
        seen: set[str] = set()
        clean_questions = []
        for i, q in enumerate(questions, 1):
            if not isinstance(q, dict):
                raise ExamError(400, f"question {i} must be an object")
            qid = str(q.get("questionId") or f"Q{i}").strip()
            if qid in seen:
                raise ExamError(400, f"duplicate questionId {qid}")
            seen.add(qid)
            clean_questions.append({
                "questionId": qid,
                "title": str(q.get("title") or f"Question {i}"),
                "instructions": str(q.get("instructions") or ""),
                "assignedTopology": q.get("assignedTopology") or {},
                "points": int(q.get("points") or 0),
            })
        with self.lock:
            existing = self._get(self._k_exam(exam_id))
            if existing:
                if not self.verify_faculty(exam_id, faculty_key):
                    raise ExamError(403, "faculty key does not match this examination")
                if self._get(self._k_index(exam_id)):
                    raise ExamError(409, "examination has submissions and cannot be changed")
            now = utc_now()
            exam = {
                "examId": exam_id,
                "title": str(body.get("title") or exam_id),
                "courseId": str(body.get("courseId") or ""),
                "facultyKeyHash": _key_hash(exam_id, faculty_key),
                "accessCodeHash": (_key_hash(exam_id, str(body["accessCode"]))
                                   if body.get("accessCode") else None),
                "questions": clean_questions,
                "students": [
                    {"studentId": str(s.get("studentId") or ""),
                     "name": str(s.get("name") or s.get("studentName") or "")}
                    for s in (body.get("students") or []) if isinstance(s, dict)
                ],
                "createdAt": (existing or {}).get("createdAt") or now,
                "updatedAt": now,
                "version": int((existing or {}).get("version") or 0) + 1,
            }
            self._set(self._k_exam(exam_id), exam)
            exam_index = self._get(self._k_exam_index()) or {"ids": []}
            if exam_id not in exam_index["ids"]:
                exam_index["ids"] = sorted([*exam_index["ids"], exam_id])
                self._set(self._k_exam_index(), exam_index)
            return self.public_exam(exam)

    @staticmethod
    def public_exam(exam: dict) -> dict:
        return {k: v for k, v in exam.items()
                if k not in ("facultyKeyHash", "accessCodeHash")}

    def get_exam(self, exam_id: str) -> dict | None:
        with self.lock:
            data = self._get(self._k_exam(exam_id))
            return data if isinstance(data, dict) and data.get("examId") else None

    def verify_faculty(self, exam_id: str, key: str) -> bool:
        exam = self.get_exam(exam_id)
        if not exam or not key:
            return False
        return hmac.compare_digest(str(exam.get("facultyKeyHash") or ""), _key_hash(exam_id, key))

    def require_faculty(self, exam_id: str, key: str | None) -> dict:
        exam = self.get_exam(exam_id)
        if exam is None:
            raise ExamError(404, "examination not found")
        if not key or not self.verify_faculty(exam_id, key):
            raise ExamError(403, "faculty key is invalid")
        return exam

    def list_exam_ids(self) -> list[str]:
        with self.lock:
            index = self._get(self._k_exam_index())
            ids = list(index.get("ids") or []) if isinstance(index, dict) else []
            # File mode can also discover definitions created before the index
            # existed; remote stores rely on the index written by create_exam.
            files = getattr(self.store, "file_root", None)
            if files is not None:
                try:
                    ids.extend(p.name[len("netlab:exam:"):-5]
                               for p in files.glob("netlab:exam:*.json"))
                except Exception:
                    pass
            return sorted(set(ids))

    # ------------------------------------------------------------ sessions
    def create_session(self, exam: dict, student_id: str, student_name: str,
                       access_code: str, workspace_id: str) -> dict:
        sid = str(student_id or "").strip()
        if not sid:
            raise ExamError(400, "studentId is required")
        roster = exam.get("students") or []
        if roster:
            match = next((s for s in roster if str(s.get("studentId")) == sid), None)
            if match is None:
                raise ExamError(403, "student is not enrolled in this examination")
            expected_name = str(match.get("name") or "")
            if expected_name and student_name and expected_name.casefold() != str(student_name).casefold():
                raise ExamError(403, "student name does not match the examination roster")
            student_name = expected_name or str(student_name or sid)
        question_ids = [str(q.get("questionId")) for q in exam.get("questions", [])]
        # Access code is optional for open labs, but when the faculty set one it
        # must be supplied before a token is issued.
        expected = exam.get("accessCodeHash")
        if expected and not hmac.compare_digest(str(expected), _key_hash(exam["examId"], access_code or "")):
            raise ExamError(403, "examination access code is invalid")
        token = uuid.uuid4().hex + uuid.uuid4().hex[:8]
        now = utc_now()
        session = {
            "token": token,
            "examId": exam["examId"],
            "studentId": sid,
            "studentName": str(student_name or sid),
            "courseId": exam.get("courseId", ""),
            "workspaceId": workspace_id,
            "questionIds": question_ids,
            "currentIndex": 0,
            "submittedQuestions": [],
            "status": "active",
            "joinedAt": now,
            "updatedAt": now,
            "completedAt": None,
            "lastSaveAt": None,
            "lastSnapshotAt": None,
            "offlineEvents": 0,
        }
        with self.lock:
            self._set(self._k_session(token), session)
        return session

    def get_session(self, token: str | None) -> dict:
        if not token:
            raise ExamError(401, "examination session token is required")
        with self.lock:
            session = self._get(self._k_session(token))
        if not isinstance(session, dict) or not session.get("examId"):
            raise ExamError(401, "examination session is invalid or has expired")
        return session

    def save_session(self, session: dict) -> None:
        with self.lock:
            self._set(self._k_session(session["token"]), session)

    def current_question(self, session: dict) -> dict:
        questions = self.get_exam(session["examId"]) or {}
        ids = questions.get("questions") or []
        if session.get("status") == "completed" or session.get("currentIndex", 0) >= len(ids):
            raise ExamError(409, "examination is already completed")
        return ids[session.get("currentIndex", 0)]

    def require_question(self, session: dict, question_id: str) -> dict:
        exam = self.get_exam(session["examId"])
        if exam is None:
            raise ExamError(404, "examination not found")
        question = next((q for q in exam.get("questions", [])
                         if q.get("questionId") == question_id), None)
        if question is None or question_id not in session.get("questionIds", []):
            raise ExamError(403, "question is not assigned to this examination session")
        return question

    # ------------------------------------------------------------ evidence
    def get_draft(self, session: dict, question_id: str) -> dict:
        self.require_question(session, question_id)
        key = self._k_draft(session["examId"], session["studentId"], question_id)
        with self.lock:
            draft = self._get(key)
        if not isinstance(draft, dict):
            draft = {
                "examId": session["examId"],
                "studentId": session["studentId"],
                "questionId": question_id,
                "questionTitle": self.require_question(session, question_id).get("title", ""),
                "workspaceId": session.get("workspaceId", ""),
                "status": "draft",
                "savedAt": None,
                "updatedAt": utc_now(),
                "snapshots": [],
                "commandHistories": {},
                "lastSequence": 0,
                "seenRequestIds": [],
            }
        return draft

    def save_draft(self, session: dict, question_id: str, draft: dict) -> dict:
        self.require_question(session, question_id)
        draft["updatedAt"] = utc_now()
        with self.lock:
            self._set(self._k_draft(session["examId"], session["studentId"], question_id), draft)
        return draft

    def submissions(self, exam_id: str, student_id: str, question_id: str) -> list[dict]:
        with self.lock:
            data = self._get(self._k_submissions(exam_id, student_id, question_id))
        return list(data.get("versions", [])) if isinstance(data, dict) else []

    def append_submission(self, exam_id: str, student_id: str, question_id: str,
                          record: dict) -> dict:
        """Append a new immutable version; never mutate an existing one."""
        with self.lock:
            existing = self.submissions(exam_id, student_id, question_id)
            if existing:
                raise ExamError(409, f"question {question_id} has already been submitted")
            version = len(existing) + 1
            record["version"] = version
            record["submissionId"] = uuid.uuid4().hex
            self._set(self._k_submissions(exam_id, student_id, question_id),
                      {"versions": existing + [record]})
            index_key = self._k_index(exam_id)
            index = self._get(index_key) or {}
            index.setdefault(student_id, {})[question_id] = {
                "version": version,
                "submittedAt": record.get("submittedAt"),
                "pdfSha256": record.get("pdfSha256"),
            }
            self._set(index_key, index)
            return record

    def submission_index(self, exam_id: str) -> dict:
        with self.lock:
            return self._get(self._k_index(exam_id)) or {}

    def all_submissions(self, exam_id: str) -> list[dict]:
        out: list[dict] = []
        for student_id, questions in (self.submission_index(exam_id) or {}).items():
            for question_id in questions:
                out.extend(self.submissions(exam_id, student_id, question_id))
        return out

    def find_submission(self, exam_id: str, student_id: str, question_id: str,
                        version: int | None = None) -> dict | None:
        versions = self.submissions(exam_id, student_id, question_id)
        if not versions:
            return None
        if version is None:
            return versions[-1]
        return next((v for v in versions if v.get("version") == version), None)
