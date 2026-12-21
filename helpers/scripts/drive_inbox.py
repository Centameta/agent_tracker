#!/opt/hermes/.venv/bin/python
"""Ingest Google Drive `Hermes/kanban-inbox/pending/*.md` files into Kanban cards.

No-agent replacement for the LLM cron job that read the Drive kanban-inbox:
list the inbox folder through the existing Hermes Google Drive connector
(same dispatch path as `pull_drive.py`), download `.md` files that are not in
the state file yet, validate Title / Description / Acceptance Criteria, create
one ready Kanban task per valid file (assignee `default`, idempotency key
derived from the filename), and record every processed file id + modifiedTime
in a JSON state file so reruns are idempotent and silent.

Read-only against Drive: it only lists and downloads; it never renames, moves,
edits or deletes Drive files. Secrets/tokens are never printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

os.environ.setdefault("HERMES_HOME", "/opt/data")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

DEFAULT_FOLDER_ID = "17a9WtYFpmrOh_WjR953bTbFWrEo94tyS"
DEFAULT_STATE_PATH = "/opt/data/hermes_one/state/drive_inbox_state.json"
DEFAULT_LOG_PATH = "/opt/data/hermes_one/logs/drive_inbox.log"

DEFAULT_ASSIGNEE = "default"
CREATED_BY = "drive-inbox"
STATE_VERSION = 1

# Required non-empty fields (canonical keys, order matters for reporting).
REQUIRED_FIELDS = ("title", "description", "acceptance_criteria")
MISSING_LABELS = {
    "title": "Title",
    "description": "Description",
    "acceptance_criteria": "Acceptance Criteria",
}
PROCESSED_STATUSES = ("ingested", "rejected")

FOLDER_MIME = "application/vnd.google-apps.folder"
MARKDOWN_MIME = "text/markdown"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LABEL_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*|__)?([A-Za-z][A-Za-z0-9 /_&-]{0,40}?)(?:\*\*|__)?"
    r"\s*:\s*(?:\*\*|__)?\s*(.*?)\s*$"
)
_BULLET_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_CHECKBOX_RE = re.compile(r"^\[[ xX]\]\s*")
_KNOWN_LABELS = {"title", "repo", "priority", "description", "acceptance criteria"}
_TITLE_SECTION_NAMES = {
    "description",
    "acceptance criteria",
    "acceptance",
    "out of scope / constraints",
    "out of scope",
    "constraints",
}


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------
def redact(text: object) -> str:
    """Strip token-shaped strings from text that may reach logs/stderr."""
    s = str(text or "")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", s)
    s = re.sub(r"\b(sk-[A-Za-z0-9_-]{8,}|oc_[A-Za-z0-9_-]{8,}|cb_[A-Za-z0-9_-]{8,})\b", "<redacted>", s)
    s = re.sub(
        r"(?i)((?:access_token|refresh_token|api_key|secret|authorization)\s*[:=]\s*)[^\s,;\"']+",
        r"\1<redacted>",
        s,
    )
    return " ".join(s.split())


# --------------------------------------------------------------------------
# Pure parsing / validation
# --------------------------------------------------------------------------
def _clean_value(value: str | None) -> str:
    """Trim whitespace and wrapping backticks/quotes from a scalar field."""
    v = (value or "").strip()
    while len(v) >= 2 and v[0] == v[-1] and v[0] in "`\"'":
        v = v[1:-1].strip()
    return v


def _extract_labels(lines: list[str]) -> dict[str, str]:
    """First value for each known `Label: value` / `- **Label:** value` line."""
    labels: dict[str, str] = {}
    for raw in lines:
        if _HEADING_RE.match(raw):
            continue
        m = _LABEL_RE.match(raw)
        if not m:
            continue
        key = re.sub(r"\s+", " ", m.group(1).strip().lower())
        if key in _KNOWN_LABELS and key not in labels:
            labels[key] = m.group(2).strip()
    return labels


def _extract_sections(lines: list[str]) -> list[dict]:
    """Split markdown into heading sections: {level, name, lines}."""
    sections: list[dict] = []
    i, n = 0, len(lines)
    while i < n:
        m = _HEADING_RE.match(lines[i])
        if not m:
            i += 1
            continue
        level = len(m.group(1))
        name = m.group(2).strip().rstrip(":").strip()
        body: list[str] = []
        j = i + 1
        while j < n:
            m2 = _HEADING_RE.match(lines[j])
            if m2 and len(m2.group(1)) <= level:
                break
            body.append(lines[j])
            j += 1
        sections.append({"level": level, "name": name, "lines": body})
        i += 1
    return sections


def _nonempty_lines(lines: list[str]) -> list[str]:
    return [line.strip() for line in lines if line.strip()]


def _extract_criteria(lines: list[str]) -> list[str]:
    items: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        s = _BULLET_RE.sub("", s)
        s = _CHECKBOX_RE.sub("", s).strip()
        if s:
            items.append(s)
    return items


def _parse_priority(value: str | None) -> int | None:
    v = _clean_value(value)
    if re.fullmatch(r"\d{1,3}", v):
        return int(v)
    return None


def parse_task_markdown(text: str) -> dict:
    """Parse a Drive task-inbox markdown file into card fields.

    Returns a dict with title/repo/priority/description/acceptance_criteria,
    plus `missing` (canonical required-field keys that are absent/empty) and
    `valid` (True when `missing` is empty). Never raises on malformed input.
    """
    raw = str(text or "")
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = raw.split("\n")
    labels = _extract_labels(lines)
    sections = _extract_sections(lines)

    # --- title ------------------------------------------------------------
    title: str | None = None
    for sec in sections:
        name = sec["name"].strip()
        low = name.lower()
        if low.startswith("task:"):
            title = _clean_value(name[5:])
        elif low.startswith("title:"):
            title = _clean_value(name[6:])
        elif low == "title":
            body = _nonempty_lines(sec["lines"])
            title = _clean_value(body[0]) if body else None
        elif sec["level"] == 1 and low not in _TITLE_SECTION_NAMES:
            title = _clean_value(name)
        if title:
            break
    if not title:
        title = _clean_value(labels.get("title"))
    title = title or None

    # --- description ------------------------------------------------------
    description: str | None = None
    for sec in sections:
        if sec["name"].strip().lower() == "description":
            body = _nonempty_lines(sec["lines"])
            description = "\n".join(body) if body else None
            break
    if not description:
        description = _clean_value(labels.get("description")) or None

    # --- acceptance criteria ---------------------------------------------
    criteria: list[str] = []
    for sec in sections:
        if sec["name"].strip().lower() in ("acceptance criteria", "acceptance"):
            criteria = _extract_criteria(sec["lines"])
            break
    if not criteria:
        label_value = _clean_value(labels.get("acceptance criteria"))
        if label_value:
            criteria = [part.strip() for part in re.split(r";|\n", label_value) if part.strip()]

    # --- optional metadata ------------------------------------------------
    repo = _clean_value(labels.get("repo")) or None
    priority = _parse_priority(labels.get("priority"))

    values = {"title": title, "description": description, "acceptance_criteria": criteria}
    missing = [field for field in REQUIRED_FIELDS if not values[field]]

    return {
        "title": title,
        "repo": repo,
        "priority": priority,
        "description": description,
        "acceptance_criteria": criteria,
        "missing": missing,
        "valid": not missing,
    }


def validate_card(text: str) -> tuple[dict | None, list[str]]:
    """Return (card, []) for a valid card or (None, missing_fields)."""
    parsed = parse_task_markdown(text)
    if parsed["missing"]:
        return None, parsed["missing"]
    return parsed, []


def missing_reason(missing: list[str]) -> str:
    labels = [MISSING_LABELS.get(field, field) for field in missing]
    return "missing required field(s): " + ", ".join(labels)


def idempotency_key_for(filename: str) -> str:
    """Deterministic Kanban idempotency key derived from a Drive filename."""
    name = Path(str(filename or "").strip()).name
    if name.lower().endswith(".md"):
        name = name[:-3]
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        digest = hashlib.sha1(str(filename or "").encode("utf-8")).hexdigest()[:10]
        slug = f"file-{digest}"
    if len(slug) > 80:
        digest = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:8]
        slug = slug[:80].rstrip("-") + "-" + digest
    return f"drive-inbox-{slug}"


# --------------------------------------------------------------------------
# State + candidate selection
# --------------------------------------------------------------------------
def empty_state() -> dict:
    return {"version": STATE_VERSION, "files": {}}


def load_state(path: Path | str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty_state()
    except (OSError, ValueError):
        return empty_state()
    if isinstance(data, dict) and isinstance(data.get("files"), dict):
        data.setdefault("version", STATE_VERSION)
        return data
    return empty_state()


def save_state(path: Path | str, state: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def is_markdown_file(item: dict) -> bool:
    if not isinstance(item, dict):
        return False
    mime = str(item.get("mimeType") or "")
    if mime == FOLDER_MIME:
        return False
    name = str(item.get("name") or "")
    return name.lower().endswith(".md") or mime == MARKDOWN_MIME


def is_already_processed(state: dict, item: dict) -> bool:
    """True when the state file has this file id at the same modifiedTime."""
    files = state.get("files") if isinstance(state, dict) else None
    if not isinstance(files, dict):
        return False
    entry = files.get(str(item.get("id") or ""))
    if not isinstance(entry, dict):
        return False
    if entry.get("status") not in PROCESSED_STATUSES:
        return False
    return entry.get("modifiedTime") == item.get("modifiedTime")


def select_candidates(items: list[dict], state: dict) -> list[dict]:
    """Markdown inbox files that are not already processed in `state`."""
    out = []
    for item in items or []:
        if not is_markdown_file(item):
            continue
        if is_already_processed(state, item):
            continue
        out.append(item)
    return sorted(out, key=lambda it: (str(it.get("name") or "").lower(), str(it.get("id") or "")))


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --------------------------------------------------------------------------
# Hermes connector + Kanban creation (lazy imports keep the module testable)
# --------------------------------------------------------------------------
def _load_pull_drive():
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    import pull_drive  # noqa: PLC0415  (same connector dispatch pattern)
    return pull_drive


def list_inbox(folder_id: str) -> list[dict]:
    """List direct children of the Drive inbox folder (read-only)."""
    pd = _load_pull_drive()
    return pd.list_folder(folder_id)


def download_text(item: dict) -> str:
    """Download one Drive file via the connector and return its text."""
    pd = _load_pull_drive()
    data = pd.call_tool("connectors__googledrive__DOWNLOAD_FILE", {"fileId": item.get("id")})
    dl = data.get("downloaded_file_content") if isinstance(data, dict) else None
    src = dl.get("path") if isinstance(dl, dict) else None
    if not src or not Path(src).is_file():
        raise pd.ApiError(f"download returned no local file for {item.get('name')}", "DOWNLOAD_FAILED")
    try:
        text = Path(src).read_text(encoding="utf-8", errors="replace")
    finally:
        try:
            Path(src).unlink()
        except OSError:
            pass
    return text


def default_task_creator(
    *,
    title: str,
    body: str,
    assignee: str = DEFAULT_ASSIGNEE,
    idempotency_key: str,
    priority: int = 0,
    created_by: str = CREATED_BY,
) -> str:
    """Create a ready Kanban task via the Hermes kanban DB API (idempotent)."""
    if "/opt/hermes" not in sys.path:
        sys.path.insert(0, "/opt/hermes")
    from hermes_cli import kanban_db as kb  # noqa: PLC0415
    from hermes_cli import kanban_db_connect as kbc  # noqa: PLC0415

    db_override = os.environ.get("DRIVE_INBOX_KANBAN_DB")
    with kbc.connect_closing(Path(db_override) if db_override else None) as conn:
        task_id = kb.create_task(
            conn,
            title=title,
            body=body,
            assignee=assignee,
            created_by=created_by,
            priority=priority,
            idempotency_key=idempotency_key,
        )
        task = kb.get_task(conn, task_id)
    return getattr(task, "id", None) or task_id


def _classify_error(exc: BaseException) -> int:
    """Exit code: 75 rate-limited, 2 auth/connector, 3 other."""
    try:
        pd = _load_pull_drive()
        if isinstance(exc, pd.ApiError):
            if pd.is_rate_limit(exc):
                return 75
            if pd.is_auth_error(exc):
                return 2
            return 3
    except Exception:  # noqa: BLE001
        pass
    text = str(exc).lower()
    if "429" in text or "rate limit" in text or "too many requests" in text:
        return 75
    if any(tok in text for tok in (
        "401", "403", "unauthorized", "forbidden", "connection_required",
        "connection_expired", "scope_insufficient",
    )):
        return 2
    return 3


# --------------------------------------------------------------------------
# Processing loop
# --------------------------------------------------------------------------
def process_candidates(
    candidates: list[dict],
    state: dict,
    *,
    download_text,  # noqa: ANN001 - injectable for tests
    create_task,  # noqa: ANN001 - injectable for tests
    now_iso: str | None = None,
    stdout=None,  # noqa: ANN001 - stream for informational lines (default sys.stdout)
    stderr=None,  # noqa: ANN001 - stream for diagnostics (default sys.stderr)
    save=None,  # noqa: ANN001 - optional zero-arg persistence callback
    quiet_stdout: bool = False,
) -> dict:
    """Validate, create cards, and record state for candidate inbox items.

    Malformed files are reported on stderr, recorded as `rejected` (no card),
    and skipped. Download / card-creation failures are reported on stderr and
    left unrecorded so the next run retries them.
    """
    now_iso = now_iso or _utc_now()
    out = None if quiet_stdout else (stdout if stdout is not None else sys.stdout)
    err = stderr if stderr is not None else sys.stderr
    summary: dict = {
        "candidates": len(candidates),
        "ingested": [],
        "rejected": [],
        "errors": [],
    }
    files_state = state.setdefault("files", {})

    for item in candidates:
        name = str(item.get("name") or item.get("id") or "unnamed")
        file_id = str(item.get("id") or "")
        if not file_id:
            msg = f"{name}: missing Drive file id; skipped"
            summary["errors"].append(msg)
            print(f"drive_inbox: error: {msg}", file=err, flush=True)
            continue

        try:
            text = download_text(item)
        except Exception as exc:  # noqa: BLE001
            msg = f"{name}: download failed: {redact(exc)}"
            summary["errors"].append(msg)
            print(f"drive_inbox: error: {msg}", file=err, flush=True)
            continue

        parsed = parse_task_markdown(text)
        if parsed["missing"]:
            reason = missing_reason(parsed["missing"])
            files_state[file_id] = {
                "id": file_id,
                "name": name,
                "modifiedTime": item.get("modifiedTime"),
                "md5Checksum": item.get("md5Checksum"),
                "status": "rejected",
                "reason": reason,
                "processed_at": now_iso,
            }
            summary["rejected"].append({
                "id": file_id, "name": name,
                "missing": parsed["missing"], "reason": reason,
            })
            print(f"drive_inbox: rejected {name}: {reason}", file=err, flush=True)
            if save is not None:
                save()
            continue

        key = idempotency_key_for(name)
        try:
            task_id = create_task(
                title=parsed["title"],
                body=text,
                assignee=DEFAULT_ASSIGNEE,
                idempotency_key=key,
                priority=parsed["priority"] or 0,
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"{name}: card creation failed: {redact(exc)}"
            summary["errors"].append(msg)
            print(f"drive_inbox: error: {msg}", file=err, flush=True)
            continue

        files_state[file_id] = {
            "id": file_id,
            "name": name,
            "modifiedTime": item.get("modifiedTime"),
            "md5Checksum": item.get("md5Checksum"),
            "status": "ingested",
            "task_id": task_id,
            "idempotency_key": key,
            "title": parsed["title"],
            "processed_at": now_iso,
        }
        summary["ingested"].append({
            "id": file_id, "name": name, "task_id": task_id, "idempotency_key": key,
        })
        if out is not None:
            print(f"drive_inbox: ingested {name} -> {task_id}", file=out, flush=True)
        if save is not None:
            save()

    return summary


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _append_log(path: str, line: str) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        try:  # size-based rotation (2 MB x 5 gzip backups)
            import rotate_logs

            rotate_logs.maybe_rotate(p)
        except Exception:
            pass
        with p.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
    parser = argparse.ArgumentParser(
        description=(
            "Ingest Google Drive Hermes/kanban-inbox/*.md files into ready Kanban "
            "cards (no agent). Read-only against Drive."
        )
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="list candidate inbox files without downloading or creating cards",
    )
    parser.add_argument(
        "--folder-id",
        default=os.environ.get("DRIVE_INBOX_FOLDER_ID", DEFAULT_FOLDER_ID),
        help="Drive inbox folder id (default: pending/ inbox)",
    )
    parser.add_argument(
        "--state",
        default=os.environ.get("DRIVE_INBOX_STATE", DEFAULT_STATE_PATH),
        help="path to the JSON state file",
    )
    parser.add_argument(
        "--json", action="store_true", dest="json_output",
        help="emit a machine-readable JSON summary on stdout",
    )
    args = parser.parse_args(argv)

    state_path = Path(args.state).expanduser()
    log_path = os.environ.get("DRIVE_INBOX_LOG", DEFAULT_LOG_PATH)
    state = load_state(state_path)
    now_iso = _utc_now()

    result: dict = {
        "status": "ok",
        "dry_run": bool(args.dry_run),
        "folder_id": args.folder_id,
        "listed": 0,
        "candidates": 0,
        "skipped": 0,
        "ingested": [],
        "rejected": [],
        "errors": [],
    }
    error: BaseException | None = None

    try:
        items = list_inbox(args.folder_id)
        result["listed"] = len(items)
        md_items = [it for it in items if is_markdown_file(it)]
        candidates = select_candidates(items, state)
        result["candidates"] = len(candidates)
        result["skipped"] = len(md_items) - len(candidates)

        if args.dry_run:
            result["candidates_list"] = [
                {
                    "id": it.get("id"),
                    "name": it.get("name"),
                    "modifiedTime": it.get("modifiedTime"),
                    "idempotency_key": idempotency_key_for(it.get("name") or ""),
                }
                for it in candidates
            ]
            if not args.json_output:
                for it in candidates:
                    print(f"would ingest: {it.get('name')} ({it.get('id')})", flush=True)
                print(
                    f"dry-run: {len(candidates)} candidate(s), "
                    f"{result['skipped']} already processed, no cards created",
                    flush=True,
                )
        elif candidates:
            summary = process_candidates(
                candidates,
                state,
                download_text=download_text,
                create_task=default_task_creator,
                now_iso=now_iso,
                stdout=sys.stdout,
                stderr=sys.stderr,
                save=lambda: save_state(state_path, state),
                quiet_stdout=args.json_output,
            )
            result["ingested"] = summary["ingested"]
            result["rejected"] = summary["rejected"]
            result["errors"] = summary["errors"]
            if summary["errors"]:
                result["status"] = "error"
                error = RuntimeError("; ".join(summary["errors"])[:500])
            if not args.json_output:
                print(
                    f"drive_inbox: candidates={result['candidates']} "
                    f"ingested={len(summary['ingested'])} "
                    f"rejected={len(summary['rejected'])} "
                    f"errors={len(summary['errors'])}",
                    flush=True,
                )
    except Exception as exc:  # noqa: BLE001
        error = exc
        result["status"] = "error"
        msg = redact(exc)
        result["errors"].append(msg)
        if not args.json_output:
            print(f"drive_inbox: error: {msg}", file=sys.stderr, flush=True)

    duration_ms = round((time.monotonic() - started) * 1000)
    result["duration_ms"] = duration_ms

    log_line = (
        f"{now_iso} drive_inbox status={result['status']} dry_run={str(args.dry_run).lower()} "
        f"listed={result['listed']} candidates={result['candidates']} skipped={result['skipped']} "
        f"ingested={len(result['ingested'])} rejected={len(result['rejected'])} "
        f"errors={len(result['errors'])} duration_ms={duration_ms} "
        f"folder={args.folder_id} state={state_path}"
    )
    if result["errors"]:
        log_line += f" error={redact(result['errors'][0])[:300]}"
    _append_log(log_path, log_line)

    if args.json_output:
        print(json.dumps(result, sort_keys=True), flush=True)

    if error is None:
        return 0
    return _classify_error(error)


if __name__ == "__main__":
    raise SystemExit(main())
