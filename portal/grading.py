"""Manual and automated evaluation records for NETLAB examinations."""

from __future__ import annotations

from typing import Any

from .store import repo, utc_now


def _eval_id(exam_id: str, student_id: str, question_id: str) -> str:
    return repo.composite(exam_id, student_id, question_id)


def automated_checks(exam: dict[str, Any], session: dict[str, Any],
                     question: dict[str, Any]) -> dict[str, Any]:
    """Run declared checks against the actual simulator network when available."""
    checks = question.get("automatedChecks") or []
    if not checks:
        return {"available": False, "reason": "No automated checks were configured.",
                "results": [], "passed": 0, "total": 0, "score": 0}
    try:
        from app.engine.labs import grade_lab
        from app.main import store as workspace_store

        workspace = workspace_store.get(session.get("workspaceId", "default"))
        result = grade_lab(workspace.net, checks)
        return {"available": True, **result}
    except Exception as exc:  # simulator data may not be loaded yet
        return {"available": False, "reason": str(exc), "results": [],
                "passed": 0, "total": 0, "score": 0}


def save_evaluation(exam_id: str, student_id: str, question_id: str,
                    payload: dict[str, Any], actor: dict[str, Any],
                    maximum_marks: int = 0,
                    automated: dict[str, Any] | None = None) -> dict[str, Any]:
    record_id = _eval_id(exam_id, student_id, question_id)
    existing = repo.get("evaluation", record_id) or {}
    marks = float(payload.get("marksAwarded", existing.get("marksAwarded", 0)) or 0)
    marks = max(0.0, min(marks, float(maximum_marks or existing.get("maximumMarks", 0) or 0)))
    record = {
        "examId": exam_id,
        "studentId": student_id,
        "questionId": question_id,
        "marksAwarded": marks,
        "maximumMarks": int(maximum_marks or existing.get("maximumMarks", 0)),
        "comments": str(payload.get("comments", existing.get("comments", ""))),
        "rubricScores": payload.get("rubricScores", existing.get("rubricScores", {})),
        "automatedChecks": automated or existing.get("automatedChecks", {}),
        "gradedBy": actor.get("userId", ""),
        "gradedAt": utc_now(),
        "published": bool(payload.get("published", existing.get("published", False))),
    }
    return repo.put("evaluation", record_id, record)


def evaluation(exam_id: str, student_id: str, question_id: str) -> dict[str, Any] | None:
    return repo.get("evaluation", _eval_id(exam_id, student_id, question_id))


def student_summary(exam_id: str, student_id: str) -> dict[str, Any]:
    """Results as the student may see them: published marks only."""
    full = summary(exam_id, student_id)
    rows = [{k: e.get(k) for k in ("examId", "questionId", "marksAwarded", "maximumMarks",
                                   "comments", "gradedAt", "published")}
            for e in full["evaluations"] if e.get("published")]
    awarded = sum(float(e.get("marksAwarded") or 0) for e in rows)
    maximum = sum(int(e.get("maximumMarks") or 0) for e in rows)
    return {
        "evaluations": rows,
        "marksAwarded": awarded,
        "maximumMarks": maximum,
        "percentage": round(100 * awarded / maximum, 2) if maximum else 0,
        "published": full["published"],
    }


def published_results(student_id: str) -> dict[str, dict[str, float]]:
    """Marks per exam whose results are fully published, read in one pass."""
    totals: dict[str, dict[str, float]] = {}
    hidden = set()
    for e in repo.all("evaluation"):
        if str(e.get("studentId")) != student_id:
            continue
        exam_id = str(e.get("examId"))
        if not e.get("published"):
            hidden.add(exam_id)
            continue
        row = totals.setdefault(exam_id, {"marksAwarded": 0.0, "maximumMarks": 0})
        row["marksAwarded"] += float(e.get("marksAwarded") or 0)
        row["maximumMarks"] += int(e.get("maximumMarks") or 0)
    return {k: v for k, v in totals.items() if k not in hidden}


def summary(exam_id: str, student_id: str) -> dict[str, Any]:
    rows = [
        e for e in repo.all("evaluation")
        if e.get("examId") == exam_id and e.get("studentId") == student_id
    ]
    awarded = sum(float(e.get("marksAwarded", 0)) for e in rows)
    maximum = sum(int(e.get("maximumMarks", 0)) for e in rows)
    return {
        "evaluations": rows,
        "marksAwarded": awarded,
        "maximumMarks": maximum,
        "percentage": round(100 * awarded / maximum, 2) if maximum else 0,
        "published": bool(rows) and all(e.get("published") for e in rows),
    }
