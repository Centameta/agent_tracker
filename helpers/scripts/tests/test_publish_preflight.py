"""Offline tests for publish_preflight.py — zero live Drive calls, no real probes."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

import publish_preflight as pp  # noqa: E402
from drive_common import ApiCounter, RunLock  # noqa: E402

SAMPLE_OUT = (
    "- timestamp_utc: 2026-12-21T01:00:00Z\n"
    "- date_utc: 2026-12-21\n"
    "### CoralBricks (primary)\n"
    "- chat (deepseek-v4.1-flash-value): HTTP 200 | 100 ms | ok | ok\n"
    "### OpenCode Zen (fallback)\n"
    "- chat (deepseek-v4.1-flash-free): HTTP 200 | 120 ms | ok | ok\n"
    "## Fallback chain\n  1. a\n  2. b\n"
    "## Gateway status\nrunning pid=7\n"
    "- branch: main\n- head_short: abc1234\n- worktree: clean (0 changed)\n"
)


class FakeProc:
    returncode = 0
    stdout = SAMPLE_OUT
    stderr = ""


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    calls = []
    state = {"calls": calls}

    def fake_call_tool(name, arguments):
        calls.append((name, arguments))
        state["counter"].note(name.split("__")[-1], ok=True)
        if name.endswith("FIND_FILE"):
            if arguments.get("q", "").startswith("name = 'preflight-check.md'"):
                return {"files": [{"id": "file1"}]}
            if arguments.get("q", "").startswith("name = '2026-12-21'"):
                return {"files": [{"id": "folder1"}]}
            return {"files": []}
        if name.endswith("EDIT_FILE"):
            return {"id": arguments.get("file_id")}
        if name.endswith("CREATE_FILE_FROM_TEXT"):
            return {"id": "file-new"}
        if name.endswith("CREATE_FOLDER"):
            return {"id": "folder-new"}
        return {}

    counter = ApiCounter()
    state["counter"] = counter
    monkeypatch.setattr(pp, "counter", counter)
    monkeypatch.setattr(pp, "call_tool", fake_call_tool)
    monkeypatch.setattr(pp, "LOG_FILE", tmp_path / "preflight_publish.log")
    monkeypatch.setattr(pp, "PREFLIGHT_LOCK", tmp_path / "preflight.lock")
    monkeypatch.setattr(pp.subprocess, "run", lambda *a, **k: FakeProc())
    # report_delta.publish_report talks to Drive; keep tests offline and deterministic.
    monkeypatch.setattr(pp.report_delta, "publish_report",
                        lambda *a, **k: {"baseline": "2026-12-20"})
    return state, tmp_path


def test_lock_contention_exits_without_calls(isolated, capsys):
    state, tmp_path = isolated
    lock = RunLock(tmp_path / "preflight.lock", stale_min=25)
    assert lock.acquire() is True
    try:
        rc = pp.main(["--script", "/bin/true"])
    finally:
        lock.release()
    assert rc == 0
    assert state["calls"] == []
    log_text = (tmp_path / "preflight_publish.log").read_text()
    assert "status=locked" in log_text


def test_single_write_single_readback_and_api_counts(isolated, capsys):
    state, tmp_path = isolated
    rc = pp.main(["--script", "/bin/true"])
    assert rc == 0
    ops = [name for name, _ in state["calls"]]
    assert ops == [
        "connectors__googledrive__FIND_FILE",   # date folder lookup
        "connectors__googledrive__FIND_FILE",   # existing report lookup
        "connectors__googledrive__EDIT_FILE",   # one write
        "connectors__googledrive__FIND_FILE",   # one readback
    ]
    log_text = (tmp_path / "preflight_publish.log").read_text()
    assert "status=ok" in log_text
    assert '"FIND_FILE":3' in log_text and '"EDIT_FILE":1' in log_text
    assert "api_total=4" in log_text


def test_create_path_single_write_single_readback(isolated, monkeypatch, capsys):
    state, tmp_path = isolated

    def fake_call_tool(name, arguments):
        state["calls"].append((name, arguments))
        state["counter"].note(name.split("__")[-1], ok=True)
        if name.endswith("FIND_FILE"):
            if arguments.get("q", "").startswith("name = 'preflight-check.md'"):
                # before create: no file; readback: file exists
                if any(c[0].endswith("CREATE_FILE_FROM_TEXT") for c in state["calls"]):
                    return {"files": [{"id": "file-new"}]}
                return {"files": []}
            return {"files": []}
        if name.endswith("CREATE_FOLDER"):
            return {"id": "folder-new"}
        if name.endswith("CREATE_FILE_FROM_TEXT"):
            return {"id": "file-new"}
        return {}

    monkeypatch.setattr(pp, "call_tool", fake_call_tool)
    rc = pp.main(["--script", "/bin/true"])
    assert rc == 0
    creates = [c for c in state["calls"] if c[0].endswith("CREATE_FILE_FROM_TEXT")]
    assert len(creates) == 1
    log_text = (tmp_path / "preflight_publish.log").read_text()
    assert "action=created" in log_text


def test_delta_publish_retries_once_then_exits_nonzero(isolated, monkeypatch):
    state, tmp_path = isolated
    monkeypatch.setattr(pp, "DELTA_RETRY_DELAY_S", 0)
    attempts = []

    def failing(*a, **k):
        attempts.append(1)
        raise RuntimeError("connector service busy")

    monkeypatch.setattr(pp.report_delta, "publish_report", failing)
    rc = pp.main(["--script", "/bin/true"])
    assert rc == 2
    assert len(attempts) == 2
    # The main kanban-reports preflight-check.md is uploaded once, never re-published.
    creates = [c for c in state["calls"] if c[0].endswith(("CREATE_FILE_FROM_TEXT", "EDIT_FILE"))]
    assert len(creates) == 1
    log_text = (tmp_path / "preflight_publish.log").read_text()
    assert "status=delta_publish_failed" in log_text
    assert "attempts=2" in log_text


def test_delta_publish_retry_succeeds(isolated, monkeypatch):
    state, tmp_path = isolated
    monkeypatch.setattr(pp, "DELTA_RETRY_DELAY_S", 0)
    attempts = []

    def flaky(*a, **k):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("connector service busy")
        return {"baseline": "2026-12-20"}

    monkeypatch.setattr(pp.report_delta, "publish_report", flaky)
    rc = pp.main(["--script", "/bin/true"])
    assert rc == 0
    assert len(attempts) == 2
    log_text = (tmp_path / "preflight_publish.log").read_text()
    assert "status=ok" in log_text
