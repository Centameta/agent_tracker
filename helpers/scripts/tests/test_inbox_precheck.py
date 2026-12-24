"""Offline tests for inbox_precheck.py — zero live Drive calls, zero LLM calls.

Covers: empty tick (1 listing call, silent), valid file ingest (create card +
move to ingested), invalid file (rejected note + move to rejected), duplicate
content (rejected), idempotent hit (card exists, no re-create), and 429 exit
code 75.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from drive_common import ConnectorError  # noqa: E402
import inbox_precheck  # noqa: E402

PENDING = inbox_precheck.PENDING_ID
INGESTED = inbox_precheck.INGESTED_ID
REJECTED = inbox_precheck.REJECTED_ID

TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")

VALID_MD = (
    "# Title here\n\n"
    "- **Repo:** centameta.com\n"
    "- **Branch:** main\n"
    "- **Description:** does something useful\n"
    "- **Acceptance Criteria:** it works\n\n"
    "body text\n"
)
INVALID_MD = "# Title here\n\n- **Repo:** centameta.com\n"  # missing Description/Acceptance


class FakeDrive:
    def __init__(self):
        self.calls = []
        self.pending_files = []
        self.download_text = ""
        self.upload_response = {"id": "f1", "name": "x.md", "parents": [INGESTED]}
        self.raise_on = None  # ConnectorError to raise on next call

    def __call__(self, counter, name, args):
        self.calls.append((name, args))
        counter.note(name, ok=True)
        if self.raise_on:
            exc = self.raise_on
            self.raise_on = None
            raise exc
        if name == "FIND_FILE":
            return {"files": list(self.pending_files), "nextPageToken": None}
        if name == "DOWNLOAD_FILE":
            return self.download_text
        if name == "UPDATE_FILE_PUT":
            return {"id": args["fileId"], "name": args.get("name", "x.md"), "parents": args.get("add_parents", [])}
        if name == "EDIT_FILE":
            return {"id": args["fileId"]}
        return {}


def make_file(file_id, name):
    return {"id": file_id, "name": name, "mimeType": "text/markdown", "parents": [PENDING]}


def _has_call(calls, op: str, **subset) -> bool:
    for cname, args in calls:
        if cname == op and all(args.get(k) == v for k, v in subset.items()):
            return True
    return False


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    state_file = tmp_path / "drive-inbox-state.json"
    log_file = tmp_path / "inbox_precheck.log"
    lock_file = tmp_path / "inbox-precheck.lock"
    monkeypatch.setattr(inbox_precheck, "STATE_PATH", state_file)
    monkeypatch.setattr(inbox_precheck, "LOCK_PATH", lock_file)
    monkeypatch.setattr(inbox_precheck, "LOG_PATH", log_file)
    monkeypatch.setattr(inbox_precheck, "TEMPLATES_DIR", tmp_path)
    monkeypatch.setattr(inbox_precheck, "is_duplicate", lambda text, title, repo: False)
    fake = FakeDrive()
    monkeypatch.setattr(inbox_precheck, "gdrive", fake)
    monkeypatch.setattr(
        inbox_precheck,
        "download_bytes",
        lambda counter, file_id, mime_type=None: fake(counter, "DOWNLOAD_FILE", {"fileId": file_id}).encode("utf-8"),
    )
    monkeypatch.setattr(inbox_precheck, "kanban_task_exists", lambda key: False)
    created = {}

    def create_card(title, body, key, priority):
        created["key"] = key
        created["title"] = title
        created["body_len"] = len(body)
        created["priority"] = priority
        return "card-1"

    monkeypatch.setattr(inbox_precheck, "create_kanban_card", create_card)
    monkeypatch.setattr(inbox_precheck, "fail_count", lambda fid, err: 0)
    monkeypatch.setattr(inbox_precheck, "clear_failures", lambda fid: None)
    return fake, created


def test_empty_tick_one_call_silent(isolated, capsys):
    fake, _ = isolated
    fake.pending_files = []
    rc = inbox_precheck.main([])
    assert rc == 0
    assert _has_call(fake.calls, "FIND_FILE", folder_id=PENDING, q="trashed = false")
    assert len(fake.calls) == 1
    assert not any(c[0] == "DOWNLOAD_FILE" for c in fake.calls)
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1]) == {"wakeAgent": False}


def test_gate_non_empty_wakes(isolated, capsys):
    fake, _ = isolated
    fake.pending_files = [make_file("f1", f"{TODAY}-task.md")]
    rc = inbox_precheck.main([])
    assert rc == 0
    assert len(fake.calls) == 1  # only the listing call, no download/meta probe
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1]) == {"wakeAgent": True, "pending": 1}


def test_valid_file_ingested_with_one_download(isolated, capsys):
    fake, created = isolated
    fake.pending_files = [make_file("f1", f"{TODAY}-task.md")]
    fake.download_text = VALID_MD
    rc = inbox_precheck.main(["--ingest"])
    assert rc == 0
    assert fake.calls[0][0] == "FIND_FILE"
    assert _has_call(fake.calls, "DOWNLOAD_FILE", fileId="f1")
    assert _has_call(
        fake.calls,
        "UPDATE_FILE_PUT",
        fileId="f1",
        name=f"{TODAY}-task.md",
        add_parents=INGESTED,
        remove_parents=PENDING,
    )
    assert created["key"] == "drive-inbox-f1"
    assert created["title"] == "Title here"
    out = capsys.readouterr().out
    assert "found=1 created=1" in out and "errors=0" in out


def test_kanban_db_creates_dispatchable_card(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend("/opt/hermes")
    pytest.importorskip("hermes_cli", reason="requires the Hermes runtime")
    db_path = tmp_path / "kanban.db"
    monkeypatch.setattr(inbox_precheck, "KANBAN_DB", db_path)
    key = "drive-inbox-f1"

    assert not inbox_precheck.kanban_task_exists(key)
    card_id = inbox_precheck.create_kanban_card("Title here", VALID_MD, key, 0)
    assert card_id
    assert inbox_precheck.kanban_task_exists(key)

    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute(
            "SELECT assignee, status FROM tasks WHERE id = ?", (card_id,)
        ).fetchone() == ("default", "ready")


def test_kanban_lookup_failure_leaves_file_pending(isolated, monkeypatch, capsys):
    fake, created = isolated
    fake.pending_files = [make_file("f1", f"{TODAY}-task.md")]

    def unavailable(key):
        raise sqlite3.OperationalError("Kanban DB unavailable")

    monkeypatch.setattr(inbox_precheck, "kanban_task_exists", unavailable)
    inbox_precheck.main(["--ingest"])
    assert not created
    assert [op for op, _ in fake.calls] == ["FIND_FILE"]
    out = capsys.readouterr().out
    assert "[CRON_FAILURE]" in out
    assert "ERROR kanban lookup Kanban DB unavailable" in out


def test_invalid_file_rejected(isolated, capsys):
    fake, created = isolated
    fake.pending_files = [make_file("f2", "bad.md")]
    fake.download_text = INVALID_MD
    rc = inbox_precheck.main(["--ingest"])
    assert rc == 0
    assert _has_call(fake.calls, "EDIT_FILE", fileId="f2")
    assert _has_call(fake.calls, "UPDATE_FILE_PUT", fileId="f2", add_parents=REJECTED)
    assert created == {}


def test_duplicate_rejected(isolated, monkeypatch, capsys):
    fake, created = isolated
    fake.pending_files = [make_file("f3", "dup.md")]
    fake.download_text = VALID_MD
    monkeypatch.setattr(inbox_precheck, "is_duplicate", lambda text, title, repo: True)
    rc = inbox_precheck.main(["--ingest"])
    assert rc == 0
    assert _has_call(fake.calls, "UPDATE_FILE_PUT", fileId="f3", add_parents=REJECTED)
    assert created == {}


def test_idempotent_hit_no_recreate(isolated, capsys):
    fake, created = isolated
    fake.pending_files = [make_file("f4", "already.md")]
    fake.download_text = VALID_MD
    # card already exists for this file id
    inbox_precheck.kanban_task_exists = lambda key: key == "drive-inbox-f4"
    rc = inbox_precheck.main(["--ingest"])
    assert rc == 0
    assert created == {}  # no card created
    assert _has_call(fake.calls, "UPDATE_FILE_PUT", fileId="f4", add_parents=INGESTED)


def test_429_exits_75(isolated, capsys):
    fake, _ = isolated
    fake.pending_files = [make_file("f5", "x.md")]
    fake.download_text = VALID_MD
    fake.raise_on = ConnectorError("Daily Limit Exceeded", "429")
    rc = inbox_precheck.main([])
    assert rc == 75


def test_429_ingest_exits_75(isolated, capsys):
    fake, _ = isolated
    fake.pending_files = [make_file("f5", "x.md")]
    fake.download_text = VALID_MD
    fake.raise_on = ConnectorError("Daily Limit Exceeded", "429")
    rc = inbox_precheck.main(["--ingest"])
    assert rc == 75


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
