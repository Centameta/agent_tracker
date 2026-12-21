"""Smoke test for triage_precheck (cron wake gate) — runs its built-in self-test."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "triage_precheck.py"


def _load():
    spec = importlib.util.spec_from_file_location("triage_precheck", SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_triage_precheck_self_test():
    mod = _load()
    assert mod.self_test() == 0


def test_checks_state_mapping():
    mod = _load()
    assert mod.checks_state([]) == "none"
    assert mod.checks_state([{"status": "COMPLETED", "conclusion": "SUCCESS"}]) == "green"
    assert mod.checks_state([{"status": "IN_PROGRESS", "conclusion": None}]) == "pending"
    assert mod.checks_state([{"status": "COMPLETED", "conclusion": "FAILURE"}]) == "fail"
    assert mod.checks_state([{"status": "COMPLETED", "conclusion": "SUCCESS"},
                             {"status": "IN_PROGRESS"}]) == "pending"
