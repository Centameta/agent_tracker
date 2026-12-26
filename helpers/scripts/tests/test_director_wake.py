"""Offline tests for director_wake.py (deterministic Director wake gate + runner)."""
from __future__ import annotations

import fcntl
import json
import sqlite3
import subprocess

import pytest

import director_wake as wake

NOW_ISO = "2026-12-26T14:20:00Z"
NOW = wake.parse_now(NOW_ISO)
DAY = "2026-12-26"

TASK_DDL = (
    "create table tasks (id text primary key, title text, status text, assignee text, "
    "priority integer default 0, created_at integer, started_at integer, completed_at integer, "
    "last_heartbeat_at integer, consecutive_failures integer default 0, block_kind text, "
    "block_recurrences integer default 0, last_failure_error text, max_runtime_seconds integer, "
    "current_run_id integer)"
)


def _config(tmp_path, **overrides):
    cfg = {
        "version": 1,
        "daily_cap": 6,
        "daily_cap_provisional": True,
        "active_statuses": ["triage", "todo", "ready", "running", "blocked", "review"],
        "stale_running_seconds": 1800,
        "review_batch_min": 3,
        "review_max_age_seconds": 21600,
        "seen_ttl_seconds": 86400,
        "director_profile": "director",
        "director_timeout_seconds": 30,
        "director_max_turns": 10,
        "workspace": str(tmp_path / "workspace"),
        "workdir": str(tmp_path),
        "rules_doc": "/workspace/agent_tracker/docs/director-operating-rules.md",
        "onboarding_doc": "/workspace/agent_tracker/docs/director-onboarding.md",
        "repos": [],
        "github_org": "Centameta",
        "github_enabled": False,
        "gh_timeout_seconds": 5,
        "hermes_bin": "/bin/true",
    }
    cfg.update(overrides)
    return cfg


def _write_config(tmp_path, **overrides):
    path = tmp_path / "director_wake.json"
    path.write_text(json.dumps(_config(tmp_path, **overrides)), encoding="utf-8")
    return path


def _make_db(path, rows=()):
    con = sqlite3.connect(path)
    con.execute(TASK_DDL)
    for row in rows:
        row = dict(row)
        row.setdefault("created_at", int(NOW))
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        con.execute(f"insert into tasks ({cols}) values ({marks})", tuple(row.values()))
    con.commit()
    con.close()
    return path


def _stub_hermes(tmp_path, monkeypatch, rc=0, output="stub director done\n"):
    args_file = tmp_path / "hermes-args.txt"
    script = tmp_path / "fake-hermes"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{args_file}"\n'
        f'printf "%s" "{output}"\n'
        f"exit {rc}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("DIRECTOR_WAKE_HERMES_BIN", str(script))
    return script, args_file


def _run_main(tmp_path, cfg_path, db_path, *extra, state=None, log=None, now=NOW_ISO):
    state = state or (tmp_path / "director-wake.json")
    log = log or (tmp_path / "director_wake.log")
    argv = [
        "--config", str(cfg_path), "--db", str(db_path), "--state", str(state),
        "--log", str(log), "--now", now, "--no-github", *extra,
    ]
    return wake.main(argv), state, log


# ---------------------------------------------------------------- acceptance: dry-run


def test_empty_board_dry_run_prints_trigger_and_why_and_writes_nothing(tmp_path, capsys):
    db = _make_db(tmp_path / "kanban.db", [
        {"id": "t_done", "title": "done card", "status": "done", "assignee": "default", "completed_at": int(NOW)},
        {"id": "t_sched", "title": "parked card", "status": "scheduled", "assignee": "default"},
        {"id": "t_arch", "title": "old card", "status": "archived", "assignee": "default"},
    ])
    cfg = _write_config(tmp_path)
    rc, state, log = _run_main(tmp_path, cfg, db, "--dry-run")
    out = capsys.readouterr().out
    assert rc == 0
    assert "would wake: yes" in out
    assert "trigger: board_empty - no cards in triage/todo/ready/running/blocked/review" in out
    assert "board: active=0" in out and "scheduled=1" in out and "done=1" in out
    assert "daily cap: 0/6 used on 2026-12-26 (provisional) - within cap" in out
    assert not state.exists() and not log.exists()


def test_full_healthy_board_does_not_wake(tmp_path, capsys):
    db = _make_db(tmp_path / "kanban.db", [
        {"id": "t_todo", "title": "waiting on parent", "status": "todo", "assignee": "default"},
        {"id": "t_ready", "title": "queued card", "status": "ready", "assignee": "default"},
        {"id": "t_run", "title": "running card", "status": "running", "assignee": "default",
         "started_at": int(NOW) - 120, "last_heartbeat_at": int(NOW) - 60, "current_run_id": 4},
        {"id": "t_rev", "title": "review card", "status": "review", "assignee": "default"},
        {"id": "t_done", "title": "old done", "status": "done", "assignee": "default",
         "completed_at": int(NOW) - 7200},
    ])
    cfg = _write_config(tmp_path)
    rc, state, log = _run_main(tmp_path, cfg, db, "--dry-run")
    out = capsys.readouterr().out
    assert rc == 0
    assert "would wake: no" in out
    assert "trigger: none" in out
    assert "board: active=4" in out
    assert not state.exists() and not log.exists()


def test_dry_run_json_and_print_prompt(tmp_path, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path)
    rc, _, _ = _run_main(tmp_path, cfg, db, "--dry-run", "--json", "--print-prompt")
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["wake"] is True and payload["suppressed"] is False
    assert payload["triggers"][0]["trigger"] == "board_empty"
    assert payload["cap"] == {"cap": 6, "day": DAY, "day_reset": True, "provisional": True, "used": 0}
    assert "/workspace/agent_tracker/docs/director-operating-rules.md" in payload["prompt"]
    assert "/workspace/agent_tracker/docs/director-onboarding.md" in payload["prompt"]
    assert "[board_empty]" in payload["prompt"]


# ---------------------------------------------------------------- acceptance: live wake + cap


def test_live_wake_invokes_director_and_counts_the_wake(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=2)
    _, args_file = _stub_hermes(tmp_path, monkeypatch)
    rc, state_path, log_path = _run_main(tmp_path, cfg, db)
    out = capsys.readouterr().out
    assert rc == 0
    assert "director_wake: woke Director (triggers=board_empty; wake 1/2 today; rc=0, result=ok" in out
    args = args_file.read_text(encoding="utf-8").splitlines()
    assert args[:3] == ["-p", "director", "chat"]
    assert "--query-file" in args and "--oneshot" in args and "-Q" in args
    assert args[args.index("--in") + 1] == str(tmp_path)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["day"] == DAY and state["wakes_today"] == 1
    assert state["last_wake_rc"] == 0 and state["last_wake_result"] == "ok"
    assert state["last_review_ts"] == int(NOW)
    log = log_path.read_text(encoding="utf-8")
    assert "wake result=ok rc=0" in log and "triggers=board_empty" in log
    prompt = (tmp_path / "director-wake-prompt.md").read_text(encoding="utf-8")
    assert "/workspace/agent_tracker/docs/director-operating-rules.md" in prompt
    assert "/workspace/agent_tracker/docs/director-onboarding.md" in prompt
    assert "Daily wake-ups: 1 of 2 used today" in prompt


def test_exceeding_daily_cap_suppresses_and_logs(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=2)
    _, args_file = _stub_hermes(tmp_path, monkeypatch)
    state_path = tmp_path / "director-wake.json"
    state_path.write_text(json.dumps({
        "version": 1, "day": DAY, "wakes_today": 2, "seen": {},
    }), encoding="utf-8")
    rc, _, log_path = _run_main(tmp_path, cfg, db)
    out = capsys.readouterr().out
    assert rc == 0
    assert "director_wake: suppressed by daily cap (2/2 used on 2026-12-26; triggers=board_empty)" in out
    assert not args_file.exists(), "Director must not be invoked when the cap is reached"
    log = log_path.read_text(encoding="utf-8")
    assert "suppressed reason=daily_cap day=2026-12-26 wakes_today=2 cap=2 triggers=board_empty" in log
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 2
    assert "last_wake_ts" not in state or state.get("last_wake_ts") is None


def test_daily_cap_zero_is_a_kill_switch(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=0)
    _, args_file = _stub_hermes(tmp_path, monkeypatch)
    rc, _, log_path = _run_main(tmp_path, cfg, db)
    assert rc == 0
    assert "suppressed by daily cap (0/0 used" in capsys.readouterr().out
    assert not args_file.exists()
    assert "suppressed reason=daily_cap" in log_path.read_text(encoding="utf-8")


def test_cap_resets_on_the_next_utc_day(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=1)
    _stub_hermes(tmp_path, monkeypatch)
    state_path = tmp_path / "director-wake.json"
    state_path.write_text(json.dumps({
        "version": 1, "day": "2026-12-25", "wakes_today": 1, "seen": {},
    }), encoding="utf-8")
    rc, _, _ = _run_main(tmp_path, cfg, db)
    assert rc == 0
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["day"] == DAY and state["wakes_today"] == 1


# ---------------------------------------------------------------- triggers


def test_blocked_card_triggers_decision_needed_once_per_signature(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "kanban.db", [
        {"id": "t_block", "title": "needs owner input", "status": "blocked", "assignee": "director",
         "block_kind": "needs_input", "block_recurrences": 0},
        {"id": "t_ready", "title": "healthy ready card", "status": "ready", "assignee": "default"},
    ])
    cfg = _write_config(tmp_path, daily_cap=5)
    _, args_file = _stub_hermes(tmp_path, monkeypatch)
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"

    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    assert rc == 0 and args_file.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "decision_needed:t_block:needs_input:0" in state["seen"]
    assert state["wakes_today"] == 1

    # Same unchanged condition: next tick is quiet, Director not called again.
    args_file.unlink()
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-26T14:30:00Z")
    assert rc == 0 and not args_file.exists()
    assert "check result=quiet" in log_path.read_text(encoding="utf-8")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 1

    # After seen_ttl_seconds the persistent condition wakes again.
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-27T15:00:00Z")
    assert rc == 0 and args_file.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 1 and state["day"] == "2026-12-27"


def test_failing_and_stuck_cards_trigger(tmp_path):
    db = _make_db(tmp_path / "kanban.db", [
        {"id": "t_fail", "title": "failing card", "status": "ready", "assignee": "default",
         "consecutive_failures": 2, "last_failure_error": "boom"},
        {"id": "t_stuck", "title": "stuck card", "status": "running", "assignee": "default",
         "started_at": int(NOW) - 4000, "last_heartbeat_at": int(NOW) - 3600, "current_run_id": 7},
        {"id": "t_ok", "title": "healthy card", "status": "running", "assignee": "default",
         "started_at": int(NOW) - 600, "last_heartbeat_at": int(NOW) - 60, "current_run_id": 8},
    ])
    conn = wake.connect_db(db)
    try:
        result = wake.evaluate(conn, _config(tmp_path), {}, NOW, github=False)
    finally:
        conn.close()
    by_name = {}
    for trig in result["triggers"]:
        by_name.setdefault(trig["trigger"], []).append(trig)
    assert [t["signature"] for t in by_name["card_failing"]] == ["card_failing:t_fail:ready:2"]
    assert "consecutive_failures=2" in by_name["card_failing"][0]["evidence"][0]
    assert [t["signature"] for t in by_name["card_stuck"]] == [
        f"card_stuck:t_stuck:running:7:{int(NOW) - 3600}"
    ]
    assert "no heartbeat for 3600s" in by_name["card_stuck"][0]["why"]
    assert "board_empty" not in by_name


def test_review_batch_requires_min_batch_or_age(tmp_path):
    def done_rows(count, completed_at):
        return [
            {"id": f"t_d{i}", "title": f"done {i}", "status": "done", "assignee": "default",
             "completed_at": completed_at}
            for i in range(count)
        ]

    # 1 young done card: below batch_min (3) and young -> no review trigger
    db = _make_db(tmp_path / "one.db", done_rows(1, int(NOW) - 600) + [
        {"id": "t_ready", "title": "ready", "status": "ready", "assignee": "default"},
    ])
    conn = wake.connect_db(db)
    try:
        res = wake.evaluate(conn, _config(tmp_path), {"last_review_ts": int(NOW) - 1200}, NOW, github=False)
    finally:
        conn.close()
    assert not any(t["trigger"] == "review_batch" for t in res["triggers"])

    # 3 done cards since the last wake -> review_batch
    db = _make_db(tmp_path / "three.db", done_rows(3, int(NOW) - 600))
    conn = wake.connect_db(db)
    try:
        res = wake.evaluate(conn, _config(tmp_path), {"last_review_ts": int(NOW) - 1200}, NOW, github=False)
    finally:
        conn.close()
    review = [t for t in res["triggers"] if t["trigger"] == "review_batch"]
    assert len(review) == 1 and "3 card(s) finished" in review[0]["why"]

    # 1 old done card -> review_batch by age
    db = _make_db(tmp_path / "old.db", done_rows(1, int(NOW) - 25000))
    conn = wake.connect_db(db)
    try:
        res = wake.evaluate(conn, _config(tmp_path), {"last_review_ts": int(NOW) - 30000}, NOW, github=False)
    finally:
        conn.close()
    review = [t for t in res["triggers"] if t["trigger"] == "review_batch"]
    assert len(review) == 1 and "has waited 25000s" in review[0]["why"]

    # History before the baseline is never treated as unreviewed.
    db = _make_db(tmp_path / "history.db", done_rows(5, int(NOW) - 25000) + [
        {"id": "t_ready", "title": "ready", "status": "ready", "assignee": "default"},
    ])
    conn = wake.connect_db(db)
    try:
        res = wake.evaluate(conn, _config(tmp_path), {}, NOW, github=False)
    finally:
        conn.close()
    assert not any(t["trigger"] == "review_batch" for t in res["triggers"])


def test_repo_conflict_and_failing_checks_from_gh_and_git(tmp_path):
    cfg = _config(tmp_path, repos=["agent_tracker", "nixy-edge"], github_enabled=True)
    workspace = tmp_path / "workspace"
    (workspace / "agent_tracker" / ".git").mkdir(parents=True)
    calls = []

    def fake_run(cmd, timeout):
        calls.append(cmd)
        if cmd[:3] == ["git", "-C", str(workspace / "agent_tracker")]:
            return subprocess.CompletedProcess(cmd, 0, "100644 abc 1\tconflicted.py\n", "")
        if "agent_tracker" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, json.dumps([
                {"number": 45, "title": "conflicting PR", "headRefOid": "abc123", "mergeable": "CONFLICTING",
                 "statusCheckRollup": []},
                {"number": 46, "title": "red PR", "headRefOid": "def456", "mergeable": "MERGEABLE",
                 "statusCheckRollup": [
                     {"name": "validate", "status": "COMPLETED", "conclusion": "FAILURE"},
                     {"name": "helpers", "status": "COMPLETED", "conclusion": "SUCCESS"},
                 ]},
            ]), "")
        return subprocess.CompletedProcess(cmd, 1, "", "gh: network down")

    notes = []
    triggers = wake.check_repos(cfg, NOW, run_cmd=fake_run, github=True, notes=notes)
    kinds = {t["trigger"] for t in triggers}
    assert kinds == {"repo_conflict", "repo_checks_failing"}
    assert any(t["signature"] == "repo_conflict:agent_tracker:unmerged:"
               + wake.hashlib.sha1(b"conflicted.py").hexdigest()[:12] for t in triggers)
    assert any(t["why"] == "open PR agent_tracker#45 is CONFLICTING" for t in triggers)
    red = [t for t in triggers if t["trigger"] == "repo_checks_failing"]
    assert len(red) == 1 and "failing checks: validate" in red[0]["why"]
    assert notes == ["gh_failed:nixy-edge"]


def test_gh_failure_never_wakes_or_crashes(tmp_path):
    cfg = _config(tmp_path, repos=["agent_tracker"], github_enabled=True)
    notes = []

    def fake_run(cmd, timeout):
        return subprocess.CompletedProcess(cmd, 1, "", "gh: not logged in")

    triggers = wake.check_repos(cfg, NOW, run_cmd=fake_run, github=True, notes=notes)
    assert triggers == []
    assert notes == ["gh_failed:agent_tracker"]


def test_failing_checks_handles_check_runs_and_status_contexts():
    assert wake.failing_checks([]) == []
    assert wake.failing_checks([{"name": "validate", "conclusion": "SUCCESS"}]) == []
    assert wake.failing_checks([{"name": "validate", "conclusion": "FAILURE"},
                                {"name": "lint", "conclusion": "TIMED_OUT"}]) == ["lint", "validate"]
    assert wake.failing_checks([{"context": "ci/status", "state": "FAILURE"}]) == ["ci/status"]
    assert wake.failing_checks([{"name": "pending", "status": "IN_PROGRESS", "conclusion": None}]) == []


# ---------------------------------------------------------------- failure path / lock / errors


def test_failed_director_call_is_recorded_and_retried(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=2)
    _stub_hermes(tmp_path, monkeypatch, rc=42, output="HTTP 429 rate limit exceeded\\n")
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"

    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "rc=42, result=failed" in out
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 1
    assert state["last_wake_result"] == "failed" and state["last_wake_rc"] == 42
    assert state["last_error_kind"] == "rate_limit"
    assert state["last_review_ts"] is None
    assert "wake result=failed rc=42 kind=rate_limit" in log_path.read_text(encoding="utf-8")

    # A failed wake retries on the next tick (board_empty is never marked seen).
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-26T14:30:00Z")
    assert rc == 0
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 2

    # The cap still bounds the retry loop.
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-26T14:40:00Z")
    assert rc == 0
    assert "suppressed by daily cap (2/2 used" in capsys.readouterr().out
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 2


def test_failed_wake_does_not_mark_signature_seen(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "kanban.db", [
        {"id": "t_block", "title": "blocked card", "status": "blocked", "assignee": "default",
         "block_kind": "needs_input", "block_recurrences": 0},
        {"id": "t_ready", "title": "ready", "status": "ready", "assignee": "default"},
    ])
    cfg = _write_config(tmp_path, daily_cap=3)
    _stub_hermes(tmp_path, monkeypatch, rc=1, output="boom\\n")
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"
    _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["seen"] == {}
    assert state["last_error_kind"] == "error"
    # Second tick retries the same trigger.
    _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-26T14:30:00Z")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 2


def test_lock_held_skips_without_waking(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path)
    _, args_file = _stub_hermes(tmp_path, monkeypatch)
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"
    lock_path = tmp_path / "director-wake.lock"
    monkeypatch.setenv("DIRECTOR_WAKE_LOCK", str(lock_path))
    with lock_path.open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    assert rc == 0
    assert "skipped (another wake is in flight)" in capsys.readouterr().out
    assert not args_file.exists()
    assert "skip reason=lock_held triggers=board_empty" in log_path.read_text(encoding="utf-8")
    assert not state_path.exists()


def test_config_errors_and_missing_db_return_2(tmp_path, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert wake.main(["--config", str(bad), "--db", str(db), "--dry-run"]) == 2
    assert "config error" in capsys.readouterr().err

    missing_key = _config(tmp_path)
    missing_key.pop("daily_cap")
    p = tmp_path / "missing.json"
    p.write_text(json.dumps(missing_key), encoding="utf-8")
    assert wake.main(["--config", str(p), "--db", str(db), "--dry-run"]) == 2
    assert "missing required key: daily_cap" in capsys.readouterr().err

    negative = _config(tmp_path, daily_cap=-1)
    p2 = tmp_path / "negative.json"
    p2.write_text(json.dumps(negative), encoding="utf-8")
    assert wake.main(["--config", str(p2), "--db", str(db), "--dry-run"]) == 2
    assert "daily_cap must be >= 0" in capsys.readouterr().err

    cfg = _write_config(tmp_path)
    assert wake.main(["--config", str(cfg), "--db", str(tmp_path / "nope.db"), "--dry-run"]) == 2
    assert "kanban database not found" in capsys.readouterr().err


def test_shipped_config_is_valid_and_cap_is_marked_provisional():
    cfg = wake.load_config(wake.DEFAULT_CONFIG)
    assert cfg["daily_cap"] >= 1 and cfg["daily_cap_provisional"] is True
    assert cfg["active_statuses"] == ["triage", "todo", "ready", "running", "blocked", "review"]
    assert cfg["director_profile"] == "director"


def test_self_test_passes():
    assert wake.self_test() == 0
