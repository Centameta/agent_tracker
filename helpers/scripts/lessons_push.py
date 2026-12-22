#!/usr/bin/env python3
"""Push the local JSONL logs and their READMEs to Drive `Hermes/reference/`.

The local files are the source of truth:

    /opt/data/hermes_one/reference/lessons.jsonl
    /opt/data/hermes_one/reference/lessons-README.md
    /opt/data/hermes_one/reference/decisions.jsonl
    /opt/data/hermes_one/reference/health.jsonl
    /opt/data/hermes_one/reference/decisions-and-health-README.md

Drive `Hermes/reference/` is a backup copy. This routine never downloads or
overwrites the local file: when the Drive copy differs from local, local wins
and the difference is printed in the run output.

Run order:
  1. Validate the whole lessons, decisions, and health logs with their
     validators (refuse on any bad line, before any Drive call).
  2. Compare each local md5 with the Drive file's `md5Checksum` (`FIND_FILE`).
  3. If the Drive copy is missing or differs: snapshot the local version into
     the backup directory (newest `--keep`, default 20, timestamped), upload,
     read back the md5 and verify it matches local.
  4. If every file already matches: skip (no Drive writes, no backups).

Exit codes: 0 ok or skipped (no change, lock held, quota circuit open),
1 refused (invalid log line), 2 local file missing/unreadable,
3 Drive/connector error, 75 rate limited.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import decisions_validate as dv  # noqa: E402
import health_validate as hv  # noqa: E402
import lessons_validate as lv  # noqa: E402
from drive_common import (  # noqa: E402
    ApiCounter,
    ConnectorError,
    QuotaBlocked,
    RunLock,
    append_run_log,
    atomic_write_json,
    gdrive,
    redact,
)

VERSION = "1.1.0"

ENV_PATH = lv.ENV_PATH
ENV_README_PATH = "LESSONS_README_PATH"
ENV_DECISIONS_README_PATH = "DECISIONS_README_PATH"
ENV_FOLDER_ID = "LESSONS_DRIVE_FOLDER_ID"
ENV_STATE = "LESSONS_PUSH_STATE"
ENV_BACKUP_DIR = "LESSONS_PUSH_BACKUP_DIR"
ENV_LOG = "LESSONS_PUSH_LOG"
ENV_LOCK = "LESSONS_PUSH_LOCK"
ENV_KEEP = "LESSONS_PUSH_KEEP"

DEFAULT_README_PATH = "/opt/data/hermes_one/reference/lessons-README.md"
DEFAULT_DECISIONS_PATH = dv.DEFAULT_DECISIONS_PATH
DEFAULT_HEALTH_PATH = hv.DEFAULT_HEALTH_PATH
DEFAULT_DECISIONS_README_PATH = "/opt/data/hermes_one/reference/decisions-and-health-README.md"
DEFAULT_FOLDER_ID = "1t045uEHxCgYpbMnK0wEKqQS4kZ38g9x0"  # Drive Hermes/reference/
DEFAULT_STATE_PATH = "/opt/data/hermes_one/state/lessons_push_state.json"
DEFAULT_BACKUP_DIR = "/opt/data/hermes_one/backups/lessons"
DEFAULT_LOG_PATH = "/opt/data/hermes_one/logs/lessons_push.log"
DEFAULT_LOCK_PATH = "/opt/data/state/lessons-push.lock"
DEFAULT_KEEP = 20
JOB_ID = os.environ.get("LESSONS_PUSH_JOB_ID", "lessons-push")
# The Drive connector occasionally returns an empty FIND_FILE result for a
# folder that has files (observed right after uploads); retry briefly and fall
# back to the last pushed state before deciding a file is missing.
FIND_RETRIES = int(os.environ.get("LESSONS_PUSH_FIND_RETRIES", "3"))
FIND_RETRY_DELAY = float(os.environ.get("LESSONS_PUSH_FIND_RETRY_DELAY", "1.0"))

# (asset key, file name in the Drive reference folder, Drive mime type)
ASSETS = (
    ("log", "lessons.jsonl", "text/plain"),
    ("readme", "lessons-README.md", "text/markdown"),
    ("decisions_log", "decisions.jsonl", "text/plain"),
    ("health_log", "health.jsonl", "text/plain"),
    ("decisions_readme", "decisions-and-health-README.md", "text/markdown"),
)
REQUIRED_ASSETS = ("log", "decisions_log", "health_log")


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def utc_stamp(now: Optional[dt.datetime] = None) -> str:
    return (now or utc_now()).strftime("%Y%m%dT%H%M%S%fZ")


def md5_text(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- backups


def _split_name(name: str) -> tuple[str, str]:
    path = Path(name)
    return path.stem, path.suffix


def list_backups(backup_dir: Path, asset_name: str) -> list[Path]:
    """Return the timestamped snapshots of `asset_name`, oldest first."""
    stem, suffix = _split_name(asset_name)
    if not backup_dir.is_dir():
        return []
    return sorted(backup_dir.glob(f"{stem}-*{suffix}"))


def prune_backups(backups: list[Path], keep: int) -> list[Path]:
    """Delete all but the newest `keep` snapshots; returns the removed paths."""
    keep = max(1, keep)
    ordered = sorted(set(backups))
    removed: list[Path] = []
    if len(ordered) > keep:
        for path in ordered[:-keep]:
            try:
                path.unlink()
                removed.append(path)
            except OSError:
                pass
    return removed


def backup_if_changed(
    path: Path,
    backup_dir: Path,
    asset_name: str,
    *,
    keep: int = DEFAULT_KEEP,
    now: Optional[dt.datetime] = None,
) -> tuple[Optional[Path], bool]:
    """Snapshot `path` into `backup_dir` when its content differs from the newest snapshot.

    Returns `(snapshot_path, created)`. Snapshots are named
    `<stem>-<YYYYMMDDTHHMMSSffffffZ><suffix>`; older ones beyond `keep` are pruned.
    """
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    existing = list_backups(backup_dir, asset_name)
    if existing:
        try:
            if hashlib.sha256(existing[-1].read_bytes()).hexdigest() == digest:
                return existing[-1], False
        except OSError:
            pass

    backup_dir.mkdir(parents=True, exist_ok=True)
    stem, suffix = _split_name(asset_name)
    base = backup_dir / f"{stem}-{utc_stamp(now)}{suffix}"
    target = base
    counter = 1
    while target.exists():
        target = backup_dir / f"{base.stem}-{counter}{base.suffix}"
        counter += 1
    tmp = target.with_name(target.name + f".tmp.{os.getpid()}")
    tmp.write_bytes(content)
    os.replace(tmp, target)
    prune_backups(existing + [target], keep)
    return target, True


# ---------------------------------------------------------------- Drive helpers


def list_folder_files(counter: ApiCounter, folder_id: str) -> dict[str, dict[str, Any]]:
    """Return `{name: metadata}` for the Drive folder, retrying empty listings.

    One listing call covers both the log and the README; the connector can
    return a spurious empty file list, so an empty result is retried
    `FIND_RETRIES` times.
    """
    attempts = max(1, FIND_RETRIES)
    for attempt in range(attempts):
        data = gdrive(
            counter,
            "FIND_FILE",
            {
                "folder_id": folder_id,
                "q": "trashed = false",
                "fields": "files(id,name,mimeType,size,modifiedTime,md5Checksum)",
                "pageSize": 200,
            },
        )
        files = data.get("files") if isinstance(data, dict) else None
        if files:
            return {f["name"]: f for f in files if isinstance(f, dict) and f.get("name")}
        if attempt + 1 < attempts:
            time.sleep(FIND_RETRY_DELAY)
    return {}


def find_drive_file(counter: ApiCounter, folder_id: str, name: str) -> Optional[dict[str, Any]]:
    """Return the Drive metadata for `name` in `folder_id`, or None.

    An empty result is retried `FIND_RETRIES` times because the connector can
    return a spurious empty file list; a real miss costs the retry delay.
    """
    attempts = max(1, FIND_RETRIES)
    for attempt in range(attempts):
        data = gdrive(
            counter,
            "FIND_FILE",
            {
                "folder_id": folder_id,
                "q": f"name = '{name}' and trashed = false",
                "fields": "files(id,name,mimeType,size,modifiedTime,md5Checksum)",
                "pageSize": 10,
            },
        )
        files = data.get("files") if isinstance(data, dict) else None
        if files:
            return files[0]
        if attempt + 1 < attempts:
            time.sleep(FIND_RETRY_DELAY)
    return None


def upload_text(
    counter: ApiCounter,
    folder_id: str,
    name: str,
    content: str,
    mime_type: str,
    existing: Optional[dict[str, Any]],
) -> tuple[str, str]:
    """Create or update `name` in `folder_id`; returns `(file_id, action)`."""
    if existing and existing.get("id"):
        gdrive(
            counter,
            "EDIT_FILE",
            {"file_id": existing["id"], "content": content, "mime_type": mime_type},
        )
        return existing["id"], "updated"
    data = gdrive(
        counter,
        "CREATE_FILE_FROM_TEXT",
        {
            "file_name": name,
            "mime_type": mime_type,
            "parent_id": folder_id,
            "text_content": content,
        },
    )
    fid = None
    if isinstance(data, dict):
        fid = data.get("id")
        if not fid and isinstance(data.get("file"), dict):
            fid = data["file"].get("id")
    if not fid:
        found = find_drive_file(counter, folder_id, name)
        fid = found.get("id") if found else None
    if not fid:
        raise ConnectorError(f"upload of {name} returned no file id", "UPLOAD_FAILED")
    return fid, "created"


# ---------------------------------------------------------------- sync


def _asset_specs(
    lessons_path: Path,
    readme_path: Path,
    decisions_path: Path,
    health_path: Path,
    decisions_readme_path: Path,
) -> list[tuple[str, Path, str, str]]:
    paths = {
        "log": lessons_path,
        "readme": readme_path,
        "decisions_log": decisions_path,
        "health_log": health_path,
        "decisions_readme": decisions_readme_path,
    }
    return [(key, paths[key], name, mime) for key, name, mime in ASSETS]


def load_state(path: Path) -> dict[str, Any]:
    """Return the last pushed state, or `{}` when missing/corrupt."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def run_sync(
    *,
    lessons_path: Path,
    readme_path: Path,
    decisions_path: Path,
    health_path: Path,
    decisions_readme_path: Path,
    folder_id: str,
    backup_dir: Path,
    keep: int,
    counter: ApiCounter,
    dry_run: bool = False,
    now: Optional[dt.datetime] = None,
    prior_state: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Validate, compare hashes, back up and push changed files. No printing here."""
    result: dict[str, Any] = {
        "action": "skipped",
        "exit_code": 0,
        "dry_run": dry_run,
        "lines": 0,
        "notes": [],
        "errors": [],
        "assets": {},
    }

    # 1. Every local log must exist and be valid before any Drive call.
    all_errors: list[str] = []
    for name, path, validator in (
        ("lessons.jsonl", lessons_path, lv),
        ("decisions.jsonl", decisions_path, dv),
        ("health.jsonl", health_path, hv),
    ):
        try:
            log_text = path.read_text(encoding="utf-8")
        except OSError as exc:
            result["action"] = "error"
            result["exit_code"] = 2
            result["errors"].append(f"cannot read local {name} at {path}: {exc.strerror or exc}")
            return result
        count, errors = validator.validate_text(log_text)
        if name == "lessons.jsonl":
            result["lines"] = count
        all_errors.extend(f"{name} line {item['line']}: {item['error']}" for item in errors)
    if all_errors:
        result["action"] = "refused"
        result["exit_code"] = 1
        result["errors"] = all_errors
        return result

    # 2. Compare each local file with the Drive copy (metadata only, never download).
    folder_files = list_folder_files(counter, folder_id)
    pending: list[tuple[str, dict[str, Any]]] = []
    payloads: dict[str, tuple[str, Optional[dict[str, Any]]]] = {}
    for key, path, name, mime in _asset_specs(
        lessons_path, readme_path, decisions_path, health_path, decisions_readme_path
    ):
        if not path.is_file():
            if key in REQUIRED_ASSETS:
                result["action"] = "error"
                result["exit_code"] = 2
                result["errors"].append(f"local {name} missing: {path}")
                return result
            result["assets"][key] = {"name": name, "path": str(path), "status": "missing_local"}
            result["notes"].append(f"local {name} not found at {path}; skipping its backup")
            continue

        text = path.read_text(encoding="utf-8")
        local_md5 = md5_text(text)
        drive = folder_files.get(name)
        if drive is None and not folder_files:
            drive = find_drive_file(counter, folder_id, name)
        prior = ((prior_state or {}).get("assets") or {}).get(key) or {}
        from_state = False
        if not drive and prior.get("drive_id"):
            if prior.get("local_md5") == local_md5:
                info = {
                    "name": name,
                    "path": str(path),
                    "mime": mime,
                    "local_md5": local_md5,
                    "sha256": sha256_text(text),
                    "drive_id": prior.get("drive_id"),
                    "drive_md5": prior.get("drive_md5_after") or prior.get("local_md5"),
                    "status": "unchanged",
                }
                result["assets"][key] = info
                payloads[key] = (text, None)
                result["notes"].append(
                    f"Drive listing returned no entry for {name}; local md5 matches the last pushed state "
                    f"({local_md5}), skipping to avoid a duplicate"
                )
                continue
            drive = {"id": prior["drive_id"], "name": name, "md5Checksum": None}
            from_state = True
            result["notes"].append(
                f"Drive listing returned no entry for {name}; editing the known file id "
                f"{prior['drive_id']} from the last pushed state (local wins)"
            )
        drive_md5 = drive.get("md5Checksum") if isinstance(drive, dict) else None
        info: dict[str, Any] = {
            "name": name,
            "path": str(path),
            "mime": mime,
            "local_md5": local_md5,
            "sha256": sha256_text(text),
            "drive_id": drive.get("id") if isinstance(drive, dict) else None,
            "drive_md5": drive_md5,
        }
        payloads[key] = (text, drive)
        if drive and not from_state and drive_md5 == local_md5:
            info["status"] = "unchanged"
        elif drive:
            info["status"] = "drive_differs"
            if not from_state:
                result["notes"].append(
                    f"Drive copy of {name} differs from local (drive_md5={drive_md5}, "
                    f"local_md5={local_md5}); local wins, pushing local over Drive"
                )
            pending.append((key, info))
        else:
            info["status"] = "missing_on_drive"
            result["notes"].append(
                f"Drive copy of {name} is missing from the reference folder; creating it from local"
            )
            pending.append((key, info))
        result["assets"][key] = info

    if not pending:
        result["action"] = "skipped"
        return result

    # 3. Snapshot, upload and verify each changed file.
    for key, info in pending:
        path = Path(info["path"])
        if dry_run:
            info["status"] = "would_push"
            info["backup"] = "dry-run (not written)"
            continue
        backup, created = backup_if_changed(path, backup_dir, info["name"], keep=keep, now=now)
        info["backup"] = str(backup) if backup else None
        info["backup_created"] = created
        text, existing = payloads[key]
        fid, upload_action = upload_text(counter, folder_id, info["name"], text, info["mime"], existing)
        info["drive_id"] = fid
        info["upload"] = upload_action
        check = find_drive_file(counter, folder_id, info["name"])
        check_md5 = check.get("md5Checksum") if isinstance(check, dict) else None
        info["drive_md5_after"] = check_md5
        if check_md5 != info["local_md5"]:
            result["action"] = "error"
            result["exit_code"] = 3
            result["errors"].append(
                f"readback md5 mismatch for {info['name']}: drive={check_md5} local={info['local_md5']}"
            )
            return result
        info["status"] = "pushed"

    result["action"] = "pushed"
    return result


# ---------------------------------------------------------------- state / output


def write_state(state_path: Path, result: dict[str, Any], folder_id: str, now: Optional[dt.datetime] = None) -> None:
    stamp = (now or utc_now()).isoformat()
    state: dict[str, Any] = {
        "version": 1,
        "last_run_at": stamp,
        "last_action": result["action"],
        "drive_folder_id": folder_id,
        "lines": result.get("lines"),
        "assets": result.get("assets", {}),
    }
    if result["action"] == "pushed":
        state["last_pushed_at"] = stamp
    atomic_write_json(state_path, state)


def _is_rate_limit(exc: ConnectorError) -> bool:
    text = f"{exc.code} {exc}".lower()
    return "429" in text or "rate limit" in text or "rate_limit" in text


def format_result(result: dict[str, Any]) -> str:
    action = result["action"]
    prefix = "lessons-push: "
    if action == "refused":
        return prefix + f"refused: invalid local log ({len(result['errors'])} error(s)); nothing pushed"
    if action == "error":
        return prefix + "error: " + "; ".join(result["errors"])
    if action == "skipped":
        assets = result.get("assets", {})
        parts = [
            f"{info['name']} md5={info.get('local_md5')}"
            for info in assets.values()
            if info.get("local_md5")
        ]
        return prefix + "skipped (no change) " + " ".join(parts)
    parts = []
    for info in result.get("assets", {}).values():
        if not info:
            continue
        if info.get("status") == "pushed":
            backup = info.get("backup") or "none"
            parts.append(
                f"{info['name']} ({info.get('upload')}, id={info.get('drive_id')}, "
                f"md5={info.get('local_md5')}, backup={backup})"
            )
        elif info.get("status") == "would_push":
            parts.append(f"{info['name']} (would push, md5={info.get('local_md5')}, backup=dry-run)")
    suffix = " [dry-run: nothing written]" if result.get("dry_run") else ""
    return prefix + "pushed " + ", ".join(parts) + suffix


def _log(log_path: Path, result: dict[str, Any]) -> None:
    stamp = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    assets = result.get("assets", {})
    fields = [
        f"{stamp}",
        f"action={result['action']}",
        f"dry_run={str(bool(result.get('dry_run'))).lower()}",
        f"lines={result.get('lines', 0)}",
    ]
    for key, info in assets.items():
        if info:
            fields.append(f"{key}_status={info.get('status')}")
            if info.get("local_md5"):
                fields.append(f"{key}_md5={info.get('local_md5')}")
            if info.get("drive_id"):
                fields.append(f"{key}_drive_id={info.get('drive_id')}")
    if result.get("errors"):
        fields.append("errors=" + redact("; ".join(result["errors"]))[:300])
    try:
        append_run_log(log_path, " ".join(fields))
    except OSError:
        pass


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--path", help=f"local lessons.jsonl (default: ${ENV_PATH} or {lv.DEFAULT_LESSONS_PATH})")
    parser.add_argument(
        "--readme-path",
        help=f"local lessons-README.md (default: ${ENV_README_PATH} or {DEFAULT_README_PATH})",
    )
    parser.add_argument(
        "--decisions-path",
        help=f"local decisions.jsonl (default: ${dv.ENV_PATH} or {DEFAULT_DECISIONS_PATH})",
    )
    parser.add_argument(
        "--health-path",
        help=f"local health.jsonl (default: ${hv.ENV_PATH} or {DEFAULT_HEALTH_PATH})",
    )
    parser.add_argument(
        "--decisions-readme-path",
        help=(
            f"local decisions-and-health-README.md (default: ${ENV_DECISIONS_README_PATH} "
            f"or {DEFAULT_DECISIONS_README_PATH})"
        ),
    )
    parser.add_argument(
        "--folder-id",
        default=os.environ.get(ENV_FOLDER_ID, DEFAULT_FOLDER_ID),
        help=f"Drive reference folder id (default: ${ENV_FOLDER_ID} or {DEFAULT_FOLDER_ID})",
    )
    parser.add_argument("--state", default=os.environ.get(ENV_STATE, DEFAULT_STATE_PATH))
    parser.add_argument("--backup-dir", default=os.environ.get(ENV_BACKUP_DIR, DEFAULT_BACKUP_DIR))
    parser.add_argument("--keep", type=int, default=int(os.environ.get(ENV_KEEP, DEFAULT_KEEP)))
    parser.add_argument("--log", default=os.environ.get(ENV_LOG, DEFAULT_LOG_PATH))
    parser.add_argument("--lock", default=os.environ.get(ENV_LOCK, DEFAULT_LOCK_PATH))
    parser.add_argument("--dry-run", action="store_true", help="validate and compare only; no backups, uploads or state writes")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"lessons_push {VERSION}")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    lessons_path = lv.resolve_path(args.path)
    readme_path = Path(args.readme_path or os.environ.get(ENV_README_PATH) or DEFAULT_README_PATH)
    decisions_path = dv.resolve_path(args.decisions_path)
    health_path = hv.resolve_path(args.health_path)
    decisions_readme_path = Path(
        args.decisions_readme_path
        or os.environ.get(ENV_DECISIONS_README_PATH)
        or DEFAULT_DECISIONS_README_PATH
    )
    backup_dir = Path(args.backup_dir)
    log_path = Path(args.log)
    lock = RunLock(args.lock, stale_min=25)
    if not lock.acquire():
        print("lessons-push: another run holds the lock; exiting cleanly (status=locked)")
        _log(log_path, {"action": "skipped", "lines": 0, "assets": {}, "errors": []})
        return 0
    try:
        counter = ApiCounter(job_id=JOB_ID, priority="low", caller_type="script", dry_run=args.dry_run)
        try:
            result = run_sync(
                lessons_path=lessons_path,
                readme_path=readme_path,
                decisions_path=decisions_path,
                health_path=health_path,
                decisions_readme_path=decisions_readme_path,
                folder_id=args.folder_id,
                backup_dir=backup_dir,
                keep=args.keep,
                counter=counter,
                dry_run=args.dry_run,
                prior_state=load_state(Path(args.state)),
            )
        except QuotaBlocked as exc:
            print(f"lessons-push: {exc.decision} (quota guard) reason={redact(exc.reason)}")
            _log(log_path, {"action": "skipped", "lines": 0, "assets": {}, "errors": [], "dry_run": args.dry_run})
            return 0
        except ConnectorError as exc:
            message = f"lessons-push: Drive error: {redact(exc)}"
            print(message, file=sys.stderr)
            _log(log_path, {"action": "error", "lines": 0, "assets": {}, "errors": [message]})
            return 75 if _is_rate_limit(exc) else 3
    finally:
        lock.release()

    if not args.dry_run and result["action"] == "pushed":
        write_state(Path(args.state), result, args.folder_id)
    _log(log_path, result)

    if args.json:
        payload = {k: v for k, v in result.items() if k != "errors"}
        if result["errors"]:
            payload["errors"] = result["errors"]
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for note in result["notes"]:
            print(f"NOTE: {note}")
        if result["action"] in ("refused", "error"):
            for line in result["errors"]:
                print(f"  {line}", file=sys.stderr)
            print(format_result(result), file=sys.stderr)
        else:
            print(format_result(result))
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
