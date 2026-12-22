#!/usr/bin/env python3
"""Deterministic pre_llm_call harness for Hermes Agent (stdlib only).

Always injects live environment facts and core policy reminders on every turn
(no keyword gating, no stale version cache).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

MEM_DIR = Path("/opt/data/memories")
CONFIG_FILE = Path("/opt/data/config.yaml")
# Hermes's documented defaults (used only if unset in config.yaml).
DEFAULT_MEM_LIMIT = 2200
DEFAULT_USER_LIMIT = 1375

REQUIRED_TOOLS = [
    "fd", "ast-grep", "uv", "osv-scanner", "betterleaks",
    "cargo", "rustc", "rustup", "mkdocs", "nix",
    "wasm-bindgen", "wasm-pack", "wasm-opt", "trunk",
    "arm-none-eabi-gcc", "ngspice",
]


def _run(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _live_versions() -> tuple[str, str, str]:
    rustc_out = _run(["rustc", "--version"])
    parts = rustc_out.split()
    rustc_ver = parts[1] if len(parts) >= 2 else "unavailable"

    tc_out = _run(["rustup", "toolchain", "list"])
    toolchains = [ln.split("-", 1)[0].strip() for ln in tc_out.splitlines() if ln.strip()]
    tc_str = ",".join(toolchains) if toolchains else "none"

    nix_out = _run(["nix", "--version"])
    nix_ver = nix_out.split()[-1] if nix_out else "unavailable"

    return rustc_ver, tc_str, nix_ver


def _yaml_section_int(text: str, section: str, key: str) -> int | None:
    in_section = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw[0].isspace():
            if in_section:
                break
            m_sec = re.match(rf"^{re.escape(section)}\s*:([^#]*)", raw)
            if m_sec:
                m_in = re.search(rf"\b{re.escape(key)}\s*:\s*['\"]?(\d+)", m_sec.group(1))
                if m_in:
                    return int(m_in.group(1))
                in_section = True
            continue
        if in_section:
            m = re.match(rf"^[ \t]+{re.escape(key)}\s*:\s*['\"]?(\d+)['\"]?(?:\s|$|#|,|\}})", raw)
            if m:
                return int(m.group(1))
    return None


def _mem_summary() -> str:
    try:
        mem_len = len((MEM_DIR / "MEMORY.md").read_text(encoding="utf-8", errors="replace"))
        usr_len = len((MEM_DIR / "USER.md").read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return f"unreadable ({exc})"

    try:
        cfg_text = CONFIG_FILE.read_text(encoding="utf-8", errors="replace")
        cfg_ok = True
    except Exception:
        cfg_text = ""
        cfg_ok = False

    mem_cfg = _yaml_section_int(cfg_text, "memory", "memory_char_limit") if cfg_ok else None
    usr_cfg = _yaml_section_int(cfg_text, "memory", "user_char_limit") if cfg_ok else None
    mem_lim = mem_cfg if mem_cfg is not None else DEFAULT_MEM_LIMIT
    usr_lim = usr_cfg if usr_cfg is not None else DEFAULT_USER_LIMIT

    def _fmt(used: int, lim: int, from_cfg: bool) -> str:
        pct = f" ({used * 100 // lim}%)" if lim > 0 else ""
        src = "" if from_cfg else (" (default)" if cfg_ok else " (cfg unreadable)")
        return f"{used}/{lim}{pct}{src}"

    return f"MEMORY={_fmt(mem_len, mem_lim, mem_cfg is not None)}, USER={_fmt(usr_len, usr_lim, usr_cfg is not None)}"


def _yaml_section_str(text: str, section: str, key: str) -> str | None:
    in_section = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw[0].isspace():
            if in_section:
                break
            m_sec = re.match(rf"^{re.escape(section)}\s*:([^#]*)", raw)
            if m_sec:
                m_in = re.search(
                    rf"\b{re.escape(key)}\s*:\s*['\"]?([A-Za-z0-9_-]+)['\"]?(?:\s|$|,|\}})",
                    m_sec.group(1),
                )
                if m_in:
                    return m_in.group(1)
                in_section = True
            continue
        if in_section:
            m = re.match(
                rf"^[ \t]+{re.escape(key)}\s*:\s*['\"]?([A-Za-z0-9_-]+)['\"]?(?:\s|$|#|,|\}})",
                raw,
            )
            if m:
                return m.group(1)
    return None


def _approvals_summary() -> str:
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return f"approvals=unreadable ({exc})"
    mode = _yaml_section_str(text, "approvals", "mode") or "unset"
    cron_mode = _yaml_section_str(text, "approvals", "cron_mode") or "unset"
    return f"approvals_mode={mode} | cron_mode={cron_mode}"


def _env_line() -> str:
    missing = [t for t in REQUIRED_TOOLS if shutil.which(t) is None]
    present = len(REQUIRED_TOOLS) - len(missing)
    missing_joined = ", ".join(missing)
    tool_status = f"{present}/{len(REQUIRED_TOOLS)} on PATH" + (
        f" (missing: {missing_joined})" if missing else ""
    )
    rustc_ver, tc_str, nix_ver = _live_versions()
    return (
        f"[harness] live-env: tools={tool_status} | "
        f"rustc={rustc_ver} (toolchains: {tc_str}) | nix={nix_ver} | "
        f"mem={_mem_summary()} | {_approvals_summary()}"
    )


def main() -> int:
    # Drain stdin so Hermes never hits BrokenPipeError on large payloads.
    _ = sys.stdin.read()

    lines = [
        _env_line(),
        (
            "[harness] verify: state CLI availability, versions, config/cron policy, "
            "and memory usage only from [harness] live-env or fresh command output — "
            "never from memory or prior summaries."
        ),
        (
            "[harness] drive: create files only inside Hermes/ "
            "(docs/READMEs in Hermes/reference/, JSONL logs in Hermes/logs/), "
            "never Drive root; use IDs from MEMORY.md; sweep for strays after Drive writes."
        ),
        (
            "[harness] report: Status (done|blocked|failed) · Branch/Commit · "
            "Changed · Verified (pass/fail + counts + untested gaps) · "
            "Paths (repo vs attachment) · Remaining/Risks."
        ),
    ]
    print(json.dumps({"context": "\n".join(lines)}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"pre_llm_harness error: {exc}", file=sys.stderr)
        print(
            json.dumps(
                {
                    "context": (
                        f"[harness] ERROR: {exc} — live-env unavailable; "
                        "probe directly before reporting tool/version/config/memory facts."
                    )
                }
            )
        )
        raise SystemExit(0)
