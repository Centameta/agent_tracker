#!/opt/hermes/.venv/bin/python
"""Incremental Google Drive mirror for the Hermes/ tree.

Replaces the full recursive folder listing on every run with change-driven sync
(GOOGLEDRIVE GET_CHANGES_START_PAGE_TOKEN + LIST_CHANGES, persisting the
startPageToken in pull_drive_state.json). Idle runs cost 1 API call; only
changed/new files are downloaded.

Ownership: pull_drive.py is the single folder-listing owner for Hermes/. It
tracks kanban-inbox/pending for state and dry-run reporting but performs ZERO
downloads there -- pending ingestion is owned exclusively by
drive-kanban-inbox/inbox_precheck.py. Nothing here writes to Drive pending/,
ingested/, rejected/ or kanban-reports/.

CLI:
  pull_drive.py                  normal sync run (cron)
  pull_drive.py --prune-dry-run  report local mirror files missing on Drive.
                                No deletions are ever made automatically.
  pull_drive.py --baseline       one-off backfill: download Drive files known from
                                state['drive_paths'] that are missing from
                                state['files'] (scoped by --baseline-include,
                                default reports/, logs/, gemini-prompt.md).

State: /opt/data/hermes_one/state/pull_drive_state.json  (atomic: tmp + rename)
Log:   /opt/data/hermes_one/logs/pull_drive.log
Lock:  /opt/data/state/pull-drive.lock (non-blocking flock, 30 min stale steal)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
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

PULL_JOB_ID = os.environ.get("PULL_DRIVE_JOB_ID", "173533a81db1")
ROOT_ID = os.environ.get("PULL_DRIVE_ROOT_ID", "1luuM3TG75ibDnQhHmGDrp_834IBmZELq")
TARGET = Path(os.environ.get("PULL_DRIVE_TARGET", "/opt/data/hermes_one/drive"))
STATE_PATH = Path(os.environ.get("PULL_DRIVE_STATE", "/opt/data/hermes_one/state/pull_drive_state.json"))
LOG_PATH = Path(os.environ.get("PULL_DRIVE_LOG", "/opt/data/hermes_one/logs/pull_drive.log"))
LOCK_PATH = Path(os.environ.get("PULL_DRIVE_LOCK", "/opt/data/state/pull-drive.lock"))
LOCK_STALE_MIN = int(os.environ.get("PULL_DRIVE_LOCK_STALE_MIN", "30"))
FOLDER_REFRESH_HOURS = int(os.environ.get("PULL_DRIVE_FOLDER_REFRESH_HOURS", "168"))
PAGE_SIZE = int(os.environ.get("PULL_DRIVE_PAGE_SIZE", "1000"))
PENDING_PREFIX = "kanban-inbox/pending/"
FOLDER_MIME = "application/vnd.google-apps.folder"
# --baseline default scope: active report/log paths that predate the change-feed baseline.
BASELINE_INCLUDES = ("reports/", "logs/", "gemini-prompt.md")

# Google Workspace mime types we can export to plain text: mime -> (export mime, extension).
WORKSPACE_EXPORTS = {
    "application/vnd.google-apps.document": ("text/markdown", ".md"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
}

STATE_VERSION = 2


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


# ---------------------------------------------------------------- state

def fresh_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "startPageToken": None,
        "folders": {},
        "folders_refreshed_at": None,
        "files": {},          # rel -> {file_id: entry}
        "drive_ids": [],      # all file ids seen on Drive (latest folder-map refresh)
        "drive_paths": {},    # file id -> current rel on Drive (latest folder-map refresh)
        "created_at": utcnow(),
        "last_run_at": None,
        "migrated_from_v1_at": None,
    }


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return fresh_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fresh_state()
    if not isinstance(data, dict) or data.get("version") == STATE_VERSION:
        return data
    # v1 -> v2 migration: files was {rel: entry}; bucket entries by file id.
    files: dict[str, dict[str, Any]] = {}
    for rel, entry in (data.get("files") or {}).items():
        if not isinstance(entry, dict):
            continue
        entry = dict(entry)
        entry.setdefault("local_rel", rel)
        fid = entry.get("id") or "__legacy__"
        files.setdefault(rel, {})[fid] = entry
    # Collision disambiguation: keep plain rel for the entry whose local_md5
    # matches the actual local file; suffixed paths for the rest.
    for rel, bucket in files.items():
        if len(bucket) > 1:
            local = TARGET / rel
            actual = file_md5(local) if local.is_file() else None
            kept = None
            for fid, entry in bucket.items():
                if entry.get("local_md5") == actual or entry.get("md5Checksum") == actual:
                    kept = fid
                    break
            if kept is None:
                kept = next(iter(bucket))
            for fid, entry in bucket.items():
                if fid != kept:
                    entry["local_rel"] = _collision_path(rel, fid)
    state = fresh_state()
    state.update(
        {
            "startPageToken": data.get("startPageToken"),
            "folders": data.get("folders", {}),
            "folders_refreshed_at": data.get("folders_refreshed_at"),
            "files": files,
            "drive_ids": data.get("drive_ids", []),
            "migrated_from_v1_at": utcnow(),
        }
    )
    return state


def save_state(state: dict[str, Any]) -> None:
    atomic_write_json(STATE_PATH, state)


# ---------------------------------------------------------------- listing helpers

def _list_pages(counter: ApiCounter, folder_id: str, fields: str, q: Optional[str] = None):
    """Yield files from FIND_FILE, paginating; every page is one API call."""
    page_token: Optional[str] = None
    while True:
        args: dict[str, Any] = {
            "folder_id": folder_id,
            "fields": fields,
            "pageSize": PAGE_SIZE,
        }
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


def build_folder_map(counter: ApiCounter):
    """Full recursive listing of Hermes/: folders map, file ids, and id -> rel path.

    Costs one FIND_FILE call per folder (~24 for the Hermes tree); meant to run
    at most once per week. New folders created between refreshes are learned
    from the LIST_CHANGES feed (see process_change), so a weekly refresh only
    re-baselines the tree.
    """
    folders: dict[str, dict[str, Optional[str]]] = {}
    drive_ids: set[str] = set()
    drive_paths: dict[str, str] = {}

    def walk(folder_id: str, prefix: str) -> None:
        for f in _list_pages(counter, folder_id, "nextPageToken,files(id,name,mimeType,parents)"):
            fid = f.get("id")
            name = f.get("name") or ""
            mime = f.get("mimeType") or ""
            if mime in WORKSPACE_EXPORTS:
                _export_mime, ext = WORKSPACE_EXPORTS[mime]
                if not name.lower().endswith(ext):
                    name = f"{name}{ext}"
            rel = f"{prefix}/{name}" if prefix else name
            if fid:
                drive_ids.add(fid)
                drive_paths[fid] = rel
            if f.get("mimeType") == FOLDER_MIME:
                folders[fid] = {"name": f.get("name"), "parent_id": folder_id}
                walk(fid, rel)

    walk(ROOT_ID, "")
    folders[ROOT_ID] = {"name": "Hermes", "parent_id": None}
    return folders, drive_ids, drive_paths


def _resolve_rel(parents: list[str], name: str, folders: dict[str, dict[str, Optional[str]]]) -> Optional[str]:
    if not parents:
        return None
    parts: list[str] = []
    cur: Optional[str] = parents[0]
    seen: set[str] = set()
    while cur is not None and cur != ROOT_ID:
        if cur in seen:
            return None
        seen.add(cur)
        ent = folders.get(cur)
        if not ent:
            return None
        parts.append(ent.get("name") or "")
        cur = ent.get("parent_id")
    if cur != ROOT_ID:
        return None
    parts.reverse()
    parts.append(name)
    return "/".join(parts)


def _collision_path(rel: str, file_id: str) -> str:
    p = Path(rel)
    return str(p.with_name(f"{p.stem}._{file_id[-8:]}{p.suffix}"))


def _entry_bucket(state: dict[str, Any], rel: str) -> dict[str, Any]:
    return state["files"].setdefault(rel, {})


# ---------------------------------------------------------------- change processing

def _should_skip(local: Path, entry: dict[str, Any], change: dict[str, Any]) -> bool:
    if not local.is_file():
        return False
    stored = entry.get("local_md5") or entry.get("md5Checksum")
    actual: Optional[str] = None
    if stored:
        actual = file_md5(local)
        if actual and actual == stored:
            if entry.get("modifiedTime") == change.get("modifiedTime") and entry.get("size") == change.get("size"):
                return True
            # Content identical, metadata drifted: refresh metadata, no download.
            entry["modifiedTime"] = change.get("modifiedTime")
            entry["size"] = change.get("size")
            entry["local_md5"] = actual
            return True
    # Fallback for legacy entries without stored hashes.
    if entry.get("modifiedTime") == change.get("modifiedTime") and entry.get("size") == change.get("size"):
        actual = actual or file_md5(local)
        if actual:
            entry["local_md5"] = actual
        return True
    return False


def _download_file(counter: ApiCounter, file_id: str, mime: Optional[str]) -> bytes:
    export = WORKSPACE_EXPORTS.get(mime or "")
    if export:
        return download_bytes(counter, file_id, mime_type=export[0])
    return download_bytes(counter, file_id)


def _fetch_entry(counter: ApiCounter, file_id: str, entry: dict[str, Any], change: dict[str, Any]) -> None:
    mime = change.get("mimeType") or entry.get("mimeType")
    content = _download_file(counter, file_id, mime)
    local_rel = entry["local_rel"]
    local = TARGET / local_rel
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(content)
    entry.update(
        {
            "local_md5": hashlib.md5(content).hexdigest(),
            "size": len(content),
            "modifiedTime": change.get("modifiedTime"),
            "mimeType": mime,
            "pulled_at": utcnow(),
            "name": change.get("name") or entry.get("name"),
        }
    )


def _normalize_change(change: dict[str, Any]) -> dict[str, Any]:
    """Flatten Drive v3 `changes.list` entries: metadata lives under `file`."""
    if not isinstance(change, dict):
        return {}
    nested = change.get("file")
    if isinstance(nested, dict):
        merged = dict(nested)
        merged.setdefault("fileId", change.get("fileId") or nested.get("id"))
        if change.get("removed") or change.get("trashed"):
            merged["trashed"] = True
        return merged
    return dict(change)


def process_change(
    change: dict[str, Any],
    state: dict[str, Any],
    counter: ApiCounter,
    folders: dict[str, dict[str, Optional[str]]],
    stats: dict[str, int],
) -> str:
    change = _normalize_change(change)
    file_id = change.get("fileId") or change.get("id")
    name = change.get("name")
    mime = change.get("mimeType")
    parents = change.get("parents") or []
    trashed = bool(change.get("trashed") or change.get("removed"))

    if not file_id:
        stats["unresolved"] += 1
        return "unresolved"
    if mime == FOLDER_MIME:
        existing = folders.get(file_id) if isinstance(folders.get(file_id), dict) else {}
        # A change-feed entry can omit `parents`; never overwrite a known parent with None.
        parent = parents[0] if parents else existing.get("parent_id")
        folders[file_id] = {"name": name or existing.get("name"), "parent_id": parent}
        stats["skipped_folder"] += 1
        return "skipped_folder"
    if trashed:
        stats["skipped_trashed"] += 1
        return "skipped_trashed"

    if mime in WORKSPACE_EXPORTS:
        _export_mime, ext = WORKSPACE_EXPORTS[mime]
        if not (name or "").lower().endswith(ext):
            name = f"{name}{ext}"
    rel = _resolve_rel(parents, name or "", folders)
    if rel is None:
        stats["unresolved"] += 1
        return "unresolved"

    bucket = _entry_bucket(state, rel)
    entry = bucket.get(file_id)
    if entry is None:
        if bucket:
            entry = {"id": file_id, "name": name, "local_rel": _collision_path(rel, file_id)}
        else:
            entry = {"id": file_id, "name": name, "local_rel": rel}
        bucket[file_id] = entry

    # Pending folder: track for state/dry-run, never download (owned by inbox_precheck.py).
    if rel.startswith(PENDING_PREFIX):
        entry["pending_only"] = True
        stats["pending_tracked"] += 1
        return "pending_tracked"

    local = TARGET / str(entry["local_rel"])
    if _should_skip(local, entry, change):
        stats["skipped"] += 1
        return "skipped"

    _fetch_entry(counter, file_id, entry, change)
    state["files"][rel] = bucket
    save_state(state)
    stats["downloaded"] += 1
    return "downloaded"


# ---------------------------------------------------------------- sync modes

def _ensure_start_page_token(counter: ApiCounter, state: dict[str, Any]) -> str:
    token = state.get("startPageToken")
    if token:
        return token
    data = gdrive(counter, "GET_CHANGES_START_PAGE_TOKEN", {})
    token = data.get("startPageToken") if isinstance(data, dict) else None
    if not token:
        raise RuntimeError("GET_CHANGES_START_PAGE_TOKEN returned no startPageToken")
    state["startPageToken"] = token
    save_state(state)
    return token


def _needs_folder_refresh(state: dict[str, Any]) -> bool:
    refreshed = state.get("folders_refreshed_at")
    if not refreshed or not state.get("folders"):
        return True
    try:
        then = datetime.fromisoformat(refreshed)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - then > __import__("datetime").timedelta(hours=FOLDER_REFRESH_HOURS)


def run_changes_mode(counter: ApiCounter, state: dict[str, Any], stats: dict[str, int]) -> None:
    folders_raw = state.get("folders") or {}
    folders: dict[str, dict[str, Optional[str]]] = {
        fid: {"name": ent.get("name"), "parent_id": ent.get("parent_id")}
        for fid, ent in folders_raw.items()
        if isinstance(ent, dict)
    }
    drive_ids = set(state.get("drive_ids", []))
    drive_paths: dict[str, str] = dict(state.get("drive_paths") or {})

    if _needs_folder_refresh(state):
        folders, drive_ids, drive_paths = build_folder_map(counter)
        state["folders"] = folders
        state["folders_refreshed_at"] = utcnow()
        state["drive_ids"] = sorted(drive_ids)
        state["drive_paths"] = drive_paths
        stats["folders_refreshed"] += 1
        save_state(state)

    token = _ensure_start_page_token(counter, state)
    while True:
        data = gdrive(counter, "LIST_CHANGES", {"pageToken": token, "pageSize": PAGE_SIZE})
        changes = data.get("changes") if isinstance(data, dict) else None
        for change in changes or []:
            process_change(change, state, counter, folders, stats)
        next_token = data.get("nextPageToken") if isinstance(data, dict) else None
        new_token = data.get("newStartPageToken") if isinstance(data, dict) else None
        token = next_token or token
        if not next_token:
            break
    if new_token and new_token != state.get("startPageToken"):
        state["startPageToken"] = new_token
    state["drive_ids"] = sorted(drive_ids)
    save_state(state)


def run_fallback_mode(counter: ApiCounter, state: dict[str, Any], stats: dict[str, Any]) -> None:
    """Option B: per-folder modifiedTime queries when the changes API is unavailable."""
    stats["fallback"] += 1
    last_sync = state.get("last_sync_at")
    q = f"trashed = false and modifiedTime > '{last_sync}'" if last_sync else "trashed = false"
    fields = "nextPageToken,files(id,name,mimeType,parents,modifiedTime,md5Checksum,size)"
    folders_raw = state.get("folders") or {}
    folders: dict[str, dict[str, Optional[str]]] = {
        fid: {"name": ent.get("name"), "parent_id": ent.get("parent_id")}
        for fid, ent in folders_raw.items()
        if isinstance(ent, dict)
    }
    if not folders:
        folders, _ids, _paths = build_folder_map(counter)
        state["folders"] = folders
        state["folders_refreshed_at"] = utcnow()
        save_state(state)
    for fid, ent in folders.items():
        for f in _list_pages(counter, fid, fields, q=q):
            process_change(f, state, counter, folders, stats)
    state["last_sync_at"] = utcnow()
    save_state(state)


def _baseline_mime(rel: str) -> str:
    suffix = Path(rel).suffix.lower()
    return {".md": "text/markdown", ".jsonl": "application/json", ".json": "application/json"}.get(
        suffix, "application/octet-stream")


def run_baseline_mode(counter: ApiCounter, state: dict[str, Any], stats: dict[str, int],
                      includes: tuple[str, ...] = BASELINE_INCLUDES) -> None:
    """One-off backfill for Drive files that predate the change-feed baseline.

    Files created before the state's startPageToken never appear in LIST_CHANGES, so
    the folder map knows their paths but they were never downloaded. This mode takes
    candidates from state['drive_paths'] only (no listing call), keeps the ones missing
    from state['files'] that match ``includes``, and does one DOWNLOAD_FILE per file.
    """
    folders = state.get("folders") or {}
    drive_paths = state.get("drive_paths") or {}
    files = state.setdefault("files", {})
    known_by_id: dict[str, str] = {}
    for rel, bucket in files.items():
        if isinstance(bucket, dict):
            for fid in bucket:
                known_by_id[fid] = rel

    def included(rel: str) -> bool:
        for inc in includes:
            if rel == inc or rel.startswith(inc if inc.endswith("/") else inc + "/"):
                return True
        return False

    wanted = sorted(
        (rel, fid) for fid, rel in drive_paths.items()
        if isinstance(rel, str) and fid not in folders and included(rel)
        and known_by_id.get(fid) != rel
    )
    for rel, fid in wanted:
        content = _download_file(counter, fid, None)
        local = TARGET / rel
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(content)
        bucket = _entry_bucket(state, rel)
        bucket[fid] = {
            "id": fid,
            "name": Path(rel).name,
            "local_rel": rel,
            "local_md5": hashlib.md5(content).hexdigest(),
            "size": len(content),
            "mimeType": _baseline_mime(rel),
            "pulled_at": utcnow(),
            "baseline": True,
        }
        files[rel] = bucket
        save_state(state)
        stats["downloaded"] += 1
        print(f"pull_drive baseline: {rel} ({len(content)} bytes)")
    print(f"pull_drive baseline: candidates={len(wanted)} downloaded={stats['downloaded']}")


# ---------------------------------------------------------------- prune dry-run

def prune_dry_run(
    state: dict[str, Any], drive_ids: set[str], drive_paths: Optional[dict[str, str]] = None
) -> list[dict[str, Any]]:
    """Classify local mirror files vs. Drive. Never deletes anything."""
    state_files = state.get("files", {})
    current = set(drive_ids)
    paths = drive_paths or {}
    candidates: list[dict[str, Any]] = []
    if TARGET.is_dir():
        for local in sorted(TARGET.rglob("*")):
            if not local.is_file() or local.is_symlink():
                continue
            rel = local.relative_to(TARGET).as_posix()
            bucket = state_files.get(rel)
            ids_here = [e.get("id") for e in (bucket.values() if isinstance(bucket, dict) else []) if e and e.get("id")]
            if ids_here:
                if current and not any(i in current for i in ids_here):
                    candidates.append({"rel": rel, "kind": "stale_on_drive", "state_ids": ids_here})
                    continue
                # Same file id now lives at a different Drive path (moved/renamed, e.g. pending -> ingested).
                if paths and all(paths.get(i) and paths.get(i) != rel for i in ids_here):
                    candidates.append(
                        {"rel": rel, "kind": "stale_moved", "state_ids": ids_here,
                         "drive_paths": [paths.get(i) for i in ids_here]}
                    )
                continue
            candidates.append({"rel": rel, "kind": "untracked_local", "state_ids": []})
    return candidates


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--prune-dry-run", action="store_true", help="report stale/untracked mirror files; delete nothing")
    ap.add_argument("--baseline", action="store_true",
                    help="one-off backfill: download drive_paths files missing from state (scoped by --baseline-include)")
    ap.add_argument("--baseline-include", action="append", default=None,
                    help="path prefix for --baseline (repeatable; default: reports/, logs/, gemini-prompt.md)")
    args = ap.parse_args()

    # Low priority: shed first (SOFT_STOP) while the last 15% is reserved for
    # critical inbox/preflight calls; dry-run still performs live reads.
    counter = ApiCounter(job_id=PULL_JOB_ID, priority="low", caller_type="script", dry_run=args.prune_dry_run)
    started = time.monotonic()
    state = load_state(STATE_PATH)

    lock = RunLock(LOCK_PATH, stale_min=LOCK_STALE_MIN)
    if not lock.acquire():
        line = f"{utcnow()} pull_drive status=locked api_list_calls=0 api_meta_calls=0 api_download_calls=0 api_errors=0 skipped=0 downloaded=0 duration_ms=0 message='another pull_drive run holds the lock'"
        append_run_log(LOG_PATH, line)
        print("pull_drive: another run holds the lock; exiting cleanly (status=locked)")
        return 0

    status = "ok"
    mode = "changes"
    stats: dict[str, int] = {
        "skipped": 0,
        "downloaded": 0,
        "pending_tracked": 0,
        "skipped_folder": 0,
        "skipped_trashed": 0,
        "unresolved": 0,
        "folders_refreshed": 0,
        "fallback": 0,
    }

    try:
        state["last_run_at"] = utcnow()
        if args.baseline:
            mode = "baseline"
            run_baseline_mode(counter, state, stats, tuple(args.baseline_include or BASELINE_INCLUDES))
        else:
            try:
                run_changes_mode(counter, state, stats)
            except QuotaBlocked:
                raise
            except Exception as exc:  # noqa: BLE001 -- changes API unavailable: fall back to Option B
                msg = str(exc)
                code = exc.code if isinstance(exc, ConnectorError) else ""
                if "429" in f"{code} {msg}" or "401" in f"{code} {msg}" or "403" in f"{code} {msg}":
                    raise
                stats["fallback"] += 1
                mode = "fallback"
                run_fallback_mode(counter, state, stats)

        if args.prune_dry_run:
            drive_ids = set(state.get("drive_ids", []))
            report = prune_dry_run(state, drive_ids, state.get("drive_paths") or {})
            stale = [r for r in report if r["kind"] == "stale_on_drive"]
            moved = [r for r in report if r["kind"] == "stale_moved"]
            untracked = [r for r in report if r["kind"] == "untracked_local"]
            print("pull_drive --prune-dry-run (no deletions):")
            if stale:
                print("  STALE-ON-DRIVE (in state, absent from Drive listing -- prune candidates, verify before deleting):")
                for r in stale:
                    print(f"    - {r['rel']}  state_ids={r['state_ids']}")
            else:
                print("  STALE-ON-DRIVE: none")
            if moved:
                print("  STALE-MOVED (same Drive id now lives at a different path -- mirror copy is outdated):")
                for r in moved:
                    print(f"    - {r['rel']}  state_ids={r['state_ids']} drive_paths={r['drive_paths']}")
            else:
                print("  STALE-MOVED: none")
            if untracked:
                print("  UNTRACKED-LOCAL (not in state, never downloaded by pull_drive -- e.g. locally written reports):")
                for r in untracked:
                    print(f"    - {r['rel']}")
            else:
                print("  UNTRACKED-LOCAL: none")
            print(f"  total={len(report)} stale={len(stale)} moved={len(moved)} untracked={len(untracked)}")
            status = "prune_dry_run"

        save_state(state)
    except SystemExit:
        raise
    except QuotaBlocked as exc:
        # Non-storm skip: quota circuit is open (or soft-stopped). Zero outbound
        # calls, exit 0 so cron does not raise a noisy [CRON_FAILURE].
        status = exc.decision
        list_calls = counter.ops.get("GET_CHANGES_START_PAGE_TOKEN", 0) + counter.ops.get("LIST_CHANGES", 0) + counter.ops.get("FIND_FILE", 0)
        meta_calls = sum(v for k, v in counter.ops.items() if k not in ("GET_CHANGES_START_PAGE_TOKEN", "LIST_CHANGES", "FIND_FILE", "DOWNLOAD_FILE", "EXPORT_GOOGLE_WORKSPACE_FILE"))
        download_calls = counter.ops.get("DOWNLOAD_FILE", 0) + counter.ops.get("EXPORT_GOOGLE_WORKSPACE_FILE", 0)
        line = (
            f"{utcnow()} pull_drive status={status} mode={mode} "
            f"api_list_calls={list_calls} api_meta_calls={meta_calls} api_download_calls={download_calls} "
            f"api_errors={counter.errors} skipped={stats['skipped']} downloaded={stats['downloaded']} "
            f"duration_ms={counter.duration_ms} reason={redact(exc.reason)}"
        )
        append_run_log(LOG_PATH, line)
        print(f"pull_drive: {status} (quota guard) reason={redact(exc.reason)}")
        lock.release()
        return 0
    except Exception as exc:  # noqa: BLE001
        status = "error"
        code = 3
        msg = str(exc)
        exc_code = exc.code if isinstance(exc, ConnectorError) else ""
        if "429" in f"{exc_code} {msg}":
            code = 75
        elif "401" in f"{exc_code} {msg}" or "403" in f"{exc_code} {msg}":
            code = 2
        line = (
            f"{utcnow()} pull_drive status={status} mode={mode} "
            f"api_list_calls={counter.ops.get('GET_CHANGES_START_PAGE_TOKEN', 0) + counter.ops.get('LIST_CHANGES', 0) + counter.ops.get('FIND_FILE', 0)} "
            f"api_meta_calls={sum(v for k, v in counter.ops.items() if k not in ('GET_CHANGES_START_PAGE_TOKEN', 'LIST_CHANGES', 'FIND_FILE', 'DOWNLOAD_FILE', 'EXPORT_GOOGLE_WORKSPACE_FILE'))} "
            f"api_download_calls={counter.ops.get('DOWNLOAD_FILE', 0) + counter.ops.get('EXPORT_GOOGLE_WORKSPACE_FILE', 0)} "
            f"api_errors={counter.errors} skipped={stats['skipped']} downloaded={stats['downloaded']} "
            f"duration_ms={counter.duration_ms} error={redact(msg)}"
        )
        append_run_log(LOG_PATH, line)
        print(f"pull_drive: {status}: {redact(msg)}")
        lock.release()
        return code

    lock.release()
    duration_ms = counter.duration_ms
    list_calls = counter.ops.get("GET_CHANGES_START_PAGE_TOKEN", 0) + counter.ops.get("LIST_CHANGES", 0) + counter.ops.get("FIND_FILE", 0)
    meta_calls = sum(v for k, v in counter.ops.items() if k not in ("GET_CHANGES_START_PAGE_TOKEN", "LIST_CHANGES", "FIND_FILE", "DOWNLOAD_FILE", "EXPORT_GOOGLE_WORKSPACE_FILE"))
    download_calls = counter.ops.get("DOWNLOAD_FILE", 0) + counter.ops.get("EXPORT_GOOGLE_WORKSPACE_FILE", 0)
    line = (
        f"{utcnow()} pull_drive status={status} mode={mode} "
        f"api_list_calls={list_calls} api_meta_calls={meta_calls} "
        f"api_download_calls={download_calls} api_errors={counter.errors} "
        f"skipped={stats['skipped']} downloaded={stats['downloaded']} "
        f"pending_tracked={stats['pending_tracked']} folders_refreshed={stats['folders_refreshed']} "
        f"duration_ms={duration_ms}"
    )
    append_run_log(LOG_PATH, line)
    print(
        f"pull_drive: {status} mode={mode} calls={counter.total} "
        f"(list={list_calls} meta={meta_calls} download={download_calls} errors={counter.errors}) "
        f"skipped={stats['skipped']} downloaded={stats['downloaded']} "
        f"pending_tracked={stats['pending_tracked']} folders_refreshed={stats['folders_refreshed']} "
        f"in {duration_ms} ms"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
