import importlib.util
from contextlib import contextmanager, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("index_state", ROOT / "scripts" / "index_state.py")
index = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(index)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.db = sqlite3.connect(":memory:")
        self.events = []
        self.add(-500, "created", task_id="a", project="p", priority=1,
                 required_caps=["rust"], preferred_tier="local-free", max_cost_usd=1,
                 depends_on=[], related_notes=[])

    def tearDown(self):
        self.db.close()

    def add(self, seconds, event, **data):
        when = self.now + timedelta(seconds=seconds)
        self.events.append((when, 0, "test.jsonl", len(self.events),
                            dict(ts=when.isoformat(), event=event, **data)))

    def claim(self, seconds, node):
        self.add(seconds, "claimed", task_id="a", node_id=node,
                 lease_expires_at=(self.now + timedelta(seconds=seconds + 100)).isoformat())

    def spec(self, node):
        return {"node_id": node, "tier": "cloud-paid" if node == "cloud" else "local-free",
                "capabilities": ["rust"]}

    def replay(self):
        with patch.object(index, "read_events", return_value=sorted(self.events)), \
                patch.object(index, "load_spec", side_effect=self.spec):
            index.replay(self.db, self.now)

    def next(self, node):
        with patch.object(index, "load_spec", side_effect=self.spec), \
                patch.object(index, "task_files", return_value=({}, [])):
            return index.next_task(self.db, node, self.now)

    def test_dependency_and_views(self):
        self.add(-490, "created", task_id="b", project="p", depends_on=["a"],
                 required_caps=["rust"], preferred_tier="local-free")
        self.claim(-300, "local")
        self.add(-250, "completed", task_id="a", node_id="local")
        self.add(-1, "heartbeat", node_id="local", tier="local-free", capabilities=["rust", "extra"])
        self.replay()
        index.check_dag(self.db)
        self.assertEqual(self.next("local")["task_id"], "b")
        self.assertEqual(json.loads(self.db.execute("SELECT capabilities FROM nodes_live").fetchone()[0]), ["rust"])
        self.assertEqual(self.db.execute("SELECT depends_on FROM task_deps").fetchone()[0], "a")

    def test_competing_and_stale_claims(self):
        self.claim(-50, "local")
        self.claim(-50, "other")
        self.add(-50, "released", task_id="a", node_id="local")
        self.replay()
        self.assertEqual(self.db.execute("SELECT status FROM tasks_current").fetchone()[0], "conflicted")
        self.events = self.events[:1]
        self.claim(-300, "local")
        self.add(-200, "completed", task_id="a", node_id="local")
        self.replay()
        self.assertEqual(self.db.execute("SELECT status FROM tasks_current").fetchone()[0], "conflicted")

    def test_cloud_fallback_counts_only_local_failures(self):
        self.add(-1, "heartbeat", node_id="cloud", tier="cloud-paid", capabilities=["rust"])
        for start, node in ((-450, "local"), (-350, "cloud"), (-250, "other")):
            self.claim(start, node)
            self.add(start + 10, "failed", task_id="a", node_id=node)
            self.replay()
            task = self.next("cloud")
            if node == "other":
                self.assertEqual(task["local_failures"], 2)
                self.assertEqual(task["failure_count"], 3)
            else:
                self.assertIsNone(task)

    def test_approval_and_lease_holder(self):
        self.events[0][4]["requires_approval"] = True
        self.claim(-80, "local")
        self.add(-60, "awaiting_approval", task_id="a", node_id="local")
        self.add(-50, "approved", task_id="a", node_id="local")
        self.add(-40, "completed", task_id="a", node_id="local")
        self.replay()
        status, data = self.db.execute("SELECT status, data FROM tasks_current").fetchone()
        self.assertEqual(status, "completed")
        self.assertTrue(json.loads(data)["approved"])
        self.add(-30, "blocked", task_id="a", node_id="other")
        self.replay()
        self.assertEqual(self.db.execute("SELECT status FROM tasks_current").fetchone()[0], "completed")
        self.events = [item for item in self.events if item[4]["event"] != "approved"]
        self.replay()
        self.assertEqual(self.db.execute("SELECT status FROM tasks_current").fetchone()[0], "conflicted")

    def test_cycle_and_path_traversal(self):
        self.events[0][4]["depends_on"] = ["a"]
        self.replay()
        with self.assertRaises(ValueError):
            index.check_dag(self.db)
        with self.assertRaises(ValueError):
            index.safe_file("notes/../../LICENSE.txt", "notes")

    def test_operator_releases_stale_approval(self):
        self.claim(-300, "local")
        self.add(-250, "awaiting_approval", task_id="a", node_id="local")
        self.add(-1, "claim_resolved", task_id="a", resolution="released")
        self.replay()
        status, owner, data = self.db.execute("SELECT status, owner, data FROM tasks_current").fetchone()
        self.assertEqual((status, owner), ("open", None))
        self.assertFalse(json.loads(data)["approved"])

    def test_scaffold_and_real_probe_contract(self):
        with sqlite3.connect(":memory:") as db:
            index.replay(db, datetime.now(timezone.utc))
            index.check_dag(db)
            row = db.execute("SELECT status, data FROM tasks_current WHERE task_id='tsk-9f4c'").fetchone()
            self.assertEqual(row[0], "open")
            _, files = index.task_files(json.loads(row[1]))
            self.assertTrue(any("tokenizer-arch.txt" in str(path) for _, path in files))
        probe = subprocess.check_output(
            [sys.executable, str(ROOT / "scripts" / "node_probe.py"), "--node", "linux-workstation"],
            cwd=str(ROOT.parent), universal_newlines=True)
        heartbeat = json.loads(probe)
        self.assertEqual(heartbeat["event"], "heartbeat")
        self.assertIsInstance(heartbeat["capabilities"], list)

    def test_cli_dump_brief_and_stale_node(self):
        @contextmanager
        def memory_db(_):
            with sqlite3.connect(":memory:") as db:
                yield db
        out = io.StringIO()
        with patch.object(index, "index_database", side_effect=memory_db), redirect_stdout(out):
            self.assertEqual(index.main(["dump-brief", "--task", "tsk-9f4c"]), 0)
        self.assertIn("Tokenizer architecture", out.getvalue())


if __name__ == "__main__":
    unittest.main()
