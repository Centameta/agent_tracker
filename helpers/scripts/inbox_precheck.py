#!/opt/hermes/.venv/bin/python
"""No-agent inbox pre-check (cron wake gate) + optional full ingestion.

Default mode (used as the cron pre-run script for the drive-kanban-inbox job):
ONE Drive listing of Hermes/kanban-inbox/pending/ (FIND_FILE with
q="trashed = false", minimal fields, cached folder ID, no metadata probe).
- empty tick: prints {"wakeAgent": false} as the last line -> Hermes cron skips
  the agent run entirely (1 API call, 0 LLM calls, silent).
- non-empty tick: prints {"wakeAgent": true, "pending": N} -> the agent runs
  the drive-kanban-inbox skill.
- 429 / auth / other connector error: logged, exits 75 / 2 / 3 so the cron
  run is recorded failed without waking the agent.

--ingest mode: full no-agent ingestion (validate via drive_inbox's parser,
create ready Kanban card with idempotency key drive-inbox-<fileId>, move to
ingested/, reject/duplicate -> rejected/ with note, quarantine after 3
failures). Zero LLM calls. State lives under /opt/data/state/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

os.environ.setdefault("HERMES_HOME", "/opt/data")
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from drive_common import (  # noqa: E402
    ApiCounter,
    ConnectorError,
    QuotaBlocked,
    RunLock,
    append_run_log,
    atomic_write_json,
    download_bytes,
    file_md5,
    gdrive,
    redact,
)

INBOX_JOB_ID = os.environ.get("INBOX_JOB_ID", "8d548e868aab")
PENDING_ID = os.environ.get("INBOX_PENDING_ID", "17a9WtYFpmrOh_WjR953bTbFWrEo94tyS")
INGESTED_ID = os.environ.get("INBOX_INGESTED_ID", "1RgtYlReSw1ge8gEB7MvpKXd7hom_OrIJ")
REJECTED_ID = os.environ.get("INBOX_REJECTED_ID", "11Vbs17ewIZ1n1diY9yMUPAnbTK0g3Esc")
TEMPLATES_DIR = Path(os.environ.get("INBOX_TEMPLATES_DIR", "/opt/data/hermes_one/drive/templates"))
STATE_PATH = Path(os.environ.get("DRIVE_INBOX_STATE", "/opt/data/state/drive-inbox-state.json"))
LOCK_PATH = Path(os.environ.get("INBOX_PRECHECK_LOCK", "/opt/data/state/inbox-precheck.lock"))
LOCK_STALE_MIN = int(os.environ.get("INBOX_PRECHECK_LOCK_STALE_MIN", "25"))
LOG_PATH = Path(os.environ.get("INBOX_PRECHECK_LOG", "/opt/data/hermes_one/logs/inbox_precheck.log"))
KANBAN_DB = Path(os.environ.get("KANBAN_DB_PATH", "/opt/data/kanban.db"))
INBOX_STATE_BIN = os.environ.get(
    "INBOX_STATE_BIN", "/opt/data/skills/productivity/drive-kanban-inbox/scripts/inbox_state.py"
)
PAGE_SIZE = int(os.environ.get("INBOX_PAGE_SIZE", "1000"))

REQUIRED_FIELDS = ("Title", "Repo", "Description", "Acceptance Criteria")
PRIORITY_MAP = {"high": 2, "medium": 1, "low": 0}
STATE_VERSION = 2


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


# ---------------------------------------------------------------- state

def load_state() -> dict[str, Any]:
    if not STATE_PATH.is_file():
        return {"version": STATE_VERSION, "files": {}, "created_at": utcnow()}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": STATE_VERSION, "files": {}, "created_at": utcnow()}
    return data if isinstance(data, dict) else {"version": STATE_VERSION, "files": {}, "created_at": utcnow()}


def save_state(state: dict[str, Any]) -> None:
    atomic_write_json(STATE_PATH, state)


# ---------------------------------------------------------------- kanban db

def kanban_task_exists(key: str) -> bool:
    """True if a non-archived task with this idempotency key already exists."""
    sys.path.insert(0, "/opt/hermes")
    from hermes_cli.kanban_db_connect import connect_closing  # type: ignore

    with connect_closing(KANBAN_DB) as conn:
        row = conn.execute(
            "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived' LIMIT 1",
            (key,),
        ).fetchone()
        return row is not None


def create_kanban_card(title: str, body: str, key: str, priority: int) -> Optional[str]:
    try:
        sys.path.insert(0, "/opt/hermes")
        from hermes_cli.kanban_db import create_task  # type: ignore
        from hermes_cli.kanban_db_connect import connect_closing  # type: ignore
    except Exception as exc:
        print(f"inbox_precheck: cannot import kanban_db: {redact(str(exc))}")
        return None
    try:
        with connect_closing(KANBAN_DB) as conn:
            tid = create_task(
                conn,
                title=title,
                body=body,
                assignee="default",
                created_by="drive-inbox-precheck",
                priority=priority,
                idempotency_key=key,
            )
            return str(tid)
    except Exception as exc:
        print(f"inbox_precheck: kanban create failed for {key}: {redact(str(exc))}")
        return None


# ---------------------------------------------------------------- templates / parsing

def read_template(name: str) -> str:
    local = TEMPLATES_DIR / name
    if local.is_file():
        return local.read_text(encoding="utf-8")
    raw = download_bytes(ApiCounter(), TEMPLATE_FILE_IDS[name])
    return raw.decode("utf-8", errors="replace")


TEMPLATE_FILE_IDS = {
    "task-inbox.md": "14_i4bT5_WXcD-HU9B7-lTKJo1YADPJPE",
    "rejected-note.md": "1eeo4fp_AT-WCcdTuf2zhcz4bYVN-aK-e",
}


from drive_inbox import MISSING_LABELS, parse_task_markdown  # noqa: E402


def parse_labels(text: str) -> dict[str, Any]:
    """Parse task markdown using the shared drive_inbox parser (single source)."""
    parsed = parse_task_markdown(text)
    missing = [MISSING_LABELS.get(m, m) for m in (parsed.get("missing") or [])]
    labels: dict[str, Any] = {
        "title": parsed.get("title") or "",
        "Title": parsed.get("title") or "",
        "Repo": parsed.get("repo") or "",
        "Description": parsed.get("description") or "",
        "Acceptance Criteria": "; ".join(parsed.get("acceptance_criteria") or []),
        "priority": parsed.get("priority") if parsed.get("priority") is not None else 0,
        "missing": missing,
        "valid": bool(parsed.get("valid")),
    }
    return labels


def is_valid(labels: dict[str, Any]) -> tuple[bool, list[str]]:
    missing = list(labels.get("missing") or [])
    return (bool(labels.get("valid")), missing)


# ---------------------------------------------------------------- duplicate check

def is_duplicate(text: str, title: str, repo: str) -> bool:
    fd, tmp = tempfile.mkstemp(prefix="dup-", suffix=".md", dir="/opt/data/cache/scratch")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        proc = subprocess.run(
            [sys.executable, INBOX_STATE_BIN, "dup", tmp, "--title", title],
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return bool((proc.stdout or "").strip())


def _state_env() -> dict[str, str]:
    env = dict(os.environ)
    env["DRIVE_INBOX_STATE"] = str(STATE_PATH)
    return env


def _run_state(*args: str) -> None:
    """Update run-level failure counters in drive-inbox-state.json (best effort)."""
    try:
        subprocess.run(
            [sys.executable, INBOX_STATE_BIN, *args],
            capture_output=True,
            text=True,
            timeout=30,
            env=_state_env(),
        )
    except Exception:
        pass


def _error_code_label(exc: BaseException, exit_code: int) -> str:
    text = f"{getattr(exc, 'code', '')} {exc}".lower()
    if "daily_limit" in text or "daily limit" in text:
        return "DAILY_LIMIT_REACHED"
    if exit_code == 75:
        return "429"
    if exit_code == 2:
        return "AUTH"
    return "ERROR"


def fail_count(file_id: str, error: str) -> int:
    """Increment the file's failure count via inbox_state.py; return new count."""
    try:
        proc = subprocess.run(
            [sys.executable, INBOX_STATE_BIN, "fail", file_id, error[:300]],
            capture_output=True,
            text=True,
            timeout=30,
            env=_state_env(),
        )
        out = (proc.stdout or "").strip()
        return int(out) if out.isdigit() else -1
    except Exception:
        return -1


def clear_failures(file_id: str) -> None:
    try:
        subprocess.run(
            [sys.executable, INBOX_STATE_BIN, "clear", file_id],
            capture_output=True,
            text=True,
            timeout=30,
            env=_state_env(),
        )
    except Exception:
        pass


def _move_to_rejected(counter: ApiCounter, file_id: str, name: str, text: str, missing_or_reason: str) -> bool:
    note = read_template("rejected-note.md").replace("YYYY-MM-DD", today()).replace(
        "MISSING_FIELDS", f"`{missing_or_reason}`"
    )
    body = text + "\n\n---\n" + note
    try:
        gdrive(counter, "EDIT_FILE", {"fileId": file_id, "content": body})
    except Exception:
        return False
    return _move_confirm(counter, file_id, dated_name(name), REJECTED_ID)


# ---------------------------------------------------------------- file move

def _move_confirm(counter: ApiCounter, file_id: str, new_name: str, dest_id: str) -> bool:
    resp = gdrive(
        counter,
        "UPDATE_FILE_PUT",
        {"fileId": file_id, "name": new_name, "add_parents": dest_id, "remove_parents": PENDING_ID},
    )
    data = resp if isinstance(resp, dict) else {}
    confirmed = bool(
        data.get("id") == file_id
        and data.get("name") == new_name
        and dest_id in (data.get("parents") or [])
    )
    if not confirmed:
        check = gdrive(counter, "FIND_FILE", {"folder_id": dest_id, "q": f"name = '{new_name}'"})
        files = check.get("files") if isinstance(check, dict) else None
        confirmed = any(f.get("id") == file_id for f in (files or []))
    return confirmed


def dated_name(original: str) -> str:
    if original[:10] == today() and original[10:11] == "-":
        return original
    return f"{today()}-{original}"


# ---------------------------------------------------------------- gate mode

GATE_LIST_FIELDS = "nextPageToken,files(id,name,mimeType)"


def _classify_error(exc: BaseException) -> tuple[int, str]:
    code = exc.code if isinstance(exc, ConnectorError) else ""
    msg = str(exc)
    text = f"{code} {msg}".lower()
    if "429" in text or "rate limit" in text or "rate_limit" in text or "daily_limit" in text:
        return 75, msg
    if any(t in text for t in ("401", "403", "unauthorized", "forbidden", "connection_required", "connection_expired", "auth")):
        return 2, msg
    return 3, msg


def run_gate() -> int:
    """Cron pre-run wake gate: 1 listing call; wakeAgent=false on an empty inbox."""
    counter = ApiCounter(job_id=INBOX_JOB_ID, priority="high", caller_type="script")
    started = time.monotonic()
    lock = RunLock(LOCK_PATH, stale_min=LOCK_STALE_MIN)
    if not lock.acquire():
        append_run_log(
            LOG_PATH,
            f"{utcnow()} inbox_precheck status=locked mode=gate api_list_calls=0 api_errors=0 "
            f"found=0 duration_ms=0 message='another inbox_precheck run holds the lock'",
        )
        print(json.dumps({"wakeAgent": False}))
        return 0
    try:
        items = list(_list_pages(counter, PENDING_ID, GATE_LIST_FIELDS, q="trashed = false"))
        md_files = [
            f for f in items
            if (f.get("name") or "").endswith(".md") or f.get("mimeType") == "text/markdown"
        ]
        found = len(md_files)
        duration_ms = round((time.monotonic() - started) * 1000)
        append_run_log(
            LOG_PATH,
            f"{utcnow()} inbox_precheck status=ok mode=gate api_list_calls={counter.ops.get('FIND_FILE', 0)} "
            f"api_errors={counter.errors} found={found} duration_ms={duration_ms}",
        )
        if found == 0:
            _run_state("run-success")
            print(json.dumps({"wakeAgent": False}))
        else:
            print(json.dumps({"wakeAgent": True, "pending": found}))
        return 0
    except QuotaBlocked as exc:
        # Clean skip: circuit open (or soft stop). Zero outbound calls, exit 0
        # so cron stays silent instead of storming [CRON_FAILURE].
        duration_ms = round((time.monotonic() - started) * 1000)
        append_run_log(
            LOG_PATH,
            f"{utcnow()} inbox_precheck status={exc.decision} mode=gate api_list_calls=0 api_errors=0 "
            f"found=0 duration_ms={duration_ms} reason={redact(exc.reason)}",
        )
        _run_state("run-quota-skip", exc.decision)
        print(json.dumps({"wakeAgent": False, "quota": exc.decision}))
        return 0
    except Exception as exc:  # noqa: BLE001
        code, msg = _classify_error(exc)
        duration_ms = round((time.monotonic() - started) * 1000)
        append_run_log(
            LOG_PATH,
            f"{utcnow()} inbox_precheck status=error mode=gate api_list_calls={counter.ops.get('FIND_FILE', 0)} "
            f"api_errors={counter.errors + 1} found=0 duration_ms={duration_ms} error={redact(msg)} code={code}",
        )
        _run_state("run-fail", f"{_error_code_label(exc, code)}: {redact(msg)[:200]}", "--code", _error_code_label(exc, code))
        print(f"inbox_precheck: error: {redact(msg)}", file=sys.stderr)
        return code
    finally:
        lock.release()


# ---------------------------------------------------------------- ingest mode

def run_ingest() -> int:
    counter = ApiCounter(job_id=INBOX_JOB_ID, priority="high", caller_type="script")
    started = time.monotonic()
    state = load_state()

    lock = RunLock(LOCK_PATH, stale_min=LOCK_STALE_MIN)
    if not lock.acquire():
        line = f"{utcnow()} inbox_precheck status=locked mode=ingest api_list_calls=0 api_download_calls=0 api_errors=0 found=0 created=0 moved=0 rejected=0 duration_ms=0 message='another inbox_precheck run holds the lock'"
        append_run_log(LOG_PATH, line)
        print("inbox_precheck: another run holds the lock; exiting cleanly (status=locked)")
        return 0

    status = "ok"
    stats: dict[str, int] = {"found": 0, "created": 0, "idem": 0, "moved": 0, "rejected": 0, "quarantined": 0, "errors": 0}
    per_file: list[str] = []

    try:
        items = list(
            _list_pages(counter, PENDING_ID, "nextPageToken,files(id,name,mimeType,parents,modifiedTime,size,md5Checksum)", q="trashed = false")
        )
        md_files = sorted(
            [f for f in items if (f.get("name") or "").endswith(".md") or f.get("mimeType") == "text/markdown"],
            key=lambda f: f.get("name") or "",
        )
        stats["found"] = len(md_files)

        if not md_files:
            line = (
                f"{utcnow()} inbox_precheck status=ok mode=list api_list_calls=1 api_download_calls=0 "
                f"api_errors=0 found=0 created=0 moved=0 rejected=0 duration_ms={round((time.monotonic()-started)*1000)}"
            )
            append_run_log(LOG_PATH, line)
            _run_state("run-success")
            lock.release()
            print("[SILENT]")
            return 0

        for f in md_files:
            file_id = f.get("id")
            name = f.get("name") or ""
            key = f"drive-inbox-{file_id}"
            if not file_id:
                stats["errors"] += 1
                per_file.append(f"{name}: ERROR missing file id")
                continue

            # Idempotency: card already created for this Drive file.
            try:
                exists = kanban_task_exists(key)
            except (ImportError, OSError, sqlite3.Error) as exc:
                stats["errors"] += 1
                per_file.append(f"{name}: ERROR kanban lookup {redact(str(exc))[:200]}")
                continue
            if exists:
                stats["idem"] += 1
                per_file.append(f"{name}: idempotent-hit card-exists")
                ok = _move_confirm(counter, file_id, dated_name(name), INGESTED_ID)
                stats["moved" if ok else "errors"] += 1
                per_file[-1] += f" moved={'ok' if ok else 'FAILED'}"
                save_state(state)
                continue

            # Download content (one DOWNLOAD_FILE call).
            try:
                raw = download_bytes(counter, file_id)
                text = raw.decode("utf-8", errors="replace")
            except Exception as exc:
                err = redact(str(exc))[:200]
                count = fail_count(file_id, f"download: {err}")
                stats["errors"] += 1
                text = ""
                per_file.append(f"{name}: ERROR download {err} failures={count}")
                if count >= 3:
                    ok = _move_to_rejected(counter, file_id, name, text, "download failures >= 3")
                    stats["rejected" if ok else "errors"] += 1
                    per_file[-1] += f" quarantined={'ok' if ok else 'FAILED'}"
                continue

            labels = parse_labels(text)
            valid, missing = is_valid(labels)
            repo = labels.get("Repo", "")
            if not valid:
                missing = ", ".join(f"`{m}`" for m in missing)
                ok = _move_to_rejected(counter, file_id, name, text, missing)
                stats["rejected" if ok else "errors"] += 1
                per_file.append(f"{name}: rejected missing={missing.split(', ')} moved={'ok' if ok else 'FAILED'}")
                continue

            if is_duplicate(text, labels["title"], repo):
                ok = _move_to_rejected(counter, file_id, name, text, "duplicate content / Repo + branch")
                stats["rejected" if ok else "errors"] += 1
                per_file.append(f"{name}: rejected duplicate moved={'ok' if ok else 'FAILED'}")
                continue

            tid = create_kanban_card(labels["title"], text, key, labels["priority"])
            if not tid:
                count = fail_count(file_id, "kanban create returned no id")
                stats["errors"] += 1
                per_file.append(f"{name}: ERROR kanban-create-failed failures={count}")
                if count >= 3:
                    ok = _move_to_rejected(counter, file_id, name, text, "kanban create failures >= 3")
                    stats["rejected" if ok else "errors"] += 1
                    per_file[-1] += f" quarantined={'ok' if ok else 'FAILED'}"
                continue

            stats["created"] += 1
            ok = _move_confirm(counter, file_id, dated_name(name), INGESTED_ID)
            stats["moved" if ok else "errors"] += 1
            per_file.append(f"{name}: created={tid} moved={'ok' if ok else 'FAILED'}")
            if ok:
                clear_failures(file_id)

    except SystemExit:
        raise
    except QuotaBlocked as exc:
        # Clean skip: circuit open / soft stop. Zero outbound calls, exit 0 so a
        # cron tick does not add a noisy [CRON_FAILURE] while the quota is dead.
        status = exc.decision
        line = (
            f"{utcnow()} inbox_precheck status={status} mode=list api_list_calls={counter.ops.get('FIND_FILE', 0)} "
            f"api_download_calls={counter.ops.get('DOWNLOAD_FILE', 0)} api_errors={counter.errors} "
            f"found={stats['found']} created={stats['created']} moved={stats['moved']} rejected={stats['rejected']} "
            f"duration_ms={round((time.monotonic()-started)*1000)} reason={redact(exc.reason)}"
        )
        append_run_log(LOG_PATH, line)
        _run_state("run-quota-skip", exc.decision)
        print(f"inbox_precheck: {status} (quota guard) reason={redact(exc.reason)}")
        lock.release()
        return 0
    except ConnectorError as exc:  # noqa: BLE001
        status = "error"
        code = 75 if exc.code == "429" else (2 if exc.code in ("401", "403") else 3)
        msg = str(exc)
        line = (
            f"{utcnow()} inbox_precheck status={status} api_list_calls={counter.ops.get('FIND_FILE', 0)} "
            f"api_download_calls={counter.ops.get('DOWNLOAD_FILE', 0) + counter.ops.get('EDIT_FILE', 0)} "
            f"api_errors={counter.errors + 1} found={stats['found']} created={stats['created']} moved={stats['moved']} "
            f"rejected={stats['rejected']} duration_ms={round((time.monotonic()-started)*1000)} error={redact(msg)} code={exc.code}"
        )
        append_run_log(LOG_PATH, line)
        _run_state(
            "run-fail",
            f"{_error_code_label(exc, code)}: {redact(msg)[:200]}",
            "--code",
            _error_code_label(exc, code),
        )
        print(f"inbox_precheck: {status}: {redact(msg)}")
        lock.release()
        return code
    except Exception as exc:  # noqa: BLE001
        status = "error"
        code = 3
        msg = str(exc)
        if "429" in msg:
            code = 75
        elif "401" in msg or "403" in msg:
            code = 2
        line = (
            f"{utcnow()} inbox_precheck status={status} api_list_calls={counter.ops.get('FIND_FILE', 0)} "
            f"api_download_calls={counter.ops.get('DOWNLOAD_FILE', 0)} api_errors={counter.errors} "
            f"found={stats['found']} created={stats['created']} moved={stats['moved']} rejected={stats['rejected']} "
            f"duration_ms={counter.duration_ms} error={redact(msg)}"
        )
        append_run_log(LOG_PATH, line)
        _run_state(
            "run-fail",
            f"{_error_code_label(exc, code)}: {redact(msg)[:200]}",
            "--code",
            _error_code_label(exc, code),
        )
        print(f"inbox_precheck: {status}: {redact(msg)}")
        lock.release()
        return code

    lock.release()
    duration_ms = round((time.monotonic() - started) * 1000)
    line = (
        f"{utcnow()} inbox_precheck status={status} mode=list api_list_calls={counter.ops.get('FIND_FILE', 0)} "
        f"api_download_calls={counter.ops.get('DOWNLOAD_FILE', 0) + counter.ops.get('EDIT_FILE', 0)} "
        f"api_errors={counter.errors} found={stats['found']} created={stats['created']} idem={stats['idem']} "
        f"moved={stats['moved']} rejected={stats['rejected']} quarantined={stats['quarantined']} "
        f"duration_ms={duration_ms}"
    )
    append_run_log(LOG_PATH, line)
    errors = stats["errors"]
    if errors:
        _run_state("run-fail", f"FILE_ERRORS: {errors} file error(s) in ingest tick", "--code", "FILE_ERRORS")
        print("[CRON_FAILURE]")
    else:
        _run_state("run-success")
    print(
        f"inbox: found={stats['found']} created={stats['created']} idem={stats['idem']} "
        f"moved={stats['moved']} rejected={stats['rejected']} errors={errors}"
    )
    for entry in per_file:
        print(f"  {entry}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Kanban inbox wake-gate / ingestion script")
    ap.add_argument("--ingest", action="store_true", help="run full no-agent ingestion instead of the wake gate")
    args = ap.parse_args(argv)
    return run_ingest() if args.ingest else run_gate()


def _list_pages(counter: ApiCounter, folder_id: str, fields: str, q: Optional[str] = None):
    page_token: Optional[str] = None
    while True:
        args: dict[str, Any] = {"folder_id": folder_id, "fields": fields, "pageSize": PAGE_SIZE}
        if q:
            args["q"] = q
        if page_token:
            args["pageToken"] = page_token
        data = gdrive(counter, "FIND_FILE", args)
        files = data.get("files") if isinstance(data, dict) else None
        for f in files or []:
            yield f
        page_token = data.get("nextPageToken") if isinstance(data, dict) else None
        if not page_token:
            return


def _record_failure(state: dict[str, Any], file_id: str, error: str) -> None:
    files = state.setdefault("files", {})
    entry = files.setdefault(file_id, {"failures": 0, "last_at": None, "last_error": None})
    entry["failures"] = int(entry.get("failures", 0)) + 1
    entry["last_at"] = utcnow()
    entry["last_error"] = error[:300]
    if entry["failures"] >= 3:
        state.setdefault("quarantined", []).append(file_id)


if __name__ == "__main__":
    raise SystemExit(main())
