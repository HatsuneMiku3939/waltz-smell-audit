"""Isolated CLI child worker runners (`agy`, `claude`, `codex`) with JSON Schema enforcement."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, Protocol

from waltz_smell_audit.profile import WorkerConfig

# Minimal whitelisted environment variables passed to isolated child workers
_ENV_WHITELIST = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "TMPDIR",
)


class WorkerError(RuntimeError):
    """Raised when an isolated CLI worker fails or returns invalid structured output."""


@dataclass(frozen=True)
class WorkerResult:
    structured_output: dict[str, Any]
    usage: dict[str, int]
    duration_seconds: float
    model: str
    conversation_id: str = ""


def _build_worker_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in _ENV_WHITELIST}


_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def _extract_json_object(raw_resp: str) -> dict[str, Any] | None:
    """Safely extract a JSON object from raw text, fenced ```json``` blocks, or surrounding prose."""
    text = raw_resp.strip()
    if not text:
        return None

    # 1. Direct JSON parse
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 2. Markdown code-fence extraction (```json ... ```)
    for match in _FENCED_JSON_RE.finditer(text):
        candidate = match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # 3. Leading/trailing prose around a JSON object
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            parsed, _ = decoder.raw_decode(text, idx)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
        idx = text.find("{", idx + 1)

    return None


def _format_worker_diagnostics(
    *,
    model: str,
    envelope: dict[str, Any],
    stderr: str,
) -> str:
    conv_id = str(envelope.get("conversation_id", ""))
    duration = envelope.get("duration_seconds")
    finished_reason = envelope.get("finished_reason")
    so_type = type(envelope.get("structured_output")).__name__
    raw_resp = envelope.get("response")
    resp_str = raw_resp if isinstance(raw_resp, str) else repr(raw_resp)
    resp_len = len(resp_str)
    head = resp_str[:160].replace("\n", "\\n")
    tail = resp_str[-160:].replace("\n", "\\n") if resp_len > 160 else ""
    parts = [
        f"model={model}",
        f"conversation_id={conv_id or 'none'}",
        f"duration={duration}s",
        f"finished_reason={finished_reason}",
        f"structured_output_type={so_type}",
        f"response_len={resp_len}",
    ]
    if head:
        parts.append(f"response_head={head!r}")
    if tail:
        parts.append(f"response_tail={tail!r}")
    stderr_snippet = stderr.strip()[:240].replace("\n", " | ")
    if stderr_snippet:
        parts.append(f"stderr={stderr_snippet!r}")
    return ", ".join(parts)


def run_agy_worker(
    *,
    prompt: str,
    schema: dict[str, Any],
    model: str,
    timeout_sec: int = 180,
    agy_bin: str = "agy",
) -> WorkerResult:
    """Invoke `agy` in isolated stream-json stdin mode with JSON Schema enforcement.

    Passing the prompt over stdin (`--input-format stream-json`) avoids Linux's
    128 KB single-argv limit (`E2BIG`) on large file batches.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(schema, tf)
        schema_path = Path(tf.name)

    cmd = [
        agy_bin,
        "--model",
        model,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--json-schema",
        str(schema_path),
        "--disable-slash-commands",
        "--sandbox",
        "--print-timeout",
        f"{timeout_sec}s",
    ]
    ndjson_input = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    try:
        proc = subprocess.run(
            cmd,
            input=ndjson_input,
            capture_output=True,
            text=True,
            cwd=tempfile.gettempdir(),
            env=_build_worker_env(),
            timeout=timeout_sec + 15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerError(f"agy worker timed out after {timeout_sec}s (model={model})") from exc
    except OSError as exc:
        raise WorkerError(f"Failed to launch agy worker '{agy_bin}': {exc}") from exc
    finally:
        schema_path.unlink(missing_ok=True)

    if proc.returncode != 0:
        err_excerpt = (proc.stderr or proc.stdout or "").strip()[:400]
        raise WorkerError(
            f"agy worker failed (exit={proc.returncode}, model={model}): {err_excerpt}"
        )

    envelope: dict[str, Any] | None = None
    for line in reversed(proc.stdout.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(obj, dict)
            and obj.get("event") == "result"
            and isinstance(obj.get("result"), dict)
        ):
            envelope = obj["result"]
            break

    if envelope is None:
        raise WorkerError(f"agy worker stream missing final result event: {proc.stdout[-300:]}")

    if envelope.get("status") != "SUCCESS":
        diag = _format_worker_diagnostics(model=model, envelope=envelope, stderr=proc.stderr)
        raise WorkerError(
            f"agy worker did not succeed: status={envelope.get('status')} "
            f"error={envelope.get('error')} ({diag})"
        )

    if envelope.get("finished_reason") == "print_timeout":
        diag = _format_worker_diagnostics(model=model, envelope=envelope, stderr=proc.stderr)
        raise WorkerError(
            f"agy worker hit print_timeout before producing structured output ({diag})"
        )

    structured = envelope.get("structured_output")
    if not isinstance(structured, dict):
        raw_resp = envelope.get("response", "")
        extracted = _extract_json_object(raw_resp) if isinstance(raw_resp, str) else None
        if extracted is None:
            diag = _format_worker_diagnostics(model=model, envelope=envelope, stderr=proc.stderr)
            raise WorkerError(f"agy worker response missing valid structured_output ({diag})")
        structured = extracted

    usage_raw = envelope.get("usage") or {}
    usage = {
        "input_tokens": int(usage_raw.get("input_tokens", 0)),
        "output_tokens": int(usage_raw.get("output_tokens", 0)),
        "thinking_tokens": int(usage_raw.get("thinking_tokens", 0)),
        "cache_read_tokens": int(usage_raw.get("cache_read_tokens", 0)),
        "total_tokens": int(usage_raw.get("total_tokens", 0)),
    }
    return WorkerResult(
        structured_output=structured,
        usage=usage,
        duration_seconds=float(envelope.get("duration_seconds", 0.0)),
        model=model,
        conversation_id=str(envelope.get("conversation_id", "")),
    )


def _parse_claude_envelope(stdout: str) -> dict[str, Any] | None:
    """Parse the single JSON envelope emitted by `claude --print --output-format json`."""
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    return _extract_json_object(text)


def _parse_claude_usage(usage_raw: Any) -> dict[str, int]:
    """Normalize Claude CLI usage fields into the canonical WorkerResult usage dict."""
    raw = usage_raw if isinstance(usage_raw, dict) else {}
    output_details = raw.get("output_tokens_details")
    details = output_details if isinstance(output_details, dict) else {}
    input_tokens = int(raw.get("input_tokens") or 0)
    output_tokens = int(raw.get("output_tokens") or 0)
    thinking_tokens = int(details.get("thinking_tokens") or 0)
    cache_read_tokens = int(raw.get("cache_read_input_tokens") or 0)
    raw_total = raw.get("total_tokens")
    total_tokens = int(raw_total) if raw_total is not None else (input_tokens + output_tokens)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "cache_read_tokens": cache_read_tokens,
        "total_tokens": total_tokens,
    }


def _format_claude_error(
    *,
    returncode: int,
    model: str,
    envelope: dict[str, Any] | None,
    stdout: str,
    stderr: str,
) -> str:
    parts = [f"exit={returncode}", f"model={model}"]
    if envelope is not None:
        session_id = str(envelope.get("session_id") or "")
        if session_id:
            parts.append(f"session_id={session_id}")
        terminal_reason = envelope.get("terminal_reason")
        if terminal_reason:
            parts.append(f"terminal_reason={terminal_reason}")
        result_val = envelope.get("result")
        if result_val:
            parts.append(f"result={str(result_val).strip()[:300]}")
    stderr_excerpt = (stderr or "").strip()[:300]
    if stderr_excerpt:
        parts.append(f"stderr={stderr_excerpt}")
    elif envelope is None and stdout.strip():
        parts.append(f"stdout={stdout.strip()[:300]}")
    return ", ".join(parts)


def run_claude_worker(
    *,
    prompt: str,
    schema: dict[str, Any],
    model: str,
    timeout_sec: int = 180,
    claude_bin: str = "claude",
) -> WorkerResult:
    """Invoke `claude` in isolated print/JSON mode with tools disabled and stdin prompt transport."""
    cmd = [
        claude_bin,
        "--print",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(schema),
        "--model",
        model,
        "--tools",
        "",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--permission-prompts",
        "none",
    ]
    started_at = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            cwd=tempfile.gettempdir(),
            env=_build_worker_env(),
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerError(f"claude worker timed out after {timeout_sec}s (model={model})") from exc
    except OSError as exc:
        raise WorkerError(f"Failed to launch claude worker '{claude_bin}': {exc}") from exc
    elapsed = time.monotonic() - started_at

    envelope = _parse_claude_envelope(proc.stdout)
    if proc.returncode != 0 or (envelope is not None and envelope.get("is_error") is True):
        diag = _format_claude_error(
            returncode=proc.returncode,
            model=model,
            envelope=envelope,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
        raise WorkerError(f"claude worker failed ({diag})")

    if envelope is None:
        raise WorkerError(
            f"claude worker returned non-JSON output (model={model}): {proc.stdout[-300:]}"
        )

    structured = envelope.get("structured_output")
    if not isinstance(structured, dict):
        raw_result = envelope.get("result", "")
        extracted = _extract_json_object(raw_result) if isinstance(raw_result, str) else None
        if extracted is None:
            diag = _format_claude_error(
                returncode=proc.returncode,
                model=model,
                envelope=envelope,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
            raise WorkerError(f"claude worker response missing valid structured_output ({diag})")
        structured = extracted

    duration_ms = envelope.get("duration_ms")
    duration_seconds = (
        float(duration_ms) / 1000.0
        if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool)
        else elapsed
    )
    return WorkerResult(
        structured_output=structured,
        usage=_parse_claude_usage(envelope.get("usage")),
        duration_seconds=duration_seconds,
        model=model,
        conversation_id=str(envelope.get("session_id") or ""),
    )


def _extract_codex_error_message(event: dict[str, Any]) -> str:
    err_obj = event.get("error")
    if isinstance(err_obj, dict) and err_obj.get("message"):
        return str(err_obj["message"])
    if isinstance(err_obj, str) and err_obj.strip():
        return err_obj.strip()
    msg = event.get("message")
    if msg:
        return str(msg)
    return json.dumps(event)


def _parse_codex_jsonl(
    stdout: str,
) -> tuple[str, str | None, dict[str, Any], list[str], list[str], bool]:
    """Extract thread_id, agent_message, usage, turn.failed, transient errors, and completion."""
    thread_id = ""
    last_agent_text: str | None = None
    usage_raw: dict[str, Any] = {}
    turn_failed_errors: list[str] = []
    transient_errors: list[str] = []
    turn_completed = False

    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        ev_type = obj.get("type")
        if ev_type == "thread.started":
            thread_id = str(obj.get("thread_id") or "")
        elif ev_type == "turn.failed":
            turn_failed_errors.append(_extract_codex_error_message(obj))
        elif ev_type == "error":
            transient_errors.append(_extract_codex_error_message(obj))
        elif ev_type == "item.completed":
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str):
                    last_agent_text = text
        elif ev_type == "turn.completed":
            turn_completed = True
            turn_usage = obj.get("usage")
            if isinstance(turn_usage, dict):
                usage_raw = turn_usage

    return (
        thread_id,
        last_agent_text,
        usage_raw,
        turn_failed_errors,
        transient_errors,
        turn_completed,
    )


def _raise_codex_error(
    *,
    model: str,
    thread_id: str,
    errors: list[str],
    stderr: str,
    returncode: int | None = None,
) -> NoReturn:
    stderr_excerpt = (stderr or "").strip()[:240]
    suffix = f", stderr={stderr_excerpt!r}" if stderr_excerpt else ""
    exit_part = f"exit={returncode}, " if returncode is not None else ""
    raise WorkerError(
        f"codex worker failed ({exit_part}model={model}, thread_id={thread_id or 'none'}): "
        f"{'; '.join(errors)}{suffix}"
    )


def run_codex_worker(
    *,
    prompt: str,
    schema: dict[str, Any],
    model: str,
    timeout_sec: int = 180,
    codex_bin: str = "codex",
) -> WorkerResult:
    """Invoke `codex exec` in isolated read-only ephemeral JSONL mode with stdin prompt transport."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(schema, tf)
        schema_path = Path(tf.name)

    cmd = [
        codex_bin,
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
    ]
    if model.strip():
        cmd.extend(["--model", model])
    cmd.append("-")
    started_at = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            cwd=tempfile.gettempdir(),
            env=_build_worker_env(),
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerError(f"codex worker timed out after {timeout_sec}s (model={model})") from exc
    except OSError as exc:
        raise WorkerError(f"Failed to launch codex worker '{codex_bin}': {exc}") from exc
    finally:
        schema_path.unlink(missing_ok=True)
    elapsed = time.monotonic() - started_at

    (
        thread_id,
        last_agent_text,
        usage_raw,
        turn_failed_errors,
        transient_errors,
        turn_completed,
    ) = _parse_codex_jsonl(proc.stdout)

    if turn_failed_errors:
        _raise_codex_error(
            model=model,
            thread_id=thread_id,
            errors=turn_failed_errors,
            stderr=proc.stderr,
        )

    if proc.returncode != 0:
        if transient_errors:
            _raise_codex_error(
                model=model,
                thread_id=thread_id,
                errors=transient_errors,
                stderr=proc.stderr,
                returncode=proc.returncode,
            )
        err_excerpt = (proc.stderr or proc.stdout or "").strip()[:400]
        raise WorkerError(
            f"codex worker failed (exit={proc.returncode}, model={model}): {err_excerpt}"
        )

    structured = _extract_json_object(last_agent_text) if last_agent_text is not None else None
    if transient_errors and (not turn_completed or structured is None):
        _raise_codex_error(
            model=model,
            thread_id=thread_id,
            errors=transient_errors,
            stderr=proc.stderr,
        )

    if last_agent_text is None:
        raise WorkerError(
            f"codex worker stream missing agent_message (model={model}, "
            f"thread_id={thread_id or 'none'}): {proc.stdout[-300:]}"
        )

    if structured is None:
        raise WorkerError(
            f"codex worker agent_message missing valid JSON object (model={model}, "
            f"thread_id={thread_id or 'none'}): {last_agent_text[:240]!r}"
        )

    input_tokens = int(usage_raw.get("input_tokens") or 0)
    output_tokens = int(usage_raw.get("output_tokens") or 0)
    usage = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": int(usage_raw.get("reasoning_output_tokens") or 0),
        "cache_read_tokens": int(usage_raw.get("cached_input_tokens") or 0),
        "total_tokens": input_tokens + output_tokens,
    }
    return WorkerResult(
        structured_output=structured,
        usage=usage,
        duration_seconds=elapsed,
        model=model,
        conversation_id=thread_id,
    )


class WorkerBackend(Protocol):
    """Strategy interface for isolated read-only LLM CLI workers."""

    name: str

    def run(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        model: str,
        timeout_sec: int = 180,
        binary: str | None = None,
    ) -> WorkerResult: ...


class AgyWorkerBackend:
    """Isolated `agy` CLI worker backend."""

    name: str = "agy"

    def run(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        model: str,
        timeout_sec: int = 180,
        binary: str | None = None,
    ) -> WorkerResult:
        return run_agy_worker(
            prompt=prompt,
            schema=schema,
            model=model,
            timeout_sec=timeout_sec,
            agy_bin=binary or "agy",
        )


class ClaudeWorkerBackend:
    """Isolated `claude` CLI worker backend."""

    name: str = "claude"

    def run(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        model: str,
        timeout_sec: int = 180,
        binary: str | None = None,
    ) -> WorkerResult:
        return run_claude_worker(
            prompt=prompt,
            schema=schema,
            model=model,
            timeout_sec=timeout_sec,
            claude_bin=binary or "claude",
        )


class CodexWorkerBackend:
    """Isolated `codex` CLI worker backend."""

    name: str = "codex"

    def run(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        model: str,
        timeout_sec: int = 180,
        binary: str | None = None,
    ) -> WorkerResult:
        return run_codex_worker(
            prompt=prompt,
            schema=schema,
            model=model,
            timeout_sec=timeout_sec,
            codex_bin=binary or "codex",
        )


WORKER_BACKENDS: dict[str, WorkerBackend] = {
    "agy": AgyWorkerBackend(),
    "claude": ClaudeWorkerBackend(),
    "codex": CodexWorkerBackend(),
}


def resolve_worker_fn(config: WorkerConfig) -> Callable[..., WorkerResult]:
    """Resolve a ``WorkerConfig`` into a bound worker callable."""
    backend = WORKER_BACKENDS.get(config.backend)
    if backend is None:
        raise WorkerError(f"Unknown worker backend: {config.backend!r}")
    default_timeout = config.timeout_sec
    binary = config.binary

    def _invoke(
        *,
        prompt: str,
        schema: dict[str, Any],
        model: str,
        timeout_sec: int = default_timeout,
    ) -> WorkerResult:
        return backend.run(
            prompt=prompt,
            schema=schema,
            model=model,
            timeout_sec=timeout_sec,
            binary=binary,
        )

    return _invoke
