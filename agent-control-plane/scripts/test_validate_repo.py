import importlib.util
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("validate_repo.py")
spec = importlib.util.spec_from_file_location("validate_repo", SCRIPT)
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)
ROOT = SCRIPT.parent.parent.resolve()
STATE = ROOT / "state" / "tasks.jsonl"


def event(kind, task="one", **fields):
    return {"ts": "2026-01-01T00:00:00Z", "event": kind, "task_id": task, **fields}


def created(task="one", **fields):
    data = {"project": "p", "title": "a", "target_branch": "task",
            "required_caps": [], "forbidden_caps": [], "depends_on": [],
            "related_notes": [], "preferred_tier": "local-free", "priority": 1,
            "max_cost_usd": 0, "requires_approval": False}
    data.update(fields)
    return event("created", task=task, **data)


class ValidationTests(unittest.TestCase):
    def test_scaffold(self):
        self.assertEqual([], validator.Validator(ROOT).run())

    def test_specs_are_strict_json(self):
        for value in ('{"x": NaN}', '{"x": Infinity}', '{"x": 1,}'):
            with self.assertRaises(ValueError):
                validator.parse_json(value)

    def test_file_size_binary_and_secret_checks(self):
        listing = subprocess.CompletedProcess([], 0, stdout=b"README.md\0", stderr=b"")
        with patch.object(validator.subprocess, "run", return_value=listing):
            check = validator.Validator(ROOT)
            with patch.object(validator, "MAX_FILE_SIZE", 1):
                check.check_files()
            self.assertTrue(any("200 KiB" in error for error in check.errors))
            check = validator.Validator(ROOT)
            with patch.object(Path, "read_bytes", return_value=b"\0"):
                check.check_files()
            self.assertTrue(any("binary" in error for error in check.errors))
            check = validator.Validator(ROOT)
            token = ("gh" + "p_" + "a" * 36).encode()
            with patch.object(Path, "read_bytes", return_value=token):
                check.check_files()
            self.assertTrue(any("secret" in error for error in check.errors))
            check = validator.Validator(ROOT)
            with patch.object(Path, "read_bytes", return_value=b'api_key = "example-placeholder-value"'):
                check.check_files()
            self.assertEqual([], check.errors)

    def test_event_schema_rejects_bad_types_and_missing_fields(self):
        check = validator.Validator(ROOT)
        for record in (
            {"event": [], "ts": "2026-01-01T00:00:00Z"},
            event("created", project="x", title="x", depends_on="wrong"),
            event("claimed", node_id="node"),
            {"event": "heartbeat", "ts": "no", "node_id": "node", "capabilities": [], "tier": "bad"},
        ):
            check.check_event(STATE, 1, record)
        self.assertGreaterEqual(len(check.errors), 4)

    def replay(self, records):
        check = validator.Validator(ROOT)
        for number, record in enumerate(records, 1):
            check.check_event(STATE, number, record)
        check.check_tasks()
        return check.errors

    def test_dependencies_and_cycles(self):
        a = created(depends_on=["two"])
        self.assertTrue(any("missing dependency" in e for e in self.replay([a])))
        b = created(task="two", depends_on=["one"])
        self.assertTrue(any("cycle" in e for e in self.replay([a, b])))

    def test_claim_conflict_release_and_resolution(self):
        task = created()
        common = dict(lease_expires_at="2026-01-01T01:00:00Z",
                      control_plane_sha="0" * 40, target_branch="task")
        a = event("claimed", node_id="a", **common)
        b = event("claimed", node_id="b", **common)
        self.assertTrue(any("claims" in e for e in self.replay([task, a, b])))
        resolved = event("claim_resolved", resolution="released")
        self.assertEqual([], self.replay([task, a, b, resolved]))

    def test_artifacts_and_task_event_types(self):
        check = validator.Validator(ROOT)
        check.check_event(STATE, 1, event("checkpoint", artifacts=[{"uri": "https://example.invalid/a", "sha256": "a" * 64}]))
        check.check_event(STATE, 2, event("blocked", node_id="node"))
        self.assertEqual([], check.errors)
        check.check_event(STATE, 3, event("checkpoint", artifacts=[{"uri": "x", "sha256": "bad"}]))
        self.assertTrue(check.errors)

    def test_failed_claim_can_be_reassigned(self):
        task = created()
        common = dict(lease_expires_at="2026-01-01T01:00:00Z",
                      control_plane_sha="0" * 40, target_branch="task")
        a = event("claimed", node_id="a", **common)
        failed = event("failed", node_id="a")
        failed["ts"] = "2026-01-01T00:01:00Z"
        b = event("claimed", node_id="b", **common)
        b["ts"] = "2026-01-01T00:02:00Z"
        self.assertEqual([], self.replay([task, a, failed, b]))

    def test_completion_requires_prior_approval_and_terminal_is_final(self):
        task = created(requires_approval=True)
        claim = event("claimed", node_id="a", lease_expires_at="2026-01-01T01:00:00Z",
                      control_plane_sha="0" * 40, target_branch="task")
        awaiting = event("awaiting_approval", node_id="a")
        awaiting["ts"] = "2026-01-01T00:01:00Z"
        approval = event("approved", node_id="a")
        approval["ts"] = "2026-01-01T00:02:00Z"
        completed = event("completed", node_id="a")
        completed["ts"] = "2026-01-01T00:03:00Z"
        self.assertTrue(any("without approval" in error for error in self.replay([task, claim, completed])))
        self.assertTrue(any("not requested" in error for error in self.replay([task, claim, approval, completed])))
        self.assertEqual([], self.replay([task, claim, awaiting, approval, completed]))
        blocked = event("blocked", node_id="a")
        blocked["ts"] = "2026-01-01T00:04:00Z"
        self.assertTrue(any("terminal" in error for error in self.replay([task, claim, awaiting, approval, completed, blocked])))
        cancelled = event("cancelled")
        cancelled["ts"] = "2026-01-01T00:03:00Z"
        self.assertTrue(any("terminal" in error for error in self.replay([task, claim, cancelled, blocked])))

    def test_operator_resolution_recovers_expired_wait_and_resets_approval(self):
        task = created(requires_approval=True)
        claim = event("claimed", node_id="a", lease_expires_at="2026-01-01T01:00:00Z",
                      control_plane_sha="0" * 40, target_branch="task")
        wait = event("awaiting_approval", node_id="a")
        wait["ts"] = "2026-01-01T00:01:00Z"
        resolution = event("claim_resolved", resolution="released")
        resolution["ts"] = "2026-01-01T02:00:00Z"
        next_claim = event("claimed", node_id="b", lease_expires_at="2026-01-01T04:00:00Z",
                           control_plane_sha="0" * 40, target_branch="task")
        next_claim["ts"] = "2026-01-01T03:00:00Z"
        completion = event("completed", node_id="b")
        completion["ts"] = "2026-01-01T03:01:00Z"
        self.assertEqual([], self.replay([task, claim, wait, resolution, next_claim]))
        self.assertTrue(any("without approval" in error for error in self.replay(
            [task, claim, wait, resolution, next_claim, completion])))
        approved = event("approved", node_id="a")
        approved["ts"] = "2026-01-01T00:02:00Z"
        self.assertTrue(any("without approval" in error for error in self.replay(
            [task, claim, wait, approved, resolution, next_claim, completion])))

    def test_base_detects_rewrite_and_deletion(self):
        repo = ROOT.parent
        name = "agent-control-plane/state/tasks.jsonl"
        current = STATE.read_bytes()

        def verify(previous, entry=name):
            def git(args, **kwargs):
                command = args[3]
                if command == "rev-parse":
                    out = b"abc\n" if "--verify" in args else (str(repo) + "\n").encode()
                elif command == "ls-tree":
                    out = entry.encode() + b"\0"
                elif command == "show":
                    out = previous
                else:
                    self.fail(f"unexpected git command {args}")
                return subprocess.CompletedProcess(args, 0, stdout=out, stderr=b"")
            check = validator.Validator(ROOT)
            with patch.object(validator.subprocess, "run", side_effect=git):
                check.check_base("base")
            return check.errors

        self.assertEqual([], verify(current))
        self.assertEqual([], verify(current.splitlines(keepends=True)[0]))
        self.assertTrue(verify(b"rewritten\n"))
        self.assertTrue(verify(b"old", "agent-control-plane/state/missing.jsonl"))


if __name__ == "__main__":
    unittest.main()
