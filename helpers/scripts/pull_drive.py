#!/opt/hermes/.venv/bin/python
"""Mirror the Google Drive `Hermes/` folder to a local directory.

Uses the existing Hermes Google Drive connector (no rclone, no new OAuth).
Read-only against Drive: it only lists folders and downloads files.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

# Hermes internals: connector dispatch + existing connected account.
os.environ.setdefault("HERMES_HOME", "/opt/data")
sys.path.insert(0, "/opt/hermes")

from tools.connectors.dispatch import dispatch_connector_call  # noqa: E402

ROOT_FOLDER_ID = os.environ.get("PULL_DRIVE_ROOT_ID", "1luuM3TG75ibDnQhHmGDrp_834IBmZELq")
TARGET_DIR = Path(os.environ.get("PULL_DRIVE_TARGET", "/opt/data/hermes_one/drive")).resolve()
STATE_FILE = Path(os.environ.get("PULL_DRIVE_STATE", "/opt/data/hermes_one/state/pull_drive_state.json")).resolve()
LOG_FILE = Path(os.environ.get("PULL_DRIVE_LOG", "/opt/data/hermes_one/logs/pull_drive.log")).resolve()

# Google Workspace native types -> readable export format and extension.
WORKSPACE_EXPORTS = {
    "application/vnd.google-apps.document": ("text/markdown", ".md"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
}

FOLDER_MIME = "application/vnd.google-apps.folder"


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
        raw = dispatch_connector_call(name, arguments, f"pull-drive-{uuid.uuid4().hex[:12]}")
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


def file_md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return {"version": 1, "files": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def safe_name(name: str) -> str:
    name = str(name or "").replace("/", "_").replace("\\", "_").replace("\x00", "")
    name = name.strip() or "unnamed"
    return name


def safe_target(rel: str) -> Path:
    path = (TARGET_DIR / rel).resolve()
    root = TARGET_DIR.resolve()
    if path != root and root not in path.parents:
        raise ApiError(f"refusing unsafe path outside target: {rel!r}", "UNSAFE_PATH")
    return path


def list_folder(folder_id: str) -> list[dict]:
    files: list[dict] = []
    page_token = None
    while True:
        args = {
            "folder_id": folder_id,
            "q": "trashed = false",
            "fields": "nextPageToken,files(id,name,mimeType,parents,modifiedTime,size,md5Checksum)",
            "pageSize": 1000,
        }
        if page_token:
            args["pageToken"] = page_token
        data = call_tool("connectors__googledrive__FIND_FILE", args)
        batch = data.get("files") if isinstance(data, dict) else None
        if isinstance(batch, list):
            files.extend(batch)
        page_token = data.get("nextPageToken") if isinstance(data, dict) else None
        if not page_token:
            break
    return files


def should_skip(item: dict, rel: str, target_path: Path, workspace: bool, state: dict) -> bool:
    if not target_path.is_file():
        return False
    entry = state["files"].get(rel)
    remote_md5 = item.get("md5Checksum")
    remote_modified = item.get("modifiedTime")
    remote_size = item.get("size")

    if entry and entry.get("id") == item.get("id"):
        if workspace:
            return entry.get("modifiedTime") == remote_modified
        if remote_md5 and entry.get("md5Checksum") == remote_md5:
            return True
        return (
            entry.get("modifiedTime") == remote_modified
            and (remote_size is None or str(entry.get("size")) == str(remote_size))
        )

    # No usable state entry: compare local content with Drive md5 when available.
    if not workspace and remote_md5:
        try:
            if file_md5(target_path) == remote_md5:
                state["files"][rel] = {
                    "id": item.get("id"),
                    "modifiedTime": remote_modified,
                    "size": remote_size,
                    "md5Checksum": remote_md5,
                    "mimeType": item.get("mimeType"),
                    "local_md5": remote_md5,
                    "pulled_at": None,
                }
                return True
        except OSError:
            return False
    return False


def process_file(item: dict, rel_prefix: str, state: dict, counts: dict) -> None:
    counts["checked"] += 1
    name = safe_name(item.get("name") or item.get("id"))
    mime = str(item.get("mimeType") or "")
    workspace = mime.startswith("application/vnd.google-apps.")
    export = WORKSPACE_EXPORTS.get(mime) if workspace else None
    if workspace and export is None:
        # Unknown native Workspace type: leave it out rather than writing binary noise.
        counts["skipped"] += 1
        return

    if workspace:
        export_mime, ext = export
        out_name = name if name.lower().endswith(ext) else name + ext
    else:
        export_mime, ext = None, None
        out_name = name

    rel = f"{rel_prefix}/{out_name}" if rel_prefix else out_name
    target_path = safe_target(rel)

    if should_skip(item, rel, target_path, workspace, state):
        counts["skipped"] += 1
        return

    args = {"fileId": item.get("id")}
    if workspace:
        args["mime_type"] = export_mime
    data = call_tool("connectors__googledrive__DOWNLOAD_FILE", args)
    dl = data.get("downloaded_file_content") if isinstance(data, dict) else None
    src_path = dl.get("path") if isinstance(dl, dict) else None
    if not src_path or not Path(src_path).is_file():
        raise ApiError(f"download returned no local file for {rel}", "DOWNLOAD_FAILED")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(target_path.name + f".part-{os.getpid()}")
    shutil.copyfile(src_path, tmp_path)
    local_md5 = file_md5(tmp_path)
    remote_md5 = item.get("md5Checksum")
    if not workspace and remote_md5 and local_md5 != remote_md5:
        tmp_path.unlink(missing_ok=True)
        raise ApiError(f"md5 mismatch after download for {rel}", "CHECKSUM_MISMATCH")
    os.replace(tmp_path, target_path)

    try:
        Path(src_path).unlink()
    except OSError:
        pass

    state["files"][rel] = {
        "id": item.get("id"),
        "modifiedTime": item.get("modifiedTime"),
        "size": item.get("size") if item.get("size") is not None else target_path.stat().st_size,
        "md5Checksum": remote_md5,
        "mimeType": mime,
        "local_md5": local_md5,
        "pulled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    save_state(state)
    counts["downloaded"] += 1


def walk(folder_id: str, rel_prefix: str, state: dict, counts: dict) -> None:
    for item in list_folder(folder_id):
        mime = str(item.get("mimeType") or "")
        name = safe_name(item.get("name") or item.get("id"))
        if mime == FOLDER_MIME:
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            safe_target(rel).mkdir(parents=True, exist_ok=True)
            walk(item.get("id"), rel, state, counts)
        else:
            process_file(item, rel_prefix, state, counts)


def main() -> int:
    started = time.monotonic()
    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    counts = {"checked": 0, "downloaded": 0, "skipped": 0, "errors": 0}
    error: ApiError | None = None
    try:
        walk(ROOT_FOLDER_ID, "", state, counts)
    except ApiError as exc:
        error = exc
        counts["errors"] += 1
    except Exception as exc:  # noqa: BLE001
        error = ApiError(_redact(exc), "UNEXPECTED_ERROR")
        counts["errors"] += 1

    save_state(state)
    duration_ms = round((time.monotonic() - started) * 1000)
    status = "ok" if error is None else "error"
    line = (
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
        f"checked={counts['checked']} downloaded={counts['downloaded']} "
        f"skipped={counts['skipped']} errors={counts['errors']} "
        f"status={status} duration_ms={duration_ms} target={TARGET_DIR}"
    )
    if error is not None:
        line += f" error={_redact(error.code)}: {_redact(error.message)[:300]}"
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)

    if error is None:
        return 0
    if is_rate_limit(error):
        return 75
    if is_auth_error(error):
        return 2
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
