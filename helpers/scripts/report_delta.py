#!/usr/bin/env python3
"""Publish routine reports and delta checks to Google Drive ``Hermes/reports/<routine>/``.

Every reporting routine publishes two Markdown files per run:

* ``<YYYY-MM-DD>-report.md`` — the full report
* ``<YYYY-MM-DD>-delta.md``  — what changed versus the previous report of the same routine

The delta is computed deterministically (no LLM) from the previous report's text:
section adds/removes, numeric metric changes, and bounded added/removed lines. Agent
routines can call ``fetch-latest`` first, read the previous report, and either let this
script compute the delta or supply their own ``--delta-file``.

Subcommands
-----------
``publish``       upload report + delta to ``Hermes/reports/<routine>/``
``fetch-latest``  download the newest ``<date>-report.md`` for a routine (for agents to compare)
``diff``          compute a delta locally between two files (no Drive calls)

All Drive calls go through ``drive_common.gdrive`` so they are quota-gated and recorded in
the shared UTC ledger. Errors raise ``ConnectorError`` / ``QuotaBlocked`` and exit non-zero.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from drive_common import (  # noqa: E402
    ApiCounter,
    ConnectorError,
    download_bytes,
    gdrive,
)

HERMES_FOLDER_ID = "1luuM3TG75ibDnQhHmGDrp_834IBmZELq"
REPORTS_FOLDER_NAME = "reports"
FOLDER_MIME = "application/vnd.google-apps.folder"
REPORT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-report\.md$")
DELTA_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-delta\.md$")
MAX_DIFF_LINES = 40
MAX_NUMERIC_ROWS = 40

_NUM_RE = re.compile(r"^[~$+-]?[\d,]+(?:\.\d+)?%?$")
_KV_RE = re.compile(r"^\s*(?:[-*]\s+)?([A-Za-z][\w ./%()\-]{1,59}?):\s*(.+?)\s*$")


# ---------------------------------------------------------------- Drive helpers


def _new_counter(job_id: str = "report-delta", priority: str = "normal") -> ApiCounter:
    return ApiCounter(job_id=job_id, priority=priority, caller_type="script")


def find_child_folder(counter: ApiCounter, parent_id: str, name: str) -> Optional[str]:
    data = gdrive(counter, "FIND_FILE", {
        "folder_id": parent_id,
        "q": f"name = '{name}' and mimeType = '{FOLDER_MIME}' and trashed = false",
        "fields": "files(id,name,mimeType)",
        "pageSize": 10,
    })
    files = data.get("files") if isinstance(data, dict) else None
    return files[0].get("id") if files else None


def ensure_folder(counter: ApiCounter, parent_id: str, name: str) -> str:
    found = find_child_folder(counter, parent_id, name)
    if found:
        return found
    data = gdrive(counter, "CREATE_FOLDER", {"name": name, "parent_id": parent_id})
    fid = None
    if isinstance(data, dict):
        fid = data.get("id")
        if not fid and isinstance(data.get("folder"), dict):
            fid = data["folder"].get("id")
    if not fid:
        fid = find_child_folder(counter, parent_id, name)
    if not fid:
        raise ConnectorError(f"folder {name!r} created but id not found", "FOLDER_ID_MISSING")
    return fid


def list_folder(counter: ApiCounter, folder_id: str) -> list[dict[str, Any]]:
    data = gdrive(counter, "FIND_FILE", {
        "folder_id": folder_id,
        "q": "trashed = false",
        "fields": "files(id,name,mimeType,size,modifiedTime)",
        "pageSize": 200,
    })
    files = data.get("files") if isinstance(data, dict) else None
    return list(files or [])


def upload_text(counter: ApiCounter, folder_id: str, name: str, content: str) -> tuple[str, str]:
    """Create or update ``name`` in ``folder_id``; returns (file_id, action)."""
    existing = None
    for f in list_folder(counter, folder_id):
        if f.get("name") == name:
            existing = f
            break
    if existing and existing.get("id"):
        gdrive(counter, "EDIT_FILE", {
            "file_id": existing["id"],
            "content": content,
            "mime_type": "text/markdown",
        })
        return existing["id"], "updated"
    data = gdrive(counter, "CREATE_FILE_FROM_TEXT", {
        "file_name": name,
        "mime_type": "text/markdown",
        "parent_id": folder_id,
        "text_content": content,
    })
    fid = None
    if isinstance(data, dict):
        fid = data.get("id")
        if not fid and isinstance(data.get("file"), dict):
            fid = data["file"].get("id")
    if not fid:
        raise ConnectorError(f"upload of {name} returned no file id", "UPLOAD_FAILED")
    return fid, "created"


def download_text(counter: ApiCounter, file_id: str) -> str:
    return download_bytes(counter, file_id).decode("utf-8", errors="replace")


# ---------------------------------------------------------------- delta computation


def _numeric(value: str) -> Optional[float]:
    v = value.strip().strip("`*").strip()
    if not _NUM_RE.match(v):
        return None
    neg = v.startswith("-")
    v = v.lstrip("~$+-").rstrip("%").replace(",", "")
    try:
        n = float(v)
    except ValueError:
        return None
    return -n if neg else n


def _metrics(text: str) -> dict[str, tuple[str, float]]:
    """Extract ``label: number`` and 2-column markdown table numeric rows."""
    out: dict[str, tuple[str, float]] = {}
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        m = _KV_RE.match(line)
        if m:
            label, val = m.group(1).strip(), m.group(2).strip()
            n = _numeric(val)
            if n is not None and len(label) <= 60:
                out.setdefault(label.lower(), (val.strip(), n))
            continue
        if line.startswith("|") and line.count("|") >= 3:
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) == 2 and not set(cells[0]) <= set("-: "):
                n = _numeric(cells[1])
                if n is not None:
                    out.setdefault(cells[0].lower(), (cells[1], n))
    return out


def _fmt_num(n: float) -> str:
    if abs(n - round(n)) < 1e-9:
        return str(int(round(n)))
    return f"{n:.4f}".rstrip("0").rstrip(".")


def compute_delta(routine: str, date: str, prev_date: Optional[str], prev_text: Optional[str],
                  cur_text: str) -> str:
    lines = [f"# Delta — {routine} — {date}", ""]
    if not prev_text:
        lines += [
            "Baseline: none (first published report for this routine).",
            "",
            "No previous report to compare against.",
            "",
        ]
        return "\n".join(lines)

    lines.append(f"Baseline: {prev_date or 'previous report'} · current: {date}")
    lines.append("")

    # sections
    def sections(t: str) -> list[str]:
        return [ln.strip() for ln in t.splitlines() if ln.lstrip().startswith("#")]

    prev_secs, cur_secs = sections(prev_text), sections(cur_text)
    added_secs = [s for s in cur_secs if s not in prev_secs]
    removed_secs = [s for s in prev_secs if s not in cur_secs]

    # line diff
    prev_lines = prev_text.splitlines()
    cur_lines = cur_text.splitlines()
    sm = difflib.SequenceMatcher(a=prev_lines, b=cur_lines, autojunk=False)
    added: list[str] = []
    removed: list[str] = []
    changed = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "replace":
            changed += max(i2 - i1, j2 - j1)
            removed.extend(prev_lines[i1:i2])
            added.extend(cur_lines[j1:j2])
        elif tag == "delete":
            removed.extend(prev_lines[i1:i2])
        elif tag == "insert":
            added.extend(cur_lines[j1:j2])
    lines.append(
        f"Lines: +{len(added)} / -{len(removed)} · changed blocks: {changed} · "
        f"sections added: {len(added_secs)} · sections removed: {len(removed_secs)}"
    )
    lines.append("")

    # numeric metric changes
    prev_m, cur_m = _metrics(prev_text), _metrics(cur_text)
    rows: list[str] = []
    for key in sorted(set(prev_m) & set(cur_m)):
        pv, cn = prev_m[key][1], cur_m[key][1]
        if abs(pv - cn) < 1e-12:
            continue
        if pv != 0:
            pct = (cn - pv) / abs(pv) * 100.0
            delta = f"{cn - pv:+g} ({pct:+.1f}%)"
        else:
            delta = f"{cn - pv:+g}"
        rows.append(f"| {key} | {prev_m[key][0]} | {cur_m[key][0]} | {delta} |")
        if len(rows) >= MAX_NUMERIC_ROWS:
            break
    lines.append("## Numeric changes")
    if rows:
        lines.append("")
        lines.append("| Metric | Previous | Current | Δ |")
        lines.append("|---|---|---|---|")
        lines.extend(rows)
    else:
        lines.append("")
        lines.append("None detected.")
    lines.append("")

    if added_secs:
        lines.append("## Sections added")
        lines.extend(f"- {s}" for s in added_secs)
        lines.append("")
    if removed_secs:
        lines.append("## Sections removed")
        lines.extend(f"- {s}" for s in removed_secs)
        lines.append("")

    lines.append("## Added lines")
    lines.append("")
    if added:
        shown = added[:MAX_DIFF_LINES]
        lines.extend(f"- {ln.strip()[:300]}" if ln.strip() else "- " for ln in shown)
        if len(added) > len(shown):
            lines.append(f"- … {len(added) - len(shown)} more added lines")
    else:
        lines.append("None.")
    lines.append("")

    lines.append("## Removed lines")
    lines.append("")
    if removed:
        shown = removed[:MAX_DIFF_LINES]
        lines.extend(f"- {ln.strip()[:300]}" if ln.strip() else "- " for ln in shown)
        if len(removed) > len(shown):
            lines.append(f"- … {len(removed) - len(shown)} more removed lines")
    else:
        lines.append("None.")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- core operations


def _routine_folder(counter: ApiCounter, routine: str, create: bool = True) -> str:
    reports_id = find_child_folder(counter, HERMES_FOLDER_ID, REPORTS_FOLDER_NAME)
    if not reports_id:
        if not create:
            raise ConnectorError("Hermes/reports folder not found", "FOLDER_MISSING")
        reports_id = ensure_folder(counter, HERMES_FOLDER_ID, REPORTS_FOLDER_NAME)
    found = find_child_folder(counter, reports_id, routine)
    if found:
        return found
    if not create:
        raise ConnectorError(f"routine folder {routine!r} not found", "FOLDER_MISSING")
    return ensure_folder(counter, reports_id, routine)


def _latest_report(files: list[dict[str, Any]], before_date: Optional[str] = None) -> Optional[tuple[str, dict[str, Any]]]:
    best: Optional[tuple[str, dict[str, Any]]] = None
    for f in files:
        m = REPORT_RE.match(f.get("name") or "")
        if not m:
            continue
        day = m.group(1)
        if before_date and day >= before_date:
            continue
        if best is None or day > best[0]:
            best = (day, f)
    return best


def publish_report(routine: str, date: str, report_text: str, *,
                   delta_text: Optional[str] = None,
                   counter: Optional[ApiCounter] = None,
                   dry_run: bool = False) -> dict[str, Any]:
    """Publish ``<date>-report.md`` + ``<date>-delta.md`` for ``routine``."""
    counter = counter or _new_counter()
    folder_id = _routine_folder(counter, routine)
    files = list_folder(counter, folder_id)
    latest = _latest_report(files, before_date=date)
    prev_date, prev_text = None, None
    if latest:
        prev_date, prev_file = latest
        prev_text = download_text(counter, prev_file["id"])

    if delta_text is None:
        delta_text = compute_delta(routine, date, prev_date, prev_text, report_text)

    result: dict[str, Any] = {
        "routine": routine,
        "date": date,
        "folder_id": folder_id,
        "baseline": prev_date,
        "delta_computed": True,
    }
    if dry_run:
        result.update({"dry_run": True, "report_bytes": len(report_text.encode()),
                       "delta_bytes": len(delta_text.encode()),
                       "delta_preview": delta_text[:1500]})
        return result

    report_id, report_action = upload_text(counter, folder_id, f"{date}-report.md", report_text)
    delta_id, delta_action = upload_text(counter, folder_id, f"{date}-delta.md", delta_text)
    result.update({
        "report_id": report_id, "report_action": report_action,
        "delta_id": delta_id, "delta_action": delta_action,
        "report_url": f"https://drive.google.com/file/d/{report_id}/view",
        "delta_url": f"https://drive.google.com/file/d/{delta_id}/view",
        "api_calls": counter.summary(),
    })
    return result


def fetch_latest(routine: str, out: Optional[str] = None,
                 counter: Optional[ApiCounter] = None) -> dict[str, Any]:
    counter = counter or _new_counter()
    folder_id = _routine_folder(counter, routine, create=False)
    files = list_folder(counter, folder_id)
    latest = _latest_report(files)
    if not latest:
        raise ConnectorError(f"no reports published yet for {routine!r}", "NO_REPORT")
    day, f = latest
    text = download_text(counter, f["id"])
    dest = Path(out) if out else Path(f"/opt/data/cache/scratch/latest_{routine}.md")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    return {"routine": routine, "date": day, "file_id": f["id"], "path": str(dest),
            "bytes": len(text.encode()), "api_calls": counter.summary()}


# ---------------------------------------------------------------- CLI


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Publish routine reports + deltas to Drive Hermes/reports/<routine>/")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("publish", help="upload report and delta to Drive")
    p.add_argument("--routine", required=True)
    p.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    p.add_argument("--report-file", required=True)
    p.add_argument("--delta-file", default=None)
    p.add_argument("--dry-run", action="store_true")

    f = sub.add_parser("fetch-latest", help="download newest report for a routine")
    f.add_argument("--routine", required=True)
    f.add_argument("--out", default=None)

    d = sub.add_parser("diff", help="compute delta locally between two files")
    d.add_argument("--routine", required=True)
    d.add_argument("--date", required=True)
    d.add_argument("--previous", required=True)
    d.add_argument("--current", required=True)
    d.add_argument("--out", default=None)

    args = ap.parse_args(argv)
    try:
        if args.cmd == "publish":
            report = Path(args.report_file).read_text(encoding="utf-8")
            delta = Path(args.delta_file).read_text(encoding="utf-8") if args.delta_file else None
            res = publish_report(args.routine, args.date, report, delta_text=delta, dry_run=args.dry_run)
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0
        if args.cmd == "fetch-latest":
            res = fetch_latest(args.routine, out=args.out)
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0
        if args.cmd == "diff":
            prev = Path(args.previous).read_text(encoding="utf-8")
            cur = Path(args.current).read_text(encoding="utf-8")
            out = compute_delta(args.routine, args.date, args.date, prev, cur)
            if args.out:
                Path(args.out).write_text(out, encoding="utf-8")
            else:
                sys.stdout.write(out)
            return 0
    except ConnectorError as exc:
        print(json.dumps({"error": str(exc), "code": getattr(exc, "code", "")}), file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
