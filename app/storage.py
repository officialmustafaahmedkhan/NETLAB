from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
from urllib import request


class StorageUnavailable(RuntimeError):
    """The configured shared state store (Vercel KV / Upstash Redis) is down.

    Raised instead of silently returning an empty result: on serverless hosts a
    "missing" state looks like a brand-new empty workspace, and the next write
    would then clobber real data. Callers must surface this as a retryable error.
    """


class StateStore:
    """Small key-value state store for serverless deployments.

    Modes (first configured wins):
    1. Vercel KV / Upstash Redis REST (KV_REST_API_URL + KV_REST_API_TOKEN, or
       UPSTASH_REDIS_REST_URL + UPSTASH_REDIS_REST_TOKEN).
    2. Any Redis reachable over TCP/TLS via ``REDIS_URL`` / ``REDIS_TLS_URL``
       (``redis://`` or ``rediss://``), e.g. Vercel's Redis / Redis Cloud /
       Upstash TCP endpoints.
    3. Local JSON file fallback (persistent locally; ephemeral per-instance on
       Vercel, so it must not be relied on there).

    Modes 1 and 2 are shared across instances. In either mode any I/O failure
    raises :class:`StorageUnavailable` instead of quietly degrading to mode 3
    (which is invisible across instances).

    Values are JSON-serializable dicts.
    """

    def __init__(self, *, attempts: int = 3, backoff: float = 0.15) -> None:
        self.kv_url = (
            os.environ.get("KV_REST_API_URL")
            or os.environ.get("UPSTASH_REDIS_REST_URL")
            or ""
        ).rstrip("/")
        self.kv_token = (
            os.environ.get("KV_REST_API_TOKEN")
            or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
            or ""
        )
        self.redis_url = (
            os.environ.get("REDIS_URL")
            or os.environ.get("REDIS_TLS_URL")
            or ""
        )
        self._rc = None  # lazily-created redis-py client for REDIS_URL mode
        base = os.environ.get("NETLAB_STATE_DIR") or os.path.join(tempfile.gettempdir(), "netlab-state")
        self.file_root = Path(base)
        self.file_root.mkdir(parents=True, exist_ok=True)
        self.attempts = max(1, attempts)
        self.backoff = max(0.0, backoff)

    @property
    def remote(self) -> bool:
        """True when the Upstash/Vercel KV REST API is configured."""
        return bool(self.kv_url and self.kv_token)

    @property
    def tcp(self) -> bool:
        """True when a plain Redis connection string (REDIS_URL) is configured."""
        return bool(self.redis_url)

    @property
    def mode(self) -> str:
        if self.remote:
            return "remote"
        if self.tcp:
            return "redis"
        return "file"

    # ---------------------------------------------------------------- internals
    def _file_path(self, key: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in key)
        return self.file_root / f"{safe}.json"

    def _request(self, method: str, path: str, *, data: bytes | None = None) -> dict:
        """Issue one Upstash REST call.

        Path style: ``GET /get/{key}``, ``POST /set/{key}`` (value in body),
        ``GET /del/{key}``. Upstash returns ``{"result": ...}`` on success and
        ``{"error": ...}`` on command failure.
        """
        req = request.Request(
            f"{self.kv_url}/{path.lstrip('/')}",
            data=data,
            headers={"Authorization": f"Bearer {self.kv_token}"},
            method=method,
        )
        with request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
        payload: Any = json.loads(raw) if raw else {}
        if isinstance(payload, dict) and payload.get("error"):
            # A command/auth error is definitive; retrying will not help.
            raise StorageUnavailable(str(payload["error"]))
        return payload if isinstance(payload, dict) else {"result": payload}

    def _retry(self, fn):
        last: Exception | None = None
        for attempt in range(self.attempts):
            try:
                return fn()
            except StorageUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 - network / HTTP / parse
                last = exc
                if attempt + 1 < self.attempts and self.backoff:
                    time.sleep(self.backoff * (attempt + 1))
        raise StorageUnavailable(str(last) if last else "state store unavailable") from last

    def _redis_client(self):
        if self._rc is None:
            try:
                import redis  # imported lazily so file-only/local runs need no dependency
            except ImportError as exc:  # pragma: no cover - dependency is in requirements
                raise StorageUnavailable(
                    "REDIS_URL is set but the 'redis' package is not installed"
                ) from exc
            self._rc = redis.Redis.from_url(
                self.redis_url,
                socket_timeout=10,
                socket_connect_timeout=10,
                decode_responses=True,
            )
        return self._rc

    # ---------------------------------------------------------------- public API
    def get(self, key: str) -> Optional[dict]:
        if self.remote:
            def _do() -> Optional[dict]:
                payload = self._request("GET", f"get/{key}")
                result = payload.get("result")
                if result is None:
                    return None
                if isinstance(result, str):
                    return json.loads(result)
                if isinstance(result, dict):
                    return result
                return None
            return self._retry(_do)
        if self.tcp:
            def _do() -> Optional[dict]:
                raw = self._redis_client().get(key)
                if raw is None:
                    return None
                return json.loads(raw)
            return self._retry(_do)
        p = self._file_path(key)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def set(self, key: str, value: dict) -> None:
        data = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if self.remote:
            def _do() -> bool:
                self._request("POST", f"set/{key}", data=data)
                return True
            self._retry(_do)
            return
        if self.tcp:
            def _do() -> bool:
                self._redis_client().set(key, data.decode("utf-8"))
                return True
            self._retry(_do)
            return
        self._file_path(key).write_text(data.decode("utf-8"), encoding="utf-8")

    def delete(self, key: str) -> None:
        if self.remote:
            def _do() -> bool:
                self._request("GET", f"del/{key}")
                return True
            self._retry(_do)
            return
        if self.tcp:
            def _do() -> bool:
                self._redis_client().delete(key)
                return True
            self._retry(_do)
            return
        p = self._file_path(key)
        if p.exists():
            p.unlink()

    def keys(self, prefix: str) -> list[str]:
        """Return stored keys starting with ``prefix`` (used for index recovery)."""
        if self.remote:
            def _do() -> list[str]:
                out: list[str] = []
                cursor = "0"
                for _ in range(64):
                    payload = self._request(
                        "GET", f"scan/{cursor}/match/{prefix}*/count/1000"
                    )
                    result = payload.get("result") or [cursor, []]
                    cursor, batch = str(result[0]), list(result[1])
                    out.extend(batch)
                    if cursor == "0":
                        break
                return out
            return self._retry(_do)
        if self.tcp:
            def _do() -> list[str]:
                return list(self._redis_client().scan_iter(match=prefix + "*"))
            return self._retry(_do)
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in prefix)
        return [p.stem for p in self.file_root.glob(safe + "*.json")]
