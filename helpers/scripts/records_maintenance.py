#!/usr/bin/env python3
"""Daily maintenance for Hermes's active agent records.

Checks the local source-of-truth records and reference docs for schema errors,
duplicates, stale entries, and conflicting rules:

- `/opt/data/hermes_one/reference/decisions.jsonl` (`$RECORDS_REFERENCE_DIR`)
- `/opt/data/hermes_one/reference/lessons.jsonl`
- `/opt/data/hermes_one/reference/health.jsonl`
- `/opt/data/memories/MEMORY.md` and `USER.md` (`$RECORDS_MEMORIES_DIR`)
- markdown reference docs in the local reference folder, the Drive mirror, and
  the repo `reference/` folder (override with repeatable `--reference-doc-dir`)

Safe fixes (clear, unambiguous conflicts):

- A record that a newer valid record supersedes (`supersedes`) is marked
  `superseded` (decisions) or `retired` (lessons) in place. The line is never
  deleted or reordered; only its `status` field changes.
- Exact duplicate decision/lesson lines keep the newest line active and mark
  the older copies inactive the same way.
- Exact duplicate memory entries keep the last entry and prefix older copies
  with `[INACTIVE <date>: duplicate of entry N]` (text preserved).

Everything ambiguous or workflow-affecting (schema errors, dangling or
ambiguous `supersedes`, conflicting memory topics, duplicate markdown
headings/lines, stale path references, duplicate health weeks) is left
untouched and listed in the report under `hermes_one/reports/maintenance/`
(`records_maintenance_<YYYY-MM-DD>.md`). Never calls Drive, never deletes
lines, and validates every JSONL log before and after any change.

Exit codes: 0 run complete and all three JSONL logs valid after maintenance,
1 a JSONL log is still invalid (schema error left untouched), 2 usage or I/O
error. Supports `--dry-run`, `--date`, `--stale-days`, `--json`, `--version`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import decisions_validate as dv  # noqa: E402
import health_validate as hv  # noqa: E402
import lessons_validate as lv  # noqa: E402
from drive_common import RunLock  # noqa: E402

VERSION = "1.1.0"

ENV_LOCK = "RECORDS_MAINTENANCE_LOCK"
DEFAULT_LOCK_PATH = "/opt/data/state/records-maintenance.lock"

ENV_REFERENCE_DIR = "RECORDS_REFERENCE_DIR"
DEFAULT_REFERENCE_DIR = "/opt/data/hermes_one/reference"
ENV_MEMORIES_DIR = "RECORDS_MEMORIES_DIR"
DEFAULT_MEMORIES_DIR = "/opt/data/memories"
ENV_DOC_DIRS = "RECORDS_REFERENCE_DOC_DIRS"
DEFAULT_DOC_DIRS = (
    "/opt/data/hermes_one/reference",
    "/opt/data/hermes_one/drive/reference",
    "/workspace/agent_tracker/reference",
)
ENV_REPORTS_DIR = "RECORDS_MAINTENANCE_REPORTS_DIR"
DEFAULT_REPORTS_DIR = "/opt/data/hermes_one/reports/maintenance"
ENV_BACKUP_DIR = "RECORDS_MAINTENANCE_BACKUP_DIR"
DEFAULT_BACKUP_DIR = "/opt/data/hermes_one/backups/records-maintenance"

DEFAULT_STALE_DAYS = 90

_SUPERSEDES_RE = re.compile(r"(?:(?P<date>\d{4}-\d{2}-\d{2})\s+)?(?P<task>t_[0-9a-z_]+)", re.IGNORECASE)
_MEMORY_INACTIVE_RE = re.compile(r"^\[INACTIVE \d{4}-\d{2}-\d{2}:")
_MEMORY_LABEL_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 _-]{1,24}):\s")
_PATH_RE = re.compile(r"(?<![\w/])/(?:opt|workspace|usr|etc)/[A-Za-z0-9_.@/<>*{}$-]+")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_TABLE_RULE_RE = re.compile(r"^[|\-: ]+$")
_KV_RE = re.compile(r"^\s*[-*]\s+([A-Za-z][A-Za-z0-9 _-]{1,24}):\s+(.+?)\s*$")

DECISIONS_KEY_FIELDS = ("date", "task_id", "decision", "why", "alternatives")
LESSONS_KEY_FIELDS = ("date", "task_id", "category", "lesson", "rule", "evidence")


def utc_today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def _parse_supersedes(value: str) -> list[tuple[str | None, str]]:
    """Return `(date|None, task_id)` tokens from a `supersedes` field."""
    tokens: list[tuple[str | None, str]] = []
    for match in _SUPERSEDES_RE.finditer(value):
        tokens.append((match.group("date"), match.group("task").lower()))
    return tokens


def _record_label(record: dict[str, Any], line_no: int) -> str:
    return f"line {line_no} ({record.get('date', '?')} {record.get('task_id', '?')})"


def _load_jsonl(path: Path, validator: Any) -> tuple[list[tuple[int, dict[str, Any]]], list[str], int]:
    """Parse one JSONL log. Returns `(entries, schema_errors, line_count)`."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OSError(f"cannot read {path}: {exc.strerror or exc}") from exc
    count, errors = validator.validate_text(text)
    schema_errors = [f"{path.name}:{item['line']}: {item['error']}" for item in errors]
    entries: list[tuple[int, dict[str, Any]]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            entries.append((number, record))
    return entries, schema_errors, count


def _serialize_line(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def _atomic_write(path: Path, text: str) -> None:
    """Write `text` to `path` through a temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _backup(path: Path, backup_dir: Path, stamp: str) -> Path | None:
    """Copy `path` into `backup_dir` before modifying it; returns the copy path."""
    if not path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{path.name}-{stamp}"
    target.write_bytes(path.read_bytes())
    return target


def _apply_jsonl_status_changes(
    path: Path,
    entries: list[tuple[int, dict[str, Any]]],
    changes: dict[int, dict[str, Any]],
    validator: Any,
) -> list[str]:
    """Rewrite only the changed lines in place (line order and other fields kept)."""
    if not changes:
        return []
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    problems: list[str] = []
    for line_no, record in sorted(changes.items()):
        errors = validator.validate_record(record)
        if errors:
            problems.append(f"{path.name}:{line_no}: refusing change: " + "; ".join(errors))
            continue
        lines[line_no - 1] = _serialize_line(record)
    if problems:
        return problems
    new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    _, errors = validator.validate_text(new_text)
    if errors:
        return [f"{path.name}: refusing change, result invalid: {e['error']}" for e in errors]
    _atomic_write(path, new_text)
    return []


def _effective_status(changes: dict[int, dict[str, Any]], entries: list[tuple[int, dict[str, Any]]], line_no: int) -> str | None:
    if line_no in changes:
        return changes[line_no].get("status")
    for ln, record in entries:
        if ln == line_no:
            return record.get("status")
    return None


def plan_supersession(
    log_name: str,
    entries: list[tuple[int, dict[str, Any]]],
    changes: dict[int, dict[str, Any]],
    *,
    inactive_status: str,
    active_statuses: tuple[str, ...],
    actions: list[str],
    flags: list[str],
) -> None:
    """Mark older records superseded by a newer valid record (in place, status only)."""
    for line_no, record in entries:
        raw = record.get("supersedes")
        if not isinstance(raw, str) or not raw.strip():
            continue
        tokens = _parse_supersedes(raw)
        if not tokens:
            flags.append(
                f"{log_name}: {_record_label(record, line_no)} has unparsable supersedes={raw!r} (left untouched)"
            )
            continue
        for token_date, token_task in tokens:
            candidates = [
                (ln, rec)
                for ln, rec in entries
                if ln != line_no and str(rec.get("task_id", "")).lower() == token_task
            ]
            if token_date:
                dated = [(ln, rec) for ln, rec in candidates if rec.get("date") == token_date]
                if not dated:
                    flags.append(
                        f"{log_name}: {_record_label(record, line_no)} supersedes {token_date} {token_task}, "
                        "which matches no record (left untouched)"
                    )
                    continue
                candidates = dated
            if not candidates:
                flags.append(
                    f"{log_name}: {_record_label(record, line_no)} supersedes unknown record {token_task} (left untouched)"
                )
                continue
            active = [
                (ln, rec)
                for ln, rec in candidates
                if _effective_status(changes, entries, ln) in active_statuses
            ]
            if len(candidates) > 1 and len(active) != 1:
                if not active:
                    continue
                lines = ", ".join(str(ln) for ln, _ in active)
                flags.append(
                    f"{log_name}: {_record_label(record, line_no)} supersedes {token_task}, which matches "
                    f"{len(active)} active records (lines {lines}); ambiguous, left untouched"
                )
                continue
            if not active:
                continue
            target_line, target = active[0]
            if str(record.get("date", "")) < str(target.get("date", "")):
                flags.append(
                    f"{log_name}: {_record_label(record, line_no)} supersedes newer "
                    f"{_record_label(target, target_line)}; left untouched"
                )
                continue
            old_status = target.get("status")
            updated = dict(target)
            updated["status"] = inactive_status
            changes[target_line] = updated
            actions.append(
                f"{log_name}: {_record_label(target, target_line)} status {old_status} -> {inactive_status} "
                f"(superseded by {_record_label(record, line_no)})"
            )


def plan_duplicates(
    log_name: str,
    entries: list[tuple[int, dict[str, Any]]],
    changes: dict[int, dict[str, Any]],
    *,
    key_fields: tuple[str, ...],
    inactive_status: str,
    active_statuses: tuple[str, ...],
    actions: list[str],
) -> None:
    """Keep the newest exact duplicate active and mark older copies inactive."""
    groups: dict[tuple[Any, ...], list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for line_no, record in entries:
        values = tuple(record.get(name) for name in key_fields)
        if not all(isinstance(value, str) and value.strip() for value in values):
            continue
        groups[values].append((line_no, record))
    for group in groups.values():
        if len(group) < 2:
            continue
        keep_line, _ = group[-1]
        for line_no, record in group[:-1]:
            effective = _effective_status(changes, entries, line_no)
            if effective not in active_statuses:
                continue
            updated = dict(record)
            updated["status"] = inactive_status
            changes[line_no] = updated
            actions.append(
                f"{log_name}: {_record_label(record, line_no)} status {effective} -> {inactive_status} "
                f"(exact duplicate of line {keep_line})"
            )


def check_stale_jsonl(
    log_name: str,
    entries: list[tuple[int, dict[str, Any]]],
    *,
    date_field: str,
    active_statuses: tuple[str, ...],
    stale_days: int,
    today: dt.date,
    flags: list[str],
) -> None:
    """Flag active records older than `stale_days` (no change; for review)."""
    for line_no, record in entries:
        if record.get("status") not in active_statuses:
            continue
        raw_date = record.get(date_field)
        if not isinstance(raw_date, str):
            continue
        try:
            when = dt.date.fromisoformat(raw_date)
        except ValueError:
            continue
        age = (today - when).days
        if age > stale_days:
            flags.append(
                f"{log_name}: {_record_label(record, line_no)} is active and {age} days old "
                f"(> {stale_days}d); review whether it is still current"
            )


def check_health(
    path: Path,
    entries: list[tuple[int, dict[str, Any]]],
    *,
    stale_days: int,
    today: dt.date,
    flags: list[str],
    checks: list[str],
) -> None:
    """Health lines have no status field: duplicate/correction findings are flagged only."""
    seen: dict[str, list[int]] = defaultdict(list)
    by_week: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for line_no, record in entries:
        seen[_serialize_line(record)].append(line_no)
        if isinstance(record.get("week"), str):
            by_week[record["week"]].append((line_no, record))
    for line_nos in seen.values():
        if len(line_nos) > 1:
            flags.append(
                f"{path.name}: identical duplicate line(s) {', '.join(map(str, line_nos))} "
                "(no status field; left untouched)"
            )
    multi = 0
    for week, lines in by_week.items():
        if len(lines) > 1:
            multi += 1
            last_line, last = lines[-1]
            earlier_max_to = max(str(rec.get("to", "")) for _, rec in lines[:-1])
            if str(last.get("to", "")) < earlier_max_to:
                flags.append(
                    f"{path.name}: {week} last line {last_line} ends {last.get('to')} before an earlier "
                    f"line ({earlier_max_to}); correction order looks wrong (left untouched)"
                )
        last_line, last = lines[-1]
        raw_to = last.get("to")
        if isinstance(raw_to, str):
            try:
                when = dt.date.fromisoformat(raw_to)
            except ValueError:
                continue
            age = (today - when).days
            if age > stale_days:
                flags.append(
                    f"{path.name}: {week} last measurement ends {raw_to} ({age} days old, > {stale_days}d)"
                )
    if multi:
        checks.append(f"{path.name}: {multi} week(s) have multiple lines (last line wins; corrections are allowed)")


def _extract_missing_paths(text: str) -> list[str]:
    missing: list[str] = []
    seen: set[str] = set()
    for match in _PATH_RE.finditer(text):
        raw = match.group(0).rstrip(".,;:)")
        if not raw or raw in seen:
            continue
        if any(marker in raw for marker in ("*", "...", "<", ">", "{", "}", "$")):
            continue
        seen.add(raw)
        if not Path(raw).exists():
            missing.append(raw)
    return missing


def _parse_memory(text: str) -> tuple[list[str], str, bool]:
    """Split a memory file into entries on lines that are exactly `§`."""
    trailing_newline = text.endswith("\n")
    chunks: list[list[str]] = [[]]
    for line in text.splitlines():
        if line.strip() == "§":
            chunks.append([])
        else:
            chunks[-1].append(line)
    entries = ["\n".join(chunk).strip("\n") for chunk in chunks]
    return entries, "\n§\n", trailing_newline


def _render_memory(entries: list[str], separator: str, trailing_newline: bool) -> str:
    text = separator.join(entries)
    return text + ("\n" if trailing_newline else "")


def maintain_memory_file(
    path: Path,
    *,
    date_str: str,
    dry_run: bool,
    backup_dir: Path,
    stamp: str,
    flags: list[str],
    checks: list[str],
) -> list[str]:
    """Return the actions for one memory markdown file (applies them unless `dry_run`)."""
    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OSError(f"cannot read {path}: {exc.strerror or exc}") from exc
    entries, separator, trailing_newline = _parse_memory(original)
    active_indexes = [
        index
        for index, entry in enumerate(entries)
        if entry.strip() and not _MEMORY_INACTIVE_RE.match(entry.strip())
    ]
    changes: dict[int, str] = {}

    # exact duplicates: keep the last active occurrence, mark earlier ones inactive
    normalized: dict[str, list[int]] = defaultdict(list)
    for index in active_indexes:
        key = " ".join(entries[index].split()).casefold()
        normalized[key].append(index)
    for indexes in normalized.values():
        if len(indexes) < 2:
            continue
        keep = indexes[-1]
        for index in indexes[:-1]:
            changes[index] = (
                f"[INACTIVE {date_str}: duplicate of entry {keep + 1}] {entries[index]}"
            )

    # conflicting topic labels: same leading `Label:` with different text
    labels: dict[str, list[int]] = defaultdict(list)
    for index in active_indexes:
        match = _MEMORY_LABEL_RE.match(entries[index].strip())
        if match:
            labels[match.group(1).strip().casefold()].append(index)
    for label, indexes in sorted(labels.items()):
        texts = {" ".join(entries[index].split()).casefold() for index in indexes}
        if len(texts) > 1:
            where = ", ".join(str(index + 1) for index in indexes)
            flags.append(
                f"{path.name}: conflicting entries with label {label!r} at entries {where} "
                "(ambiguous; left untouched for review)"
            )

    # stale absolute paths inside active entries
    for index in active_indexes:
        for missing in _extract_missing_paths(entries[index]):
            flags.append(
                f"{path.name}: entry {index + 1} references missing path {missing} (stale; left untouched)"
            )

    checks.append(f"{path.name}: {len(active_indexes)} active entries, {len(original)} chars")

    if not changes:
        return []
    new_entries = list(entries)
    for index, new_text in changes.items():
        new_entries[index] = new_text
    file_actions = [
        f"{path.name}: entry {index + 1} marked inactive (exact duplicate)"
        for index in sorted(changes)
    ]
    if dry_run:
        return file_actions
    _backup(path, backup_dir, stamp)
    _atomic_write(path, _render_memory(new_entries, separator, trailing_newline))
    return file_actions


def check_reference_docs(
    doc_dirs: list[Path],
    *,
    flags: list[str],
    checks: list[str],
) -> int:
    """Read-only checks for markdown reference docs: duplicates, stale paths, key conflicts."""
    files: list[Path] = []
    for directory in doc_dirs:
        if directory.is_dir():
            files.extend(sorted(directory.glob("*.md")))
    kv_seen: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            flags.append(f"{path}: cannot read ({exc.strerror or exc}); skipped")
            continue
        headings: dict[str, list[int]] = defaultdict(list)
        long_lines: dict[str, list[int]] = defaultdict(list)
        for number, line in enumerate(lines, start=1):
            stripped = line.strip()
            heading = _HEADING_RE.match(stripped)
            if heading:
                headings[" ".join(heading.group(2).split()).casefold()].append(number)
                continue
            if (
                len(stripped) >= 40
                and not stripped.startswith(("|", "```", ">"))
                and not _TABLE_RULE_RE.match(stripped)
            ):
                long_lines[" ".join(stripped.split()).casefold()].append(number)
            kv = _KV_RE.match(line)
            if kv and len(kv.group(2).strip()) <= 80:
                key = (str(path.parent), kv.group(1).strip().casefold())
                kv_seen[key][kv.group(2).strip()].append(f"{path.name}:{number}")
        for heading_text, numbers in headings.items():
            if len(numbers) > 1:
                flags.append(
                    f"{path.name}: duplicate heading {heading_text!r} at lines {', '.join(map(str, numbers))}"
                )
        for line_text, numbers in long_lines.items():
            if len(numbers) > 1:
                flags.append(
                    f"{path.name}: duplicate line at lines {', '.join(map(str, numbers))} "
                    f"({line_text[:60]}...)"
                )
        for missing in _extract_missing_paths("\n".join(lines)):
            flags.append(f"{path.name}: references missing path {missing} (stale)")
    for (directory, key), values in sorted(kv_seen.items()):
        if len(values) > 1:
            where = "; ".join(
                f"{value[:40]!r} at {', '.join(locs)}" for value, locs in sorted(values.items())
            )
            flags.append(
                f"reference key {key!r} in {directory} has conflicting values: {where}"
            )
    checks.append(f"reference docs: {len(files)} markdown file(s) checked")
    return len(files)


def _render_report(
    *,
    date_str: str,
    mode: str,
    checks: list[str],
    actions: list[str],
    flags: list[str],
    validation: dict[str, dict[str, Any]],
) -> str:
    lines = [
        f"# Agent records maintenance — {date_str}",
        "",
        f"- Mode: `{mode}`",
        f"- Actions: {len(actions)} · Flags for review: {len(flags)}",
        "",
        "## Checks performed",
    ]
    lines.extend(f"- {item}" for item in checks)
    lines.append("")
    lines.append("## Actions taken" if mode == "apply" else "## Actions planned (dry-run)")
    if actions:
        lines.extend(f"- {item}" for item in actions)
    else:
        lines.append("- none")
    lines.append("")
    lines.append("## Flags for review (left untouched)")
    if flags:
        lines.extend(f"- {item}" for item in flags)
    else:
        lines.append("- none")
    lines.append("")
    lines.append("## Validation")
    for name, info in validation.items():
        state = "OK" if info["ok"] else "FAILED"
        lines.append(f"- `{name}`: {state} ({info['lines']} lines, {len(info['errors'])} error(s))")
    lines.append("")
    return "\n".join(lines)


def run_maintenance(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    today = args.date if args.date else utc_today()
    date_str = today.isoformat()
    dry_run = bool(args.dry_run)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    reference_dir = Path(args.reference_dir or os.environ.get(ENV_REFERENCE_DIR) or DEFAULT_REFERENCE_DIR)
    memories_dir = Path(args.memories_dir or os.environ.get(ENV_MEMORIES_DIR) or DEFAULT_MEMORIES_DIR)
    reports_dir = Path(args.reports_dir or os.environ.get(ENV_REPORTS_DIR) or DEFAULT_REPORTS_DIR)
    backup_dir = Path(args.backup_dir or os.environ.get(ENV_BACKUP_DIR) or DEFAULT_BACKUP_DIR)
    if args.reference_doc_dir:
        doc_dirs = [Path(item) for item in args.reference_doc_dir]
    elif os.environ.get(ENV_DOC_DIRS):
        doc_dirs = [Path(item) for item in os.environ[ENV_DOC_DIRS].split(":") if item]
    else:
        doc_dirs = [Path(item) for item in DEFAULT_DOC_DIRS]

    checks: list[str] = []
    actions: list[str] = []
    flags: list[str] = []
    schema_errors: list[str] = []

    logs = {
        "decisions.jsonl": (reference_dir / "decisions.jsonl", dv, "superseded", ("active",)),
        "lessons.jsonl": (reference_dir / "lessons.jsonl", lv, "retired", ("new", "adopted")),
        "health.jsonl": (reference_dir / "health.jsonl", hv, None, ()),
    }
    validation: dict[str, dict[str, Any]] = {}

    for name, (path, validator, inactive_status, active_statuses) in logs.items():
        try:
            entries, errors, count = _load_jsonl(path, validator)
        except OSError as exc:
            raise OSError(str(exc)) from exc
        checks.append(f"{name}: schema validation, {count} line(s), {len(errors)} schema error(s)")
        schema_errors.extend(errors)
        if errors:
            flags.append(f"{name}: {len(errors)} schema error(s) left untouched (cannot fix safely): {errors[0]}")
            validation[name] = {"ok": False, "lines": count, "errors": errors}
            continue
        changes: dict[int, dict[str, Any]] = {}
        actions_before = len(actions)
        if name == "decisions.jsonl":
            plan_supersession(
                name, entries, changes,
                inactive_status=inactive_status, active_statuses=active_statuses,
                actions=actions, flags=flags,
            )
            plan_duplicates(
                name, entries, changes,
                key_fields=DECISIONS_KEY_FIELDS, inactive_status=inactive_status,
                active_statuses=active_statuses, actions=actions,
            )
            check_stale_jsonl(
                name, entries, date_field="date", active_statuses=active_statuses,
                stale_days=args.stale_days, today=today, flags=flags,
            )
        elif name == "lessons.jsonl":
            plan_supersession(
                name, entries, changes,
                inactive_status=inactive_status, active_statuses=active_statuses,
                actions=actions, flags=flags,
            )
            plan_duplicates(
                name, entries, changes,
                key_fields=LESSONS_KEY_FIELDS, inactive_status=inactive_status,
                active_statuses=active_statuses, actions=actions,
            )
            check_stale_jsonl(
                name, entries, date_field="date", active_statuses=active_statuses,
                stale_days=args.stale_days, today=today, flags=flags,
            )
        else:
            check_health(
                path, entries, stale_days=args.stale_days, today=today,
                flags=flags, checks=checks,
            )
        if changes:
            if dry_run:
                for index in range(actions_before, len(actions)):
                    actions[index] = "would apply: " + actions[index]
                validation[name] = {"ok": True, "lines": count, "errors": []}
            else:
                _backup(path, backup_dir, stamp)
                problems = _apply_jsonl_status_changes(path, entries, changes, validator)
                if problems:
                    flags.extend(problems)
                    validation[name] = {"ok": False, "lines": count, "errors": problems}
                    continue
                new_text = path.read_text(encoding="utf-8")
                new_count, new_errors = validator.validate_text(new_text)
                validation[name] = {"ok": not new_errors, "lines": new_count, "errors": [
                    f"{name}:{item['line']}: {item['error']}" for item in new_errors
                ]}
        else:
            validation[name] = {"ok": True, "lines": count, "errors": []}

    for filename in ("MEMORY.md", "USER.md"):
        path = memories_dir / filename
        if not path.exists():
            checks.append(f"{filename}: missing at {path} (skipped)")
            continue
        memory_actions = maintain_memory_file(
            path, date_str=date_str, dry_run=dry_run,
            backup_dir=backup_dir, stamp=stamp, flags=flags, checks=checks,
        )
        prefix = "would apply: " if dry_run else ""
        actions.extend(prefix + item for item in memory_actions)

    check_reference_docs(doc_dirs, flags=flags, checks=checks)

    report = _render_report(
        date_str=date_str,
        mode="dry-run" if dry_run else "apply",
        checks=checks,
        actions=actions,
        flags=flags,
        validation=validation,
    )
    report_path: str | None = None
    if not dry_run and not args.no_report_file:
        target = reports_dir / f"records_maintenance_{date_str}.md"
        _atomic_write(target, report)
        report_path = str(target)

    ok = all(info["ok"] for info in validation.values()) and not schema_errors
    result = {
        "date": date_str,
        "mode": "dry-run" if dry_run else "apply",
        "valid": ok,
        "actions": actions,
        "flags": flags,
        "checks": checks,
        "validation": validation,
        "report_path": report_path,
        "report": report,
    }
    return (0 if ok else 1), result


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reference-dir", help=f"reference log folder (default: ${ENV_REFERENCE_DIR} or {DEFAULT_REFERENCE_DIR})")
    parser.add_argument("--memories-dir", help=f"memory folder (default: ${ENV_MEMORIES_DIR} or {DEFAULT_MEMORIES_DIR})")
    parser.add_argument("--reference-doc-dir", action="append", help="markdown reference folder to check (repeatable; replaces defaults)")
    parser.add_argument("--reports-dir", help=f"report output folder (default: ${ENV_REPORTS_DIR} or {DEFAULT_REPORTS_DIR})")
    parser.add_argument("--backup-dir", help=f"pre-change backup folder (default: ${ENV_BACKUP_DIR} or {DEFAULT_BACKUP_DIR})")
    parser.add_argument("--lock", default=os.environ.get(ENV_LOCK, DEFAULT_LOCK_PATH),
                        help=f"run-lock file (default: ${ENV_LOCK} or {DEFAULT_LOCK_PATH})")
    parser.add_argument("--date", type=dt.date.fromisoformat, help="run date YYYY-MM-DD (default: today, UTC)")
    parser.add_argument("--stale-days", type=int, default=DEFAULT_STALE_DAYS, help=f"stale threshold in days (default: {DEFAULT_STALE_DAYS})")
    parser.add_argument("--dry-run", action="store_true", help="check and print the report without writing anything")
    parser.add_argument("--no-report-file", action="store_true", help="do not write the markdown report file")
    parser.add_argument("--json", action="store_true", help="print a JSON result instead of the markdown report")
    parser.add_argument("--version", action="version", version=f"records_maintenance {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    lock = RunLock(args.lock, stale_min=25)
    if not lock.acquire():
        print("records-maintenance: another run holds the lock; exiting cleanly (status=locked)")
        return 0
    try:
        try:
            code, result = run_maintenance(args)
        except OSError as exc:
            print(f"records-maintenance: {exc}", file=sys.stderr)
            return 2
    finally:
        lock.release()
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        print(result["report"])
    return code


if __name__ == "__main__":
    raise SystemExit(main())
