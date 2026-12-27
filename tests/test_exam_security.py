"""Security rules for portal examinations: assignment, answer keys, time limits,
unpublished marks and workspace ownership."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from test_portal import (at, enrolled, exam_payload, login, portal, published_exam,  # noqa: F401
                         seed, start_exam)

API = "/portal/api/student/exams"


def publish(faculty, payload):
    created = faculty.post("/portal/api/faculty/exams", json={**payload, "allowUpdate": True})
    assert created.status_code == 200, created.text
    done = faculty.post(f"/portal/api/faculty/exams/{payload['examId']}/publish")
    assert done.status_code == 200, done.text


def expire(portal, ids, exam_id="EX-PORTAL"):
    """Move the deadline of a running session into the past."""
    session = portal.portal_repo.get("exam-session", f"{exam_id}:{ids['studentId']}")
    session["expiresAt"] = at(minutes=-5)
    portal.portal_repo.put("exam-session", f"{exam_id}:{ids['studentId']}", session)
    legacy = portal.exam_repo.get_session(session["legacyToken"])
    legacy["expiresAt"] = session["expiresAt"]
    portal.exam_repo.save_session(legacy)


def exam_headers(started):
    return {"x-workspace": started["simulator"]["workspaceId"],
            "x-netlab-exam-token": started["simulator"]["token"]}


def add_router(client, headers, name="R1"):
    return client.post("/api/devices", json={"kind": "router", "name": name}, headers=headers)


# ------------------------------------------------------------------ answer keys
def test_students_never_receive_answer_keys(portal):
    ids = seed(portal)
    faculty, student = enrolled(portal, ids)
    payload = exam_payload(ids, security={"allowedIps": [], "allowedCidrs": [], "maxAttempts": 1})
    payload["questions"][0].update(
        expectedConfigurations=["SECRET-config"], markingRubric=[{"item": "SECRET-rubric"}],
        automatedChecks=[{"type": "SECRET-check"}],
        expectedTopology={"name": "SECRET-topology", "devices": [{"name": "SECRET-R9"}]})
    publish(faculty, payload)

    listing = student.get(API)
    summary = student.get("/portal/api/student/summary")
    started = student.post(f"{API}/EX-PORTAL/start", json={})
    headers = exam_headers(started.json())
    topology = student.get("/api/exam/session/topology/Q1", headers=headers)
    session = student.get("/api/exam/session", headers=headers)
    for response in (listing, summary, started, topology, session):
        assert response.status_code == 200, response.text
        assert "SECRET" not in response.text
    # Question text stays hidden until the exam is started; classmates always.
    assert "questions" not in listing.json()["exams"][0]
    assert listing.json()["exams"][0]["questionCount"] == 2
    assert ids["studentId"] not in listing.text
    assert started.json()["exam"]["questions"][0]["title"] == "Device connectivity"
    # Faculty still see the complete definition.
    assert "SECRET-rubric" in faculty.get("/portal/api/faculty/exams/EX-PORTAL").text


def test_starting_topology_is_still_delivered(portal):
    ids = seed(portal)
    faculty, student = enrolled(portal, ids)
    payload = exam_payload(ids)
    payload["simulator"]["initialTopology"] = {"devices": [{"kind": "router", "name": "START-R1"}]}
    publish(faculty, payload)
    headers = exam_headers(start_exam(student))
    assert "START-R1" in student.get("/api/exam/session/topology/Q1", headers=headers).text


# ------------------------------------------------------------------- assignment
@pytest.mark.parametrize("assignment,allowed", [
    ({"mode": "course", "courseIds": ["crs_other"]}, False),
    ({"mode": "individual", "studentIds": ["STU-someone-else"]}, False),
    ({"mode": "batch", "batches": ["1999Z"]}, False),
    ({}, False),
    ({"mode": "all"}, True),
    ({"mode": "batch", "batches": ["2026A"]}, True),
    ({"mode": "course"}, True),  # falls back to the exam's own course
])
def test_only_assigned_students_can_see_and_start(portal, assignment, allowed):
    ids = seed(portal)
    faculty, student = enrolled(portal, ids)
    publish(faculty, {**exam_payload(ids), "assignment": assignment})
    listed = [e["examId"] for e in student.get(API).json()["exams"]]
    assert ("EX-PORTAL" in listed) is allowed
    assert student.post(f"{API}/EX-PORTAL/start", json={}).status_code == (200 if allowed else 403)


def test_student_enrolled_after_publishing_can_start(portal):
    ids = seed(portal)
    published_exam(portal, ids)
    portal.client.post("/portal/api/admin/users/students", json={
        "username": "late1", "displayName": "Late Student", "role": "STUDENT",
        "password": "Student@12345", "courses": [ids["courseId"]]})
    late = TestClient(portal.main.app)
    login(late, "late1", "Student@12345")
    assert late.post(f"{API}/EX-PORTAL/start", json={}).status_code == 200


# ------------------------------------------------------------------ time limits
@pytest.mark.parametrize("starts,ends,state", [
    ({"hours": 1}, {"hours": 2}, "upcoming"),
    ({"hours": -2}, {"hours": -1}, "closed"),
])
def test_exam_cannot_start_outside_its_window(portal, starts, ends, state):
    ids = seed(portal)
    faculty, student = enrolled(portal, ids)
    publish(faculty, {**exam_payload(ids), "startsAt": at(**starts), "endsAt": at(**ends)})
    assert student.get(API).json()["exams"][0]["availability"] == state
    assert student.post(f"{API}/EX-PORTAL/start", json={}).status_code == 403


def test_old_exam_without_time_zone_is_refused_only_when_surely_closed(portal):
    ids = seed(portal)
    faculty, student = enrolled(portal, ids)
    today = datetime.now(timezone.utc).date()
    for exam_id, day, status in (("EX-OLD", today - timedelta(days=5), 403),
                                 ("EX-FAR", today + timedelta(days=5), 403),
                                 ("EX-NOW", today, 200)):
        publish(faculty, {**exam_payload(ids, exam_id), "startsAt": "", "endsAt": "",
                          "examDate": day.isoformat(), "startTime": "00:00", "endTime": "23:59"})
        assert student.post(f"{API}/{exam_id}/start", json={}).status_code == status, exam_id


def test_session_ends_with_the_exam_window(portal):
    ids = seed(portal)
    faculty, student = enrolled(portal, ids)
    publish(faculty, {**exam_payload(ids), "endsAt": at(minutes=10)})  # duration is 60 minutes
    expires = datetime.fromisoformat(start_exam(student)["session"]["expiresAt"])
    assert expires <= datetime.now(timezone.utc) + timedelta(minutes=10)


@pytest.mark.parametrize("change", [{"endsAt": "nonsense"}, {"endsAt": "2026-12-20T10:00"},
                                    {"startsAt": at(hours=2), "endsAt": at(hours=1)}])
def test_invalid_exam_times_are_rejected(portal, change):
    ids = seed(portal)
    faculty, _ = enrolled(portal, ids)
    bad = faculty.post("/portal/api/faculty/exams", json={**exam_payload(ids), **change})
    assert bad.status_code == 400


def test_nothing_can_be_changed_after_the_deadline(portal):
    ids = seed(portal)
    _, student, _ = published_exam(portal, ids)
    started = start_exam(student)
    headers = exam_headers(started)
    assert add_router(student, headers).status_code == 200
    expire(portal, ids)

    assert add_router(student, headers, "R2").status_code == 403
    assert student.post("/api/cli", json={"device": "R1", "command": "enable"},
                        headers=headers).status_code == 403
    for route, body in (("save", {}), ("snapshot", {}), ("submit", {}), ("preview-pdf", {}),
                        ("command", {"device": "R1", "command": "enable"})):
        late = student.post(f"/api/exam/session/{route}", json=body, headers=headers)
        assert late.status_code == 403, route
    # Leaving the token out, or using another workspace, must not reopen it.
    assert add_router(student, {"x-workspace": headers["x-workspace"]}, "R3").status_code == 403
    # The work done in time can still be handed in.
    final = student.post("/api/exam/session/final", json={}, headers=headers)
    assert final.status_code == 200, final.text
    record = portal.exam_repo.find_submission("EX-PORTAL", ids["studentId"], "Q1")
    assert record["trigger"] == "time_expired"
    assert [d["name"] for d in record["snapshots"][-1]["devices"]] == ["R1"]


def test_expired_work_reaches_faculty_when_the_student_left(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    assert add_router(student, exam_headers(start_exam(student))).status_code == 200
    expire(portal, ids)
    data = faculty.get("/portal/api/faculty/exams/EX-PORTAL/submissions").json()
    assert {s["questionId"] for s in data["submissions"]} == {"Q1", "Q2"}
    assert data["pendingFinalization"] == 0
    again = student.post(f"{API}/EX-PORTAL/start", json={})
    assert again.status_code == 403


def test_auto_submit_can_be_turned_off(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(
        portal, ids, security={"maxAttempts": 1, "autoSubmitOnExpiry": False})
    start_exam(student)
    expire(portal, ids)
    data = faculty.get("/portal/api/faculty/exams/EX-PORTAL/submissions").json()
    assert data["submissions"] == []
    assert student.post(f"{API}/EX-PORTAL/start", json={}).status_code == 403


# ---------------------------------------------------------------------- results
def test_marks_are_hidden_until_published(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    start_exam(student)
    base = f"/portal/api/faculty/exams/EX-PORTAL/student/{ids['studentId']}"
    faculty.post(f"{base}/questions/Q1/evaluate",
                 json={"marksAwarded": 17, "comments": "DRAFT-NOTE"})
    hidden = student.get(f"{API}/EX-PORTAL/results")
    assert hidden.json()["marksAwarded"] == 0
    assert hidden.json()["evaluations"] == []
    assert "DRAFT-NOTE" not in hidden.text
    faculty.post(f"{base}/publish-results")
    shown = student.get(f"{API}/EX-PORTAL/results").json()
    assert shown["marksAwarded"] == 17 and shown["published"] is True


# ------------------------------------------------------------ workspace ownership
def test_exam_workspace_is_private(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    started = start_exam(student)
    headers = exam_headers(started)
    workspace = headers["x-workspace"]
    assert ids["studentId"] not in workspace
    assert add_router(student, headers).status_code == 200

    stranger = TestClient(portal.main.app)
    for value in (workspace, workspace.upper(), "%70" + workspace[1:]):
        only = {"x-workspace": value}
        assert stranger.get("/api/topology", headers=only).status_code == 403
        assert stranger.delete("/api/devices/R1", headers=only).status_code == 403
        assert stranger.get("/api/capture/stream", params={"workspace": value}).status_code == 403
    wrong = {"x-workspace": workspace, "x-netlab-exam-token": "not-a-token"}
    assert stranger.get("/api/topology", headers=wrong).status_code == 403

    # Another signed-in student is refused as well.
    portal.client.post("/portal/api/admin/users/students", json={
        "username": "student2", "displayName": "Bob", "role": "STUDENT",
        "password": "Student@12345", "courses": [ids["courseId"]]})
    other = TestClient(portal.main.app)
    login(other, "student2", "Student@12345")
    assert other.get("/api/topology", headers={"x-workspace": workspace}).status_code == 403
    theirs = exam_headers(start_exam(other))
    mixed = {"x-workspace": workspace, "x-netlab-exam-token": theirs["x-netlab-exam-token"]}
    assert other.get("/api/topology", headers=mixed).status_code == 403

    # The owner keeps full use, including reads that cannot send the token.
    assert student.get("/api/topology", headers=headers).json()["devices"]
    assert student.get("/api/capture/stream", params={"workspace": workspace}).status_code == 200
    assert student.get("/api/capture.pcap", headers={"x-workspace": workspace}).status_code == 200


def test_normal_labs_stay_open(portal):
    lab = TestClient(portal.main.app)
    headers = {"x-workspace": "w-abc123"}
    assert add_router(lab, headers).status_code == 200
    assert lab.post("/api/cli", json={"device": "R1", "command": "enable"},
                    headers=headers).status_code == 200


def test_live_exam_token_is_not_shown_to_faculty(portal):
    ids = seed(portal)
    faculty, student, _ = published_exam(portal, ids)
    token = start_exam(student)["simulator"]["token"]
    assert token not in faculty.get("/portal/api/faculty/exams/EX-PORTAL/sessions").text
    assert token not in student.get("/portal/api/student/profile").text


def test_second_attempt_counts_once_and_starts_clean(portal):
    ids = seed(portal)
    _, student, _ = published_exam(portal, ids, security={"maxAttempts": 2})
    first = start_exam(student)
    add_router(student, exam_headers(first))
    expire(portal, ids)
    second = start_exam(student)
    assert second["session"]["attempt"] == 2
    assert second["simulator"]["workspaceId"] != first["simulator"]["workspaceId"]
    assert student.get("/api/topology", headers=exam_headers(second)).json()["devices"] == []
