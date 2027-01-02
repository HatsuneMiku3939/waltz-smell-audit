"""Unit tests for worker.py backends (agy, claude, codex), registry, and JSON extraction."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from waltz_smell_audit.profile import WorkerConfig
from waltz_smell_audit.worker import (
    WORKER_BACKENDS,
    WorkerError,
    WorkerResult,
    _extract_json_object,
    resolve_worker_fn,
    run_agy_worker,
    run_claude_worker,
    run_codex_worker,
)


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


def test_worker_registry_and_resolve_worker_fn(monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(WORKER_BACKENDS.keys()) == {"agy", "claude", "codex"}
    for name, backend in WORKER_BACKENDS.items():
        assert backend.name == name

    captured: list[dict[str, Any]] = []

    def _fake_claude(**kwargs: Any) -> WorkerResult:
        captured.append(kwargs)
        return WorkerResult(
            structured_output={"ok": True},
            usage={"total_tokens": 10},
            duration_seconds=0.5,
            model=kwargs["model"],
        )

    monkeypatch.setattr("waltz_smell_audit.worker.run_claude_worker", _fake_claude)

    fn = resolve_worker_fn(
        WorkerConfig(backend="claude", binary="/opt/bin/claude-custom", timeout_sec=95)
    )
    res = fn(prompt="hello", schema={"type": "object"}, model="claude-sonnet-4-6")
    assert res.structured_output == {"ok": True}
    assert captured[-1]["claude_bin"] == "/opt/bin/claude-custom"
    assert captured[-1]["timeout_sec"] == 95

    # Explicit timeout_sec overrides WorkerConfig default
    fn(prompt="hello", schema={"type": "object"}, model="claude-sonnet-4-6", timeout_sec=240)
    assert captured[-1]["timeout_sec"] == 240

    with pytest.raises(WorkerError, match="Unknown worker backend"):
        resolve_worker_fn(WorkerConfig(backend="unknown-cli"))


def test_claude_worker_command_flags_structured_output_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    envelope = {
        "type": "result",
        "is_error": False,
        "session_id": "sess-claude-1",
        "duration_ms": 2350,
        "structured_output": {"findings": [{"smell_id": "magic-number"}]},
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_input_tokens": 450,
            "output_tokens_details": {"thinking_tokens": 80},
        },
    }

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=json.dumps(envelope), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    schema = {"type": "object", "properties": {"findings": {"type": "array"}}}
    res = run_claude_worker(
        prompt="scan this file",
        schema=schema,
        model="claude-sonnet-4-6",
        timeout_sec=120,
        claude_bin="/opt/bin/claude",
    )

    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == [
        "/opt/bin/claude",
        "--print",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(schema),
        "--model",
        "claude-sonnet-4-6",
        "--tools",
        "",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--permission-prompts",
        "none",
    ]
    assert kwargs["input"] == "scan this file"
    assert kwargs["cwd"] == tempfile.gettempdir()
    assert kwargs["timeout"] == 120

    assert res.structured_output == {"findings": [{"smell_id": "magic-number"}]}
    assert res.usage == {
        "input_tokens": 1200,
        "output_tokens": 300,
        "thinking_tokens": 80,
        "cache_read_tokens": 450,
        "total_tokens": 1500,
    }
    assert res.duration_seconds == pytest.approx(2.35)
    assert res.conversation_id == "sess-claude-1"
    assert res.model == "claude-sonnet-4-6"


def test_claude_worker_fenced_result_fallback_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Fenced JSON inside `result` when `structured_output` is omitted
    fenced_env = {
        "is_error": False,
        "session_id": "sess-fenced",
        "result": 'Here you go:\n```json\n{"verdicts": []}\n```\n',
        "usage": {"input_tokens": 50, "output_tokens": 25, "total_tokens": 90},
    }
    monkeypatch.setattr(subprocess, "run", _mock_subprocess(json.dumps(fenced_env)))
    res = run_claude_worker(prompt="verify", schema={"type": "object"}, model="claude-haiku-4-5")
    assert res.structured_output == {"verdicts": []}
    assert res.usage["total_tokens"] == 90
    assert res.duration_seconds >= 0.0

    # 2. is_error=True raises WorkerError with result, terminal_reason, and stderr
    err_env = {
        "is_error": True,
        "session_id": "sess-err",
        "terminal_reason": "max_turns",
        "result": "Budget exceeded before final output",
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        _mock_subprocess(json.dumps(err_env), stderr="rate limit warning", returncode=0),
    )
    with pytest.raises(WorkerError) as exc_info:
        run_claude_worker(prompt="verify", schema={"type": "object"}, model="claude-haiku-4-5")
    msg = str(exc_info.value)
    assert "max_turns" in msg
    assert "Budget exceeded" in msg
    assert "rate limit warning" in msg

    # 3. TimeoutExpired and OSError map to WorkerError
    def _raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=30)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(WorkerError, match="claude worker timed out after 30s"):
        run_claude_worker(
            prompt="verify", schema={"type": "object"}, model="claude-haiku-4-5", timeout_sec=30
        )

    def _raise_oserror(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("No such file: claude")

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    with pytest.raises(WorkerError, match="Failed to launch claude worker"):
        run_claude_worker(prompt="verify", schema={"type": "object"}, model="claude-haiku-4-5")


def test_codex_worker_command_flags_jsonl_usage_and_schema_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_schema_paths: list[Path] = []
    observed_schema_payload: list[dict[str, Any]] = []
    calls: list[tuple[list[str], dict[str, Any]]] = []

    jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "thr-codex-9"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "reasoning", "text": "thinking..."},
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": '{"findings": ["old"]}'},
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "text": '```json\n{"findings": [{"smell_id": "god-class"}]}\n```',
                    },
                }
            ),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 2000,
                        "cached_input_tokens": 750,
                        "output_tokens": 400,
                        "reasoning_output_tokens": 120,
                    },
                }
            ),
        ]
    )

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        schema_idx = cmd.index("--output-schema") + 1
        sp = Path(cmd[schema_idx])
        observed_schema_paths.append(sp)
        assert sp.is_file()
        observed_schema_payload.append(json.loads(sp.read_text(encoding="utf-8")))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=jsonl, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    schema = {"type": "object", "required": ["findings"]}
    res = run_codex_worker(
        prompt="scan batch",
        schema=schema,
        model="gpt-5.4",
        timeout_sec=150,
        codex_bin="/opt/bin/codex",
    )

    assert len(calls) == 1
    cmd, kwargs = calls[0]
    schema_path = observed_schema_paths[0]
    assert observed_schema_payload[0] == schema
    assert not schema_path.exists()
    assert cmd == [
        "/opt/bin/codex",
        "exec",
        "--json",
        "--output-schema",
        str(schema_path),
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--ephemeral",
        "--color",
        "never",
        "--model",
        "gpt-5.4",
        "-",
    ]
    assert kwargs["input"] == "scan batch"
    assert kwargs["cwd"] == tempfile.gettempdir()
    assert kwargs["timeout"] == 150

    assert res.structured_output == {"findings": [{"smell_id": "god-class"}]}
    assert res.conversation_id == "thr-codex-9"
    assert res.duration_seconds >= 0.0
    assert res.usage == {
        "input_tokens": 2000,
        "output_tokens": 400,
        "thinking_tokens": 120,
        "cache_read_tokens": 750,
        "total_tokens": 2400,
    }


def test_codex_worker_turn_failed_timeout_and_oserror_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. turn.failed event raises WorkerError
    failed_jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "thr-fail"}),
            json.dumps({"type": "turn.failed", "error": {"message": "context limit reached"}}),
        ]
    )
    monkeypatch.setattr(subprocess, "run", _mock_subprocess(failed_jsonl, returncode=1))
    with pytest.raises(WorkerError) as exc_info:
        run_codex_worker(prompt="scan", schema={"type": "object"}, model="gpt-5.4")
    assert "context limit reached" in str(exc_info.value)
    assert "thr-fail" in str(exc_info.value)

    # 2. TimeoutExpired cleans up temp schema file and raises WorkerError
    leaked_paths: list[Path] = []

    def _raise_timeout(cmd: list[str], **kwargs: Any) -> Any:
        leaked_paths.append(Path(cmd[cmd.index("--output-schema") + 1]))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=45)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(WorkerError, match="codex worker timed out after 45s"):
        run_codex_worker(prompt="scan", schema={"type": "object"}, model="gpt-5.4", timeout_sec=45)
    assert not leaked_paths[-1].exists()

    # 3. OSError cleans up temp schema file and raises WorkerError
    def _raise_oserror(cmd: list[str], **kwargs: Any) -> Any:
        leaked_paths.append(Path(cmd[cmd.index("--output-schema") + 1]))
        raise FileNotFoundError("No such file: codex")

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    with pytest.raises(WorkerError, match="Failed to launch codex worker"):
        run_codex_worker(prompt="scan", schema={"type": "object"}, model="gpt-5.4")
    assert not leaked_paths[-1].exists()


def test_codex_worker_transient_error_recovers_and_empty_model_omits_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    recovered_jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "thr-reconnect"}),
            json.dumps({"type": "error", "message": "Reconnecting... 1/5"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": '{"findings": []}'},
                }
            ),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                }
            ),
        ]
    )

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=recovered_jsonl, stderr=""
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    res = run_codex_worker(prompt="scan", schema={"type": "object"}, model="")

    assert len(calls) == 1
    assert "--model" not in calls[0]
    assert res.structured_output == {"findings": []}
    assert res.conversation_id == "thr-reconnect"
    assert res.model == ""

    # Transient error without turn.completed (or non-zero exit) is still fatal
    incomplete_jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "thr-drop"}),
            json.dumps({"type": "error", "message": "Reconnecting... 5/5"}),
        ]
    )
    monkeypatch.setattr(subprocess, "run", _mock_subprocess(incomplete_jsonl, returncode=0))
    with pytest.raises(WorkerError, match="Reconnecting... 5/5"):
        run_codex_worker(prompt="scan", schema={"type": "object"}, model="gpt-5.4")

    monkeypatch.setattr(subprocess, "run", _mock_subprocess(incomplete_jsonl, returncode=1))
    with pytest.raises(WorkerError, match="Reconnecting... 5/5"):
        run_codex_worker(prompt="scan", schema={"type": "object"}, model="gpt-5.4")
