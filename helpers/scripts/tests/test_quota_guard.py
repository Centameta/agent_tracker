"""Offline tests for quota_guard.py + script wiring — zero live connector calls.

Uses a simulated clock and temp ledger/state paths (see conftest.py) plus
monkeypatched dispatch functions so no network call can ever happen.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import drive_common  # noqa: E402
import inbox_precheck  # noqa: E402
import publish_preflight as pp  # noqa: E402
import pull_drive  # noqa: E402
import quota_guard as qg  # noqa: E402
from drive_common import ApiCounter, ConnectorError, QuotaBlocked, gdrive  # noqa: E402

T0 = 1797724800.0  # 2026-12-20 00:00:00 UTC
STATE_DB = Path("/opt/data/state.db")
INBOX_STATE_BIN = Path("/opt/data/skills/productivity/drive-kanban-inbox/scripts/inbox_state.py")


def _prefill(count: int, *, now: float = T0 + 10, connector: str = "googledrive", op: str = "FIND_FILE"):
    for i in range(count):
        qg.record(connector=connector, op=op, status="OK", job_id="prefill", now=now + i)


def _event_lines() -> list[str]:
    path = qg.event_log_path()
    if not path.is_file():
        return []
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _ledger_rows() -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(qg.ledger_db_path()))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM calls ORDER BY id").fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------- thresholds


def test_warn_at_70_pct_triggers_once_per_utc_day(monkeypatch):
    monkeypatch.setenv("QUOTA_DAILY_LIMIT", "100")
    _prefill(69)
    assert not [ln for ln in _event_lines() if "QUOTA_WARN" in ln]
    res = qg.record(connector="googledrive", op="FIND_FILE", status="OK", job_id="j1", now=T0 + 1000)
    assert res.calls_today == 70
    assert res.warning is True
    # Same day: further records/checks never warn again.
    res2 = qg.record(connector="googledrive", op="FIND_FILE", status="OK", job_id="j1", now=T0 + 1001)
    assert res2.warning is False
    chk = qg.check("googledrive", "j1", "low", now=T0 + 1002)
    assert chk.allowed is True and chk.warning is False
    warn_lines = [ln for ln in _event_lines() if "QUOTA_WARN" in ln]
    assert len(warn_lines) == 1
    assert "calls_today=70" in warn_lines[0]
    st = qg.get_status("googledrive", now=T0 + 1003)
    assert st["warned_today"] is True
    assert st["warn_threshold"] == 70 and st["soft_stop_threshold"] == 85 and st["hard_stop_threshold"] == 100


def test_soft_stop_blocks_low_priority_and_allows_high(monkeypatch):
    monkeypatch.setenv("QUOTA_DAILY_LIMIT", "100")
    _prefill(85, now=T0 + 20)
    low = qg.check("googledrive", "173533a81db1", "low", now=T0 + 500)
    assert low.allowed is False
    assert low.decision == qg.SKIPPED_SOFT_STOP
    assert low.calls_today == 85
    high = qg.check("googledrive", "8d548e868aab", "high", now=T0 + 501)
    assert high.allowed is True and high.decision == "ALLOW"
    st = qg.get_status("googledrive", now=T0 + 502)
    assert st["calls_today"] == 85  # skipped rows are not billable
    assert st["skipped_today"].get(qg.SKIPPED_SOFT_STOP) == 1


def test_429_daily_limit_trips_circuit_immediately_and_dedupes_alert(monkeypatch):
    monkeypatch.setenv("QUOTA_DAILY_LIMIT", "100")
    _prefill(10)
    res = qg.record(
        connector="googledrive", op="FIND_FILE", status="429", error_code="DAILY_LIMIT_REACHED",
        job_id="8d548e868aab", now=T0 + 3600,
    )
    assert res.circuit_tripped is True
    assert res.alert is True
    assert res.open_until_utc == "2026-12-21T00:02:00Z"
    # Subsequent checks: blocked, zero change in count, no new alert.
    for i in range(5):
        chk = qg.check("googledrive", "173533a81db1", "high", now=T0 + 3700 + i)
        assert chk.allowed is False
        assert chk.decision == qg.SKIPPED_QUOTA_CIRCUIT_OPEN
        assert chk.alert is False
    # A second 429 on the same day does not alert again.
    res2 = qg.record(
        connector="googledrive", op="FIND_FILE", status="429", error_code="DAILY_LIMIT_REACHED",
        job_id="8d548e868aab", now=T0 + 3800,
    )
    assert res2.alert is False
    alerts = [ln for ln in _event_lines() if "QUOTA_ALERT" in ln]
    assert len(alerts) == 1
    st = qg.get_status("googledrive", now=T0 + 3900)
    assert st["circuit_open"] is True
    assert st["alert_sent_today"] is True
    assert st["calls_today"] == 12  # 10 OK + two 429 attempts; 5 skips ignored
    assert st["skipped_today"].get(qg.SKIPPED_QUOTA_CIRCUIT_OPEN) == 5


def test_circuit_auto_closes_after_0002_utc_next_day(monkeypatch):
    monkeypatch.setenv("QUOTA_DAILY_LIMIT", "100")
    qg.trip("test trip", job_id="j1", now=T0 + 3600)
    until = qg.get_status("googledrive", now=T0 + 3700)
    assert until["circuit_open"] is True
    assert until["circuit"]["open_until_utc"] == "2026-12-21T00:02:00Z"
    # 00:01:59 UTC next day: still open.
    before = qg.check("googledrive", "j1", "high", now=T0 + 86400 + 119)
    assert before.allowed is False and before.decision == qg.SKIPPED_QUOTA_CIRCUIT_OPEN
    # 00:02:00 UTC next day: auto-reset and calls allowed again.
    after = qg.check("googledrive", "j1", "high", now=T0 + 86400 + 120)
    assert after.allowed is True and after.decision == "ALLOW"
    st = qg.get_status("googledrive", now=T0 + 86400 + 121)
    assert st["circuit_open"] is False
    assert st["circuit"]["closed_reason"] == "auto_reset"
    assert st["calls_today"] == 0
    closed = [ln for ln in _event_lines() if "QUOTA_CIRCUIT_CLOSED" in ln]
    assert len(closed) == 1


def test_hard_stop_at_100_pct_trips_circuit(monkeypatch):
    monkeypatch.setenv("QUOTA_DAILY_LIMIT", "100")
    _prefill(99)
    chk = qg.check("googledrive", "j1", "high", now=T0 + 900)
    assert chk.allowed is True
    res = qg.record(connector="googledrive", op="FIND_FILE", status="OK", job_id="j1", now=T0 + 901)
    assert res.calls_today == 100
    assert res.circuit_tripped is True
    blocked = qg.check("googledrive", "j1", "high", now=T0 + 902)
    assert blocked.allowed is False and blocked.decision == qg.SKIPPED_QUOTA_CIRCUIT_OPEN


def test_config_file_and_env_override(tmp_path, monkeypatch):
    cfg_path = tmp_path / "quota_config.json"
    cfg_path.write_text(json.dumps({"daily_limit": 200, "warn_pct": 50, "soft_stop_pct": 60, "hard_stop_pct": 80}))
    st = qg.get_status("googledrive", now=T0 + 5)
    assert st["warn_threshold"] == 100
    assert st["soft_stop_threshold"] == 120
    assert st["hard_stop_threshold"] == 160
    monkeypatch.setenv("QUOTA_WARN_PCT", "10")
    st2 = qg.get_status("googledrive", now=T0 + 6)
    assert st2["warn_threshold"] == 20


def test_purge_old_deletes_only_expired_days(monkeypatch):
    qg.record(connector="googledrive", op="FIND_FILE", status="OK", job_id="old", now=T0 + 10)
    qg.record(connector="googledrive", op="FIND_FILE", status="OK", job_id="new", now=T0 + 2 * 86400 + 10)
    out = qg.purge_old(days=1, now=T0 + 3 * 86400 + 10)
    assert out["cutoff_day"] == "2026-12-22"
    assert out["deleted"] == 1
    rows = _ledger_rows()
    assert len(rows) == 1 and rows[0]["utc_day"] == "2026-12-22"


def test_record_source_key_is_idempotent():
    a = qg.record(connector="googledrive", op="FIND_FILE", status="OK", job_id="a", now=T0 + 1, source_key="k1")
    b = qg.record(connector="googledrive", op="FIND_FILE", status="OK", job_id="a", now=T0 + 2, source_key="k1")
    assert a.duplicate is False and b.duplicate is True
    assert b.calls_today == 1
    assert len(_ledger_rows()) == 1


# ---------------------------------------------------------------- CLI


def test_cli_status_trip_reset_and_summary(capsys):
    assert qg.main(["status"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["circuit_open"] is False
    assert data["calls_today"] == 0
    assert qg.main(["trip", "--reason", "cli test", "--job-id", "j9"]) == 0
    assert json.loads(capsys.readouterr().out)["open"] is True
    assert qg.main(["status"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["circuit_open"] is True
    assert qg.main(["status", "--text"]) == 0
    assert "circuit=OPEN" in capsys.readouterr().out
    assert qg.main(["reset"]) == 0
    assert json.loads(capsys.readouterr().out)["open"] is False
    assert qg.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["circuit_open"] is False
    assert qg.main(["summary"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert "by_status" in summary and "billable_calls" in summary


# ---------------------------------------------------------------- agent reconcile


@pytest.mark.skipif(not STATE_DB.is_file(), reason="state.db not present")
def test_reconcile_agent_calls_2026_12_20_is_idempotent():
    first = qg.reconcile_agent_calls("2026-12-20", db_path=str(STATE_DB))
    assert first["scanned_calls"] == 365
    assert first["by_connector"]["googledrive"] == 363  # ~363 expected
    assert first["inserted"] == 365
    assert first["quota_errors"] == 11
    assert first["errors"] == 13
    second = qg.reconcile_agent_calls("2026-12-20", db_path=str(STATE_DB))
    assert second["inserted"] == 0
    assert second["already_present"] == 365
    assert second["duplicate"] == 365
    assert second["ledger_agent_rows_for_day"] == 365
    rows = _ledger_rows()
    assert len(rows) == 365
    assert all(r["caller_type"] == "agent" and r["utc_day"] == "2026-12-20" for r in rows)
    assert sum(1 for r in rows if r["status"] == "429") == 11
    summary = qg.day_summary("2026-12-20")
    assert summary["billable_calls"] == 365
    assert summary["by_caller_type"] == {"agent": 365}
    assert summary["by_connector"]["googledrive"] == 363


@pytest.mark.skipif(not STATE_DB.is_file(), reason="state.db not present")
def test_reconcile_dry_run_inserts_nothing():
    out = qg.reconcile_agent_calls("2026-12-20", db_path=str(STATE_DB), dry_run=True)
    assert out["matched_filter"] == 365
    assert out["inserted"] == 0
    assert out["ledger_agent_rows_for_day"] == 0
    assert _ledger_rows() == []


# ---------------------------------------------------------------- gdrive wiring


def test_gdrive_zero_outbound_calls_when_circuit_open(monkeypatch):
    calls = []
    monkeypatch.setattr(drive_common, "dispatch_connector_call", lambda *a, **k: calls.append(a) or "{}")
    qg.trip("test", job_id="j1")
    counter = ApiCounter(job_id="j1", priority="high")
    with pytest.raises(QuotaBlocked) as exc:
        gdrive(counter, "FIND_FILE", {"folder_id": "x"})
    assert exc.value.decision == qg.SKIPPED_QUOTA_CIRCUIT_OPEN
    assert calls == []
    assert counter.total == 0


def test_gdrive_retries_503_once_and_records_retry_count(monkeypatch):
    monkeypatch.setenv("QUOTA_5XX_BACKOFF_BASE", "0")
    monkeypatch.setenv("QUOTA_5XX_BACKOFF_JITTER", "0")
    responses = [
        json.dumps({"error": {"code": "HTTP_503", "message": "service unavailable"}}),
        json.dumps({"response": {"successful": True, "data": {"ok": 1}}}),
    ]
    calls = []

    def fake_dispatch(name, args, call_id):
        calls.append(name)
        return responses.pop(0)

    monkeypatch.setattr(drive_common, "dispatch_connector_call", fake_dispatch)
    counter = ApiCounter(job_id="j1", priority="low")
    data = gdrive(counter, "FIND_FILE", {})
    assert data == {"ok": 1}
    assert len(calls) == 2
    assert counter.ops["FIND_FILE"] == 2 and counter.errors == 1
    rows = _ledger_rows()
    assert len(rows) == 2
    assert [(r["status"], r["retry_count"]) for r in rows] == [("ERR", 0), ("OK", 1)]
    assert rows[0]["error_code"] == "HTTP_503"
    assert rows[1]["op"] == "FIND_FILE" and rows[1]["caller_job_id"] == "j1"


def test_gdrive_daily_limit_trips_circuit_then_next_call_skips(monkeypatch):
    calls = []
    payload = json.dumps({"error": {"code": "DAILY_LIMIT_REACHED", "message": "Daily connector limit reached"}})

    def fake_dispatch(name, args, call_id):
        calls.append(name)
        return payload

    monkeypatch.setattr(drive_common, "dispatch_connector_call", fake_dispatch)
    counter = ApiCounter(job_id="8d548e868aab", priority="high")
    with pytest.raises(ConnectorError) as exc:
        gdrive(counter, "FIND_FILE", {})
    assert exc.value.code == "DAILY_LIMIT_REACHED"
    assert len(calls) == 1
    st = qg.get_status("googledrive")
    assert st["circuit_open"] is True
    with pytest.raises(QuotaBlocked) as blocked:
        gdrive(counter, "FIND_FILE", {})
    assert blocked.value.decision == qg.SKIPPED_QUOTA_CIRCUIT_OPEN
    assert len(calls) == 1  # no second outbound call
    rows = _ledger_rows()
    assert rows[0]["status"] == "429" and rows[0]["error_code"] == "DAILY_LIMIT_REACHED"
    assert rows[-1]["status"] == qg.SKIPPED_QUOTA_CIRCUIT_OPEN


# ---------------------------------------------------------------- script wiring


def test_pull_drive_soft_stop_skips_cleanly_with_zero_calls(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("QUOTA_DAILY_LIMIT", "100")
    _prefill(85, now=time.time())
    calls = []
    monkeypatch.setattr(drive_common, "dispatch_connector_call", lambda *a, **k: calls.append(a) or "{}")
    monkeypatch.setattr(pull_drive, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(pull_drive, "LOG_PATH", tmp_path / "pull.log")
    monkeypatch.setattr(pull_drive, "LOCK_PATH", tmp_path / "pull.lock")
    monkeypatch.setattr(pull_drive, "TARGET", tmp_path / "mirror")
    monkeypatch.setattr(sys, "argv", ["pull_drive.py"])
    rc = pull_drive.main()
    assert rc == 0
    assert calls == []
    out = capsys.readouterr().out
    assert "SKIPPED_SOFT_STOP" in out
    log = (tmp_path / "pull.log").read_text(encoding="utf-8")
    assert "status=SKIPPED_SOFT_STOP" in log
    assert "api_list_calls=0" in log


def test_inbox_precheck_gate_skips_cleanly_when_circuit_open(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(drive_common, "dispatch_connector_call", lambda *a, **k: calls.append(a) or "{}")
    qg.trip("quota exhausted", job_id="8d548e868aab")
    monkeypatch.setattr(inbox_precheck, "STATE_PATH", tmp_path / "drive-inbox-state.json")
    monkeypatch.setattr(inbox_precheck, "LOCK_PATH", tmp_path / "inbox-precheck.lock")
    monkeypatch.setattr(inbox_precheck, "LOG_PATH", tmp_path / "inbox_precheck.log")
    rc = inbox_precheck.main([])
    assert rc == 0
    assert calls == []
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert last == {"wakeAgent": False, "quota": qg.SKIPPED_QUOTA_CIRCUIT_OPEN}
    log = (tmp_path / "inbox_precheck.log").read_text(encoding="utf-8")
    assert "status=SKIPPED_QUOTA_CIRCUIT_OPEN" in log and "api_list_calls=0" in log


def test_publish_preflight_high_priority_still_allowed_at_soft_stop(monkeypatch):
    monkeypatch.setenv("QUOTA_DAILY_LIMIT", "100")
    _prefill(85, now=time.time())
    calls = []
    payload = json.dumps({"response": {"successful": True, "data": {"files": []}}})
    monkeypatch.setattr(pp, "dispatch_connector_call", lambda name, args, cid: calls.append((name, args)) or payload)
    counter = ApiCounter(job_id="327779e2fa11", priority="high")
    monkeypatch.setattr(pp, "counter", counter)
    data = pp.call_tool("connectors__googledrive__FIND_FILE", {"folder_id": "x"})
    assert data == {"files": []}
    assert len(calls) == 1
    row = _ledger_rows()[-1]
    assert row["caller_job_id"] == "327779e2fa11"
    assert row["op"] == "FIND_FILE" and row["status"] == "OK"


def test_publish_preflight_zero_calls_when_circuit_open(monkeypatch):
    calls = []
    monkeypatch.setattr(pp, "dispatch_connector_call", lambda *a, **k: calls.append(a) or "{}")
    monkeypatch.setattr(pp, "counter", ApiCounter(job_id="327779e2fa11", priority="high"))
    qg.trip("quota exhausted", job_id="8d548e868aab")
    with pytest.raises(QuotaBlocked):
        pp.call_tool("connectors__googledrive__FIND_FILE", {"folder_id": "x"})
    assert calls == []


# ---------------------------------------------------------------- inbox_state persistence


@pytest.mark.skipif(not INBOX_STATE_BIN.is_file(), reason="skill inbox_state.py not installed")
def test_inbox_state_run_counters_survive_skipped_ticks(tmp_path):
    state_file = tmp_path / "drive-inbox-state.json"
    state_file.write_text(json.dumps({"failures": {}}), encoding="utf-8")
    env = dict(os.environ, DRIVE_INBOX_STATE=str(state_file))

    def run(*args: str) -> str:
        proc = subprocess.run(
            [sys.executable, str(INBOX_STATE_BIN), *args],
            capture_output=True, text=True, timeout=30, env=env,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    assert run("run-fail", "--code", "DAILY_LIMIT_REACHED", "DAILY_LIMIT_REACHED: Daily connector limit reached") == "1"
    first = json.loads(run("run-status"))
    assert first["consecutive_errors"] == 1
    assert first["last_error_code"] == "DAILY_LIMIT_REACHED"
    assert first["last_failure_utc"] is not None
    failure_ts = first["last_failure_utc"]

    # Quota-skipped ticks must not clear the error counters.
    assert run("run-quota-skip", "SKIPPED_QUOTA_CIRCUIT_OPEN") == "1"
    assert run("run-quota-skip", "SKIPPED_QUOTA_CIRCUIT_OPEN") == "2"
    second = json.loads(run("run-status"))
    assert second["consecutive_errors"] == 1
    assert second["quota_skipped"] == 2
    assert second["last_failure_utc"] == failure_ts
    assert second["last_error_code"] == "DAILY_LIMIT_REACHED"

    # A genuine success clears consecutive_errors but keeps quota_skipped history.
    run("run-success")
    third = json.loads(run("run-status"))
    assert third["consecutive_errors"] == 0
    assert third["last_success_utc"] is not None
    assert third["quota_skipped"] == 2

    # Per-file failure counters still work alongside the run block.
    assert run("fail", "file-1", "boom") == "1"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["failures"]["file-1"]["count"] == 1
    assert state["run"]["consecutive_errors"] == 0
