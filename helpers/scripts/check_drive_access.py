#!/opt/hermes/.venv/bin/python
"""Fast read-only health check for the Google Drive connector.

Performs a minimal FIND_FILE call against the configured folder to verify
auth/scope/connection without downloading or mutating anything.

Exit codes:
    0  OK (prints latency)
    2  Auth/scope/connection failure
    75 Rate limited (HTTP 429)
    3  Unexpected error
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

# Hermes internals: connector dispatch + existing connected account.
os.environ.setdefault("HERMES_HOME", "/opt/data")
sys.path.insert(0, "/opt/hermes")

from tools.connectors.dispatch import dispatch_connector_call  # noqa: E402

# Defaults from existing scripts/env
DEFAULT_FOLDER_ID = os.environ.get(
    "CHECK_DRIVE_FOLDER_ID",
    os.environ.get("PULL_DRIVE_ROOT_ID", "1luuM3TG75ibDnQhHmGDrp_834IBmZELq"),
)


class ApiError(Exception):
    def __init__(self, message: str, code: str = "API_ERROR", status: object = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _redact(text: object) -> str:
    s = str(text or "")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", s)
    s = re.sub(r"\b(sk-[A-Za-z0-9_-]{8,}|oc_[A-Za-z0-9_-]{8,}|cb_[A-Za-z0-9_-]{8,})\b", "<redacted>", s)
    s = re.sub(r"(?i)((?:access_token|refresh_token|api_key|secret)\s*[:=]\s*)[^\s,;\"']+", r"\1<redacted>", s)
    return " ".join(s.split())


def call_tool(name: str, arguments: dict) -> dict:
    """Call a hosted connector tool via Hermes' existing dispatch path."""
    try:
        raw = dispatch_connector_call(name, arguments, f"check-drive-{uuid.uuid4().hex[:12]}")
    except Exception as exc:  # noqa: BLE001
        raise ApiError(_redact(exc), "CONNECTOR_ERROR") from exc

    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as exc:  # noqa: BLE001
        raise ApiError("connector returned a non-JSON response", "BAD_RESPONSE") from exc

    if not isinstance(payload, dict):
        raise ApiError("connector returned an unexpected payload", "BAD_RESPONSE")

    err = payload.get("error")
    if isinstance(err, dict):
        raise ApiError(_redact(err.get("message") or err), str(err.get("code") or "API_ERROR"),
                       err.get("status"))
    if err:
        raise ApiError(_redact(err), "API_ERROR")

    resp = payload.get("response")
    if isinstance(resp, dict):
        if resp.get("successful") is False:
            e = resp.get("error") or {}
            if isinstance(e, dict):
                raise ApiError(_redact(e.get("message") or e), str(e.get("code") or "API_ERROR"),
                               e.get("status"))
            raise ApiError(_redact(e), "API_ERROR")
        return resp.get("data") if "data" in resp else resp
    return payload


def is_rate_limit(err: ApiError) -> bool:
    text = f"{err.code} {err.message} {err.status or ''}".lower()
    return "429" in text or "rate limit" in text or "rate_limit" in text or "too many requests" in text


def is_auth_error(err: ApiError) -> bool:
    text = f"{err.code} {err.message} {err.status or ''}".lower()
    return any(tok in text for tok in (
        "401", "403", "unauthorized", "forbidden", "auth", "connection_required",
        "connection_expired", "token", "scope_insufficient",
    ))


def check_folder(folder_id: str, json_output: bool) -> tuple[int, str]:
    """Perform a minimal FIND_FILE read-only call against the folder."""
    started = time.monotonic()
    try:
        # Minimal read-only call: list 1 file in the folder
        data = call_tool("connectors__googledrive__FIND_FILE", {
            "folder_id": folder_id,
            "q": "trashed = false",
            "fields": "files(id,name)",
            "pageSize": 1,
        })
        # Success if we got a response (even empty files list is OK)
        files = data.get("files") if isinstance(data, dict) else None
        duration_ms = round((time.monotonic() - started) * 1000)
        count = len(files) if isinstance(files, list) else 0

        if json_output:
            out = {"status": "ok", "folder_id": folder_id, "files_found": count, "latency_ms": duration_ms}
            return 0, json.dumps(out)
        else:
            return 0, f"OK folder={folder_id} files={count} latency_ms={duration_ms}"

    except ApiError as exc:
        duration_ms = round((time.monotonic() - started) * 1000)
        if is_rate_limit(exc):
            if json_output:
                out = {"status": "rate_limited", "folder_id": folder_id, "error": _redact(exc.message),
                       "latency_ms": duration_ms}
                return 75, json.dumps(out)
            else:
                return 75, f"RATE_LIMITED folder={folder_id} latency_ms={duration_ms} error={_redact(exc.message)[:200]}"
        if is_auth_error(exc):
            if json_output:
                out = {"status": "auth_error", "folder_id": folder_id, "error": _redact(exc.message),
                       "latency_ms": duration_ms}
                return 2, json.dumps(out)
            else:
                return 2, f"AUTH_ERROR folder={folder_id} latency_ms={duration_ms} error={_redact(exc.message)[:200]}"
        # Other API error
        if json_output:
            out = {"status": "error", "folder_id": folder_id, "error": _redact(exc.message),
                   "latency_ms": duration_ms}
            return 3, json.dumps(out)
        else:
            return 3, f"ERROR folder={folder_id} latency_ms={duration_ms} error={_redact(exc.message)[:200]}"
    except Exception as exc:  # noqa: BLE001
        duration_ms = round((time.monotonic() - started) * 1000)
        if json_output:
            out = {"status": "error", "folder_id": folder_id, "error": _redact(exc),
                   "latency_ms": duration_ms}
            return 3, json.dumps(out)
        else:
            return 3, f"ERROR folder={folder_id} latency_ms={duration_ms} error={_redact(exc)[:200]}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Fast read-only Google Drive connector health check")
    parser.add_argument("--folder-id", default=DEFAULT_FOLDER_ID,
                        help="Drive folder ID to probe (default: $CHECK_DRIVE_FOLDER_ID or $PULL_DRIVE_ROOT_ID)")
    parser.add_argument("--json", action="store_true", help="Emit single-line JSON instead of human-readable line")
    args = parser.parse_args()

    code, line = check_folder(args.folder_id, args.json)
    print(line, flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
