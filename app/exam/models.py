"""Typed evidence models for the examination submission system.

The project has no TypeScript build step, so these ``TypedDict`` definitions are
the typed interface contract shared by the API, persistence layer, PDF report
and faculty viewer.  They mirror the shapes produced by ``Workspace.topology()``
and ``Workspace.export_lab()``; no parallel simulator model is introduced.
"""

from __future__ import annotations

from typing import Any, TypedDict


class DeviceRef(TypedDict):
    """Identity of one simulator device, keyed by its unique workspace name."""

    deviceId: str
    name: str
    hostname: str
    kind: str
    profileId: str | None
    model: str | None
    displayName: str | None
    interfaces: list[dict[str, Any]]


class ConnectionRef(TypedDict):
    """One cable from ``Workspace.topology()`` in normalized form."""

    id: str | None
    sourceDevice: str
    sourceInterface: str
    destinationDevice: str
    destinationInterface: str
    cableType: str
    up: bool
    physicalUp: bool
    status: str


class CommandEntry(TypedDict):
    """A command actually executed by ``CLISession.execute``."""

    sequence: int
    deviceId: str
    deviceName: str
    deviceKind: str
    command: str
    output: str
    prompt: str
    success: bool
    timestamp: str
    requestId: str | None
    source: str


class TopologySnapshot(TypedDict, total=False):
    """A versioned, associated topology capture."""

    version: int
    snapshotId: str
    examId: str
    questionId: str
    studentId: str
    workspaceId: str
    capturedAt: str
    trigger: str
    devices: list[DeviceRef]
    connections: list[ConnectionRef]
    project: dict[str, Any]
    topology: dict[str, Any]
    pngBase64: str
    pngSha256: str
    evidenceSha256: str


class DeviceHistory(TypedDict):
    """Device-wise command history (e.g. ``R1_Command_History``)."""

    deviceId: str
    deviceName: str
    deviceKind: str
    historyName: str
    commands: list[CommandEntry]


class QuestionEvidence(TypedDict, total=False):
    """Independent evidence record for one question."""

    examId: str
    studentId: str
    questionId: str
    questionTitle: str
    workspaceId: str
    status: str  # draft | submitted
    savedAt: str | None
    updatedAt: str
    snapshots: list[TopologySnapshot]
    commandHistories: dict[str, DeviceHistory]
    lastSequence: int
    seenRequestIds: list[str]


class SubmissionRecord(TypedDict, total=False):
    """Immutable, versioned final evidence for one question."""

    submissionId: str
    version: int
    examId: str
    studentId: str
    studentName: str
    courseId: str
    questionId: str
    questionTitle: str
    questionInstructions: str
    assignedTopology: dict[str, Any]
    trigger: str
    submittedAt: str
    snapshots: list[TopologySnapshot]
    commandHistories: dict[str, DeviceHistory]
    pdfBase64: str
    pdfSha256: str
    manifest: dict[str, Any]
    integrity: dict[str, Any]


class ExamQuestion(TypedDict, total=False):
    questionId: str
    title: str
    instructions: str
    assignedTopology: dict[str, Any]
    points: int


class ExamDefinition(TypedDict, total=False):
    examId: str
    title: str
    courseId: str
    facultyKeyHash: str
    questions: list[ExamQuestion]
    students: list[dict[str, str]]
    createdAt: str
    updatedAt: str
    version: int


class ExamSession(TypedDict, total=False):
    token: str
    examId: str
    studentId: str
    studentName: str
    courseId: str
    workspaceId: str
    questionIds: list[str]
    currentIndex: int
    submittedQuestions: list[str]
    status: str  # active | completed
    joinedAt: str
    updatedAt: str
    completedAt: str | None
    lastSaveAt: str | None
    lastSnapshotAt: str | None
    offlineEvents: int
