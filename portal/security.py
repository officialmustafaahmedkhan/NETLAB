"""Authentication, password hashing and backend-enforced RBAC for NETLAB."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import HTTPException, Request, Response

from shared import config
from .store import repo, utc_now

_PBKDF2_ITERATIONS = 210_000


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt, expected = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), _unb64(salt), int(iterations)
        )
        return hmac.compare_digest(_b64(actual), expected)
    except Exception:
        return False


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


BOOTSTRAP_ADMIN_ID = "usr_bootstrap_admin"


def bootstrap_admin() -> None:
    """Create a first administrator only when no bootstrap admin exists.

    Uses a deterministic user ID so concurrent serverless cold starts cannot
    create duplicate ``admin`` accounts with conflicting passwords.
    """
    if repo.get("user", BOOTSTRAP_ADMIN_ID) or \
            repo.find_user_by_username(config.BOOTSTRAP_ADMIN_USERNAME) or \
            repo.list_users():
        return

    admin = {
        "userId": BOOTSTRAP_ADMIN_ID,
        "username": config.BOOTSTRAP_ADMIN_USERNAME,
        "displayName": config.BOOTSTRAP_ADMIN_NAME,
        "email": "",
        "role": "ADMIN",
        "status": "active",
        "passwordHash": hash_password(config.BOOTSTRAP_ADMIN_PASSWORD),
        "mustChangePassword": True,
        "departments": [],
        "courses": [],
        "permissions": ["*"],
        "createdAt": utc_now(),
        "updatedAt": utc_now(),
        "lastLoginAt": None,
        "failedLogins": 0,
        "lockedUntil": None,
    }
    repo.save_user(admin)
    repo.audit(admin["userId"], "ADMIN", "BOOTSTRAP_ADMIN", admin["userId"],
               {"username": admin["username"]})


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def issue_session(user: dict[str, Any], request: Request, response: Response) -> dict[str, Any]:
    token = new_session_token()
    now = datetime.now(timezone.utc)
    session = {
        "token": token,
        "userId": user["userId"],
        "role": user["role"],
        "createdAt": now.isoformat(timespec="seconds"),
        "expiresAt": (now + timedelta(seconds=config.PORTAL_SESSION_TTL_SECONDS)).isoformat(timespec="seconds"),
        "lastSeenAt": now.isoformat(timespec="seconds"),
        "ip": client_ip(request),
        "userAgent": request.headers.get("user-agent", "")[:300],
        "active": True,
        "revokedAt": None,
    }
    repo.save_auth_session(session)
    user["lastLoginAt"] = session["createdAt"]
    repo.save_user(user)
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    secure = config.PORTAL_SECURE_COOKIES or forwarded_proto == "https" or request.url.scheme == "https"
    response.set_cookie(
        config.PORTAL_COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=config.PORTAL_SESSION_TTL_SECONDS,
        path="/",
    )
    return session


def revoke_session(request: Request, response: Response) -> None:
    token = request.cookies.get(config.PORTAL_COOKIE_NAME)
    if token:
        session = repo.get_auth_session(token)
        if session:
            session["active"] = False
            session["revokedAt"] = utc_now()
            repo.save_auth_session(session)
    response.delete_cookie(config.PORTAL_COOKIE_NAME, path="/")


def _expired(session: dict[str, Any]) -> bool:
    try:
        return datetime.fromisoformat(session["expiresAt"]) <= datetime.now(timezone.utc)
    except Exception:
        return True


def current_user(request: Request) -> dict[str, Any]:
    token = request.cookies.get(config.PORTAL_COOKIE_NAME)
    session = repo.get_auth_session(token) if token else None
    if not session or not session.get("active") or _expired(session):
        raise HTTPException(401, "authentication required")
    user = repo.get("user", str(session["userId"]))
    if not user or user.get("status") != "active" or user.get("deleted"):
        raise HTTPException(401, "account is inactive")
    session["lastSeenAt"] = utc_now()
    repo.save_auth_session(session)
    return user


def require_roles(*roles: str) -> Callable[..., dict[str, Any]]:
    def dependency(request: Request) -> dict[str, Any]:
        user = current_user(request)
        if user.get("mustChangePassword"):
            raise HTTPException(403, "password change required")
        if user.get("role") not in roles:
            raise HTTPException(403, "insufficient permissions")
        return user
    return dependency


require_admin = require_roles("ADMIN")
require_faculty = require_roles("FACULTY", "ADMIN")
require_student = require_roles("STUDENT")


def assert_faculty_scope(user: dict[str, Any], exam: dict[str, Any]) -> None:
    if user.get("role") == "ADMIN":
        return
    if user.get("role") != "FACULTY":
        raise HTTPException(403, "faculty access required")
    faculty_id = str(exam.get("facultyId") or "")
    if faculty_id and faculty_id != str(user.get("userId")):
        raise HTTPException(403, "examination is assigned to another faculty member")
    course_ids = [str(c) for c in (user.get("courses") or [])]
    if course_ids and str(exam.get("courseId")) not in course_ids:
        raise HTTPException(403, "examination is outside your assigned courses")


def assert_student_scope(user: dict[str, Any], student_id: str) -> None:
    if user.get("role") == "ADMIN":
        return
    if user.get("role") != "STUDENT" or str(user.get("userId")) != str(student_id):
        raise HTTPException(403, "students may only access their own records")
