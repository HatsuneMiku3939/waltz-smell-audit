"""YAML repository profile loader and validator."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parents[2] / "profiles"
PROFILES_DIR_ENV = "WALTZ_SMELL_AUDIT_PROFILES_DIR"


def get_user_profiles_dir() -> Path:
    """Return the XDG user config directory for local repository profiles."""
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return base / "waltz-smell-audit" / "profiles"


def _profile_search_dirs(profiles_dir: Path | None = None) -> list[Path]:
    """Return ordered profile search directories (explicit override, env, XDG config, repo fallback)."""
    if profiles_dir is not None:
        return [profiles_dir.expanduser()]
    dirs: list[Path] = []
    env_dir = os.environ.get(PROFILES_DIR_ENV, "").strip()
    if env_dir:
        dirs.append(Path(env_dir).expanduser())
    dirs.append(get_user_profiles_dir())
    dirs.append(DEFAULT_PROFILES_DIR)
    # Deduplicate while preserving order
    unique: list[Path] = []
    seen: set[Path] = set()
    for d in dirs:
        resolved = d.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(d)
    return unique


def _is_example_profile(path: Path) -> bool:
    return path.name.lower().endswith((".example.yaml", ".example.yml"))


class ProfileError(ValueError):
    """Raised when a repo profile is missing or invalid."""


@dataclass(frozen=True)
class LayerRule:
    name: str
    match: tuple[str, ...]
    allow: tuple[str, ...]


@dataclass(frozen=True)
class SecurityPatternRule:
    id: str
    description: str
    pattern: str
    paths: tuple[str, ...]
    severity: str = "major"


@dataclass(frozen=True)
class TestMirrorRule:
    __test__ = False
    source_root: str
    test_root: str
    ignore_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeteriorationPolicy:
    metric_growth_ratio: float = 0.20
    file_loc_growth_ratio: float = 0.20
    reopen_on_any_count_increase: bool = True


@dataclass(frozen=True)
class RepoProfile:
    name: str
    repo_path: Path
    languages: tuple[str, ...]
    python_roots: tuple[str, ...]
    javascript_roots: tuple[str, ...]
    exclude_paths: tuple[str, ...]
    models: dict[str, str]
    deterioration: DeteriorationPolicy
    layers: tuple[LayerRule, ...]
    forbidden_external_imports: dict[str, tuple[str, ...]]
    forbid_runtime_cycles: bool
    max_file_loc: int
    max_function_loc: int
    max_frontend_component_loc: int
    warn_cross_module_private_imports: bool
    security_patterns: tuple[SecurityPatternRule, ...]
    test_mirror_rules: tuple[TestMirrorRule, ...]
    pytest_cmd: tuple[str, ...] = ()
    min_module_line_coverage: float = 70.0
    code_smells: dict[str, Any] = field(default_factory=dict)


def resolve_profile_path(profile_ref: str, profiles_dir: Path | None = None) -> Path:
    """Resolve a profile name or explicit YAML path."""
    candidate = Path(profile_ref).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    search_dirs = _profile_search_dirs(profiles_dir)
    for base in search_dirs:
        for suffix in ("", ".yaml", ".yml"):
            p = base / f"{profile_ref}{suffix}"
            if p.is_file():
                return p.resolve()
    searched = ", ".join(str(d) for d in search_dirs)
    raise ProfileError(f"Profile not found: {profile_ref} (searched {searched})")


def _resolve_git_common_root(repo_path: Path) -> Path | None:
    """Return the main repository root for a git checkout or linked worktree."""
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    common_dir = Path(proc.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (repo_path / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    if common_dir.name == ".git":
        return common_dir.parent.resolve()
    return None


def match_profile_for_repo(repo_path: Path, profiles_dir: Path | None = None) -> RepoProfile | None:
    """Find the first registered profile whose repo_path matches `repo_path` or its main worktree root."""
    resolved_target = repo_path.expanduser().resolve()
    candidates = {resolved_target}
    common_root = _resolve_git_common_root(resolved_target)
    if common_root is not None:
        candidates.add(common_root)

    for base in _profile_search_dirs(profiles_dir):
        if not base.is_dir():
            continue
        for path in sorted(base.iterdir()):
            if (
                path.suffix not in (".yaml", ".yml")
                or not path.is_file()
                or _is_example_profile(path)
            ):
                continue
            try:
                profile = load_profile(str(path), profiles_dir=base)
            except ProfileError:
                continue
            if profile.repo_path.resolve() in candidates:
                return profile
    return None


def load_profile(profile_ref: str, profiles_dir: Path | None = None) -> RepoProfile:
    """Load and validate a repository audit profile YAML."""
    path = resolve_profile_path(profile_ref, profiles_dir=profiles_dir)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ProfileError(f"Invalid YAML root in {path}")

    name = str(raw.get("name") or path.stem).strip()
    repo_path_str = raw.get("repo_path")
    if not repo_path_str:
        raise ProfileError(f"Missing required field 'repo_path' in {path}")
    repo_path = Path(str(repo_path_str)).expanduser().resolve()

    scan_roots = raw.get("scan_roots") or {}
    python_roots = tuple(str(x) for x in (scan_roots.get("python") or []))
    javascript_roots = tuple(str(x) for x in (scan_roots.get("javascript") or []))

    det_raw = raw.get("deterioration") or {}
    deterioration = DeteriorationPolicy(
        metric_growth_ratio=float(det_raw.get("metric_growth_ratio", 0.20)),
        file_loc_growth_ratio=float(det_raw.get("file_loc_growth_ratio", 0.20)),
        reopen_on_any_count_increase=bool(det_raw.get("reopen_on_any_count_increase", True)),
    )

    arch_raw = raw.get("architecture") or {}
    layers_raw = arch_raw.get("layers") or {}
    layers = tuple(
        LayerRule(
            name=str(lname),
            match=tuple(str(m) for m in (lcfg.get("match") or [])),
            allow=tuple(str(a) for a in (lcfg.get("allow") or [])),
        )
        for lname, lcfg in layers_raw.items()
    )

    forb_ext = {
        str(k): tuple(str(pkg) for pkg in (v or []))
        for k, v in (arch_raw.get("forbidden_external_imports") or {}).items()
    }

    thresholds = arch_raw.get("thresholds") or {}
    sec_raw = raw.get("security_boundaries") or {}
    sec_patterns = tuple(
        SecurityPatternRule(
            id=str(item["id"]),
            description=str(item.get("description") or item["id"]),
            pattern=str(item["pattern"]),
            paths=tuple(str(p) for p in (item.get("paths") or ["**/*.py"])),
            severity=str(item.get("severity") or "major"),
        )
        for item in (sec_raw.get("forbidden_patterns") or [])
    )

    test_raw = raw.get("test_coverage") or {}
    mirror_rules = tuple(
        TestMirrorRule(
            source_root=str(item["source_root"]),
            test_root=str(item["test_root"]),
            ignore_files=tuple(str(x) for x in (item.get("ignore_files") or [])),
        )
        for item in (test_raw.get("mirror_rules") or [])
    )

    return RepoProfile(
        name=name,
        repo_path=repo_path,
        languages=tuple(str(x) for x in (raw.get("languages") or ["python"])),
        python_roots=python_roots,
        javascript_roots=javascript_roots,
        exclude_paths=tuple(str(x) for x in (raw.get("exclude_paths") or [])),
        models={str(k): str(v) for k, v in (raw.get("models") or {}).items()},
        deterioration=deterioration,
        layers=layers,
        forbidden_external_imports=forb_ext,
        forbid_runtime_cycles=bool(arch_raw.get("forbid_runtime_cycles", True)),
        max_file_loc=int(thresholds.get("max_file_loc", 800)),
        max_function_loc=int(thresholds.get("max_function_loc", 120)),
        max_frontend_component_loc=int(thresholds.get("max_frontend_component_loc", 800)),
        warn_cross_module_private_imports=bool(
            thresholds.get("warn_cross_module_private_imports", True)
        ),
        security_patterns=sec_patterns,
        test_mirror_rules=mirror_rules,
        pytest_cmd=tuple(str(x) for x in (test_raw.get("pytest_cmd") or [])),
        min_module_line_coverage=float(test_raw.get("min_module_line_coverage", 70.0)),
        code_smells=dict(raw.get("code_smells") or {}),
    )
