#!/opt/hermes/.venv/bin/python
"""Shared helpers for Drive mirror/ingestion scripts.

Provides:
- ApiCounter: per-op Drive API call counters (list / meta / download / errors)
  plus the quota_guard caller identity (job_id, priority, caller_type, dry_run).
- RunLock: non-blocking flock lock file with stale-timeout steal.
- atomic_write_json / atomic_write_text: temp-file + os.replace persistence.
- gdrive(): wrapper around connectors__googledrive dispatch that counts and
  ledger-records every outbound call, checks quota_guard before each call,
  retries 502/503/504 once with bounded exponential backoff + jitter, and
  raises quota_guard.QuotaBlocked when the quota circuit is open / soft-stopped.
- download_bytes(): DOWNLOAD_FILE wrapper that reads the local path it returns.
- classify_error() / is_retryable_5xx() / retry_backoff_delay(): shared helpers
  so publish_preflight.py records and retries identically.
- redact(): strip token-shaped strings from anything that may reach logs/stderr.

Retry collision note: /opt/hermes/tools/connectors/gateway/client.py already
retries 502/503/504 once inside the client (`_MAX_RETRIES = 1`,
`_RETRY_ONCE_STATUSES`, `Client._execute_one` / `_request`). Wrapper retries
multiply with that: with QUOTA_MAX_5XX_RETRIES=1 the worst case is 2 wrapper
attempts x 2 client attempts = 4 HTTP attempts for one logical call. Set
QUOTA_MAX_5XX_RETRIES=0 to rely on the client retry alone, or keep 1 knowing the
product; every wrapper attempt is recorded in the ledger with retry_count.

All scripts in /workspace/agent_tracker/helpers/scripts/ should import from here
so call counting, locking and atomic state saves behave identically everywhere.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import random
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

import quota_guard  # noqa: E402
from quota_guard import QuotaBlocked  # noqa: E402, F401

# Op categories for call counting.
LIST_OPS = {
    "FIND_FILE",
    "LIST_CHANGES",
    "GET_CHANGES_START_PAGE_TOKEN",
    "LIST_FILES",
}
DOWNLOAD_OPS = {"DOWNLOAD_FILE", "EXPORT_GOOGLE_WORKSPACE_FILE"}

CONNECTOR_PREFIX = "connectors__googledrive__"
CONNECTOR = "googledrive"

_FIVE_XX_RE = re.compile(
    r"(?<!\d)(502|503|504)(?!\d)|HTTP_50[234]|BAD_GATEWAY|SERVICE_UNAVAILABLE|GATEWAY_TIMEOUT",
    re.IGNORECASE,
)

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

    def __init__(
        self,
        job_id: str = "unknown",
        priority: Any = "normal",
        caller_type: str = "script",
        dry_run: bool = False,
    ) -> None:
        self.ops: Counter = Counter()
        self.errors = 0
        self._t0 = time.time()
        self.job_id = job_id
        self.priority = priority
        self.caller_type = caller_type
        self.dry_run = dry_run
        self.quota_warnings = 0
        self.quota_alerts = 0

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
    try:  # size-based rotation (2 MB x 5 gzip backups); never blocks logging
        import rotate_logs

        rotate_logs.maybe_rotate(path)
    except Exception:
        pass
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


# ---------------------------------------------------------------- quota/retry helpers

def classify_error(code: Any, message: Any) -> tuple[str, str]:
    """Map a connector error code + message to (ledger status, error_code)."""
    blob = f"{code} {message}".upper()
    if "DAILY_LIMIT_REACHED" in blob or "DAILY_LIMIT" in blob:
        return "429", "DAILY_LIMIT_REACHED"
    code_text = str(code or "").strip() or "API_ERROR"
    status = code_text if (len(code_text) == 3 and code_text.isdigit()) else "ERR"
    return status, code_text[:120]


def is_retryable_5xx(code: Any, message: Any = "") -> bool:
    """True for 502/503/504-style failures (see retry collision note above)."""
    return bool(_FIVE_XX_RE.search(f"{code or ''} {message or ''}"))


def retry_backoff_delay(attempt: int) -> float:
    """Short bounded exponential backoff + jitter for wrapper 5xx retries."""
    try:
        base = max(0.0, float(os.environ.get("QUOTA_5XX_BACKOFF_BASE", "0.5")))
    except ValueError:
        base = 0.5
    try:
        jitter = max(0.0, float(os.environ.get("QUOTA_5XX_BACKOFF_JITTER", "0.25")))
    except ValueError:
        jitter = 0.25
    delay = min(base * (2 ** max(0, attempt - 1)), 2.0)
    return delay + random.uniform(0, jitter)


def _connector_from(full_name: str) -> str:
    parts = full_name.split("__")
    return parts[1] if len(parts) >= 3 and parts[1] else CONNECTOR


def _payload_request_id(*objs: Any) -> Optional[str]:
    for obj in objs:
        if not isinstance(obj, dict):
            continue
        for key in ("request_id", "requestId"):
            value = obj.get(key)
            if value:
                return redact(value)[:120]
    return None


def _quota_check(counter: ApiCounter, connector: str, op: str, job_id: str, priority: Any, dry_run: bool):
    gate = quota_guard.check(
        connector, job_id, priority, op=op, dry_run=dry_run, caller_type=counter.caller_type,
    )
    if not gate.allowed:
        raise QuotaBlocked(
            gate.decision,
            gate.reason,
            day_count=gate.calls_today,
            open_until_utc=gate.open_until_utc,
            connector=connector,
        )
    if gate.warning:
        counter.quota_warnings += 1
        print(
            f"QUOTA_WARN connector={connector} calls_today={gate.calls_today}/{gate.daily_limit} "
            f"warn_threshold={gate.warn_threshold} job_id={job_id}",
            file=sys.stderr,
        )
    return gate


def _quota_record(
    counter: ApiCounter,
    *,
    connector: str,
    op: str,
    status: str,
    error_code: Optional[str],
    job_id: str,
    request_id: Optional[str],
    latency_ms: int,
    retry_count: int,
    dry_run: bool,
) -> None:
    rec = quota_guard.record(
        connector=connector,
        op=op,
        status=status,
        error_code=error_code,
        job_id=job_id,
        caller_type=counter.caller_type,
        request_id=request_id,
        latency_ms=latency_ms,
        retry_count=retry_count,
        dry_run=dry_run,
    )
    if rec.alert:
        counter.quota_alerts += 1


def gdrive(counter: ApiCounter, op: str, args: Dict[str, Any]) -> Any:
    """Dispatch one googledrive connector call, counting it (success or failure).

    `op` is the short action name (e.g. "FIND_FILE") or the full composed tool
    name ("connectors__googledrive__FIND_FILE"). Errors surface as ConnectorError
    with the Drive error code so callers can map 429/401/403 to exit codes.
    Every outbound attempt is gated by quota_guard.check() and recorded in the
    ledger (including retries and failures). 502/503/504 are retried with
    bounded backoff + jitter up to quota_guard.max_5xx_retries() times.
    """
    full = op if op.startswith("connectors__") else f"{CONNECTOR_PREFIX}{op}"
    short_op = op[len(CONNECTOR_PREFIX):] if op.startswith(CONNECTOR_PREFIX) else (
        op.split("__")[-1] if op.startswith("connectors__") else op
    )
    connector = _connector_from(full)
    job_id = counter.job_id
    priority = counter.priority
    dry_run = counter.dry_run
    max_retries = quota_guard.max_5xx_retries()
    attempt = 0

    while True:
        _quota_check(counter, connector, op, job_id, priority, dry_run)
        started = time.monotonic()
        data: Any = None
        failure: Optional[tuple[str, str, Optional[str]]] = None
        payload: Any = None
        try:
            raw = dispatch_connector_call(full, args, f"{short_op.lower()}-{int(time.time()*1000)}")
        except Exception as exc:  # noqa: BLE001
            failure = ("CONNECTOR_ERROR", f"{op} failed: {redact(exc)}", None)
            raw = None
        if failure is None:
            try:
                payload = json.loads(raw) if isinstance(raw, str) else raw
            except Exception as exc:  # noqa: BLE001
                failure = ("BAD_RESPONSE", f"{op} returned unparseable response: {redact(exc)}", None)
            if failure is None and not isinstance(payload, dict):
                failure = ("BAD_RESPONSE", f"{op} returned unexpected payload", None)
            if failure is None:
                err = payload.get("error")
                if err:
                    msg = err.get("message") if isinstance(err, dict) else err
                    code = (
                        str(err.get("code") or err.get("status") or "API_ERROR")
                        if isinstance(err, dict) else "API_ERROR"
                    )
                    failure = (code, f"{op}: {redact(msg)}", _payload_request_id(err, payload))
                else:
                    resp = payload.get("response")
                    if isinstance(resp, dict):
                        if resp.get("successful") is False:
                            e = resp.get("error") or {}
                            msg = e.get("message") if isinstance(e, dict) else e
                            code = (
                                str(e.get("code") or e.get("status") or "API_ERROR")
                                if isinstance(e, dict) else "API_ERROR"
                            )
                            failure = (code, f"{op}: {redact(msg)}", _payload_request_id(e, payload))
                        else:
                            data = resp.get("data") if "data" in resp else resp
                    else:
                        data = payload
        latency_ms = int((time.monotonic() - started) * 1000)

        if failure is None:
            counter.note(short_op, ok=True)
            _quota_record(
                counter, connector=connector, op=short_op, status="OK", error_code=None,
                job_id=job_id, request_id=_payload_request_id(payload), latency_ms=latency_ms,
                retry_count=attempt, dry_run=dry_run,
            )
            return data

        code, message, request_id = failure
        status, error_code = classify_error(code, message)
        counter.note(short_op, ok=False)
        _quota_record(
            counter, connector=connector, op=short_op, status=status, error_code=error_code,
            job_id=job_id, request_id=request_id, latency_ms=latency_ms,
            retry_count=attempt, dry_run=dry_run,
        )
        if is_retryable_5xx(code, message) and attempt < max_retries:
            time.sleep(retry_backoff_delay(attempt + 1))
            attempt += 1
            continue
        raise ConnectorError(message, code)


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
