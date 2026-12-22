"""Offline tests for lessons_push.py (local lessons log -> Drive reference backup)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lessons_push  # noqa: E402
from drive_common import ConnectorError, QuotaBlocked, RunLock  # noqa: E402

GOOD = {
    "date": "2026-12-22",
    "task_id": "t_test",
    "category": "workflow",
    "lesson": "Local lessons log is the source of truth; Drive is a backup.",
    "rule": "Push only after validating and only when the hash changed.",
    "evidence": "pytest helpers/scripts/tests/test_lessons_push.py",
    "status": "new",
    "source": "agent",
}

GOOD_DECISION = {
    "date": "2026-12-22",
    "task_id": "t_test",
    "decision": "Keep the decisions log local with a hash-gated Drive backup.",
    "why": "Local appends stay instant and one writer avoids sync conflicts.",
    "alternatives": "Store the log only in Drive.",
    "status": "active",
    "source": "agent",
}

GOOD_HEALTH = {
    "week": "2026-W52",
    "from": "2026-12-21",
    "to": "2026-12-22",
    "tasks_done": 3,
    "first_pass": None,
    "reworked": None,
    "blocked": 0,
    "blocked_by_429": 0,
    "verified_with_tests": 3,
    "notes": "Computed from task reports; first_pass and reworked are null because reports do not record them.",
    "source": "agent",
}


def _line(**overrides):
    record = dict(GOOD)
    record.update(overrides)
    return json.dumps(record, separators=(",", ":"))


def _decision_line(**overrides):
    record = dict(GOOD_DECISION)
    record.update(overrides)
    return json.dumps(record, separators=(",", ":"))


def _health_line(**overrides):
    record = dict(GOOD_HEALTH)
    record.update(overrides)
    return json.dumps(record, separators=(",", ":"))


class FakeDrive:
    """In-memory Drive reference folder; records every call."""

    def __init__(self, files=None):
        self.files = dict(files or {})
        self.calls = []

    def __call__(self, counter, op, args):
        self.calls.append((op, dict(args)))
        counter.note(op, ok=True)
        if op == "FIND_FILE":
            if "name = '" in args["q"]:
                name = args["q"].split("'")[1]
                found = self.files.get(name)
                return {"files": [dict(found)] if found else []}
            return {"files": [dict(entry) for entry in self.files.values()]}
        if op == "CREATE_FILE_FROM_TEXT":
            name = args["file_name"]
            fid = "id-" + name
            self.files[name] = {
                "id": fid,
                "name": name,
                "md5Checksum": lessons_push.md5_text(args["text_content"]),
            }
            return {"id": fid}
        if op == "EDIT_FILE":
            for entry in self.files.values():
                if entry["id"] == args["file_id"]:
                    entry["md5Checksum"] = lessons_push.md5_text(args["content"])
                    return {"id": entry["id"]}
            raise AssertionError(f"EDIT_FILE for unknown id {args['file_id']}")
        raise AssertionError(f"unexpected Drive op {op}")

    def ops(self):
        return [op for op, _ in self.calls]


@pytest.fixture
def drive(monkeypatch):
    fake = FakeDrive()
    monkeypatch.setattr(lessons_push, "gdrive", fake)
    return fake


@pytest.fixture(autouse=True)
def _no_find_retry_delay(monkeypatch):
    monkeypatch.setattr(lessons_push, "FIND_RETRIES", 1)
    monkeypatch.setattr(lessons_push, "FIND_RETRY_DELAY", 0.0)


def _paths(tmp_path):
    log = tmp_path / "lessons.jsonl"
    readme = tmp_path / "lessons-README.md"
    decisions = tmp_path / "decisions.jsonl"
    health = tmp_path / "health.jsonl"
    decisions_readme = tmp_path / "decisions-and-health-README.md"
    if not log.exists():
        log.write_text(_line() + "\n", encoding="utf-8")
    if not readme.exists():
        readme.write_text("# Lessons README\n", encoding="utf-8")
    if not decisions.exists():
        decisions.write_text(_decision_line() + "\n", encoding="utf-8")
    if not health.exists():
        health.write_text(_health_line() + "\n", encoding="utf-8")
    if not decisions_readme.exists():
        decisions_readme.write_text("# Decisions and health README\n", encoding="utf-8")
    return log, readme, decisions, health, decisions_readme


def _run(
    tmp_path,
    *extra,
    log_text=None,
    readme_text=None,
    decisions_text=None,
    health_text=None,
    missing=(),
):
    log, readme, decisions, health, decisions_readme = _paths(tmp_path)
    for path in missing:
        if path.exists():
            path.unlink()
    if log_text is not None:
        log.write_text(log_text, encoding="utf-8")
    if readme_text is not None:
        readme.write_text(readme_text, encoding="utf-8")
    if decisions_text is not None:
        decisions.write_text(decisions_text, encoding="utf-8")
    if health_text is not None:
        health.write_text(health_text, encoding="utf-8")
    argv = [
        "--path", str(log),
        "--readme-path", str(readme),
        "--decisions-path", str(decisions),
        "--health-path", str(health),
        "--decisions-readme-path", str(decisions_readme),
        "--folder-id", "folder1",
        "--state", str(tmp_path / "state.json"),
        "--backup-dir", str(tmp_path / "backups"),
        "--log", str(tmp_path / "push.log"),
        "--lock", str(tmp_path / "push.lock"),
        *extra,
    ]
    return lessons_push.main(argv), log, readme


def test_pushes_missing_files_creates_backups_and_state(drive, tmp_path, capsys):
    rc, log, readme = _run(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "lessons-push: pushed" in out
    assert "lessons.jsonl (created," in out
    assert "lessons-README.md (created," in out
    assert "decisions.jsonl (created," in out
    assert "health.jsonl (created," in out
    assert "decisions-and-health-README.md (created," in out
    assert drive.files["lessons.jsonl"]["md5Checksum"] == lessons_push.md5_text(log.read_text(encoding="utf-8"))
    assert drive.files["lessons-README.md"]["md5Checksum"] == lessons_push.md5_text(readme.read_text(encoding="utf-8"))
    assert drive.files["decisions.jsonl"]["md5Checksum"] == lessons_push.md5_text(
        (tmp_path / "decisions.jsonl").read_text(encoding="utf-8")
    )
    assert drive.files["health.jsonl"]["md5Checksum"] == lessons_push.md5_text(
        (tmp_path / "health.jsonl").read_text(encoding="utf-8")
    )
    assert drive.files["decisions-and-health-README.md"]["md5Checksum"] == lessons_push.md5_text(
        (tmp_path / "decisions-and-health-README.md").read_text(encoding="utf-8")
    )
    backups = sorted((tmp_path / "backups").iterdir())
    assert len(backups) == 5
    assert any(p.name.startswith("lessons-") and p.suffix == ".jsonl" for p in backups)
    assert any(p.name.startswith("lessons-README-") and p.suffix == ".md" for p in backups)
    assert any(p.name.startswith("decisions-") and p.suffix == ".jsonl" for p in backups)
    assert any(p.name.startswith("health-") and p.suffix == ".jsonl" for p in backups)
    assert any(p.name.startswith("decisions-and-health-README-") and p.suffix == ".md" for p in backups)
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["last_action"] == "pushed"
    for key in ("log", "readme", "decisions_log", "health_log", "decisions_readme"):
        assert state["assets"][key]["status"] == "pushed"
    log_line = (tmp_path / "push.log").read_text(encoding="utf-8")
    assert "action=pushed" in log_line
    assert "dry_run=false" in log_line
    assert "decisions_log_status=pushed" in log_line
    assert "health_log_status=pushed" in log_line


def test_second_run_skips_when_unchanged(drive, tmp_path, capsys):
    rc, _, _ = _run(tmp_path)
    assert rc == 0
    capsys.readouterr()
    backups_before = sorted(p.name for p in (tmp_path / "backups").iterdir())
    drive.calls.clear()
    rc, _, _ = _run(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "skipped (no change)" in out
    assert drive.ops() == ["FIND_FILE"]
    assert sorted(p.name for p in (tmp_path / "backups").iterdir()) == backups_before


def test_drive_difference_notes_local_wins_and_overwrites_drive(drive, tmp_path, capsys):
    log, readme, decisions, health, decisions_readme = _paths(tmp_path)
    local_log = log.read_text(encoding="utf-8")
    drive.files = {
        "lessons.jsonl": {"id": "drive-log", "name": "lessons.jsonl", "md5Checksum": lessons_push.md5_text("stale drive copy\n")},
        "lessons-README.md": {
            "id": "drive-readme",
            "name": "lessons-README.md",
            "md5Checksum": lessons_push.md5_text(readme.read_text(encoding="utf-8")),
        },
    }
    rc, _, _ = _run(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "NOTE: Drive copy of lessons.jsonl differs from local" in out
    assert "local wins, pushing local over Drive" in out
    assert drive.files["lessons.jsonl"]["md5Checksum"] == lessons_push.md5_text(local_log)
    assert "EDIT_FILE" in drive.ops()
    assert log.read_text(encoding="utf-8") == local_log
    assert drive.files["lessons-README.md"]["md5Checksum"] == lessons_push.md5_text(readme.read_text(encoding="utf-8"))
    assert "EDIT_FILE" not in [op for op, args in drive.calls if args.get("file_id") == "drive-readme"]


def test_refuses_invalid_line_before_any_drive_call(drive, tmp_path, capsys):
    bad = _line() + "\n{broken json\n"
    rc, _, _ = _run(tmp_path, log_text=bad)
    assert rc == 1
    err = capsys.readouterr().err
    assert "lessons-push: refused" in err
    assert "invalid JSON" in err
    assert drive.calls == []
    assert not (tmp_path / "backups").exists()
    assert not (tmp_path / "state.json").exists()


def test_refuses_unknown_category_without_pushing(drive, tmp_path, capsys):
    bad = _line(category="misc") + "\n"
    rc, _, _ = _run(tmp_path, log_text=bad)
    assert rc == 1
    assert "field 'category' must be one of" in capsys.readouterr().err
    assert drive.calls == []


def test_dry_run_reports_would_push_without_writing(drive, tmp_path, capsys):
    rc, _, _ = _run(tmp_path, "--dry-run")
    assert rc == 0
    out = capsys.readouterr().out
    assert "would push" in out
    assert "[dry-run: nothing written]" in out
    assert "CREATE_FILE_FROM_TEXT" not in drive.ops()
    assert "EDIT_FILE" not in drive.ops()
    assert drive.files == {}
    assert not (tmp_path / "backups").exists()
    assert not (tmp_path / "state.json").exists()


def test_dry_run_skips_when_unchanged(drive, tmp_path, capsys):
    log, readme, decisions, health, decisions_readme = _paths(tmp_path)
    drive.files = {
        "lessons.jsonl": {"id": "d1", "name": "lessons.jsonl", "md5Checksum": lessons_push.md5_text(log.read_text(encoding="utf-8"))},
        "lessons-README.md": {"id": "d2", "name": "lessons-README.md", "md5Checksum": lessons_push.md5_text(readme.read_text(encoding="utf-8"))},
        "decisions.jsonl": {"id": "d3", "name": "decisions.jsonl", "md5Checksum": lessons_push.md5_text(decisions.read_text(encoding="utf-8"))},
        "health.jsonl": {"id": "d4", "name": "health.jsonl", "md5Checksum": lessons_push.md5_text(health.read_text(encoding="utf-8"))},
        "decisions-and-health-README.md": {
            "id": "d5",
            "name": "decisions-and-health-README.md",
            "md5Checksum": lessons_push.md5_text(decisions_readme.read_text(encoding="utf-8")),
        },
    }
    rc, _, _ = _run(tmp_path, "--dry-run")
    assert rc == 0
    assert "skipped (no change)" in capsys.readouterr().out
    assert drive.ops() == ["FIND_FILE"]


def test_json_output_is_machine_readable(drive, tmp_path, capsys):
    rc, _, _ = _run(tmp_path, "--dry-run", "--json")
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "pushed"
    assert payload["dry_run"] is True
    assert payload["assets"]["log"]["status"] == "would_push"
    assert "text" not in payload["assets"]["log"]


def test_backups_keep_last_n_and_dedupe(tmp_path):
    path = tmp_path / "lessons.jsonl"
    backup_dir = tmp_path / "backups"
    created = []
    for i in range(5):
        path.write_text(_line(evidence=f"run {i}") + "\n", encoding="utf-8")
        backup, new = lessons_push.backup_if_changed(
            path, backup_dir, "lessons.jsonl", keep=3, now=lessons_push.utc_now()
        )
        assert new is True
        created.append(backup)
    remaining = lessons_push.list_backups(backup_dir, "lessons.jsonl")
    assert len(remaining) == 3
    assert remaining[-1].read_text(encoding="utf-8") == path.read_text(encoding="utf-8")
    assert all(name.name not in {p.name for p in remaining} for name in created[:2])

    same, new = lessons_push.backup_if_changed(
        path, backup_dir, "lessons.jsonl", keep=3, now=lessons_push.utc_now()
    )
    assert new is False
    assert same == remaining[-1]
    assert len(lessons_push.list_backups(backup_dir, "lessons.jsonl")) == 3


def test_backup_names_are_timestamped_utc(tmp_path):
    path = tmp_path / "lessons.jsonl"
    path.write_text(_line() + "\n", encoding="utf-8")
    backup, new = lessons_push.backup_if_changed(
        path, tmp_path / "backups", "lessons.jsonl", keep=20, now=lessons_push.utc_now()
    )
    assert new is True
    assert backup.name.startswith("lessons-")
    stamp = backup.stem.split("-", 1)[1]
    assert len(stamp) == 22 and stamp.endswith("Z")
    assert stamp[8] == "T"
    assert stamp[:8].isdigit() and stamp[9:21].isdigit()


def test_default_keep_is_at_least_twenty(tmp_path):
    assert lessons_push.DEFAULT_KEEP >= 20
    path = tmp_path / "lessons.jsonl"
    backup_dir = tmp_path / "backups"
    for i in range(22):
        path.write_text(_line(evidence=f"run {i}") + "\n", encoding="utf-8")
        lessons_push.backup_if_changed(path, backup_dir, "lessons.jsonl", keep=lessons_push.DEFAULT_KEEP)
    assert len(lessons_push.list_backups(backup_dir, "lessons.jsonl")) == lessons_push.DEFAULT_KEEP


def test_readback_mismatch_returns_three(tmp_path, capsys, monkeypatch):
    class StaleReadback(FakeDrive):
        def __call__(self, counter, op, args):
            if op == "EDIT_FILE":
                self.calls.append((op, dict(args)))
                counter.note(op, ok=True)
                return {"id": args["file_id"]}
            return super().__call__(counter, op, args)

    log, readme, decisions, health, decisions_readme = _paths(tmp_path)
    fake = StaleReadback({
        "lessons.jsonl": {"id": "drive-log", "name": "lessons.jsonl", "md5Checksum": lessons_push.md5_text("old\n")},
        "lessons-README.md": {
            "id": "drive-readme",
            "name": "lessons-README.md",
            "md5Checksum": lessons_push.md5_text(readme.read_text(encoding="utf-8")),
        },
        "decisions.jsonl": {
            "id": "drive-decisions",
            "name": "decisions.jsonl",
            "md5Checksum": lessons_push.md5_text(decisions.read_text(encoding="utf-8")),
        },
        "health.jsonl": {
            "id": "drive-health",
            "name": "health.jsonl",
            "md5Checksum": lessons_push.md5_text(health.read_text(encoding="utf-8")),
        },
        "decisions-and-health-README.md": {
            "id": "drive-decisions-readme",
            "name": "decisions-and-health-README.md",
            "md5Checksum": lessons_push.md5_text(decisions_readme.read_text(encoding="utf-8")),
        },
    })
    monkeypatch.setattr(lessons_push, "gdrive", fake)
    rc, _, _ = _run(tmp_path)
    assert rc == 3
    err = capsys.readouterr().err
    assert "readback md5 mismatch for lessons.jsonl" in err


def test_missing_local_log_exits_two(drive, tmp_path, capsys):
    rc = lessons_push.main([
        "--path", str(tmp_path / "nope.jsonl"),
        "--readme-path", str(tmp_path / "readme.md"),
        "--decisions-path", str(tmp_path / "decisions.jsonl"),
        "--health-path", str(tmp_path / "health.jsonl"),
        "--decisions-readme-path", str(tmp_path / "decisions-readme.md"),
        "--state", str(tmp_path / "state.json"),
        "--backup-dir", str(tmp_path / "backups"),
        "--log", str(tmp_path / "push.log"),
        "--lock", str(tmp_path / "push.lock"),
    ])
    assert rc == 2
    assert "cannot read local lessons.jsonl" in capsys.readouterr().err
    assert drive.calls == []


def test_missing_decisions_log_exits_two(drive, tmp_path, capsys):
    log, readme, decisions, health, decisions_readme = _paths(tmp_path)
    decisions.unlink()
    rc = lessons_push.main([
        "--path", str(log),
        "--readme-path", str(readme),
        "--decisions-path", str(decisions),
        "--health-path", str(health),
        "--decisions-readme-path", str(decisions_readme),
        "--state", str(tmp_path / "state.json"),
        "--backup-dir", str(tmp_path / "backups"),
        "--log", str(tmp_path / "push.log"),
        "--lock", str(tmp_path / "push.lock"),
    ])
    assert rc == 2
    assert "cannot read local decisions.jsonl" in capsys.readouterr().err
    assert drive.calls == []


def test_refuses_invalid_decisions_line_before_any_drive_call(drive, tmp_path, capsys):
    bad = _decision_line(status="maybe") + "\n"
    rc, _, _ = _run(tmp_path, decisions_text=bad)
    assert rc == 1
    err = capsys.readouterr().err
    assert "lessons-push: refused" in err
    assert "decisions.jsonl line 1: field 'status' must be one of" in err
    assert drive.calls == []
    assert not (tmp_path / "backups").exists()


def test_refuses_invalid_health_line_before_any_drive_call(drive, tmp_path, capsys):
    bad = _health_line(week="2026-W99") + "\n"
    rc, _, _ = _run(tmp_path, health_text=bad)
    assert rc == 1
    err = capsys.readouterr().err
    assert "health.jsonl line 1: field 'week' is not a real ISO week" in err
    assert drive.calls == []


def test_missing_decisions_readme_is_skipped_but_logs_push(drive, tmp_path, capsys):
    log, readme, decisions, health, decisions_readme = _paths(tmp_path)
    rc, _, _ = _run(tmp_path, missing=(decisions_readme,))
    assert rc == 0
    out = capsys.readouterr().out
    assert "local decisions-and-health-README.md not found" in out
    assert "decisions.jsonl (created," in out
    assert "health.jsonl (created," in out
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["assets"]["decisions_readme"]["status"] == "missing_local"
    assert "decisions-and-health-README.md" not in drive.files


def test_quota_blocked_exits_zero(tmp_path, capsys, monkeypatch):
    def blocked(counter, op, args):
        raise QuotaBlocked("SKIPPED_QUOTA_CIRCUIT_OPEN", "circuit open until 00:02 UTC")

    monkeypatch.setattr(lessons_push, "gdrive", blocked)
    rc, _, _ = _run(tmp_path)
    assert rc == 0
    assert "quota guard" in capsys.readouterr().out


def test_connector_error_exits_three(tmp_path, capsys, monkeypatch):
    def failing(counter, op, args):
        raise ConnectorError("boom", "500")

    monkeypatch.setattr(lessons_push, "gdrive", failing)
    rc, _, _ = _run(tmp_path)
    assert rc == 3
    assert "Drive error" in capsys.readouterr().err


def test_rate_limit_exits_seventy_five(tmp_path, capsys, monkeypatch):
    def limited(counter, op, args):
        raise ConnectorError("rate limited", "429")

    monkeypatch.setattr(lessons_push, "gdrive", limited)
    rc, _, _ = _run(tmp_path)
    assert rc == 75


def test_lock_held_exits_zero(drive, tmp_path, capsys):
    lock_path = tmp_path / "push.lock"
    held = RunLock(lock_path, stale_min=25)
    assert held.acquire() is True
    try:
        rc, _, _ = _run(tmp_path)
    finally:
        held.release()
    assert rc == 0
    assert "another run holds the lock" in capsys.readouterr().out
    assert drive.calls == []


def test_find_drive_file_retries_spurious_empty_result(monkeypatch):
    responses = [[], [{"id": "f1", "name": "lessons.jsonl", "md5Checksum": "abc"}]]
    calls = []

    def fake(counter, op, args):
        calls.append(op)
        counter.note(op, ok=True)
        return {"files": responses.pop(0)}

    monkeypatch.setattr(lessons_push, "gdrive", fake)
    monkeypatch.setattr(lessons_push, "FIND_RETRIES", 2)
    monkeypatch.setattr(lessons_push, "FIND_RETRY_DELAY", 0.0)
    counter = lessons_push.ApiCounter(job_id="t")
    found = lessons_push.find_drive_file(counter, "folder1", "lessons.jsonl")
    assert found is not None and found["id"] == "f1"
    assert calls == ["FIND_FILE", "FIND_FILE"]


def test_state_fallback_skips_when_listing_is_empty(drive, tmp_path, capsys):
    rc, _, _ = _run(tmp_path)
    assert rc == 0
    capsys.readouterr()
    drive.files.clear()  # simulate the connector returning an empty folder listing
    drive.calls.clear()
    rc, _, _ = _run(tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "skipping to avoid a duplicate" in out
    assert "skipped (no change)" in out
    assert "CREATE_FILE_FROM_TEXT" not in drive.ops()
    assert drive.files == {}
