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
