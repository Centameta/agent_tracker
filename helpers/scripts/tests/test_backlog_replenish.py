"""Offline tests for helpers/scripts/backlog_replenish.py.

Covers the idle-board detection, the replenishment pass (signals -> one
highest-priority unblocked candidate -> template-valid task-inbox body), the
dedupe/human-blocker/cooldown guardrails, and queueing one real ``ready`` card
through ``hermes_cli.kanban_db.create_task`` on a temporary board.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backlog_replenish as br  # noqa: E402
from drive_inbox import parse_task_markdown  # noqa: E402

MINIMAL_SCHEMA = """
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


def _make_db(tmp_path: Path, tasks: list[dict] | None = None, comments: list[tuple[str, str]] | None = None) -> Path:
    db = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(MINIMAL_SCHEMA)
        for task in tasks or []:
            conn.execute(
                "INSERT INTO tasks (id, title, body, assignee, status, priority, created_by, created_at, "
                "workspace_kind, idempotency_key, block_kind) VALUES (?, ?, ?, ?, ?, ?, 'test', 0, 'scratch', ?, ?)",
                (
                    task.get("id", "t_test"),
                    task.get("title", "Existing"),
                    task.get("body", ""),
                    task.get("assignee", "default"),
                    task.get("status", "done"),
                    task.get("priority", 0),
                    task.get("idempotency_key"),
                    task.get("block_kind"),
                ),
            )
        for task_id, body in comments or []:
            conn.execute("INSERT INTO task_comments (task_id, body) VALUES (?, ?)", (task_id, body))
        conn.commit()
    finally:
        conn.close()
    return db


def _fixtures(tmp_path: Path, *, preflight: str = "PASS", with_pending: bool = False) -> dict:
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(
        "# Roadmap\n\n"
        "## Phase 1: Verification Setup & Immediate Applications\n"
        "Apply for startup credits with a domain email.\n\n"
        "## Phase 2: Core Diagnostic Engine & Prototype\n"
        "Ship the live demo.centameta.com diagnostic prototype.\n",
        encoding="utf-8",
    )
    reports = tmp_path / "kanban-reports"
    (reports / "2026-12-22" / "tasks").mkdir(parents=True)
    (reports / "2026-12-22" / "preflight-check.md").write_text(
        f"# Pre-Flight Check\n- **Overall Status:** `{preflight}`\n", encoding="utf-8"
    )
    (reports / "2026-12-22" / "tasks" / "t_demo.md").write_text(
        "# t_demo\n- **Repo:** `/workspace/centameta.com`\n\n"
        "## Found, not fixed\n- Playground page lacks an offline fallback note\n",
        encoding="utf-8",
    )
    pending = tmp_path / "pending"
    pending.mkdir()
    if with_pending:
        (pending / "existing.md").write_text(
            "# Task: Follow up: Playground page lacks an offline fallback note\n"
            "- **Repo:** `/workspace/centameta.com`\n",
            encoding="utf-8",
        )
    return {
        "roadmap_path": roadmap,
        "repo_roadmap_path": tmp_path / "none.md",
        "reports_dir": reports,
        "pending_dir": pending,
        "template_path": br.TEMPLATE_PATH,
        "workspace": Path("/workspace"),
    }


def _gh_runner(prs: list[dict] | None = None, issues: list[dict] | None = None):
    def runner(args: list[str]):
        repo = args[3].split("/")[-1] if len(args) > 3 and "/" in args[3] else ""
        if args[:2] == ["pr", "list"]:
            return [p for p in (prs or []) if p.get("repo", "agent_tracker") == repo]
        if args[:2] == ["issue", "list"]:
            return [i for i in (issues or []) if i.get("repo", "agent_tracker") == repo]
        return []

    return runner


PR_FIXTURE = [
    {
        "number": 81,
        "title": "Add offline fallback note to playground",
        "headRefName": "task/add-offline-note",
        "isDraft": False,
        "reviewDecision": "",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [],
    }
]

REPORT_CAND_KEY = "replenish-report-2026-12-22"
REPORT_CAND_TITLE = "Follow up: Playground page lacks an offline fallback note"


def _test_create(tmp_path: Path):
    """Insert a ready card into the test board without the Hermes runtime."""

    def _create(*, db_path, title, body, assignee, created_by, priority, idempotency_key):
        conn = sqlite3.connect(str(db_path))
        try:
            existing = conn.execute(
                "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived'",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return str(existing[0])
            task_id = "t_" + __import__("hashlib").sha1(idempotency_key.encode()).hexdigest()[:8]
            conn.execute(
                "INSERT INTO tasks (id, title, body, assignee, status, priority, created_by, created_at, "
                "workspace_kind, idempotency_key) VALUES (?, ?, ?, ?, 'ready', ?, ?, 1000, 'scratch', ?)",
                (task_id, title, body, assignee, priority, created_by, idempotency_key),
            )
            conn.commit()
            return task_id
        finally:
            conn.close()

    return _create


def _sweep_kwargs(tmp_path: Path, db: Path, fx: dict, **overrides):
    kwargs = dict(
        db_path=db,
        state_path=tmp_path / "state.json",
        log_path=tmp_path / "sweep.log",
        use_github=True,
        gh_runner=_gh_runner(),
        create_fn=_test_create(tmp_path),
        min_interval_s=0,
        cooldown_s=0,
        max_per_day=10,
        **fx,
    )
    kwargs.update(overrides)
    return kwargs


# --------------------------------------------------------------------------- idle detection


def test_idle_only_when_ready_and_running_are_zero(tmp_path: Path) -> None:
    db = _make_db(tmp_path, [{"id": "t_done", "status": "done"}, {"id": "t_blocked", "status": "blocked"}])
    board = br.read_board(db)
    assert board["idle"] is True and board["ready"] == 0 and board["running"] == 0

    (tmp_path / "ready").mkdir()
    db_ready = _make_db(tmp_path / "ready", [{"id": "t_r", "status": "ready"}])
    assert br.read_board(db_ready)["idle"] is False

    (tmp_path / "running").mkdir()
    db_running = _make_db(tmp_path / "running", [{"id": "t_run", "status": "running"}])
    board_running = br.read_board(db_running)
    assert board_running["idle"] is False and board_running["running"] == 1


def test_sweep_skips_when_board_has_ready_card(tmp_path: Path) -> None:
    db = _make_db(tmp_path, [{"id": "t_r", "status": "ready"}])
    fx = _fixtures(tmp_path)
    summary = br.run_sweep(now=1000, apply=True, **_sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(PR_FIXTURE)))
    assert summary["action"] == "skip" and summary["reason"] == "board_busy"
    assert len(br.read_board(db)["tasks"]) == 1


# --------------------------------------------------------------------------- signals + selection


def test_replenishment_picks_open_pr_and_renders_valid_template(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    summary = br.run_sweep(
        now=1000, apply=False, **_sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(PR_FIXTURE))
    )
    assert summary["idle"] is True
    assert summary["action"] == "would_queue"
    assert summary["candidate"]["source"] == "pr"
    assert summary["candidate"]["title"].startswith("Review and merge PR #81 in agent_tracker")
    assert summary["candidate"]["idempotency_key"] == "replenish-pr-agent-tracker-81"
    body = summary["body"]
    # Strict task-inbox.md contract: labels, headings, order, no placeholders left.
    for required in (
        "# Task: ",
        "- **Repo:** `/workspace/agent_tracker`",
        "- **Priority:** `high`",
        "- **Branch/Base:** `main`",
        "- **Hotspots:** `none`",
        "- **Depends On:** `none`",
        "- **Standards:**",
        "\n## Description\n",
        "\n## Acceptance Criteria\n",
        "\n## Workflow\n",
        "\n## Out of Scope / Constraints\n",
    ):
        assert required in body, required
    for placeholder in ("<Short imperative title>", "<1-3 sentences", "<Measurable check", "<comma-separated"):
        assert placeholder not in body
    assert br.validate_task_body(body) == []
    parsed = parse_task_markdown(body)
    assert parsed["valid"] is True
    assert parsed["title"] == summary["candidate"]["title"]
    assert parsed["repo"] == "/workspace/agent_tracker"


def test_report_item_and_roadmap_fallback_are_considered(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    summary = br.run_sweep(now=1000, apply=False, **_sweep_kwargs(tmp_path, db, fx))
    assert summary["candidate"]["source"] == "report"
    assert summary["candidate"]["title"] == REPORT_CAND_TITLE
    assert summary["candidate"]["repo"] == "centameta.com"

    # Roadmap: Phase 1 needs a human (application/domain email); Phase 2 is actionable.
    signals = br.collect_signals(
        **_signals_paths(fx), repos=("agent_tracker", "centameta.com"), use_github=False
    )
    cands = br.build_candidates(signals)
    phase1 = next(c for c in cands if c["source_id"] == "Phase 1")
    phase2 = next(c for c in cands if c["source_id"] == "Phase 2")
    assert phase1["blocked_by"] == "human_action:Phase 1"
    assert phase2["blocked_by"] is None
    assert phase2["repo"] == "centameta.com"


def _signals_paths(fx: dict) -> dict:
    return {
        "roadmap_path": fx["roadmap_path"],
        "repo_roadmap_path": fx["repo_roadmap_path"],
        "reports_dir": fx["reports_dir"],
        "pending_dir": fx["pending_dir"],
    }


def test_github_failure_is_recorded_not_fatal(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)

    def boom(args):
        raise RuntimeError("gh offline")

    summary = br.run_sweep(now=1000, apply=False, **_sweep_kwargs(tmp_path, db, fx, gh_runner=boom))
    assert summary["action"] == "would_queue"
    assert summary["candidate"]["source"] == "report"
    assert any("gh pr list failed" in err for err in summary["signal_errors"])


def test_blocked_issue_label_and_human_issue_are_skipped(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    issues = [
        {"number": 5, "title": "Needs partner API key", "labels": [{"name": "needs-human"}]},
        {"number": 6, "title": "Fix parser crash", "labels": [{"name": "bug"}]},
    ]
    summary = br.run_sweep(
        now=1000,
        apply=False,
        **_sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner([], issues)),
    )
    assert summary["candidate"]["title"].startswith("Resolve issue #6 in agent_tracker")
    assert any("Needs partner API key" in item["title"] for item in summary["skipped_candidates"])


def test_product_state_inspects_git_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "nixy-edge"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    (repo / "b.txt").write_text("y", encoding="utf-8")
    state = br._product_state(repo)
    assert state["exists"] is True
    assert state["branch"] == "main"
    assert state["head"] and len(state["head"]) == 7
    assert state["dirty"] == 1
    assert state["last_commit"] == "init"
    missing = br._product_state(tmp_path / "missing")
    assert missing["exists"] is False and missing["branch"] is None


# --------------------------------------------------------------------------- dedupe guardrails


@pytest.mark.parametrize(
    "existing",
    [
        {"id": "t_done", "status": "done", "title": REPORT_CAND_TITLE},
        {"id": "t_ready", "status": "ready", "title": REPORT_CAND_TITLE},
        {"id": "t_blocked", "status": "blocked", "title": REPORT_CAND_TITLE},
        {"id": "t_key", "status": "done", "title": "Different wording", "idempotency_key": "replenish-report-2026-12-22-playground-page-lacks-an-offline-fallbac-2d8c213b"},
    ],
)
def test_dedupe_against_existing_tasks(tmp_path: Path, existing: dict) -> None:
    db = _make_db(tmp_path, [existing])
    fx = _fixtures(tmp_path)
    signals = br.collect_signals(**_signals_paths(fx), repos=("agent_tracker", "centameta.com"), use_github=False)
    report_cand = next(c for c in br.build_candidates(signals) if c["source"] == "report")
    assert br.find_duplicate(report_cand, br.read_board(db)["tasks"], []) is not None
    if existing["status"] != "ready":
        summary = br.run_sweep(now=1000, apply=False, **_sweep_kwargs(tmp_path, db, fx))
        assert any(REPORT_CAND_TITLE == d["title"] for d in summary["deduped"])


def test_dedupe_against_pending_inbox_file(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path, with_pending=True)
    summary = br.run_sweep(now=1000, apply=False, **_sweep_kwargs(tmp_path, db, fx))
    assert any(REPORT_CAND_TITLE in d["title"] for d in summary["deduped"])
    assert not (summary["candidate"] and summary["candidate"]["title"] == REPORT_CAND_TITLE)


def test_dedupe_key_matches_report_item(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    signals = br.collect_signals(**_signals_paths(fx), repos=("centameta.com",), use_github=False)
    report_cand = next(c for c in br.build_candidates(signals) if c["source"] == "report")
    assert report_cand["idempotency_key"].startswith(REPORT_CAND_KEY)
    existing = [{"id": "t_x", "status": "done", "title": "unrelated", "idempotency_key": report_cand["idempotency_key"]}]
    assert br.find_duplicate(report_cand, existing, []) == "idempotency_key:t_x"


# --------------------------------------------------------------------------- human blockers / loop guard


def test_preflight_fail_blocks_replenishment(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path, preflight="FAIL")
    summary = br.run_sweep(now=1000, apply=True, **_sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(PR_FIXTURE)))
    assert summary["action"] == "blocked"
    assert "preflight_fail" in summary["blockers"]
    assert len(br.read_board(db)["tasks"]) == 0


def test_missing_credentials_in_preflight_blocks(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    (fx["reports_dir"] / "2026-12-22" / "preflight-check.md").write_text(
        "# Pre-Flight Check\n- **Overall Status:** `WARN`\n| Google Drive Write Access | `FAIL` | not connected (missing credential) | re-auth |\n",
        encoding="utf-8",
    )
    summary = br.run_sweep(now=1000, apply=True, **_sweep_kwargs(tmp_path, db, fx))
    assert summary["action"] == "blocked"
    assert "missing_credentials:preflight" in summary["blockers"]
    assert len(br.read_board(db)["tasks"]) == 0


def test_blocked_card_asking_for_credentials_blocks(tmp_path: Path) -> None:
    db = _make_db(
        tmp_path,
        [{"id": "t_cred", "status": "blocked", "block_kind": "needs_input", "title": "Publish release"}],
        comments=[("t_cred", "Need a missing credential: production API key before I can continue.")],
    )
    fx = _fixtures(tmp_path)
    summary = br.run_sweep(now=1000, apply=True, **_sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(PR_FIXTURE)))
    assert summary["action"] == "blocked"
    assert "missing_credentials:blocked_card:t_cred" in summary["blockers"]
    assert len(br.read_board(db)["tasks"]) == 1


def test_cooldown_interval_and_daily_cap_prevent_loops(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    state = tmp_path / "state.json"

    # inter-queue cooldown
    state.write_text(json.dumps({"last_queued_ts": 1000, "queued_by_day": {}}), encoding="utf-8")
    summary = br.run_sweep(now=1100, apply=True, **_sweep_kwargs(tmp_path, db, fx, cooldown_s=600))
    assert summary["action"] == "cooldown"
    assert len(br.read_board(db)["tasks"]) == 0

    # minimum sweep interval (prevents per-minute signal collection while idle)
    state.write_text(json.dumps({"last_pass_ts": 1000, "queued_by_day": {}}), encoding="utf-8")
    summary = br.run_sweep(now=1100, apply=True, **_sweep_kwargs(tmp_path, db, fx, min_interval_s=300))
    assert summary["action"] == "cooldown"
    assert summary["reason"] == "min_interval:300s"

    # daily cap
    state.write_text(
        json.dumps({"queued_by_day": {"1970-01-01": 2}}), encoding="utf-8"
    )
    summary = br.run_sweep(now=1000, apply=True, **_sweep_kwargs(tmp_path, db, fx, max_per_day=2))
    assert summary["action"] == "daily_cap"
    assert len(br.read_board(db)["tasks"]) == 0


def test_loop_guards_skip_signal_collection(tmp_path: Path) -> None:
    """Cooldown, min-interval and daily cap must make zero gh calls."""
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    state = tmp_path / "state.json"

    def counting_runner(prs=None):
        calls: list[list[str]] = []

        def runner(args: list[str]):
            calls.append(list(args))
            return _gh_runner(prs)(args)

        return calls, runner

    cases = [
        ("min_interval", {"last_pass_ts": 1000, "queued_by_day": {}}, 1100, 300, 0, 10, "min_interval:300s"),
        ("cooldown", {"last_queued_ts": 1000, "last_pass_ts": 1000, "queued_by_day": {}}, 1100, 0, 1800, 10, "cooldown:1800s"),
        ("daily_cap", {"queued_by_day": {"1970-01-01": 2}}, 1000, 0, 0, 2, "max_per_day:2"),
    ]
    for name, saved, now, min_iv, cd, cap, reason in cases:
        state.write_text(json.dumps(saved), encoding="utf-8")
        calls, runner = counting_runner(PR_FIXTURE)
        summary = br.run_sweep(
            now=now,
            apply=True,
            **_sweep_kwargs(
                tmp_path, db, fx, gh_runner=runner, min_interval_s=min_iv, cooldown_s=cd, max_per_day=cap
            ),
        )
        expected_action = "daily_cap" if name == "daily_cap" else "cooldown"
        assert summary["action"] == expected_action, (name, summary)
        assert summary["reason"] == reason, (name, summary)
        assert calls == [], f"{name}: gh called {len(calls)} times"
        assert len(br.read_board(db)["tasks"]) == 0


def test_no_candidate_pass_records_last_pass_and_throttles_next_tick(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    empty = tmp_path / "empty"
    (empty / "reports").mkdir(parents=True)
    (empty / "pending").mkdir()
    roadmap = empty / "roadmap.md"
    roadmap.write_text("# Roadmap\n\n## Notes\nNo milestones yet.\n", encoding="utf-8")
    fx = {
        "roadmap_path": roadmap,
        "repo_roadmap_path": empty / "none.md",
        "reports_dir": empty / "reports",
        "pending_dir": empty / "pending",
        "template_path": br.TEMPLATE_PATH,
        "workspace": Path("/workspace"),
    }
    state = tmp_path / "state.json"
    calls: list[list[str]] = []

    def runner(args: list[str]):
        calls.append(list(args))
        return []

    kwargs = _sweep_kwargs(tmp_path, db, fx, gh_runner=runner, state_path=state, min_interval_s=300)
    first = br.run_sweep(now=1000, apply=True, **kwargs)
    assert first["action"] == "no_candidate", first
    assert calls, "first pass should collect signals"
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["last_pass_ts"] == 1000
    assert saved["last_queued_ts"] is None

    calls.clear()
    second = br.run_sweep(now=1060, apply=True, **kwargs)
    assert second["action"] == "cooldown" and second["reason"] == "min_interval:300s"
    assert calls == [], f"throttled tick made {len(calls)} gh calls"

    # After the interval window, a new pass collects signals again.
    third = br.run_sweep(now=1301, apply=True, **kwargs)
    assert third["action"] == "no_candidate"
    assert calls, "post-interval pass should collect signals"


def test_blocked_pass_records_last_pass_and_throttles_next_tick(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path, preflight="FAIL")
    state = tmp_path / "state.json"
    calls: list[list[str]] = []

    def runner(args: list[str]):
        calls.append(list(args))
        return []

    kwargs = _sweep_kwargs(tmp_path, db, fx, gh_runner=runner, state_path=state, min_interval_s=300)
    blocked = br.run_sweep(now=1000, apply=True, **kwargs)
    assert blocked["action"] == "blocked"
    assert json.loads(state.read_text(encoding="utf-8"))["last_pass_ts"] == 1000

    calls.clear()
    again = br.run_sweep(now=1100, apply=True, **kwargs)
    assert again["action"] == "cooldown" and again["reason"] == "min_interval:300s"
    assert calls == [], f"throttled tick made {len(calls)} gh calls"


def test_report_narrative_bullets_are_never_candidates(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    report = fx["reports_dir"] / "2026-12-22" / "tasks" / "t_demo.md"
    report.write_text(
        "# t_demo\n- **Repo:** `/workspace/nixy-edge`\n\n"
        "## Risks / Hotspots / Remaining\n"
        "- Hotspots touched: `Cargo.toml`, `Cargo.lock` (minimal additions), `README.md`; no open PRs currently overlap them. Re-check open PRs before merge.\n"
        "- Branch name `task/nixy-edge-circuit-core` follows the explicit branch named in the task body.\n"
        "- Release decision: minor at next release; `[Unreleased]` changelog entry added, no version bump or tag.\n"
        "- Running container already has `ctx7`/`nix` in `/opt/data/.local`; host image rebuild still needed.\n\n"
        "## Found, not fixed\n"
        "- Playground page lacks an offline fallback note\n"
        "- Verified against the local mirror; no action needed here.\n"
        "- GitHub reports 1 high Dependabot vulnerability on the default branch; out of scope for this task.\n",
        encoding="utf-8",
    )
    items = br.parse_reports(fx["reports_dir"])
    texts = [i["item"] for i in items]
    assert "Playground page lacks an offline fallback note" in texts
    assert any("Dependabot vulnerability" in t for t in texts)
    assert not any("Hotspots touched" in t or "Branch name" in t or "Release decision" in t for t in texts)
    assert not any("no action needed" in t for t in texts)
    assert len(items) == 2

    signals = br.collect_signals(
        **_signals_paths(fx), repos=("agent_tracker", "nixy-edge", "centameta.com"), use_github=False
    )
    report_cands = [c for c in br.build_candidates(signals) if c["source"] == "report"]
    titles = [c["title"] for c in report_cands]
    assert len(report_cands) == 2
    assert not any(
        junk in t for t in titles for junk in ("Hotspots touched", "Branch name", "Release decision")
    )

    summary = br.run_sweep(now=1000, apply=True, **_sweep_kwargs(tmp_path, db, fx))
    assert summary["action"] == "queued"
    assert "Follow up:" in summary["candidate"]["title"]
    assert "Hotspots" not in summary["candidate"]["title"]


# --------------------------------------------------------------------------- PR merge gate


@pytest.mark.parametrize(
    "path,expected",
    [
        ("config.yaml", True),
        ("cron/jobs.json", True),
        ("SOUL.md", True),
        ("docker/hermes/state/SOUL.md", True),
        ("./config.yaml", True),
        ("helpers/scripts/task_close_check.py", False),
        ("helpers/scripts/README.md", False),
        ("cron/other-script.py", False),
        ("helpers/config/schedules.md", False),
        (".pre-commit-config.yaml", False),
        ("helpers/tools/wrappers.json", False),
        ("docs/INDEX.md", False),
        ("CHANGELOG.md", False),
        ("helpers/templates/task-inbox.md", False),
        ("", False),
    ],
)
def test_is_live_config_path(path: str, expected: bool) -> None:
    assert br.is_live_config_path(path) is expected


def test_pr_touching_helper_scripts_is_merge_eligible(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    prs = [
        {
            "number": 82,
            "title": "Add task-close validation hook",
            "headRefName": "task/task-close-check",
            "isDraft": False,
            "reviewDecision": "",
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [],
            "files": [
                {"path": "helpers/scripts/task_close_check.py"},
                {"path": ".pre-commit-config.yaml"},
                {"path": "docs/INDEX.md"},
            ],
        }
    ]
    summary = br.run_sweep(now=1000, apply=False, **_sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(prs)))
    assert summary["action"] == "would_queue"
    cand = summary["candidate"]
    assert cand["source"] == "pr"
    assert cand["title"].startswith("Review and merge PR #82 in agent_tracker")
    body = summary["body"]
    assert br.validate_task_body(body) == []
    assert "merge only after local checks pass on HEAD" in body
    assert "record exact commands, pass/fail counts and untested checks in the PR comment" in body
    assert "never merge over a check that actually ran and failed" in body
    assert "GitHub CI is not a merge gate" in body
    assert "- [ ] Merge PR #82 with the repo's merge method" in body
    assert "live-config drift baselines" not in body


def test_pr_touching_live_config_flags_for_approval(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    prs = [
        {
            "number": 85,
            "title": "Update live SOUL and cron baseline",
            "headRefName": "task/live-baseline",
            "isDraft": False,
            "reviewDecision": "",
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [],
            "files": [
                {"path": "config.yaml"},
                {"path": "cron/jobs.json"},
                {"path": "SOUL.md"},
                {"path": "helpers/scripts/backlog_replenish.py"},
            ],
        }
    ]
    summary = br.run_sweep(now=1000, apply=False, **_sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(prs)))
    assert summary["action"] == "would_queue"
    cand = summary["candidate"]
    assert cand["title"].startswith("Review and merge PR #85 in agent_tracker")
    body = summary["body"]
    assert br.validate_task_body(body) == []
    assert "merge only after local checks pass on HEAD" in body
    assert "GitHub CI is not a merge gate" in body
    assert "config.yaml" in body
    assert "cron/jobs.json" in body
    assert "SOUL.md" in body
    assert "flag for approval" in body
    assert "do not modify live config" in body
    assert "Do not merge PR #85 in this task" not in body


def test_pr_without_live_config_uses_policy_merge_gate(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    prs = [
        {
            "number": 83,
            "title": "Document release checklist",
            "headRefName": "task/release-docs",
            "isDraft": False,
            "reviewDecision": "",
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [],
            "files": [{"path": "docs/RELEASE_PROTOCOL.md"}],
        }
    ]
    summary = br.run_sweep(now=1000, apply=False, **_sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(prs)))
    body = summary["body"]
    assert summary["candidate"]["title"].startswith("Review and merge PR #83 in agent_tracker")
    assert br.validate_task_body(body) == []
    assert "merge only after local checks pass on HEAD" in body
    assert "GitHub CI is not a merge gate" in body
    assert "live-config drift baselines" not in body


def test_collect_open_prs_records_files_and_live_config_paths(tmp_path: Path) -> None:
    prs = [
        {
            "number": 84,
            "title": "Live config change",
            "headRefName": "task/live",
            "isDraft": False,
            "statusCheckRollup": [],
            "files": [
                {"path": "cron/jobs.json"},
                {"path": "SOUL.md"},
                {"path": "helpers/scripts/task_close_check.py"},
                {"path": "docs/INDEX.md"},
            ],
        }
    ]
    collected = br.collect_open_prs(("agent_tracker",), org="Centameta", gh_runner=_gh_runner(prs))
    assert collected[0]["files"] == [
        "cron/jobs.json",
        "SOUL.md",
        "helpers/scripts/task_close_check.py",
        "docs/INDEX.md",
    ]
    assert collected[0]["live_config_paths"] == ["SOUL.md", "cron/jobs.json"]


# --------------------------------------------------------------------------- queue once / no duplicate


def test_apply_queues_exactly_one_card_and_second_sweep_does_not_duplicate(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    state = tmp_path / "state.json"
    kwargs = _sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(PR_FIXTURE), state_path=state, log_path=tmp_path / "sweep.log")

    first = br.run_sweep(now=1000, apply=True, **kwargs)
    assert first["action"] == "queued" and first["task_id"]
    board = br.read_board(db)
    assert board["ready"] == 1 and len(board["tasks"]) == 1
    assert board["tasks"][0]["status"] == "ready"
    assert board["tasks"][0]["assignee"] == "default"
    assert board["tasks"][0]["created_by"] == "backlog-replenish"
    assert board["tasks"][0]["priority"] == br.PRIORITY_TO_INT["high"]
    assert br.validate_task_body(board["tasks"][0]["body"]) == []

    # After queueing, ready=1 so the next sweep is not idle -> no loop, no duplicate.
    second = br.run_sweep(now=1001, apply=True, **kwargs)
    assert second["action"] == "skip" and second["idle"] is False
    assert len(br.read_board(db)["tasks"]) == 1

    # State recorded the queue for cooldown/cap accounting.
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["last_queued"]["task_id"] == first["task_id"]
    assert saved["queued_by_day"]["1970-01-01"] == 1


def test_finished_card_is_not_readded(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    kwargs = _sweep_kwargs(tmp_path, db, fx, gh_runner=_gh_runner(PR_FIXTURE))
    first = br.run_sweep(now=1000, apply=True, **kwargs)
    assert first["action"] == "queued"

    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE tasks SET status = 'done'")
    conn.commit()
    conn.close()

    # Same PR still open but card is done -> deduped; falls through to the report item.
    second = br.run_sweep(now=2000, apply=True, **kwargs)
    assert second["action"] == "queued"
    assert second["candidate"]["title"] == REPORT_CAND_TITLE
    assert any("PR #81" in d["title"] for d in second["deduped"])
    assert len(br.read_board(db)["tasks"]) == 2


def test_dry_run_cli_does_not_write_state_or_board(tmp_path: Path, capsys) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    state = tmp_path / "state.json"
    rc = br.main(
        [
            "--db", str(db),
            "--roadmap", str(fx["roadmap_path"]),
            "--reports-dir", str(fx["reports_dir"]),
            "--pending-dir", str(fx["pending_dir"]),
            "--template", str(fx["template_path"]),
            "--state", str(state),
            "--log", str(tmp_path / "sweep.log"),
            "--workspace", str(fx["workspace"]),
            "--no-github",
            "--dry-run",
            "--now", "1000",
        ]
    )
    assert rc == 0
    line = capsys.readouterr().out.strip().splitlines()[-1]
    payload = json.loads(line)
    assert payload["action"] == "would_queue"
    assert payload["idle"] is True
    assert not state.exists()
    assert len(br.read_board(db)["tasks"]) == 0


def test_cli_default_apply_queues_once(tmp_path: Path, monkeypatch, capsys) -> None:
    db = _make_db(tmp_path)
    fx = _fixtures(tmp_path)
    monkeypatch.setattr(br, "_hermes_create_task", _test_create(tmp_path))
    argv = [
        "--db", str(db),
        "--roadmap", str(fx["roadmap_path"]),
        "--reports-dir", str(fx["reports_dir"]),
        "--pending-dir", str(fx["pending_dir"]),
        "--template", str(fx["template_path"]),
        "--state", str(tmp_path / "state.json"),
        "--log", str(tmp_path / "sweep.log"),
        "--workspace", "/workspace",
        "--no-github",
        "--now", "1000",
    ]
    assert br.main(argv) == 0
    first = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert first["action"] == "queued"
    assert br.read_board(db)["ready"] == 1
    # Second tick sees ready=1 and skips; no duplicate card.
    assert br.main(argv) == 0
    second = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert second["action"] == "skip"
    assert len(br.read_board(db)["tasks"]) == 1


def test_hermes_create_task_queues_real_ready_card(tmp_path: Path, monkeypatch) -> None:
    """Exercise the real hermes_cli path (outside a fenced worker env)."""
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.syspath_prepend("/opt/hermes")
    pytest.importorskip("hermes_cli", reason="requires the Hermes runtime")
    from hermes_cli.kanban_db_connect import connect_closing  # noqa: E402

    db = tmp_path / "kanban.db"
    with connect_closing(db):
        pass  # initialize the full Kanban schema, board stays empty
    fx = _fixtures(tmp_path)
    summary = br.run_sweep(
        now=1000,
        apply=True,
        **_sweep_kwargs(
            tmp_path,
            db,
            fx,
            gh_runner=_gh_runner(PR_FIXTURE),
            state_path=tmp_path / "state.json",
            log_path=tmp_path / "sweep.log",
            create_fn=None,
        ),
    )
    assert summary["action"] == "queued", summary
    with sqlite3.connect(str(db)) as conn:
        row = conn.execute(
            "SELECT status, assignee, created_by, priority, idempotency_key FROM tasks WHERE id = ?",
            (summary["task_id"],),
        ).fetchone()
    assert row == ("ready", "default", "backlog-replenish", br.PRIORITY_TO_INT["high"], "replenish-pr-agent-tracker-81")
    assert br.read_board(db)["ready"] == 1

    with sqlite3.connect(str(db)) as conn:
        events = conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id = ? AND kind = 'created'",
            (summary["task_id"],),
        ).fetchone()[0]
    assert events >= 1


def test_self_test() -> None:
    assert br.self_test() == 0
