"""Typed record shapes for the NETLAB institutional portal."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

Role = Literal["ADMIN", "FACULTY", "STUDENT"]
UserStatus = Literal["active", "inactive"]
ExamStatus = Literal["draft", "scheduled", "published", "active", "completed", "archived"]
SessionStatus = Literal["active", "disconnected", "submitted", "expired"]
AlertStatus = Literal["open", "acknowledged", "false_positive", "escalated", "resolved"]
Severity = Literal["INFO", "WARNING", "HIGH", "CRITICAL"]


class UserRecord(TypedDict, total=False):
    userId: str
    username: str
    displayName: str
    email: str
    role: Role
    status: UserStatus
    passwordHash: str
    mustChangePassword: bool
    departments: list[str]
    courses: list[str]
    permissions: list[str]
    createdAt: str
    updatedAt: str
    lastLoginAt: str | None
    failedLogins: int
    lockedUntil: str | None


class AuthSessionRecord(TypedDict, total=False):
    token: str
    userId: str
    role: Role
    createdAt: str
    expiresAt: str
    lastSeenAt: str
    ip: str
    userAgent: str
    active: bool
    revokedAt: str | None


class DepartmentRecord(TypedDict, total=False):
    departmentId: str
    name: str
    code: str
    description: str
    active: bool
    createdAt: str


class CourseRecord(TypedDict, total=False):
    courseId: str
    name: str
    code: str
    departmentId: str
    description: str
    active: bool
    createdAt: str


class EnrollmentRecord(TypedDict, total=False):
    courseId: str
    studentId: str
    batch: str
    enrolledAt: str
    active: bool


class ExamQuestionRecord(TypedDict, total=False):
    questionId: str
    number: int
    title: str
    description: str
    instructions: str
    marks: int
    timeAllocationMinutes: int | None
    category: str
    referenceImages: list[str]
    supportingDocuments: list[str]
    expectedTopology: dict[str, Any]
    requiredDevices: list[dict[str, Any]]
    expectedConfigurations: list[str]
    markingRubric: list[dict[str, Any]]
    automatedChecks: list[dict[str, Any]]


class SimulatorConfigRecord(TypedDict, total=False):
    routerModels: list[str]
    switchModels: list[str]
    endDevices: list[str]
    deviceQuantities: dict[str, int]
    initialTopology: dict[str, Any]
    initialConfigurations: dict[str, Any]
    availableInterfaces: list[str]
    requiredConnections: list[dict[str, Any]]
    permittedFeatures: list[str]


class SecurityConfigRecord(TypedDict, total=False):
    allowedIps: list[str]
    allowedCidrs: list[str]
    startRestrictions: dict[str, Any]
    maxAttempts: int
    oneActiveSession: bool
    deviceRegistration: bool
    fullscreenMonitoring: bool
    tabVisibilityMonitoring: bool
    reconnectPolicy: str
    autoSubmitOnExpiry: bool
    autosaveSeconds: int
    activityLogging: bool


class ExamRecord(TypedDict, total=False):
    examId: str
    title: str
    courseId: str
    subject: str
    description: str
    totalMarks: int
    examDate: str
    startTime: str
    endTime: str
    startsAt: str
    endsAt: str
    durationMinutes: int
    instructions: str
    facultyId: str
    facultyName: str
    departmentId: str
    status: ExamStatus
    version: int
    assignment: dict[str, Any]
    questions: list[ExamQuestionRecord]
    simulator: SimulatorConfigRecord
    security: SecurityConfigRecord
    legacyFacultyKey: str
    legacyAccessCode: str
    createdAt: str
    updatedAt: str
    publishedAt: str | None


class ExamSessionRecord(TypedDict, total=False):
    examId: str
    studentId: str
    studentName: str
    userId: str
    status: SessionStatus
    currentQuestionIndex: int
    submittedQuestions: list[str]
    startedAt: str
    lastActivityAt: str
    expiresAt: str
    attempt: int
    ip: str
    legacyToken: str
    workspaceId: str


class EventRecord(TypedDict, total=False):
    eventId: str
    sequence: int
    examId: str
    studentId: str
    questionId: str
    eventType: str
    serverTimestamp: str
    deviceId: str | None
    payload: dict[str, Any]
    source: str


class AlertRecord(TypedDict, total=False):
    alertId: str
    examId: str
    studentId: str
    questionId: str
    category: Literal["topology", "cli", "session"]
    rule: str
    severity: Severity
    status: AlertStatus
    title: str
    detail: str
    evidence: dict[str, Any]
    eventIds: list[str]
    createdAt: str
    updatedAt: str
    reviewedBy: str | None
    notes: list[dict[str, Any]]


class EvaluationRecord(TypedDict, total=False):
    examId: str
    studentId: str
    questionId: str
    marksAwarded: float
    maximumMarks: int
    comments: str
    rubricScores: dict[str, float]
    automatedChecks: dict[str, Any]
    gradedBy: str
    gradedAt: str
    published: bool


class AuditRecord(TypedDict, total=False):
    auditId: str
    actorId: str
    actorRole: Role | str
    action: str
    target: str
    metadata: dict[str, Any]
    timestamp: str
    ip: str


class IpPolicyRecord(TypedDict, total=False):
    examId: str
    allowedIps: list[str]
    allowedCidrs: list[str]
    rejectedAttempts: list[dict[str, Any]]
    updatedAt: str
    updatedBy: str
