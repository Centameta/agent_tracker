"""Offline tests for rotate_logs.py (size-based log rotation)."""
from __future__ import annotations

import gzip

import pytest

import rotate_logs


def _write(path, size, byte=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(byte * size)
    return path


def test_under_threshold_does_not_rotate(tmp_path):
    log = _write(tmp_path / "a.log", 100)
    res = rotate_logs.rotate_if_needed(log, max_bytes=1000, backups=3)
    assert res["rotated"] is False
    assert res["size_bytes"] == 100
    assert log.exists() and log.stat().st_size == 100
    assert not (tmp_path / "a.log.1.gz").exists()


def test_rotation_creates_gzip_backup_and_empties_current(tmp_path):
    log = _write(tmp_path / "a.log", 2048, b"A")
    res = rotate_logs.rotate_if_needed(log, max_bytes=1024, backups=3)
    assert res["rotated"] is True
    backup = tmp_path / "a.log.1.gz"
    assert backup.exists()
    assert not log.exists()
    with gzip.open(backup, "rb") as fh:
        assert fh.read() == b"A" * 2048


def test_backups_shift_and_oldest_is_dropped(tmp_path):
    log = tmp_path / "a.log"
    for i in range(1, 4):
        with gzip.open(tmp_path / f"a.log.{i}.gz", "wb") as fh:
            fh.write(bytes([ord("0") + i]) * 10)
    _write(log, 2000, b"Z")
    rotate_logs.rotate_if_needed(log, max_bytes=1000, backups=3)
    # .3 was dropped, .1/.2 shifted up, new content landed in .1
    assert not (tmp_path / "a.log.4.gz").exists()
    with gzip.open(tmp_path / "a.log.3.gz", "rb") as fh:
        assert fh.read() == b"2222222222"
    with gzip.open(tmp_path / "a.log.2.gz", "rb") as fh:
        assert fh.read() == b"1111111111"
    with gzip.open(tmp_path / "a.log.1.gz", "rb") as fh:
        assert fh.read() == b"Z" * 2000
    assert not log.exists()


def test_no_gzip_keeps_plain_backups(tmp_path):
    log = _write(tmp_path / "a.log", 500, b"B")
    rotate_logs.rotate_if_needed(log, max_bytes=100, backups=2, gzip_backups=False)
    assert (tmp_path / "a.log.1").read_bytes() == b"B" * 500
    assert not (tmp_path / "a.log.1.gz").exists()


def test_dry_run_changes_nothing(tmp_path):
    log = _write(tmp_path / "a.log", 2000)
    res = rotate_logs.rotate_if_needed(log, max_bytes=1000, backups=3, dry_run=True)
    assert res["rotated"] is True and res["would_rotate"] is True
    assert log.exists() and log.stat().st_size == 2000
    assert not (tmp_path / "a.log.1.gz").exists()


def test_missing_file_is_not_an_error(tmp_path):
    res = rotate_logs.rotate_if_needed(tmp_path / "nope.log")
    assert res["rotated"] is False and res.get("missing") is True


def test_maybe_rotate_is_size_triggered_and_appends_safely(tmp_path, monkeypatch):
    monkeypatch.setenv("ROTATE_LOGS_LOCK", str(tmp_path / "rotate.lock"))
    log = _write(tmp_path / "a.log", 50)
    assert rotate_logs.maybe_rotate(log, max_bytes=1000) is False
    assert rotate_logs.maybe_rotate(log, max_bytes=40) is True
    assert (tmp_path / "a.log.1.gz").exists()
    # a writer can append again immediately after rotation
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("next line\n")
    assert log.read_text() == "next line\n"


def test_rotate_all_dry_run_reports_and_cli_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ROTATE_LOGS_LOCK", str(tmp_path / "rotate.lock"))
    monkeypatch.setenv("HERMES_ONE_LOGS_DIR", str(tmp_path / "logs"))
    _write(tmp_path / "logs" / "pull_drive.log", 3000)
    _write(tmp_path / "logs" / "preflight_publish.log", 10)
    results = rotate_logs.rotate_all(max_bytes=1000, backups=2, dry_run=True)
    assert len(results) == len(rotate_logs.DEFAULT_LOG_NAMES)
    by_name = {r["path"].rsplit("/", 1)[-1]: r for r in results}
    assert by_name["pull_drive.log"]["rotated"] is True
    assert by_name["preflight_publish.log"]["rotated"] is False
    assert by_name["drive_inbox.log"].get("missing") is True
    rc = rotate_logs.main(["--dry-run", "--json", "--max-bytes", "1000"])
    assert rc == 0
    out = capsys.readouterr().out
    assert '"dry_run": true' in out and "pull_drive.log" in out


def test_rotate_all_real_run_is_lock_protected(tmp_path, monkeypatch):
    lock_file = tmp_path / "rotate.lock"
    monkeypatch.setenv("ROTATE_LOGS_LOCK", str(lock_file))
    log = _write(tmp_path / "logs" / "pull_drive.log", 3000)
    import fcntl

    with open(lock_file, "a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        results = rotate_logs.rotate_all([log], max_bytes=1000, backups=2)
        assert results[0].get("skipped") == "lock_held"
        assert log.stat().st_size == 3000
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    results = rotate_logs.rotate_all([log], max_bytes=1000, backups=2)
    assert results[0]["rotated"] is True
    assert (tmp_path / "logs" / "pull_drive.log.1.gz").exists()
