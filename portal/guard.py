"""Access control for examination workspaces on the simulator API.

Ordinary lab workspaces stay open, exactly as before. A workspace created for a
portal examination (``portal-*``) may only be used by the student who owns the
examination session, and becomes read-only when the examination time is over.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

from fastapi import HTTPException, Request

from app.exam import api as exam_api
from app.exam.store import ExamError, session_expired
from shared import config

from . import security
from .store import repo

WORKSPACE_PREFIX = "portal-"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def is_exam_workspace(workspace_id: str) -> bool:
    # Decode and fold first so an encoded or re-cased ID cannot skip the check
    # and still reach the same stored workspace.
    value = str(workspace_id or "")
    return any(v.strip().casefold().startswith(WORKSPACE_PREFIX)
               for v in (value, unquote(value)))


def _exam_session(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        return exam_api.repo.get_session(token)
    except ExamError:
        return None


def _owns_workspace(request: Request, workspace_id: str) -> bool:
    """True when the signed-in portal student owns this workspace."""
    if not request.cookies.get(config.PORTAL_COOKIE_NAME):
        return False
    try:
        user = security.current_user(request)
    except HTTPException:
        return False
    user_id = str(user["userId"])
    owner = repo.get("exam-workspace", workspace_id) or {}
    # Sessions started before per-session workspaces used the student ID.
    return owner.get("studentId") == user_id or workspace_id == f"{WORKSPACE_PREFIX}{user_id}"


def check(request: Request) -> tuple[int, str] | None:
    """Return ``(status, detail)`` when the request must be refused."""
    path = request.url.path
    if not path.startswith("/api/"):
        return None
    workspaces = [w for w in (request.headers.get("x-workspace"),
                              request.query_params.get("workspace")) if w]
    guarded = [w for w in workspaces if is_exam_workspace(w)]
    token = request.headers.get("x-netlab-exam-token")
    mutating = request.method not in _SAFE_METHODS
    # Evidence routes authorize themselves with the examination token.
    simulator_write = mutating and not path.startswith("/api/exam/")
    if not guarded and not (token and simulator_write):
        return None

    session = _exam_session(token)
    own_workspace = str((session or {}).get("workspaceId") or "")
    if session and simulator_write and is_exam_workspace(own_workspace):
        if session_expired(session):
            return 403, "examination time is over; the topology is locked"
        if session.get("status") == "completed":
            return 403, "examination has been submitted; the topology is locked"
    for workspace_id in guarded:
        if session and workspace_id == own_workspace:
            continue
        # EventSource and file downloads cannot send the examination token, so
        # reads may use the portal sign-in. Changes always need the token.
        if not mutating and _owns_workspace(request, workspace_id):
            continue
        return 403, "this examination workspace belongs to an active examination session"
    return None
