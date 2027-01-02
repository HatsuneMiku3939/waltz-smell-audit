"""TypeScript official Compiler API hybrid backend powered by Node + bundled ESM helper."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from waltz_smell_audit.languages.base import (
    FileIR,
    FunctionMetric,
    ImportRef,
    LanguageIR,
    SyntaxErrorRecord,
)
from waltz_smell_audit.profile import RepoProfile

_SCRIPT_PATH = Path(__file__).resolve().parent / "scripts" / "ts_ir_extract.mjs"
_ENV_WHITELIST = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")


def find_node_binary() -> str | None:
    """Return the path to the ``node`` binary on PATH, if installed."""
    return shutil.which("node")


def _ts_search_dirs(profile: RepoProfile) -> list[Path]:
    """Return deduplicated existing directories to search for ``node_modules/typescript``."""
    repo_root = profile.repo_path.resolve()
    candidates = [repo_root]
    for root_rel in (*profile.typescript_roots, *profile.javascript_roots):
        target = (repo_root / root_rel).resolve()
        if target.is_file():
            target = target.parent
        candidates.append(target)

    dirs: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate.is_dir() and candidate not in seen:
            seen.add(candidate)
            dirs.append(candidate)
    return dirs


def _has_typescript_package(start_dir: Path) -> bool:
    """Return True if ``node_modules/typescript/package.json`` exists at or above ``start_dir``."""
    cur = start_dir.resolve()
    for directory in (cur, *cur.parents):
        if (directory / "node_modules" / "typescript" / "package.json").is_file():
            return True
    return False


def is_ts_official_available(profile: RepoProfile) -> bool:
    """Return True when ``node``, the bundled helper, and target ``typescript`` are available."""
    if find_node_binary() is None or not _SCRIPT_PATH.is_file():
        return False
    return any(_has_typescript_package(directory) for directory in _ts_search_dirs(profile))


def _build_minimal_env() -> dict[str, str]:
    """Build a minimal whitelisted environment for the Node extractor subprocess."""
    env = {key: os.environ[key] for key in _ENV_WHITELIST if key in os.environ}
    env["NODE_ENV"] = "production"
    return env


def _compute_file_snapshots(
    repo_path: Path, files: list[Path]
) -> tuple[dict[str, tuple[str, int]], list[str]]:
    """Compute Python-identical ``(sha256, loc)`` snapshots and repo-relative POSIX paths."""
    snapshots: dict[str, tuple[str, int]] = {}
    rel_files: list[str] = []
    for file_path in files:
        rel = file_path.relative_to(repo_path).as_posix()
        raw_bytes = file_path.read_bytes()
        loc = len(raw_bytes.decode("utf-8", errors="replace").splitlines())
        sha = hashlib.sha256(raw_bytes).hexdigest()
        snapshots[rel] = (sha, loc)
        rel_files.append(rel)
    return snapshots, rel_files


def _build_language_ir(
    payload: dict[str, Any],
    rel_files: list[str],
    file_snapshots: dict[str, tuple[str, int]],
) -> LanguageIR:
    """Convert validated helper JSON output into a normalized ``LanguageIR``."""
    raw_files = payload.get("files")
    raw_errors = payload.get("syntax_errors")
    has_valid_schema = isinstance(raw_files, dict) and isinstance(raw_errors, list)
    if not has_valid_schema:
        raise RuntimeError("TypeScript official backend returned malformed JSON schema")

    syntax_errors = [
        SyntaxErrorRecord(
            rel_path=str(item["rel_path"]),
            message=str(item["message"]),
        )
        for item in raw_errors
        if isinstance(item, dict) and "rel_path" in item and "message" in item
    ]

    files_ir: dict[str, FileIR] = {}
    unit_to_files: dict[str, list[str]] = {}
    for rel in rel_files:
        entry = raw_files.get(rel)
        if not isinstance(entry, dict):
            continue
        directives = tuple(str(d) for d in (entry.get("directives") or []))
        functions = tuple(
            FunctionMetric(
                symbol_name=str(fn["symbol_name"]),
                loc=int(fn["loc"]),
                lineno=int(fn["lineno"]),
                quote=str(fn.get("quote", "")),
            )
            for fn in (entry.get("functions") or [])
        )
        imports = tuple(
            ImportRef(
                target_internal_unit=(
                    str(imp["target_internal_unit"])
                    if imp.get("target_internal_unit") is not None
                    else None
                ),
                external_pkg=(
                    str(imp["external_pkg"]) if imp.get("external_pkg") is not None else None
                ),
                is_type_only=bool(imp.get("is_type_only", False)),
                lineno=int(imp.get("lineno", 0)),
                quote=str(imp.get("quote", "")),
            )
            for imp in (entry.get("imports") or [])
        )
        files_ir[rel] = FileIR(
            rel_path=rel,
            unit_id=rel,
            loc=file_snapshots[rel][1],
            is_frontend=True,
            directives=directives,
            functions=functions,
            imports=imports,
        )
        unit_to_files[rel] = [rel]

    return LanguageIR(
        language="typescript",
        files=files_ir,
        unit_to_files=unit_to_files,
        file_snapshots=file_snapshots,
        syntax_errors=syntax_errors,
        backend_used="official",
    )


def extract_typescript_ir_official(
    profile: RepoProfile, files: list[Path], timeout_sec: int = 30
) -> LanguageIR:
    """Extract normalized ``LanguageIR`` using the repository's installed TypeScript compiler."""
    node_bin = find_node_binary()
    if node_bin is None:
        raise RuntimeError("TypeScript official backend requires 'node' on PATH")
    if not _SCRIPT_PATH.is_file():
        raise RuntimeError(f"Missing TypeScript helper script: {_SCRIPT_PATH}")

    file_snapshots, rel_files = _compute_file_snapshots(profile.repo_path, files)
    if not rel_files:
        if not is_ts_official_available(profile):
            raise RuntimeError(
                "TypeScript official backend requires 'typescript' in target node_modules"
            )
        return LanguageIR(
            language="typescript",
            files={},
            unit_to_files={},
            file_snapshots=file_snapshots,
            syntax_errors=[],
            backend_used="official",
        )

    stdin_payload = {
        "repoRoot": str(profile.repo_path.resolve()),
        "searchDirs": [str(directory) for directory in _ts_search_dirs(profile)],
        "files": rel_files,
    }

    try:
        proc = subprocess.run(
            [node_bin, str(_SCRIPT_PATH)],
            input=json.dumps(stdin_payload),
            cwd=profile.repo_path,
            env=_build_minimal_env(),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"TypeScript official backend timed out after {timeout_sec}s") from exc
    except OSError as exc:
        raise RuntimeError(f"Failed to launch Node for TypeScript official backend: {exc}") from exc

    if proc.returncode != 0:
        stderr = proc.stderr.strip() or f"exit status {proc.returncode}"
        raise RuntimeError(f"TypeScript official backend failed: {stderr}")

    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"TypeScript official backend returned invalid JSON: {exc}") from exc
    is_json_object = isinstance(parsed, dict)
    if not is_json_object:
        raise RuntimeError("TypeScript official backend returned non-object JSON payload")

    return _build_language_ir(parsed, rel_files, file_snapshots)
