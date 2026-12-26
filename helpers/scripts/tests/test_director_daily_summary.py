"""Offline tests for director_daily_summary.py (daily owner digest of Director decisions)."""
from __future__ import annotations

import datetime as dt
import json

import director_daily_summary as summary
import director_log_decision as director

DAY = "2026-12-26"


def _record(**overrides):
    record = {
        "date": DAY,
        "task_id": "t_abc123",
        "decision": "Created a card to fix the stalled Drive inbox.",
        "why": "The inbox stopped on a malformed file.",
        "alternatives": "Waiting for the owner.",
        "status": "active",
        "source": "agent",
        "timestamp": "2026-12-26T09:15:00Z",
        "actor": "director",
        "action": "task_created",
    }
    record.update(overrides)
    return record


def _write(tmp_path, records):
    path = tmp_path / "decisions.jsonl"
    path.write_text(
        "\n".join(json.dumps(record, separators=(",", ":")) for record in records) + "\n",
        encoding="utf-8",
    )
    return path


def test_renders_director_decisions_and_writes_the_digest(tmp_path, capsys):
    path = _write(
        tmp_path,
        [
            _record(),
            _record(
                task_id="t_def456",
                timestamp="2026-12-26T14:05:00Z",
                action="priority_changed",
                decision="Raised t_def456 to high priority.",
                why="It blocks the owner's roadmap milestone.",
                alternatives="Leaving it at the default priority.",
            ),
        ],
    )
    out_dir = tmp_path / "out"
    assert summary.main(["--day", DAY, "--path", str(path), "--out-dir", str(out_dir)]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith(f"# Director decisions — {DAY}\n")
    assert "2 decisions" in printed
    assert "1. **09:15 UTC · Task created** (`t_abc123`) — Created a card to fix the stalled Drive inbox." in printed
    assert "   - **Why:** The inbox stopped on a malformed file." in printed
    assert "   - **Not chosen:** Waiting for the owner." in printed
    assert "2. **14:05 UTC · Priority changed** (`t_def456`) — Raised t_def456 to high priority." in printed
    assert "Director record(s) of 2 logged" in printed
    written = (out_dir / f"daily_decisions_{DAY}.md").read_text(encoding="utf-8")
    assert written == printed


def test_filters_out_other_actors_other_days_and_orders_by_time(tmp_path, capsys):
    path = _write(
        tmp_path,
        [
            _record(task_id="t_late", timestamp="2026-12-26T18:00:00Z", decision="Late decision."),
            _record(task_id="t_worker", timestamp="2026-12-26T10:00:00Z", actor="default", action="other", decision="Worker decision."),
            _record(task_id="t_other_day", date="2026-12-25", timestamp="2026-12-25T10:00:00Z", decision="Other day."),
            _record(task_id="t_early", timestamp="2026-12-26T07:30:00Z", decision="Early decision."),
        ],
    )
    assert summary.main(["--day", DAY, "--path", str(path), "--no-write"]) == 0
    printed = capsys.readouterr().out
    assert "Worker decision." not in printed
    assert "Other day." not in printed
    assert printed.index("Early decision.") < printed.index("Late decision.")
    assert "2 Director record(s) of 3 logged" in printed


def test_legacy_director_prefixed_line_is_included(tmp_path, capsys):
    legacy = {
        "date": DAY,
        "task_id": "t_legacy",
        "decision": "Director: the wake-up document stays short.",
        "why": "Cheap to read at every wake-up.",
        "alternatives": "A long document.",
        "status": "active",
        "source": "agent",
    }
    path = _write(tmp_path, [legacy])
    assert summary.main(["--day", DAY, "--path", str(path), "--no-write"]) == 0
    printed = capsys.readouterr().out
    assert "**time not recorded · Decision** (`t_legacy`) — the wake-up document stays short." in printed
    assert "Director: " not in printed


def test_superseded_status_is_shown(tmp_path, capsys):
    path = _write(tmp_path, [_record(status="superseded")])
    assert summary.main(["--day", DAY, "--path", str(path), "--no-write"]) == 0
    assert "   - **Status:** superseded" in capsys.readouterr().out


def test_day_with_no_director_decisions_renders_plainly(tmp_path, capsys):
    path = _write(tmp_path, [_record(date="2026-12-25", timestamp="2026-12-25T10:00:00Z")])
    assert summary.main(["--day", DAY, "--path", str(path), "--no-write"]) == 0
    printed = capsys.readouterr().out
    assert f"No Director decisions were logged on {DAY} (UTC)." in printed
    assert "0 Director record(s) of 0 logged" in printed


def test_default_day_is_yesterday_utc(tmp_path, capsys):
    yesterday = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat()
    path = _write(tmp_path, [_record(date=yesterday, timestamp=f"{yesterday}T12:00:00Z")])
    assert summary.main(["--path", str(path), "--no-write"]) == 0
    assert f"# Director decisions — {yesterday}" in capsys.readouterr().out
    assert summary.resolve_day(None, today=dt.date(2026, 12, 26)) == "2026-12-25"


def test_bad_day_argument_exits_two(tmp_path, capsys):
    path = _write(tmp_path, [_record()])
    assert summary.main(["--day", "26-12-2026", "--path", str(path), "--no-write"]) == 2
    assert "--day must be YYYY-MM-DD" in capsys.readouterr().err
    assert summary.main(["--day", "2026-02-30", "--path", str(path), "--no-write"]) == 2
    assert "not a real date" in capsys.readouterr().err


def test_missing_log_exits_two(tmp_path, capsys):
    assert summary.main(["--day", DAY, "--path", str(tmp_path / "nope.jsonl"), "--no-write"]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_invalid_log_exits_one_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "decisions.jsonl"
    path.write_text(json.dumps(_record(), separators=(",", ":")) + "\n{broken\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    assert summary.main(["--day", DAY, "--path", str(path), "--out-dir", str(out_dir)]) == 1
    assert "invalid line(s)" in capsys.readouterr().err
    assert not (out_dir / f"daily_decisions_{DAY}.md").exists()


def test_json_output_reports_counts(tmp_path, capsys):
    path = _write(tmp_path, [_record(), _record(task_id="t_worker", actor="default", action="other")])
    out_dir = tmp_path / "out"
    assert summary.main(["--day", DAY, "--path", str(path), "--out-dir", str(out_dir), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["day"] == DAY
    assert payload["director_records"] == 1
    assert payload["total_records"] == 2
    assert payload["out_file"] == str(out_dir / f"daily_decisions_{DAY}.md")
    assert payload["markdown"].startswith(f"# Director decisions — {DAY}")


def test_logged_decisions_render_end_to_end(tmp_path, capsys):
    path = tmp_path / "decisions.jsonl"
    common = ["--task-id", "t_e2e", "--path", str(path)]
    assert director.main([
        *common, "--action", "task_created", "--timestamp", "2026-12-26T08:00:00Z",
        "--decision", "Created a card to rotate the backup log.",
        "--why", "The log reached its size limit.",
        "--alternatives", "Waiting for the next maintenance pass.",
    ]) == 0
    assert director.main([
        *common, "--action", "plan_changed", "--timestamp", "2026-12-26T08:30:00Z",
        "--decision", "Moved the roadmap review to Fridays.",
        "--why", "The owner asked for a weekly rhythm.",
        "--alternatives", "Keeping the Monday review.",
    ]) == 0
    capsys.readouterr()
    assert summary.main(["--day", DAY, "--path", str(path), "--no-write"]) == 0
    printed = capsys.readouterr().out
    assert "2 decisions" in printed
    assert "08:00 UTC · Task created" in printed
    assert "08:30 UTC · Plan changed" in printed
    assert "The owner asked for a weekly rhythm." in printed
