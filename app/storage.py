from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib import request, error


class StateStore:
    """Small key-value state store for serverless deployments.

    Priority:
    1. Vercel KV / Upstash Redis REST (KV_REST_API_URL + KV_REST_API_TOKEN,
       or UPSTASH_REDIS_REST_URL + UPSTASH_REDIS_REST_TOKEN)
    2. Local JSON file fallback (ephemeral on Vercel, persistent locally)

    Values are JSON-serializable dicts.
    """

    def __init__(self) -> None:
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
        base = os.environ.get("NETLAB_STATE_DIR") or os.path.join(tempfile.gettempdir(), "netlab-state")
        self.file_root = Path(base)
        self.file_root.mkdir(parents=True, exist_ok=True)

    @property
    def remote(self) -> bool:
        return bool(self.kv_url and self.kv_token)

    def _file_path(self, key: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in key)
        return self.file_root / f"{safe}.json"

    def get(self, key: str) -> Optional[dict]:
        if self.remote:
            try:
                req = request.Request(
                    f"{self.kv_url}/get/{key}",
                    headers={"Authorization": f"Bearer {self.kv_token}"},
                    method="GET",
                )
                with request.urlopen(req, timeout=10) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                result = payload.get("result")
                if result is None:
                    return None
                if isinstance(result, str):
                    return json.loads(result)
                if isinstance(result, dict):
                    return result
                return None
            except Exception:
                # Fall back to file/local behavior on transient remote errors.
                pass
        p = self._file_path(key)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def set(self, key: str, value: dict) -> None:
        data = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        if self.remote:
            req = request.Request(
                f"{self.kv_url}/set/{key}",
                data=data.encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.kv_token}",
                },
                method="POST",
            )
            try:
                with request.urlopen(req, timeout=10):
                    return
            except Exception:
                # fall through to file fallback
                pass
        p = self._file_path(key)
        p.write_text(data, encoding="utf-8")

    def delete(self, key: str) -> None:
        if self.remote:
            try:
                req = request.Request(
                    f"{self.kv_url}/del/{key}",
                    headers={"Authorization": f"Bearer {self.kv_token}"},
                    method="POST",
                )
                with request.urlopen(req, timeout=10):
                    return
            except Exception:
                pass
        p = self._file_path(key)
        if p.exists():
            p.unlink()
