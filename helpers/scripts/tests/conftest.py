"""Shared test isolation: point quota_guard at a temp ledger/state per test.

Every test that imports drive_common/quota_guard must never touch the
production ledger under /opt/data/state/ or make a live connector call.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_QUOTA_ENV = (
    "QUOTA_DAILY_LIMIT",
    "QUOTA_WARN_PCT",
    "QUOTA_SOFT_STOP_PCT",
    "QUOTA_HARD_STOP_PCT",
    "QUOTA_JITTER_SECONDS",
    "QUOTA_RETENTION_DAYS",
    "QUOTA_MAX_5XX_RETRIES",
)


@pytest.fixture(autouse=True)
def _isolate_quota_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("QUOTA_LEDGER_DB", str(tmp_path / "connector_ledger.db"))
    monkeypatch.setenv("QUOTA_STATE_PATH", str(tmp_path / "quota_circuit.json"))
    monkeypatch.setenv("QUOTA_CONFIG_PATH", str(tmp_path / "quota_config.json"))
    monkeypatch.setenv("QUOTA_LOCK_PATH", str(tmp_path / "quota_guard.lock"))
    monkeypatch.setenv("QUOTA_EVENT_LOG", str(tmp_path / "quota_guard.log"))
    monkeypatch.setenv("ROTATE_LOGS_LOCK", str(tmp_path / "rotate-logs.lock"))
    monkeypatch.setenv("HERMES_ONE_LOGS_DIR", str(tmp_path / "logs"))
    for name in _QUOTA_ENV:
        monkeypatch.delenv(name, raising=False)
