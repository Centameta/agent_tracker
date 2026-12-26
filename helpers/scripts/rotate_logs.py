#!/usr/bin/env python3
"""Size-based log rotation for the Hermes helper logs.

Stdlib only, importable as a library and runnable as a cron/manual sweep:

    python3 rotate_logs.py                 # sweep all default logs
    python3 rotate_logs.py --dry-run --json
    python3 rotate_logs.py /path/to/a.log /path/to/b.log

Defaults: 2 MB max per file, 5 backups kept per file, backups gzipped
(`<name>.1.gz` … `<name>.5.gz`; `.5.gz` is dropped when shifting).

Log writers (drive_common.append_run_log, publish_preflight.log,
drive_inbox._append_log, quota_guard._log_event) call `maybe_rotate(path)`
before each append, so a log can never grow past the threshold by more than
one line even if the daily sweep never runs. The CLI sweep takes a
non-blocking flock (`/opt/data/state/rotate-logs.lock`) so two sweeps cannot
race; writers skip rotation when the lock is held.

Exit codes: 0 ok (including "nothing to rotate" and "lock held"), 2 usage
error. Rotation errors are reported per-file and do not raise.
"""
from __future__ import annotations

import argparse
import fcntl
import gzip
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Iterable, Optional

DEFAULT_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
DEFAULT_BACKUPS = 5
DEFAULT_LOG_DIR = "/opt/data/hermes_one/logs"
DEFAULT_LOCK_PATH = "/opt/data/state/rotate-logs.lock"

#: Logs rotated by a sweep when no explicit paths are given.
DEFAULT_LOG_NAMES = (
    "pull_drive.log",
    "preflight_publish.log",
    "drive_inbox.log",
    "inbox_precheck.log",
    "quota_guard.log",
    "lessons_push.log",
    "director_wake.log",
)


def log_dir() -> Path:
    return Path(os.environ.get("HERMES_ONE_LOGS_DIR", DEFAULT_LOG_DIR))


def lock_path() -> Path:
    return Path(os.environ.get("ROTATE_LOGS_LOCK", DEFAULT_LOCK_PATH))


def default_targets() -> list[Path]:
    return [log_dir() / name for name in DEFAULT_LOG_NAMES]


def _backup_path(path: Path, index: int, gzip_backups: bool) -> Path:
    suffix = f".{index}.gz" if gzip_backups else f".{index}"
    return path.with_name(path.name + suffix)


def _compress_into(src: Path, dst: Path) -> None:
    tmp = dst.with_name(dst.name + f".tmp.{os.getpid()}")
    try:
        with open(src, "rb") as fin, gzip.open(tmp, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def rotate_if_needed(
    path: str | Path,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backups: int = DEFAULT_BACKUPS,
    *,
    gzip_backups: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rotate *path* when it is at/over *max_bytes*. Never raises."""
    p = Path(path)
    result: dict[str, Any] = {
        "path": str(p),
        "rotated": False,
        "size_bytes": None,
        "max_bytes": max_bytes,
        "backups": backups,
        "dry_run": bool(dry_run),
        "error": None,
    }
    try:
        if not p.exists():
            result["missing"] = True
            return result
        size = p.stat().st_size
        result["size_bytes"] = size
        if size < max_bytes:
            return result
        result["rotated"] = True
        if dry_run:
            result["would_rotate"] = True
            return result
        if backups < 1:
            # No backups configured: truncate in place.
            p.write_bytes(b"")
            result["truncated"] = True
            return result
        # Drop the oldest backup, then shift N-1 .. 1 up by one.
        oldest = _backup_path(p, backups, gzip_backups)
        if oldest.exists():
            oldest.unlink()
        for idx in range(backups - 1, 0, -1):
            src = _backup_path(p, idx, gzip_backups)
            dst = _backup_path(p, idx + 1, gzip_backups)
            if src.exists():
                os.replace(src, dst)
        first = _backup_path(p, 1, gzip_backups)
        if gzip_backups:
            _compress_into(p, first)
            p.unlink()
        else:
            os.replace(p, first)
        result["backup"] = str(first)
    except OSError as exc:  # pragma: no cover - filesystem failure path
        result["rotated"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def maybe_rotate(
    path: str | Path,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backups: int = DEFAULT_BACKUPS,
    *,
    gzip_backups: bool = True,
) -> bool:
    """Cheap pre-append hook for log writers: rotate only when over budget.

    Skips silently when the sweep lock is held (another process is rotating)
    or on any filesystem error - logging must never fail because of rotation.
    """
    try:
        p = Path(path)
        if not p.exists() or p.stat().st_size < max_bytes:
            return False
        lp = lock_path()
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(lp, "a+") as lf:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            try:
                return bool(
                    rotate_if_needed(p, max_bytes, backups, gzip_backups=gzip_backups)["rotated"]
                )
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    except Exception:
        return False


def rotate_all(
    paths: Optional[Iterable[str | Path]] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backups: int = DEFAULT_BACKUPS,
    *,
    gzip_backups: bool = True,
    dry_run: bool = False,
    use_lock: bool = True,
) -> list[dict[str, Any]]:
    """Rotate every path in *paths* (default: the Hermes helper logs)."""
    targets = [Path(p) for p in (paths if paths is not None else default_targets())]
    results: list[dict[str, Any]] = []
    lock_file = None
    if use_lock and not dry_run:
        try:
            lp = lock_path()
            lp.parent.mkdir(parents=True, exist_ok=True)
            lock_file = open(lp, "a+")
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                lock_file.close()
                return [{"path": str(t), "rotated": False, "skipped": "lock_held"} for t in targets]
        except OSError:
            lock_file = None
    try:
        for target in targets:
            results.append(
                rotate_if_needed(
                    target, max_bytes, backups, gzip_backups=gzip_backups, dry_run=dry_run
                )
            )
    finally:
        if lock_file is not None:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                lock_file.close()
    return results


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Rotate Hermes helper logs (size-based, gzip backups).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("paths", nargs="*", help="log files to rotate (default: the Hermes helper logs)")
    ap.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="rotate at/above this size (default 2 MB)")
    ap.add_argument("--backups", type=int, default=DEFAULT_BACKUPS, help="backups to keep per log (default 5)")
    ap.add_argument("--no-gzip", action="store_true", help="keep rotated backups uncompressed")
    ap.add_argument("--dry-run", action="store_true", help="report what would rotate, change nothing")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of one line per log")
    args = ap.parse_args(argv)

    results = rotate_all(
        args.paths or None,
        max_bytes=args.max_bytes,
        backups=args.backups,
        gzip_backups=not args.no_gzip,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps({"dry_run": args.dry_run, "results": results}, sort_keys=True), flush=True)
        return 0
    rotated = [r for r in results if r.get("rotated")]
    for r in results:
        if r.get("error"):
            print(f"ERROR {r['path']}: {r['error']}", flush=True)
        elif r.get("skipped"):
            print(f"SKIP  {r['path']} ({r['skipped']})", flush=True)
        elif r.get("rotated"):
            verb = "WOULD ROTATE" if r["dry_run"] else "ROTATED"
            print(f"{verb} {r['path']} size={r['size_bytes']} backup={r.get('backup')}", flush=True)
    print(
        f"rotate_logs: checked={len(results)} rotated={len(rotated)} "
        f"max_bytes={args.max_bytes} backups={args.backups} dry_run={args.dry_run}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
