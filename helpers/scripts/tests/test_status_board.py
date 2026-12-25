"""Unit tests for status_board — the 3 local fixtures (no disk state, no network)."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import status_board  # noqa: E402

NOW = datetime(2026, 12, 21, 20, 5, tzinfo=timezone.utc)


def _render(name: str, state=None, detail_dir=None) -> str:
    quota, cron, board, git, prev = status_board._fixture(name, NOW)
    ev = status_board.build(NOW, quota, cron, board, git, state if state is not None else prev)
    return status_board.render(NOW, ev["slot_colors"], ev["items"], detail_dir=detail_dir)


def test_fixture_quiet_is_layer0_only():
    out = _render("quiet")
    lines = out.strip().splitlines()
    assert lines == ["[🟦 CRON]  [🟦 GDrive]  [🟦 BOARD]  [🟦 GIT]  ·  2026-12-21 20:05 UTC"]


def test_fixture_quota_failure_has_inline_detail():
    out = _render("quota")
    lines = out.strip().splitlines()
    assert lines[0].startswith("[🟦 CRON]  [🟥 GDrive]  [🟦 BOARD]  [🟦 GIT]  ·  2026-12-21 20:05 UTC")
    assert lines[1] == "🟥 GDrive  QUOTA · 1000/1000 · reset 00:00Z (~3h57m) · r#1"
    assert lines[2] == "  code=DAILY_LIMIT_REACHED · billing https://portal.nousresearch.com/billing"
    assert "▸" not in out and "<details>" not in out


def test_fixture_mixed_ingest_triage_inline_details():
    out = _render("mixed")
    assert "[🟥 GDrive]  [🟨 BOARD]  [🟨 GIT]" in out
    for needle in ("OAUTH", "CONNECTION_REQUIRED", "EDIT", "PROVIDER_ERROR",
                   "AGE · 17 idle · 48h+", "BLOCK · 2 blocked", "TREE · agent_tracker (3)",
                   "SYNC · centameta.com behind 2", "DELTA · +3 created · -5 closed · ready 20→17",
                   # inline Layer 2 lines
                   "  ?? helpers/scripts/a.bak",
                   "   M helpers/scripts/status_board.py",
                   "  t_468f7984 52.0h · Add provider 429 throttle",
                   "  fix: hermes kanban assign <id> default",
                   "  t_b0000001 · Blocked example one",
                   "  1111111 feat: newer site commit",
                   "  code=CONNECTION_REQUIRED ×1 · ledger"):
        assert needle in out, needle
    assert "▸" not in out and "<details>" not in out


def test_inline_cap_10_and_full_list_file(tmp_path):
    quota, cron, board, git, prev = status_board._fixture("mixed", NOW)
    entries = [f"?? helpers/scripts/file_{i:02d}.bak" for i in range(12)]
    for repo in git["repos"]:
        if repo["name"] == "agent_tracker":
            repo["entries"] = entries
            repo["dirty"] = len(entries)
    ev = status_board.build(NOW, quota, cron, board, git, prev)
    out = status_board.render(NOW, ev["slot_colors"], ev["items"], detail_dir=tmp_path)
    tree_block = out.split("GIT  TREE")[1].split("GIT  SYNC")[0]
    assert tree_block.count("file_") == 10
    assert "... +2 more (full list: " in tree_block
    detail_file = tmp_path / "status_board_detail_git_tree.txt"
    assert detail_file.exists()
    assert len(detail_file.read_text(encoding="utf-8").strip().splitlines()) == 12
    assert "file_11.bak" in detail_file.read_text(encoding="utf-8")


def test_cron_missed_uses_next_run_at_not_gap_median(tmp_path, monkeypatch):
    """A schedule change (2-hourly -> daily) must not flag a healthy job as missed."""
    import json
    import sqlite3

    exe_db = tmp_path / "executions.db"
    con = sqlite3.connect(exe_db)
    con.execute(
        "CREATE TABLE executions (id TEXT PRIMARY KEY, job_id TEXT NOT NULL, source TEXT NOT NULL,"
        " process_id TEXT NOT NULL, pid INTEGER NOT NULL, process_started_at INTEGER,"
        " status TEXT NOT NULL, handoff_pending INTEGER NOT NULL DEFAULT 0,"
        " handoff_started_at REAL, claimed_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,"
        " error TEXT)")
    # daily_job ran 2-hourly until 2026-12-24 06:15, then daily; hourly_job is overdue.
    daily_stamps = ["2026-12-23T02:15:00+00:00", "2026-12-23T04:15:00+00:00",
                    "2026-12-23T06:15:00+00:00", "2026-12-23T08:15:00+00:00",
                    "2026-12-24T06:15:00+00:00"]
    for i, ts in enumerate(daily_stamps):
        con.execute("insert into executions (id, job_id, source, process_id, pid, status, claimed_at,"
                    " finished_at) values (?,?,?,?,?,?,?,?)",
                    (f"d{i}", "daily_job", "cron", "p", 1, "completed", ts, ts))
    con.execute("insert into executions (id, job_id, source, process_id, pid, status, claimed_at,"
                " finished_at) values (?,?,?,?,?,?,?,?)",
                ("h0", "overdue_job", "cron", "p", 1, "completed",
                 "2026-12-21T00:15:00+00:00", "2026-12-21T00:15:10+00:00"))
    con.commit()
    con.close()

    jobs = {"jobs": [
        {"id": "daily_job", "name": "Daily", "enabled": True, "paused_at": None,
         "schedule": {"kind": "cron", "expr": "15 6 * * *"},
         "next_run_at": "2026-12-25T06:15:00+00:00"},
        {"id": "overdue_job", "name": "Overdue", "enabled": True, "paused_at": None,
         "schedule": {"kind": "cron", "expr": "15 * * * *"},
         "next_run_at": "2026-12-21T01:15:00+00:00"},
        {"id": "paused_job", "name": "Paused", "enabled": False, "paused_at": "2026-12-20T00:00:00Z",
         "schedule": {"kind": "cron", "expr": "0 * * * *"},
         "next_run_at": "2026-12-20T01:00:00+00:00"},
    ]}
    jobs_json = tmp_path / "jobs.json"
    jobs_json.write_text(json.dumps(jobs), encoding="utf-8")

    monkeypatch.setattr(status_board, "EXECUTIONS_DB", exe_db)
    monkeypatch.setattr(status_board, "JOBS_JSON", jobs_json)
    monkeypatch.setattr(status_board, "STATE_DIR", tmp_path)
    cron = status_board.gather_cron(datetime(2026, 12, 25, 0, 6, tzinfo=timezone.utc))

    assert [m["job_id"] for m in cron["missed"]] == ["overdue_job"]
    assert cron["missed"][0]["due"].startswith("2026-12-21T01:15")
    ev = status_board.build(datetime(2026, 12, 25, 0, 6, tzinfo=timezone.utc),
                            {"calls_today": 0, "daily_limit": 1000}, cron,
                            {"counts": {"done": 1}, "blocked": 0, "ready": 0,
                             "delta": {"created": 0, "closed": 0, "promoted": 0, "scheduled": 0}},
                            {"repos": [], "behind": {}}, status_board._fresh_state())
    out = status_board.render(datetime(2026, 12, 25, 0, 6, tzinfo=timezone.utc),
                              ev["slot_colors"], ev["items"])
    assert "MISSED" in out and "overdue_job" in out and "due=2026-12-21T01:15:00Z" in out
    assert "daily_job" not in out


def test_repeat_render_dedups_and_recovers():
    quota, cron, board, git, prev = status_board._fixture("quota", NOW)
    ev1 = status_board.build(NOW, quota, cron, board, git, prev)
    assert "r#1" in status_board.render(NOW, ev1["slot_colors"], ev1["items"])
    # same failure next tick -> same r# id
    ev2 = status_board.build(NOW, quota, cron, board, git, ev1["state"])
    assert "r#1" in status_board.render(NOW, ev2["slot_colors"], ev2["items"])
    # cleared -> green RECOVER chip, slot back to blue
    clean, cron2, board2, git2, _ = status_board._fixture("quiet", NOW)
    ev3 = status_board.build(NOW, clean, cron2, board2, git2, ev2["state"])
    out3 = status_board.render(NOW, ev3["slot_colors"], ev3["items"])
    assert "RECOVER" in out3 and "🟩 GDrive" in out3
    assert ev3["slot_colors"]["GDrive"] == "green"
