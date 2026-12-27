"""Evidence capture, autosave, submission and export services.

All capture points reuse the live workspace: ``export_lab()`` supplies the
original editable project, ``topology()`` supplies IDs/types/links, and
``CLISession.execute()`` output is recorded by the API layer.  Nothing here
re-implements the simulator.
"""

from __future__ import annotations

import base64
import json
import uuid
import zipfile
from io import BytesIO
from typing import Any

from ..workspace import Workspace
from .render import decode_png_base64, encode_png_base64, render_topology_png
from .report import build_consolidated_pdf, build_question_pdf
from .store import (ExamError, ExamRepository, b64, session_expired, sha256_bytes,
                    sha256_json, utc_now)


def _device_summary(devices: list[dict], positions: dict) -> list[dict]:
    out = []
    for d in devices:
        name = str(d.get("name", ""))
        out.append({
            "deviceId": name,
            "name": name,
            "hostname": str(d.get("hostname") or name),
            "kind": str(d.get("kind") or "device"),
            "profileId": d.get("profile_id"),
            "model": d.get("model"),
            "displayName": d.get("display_name"),
            "position": positions.get(name) or d.get("position") or {"x": 0, "y": 0},
            "poweredOn": bool(d.get("powered_on", True)),
            "interfaces": [
                {
                    "name": i.get("name"),
                    "ip": i.get("ip"),
                    "prefix": i.get("prefix"),
                    "ipv6": i.get("ipv6"),
                    "enabled": bool(i.get("enabled")),
                    "up": bool(i.get("up")),
                    "connected": bool(i.get("connected")),
                    "mode": i.get("mode"),
                    "vlan": i.get("vlan"),
                }
                for i in (d.get("interfaces") or []) if isinstance(i, dict)
            ],
        })
    return out


def _connection_summary(links: list[dict]) -> list[dict]:
    out = []
    for ln in links:
        a = ln.get("a") or ln.get("source") or {}
        b = ln.get("b") or ln.get("destination") or {}
        out.append({
            "id": ln.get("id"),
            "sourceDevice": str(a.get("device") or a.get("deviceId") or ""),
            "sourceInterface": str(a.get("interface") or a.get("interfaceId") or ""),
            "destinationDevice": str(b.get("device") or b.get("deviceId") or ""),
            "destinationInterface": str(b.get("interface") or b.get("interfaceId") or ""),
            "cableType": str(ln.get("cable_type") or ln.get("cableType") or "copper-straight"),
            "up": bool(ln.get("up")),
            "physicalUp": bool(ln.get("physical_up", True)),
            "status": str(ln.get("status") or ("up" if ln.get("up") else "down")),
        })
    return out


def _png_bytes(snapshot: dict[str, Any], w: Workspace) -> bytes:
    png = decode_png_base64(snapshot.get("pngBase64"))
    if png:
        return png
    topology = snapshot.get("topology") or w.topology()
    return render_topology_png(topology)


def capture_snapshot(repo: ExamRepository, session: dict, w: Workspace, *,
                     trigger: str, png_base64: str | None = None,
                     question_id: str | None = None) -> dict:
    """Capture a new immutable version of the current topology into the draft."""
    question_id = question_id or session["questionIds"][session["currentIndex"]]
    draft = repo.get_draft(session, question_id)
    with w.lock:
        topology = w.topology()
        project = w.export_lab()
        positions = {d["name"]: d.get("position") or {"x": 0, "y": 0}
                     for d in topology.get("devices", [])}
    devices = _device_summary(topology.get("devices", []), positions)
    connections = _connection_summary(topology.get("links", []))
    png = decode_png_base64(png_base64)
    if png is None:
        png = render_topology_png(topology)

    snapshot = {
        "version": len(draft.get("snapshots") or []) + 1,
        "snapshotId": uuid.uuid4().hex,
        "examId": session["examId"],
        "questionId": question_id,
        "studentId": session["studentId"],
        "workspaceId": session.get("workspaceId", ""),
        "capturedAt": utc_now(),
        "trigger": trigger,
        "devices": devices,
        "connections": connections,
        "project": project,
        "topology": topology,
        "pngBase64": encode_png_base64(png),
        "pngSha256": sha256_bytes(png),
        "evidenceSha256": sha256_json({"devices": devices, "connections": connections, "project": project}),
    }
    draft.setdefault("snapshots", []).append(snapshot)
    draft["status"] = "draft"
    draft["savedAt"] = snapshot["capturedAt"]
    repo.save_draft(session, question_id, draft)
    session["lastSnapshotAt"] = snapshot["capturedAt"]
    session["lastSaveAt"] = snapshot["capturedAt"]
    repo.save_session(session)
    return snapshot


def record_command(repo: ExamRepository, w: Workspace, *, device_name: str,
                   command: str, output: str, prompt: str,
                   request_id: str | None = None, source: str = "cli",
                   session_token: str | None = None) -> dict | None:
    """Record a command that was really executed by ``CLISession.execute``.

    Help requests, blank lines and failed commands are deliberately excluded:
    evidence contains successfully submitted commands only.
    """
    stripped = str(command or "").strip()
    if not stripped or "?" in stripped or str(output or "").strip().startswith("%"):
        return None
    dev = w.net.devices.get(device_name)
    kind = getattr(dev, "kind", "device")
    with w.lock:
        hist = w.command_history.setdefault(device_name, [])
        seen = {e.get("requestId") for e in hist if e.get("requestId")}
        if request_id and request_id in seen:
            return next(e for e in hist if e.get("requestId") == request_id)
        entry = {
            "sequence": len(hist) + 1,
            "deviceId": device_name,
            "deviceName": device_name,
            "deviceKind": kind,
            "command": stripped,
            "output": str(output or ""),
            "prompt": str(prompt or ""),
            "success": True,
            "timestamp": utc_now(),
            "requestId": request_id,
            "source": source,
        }
        hist.append(entry)

    if session_token:
        try:
            session = repo.get_session(session_token)
            if session.get("status") == "active" and not session_expired(session):
                qid = session["questionIds"][session["currentIndex"]]
                draft = repo.get_draft(session, qid)
                seen = set(draft.get("seenRequestIds") or [])
                if not (request_id and request_id in seen):
                    device_hist = draft.setdefault("commandHistories", {}).setdefault(device_name, {
                        "deviceId": device_name,
                        "deviceName": device_name,
                        "deviceKind": kind,
                        "historyName": f"{device_name}_Command_History",
                        "commands": [],
                    })
                    device_hist["commands"].append(dict(entry))
                    draft["lastSequence"] = max(int(draft.get("lastSequence") or 0), entry["sequence"])
                    if request_id:
                        seen.add(request_id)
                        draft["seenRequestIds"] = list(seen)[-500:]
                    repo.save_draft(session, qid, draft)
        except ExamError:
            # A missing/expired exam token must not break normal CLI operation.
            pass
    return entry


def normalized_histories(draft: dict, snapshot: dict | None = None) -> dict[str, dict]:
    """All router/switch histories, including devices with no commands."""
    histories = {
        name: dict(h) for name, h in (draft.get("commandHistories") or {}).items()
        if isinstance(h, dict)
    }
    for dev in (snapshot or {}).get("devices", []):
        if dev.get("kind") not in ("router", "switch"):
            continue
        name = str(dev.get("name") or "")
        histories.setdefault(name, {
            "deviceId": name,
            "deviceName": name,
            "deviceKind": dev.get("kind"),
            "historyName": f"{name}_Command_History",
            "commands": [],
        })
    return histories


def report_data(repo: ExamRepository, exam: dict, session: dict, question: dict,
                draft: dict, submission: dict | None = None) -> dict:
    snapshots = draft.get("snapshots") or []
    latest = snapshots[-1] if snapshots else {}
    png = _png_bytes(latest, Workspace())
    histories = normalized_histories(draft, latest)
    integrity = (submission or {}).get("integrity") or {
        "evidenceSha256": sha256_json({
            "snapshots": snapshots,
            "commandHistories": histories,
        }),
        "topologySha256": latest.get("evidenceSha256", ""),
        "pngSha256": sha256_bytes(png),
    }
    return {
        "examId": session["examId"],
        "examTitle": exam.get("title") or exam.get("examId"),
        "courseId": session.get("courseId") or exam.get("courseId", ""),
        "studentId": session["studentId"],
        "studentName": session.get("studentName") or session["studentId"],
        "questionId": question.get("questionId"),
        "questionNumber": (session.get("questionIds") or []).index(question.get("questionId")) + 1
        if question.get("questionId") in (session.get("questionIds") or []) else 1,
        "questionTitle": question.get("title") or question.get("questionId"),
        "questionInstructions": question.get("instructions") or "",
        "assignedTopologyName": str((question.get("assignedTopology") or {}).get("name") or ""),
        "submittedAt": (submission or {}).get("submittedAt") or utc_now(),
        "pngBase64": encode_png_base64(png),
        "snapshots": snapshots,
        "commandHistories": histories,
        "integrity": integrity,
    }


def finalize_question(repo: ExamRepository, exam: dict, session: dict, question: dict,
                      w: Workspace, *, trigger: str, png_base64: str | None = None) -> dict:
    qid = question["questionId"]
    if qid in session.get("submittedQuestions", []):
        raise ExamError(409, f"question {qid} is already submitted and locked")
    snapshot = capture_snapshot(repo, session, w, trigger=trigger,
                                png_base64=png_base64, question_id=qid)
    draft = repo.get_draft(session, qid)
    data = report_data(repo, exam, session, question, draft)
    pdf = build_question_pdf(data)
    histories = data["commandHistories"]
    submitted_at = utc_now()
    manifest = {
        "topologySha256": snapshot.get("evidenceSha256", ""),
        "pngSha256": snapshot.get("pngSha256", ""),
        "commandLogSha256": sha256_json(histories),
        "pdfSha256": sha256_bytes(pdf),
        "snapshotCount": len(draft.get("snapshots") or []),
        "commandCount": sum(len(h.get("commands", [])) for h in histories.values()),
        "deviceCount": len(snapshot.get("devices", [])),
        "linkCount": len(snapshot.get("connections", [])),
    }
    record = {
        "examId": session["examId"],
        "studentId": session["studentId"],
        "studentName": session.get("studentName") or session["studentId"],
        "courseId": session.get("courseId") or exam.get("courseId", ""),
        "questionId": qid,
        "questionTitle": question.get("title") or qid,
        "questionInstructions": question.get("instructions") or "",
        "assignedTopology": question.get("assignedTopology") or {},
        "trigger": trigger,
        "submittedAt": submitted_at,
        "snapshots": draft.get("snapshots") or [],
        "commandHistories": histories,
        "pdfBase64": b64(pdf),
        "pdfSha256": sha256_bytes(pdf),
        "manifest": manifest,
        "integrity": {
            "evidenceSha256": data["integrity"]["evidenceSha256"],
            **manifest,
        },
    }
    saved = repo.append_submission(session["examId"], session["studentId"], qid, record)
    session.setdefault("submittedQuestions", []).append(qid)
    session["currentIndex"] = min(session["currentIndex"] + 1, len(session["questionIds"]))
    session["updatedAt"] = utc_now()
    session["lastSaveAt"] = submitted_at
    repo.save_session(session)
    return saved


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in str(name))[:80]


def build_package(repo: ExamRepository, exam: dict, session: dict) -> tuple[bytes, bytes, list[dict]]:
    """Build the consolidated PDF and ZIP from immutable submission versions."""
    records: list[dict] = []
    for qid in session.get("questionIds", []):
        record = repo.find_submission(session["examId"], session["studentId"], qid)
        if record:
            records.append(record)
    consolidated = build_consolidated_pdf(
        {
            "examId": session["examId"],
            "title": exam.get("title") or session["examId"],
            "studentId": session["studentId"],
            "studentName": session.get("studentName"),
            "courseId": session.get("courseId") or exam.get("courseId"),
        },
        [
            dict(r, questionNumber=i)
            for i, r in enumerate(records, 1)
        ],
    )
    manifest: dict[str, Any] = {
        "examId": session["examId"],
        "studentId": session["studentId"],
        "studentName": session.get("studentName"),
        "courseId": session.get("courseId"),
        "generatedAt": utc_now(),
        "questions": [
            {
                "questionId": r.get("questionId"),
                "version": r.get("version"),
                "submittedAt": r.get("submittedAt"),
                "integrity": r.get("integrity"),
            }
            for r in records
        ],
        "consolidatedPdfSha256": sha256_bytes(consolidated),
    }
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        z.writestr("exam.json", json.dumps({k: v for k, v in exam.items()
                                             if k not in ("facultyKeyHash", "accessCodeHash")},
                                           indent=2, ensure_ascii=False))
        z.writestr("reports/exam_consolidated.pdf", consolidated)
        for r in records:
            qid = _safe(r.get("questionId", "question"))
            snap = (r.get("snapshots") or [{}])[-1]
            z.writestr(f"topology/{qid}.netlab.json", json.dumps(snap.get("project") or {}, indent=2, ensure_ascii=False))
            z.writestr(f"topology/{qid}.topology.json", json.dumps(snap.get("topology") or {}, indent=2, ensure_ascii=False))
            z.writestr(f"commands/{qid}_command_history.json",
                       json.dumps(r.get("commandHistories") or {}, indent=2, ensure_ascii=False))
            png = decode_png_base64(snap.get("pngBase64")) or b""
            z.writestr(f"screenshots/{qid}.png", png)
            z.writestr(f"reports/{qid}.pdf", base64.b64decode(r.get("pdfBase64") or ""))
    return buf.getvalue(), consolidated, records


def finalize_exam(repo: ExamRepository, exam: dict, session: dict, w: Workspace,
                  *, trigger: str = "final_submit") -> dict:
    """Finalize every remaining question, then package the whole exam."""
    remaining = [q for q in exam.get("questions", [])
                 if q.get("questionId") not in session.get("submittedQuestions", [])]
    for question in remaining:
        # Work on the draft for that question; the current workspace supplies
        # the final topology capture for questions reached at final submit.
        try:
            repo.get_draft(session, question["questionId"])
        except ExamError:
            continue
        finalize_question(repo, exam, session, question, w, trigger=trigger)
    zip_bytes, _consolidated, records = build_package(repo, exam, session)
    session["status"] = "completed"
    session["completedAt"] = utc_now()
    session["updatedAt"] = session["completedAt"]
    repo.save_session(session)
    return {
        "status": "completed",
        "completedAt": session["completedAt"],
        "questionsFinalized": len(records),
        "zipBase64": b64(zip_bytes),
        "zipSha256": sha256_bytes(zip_bytes),
        "consolidatedSha256": sha256_bytes(_consolidated),
    }


def verify_submission(record: dict) -> dict:
    """Recompute hashes and flag any mismatch in a finalized record."""
    checks: dict[str, bool] = {}
    snap = (record.get("snapshots") or [{}])[-1]
    png = decode_png_base64(snap.get("pngBase64")) or b""
    checks["png"] = bool(png) and sha256_bytes(png) == (snap.get("pngSha256") or "")
    checks["topology"] = sha256_json({
        "devices": snap.get("devices", []),
        "connections": snap.get("connections", []),
        "project": snap.get("project") or {},
    }) == (snap.get("evidenceSha256") or "")
    checks["commandLog"] = sha256_json(record.get("commandHistories") or {}) == (
        ((record.get("manifest") or {}).get("commandLogSha256")) or "")
    checks["pdf"] = sha256_bytes(base64.b64decode(record.get("pdfBase64") or "")) == (
        record.get("pdfSha256") or "")
    return {"valid": all(checks.values()), "checks": checks}
