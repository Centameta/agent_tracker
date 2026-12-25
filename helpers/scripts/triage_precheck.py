#!/opt/hermes/.venv/bin/python
"""Wake gate for the Kanban board triage cron (job 35318e83e806).

Deterministic and LLM-free: reads the Kanban DB (read-only), the open-PR state
of the two active repos via `gh pr list` (2 calls, gh is already logged in) and
the local `origin/main` heads. The LAST stdout line is JSON:

    {"wakeAgent": false}                      nothing changed -> agent skipped
    {"wakeAgent": true, "reasons": [...]}     the triage agent should run

Wake reasons (any one is enough):
  blocked       a task is in status 'blocked'
  review        a task is in status 'review'
  events        new non-noise task_events rows since the last check (heartbeat /
                worker lifecycle kinds are ignored; failures and card changes wake)
  stale_running a running task whose heartbeat is older than STALE_HEARTBEAT_S
  pr_change     an open PR's signature (number, head sha, draft, review,
                mergeable, checks) differs from the stored baseline — covers a
                new PR, a new commit, and checks turning green or red. GitHub
                checks never wake on their own (no pr_green reason): a red check
                is still a pr_change wake, a green one only wakes with the PR.
  deep          daily deep check due (>= DEEP_INTERVAL_S since the last deep run)

State: /opt/data/state/triage-precheck.json
Log:   /opt/data/hermes_one/logs/triage_precheck.log

Flags:
  --dry-run     compute and print, do not write the state file
  --force-deep  treat the daily deep check as due (manual run)
  --self-test   run the built-in smoke test (temp DB/state, stubbed gh/git)
  --now ISO     freeze now (tests)
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
KANBAN_DB = Path(os.environ.get("KANBAN_DB_PATH", str(HERMES_HOME / "kanban.db")))
STATE_PATH = Path(os.environ.get("TRIAGE_PRECHECK_STATE", str(HERMES_HOME / "state" / "triage-precheck.json")))
LOG_PATH = Path(os.environ.get("TRIAGE_PRECHECK_LOG", str(HERMES_HOME / "hermes_one" / "logs" / "triage_precheck.log")))
WORKSPACE = Path(os.environ.get("TRIAGE_PRECHECK_WORKSPACE", "/workspace"))
ORG = os.environ.get("TRIAGE_PRECHECK_ORG", "Centameta")
REPOS = tuple(r for r in os.environ.get("TRIAGE_PRECHECK_REPOS", "agent_tracker,nixy-edge").split(",") if r)
STALE_HEARTBEAT_S = int(os.environ.get("TRIAGE_PRECHECK_STALE_HEARTBEAT_S", "900"))
DEEP_INTERVAL_S = int(os.environ.get("TRIAGE_PRECHECK_DEEP_INTERVAL_S", str(24 * 3600)))
GH_FIELDS = "number,title,headRefOid,isDraft,reviewDecision,mergeable,statusCheckRollup,updatedAt"
STATE_VERSION = 1
# Task-event kinds that are worker lifecycle noise: they repeat for every run and never
# mean the board needs triage (heartbeats alone were 1496 of ~2900 rows). Failure/outcome
# kinds (worker_result, timed_out, worker_lost, rate_limited, blocked, unblocked,
# completed, review_requested, changes_requested, ...) are NOT noise and still wake.
NOISE_EVENT_KINDS = (
    "heartbeat",
    "worker_bound",
    "owner_admitted",
    "spawned",
    "claimed",
    "respawn_guarded",
    "terminal_worker_reaped",
    "archive_worker_termination",
    "tip_scratch_workspace",
)


# ---------------------------------------------------------------- helpers


def utcnow() -> float:
    return time.time()


def iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def log_line(text: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"{iso(utcnow())} {text}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- state


def fresh_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "last_check_ts": None,
        "events_id": 0,
        "prs": {},
        "git": {},
        "last_deep_ts": None,
    }


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        st = fresh_state()
        if isinstance(data, dict):
            st.update(data)
        return st
    except (OSError, ValueError):
        return fresh_state()


def save_state(path: Path, state: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


# ---------------------------------------------------------------- inputs


def read_board(db_path: Path, now_epoch: float) -> dict[str, Any]:
    """Read-only board snapshot: blocked/review ids, max event id, stale runners."""
    out: dict[str, Any] = {"blocked": [], "review": [], "max_event_id": 0, "stale_running": []}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
    try:
        out["blocked"] = [str(r[0]) for r in con.execute(
            "select id from tasks where status='blocked' order by id")]
        out["review"] = [str(r[0]) for r in con.execute(
            "select id from tasks where status='review' order by id")]
        placeholders = ",".join("?" for _ in NOISE_EVENT_KINDS)
        row = con.execute(
            f"select coalesce(max(id),0) from task_events where kind not in ({placeholders})",
            NOISE_EVENT_KINDS,
        ).fetchone()
        out["max_event_id"] = int(row[0] or 0) if row else 0
        cutoff = int(now_epoch) - STALE_HEARTBEAT_S
        out["stale_running"] = [str(r[0]) for r in con.execute(
            "select id from tasks where status='running' "
            "and (last_heartbeat_at is null or last_heartbeat_at < ?) order by id", (cutoff,))]
    finally:
        con.close()
    return out


def checks_state(rollup: Iterable[dict[str, Any]]) -> str:
    """Collapse a statusCheckRollup list to 'green' | 'fail' | 'pending' | 'none'."""
    states: list[str] = []
    for c in rollup or []:
        if not isinstance(c, dict):
            continue
        status = str(c.get("status") or "").upper()
        conclusion = str(c.get("conclusion") or c.get("state") or "").upper()
        if status and status != "COMPLETED":
            states.append("pending")
        elif conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            states.append("green")
        elif conclusion in ("", "PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED"):
            states.append("pending")
        else:
            states.append("fail")
    if not states:
        return "none"
    if "fail" in states:
        return "fail"
    if "pending" in states:
        return "pending"
    return "green"


def normalize_pr(pr: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": int(pr.get("number") or 0),
        "head": str(pr.get("headRefOid") or ""),
        "draft": bool(pr.get("isDraft")),
        "review": str(pr.get("reviewDecision") or ""),
        "mergeable": str(pr.get("mergeable") or ""),
        "checks": checks_state(pr.get("statusCheckRollup") or []),
        "updated": str(pr.get("updatedAt") or ""),
    }


def gh_open_prs(repo: str) -> list[dict[str, Any]]:
    """Open PR signatures for Centameta/<repo> via `gh pr list` (gh is logged in)."""
    cmd = ["gh", "pr", "list", "-R", f"{ORG}/{repo}", "--state", "open",
           "--limit", "50", "--json", GH_FIELDS]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(err[-1][:200] if err else f"gh exited {proc.returncode}")
    data = json.loads(proc.stdout or "[]")
    prs = [normalize_pr(p) for p in data if isinstance(p, dict)]
    prs.sort(key=lambda p: p["number"])
    return prs


def git_origin_head(repo: str) -> Optional[str]:
    proc = subprocess.run(
        ["git", "-C", str(WORKSPACE / repo), "rev-parse", "origin/main"],
        capture_output=True, text=True, timeout=20)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


# ---------------------------------------------------------------- evaluate


def evaluate(
    board: dict[str, Any],
    prs: dict[str, list[dict[str, Any]]],
    heads: dict[str, Optional[str]],
    state: dict[str, Any],
    now_epoch: float,
    *,
    force_deep: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    reasons: list[str] = []

    if board["blocked"]:
        reasons.append("blocked:" + ",".join(board["blocked"][:5]))
    if board["review"]:
        reasons.append("review:" + ",".join(board["review"][:5]))

    prev_events = int(state.get("events_id") or 0)
    if board["max_event_id"] > prev_events:
        reasons.append(f"events:{prev_events}->{board['max_event_id']}")

    if board["stale_running"]:
        reasons.append("stale_running:" + ",".join(board["stale_running"][:5]))

    prev_prs = state.get("prs") or {}
    merged_prs = dict(prev_prs)
    for repo, items in prs.items():
        old = prev_prs.get(repo) or []
        if items != old:
            # any signature change — new PR, new commit, draft/review/mergeable,
            # or checks turning green/red — wakes once; a steady PR never does.
            reasons.append(f"pr_change:{repo}")
        merged_prs[repo] = items

    last_deep = state.get("last_deep_ts")
    last_deep_epoch = parse_iso(last_deep) if isinstance(last_deep, str) else (int(last_deep) if last_deep else None)
    deep_due = force_deep or not last_deep_epoch or (int(now_epoch) - last_deep_epoch) >= DEEP_INTERVAL_S
    if deep_due:
        reasons.append("deep")

    # de-duplicate while keeping order
    reasons = list(dict.fromkeys(reasons))

    merged_git = dict(state.get("git") or {})
    for repo, head in heads.items():
        if head:
            merged_git[repo] = head

    new_state = {
        "version": STATE_VERSION,
        "last_check_ts": int(now_epoch),
        "events_id": board["max_event_id"],
        "prs": merged_prs,
        "git": merged_git,
        "last_deep_ts": int(now_epoch) if deep_due else last_deep_epoch,
    }
    return reasons, new_state


# ---------------------------------------------------------------- tick


def run_tick(
    now_epoch: Optional[float] = None,
    *,
    db_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
    pr_fetcher: Optional[Callable[[str], list[dict[str, Any]]]] = None,
    git_fetcher: Optional[Callable[[str], Optional[str]]] = None,
    write_state: bool = True,
    force_deep: bool = False,
) -> dict[str, Any]:
    now_epoch = utcnow() if now_epoch is None else float(now_epoch)
    db_path = Path(db_path or KANBAN_DB)
    state_path = Path(state_path or STATE_PATH)
    state = load_state(state_path)

    board = read_board(db_path, now_epoch)

    fetch_prs = pr_fetcher or gh_open_prs
    prs: dict[str, list[dict[str, Any]]] = {}
    pr_errors: list[str] = []
    for repo in REPOS:
        try:
            prs[repo] = fetch_prs(repo)
        except Exception as exc:  # gh down / not logged in -> keep the old baseline
            pr_errors.append(f"{repo}: {exc}")

    fetch_head = git_fetcher or git_origin_head
    heads: dict[str, Optional[str]] = {}
    for repo in REPOS:
        try:
            heads[repo] = fetch_head(repo)
        except Exception:
            heads[repo] = None

    reasons, new_state = evaluate(board, prs, heads, state, now_epoch, force_deep=force_deep)
    if write_state:
        save_state(state_path, new_state)

    result = {
        "ts": iso(now_epoch),
        "wake": bool(reasons),
        "reasons": reasons,
        "board": {"blocked": len(board["blocked"]), "review": len(board["review"]),
                  "events_id": board["max_event_id"], "stale_running": len(board["stale_running"])},
        "pr_errors": pr_errors,
    }
    return result


# ---------------------------------------------------------------- self-test


def self_test() -> int:
    """End-to-end smoke test on a temp DB + temp state, stubbed gh/git."""
    now = 1_800_000_000.0
    failures: list[str] = []
    checks = 0

    def expect(name: str, cond: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(f"{name}{(': ' + detail) if detail else ''}")

    with tempfile.TemporaryDirectory(prefix="triage-precheck-") as td:
        tmp = Path(td)
        db = tmp / "kanban.db"
        state = tmp / "state.json"
        con = sqlite3.connect(db)
        con.executescript(
            "create table tasks (id text primary key, status text not null, last_heartbeat_at integer);"
            "create table task_events (id integer primary key autoincrement, task_id text, kind text, created_at integer);"
        )
        con.execute("insert into task_events (task_id, kind, created_at) values ('t0','created',?)", (int(now),))
        con.commit()

        prs: dict[str, list[dict[str, Any]]] = {r: [] for r in REPOS}
        pr_fail = {"on": False}

        def fake_prs(repo: str) -> list[dict[str, Any]]:
            if pr_fail["on"]:
                raise RuntimeError("gh down")
            return list(prs[repo])

        def fake_git(repo: str) -> Optional[str]:
            return "deadbeef"

        def tick(t: float, write: bool = True, force_deep: bool = False) -> dict[str, Any]:
            return run_tick(t, db_path=db, state_path=state, pr_fetcher=fake_prs,
                            git_fetcher=fake_git, write_state=write, force_deep=force_deep)

        # 1. first ever tick -> baseline + daily deep check
        r = tick(now)
        expect("first tick wakes (deep)", r["wake"] and "deep" in r["reasons"], str(r["reasons"]))
        expect("state file written", state.exists())

        # 2. nothing changed -> silent
        r = tick(now + 600)
        expect("quiet tick does not wake", not r["wake"], str(r["reasons"]))
        expect("quiet tick still updates last_check_ts",
               load_state(state)["last_check_ts"] == int(now + 600))

        # 3. dry-run does not write state
        r = tick(now + 900, write=False)
        expect("dry-run does not write", load_state(state)["last_check_ts"] == int(now + 600))

        # 4. new task_event -> wake
        con.execute("insert into task_events (task_id, kind, created_at) values ('t1','created',?)", (int(now + 700),))
        con.commit()
        r = tick(now + 1200)
        expect("new task_event wakes", r["wake"] and any(x.startswith("events:") for x in r["reasons"]), str(r["reasons"]))
        r = tick(now + 1800)
        expect("event baseline advances", not r["wake"], str(r["reasons"]))

        # 4b. lifecycle noise (heartbeat/claimed/spawned) alone must NOT wake
        for kind in ("heartbeat", "claimed", "spawned", "worker_bound"):
            con.execute("insert into task_events (task_id, kind, created_at) values ('t1',?,?)", (kind, int(now + 1900)))
        con.commit()
        r = tick(now + 2000)
        expect("heartbeat/lifecycle events do not wake", not r["wake"], str(r["reasons"]))
        # 4c. a failure/outcome event still wakes
        con.execute("insert into task_events (task_id, kind, created_at) values ('t1','worker_result',?)", (int(now + 2100),))
        con.commit()
        r = tick(now + 2200)
        expect("worker_result event wakes",
               r["wake"] and any(x.startswith("events:") for x in r["reasons"]), str(r["reasons"]))

        # 5. blocked card -> wake
        con.execute("insert into tasks (id, status, last_heartbeat_at) values ('t_blocked','blocked',null)")
        con.commit()
        r = tick(now + 2400)
        expect("blocked card wakes", r["wake"] and any(x.startswith("blocked:") for x in r["reasons"]), str(r["reasons"]))
        con.execute("update tasks set status='done' where id='t_blocked'")
        con.commit()

        # 6. review card -> wake
        con.execute("insert into tasks (id, status, last_heartbeat_at) values ('t_review','review',null)")
        con.commit()
        r = tick(now + 3000)
        expect("review card wakes", r["wake"] and any(x.startswith("review:") for x in r["reasons"]), str(r["reasons"]))
        con.execute("update tasks set status='done' where id='t_review'")
        con.commit()

        # 7. new PR -> pr_change wake; steady green+unreviewed PR -> silent (no pr_green reason)
        prs[REPOS[0]] = [{"number": 12, "head": "aaa111", "draft": False, "review": "",
                          "mergeable": "MERGEABLE", "checks": "green", "updated": "t"}]
        r = tick(now + 3600)
        expect("new PR wakes via pr_change",
               r["wake"] and any(x.startswith("pr_change:") for x in r["reasons"]), str(r["reasons"]))
        expect("no pr_green reason", not any(x.startswith("pr_green:") for x in r["reasons"]), str(r["reasons"]))
        r = tick(now + 4200)
        expect("steady green unreviewed PR does not wake", not r["wake"], str(r["reasons"]))

        # 7b. checks turn red -> wakes once via pr_change; steady red -> silent
        prs[REPOS[0]][0]["checks"] = "fail"
        r = tick(now + 4500)
        expect("checks turning red wakes",
               r["wake"] and any(x.startswith("pr_change:") for x in r["reasons"]), str(r["reasons"]))
        r = tick(now + 4650)
        expect("steady red PR does not re-wake", not r["wake"], str(r["reasons"]))
        prs[REPOS[0]][0]["checks"] = "green"

        # 8. PR head sha changes -> pr_change wake
        prs[REPOS[0]][0]["head"] = "bbb222"
        r = tick(now + 4800)
        expect("PR head change wakes", r["wake"] and any(x.startswith("pr_change:") for x in r["reasons"]), str(r["reasons"]))

        # 9. running card with stale heartbeat -> wake
        con.execute("insert into tasks (id, status, last_heartbeat_at) values ('t_run','running',?)", (int(now + 4800) - 1200,))
        con.commit()
        r = tick(now + 5400)
        expect("stale running card wakes",
               r["wake"] and any(x.startswith("stale_running:") for x in r["reasons"]), str(r["reasons"]))
        con.execute("update tasks set last_heartbeat_at=? where id='t_run'", (int(now + 5400),))
        con.commit()
        r = tick(now + 6000)
        expect("fresh heartbeat does not wake", not r["wake"], str(r["reasons"]))
        con.execute("delete from tasks where id='t_run'")
        con.commit()

        # 10. gh failure: no PR reasons, no crash, baseline kept
        pr_fail["on"] = True
        r = tick(now + 6600)
        expect("gh failure does not wake or crash", not r["wake"] and r["pr_errors"], str(r))
        pr_fail["on"] = False

        # 11. daily deep check fires after DEEP_INTERVAL_S
        r = tick(now + DEEP_INTERVAL_S + 60)
        expect("daily deep check wakes", r["wake"] and "deep" in r["reasons"], str(r["reasons"]))

        # 12. force_deep
        r = tick(now + DEEP_INTERVAL_S + 120, force_deep=True)
        expect("force_deep wakes", r["wake"] and "deep" in r["reasons"], str(r["reasons"]))
        con.close()

    print(f"self-test: {checks - len(failures)}/{checks} passed")
    for f in failures:
        print(f"FAIL: {f}")
    return 0 if not failures else 1


# ---------------------------------------------------------------- main


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Wake gate for the Kanban board triage cron job.")
    ap.add_argument("--dry-run", action="store_true", help="compute + print, do not write state")
    ap.add_argument("--force-deep", action="store_true", help="treat the daily deep check as due")
    ap.add_argument("--self-test", action="store_true", help="run the built-in smoke test")
    ap.add_argument("--now", default=None, help="freeze now (ISO timestamp, tests)")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    now_epoch = parse_iso(args.now) if args.now else None
    if args.now and now_epoch is None:
        print(f"invalid --now: {args.now}", file=sys.stderr)
        return 2

    try:
        result = run_tick(now_epoch, write_state=not args.dry_run, force_deep=args.force_deep)
    except Exception as exc:  # DB unreadable etc. -> non-zero so the cron run records failed
        log_line(f"triage_precheck status=error error={type(exc).__name__}: {exc}")
        print(f"triage_precheck error: {exc}", file=sys.stderr)
        return 3

    wake_payload = {"wakeAgent": True, "reasons": result["reasons"]} if result["wake"] else {"wakeAgent": False}
    log_line(
        "triage_precheck status=ok mode=" + ("dry-run" if args.dry_run else "gate")
        + f" wake={str(result['wake']).lower()} reasons={','.join(result['reasons']) or '-'}"
        + f" blocked={result['board']['blocked']} review={result['board']['review']}"
        + f" events_id={result['board']['events_id']} stale_running={result['board']['stale_running']}"
        + (f" pr_errors={'|'.join(result['pr_errors'])}" if result["pr_errors"] else "")
    )
    print(json.dumps(wake_payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
