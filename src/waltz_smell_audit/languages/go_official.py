"""Offline, read-only Go package graph collector powered by ``go list``."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from waltz_smell_audit.profile import RepoProfile

_FALLBACK_GO_BINARY = Path("/usr/local/go/bin/go")
_ENV_WHITELIST = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "GOPATH",
    "GOMODCACHE",
    "GOCACHE",
)
_GO_LIST_JSON_FIELDS = (
    "Dir,ImportPath,Imports,GoFiles,CgoFiles,IgnoredGoFiles,Standard,Module,Error"
)


@dataclass(frozen=True)
class GoOfficialGraph:
    """Compiler-exact Go package graph and active/ignored file classification."""

    import_path_to_unit: dict[str, str]
    active_files_by_unit: dict[str, frozenset[str]]
    ignored_files_by_unit: dict[str, frozenset[str]]
    standard_packages: frozenset[str]


def find_go_binary() -> str | None:
    """Return the path to the ``go`` binary on PATH or ``/usr/local/go/bin/go``."""
    found = shutil.which("go")
    if found is not None:
        return found
    if _FALLBACK_GO_BINARY.is_file() and os.access(_FALLBACK_GO_BINARY, os.X_OK):
        return str(_FALLBACK_GO_BINARY)
    return None


def _build_minimal_env(*, gowork_off: bool = False) -> dict[str, str]:
    """Build a minimal offline read-only environment for ``go list``."""
    env = {key: os.environ[key] for key in _ENV_WHITELIST if key in os.environ}
    env["GOPROXY"] = "off"
    env["GOSUMDB"] = "off"
    env["GOTOOLCHAIN"] = "local"
    if gowork_off:
        env["GOWORK"] = "off"
    return env


def _decode_json_stream(raw: str) -> list[dict[str, Any]]:
    """Decode a concatenated stream of JSON objects emitted by ``go list -json``."""
    decoder = json.JSONDecoder()
    packages: list[dict[str, Any]] = []
    idx = 0
    length = len(raw)

    while idx < length:
        while idx < length and raw[idx].isspace():
            idx += 1
        if idx >= length:
            break
        try:
            obj, end_idx = decoder.raw_decode(raw, idx)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Go official backend returned invalid JSON stream: {exc}") from exc
        is_json_object = isinstance(obj, dict)
        if not is_json_object:
            raise RuntimeError("Go official backend returned non-object JSON entry")
        packages.append(obj)
        idx = end_idx

    return packages


def _run_go_list(
    go_bin: str,
    *,
    cwd: Path,
    pattern: str,
    env: dict[str, str],
    timeout_sec: int,
) -> list[dict[str, Any]]:
    """Run ``go list -mod=readonly -e -deps -json=...`` and decode its JSON stream."""
    cmd = [
        go_bin,
        "list",
        "-mod=readonly",
        "-e",
        "-deps",
        f"-json={_GO_LIST_JSON_FIELDS}",
        pattern,
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Go official backend timed out after {timeout_sec}s") from exc
    except OSError as exc:
        raise RuntimeError(f"Failed to launch Go for official backend: {exc}") from exc

    if proc.returncode != 0:
        stderr = proc.stderr.strip() or f"exit status {proc.returncode}"
        raise RuntimeError(f"Go official backend failed: {stderr}")

    return _decode_json_stream(proc.stdout)


def _nearest_go_mod_dir(pkg_dir: Path, repo_root: Path) -> Path | None:
    """Walk upward from ``pkg_dir`` to ``repo_root`` to find the nearest ``go.mod`` directory."""
    cur = pkg_dir
    while cur == repo_root or cur.is_relative_to(repo_root):
        if (cur / "go.mod").is_file():
            return cur
        if cur == repo_root:
            break
        cur = cur.parent
    return None


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _ingest_packages(
    packages: list[dict[str, Any]],
    repo_root: Path,
    *,
    import_path_to_unit: dict[str, str],
    active_by_unit: dict[str, set[str]],
    ignored_by_unit: dict[str, set[str]],
    standard_packages: set[str],
    covered_mod_dirs: set[Path] | None = None,
) -> int:
    """Ingest decoded ``go list`` package records and return count of valid in-repo packages."""
    in_repo_count = 0
    for pkg in packages:
        import_path = pkg.get("ImportPath")
        if bool(pkg.get("Standard")) and isinstance(import_path, str) and import_path:
            standard_packages.add(import_path)

        dir_val = pkg.get("Dir")
        if not isinstance(dir_val, str) or not dir_val:
            continue
        pkg_dir = Path(dir_val).resolve()
        if not (pkg_dir == repo_root or pkg_dir.is_relative_to(repo_root)):
            continue

        in_repo_count += 1
        unit_id = pkg_dir.relative_to(repo_root).as_posix()
        if isinstance(import_path, str) and import_path:
            import_path_to_unit[import_path] = unit_id

        active_by_unit[unit_id].update(_string_list(pkg.get("GoFiles")))
        active_by_unit[unit_id].update(_string_list(pkg.get("CgoFiles")))
        ignored_by_unit[unit_id].update(_string_list(pkg.get("IgnoredGoFiles")))

        if covered_mod_dirs is not None:
            module_obj = pkg.get("Module")
            if isinstance(module_obj, dict) and not bool(module_obj.get("Main")):
                continue
            mod_dir_val = module_obj.get("Dir") if isinstance(module_obj, dict) else None
            if isinstance(mod_dir_val, str) and mod_dir_val:
                covered_mod_dirs.add(Path(mod_dir_val).resolve())
            else:
                nearest = _nearest_go_mod_dir(pkg_dir, repo_root)
                covered_mod_dirs.add(nearest if nearest is not None else pkg_dir)

    return in_repo_count


def collect_go_package_graph_official(
    profile: RepoProfile,
    mod_dirs: list[Path],
    timeout_sec: int = 30,
) -> GoOfficialGraph:
    """Collect a compiler-exact Go package graph using offline, read-only ``go list``."""
    go_bin = find_go_binary()
    if go_bin is None:
        raise RuntimeError("Go official backend requires 'go' on PATH or at /usr/local/go/bin/go")

    repo_root = profile.repo_path.resolve()
    import_path_to_unit: dict[str, str] = {}
    active_by_unit: dict[str, set[str]] = defaultdict(set)
    ignored_by_unit: dict[str, set[str]] = defaultdict(set)
    standard_packages: set[str] = set()
    covered_mod_dirs: set[Path] = set()
    in_repo_count = 0

    if (repo_root / "go.work").is_file():
        work_pkgs = _run_go_list(
            go_bin,
            cwd=repo_root,
            pattern="work",
            env=_build_minimal_env(),
            timeout_sec=timeout_sec,
        )
        in_repo_count += _ingest_packages(
            work_pkgs,
            repo_root,
            import_path_to_unit=import_path_to_unit,
            active_by_unit=active_by_unit,
            ignored_by_unit=ignored_by_unit,
            standard_packages=standard_packages,
            covered_mod_dirs=covered_mod_dirs,
        )

    seen_mod_dirs: set[Path] = set()
    for mod_dir in mod_dirs:
        resolved_mod = mod_dir.resolve()
        if resolved_mod in seen_mod_dirs or resolved_mod in covered_mod_dirs:
            continue
        seen_mod_dirs.add(resolved_mod)
        mod_pkgs = _run_go_list(
            go_bin,
            cwd=resolved_mod,
            pattern="./...",
            env=_build_minimal_env(gowork_off=True),
            timeout_sec=timeout_sec,
        )
        in_repo_count += _ingest_packages(
            mod_pkgs,
            repo_root,
            import_path_to_unit=import_path_to_unit,
            active_by_unit=active_by_unit,
            ignored_by_unit=ignored_by_unit,
            standard_packages=standard_packages,
        )

    if in_repo_count == 0:
        raise RuntimeError("Go official backend decoded zero valid in-repo packages")

    active_files_by_unit = {
        unit: frozenset(files) for unit, files in active_by_unit.items() if files
    }
    ignored_files_by_unit = {
        unit: frozenset(remaining)
        for unit, files in ignored_by_unit.items()
        if (remaining := files - active_by_unit.get(unit, set()))
    }
    return GoOfficialGraph(
        import_path_to_unit=import_path_to_unit,
        active_files_by_unit=active_files_by_unit,
        ignored_files_by_unit=ignored_files_by_unit,
        standard_packages=frozenset(standard_packages),
    )
