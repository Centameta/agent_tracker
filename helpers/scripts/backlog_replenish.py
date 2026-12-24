#!/usr/bin/env python3
"""Idle-board backlog replenishment for the Hermes Kanban sweep.

The Hermes Kanban dispatcher checks the board every minute. When that sweep
finds nothing to do (``ready == 0`` and ``running == 0``) the board used to
sit idle; this helper turns an idle board into a replenishment pass:

1. **Idle detection** -- read ``kanban.db`` read-only; only ``ready == 0`` and
   ``running == 0`` counts as idle (blocked/review/done cards do not occupy a
   worker slot).
2. **Signals** -- inspect the active products (``agent_tracker``,
   ``nixy-edge``, ``labwired``, ``centameta.com``), roadmap goals and
   milestones (``/opt/data/hermes_one/drive/reference/roadmap.md``), recent
   reports (``Hermes/kanban-reports/``), and open PRs/issues via ``gh``.
3. **Selection** -- build ranked candidates (open PR review/merge, open
   issues, actionable report follow-ups from ``Found, not fixed``, roadmap
   milestones), drop blocked and duplicate candidates, and select the single
   highest-priority unblocked single-session task. PR candidates whose diff
   touches ``helpers/scripts/``, ``cron/`` or live config are review-only
   (merging needs explicit user approval under the standing merge policy).
4. **Draft** -- render the card body strictly from
   ``helpers/templates/task-inbox.md`` and validate it with the shared
   task-inbox parser before anything is queued.
5. **Guardrails** -- dedupe against every non-archived card (``done``,
   ``ready``, ``blocked``, ``running``, ``review``, ``todo``, ``scheduled``)
   and ``kanban-inbox/pending/*.md``; stop on human-action blockers (latest
   pre-flight ``FAIL`` or missing credentials, including a ``blocked`` card
   whose last comment asks for credentials); skip roadmap/issue items that
   need a human; enforce a min sweep interval, an inter-queue cooldown and a
   daily cap so an idle board cannot loop or flood the queue.

Modes:
  default            queue the selected card as ``ready``/``default`` via
                     ``hermes_cli.kanban_db.create_task`` and record state
                     (cron runs scripts with no arguments)
  --dry-run          print one JSON summary line, write no board/state rows
  --apply            explicit alias for the default (ignored with --dry-run)
  --show-body        print the rendered task-inbox markdown before the JSON
  --self-test        run the offline end-to-end fixture (temp DB/dirs, no
                     network, no live board write) and exit 0/1
  --json             accepted for symmetry (stdout is always a JSON line)

Exit codes: 0 sweep completed (including skip/blocked/no-candidate), 2 usage
or I/O error, 3 the card could not be queued.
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
from typing import Any, Callable, Iterable, Optional

os.environ.setdefault("HERMES_HOME", "/opt/data")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# --------------------------------------------------------------------------- config

KANBAN_DB = Path(
    os.environ.get("BACKLOG_REPLENISH_KANBAN_DB")
    or os.environ.get("KANBAN_DB_PATH")
    or "/opt/data/kanban.db"
)
ROADMAP_PATH = Path(
    os.environ.get("BACKLOG_REPLENISH_ROADMAP")
    or "/opt/data/hermes_one/drive/reference/roadmap.md"
)
REPO_ROADMAP_PATH = SCRIPT_DIR.parents[1] / "ROADMAP.md"
REPORTS_DIR = Path(
    os.environ.get("BACKLOG_REPLENISH_REPORTS")
    or "/opt/data/hermes_one/drive/kanban-reports"
)
PENDING_DIR = Path(
    os.environ.get("BACKLOG_REPLENISH_PENDING")
    or "/opt/data/hermes_one/drive/kanban-inbox/pending"
)
TEMPLATE_PATH = Path(
    os.environ.get("BACKLOG_REPLENISH_TEMPLATE")
    or (SCRIPT_DIR.parent / "templates" / "task-inbox.md")
)
STATE_PATH = Path(
    os.environ.get("BACKLOG_REPLENISH_STATE")
    or "/opt/data/state/backlog-replenish.json"
)
LOG_PATH = Path(
    os.environ.get("BACKLOG_REPLENISH_LOG")
    or "/opt/data/hermes_one/logs/backlog_replenish.log"
)
WORKSPACE = Path(os.environ.get("BACKLOG_REPLENISH_WORKSPACE") or "/workspace")
ACTIVE_REPOS = tuple(
    r.strip()
    for r in os.environ.get(
        "BACKLOG_REPLENISH_REPOS",
        "agent_tracker,nixy-edge,labwired,centameta.com",
    ).split(",")
    if r.strip()
)
ORG = os.environ.get("BACKLOG_REPLENISH_ORG", "Centameta")
MIN_INTERVAL_S = int(os.environ.get("BACKLOG_REPLENISH_MIN_INTERVAL_S", "300"))
COOLDOWN_S = int(os.environ.get("BACKLOG_REPLENISH_COOLDOWN_S", "1800"))
MAX_PER_DAY = int(os.environ.get("BACKLOG_REPLENISH_MAX_PER_DAY", "8"))
REPORT_FOLDERS = int(os.environ.get("BACKLOG_REPLENISH_REPORT_FOLDERS", "3"))
GITHUB_TIMEOUT_S = int(os.environ.get("BACKLOG_REPLENISH_GH_TIMEOUT_S", "20"))
USE_GITHUB = os.environ.get("BACKLOG_REPLENISH_GITHUB", "1") not in ("0", "false", "no")

CREATED_BY = "backlog-replenish"
ASSIGNEE = "default"
STATE_VERSION = 1

PRIORITY_RANK = {"high": 3, "medium": 2, "low": 1}
# Same mapping as inbox_precheck.PRIORITY_MAP so replenished cards sort with
# cards ingested from the Drive task inbox.
PRIORITY_TO_INT = {"high": 2, "medium": 1, "low": 0}

REQUIRED_HEADINGS = ("Description", "Acceptance Criteria", "Out of Scope / Constraints")
REQUIRED_LABELS = ("Repo", "Priority", "Branch/Base", "Hotspots", "Depends On")

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_MILESTONE_RE = re.compile(r"\b(Phase\s+\d+|[AB]\d+)\b")
_HUMAN_ACTION_RE = re.compile(
    r"(?i)\b("
    r"apply|applications?|sign ?up|startup credits?|domain email|billing|"
    r"linkedin|twitter|social profile|github profile|supervised run|"
    r"vs code remote|private pairing|tailscale|verification setup|inception|"
    r"email account|paid pilot|design partner"
    r")"
)
_ISSUE_HUMAN_LABELS = {
    "needs-human",
    "needs human",
    "blocked",
    "waiting",
    "waiting-on-human",
    "question",
    "duplicate",
    "wontfix",
    "invalid",
    "good first issue",
}
_CREDENTIAL_RE = re.compile(
    r"(?i)\b("
    r"missing credential|credentials?|api[ _-]?key|access[ _-]?token|"
    r"invalid_grant|access_token_scope_insufficient|not connected|"
    r"re-?auth(?:enticate)?|login|oauth"
    r")\b"
)
_PREFLIGHT_FAIL_RE = re.compile(r"(?i)\bOverall(?:\s+Status)?\b[^\n]*?\bFAIL\b")

# Report sections whose bullets are follow-up findings vs. narrative status.
_REPORT_ACTIONABLE_SECTIONS = ("found, not fixed",)
_REPORT_NARRATIVE_RE = re.compile(
    r"(?i)^("
    r"hotspots?(?:\s+touched)?\b|branch name\b|release decision\b|drive upload\b|"
    r"running container\b|the drive copy\b|helper default path\b|changed\b|"
    r"verified\b|not tested\b|remaining\b|risks?\b|acceptance criteria\b|"
    r"verification\b|verify\b|follow[- ]up drafts?\b"
    r")"
)
_REPORT_ACTIONABLE_RE = re.compile(
    r"(?i)\b("
    r"lack|lacks|lacking|missing|stale|broken|crash(?:es|ed)?|vulnerab\w*|"
    r"outdated|duplicate|cleanup|clean up|remove|removing|fix|update|upgrade|"
    r"add|wire|document|no longer|still says|gap|regression|fails?|failing|"
    r"error|bug|drift|mismatch|inconsistent|left untouched|left as-is"
    r")\b"
)

# Standing merge policy: diffs touching the live cron tree or live config need
# explicit user approval before merge.
_MERGE_APPROVAL_PREFIXES = ("helpers/scripts/", "cron/", "helpers/config/")
_MERGE_APPROVAL_FILES = {".pre-commit-config.yaml", "helpers/tools/wrappers.json"}

# --------------------------------------------------------------------------- utils


def utcnow() -> int:
    return int(time.time())


def iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_utc(epoch: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(float(epoch if epoch is not None else time.time()), tz=timezone.utc)
    return dt.date().isoformat()


def redact(text: object) -> str:
    s = str(text or "")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", s)
    s = re.sub(r"\b(sk-[A-Za-z0-9_-]{8,}|oc_[A-Za-z0-9_-]{8,}|cb_[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,})\b", "<redacted>", s)
    return " ".join(s.split())


def slugify(text: str, max_len: int = 60) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug[:max_len].rstrip("-") or "item"


def normalize_title(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split())


def title_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for tok in normalize_title(text).split():
        if tok.isdigit() or len(tok) > 2:
            out.add(tok)
    return out


def titles_similar(a: str, b: str) -> bool:
    """Duplicate title check: exact normalized match or high token overlap."""
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = title_tokens(na), title_tokens(nb)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= 0.8


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def log_line(path: Optional[Path], summary: dict[str, Any]) -> None:
    if path is None:
        return
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        candidate = summary.get("candidate") or {}
        entry = {
            "ts": summary.get("ts"),
            "idle": summary.get("idle"),
            "ready": summary.get("ready"),
            "running": summary.get("running"),
            "action": summary.get("action"),
            "reason": summary.get("reason"),
            "candidate": candidate.get("title"),
            "source": candidate.get("source"),
            "idempotency_key": candidate.get("idempotency_key"),
            "task_id": summary.get("task_id"),
        }
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- board


def read_board(db_path: Path) -> dict[str, Any]:
    """Read the Kanban board (read-only) and summarise idle state."""
    path = Path(db_path)
    if not path.exists():
        return {
            "exists": False,
            "counts": {},
            "ready": 0,
            "running": 0,
            "idle": True,
            "tasks": [],
            "credential_blockers": [],
        }
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        try:
            rows = conn.execute(
                "SELECT id, title, body, assignee, status, priority, created_by, idempotency_key, block_kind FROM tasks"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(
                "SELECT id, title, body, assignee, status, priority, created_by, idempotency_key FROM tasks"
            ).fetchall()
        tasks = [dict(r) for r in rows]
        credential_blockers = _credential_blockers(conn, tasks)
    finally:
        conn.close()
    counts: dict[str, int] = {}
    for task in tasks:
        status = str(task.get("status") or "")
        counts[status] = counts.get(status, 0) + 1
    ready = counts.get("ready", 0)
    running = counts.get("running", 0)
    return {
        "exists": True,
        "counts": counts,
        "ready": ready,
        "running": running,
        "idle": ready == 0 and running == 0,
        "tasks": tasks,
        "credential_blockers": credential_blockers,
    }


def _credential_blockers(conn: sqlite3.Connection, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Blocked cards whose latest comment asks for credentials / human auth."""
    blocked_ids = [
        str(t["id"])
        for t in tasks
        if t.get("status") == "blocked" and str(t.get("block_kind") or "") in ("needs_input", "capability", "")
    ]
    if not blocked_ids:
        return []
    out: list[dict[str, Any]] = []
    try:
        placeholders = ",".join("?" for _ in blocked_ids)
        rows = conn.execute(
            f"SELECT task_id, body FROM task_comments WHERE task_id IN ({placeholders}) ORDER BY id",
            blocked_ids,
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    latest: dict[str, str] = {}
    for row in rows:
        latest[str(row["task_id"])] = str(row["body"] or "")
    for task in tasks:
        tid = str(task.get("id"))
        comment = latest.get(tid, "")
        if comment and _CREDENTIAL_RE.search(comment):
            out.append({"id": tid, "title": task.get("title"), "reason": "credential_blocked_card"})
    return out


# --------------------------------------------------------------------------- signals


def parse_roadmap(path: Path) -> list[dict[str, Any]]:
    """Extract phase/track milestones (Phase N, A1, B2 ...) from roadmap.md."""
    p = Path(path)
    if not p.is_file():
        return []
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    milestones: list[dict[str, Any]] = []
    i, n = 0, len(lines)
    while i < n:
        m = _HEADING_RE.match(lines[i])
        if not m:
            i += 1
            continue
        level = len(m.group(1))
        heading = m.group(2).strip()
        mid = _MILESTONE_RE.search(heading)
        if not mid:
            i += 1
            continue
        body: list[str] = []
        j = i + 1
        while j < n:
            m2 = _HEADING_RE.match(lines[j])
            if m2 and len(m2.group(1)) <= level:
                break
            body.append(lines[j])
            j += 1
        text = "\n".join(line.strip() for line in body if line.strip())
        pass_when = ""
        for line in body:
            if line.strip().lower().startswith("**pass when:**"):
                pass_when = line.split(":**", 1)[1].strip() if ":**" in line else line.strip()
                break
        first_para = next((ln.strip() for ln in body if ln.strip() and not ln.strip().startswith("#")), "")
        milestone_id = re.sub(r"\s+", " ", mid.group(1)).strip()
        title_rest = heading[mid.end():].lstrip(" :—-–").strip() or heading
        milestones.append(
            {
                "milestone_id": milestone_id,
                "heading": heading,
                "title": title_rest,
                "pass_when": pass_when,
                "summary": first_para[:300],
                "text": text[:1200],
                "human_action": bool(_HUMAN_ACTION_RE.search(heading + " " + text)),
                "path": str(p),
            }
        )
        i = j
    return milestones


def report_item_actionable(text: str) -> bool:
    """True only for actionable findings, never status/narrative bullets.

    Report ``Risks / Hotspots / Remaining`` bullets describe what was already
    done (hotspots touched, branch naming, release decisions); only the
    ``Found, not fixed`` section carries gaps, and even there narrative
    status lines are dropped.
    """
    s = " ".join(str(text or "").split())
    if len(s) < 12:
        return False
    if _REPORT_NARRATIVE_RE.search(s):
        return False
    return bool(_REPORT_ACTIONABLE_RE.search(s))


def parse_reports(reports_dir: Path, max_folders: int = REPORT_FOLDERS) -> list[dict[str, Any]]:
    """Collect actionable ``Found, not fixed`` bullets from recent report folders."""
    root = Path(reports_dir)
    if not root.is_dir():
        return []
    date_dirs = sorted(
        (d for d in root.iterdir() if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name)),
        key=lambda d: d.name,
        reverse=True,
    )[: max(0, max_folders)]
    items: list[dict[str, Any]] = []
    for ddir in date_dirs:
        files = sorted(ddir.glob("tasks/*.md")) + sorted(ddir.glob("daily-summary.md"))
        for f in files:
            repo = ""
            text = f.read_text(encoding="utf-8", errors="replace")
            m_repo = re.search(r"^- \*\*Repo:\*\*\s*`?([^`\n]+)`?", text, re.M)
            if m_repo:
                repo = Path(m_repo.group(1).strip()).name
            for heading, body in _sections(text):
                if heading.strip().lower() not in _REPORT_ACTIONABLE_SECTIONS:
                    continue
                for raw in body:
                    line = raw.strip()
                    if not line.startswith(("- ", "* ")):
                        continue
                    item = line[2:].strip()
                    if not item or item.lower() in ("none", "n/a", "no items"):
                        continue
                    if not report_item_actionable(item):
                        continue
                    items.append(
                        {
                            "report_date": ddir.name,
                            "report_path": str(f),
                            "repo": repo,
                            "item": item,
                        }
                    )
    return items


def _sections(text: str) -> Iterable[tuple[str, list[str]]]:
    lines = text.splitlines()
    heads: list[tuple[int, int, str]] = []
    for idx, line in enumerate(lines):
        m = _HEADING_RE.match(line)
        if m:
            heads.append((idx, len(m.group(1)), m.group(2).strip()))
    for pos, (idx, level, name) in enumerate(heads):
        end = len(lines)
        for idx2, level2, _name2 in heads[pos + 1:]:
            if level2 <= level:
                end = idx2
                break
        yield name, lines[idx + 1:end]


def parse_preflight(reports_dir: Path) -> dict[str, Any]:
    """Latest pre-flight report: overall status and missing-credential hints."""
    root = Path(reports_dir)
    info: dict[str, Any] = {"path": None, "overall": None, "missing_credentials": False}
    if not root.is_dir():
        return info
    candidates = sorted(root.glob("*/preflight-check.md"))
    if not candidates:
        return info
    latest = candidates[-1]
    text = latest.read_text(encoding="utf-8", errors="replace")
    info["path"] = str(latest)
    m = re.search(r"(?i)Overall(?:\s+Status)?[:\*`\s]+`?(PASS|WARN|FAIL)\b", text)
    info["overall"] = m.group(1).upper() if m else None
    table_fail = re.search(r"(?i)\|\s*[^|\n]+\|\s*`?FAIL`?\s*\|", text)
    if info["overall"] is None and table_fail:
        info["overall"] = "FAIL"
    info["missing_credentials"] = bool(
        re.search(
            r"(?i)(missing credential|credential[s]? (?:missing|required|not configured)|not connected|"
            r"access_token_scope_insufficient|invalid_grant|re-?auth)",
            text,
        )
    )
    return info


def gh_call(args: list[str], runner: Optional[Callable[[list[str]], Any]] = None) -> Any:
    if runner is not None:
        return runner(args)
    proc = subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=GITHUB_TIMEOUT_S
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "gh failed").strip()[:200])
    return json.loads(proc.stdout or "[]")


def requires_merge_approval(path: str) -> bool:
    """True when a PR path is under the user-approval merge policy."""
    p = str(path or "").strip()
    if p.startswith("./"):
        p = p[2:]
    if not p:
        return False
    if p in _MERGE_APPROVAL_FILES:
        return True
    return any(p == pref.rstrip("/") or p.startswith(pref) for pref in _MERGE_APPROVAL_PREFIXES)


def collect_open_prs(
    repos: Iterable[str], org: str = ORG, gh_runner: Optional[Callable[[list[str]], Any]] = None
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for repo in repos:
        data = gh_call(
            [
                "pr", "list", "-R", f"{org}/{repo}", "--state", "open", "--limit", "20",
                "--json", "number,title,headRefName,isDraft,reviewDecision,mergeable,statusCheckRollup,files",
            ],
            gh_runner,
        )
        for pr in data or []:
            if pr.get("isDraft"):
                continue
            checks = pr.get("statusCheckRollup") or []
            failing = any(
                str(c.get("conclusion") or "").upper() in ("FAILURE", "TIMED_OUT")
                for c in checks
                if isinstance(c, dict)
            )
            files: list[str] = []
            for entry in pr.get("files") or []:
                path = entry.get("path") if isinstance(entry, dict) else entry
                if path:
                    files.append(str(path))
            approval_paths = sorted({f for f in files if requires_merge_approval(f)})
            out.append(
                {
                    "repo": repo,
                    "number": pr.get("number"),
                    "title": str(pr.get("title") or "").strip(),
                    "head": pr.get("headRefName") or "",
                    "review": pr.get("reviewDecision") or "",
                    "mergeable": pr.get("mergeable") or "",
                    "failing_checks": failing,
                    "files": files,
                    "approval_paths": approval_paths,
                }
            )
    return out


def collect_open_issues(
    repos: Iterable[str], org: str = ORG, gh_runner: Optional[Callable[[list[str]], Any]] = None
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for repo in repos:
        data = gh_call(
            [
                "issue", "list", "-R", f"{org}/{repo}", "--state", "open", "--limit", "20",
                "--json", "number,title,labels",
            ],
            gh_runner,
        )
        for issue in data or []:
            labels = [
                str(lbl.get("name") if isinstance(lbl, dict) else lbl).strip()
                for lbl in (issue.get("labels") or [])
            ]
            out.append(
                {
                    "repo": repo,
                    "number": issue.get("number"),
                    "title": str(issue.get("title") or "").strip(),
                    "labels": labels,
                }
            )
    return out


def read_pending(pending_dir: Path) -> list[dict[str, Any]]:
    """Parse pending Drive task-inbox markdown files (title/repo) for dedupe."""
    root = Path(pending_dir)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for md in sorted(root.glob("*.md")):
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        title = ""
        for line in text.splitlines():
            m = re.match(r"^#\s+(?:Task:\s*|Title:\s*)?(.+?)\s*$", line)
            if m:
                title = m.group(1).strip()
                break
        if not title:
            m = re.search(r"(?im)^-?\s*\*\*Title:\*\*\s*(.+)$", text)
            if m:
                title = m.group(1).strip()
        m_repo = re.search(r"(?im)^-?\s*\*\*Repo:\*\*\s*`?([^`\n]+)`?", text)
        out.append(
            {
                "path": str(md),
                "title": title,
                "repo": m_repo.group(1).strip() if m_repo else "",
            }
        )
    return out


def _looks_like_git_repo(path: Path) -> bool:
    return (path / ".git").exists()


def _product_state(repo_path: Path) -> dict[str, Any]:
    """Read-only local snapshot of an active product checkout (no network)."""
    state: dict[str, Any] = {
        "path": str(repo_path),
        "exists": repo_path.is_dir(),
        "branch": None,
        "head": None,
        "dirty": None,
        "last_commit": None,
    }
    if not state["exists"] or not _looks_like_git_repo(repo_path):
        return state

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "git failed").strip()[:120])
        return proc.stdout.strip()

    try:
        state["branch"] = _git("rev-parse", "--abbrev-ref", "HEAD")
        state["head"] = _git("rev-parse", "--short", "HEAD")
        porcelain = _git("status", "--porcelain")
        state["dirty"] = len([ln for ln in porcelain.splitlines() if ln.strip()])
        state["last_commit"] = _git("log", "-1", "--format=%s")[:100]
    except Exception:
        return state
    return state


def collect_signals(
    *,
    roadmap_path: Path = ROADMAP_PATH,
    repo_roadmap_path: Path = REPO_ROADMAP_PATH,
    reports_dir: Path = REPORTS_DIR,
    pending_dir: Path = PENDING_DIR,
    repos: Iterable[str] = ACTIVE_REPOS,
    org: str = ORG,
    use_github: bool = USE_GITHUB,
    gh_runner: Optional[Callable[[list[str]], Any]] = None,
) -> dict[str, Any]:
    signals: dict[str, Any] = {
        "roadmap": [],
        "reports": [],
        "preflight": parse_preflight(reports_dir),
        "pending": read_pending(pending_dir),
        "prs": [],
        "issues": [],
        "products": {},
        "errors": [],
    }
    signals["roadmap"] = parse_roadmap(roadmap_path)
    if not signals["roadmap"] and Path(repo_roadmap_path).is_file():
        signals["roadmap"] = parse_roadmap(repo_roadmap_path)
    signals["reports"] = parse_reports(reports_dir)
    products: dict[str, dict[str, Any]] = {}
    for repo in repos:
        products[repo] = _product_state(Path(WORKSPACE) / repo)
    signals["products"] = products
    if use_github:
        try:
            signals["prs"] = collect_open_prs(repos, org=org, gh_runner=gh_runner)
        except Exception as exc:  # gh missing/offline must not break replenishment
            signals["errors"].append(f"gh pr list failed: {redact(str(exc))}")
        try:
            signals["issues"] = collect_open_issues(repos, org=org, gh_runner=gh_runner)
        except Exception as exc:
            signals["errors"].append(f"gh issue list failed: {redact(str(exc))}")
    return signals


# --------------------------------------------------------------------------- candidates


def infer_repo(text: str) -> str:
    low = str(text or "").lower()
    if any(k in low for k in ("centameta.com", "webpage", "website", "marketing site")):
        return "centameta.com"
    if any(k in low for k in ("nixy-edge", "nixy", "fleet", "can bus", "telemetry", "edge gateway")):
        return "nixy-edge"
    if any(k in low for k in ("labwired", "firmware simulator", "simulator")):
        return "labwired"
    return "agent_tracker"


def _short(text: str, limit: int = 72) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    cut = s[: limit - 1].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "…"


def candidate(
    *,
    source: str,
    source_id: str,
    title: str,
    repo: str,
    priority: str,
    description: str,
    acceptance_criteria: list[str],
    out_of_scope: list[str],
    idempotency_key: str,
    score: int,
    hotspots: str = "none",
    blocked_by: Optional[str] = None,
) -> dict[str, Any]:
    base_criteria = [
        *acceptance_criteria,
        "Branch committed cleanly; no unrelated files touched",
    ]
    return {
        "source": source,
        "source_id": source_id,
        "title": title.strip(),
        "repo": repo,
        "repo_path": f"{WORKSPACE}/{repo}",
        "priority": priority,
        "branch_base": "main",
        "hotspots": hotspots,
        "depends_on": "none",
        "description": " ".join(str(description).split()),
        "acceptance_criteria": base_criteria,
        "out_of_scope": out_of_scope,
        "idempotency_key": idempotency_key,
        "blocked_by": blocked_by,
        "score": score,
    }


def build_candidates(signals: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    for pr in signals.get("prs") or []:
        repo = pr["repo"]
        num = pr["number"]
        review = pr.get("review") or "no review yet"
        checks = "local checks still required" if not pr.get("failing_checks") else "a check is currently red"
        approval_paths = [str(p) for p in (pr.get("approval_paths") or [])]
        if approval_paths:
            listed = ", ".join(f"`{p}`" for p in approval_paths[:4])
            if len(approval_paths) > 4:
                listed += f" (+{len(approval_paths) - 4} more)"
            out.append(
                candidate(
                    source="pr",
                    source_id=f"{repo}#{num}",
                    title=f"Review PR #{num} in {repo} (user approval before merge): {_short(pr['title'], 56)}",
                    repo=repo,
                    priority="high",
                    description=(
                        f"PR #{num} ({pr.get('head') or 'branch'}) is open in {ORG}/{repo} "
                        f"with {review}: \"{pr['title']}\". Review the diff and run the repo's "
                        f"local checks on HEAD. The diff touches live paths ({listed}) that "
                        "need explicit user approval before merge under the standing merge "
                        "policy: post the review verdict and request approval instead of merging."
                    ),
                    acceptance_criteria=[
                        f"Read the full diff of {ORG}/{repo} PR #{num} and confirm it matches its card",
                        "Run the repo's local checks on HEAD and record exact pass/fail counts",
                        f"Do not merge PR #{num} in this task: the diff touches live paths ({listed}); post the review verdict and request user approval before merge",
                    ],
                    out_of_scope=[
                        f"Do not merge PR #{num} without explicit user approval (touches {listed})",
                        f"Do not modify repos other than {repo}",
                    ],
                    idempotency_key=f"replenish-pr-{slugify(repo)}-{num}",
                    score=100,
                )
            )
            continue
        out.append(
            candidate(
                source="pr",
                source_id=f"{repo}#{num}",
                title=f"Review and merge PR #{num} in {repo}: {_short(pr['title'], 70)}",
                repo=repo,
                priority="high",
                description=(
                    f"PR #{num} ({pr.get('head') or 'branch'}) is open in {ORG}/{repo} "
                    f"with {review}: \"{pr['title']}\". Review the diff, run the repo's local "
                    f"checks on HEAD, and merge it when verified ({checks})."
                ),
                acceptance_criteria=[
                    f"Read the full diff of {ORG}/{repo} PR #{num} and confirm it matches its card",
                    "Run the repo's local checks on HEAD and record exact pass/fail counts",
                    f"Merge PR #{num} with the repo's merge method and verify the change on origin/main — only after confirming the diff does not touch helpers/scripts/, cron/, or live config; if it does, stop and request user approval instead",
                ],
                out_of_scope=[
                    "Do not merge over a red local check",
                    "Do not merge without user approval if the diff touches helpers/scripts/, cron/, or live config",
                    f"Do not modify repos other than {repo}",
                ],
                idempotency_key=f"replenish-pr-{slugify(repo)}-{num}",
                score=100,
            )
        )

    for issue in signals.get("issues") or []:
        labels = [lbl.lower() for lbl in issue.get("labels") or []]
        human_label = next((lbl for lbl in labels if lbl in _ISSUE_HUMAN_LABELS), None)
        blocked_by = f"human_action:issue label {human_label}" if human_label else None
        priority = "medium"
        if any(lbl in ("priority:high", "priority/high", "p1", "bug") for lbl in labels):
            priority = "high"
        elif any(lbl in ("priority:low", "priority/low", "p3") for lbl in labels):
            priority = "low"
        repo = issue["repo"]
        num = issue["number"]
        out.append(
            candidate(
                source="issue",
                source_id=f"{repo}#{num}",
                title=f"Resolve issue #{num} in {repo}: {_short(issue['title'], 70)}",
                repo=repo,
                priority=priority,
                description=(
                    f"Open issue #{num} in {ORG}/{repo}: \"{issue['title']}\" "
                    f"(labels: {', '.join(issue.get('labels') or []) or 'none'}). "
                    "Implement the smallest fix that resolves it and add a regression test."
                ),
                acceptance_criteria=[
                    f"Issue #{num} behavior reproduced and fixed with a regression test",
                    "Repo local checks pass on HEAD with exact pass/fail counts recorded",
                ],
                out_of_scope=[
                    "Do not change unrelated behavior or add new dependencies without need",
                ],
                idempotency_key=f"replenish-issue-{slugify(repo)}-{num}",
                score=90 if priority == "high" else 60,
                blocked_by=blocked_by,
            )
        )

    for item in signals.get("reports") or []:
        text = str(item.get("item") or "")
        repo = item.get("repo") or infer_repo(text)
        if repo not in ACTIVE_REPOS:
            repo = infer_repo(text)
        human = bool(_HUMAN_ACTION_RE.search(text))
        priority = "high" if re.search(r"(?i)broken|regression|blocked|security|leak|crash", text) else "medium"
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
        key = f"replenish-report-{item.get('report_date')}-{slugify(text, 40)}-{digest}"
        out.append(
            candidate(
                source="report",
                source_id=f"{item.get('report_date')}:{_short(text, 40)}",
                title=f"Follow up: {_short(text, 68)}",
                repo=repo,
                priority=priority,
                description=(
                    f"Report item from {item.get('report_path')} ({item.get('report_date')}): "
                    f"\"{text}\". Close this gap with the smallest change that resolves it and "
                    "verify with the repo's local checks."
                ),
                acceptance_criteria=[
                    f"Report item is resolved or explicitly ruled out with evidence: {_short(text, 100)}",
                    "Repo local checks pass on HEAD with exact pass/fail counts recorded",
                ],
                out_of_scope=["Do not broaden scope beyond the cited report item"],
                idempotency_key=key,
                score=70 if priority == "medium" else 80,
                blocked_by=f"human_action:{_short(text, 60)}" if human else None,
            )
        )

    for ms in signals.get("roadmap") or []:
        mid = str(ms.get("milestone_id") or "")
        title_rest = str(ms.get("title") or "")
        if not mid:
            continue
        text = f"{ms.get('summary') or ''} {ms.get('pass_when') or ''}".strip()
        repo = infer_repo(f"{ms.get('heading') or ''} {text}")
        blocked_by = f"human_action:{mid}" if ms.get("human_action") else None
        criteria = [
            f"Deliver the smallest verifiable slice of roadmap milestone {mid}: {_short(title_rest, 70)}",
            "Record the verification command and pass/fail counts in the task report",
        ]
        if ms.get("pass_when"):
            criteria.insert(1, f"Milestone pass condition met: {_short(ms['pass_when'], 140)}")
        out.append(
            candidate(
                source="roadmap",
                source_id=mid,
                title=f"Advance roadmap milestone {mid}: {_short(title_rest, 64)}",
                repo=repo,
                priority="medium" if mid in ("Phase 2", "B1") else "low",
                description=(
                    f"Roadmap {mid} (\"{title_rest}\") has no matching card on the board. "
                    f"{_short(text or 'Advance the next milestone step.', 240)}"
                ),
                acceptance_criteria=criteria,
                out_of_scope=[
                    "Do not start later milestones or touch unrelated repositories",
                ],
                idempotency_key=f"replenish-roadmap-{slugify(mid)}",
                score=50 if mid in ("Phase 2", "B1") else 40,
                blocked_by=blocked_by,
            )
        )

    return out


def sort_candidates(cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {"pr": 0, "issue": 1, "report": 2, "roadmap": 3}
    return sorted(
        cands,
        key=lambda c: (
            -PRIORITY_RANK.get(c.get("priority", "low"), 0),
            -int(c.get("score") or 0),
            order.get(c.get("source", ""), 9),
            c.get("title", ""),
        ),
    )


def find_duplicate(
    cand: dict[str, Any],
    existing_tasks: list[dict[str, Any]],
    pending: list[dict[str, Any]],
) -> Optional[str]:
    key = cand.get("idempotency_key")
    for task in existing_tasks:
        if task.get("status") == "archived":
            continue
        if key and task.get("idempotency_key") == key:
            return f"idempotency_key:{task.get('id')}"
    for task in existing_tasks:
        if task.get("status") == "archived":
            continue
        if titles_similar(cand["title"], str(task.get("title") or "")):
            return f"title:{task.get('id')}"
    for item in pending:
        if key and item.get("idempotency_key") == key:
            return f"pending:{item.get('path')}"
        if titles_similar(cand["title"], str(item.get("title") or "")):
            return f"pending:{item.get('path')}"
    return None


def detect_global_blockers(
    signals: dict[str, Any], board: dict[str, Any]
) -> list[str]:
    blockers: list[str] = []
    preflight = signals.get("preflight") or {}
    if preflight.get("overall") == "FAIL":
        blockers.append("preflight_fail")
    if preflight.get("missing_credentials"):
        blockers.append("missing_credentials:preflight")
    for item in board.get("credential_blockers") or []:
        blockers.append(f"missing_credentials:blocked_card:{item.get('id')}")
    return blockers


# --------------------------------------------------------------------------- template


def read_template(path: Path = TEMPLATE_PATH) -> str:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"task-inbox template not found: {p}")
    return p.read_text(encoding="utf-8")


def _template_parts(template: str) -> dict[str, Any]:
    lines = template.splitlines()
    header_lines: list[str] = []
    standards_line = ""
    sections: dict[str, list[str]] = {}
    current: Optional[str] = None
    for line in lines:
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            current = m.group(1).strip()
            sections[current] = []
            continue
        if current is None:
            if line.strip().startswith("# "):
                continue
            if line.strip():
                header_lines.append(line.rstrip())
                if line.strip().startswith("- **Standards:**"):
                    standards_line = line.strip()
            continue
        sections[current].append(line)
    return {"header": header_lines, "standards": standards_line, "sections": sections}


def _trim_blank(lines: list[str]) -> list[str]:
    out = list(lines)
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return out


def render_task_body(cand: dict[str, Any], template_path: Path = TEMPLATE_PATH) -> str:
    """Render the card body in the exact section order of task-inbox.md."""
    template = read_template(template_path)
    parts = _template_parts(template)
    lines: list[str] = [
        f"# Task: {cand['title']}",
        f"- **Repo:** `{cand['repo_path']}`",
        f"- **Priority:** `{cand['priority']}`",
        "- **Branch/Base:** `main` (base branch; the worker names the branch `task/<task_id>-<short-slug>`)",
        f"- **Hotspots:** `{cand.get('hotspots') or 'none'}`",
        f"- **Depends On:** `{cand.get('depends_on') or 'none'}`",
    ]
    if parts["standards"]:
        lines.append(parts["standards"])
    lines += ["", "## Description", cand["description"], "", "## Acceptance Criteria"]
    for item in cand.get("acceptance_criteria") or []:
        lines.append(f"- [ ] {item}")
    workflow = _trim_blank(parts["sections"].get("Workflow") or [])
    if workflow:
        lines += ["", "## Workflow", *workflow]
    lines += ["", "## Out of Scope / Constraints"]
    for item in cand.get("out_of_scope") or ["Keep the change scoped to the stated repository"]:
        lines.append(f"- {item}")
    return "\n".join(lines).rstrip() + "\n"


def validate_task_body(body: str) -> list[str]:
    """Check the rendered body against the task-inbox template contract."""
    errors: list[str] = []
    if not re.match(r"^# Task: \S", body or ""):
        errors.append("missing `# Task: <title>` heading")
    for label in REQUIRED_LABELS:
        if f"- **{label}:**" not in (body or ""):
            errors.append(f"missing `- **{label}:**` field")
    for heading in REQUIRED_HEADINGS:
        if not re.search(rf"^## {re.escape(heading)}\s*$", body or "", re.M):
            errors.append(f"missing `## {heading}` section")
    try:
        from drive_inbox import parse_task_markdown  # local module (shared parser)

        parsed = parse_task_markdown(body)
        if not parsed.get("valid"):
            errors.append(f"task-inbox parser rejected body: missing {parsed.get('missing')}")
    except Exception as exc:  # pragma: no cover - import failure is a real error
        errors.append(f"task-inbox parser unavailable: {exc}")
    return errors


# --------------------------------------------------------------------------- queue


def _hermes_create_task(
    *,
    db_path: Path,
    title: str,
    body: str,
    assignee: str,
    created_by: str,
    priority: int,
    idempotency_key: str,
) -> str:
    if "/opt/hermes" not in sys.path:
        sys.path.insert(0, "/opt/hermes")
    from hermes_cli.kanban_db import create_task  # type: ignore
    from hermes_cli.kanban_db_connect import connect_closing  # type: ignore

    with connect_closing(Path(db_path)) as conn:
        task_id = create_task(
            conn,
            title=title,
            body=body,
            assignee=assignee,
            created_by=created_by,
            priority=priority,
            idempotency_key=idempotency_key,
        )
    return str(task_id)


def queue_task(
    cand: dict[str, Any],
    body: str,
    *,
    db_path: Path = KANBAN_DB,
    create_fn: Optional[Callable[..., str]] = None,
) -> str:
    fn = create_fn or _hermes_create_task
    return fn(
        db_path=Path(db_path),
        title=cand["title"],
        body=body,
        assignee=ASSIGNEE,
        created_by=CREATED_BY,
        priority=PRIORITY_TO_INT.get(cand.get("priority", "medium"), 1),
        idempotency_key=cand["idempotency_key"],
    )


# --------------------------------------------------------------------------- state


def fresh_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "last_run_ts": None,
        "last_pass_ts": None,
        "last_queued_ts": None,
        "last_queued": None,
        "queued_by_day": {},
    }


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        st = fresh_state()
        if isinstance(data, dict):
            st.update(data)
        return st
    except (OSError, ValueError):
        return fresh_state()


def _prune_days(days: dict[str, Any], today: str) -> dict[str, int]:
    keep = {k: int(v) for k, v in (days or {}).items() if k == today}
    return keep


# --------------------------------------------------------------------------- sweep


def _record_pass(
    state_path: Path, state: dict[str, Any], ts: int, summary: dict[str, Any]
) -> None:
    """Persist the sweep timestamp for any idle apply pass (even without a queue)."""
    state["last_run_ts"] = ts
    state["last_pass_ts"] = ts
    try:
        atomic_write_json(Path(state_path), state)
    except OSError as exc:
        summary["state_error"] = redact(str(exc))


def run_sweep(
    *,
    db_path: Path = KANBAN_DB,
    roadmap_path: Path = ROADMAP_PATH,
    repo_roadmap_path: Path = REPO_ROADMAP_PATH,
    reports_dir: Path = REPORTS_DIR,
    pending_dir: Path = PENDING_DIR,
    template_path: Path = TEMPLATE_PATH,
    state_path: Path = STATE_PATH,
    workspace: Path = WORKSPACE,
    repos: Iterable[str] = ACTIVE_REPOS,
    org: str = ORG,
    now: Optional[int] = None,
    apply: bool = False,
    use_github: bool = USE_GITHUB,
    gh_runner: Optional[Callable[[list[str]], Any]] = None,
    create_fn: Optional[Callable[..., str]] = None,
    min_interval_s: int = MIN_INTERVAL_S,
    cooldown_s: int = COOLDOWN_S,
    max_per_day: int = MAX_PER_DAY,
    log_path: Optional[Path] = LOG_PATH,
) -> dict[str, Any]:
    """One sweep: idle check -> signals -> candidate -> render -> optional queue."""
    ts = int(now if now is not None else time.time())
    today = today_utc(ts)
    board = read_board(Path(db_path))
    summary: dict[str, Any] = {
        "ts": iso(ts),
        "idle": board["idle"],
        "ready": board["ready"],
        "running": board["running"],
        "action": "",
        "reason": "",
        "candidate": None,
        "task_id": None,
        "blockers": [],
        "deduped": [],
        "skipped_candidates": [],
    }

    if not board["idle"]:
        summary["action"] = "skip"
        summary["reason"] = "board_busy"
        log_line(log_path, summary)
        return summary

    # Loop guards run before any signal collection: cooldown, min sweep
    # interval and daily cap must cost zero gh calls.
    state = load_state(Path(state_path))
    last_pass = state.get("last_pass_ts")
    if min_interval_s > 0 and last_pass and ts - int(last_pass) < min_interval_s:
        summary["action"] = "cooldown"
        summary["reason"] = f"min_interval:{min_interval_s}s"
        log_line(log_path, summary)
        return summary
    last_queued = state.get("last_queued_ts")
    if cooldown_s > 0 and last_queued and ts - int(last_queued) < cooldown_s:
        summary["action"] = "cooldown"
        summary["reason"] = f"cooldown:{cooldown_s}s"
        log_line(log_path, summary)
        return summary
    queued_today = _prune_days(state.get("queued_by_day") or {}, today).get(today, 0)
    if max_per_day > 0 and queued_today >= max_per_day:
        summary["action"] = "daily_cap"
        summary["reason"] = f"max_per_day:{max_per_day}"
        log_line(log_path, summary)
        return summary

    signals = collect_signals(
        roadmap_path=Path(roadmap_path),
        repo_roadmap_path=Path(repo_roadmap_path),
        reports_dir=Path(reports_dir),
        pending_dir=Path(pending_dir),
        repos=repos,
        org=org,
        use_github=use_github,
        gh_runner=gh_runner,
    )
    summary["signal_counts"] = {
        "roadmap": len(signals["roadmap"]),
        "reports": len(signals["reports"]),
        "prs": len(signals["prs"]),
        "issues": len(signals["issues"]),
        "pending": len(signals["pending"]),
    }
    if signals["errors"]:
        summary["signal_errors"] = signals["errors"]

    blockers = detect_global_blockers(signals, board)
    summary["blockers"] = blockers
    if blockers:
        summary["action"] = "blocked"
        summary["reason"] = ",".join(blockers)
        if apply:
            _record_pass(Path(state_path), state, ts, summary)
        log_line(log_path, summary)
        return summary

    candidates = build_candidates(signals)
    blocked_candidates = [c for c in candidates if c.get("blocked_by")]
    summary["skipped_candidates"] = [
        {"title": c["title"], "blocked_by": c["blocked_by"]} for c in blocked_candidates
    ]
    unblocked = [c for c in candidates if not c.get("blocked_by")]
    eligible: list[dict[str, Any]] = []
    for cand in sort_candidates(unblocked):
        dup = find_duplicate(cand, board["tasks"], signals["pending"])
        if dup:
            summary["deduped"].append({"title": cand["title"], "duplicate_of": dup})
            continue
        eligible.append(cand)
    if not eligible:
        summary["action"] = "no_candidate"
        summary["reason"] = "all_candidates_deduped_or_blocked"
        if apply:
            _record_pass(Path(state_path), state, ts, summary)
        log_line(log_path, summary)
        return summary

    chosen = eligible[0]
    chosen["repo_path"] = f"{workspace}/{chosen['repo']}"
    body = render_task_body(chosen, template_path=Path(template_path))
    errors = validate_task_body(body)
    if errors:
        summary["action"] = "invalid_candidate"
        summary["reason"] = "; ".join(errors)
        summary["candidate"] = {
            "title": chosen["title"],
            "source": chosen["source"],
            "idempotency_key": chosen["idempotency_key"],
        }
        if apply:
            _record_pass(Path(state_path), state, ts, summary)
        log_line(log_path, summary)
        return summary

    summary["candidate"] = {
        "title": chosen["title"],
        "source": chosen["source"],
        "source_id": chosen["source_id"],
        "repo": chosen["repo"],
        "priority": chosen["priority"],
        "idempotency_key": chosen["idempotency_key"],
        "description": chosen["description"],
        "acceptance_criteria": chosen["acceptance_criteria"],
    }
    summary["body"] = body

    if not apply:
        summary["action"] = "would_queue"
        summary["reason"] = "dry_run"
        log_line(log_path, summary)
        return summary

    try:
        task_id = queue_task(chosen, body, db_path=Path(db_path), create_fn=create_fn)
    except Exception as exc:
        summary["action"] = "queue_failed"
        summary["reason"] = redact(str(exc))
        _record_pass(Path(state_path), state, ts, summary)
        log_line(log_path, summary)
        return summary

    state["last_run_ts"] = ts
    state["last_pass_ts"] = ts
    state["last_queued_ts"] = ts
    state["last_queued"] = {
        "task_id": task_id,
        "title": chosen["title"],
        "idempotency_key": chosen["idempotency_key"],
        "ts": ts,
    }
    days = _prune_days(state.get("queued_by_day") or {}, today)
    days[today] = days.get(today, 0) + 1
    state["queued_by_day"] = days
    try:
        atomic_write_json(Path(state_path), state)
    except OSError as exc:
        summary["state_error"] = redact(str(exc))

    summary["action"] = "queued"
    summary["task_id"] = task_id
    summary["reason"] = "idle_board"
    log_line(log_path, summary)
    return summary


# --------------------------------------------------------------------------- fixtures / self-test


def _self_test_create(db_path: Path):
    """Minimal create function for the offline self-test (no Hermes import)."""

    def _create(*, db_path, title, body, assignee, created_by, priority, idempotency_key):
        conn = sqlite3.connect(str(db_path))
        try:
            existing = conn.execute(
                "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived'",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return str(existing[0])
            task_id = f"t_self{int(time.time() * 1000) % 100000000:08x}"
            conn.execute(
                "INSERT INTO tasks (id, title, body, assignee, status, priority, created_by, created_at, workspace_kind, idempotency_key) "
                "VALUES (?, ?, ?, ?, 'ready', ?, ?, ?, 'scratch', ?)",
                (task_id, title, body, assignee, priority, created_by, int(time.time()), idempotency_key),
            )
            conn.commit()
            return task_id
        finally:
            conn.close()

    return _create


def _make_fixture_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                body TEXT,
                assignee TEXT,
                status TEXT NOT NULL,
                priority INTEGER DEFAULT 0,
                created_by TEXT,
                created_at INTEGER NOT NULL DEFAULT 0,
                workspace_kind TEXT NOT NULL DEFAULT 'scratch',
                idempotency_key TEXT,
                block_kind TEXT
            );
            CREATE TABLE task_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                body TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def self_test() -> int:
    """Offline end-to-end check of the idle detection, dedupe and queue loop."""
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        if not cond:
            failures.append(f"{name}{(': ' + detail) if detail else ''}")
        else:
            print(f"PASS {name}")

    with tempfile.TemporaryDirectory(prefix="backlog-replenish-selftest-") as tmp:
        root = Path(tmp)
        db = root / "kanban.db"
        _make_fixture_db(db)
        roadmap = root / "roadmap.md"
        roadmap.write_text(
            "# Roadmap\n\n"
            "## Phase 1: Verification Setup & Immediate Applications\n"
            "Apply for startup credits with a domain email.\n\n"
            "## Phase 2: Core Diagnostic Engine & Prototype\n"
            "Ship the live demo.centameta.com diagnostic prototype.\n",
            encoding="utf-8",
        )
        reports = root / "kanban-reports"
        (reports / "2026-12-22" / "tasks").mkdir(parents=True)
        (reports / "2026-12-22" / "preflight-check.md").write_text(
            "# Pre-Flight Check\n- **Overall Status:** `PASS`\n", encoding="utf-8"
        )
        (reports / "2026-12-22" / "tasks" / "t_demo.md").write_text(
            "# t_demo\n- **Repo:** `/workspace/centameta.com`\n\n"
            "## Found, not fixed\n- Playground page lacks an offline fallback note\n",
            encoding="utf-8",
        )
        pending = root / "pending"
        pending.mkdir()
        (pending / "existing.md").write_text(
            "# Task: Follow up: Playground page lacks an offline fallback note\n"
            "- **Repo:** `/workspace/centameta.com`\n",
            encoding="utf-8",
        )

        def fake_gh(args: list[str]) -> Any:
            if args[:2] == ["pr", "list"] and args[3].endswith("agent_tracker"):
                return [
                    {
                        "number": 77,
                        "title": "Add offline fallback note to playground",
                        "headRefName": "task/add-offline-note",
                        "isDraft": False,
                        "reviewDecision": "",
                        "mergeable": "MERGEABLE",
                        "statusCheckRollup": [],
                    }
                ]
            return []

        state = root / "state.json"
        log = root / "sweep.log"
        kwargs = dict(
            db_path=db,
            roadmap_path=roadmap,
            repo_roadmap_path=root / "none.md",
            reports_dir=reports,
            pending_dir=pending,
            template_path=TEMPLATE_PATH,
            state_path=state,
            workspace=root / "ws",
            repos=("agent_tracker", "centameta.com"),
            use_github=True,
            gh_runner=fake_gh,
            create_fn=_self_test_create(db),
            min_interval_s=0,
            cooldown_s=0,
            max_per_day=10,
            log_path=log,
        )

        # 1) empty board -> idle -> dry-run picks the open PR (highest priority)
        dry = run_sweep(now=1000, apply=False, **kwargs)
        check("idle detection on empty board", dry["idle"] is True and dry["action"] == "would_queue", json.dumps(dry))
        check("selects highest-priority candidate", (dry.get("candidate") or {}).get("source") == "pr", json.dumps(dry.get("candidate")))
        check("rendered body validates", not validate_task_body(dry.get("body") or ""), "; ".join(validate_task_body(dry.get("body") or "")))
        check("PR body carries merge-approval gate", "user approval" in (dry.get("body") or ""))
        check("dry-run leaves board untouched", read_board(db)["counts"] == {}, str(read_board(db)["counts"]))

        # 2) apply queues exactly one valid ready card
        applied = run_sweep(now=1001, apply=True, **kwargs)
        check("apply queues card", applied["action"] == "queued" and bool(applied.get("task_id")), json.dumps(applied))
        board = read_board(db)
        check("card is ready/default", board["ready"] == 1 and board["tasks"][0]["assignee"] == "default", str(board["tasks"]))
        body = board["tasks"][0]["body"] or ""
        check("queued body matches template", not validate_task_body(body))
        check("body has required headings", all(f"## {h}" in body for h in REQUIRED_HEADINGS))
        check("idempotency key stored", board["tasks"][0]["idempotency_key"] == "replenish-pr-agent-tracker-77", str(board["tasks"][0]))

        # 3) next sweep sees ready=1 -> not idle, no new card
        second = run_sweep(now=1002, apply=True, **kwargs)
        check("busy board skips replenishment", second["action"] == "skip" and second["idle"] is False, json.dumps(second))
        count = len(read_board(db)["tasks"])
        check("no duplicate queued while busy", count == 1, f"tasks={count}")

        # 4) finish the card, remove PR signal -> report item is deduped by pending/, roadmap fallback is blocked/human or used
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE tasks SET status = 'done'")
        conn.commit()
        conn.close()

        def no_pr(args: list[str]) -> Any:
            return []

        kwargs_no_pr = dict(kwargs, gh_runner=no_pr)
        third = run_sweep(now=2003, apply=True, **kwargs_no_pr)
        check("does not re-add done work", third["action"] in ("queued", "would_queue", "no_candidate", "blocked"), json.dumps(third))
        deduped_titles = [d["title"] for d in third.get("deduped", [])]
        check("pending inbox duplicate is guarded", any("Follow up" in t for t in deduped_titles), json.dumps(third.get("deduped")))
        if third["action"] in ("queued", "would_queue"):
            cand = third["candidate"]
            check(
                "next candidate is not the done PR",
                "PR #77" not in cand["title"],
                cand["title"],
            )
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE tasks SET status = 'done'")
        conn.commit()
        conn.close()

        # 5) pre-flight FAIL is a human-action blocker -> nothing queued
        (reports / "2026-12-22" / "preflight-check.md").write_text(
            "# Pre-Flight Check\n- **Overall Status:** `FAIL`\n", encoding="utf-8"
        )
        blocked = run_sweep(now=3004, apply=True, **kwargs_no_pr)
        check("preflight FAIL blocks replenishment", blocked["action"] == "blocked" and "preflight_fail" in blocked["blockers"], json.dumps(blocked))
        check(
            "blocked pass records last_pass_ts",
            json.loads(state.read_text(encoding="utf-8")).get("last_pass_ts") == 3004,
            state.read_text(encoding="utf-8"),
        )

        # 6) running card means not idle
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, status, priority, created_by, created_at, workspace_kind, idempotency_key) "
            "VALUES ('t_run', 'Busy', '', 'default', 'running', 0, 'test', 0, 'scratch', 'busy-key')"
        )
        conn.commit()
        conn.close()
        running = run_sweep(now=4005, apply=True, **kwargs_no_pr)
        check("running card blocks idle sweep", running["idle"] is False and running["action"] == "skip", json.dumps(running))

    if failures:
        print("SELF-TEST FAILED:")
        for item in failures:
            print(f"- {item}")
        return 1
    print("SELF-TEST OK")
    return 0


# --------------------------------------------------------------------------- cli


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Idle Kanban sweep backlog replenishment")
    parser.add_argument("--apply", action="store_true", help="queue the selected card (default)")
    parser.add_argument("--dry-run", action="store_true", help="report without queueing or writing state")
    parser.add_argument("--show-body", action="store_true", help="print the rendered task-inbox body first")
    parser.add_argument("--json", action="store_true", help="accepted for symmetry; stdout is always JSON")
    parser.add_argument("--self-test", action="store_true", help="run the offline fixture self-test and exit")
    parser.add_argument("--no-github", action="store_true", help="skip gh pr/issue lookups")
    parser.add_argument("--db", type=Path, default=KANBAN_DB)
    parser.add_argument("--roadmap", type=Path, default=ROADMAP_PATH)
    parser.add_argument("--reports-dir", type=Path, default=REPORTS_DIR)
    parser.add_argument("--pending-dir", type=Path, default=PENDING_DIR)
    parser.add_argument("--template", type=Path, default=TEMPLATE_PATH)
    parser.add_argument("--state", type=Path, default=STATE_PATH)
    parser.add_argument("--log", type=Path, default=LOG_PATH)
    parser.add_argument("--workspace", type=Path, default=WORKSPACE)
    parser.add_argument("--now", type=int, default=None, help="freeze now (epoch seconds; tests)")
    parser.add_argument("--min-interval", type=int, default=MIN_INTERVAL_S)
    parser.add_argument("--cooldown", type=int, default=COOLDOWN_S)
    parser.add_argument("--max-per-day", type=int, default=MAX_PER_DAY)
    parser.add_argument("--version", action="store_true", help="print version and exit")
    args = parser.parse_args(argv)

    if args.version:
        print("backlog_replenish 1.0.0")
        return 0
    if args.self_test:
        return self_test()

    try:
        summary = run_sweep(
            db_path=args.db,
            roadmap_path=args.roadmap,
            reports_dir=args.reports_dir,
            pending_dir=args.pending_dir,
            template_path=args.template,
            state_path=args.state,
            workspace=args.workspace,
            now=args.now,
            apply=not args.dry_run,
            use_github=not args.no_github and USE_GITHUB,
            min_interval_s=args.min_interval,
            cooldown_s=args.cooldown,
            max_per_day=args.max_per_day,
            log_path=args.log,
        )
    except FileNotFoundError as exc:
        print(json.dumps({"action": "error", "reason": redact(str(exc))}))
        return 2
    except Exception as exc:  # pragma: no cover - defensive CLI boundary
        print(json.dumps({"action": "error", "reason": redact(str(exc))}))
        return 2

    if args.show_body and summary.get("body"):
        print(summary["body"].rstrip())
    printable = {k: v for k, v in summary.items() if k != "body"}
    print(json.dumps(printable, sort_keys=True, ensure_ascii=False))
    if summary.get("action") == "queue_failed":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
