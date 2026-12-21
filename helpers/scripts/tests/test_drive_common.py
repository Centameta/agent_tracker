"""Offline tests for drive_common.gdrive / download_bytes — zero live calls."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

import drive_common  # noqa: E402
from drive_common import ApiCounter, ConnectorError, download_bytes, gdrive  # noqa: E402


def test_gdrive_prefixes_short_op_and_unwraps_data(monkeypatch):
    seen = {}

    def fake_dispatch(name, args, call_id):
        seen["name"] = name
        seen["args"] = args
        return json.dumps({"response": {"successful": True, "data": {"files": [{"id": "f1"}]}}})

    monkeypatch.setattr(drive_common, "dispatch_connector_call", fake_dispatch)
    counter = ApiCounter()
    data = gdrive(counter, "FIND_FILE", {"folder_id": "x"})
    assert seen["name"] == "connectors__googledrive__FIND_FILE"
    assert data == {"files": [{"id": "f1"}]}
    assert counter.ops["FIND_FILE"] == 1
    assert counter.errors == 0


def test_gdrive_maps_error_payload_to_connector_error(monkeypatch):
    monkeypatch.setattr(
        drive_common,
        "dispatch_connector_call",
        lambda name, args, call_id: json.dumps(
            {"error": {"code": "429", "message": "Daily Limit Exceeded"}}
        ),
    )
    counter = ApiCounter()
    with pytest.raises(ConnectorError) as exc:
        gdrive(counter, "LIST_CHANGES", {"pageToken": "t"})
    assert exc.value.code == "429"
    assert counter.ops["LIST_CHANGES"] == 1
    assert counter.errors == 1


def test_gdrive_maps_unsuccessful_response(monkeypatch):
    monkeypatch.setattr(
        drive_common,
        "dispatch_connector_call",
        lambda name, args, call_id: json.dumps(
            {"response": {"successful": False, "error": {"code": "403", "message": "Forbidden"}}}
        ),
    )
    counter = ApiCounter()
    with pytest.raises(ConnectorError) as exc:
        gdrive(counter, "FIND_FILE", {})
    assert exc.value.code == "403"
    assert counter.errors == 1


def test_download_bytes_reads_returned_local_path(tmp_path, monkeypatch):
    src = tmp_path / "dl.md"
    src.write_text("# hello", encoding="utf-8")
    monkeypatch.setattr(
        drive_common,
        "dispatch_connector_call",
        lambda name, args, call_id: json.dumps(
            {"response": {"successful": True, "data": {"downloaded_file_content": {"path": str(src)}}}}
        ),
    )
    counter = ApiCounter()
    assert download_bytes(counter, "f1") == b"# hello"
    assert counter.ops["DOWNLOAD_FILE"] == 1
    assert not src.exists()  # temp file cleaned up after read


def test_download_bytes_raises_without_path(monkeypatch):
    monkeypatch.setattr(
        drive_common,
        "dispatch_connector_call",
        lambda name, args, call_id: json.dumps({"response": {"successful": True, "data": {}}}),
    )
    with pytest.raises(ConnectorError) as exc:
        download_bytes(ApiCounter(), "f1")
    assert exc.value.code == "DOWNLOAD_FAILED"
