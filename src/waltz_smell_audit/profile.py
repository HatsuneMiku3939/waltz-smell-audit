"""YAML repository profile loader and validator."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parents[2] / "profiles"
PROFILES_DIR_ENV = "WALTZ_SMELL_AUDIT_PROFILES_DIR"
DEFAULT_SMELLS_SKILL_DIR = (
    Path.home() / ".local" / "share" / "waltz-smell-audit" / "vendor" / "code-smells-skill"
)
VALID_SKILL_MODES = ("merged", "parallel")
VALID_SKILL_LOADERS = ("code_smells_v1", "generic_skill")
VALID_ANALYZER_BACKENDS = ("auto", "treesitter", "official")
VALID_MIRROR_GRANULARITIES = ("file", "package")
VALID_WORKER_BACKENDS = ("agy", "claude", "codex")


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
    language: str = "python"
    test_pattern: str | None = None
    granularity: str = "file"


@dataclass(frozen=True)
class NextJsBoundaryConfig:
    server_only_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoverageConfig:
    runner: str = "pytest_json"
    cmd: tuple[str, ...] = ()
    min_module_line_coverage: float = 70.0
    timeout_sec: int = 300


@dataclass(frozen=True)
class ReviewSkillPack:
    id: str
    path: Path
    loader: str = "generic_skill"
    paths: tuple[str, ...] = ("**/*",)
    mode: str = "merged"
    max_chars: int = 6000
    model: str | None = None
    always_categories: tuple[str, ...] = ()
    conditional_categories: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class ReviewSkillsConfig:
    max_parallel_workers: int = 2
    batch_max_tokens: int = 35000
    packs: tuple[ReviewSkillPack, ...] = ()


@dataclass(frozen=True)
class AnalyzerBackendConfig:
    typescript: str = "auto"
    go: str = "auto"
    timeout_sec: int = 30


@dataclass(frozen=True)
class WorkerConfig:
    backend: str = "agy"
    binary: str | None = None
    timeout_sec: int = 180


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
    go_roots: tuple[str, ...] = ()
    typescript_roots: tuple[str, ...] = ()
    nextjs: NextJsBoundaryConfig | None = None
    coverage: CoverageConfig | None = None
    review_skills: ReviewSkillsConfig | None = None
    analyzer_backends: AnalyzerBackendConfig = field(default_factory=AnalyzerBackendConfig)
    worker: WorkerConfig = field(default_factory=WorkerConfig)

    def effective_coverage_config(self) -> CoverageConfig | None:
        """Return explicit coverage config or synthesize pytest_json from legacy pytest_cmd."""
        if self.coverage is not None:
            return self.coverage
        if self.pytest_cmd:
            return CoverageConfig(
                runner="pytest_json",
                cmd=self.pytest_cmd,
                min_module_line_coverage=self.min_module_line_coverage,
            )
        return None

    def effective_review_skills(self, skill_dir_override: Path | None = None) -> ReviewSkillsConfig:
        """Return explicit review_skills config or synthesize legacy code_smells_v1 pack."""
        if self.review_skills is not None:
            if skill_dir_override is None:
                return self.review_skills
            override_path = skill_dir_override.expanduser()
            updated_packs = tuple(
                replace(pack, path=override_path) if pack.loader == "code_smells_v1" else pack
                for pack in self.review_skills.packs
            )
            return replace(self.review_skills, packs=updated_packs)

        batch_max_tokens = int(self.code_smells.get("batch_max_tokens", 35000))
        always_categories = tuple(
            str(cat) for cat in (self.code_smells.get("always_categories") or [])
        )
        cond_raw = self.code_smells.get("conditional_categories") or {}
        conditional_categories = {
            str(cat): tuple(str(pat) for pat in (pats or [])) for cat, pats in cond_raw.items()
        }
        legacy_pack = ReviewSkillPack(
            id="code-smells",
            path=(skill_dir_override or DEFAULT_SMELLS_SKILL_DIR).expanduser(),
            loader="code_smells_v1",
            paths=("**/*",),
            mode="merged",
            always_categories=always_categories,
            conditional_categories=conditional_categories,
        )
        return ReviewSkillsConfig(
            max_parallel_workers=2,
            batch_max_tokens=batch_max_tokens,
            packs=(legacy_pack,),
        )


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


def _resolve_git_identity(repo_path: Path) -> tuple[Path, str] | None:
    """Return ``(resolved_git_common_dir, show_prefix)`` for a git checkout or linked worktree."""
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir", "--show-prefix"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    # Parse lines without pre-stripping so empty trailing show-prefix line is preserved.
    lines = proc.stdout.splitlines()
    if not lines or not lines[0].strip():
        return None
    common_dir_raw = lines[0].strip()
    prefix = lines[1] if len(lines) > 1 else ""
    common_dir = Path(common_dir_raw)
    if not common_dir.is_absolute():
        common_dir = (repo_path / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    return (common_dir, prefix)


def match_profile_for_repo(repo_path: Path, profiles_dir: Path | None = None) -> RepoProfile | None:
    """Find the first registered profile matching ``repo_path`` directly or via git worktree identity."""
    resolved_target = repo_path.expanduser().resolve()
    target_git_id = _resolve_git_identity(resolved_target)

    for base in _profile_search_dirs(profiles_dir):
        if not base.is_dir():
            continue
        git_match: RepoProfile | None = None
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
            profile_repo = profile.repo_path.resolve()
            if profile_repo == resolved_target:
                return profile
            if target_git_id is not None and git_match is None:
                profile_git_id = _resolve_git_identity(profile_repo)
                if profile_git_id is not None and profile_git_id == target_git_id:
                    git_match = profile
        if git_match is not None:
            return git_match
    return None


def _parse_test_coverage(
    test_raw: dict[str, Any],
) -> tuple[tuple[TestMirrorRule, ...], CoverageConfig | None]:
    """Parse test mirror rules and optional explicit coverage runner configuration."""
    parsed_rules: list[TestMirrorRule] = []
    for item in test_raw.get("mirror_rules") or []:
        raw_gran = item.get("granularity", "file")
        if not isinstance(raw_gran, str) or raw_gran.strip() not in VALID_MIRROR_GRANULARITIES:
            raise ProfileError(
                f"Invalid test mirror granularity {raw_gran!r} "
                f"(expected one of {', '.join(VALID_MIRROR_GRANULARITIES)})"
            )
        parsed_rules.append(
            TestMirrorRule(
                source_root=str(item["source_root"]),
                test_root=str(item["test_root"]),
                ignore_files=tuple(str(x) for x in (item.get("ignore_files") or [])),
                language=str(item.get("language") or "python"),
                test_pattern=(
                    str(item["test_pattern"]) if item.get("test_pattern") is not None else None
                ),
                granularity=raw_gran.strip(),
            )
        )
    mirror_rules = tuple(parsed_rules)

    cov_raw = test_raw.get("coverage")
    coverage = (
        CoverageConfig(
            runner=str(cov_raw.get("runner") or "pytest_json"),
            cmd=tuple(str(x) for x in (cov_raw.get("cmd") or [])),
            min_module_line_coverage=float(
                cov_raw.get(
                    "min_module_line_coverage",
                    test_raw.get("min_module_line_coverage", 70.0),
                )
            ),
            timeout_sec=int(cov_raw.get("timeout_sec", 300)),
        )
        if isinstance(cov_raw, dict)
        else None
    )
    return mirror_rules, coverage


def _require_int(value: Any, *, field_name: str, minimum: int, profile_path: Path) -> int:
    """Validate that a profile field is an integer (not bool) meeting ``minimum``."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProfileError(f"Invalid integer for '{field_name}' in {profile_path}: {value!r}")
    if value < minimum:
        raise ProfileError(
            f"Field '{field_name}' in {profile_path} must be >= {minimum}, got {value}"
        )
    return value


def _parse_review_skill_pack(item: Any, seen_ids: set[str], profile_path: Path) -> ReviewSkillPack:
    """Parse and validate a single review_skills pack entry."""
    if not isinstance(item, dict):
        raise ProfileError(f"Invalid review_skills pack entry in {profile_path}")

    pack_id = str(item.get("id") or "").strip()
    if not pack_id:
        raise ProfileError(f"review_skills pack missing non-empty 'id' in {profile_path}")
    if pack_id in seen_ids:
        raise ProfileError(f"Duplicate review_skills pack id {pack_id!r} in {profile_path}")
    seen_ids.add(pack_id)

    loader = str(item.get("loader") or "generic_skill").strip()
    if loader not in VALID_SKILL_LOADERS:
        raise ProfileError(
            f"Invalid loader {loader!r} for review_skills pack {pack_id!r} in {profile_path}"
        )

    mode = str(item.get("mode") or "merged").strip()
    if mode not in VALID_SKILL_MODES:
        raise ProfileError(
            f"Invalid mode {mode!r} for review_skills pack {pack_id!r} in {profile_path}"
        )

    max_chars = _require_int(
        item.get("max_chars", 6000),
        field_name=f"review_skills.packs[{pack_id}].max_chars",
        minimum=500,
        profile_path=profile_path,
    )

    path_raw = item.get("path")
    if path_raw is None or not str(path_raw).strip():
        if loader == "code_smells_v1":
            pack_path = DEFAULT_SMELLS_SKILL_DIR
        else:
            raise ProfileError(
                f"Missing required 'path' for review_skills pack {pack_id!r} in {profile_path}"
            )
    else:
        pack_path = Path(str(path_raw)).expanduser()

    paths_raw = item.get("paths")
    if paths_raw is not None and not isinstance(paths_raw, list):
        raise ProfileError(
            f"Invalid 'paths' list for review_skills pack {pack_id!r} in {profile_path}"
        )
    paths = tuple(str(p) for p in paths_raw) if paths_raw else ("**/*",)

    model_raw = item.get("model")
    model = str(model_raw).strip() if model_raw is not None and str(model_raw).strip() else None

    always_raw = item.get("always_categories")
    if always_raw is not None and not isinstance(always_raw, list):
        raise ProfileError(
            f"Invalid 'always_categories' list for review_skills pack {pack_id!r} in {profile_path}"
        )
    always_categories = tuple(str(x) for x in (always_raw or []))
    cond_raw = item.get("conditional_categories") or {}
    if not isinstance(cond_raw, dict):
        raise ProfileError(
            f"Invalid conditional_categories for review_skills pack {pack_id!r} in {profile_path}"
        )
    conditional_categories = {str(k): tuple(str(p) for p in (v or [])) for k, v in cond_raw.items()}

    return ReviewSkillPack(
        id=pack_id,
        path=pack_path,
        loader=loader,
        paths=paths,
        mode=mode,
        max_chars=max_chars,
        model=model,
        always_categories=always_categories,
        conditional_categories=conditional_categories,
    )


def _parse_review_skills(raw_cfg: Any, profile_path: Path) -> ReviewSkillsConfig | None:
    """Parse and validate optional top-level ``review_skills`` configuration."""
    if raw_cfg is None:
        return None
    if not isinstance(raw_cfg, dict):
        raise ProfileError(f"Invalid 'review_skills' section in {profile_path}")

    max_parallel_workers = _require_int(
        raw_cfg.get("max_parallel_workers", 2),
        field_name="review_skills.max_parallel_workers",
        minimum=1,
        profile_path=profile_path,
    )
    batch_max_tokens = _require_int(
        raw_cfg.get("batch_max_tokens", 35000),
        field_name="review_skills.batch_max_tokens",
        minimum=1,
        profile_path=profile_path,
    )

    packs_raw = raw_cfg.get("packs")
    if packs_raw is None:
        packs_raw = []
    if not isinstance(packs_raw, list):
        raise ProfileError(f"Invalid 'review_skills.packs' list in {profile_path}")

    seen_ids: set[str] = set()
    packs = tuple(_parse_review_skill_pack(item, seen_ids, profile_path) for item in packs_raw)
    return ReviewSkillsConfig(
        max_parallel_workers=max_parallel_workers,
        batch_max_tokens=batch_max_tokens,
        packs=packs,
    )


def _parse_analyzer_backends(raw_cfg: Any, profile_path: Path) -> AnalyzerBackendConfig:
    """Parse and validate optional top-level ``analyzer_backends`` configuration."""
    if raw_cfg is None:
        return AnalyzerBackendConfig()
    if not isinstance(raw_cfg, dict):
        raise ProfileError(f"Invalid 'analyzer_backends' section in {profile_path}")

    parsed_modes: dict[str, str] = {}
    for lang in ("typescript", "go"):
        val = raw_cfg.get(lang, "auto")
        if not isinstance(val, str) or val.strip() not in VALID_ANALYZER_BACKENDS:
            raise ProfileError(
                f"Invalid analyzer backend for '{lang}' in {profile_path}: {val!r} "
                f"(expected one of {', '.join(VALID_ANALYZER_BACKENDS)})"
            )
        parsed_modes[lang] = val.strip()

    timeout_sec = _require_int(
        raw_cfg.get("timeout_sec", 30),
        field_name="analyzer_backends.timeout_sec",
        minimum=1,
        profile_path=profile_path,
    )
    return AnalyzerBackendConfig(
        typescript=parsed_modes["typescript"],
        go=parsed_modes["go"],
        timeout_sec=timeout_sec,
    )


def _parse_worker(raw_cfg: Any, profile_path: Path) -> WorkerConfig:
    """Parse and validate optional top-level ``worker`` configuration."""
    if raw_cfg is None:
        return WorkerConfig()
    if not isinstance(raw_cfg, dict):
        raise ProfileError(f"Invalid 'worker' section in {profile_path}")

    backend_raw = raw_cfg.get("backend", "agy")
    if not isinstance(backend_raw, str) or backend_raw.strip() not in VALID_WORKER_BACKENDS:
        raise ProfileError(
            f"Invalid worker backend in {profile_path}: {backend_raw!r} "
            f"(expected one of {', '.join(VALID_WORKER_BACKENDS)})"
        )
    backend = backend_raw.strip()

    binary_raw = raw_cfg.get("binary")
    if binary_raw is None:
        binary = None
    elif isinstance(binary_raw, str) and binary_raw.strip():
        binary = binary_raw.strip()
    else:
        raise ProfileError(
            f"Invalid 'worker.binary' in {profile_path}: {binary_raw!r} "
            "(expected null or a non-empty string)"
        )

    timeout_sec = _require_int(
        raw_cfg.get("timeout_sec", 180),
        field_name="worker.timeout_sec",
        minimum=1,
        profile_path=profile_path,
    )
    return WorkerConfig(backend=backend, binary=binary, timeout_sec=timeout_sec)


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
    go_roots = tuple(str(x) for x in (scan_roots.get("go") or []))
    typescript_roots = tuple(str(x) for x in (scan_roots.get("typescript") or []))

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

    nextjs_raw = arch_raw.get("nextjs")
    nextjs = (
        NextJsBoundaryConfig(
            server_only_patterns=tuple(
                str(p) for p in (nextjs_raw.get("server_only_patterns") or [])
            )
        )
        if isinstance(nextjs_raw, dict)
        else None
    )

    thresholds = arch_raw.get("thresholds") or {}
    sec_raw = raw.get("security_boundaries") or {}
    sec_patterns = tuple(
        SecurityPatternRule(
            id=str(item["id"]),
            description=str(item.get("description") or item["id"]),
            pattern=str(item["pattern"]),
            paths=tuple(str(p) for p in (item.get("paths") or ["**/*"])),
            severity=str(item.get("severity") or "major"),
        )
        for item in (sec_raw.get("forbidden_patterns") or [])
    )

    test_raw = raw.get("test_coverage") or {}
    mirror_rules, coverage = _parse_test_coverage(test_raw)
    review_skills = _parse_review_skills(raw.get("review_skills"), path)
    analyzer_backends = _parse_analyzer_backends(raw.get("analyzer_backends"), path)
    worker = _parse_worker(raw.get("worker"), path)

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
        go_roots=go_roots,
        typescript_roots=typescript_roots,
        nextjs=nextjs,
        coverage=coverage,
        review_skills=review_skills,
        analyzer_backends=analyzer_backends,
        worker=worker,
    )
