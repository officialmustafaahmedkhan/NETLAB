"""Context-aware examination alert engine.

Alerts are advisory. A single alert never penalizes a student or terminates an
examination; faculty review is always required.
"""

from __future__ import annotations

from typing import Any

from .store import repo, utc_now


def _existing(rule: str, exam_id: str, student_id: str, question_id: str) -> bool:
    for alert in repo.all("alert"):
        if (alert.get("rule") == rule and alert.get("examId") == exam_id
                and alert.get("studentId") == student_id
                and alert.get("questionId") == question_id):
            return True
    return False


def _failed_command_count(exam_id: str, student_id: str, question_id: str) -> int:
    events = repo.events(exam_id, student_id=student_id, limit=10_000)
    return sum(
        1 for e in events
        if e.get("eventType") == "DEVICE_COMMAND_EXECUTED"
        and e.get("questionId") == question_id
        and not (e.get("payload") or {}).get("success", True)
    )


def _make_alert(event: dict[str, Any], rule: str, severity: str,
                title: str, detail: str) -> dict[str, Any]:
    alert = {
        "alertId": repo.new_id("alt_"),
        "examId": event["examId"],
        "studentId": event["studentId"],
        "questionId": event.get("questionId", ""),
        "category": _category(event["eventType"]),
        "rule": rule,
        "severity": severity,
        "status": "open",
        "title": title,
        "detail": detail,
        "evidence": {
            "eventId": event.get("eventId"),
            "sequence": event.get("sequence"),
            "timestamp": event.get("serverTimestamp"),
            "payload": event.get("payload", {}),
        },
        "eventIds": [event.get("eventId")],
        "createdAt": utc_now(),
        "updatedAt": utc_now(),
        "reviewedBy": None,
        "notes": [],
    }
    return repo.put("alert", alert["alertId"], alert)


def _category(event_type: str) -> str:
    if event_type in {"DEVICE_ADDED", "DEVICE_REMOVED", "CONNECTION_CREATED",
                      "CONNECTION_REMOVED", "TOPOLOGY_UPDATED"}:
        return "topology"
    if event_type == "DEVICE_COMMAND_EXECUTED":
        return "cli"
    return "session"


def evaluate_event(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Evaluate one real event and create any contextual alerts it triggers."""
    event_type = event.get("eventType")
    payload = event.get("payload") or {}
    exam_id = event.get("examId", "")
    student_id = event.get("studentId", "")
    question_id = event.get("questionId", "")
    created: list[dict[str, Any]] = []

    def add_once(rule: str, severity: str, title: str, detail: str) -> None:
        if _existing(rule, exam_id, student_id, question_id):
            return
        created.append(_make_alert(event, rule, severity, title, detail))

    if event_type in {"DEVICE_ADDED", "DEVICE_REMOVED", "CONNECTION_CREATED", "CONNECTION_REMOVED"}:
        if payload.get("unexpected"):
            add_once(f"{event_type}_UNEXPECTED", "WARNING",
                     "Unexpected topology change",
                     f"{event_type.replace('_', ' ').lower()} was outside the assigned topology.")
        if payload.get("protectedComponent"):
            add_once(f"{event_type}_PROTECTED", "HIGH",
                     "Protected topology component changed",
                     "The student modified a component marked protected for this question.")

    if event_type == "TOPOLOGY_UPDATED":
        if payload.get("replacedAssignedTopology"):
            add_once("ASSIGNED_TOPOLOGY_REPLACED", "HIGH",
                     "Assigned topology replaced",
                     "The current topology no longer matches the assigned baseline.")
        resets = sum(
            1 for e in repo.events(exam_id, student_id=student_id, limit=10_000)
            if e.get("eventType") == "TOPOLOGY_UPDATED"
            and (e.get("payload") or {}).get("reset")
        )
        if resets >= 3:
            add_once("REPEATED_TOPOLOGY_RESET", "WARNING",
                     "Repeated topology resets",
                     f"{resets} topology resets were recorded for this question.")

    if event_type == "DEVICE_COMMAND_EXECUTED":
        if payload.get("permitted") is False:
            severity = "HIGH" if payload.get("privileged") else "WARNING"
            add_once("COMMAND_OUTSIDE_SCOPE", severity,
                     "Command outside permitted scope",
                     f"Command `{payload.get('command', '')}` was not expected for this question.")
        if payload.get("protectedDevice"):
            add_once("PROTECTED_DEVICE_COMMAND", "HIGH",
                     "Command on protected device",
                     f"Command was executed on protected device {event.get('deviceId', '')}.")
        failed = _failed_command_count(exam_id, student_id, question_id)
        if failed >= 3:
            add_once("REPEATED_FAILED_COMMANDS", "WARNING",
                     "Repeated failed commands",
                     f"{failed} unsuccessful commands were recorded. Review may be needed.")

    if event_type in {"FULLSCREEN_EXITED", "TAB_VISIBILITY_CHANGED"}:
        add_once(event_type, "WARNING", "Browser focus event",
                 "The student browser left the examination view. This is advisory telemetry, not proof of misconduct.")

    if event_type == "IP_ADDRESS_CHANGED":
        add_once("IP_ADDRESS_CHANGED", "HIGH", "IP address changed",
                 f"Session IP changed to {payload.get('ip', 'unknown')}.")

    if event_type == "DUPLICATE_LOGIN_ATTEMPT":
        add_once("DUPLICATE_LOGIN_ATTEMPT", "CRITICAL",
                 "Duplicate examination login",
                 "A second active session attempted to use the same examination identity.")

    if event_type == "SESSION_TERMINATED" and payload.get("unexpected"):
        add_once("UNEXPECTED_SESSION_TERMINATION", "HIGH",
                 "Unexpected session termination",
                 "The examination session ended before the scheduled or submitted completion.")

    return created


def list_alerts(exam_id: str, student_id: str = "", status: str = "") -> list[dict[str, Any]]:
    rows = repo.all("alert")
    rows = [a for a in rows if a.get("examId") == exam_id]
    if student_id:
        rows = [a for a in rows if a.get("studentId") == student_id]
    if status:
        rows = [a for a in rows if a.get("status") == status]
    return sorted(rows, key=lambda a: a.get("createdAt", ""))


def review(alert_id: str, action: str, actor: dict[str, Any],
           note: str = "") -> dict[str, Any]:
    alert = repo.get("alert", alert_id)
    if not alert:
        raise ValueError("alert not found")
    status_map = {
        "acknowledge": "acknowledged",
        "false_positive": "false_positive",
        "escalate": "escalated",
        "resolve": "resolved",
    }
    if action not in status_map:
        raise ValueError("invalid alert action")
    alert["status"] = status_map[action]
    alert["reviewedBy"] = actor.get("userId", "")
    alert["updatedAt"] = utc_now()
    if note:
        alert.setdefault("notes", []).append({
            "note": note,
            "actor": actor.get("userId", ""),
            "timestamp": utc_now(),
        })
    return repo.put("alert", alert_id, alert)
