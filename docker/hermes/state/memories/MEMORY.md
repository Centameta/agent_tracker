gh is logged in as ilhangrn via /opt/data/.config/gh/hosts.yml — no GH_TOKEN export needed per call.
§
Approvals: mode=off; cron_mode/single_query_mode/unattended_mode=approve; approvals.deny blocks force-push, gh repo/release delete, curl|sh, and hermes config set/unset.
§
Container hermes v1.0.8 (rustc 1.98.1 + 1.95.0, nix 2.20.6): fd, uv, wasm-bindgen 0.2.130, ast-grep 0.51.3 (invoke `ast-grep`; `sg` is util-linux), osv-scanner, betterleaks, rsync/unzip/zip/lsof/ctx7 on PATH; TMPDIR=/opt/data/cache/scratch; healthcheck /api/health; live inventory = `python3 /opt/data/scripts/hermes_health_scan.py`; venv drift warning gone.
§
Skills live in /opt/data/skills — a plain directory, not a git repo, so SKILL.md edits cannot be committed; only /workspace/agent_tracker files (helpers/scripts, helpers/hooks, README, wrappers.json) go into commits.
§
Google Drive: every file the agent creates must live inside Hermes/ (id 1luuM3TG75ibDnQhHmGDrp_834IBmZELq) — reference docs/READMEs in Hermes/reference/ (1t045uEHxCgYpbMnK0wEKqQS4kZ38g9x0), JSONL logs in Hermes/logs/ (1XOCZfETxuNbl2e0npllckBGmE5UPzxij) — never at the Drive top level. Rule enforced in SOUL.md and pre_llm_harness.py; logged in decisions.jsonl (t_992e3940).
§
/opt/data/scripts is a symlink to /workspace/agent_tracker/helpers/scripts, so merging to agent_tracker main updates live cron scripts immediately. agent_tracker tests run via /opt/dev-venv/bin/python -m pytest helpers/scripts/tests -q (Hermes venv lacks pytest; if .git/hooks/pre-commit fails with 'No module named pre_commit', run pre-commit install). betterleaks directory scan: `betterleaks dir --no-banner --redact --exit-code 1 <dir>` (exit 0 clean).