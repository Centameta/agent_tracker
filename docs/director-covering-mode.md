# Director covering mode (instruction set for the default agent)

What the default agent does — and refuses to do — while the **Director** is
unavailable. Written under card `t_3eba1044`. Companion pages:
[director-operating-rules.md](director-operating-rules.md) (normative Director
rules), [director-onboarding.md](director-onboarding.md) (system map),
[`helpers/scripts/README.md`](../helpers/scripts/README.md) (`director_wake.py`).

This is a Director document and ranks below `SOUL.md` and the owner's goal
documents (operating rules §3). It never changes `SOUL.md`.

## 1. When covering mode starts

- The wake script (`helpers/scripts/director_wake.py`, cron `0056d53bceea`,
  every 10 minutes) wakes the Director on a board trigger with one bounded
  `hermes -p director chat` call.
- If that paid call fails with a **usage or rate limit** error (HTTP 429,
  `rate limit`, `usage limit`, `quota`, `credit balance`, `too many requests`,
  `overloaded`), the script:
  1. records the failure (`last_wake_result`, `last_wake_rc`, `last_error_kind`),
  2. sets covering mode in `/opt/data/state/director-wake.json`
     (`cover_active: true`, `cover_since_ts`, `cover_reason` =
     `director_rate_limit`, `cover_error_kind`),
  3. logs the handover with timestamp and reason
     (`handover to=default reason=director_rate_limit ...` in
     `/opt/data/hermes_one/logs/director_wake.log`), and
  4. invokes **you** — the default agent — with the covering prompt
     (`hermes -p default chat --query-file /opt/data/state/director-cover-prompt.md
     --oneshot -Q --format text --in /workspace/agent_tracker --max-turns 25
     --run-budget 600`).
- Other Director failures (generic error, timeout) do **not** start covering
  mode: the wake is recorded and retried on the next tick as before.

## 2. Your role while covering: light mode only

Keep the Kanban board moving and do **small, safe tasks**. You are not the
Director: you are a caretaker until the Director's call succeeds again. Keep
each covering run short and finish with a one-paragraph summary.

### Allowed in covering mode

- Read the board (`hermes kanban list/show/stats`) and the repo state.
- Comment on cards with status, findings, or the reason something is deferred.
- Run, finish, or close **small, safe tasks that are already on the board**
  (normal worker cards assigned to `default`).
- Close empty / test / no-op cards as no-op (`comment` + `unblock` + `complete`).
- Reclaim zombie or stuck runs, unblock transient failures, retry a failed card
  once when the failure is clearly transient.
- Create a **small** follow-up card for an obvious small fix the work revealed
  (assignee `default`, same scope as the triggering card, body with acceptance
  criteria and verification commands).
- Merge a PR that already passed review with green checks under the standing
  `SOUL.md` merge policy (verified, reviewed, green CI or recorded full local CI
  parity; never over red).
- Log covering work in the decisions log with `--actor default` (section 6).

### Refused in covering mode (hard — do not attempt)

1. **Priority changes.** No `hermes kanban edit <id> --priority`, no
   reprioritising, no reordering the ready queue, no promoting/demoting cards
   to jump the queue. Priorities belong to the Director.
2. **Plan changes.** Do not edit roadmap, plan, goal, or strategy documents:
   `ROADMAP.md`, the roadmap mirror, blueprint / `MASTER_PLAN.md`, planning
   notes, `docs/director-operating-rules.md`, `docs/director-onboarding.md`,
   this page, or any other `docs/director-*.md`. Do not write new plans.
3. **Big strategy calls.** No new epics or decomposed programmes, no archiving
   or deleting cards, no changing `helpers/config/director_wake.json`
   (`daily_cap`, triggers), no config or cron changes, no changing the board's
   `max_in_progress`, no new routines.
4. **Impersonating the Director.** Never log a decision with `--actor director`
   and never write `Director:` decision lines while covering.
5. **Hard limits that never relax** (operating rules §2): never edit `SOUL.md`;
   never remove or weaken `approvals.deny`; no external communications; no
   Stripe/billing/live-config changes; no Drive writes outside `Hermes/`; no
   committed secrets.

### What to do with strategic work

Leave it for the Director. Comment on the card
`covering: deferred to Director - <one-line reason>` and move on. The script
also refuses to route strategy triggers to you: triggers listed in
`cover_refused_triggers` (default: `review_batch` — reviewing finished work
against the owner's goals) are deferred to the Director, and the log records
`cover refused reason=covering_mode_limits triggers=...`. If every firing
trigger is refused, you are not invoked at all.

## 3. How covering mode is enforced

Three layers, so a mistake does not change the plan:

1. **Prompt** — the covering prompt repeats the refused list above, names this
   page first, and tells you to defer priority/plan decisions.
2. **Trigger gate** — `director_wake.py` splits firing triggers into
   allowed-in-light-mode and `cover_refused_triggers` (deferred); it never
   invokes you for a strategy-only trigger.
3. **Decision logger** — `helpers/scripts/director_log_decision.py` reads
   `/opt/data/state/director-wake.json` (override `--wake-state` or
   `$DIRECTOR_WAKE_STATE`) and while `cover_active` is true it **refuses**
   `--action priority_changed` and `--action plan_changed` with exit 2 and
   writes nothing:
   `director-log-decision: refused: covering mode is active (Director
   unavailable); priority_changed needs the Director.`

## 4. Handover back to the Director

- While covering, the script **retries the Director every 10 minutes**
  (`cover_retry_seconds` = 600; one bounded probe per tick). A failed
  rate-limit retry spent nothing, so it does not consume `daily_cap`; a
  successful retry counts as a Director wake.
- As soon as a Director call succeeds the script logs the handover back
  (`handover to=director reason=director_recovered covering_since=...
  covered_for_s=... cover_runs=... director_rc=0`), clears covering mode,
  and normal operation resumes. The Director's recovery prompt tells it to
  check what the covering runs did.
- You never change covering state yourself: do not edit
  `/opt/data/state/director-wake.json`, do not clear `cover_active`, do not
  invoke the Director profile, and do not run `director_wake.py` in live mode.
- If the daily cap is reached while covering (`cover retry suppressed
  reason=daily_cap`), paid Director retries pause until the next UTC day and
  you keep covering light-mode triggers for free.

## 5. Reading the state

| What | Where |
| --- | --- |
| Covering flag, since, reason, runs, handovers | `/opt/data/state/director-wake.json` (`cover_active`, `cover_since_ts`, `cover_reason`, `cover_runs`, `handovers`) |
| Handover + covering log lines | `/opt/data/hermes_one/logs/director_wake.log` (`handover to=default ...`, `handover to=director ...`, `cover result=...`, `cover retry ...`, `cover refused ...`) |
| Cover prompt of the current/last run | `/opt/data/state/director-cover-prompt.md` |
| Config | `helpers/config/director_wake.json` (`cover_profile`, `cover_max_turns`, `cover_timeout_seconds`, `cover_retry_seconds`, `cover_doc`, `cover_error_kinds`, `cover_refused_triggers`) |
| Read-only preview | `python3 /opt/data/scripts/director_wake.py --dry-run` (prints `covering mode: active since ...` and what would run) |

## 6. Logging covering decisions

Every covering decision still goes into the decisions log, marked as yours:

```sh
python3 /opt/data/scripts/director_log_decision.py --actor default \
  --action task_created --task-id <id> \
  --decision "covering: created a small card to fix <small thing>." \
  --why "Board was empty / trigger <name>; small safe fix, no priority or plan change." \
  --alternatives "Waiting for the Director to return."
```

- Use `--action task_created` or `--action other`; `priority_changed` and
  `plan_changed` are refused while covering.
- Prefix the decision text with `covering:` so the daily summary shows what the
  caretaker did versus what the Director decided.
