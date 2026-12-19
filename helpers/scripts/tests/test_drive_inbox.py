"""Unit tests for helpers/scripts/drive_inbox.py (pure parser/state/loop)."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "drive_inbox.py"
_spec = importlib.util.spec_from_file_location("drive_inbox", MODULE_PATH)
drive_inbox = importlib.util.module_from_spec(_spec)
sys.modules["drive_inbox"] = drive_inbox
_spec.loader.exec_module(drive_inbox)

VALID_CARD = """# Task: Add a smoke test script
- **Repo:** `/workspace/nixy-edge`
- **Priority:** `low`
- **Branch/Base:** `main`
- **Hotspots:** `none`

## Description
Add a tiny standalone script that prints hello.

## Acceptance Criteria
- [ ] Running the script prints hello
- [ ] The script exits with status 0

## Out of Scope / Constraints
- No new dependencies
"""


def _item(name: str, file_id: str, modified: str = "2026-12-19T12:00:00.000Z") -> dict:
    return {
        "id": file_id,
        "name": name,
        "mimeType": "text/markdown",
        "modifiedTime": modified,
        "md5Checksum": "abc123",
    }


# --------------------------------------------------------------------------
# Parser / validator
# --------------------------------------------------------------------------
def test_valid_card_parses():
    parsed = drive_inbox.parse_task_markdown(VALID_CARD)
    assert parsed["valid"] is True
    assert parsed["missing"] == []
    assert parsed["title"] == "Add a smoke test script"
    assert parsed["repo"] == "/workspace/nixy-edge"
    assert parsed["priority"] is None  # `low` is not a plain integer
    assert parsed["description"] == "Add a tiny standalone script that prints hello."
    assert parsed["acceptance_criteria"] == [
        "Running the script prints hello",
        "The script exits with status 0",
    ]
    card, missing = drive_inbox.validate_card(VALID_CARD)
    assert card is not None and missing == []


def test_missing_title_is_invalid():
    text = VALID_CARD.replace("# Task: Add a smoke test script\n", "")
    parsed = drive_inbox.parse_task_markdown(text)
    assert parsed["valid"] is False
    assert "title" in parsed["missing"]
    card, missing = drive_inbox.validate_card(text)
    assert card is None
    assert "title" in missing


def test_missing_acceptance_criteria_is_invalid():
    text = VALID_CARD.split("## Acceptance Criteria")[0] + "## Out of Scope / Constraints\n- none\n"
    parsed = drive_inbox.parse_task_markdown(text)
    assert parsed["valid"] is False
    assert "acceptance_criteria" in parsed["missing"]
    card, missing = drive_inbox.validate_card(text)
    assert card is None
    assert missing == ["acceptance_criteria"]


def test_empty_acceptance_criteria_section_is_invalid():
    text = VALID_CARD.replace(
        "- [ ] Running the script prints hello\n- [ ] The script exits with status 0\n", "\n"
    )
    parsed = drive_inbox.parse_task_markdown(text)
    assert parsed["acceptance_criteria"] == []
    assert "acceptance_criteria" in parsed["missing"]


def test_missing_description_is_invalid():
    text = (
        "# Task: Add a smoke test script\n\n"
        "## Description\n\n"
        "## Acceptance Criteria\n- [ ] does the thing\n"
    )
    parsed = drive_inbox.parse_task_markdown(text)
    assert parsed["valid"] is False
    assert parsed["missing"] == ["description"]


@pytest.mark.parametrize(
    "text",
    [
        "# Title: My card title\n\n## Description\nD\n\n## Acceptance Criteria\n- [ ] A\n",
        "Title: My card title\n\n## Description\nD\n\n## Acceptance Criteria\n- [ ] A\n",
        "**Title:** My card title\n\n## Description\nD\n\n## Acceptance Criteria\n- [ ] A\n",
        "## Title\nMy card title\n\n## Description\nD\n\n## Acceptance Criteria\n- [ ] A\n",
        "# My card title\n\n## Description\nD\n\n## Acceptance Criteria\n- [ ] A\n",
    ],
)
def test_title_variants(text):
    parsed = drive_inbox.parse_task_markdown(text)
    assert parsed["title"] == "My card title"
    assert parsed["valid"] is True


def test_label_style_description_and_criteria():
    text = (
        "# Task: Label card\n"
        "- **Description:** Do the labeled thing\n"
        "- **Acceptance Criteria:** first check; second check\n"
    )
    parsed = drive_inbox.parse_task_markdown(text)
    assert parsed["valid"] is True
    assert parsed["description"] == "Do the labeled thing"
    assert parsed["acceptance_criteria"] == ["first check", "second check"]


def test_priority_integer_parsed():
    text = VALID_CARD.replace("- **Priority:** `low`", "- **Priority:** 5")
    assert drive_inbox.parse_task_markdown(text)["priority"] == 5


def test_empty_text_is_invalid():
    parsed = drive_inbox.parse_task_markdown("")
    assert parsed["valid"] is False
    assert parsed["missing"] == ["title", "description", "acceptance_criteria"]


# --------------------------------------------------------------------------
# Filename -> idempotency key
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("hello-world.md", "drive-inbox-hello-world"),
        ("2026-12-19-hello-world-from-claude.md", "drive-inbox-2026-12-19-hello-world-from-claude"),
        ("Add a Smoke Test (v2)!.md", "drive-inbox-add-a-smoke-test-v2"),
        ("  spaced__name.MD ", "drive-inbox-spaced-name"),
        ("nested/dir/task.md", "drive-inbox-task"),
    ],
)
def test_idempotency_key_from_filename(filename, expected):
    assert drive_inbox.idempotency_key_for(filename) == expected


def test_idempotency_key_is_deterministic_and_safe():
    key = drive_inbox.idempotency_key_for("Some Task!.md")
    assert key == drive_inbox.idempotency_key_for("Some Task!.md")
    assert key.startswith("drive-inbox-")
    assert all(c.isalnum() or c == "-" for c in key)
    # non-ASCII / punctuation-only names still yield a stable key
    assert drive_inbox.idempotency_key_for("!!!.md").startswith("drive-inbox-file-")
    # very long names stay bounded and deterministic
    long_key = drive_inbox.idempotency_key_for("x" * 300 + ".md")
    assert len(long_key) <= len("drive-inbox-") + 90
    assert long_key == drive_inbox.idempotency_key_for("x" * 300 + ".md")


# --------------------------------------------------------------------------
# State handling / skip logic
# --------------------------------------------------------------------------
def test_state_roundtrip_and_defaults(tmp_path):
    state_path = tmp_path / "state.json"
    assert drive_inbox.load_state(state_path) == {"version": 1, "files": {}}

    state = drive_inbox.empty_state()
    state["files"]["f1"] = {"id": "f1", "modifiedTime": "2026-12-19T12:00:00.000Z", "status": "ingested"}
    drive_inbox.save_state(state_path, state)
    loaded = drive_inbox.load_state(state_path)
    assert loaded["files"]["f1"]["status"] == "ingested"
    assert loaded["files"]["f1"]["modifiedTime"] == "2026-12-19T12:00:00.000Z"

    state_path.write_text("{not json", encoding="utf-8")
    assert drive_inbox.load_state(state_path) == {"version": 1, "files": {}}


def test_already_ingested_state_skip():
    item = _item("task.md", "f1", "2026-12-19T12:00:00.000Z")
    state = {"version": 1, "files": {"f1": {
        "id": "f1", "name": "task.md", "modifiedTime": "2026-12-19T12:00:00.000Z",
        "status": "ingested", "task_id": "t_abc",
    }}}
    assert drive_inbox.is_already_processed(state, item) is True

    changed = _item("task.md", "f1", "2026-12-19T13:00:00.000Z")
    assert drive_inbox.is_already_processed(state, changed) is False

    unknown = _item("other.md", "f2")
    assert drive_inbox.is_already_processed(state, unknown) is False

    # rejected files are also "processed" so a rerun stays silent
    rejected_state = {"version": 1, "files": {"f3": {
        "id": "f3", "modifiedTime": item["modifiedTime"], "status": "rejected",
    }}}
    assert drive_inbox.is_already_processed(rejected_state, _item("bad.md", "f3")) is True


def test_select_candidates_skips_processed_and_non_markdown():
    items = [
        _item("a-new.md", "f1"),
        _item("b-old.md", "f2"),
        {"id": "f3", "name": "notes.txt", "mimeType": "text/plain", "modifiedTime": "x"},
        {"id": "f4", "name": "subfolder", "mimeType": drive_inbox.FOLDER_MIME, "modifiedTime": "x"},
        _item("c-new.md", "f5"),
    ]
    state = {"version": 1, "files": {"f2": {
        "id": "f2", "modifiedTime": "2026-12-19T12:00:00.000Z", "status": "ingested",
    }}}
    candidates = drive_inbox.select_candidates(items, state)
    assert [c["name"] for c in candidates] == ["a-new.md", "c-new.md"]


# --------------------------------------------------------------------------
# Processing loop
# --------------------------------------------------------------------------
def test_malformed_file_reported_and_skipped_without_card():
    bad = _item("broken.md", "f_bad")
    calls = []
    stderr = io.StringIO()
    state = drive_inbox.empty_state()

    summary = drive_inbox.process_candidates(
        [bad],
        state,
        download_text=lambda item: "# Task: Broken card\n\n## Description\nNo criteria here.\n",
        create_task=lambda **kw: calls.append(kw) or "t_should_not_exist",
        now_iso="2026-12-19T12:00:00Z",
        stdout=io.StringIO(),
        stderr=stderr,
    )

    assert calls == []  # no partial card
    assert summary["ingested"] == []
    assert len(summary["rejected"]) == 1
    assert "Acceptance Criteria" in stderr.getvalue()
    assert state["files"]["f_bad"]["status"] == "rejected"
    assert "Acceptance Criteria" in state["files"]["f_bad"]["reason"]
    assert "task_id" not in state["files"]["f_bad"]


def test_valid_and_malformed_mixed_run():
    good = _item("hello-world.md", "f_good")
    bad = _item("broken.md", "f_bad")
    texts = {
        "f_good": VALID_CARD,
        "f_bad": "# Task: no criteria\n\n## Description\nonly a description\n",
    }
    calls = []
    stderr = io.StringIO()
    stdout = io.StringIO()
    state = drive_inbox.empty_state()

    def fake_create(**kw):
        calls.append(kw)
        return "t_12345678"

    summary = drive_inbox.process_candidates(
        [bad, good],
        state,
        download_text=lambda item: texts[item["id"]],
        create_task=fake_create,
        now_iso="2026-12-19T12:00:00Z",
        stdout=stdout,
        stderr=stderr,
    )

    assert len(calls) == 1
    assert calls[0]["title"] == "Add a smoke test script"
    assert calls[0]["assignee"] == "default"
    assert calls[0]["idempotency_key"] == "drive-inbox-hello-world"
    assert calls[0]["body"] == VALID_CARD
    assert calls[0]["priority"] == 0
    assert summary["ingested"][0]["task_id"] == "t_12345678"
    assert state["files"]["f_good"]["status"] == "ingested"
    assert state["files"]["f_good"]["modifiedTime"] == good["modifiedTime"]
    assert state["files"]["f_good"]["task_id"] == "t_12345678"
    assert "ingested hello-world.md -> t_12345678" in stdout.getvalue()
    assert "rejected broken.md" in stderr.getvalue()


def test_dry_run_creates_no_cards(tmp_path, monkeypatch, capsys):
    items = [_item("hello-world.md", "f1"), _item("second.md", "f2")]
    calls = []
    downloads = []
    monkeypatch.setattr(drive_inbox, "list_inbox", lambda folder_id: items)
    monkeypatch.setattr(drive_inbox, "download_text", lambda item: downloads.append(item["id"]) or VALID_CARD)
    monkeypatch.setattr(drive_inbox, "default_task_creator", lambda **kw: calls.append(kw) or "t_nope")
    monkeypatch.setenv("DRIVE_INBOX_LOG", str(tmp_path / "drive_inbox.log"))

    state_path = tmp_path / "state.json"
    rc = drive_inbox.main(["--dry-run", "--state", str(state_path)])
    out = capsys.readouterr()

    assert rc == 0
    assert calls == []
    assert downloads == []
    assert "would ingest: hello-world.md (f1)" in out.out
    assert "would ingest: second.md (f2)" in out.out
    assert "2 candidate(s)" in out.out
    assert not state_path.exists()  # dry-run does not write state


def test_rerun_with_up_to_date_state_is_silent_and_has_no_writes(tmp_path, monkeypatch, capsys):
    items = [_item("hello-world.md", "f1")]
    calls = []
    downloads = []
    monkeypatch.setattr(drive_inbox, "list_inbox", lambda folder_id: items)
    monkeypatch.setattr(drive_inbox, "download_text", lambda item: downloads.append(item["id"]) or VALID_CARD)
    monkeypatch.setattr(drive_inbox, "default_task_creator", lambda **kw: calls.append(kw) or "t_abc")
    monkeypatch.setenv("DRIVE_INBOX_LOG", str(tmp_path / "drive_inbox.log"))

    state_path = tmp_path / "state.json"

    rc1 = drive_inbox.main(["--state", str(state_path)])
    first = capsys.readouterr()
    assert rc1 == 0
    assert len(calls) == 1
    assert len(downloads) == 1
    assert "ingested hello-world.md -> t_abc" in first.out

    # second run: same state, same file -> silent, no downloads, no card calls
    rc2 = drive_inbox.main(["--state", str(state_path)])
    second = capsys.readouterr()
    assert rc2 == 0
    assert second.out == ""
    assert second.err == ""
    assert len(calls) == 1
    assert len(downloads) == 1
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["files"]["f1"]["modifiedTime"] == "2026-12-19T12:00:00.000Z"
    assert saved["files"]["f1"]["status"] == "ingested"


def test_modified_file_is_reprocessed_with_same_idempotency_key():
    state = {"version": 1, "files": {"f1": {
        "id": "f1", "modifiedTime": "2026-12-19T12:00:00.000Z", "status": "ingested", "task_id": "t_old",
    }}}
    item = _item("hello-world.md", "f1", "2026-12-19T14:00:00.000Z")
    candidates = drive_inbox.select_candidates([item], state)
    assert [c["id"] for c in candidates] == ["f1"]

    calls = []
    drive_inbox.process_candidates(
        candidates, state,
        download_text=lambda it: VALID_CARD,
        create_task=lambda **kw: calls.append(kw) or "t_old",
        stdout=io.StringIO(), stderr=io.StringIO(),
    )
    assert calls[0]["idempotency_key"] == "drive-inbox-hello-world"
    assert state["files"]["f1"]["modifiedTime"] == "2026-12-19T14:00:00.000Z"


def test_card_creation_failure_leaves_file_unrecorded_for_retry():
    item = _item("hello-world.md", "f1")
    state = drive_inbox.empty_state()
    stderr = io.StringIO()

    def failing_create(**kw):
        raise RuntimeError("db locked")

    summary = drive_inbox.process_candidates(
        [item], state,
        download_text=lambda it: VALID_CARD,
        create_task=failing_create,
        stdout=io.StringIO(), stderr=stderr,
    )
    assert summary["errors"] and "db locked" in stderr.getvalue()
    assert "f1" not in state["files"]
    # next run still sees the file as a candidate
    assert [c["id"] for c in drive_inbox.select_candidates([item], state)] == ["f1"]


def test_download_failure_leaves_file_unrecorded_for_retry():
    item = _item("hello-world.md", "f1")
    state = drive_inbox.empty_state()
    stderr = io.StringIO()

    def failing_download(it):
        raise RuntimeError("HTTP 429 rate limit; token=Bearer abc.def")

    summary = drive_inbox.process_candidates(
        [item], state,
        download_text=failing_download,
        create_task=lambda **kw: "t_nope",
        stdout=io.StringIO(), stderr=stderr,
    )
    assert summary["errors"]
    assert "f1" not in state["files"]
    assert "abc.def" not in stderr.getvalue()  # secret-shaped text redacted


def test_main_json_dry_run(tmp_path, monkeypatch, capsys):
    items = [_item("hello-world.md", "f1")]
    monkeypatch.setattr(drive_inbox, "list_inbox", lambda folder_id: items)
    monkeypatch.setenv("DRIVE_INBOX_LOG", str(tmp_path / "drive_inbox.log"))
    state_path = tmp_path / "state.json"

    rc = drive_inbox.main(["--dry-run", "--json", "--state", str(state_path)])
    out = capsys.readouterr()

    assert rc == 0
    payload = json.loads(out.out)
    assert payload["dry_run"] is True
    assert payload["candidates"] == 1
    assert payload["ingested"] == []
    assert payload["candidates_list"][0]["name"] == "hello-world.md"
    assert payload["candidates_list"][0]["idempotency_key"] == "drive-inbox-hello-world"


def test_redact_strips_tokens():
    raw = "failed with Authorization: Bearer sk-abcdefgh12345 and api_key=supersecret"
    cleaned = drive_inbox.redact(raw)
    assert "sk-abcdefgh12345" not in cleaned
    assert "supersecret" not in cleaned
    assert "<redacted>" in cleaned
