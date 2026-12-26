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
    _stub_hermes(tmp_path, monkeypatch, rc=1, output="boom\\n")
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"

    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "rc=1, result=failed" in out
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 1
    assert state["last_wake_result"] == "failed" and state["last_wake_rc"] == 1
    assert state["last_error_kind"] == "error"
    assert state["last_review_ts"] is None
    assert state["cover_active"] is False
    assert "wake result=failed rc=1 kind=error" in log_path.read_text(encoding="utf-8")

    # A generic (non rate-limit) failed wake retries on the next tick (board_empty is never marked seen).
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
    assert cfg["cover_profile"] == "default"
    assert cfg["cover_error_kinds"] == ["rate_limit"]
    assert cfg["cover_refused_triggers"] == ["review_batch"]
    assert cfg["cover_retry_seconds"] == 600


def test_cover_config_values_are_validated(tmp_path, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    bad = _config(tmp_path, cover_retry_seconds=0)
    p = tmp_path / "bad-cover.json"
    p.write_text(json.dumps(bad), encoding="utf-8")
    assert wake.main(["--config", str(p), "--db", str(db), "--dry-run"]) == 2
    assert "cover_retry_seconds must be an integer >= 1" in capsys.readouterr().err
    bad2 = _config(tmp_path, cover_error_kinds="rate_limit")
    p2 = tmp_path / "bad-cover2.json"
    p2.write_text(json.dumps(bad2), encoding="utf-8")
    assert wake.main(["--config", str(p2), "--db", str(db), "--dry-run"]) == 2
    assert "cover_error_kinds must be a list of non-empty strings" in capsys.readouterr().err


def test_self_test_passes():
    assert wake.self_test() == 0


# ---------------------------------------------------------------- covering mode (Director unavailable)


def _write_profile_stub(script, director_rc=0, director_out="director done",
                        cover_rc=0, cover_out="covered"):
    """Write a hermes stub that branches on the -p profile argument ($2)."""
    script.write_text(
        "#!/bin/sh\n"
        'profile="$2"\n'
        'if [ "$profile" = "director" ]; then\n'
        f'  printf "%s\\n" "$@" > "{script.parent / "director-args.txt"}"\n'
        f'  printf "%s" "{director_out}"\n'
        f"  exit {director_rc}\n"
        "fi\n"
        f'printf "%s\\n" "$@" > "{script.parent / "cover-args.txt"}"\n'
        f'printf "%s" "{cover_out}"\n'
        f"exit {cover_rc}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _stub_hermes_profiles(tmp_path, monkeypatch, **kwargs):
    script = _write_profile_stub(tmp_path / "fake-hermes-profiles", **kwargs)
    monkeypatch.setenv("DIRECTOR_WAKE_HERMES_BIN", str(script))
    return script, tmp_path / "director-args.txt", tmp_path / "cover-args.txt"


def test_rate_limit_failure_triggers_covering_mode_and_logged_handover(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=6)
    _, director_args, cover_args = _stub_hermes_profiles(
        tmp_path, monkeypatch, director_rc=42, director_out="HTTP 429 rate limit exceeded")
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"

    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert "covering mode - handover to default (director_rate_limit)" in out
    assert "default agent covered (triggers=board_empty; rc=0, result=ok" in out

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cover_active"] is True
    assert state["cover_since_ts"] == int(NOW)
    assert state["cover_reason"] == "director_rate_limit"
    assert state["cover_error_kind"] == "rate_limit"
    assert state["last_wake_result"] == "failed" and state["last_error_kind"] == "rate_limit"
    assert state["cover_runs"] == 1 and state["last_cover_rc"] == 0 and state["last_cover_result"] == "ok"
    assert state["wakes_today"] == 1
    assert state["handovers"] == [{
        "ts": int(NOW), "at": NOW_ISO, "to": "default", "reason": "director_rate_limit",
        "triggers": ["board_empty"], "director_rc": 42, "error": "HTTP 429 rate limit exceeded",
    }]

    log = log_path.read_text(encoding="utf-8")
    assert f"{NOW_ISO} handover to=default reason=director_rate_limit triggers=board_empty " \
           f"director_rc=42 error='HTTP 429 rate limit exceeded'" in log
    assert "wake result=failed rc=42 kind=rate_limit" in log
    assert "cover result=ok rc=0" in log and "triggers=board_empty" in log

    d_args = director_args.read_text(encoding="utf-8").splitlines()
    assert d_args[:3] == ["-p", "director", "chat"]
    c_args = cover_args.read_text(encoding="utf-8").splitlines()
    assert c_args[:3] == ["-p", "default", "chat"]
    assert "--query-file" in c_args and "--oneshot" in c_args
    assert c_args[c_args.index("--max-turns") + 1] == "25"
    assert c_args[c_args.index("--run-budget") + 1] == "600"

    prompt = (tmp_path / "director-cover-prompt.md").read_text(encoding="utf-8")
    assert "/workspace/agent_tracker/docs/director-covering-mode.md" in prompt
    assert "COVERING MODE (light mode only)" in prompt
    assert "REFUSED in covering mode" in prompt
    assert "priority changes" in prompt and "plan changes" in prompt
    assert "hermes kanban edit --priority" in prompt
    assert "--actor default" in prompt
    assert "covering: deferred to Director" in prompt
    assert "covering run #1" in prompt
    assert "handover reason=director_rate_limit" in prompt


def test_covering_retries_every_ten_minutes_and_logs_handover_back(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [
        {"id": "t_block", "title": "blocked card", "status": "blocked", "assignee": "default",
         "block_kind": "needs_input", "block_recurrences": 0},
        {"id": "t_ready", "title": "healthy ready card", "status": "ready", "assignee": "default"},
    ])
    cfg = _write_config(tmp_path, daily_cap=6)
    script, director_args, cover_args = _stub_hermes_profiles(
        tmp_path, monkeypatch, director_rc=42, director_out="HTTP 429 rate limit exceeded")
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"

    # Tick 1: trigger fires, Director is rate-limited -> covering mode + handover to default + cover run.
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    assert rc == 0
    capsys.readouterr()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cover_active"] is True and state["cover_runs"] == 1 and state["wakes_today"] == 1
    assert cover_args.exists()

    # Tick 2 (+60 s): retry window not elapsed, the event trigger was deduped by the cover run.
    director_args.unlink()
    cover_args.unlink()
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-26T14:21:00Z")
    assert rc == 0 and capsys.readouterr().out == ""
    assert not director_args.exists() and not cover_args.exists()
    assert "check result=covering active=2 triggers=none" in log_path.read_text(encoding="utf-8")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 1 and state["cover_active"] is True

    # Tick 3 (+600 s): the Director is retried; a successful call hands control back.
    _write_profile_stub(script, director_rc=0, director_out="director back")
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-26T14:30:00Z")
    out = capsys.readouterr().out
    assert rc == 0
    assert "covering mode ended - Director recovered" in out
    assert "handover back to Director logged" in out
    assert director_args.exists() and not cover_args.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cover_active"] is False
    assert state["cover_since_ts"] is None and state["cover_reason"] is None
    assert state["wakes_today"] == 2 and state["last_ok_ts"] == int(wake.parse_now("2026-12-26T14:30:00Z"))
    assert state["last_wake_result"] == "ok" and state["last_director_retry_rc"] == 0
    assert [h["to"] for h in state["handovers"]] == ["default", "director"]
    assert state["handovers"][1]["reason"] == "director_recovered"
    assert state["handovers"][1]["covering_since"] == NOW_ISO
    assert state["handovers"][1]["covered_for_s"] == 600
    assert state["handovers"][1]["cover_runs"] == 1

    log = log_path.read_text(encoding="utf-8")
    assert "2026-12-26T14:30:00Z handover to=director reason=director_recovered triggers=decision_needed " \
           f"covering_since={NOW_ISO} covered_for_s=600 cover_runs=1 director_rc=0" in log
    assert "wake result=ok rc=0" in log and "recovery=yes" in log
    recovery_prompt = (tmp_path / "director-wake-prompt.md").read_text(encoding="utf-8")
    assert "RECOVERY: covering mode was active" in recovery_prompt

    # Tick 4 (+660 s): normal operation restored - quiet tick, no covering line, no calls.
    director_args.unlink()
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-26T14:31:00Z")
    assert rc == 0 and capsys.readouterr().out == ""
    assert not director_args.exists() and not cover_args.exists()
    assert "check result=quiet" in log_path.read_text(encoding="utf-8")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 2 and state["cover_active"] is False

    # Tick 5 (+720 s): a fresh trigger wakes the Director normally (not the cover agent).
    con = sqlite3.connect(db)
    con.execute("insert into tasks (id,title,status,assignee,created_at,block_kind,block_recurrences) "
                "values ('t_block2','another blocked card','blocked','default',?, 'needs_input', 0)",
                (int(NOW),))
    con.commit()
    con.close()
    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path, now="2026-12-26T14:32:00Z")
    out = capsys.readouterr().out
    assert rc == 0 and "woke Director" in out and "covering" not in out
    assert director_args.exists() and not cover_args.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 3 and state["cover_active"] is False


def test_covering_retry_failure_keeps_covering_and_does_not_consume_cap(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=6)
    _, director_args, cover_args = _stub_hermes_profiles(
        tmp_path, monkeypatch, director_rc=42, director_out="HTTP 429 rate limit exceeded")
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"
    state_path.write_text(json.dumps({
        "version": 1, "day": DAY, "wakes_today": 1, "seen": {},
        "cover_active": True, "cover_since_ts": int(NOW) - 300, "cover_reason": "director_rate_limit",
        "cover_error_kind": "rate_limit", "last_director_retry_ts": int(NOW) - 600, "cover_runs": 1,
        "handovers": [{"ts": int(NOW) - 300, "at": "x", "to": "default",
                       "reason": "director_rate_limit", "triggers": ["board_empty"]}],
    }), encoding="utf-8")

    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert "covering mode - Director retry failed (rc=42, kind=rate_limit)" in out
    assert "default agent covered (triggers=board_empty" in out
    assert director_args.exists() and cover_args.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cover_active"] is True
    assert state["wakes_today"] == 1, "a rate-limit retry spent nothing and must not consume the cap"
    assert state["last_director_retry_rc"] == 42 and state["last_director_retry_result"] == "failed"
    assert state["cover_runs"] == 2 and state["last_cover_rc"] == 0
    log = log_path.read_text(encoding="utf-8")
    assert "cover retry result=failed rc=42 kind=rate_limit" in log
    assert "handover" not in log, "still covering: no second handover is logged"


def test_covering_retry_is_suppressed_when_daily_cap_is_reached(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=2)
    _, director_args, cover_args = _stub_hermes_profiles(tmp_path, monkeypatch)
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"
    state_path.write_text(json.dumps({
        "version": 1, "day": DAY, "wakes_today": 2, "seen": {},
        "cover_active": True, "cover_since_ts": int(NOW) - 600, "cover_reason": "director_rate_limit",
        "cover_error_kind": "rate_limit", "last_director_retry_ts": int(NOW) - 600, "cover_runs": 0,
        "handovers": [],
    }), encoding="utf-8")

    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert not director_args.exists(), "the daily cap still guards paid Director calls"
    assert cover_args.exists(), "the free cover agent still runs"
    assert "cover retry suppressed reason=daily_cap" in log_path.read_text(encoding="utf-8")
    assert "Director retry" not in out and "handover to" not in out
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["wakes_today"] == 2 and state["cover_active"] is True


def test_covering_mode_refuses_strategy_trigger_review_batch(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [
        {"id": "t_ready", "title": "healthy ready card", "status": "ready", "assignee": "default"},
        {"id": "t_d1", "title": "done one", "status": "done", "assignee": "default", "completed_at": int(NOW) - 60},
        {"id": "t_d2", "title": "done two", "status": "done", "assignee": "default", "completed_at": int(NOW) - 50},
        {"id": "t_d3", "title": "done three", "status": "done", "assignee": "default", "completed_at": int(NOW) - 40},
    ])
    cfg = _write_config(tmp_path, review_batch_min=3)
    _, director_args, cover_args = _stub_hermes_profiles(tmp_path, monkeypatch)
    state_path = tmp_path / "director-wake.json"
    log_path = tmp_path / "director_wake.log"
    state_path.write_text(json.dumps({
        "version": 1, "day": DAY, "wakes_today": 1, "seen": {}, "last_review_ts": int(NOW) - 3600,
        "cover_active": True, "cover_since_ts": int(NOW) - 60, "cover_reason": "director_rate_limit",
        "cover_error_kind": "rate_limit", "last_director_retry_ts": int(NOW), "cover_runs": 0,
        "handovers": [],
    }), encoding="utf-8")

    rc, _, _ = _run_main(tmp_path, cfg, db, state=state_path, log=log_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert "cover refused for review_batch (covering mode limits; deferred to the Director)" in out
    assert not director_args.exists() and not cover_args.exists()
    assert "cover refused reason=covering_mode_limits triggers=review_batch" in log_path.read_text(encoding="utf-8")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cover_runs"] == 0 and state["seen"] == {}


def test_dry_run_prints_covering_mode_and_cover_prompt(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "kanban.db", [])
    cfg = _write_config(tmp_path, daily_cap=6)
    state_path = tmp_path / "director-wake.json"
    state_path.write_text(json.dumps({
        "version": 1, "day": DAY, "wakes_today": 1, "seen": {},
        "cover_active": True, "cover_since_ts": int(NOW) - 120, "cover_reason": "director_rate_limit",
        "cover_error_kind": "rate_limit", "last_director_retry_ts": int(NOW) - 120, "cover_runs": 1,
        "handovers": [],
    }), encoding="utf-8")

    rc, _, log_path = _run_main(tmp_path, cfg, db, "--dry-run", "--print-prompt", state=state_path)
    out = capsys.readouterr().out
    assert rc == 0
    assert "covering mode: active since" in out and "reason=director_rate_limit" in out
    assert "cover: would invoke default agent for board_empty" in out
    assert "would wake: no (covering mode)" in out
    assert "--- wake prompt ---" in out
    assert "REFUSED in covering mode" in out and "priority changes" in out and "plan changes" in out
    assert "COVERING MODE (light mode only)" in out
    assert not log_path.exists(), "dry-run never writes"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cover_active"] is True and state["cover_runs"] == 1


def test_covering_dry_run_reports_retry_probe_due(tmp_path, capsys):
    db = _make_db(tmp_path / "kanban.db", [
        {"id": "t_ready", "title": "healthy ready card", "status": "ready", "assignee": "default"},
    ])
    cfg = _write_config(tmp_path, daily_cap=6)
    state_path = tmp_path / "director-wake.json"
    state_path.write_text(json.dumps({
        "version": 1, "day": DAY, "wakes_today": 1, "seen": {},
        "cover_active": True, "cover_since_ts": int(NOW) - 600, "cover_reason": "director_rate_limit",
        "cover_error_kind": "rate_limit", "last_director_retry_ts": int(NOW) - 600, "cover_runs": 0,
        "handovers": [],
    }), encoding="utf-8")

    rc, _, _ = _run_main(tmp_path, cfg, db, "--dry-run", "--json", state=state_path)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["wake"] is True and payload["covering"]["active"] is True
    assert payload["covering"]["retry_due"] is True and payload["covering"]["runs"] == 0
    assert payload["triggers"] == []


def test_cover_trigger_split_and_retry_window_helpers(tmp_path):
    cfg = wake.validate_config(_config(tmp_path))
    triggers = [
        {"trigger": "board_empty"}, {"trigger": "review_batch"},
        {"trigger": "decision_needed"}, {"trigger": "card_stuck"},
    ]
    allowed, deferred = wake.split_cover_triggers(triggers, cfg)
    assert [t["trigger"] for t in allowed] == ["board_empty", "decision_needed", "card_stuck"]
    assert [t["trigger"] for t in deferred] == ["review_batch"]
    assert wake.cover_retry_due({}, NOW, 600) is True
    assert wake.cover_retry_due({"last_director_retry_ts": int(NOW) - 539}, NOW, 600) is False
    assert wake.cover_retry_due({"last_director_retry_ts": int(NOW) - 540}, NOW, 600) is True
    assert wake.classify_error("You have reached your usage limit") == "rate_limit"
    assert wake.classify_error("HTTP 429 Too Many Requests") == "rate_limit"
    assert wake.classify_error("segmentation fault") == "error"
