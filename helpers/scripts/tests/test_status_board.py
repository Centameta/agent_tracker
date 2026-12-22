"""Unit tests for status_board — the 3 local fixtures (no disk state, no network)."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import status_board  # noqa: E402

NOW = datetime(2026, 12, 21, 20, 5, tzinfo=timezone.utc)


def _render(name: str, state=None) -> str:
    quota, cron, board, git, prev = status_board._fixture(name, NOW)
    ev = status_board.build(NOW, quota, cron, board, git, state if state is not None else prev)
    return status_board.render(NOW, ev["slot_colors"], ev["items"])


def test_fixture_quiet_is_layer0_only():
    out = _render("quiet")
    lines = out.strip().splitlines()
    assert lines == ["[🟦 CRON]  [🟦 GDrive]  [🟦 BOARD]  [🟦 GIT]  ·  2026-12-21 20:05 UTC"]


def test_fixture_quota_failure():
    out = _render("quota")
    lines = out.strip().splitlines()
    assert lines[0].startswith("[🟦 CRON]  [🟥 GDrive]  [🟦 BOARD]  [🟦 GIT]  ·  2026-12-21 20:05 UTC")
    assert lines[1].startswith("▸ 🟥 GDrive  QUOTA · 1000/1000 · reset 00:00Z")
    assert lines[1].endswith("r#1")


def test_fixture_mixed_ingest_triage():
    out = _render("mixed")
    assert "[🟥 GDrive]  [🟨 BOARD]  [🟨 GIT]" in out
    for needle in ("OAUTH", "CONNECTION_REQUIRED", "EDIT", "PROVIDER_ERROR",
                   "AGE · 17 idle · 48h+", "BLOCK · 2 blocked", "TREE · agent_tracker (3)",
                   "SYNC · centameta.com behind 2", "DELTA · +3 created · -5 closed · ready 20→17"):
        assert needle in out, needle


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
