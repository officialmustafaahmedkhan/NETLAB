"""Persistent, ordered event log for the NETLAB live command center."""

from __future__ import annotations

from typing import Any

from . import alerts
from .store import repo, utc_now

EVENT_TYPES = {
    "STUDENT_LOGIN", "QUESTION_OPENED", "DEVICE_ADDED", "DEVICE_REMOVED",
    "CONNECTION_CREATED", "CONNECTION_REMOVED", "DEVICE_COMMAND_EXECUTED",
    "TOPOLOGY_UPDATED", "TOPOLOGY_SAVED", "EVIDENCE_CAPTURED", "FULLSCREEN_EXITED",
    "TAB_VISIBILITY_CHANGED", "SESSION_DISCONNECTED", "SESSION_RECONNECTED",
    "QUESTION_SUBMITTED", "EXAM_SUBMITTED", "EXAM_PUBLISHED", "IP_ADDRESS_CHANGED",
    "DUPLICATE_LOGIN_ATTEMPT", "SESSION_TERMINATED",
}


def record_event(event_type: str, *, exam_id: str, student_id: str,
                 question_id: str = "", device_id: str = "",
                 payload: dict[str, Any] | None = None,
                 event_id: str = "", source: str = "server") -> dict[str, Any] | None:
    """Append a real event. Returns ``None`` when a duplicate ID was seen."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown portal event type: {event_type}")
    if event_id and repo.event_exists(event_id):
        return None
    event = {
        "eventId": event_id or "",
        "examId": str(exam_id),
        "studentId": str(student_id),
        "questionId": str(question_id),
        "eventType": event_type,
        "serverTimestamp": utc_now(),
        "deviceId": str(device_id) or None,
        "payload": payload or {},
        "source": source,
    }
    saved = repo.append_event(event)
    alerts.evaluate_event(saved)
    return saved


def list_events(exam_id: str, since: int = 0, student_id: str = "",
                limit: int = 500) -> list[dict[str, Any]]:
    return repo.events(exam_id, since=since, student_id=student_id or None, limit=limit)


def summary(exam_id: str, student_id: str) -> dict[str, Any]:
    events = repo.events(exam_id, student_id=student_id, limit=10_000)
    counts: dict[str, int] = {}
    for event in events:
        counts[event["eventType"]] = counts.get(event["eventType"], 0) + 1
    return {
        "total": len(events),
        "counts": counts,
        "lastSequence": events[-1]["sequence"] if events else 0,
        "lastActivityAt": events[-1]["serverTimestamp"] if events else None,
    }
