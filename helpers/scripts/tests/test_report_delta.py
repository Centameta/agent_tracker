"""Unit tests for report_delta (no live Drive calls)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import report_delta  # noqa: E402


def test_compute_delta_first_report():
    out = report_delta.compute_delta("daily-system", "2026-12-21", None, None, "# Report\n- a: 1\n")
    assert "Baseline: none" in out
    assert "No previous report" in out


def test_compute_delta_numeric_and_lines():
    prev = "# Report\n- quota_calls: 100\n- cron_failed: 2\nstable line\n"
    cur = "# Report\n- quota_calls: 150\n- cron_failed: 2\nnew line\n"
    out = report_delta.compute_delta("daily-system", "2026-12-21", "2026-12-20", prev, cur)
    assert "Baseline: 2026-12-20" in out
    assert "| quota_calls | 100 | 150 | +50 (+50.0%) |" in out
    assert "new line" in out
    assert "stable line" in out  # removed-lines section lists the replaced context line


def test_metrics_parse_table_rows():
    text = "| Metric | Value |\n|---|---|\n| drive_calls | 42 |\n| status | ok |\n"
    m = report_delta._metrics(text)
    assert "drive_calls" in m and m["drive_calls"][1] == 42.0
    assert "status" not in m


def test_publish_report_uses_previous_and_uploads(monkeypatch):
    uploaded = {}
    files = [{"id": "prev1", "name": "2026-12-20-report.md"}]

    monkeypatch.setattr(report_delta, "_routine_folder", lambda counter, routine, create=True: "folder1")
    monkeypatch.setattr(report_delta, "list_folder", lambda counter, folder_id: files)
    monkeypatch.setattr(report_delta, "download_text", lambda counter, file_id: "# Report\n- calls: 10\n")

    def fake_upload(counter, folder_id, name, content):
        uploaded[name] = content
        return f"id-{name}", "created"

    monkeypatch.setattr(report_delta, "upload_text", fake_upload)

    res = report_delta.publish_report("daily-system", "2026-12-21", "# Report\n- calls: 20\n")
    assert res["baseline"] == "2026-12-20"
    assert "2026-12-21-report.md" in uploaded
    assert "2026-12-21-delta.md" in uploaded
    assert "+10 (+100.0%)" in uploaded["2026-12-21-delta.md"]
    assert res["report_id"] == "id-2026-12-21-report.md"


def test_publish_report_dry_run_makes_no_writes(monkeypatch):
    monkeypatch.setattr(report_delta, "_routine_folder", lambda counter, routine, create=True: "folder1")
    monkeypatch.setattr(report_delta, "list_folder", lambda counter, folder_id: [])
    monkeypatch.setattr(report_delta, "upload_text", lambda *a, **k: pytest.fail("should not upload"))

    res = report_delta.publish_report("daily-system", "2026-12-21", "# R\n", dry_run=True)
    assert res["dry_run"] is True
    assert res["baseline"] is None
    assert res["report_bytes"] == 4


def test_fetch_latest_picks_newest_report(monkeypatch, tmp_path):
    files = [
        {"id": "old", "name": "2026-12-19-report.md"},
        {"id": "new", "name": "2026-12-20-report.md"},
        {"id": "d", "name": "2026-12-20-delta.md"},
    ]
    monkeypatch.setattr(report_delta, "_routine_folder", lambda counter, routine, create=False: "folder1")
    monkeypatch.setattr(report_delta, "list_folder", lambda counter, folder_id: files)
    monkeypatch.setattr(report_delta, "download_text", lambda counter, file_id: f"text-{file_id}")

    out = tmp_path / "latest.md"
    res = report_delta.fetch_latest("daily-system", out=str(out))
    assert res["date"] == "2026-12-20"
    assert res["file_id"] == "new"
    assert out.read_text() == "text-new"
