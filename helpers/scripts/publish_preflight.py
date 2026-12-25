#!/opt/hermes/.venv/bin/python
"""No-agent pre-flight publisher.

Runs preflight-check.sh, formats the markdown report from its facts, and
uploads it to Google Drive `Hermes/kanban-reports/<YYYY-MM-DD>/preflight-check.md`
via the existing Hermes Google Drive connector. No LLM run required.

Exit codes: 0 ok, 2 auth/connection error or delta publish failure after retry,
3 other error, 75 rate limited.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

os.environ.setdefault("HERMES_HOME", "/opt/data")
sys.path.insert(0, "/opt/hermes")
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from tools.connectors.dispatch import dispatch_connector_call  # noqa: E402

import quota_guard  # noqa: E402
import report_delta  # noqa: E402
from drive_common import (  # noqa: E402
    ApiCounter,
    RunLock,
    classify_error,
    is_retryable_5xx,
    retry_backoff_delay,
)

PREFLIGHT_JOB_ID = os.environ.get("PREFLIGHT_JOB_ID", "327779e2fa11")
# High priority: pre-flight publishes are critical calls, never shed at SOFT_STOP.
counter = ApiCounter(job_id=PREFLIGHT_JOB_ID, priority="high", caller_type="script")
PREFLIGHT_LOCK = Path(os.environ.get("PREFLIGHT_PUBLISH_LOCK", "/opt/data/state/preflight-publish.lock"))

REPORTS_FOLDER_ID = os.environ.get("PREFLIGHT_REPORTS_FOLDER_ID", "1aZ3ZrXObelZ6QWtTzoHynNozQ058Wufc")
LOG_FILE = Path(os.environ.get("PREFLIGHT_PUBLISH_LOG", "/opt/data/hermes_one/logs/preflight_publish.log"))
PREFLIGHT_SCRIPT = SCRIPT_DIR / "preflight-check.sh"
# One delta-only retry after the main kanban-reports preflight-check.md is uploaded+verified.
DELTA_RETRY_DELAY_S = float(os.environ.get("PREFLIGHT_DELTA_RETRY_DELAY_S", "3"))


class ConnectorError(Exception):
    def __init__(self, message: str, code: str = "CONNECTOR_ERROR"):
        super().__init__(message)
        self.code = code
        self.message = message


def _redact(text: object) -> str:
    s = str(text or "")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", s)
    s = re.sub(r"\b(sk-[A-Za-z0-9_-]{8,}|oc_[A-Za-z0-9_-]{8,}|cb_[A-Za-z0-9_-]{8,}|tl-[A-Za-z0-9]{16,})\b", "<redacted>", s)
    return " ".join(s.split())


def call_tool(name: str, arguments: dict) -> dict:
    """Dispatch one Drive connector call, gated and recorded by quota_guard.

    Every outbound attempt is recorded in the shared UTC ledger (including
    retries and failures); 502/503/504 get a bounded wrapper retry. Raises
    quota_guard.QuotaBlocked when the circuit is open or soft-stopped.
    """
    parts = name.split("__")
    connector = parts[1] if name.startswith("connectors__") and len(parts) >= 3 else "googledrive"
    short_op = parts[-1] if name.startswith("connectors__") else name.split(".")[-1]
    job_id = getattr(counter, "job_id", PREFLIGHT_JOB_ID)
    priority = getattr(counter, "priority", "high")
    caller_type = getattr(counter, "caller_type", "script")
    dry_run = bool(getattr(counter, "dry_run", False))
    max_retries = quota_guard.max_5xx_retries()
    attempt = 0
    while True:
        gate = quota_guard.check(connector, job_id, priority, op=short_op, dry_run=dry_run, caller_type=caller_type)
        if not gate.allowed:
            raise quota_guard.QuotaBlocked(
                gate.decision,
                gate.reason,
                day_count=gate.calls_today,
                open_until_utc=gate.open_until_utc,
                connector=connector,
            )
        if gate.warning:
            counter.quota_warnings += 1
            print(
                f"QUOTA_WARN connector={connector} calls_today={gate.calls_today}/{gate.daily_limit} "
                f"warn_threshold={gate.warn_threshold} job_id={job_id}",
                file=sys.stderr,
            )
        started = time.monotonic()
        failure = None
        data = None
        payload = None
        try:
            raw = dispatch_connector_call(name, arguments, f"preflight-publish-{uuid.uuid4().hex[:12]}")
        except Exception as exc:  # noqa: BLE001
            failure = ("CONNECTOR_ERROR", _redact(exc), None)
            raw = None
        if failure is None:
            try:
                payload = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:  # noqa: BLE001
                failure = ("BAD_RESPONSE", "connector returned non-JSON response", None)
            if failure is None and not isinstance(payload, dict):
                failure = ("BAD_RESPONSE", "connector returned unexpected payload", None)
            if failure is None:
                err = payload.get("error")
                if err:
                    msg = err.get("message") if isinstance(err, dict) else err
                    code = str(err.get("code") or "API_ERROR") if isinstance(err, dict) else "API_ERROR"
                    req = err.get("request_id") if isinstance(err, dict) else None
                    failure = (code, _redact(msg), req)
                else:
                    resp = payload.get("response")
                    if isinstance(resp, dict):
                        if resp.get("successful") is False:
                            e = resp.get("error") or {}
                            msg = e.get("message") if isinstance(e, dict) else e
                            code = str(e.get("code") or "API_ERROR") if isinstance(e, dict) else "API_ERROR"
                            req = e.get("request_id") if isinstance(e, dict) else None
                            failure = (code, _redact(msg), req)
                        else:
                            data = resp.get("data") if "data" in resp else resp
                    else:
                        data = payload
        latency_ms = int((time.monotonic() - started) * 1000)
        if failure is None:
            counter.note(short_op, ok=True)
            quota_guard.record(
                connector=connector, op=short_op, status="OK", job_id=job_id, caller_type=caller_type,
                request_id=(payload.get("request_id") if isinstance(payload, dict) else None),
                latency_ms=latency_ms, retry_count=attempt, dry_run=dry_run,
            )
            return data
        code, message, req_id = failure
        status, error_code = classify_error(code, message)
        counter.note(short_op, ok=False)
        rec = quota_guard.record(
            connector=connector, op=short_op, status=status, error_code=error_code, job_id=job_id,
            caller_type=caller_type, request_id=req_id, latency_ms=latency_ms,
            retry_count=attempt, dry_run=dry_run,
        )
        if rec.alert:
            counter.quota_alerts += 1
        if is_retryable_5xx(code, message) and attempt < max_retries:
            time.sleep(retry_backoff_delay(attempt + 1))
            attempt += 1
            continue
        raise ConnectorError(message, code)


def is_rate_limit(exc: ConnectorError) -> bool:
    t = f"{exc.code} {exc.message}".lower()
    return "429" in t or "rate limit" in t or "rate_limit" in t


def find_folder(parent_id: str, name: str) -> str | None:
    data = call_tool("connectors__googledrive__FIND_FILE", {
        "folder_id": parent_id,
        "q": f"name = '{name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
        "fields": "files(id,name,mimeType,parents,modifiedTime)",
        "pageSize": 10,
    })
    files = data.get("files") if isinstance(data, dict) else None
    if files:
        return files[0].get("id")
    return None


def find_file(folder_id: str, name: str) -> dict | None:
    data = call_tool("connectors__googledrive__FIND_FILE", {
        "folder_id": folder_id,
        "q": f"name = '{name}' and trashed = false",
        "fields": "files(id,name,mimeType,parents,modifiedTime,size,md5Checksum)",
        "pageSize": 10,
    })
    files = data.get("files") if isinstance(data, dict) else None
    if files:
        return files[0]
    return None


def create_folder(parent_id: str, name: str) -> str:
    data = call_tool("connectors__googledrive__CREATE_FOLDER", {"name": name, "parent_id": parent_id})
    fid = None
    if isinstance(data, dict):
        fid = data.get("id") or (data.get("folder") or {}).get("id") if isinstance(data.get("folder"), dict) else data.get("id")
    if not fid:
        # fall back to lookup after creation
        fid = find_folder(parent_id, name)
    if not fid:
        raise ConnectorError(f"folder {name!r} created but id not found", "FOLDER_ID_MISSING")
    return fid


def upload_file(folder_id: str, name: str, content: str) -> tuple[str, str]:
    """Create or update `name` in `folder_id`; returns (file_id, action)."""
    existing = find_file(folder_id, name)
    if existing and existing.get("id"):
        call_tool("connectors__googledrive__EDIT_FILE", {
            "file_id": existing["id"],
            "content": content,
            "mime_type": "text/markdown",
        })
        return existing["id"], "updated"
    data = call_tool("connectors__googledrive__CREATE_FILE_FROM_TEXT", {
        "file_name": name,
        "mime_type": "text/markdown",
        "parent_id": folder_id,
        "text_content": content,
    })
    fid = None
    if isinstance(data, dict):
        fid = data.get("id")
        if not fid and isinstance(data.get("file"), dict):
            fid = data["file"].get("id")
    if not fid:
        found = find_file(folder_id, name)
        fid = found.get("id") if found else None
    if not fid:
        raise ConnectorError(f"upload of {name} returned no file id", "UPLOAD_FAILED")
    return fid, "created"


def parse_preflight(text: str) -> dict:
    facts: dict = {"providers": {}, "raw": text}
    m = re.search(r"^- timestamp_utc:\s*(\S+)", text, re.M)
    facts["timestamp"] = m.group(1) if m else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    m = re.search(r"^- date_utc:\s*(\S+)", text, re.M)
    facts["date"] = m.group(1) if m else facts["timestamp"][:10]

    # provider sections
    sections = re.split(r"^### ", text, flags=re.M)[1:]
    for sec in sections:
        label = sec.splitlines()[0].strip()
        chat = re.search(r"^- chat \([^)]*\):\s*HTTP\s*(\d+)\s*\|\s*(\d+)\s*ms\s*\|\s*([^|]+)\|\s*(.*)$", sec, re.M)
        models = re.search(r"^- models:\s*HTTP\s*(\d+)\s*\|\s*(\d+)\s*ms\s*\|\s*([^|]+)\|\s*(.*)$", sec, re.M)
        if chat:
            facts["providers"][label] = {
                "chat_code": chat.group(1),
                "chat_ms": chat.group(2),
                "chat_class": chat.group(3).strip(),
                "chat_snip": chat.group(4).strip(),
                "models_code": models.group(1) if models else "",
                "models_ms": models.group(2) if models else "",
                "models_class": models.group(3).strip() if models else "",
                "models_snip": models.group(4).strip() if models else "",
            }

    # fallback chain
    m = re.search(r"^## Fallback chain.*$((?:\n.*)*?)(?=^## |\Z)", text, re.M)
    fb = m.group(1) if m else ""
    facts["fallback_entries"] = len(re.findall(r"^\s+\d+\.\s+", fb, re.M))
    facts["fallback_raw"] = fb.strip()

    # gateway
    m = re.search(r"^## Gateway status.*$((?:\n.*)*?)(?=^## |\Z)", text, re.M)
    gw = m.group(1) if m else ""
    facts["gateway_raw"] = gw.strip()
    facts["gateway_running"] = bool(re.search(r"\brunning\b|\bactive\b|pid\s*[=:]?\s*\d+", gw, re.I))
    pid = re.search(r"pid\s*[=:]?\s*(\d+)", gw, re.I)
    facts["gateway_pid"] = pid.group(1) if pid else ""

    # repo
    m = re.search(r"^- branch:\s*(\S+)", text, re.M)
    facts["branch"] = m.group(1) if m else ""
    m = re.search(r"^- head_short:\s*(\S+)", text, re.M)
    facts["head"] = m.group(1) if m else ""
    m = re.search(r"^- worktree:\s*(\S+)(?:\s*\((\d+)\s+changed)", text, re.M)
    facts["worktree"] = m.group(1) if m else ""
    facts["dirty_count"] = int(m.group(2)) if (m and m.group(2)) else 0
    return facts


def provider_row(facts: dict, label: str, model_label: str) -> tuple[str, str, str]:
    p = facts["providers"].get(label)
    if not p:
        return "FAIL", "no probe output", "script probe missing"
    code = p["chat_code"]
    if code in ("200", "201"):
        status = "PASS"
    elif code == "429":
        status = "WARN"
    else:
        status = "FAIL"
    detail = f"`HTTP {code}`, `{p['chat_ms']} ms`"
    if p.get("models_code"):
        detail += f" (`/models` `HTTP {p['models_code']}`, {p['models_ms']} ms)"
    snip = (p.get("chat_snip") or "").strip()
    action = "`none`"
    if status != "PASS":
        msg = snip or p.get("chat_class") or "error"
        action = f"`{msg[:90]}`"
    elif snip and snip.lower() not in ("ok",) and "ok;" not in snip.lower():
        detail += f" — {snip[:80]}"
    return status, detail, action


def build_report(facts: dict, drive_status: str, drive_detail: str, drive_action: str) -> str:
    rows = []
    s, d, a = provider_row(facts, "CoralBricks (primary)", "deepseek-v4.1-flash-value")
    rows.append((f"CoralBricks (`deepseek-v4.1-flash-value`)", s, d, a))
    s, d, a = provider_row(facts, "OpenCode Zen (fallback)", "deepseek-v4.1-flash-free")
    rows.append((f"OpenCode Zen (`deepseek-v4.1-flash-free`)", s, d, a))

    n = facts.get("fallback_entries", 0)
    if n >= 2:
        fb_status, fb_detail, fb_action = "PASS", f"Primary + {n - 1} fallback(s) active ({n} entries)", "`none`"
    elif n == 1:
        fb_status, fb_detail, fb_action = "WARN", f"Only 1 entry ({n} entry)", "`add fallback entry`"
    else:
        fb_status, fb_detail, fb_action = "FAIL", "Fallback chain empty or unreadable", "`check hermes fallback list`"
    rows.append(("Fallback Chain (`hermes fallback list`)", fb_status, fb_detail, fb_action))

    if facts.get("gateway_running"):
        pid = facts.get("gateway_pid") or ""
        gw_detail = f"Running, PID {pid}" if pid else "Running"
        rows.append(("Gateway Service", "PASS", gw_detail, "`none`"))
    else:
        rows.append(("Gateway Service", "FAIL", "Not running", "`hermes gateway status`"))

    rows.append(("Google Drive Write Access", drive_status, drive_detail, drive_action))

    branch, head, wt = facts.get("branch"), facts.get("head"), facts.get("worktree")
    if branch and head:
        if wt == "clean":
            repo_status, repo_action = "PASS", "`none`"
        else:
            repo_status = "WARN"
            repo_action = f"`{facts.get('dirty_count', 0)} uncommitted paths`"
        rows.append((f"Repo (`/workspace/nixy-edge`)", repo_status,
                     f"`{branch} @ {head}`, `{wt or 'unknown'}`", repo_action))
    else:
        rows.append(("Repo (`/workspace/nixy-edge`)", "FAIL", "missing or unreadable", "`check repo path`"))

    statuses = [r[1] for r in rows]
    overall = "FAIL" if "FAIL" in statuses else ("WARN" if "WARN" in statuses else "PASS")

    lines = [
        f"# Pre-Flight Check — {facts['date']}",
        f"- **Timestamp:** `{facts['timestamp']}`",
        f"- **Overall Status:** `{overall}`",
        "",
        "| Check | Status | Latency / Details | Action |",
        "|---|---|---|---|",
    ]
    for name, status, detail, action in rows:
        lines.append(f"| {name} | `{status}` | {detail} | {action} |")
    return "\n".join(lines) + "\n"


def log(line: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:  # size-based rotation (2 MB x 5 gzip backups)
            import rotate_logs

            rotate_logs.maybe_rotate(LOG_FILE)
        except Exception:
            pass
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print report, skip Drive upload")
    ap.add_argument("--script", default=str(PREFLIGHT_SCRIPT))
    args = ap.parse_args(argv)

    started = time.monotonic()
    if not args.dry_run:
        # Daily sweep: rotate every Hermes helper log (2 MB x 5 gzip backups).
        # Best-effort, lock-protected, never raises; no extra cron job needed.
        try:
            import rotate_logs

            rotate_logs.rotate_all()
        except Exception:
            pass
    lock = RunLock(PREFLIGHT_LOCK, stale_min=25)
    if not lock.acquire():
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        print("preflight-publish: another run holds the lock; exiting cleanly (status=locked)")
        log(f"{ts} status=locked api_calls={{}} api_total=0 api_errors=0 duration_ms=0")
        return 0
    try:
        return _run(args, started)
    finally:
        lock.release()


def _api_counts() -> str:
    return json.dumps(dict(sorted(counter.ops.items())), separators=(",", ":"))


def _run(args: argparse.Namespace, started: float) -> int:
    try:
        proc = subprocess.run(["bash", args.script], capture_output=True, text=True, timeout=240)
        out = proc.stdout or ""
        if proc.returncode != 0 and not out.strip():
            raise RuntimeError(f"preflight script failed (rc={proc.returncode}): {proc.stderr[:200]}")
    except Exception as exc:  # noqa: BLE001
        print(f"error running preflight script: {_redact(exc)}", file=sys.stderr)
        log(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} status=error error=script_failed api_calls={_api_counts()} api_total={counter.total} api_errors={counter.errors}")
        return 3

    facts = parse_preflight(out)
    if args.dry_run:
        print(build_report(facts, "PASS", "dry run (not uploaded)", "`none`"))
        return 0

    drive_status, drive_detail, drive_action = "FAIL", "not uploaded", "`upload failed`"
    fid = None
    action = None
    delta_failed = False
    try:
        date_folder = find_folder(REPORTS_FOLDER_ID, facts["date"])
        if not date_folder:
            date_folder = create_folder(REPORTS_FOLDER_ID, facts["date"])
        report = build_report(facts, "PASS", "Created/updated report", "`none`")
        fid, action = upload_file(date_folder, "preflight-check.md", report)
        # Readback verification
        check = find_file(date_folder, "preflight-check.md")
        if not check or check.get("id") != fid:
            raise ConnectorError("readback FIND_FILE did not return uploaded report", "VERIFY_FAILED")
        drive_status = "PASS"
        drive_detail = f"{'Updated' if action == 'updated' else 'Created'} `preflight-check.md` in `{facts['date']}/`"
        drive_action = "`none`"
        # Publish into Hermes/reports/preflight/ (report + delta vs previous pre-flight).
        # Delta-only retry: the main kanban-reports/<date>/preflight-check.md is already
        # uploaded and verified above; only the report_delta publish is retried once.
        delta_failed = False
        pub = None
        pub_error: Optional[Exception] = None
        for attempt in (1, 2):
            try:
                pub = report_delta.publish_report("preflight", facts["date"], report)
                pub_error = None
                break
            except Exception as pub_exc:  # noqa: BLE001
                pub_error = pub_exc
                if attempt == 1:
                    time.sleep(DELTA_RETRY_DELAY_S)
        if pub_error is not None:
            delta_failed = True
            log(
                f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} status=delta_publish_failed "
                f"attempts=2 error={_redact(pub_error)[:160]}"
            )
        else:
            drive_detail += f" · reports/preflight delta baseline {pub.get('baseline') or 'none'}"
        # The upload response already confirms the file id; the readback above
        # confirms placement (folder + name). A second upload + readback pass
        # only rewrote the cosmetic Drive-status row and added a redundant call,
        # so it is removed: one write + one readback per run.
    except quota_guard.QuotaBlocked as exc:
        # Non-storm skip: circuit open (or soft stop). Zero outbound calls, exit 0.
        print(f"preflight-publish: {exc.decision} (quota guard) reason={_redact(exc.reason)}")
        log(
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} status={exc.decision} "
            f"reason={_redact(exc.reason)} api_calls={_api_counts()} api_total={counter.total} "
            f"api_errors={counter.errors}"
        )
        return 0
    except ConnectorError as exc:
        report = build_report(facts, "FAIL", _redact(exc.message)[:120], f"`{exc.code}`")
        print(report, end="")
        log(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} status=error error={exc.code}: {_redact(exc.message)[:200]} api_calls={_api_counts()} api_total={counter.total} api_errors={counter.errors}")
        return 75 if is_rate_limit(exc) else 2

    duration_ms = round((time.monotonic() - started) * 1000)
    print(report, end="")
    final_status = "delta_publish_failed" if delta_failed else "ok"
    log(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} date={facts['date']} status={final_status} "
        f"file_id={fid} action={action} duration_ms={duration_ms} "
        f"api_calls={_api_counts()} api_total={counter.total} api_errors={counter.errors}")
    # A failed delta publish after the retry is a real failure: exit non-zero so
    # cron_incidents records it instead of logging status=ok.
    return 2 if delta_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
