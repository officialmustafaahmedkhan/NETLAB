"""End-to-end tests for the automatic examination evidence system."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import main
from app.exam import api as exam_api
from app.exam.evidence import record_command
from app.exam.store import ExamRepository
from app.storage import StateStore
from app.workspace import WorkspaceStore

FACULTY = "faculty-secret"
ACCESS = "student-code"


@pytest.fixture()
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("NETLAB_STATE_DIR", str(tmp_path))
    state = StateStore()
    repo = ExamRepository(state)
    monkeypatch.setattr(exam_api, "repo", repo)
    ws_store = WorkspaceStore()
    monkeypatch.setattr(main, "store", ws_store)
    with TestClient(main.app) as client:
        yield client, repo, ws_store, str(tmp_path)


def exam_body(questions=None, students=None):
    return {
        "examId": "EX-1",
        "title": "CCNA Practical",
        "courseId": "CS-220",
        "accessCode": ACCESS,
        "questions": questions or [
            {"questionId": "Q1", "title": "Connectivity", "instructions": "Verify PC1 can reach PC2.",
             "assignedTopology": {"name": "two-hosts", "devices": []}},
            {"questionId": "Q2", "title": "Routing", "instructions": "Configure R1 and R2.",
             "assignedTopology": {"name": "two-routers", "devices": []}},
        ],
        "students": students or [
            {"studentId": "S1", "name": "Alice"},
            {"studentId": "S2", "name": "Bob"},
        ],
    }


def create_exam(c):
    r = c.post("/api/exam/definitions", json=exam_body(),
               headers={"x-faculty-key": FACULTY})
    assert r.status_code == 200, r.text
    assert "facultyKeyHash" not in r.json()
    assert "accessCodeHash" not in r.json()
    return r.json()


def join(c, sid="S1", name="Alice", wid="w1", code=ACCESS):
    r = c.post("/api/exam/sessions", json={
        "examId": "EX-1", "studentId": sid, "studentName": name, "accessCode": code,
    }, headers={"x-workspace": wid})
    assert r.status_code == 200, r.text
    return r.json()


def headers(token, wid="w1", rid=None):
    h = {"x-workspace": wid, "x-netlab-exam-token": token}
    if rid:
        h["x-request-id"] = rid
    return h


def add_device(c, h, kind, name, x=100, y=100):
    r = c.post("/api/devices", json={"kind": kind, "name": name, "x": x, "y": y}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def cli(c, h, device, command, rid=None):
    return c.post("/api/cli", json={"device": device, "command": command},
                  headers=headers(h["x-netlab-exam-token"], h["x-workspace"], rid))


def test_exam_join_ownership_and_isolation(lab):
    c, repo, _, _ = lab
    create_exam(c)

    bad_name = c.post("/api/exam/sessions", json={
        "examId": "EX-1", "studentId": "S1", "studentName": "Mallory", "accessCode": ACCESS})
    assert bad_name.status_code == 403
    bad_code = c.post("/api/exam/sessions", json={
        "examId": "EX-1", "studentId": "S2", "studentName": "Bob", "accessCode": "guess"})
    assert bad_code.status_code == 403
    unknown = c.post("/api/exam/sessions", json={
        "examId": "EX-1", "studentId": "S9", "studentName": "Eve", "accessCode": ACCESS})
    assert unknown.status_code == 403

    s1 = join(c, "S1", "Alice", "w1")
    s2 = join(c, "S2", "Bob", "w2")
    assert s1["studentId"] == "S1" and s2["studentId"] == "S2"

    add_device(c, headers(s1["token"], "w1"), "router", "R1")
    c.post("/api/exam/session/save", json={"trigger": "save"}, headers=headers(s1["token"], "w1"))

    # A student token cannot reach faculty endpoints or another workspace.
    assert c.get("/api/exam/faculty/exams",
                 headers={"x-faculty-key": s1["token"]}).json()["exams"] == []
    assert c.get("/api/exam/faculty/exams/EX-1/submissions",
                 headers={"x-faculty-key": s1["token"]}).status_code == 403
    # Each token resolves only to its own session.
    assert c.get("/api/exam/session", headers=headers(s2["token"], "w2")).json()["studentId"] == "S2"
    ev2 = c.get("/api/exam/session/evidence", headers=headers(s2["token"], "w2")).json()
    assert ev2["snapshotCount"] == 0
    ev1 = c.get("/api/exam/session/evidence", headers=headers(s1["token"], "w1")).json()
    assert ev1["snapshotCount"] == 1
    # A question outside the exam is rejected.
    r = c.get("/api/exam/session/topology/Q9", headers=headers(s1["token"], "w1"))
    assert r.status_code == 403


def test_multi_device_command_logging_and_refresh_recovery(lab, monkeypatch):
    c, repo, ws_store, state_dir = lab
    create_exam(c)
    session = join(c)
    h = headers(session["token"], "w1")

    for kind, name in [("router", "R1"), ("router", "R2"), ("switch", "SW1"), ("switch", "SW2")]:
        add_device(c, h, kind, name)

    commands = [
        ("R1", "enable"), ("R1", "show ip interface brief"),
        ("SW1", "enable"), ("SW1", "show version"),
        ("R2", "enable"), ("R2", "show running-config"),
        ("SW2", "enable"), ("SW2", "show vlan"),
    ]
    for i, (dev, cmd) in enumerate(commands):
        r = cli(c, h, dev, cmd, rid=f"multi-{i}")
        assert r.status_code == 200, r.text

    # Failures and help are not evidence.
    assert cli(c, h, "R1", "not-a-real-command").json()["output"].startswith("%")
    assert cli(c, h, "R1", "?").status_code == 200

    ev = c.get("/api/exam/session/evidence", headers=headers(session["token"], "w1")).json()
    hists = ev["commandHistories"]
    assert set(hists) == {"R1", "R2", "SW1", "SW2"}
    assert hists["R1"]["historyName"] == "R1_Command_History"
    assert [hists[d]["commandCount"] for d in ("R1", "R2", "SW1", "SW2")] == [2, 2, 2, 2]

    draft = repo.get_draft(repo.get_session(session["token"]), "Q1")
    r1 = draft["commandHistories"]["R1"]["commands"]
    assert [x["command"] for x in r1] == ["enable", "show ip interface brief"]
    assert [x["sequence"] for x in r1] == [1, 2]
    assert all(datetime.fromisoformat(x["timestamp"]) for x in r1)
    assert all(x["success"] for x in r1)

    # Simulate browser refresh / new server instance: rebuild store from disk.
    restored = WorkspaceStore()
    monkeypatch.setattr(main, "store", restored)
    assert c.get("/api/topology", headers={"x-workspace": "w1"}).json()["devices"]
    saved = restored.get("w1").command_history
    assert set(saved) == {"R1", "R2", "SW1", "SW2"}
    assert [x["command"] for x in saved["SW1"]] == ["enable", "show version"]

    # Duplicate request IDs do not execute or log twice.
    before = len(saved["R1"])
    r = cli(c, headers(session["token"], "w1"), "R1", "enable", rid="multi-0")
    assert r.json().get("cached") is True
    assert len(restored.get("w1").command_history["R1"]) == before


def test_save_preview_submit_final_and_package(lab):
    c, repo, _, _ = lab
    create_exam(c)
    session = join(c)
    h = headers(session["token"], "w1")
    add_device(c, h, "router", "R1")
    cli(c, h, "R1", "enable", rid="flow-1")
    cli(c, h, "R1", "show ip interface brief", rid="flow-2")

    for trigger in ("save", "topology_change"):
        r = c.post("/api/exam/session/save", json={"trigger": trigger}, headers=h)
        assert r.status_code == 200, r.text
    versions = [s["version"] for s in repo.get_draft(repo.get_session(session["token"]), "Q1")["snapshots"]]
    assert versions == [1, 2]
    assert {s["trigger"] for s in repo.get_draft(repo.get_session(session["token"]), "Q1")["snapshots"]} == {"save", "topology_change"}

    snap = repo.get_draft(repo.get_session(session["token"]), "Q1")["snapshots"][-1]
    assert snap["devices"][0]["deviceId"] == "R1"
    assert snap["devices"][0]["kind"] == "router"
    assert snap["pngBase64"].startswith("data:image/png;base64,")
    assert hashlib.sha256(base64.b64decode(snap["pngBase64"].split(",", 1)[1])).hexdigest() == snap["pngSha256"]

    preview = c.post("/api/exam/session/preview-pdf", json={}, headers=h)
    assert preview.status_code == 200
    assert preview.content.startswith(b"%PDF")

    submitted = c.post("/api/exam/session/submit", json={}, headers=h)
    assert submitted.status_code == 200, submitted.text
    body = submitted.json()
    assert body["questionId"] == "Q1" and body["version"] == 1
    assert len(body["pdfSha256"]) == 64

    # Finalized records are immutable and locked.
    assert c.post("/api/exam/session/submit", json={}, headers=h).status_code == 409
    assert len(repo.submissions("EX-1", "S1", "Q1")) == 1

    # Commands after submit belong to Q2, not the locked Q1.
    cli(c, headers(session["token"], "w1"), "R1", "configure terminal", rid="flow-3")
    q1 = repo.submissions("EX-1", "S1", "Q1")[0]
    q1_count = sum(len(v["commands"]) for v in q1["commandHistories"].values())
    assert q1_count == 2

    final = c.post("/api/exam/session/final", json={}, headers=h)
    assert final.status_code == 200, final.text
    result = final.json()
    assert result["status"] == "completed"
    assert result["questionsFinalized"] == 2
    assert c.get("/api/exam/session", headers=h).json()["status"] == "completed"
    assert c.post("/api/exam/session/final", json={}, headers=h).status_code == 409

    pkg = io.BytesIO(base64.b64decode(result["zipBase64"]))
    with zipfile.ZipFile(pkg) as z:
        names = set(z.namelist())
        assert "manifest.json" in names
        assert "reports/exam_consolidated.pdf" in names
        assert "topology/Q1.netlab.json" in names
        assert "topology/Q2.netlab.json" in names
        assert "screenshots/Q1.png" in names
        assert "commands/Q1_command_history.json" in names
        assert "reports/Q1.pdf" in names
        assert z.read("reports/Q1.pdf").startswith(b"%PDF")
        manifest = json.loads(z.read("manifest.json"))
        assert len(manifest["questions"]) == 2
        for q in manifest["questions"]:
            assert len(q["integrity"]["evidenceSha256"]) == 64
        # Editable topology data is preserved in the original export format.
        project = json.loads(z.read("topology/Q1.netlab.json"))
        assert "devices" in project and "links" in project and "config" in project

    # Student PDF endpoint is scoped to the session token.
    pdf = c.get("/api/exam/session/submissions/Q1/pdf", headers=h)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


def test_large_command_history_pdf_is_complete(lab):
    c, repo, _, _ = lab
    create_exam(c)
    session = join(c)
    h = headers(session["token"], "w1")
    add_device(c, h, "router", "R1")

    for i in range(600):
        record_command(
            exam_api.repo, main.store.get("w1"),
            device_name="R1", command=f"ip route 10.{i // 256}.{i % 256}.0 255.255.255.0 192.0.2.1",
            output=f"Line {i}: " + ("x" * 130), prompt="R1(config)#",
            request_id=f"bulk-{i}", source="cli", session_token=session["token"],
        )

    from app.exam.report import question_story

    exam = repo.get_exam("EX-1")
    draft = repo.get_draft(repo.get_session(session["token"]), "Q1")
    data = __import__("app.exam.evidence", fromlist=["report_data"]).report_data(
        repo, exam, repo.get_session(session["token"]), exam["questions"][0], draft)
    story = question_story(data)
    text = "\n".join(
        getattr(f, "text", "") or "\n".join(getattr(f, "lines", []) or [])
        for f in story
    )
    assert "ip route 10.2.71.0 255.255.255.0 192.0.2.1" in text
    assert "Line 599:" in text
    assert text.count("ip route ") >= 600

    final = c.post("/api/exam/session/final", json={}, headers=h)
    assert final.status_code == 200, final.text
    record = repo.submissions("EX-1", "S1", "Q1")[0]
    count = sum(len(v["commands"]) for v in record["commandHistories"].values())
    assert count == 600
    assert len(base64.b64decode(record["pdfBase64"])) > 40_000
    assert base64.b64decode(record["pdfBase64"]).startswith(b"%PDF")


def test_faculty_viewer_and_integrity(lab):
    c, repo, _, _ = lab
    create_exam(c)
    session = join(c)
    h = headers(session["token"], "w1")
    add_device(c, h, "switch", "SW1")
    cli(c, h, "SW1", "enable", rid="fac-1")
    c.post("/api/exam/session/final", json={}, headers=h)

    assert c.get("/api/exam/faculty/exams",
                 headers={"x-faculty-key": "wrong"}).json()["exams"] == []
    exams = c.get("/api/exam/faculty/exams", headers={"x-faculty-key": FACULTY})
    assert exams.status_code == 200 and exams.json()["exams"][0]["examId"] == "EX-1"

    listing = c.get("/api/exam/faculty/exams/EX-1/submissions",
                    headers={"x-faculty-key": FACULTY}).json()["submissions"]
    assert len(listing) == 2
    base = "/api/exam/faculty/exams/EX-1/students/S1/questions/Q1"
    fk = {"x-faculty-key": FACULTY}
    detail = c.get(base, headers=fk).json()
    assert "pdfBase64" not in detail
    assert detail["commandHistories"]["SW1"]["historyName"] == "SW1_Command_History"
    assert c.get(base + "/pdf", headers=fk).content.startswith(b"%PDF")
    topo = c.get(base + "/topology", headers=fk).json()
    assert "devices" in topo and "links" in topo
    assert c.get(base + "/screenshot", headers=fk).content.startswith(b"\x89PNG")
    cmds = c.get(base + "/commands", headers=fk).json()
    assert cmds["commandHistories"]["SW1"]["commands"][0]["command"] == "enable"
    verify = c.post(base + "/verify", json={}, headers=fk).json()
    assert verify["valid"] is True and all(verify["checks"].values())
    package = c.get("/api/exam/faculty/exams/EX-1/package?student_id=S1", headers=fk)
    assert package.status_code == 200 and package.content[:2] == b"PK"

    # Wrong faculty key cannot inspect another student's evidence.
    assert c.get("/api/exam/faculty/exams/EX-1/students/S2/questions/Q1/pdf",
                 headers={"x-faculty-key": "wrong"}).status_code == 403
