#!/opt/hermes/.venv/bin/python
"""Shared helpers for Drive mirror/ingestion scripts.

Provides:
- ApiCounter: per-op Drive API call counters (list / meta / download / errors).
- RunLock: non-blocking flock lock file with stale-timeout steal.
- atomic_write_json / atomic_write_text: temp-file + os.replace persistence.
- gdrive(): wrapper around connectors__googledrive dispatch that counts every call.
- download_bytes(): DOWNLOAD_FILE wrapper that reads the local path it returns.
- redact(): strip token-shaped strings from anything that may reach logs/stderr.

All scripts in /workspace/agent_tracker/helpers/scripts/ should import from here
so call counting, locking and atomic state saves behave identically everywhere.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

os.environ.setdefault("HERMES_HOME", "/opt/data")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from tools.connectors.dispatch import dispatch_connector_call  # noqa: E402

# Op categories for call counting.
LIST_OPS = {
    "FIND_FILE",
    "LIST_CHANGES",
    "GET_CHANGES_START_PAGE_TOKEN",
    "LIST_FILES",
}
DOWNLOAD_OPS = {"DOWNLOAD_FILE", "EXPORT_GOOGLE_WORKSPACE_FILE"}

_TOKEN_RE = re.compile(r"(?i)\b(sk-[A-Za-z0-9_-]{8,}|oc_[A-Za-z0-9_-]{8,}|cb_[A-Za-z0-9_-]{8,})\b")
_HEADER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")
_KV_RE = re.compile(
    r"(?i)((?:access_token|refresh_token|api_key|secret|password|authorization)\s*[:=]\s*)[^\s,;\"']+"
)


def redact(text: object) -> str:
    """Strip token-shaped strings from text that may reach logs/stderr."""
    s = str(text or "")
    s = _HEADER_RE.sub(r"\1<redacted>", s)
    s = _TOKEN_RE.sub("<redacted>", s)
    s = _KV_RE.sub(r"\1<redacted>", s)
    return " ".join(s.split())


class ApiCounter:
    """Counts Drive API calls by operation, plus errors and wall duration."""

    def __init__(self) -> None:
        self.ops: Counter = Counter()
        self.errors = 0
        self._t0 = time.time()

    def note(self, op: str, ok: bool = True) -> None:
        self.ops[op] += 1
        if not ok:
            self.errors += 1

    @property
    def duration_ms(self) -> int:
        return int((time.time() - self._t0) * 1000)

    @property
    def total(self) -> int:
        return sum(self.ops.values())

    def summary(self) -> Dict[str, Any]:
        return {
            "api_calls_by_op": dict(sorted(self.ops.items())),
            "api_total": self.total,
            "api_errors": self.errors,
            "duration_ms": self.duration_ms,
        }


class ConnectorError(Exception):
    """Raised by gdrive() when a Drive connector call fails.

    `code` is the Drive error code (e.g. "429", "401", "403", "RATE_LIMIT_EXCEEDED")
    so callers can distinguish rate-limit/auth errors from transient failures.
    """

    def __init__(self, message: str, code: str = "API_ERROR") -> None:
        super().__init__(message)
        self.code = code


class RunLock:
    """Non-blocking exclusive lock on a file; stale locks (mtime older than
    stale_min minutes) are stolen so a crashed run cannot wedge the cron job."""

    def __init__(self, path: str | Path, stale_min: int = 25) -> None:
        self.path = Path(path)
        self.stale_min = stale_min
        self._fh: Optional[Any] = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                mtime = self.path.stat().st_mtime
            except OSError:
                mtime = 0
            if time.time() - mtime > self.stale_min * 60:
                # Stale lock: truncate and re-acquire.
                self._fh.truncate(0)
                self._fh.seek(0)
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self._fh.close()
                    self._fh = None
                    return False
            else:
                self._fh.close()
                self._fh = None
                return False
        self._fh.seek(0)
        self._fh.truncate(0)
        self._fh.write(f"{os.getpid()} {datetime.now(timezone.utc).isoformat()}\n")
        self._fh.flush()
        return True

    def release(self) -> None:
        if self._fh is not None:
            with contextlib.suppress(Exception):
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            with contextlib.suppress(Exception):
                self._fh.close()
            self._fh = None

    def __enter__(self) -> "RunLock":
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def atomic_write_json(path: str | Path, obj: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def atomic_write_text(path: str | Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def append_run_log(path: str | Path, line: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n") + "\n")


def file_md5(path: str | Path) -> Optional[str]:
    try:
        h = hashlib.md5()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


CONNECTOR_PREFIX = "connectors__googledrive__"


def gdrive(counter: ApiCounter, op: str, args: Dict[str, Any]) -> Any:
    """Dispatch one googledrive connector call, counting it (success or failure).

    `op` is the short action name (e.g. "FIND_FILE") or the full composed tool
    name ("connectors__googledrive__FIND_FILE"). Errors surface as ConnectorError
    with the Drive error code so callers can map 429/401/403 to exit codes.
    """
    full = op if op.startswith("connectors__") else f"{CONNECTOR_PREFIX}{op}"
    try:
        raw = dispatch_connector_call(full, args, f"{op.lower()}-{int(time.time()*1000)}")
    except Exception as exc:  # noqa: BLE001
        counter.note(op, ok=False)
        raise ConnectorError(f"{op} failed: {redact(exc)}", "CONNECTOR_ERROR") from exc
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as exc:  # noqa: BLE001
        counter.note(op, ok=False)
        raise ConnectorError(f"{op} returned unparseable response: {redact(exc)}", "BAD_RESPONSE") from exc
    if not isinstance(payload, dict):
        counter.note(op, ok=False)
        raise ConnectorError(f"{op} returned unexpected payload", "BAD_RESPONSE")
    err = payload.get("error")
    if err:
        counter.note(op, ok=False)
        msg = err.get("message") if isinstance(err, dict) else err
        code = str(err.get("code") or err.get("status") or "API_ERROR") if isinstance(err, dict) else "API_ERROR"
        raise ConnectorError(f"{op}: {redact(msg)}", code)
    resp = payload.get("response")
    if isinstance(resp, dict):
        if resp.get("successful") is False:
            counter.note(op, ok=False)
            e = resp.get("error") or {}
            msg = e.get("message") if isinstance(e, dict) else e
            code = str(e.get("code") or e.get("status") or "API_ERROR") if isinstance(e, dict) else "API_ERROR"
            raise ConnectorError(f"{op}: {redact(msg)}", code)
        data = resp.get("data") if "data" in resp else resp
    else:
        data = payload
    counter.note(op, ok=True)
    return data


def download_bytes(counter: ApiCounter, file_id: str, mime_type: Optional[str] = None) -> bytes:
    """Download a Drive file's content as bytes.

    DOWNLOAD_FILE returns `downloaded_file_content.path` (a local temp path), not
    the bytes themselves; blob mime types are returned as-is, Workspace docs are
    exported when `mime_type` is supplied.
    """
    args: Dict[str, Any] = {"fileId": file_id}
    if mime_type:
        args["mime_type"] = mime_type
    data = gdrive(counter, "DOWNLOAD_FILE", args)
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, str):
        return data.encode("utf-8")
    dl = data.get("downloaded_file_content") if isinstance(data, dict) else None
    src = dl.get("path") if isinstance(dl, dict) else None
    if src and Path(src).is_file():
        content = Path(src).read_bytes()
        try:
            Path(src).unlink()
        except OSError:
            pass
        return content
    if isinstance(dl, dict) and isinstance(dl.get("content"), str):
        return dl["content"].encode("utf-8")
    raise ConnectorError(f"DOWNLOAD_FILE returned no local file for {file_id}", "DOWNLOAD_FAILED")
