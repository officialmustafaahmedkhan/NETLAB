"""End-to-end tests for the NETLAB institutional portal.

Each test runs against an isolated StateStore-backed app instance so portal
records never leak into the simulator's default state or into another test.
"""

from __future__ import annotations

import importlib
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.exam.store import ExamRepository
from app.storage import StateStore
from app.workspace import WorkspaceStore

MANAGED_MODULES = {
    "app.main", "app.exam.api", "shared.config", "portal",
}


@pytest.fixture()
def portal(tmp_path, monkeypatch):
    monkeypatch.setenv("NETLAB_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NETLAB_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("NETLAB_ADMIN_PASSWORD", "Admin@12345")
    monkeypatch.setenv("NETLAB_PORTAL_SECURE_COOKIES", "0")
    monkeypatch.setenv("NETLAB_PORTAL_DEV_RESET", "1")

    managed = set(MANAGED_MODULES)
    managed.update(name for name in sys.modules if name.startswith("portal."))
    saved = {name: sys.modules[name] for name in managed if name in sys.modules}
    for name in managed:
        sys.modules.pop(name, None)

    importlib.import_module("shared.config")
    exam_api = importlib.import_module("app.exam.api")
    exam_api.repo = ExamRepository(StateStore())
    portal_store = importlib.import_module("portal.store")
    portal_store.repo = portal_store.PortalRepository(StateStore())
    main = importlib.import_module("app.main")
    main.store = WorkspaceStore()

    try:
        with TestClient(main.app) as client:
            yield SimpleNamespace(
                client=client, main=main, exam_api=exam_api,
                portal_repo=portal_store.repo, exam_repo=exam_api.repo,
                workspace_store=main.store,
            )
    finally:
        for name in list(sys.modules):
            if name in managed:
                sys.modules.pop(name, None)
        sys.modules.update(saved)


def login(client, username, password, headers=None):
    response = client.post("/portal/api/auth/login", json={
        "username": username, "password": password,
    }, headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


def seed(portal):
    admin = portal.client
    login(admin, "admin", "Admin@12345")
    # Bootstrap admin must complete the forced password change before role guards
    # allow portal administration (AUTH-02).
    changed = admin.post("/portal/api/auth/password", json={
        "currentPassword": "Admin@12345", "newPassword": "Admin@67890",
    })
    assert changed.status_code == 200, changed.text
    course = admin.post("/portal/api/admin/courses", json={
        "name": "Computer Networks", "code": "CN-220",
    }).json()
    faculty = admin.post("/portal/api/admin/users/faculty", json={
        "username": "faculty1", "displayName": "Dr. Rao", "role": "FACULTY",
        "password": "Faculty@12345", "departments": ["dep-1"],
        "courses": [course["courseId"]],
    }).json()
    student = admin.post("/portal/api/admin/users/students", json={
        "username": "student1", "displayName": "Alice", "role": "STUDENT",
        "password": "Student@12345", "batch": "2026A",
        "courses": [course["courseId"]],
    }).json()
    assert faculty["user"]["userId"].startswith("FAC-")
    assert student["user"]["userId"].startswith("STU-")
    return {
        "courseId": course["courseId"],
        "facultyId": faculty["user"]["userId"],
        "studentId": student["user"]["userId"],
    }


def at(**delta):
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat(timespec="seconds")


def exam_payload(ids, exam_id="EX-PORTAL", status="draft", security=None):
    return {
        "examId": exam_id,
        "title": "Routing Practical",
        "courseId": ids["courseId"],
        "subject": "Network Routing",
        "description": "Configure and verify connectivity.",
        "totalMarks": 100,
        "examDate": datetime.now(timezone.utc).date().isoformat(),
        "startsAt": at(hours=-1),
        "endsAt": at(hours=3),
        "startTime": "09:00",
        "endTime": "10:00",
        "durationMinutes": 60,
        "status": status,
        "assignment": {
            "mode": "course",
            "courseIds": [ids["courseId"]],
            "studentIds": [ids["studentId"]],
            "batches": [],
            "maxAttempts": 1,
        },
        "questions": [
            {
                "questionId": "Q1", "number": 1, "title": "Device connectivity",
                "marks": 50, "instructions": "Add R1 and verify it responds.",
                "expectedTopology": {"devices": []}, "automatedChecks": [],
            },
            {
                "questionId": "Q2", "number": 2, "title": "Host addressing",
                "marks": 50, "instructions": "Add a PC and configure addressing.",
                "expectedTopology": {"devices": []}, "automatedChecks": [],
            },
        ],
        "simulator": {"permittedFeatures": ["cli", "topology", "ping"]},
        "security": security or {"allowedIps": [], "allowedCidrs": [], "maxAttempts": 1},
    }


def enrolled(portal, ids):
    faculty = TestClient(portal.main.app)
    student = TestClient(portal.main.app)
    login(faculty, "faculty1", "Faculty@12345")
    login(student, "student1", "Student@12345", headers={"x-forwarded-for": "127.0.0.1"})
    return faculty, student


def published_exam(portal, ids, exam_id="EX-PORTAL", security=None):
    faculty, student = enrolled(portal, ids)
    created = faculty.post("/portal/api/faculty/exams",
                           json=exam_payload(ids, exam_id, "draft", security))
    assert created.status_code == 200, created.text
    published = faculty.post(f"/portal/api/faculty/exams/{exam_id}/publish",
                             params={"status": "published"})
    assert published.status_code == 200, published.text
    return faculty, student, published.json()


def start_exam(student, exam_id="EX-PORTAL", ip="127.0.0.1"):
    response = student.post(f"/portal/api/student/exams/{exam_id}/start",
                            headers={"x-forwarded-for": ip}, json={})
    assert response.status_code == 200, response.text
    return response.json()


def test_login_rbac_and_protected_pages(portal):
    ids = seed(portal)
    anonymous = TestClient(portal.main.app)
    assert anonymous.get("/portal/login").status_code == 200
    assert anonymous.get("/portal/admin").status_code == 401
    assert anonymous.get("/portal/api/admin/summary").status_code == 401
    assert anonymous.get("/docs").status_code == 200
    assert anonymous.get("/").status_code == 200
    assert anonymous.get("/static/faculty.html").status_code == 200

    faculty, student = enrolled(portal, ids)
    assert faculty.get("/portal/faculty").status_code == 200
    assert faculty.get("/portal/command-center").status_code == 200
    assert faculty.get("/portal/admin").status_code == 403
    assert faculty.get("/portal/api/student/summary").status_code == 403
    assert student.get("/portal/student").status_code == 200
    assert student.get("/portal/faculty").status_code == 403
    assert student.get("/portal/api/admin/summary").status_code == 403
    assert portal.client.get("/portal/admin").status_code == 200


def test_password_change_reset_and_session_history(portal):
    admin = portal.client
    assert login(admin, "admin", "Admin@12345")["mustChangePassword"] is True
    sessions = admin.get("/portal/api/auth/sessions").json()["sessions"]
    assert len(sessions) >= 1
    assert all("token" not in s for s in sessions)

    changed = admin.post("/portal/api/auth/password", json={
        "currentPassword": "Admin@12345", "newPassword": "Admin@67890",
    })
    assert changed.status_code == 200, changed.text
    assert admin.get("/portal/api/auth/me").json()["user"]["mustChangePassword"] is False

    requested = admin.post("/portal/api/auth/password-reset/request",
                           json={"username": "admin"}).json()
    assert requested["accepted"] is True
    confirmed = admin.post("/portal/api/auth/password-reset/confirm", json={
        "token": requested["devResetToken"], "newPassword": "Admin@11111",
    })
    assert confirmed.status_code == 200, confirmed.text

    logout = admin.post("/portal/api/auth/logout")
    assert logout.status_code == 200
    assert admin.get("/portal/api/auth/me").status_code == 401


def test_faculty_exam_wizard_versioning_and_audit(portal):
    ids = seed(portal)
    faculty, _ = enrolled(portal, ids)
    created = faculty.post("/portal/api/faculty/exams", json=exam_payload(ids))
    assert created.status_code == 200, created.text
    assert created.json()["version"] == 1
    assert "legacyFacultyKey" not in created.json()

    published = faculty.post("/portal/api/faculty/exams/EX-PORTAL/publish",
                             params={"status": "published"})
    assert published.status_code == 200, published.text
    assert published.json()["version"] == 2
    assert published.json()["status"] == "published"
    assert portal.exam_api.repo.get_exam("EX-PORTAL") is not None

    audit = portal.client.get("/portal/api/admin/audit?limit=100").json()["audit"]
    actions = {row["action"] for row in audit}
    assert {"USER_CREATED", "COURSE_CREATED", "EXAM_CREATED", "EXAM_PUBLISHED"} <= actions

    events = faculty.get("/portal/api/faculty/exams/EX-PORTAL/events").json()["events"]
    assert any(e["eventType"] == "EXAM_PUBLISHED" for e in events)


def test_student_start_cli_monitor_events_and_alerts(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    started = start_exam(student)
    token = started["simulator"]["token"]
    workspace = started["simulator"]["workspaceId"]
    assert "token" not in started["session"]

    reconnect = start_exam(student)
    assert reconnect["simulator"]["token"] == token

    headers = {"x-netlab-exam-token": token, "x-workspace": workspace}
    added = portal.client.post("/api/devices", json={
        "kind": "router", "name": "R1", "x": 120, "y": 100,
    }, headers=headers)
    assert added.status_code == 200, added.text
    cli_headers = {**headers, "x-request-id": "portal-cli-1"}
    cli = portal.client.post("/api/cli", json={
        "device": "R1", "command": "show version",
    }, headers=cli_headers)
    assert cli.status_code == 200, cli.text
    retry = portal.client.post("/api/cli", json={
        "device": "R1", "command": "show version",
    }, headers=cli_headers)
    assert retry.json().get("cached") is True

    event = student.post("/portal/api/student/exams/EX-PORTAL/events", json={
        "examId": "EX-PORTAL", "eventType": "DEVICE_COMMAND_EXECUTED",
        "questionId": "Q1", "deviceId": "R1", "eventId": "browser-cli-1",
        "payload": {"command": "write erase", "success": False},
    })
    assert event.status_code == 200, event.text
    duplicate = student.post("/portal/api/student/exams/EX-PORTAL/events", json={
        "examId": "EX-PORTAL", "eventType": "DEVICE_COMMAND_EXECUTED",
        "questionId": "Q1", "deviceId": "R1", "eventId": "browser-cli-1",
        "payload": {"command": "write erase", "success": False},
    })
    assert duplicate.json()["recorded"] is False

    for i in range(3):
        student.post("/portal/api/student/exams/EX-PORTAL/events", json={
            "examId": "EX-PORTAL", "eventType": "DEVICE_COMMAND_EXECUTED",
            "questionId": "Q1", "deviceId": "R1", "eventId": f"failed-{i}",
            "payload": {"command": f"bad-command-{i}", "success": False},
        })
    student.post("/portal/api/student/exams/EX-PORTAL/events", json={
        "examId": "EX-PORTAL", "eventType": "TOPOLOGY_UPDATED",
        "questionId": "Q1", "eventId": "topo-1",
        "payload": {"replacedAssignedTopology": True},
    })

    sessions = faculty.get("/portal/api/faculty/exams/EX-PORTAL/sessions").json()["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["studentId"] == ids["studentId"]
    assert sessions[0]["alertCount"] >= 1

    monitor = faculty.get(f"/portal/api/faculty/exams/EX-PORTAL/student/{ids['studentId']}/monitor")
    assert monitor.status_code == 200, monitor.text
    data = monitor.json()
    assert any(d["name"] == "R1" for d in data["topology"]["devices"])
    assert any(c["command"] == "show version"
               for h in data["commandHistories"].values() for c in h.get("commands", []))

    feed = faculty.get("/portal/api/faculty/exams/EX-PORTAL/events").json()
    event_ids = [e.get("eventId") for e in feed["events"]]
    assert event_ids.count("portal-cli-1") == 1
    assert event_ids.count("browser-cli-1") == 1
    assert "topo-1" in event_ids

    alerts = faculty.get("/portal/api/faculty/exams/EX-PORTAL/alerts").json()["alerts"]
    rules = {a["rule"] for a in alerts}
    assert "ASSIGNED_TOPOLOGY_REPLACED" in rules
    assert "REPEATED_FAILED_COMMANDS" in rules
    target = next(a for a in alerts if a["rule"] == "ASSIGNED_TOPOLOGY_REPLACED")
    reviewed = faculty.post(f"/portal/api/faculty/alerts/{target['alertId']}/review", json={
        "action": "acknowledge", "note": "Reviewed from test",
    })
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["status"] == "acknowledged"
    assert reviewed.json()["notes"][0]["note"] == "Reviewed from test"


def test_faculty_cannot_review_another_exams_alert(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    start_exam(student)
    student.post("/portal/api/student/exams/EX-PORTAL/events", json={
        "examId": "EX-PORTAL", "eventType": "FULLSCREEN_EXITED", "eventId": "focus-1",
        "payload": {},
    })
    alert = faculty.get("/portal/api/faculty/exams/EX-PORTAL/alerts").json()["alerts"][0]

    other = TestClient(portal.main.app)
    admin = portal.client
    admin.post("/portal/api/admin/users/faculty", json={
        "username": "faculty2", "displayName": "Other Faculty", "role": "FACULTY",
        "password": "Faculty@22222",
    })
    login(other, "faculty2", "Faculty@22222")
    response = other.post(f"/portal/api/faculty/alerts/{alert['alertId']}/review", json={
        "action": "escalate",
    })
    assert response.status_code == 403


def test_grading_publication_and_student_results(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    start_exam(student)
    grade = faculty.post(
        f"/portal/api/faculty/exams/EX-PORTAL/student/{ids['studentId']}/questions/Q1/evaluate",
        params={"runAutomated": True},
        json={"marksAwarded": 42, "comments": "Verifies basic connectivity.",
              "rubricScores": {"connectivity": 42}},
    )
    assert grade.status_code == 200, grade.text
    assert grade.json()["marksAwarded"] == 42
    assert grade.json()["automatedChecks"]["available"] is False

    publish = faculty.post(
        f"/portal/api/faculty/exams/EX-PORTAL/student/{ids['studentId']}/publish-results")
    assert publish.status_code == 200, publish.text
    assert publish.json()["published"] is True

    results = student.get("/portal/api/student/exams/EX-PORTAL/results").json()
    assert results["marksAwarded"] == 42
    assert results["evaluations"][0]["comments"] == "Verifies basic connectivity."


def test_ip_access_control(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(
        portal, ids, "EX-IP", {"allowedIps": [], "allowedCidrs": ["10.0.0.0/8"]})
    denied = student.post("/portal/api/student/exams/EX-IP/start",
                          headers={"x-forwarded-for": "192.168.5.4"}, json={})
    assert denied.status_code == 403
    assert "IP address" in denied.json()["detail"]

    allowed = student.post("/portal/api/student/exams/EX-IP/start",
                           headers={"x-forwarded-for": "10.1.2.3"}, json={})
    assert allowed.status_code == 200, allowed.text
    rejected = portal.client.get("/portal/api/admin/audit?limit=100").json()["audit"]
    assert any(a["action"] == "IP_ACCESS_REJECTED" for a in rejected)


def test_websocket_event_stream_and_polling(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    start_exam(student)
    with faculty.websocket_connect("/portal/ws/exam/EX-PORTAL") as ws:
        posted = student.post("/portal/api/student/exams/EX-PORTAL/events", json={
            "examId": "EX-PORTAL", "eventType": "QUESTION_OPENED",
            "questionId": "Q2", "eventId": "ws-event-1", "payload": {},
        })
        assert posted.status_code == 200
        received = None
        for _ in range(20):
            packet = ws.receive_json()
            if packet.get("data", {}).get("eventId") == "ws-event-1":
                received = packet
                break
        assert received is not None
        assert received["type"] == "event"
        assert received["data"]["questionId"] == "Q2"

    polled = faculty.get("/portal/api/faculty/exams/EX-PORTAL/events?since=0").json()
    assert any(e["eventId"] == "ws-event-1" for e in polled["events"])


def test_submission_events_update_monitor_progress(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    start_exam(student)
    for qid in ("Q1", "Q2"):
        response = student.post("/portal/api/student/exams/EX-PORTAL/events", json={
            "examId": "EX-PORTAL", "eventType": "QUESTION_SUBMITTED",
            "questionId": qid, "eventId": f"submit-{qid}",
            "payload": {"questionId": qid},
        })
        assert response.status_code == 200
    student.post("/portal/api/student/exams/EX-PORTAL/events", json={
        "examId": "EX-PORTAL", "eventType": "EXAM_SUBMITTED",
        "eventId": "final-1", "payload": {},
    })
    session = faculty.get("/portal/api/faculty/exams/EX-PORTAL/sessions").json()["sessions"][0]
    assert session["status"] == "submitted"
    assert set(session["submittedQuestions"]) == {"Q1", "Q2"}


def test_student_login_survives_lost_user_index(portal):
    """A clobbered serverless user index must not break student sign-in."""
    ids = seed(portal)
    student = TestClient(portal.main.app)
    assert login(student, "student1", "Student@12345")["role"] == "STUDENT"

    # Simulate a concurrent Redis index overwrite that drops the student ID.
    portal.portal_repo.store.set("netlab:portal:user-index", {"ids": ["usr_bootstrap_admin"]})
    fresh = TestClient(portal.main.app)
    assert login(fresh, "student1", "Student@12345")["role"] == "STUDENT"

    # Also recover pre-upgrade accounts that lack a username lookup key.
    user = portal.portal_repo.get("user", ids["studentId"])
    portal.portal_repo.store.set(portal.portal_repo._username_key("student1"), {"deleted": True})
    recovered = TestClient(portal.main.app)
    assert login(recovered, "student1", "Student@12345")["role"] == "STUDENT"
    assert user["username"] == "student1"


def test_password_reset_unlocks_student(portal):
    seed(portal)
    student = TestClient(portal.main.app)
    for _ in range(5):
        bad = student.post("/portal/api/auth/login", json={
            "username": "student1", "password": "WrongPassword",
        })
        assert bad.status_code == 401
    locked = student.post("/portal/api/auth/login", json={
        "username": "student1", "password": "Student@12345",
    })
    assert locked.status_code == 423
    assert "minute(s)" in locked.json()["detail"]

    admin = TestClient(portal.main.app)
    login(admin, "admin", "Admin@67890")
    user = portal.portal_repo.find_user_by_username("student1")
    reset = admin.post(f"/portal/api/admin/users/{user['userId']}/password-reset")
    assert reset.status_code == 200
    temp = reset.json()["temporaryPassword"]

    unlocked = TestClient(portal.main.app)
    result = login(unlocked, "student1", temp)
    assert result["mustChangePassword"] is True
    changed = unlocked.post("/portal/api/auth/password", json={
        "currentPassword": temp, "newPassword": "Student@67890",
    })
    assert changed.status_code == 200
    assert unlocked.get("/portal/student").status_code == 200


def test_bulk_import_returns_usable_credentials(portal):
    seed(portal)
    admin = TestClient(portal.main.app)
    login(admin, "admin", "Admin@67890")
    response = admin.post("/portal/api/admin/users/bulk-import", json={"students": [
        {"username": "bulk_alice", "displayName": "Bulk Alice", "batch": "2026B", "role": "STUDENT"},
        {"username": "bulk_bob", "displayName": "Bulk Bob", "batch": "2026B"},
        {"username": "bulk_bob", "displayName": "Duplicate Bob", "batch": "2026B"},
    ]})
    assert response.status_code == 200, response.text
    created = response.json()["created"]
    assert len(created) == 2
    assert len(response.json()["errors"]) == 1
    student = TestClient(portal.main.app)
    for row in created:
        result = login(student, row["user"]["username"], row["temporaryPassword"])
        assert result["mustChangePassword"] is True


def test_bootstrap_admin_is_deterministic(portal):
    portal_security = sys.modules["portal.security"]
    portal_security.bootstrap_admin()
    admins = [u for u in portal.portal_repo.list_users()
              if u["username"] == "admin" and u.get("role") == "ADMIN"]
    assert len(admins) == 1
    assert admins[0]["userId"] == portal_security.BOOTSTRAP_ADMIN_ID
