from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hermes_health_scan as scan  # noqa: E402


def test_mcp_inventory_omits_connection_details(monkeypatch):
    rows = [
        {"name": "local-tools", "transport": "stdio", "enabled": True,
         "target": "private example command", "env": {"TOKEN": "example-value"}},
        {"name": "remote-tools", "transport": "http", "enabled": False,
         "target": "https://example.invalid/internal?token=example-value"},
    ]
    monkeypatch.setattr(scan, "command", lambda *args: (json.dumps(rows), "", 0))

    assert scan.collect_mcp() == [
        {"name": "local-tools", "transport": "stdio", "enabled": True, "reachability": "not tested"},
        {"name": "remote-tools", "transport": "http", "enabled": False, "reachability": "not tested"},
    ]


def test_plugin_inventory_preserves_disabled_status_and_omits_description(monkeypatch):
    rows = [
        {"name": "example", "status": "not enabled", "source": "bundled", "version": "1.0.0",
         "description": "private example"},
        {"name": "removed", "removed": True},
    ]
    monkeypatch.setattr(scan, "command", lambda *args: (json.dumps(rows), "", 0))

    assert scan.collect_plugins() == [
        {"name": "example", "status": "not enabled", "source": "bundled", "version": "1.0.0"},
    ]


def test_connectors_distinguish_cached_catalog_and_real_recent_outcomes(tmp_path, monkeypatch):
    monkeypatch.setattr(scan, "HOME", tmp_path)
    cache = tmp_path / "cache/connectors/profile/account/drive.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"connector": "googledrive", "tools": ["find", "edit"]}))
    ledger = tmp_path / "state/connector_ledger.db"
    ledger.parent.mkdir()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("CREATE TABLE calls (connector TEXT, status TEXT, error_code TEXT, ts_utc TEXT, dry_run INTEGER)")
        db.executemany("INSERT INTO calls VALUES ('googledrive', ?, ?, ?, ?)", [
            ("OK", None, now, 0), ("ERR", "PROVIDER_ERROR", now, 0),
            ("OK", None, now, 1), ("ERR", "OLD_ERROR", "2000-01-01T00:00:00Z", 0),
        ])

    assert scan.collect_connectors() == {
        "catalog_cache": [{"name": "googledrive", "cached_tools": 2}],
        "observed_last_24h": [{
            "name": "googledrive", "calls": 2, "ok": 1, "last_call_utc": now,
            "non_ok": {"PROVIDER_ERROR": 1},
        }],
        "live_auth": "not tested",
    }


def test_script_syntax_check_does_not_run_top_level_code(tmp_path):
    marker = tmp_path / "side-effect"
    script = tmp_path / "valid.py"
    script.write_text(f"open({str(marker)!r}, 'w').close()\n")
    invalid = tmp_path / "broken.py"
    invalid.write_text("if True\n")

    assert scan.check_script(script)["syntax"] == "ok"
    assert not marker.exists()
    assert scan.check_script(invalid)["syntax"] == "invalid"
