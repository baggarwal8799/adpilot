"""Append-only audit log: every proposal, approval, denial, execution and failure.

Backends (Settings.audit_backend): "jsonl" (local file) or "firestore" (Cloud). Timestamps are IST.
Writing the audit log must never break the user's flow: a failed write is reported in the returned record and
logged, not raised.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import IST, Settings

log = logging.getLogger(__name__)

RECENT_KEPT = 200  # records kept in memory for the UI


def now_ist_iso() -> str:
    """The current time in IST, to the millisecond (every timestamp a user sees is IST)."""
    return datetime.now(IST).isoformat(timespec="milliseconds")


class AuditLog:
    """Writes audit records to the configured backend and fans each one out to live listeners."""

    def __init__(self, settings: Settings, firestore_client: Any | None = None):
        self.backend = settings.audit_backend
        self.path = Path(settings.audit_path)
        self.collection = settings.firestore_collection
        self._fs = firestore_client
        self._lock = asyncio.Lock()
        self.recent: list[dict] = []  # in-memory tail for the UI
        self.listeners: list[Callable[[dict], Awaitable[None]]] = []  # e.g. push each record to the browser
        if self.backend == "firestore" and self._fs is None:
            from google.cloud import firestore  # imported lazily: not needed locally

            self._fs = firestore.Client(project=settings.gcp_project or None)
        elif self.backend not in {"jsonl", "firestore"}:
            raise ValueError(f"AUDIT_BACKEND must be jsonl or firestore, got {self.backend!r}")

    async def write(self, event: str, **fields: Any) -> dict:
        """Append one record and return it (with "audit_write_error" set if the backend failed)."""
        rec = {"id": uuid.uuid4().hex, "event": event, "at_ist": now_ist_iso(), **fields}
        try:
            if self.backend == "jsonl":
                async with self._lock:
                    await asyncio.to_thread(self._append_jsonl, rec)
            else:
                await asyncio.to_thread(self._fs.collection(self.collection).document(rec["id"]).set, rec)
        except Exception as e:  # never break the conversation because logging failed
            log.error("audit write failed: %s", e)
            rec["audit_write_error"] = type(e).__name__
        self.recent.append(rec)
        del self.recent[:-RECENT_KEPT]
        for fn in list(self.listeners):
            try:
                await fn(rec)
            except Exception as e:  # a closed browser tab must not break logging
                log.debug("audit listener failed: %s", e)
        return rec

    async def read_recent(self, limit: int = 300) -> list[dict]:
        """The newest audit records (oldest first), from the store itself, so another process (the Cloud Run app,
        a Gemini Enterprise session) sees the same history. Read-only; any failure returns this process's tail."""
        try:
            if self.backend == "jsonl":
                recs = await asyncio.to_thread(self._tail_jsonl, limit)
            else:
                from google.cloud import firestore  # imported lazily: not needed locally

                q = self._fs.collection(self.collection).order_by(
                    "at_ist", direction=firestore.Query.DESCENDING).limit(limit)
                recs = [d.to_dict() for d in await asyncio.to_thread(lambda: list(q.stream()))][::-1]
            return recs
        except Exception as e:
            log.warning("audit read failed: %s", e)
            return list(self.recent[-limit:])

    def _tail_jsonl(self, limit: int) -> list[dict]:
        """The last `limit` parseable records of the JSONL file (a torn last line is skipped)."""
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()[-limit:]
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def _append_jsonl(self, rec: dict) -> None:
        """Append one line and fsync, so a crash right after an action still leaves its record on disk."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
