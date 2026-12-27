"""StateStore-backed repository for portal records.

The simulator already uses ``StateStore`` for workspaces and exam evidence. The
portal reuses that same abstraction with its own ``netlab:portal:*`` namespace so
it remains independently maintainable without introducing a second persistence
stack or touching the simulation engine.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from app.storage import StateStore


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PortalRepository:
    """Generic indexed JSON-object store with in-process serialization."""

    def __init__(self, store: StateStore | None = None) -> None:
        self.store = store or StateStore()
        self.lock = threading.RLock()

    # ------------------------------------------------------------- primitives
    def _record_key(self, kind: str, record_id: str) -> str:
        return f"netlab:portal:{kind}:{record_id}"

    def _index_key(self, kind: str) -> str:
        return f"netlab:portal:{kind}-index"

    def _get(self, key: str) -> Any:
        return self.store.get(key)

    def _set(self, key: str, value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise TypeError("StateStore values must be JSON objects")
        self.store.set(key, value)
        return value

    def get(self, kind: str, record_id: str) -> dict[str, Any] | None:
        with self.lock:
            value = self._get(self._record_key(kind, record_id))
            return value if isinstance(value, dict) else None

    def put(self, kind: str, record_id: str, value: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self._set(self._record_key(kind, record_id), value)
            index_key = self._index_key(kind)
            index = self._get(index_key) or {"ids": []}
            ids = list(index.get("ids") or [])
            if record_id not in ids:
                ids.append(record_id)
                self._set(index_key, {"ids": sorted(ids)})
            return value

    def delete(self, kind: str, record_id: str) -> bool:
        with self.lock:
            existed = self.get(kind, record_id) is not None
            index_key = self._index_key(kind)
            index = self._get(index_key) or {"ids": []}
            ids = [i for i in (index.get("ids") or []) if i != record_id]
            self._set(index_key, {"ids": ids})
            # StateStore.delete is available but the application never relies on
            # it; marking the record inactive/empty keeps remote KV consistent.
            self._set(self._record_key(kind, record_id), {"deleted": True, "id": record_id})
            return existed

    def all(self, kind: str) -> list[dict[str, Any]]:
        with self.lock:
            index = self._get(self._index_key(kind)) or {"ids": []}
            out = []
            for rid in index.get("ids", []):
                value = self.get(kind, rid)
                if value and not value.get("deleted"):
                    out.append(value)
            return out

    # ------------------------------------------------------------------ users
    def _username_key(self, needle: str) -> str:
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in needle)
        return f"netlab:portal:username:{safe}"

    def _scan_users(self) -> list[dict[str, Any]]:
        """Read user records directly by key, bypassing the shared index.

        On serverless Redis the ``user-index`` read-modify-write can be clobbered
        by concurrent cold starts or bulk imports. Scanning the keys themselves
        recovers accounts that exist in Redis but dropped out of the index.
        """
        try:
            keys = self.store.keys("netlab:portal:user:")
        except Exception:  # pragma: no cover - store without key enumeration
            return []
        out = []
        for key in keys:
            value = self._get(key)
            if isinstance(value, dict) and not value.get("deleted"):
                out.append(value)
        return out

    def find_user_by_username(self, username: str) -> dict[str, Any] | None:
        needle = username.strip().casefold()
        if not needle:
            return None
        direct = self._get(self._username_key(needle))
        if isinstance(direct, dict) and direct.get("userId"):
            user = self.get("user", str(direct["userId"]))
            if user and not user.get("deleted") and \
                    str(user.get("username", "")).casefold() == needle:
                return user
        matches = [u for u in self._scan_users()
                   if str(u.get("username", "")).casefold() == needle]
        if not matches:
            matches = [u for u in self.all("user")
                       if str(u.get("username", "")).casefold() == needle]
        if not matches:
            return None
        # Deterministic tie-break: a duplicated bootstrap admin must resolve to
        # the same record across instances so password changes are never lost.
        matches.sort(key=lambda u: (str(u.get("userId")) != "usr_bootstrap_admin",
                                    str(u.get("createdAt") or ""), str(u.get("userId"))))
        user = matches[0]
        self._set(self._username_key(needle), {"userId": str(user["userId"])})
        return user

    def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        needle = email.strip().casefold()
        for user in self._scan_users() or self.all("user"):
            if str(user.get("email", "")).casefold() == needle:
                return user
        return None

    def save_user(self, user: dict[str, Any]) -> dict[str, Any]:
        saved = self.put("user", str(user["userId"]), user)
        username = str(user.get("username") or "").strip().casefold()
        if username:
            self._set(self._username_key(username), {"userId": str(user["userId"])})
        return saved

    def list_users(self, role: str | None = None) -> list[dict[str, Any]]:
        users = self.all("user")
        return [u for u in users if u.get("role") == role] if role else users

    # --------------------------------------------------------------- sessions
    def save_auth_session(self, session: dict[str, Any]) -> dict[str, Any]:
        return self.put("auth-session", str(session["token"]), session)

    def get_auth_session(self, token: str | None) -> dict[str, Any] | None:
        return self.get("auth-session", token or "")

    def list_auth_sessions(self, user_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.all("auth-session")
        return [s for s in rows if s.get("userId") == user_id] if user_id else rows

    # ------------------------------------------------------------ audit/events
    def audit(self, actor_id: str, actor_role: str, action: str, target: str = "",
              metadata: dict[str, Any] | None = None, ip: str = "") -> dict[str, Any]:
        record = {
            "auditId": uuid.uuid4().hex,
            "actorId": actor_id,
            "actorRole": actor_role,
            "action": action,
            "target": target,
            "metadata": metadata or {},
            "timestamp": utc_now(),
            "ip": ip,
        }
        return self.put("audit", record["auditId"], record)

    def append_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Append an event with an exam-scoped monotonic sequence."""
        with self.lock:
            exam_id = str(event.get("examId") or "global")
            seq_key = self._record_key("event-seq", exam_id)
            seq = int((self._get(seq_key) or {"value": 0}).get("value", 0)) + 1
            self._set(seq_key, {"value": seq})
            record = dict(event)
            record.setdefault("eventId", uuid.uuid4().hex)
            record["sequence"] = seq
            record.setdefault("serverTimestamp", utc_now())
            self.put("event", str(record["eventId"]), record)
            index_key = self._index_key(f"event:{exam_id}")
            index = self._get(index_key) or {"ids": []}
            ids = list(index.get("ids") or [])
            ids.append(str(record["eventId"]))
            self._set(index_key, {"ids": ids})
            return record

    def events(self, exam_id: str, since: int = 0,
               student_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        with self.lock:
            index = self._get(self._index_key(f"event:{exam_id}")) or {"ids": []}
            out = []
            for eid in index.get("ids", []):
                event = self.get("event", eid)
                if not event or int(event.get("sequence", 0)) <= since:
                    continue
                if student_id and event.get("studentId") != student_id:
                    continue
                out.append(event)
            out.sort(key=lambda e: int(e.get("sequence", 0)))
            return out[:limit]

    def event_exists(self, event_id: str) -> bool:
        return self.get("event", event_id) is not None

    # ----------------------------------------------------------------- helpers
    @staticmethod
    def composite(*parts: str) -> str:
        return ":".join(str(p) for p in parts if p not in (None, ""))

    @staticmethod
    def new_id(prefix: str = "") -> str:
        return new_id(prefix)


repo = PortalRepository()


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex}" if prefix else uuid.uuid4().hex


def all_ids(values: Iterable[dict[str, Any]], key: str) -> list[str]:
    return [str(v.get(key)) for v in values if v.get(key)]
