"""Isolated `agy` CLI child worker runner with JSON Schema enforcement."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    """Raised when an isolated agy worker fails or returns invalid structured output."""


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
