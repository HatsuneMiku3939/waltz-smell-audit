"""Unit tests for worker.py JSON extraction fallback, print_timeout handling, and diagnostics."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from waltz_smell_audit.worker import WorkerError, _extract_json_object, run_agy_worker


def test_extract_json_object_variants() -> None:
    assert _extract_json_object('{"ok": true}') == {"ok": True}
    assert _extract_json_object('Here is the JSON:\n```json\n{"a": 1, "b": [2]}\n```\nDone.') == {
        "a": 1,
        "b": [2],
    }
    assert _extract_json_object('Note: {"x": "y"} trailing text') == {"x": "y"}
    assert _extract_json_object("[1, 2, 3]") is None
    assert _extract_json_object("") is None
    assert _extract_json_object("no json here") is None


def _mock_subprocess(stdout: str, stderr: str = "", returncode: int = 0) -> Any:
    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0], returncode=returncode, stdout=stdout, stderr=stderr
        )

    return _fake_run


def test_worker_reports_print_timeout_with_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = json.dumps(
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-timeout-1",
                "status": "SUCCESS",
                "finished_reason": "print_timeout",
                "response": "",
                "structured_output": None,
                "duration_seconds": 216.5,
                "usage": {"total_tokens": 1000},
            },
        }
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        _mock_subprocess(stream, stderr="[agy] print timeout after 4m0s"),
    )

    with pytest.raises(WorkerError) as exc_info:
        run_agy_worker(prompt="plan", schema={"type": "object"}, model="gemini-4-neon-high")

    msg = str(exc_info.value)
    assert "print_timeout" in msg
    assert "model=gemini-4-neon-high" in msg
    assert "conversation_id=conv-timeout-1" in msg
    assert "duration=216.5s" in msg
    assert "structured_output_type=NoneType" in msg
    assert "print timeout after 4m0s" in msg


def test_worker_falls_back_to_fenced_json_response(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = json.dumps(
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-fenced-1",
                "status": "SUCCESS",
                "response": 'Sure:\n```json\n{"title": "Plan"}\n```\n',
                "structured_output": None,
                "duration_seconds": 3.2,
                "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
            },
        }
    )
    monkeypatch.setattr(subprocess, "run", _mock_subprocess(stream))

    res = run_agy_worker(prompt="plan", schema={"type": "object"}, model="gemini-4-neon-high")
    assert res.structured_output == {"title": "Plan"}
    assert res.conversation_id == "conv-fenced-1"


def test_worker_unparseable_response_includes_head_and_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_bad = "START_TEXT " + ("x" * 250) + " END_TEXT"
    stream = json.dumps(
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-bad-1",
                "status": "SUCCESS",
                "response": long_bad,
                "structured_output": None,
                "duration_seconds": 12.0,
                "usage": {},
            },
        }
    )
    monkeypatch.setattr(subprocess, "run", _mock_subprocess(stream))

    with pytest.raises(WorkerError) as exc_info:
        run_agy_worker(prompt="plan", schema={"type": "object"}, model="gemini-4-neon-high")

    msg = str(exc_info.value)
    assert "model=gemini-4-neon-high" in msg
    assert "conversation_id=conv-bad-1" in msg
    assert "response_len=" in msg
    assert "START_TEXT" in msg
    assert "END_TEXT" in msg
