"""Tests for system_report_collect.py (deterministic daily/weekly system_report pipeline).

Every test runs against a throwaway data root: no /opt/data path is read or written and no
connector call is ever made.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import types

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import quota_guard  # noqa: E402
import system_report_collect as src  # noqa: E402

DAY = "2026-12-20"
NOW = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    root = tmp_path / "root"
    paths = {
        "root": root,
        "state_db": root / "state.db",
        "kanban_db": root / "kanban.db",
        "cron": root / "cron",
        "state": root / "state",
        "one": root / "hermes_one",
        "reports": root / "hermes_one" / "reports",
        "snapshots": root / "hermes_one" / "reports" / "snapshots",
        "daily": root / "hermes_one" / "reports" / "daily",
        "weekly": root / "hermes_one" / "reports" / "weekly",
        "mirror": root / "hermes_one" / "drive",
        "logs": root / "logs",
        "auth": root / "auth.json",
        "config": root / "config.yaml",
        "soul": root / "SOUL.md",
        "memory": root / "memories" / "MEMORY.md",
        "skills": root / "skills",
        "heartbeat": root / "state" / "system_report_heartbeat.json",
        "ledger": root / "state" / "connector_ledger.db",
        "circuit": root / "state" / "quota_circuit.json",
        "quota_config": root / "state" / "quota_config.json",
        "quota_lock": root / "state" / "quota_guard.lock",
        "quota_log": root / "hermes_one" / "logs" / "quota_guard.log",
        "pull_state": root / "hermes_one" / "state" / "pull_drive_state.json",
    }
    env_vars = {
        "HERMES_HOME": str(root),
        "STATE_DB_PATH": str(paths["state_db"]),
        "KANBAN_DB_PATH": str(paths["kanban_db"]),
        "CRON_DIR": str(paths["cron"]),
        "SYSTEM_REPORT_STATE_DIR": str(paths["state"]),
        "HERMES_ONE_ROOT": str(paths["one"]),
        "SYSTEM_REPORT_HEARTBEAT": str(paths["heartbeat"]),
        "SYSTEM_REPORT_LOGS_DIR": str(paths["logs"]),
        "AUTH_PATH": str(paths["auth"]),
        "CONFIG_PATH": str(paths["config"]),
        "SOUL_PATH": str(paths["soul"]),
        "MEMORY_PATH": str(paths["memory"]),
        "SKILLS_DIR": str(paths["skills"]),
        "PULL_DRIVE_TARGET": str(paths["mirror"]),
        "PULL_DRIVE_STATE": str(paths["pull_state"]),
        "QUOTA_LEDGER_DB": str(paths["ledger"]),
        "QUOTA_STATE_PATH": str(paths["circuit"]),
        "QUOTA_CONFIG_PATH": str(paths["quota_config"]),
        "QUOTA_LOCK_PATH": str(paths["quota_lock"]),
        "QUOTA_EVENT_LOG": str(paths["quota_log"]),
        "SYSTEM_REPORT_TOKEN_BUDGET": "15000000",
        "SYSTEM_REPORT_HEALTH_SCAN": "0",
    }
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SYSTEM_REPORT_KNOWN_ISSUES", raising=False)
    monkeypatch.delenv("SYSTEM_REPORT_MODE", raising=False)
    monkeypatch.delenv("SYSTEM_REPORT_HEALTH_SCAN_SCRIPT", raising=False)
    for sub in ("cron", "state", "one", "snapshots", "daily", "weekly", "mirror", "logs", "skills"):
        paths[sub].mkdir(parents=True, exist_ok=True)
    paths["memory"].parent.mkdir(parents=True, exist_ok=True)
    _write_baseline_files(paths)
    _build_ledger(paths, day=DAY)
    _build_state_db(paths)
    _build_executions(paths, day=DAY)
    _build_deliveries(paths, day=DAY)
    _build_kanban(paths, now=NOW)
    _build_usage_audit(paths, day=DAY)
    _build_mirror(paths)
    _build_locks(paths)
    return paths


def _write_baseline_files(paths):
    paths["config"].write_text("model: test\napprovals:\n  cron_mode: approve\n", encoding="utf-8")
    paths["soul"].write_text("# SOUL\n", encoding="utf-8")
    paths["memory"].write_text("# MEMORY\n", encoding="utf-8")
    (paths["cron"] / "jobs.json").write_text(json.dumps({
        "jobs": [
            {"id": "job-inbox", "name": "Kanban inbox ingestion"},
            {"id": "job-pull", "name": "Drive pull (Hermes mirror)"},
        ],
        "updated_at": "2026-12-21T00:00:00+00:00",
    }), encoding="utf-8")
    skill_dir = paths["skills"] / "productivity" / "drive-kanban-inbox"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("# Drive inbox\nUses the googledrive connector.\n", encoding="utf-8")
    other_dir = paths["skills"] / "creative" / "p5js"
    other_dir.mkdir(parents=True, exist_ok=True)
    (other_dir / "SKILL.md").write_text("# p5js\nDrive-by art.\n", encoding="utf-8")
    paths["auth"].write_text(json.dumps({
        "active_provider": "nous",
        "providers": {"nous": {
            "access_token": "FAKE-ACCESS-TOKEN-DO-NOT-PRINT",
            "refresh_token": "FAKE-REFRESH-TOKEN-DO-NOT-PRINT",
            "agent_key": "FAKE-AGENT-KEY-DO-NOT-PRINT",
            "auth_method": "oauth_device_code",
            "obtained_at": "2026-12-21T04:30:36+00:00",
            "expires_at": "2026-12-21T10:00:00+00:00",
            "refresh_expires_at": "2027-01-20T04:30:35+00:00",
            "grant_obtained_at": "2026-12-18T23:22:18+00:00",
        }},
        "credential_pool": {
            "nous": [{"id": "abc", "last_status": "ok", "refresh_token": "FAKE-POOL-REFRESH"}],
            "opencode-zen": [{"id": "def", "last_status": "exhausted", "last_error_code": 429}],
        },
    }), encoding="utf-8")
    (paths["logs"] / "agent.log").write_text("x" * 2048, encoding="utf-8")
    (paths["one"] / "logs").mkdir(parents=True, exist_ok=True)
    (paths["one"] / "logs" / "pull_drive.log").write_text("y" * 1024, encoding="utf-8")


def _insert_call(conn, *, ts: str, day: str, caller: str, caller_type: str, status: str,
                 op: str = "FIND_FILE", error_code=None, latency: int = 0, retry: int = 0,
                 connector: str = "googledrive", source_key=None):
    conn.execute(
        "INSERT OR IGNORE INTO calls (ts_utc, utc_day, caller_job_id, caller_type, connector, op, "
        "status, error_code, request_id, latency_ms, retry_count, dry_run, warn, source_key) "
        "VALUES (?,?,?,?,?,?,?,?,NULL,?,?,0,0,?)",
        (ts, day, caller, caller_type, connector, op, status, error_code, latency, retry, source_key),
    )


def _build_ledger(paths, *, day: str = DAY):
    conn = quota_guard._connect(paths["ledger"])
    try:
        rows = [
            # script caller with real latency
            dict(ts=f"{day}T01:00:05Z", day=day, caller="job-pull", caller_type="script", status="OK", latency=1200, source_key="s1"),
            dict(ts=f"{day}T03:00:05Z", day=day, caller="job-pull", caller_type="script", status="OK", latency=800, source_key="s2"),
            dict(ts=f"{day}T05:00:05Z", day=day, caller="job-pull", caller_type="script", status="502", error_code="PROVIDER_ERROR", latency=400, source_key="s3"),
            dict(ts=f"{day}T06:00:05Z", day=day, caller="job-pull", caller_type="script", status="409", error_code="CONFLICT", latency=300, source_key="s4"),
            # agent calls (session ids map to cron session titles in state.db)
            dict(ts=f"{day}T07:00:05Z", day=day, caller="local-sess-1", caller_type="agent", status="OK", source_key="a1"),
            dict(ts=f"{day}T07:00:06Z", day=day, caller="local-sess-1", caller_type="agent", status="OK", source_key="a2"),
            dict(ts=f"{day}T07:00:07Z", day=day, caller="local-sess-1", caller_type="agent", status="OK", source_key="a3"),
            dict(ts=f"{day}T23:50:05Z", day=day, caller="local-sess-1", caller_type="agent", status="429", error_code="DAILY_LIMIT_REACHED", source_key="a4"),
            # skipped rows never count against the cap
            dict(ts=f"{day}T23:55:05Z", day=day, caller="job-pull", caller_type="script", status="SKIPPED_QUOTA_CIRCUIT_OPEN", source_key="s5"),
            # another connector must not pollute the Drive cap
            dict(ts=f"{day}T08:00:05Z", day=day, caller="job-inbox", caller_type="script", status="OK", connector="gmail", source_key="g1"),
        ]
        for row in rows:
            _insert_call(conn, **row)
        conn.commit()
    finally:
        conn.close()
    paths["circuit"].write_text(json.dumps({
        "version": 1,
        "connectors": {"googledrive": {
            "open": False, "opened_at_utc": None, "open_until_utc": None, "reason": None,
            "triggered_by": None, "closed_at_utc": f"{day}T23:58:00Z", "closed_reason": "auto_reset",
        }},
    }), encoding="utf-8")
    paths["quota_log"].parent.mkdir(parents=True, exist_ok=True)
    paths["quota_log"].write_text(
        f"{day}T23:50:05Z QUOTA_ALERT connector=googledrive decision=TRIPPED reason=DAILY_LIMIT_REACHED job_id=job-inbox\n"
        f"{day}T23:51:00Z QUOTA_WARN connector=googledrive calls_today=700 daily_limit=1000 threshold=700 job_id=job-inbox\n",
        encoding="utf-8",
    )


def _build_state_db(paths):
    conn = sqlite3.connect(paths["state_db"])
    conn.executescript(
        """
        CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, source TEXT);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
            tool_call_id TEXT, tool_calls TEXT, timestamp REAL
        );
        """
    )
    conn.execute("INSERT INTO sessions VALUES ('local-sess-1', 'Kanban inbox ingestion · Dec 20 07:00', 'cron')")
    conn.commit()
    conn.close()


def _build_executions(paths, *, day: str):
    conn = sqlite3.connect(paths["cron"] / "executions.db")
    conn.executescript(
        """
        CREATE TABLE executions (
            id TEXT PRIMARY KEY, job_id TEXT, status TEXT, claimed_at TEXT, error TEXT
        );
        CREATE TABLE cron_incidents (
            id TEXT PRIMARY KEY, job_id TEXT, state TEXT, failure_type TEXT,
            first_seen_at TEXT, last_seen_at TEXT, closed_at TEXT, error TEXT
        );
        """
    )
    rows = [
        ("e1", "job-inbox", "completed", f"{day}T00:20:00+00:00", None),
        ("e2", "job-inbox", "completed", f"{day}T00:50:00+00:00", None),
        ("e3", "job-inbox", "failed", f"{day}T23:50:00+00:00", "inbox: errors=1\n- Drive pending listing blocked: DAILY_LIMIT_REACHED"),
        ("e4", "job-pull", "failed", f"{day}T23:45:00+00:00", "Script exited with code 3\nconnector connectors.execute 429 DAILY_LIMIT_REACHED"),
        ("e5", "job-pull", "missed", f"{day}T22:15:00+00:00", None),
    ]
    conn.executemany("INSERT INTO executions VALUES (?,?,?,?,?)", rows)
    conn.execute(
        "INSERT INTO cron_incidents VALUES ('i1','job-inbox','resolved','agent',?,?,?, 'DAILY_LIMIT_REACHED')",
        (f"{day}T23:50:00+00:00", f"{day}T23:50:00+00:00", f"{day}T23:58:00+00:00"),
    )
    conn.commit()
    conn.close()


def _build_deliveries(paths, *, day: str):
    conn = sqlite3.connect(paths["cron"] / "deliveries.db")
    conn.executescript("CREATE TABLE deliveries (execution_id TEXT PRIMARY KEY, status TEXT, created_at TEXT, error TEXT);")
    conn.executemany("INSERT INTO deliveries VALUES (?,?,?,?)", [
        ("e1", "delivered", f"{day}T00:21:00+00:00", None),
        ("e2", "delivered", f"{day}T00:51:00+00:00", None),
        ("e3", "failed", f"{day}T23:51:00+00:00", "push: device unreachable"),
    ])
    conn.commit()
    conn.close()


def _build_kanban(paths, *, now: datetime):
    conn = sqlite3.connect(paths["kanban_db"])
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT, status TEXT, created_at INTEGER,
            started_at INTEGER, claim_expires INTEGER, worker_pid INTEGER
        );
        """
    )
    created_old = int((now - timedelta(days=9)).timestamp())
    created_mid = int((now - timedelta(hours=60)).timestamp())
    created_new = int((now - timedelta(hours=2)).timestamp())
    conn.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?)", [
        ("t_old", "Old ready card", "ready", created_old, None, None, None),
        ("t_mid", "48h todo card", "todo", created_mid, None, None, None),
        ("t_new", "Fresh ready card", "ready", created_new, None, None, None),
        ("t_done", "Done card", "done", created_old, None, None, None),
        ("t_run", "Running card", "running", created_new, created_new, int((NOW - timedelta(hours=10)).timestamp()), 4242),
    ])
    conn.commit()
    conn.close()


def _build_usage_audit(paths, *, day: str):
    rows = [
        {"ts": f"{day}T00:20:10.000Z", "job_id": "job-inbox", "prompt_tokens": 1000, "completion_tokens": 100,
         "total_tokens": 1100, "response_silent": True, "model": "m1", "duration_ms": 1000, "error": None},
        {"ts": f"{day}T00:50:10.000Z", "job_id": "job-inbox", "prompt_tokens": 2000, "completion_tokens": 200,
         "total_tokens": 2200, "response_silent": False, "model": "m1", "duration_ms": 3000, "error": None},
        {"ts": f"{day}T01:05:10.000Z", "job_id": "job-triage", "prompt_tokens": 6000000, "completion_tokens": 5000,
         "total_tokens": 6005000, "response_silent": False, "model": "m1", "duration_ms": 90000,
         "error": "RuntimeError: HTTP 429: rate limited"},
        {"ts": f"{day}T02:05:10.000Z", "job_id": "job-triage", "prompt_tokens": 9000000, "completion_tokens": 9000,
         "total_tokens": 9009000, "response_silent": False, "model": "m2", "duration_ms": 95000, "error": None},
        {"ts": "2026-12-19T23:00:00.000Z", "job_id": "job-inbox", "prompt_tokens": 999999, "completion_tokens": 1,
         "total_tokens": 1000000, "response_silent": False, "model": "m1", "duration_ms": 1000, "error": None},
    ]
    (paths["cron"] / "usage_audit.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _build_mirror(paths):
    tracked = {"kanban-inbox/pending/stale.md": {"d1": {"id": "d1"}}, "reference/keep.md": {"d2": {"id": "d2"}}}
    paths["pull_state"].parent.mkdir(parents=True, exist_ok=True)
    paths["pull_state"].write_text(json.dumps({
        "version": 2, "drive_ids": ["d1", "d2"], "files": tracked, "drive_paths": {},
        "last_run_at": "2026-12-21T04:15:40Z", "startPageToken": "72411",
    }), encoding="utf-8")
    pending = paths["mirror"] / "kanban-inbox" / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    stale = pending / "stale.md"
    stale.write_text("# stale\n", encoding="utf-8")
    old = (NOW - timedelta(hours=72)).timestamp()
    os.utime(stale, (old, old))
    ref = paths["mirror"] / "reference"
    ref.mkdir(parents=True, exist_ok=True)
    (ref / "keep.md").write_text("keep\n", encoding="utf-8")
    (ref / "untracked.md").write_text("local only\n", encoding="utf-8")


def _build_locks(paths):
    import fcntl

    old = (datetime(2026, 12, 20, 20, 0, tzinfo=timezone.utc)).timestamp()
    # a wedged holder: flock still held (by this test process) with an old file
    held = paths["state"] / "stale.lock"
    held.write_text("999999 2026-12-20T01:00:00+00:00\n", encoding="utf-8")
    os.utime(held, (old, old))
    fd = os.open(held, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    paths["_held_fd"] = fd
    # a finished run's leftover pid metadata (NOT held) must not be reported as stale
    leftover = paths["state"] / "pull-drive.lock"
    leftover.write_text("999999 2026-12-20T01:00:00+00:00\n", encoding="utf-8")
    os.utime(leftover, (old, old))
    fresh = paths["state"] / "quota_guard.lock"
    fresh.write_text("", encoding="utf-8")
    alive = paths["state"] / "inbox-precheck.lock"
    alive.write_text(f"{os.getpid()} 2026-12-20T23:00:00+00:00\n", encoding="utf-8")
    os.utime(alive, (old, old))


# ---------------------------------------------------------------- tests


def test_daily_snapshot_markdown_and_blind_spots(env):
    snap = src.run_daily(DAY, reconcile=False, now=NOW)
    snapshot_path = env["snapshots"] / f"{DAY}.json"
    md_path = env["daily"] / f"daily_system_{DAY}.md"
    assert snapshot_path.is_file() and md_path.is_file()

    stored = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert stored["schema"] == src.SCHEMA
    assert stored["day"] == DAY
    assert "_markdown" not in stored

    # Drive quota: 7 billable googledrive rows (3 OK + 502 + 409 + 3 agent OK + 1 agent 429 = 9? see below)
    quota = stored["quota"]
    assert quota["connector"] == "googledrive"
    assert quota["billable_calls"] == 8  # gmail row excluded, SKIPPED excluded
    assert quota["by_status"]["OK"] == 5
    assert quota["errors"]["429"] == 1
    assert quota["errors"]["502"] == 1
    assert quota["errors"]["409"] == 1
    assert quota["skipped"] == {"SKIPPED_QUOTA_CIRCUIT_OPEN": 1}
    assert quota["latency_ms"]["samples"] == 4
    assert quota["latency_ms"]["p50"] is not None and quota["latency_ms"]["p95"] is not None
    # 429 evidence => the UNATTRIBUTED slot is populated against the 1,000/day cap
    assert quota["unattributed"] == 1000 - 8
    assert "429" in quota["unattributed_reason"]

    # caller attribution: script job names + agent session title
    labels = {c["label"]: c for c in quota["callers"]}
    assert labels["Drive pull (Hermes mirror)"]["calls"] == 4
    assert labels["Kanban inbox ingestion"]["calls"] == 4

    # cron blind spot: executions.db failures (not visible in usage_audit.jsonl)
    cron = stored["cron"]
    assert cron["executions"]["completed"] == 2
    assert cron["executions"]["failed"] == 2
    assert cron["executions"]["skipped"] == 1
    sigs = {s["signature"] for s in cron["failure_samples"]}
    assert "DAILY_LIMIT_REACHED" in sigs
    assert cron["incidents"]["resolved"] == 1 and cron["incidents"]["open"] == 0
    assert cron["deliveries"]["delivered"] == 2 and cron["deliveries"]["failed"] == 1

    # tokens: fallback + provider 429 + budget breach (15.02M > 15M)
    tokens = stored["tokens"]
    assert tokens["total_tokens"] == 1100 + 2200 + 6005000 + 9009000
    assert tokens["silent_runs"] == 1 and tokens["runs"] == 4
    assert tokens["provider_429"] == 1
    assert tokens["model_fallbacks"] == 1

    # kanban aging as of the reported day end
    kanban = stored["kanban"]
    assert kanban["counts"]["ready"] == 2
    assert kanban["aging"]["over_48h"] == 2  # old ready + 60h todo
    assert kanban["aging"]["over_7d"] == 1
    assert kanban["running_expired_claim"]  # claim_expires is 1h before NOW but after day end? see assert below

    # mirror + stale lock + stale pending
    mirror = stored["mirror"]
    assert mirror["tracked_files"] == 2
    assert mirror["untracked_count"] == 1
    assert mirror["pending_stale_count"] == 1
    locks = stored["locks"]
    assert locks["stale_count"] == 1
    assert locks["stale"][0]["name"] == "stale.lock"
    assert locks["held_count"] == 1
    assert locks["idle_count"] == 3  # leftover pid metadata that is NOT flock-held is harmless

    # drift hashes: SHA-256 of config/prompt surfaces + the drive skill only
    hashes = stored["hashes"]["files"]
    assert "config.yaml" in hashes and len(hashes["config.yaml"]["sha256"]) == 64
    assert "skills/productivity/drive-kanban-inbox/SKILL.md" in hashes
    assert "skills/creative/p5js/SKILL.md" not in hashes

    # auth freshness: timestamps/status only
    auth = stored["auth"]
    assert auth["present"] and auth["refresh_days_left"] == pytest.approx(30.0, abs=0.5)
    assert auth["access_expired"] is False
    assert auth["exhausted_credentials"][0]["provider"] == "opencode-zen"

    # anomalies + issues + heartbeat
    joined = " | ".join(stored["anomalies"])
    assert "quota exhausted" in joined
    assert "2 cron failures" in joined
    assert "tokens 15.0M" in joined
    assert "stale lock" in joined
    issue_keys = {i["key"] for bucket in ("new", "open", "regressed", "suppressed") for i in stored["issues"][bucket]}
    assert {"quota_exhausted", "cron_failures", "delivery_failures", "provider_429", "token_budget",
            "model_fallbacks", "kanban_aging_7d", "stale_lock:stale.lock", "stale_pending_mirror",
            "untracked_mirror_files", "drive_5xx", "drive_409_conflict", "credential_exhausted:opencode-zen"} <= issue_keys
    hb = json.loads(env["heartbeat"].read_text(encoding="utf-8"))
    assert hb["last_successful_daily_utc"] == _iso(NOW)
    assert hb["last_daily_day"] == DAY
    assert (env["reports"] / "issue_state.json").is_file()

    # rendered markdown
    md = snap["_markdown"]
    assert md == md_path.read_text(encoding="utf-8")
    assert "**Visibility Boundary:**" in md
    assert "UNATTRIBUTED" in md and str(1000 - 8) in md
    assert "live now" in md  # today's ledger state, labelled
    assert "0 Drive calls, 0 LLM tokens" in md
    assert len(md.splitlines()) <= 45, f"daily report grew past one screen ({len(md.splitlines())} lines)"


def test_daily_never_prints_secrets(env, capsys):
    src.main(["--mode", "daily", "--day", DAY, "--no-reconcile"])
    out = capsys.readouterr().out
    blob = out + (env["snapshots"] / f"{DAY}.json").read_text(encoding="utf-8") + (env["daily"] / f"daily_system_{DAY}.md").read_text(encoding="utf-8")
    for secret in ("FAKE-ACCESS-TOKEN-DO-NOT-PRINT", "FAKE-REFRESH-TOKEN-DO-NOT-PRINT",
                   "FAKE-AGENT-KEY-DO-NOT-PRINT", "FAKE-POOL-REFRESH"):
        assert secret not in blob


def test_daily_dry_run_writes_nothing(env, capsys):
    src.main(["--mode", "daily", "--day", DAY, "--no-reconcile", "--dry-run"])
    out = capsys.readouterr().out
    assert "System Report —" in out
    assert not (env["snapshots"] / f"{DAY}.json").exists()
    assert not (env["daily"] / f"daily_system_{DAY}.md").exists()
    assert not env["heartbeat"].exists()
    assert not (env["reports"] / "issue_state.json").exists()


def test_daily_defaults_to_yesterday_utc(env, monkeypatch):
    captured = {}

    def fake_run_daily(day, **kwargs):
        captured["day"] = day
        return {"_markdown": "ok\n"}

    monkeypatch.setattr(src, "run_daily", fake_run_daily)
    assert src.main(["--mode", "daily", "--no-reconcile"]) == 0
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    assert captured["day"] == yesterday


def test_reconcile_runs_and_reports_zero_inserts(env):
    snap = src.run_daily(DAY, reconcile=True, now=NOW)
    assert snap["reconcile"]["ran"] is True
    assert snap["reconcile"]["inserted"] == 0
    assert snap["reconcile"]["scanned_calls"] == 0


def test_no_connector_or_subprocess_usage():
    import ast

    source = Path(src.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    forbidden = ("drive_common", "subprocess", "requests", "urllib", "http.client", "socket")
    assert not [m for m in imported if m.startswith(forbidden)], f"forbidden imports: {sorted(imported)}"
    assert not hasattr(src, "drive_common")
    assert "connectors__" not in source.replace("``connectors__``", "")
    # a fresh interpreter importing the collector must not pull in the Drive connector module
    import subprocess as _sp

    probe = _sp.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, %r); import system_report_collect; "
         "print('drive_common' in sys.modules)" % str(Path(src.__file__).parent)],
        capture_output=True, text=True, check=True,
    )
    assert probe.stdout.strip() == "False"


def test_known_issues_parse():
    parsed = src.parse_known_issues(
        "# comment line\n"
        "\n"
        "stale_pending_mirror  # mirror copies of Drive-moved files; pruned monthly\n"
        "credential_exhausted:opencode-zen = free tier exhausted\n"
        "kanban_aging_48h\n"
    )
    assert parsed == {
        "stale_pending_mirror": "mirror copies of Drive-moved files; pruned monthly",
        "credential_exhausted:opencode-zen": "free tier exhausted",
        "kanban_aging_48h": "",
    }


def test_issue_ledger_lifecycle():
    day1, day8, day9, day10 = "2026-12-01", "2026-12-08", "2026-12-09", "2026-12-10"
    f_a = [src._finding("quota_warn", "medium", "Drive quota above 70%", "750/1000")]
    f_b = [src._finding("stale_lock:x.lock", "medium", "Stale lock", "dead pid")]

    ledger, state = src.apply_issue_ledger(day1, f_a, {}, {}, update=True)
    assert [i["key"] for i in ledger["new"]] == ["quota_warn"]
    assert ledger["new"][0]["label"] == "NEW"

    # next week, still open -> OPEN (2w)
    ledger, state = src.apply_issue_ledger(day8, f_a + f_b, {}, state, update=True)
    by_key = {i["key"]: i for i in ledger["open"]}
    assert by_key["quota_warn"]["label"] == "OPEN (2w)"
    assert [i["key"] for i in ledger["new"]] == ["stale_lock:x.lock"]

    # allowlisted -> SUPPRESSED (no alert fatigue), issue stays tracked
    ledger, state = src.apply_issue_ledger(day9, f_a + f_b, {"quota_warn": "known seasonal spike"}, state, update=True)
    assert [i["key"] for i in ledger["suppressed"]] == ["quota_warn"]
    assert state["issues"]["quota_warn"]["suppressed"] is True
    assert "quota_warn" not in {i["key"] for i in ledger["open"]}

    # disappears -> RESOLVED
    ledger, state = src.apply_issue_ledger(day10, f_b, {}, state, update=True)
    resolved = {i["key"] for i in ledger["resolved"]}
    assert "quota_warn" in resolved
    assert state["issues"]["quota_warn"]["status"] == "RESOLVED"

    # comes back -> REGRESSED
    ledger, state = src.apply_issue_ledger("2026-12-11", f_a, {}, state, update=True)
    assert [i["key"] for i in ledger["regressed"]] == ["quota_warn"]
    assert state["issues"]["quota_warn"]["first_seen"] == day1


def test_issue_ledger_does_not_rewind_state_for_older_day():
    ledger, state = src.apply_issue_ledger("2026-12-05", [src._finding("x", "low", "X", "")], {}, {"updated_day": "2026-12-10", "issues": {}}, update=True)
    assert state["updated_day"] == "2026-12-10"
    assert [i["key"] for i in ledger["new"]] == ["x"]


def _write_snapshot(env, day: str, *, calls: int, tokens: int, failed: int, state_mb: float, hashes: dict | None = None):
    snap = {
        "schema": src.SCHEMA, "day": day, "mode": "daily", "generated_at_utc": f"{day}T09:00:00Z",
        "quota": {"billable_calls": calls, "pct_used": calls / 10.0, "errors": {"429": 0, "502": 0, "409": 0, "5xx_other": 0, "other": 0}, "skipped": {}},
        "circuit": {"open": False, "times_tripped_today": 0},
        "cron": {"executions": {"completed": 10, "failed": failed, "skipped": 0}, "deliveries": {"delivered": 10, "failed": 0}, "incidents": {"open": 0}},
        "tokens": {"total_tokens": tokens, "silent_ratio": 0.5, "provider_429": 0, "provider_errors": 0},
        "kanban": {"counts": {"ready": 3}, "aging": {"over_48h": 1, "over_7d": 0}},
        "mirror": {"pending_stale_count": 0, "untracked_count": 0},
        "locks": {"stale_count": 0},
        "footprint": {"files": {"state_db": {"mb": state_mb}}, "dirs": {"logs": {"mb": 10.0}, "hermes_one_logs": {"mb": 1.0}}},
        "hashes": {"files": hashes or {"config.yaml": {"sha256": "a" * 64}}},
        "auth": {"refresh_days_left": 30.0},
        "anomalies": [],
        "issues": {"new": [], "open": [], "regressed": [], "resolved": [], "suppressed": [], "counts": {}},
    }
    (env["snapshots"] / f"{day}.json").write_text(json.dumps(snap), encoding="utf-8")


def test_weekly_diff_compares_windows(env):
    end = datetime(2026, 12, 21, tzinfo=timezone.utc)
    # baseline week (Dec 8..14) and current week (Dec 15..21)
    for i in range(13, 6, -1):
        day = (end - timedelta(days=i)).strftime("%Y-%m-%d")
        _write_snapshot(env, day, calls=100, tokens=1_000_000, failed=0, state_mb=100.0)
    for i in range(6, -1, -1):
        day = (end - timedelta(days=i)).strftime("%Y-%m-%d")
        hashes = {"config.yaml": {"sha256": "b" * 64}} if i <= 2 else {"config.yaml": {"sha256": "a" * 64}}
        _write_snapshot(env, day, calls=200, tokens=2_000_000, failed=1 if i == 0 else 0,
                        state_mb=100.0 + (6 - i) * 10.0, hashes=hashes)
    diff = src.run_weekly_diff("2026-12-21", now=NOW)
    stored = json.loads((env["snapshots"] / "weekly_diff_2026-12-21.json").read_text(encoding="utf-8"))
    assert stored["schema"] == src.WEEKLY_SCHEMA
    assert stored["snapshots_found"] == {"current": 7, "baseline": 7}
    assert stored["baseline_available"] is True
    assert diff["metrics"]["drive_calls"]["current"] == 1400
    assert diff["metrics"]["drive_calls"]["baseline"] == 700
    assert diff["metrics"]["drive_calls"]["delta_pct"] == 100.0
    assert diff["metrics"]["drive_calls"]["trend"] == "up"
    assert diff["metrics"]["tokens_total"]["current"] == 14_000_000
    assert diff["metrics"]["cron_failed"]["current"] == 1
    assert diff["growth_rates"]["state_db"]["mb_per_day"] == 10.0
    assert diff["hash_changes"] == [{"file": "config.yaml", "from": "a" * 12, "to": "b" * 12, "changed_on": "2026-12-19"}]
    assert diff["scorecard"]["token_spend"]["status"] == "green"
    assert diff["scorecard"]["quota"]["status"] == "green"
    assert diff["scorecard"]["cron_reliability"]["status"] == "yellow"  # 1 failure in the week
    assert diff["scorecard"]["mirror_queue_hygiene"]["status"] == "green"
    assert diff["scorecard"]["drift_auth"]["status"] == "yellow"  # core hash changed
    hb = json.loads(env["heartbeat"].read_text(encoding="utf-8"))
    assert hb["last_successful_weekly_utc"] == _iso(NOW)
    assert hb["last_weekly_day"] == "2026-12-21"


def test_weekly_diff_without_baseline_is_explicit(env):
    _write_snapshot(env, "2026-12-20", calls=300, tokens=5_000_000, failed=2, state_mb=140.0)
    diff = src.build_weekly_diff("2026-12-21", now=NOW)
    assert diff["snapshots_found"] == {"current": 1, "baseline": 0}
    assert diff["baseline_available"] is False
    assert diff["metrics"]["drive_calls"]["delta_pct"] is None
    assert diff["metrics"]["drive_calls"]["trend"] == "no-baseline"
    assert diff["notes"] and "No baseline snapshots" in diff["notes"][0]
    assert diff["scorecard"]["cron_reliability"]["status"] == "red"


def test_weekly_diff_cli_prints_compact_json(env, capsys):
    _write_snapshot(env, "2026-12-20", calls=300, tokens=5_000_000, failed=0, state_mb=140.0)
    assert src.main(["--mode", "weekly-diff", "--day", "2026-12-21", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("WEEKLY_DIFF_PATH=")
    assert '"schema":"system_report_weekly_diff/v1"' in out
    assert not (env["snapshots"] / "weekly_diff_2026-12-21.json").exists()


def test_auth_refresh_expiring_and_heartbeat_gap_anomalies(env):
    data = json.loads(env["auth"].read_text(encoding="utf-8"))
    data["providers"]["nous"]["refresh_expires_at"] = "2026-12-24T00:00:00+00:00"
    env["auth"].write_text(json.dumps(data), encoding="utf-8")
    env["heartbeat"].write_text(json.dumps({
        "schema": src.HEARTBEAT_SCHEMA,
        "last_successful_daily_utc": "2026-12-19T09:00:00Z",
        "last_successful_weekly_utc": None,
    }), encoding="utf-8")
    snap = src.run_daily(DAY, reconcile=False, now=NOW)
    keys = {f["key"] for f in snap["findings"]}
    assert "auth_refresh_expiring" in keys
    assert "heartbeat_gap" in keys
    assert any("Nous refresh token expires" in a for a in snap["anomalies"])


def test_collector_survives_missing_sources(tmp_path, monkeypatch):
    root = tmp_path / "empty"
    root.mkdir()
    monkeypatch.setenv("SYSTEM_REPORT_HEALTH_SCAN", "0")
    for key, value in {
        "HERMES_HOME": str(root), "STATE_DB_PATH": str(root / "missing-state.db"),
        "KANBAN_DB_PATH": str(root / "missing-kanban.db"), "CRON_DIR": str(root / "missing-cron"),
        "SYSTEM_REPORT_STATE_DIR": str(root / "state"), "HERMES_ONE_ROOT": str(root / "one"),
        "SYSTEM_REPORT_LOGS_DIR": str(root / "logs"), "AUTH_PATH": str(root / "auth.json"),
        "CONFIG_PATH": str(root / "config.yaml"), "SOUL_PATH": str(root / "SOUL.md"),
        "MEMORY_PATH": str(root / "memory.md"), "SKILLS_DIR": str(root / "skills"),
        "PULL_DRIVE_TARGET": str(root / "drive"), "PULL_DRIVE_STATE": str(root / "pull.json"),
        "QUOTA_LEDGER_DB": str(root / "state" / "connector_ledger.db"),
        "QUOTA_STATE_PATH": str(root / "state" / "quota_circuit.json"),
        "QUOTA_CONFIG_PATH": str(root / "state" / "quota_config.json"),
        "QUOTA_LOCK_PATH": str(root / "state" / "quota_guard.lock"),
        "QUOTA_EVENT_LOG": str(root / "logs" / "quota_guard.log"),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SYSTEM_REPORT_KNOWN_ISSUES", raising=False)
    snap = src.run_daily(DAY, reconcile=False, now=NOW, dry_run=True)
    assert snap["_markdown"].count("Visibility Boundary") == 1
    assert snap["quota"]["billable_calls"] == 0
    assert snap["auth"]["present"] is False


def _fake_scan_report():
    return {
        "checked_at_utc": "2026-12-22T09:00:00+00:00",
        "scan_errors": {"plugins": "boom"},
        "tools": {
            "cli_toolsets": [
                {"name": "web", "configured": "enabled"},
                {"name": "kanban", "configured": "disabled"},
            ],
            "binaries": [
                {"name": "rg", "on_path": True, "optional": False},
                {"name": "cargo", "on_path": False, "optional": False},
                {"name": "adb", "on_path": False, "optional": True},
            ],
            "install_drift_warning": True,
        },
        "skills": [
            {"name": "pre-check", "configured": "enabled"},
            {"name": "x", "configured": "disabled"},
        ],
        "plugins": [
            {"name": "p1", "status": "enabled"},
            {"name": "p2", "status": "not enabled"},
        ],
        "mcp": [],
        "scripts": [
            {"name": "ok.py", "syntax": "ok"},
            {"name": "bad.py", "syntax": "SyntaxError"},
        ],
        "cron": {
            "jobs": [
                {"id": "a", "enabled": True, "last_status": "ok"},
                {"id": "b", "enabled": True, "last_status": "delivery_queued", "queued_delivery_targets": ["push:device"]},
                {"id": "c", "enabled": False, "last_status": None, "unverified_delivery_targets": ["push:device"]},
            ],
            "doctor_findings": True,
        },
        "connectors": {
            "catalog_cache": [{"name": "googledrive", "cached_tools": 105}],
            "observed_last_24h": [
                {"name": "googledrive", "calls": 10, "ok": 9, "non_ok": {"PROVIDER_ERROR": 1}}
            ],
        },
        "packages": {"python": [1, 2, 3], "system": [1], "npm_global_overlay": []},
    }


def test_health_scan_in_daily_report(env, monkeypatch):
    monkeypatch.setenv("SYSTEM_REPORT_HEALTH_SCAN", "1")
    fake = types.SimpleNamespace(collect_all=_fake_scan_report)
    monkeypatch.setattr(src, "_health_scan_module", lambda: fake)
    snap = src.run_daily(DAY, reconcile=False, now=NOW, dry_run=True)
    hs = snap["health_scan"]
    assert hs["toolsets_enabled"] == 1
    assert hs["toolsets_disabled"] == ["kanban"]
    assert hs["binaries_required"] == 2
    assert hs["binaries_on_path"] == 1
    assert hs["binaries_missing"] == ["cargo"]
    assert hs["binaries_optional_missing"] == ["adb"]
    assert hs["install_drift_warning"] is True
    assert hs["skills_enabled"] == 1
    assert hs["skills_disabled"] == 1
    assert hs["plugins_enabled"] == 1
    assert hs["plugins_not_enabled"] == 1
    assert hs["mcp_servers"] == 0
    assert hs["scripts_total"] == 2
    assert hs["script_syntax_failures"] == ["bad.py"]
    assert hs["cron_jobs"] == 3
    assert hs["cron_enabled"] == 2
    assert hs["cron_last_status"] == {"ok": 1, "delivery_queued": 1, "not-run": 1}
    assert hs["cron_unverified_delivery"] == ["c"]
    assert hs["cron_queued_delivery"] == ["b"]
    assert hs["cron_doctor_findings"] is True
    assert hs["connectors_cached"] == [{"name": "googledrive", "cached_tools": 105}]
    assert hs["connectors_observed"] == [
        {"name": "googledrive", "calls": 10, "ok": 9, "non_ok": {"PROVIDER_ERROR": 1}}
    ]
    assert hs["packages"] == {"python": 3, "system": 1, "npm_global_overlay": 0}
    keys = {f["key"] for f in snap["findings"]}
    assert "health_binaries_missing" in keys
    assert "health_scan_errors" in keys
    assert "health_script_syntax" in keys
    assert "health_cron_doctor" in keys
    assert "health_install_drift" in keys
    md = snap["_markdown"]
    assert "**Health scan** — toolsets 1/2" in md
    assert "binaries 1/2 on PATH (missing: cargo)" in md
    assert "skills 1 · plugins 1 enabled/1 off · MCP 0 · scripts 2 (syntax fail 1)" in md
    assert "unverified delivery: c" in md
    assert "connectors cached: googledrive 105" in md
    assert "googledrive 9/10 OK (PROVIDER_ERROR 1)" in md
    anomalies = snap["anomalies"]
    assert any("missing binaries: cargo" in a for a in anomalies)
    assert any("health scan errors" in a for a in anomalies)
    assert any("script syntax failures" in a for a in anomalies)
    assert any("cron doctor findings" in a for a in anomalies)


def test_health_scan_disabled_by_env(env):
    snap = src.run_daily(DAY, reconcile=False, now=NOW, dry_run=True)
    assert snap["health_scan"] == {"disabled": True}
    assert "**Health scan** — disabled" in snap["_markdown"]


def test_health_scan_collect_failure_is_contained(env, monkeypatch):
    monkeypatch.setenv("SYSTEM_REPORT_HEALTH_SCAN", "1")

    def boom():
        raise RuntimeError("scanner missing")

    monkeypatch.setattr(src, "_health_scan_module", boom)
    snap = src.run_daily(DAY, reconcile=False, now=NOW, dry_run=True)
    assert snap["health_scan"]["error"] == "collector failed"
    assert any("health_scan" in e for e in snap.get("collector_errors") or [])
    assert "**Health scan** — collector failed" in snap["_markdown"]
    keys = {f["key"] for f in snap["findings"]}
    assert not any(k.startswith("health_") for k in keys)
