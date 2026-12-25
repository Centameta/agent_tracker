"""Offline tests for pull_drive.py — zero live Drive calls.

Monkeypatches drive_common.gdrive with a fake and exercises:
- first run downloads changed files, atomic state save
- idle run costs 1 LIST_CHANGES call and downloads nothing
- modified file downloaded once; unchanged file skipped (content hash)
- same-name collision gets a suffixed local_rel
- RunLock contention and stale-steal
- --prune-dry-run classifies stale/untracked without deleting
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402

from drive_common import ApiCounter, ConnectorError, RunLock  # noqa: E402
import pull_drive  # noqa: E402

ROOT = pull_drive.ROOT_ID
FOLDER_MIME = pull_drive.FOLDER_MIME


class FakeDrive:
    """Canned Drive responses; every call is recorded on `calls`."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.calls = []
        self.pages = []  # LIST_CHANGES responses consumed in order
        self.downloads: dict[str, bytes] = {}

    def __call__(self, counter: ApiCounter, name: str, args: dict):
        self.calls.append((name, args))
        counter.note(name, ok=True)
        if name == "GET_CHANGES_START_PAGE_TOKEN":
            return {"startPageToken": "tok0"}
        if name == "LIST_CHANGES":
            if self.pages:
                return self.pages.pop(0)
            return {"changes": [], "nextPageToken": None}
        if name == "FIND_FILE":
            fid = args["folder_id"]
            if fid == ROOT:
                return {
                    "files": [
                        {
                            "id": "fol_inbox",
                            "name": "kanban-inbox",
                            "mimeType": FOLDER_MIME,
                            "parents": [ROOT],
                        },
                        {
                            "id": "f1",
                            "name": "alpha.md",
                            "mimeType": "text/markdown",
                            "parents": [ROOT],
                            "size": len(self.downloads.get("f1", b"x")),
                            "modifiedTime": "2026-12-20T10:00:00Z",
                            "md5Checksum": "x",
                        },
                    ],
                    "nextPageToken": None,
                }
            return {"files": [], "nextPageToken": None}
        if name == "DOWNLOAD_FILE":
            fid = args["fileId"]
            if fid not in self.downloads:
                raise ConnectorError("not found", "NOT_FOUND")
            return self.downloads[fid]
        if name == "EXPORT_GOOGLE_WORKSPACE_FILE":
            return b"exported-content"
        raise ConnectorError("unsupported call", "UNSUPPORTED")


def make_change(file_id, name, mtime, size, parents=None, mime="text/markdown"):
    return {
        "fileId": file_id,
        "name": name,
        "mimeType": mime,
        "parents": parents or [ROOT],
        "modifiedTime": mtime,
        "size": size,
    }


def run_once(fake, state=None):
    counter = ApiCounter()
    if state is None:
        state = pull_drive.load_state(pull_drive.STATE_PATH)
    pull_drive.run_changes_mode(counter, state, fresh_stats())
    return counter, state


def fresh_stats():
    return {
        "skipped": 0, "downloaded": 0, "pending_tracked": 0, "skipped_folder": 0,
        "skipped_trashed": 0, "unresolved": 0, "folders_refreshed": 0, "fallback": 0,
    }


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    state_file = tmp_path / "pull_drive_state.json"
    log_file = tmp_path / "pull_drive.log"
    lock_file = tmp_path / "pull-drive.lock"
    monkeypatch.setattr(pull_drive, "STATE_PATH", state_file)
    monkeypatch.setattr(pull_drive, "LOG_PATH", log_file)
    monkeypatch.setattr(pull_drive, "LOCK_PATH", lock_file)
    monkeypatch.setattr(pull_drive, "TARGET", tmp_path / "mirror")
    fake = FakeDrive(tmp_path)
    monkeypatch.setattr(pull_drive, "gdrive", fake)
    monkeypatch.setattr(
        pull_drive,
        "download_bytes",
        lambda counter, file_id, mime_type=None: fake(counter, "DOWNLOAD_FILE", {"fileId": file_id}),
    )
    return fake, state_file, log_file, lock_file


def test_folder_map_refresh_is_weekly_by_default() -> None:
    from datetime import datetime, timedelta, timezone

    assert pull_drive.FOLDER_REFRESH_HOURS >= 168
    now = datetime.now(timezone.utc)
    state = {
        "folders": {ROOT: {"name": "Hermes", "parent_id": None}},
        "folders_refreshed_at": (now - timedelta(days=2)).isoformat(),
    }
    assert pull_drive._needs_folder_refresh(state) is False
    state["folders_refreshed_at"] = (now - timedelta(days=8)).isoformat()
    assert pull_drive._needs_folder_refresh(state) is True


def test_first_run_downloads_and_saves_state_atomically(isolated):
    fake, state_file, log_file, lock_file = isolated
    fake.downloads = {"f1": b"# Alpha\n\nalpha body\n"}
    fake.pages = [
        {"changes": [make_change("f1", "alpha.md", "2026-12-20T10:00:00Z", 20)], "nextPageToken": None, "newStartPageToken": "tok1"}
    ]
    counter, state = run_once(fake)
    local = pull_drive.TARGET / "alpha.md"
    assert local.is_file()
    assert local.read_bytes() == b"# Alpha\n\nalpha body\n"
    state2 = json.loads(state_file.read_text())
    entry = state2["files"]["alpha.md"]["f1"]
    assert entry["local_md5"] == hashlib.md5(b"# Alpha\n\nalpha body\n").hexdigest()
    assert entry["size"] == 20
    # idle second run: 1 LIST_CHANGES call, no downloads, no folder refresh
    fake.pages = []
    counter2, _ = run_once(fake, state)
    assert not (pull_drive.TARGET / "alpha.md").read_bytes() != b"# Alpha\n\nalpha body\n"
    list_calls = counter2.ops.get("LIST_CHANGES", 0) + counter2.ops.get("GET_CHANGES_START_PAGE_TOKEN", 0)
    assert list_calls == 1
    assert counter2.ops.get("DOWNLOAD_FILE", 0) == 0
    assert state2.get("startPageToken") == "tok1"


def test_modified_file_downloaded_once(isolated):
    fake, state_file, _, _ = isolated
    fake.downloads = {"f1": b"version one"}
    fake.pages = [
        {"changes": [make_change("f1", "alpha.md", "2026-12-20T10:00:00Z", 13)], "nextPageToken": None, "newStartPageToken": "tok1"},
        {"changes": [make_change("f1", "alpha.md", "2026-12-20T11:00:00Z", 13)], "nextPageToken": None, "newStartPageToken": "tok2"},
        {"changes": [make_change("f1", "alpha.md", "2026-12-20T12:00:00Z", 13)], "nextPageToken": None, "newStartPageToken": "tok3"},
    ]
    counter1, state = run_once(fake)
    assert counter1.ops.get("DOWNLOAD_FILE", 0) == 1
    # second run: same change -> metadata drift skip, no download
    counter2, _ = run_once(fake, state)
    assert counter2.ops.get("DOWNLOAD_FILE", 0) == 0
    # third run: local file missing -> re-download even though change metadata is unchanged
    (pull_drive.TARGET / "alpha.md").unlink()
    fake.downloads = {"f1": b"version two"}
    counter3, _ = run_once(fake, state)
    assert counter3.ops.get("DOWNLOAD_FILE", 0) == 1
    assert (pull_drive.TARGET / "alpha.md").read_bytes() == b"version two"


def test_same_name_collision_suffixes_local_rel(isolated):
    fake, state_file, _, _ = isolated
    fake.downloads = {"f2": b"first", "f3": b"second"}
    change2 = make_change("f2", "dup.md", "2026-12-20T10:00:00Z", 5)
    change3 = dict(change2); change3["fileId"] = "f3"
    fake.pages = [
        {"changes": [change2, change3], "nextPageToken": None, "newStartPageToken": "tok1"}
    ]
    counter, state = run_once(fake)
    bucket = state["files"]["dup.md"]
    assert set(bucket) == {"f2", "f3"}
    assert bucket["f2"]["local_rel"] == "dup.md"
    assert bucket["f3"]["local_rel"].startswith("dup._")
    assert bucket["f3"]["local_rel"].endswith(".md")
    assert (pull_drive.TARGET / bucket["f3"]["local_rel"]).read_bytes() == b"second"


def test_lock_contention_and_stale_steal(isolated):
    fake, _, _, lock_file = isolated
    lock1 = pull_drive.RunLock(lock_file, stale_min=1)
    assert lock1.acquire() is True
    lock2 = pull_drive.RunLock(lock_file, stale_min=1)
    assert lock2.acquire() is False
    lock2.release()
    # simulate a crashed run: release the stale lock, age its mtime, then steal
    lock1.release()
    os.utime(lock_file, (time.time() - 70, time.time() - 70))
    lock3 = pull_drive.RunLock(lock_file, stale_min=1)
    assert lock3.acquire() is True
    lock1.release()
    lock3.release()


def test_prune_dry_run_reports_without_deleting(isolated, monkeypatch):
    fake, state_file, _, _ = isolated
    mirror = pull_drive.TARGET
    mirror.mkdir(parents=True)
    (mirror / "still-there.md").write_text("x")
    (mirror / "gone.md").write_text("y")
    (mirror / "local-only.md").write_text("z")
    state = pull_drive.load_state(state_file)
    state["files"] = {
        "still-there.md": {"s1": {"id": "s1", "local_rel": "still-there.md"}},
        "gone.md": {"g9": {"id": "g9", "local_rel": "gone.md"}},
    }
    pull_drive.save_state(state)
    report = pull_drive.prune_dry_run(state, {"s1"})
    kinds = {r["kind"] for r in report}
    assert "stale_on_drive" in kinds
    assert "untracked_local" in kinds
    rels = {r["rel"] for r in report}
    assert rels == {"gone.md", "local-only.md"}
    # nothing deleted
    assert (mirror / "gone.md").is_file()
    assert (mirror / "local-only.md").is_file()


def test_export_download_used_for_workspace_mime(isolated):
    fake, state_file, _, _ = isolated
    fake.downloads = {"g1": b"exported-content"}
    fake.pages = [
        {
            "changes": [
                make_change("g1", "Notes", "2026-12-20T10:00:00Z", 0, mime="application/vnd.google-apps.document")
            ],
            "nextPageToken": None,
            "newStartPageToken": "tok1",
        }
    ]
    counter, state = run_once(fake)
    assert counter.ops.get("DOWNLOAD_FILE", 0) == 1
    assert (pull_drive.TARGET / "Notes.md").read_bytes() == b"exported-content"


def test_nested_change_file_object_and_stale_moved_prune(isolated):
    fake, state_file, _, _ = isolated
    fake.downloads = {"f1": b"alpha"}
    nested = {
        "fileId": "f1",
        "file": {
            "id": "f1",
            "name": "alpha.md",
            "mimeType": "text/markdown",
            "parents": [ROOT],
            "modifiedTime": "2026-12-20T10:00:00Z",
            "size": 5,
        },
    }
    fake.pages = [{"changes": [nested], "nextPageToken": None, "newStartPageToken": "tok1"}]
    run_once(fake)
    assert (pull_drive.TARGET / "alpha.md").read_bytes() == b"alpha"
    # simulate the Drive file having moved to another folder while the mirror copy stays
    report = pull_drive.prune_dry_run(
        {"files": {"alpha.md": {"f1": {"id": "f1", "local_rel": "alpha.md"}}}},
        {"f1"},
        {"f1": "kanban-inbox/ingested/2026-12-21-alpha.md"},
    )
    assert report == [
        {
            "rel": "alpha.md",
            "kind": "stale_moved",
            "state_ids": ["f1"],
            "drive_paths": ["kanban-inbox/ingested/2026-12-21-alpha.md"],
        }
    ]


def test_folder_change_without_parents_keeps_existing_parent(isolated):
    fake, state_file, _, _ = isolated
    state = {"files": {}, "folders": {"fold_1": {"name": "2026-12-23", "parent_id": "fold_reports"}},
             "drive_ids": [], "drive_paths": {}}
    folders = dict(state["folders"])
    counter = ApiCounter()
    stats = fresh_stats()
    # a change-feed folder entry that omits `parents` must not wipe the known parent
    pull_drive.process_change(
        {"fileId": "fold_1", "name": "2026-12-23", "mimeType": FOLDER_MIME, "parents": []},
        state, counter, folders, stats,
    )
    assert folders["fold_1"] == {"name": "2026-12-23", "parent_id": "fold_reports"}
    # and a change that does carry a parent still updates it
    pull_drive.process_change(
        {"fileId": "fold_1", "name": "2026-12-23", "mimeType": FOLDER_MIME, "parents": ["fold_other"]},
        state, counter, folders, stats,
    )
    assert folders["fold_1"]["parent_id"] == "fold_other"


def test_baseline_backfill_downloads_only_missing_included_paths(isolated):
    fake, state_file, _, _ = isolated
    fake.downloads = {"r1": b"# report", "l1": b"{}\n", "p1": b"pending", "g1": b"prompt"}
    state = {
        "files": {
            "kanban-reports/2026-12-18/daily-summary.md": {"known1": {"id": "known1"}},
            # same Drive id tracked under an old path (moved): the included path is still missing
            "reference/decisions.jsonl": {"l1": {"id": "l1", "local_rel": "reference/decisions.jsonl"}},
        },
        "folders": {"fold_reports": {"name": "reports", "parent_id": ROOT}},
        "drive_paths": {
            "r1": "reports/daily-system/2026-12-21-report.md",
            "l1": "logs/decisions.jsonl",
            "g1": "gemini-prompt.md",
            "p1": "kanban-inbox/pending/old.md",
            "known1": "kanban-reports/2026-12-18/daily-summary.md",
            "fold_reports": "reports",
        },
        "drive_ids": [], "startPageToken": "tok0",
    }
    pull_drive.save_state(state)
    stats = fresh_stats()
    counter = ApiCounter()
    pull_drive.run_baseline_mode(counter, state, stats, ("reports/", "logs/", "gemini-prompt.md"))
    assert stats["downloaded"] == 3
    assert (pull_drive.TARGET / "reports/daily-system/2026-12-21-report.md").read_bytes() == b"# report"
    assert (pull_drive.TARGET / "logs/decisions.jsonl").read_bytes() == b"{}\n"
    assert (pull_drive.TARGET / "gemini-prompt.md").read_bytes() == b"prompt"
    assert not (pull_drive.TARGET / "kanban-inbox/pending/old.md").exists()
    saved = json.loads(state_file.read_text())
    assert "reports/daily-system/2026-12-21-report.md" in saved["files"]
    assert "logs/decisions.jsonl" in saved["files"]
    assert "kanban-inbox/pending/old.md" not in saved["files"]
    assert counter.ops.get("DOWNLOAD_FILE", 0) == 3
