"""Tests for profile extensions, legacy fallbacks, and bare-repo linked worktree auto-matching."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from waltz_smell_audit.profile import (
    DEFAULT_SMELLS_SKILL_DIR,
    VALID_ANALYZER_BACKENDS,
    VALID_MIRROR_GRANULARITIES,
    VALID_WORKER_BACKENDS,
    AnalyzerBackendConfig,
    CoverageConfig,
    DeteriorationPolicy,
    ProfileError,
    RepoProfile,
    ReviewSkillPack,
    ReviewSkillsConfig,
    WorkerConfig,
    load_profile,
    match_profile_for_repo,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_bare_repo_linked_worktree_auto_match_and_missing_profile_resilience(
    tmp_path: Path,
) -> None:
    bare_repo = tmp_path / "repos" / "demo.git"
    bare_repo.parent.mkdir(parents=True)
    _git(bare_repo.parent, "init", "--bare", "-b", "master", str(bare_repo))

    # Seed an initial commit via a temporary clone
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(bare_repo), str(seed))
    _git(seed, "config", "user.email", "test@example.com")
    _git(seed, "config", "user.name", "Test")
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")
    _git(seed, "push", "origin", "HEAD:master")

    wt_master = tmp_path / "worktrees" / "demo" / "master"
    wt_task = tmp_path / "worktrees" / "demo" / "task-1"
    wt_master.parent.mkdir(parents=True)
    _git(bare_repo, "worktree", "add", str(wt_master), "master")
    _git(bare_repo, "worktree", "add", "-b", "feat/task-1", str(wt_task), "master")

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    # Non-existent profile repo_path must NOT crash auto-matching
    (profiles_dir / "00-missing.yaml").write_text(
        f"name: missing\nrepo_path: {tmp_path / 'does_not_exist'}\n",
        encoding="utf-8",
    )
    (profiles_dir / "01-demo.yaml").write_text(
        f"name: demo\nrepo_path: {wt_master}\n",
        encoding="utf-8",
    )

    matched = match_profile_for_repo(wt_task, profiles_dir=profiles_dir)
    assert matched is not None
    assert matched.name == "demo"


def test_monorepo_subdir_tie_breaking_across_linked_worktrees(tmp_path: Path) -> None:
    repo = tmp_path / "monorepo"
    (repo / "apps" / "web").mkdir(parents=True)
    (repo / "services" / "api").mkdir(parents=True)
    (repo / "apps" / "web" / "index.ts").write_text("export {};\n", encoding="utf-8")
    (repo / "services" / "api" / "main.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    wt = tmp_path / "wt_feature"
    _git(repo, "worktree", "add", "-b", "feat/sub", str(wt), "master")

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "web.yaml").write_text(
        f"name: web\nrepo_path: {repo / 'apps' / 'web'}\n",
        encoding="utf-8",
    )
    (profiles_dir / "api.yaml").write_text(
        f"name: api\nrepo_path: {repo / 'services' / 'api'}\n",
        encoding="utf-8",
    )

    matched_api = match_profile_for_repo(wt / "services" / "api", profiles_dir=profiles_dir)
    matched_web = match_profile_for_repo(wt / "apps" / "web", profiles_dir=profiles_dir)
    assert matched_api is not None and matched_api.name == "api"
    assert matched_web is not None and matched_web.name == "web"


def test_profile_yaml_extensions_and_legacy_pytest_cmd_fallback(tmp_path: Path) -> None:
    yaml_path = tmp_path / "ext.yaml"
    yaml_path.write_text(
        f"""
name: multi
repo_path: {tmp_path}
languages: [python, go, typescript]
scan_roots:
  python: [src/app]
  go: [cmd, internal]
  typescript: [app, components]
architecture:
  nextjs:
    server_only_patterns: ["lib/db/**", "next/headers"]
security_boundaries:
  forbidden_patterns:
    - id: no-eval
      pattern: 'eval\\('
test_coverage:
  mirror_rules:
    - source_root: internal
      test_root: internal
      language: go
      test_pattern: "{{stem}}_test.go"
  pytest_cmd: ["pytest", "--cov=app"]
  min_module_line_coverage: 82.5
""",
        encoding="utf-8",
    )

    profile = load_profile(str(yaml_path))
    assert profile.go_roots == ("cmd", "internal")
    assert profile.typescript_roots == ("app", "components")
    assert profile.nextjs is not None
    assert profile.nextjs.server_only_patterns == ("lib/db/**", "next/headers")
    # Default security pattern paths changed from ["**/*.py"] to ["**/*"]
    assert profile.security_patterns[0].paths == ("**/*",)
    assert profile.test_mirror_rules[0].language == "go"
    assert profile.test_mirror_rules[0].test_pattern == "{stem}_test.go"

    # Legacy pytest_cmd fallback
    eff = profile.effective_coverage_config()
    assert eff == CoverageConfig(
        runner="pytest_json",
        cmd=("pytest", "--cov=app"),
        min_module_line_coverage=82.5,
        timeout_sec=300,
    )

    # Explicit coverage config overrides legacy pytest_cmd
    explicit = RepoProfile(
        name="direct",
        repo_path=tmp_path,
        languages=("go",),
        python_roots=(),
        javascript_roots=(),
        exclude_paths=(),
        models={},
        deterioration=DeteriorationPolicy(),
        layers=(),
        forbidden_external_imports={},
        forbid_runtime_cycles=True,
        max_file_loc=800,
        max_function_loc=120,
        max_frontend_component_loc=800,
        warn_cross_module_private_imports=True,
        security_patterns=(),
        test_mirror_rules=(),
        pytest_cmd=("pytest",),
        coverage=CoverageConfig(
            runner="go_coverprofile",
            cmd=("go", "test", "./..."),
            min_module_line_coverage=75.0,
            timeout_sec=180,
        ),
    )
    assert explicit.effective_coverage_config() == explicit.coverage


def test_review_skills_yaml_parsing_and_legacy_code_smells_fallback(tmp_path: Path) -> None:
    custom_skill = tmp_path / "custom-skill"
    custom_skill.mkdir()

    # 1. Explicit review_skills config
    explicit_yaml = tmp_path / "explicit.yaml"
    explicit_yaml.write_text(
        f"""
name: multi-skill
repo_path: {tmp_path}
review_skills:
  max_parallel_workers: 3
  batch_max_tokens: 28000
  packs:
    - id: code-smells
      loader: code_smells_v1
      paths: ["**/*"]
      mode: merged
      always_categories: [naming, security]
      conditional_categories:
        sql: ["pkg/store/**"]
    - id: nextjs-bp
      path: {custom_skill}
      loader: generic_skill
      paths: ["app/**", "components/**"]
      mode: parallel
      max_chars: 4500
      model: gemini-4-neon-medium
""",
        encoding="utf-8",
    )

    profile = load_profile(str(explicit_yaml))
    assert profile.review_skills is not None
    assert profile.review_skills.max_parallel_workers == 3
    assert profile.review_skills.batch_max_tokens == 28000
    assert len(profile.review_skills.packs) == 2

    p0, p1 = profile.review_skills.packs
    assert p0.id == "code-smells"
    assert p0.path == DEFAULT_SMELLS_SKILL_DIR
    assert p0.loader == "code_smells_v1"
    assert p0.always_categories == ("naming", "security")
    assert p0.conditional_categories == {"sql": ("pkg/store/**",)}
    assert p1 == ReviewSkillPack(
        id="nextjs-bp",
        path=custom_skill,
        loader="generic_skill",
        paths=("app/**", "components/**"),
        mode="parallel",
        max_chars=4500,
        model="gemini-4-neon-medium",
    )

    # skill_dir_override applies only to code_smells_v1 packs
    override_dir = tmp_path / "override-smells"
    overridden = profile.effective_review_skills(skill_dir_override=override_dir)
    assert overridden.packs[0].path == override_dir
    assert overridden.packs[1].path == custom_skill

    # 2. Legacy code_smells fallback (YAML without review_skills)
    legacy_yaml = tmp_path / "legacy.yaml"
    legacy_yaml.write_text(
        f"""
name: legacy-repo
repo_path: {tmp_path}
code_smells:
  always_categories: [naming, data]
  conditional_categories:
    concurrency: ["pkg/worker.py"]
  batch_max_tokens: 22000
""",
        encoding="utf-8",
    )
    legacy_profile = load_profile(str(legacy_yaml))
    assert legacy_profile.review_skills is None
    eff = legacy_profile.effective_review_skills(skill_dir_override=override_dir)
    assert eff == ReviewSkillsConfig(
        max_parallel_workers=2,
        batch_max_tokens=22000,
        packs=(
            ReviewSkillPack(
                id="code-smells",
                path=override_dir,
                loader="code_smells_v1",
                paths=("**/*",),
                mode="merged",
                always_categories=("naming", "data"),
                conditional_categories={"concurrency": ("pkg/worker.py",)},
            ),
        ),
    )


@pytest.mark.parametrize(
    ("review_skills_yaml", "match"),
    [
        (
            "max_parallel_workers: 0\n  packs: []",
            "max_parallel_workers",
        ),
        (
            "packs:\n    - id: ''\n      loader: code_smells_v1",
            "non-empty 'id'",
        ),
        (
            "packs:\n    - id: dup\n      loader: code_smells_v1\n    - id: dup\n      loader: code_smells_v1",
            "Duplicate review_skills pack id",
        ),
        (
            "packs:\n    - id: bad-mode\n      loader: code_smells_v1\n      mode: sequential",
            "Invalid mode",
        ),
        (
            "packs:\n    - id: bad-loader\n      loader: custom_v2",
            "Invalid loader",
        ),
        (
            "packs:\n    - id: tiny\n      loader: code_smells_v1\n      max_chars: 499",
            "max_chars",
        ),
        (
            "packs:\n    - id: missing-path\n      loader: generic_skill",
            "Missing required 'path'",
        ),
    ],
)
def test_review_skills_validation_errors(
    tmp_path: Path, review_skills_yaml: str, match: str
) -> None:
    yaml_path = tmp_path / "invalid.yaml"
    yaml_path.write_text(
        f"name: invalid\nrepo_path: {tmp_path}\nreview_skills:\n  {review_skills_yaml}\n",
        encoding="utf-8",
    )
    with pytest.raises(ProfileError, match=match):
        load_profile(str(yaml_path))


def test_analyzer_backends_parsing_and_defaults(tmp_path: Path) -> None:
    assert VALID_ANALYZER_BACKENDS == ("auto", "treesitter", "official")

    default_yaml = tmp_path / "default.yaml"
    default_yaml.write_text(f"name: default\nrepo_path: {tmp_path}\n", encoding="utf-8")
    default_profile = load_profile(str(default_yaml))
    assert default_profile.analyzer_backends == AnalyzerBackendConfig(
        typescript="auto", go="auto", timeout_sec=30
    )

    custom_yaml = tmp_path / "custom.yaml"
    custom_yaml.write_text(
        f"""
name: custom
repo_path: {tmp_path}
analyzer_backends:
  typescript: official
  go: treesitter
  timeout_sec: 45
""",
        encoding="utf-8",
    )
    custom_profile = load_profile(str(custom_yaml))
    assert custom_profile.analyzer_backends == AnalyzerBackendConfig(
        typescript="official", go="treesitter", timeout_sec=45
    )


@pytest.mark.parametrize(
    ("backends_yaml", "match"),
    [
        ("analyzer_backends: treesitter", "Invalid 'analyzer_backends' section"),
        ("analyzer_backends:\n  typescript: bogus", "Invalid analyzer backend for 'typescript'"),
        ("analyzer_backends:\n  typescript: null", "Invalid analyzer backend for 'typescript'"),
        ("analyzer_backends:\n  typescript: true", "Invalid analyzer backend for 'typescript'"),
        ("analyzer_backends:\n  go: native", "Invalid analyzer backend for 'go'"),
        ("analyzer_backends:\n  go: null", "Invalid analyzer backend for 'go'"),
        ("analyzer_backends:\n  timeout_sec: 0", "timeout_sec"),
        ("analyzer_backends:\n  timeout_sec: -5", "timeout_sec"),
        ("analyzer_backends:\n  timeout_sec: null", "timeout_sec"),
        ("analyzer_backends:\n  timeout_sec: true", "timeout_sec"),
        ("analyzer_backends:\n  timeout_sec: '30'", "timeout_sec"),
    ],
)
def test_analyzer_backends_validation_errors(
    tmp_path: Path, backends_yaml: str, match: str
) -> None:
    yaml_path = tmp_path / "bad_backends.yaml"
    yaml_path.write_text(
        f"name: bad\nrepo_path: {tmp_path}\n{backends_yaml}\n",
        encoding="utf-8",
    )
    with pytest.raises(ProfileError, match=match):
        load_profile(str(yaml_path))


def test_mirror_rule_granularity_validation(tmp_path: Path) -> None:
    assert VALID_MIRROR_GRANULARITIES == ("file", "package")

    valid_yaml = tmp_path / "valid_gran.yaml"
    valid_yaml.write_text(
        f"""
name: gran-ok
repo_path: {tmp_path}
test_coverage:
  mirror_rules:
    - source_root: src
      test_root: tests
    - source_root: internal
      test_root: internal
      language: go
      granularity: package
    - source_root: pkg
      test_root: pkg
      language: go
      granularity: file
""",
        encoding="utf-8",
    )
    profile = load_profile(str(valid_yaml))
    assert [r.granularity for r in profile.test_mirror_rules] == ["file", "package", "file"]

    for bad_val in ("module", "null", "true"):
        bad_yaml = tmp_path / f"bad_gran_{bad_val}.yaml"
        bad_yaml.write_text(
            f"""
name: gran-bad
repo_path: {tmp_path}
test_coverage:
  mirror_rules:
    - source_root: internal
      test_root: internal
      language: go
      granularity: {bad_val}
""",
            encoding="utf-8",
        )
        with pytest.raises(ProfileError, match="Invalid test mirror granularity"):
            load_profile(str(bad_yaml))


def test_worker_config_parsing_and_defaults(tmp_path: Path) -> None:
    assert VALID_WORKER_BACKENDS == ("agy", "claude", "codex")

    default_yaml = tmp_path / "worker_default.yaml"
    default_yaml.write_text(f"name: default\nrepo_path: {tmp_path}\n", encoding="utf-8")
    default_profile = load_profile(str(default_yaml))
    assert default_profile.worker == WorkerConfig(backend="agy", binary=None, timeout_sec=180)

    for backend in VALID_WORKER_BACKENDS:
        yaml_path = tmp_path / f"worker_{backend}.yaml"
        yaml_path.write_text(
            f"""
name: w-{backend}
repo_path: {tmp_path}
worker:
  backend: {backend}
  binary: /usr/local/bin/custom-{backend}
  timeout_sec: 240
""",
            encoding="utf-8",
        )
        profile = load_profile(str(yaml_path))
        assert profile.worker == WorkerConfig(
            backend=backend,
            binary=f"/usr/local/bin/custom-{backend}",
            timeout_sec=240,
        )

    null_binary_yaml = tmp_path / "worker_null_bin.yaml"
    null_binary_yaml.write_text(
        f"""
name: w-null-bin
repo_path: {tmp_path}
worker:
  backend: claude
  binary: null
""",
        encoding="utf-8",
    )
    assert load_profile(str(null_binary_yaml)).worker == WorkerConfig(
        backend="claude", binary=None, timeout_sec=180
    )


@pytest.mark.parametrize(
    ("worker_yaml", "match"),
    [
        ("worker: claude", "Invalid 'worker' section"),
        ("worker:\n  backend: gemini", "Invalid worker backend"),
        ("worker:\n  backend: null", "Invalid worker backend"),
        ("worker:\n  backend: true", "Invalid worker backend"),
        ("worker:\n  binary: ''", "Invalid 'worker.binary'"),
        ("worker:\n  binary: '   '", "Invalid 'worker.binary'"),
        ("worker:\n  binary: 123", "Invalid 'worker.binary'"),
        ("worker:\n  binary: true", "Invalid 'worker.binary'"),
        ("worker:\n  timeout_sec: 0", "worker.timeout_sec"),
        ("worker:\n  timeout_sec: -10", "worker.timeout_sec"),
        ("worker:\n  timeout_sec: null", "worker.timeout_sec"),
        ("worker:\n  timeout_sec: true", "worker.timeout_sec"),
        ("worker:\n  timeout_sec: '180'", "worker.timeout_sec"),
    ],
)
def test_worker_config_validation_errors(tmp_path: Path, worker_yaml: str, match: str) -> None:
    yaml_path = tmp_path / "bad_worker.yaml"
    yaml_path.write_text(
        f"name: bad\nrepo_path: {tmp_path}\n{worker_yaml}\n",
        encoding="utf-8",
    )
    with pytest.raises(ProfileError, match=match):
        load_profile(str(yaml_path))
