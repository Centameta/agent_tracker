"""Offline tests for provider_429_report.py (per-hour/per-provider 429 counts)."""
from __future__ import annotations

import json

import pytest

import provider_429_report as report

SID = "local-" + "a" * 64
OTHER = "local-" + "b" * 64

API_LINE = (
    "2026-12-21 02:05:45,276 WARNING [{sid}] agent.conversation_loop: API call failed "
    "(attempt 1/3) error_type=RateLimitError thread=MainThread:1 provider={prov} "
    "base_url=https://example.invalid/v1 model=m summary=HTTP 429: slow down"
)
STREAM_LINE = (
    "2026-12-21 02:05:45,232 ERROR [{sid}] agent.chat_completion_helpers: "
    "Streaming failed before delivery: Error code: 429 - {{'error': {{'code': 'concurrency_limit'}}}}"
)
RETRY_LINE = (
    "2026-12-21 02:05:45,280 WARNING [{sid}] agent.conversation_loop: Retrying API call "
    "in 1.0s (attempt 1/3) thread=MainThread:1 provider={prov} policy=default "
    "error=Error code: 429 - {{'error': {{'code': 'concurrency_limit'}}}}"
)
TRACEBACK_LINE = (
    "openai.RateLimitError: Error code: 429 - {'error': {'code': 'concurrency_limit'}}"
)


def _api(ts: str, provider: str, sid: str = SID) -> str:
    return API_LINE.format(sid=sid, prov=provider).replace("2026-12-21 02:05:45,276", ts)


def _stream(ts: str, sid: str = SID) -> str:
    return STREAM_LINE.format(sid=sid).replace("2026-12-21 02:05:45,232", ts)


def _retry(ts: str, provider: str, sid: str = SID) -> str:
    return RETRY_LINE.format(sid=sid, prov=provider).replace("2026-12-21 02:05:45,280", ts)


def _write(tmp_path, lines, name="errors.log"):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_parse_record_detects_provider_and_hour():
    rec = report.parse_record(_api("2026-12-21 10:07:00,100", "tokenlab-amd"))
    assert rec is not None
    assert rec["provider"] == "tokenlab-amd"
    assert rec["hour"] == "2026-12-21 10:00"
    assert rec["session"] == SID
    assert rec["kind"] == "api"


def test_bare_429_digits_in_timestamp_and_session_id_are_ignored(tmp_path):
    lines = [
        "2026-12-21 16:06:34,429 WARNING [local-" + "429" * 21 + "429] "
        "agent.message_sanitization: Normalized provider-minted parallel tool-call ids",
        "2026-12-21 23:19:11,429 WARNING speech.voice.live: GPT-Live: sign-in unavailable",
    ]
    path = _write(tmp_path, lines)
    assert report.collect_events([path]) == []


def test_streaming_and_retry_lines_do_not_double_count_one_attempt(tmp_path):
    lines = [
        _stream("2026-12-21 02:05:45,232"),
        TRACEBACK_LINE,
        _api("2026-12-21 02:05:45,276", "custom"),
        _retry("2026-12-21 02:05:45,280", "custom"),
    ]
    path = _write(tmp_path, lines)
    events = report.collect_events([path])
    assert len(events) == 1
    assert events[0]["provider"] == "custom"
    assert events[0]["hour"] == "2026-12-21 02:00"


def test_streaming_only_line_counts_as_unknown_provider(tmp_path):
    lines = [_stream("2026-12-21 03:00:00,100", sid=OTHER)]
    path = _write(tmp_path, lines)
    events = report.collect_events([path])
    assert len(events) == 1
    assert events[0]["provider"] == "unknown"


def test_two_providers_in_same_session_and_second_count_separately(tmp_path):
    lines = [
        _stream("2026-12-21 02:24:26,150"),
        _api("2026-12-21 02:24:26,170", "tokenlab-amd"),
        _api("2026-12-21 02:24:26,364", "opencode-zen"),
    ]
    path = _write(tmp_path, lines)
    summary = report.summarize(report.collect_events([path]))
    assert summary["total"] == 2
    assert summary["by_provider"] == {"opencode-zen": 1, "tokenlab-amd": 1}


def test_other_429_records_are_counted_with_provider_or_unknown(tmp_path):
    lines = [
        "2026-12-19 01:15:49,373 ERROR cron.scheduler: Job 'Kanban inbox ingestion' "
        "failed: RuntimeError: HTTP 429: Your subscription allows 1 request at a time",
        "2026-12-19 17:47:48,221 ERROR tools.vision_tools: Error analyzing image: "
        "Error code: 429 - {'error': {'code': 'concurrency_limit'}}",
    ]
    path = _write(tmp_path, lines)
    summary = report.summarize(report.collect_events([path]))
    assert summary["total"] == 2
    assert summary["by_provider"] == {"unknown": 2}
    assert summary["by_hour_provider"] == [
        {"hour": "2026-12-19 01:00", "provider": "unknown", "count": 1},
        {"hour": "2026-12-19 17:00", "provider": "unknown", "count": 1},
    ]


def test_per_hour_per_provider_grouping_and_ordering(tmp_path):
    lines = [
        _api("2026-12-21 10:00:01,000", "tokenlab-amd"),
        _api("2026-12-21 10:30:01,000", "tokenlab-amd", sid=OTHER),
        _api("2026-12-21 10:31:01,000", "custom", sid=OTHER),
        _api("2026-12-21 02:00:01,000", "custom"),
    ]
    path = _write(tmp_path, lines)
    summary = report.summarize(report.collect_events([path]))
    assert summary["total"] == 4
    assert summary["window"] == {"first_hour": "2026-12-21 02:00", "last_hour": "2026-12-21 10:00"}
    assert summary["by_hour_provider"] == [
        {"hour": "2026-12-21 02:00", "provider": "custom", "count": 1},
        {"hour": "2026-12-21 10:00", "provider": "custom", "count": 1},
        {"hour": "2026-12-21 10:00", "provider": "tokenlab-amd", "count": 2},
    ]
    assert summary["by_provider"] == {"tokenlab-amd": 2, "custom": 2}


def test_include_rotated_reads_numbered_siblings_only(tmp_path):
    _write(tmp_path, [_api("2026-12-21 10:00:01,000", "tokenlab-amd")])
    _write(tmp_path, [_api("2026-12-18 01:00:01,000", "custom")], name="errors.log.1")
    _write(tmp_path, [_api("2026-12-17 01:00:01,000", "custom")], name="errors.log.bak")
    base = tmp_path / "errors.log"

    plain = report.build_report(base)
    assert plain["total"] == 1
    assert plain["logs"] == [str(base)]

    rotated = report.build_report(base, include_rotated=True)
    assert rotated["total"] == 2
    assert rotated["logs"] == [str(base), str(tmp_path / "errors.log.1")]


def test_cli_markdown_exits_zero(tmp_path, capsys):
    path = _write(tmp_path, [_api("2026-12-21 10:00:01,000", "tokenlab-amd")])
    rc = report.main(["--log", str(path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "# Provider 429 report" in out
    assert "| 2026-12-21 10:00 | tokenlab-amd | 1 |" in out
    assert "- 429 events: 1" in out


def test_cli_json_and_version(tmp_path, capsys):
    path = _write(tmp_path, [_api("2026-12-21 10:00:01,000", "tokenlab-amd")])
    rc = report.main(["--log", str(path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["version"] == report.__version__
    assert payload["total"] == 1
    assert payload["by_provider"] == {"tokenlab-amd": 1}

    with pytest.raises(SystemExit) as exc:
        report.main(["--version"])
    assert exc.value.code == 0
    assert report.__version__ in capsys.readouterr().out


def test_cli_empty_log_exits_zero_with_no_events(tmp_path, capsys):
    path = _write(tmp_path, ["2026-12-21 10:00:01,000 INFO agent: nothing to see"])
    rc = report.main(["--log", str(path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "No 429 events found." in out


def test_cli_missing_log_exits_two(tmp_path, capsys):
    rc = report.main(["--log", str(tmp_path / "missing.log")])
    assert rc == 2
    assert "log file not found" in capsys.readouterr().err
