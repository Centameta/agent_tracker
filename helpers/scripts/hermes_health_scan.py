#!/usr/bin/env python3
"""Inventory the active Hermes profile without sending messages or probing remote services."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from importlib.metadata import distributions
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
BINARIES = (
    "hermes", "python3", "dev-python", "uv", "node", "npm", "git", "gh", "jq", "rg",
    "fd", "sqlite3", "rsync", "unzip", "zip", "lsof", "ast-grep", "ctx7", "nix",
    "rustc", "cargo", "wasm-bindgen", "pytest", "pre-commit", "browser-harness",
    "install-agent-tools.sh", "cua-driver", "adb",
)
OPTIONAL_BINARIES = {"cua-driver", "adb"}
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
IDENTIFIER = re.compile(r"[\w.@+/:~-]{1,160}")
TOOLSET_ROW = re.compile(r"^\s*[✓✗~]\s+(enabled|disabled|partial)\s+([\w.-]+)(?:\s|$)")


class ScanError(Exception):
    """A check could not be completed; only sanitized diagnostics are reported."""


def command(*args: str, accepted: tuple[int, ...] = (0,)) -> tuple[str, str, int]:
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, errors="replace", timeout=30,
            env={**os.environ, "NO_COLOR": "1", "COLUMNS": "240"},
        )
    except subprocess.TimeoutExpired as exc:
        raise ScanError(f"{args[0]} timed out") from exc
    except OSError as exc:
        raise ScanError(f"{args[0]} could not start ({type(exc).__name__})") from exc
    if result.returncode not in accepted:
        raise ScanError(f"{args[0]} exited {result.returncode}")
    return ANSI.sub("", result.stdout), ANSI.sub("", result.stderr), result.returncode


def safe_id(value: object) -> str:
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else "(invalid identifier)"


def inventory_json(*args: str) -> list[dict]:
    output, _, _ = command("hermes", *args, "--json")
    rows = json.loads(output)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ScanError("Hermes list returned an unexpected JSON shape")
    return rows


def collect_tools() -> dict:
    stdout, stderr, _ = command("hermes", "tools", "list")
    toolsets = [
        {"name": match[2], "configured": match[1]}
        for line in stdout.splitlines() if (match := TOOLSET_ROW.match(line))
    ]
    if not toolsets:
        raise ScanError("Hermes tools list returned no recognized toolsets")
    return {
        "cli_toolsets": toolsets,
        "install_drift_warning": "install out of sync" in stdout + stderr,
        "binaries": [
            {"name": name, "on_path": shutil.which(name) is not None, "optional": name in OPTIONAL_BINARIES}
            for name in BINARIES
        ],
    }


def collect_skills() -> list[dict]:
    stdout, _, _ = command("hermes", "skills", "list")
    rows = []
    for line in stdout.splitlines():
        if not line.startswith("│"):
            continue
        fields = [cell.strip() for cell in line.strip("│").split("│")]
        if len(fields) == 5 and fields[-1] in {"enabled", "disabled"}:
            name, category, source, _, status = fields
            rows.append({
                "name": safe_id(name), "category": safe_id(category),
                "source": safe_id(source), "configured": status,
            })
    totals = re.search(r"\b(\d+) enabled, (\d+) disabled\b", stdout)
    counts = Counter(row["configured"] for row in rows)
    if not totals or (counts["enabled"], counts["disabled"]) != tuple(map(int, totals.groups())):
        raise ScanError("Hermes skills rows do not match reported totals")
    return rows


def collect_mcp() -> list[dict]:
    return [
        {"name": safe_id(row.get("name")),
         "transport": row["transport"] if row["transport"] in ("http", "stdio") else "unknown",
         "enabled": row["enabled"] is True, "reachability": "not tested"}
        for row in inventory_json("mcp", "list")
    ]


def collect_plugins() -> list[dict]:
    return [
        {"name": safe_id(row.get("name")),
         "status": "not enabled" if row.get("status") == "not enabled" else safe_id(row.get("status")),
         "source": safe_id(row.get("source")), "version": safe_id(row.get("version"))}
        for row in inventory_json("plugins", "list") if not row.get("removed")
    ]


def check_script(path: Path) -> dict:
    row = {
        "name": path.name, "exists": path.is_file(), "executable": os.access(path, os.X_OK),
        "syntax": "not checked",
    }
    if not row["exists"]:
        return row
    if path.suffix == ".py":
        try:
            compile(path.read_bytes(), str(path), "exec")
        except SyntaxError as exc:
            row.update(syntax="invalid", error_line=exc.lineno)
        else:
            row["syntax"] = "ok"
    elif path.suffix == ".sh":
        _, _, rc = command("bash", "-n", str(path), accepted=(0, 1, 2))
        row["syntax"] = "ok" if rc == 0 else "invalid"
    return row


def collect_scripts() -> list[dict]:
    return [
        check_script(path)
        for path in sorted((REPO / "helpers/scripts").iterdir()) if path.suffix in {".py", ".sh"}
    ]


def collect_cron() -> dict:
    jobs = json.loads((HOME / "cron/jobs.json").read_text(encoding="utf-8"))["jobs"]
    _, _, doctor_rc = command("hermes", "cron", "doctor", accepted=(0, 1))
    rows = []
    for job in jobs:
        script = job.get("script")
        row = {
            "id": safe_id(job["id"]), "enabled": job.get("enabled") is True,
            "last_status": safe_id(job.get("last_status") or "not-run"),
            "unverified_delivery_targets": len(job.get("last_delivery_unverified") or []),
            "queued_delivery_targets": len(job.get("last_delivery_queued") or {}),
        }
        if script:
            if not isinstance(script, str) or Path(script).name != script:
                row["script_check"] = {"exists": False, "syntax": "invalid reference"}
            else:
                row["script_check"] = check_script(HOME / "scripts" / script)
        rows.append(row)
    return {"jobs": rows, "doctor_findings": doctor_rc != 0}


def collect_connectors() -> dict:
    catalog = {}
    for path in sorted((HOME / "cache/connectors").rglob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        name, tools = data.get("connector"), data.get("tools")
        if not isinstance(name, str) or not isinstance(tools, list):
            raise ScanError("connector catalog has an unexpected JSON shape")
        catalog[name] = max(len(tools), catalog.get(name, 0))

    ledger = HOME / "state/connector_ledger.db"
    if not ledger.is_file():
        raise ScanError("local connector ledger not found")
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        usage = db.execute(
            "SELECT connector, status, error_code, COUNT(*), MAX(ts_utc) "
            "FROM calls WHERE ts_utc >= ? AND dry_run = 0 "
            "GROUP BY connector, status, error_code ORDER BY connector, status, error_code", (cutoff,),
        ).fetchall()
    observed: dict[str, dict] = {}
    for name, status, error, count, latest in usage:
        row = observed.setdefault(name, {
            "name": safe_id(name), "calls": 0, "ok": 0, "last_call_utc": latest, "non_ok": Counter(),
        })
        row["calls"] += count
        row["last_call_utc"] = max(row["last_call_utc"], latest)
        if status == "OK":
            row["ok"] += count
        else:
            row["non_ok"][safe_id(error or status)] += count
    return {
        "catalog_cache": [{"name": safe_id(name), "cached_tools": count} for name, count in sorted(catalog.items())],
        "observed_last_24h": list(observed.values()),
        "live_auth": "not tested",
    }


def collect_packages() -> dict:
    python = sorted(
        ({"name": safe_id(dist.metadata.get("Name")), "version": safe_id(dist.version)}
         for dist in distributions()), key=lambda row: row["name"].lower(),
    )
    stdout, _, _ = command("dpkg-query", "-W", "-f=${db:Status-Abbrev}\\t${binary:Package}\\t${Version}\\n")
    system = []
    for line in stdout.splitlines():
        status, name, version = line.split("\t")
        if status.startswith("ii"):
            system.append({"name": safe_id(name), "version": safe_id(version)})
    npm = []
    for path in sorted(Path("/usr/local/lib/node_modules").glob("*/package.json")) + sorted(
        Path("/usr/local/lib/node_modules").glob("@*/*/package.json")
    ):
        data = json.loads(path.read_text(encoding="utf-8"))
        npm.append({"name": safe_id(data.get("name")), "version": safe_id(data.get("version"))})
    return {"python": python, "system": system, "npm_global_overlay": npm}


def summarize(report: dict) -> list[str]:
    lines = [f"Hermes health scan — {report['checked_at_utc']} (local checks only)"]
    tools = report.get("tools")
    if tools:
        missing = [row["name"] for row in tools["binaries"] if not row["on_path"] and not row["optional"]]
        lines += [
            f"Toolsets: {sum(t['configured'] == 'enabled' for t in tools['cli_toolsets'])}/{len(tools['cli_toolsets'])} enabled in CLI config.",
            f"Expected binaries missing: {', '.join(missing) or 'none'}.",
        ]
        if tools["install_drift_warning"]:
            lines.append("WARNING: Hermes reports install drift.")
    if "skills" in report:
        counts = Counter(row["configured"] for row in report["skills"])
        lines.append(f"Skills: {counts['enabled']} enabled, {counts['disabled']} disabled.")
    if "plugins" in report:
        counts = Counter(row["status"] for row in report["plugins"])
        lines.append("Plugins: " + (", ".join(f"{n} {status}" for status, n in sorted(counts.items())) or "none") + ".")
    if "mcp" in report:
        lines.append(f"MCP: {len(report['mcp'])} servers configured; no live probes.")
    if "scripts" in report:
        scripts = report["scripts"]
        invalid = [row["name"] for row in scripts if row["syntax"] == "invalid"]
        lines.append(f"Scripts: {len(scripts)} checked; syntax failures: {', '.join(invalid) or 'none'}.")
    if "cron" in report:
        cron = report["cron"]
        unverified = sum(row["unverified_delivery_targets"] > 0 for row in cron["jobs"])
        lines.append(f"Cron: {sum(row['enabled'] for row in cron['jobs'])}/{len(cron['jobs'])} enabled; "
                     f"{unverified} jobs with unverified delivery.")
        results = Counter(row["last_status"] for row in cron["jobs"])
        lines.append("Cron last statuses: " + (", ".join(f"{n} {status}" for status, n in sorted(results.items())) or "none") + ".")
        if cron["doctor_findings"]:
            lines.append("WARNING: Hermes cron doctor reports findings.")
    if "connectors" in report:
        connectors = report["connectors"]
        activity = ", ".join(f"{row['name']} {row['ok']}/{row['calls']} OK" for row in connectors["observed_last_24h"])
        lines.append(f"Connectors: {len(connectors['catalog_cache'])} cached; last 24h: {activity or 'no logged calls'}.")
        for row in connectors["observed_last_24h"]:
            if row["non_ok"]:
                outcomes = ", ".join(f"{n} {code}" for code, n in sorted(row["non_ok"].items()))
                lines.append(f"  {row['name']} non-OK ledger outcomes: {outcomes}.")
    if "packages" in report:
        packages = report["packages"]
        lines.append(f"Packages: {len(packages['python'])} Python (scanner interpreter), "
                     f"{len(packages['system'])} Debian, {len(packages['npm_global_overlay'])} npm overlay.")
    lines.extend(f"CHECK FAILED: {section}: {reason}" for section, reason in report["scan_errors"].items())
    return lines


CHECKS = {
    "tools": collect_tools, "skills": collect_skills, "plugins": collect_plugins,
    "mcp": collect_mcp, "scripts": collect_scripts, "cron": collect_cron,
    "connectors": collect_connectors, "packages": collect_packages,
}


def collect_all() -> dict:
    """Run every local check and return the inventory report (per-check errors are recorded, never raised)."""
    report: dict = {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "python_executable": sys.executable,
        "scan_errors": {},
    }
    for name, check in CHECKS.items():
        try:
            report[name] = check()
        except ScanError as exc:
            report["scan_errors"][name] = str(exc)
        except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
            report["scan_errors"][name] = type(exc).__name__
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the full inventory instead of the summary")
    args = parser.parse_args(argv)
    report = collect_all()
    print(json.dumps(report, indent=2) if args.json else "\n".join(summarize(report)))
    return int(bool(report["scan_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
